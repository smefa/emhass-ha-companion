"""The EMHASS Companion integration.

Copyright (C) 2026 Tomas Smedberg.

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version. It is distributed without any warranty; see the LICENSE file at
the repository root for the full terms.
"""

from __future__ import annotations

from contextlib import suppress
import copy
import logging
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigSubentry,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import restore_state
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .api import EmhassAuthError, EmhassClient, EmhassError
from .const import (
    CONF_API_TOKEN,
    CONF_CAPACITY_COST_PER_KW,
    CONF_CONTROL_ENTITY,
    CONF_HOT_WATER_PERIODS,
    CONF_HOUSE_LOAD_TOTAL_ENTITY,
    CONF_NETWORK,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    CONF_TIME_STEP,
    CONF_URL,
    CONTROL_ENTITY_DOMAINS,
    DEFAULT_TIME_STEP,
    DOMAIN,
    ISSUE_BAD_PROFILE,
    ISSUE_EMHASS_VERSION,
    ISSUE_PEAK_TRACKING_OFF,
    ISSUE_PHASE_CLAMP_OFF,
    ISSUE_SCRIPT_CONTROL_ENTITY,
    LOAD_MODE_AUTO,
    LOAD_SUBENTRY_TYPES,
    MANUAL_DEMAND_PROFILE_KEY,
    MANUAL_DEMAND_RATE_OPTION,
    MIN_EMHASS_VERSION,
    NET_HOUSE_LOAD_KEY,
    SUBENTRY_TYPE_INVERTER,
    SUBENTRY_TYPE_PRIMARY_INVERTER,
)
from .coordinator import EmhassCoordinator
from .deferrable import DeferrableRegistry, parse_power, supported_control_entity
from .executor import Executor
from .fleet import (
    PRIMARY_BATTERY_ID,
    build_topology_from_entry,
    primary_inverter_row_wanted,
    primary_inverter_subentry_id,
)
from .frontend import async_setup_frontend
from .log_ring import LogRingHandler
from .metering import (
    SavingsTracker,
    build_forecast_callable,
    build_meters,
    build_prices_callable,
)
from .naming import async_apply_standard_names
from .peaks import PeakTracker
from .phase_guard import FleetSource, PhaseGuard
from .schedule import Scheduler
from .services import async_register_services, async_unregister_services
from .util import version_at_least

_LOGGER = logging.getLogger(__name__)

# Hub buttons that became actions only in 0.9.9.3. A restart leaves their registry
# entries behind as "no longer provided" entities, which the user would have to
# delete one by one. Unique ids are always "<entry_id>_<key>", whatever the UI
# language, so these are exact.
# TODO: remove _REMOVED_BUTTON_KEYS and _async_remove_retired_buttons a few
# releases after 0.9.9.3 (once everyone has started a release that ran them).
_REMOVED_BUTTON_KEYS = ("run_dayahead", "run_forecast_fit", "export_settings")

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.TIME,
]

type EmhassConfigEntry = ConfigEntry[EmhassRuntimeData]


def _inverter_subentry_data(entry: ConfigEntry) -> dict[str, dict[str, Any]]:
    """Every Inverter subentry's title and data, to spot an add, edit or removal."""
    return {
        subentry_id: {"title": subentry.title, **copy.deepcopy(dict(subentry.data))}
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_TYPE_INVERTER
    }


