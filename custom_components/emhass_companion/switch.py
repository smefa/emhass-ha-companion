"""The control-authority switch."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_COMMAND_RUNTIME_SECONDS,
    ATTR_COMMANDED,
    ATTR_COMPLETION_AT,
    ATTR_COMPLETION_REASON,
    ATTR_DEADLINE_AT,
    ATTR_IDLE_SINCE,
    ATTR_LOCKOUT_HELD_END,
    ATTR_LOCKOUT_HELD_START,
    ATTR_LOCKOUT_RUNNING,
    ATTR_REQUEST_RUNTIME_SECONDS,
    ATTR_REQUESTED_AT,
    ATTR_SEEN_RUNNING,
    CONF_INVERTER_ENABLED,
    CONF_START_CONTROL_OFF,
)
from .coordinator import EmhassCoordinator
from .deferrable import DeferrableRuntime
from .entity import EmhassEntity, EmhassLoadEntity
from .fleet import (
    PRIMARY_BATTERY_ID,
    Battery,
    build_topology_from_entry,
    control_signature,
    inverter_subentries_of,
    subentry_inverter_id,
)
from .hot_water_plan import PeriodEnabled, async_setup_period_entities

PARALLEL_UPDATES = 1


class FleetInverterEnabledSwitch(EmhassEntity, SwitchEntity):
    """Whether EMHASS plans for this inverter at all.

    Off leaves the inverter, its battery and its PV out of the plan and sends it
    nothing; it keeps running on its own settings. It is not a power switch.
    The value lives in the inverter's subentry, so changing it reloads the entry.
    """

    _attr_translation_key = "fleet_inverter_enabled"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EmhassCoordinator, subentry_id: str, title: str) -> None:
        super().__init__(coordinator, f"{subentry_inverter_id(subentry_id)}_enabled")
        self._subentry_id = subentry_id
        self._attr_translation_placeholders = {"inverter": title}

    @property
    def is_on(self) -> bool:
        subentry = self.coordinator.config_entry.subentries.get(self._subentry_id)
        return subentry is None or subentry.data.get(CONF_INVERTER_ENABLED, True) is not False

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)

    def _set(self, value: bool) -> None:
        entry = self.coordinator.config_entry
        if (subentry := entry.subentries.get(self._subentry_id)) is None:
            return
        self.hass.config_entries.async_update_subentry(
            entry, subentry, data={**subentry.data, CONF_INVERTER_ENABLED: value}
        )


@dataclass(frozen=True, kw_only=True)
class LoadSwitchDescription(SwitchEntityDescription):
    """A switch backed by one boolean of a deferrable load's live state."""

    get_fn: Callable[[DeferrableRuntime], bool]
    set_fn: Callable[[DeferrableRuntime, bool], None]
    default: bool

    available_fn: Callable[[DeferrableRuntime], bool] | None = None
    """When this setting is actually consulted; see the matching field on
    ``LoadNumberDescription``."""

    applies_fn: Callable[[DeferrableRuntime], bool] | None = None
    """Whether this load has the setting at all; see the matching field on
    ``LoadNumberDescription``."""

    attrs_fn: Callable[[DeferrableRuntime], dict[str, Any]] | None = None
    """Extra state attributes. Also how state that is not itself an entity
    survives a restart -- ``async_get_last_state`` restores attributes too."""

    restore_fn: Callable[[DeferrableRuntime, dict[str, Any]], None] | None = None
    """Rebuild that extra state from the restored attributes."""

    invalidates_battery_lockout: bool = True
    """Whether flipping this switch drops the load's held lockout window; see
    ``DeferrableRuntime.invalidate_battery_lockout``."""


def _set_enabled(load: DeferrableRuntime, value: bool) -> None:
    if not value and (
        load.is_sequence or load.sequence_cycle_active or load.sequence_start_pending
    ):
        load.cancel()
    load.enabled = value


def _set_use_window(load: DeferrableRuntime, value: bool) -> None:
    load.use_time_window = value


def _set_semi_continuous(load: DeferrableRuntime, value: bool) -> None:
    load.semi_continuous = value


def _set_single_constant(load: DeferrableRuntime, value: bool) -> None:
    load.single_constant = value


def _set_start_asap(load: DeferrableRuntime, value: bool) -> None:
    load.start_asap = value


