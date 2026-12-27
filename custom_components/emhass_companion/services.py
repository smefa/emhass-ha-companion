"""Integration services."""

from __future__ import annotations

from datetime import timedelta
import logging
from pathlib import Path
from typing import Any

from homeassistant.core import (
    Context,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
import voluptuous as vol

from . import battery_reserve, snow_cover
from .const import (
    ACTION_DAYAHEAD,
    ACTION_MPC,
    CONF_START_CONTROL_OFF,
    DOMAIN,
    PROFILE_KIND_NETWORK,
)
from .hot_water_plan import async_set_plan
from .models import row_zero_start
from .network_calendar import HolidayCache, NetworkCalendar, NetworkCalendarError
from .profiles import ProfileError, async_resolve_series, resolve_network, resolve_settings
from .profiles.schema import humanize_error
from .typical_load import typical_day_records

_LOGGER = logging.getLogger(__name__)

SERVICE_RUN_DAYAHEAD = "run_dayahead"
SERVICE_RUN_MPC = "run_mpc"
SERVICE_TRAIN_LOAD_FORECASTER = "train_load_forecaster"
SERVICE_EXPORT_SETTINGS = "export_settings"
SERVICE_TEST_PROFILE = "test_profile"
SERVICE_TYPICAL_LOAD_FORECAST = "typical_load_forecast"
SERVICE_SET_HOT_WATER_PLAN = "set_hot_water_plan"
SERVICE_SET_SNOW_COVER = "set_snow_cover"
SERVICE_SET_BATTERY_RESERVE = "set_battery_reserve"
SERVICE_CLEAR_BATTERY_RESERVE = "clear_battery_reserve"
SERVICE_SET_ADVANCED_OPTIONS = "set_advanced_options"

SET_ADVANCED_OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_START_CONTROL_OFF): cv.boolean,
    }
)

TEST_PROFILE_SCHEMA = vol.Schema(
    {
        vol.Required("profile"): str,
        vol.Optional("options", default=dict): dict,
        vol.Optional("limit", default=10): vol.All(int, vol.Range(min=1, max=500)),
    }
)

SET_SNOW_COVER_SCHEMA = vol.Schema({vol.Required("mode"): vol.In(snow_cover.MODES)})

SET_BATTERY_RESERVE_SCHEMA = vol.Schema(
    {
        vol.Required("target_soc"): vol.All(vol.Coerce(float), vol.Range(min=1, max=100)),
        vol.Optional("start_time"): cv.datetime,
        vol.Required("end_time"): cv.datetime,
        vol.Optional("reason", default=""): cv.string,
    }
)

TYPICAL_LOAD_FORECAST_SCHEMA = vol.Schema(
    {
        vol.Required("day"): cv.date,
        vol.Required("average_w"): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }
)


async def async_require_admin(hass: HomeAssistant, context: Context | None) -> None:
    """Reject a non-admin caller of a diagnostic or configuration-writing action.

    ``context.user_id`` is None for anything Home Assistant itself triggered --
    an automation, a script, another integration -- and those stay allowed;
    only a real, non-admin user is turned away.
    """
    if context is None or context.user_id is None:
        return
    user = await hass.auth.async_get_user(context.user_id)
    if user is not None and not user.is_admin:
        raise Unauthorized(context=context)


async def _require_admin(hass: HomeAssistant, call: ServiceCall) -> None:
    await async_require_admin(hass, call.context)


def _coordinator(hass: HomeAssistant):
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError("EMHASS Companion is not set up")
    return entries[0].runtime_data.coordinator