async def _async_ensure_primary_inverter_row(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Give a multi-inverter install the first inverter's row on the integration page.

    Added once, and before the change signal below is connected, so it never
    triggers a reload of its own. It carries only a name: the inverter's
    settings stay in the entry options, which is why a single-inverter install
    (and anything downgraded afterwards) is untouched.
    """
    if primary_inverter_subentry_id(entry) is not None or not primary_inverter_row_wanted(entry):
        return
    from .config_flow import async_primary_inverter_title

    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data=MappingProxyType({}),
            subentry_type=SUBENTRY_TYPE_PRIMARY_INVERTER,
            title=await async_primary_inverter_title(hass, entry.options),
            unique_id=None,
        ),
    )


class EmhassRuntimeData:
    """Objects that live for the lifetime of a config entry."""

    def __init__(
        self,
        coordinator: EmhassCoordinator,
        scheduler: Scheduler,
        loads: DeferrableRegistry,
        executor: Executor,
        log_handler: LogRingHandler,
        tracker: SavingsTracker,
        peak_tracker: PeakTracker | None,
        peak_trackers: list[PeakTracker] | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.scheduler = scheduler
        self.loads = loads
        self.executor = executor
        self.log_handler = log_handler
        self.tracker = tracker
        # None unless a network profile with a demand_charge is selected and a
        # grid-import meter is configured -- see _build_peak_trackers. Alias
        # of peak_trackers[0] when K>=1.
        self.peak_tracker = peak_tracker
        self.peak_trackers = list(peak_trackers or ([peak_tracker] if peak_tracker else []))


async def async_migrate_entry(hass: HomeAssistant, entry: EmhassConfigEntry) -> bool:
    """Move the retired grid-step demand charge onto the network tariff.

    1.1 -> 1.2: ``grid.capacity_cost_per_kw`` becomes the "Flat demand charge
    (manual)" network option. An entry that already has a network tariff keeps
    it and drops the number, which that tariff's own demand charge overrode
    anyway.
    """
    if entry.version == 1 and entry.minor_version < 2:
        options = dict(entry.options)
        grid = dict(options.get("grid") or {})
        rate = grid.pop(CONF_CAPACITY_COST_PER_KW, None)
        if "grid" in options:
            options["grid"] = grid
        try:
            rate = float(rate or 0.0)
        except (TypeError, ValueError):
            rate = 0.0
        network = options.get(CONF_NETWORK) or {}
        if rate > 0 and not network.get(CONF_PROFILE):
            options[CONF_NETWORK] = {
                CONF_PROFILE: MANUAL_DEMAND_PROFILE_KEY,
                CONF_PROFILE_OPTIONS: {MANUAL_DEMAND_RATE_OPTION: rate},
            }
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: EmhassConfigEntry) -> bool:
    """Set up EMHASS Companion from a config entry."""
    # Support-bundle log tail (diagnostics.py). Attached to this exact logger
    # -- not a child one -- because every submodule logs through
    # ``logging.getLogger(__name__)``, which propagates up to here by
    # default; one handler on the package logger therefore sees everything.
    # The level is decided once, here, rather than forced: below INFO unless
    # the user already has debug logging on for this logger, so turning
    # debug logging on before reproducing an issue is what makes those lines
    # show up in the bundle too.
    log_handler = LogRingHandler(
        logging.DEBUG if _LOGGER.getEffectiveLevel() <= logging.DEBUG else logging.INFO
    )
    _LOGGER.addHandler(log_handler)
    # Registered immediately, not grouped with the other teardown below: a
    # version probe two lines down can raise ConfigEntryNotReady, and core
    # still runs every already-registered ``async_on_unload`` callback when
    # setup fails (``ConfigEntries._async_process_on_unload`` in the
    # ``finally`` branch) -- but only the ones registered before the raise.
    # Registered any later, a setup that fails on its very first attempt (or
    # every retry of a persistently-down add-on) would leak one handler per
    # attempt instead of replacing it.
    entry.async_on_unload(lambda: _LOGGER.removeHandler(log_handler))

    client = EmhassClient(
        async_get_clientsession(hass),
        entry.data[CONF_URL],
        entry.data.get(CONF_API_TOKEN, ""),
        on_auth_error=lambda: entry.async_start_reauth(hass),
    )

    try:
        version = await client.async_get_version()
        if entry.data.get(CONF_API_TOKEN) or (version and version_at_least(version, "0.18.10")):
            await client.async_check_auth()
    except EmhassAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except EmhassError as err:
        raise ConfigEntryNotReady(f"Cannot reach EMHASS: {err}") from err

    _check_version(hass, version)
    await _async_ensure_primary_inverter_row(hass, entry)
    await _async_setup_cards(hass, entry)

    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    _restore_run_now(hass, entry, loads)
    _async_restore_power(hass, entry, loads)
    await loads.async_load_sequences(int(entry.options.get(CONF_TIME_STEP, DEFAULT_TIME_STEP)))
    _async_remove_retired_buttons(hass, entry)
    _report_unusable_control_entities(hass, entry)

    if entry.options.get(CONF_HOUSE_LOAD_TOTAL_ENTITY):
        # Registered here, ahead of the sensor platform forwarded later, so
        # EmhassConfig.from_entry can resolve this entity's id on the very
        # first setup -- not just from the second one onward, once the sensor
        # platform has run at least once.
        er.async_get(hass).async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_{NET_HOUSE_LOAD_KEY}",
            config_entry=entry,
            suggested_object_id=NET_HOUSE_LOAD_KEY,
        )

    coordinator = EmhassCoordinator(hass, entry, client, loads)
    # Already probed above for _check_version; reused here so the demand
    # charge's own version gate (demand_charge_pricing) never has to ask
    # EMHASS again just to find out what it already knows.
    coordinator.backend_version = version
    coordinator.sync_heat_pump_thresholds()
    await coordinator.async_load_profiles()
    await coordinator.async_load_ml_state()
    await coordinator.async_load_snow_cover()
    await coordinator.async_load_price_calibration()
    await coordinator.async_load_battery_reserve()
    await coordinator.async_load_terminal_load()
    _report_profile_errors(hass, coordinator)
    await coordinator.async_ensure_emhass_baseline()
    await coordinator.async_check_heat_topology()
    await coordinator.async_check_builtin_scheduler()

    scheduler = Scheduler(hass, coordinator)
    executor = Executor(hass, coordinator)
    await executor.async_load()
    if coordinator.config.grid.phase_guard_enabled:
        # One set of phase readings feeds both the plan's import limit and the
        # executor's charge clamp. Started further down, with the other
        # trackers, once the sensors that show it exist.
        topology = build_topology_from_entry(entry)
        fleet_sources = (
            tuple(
                FleetSource(battery.id, battery.power_entity, battery.power_invert)
                for battery in topology.batteries
            )
            if len(topology.inverters) > 1
            else ()
        )
        phase_guard = PhaseGuard(
            hass,
            coordinator.config.grid,
            battery_enabled=coordinator.config.battery.enabled or bool(fleet_sources),
            battery_power_entity=coordinator.config.battery_power_entity,
            battery_power_invert=coordinator.config.battery_power_invert,
            fleet_sources=fleet_sources,
        )
        coordinator.phase_guard = phase_guard
    _report_phase_clamp(hass, coordinator, executor)
    # Built before the platforms are forwarded, because the sensor platform
    # decides which savings sensors this house can support from the meters it
    # resolved. Loaded (restoring yesterday's ledger and the meter baselines)
    # before it starts, so the first settle differences against the stored
    # readings rather than re-baselining and losing the restart's energy.
    extra_batteries = _extra_batteries(entry)
    storage_batteries = (
        [
            (
                coordinator.config.soc_entity,
                coordinator.config.battery.capacity_wh / 1000.0
                if coordinator.config.battery.capacity_wh
                else None,
            )
        ]
        if coordinator.config.battery.enabled
        else []
    )
    storage_batteries.extend(
        (
            battery.soc_entity,
            battery.capacity_wh / 1000.0 if battery.capacity_wh > 0 else None,
        )
        for battery in extra_batteries
    )
    battery_enabled = coordinator.config.battery.enabled or bool(extra_batteries)
    tracker = SavingsTracker(
        hass,
        entry,
        build_meters(coordinator.config, entry.options, extra_batteries),
        soc_entity=coordinator.config.soc_entity,
        capacity_kwh=(coordinator.config.battery.capacity_wh or 0.0) / 1000.0
        if coordinator.config.battery.enabled
        else None,
        storage_batteries=storage_batteries,
        prices=build_prices_callable(coordinator),
        plan_forecast=build_forecast_callable(
            coordinator,
            storage_batteries=storage_batteries,
            carry_price=lambda: tracker.ledger.carry_price,
        ),
        add_price_listener=coordinator.async_add_listener,
        battery_enabled=battery_enabled,
    )
    await tracker.async_load()

    # Empty on most entries -- see _build_peak_trackers. Loaded the same way as
    # the savings tracker, before the platforms are forwarded, so the period
    # and peak sensors read a restored record on their very first render.
    peak_trackers = _build_peak_trackers(hass, entry, coordinator)
    peak_tracker = peak_trackers[0] if peak_trackers else None
    coordinator.peak_trackers = peak_trackers
    coordinator.peak_tracker = peak_tracker
    _report_peak_tracking(hass, coordinator)
    for tracker_item in peak_trackers:
        await tracker_item.async_load()

    entry.runtime_data = EmhassRuntimeData(
        coordinator, scheduler, loads, executor, log_handler, tracker, peak_tracker, peak_trackers
    )

    # Entities are created before the first optimisation so that a failed or
    # slow first run leaves a diagnosable integration rather than none at all.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if executor.has_held_axes and not executor.control_enabled:
        entry.async_create_background_task(
            hass,
            executor.async_restore("recovered held control after restart"),
            "emhass_restore_on_startup",
            eager_start=False,
        )
    # After the platforms, not before: only now is every sensor this house
    # actually has registered and findable by unique id. See naming.py.
    await async_apply_standard_names(hass, entry)
    async_register_services(hass)

    # Started after the platforms, so the sensors are already subscribed and
    # see the first settle rather than waiting a whole publish interval for
    # the second.
    tracker.async_start()
    for peak in peak_trackers:
        peak.async_start()
    if (phase_guard := coordinator.phase_guard) is not None:
        entry.async_on_unload(phase_guard.async_add_listener(executor.async_phase_changed))
        phase_guard.async_start()
        entry.async_on_unload(phase_guard.async_stop)

    entry.async_on_unload(scheduler.async_stop)
    entry.async_on_unload(loads.async_stop)
    entry.async_on_unload(loads.async_save_sequences)
    entry.async_on_unload(executor.async_stop)
    entry.async_on_unload(coordinator.async_stop_clock)
    entry.async_on_unload(coordinator.async_stop_reserve_timers)
    entry.async_on_unload(coordinator.async_stop_pv_live_tracking)
    entry.async_on_unload(coordinator.async_stop_source_health)
    # A coroutine, so the final settle and the store write both complete before
    # the entry is torn down; the ledger is otherwise up to two minutes behind
    # (see metering._SAVE_DELAY) and a reload would lose that much of the day.
    entry.async_on_unload(tracker.async_shutdown)
    for peak in peak_trackers:
        entry.async_on_unload(peak.async_shutdown)

    async def _async_restore_on_unload() -> None:
        await executor.async_restore("integration unloaded")

    async def _async_restore_on_stop(_event: Event) -> None:
        """Hand the inverter back before Home Assistant finishes stopping.

        Deliberately an awaited coroutine listener rather than a background
        task. ``hass.async_stop`` cancels every background task *before* it
        fires this event and never waits for one created afterwards, so a
        restore scheduled that way is racing the interpreter -- a restart
        during a forced charge would leave the battery charging, the exact
        case this exists to prevent. A coroutine listener is dispatched
        through ``async_run_hass_job`` into ``hass._tasks``, which the stop
        sequence's own ``async_block_till_done`` does await.
        """
        await executor.async_restore("Home Assistant stopping")

    # An inverter whose registers persist until changed has no idea Home
    # Assistant went away. Without these two, a restart during a forced charge
    # leaves the battery charging until somebody notices the bill.
    entry.async_on_unload(_async_restore_on_unload)
    entry.async_on_unload(lambda: _stash_run_now(hass, entry, loads))
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_restore_on_stop)
    )

    loaded_settings = {
        load.subentry_id: _load_settings(entry.subentries[load.subentry_id]) for load in loads.all()
    }
    # The topology (inverters, batteries, solar arrays) is read once per run from
    # the Inverter subentries, but options derived from it are built at setup.
    loaded_inverters = _inverter_subentry_data(entry)
    # The entry's own state changes fire this signal again before the reload
    # runs; acting twice would release a replaced actuator twice.
    reload_scheduled = False

    @callback
    def _async_entry_changed(change_type: ConfigEntryChange, changed_entry: ConfigEntry) -> None:
        """Reload when a deferrable load subentry is added or removed.

        Entities for a load are built exactly once, above, from
        ``loads.all()`` -- adding or removing a subentry (Settings > Devices &
        Services > this integration > Add/remove deferrable load) does not by
        itself create or clean up anything. This signal is the correct place
        to catch that: it fires from ``ConfigEntries._async_save_and_notify``,
        strictly *after* the subentry is actually persisted, unlike scheduling
        a reload from inside the subentry flow step itself (which races
        ``ConfigSubentryFlowManager.async_finish_flow``'s own
        ``async_add_subentry`` call -- sometimes running before the subentry
        it is meant to pick up actually exists).

        ``entry.update_listeners`` is not an option here: this entry's options
        flow uses ``OptionsFlowWithReload``, which core refuses to combine with
        any update listener. This dispatcher signal is a separate mechanism
        the options flow does not use, so the two cannot conflict. Filtered to
        deferrable-load membership specifically, not every UPDATED event --
        that also fires on every state transition (including this reload's
        own) and on options changes, and reloading on those too would just
        spin forever reacting to its own side effects.
        """
        if changed_entry.entry_id != entry.entry_id:
            return
        nonlocal reload_scheduled
        if (
            change_type != ConfigEntryChange.UPDATED
            or entry.runtime_data is None
            or reload_scheduled
        ):
            return
        # Editing a load in place does not reload the entry, so the repair
        # below would otherwise stay up until the next restart even after the
        # user has done exactly what it asked.
        _report_unusable_control_entities(hass, entry)
        if _inverter_subentry_data(entry) != loaded_inverters:
            reload_scheduled = True
            hass.config_entries.async_schedule_reload(entry.entry_id)
            return
        current = {
            subentry_id
            for subentry_id, subentry in entry.subentries.items()
            if subentry.subentry_type in LOAD_SUBENTRY_TYPES
        }
        already_loaded = {load.subentry_id for load in entry.runtime_data.loads.all()}
        if current != already_loaded:
            reload_scheduled = True
            hass.config_entries.async_schedule_reload(entry.entry_id)
            return
        if any(
            _load_settings(entry.subentries[subentry_id]) != settings
            for subentry_id, settings in loaded_settings.items()
        ):
            # A reconfigured load: its actuator, sensors, Power or model. The
            # runtime and every entity were built from the old settings, and
            # some (the control entity, the running-source subscription) are
            # only read at setup, so a reload is the one complete refresh.
            reload_scheduled = True
            _release_replaced_actuators(hass, entry)
            hass.config_entries.async_schedule_reload(entry.entry_id)
            return
        refresh_needed = False
        for load in entry.runtime_data.loads.all():
            subentry = entry.subentries[load.subentry_id]
            if not load.is_water_tank or CONF_HOT_WATER_PERIODS not in subentry.data:
                continue
            periods = subentry.data[CONF_HOT_WATER_PERIODS] or []
            if load.hot_water_periods != periods:
                load.hot_water_periods = periods
                load.invalidate_battery_lockout()
                load.notify()
                refresh_needed = refresh_needed or load.enabled
        if refresh_needed:
            entry.async_create_background_task(
                hass, coordinator.async_request_settings_refresh(), "emhass_hot_water_plan"
            )

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _async_entry_changed)
    )

    @callback
    def _async_plan_updated() -> None:
        """Act on every new plan.

        Registered after the platforms are set up, so the control switch has
        already restored its value and a restart cannot briefly act while the
        gate still reads as off-by-default.
        """
        entry.async_create_background_task(
            hass, executor.async_apply(), "emhass_apply", eager_start=False
        )

    entry.async_on_unload(coordinator.async_add_listener(_async_plan_updated))

    from .load_availability import async_track_availability

    @callback
    def _async_availability_changed(replan: bool) -> None:
        # Always re-apply the live gate now; the listeners include the executor.
        coordinator.async_update_listeners()
        if replan:
            entry.async_create_background_task(
                hass, coordinator.async_request_refresh(), "emhass_allowed_times"
            )

    entry.async_on_unload(async_track_availability(hass, loads.all(), _async_availability_changed))

    loads.async_start()
    coordinator.async_start_clock()
    coordinator.async_start_pv_live_tracking()
    # After the platforms, like the savings tracker above: the sources_blind
    # sensor has to exist before the watch can have anything to report to.
    coordinator.async_start_source_health()
    scheduler.async_start()
    entry.async_create_background_task(hass, scheduler.async_run_initial(), "emhass_initial_run")

    return True


@callback
def _release_replaced_actuators(hass: HomeAssistant, entry: EmhassConfigEntry) -> None:
    """Switch off an actuator this integration left on before it was replaced.

    After the reload nothing addresses the old entity again, so a load moved
    to a new switch mid-run would otherwise leave the old one on for good.
    Only one we commanded on: an appliance someone else switched on is theirs.
    """
    for load in entry.runtime_data.loads.all():
        old = load.control_entity
        subentry = entry.subentries.get(load.subentry_id)
        if (
            not old
            or subentry is None
            or supported_control_entity(subentry.data.get(CONF_CONTROL_ENTITY)) == old
            or not load.is_commanded
            or (state := hass.states.get(old)) is None
            or state.state != "on"
        ):
            continue
        _LOGGER.info("%s moved off %s; switching it off", load.name, old)
        # Not an entry task: the reload scheduled next would cancel it.
        hass.async_create_task(
            hass.services.async_call(
                old.partition(".")[0], "turn_off", {}, target={"entity_id": old}
            ),
            "emhass_release_replaced_actuator",
        )


# A scalar Run now lives only in memory (a restart drops it, as before), but a
# reload -- reconfiguring a load, saving options -- must not switch off a load
# that is being force-run. Unload stashes it here; the next setup takes it back.
_RUN_NOW_CARRY = f"{DOMAIN}_run_now_carry"
_RUN_NOW_FIELDS = ("mode", "forced_at", "seen_running", "idle_since")


def _stash_run_now(hass: HomeAssistant, entry: ConfigEntry, loads: DeferrableRegistry) -> None:
    carried = {
        load.subentry_id: {name: getattr(load, name) for name in _RUN_NOW_FIELDS}
        for load in loads.all()
        if load.mode != LOAD_MODE_AUTO
    }
    if carried:
        hass.data.setdefault(_RUN_NOW_CARRY, {})[entry.entry_id] = carried


def _restore_run_now(hass: HomeAssistant, entry: ConfigEntry, loads: DeferrableRegistry) -> None:
    carried = hass.data.get(_RUN_NOW_CARRY, {}).pop(entry.entry_id, {})
    for subentry_id, fields in carried.items():
        # A load that became a sequence or a thermal load has no scalar Run now.
        if (load := loads.get(subentry_id)) is not None and not (
            load.is_sequence or load.is_thermal
        ):
            for name, value in fields.items():
                setattr(load, name, value)


def _load_settings(subentry: ConfigSubentry) -> tuple[str, dict]:
    """What a load was built from, less what is synced without a reload.

    The hot-water period plan is written back to the subentry at runtime by
    ``hot_water_plan.async_set_plan`` and applied in place, so it must not
    count as a reconfiguration -- that would reload on every plan edit.
    """
    data = {k: v for k, v in subentry.data.items() if k != CONF_HOT_WATER_PERIODS}
    return subentry.title, data


async def async_unload_entry(hass: HomeAssistant, entry: EmhassConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and len(hass.config_entries.async_entries(DOMAIN)) == 1:
        async_unregister_services(hass)
    return unloaded


async def _async_setup_cards(hass: HomeAssistant, entry: EmhassConfigEntry) -> None:
    """Serve and register the dashboard cards.

    A failure here costs the user the cards, never the integration -- the
    entities and the optimisation are what actually matter.
    """
    try:
        await async_setup_frontend(hass, _integration_version(hass))
    except Exception as err:  # noqa: BLE001 - cards are cosmetic; setup is not
        _LOGGER.warning("Could not register the dashboard cards: %s", err)


def _integration_version(hass: HomeAssistant) -> str:
    """Version string used to cache-bust the card bundle."""
    from homeassistant.loader import async_get_loaded_integration

    try:
        return async_get_loaded_integration(hass, DOMAIN).version or "0"
    except Exception:  # noqa: BLE001 - only affects cache busting
        return "0"


def _check_version(hass: HomeAssistant, version: str | None) -> None:
    """Raise a repair if EMHASS reports a version below the supported minimum."""
    if version and not version_at_least(version, MIN_EMHASS_VERSION):
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_EMHASS_VERSION,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_EMHASS_VERSION,
            translation_placeholders={
                "installed": version,
                "required": MIN_EMHASS_VERSION,
            },
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_EMHASS_VERSION)


@callback
def _report_peak_tracking(hass: HomeAssistant, coordinator: EmhassCoordinator) -> None:
    """Say so when a demand charge is configured but nothing tracks its peak.

    Without a grid-import energy meter no tracker is built, so the Billing
    period peak and Peak headroom sensors never appear and the peak is not
    priced -- with nothing on screen to explain why. Checked once per setup:
    the meter is a setting, and every settings change reloads the entry.
    """
    calendar = coordinator.network_calendar
    if calendar is None or not calendar.demand_charges or coordinator.peak_trackers:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_PEAK_TRACKING_OFF)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_PEAK_TRACKING_OFF,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_PEAK_TRACKING_OFF,
    )


@callback
def _report_phase_clamp(
    hass: HomeAssistant, coordinator: EmhassCoordinator, executor: Executor
) -> None:
    """Say so when the phase guard is configured but its clamp cannot run.

    A fuse setting that silently protected only the plan would read as
    protection it is not. Checked once per setup: both reasons are settings,
    and every settings change reloads the entry.
    """
    # A multi-inverter site is arbitrated per battery (Executor._arbitrate_fleet_phases),
    # which has no single-profile write-speed or sensor prerequisite to report.
    fleet = executor._fleet_topology() is not None
    blocker = executor.phase_clamp_blocker() if coordinator.phase_guard and not fleet else None
    if blocker is None:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_PHASE_CLAMP_OFF)
        return
    key = coordinator.config.inverter.key
    profile = coordinator.profiles.get(key) if key else None
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_PHASE_CLAMP_OFF,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=f"{ISSUE_PHASE_CLAMP_OFF}_{blocker}",
        translation_placeholders={
            "profile": profile.name if profile is not None else "",
            "interval": str(
                round(float(profile.control.get("min_write_interval_s", 0)))
                if profile is not None
                else 0
            ),
        },
    )


def _stored_state(restore_data: Any, entity_id: str) -> Any:
    """One entity's stored state; HA 2026.11 replaced ``last_states`` with a getter."""
    if getter := getattr(restore_data, "async_get_stored_state", None):
        return getter(entity_id)
    return restore_data.last_states.get(entity_id)


@callback
def _async_restore_power(
    hass: HomeAssistant, entry: EmhassConfigEntry, loads: DeferrableRegistry
) -> None:
    """Give each non-thermal load the Power it last had, and retire its number.

    Runs before the sequence store loads, because whether a stored pending
    start survives depends on the load already being a sequence. The Power
    comes from the text entity's last state, or from the old Power number on
    the first start after the upgrade. A reconfigure after that state wins,
    and an unreadable state leaves the subentry's seed.
    """
    registry = er.async_get(hass)
    restore_data = restore_state.async_get(hass)
    for load in loads.all():
        if load.is_thermal:
            continue
        unique_id = f"{entry.entry_id}_{load.subentry_id}_nominal_power"
        number_id = registry.async_get_entity_id("number", DOMAIN, unique_id)
        text_id = registry.async_get_entity_id("text", DOMAIN, unique_id)
        last = next(
            (
                stored
                for entity_id in (text_id, number_id)
                if entity_id and (stored := _stored_state(restore_data, entity_id))
            ),
            None,
        )
        if last is not None:
            edited_at = dt_util.parse_datetime(str(load.power_edited_at or ""))
            if edited_at is None or last.state.last_updated >= edited_at:
                with suppress(ServiceValidationError):
                    values = parse_power(last.state.state)
                    load.power_sequence = values if len(values) > 1 else ()
                    load.nominal_power_w = max(values)
        if number_id is not None:
            _LOGGER.info("Replacing %s with the Power text entity", number_id)
            registry.async_remove(number_id)


@callback
def _async_remove_retired_buttons(hass: HomeAssistant, entry: EmhassConfigEntry) -> None:
    """Delete the registry entries of buttons that are now actions only."""
    registry = er.async_get(hass)
    for key in _REMOVED_BUTTON_KEYS:
        entity_id = registry.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{key}")
        if entity_id is not None:
            _LOGGER.info("Removing retired button %s; it is an action now", entity_id)
            registry.async_remove(entity_id)


@callback
def _report_unusable_control_entities(hass: HomeAssistant, entry: EmhassConfigEntry) -> None:
    """Name the loads whose control entity this cannot drive.

    Only scripts can be in here in practice: the form offered them alongside
    switches in earlier versions, and a script is the one thing that looks like a
    control entity without behaving like one (see CONTROL_ENTITY_DOMAINS).
    Such a load is now left alone entirely rather than having its script
    re-fired on every apply, which is a change the user has to know about --
    the load is not being switched by anything until they pick a switch.
    """
    offenders = {
        subentry.title: control
        for subentry in entry.subentries.values()
        if subentry.subentry_type in LOAD_SUBENTRY_TYPES
        and (control := subentry.data.get(CONF_CONTROL_ENTITY))
        and control.partition(".")[0] not in CONTROL_ENTITY_DOMAINS
    }
    if not offenders:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_SCRIPT_CONTROL_ENTITY)
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_SCRIPT_CONTROL_ENTITY,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_SCRIPT_CONTROL_ENTITY,
        translation_placeholders={
            "count": str(len(offenders)),
            "details": "\n".join(
                f"- **{name}**: `{control}`" for name, control in sorted(offenders.items())
            ),
        },
    )