def _set_battery_lockout(load: DeferrableRuntime, value: bool) -> None:
    load.battery_lockout_enabled = value
    if not value:
        # Takes effect immediately rather than on the held window's own
        # release -- see DeferrableRegistry.apply_battery_lockout.
        load.battery_lockout = None


def _battery_lockout_attrs(load: DeferrableRuntime) -> dict[str, Any]:
    held = load.battery_lockout
    return {
        ATTR_LOCKOUT_HELD_START: held.start.isoformat() if held else None,
        ATTR_LOCKOUT_HELD_END: held.end.isoformat() if held else None,
        ATTR_LOCKOUT_RUNNING: load.battery_lockout_enabled and load.is_running,
    }


def _set_requested(load: DeferrableRuntime, value: bool) -> None:
    # Never a bare assignment: a request without its anchor is a deadline with
    # nothing to count from.
    if value:
        load.request(dt_util.utcnow())
    else:
        load.cancel()


def _requested_attrs(load: DeferrableRuntime) -> dict[str, Any]:
    """Expose the request's anchor, deadline and progress.

    All three are read back by the dashboard card, and ``requested_at`` /
    ``request_runtime_seconds`` are how the anchor and the run made towards it
    survive a restart without being entities of their own. Without the latter,
    a restart mid-run (or even after the run already met its target but before
    the next refresh auto-disarmed it) would forget everything done since
    ``requested_at`` while keeping that same, now stale, anchor -- making an
    already-progressed request look freshly armed and already overdue.
    """
    deadline = load.deadline_at
    now = dt_util.utcnow()
    return {
        ATTR_REQUESTED_AT: load.requested_at.isoformat() if load.requested_at else None,
        ATTR_DEADLINE_AT: deadline.isoformat() if deadline else None,
        ATTR_REQUEST_RUNTIME_SECONDS: load.request_runtime.total_seconds(),
        # Inclusive of any span still open, unlike request_runtime above: this
        # is the clock the run is actually judged against, so a restart that
        # lands mid-span must not roll it back to the last closed one.
        ATTR_COMMAND_RUNTIME_SECONDS: load.elapsed_commanded(now).total_seconds(),
        ATTR_COMMANDED: load.is_commanded,
        ATTR_SEEN_RUNNING: load.seen_running,
        ATTR_IDLE_SINCE: load.idle_since.isoformat() if load.idle_since else None,
        ATTR_COMPLETION_REASON: load.last_completion_reason,
        ATTR_COMPLETION_AT: (
            load.last_completion_at.isoformat() if load.last_completion_at else None
        ),
    }


def _restore_requested(load: DeferrableRuntime, attributes: dict[str, Any]) -> None:
    # Before the early return: how the *last* run ended outlives the run, and is
    # read precisely when the switch is off -- which is exactly the state this
    # would otherwise skip.
    if isinstance(reason := attributes.get(ATTR_COMPLETION_REASON), str):
        load.last_completion_reason = reason
    if (raw := attributes.get(ATTR_COMPLETION_AT)) and (parsed := dt_util.parse_datetime(raw)):
        load.last_completion_at = parsed

    if not load.requested:
        return
    if (raw := attributes.get(ATTR_REQUESTED_AT)) and (parsed := dt_util.parse_datetime(raw)):
        load.requested_at = parsed
    else:
        # Armed, but with no anchor to be found -- a request restored from
        # before this attribute existed, or a corrupted one. Anchoring at
        # startup keeps any deadline generous rather than instantly expired.
        load.requested_at = dt_util.utcnow()

    seconds = attributes.get(ATTR_REQUEST_RUNTIME_SECONDS)
    if isinstance(seconds, (int, float)) and seconds > 0:
        load.request_runtime = timedelta(seconds=seconds)

    commanded = attributes.get(ATTR_COMMAND_RUNTIME_SECONDS)
    if isinstance(commanded, (int, float)) and commanded > 0:
        load.command_runtime = timedelta(seconds=commanded)
    load.seen_running = bool(attributes.get(ATTR_SEEN_RUNNING))
    load.restored_mid_program = (
        bool(attributes.get(ATTR_COMMANDED))
        and load.seen_running
        and load.command_runtime > timedelta()
    )
    if (raw := attributes.get(ATTR_IDLE_SINCE)) and (parsed := dt_util.parse_datetime(raw)):
        # Restored rather than restarted: an appliance that finished a minute
        # before the restart has already served most of its idle window, and
        # making it serve a fresh one is how a run that is plainly over stays
        # armed for another quarter of an hour after every restart.
        load.idle_since = parsed