@callback
def async_register_services(hass: HomeAssistant) -> None:
    """Register services once, shared across entries."""
    if hass.services.has_service(DOMAIN, SERVICE_RUN_DAYAHEAD):
        return

    async def _run_dayahead(call: ServiceCall) -> None:
        await _coordinator(hass).async_run(ACTION_DAYAHEAD)

    async def _run_mpc(call: ServiceCall) -> None:
        await _coordinator(hass).async_run(ACTION_MPC)

    async def _train_load_forecaster(call: ServiceCall) -> None:
        coordinator = _coordinator(hass)
        if not coordinator.uses_mlforecaster:
            raise ServiceValidationError(
                "The load forecast method is not the machine-learning forecaster"
            )
        await coordinator.async_run_forecast_fit()

    async def _export_settings(call: ServiceCall) -> None:
        # Overwrites EMHASS's saved configuration, so not open to non-admin users.
        await _require_admin(hass, call)
        await _coordinator(hass).async_export_settings()

    async def _set_snow_cover(call: ServiceCall) -> None:
        coordinator = _coordinator(hass)
        mode = call.data["mode"]
        if mode == snow_cover.MODE_COVERED and not coordinator.config.pv.key:
            # EMHASS makes its own solar forecast then; nothing here can scale it.
            raise ServiceValidationError(
                "No solar forecast source is set, so there is no forecast to reduce"
            )
        await coordinator.async_set_snow_cover_mode(mode)

    async def _set_hot_water_plan(call: ServiceCall) -> None:
        # Resolve a device through its integration identifier, across all
        # loaded entries, rather than assuming the first entry owns the tank.
        from homeassistant.helpers import device_registry as dr

        device = dr.async_get(hass).async_get(call.data["device_id"])
        if device is not None:
            for entry in hass.config_entries.async_loaded_entries(DOMAIN):
                for load in entry.runtime_data.loads.all():
                    if (DOMAIN, f"{entry.entry_id}_{load.subentry_id}") in device.identifiers:
                        try:
                            await async_set_plan(
                                entry.runtime_data.coordinator, load, call.data["periods"]
                            )
                        except ValueError as err:
                            raise ServiceValidationError(str(err)) from err
                        return
        raise ServiceValidationError("Select a hot-water tank device")

    async def _test_profile(call: ServiceCall) -> ServiceResponse:
        """Resolve a profile and return what it produced.

        A YAML profile that silently yields nothing is far harder to debug than
        a Python one that raises. This turns "my prices are wrong" into a single
        call that shows exactly which records came back.

        Admin-only, unlike the run actions: the response renders the profile's
        ``emhass:`` block, which for a user profile is where a forecast API key
        lives. Home Assistant does not restrict action calls by user, so the
        check has to be here. A call with no user (an automation, a script,
        anything internal) keeps working.
        """
        await _require_admin(hass, call)

        coordinator = _coordinator(hass)
        key = call.data["profile"]

        if (profile := coordinator.profiles.get(key)) is None:
            available = ", ".join(sorted(coordinator.profiles)) or "(none loaded)"
            raise ServiceValidationError(f"Unknown profile '{key}'. Available: {available}")

        options: dict[str, Any] = dict(call.data["options"])
        if options:
            # Caller-supplied options are rendered into the profile's own
            # templates, so they are held to the schema the config flow would
            # have shown rather than accepted as an arbitrary mapping -- with
            # the Solcast profile, an unchecked ``entities`` list is a way to
            # read the attributes of any entity by name.
            try:
                options = vol.Schema(profile.selector_schema())(options)
            except vol.Invalid as err:
                raise ServiceValidationError(
                    f"Invalid options for profile '{key}': {humanize_error(err)}"
                ) from err
        else:
            # Fall back to whatever this profile is configured with, so the
            # common case needs no arguments at all. Not re-validated: these
            # came from the config flow, and a profile whose options have since
            # changed shape should still be diagnosable.
            for selection in (
                coordinator.config.price,
                coordinator.config.pv,
                coordinator.config.load,
                coordinator.config.temperature,
                coordinator.config.inverter,
            ):
                if selection.key == key:
                    options = dict(selection.options)
                    break

        result: dict[str, Any] = {
            "profile": key,
            "name": profile.name,
            "kind": profile.kind,
            # Filename only: which file this is remains obvious, without
            # handing out the layout of the config directory.
            "file": Path(profile.path).name,
            "is_builtin": profile.is_builtin,
            "options_used": options,
        }

        if profile.kind == PROFILE_KIND_NETWORK:
            # A network profile fetches nothing and delegates nothing to
            # EMHASS -- it has no ``emhass:`` settings worth reporting and no
            # series to resolve, so the generic branches below (written for
            # every other kind) would report "contributes nothing" for a
            # profile that in fact defines bands and a demand charge. The
            # useful diagnostic here is what actually matches *now*.
            try:
                resolved = resolve_network(hass, profile, options)
                calendar = NetworkCalendar.from_resolved(resolved)
            except (ProfileError, NetworkCalendarError) as err:
                result["error"] = str(err)
                return result
            now = dt_util.utcnow()
            holidays = HolidayCache()
            if entity_id := next(iter(calendar.holiday_entities()), None):
                await holidays.async_ensure(hass, entity_id, {dt_util.as_local(now).date()})
            band = calendar.current_band(now, holidays)
            result.update(
                {
                    "bands": [b.name for b in calendar.bands],
                    "current_band": band.name if band else None,
                    "current_adjustment": (
                        {"multiplier": band.buy.multiplier, "adder": band.buy.adder}
                        if band
                        else None
                    ),
                    "has_demand_charge": calendar.demand_charge is not None,
                }
            )
            return result

        try:
            settings = resolve_settings(hass, profile, options)
        except Exception as err:  # noqa: BLE001 - a template can raise anything;
            # this action exists to diagnose broken profiles, so the failure is
            # returned in the response rather than raised out of the service.
            result["settings_error"] = str(err)
        else:
            result["emhass_settings"] = settings

        if not profile.produces_series:
            result["series"] = None
            result["note"] = (
                "This profile contributes EMHASS settings and does not fetch a series of its own."
            )
            return result

        try:
            series = await async_resolve_series(hass, profile, options)
        except ProfileError as err:
            result["error"] = str(err)
            return result

        limit = call.data["limit"]
        result.update(
            {
                "count": len(series),
                "unit": profile.unit,
                "start": dt_util.as_local(series.start).isoformat() if series else None,
                "end": dt_util.as_local(series.end).isoformat() if series else None,
                "step_minutes": (step.total_seconds() / 60 if (step := series.step()) else None),
                "series": [
                    {
                        "time": dt_util.as_local(point.time).isoformat(),
                        "value": point.value,
                    }
                    for point in list(series)[:limit]
                ],
                "truncated": len(series) > limit,
            }
        )
        return result

    async def _typical_load_forecast(call: ServiceCall) -> ServiceResponse:
        """Back the "Typical household" load profile's ``source: service`` block.

        Kept as a service rather than a fourth engine source type: the engine
        deliberately offers only attributes/service/template, and a service is
        the existing, sanctioned way for a profile to fetch code-computed
        records -- this one is just backed by our own domain instead of a
        third-party integration's.
        """
        records = await hass.async_add_executor_job(
            typical_day_records, call.data["day"], call.data["average_w"]
        )
        return {"forecast": records}

    async def _set_battery_reserve(call: ServiceCall) -> None:
        coordinator = _coordinator(hass)
        basis = coordinator.reserve_basis()
        if basis is None:
            raise ServiceValidationError("No battery is configured")
        target_soc = float(call.data["target_soc"])
        soc_min_pct = round(basis.soc_min * 100.0, 1)
        soc_max_pct = round(basis.soc_max * 100.0, 1)
        if not soc_min_pct < target_soc <= soc_max_pct:
            raise ServiceValidationError(
                f"target_soc ({target_soc:g}%) must be above the configured battery "
                f"minimum ({soc_min_pct:g}%) and at most {soc_max_pct:g}%"
            )
        now = dt_util.utcnow()
        raw_start = call.data.get("start_time") or now
        end_time = call.data["end_time"]
        step = timedelta(minutes=coordinator.config.time_step_minutes)
        current_soc = basis.current_soc
        start_time = battery_reserve.lead_in_start_time(
            raw_start,
            end_time,
            step=step,
            row_zero=row_zero_start(now, step, coordinator.row_zero_mode),
            current_soc=current_soc,
            target_soc_pct=target_soc,
            hours_to_charge=basis.hours_to_charge(target_soc / 100.0),
            charge_efficiency=basis.charge_efficiency,
        )
        if start_time != battery_reserve._ensure_utc(raw_start):
            _LOGGER.info(
                "Shifted battery reserve start to %s to allow charging from %.0f%% to %.0f%%",
                start_time.isoformat(),
                (current_soc or 0.0) * 100.0,
                target_soc,
            )
        try:
            reserve = battery_reserve.BatteryReserve(
                target_soc_pct=target_soc,
                start_at=start_time,
                end_at=end_time,
                reason=call.data.get("reason", ""),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        if reserve.is_expired(now):
            raise ServiceValidationError("end_time must be in the future")
        await coordinator.async_set_battery_reserve(reserve)

    async def _clear_battery_reserve(call: ServiceCall) -> None:
        await _coordinator(hass).async_clear_battery_reserve()

    async def _set_advanced_options(call: ServiceCall) -> ServiceResponse:
        """Persist expert-only options that are intentionally kept out of the UI."""
        await _require_admin(hass, call)
        entry = _coordinator(hass).config_entry
        options = dict(entry.options)
        changed = False

        if CONF_START_CONTROL_OFF in call.data:
            value = bool(call.data[CONF_START_CONTROL_OFF])
            if value:
                if options.get(CONF_START_CONTROL_OFF) is not True:
                    options[CONF_START_CONTROL_OFF] = True
                    changed = True
            elif CONF_START_CONTROL_OFF in options:
                options.pop(CONF_START_CONTROL_OFF, None)
                changed = True

        if changed:
            hass.config_entries.async_update_entry(entry, options=options)

        return {
            CONF_START_CONTROL_OFF: bool(entry.options.get(CONF_START_CONTROL_OFF, False)),
        }

    hass.services.async_register(DOMAIN, SERVICE_RUN_DAYAHEAD, _run_dayahead)
    hass.services.async_register(DOMAIN, SERVICE_RUN_MPC, _run_mpc)
    hass.services.async_register(DOMAIN, SERVICE_TRAIN_LOAD_FORECASTER, _train_load_forecaster)
    hass.services.async_register(DOMAIN, SERVICE_EXPORT_SETTINGS, _export_settings)
    hass.services.async_register(
        DOMAIN, SERVICE_SET_SNOW_COVER, _set_snow_cover, schema=SET_SNOW_COVER_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_BATTERY_RESERVE,
        _set_battery_reserve,
        schema=SET_BATTERY_RESERVE_SCHEMA,
    )
    hass.services.async_register(DOMAIN, SERVICE_CLEAR_BATTERY_RESERVE, _clear_battery_reserve)
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_HOT_WATER_PLAN,
        _set_hot_water_plan,
        schema=vol.Schema({vol.Required("device_id"): str, vol.Required("periods"): list}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TEST_PROFILE,
        _test_profile,
        schema=TEST_PROFILE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TYPICAL_LOAD_FORECAST,
        _typical_load_forecast,
        schema=TYPICAL_LOAD_FORECAST_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_ADVANCED_OPTIONS,
        _set_advanced_options,
        schema=SET_ADVANCED_OPTIONS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


@callback
def async_unregister_services(hass: HomeAssistant) -> None:
    for service in (
        SERVICE_RUN_DAYAHEAD,
        SERVICE_RUN_MPC,
        SERVICE_TRAIN_LOAD_FORECASTER,
        SERVICE_EXPORT_SETTINGS,
        SERVICE_TEST_PROFILE,
        SERVICE_TYPICAL_LOAD_FORECAST,
        SERVICE_SET_HOT_WATER_PLAN,
        SERVICE_SET_SNOW_COVER,
        SERVICE_SET_BATTERY_RESERVE,
        SERVICE_CLEAR_BATTERY_RESERVE,
        SERVICE_SET_ADVANCED_OPTIONS,
    ):
        hass.services.async_remove(DOMAIN, service)