def _report_profile_errors(hass: HomeAssistant, coordinator: EmhassCoordinator) -> None:
    """Surface malformed profiles without blocking setup.

    A broken profile -- most likely one the user wrote -- should cost them that
    profile and a clear message, not the whole integration.
    """
    if not coordinator.profile_errors:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_BAD_PROFILE)
        return

    details = "\n".join(
        f"- `{path}`: {reason}" for path, reason in sorted(coordinator.profile_errors.items())
    )
    for path, reason in coordinator.profile_errors.items():
        _LOGGER.error("Ignoring invalid profile %s: %s", path, reason)

    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_BAD_PROFILE,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_BAD_PROFILE,
        translation_placeholders={
            "count": str(len(coordinator.profile_errors)),
            "details": details,
        },
    )


def _peak_store_key(entry_id: str, index: int, name: str | None) -> str:
    """Store key for demand-charge component ``index``.

    Component 0 keeps the historical ``{DOMAIN}_{entry_id}_peaks`` key so a
    Göteborg/Amber household's period history survives. Later components get
    a name slug suffix.
    """
    if index == 0:
        return f"{DOMAIN}_{entry_id}_peaks"
    slug = slugify(name or f"component_{index}") or f"component_{index}"
    return f"{DOMAIN}_{entry_id}_peaks_{slug}"