LOAD_SWITCHES: tuple[LoadSwitchDescription, ...] = (
    LoadSwitchDescription(
        key="enabled",
        translation_key="load_enabled",
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.enabled,
        set_fn=_set_enabled,
        default=True,
    ),
    LoadSwitchDescription(
        key="use_time_window",
        translation_key="use_time_window",
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.use_time_window,
        set_fn=_set_use_window,
        default=False,
        # A surplus load's window is the sun's, derived fresh from every plan.
        # A standing wall-clock one is not narrowed by it, it is simply never
        # read, so offering the switch would be a lie.
        available_fn=lambda load: not load.on_surplus,
    ),
    # Both of these change what EMHASS is asked to solve rather than how the
    # answer is applied, so they belong to the load's live state: a car that
    # charges at a variable rate on a sunny afternoon and at full power
    # overnight is one load whose model changes, not two loads.
    LoadSwitchDescription(
        key="semi_continuous",
        translation_key="semi_continuous",
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.semi_continuous,
        set_fn=_set_semi_continuous,
        default=True,
    ),
    LoadSwitchDescription(
        key="single_constant",
        translation_key="single_constant",
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.single_constant,
        set_fn=_set_single_constant,
        default=False,
        # "One unbroken block" is a constraint on a run-time target, which a
        # thermal load does not have.
        applies_fn=lambda load: not load.is_thermal,
    ),
    # See planning/battery_lockaout_plan.md. Prices weight_battery_discharge
    # high over this load's held-plan and while-running windows so the
    # optimiser plans around discharging into it -- soft, so it can never make
    # the solve infeasible, and discharge-only, so the battery may still take
    # surplus PV while this load draws from the grid.
    LoadSwitchDescription(
        key="battery_lockout",
        translation_key="battery_lockout",
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.battery_lockout_enabled,
        set_fn=_set_battery_lockout,
        default=False,
        attrs_fn=_battery_lockout_attrs,
        # Turning it on should latch from the plan already in force, not wait
        # a cycle for a new one; turning it off clears the window itself.
        invalidates_battery_lockout=False,
    ),
    # Not a config switch: arming a load is a day-to-day action, not a
    # setup-time setting, so it belongs with the load's primary entities
    # rather than tucked into Configuration. Meaningful for both
    # request-driven recurrences; see docs/on_demand_loads.md and
    # docs/surplus_loads.md.
    #
    # Deliberately one switch rather than one per recurrence. "This load is
    # asking to run" is the same statement either way -- what differs is only
    # how the request ends, which is the registry's business and not something
    # a second entity would make clearer. A per-recurrence switch would also
    # sit permanently unavailable in whichever mode was not selected.
    LoadSwitchDescription(
        key="requested",
        translation_key="load_requested",
        get_fn=lambda load: load.requested,
        set_fn=_set_requested,
        default=False,
        # A daily load already has standing demand, so arming one does nothing
        # (see DeferrableRuntime.participates). Reporting unavailable says so
        # instead of letting the switch look like it did something.
        available_fn=lambda load: load.armable,
        # A thermal load's demand is its comfort band; there is nothing to arm.
        applies_fn=lambda load: not load.is_thermal,
        attrs_fn=_requested_attrs,
        restore_fn=_restore_requested,
    ),
    # Placement, not arming -- deliberately a separate control from Requested
    # rather than a second way to ask for a run. "Take the spare solar" and
    # "take it as early as it appears" are independent answers, and a user who
    # wants the second one wants it standing, for this appliance, every day:
    # the car is always wanted charged early, the pool never cares. A button
    # would make a lasting preference look like a one-shot action, and leave
    # nothing on the dashboard saying which way the load is currently set.
    #
    # Off keeps the old behaviour, which is also the better one for
    # self-consumption -- see docs/surplus_loads.md. That page also documents
    # when this does nothing at all: without an "Energy needed" cap there is no
    # placement freedom to give up, so on and off plan identically.
    LoadSwitchDescription(
        key="start_asap",
        translation_key="start_asap",
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.start_asap,
        set_fn=_set_start_asap,
        default=False,
        # Nothing to place early on any other recurrence: a daily or on-demand
        # load's window is the one the user typed, not one derived from the
        # sun, and narrowing that to the front would be a time window they
        # already have a pair of entities for.
        available_fn=lambda load: load.on_surplus,
        applies_fn=lambda load: not load.is_thermal,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator: EmhassCoordinator = entry.runtime_data.coordinator
    async_setup_period_entities(entry, async_add_entities, PeriodEnabled)
    async_add_entities([EmhassControlSwitch(coordinator)])
    topology = build_topology_from_entry(entry)
    configured = build_topology_from_entry(entry, include_disabled=True)
    if len(configured.inverters) > 1:
        async_add_entities(
            [
                FleetArmedSwitch(coordinator),
                *(
                    FleetInverterEnabledSwitch(coordinator, subentry_id, title)
                    for subentry_id, title, _data in inverter_subentries_of(entry)
                ),
                *(
                    FleetBatteryControlSwitch(coordinator, battery)
                    for battery in topology.batteries
                    if battery.id != PRIMARY_BATTERY_ID
                ),
            ]
        )

    for load in entry.runtime_data.loads.all():
        async_add_entities(
            (
                LoadSwitch(coordinator, load, description)
                for description in LOAD_SWITCHES
                if description.applies_fn is None or description.applies_fn(load)
            ),
            config_subentry_id=load.subentry_id,
        )


class EmhassControlSwitch(EmhassEntity, SwitchEntity, RestoreEntity):
    """Master gate on whether the integration may act on the plan.

    Ships **off**. Anyone installing this already has working automations, and
    handing control to a newly configured optimiser before they have seen it
    make sensible decisions is how people end up charging a battery at the
    day's peak price. While off, the executor still computes and records what
    it *would* have done, so its judgement can be compared against the existing
    setup before anything is handed over.
    """

    _attr_translation_key = "control_enabled"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "control_enabled")
        self._is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # A switch's value *is* its state, so plain RestoreEntity is correct
        # here; number and select entities need their typed Restore* variants
        # because those restore a formatted string rather than a native value.
        if (
            not self.coordinator.config_entry.options.get(CONF_START_CONTROL_OFF)
            and (last_state := await self.async_get_last_state()) is not None
        ):
            self._is_on = last_state.state == STATE_ON
        self._publish()

    @property
    def is_on(self) -> bool:
        return self._is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)

    def _set(self, value: bool) -> None:
        self._is_on = value
        self._publish()
        self.async_write_ha_state()
        # This switch is the stop button, so it has to act like one. Without
        # this the gate is only *noticed* on the next apply, which the
        # coordinator drives once per timestep -- someone who sees the battery
        # force-charging into the peak and flips this off would watch it keep
        # charging for up to fifteen minutes. Unload and Home Assistant
        # shutdown already hand the inverter back immediately; so does this.
        #
        # Deliberately async_apply and not async_restore: the executor's own
        # gate branch already restores when the gate is off and applies
        # normally when it is on, so both directions stay on one path and
        # switching *on* is equally prompt.
        self.coordinator.config_entry.async_create_background_task(
            self.hass,
            self.coordinator.config_entry.runtime_data.executor.async_apply(),
            "emhass_apply_gate",
            eager_start=False,
        )

    def _publish(self) -> None:
        # The executor reads this from the coordinator rather than parsing the
        # entity state, so the gate is never ambiguous while the entity is
        # still restoring.
        self.coordinator.control_enabled = self._is_on


def _apply_soon(coordinator: EmhassCoordinator, name: str) -> None:
    """Re-run the executor now, so a gate change acts at once rather than next tick."""
    coordinator.config_entry.async_create_background_task(
        coordinator.hass,
        coordinator.config_entry.runtime_data.executor.async_apply(),
        name,
        eager_start=False,
    )


class FleetArmedSwitch(EmhassEntity, SwitchEntity, RestoreEntity):
    """Explicit consent to command the batteries of a multi-inverter site.

    The master control switch restores itself after a reload, which is right
    for one inverter and wrong for a fleet whose batteries or actuators may have
    changed in the meantime. Turning this on records a fingerprint of the
    current topology and control profiles; fleet control is only allowed while
    that fingerprint still matches, and the restored state is discarded when it
    does not. Off by default.
    """

    _attr_translation_key = "fleet_armed"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "fleet_armed")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if (
            last is not None
            and last.state == STATE_ON
            and last.attributes.get("armed_signature") == self._current_signature()
        ):
            self.coordinator.fleet_armed_signature = self._current_signature()

    def _current_signature(self) -> str:
        return control_signature(
            build_topology_from_entry(self.coordinator.config_entry, include_disabled=True)
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.fleet_armed_signature == self._current_signature()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"armed_signature": self.coordinator.fleet_armed_signature}

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.fleet_armed_signature = self._current_signature()
        self.async_write_ha_state()
        _apply_soon(self.coordinator, "emhass_apply_fleet_arm")

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.fleet_armed_signature = None
        self.async_write_ha_state()
        _apply_soon(self.coordinator, "emhass_apply_fleet_arm")