def _extra_batteries(entry: ConfigEntry):
    """Fleet batteries beyond the primary one, for the savings meters."""
    return [
        battery
        for battery in build_topology_from_entry(entry).batteries
        if battery.id != PRIMARY_BATTERY_ID
    ]


def _build_peak_trackers(
    hass: HomeAssistant, entry: EmhassConfigEntry, coordinator: EmhassCoordinator
) -> list[PeakTracker]:
    """Build one peak tracker per demand-charge component, or an empty list.

    Two things have to be true: the selected network profile actually defines
    at least one demand charge (most don't -- energy bands alone need no
    tracker at all), and a grid-import meter is configured for it to watch.
    Each component gets its own :class:`~.metering.Meter` instance -- sharing
    ``take()`` across trackers (or with the savings tracker) would
    double-count every real energy delta.
    """
    calendar = coordinator.network_calendar
    if calendar is None or not calendar.demand_charges:
        return []
    probe = build_meters(coordinator.config, entry.options)
    if probe.grid_import is None:
        return []

    trackers: list[PeakTracker] = []
    for index, demand in enumerate(calendar.demand_charges):
        # Fresh Meter per component: each has its own baseline in its store.
        component_meters = build_meters(coordinator.config, entry.options)
        assert component_meters.grid_import is not None
        component_index = index

        def _in_window(when, *, _index: int = component_index) -> bool:
            return (
                coordinator.network_calendar is not None
                and coordinator.network_calendar.in_demand_window(
                    when, coordinator.holiday_cache, index=_index
                )
            )

        trackers.append(
            PeakTracker(
                hass,
                entry,
                component_meters.grid_import,
                interval=demand.measure.interval,
                aggregate=demand.measure.aggregate,
                top_n=demand.measure.n,
                distinct_days=demand.measure.distinct_days,
                in_window=_in_window,
                store_key=_peak_store_key(entry.entry_id, index, demand.name),
            )
        )
    return trackers