class FleetBatteryControlSwitch(EmhassEntity, SwitchEntity, RestoreEntity):
    """Whether one extra battery may be commanded. Off by default.

    Battery 0 follows the master switch alone, as a single-battery site always
    has; every battery added later needs its own consent, so growing a working
    site never starts writing to the new inverter unseen.
    """

    _attr_translation_key = "fleet_battery_control"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EmhassCoordinator, battery: Battery) -> None:
        super().__init__(coordinator, f"{battery.id}_control")
        self._battery_id = battery.id
        self._attr_translation_placeholders = {"battery": battery.name or battery.id}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self.coordinator.battery_control_enabled[self._battery_id] = last.state == STATE_ON

    @property
    def is_on(self) -> bool:
        return self.coordinator.battery_control_enabled.get(self._battery_id, False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"battery_id": self._battery_id}

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)

    def _set(self, value: bool) -> None:
        self.coordinator.battery_control_enabled[self._battery_id] = value
        self.async_write_ha_state()
        _apply_soon(self.coordinator, "emhass_apply_battery_gate")


class LoadSwitch(EmhassLoadEntity, SwitchEntity, RestoreEntity):
    """One boolean setting of one deferrable load."""

    entity_description: LoadSwitchDescription

    def __init__(
        self,
        coordinator: EmhassCoordinator,
        load: DeferrableRuntime,
        description: LoadSwitchDescription,
    ) -> None:
        super().__init__(coordinator, load, description.key)
        self.entity_description = description

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Only a genuine on/off restores. An unknown/unavailable last state
        # would otherwise read as "off" and silently flip every switch whose
        # default is on -- turning a load off, or turning a semi-continuous
        # load into a variable-power one, on the first restart after adding it.
        if (last := await self.async_get_last_state()) is not None and last.state in (
            STATE_ON,
            STATE_OFF,
        ):
            if self.entity_description.key == "requested" and (
                self.load.is_sequence or self.load.sequence_cycle_active
            ):
                if not self.load._sequence_restored:
                    self.load.requested = last.state == STATE_ON
            else:
                self.entity_description.set_fn(self.load, last.state == STATE_ON)
            # After set_fn, which for a request installs a fresh anchor that
            # the restored one must overwrite.
            if (restore_fn := self.entity_description.restore_fn) is not None:
                restore_fn(self.load, dict(last.attributes))

    @property
    def available(self) -> bool:
        if self.load.is_sequence and self.entity_description.key in {
            "semi_continuous",
            "single_constant",
        }:
            return False
        if (available_fn := self.entity_description.available_fn) is None:
            return super().available
        return super().available and available_fn(self.load)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (attrs_fn := self.entity_description.attrs_fn) is None:
            return None
        return attrs_fn(self.load)

    @property
    def is_on(self) -> bool:
        return self.entity_description.get_fn(self.load)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)

    async def _set(self, value: bool) -> None:
        # Automations resend the same state every minute. Re-applying it would
        # re-anchor a running request (wiping its progress) and queue a solve.
        # Requested off still cancels a Run-now sequence, which runs unrequested.
        cancels_sequence = (
            not value
            and self.entity_description.key == "requested"
            and (self.load.sequence_start_pending or self.load.sequence_cycle_active)
        )
        if value == self.is_on and not cancels_sequence:
            return
        was_enabled = self.load.enabled
        self.entity_description.set_fn(self.load, value)
        if self.entity_description.invalidates_battery_lockout:
            self.load.invalidate_battery_lockout()
        self.load.notify()
        # Disabling must remove the load from the current plan. Other edits
        # while off can wait for the refresh requested when it is re-enabled.
        if was_enabled or self.load.enabled:
            await self.coordinator.async_request_settings_refresh()
