"""Resolve a profile document into concrete values.

The engine is deliberately small. It knows how to read attributes, call a
service, and render a template -- and how to map the resulting records onto a
:class:`~..models.Series`. It knows nothing about Nordpool, Solcast, or any
other specific integration; that knowledge lives in the profile documents.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
import math
from typing import Any, Final

from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import TemplateError
from homeassistant.helpers import template as template_helper
from homeassistant.util import dt as dt_util

from ..const import (
    ACTION_CURTAIL,
    ACTION_UNCURTAIL,
    MODE_FORCE_CHARGE,
    MODE_FORCE_DISCHARGE,
    PERCENT_UNITS,
    POWER_UNIT_KW,
    POWER_UNIT_PERCENT,
    SOURCE_TYPE_ATTRIBUTES,
    SOURCE_TYPE_SERVICE,
    SOURCE_TYPE_TEMPLATE,
    STEP_OVERRIDE_STOP,
)
from ..models import Point, Series, SeriesError, parse_utc
from .schema import Profile, ProfileError
from .tou import empty_tou_schedule

_LOGGER = logging.getLogger(__name__)

STEP_META_KEYS: Final = frozenset(
    {
        "id",
        "continue_on_error",
        "skip_if_unchanged",
        "override",
        "min_remaining_s",
        "clamp_duration_to_slot",
    }
)
_TOGGLE_SERVICES: Final = frozenset(
    {"switch.turn_on", "switch.turn_off", "homeassistant.turn_on", "homeassistant.turn_off"}
)


class StepExecutionError(ProfileError):
    """One or more steps failed while executing with continue_on_error."""

    def __init__(
        self,
        message: str,
        *,
        executed: list[dict[str, Any]],
        errors: list[str],
    ) -> None:
        super().__init__(message)
        self.executed = executed
        self.errors = errors


@dataclass(slots=True)
class ResolvedSeries:
    """A resolved series together with real-vs-forecast boundary metadata."""

    series: Series
    real_end: datetime | None = None
    has_forecast: bool = False
    data_status: str | None = None
    data_updated: datetime | None = None


def render(hass: HomeAssistant, value: Any, variables: dict[str, Any]) -> Any:
    """Recursively render templates inside a profile fragment.

    Non-string leaves pass through untouched, so numbers stay numbers rather
    than being stringified on the way to EMHASS.
    """
    if isinstance(value, str):
        if "{{" not in value and "{%" not in value:
            return value
        try:
            return template_helper.Template(value, hass).async_render(variables, parse_result=True)
        except TemplateError as err:
            # HA wraps both a syntax error and a render-time error (an
            # undefined variable, a bad filter) in this one exception type, so
            # catching it here is enough to cover every render() call site.
            # Left uncaught, a malformed profile -- most likely one the user
            # wrote themselves -- would blow up test_profile, the diagnostic
            # service that exists specifically to surface a broken profile
            # cleanly, with an unrelated traceback instead of an answer.
            raise ProfileError(f"Template error in {value!r}: {err}") from err
    if isinstance(value, dict):
        return {key: render(hass, item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [render(hass, item, variables) for item in value]
    return value


def _variables(profile: Profile, options: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"options": options, "profile": profile.key, **extra}


async def async_resolve_series(
    hass: HomeAssistant,
    profile: Profile,
    options: dict[str, Any],
) -> Series:
    """Resolve a source profile into a time series."""
    resolved = await async_resolve_series_with_meta(hass, profile, options)
    return resolved.series


async def async_resolve_series_with_meta(
    hass: HomeAssistant,
    profile: Profile,
    options: dict[str, Any],
) -> ResolvedSeries:
    """Resolve a source profile into a time series plus forecast boundary metadata."""
    source = profile.source
    if source is None:
        return ResolvedSeries(series=Series.empty())

    variables = _variables(profile, options)
    source_type = source["type"]
    # The field mapping is rendered too, so a profile can expose the choice of
    # field as a user option -- Solcast's P10/P50/P90 estimates, for instance,
    # differ only in which key is read.
    series_map = render(hass, profile.series_map, variables)

    if source_type == SOURCE_TYPE_ATTRIBUTES:
        if source.get("forecast_attributes"):
            real_records, forecast_records, data_status, data_updated = (
                _read_attributes_with_forecast(hass, source, variables)
            )
            real_series = _map_records(real_records, series_map)
            forecast_series = _map_records(forecast_records, series_map)
            # Real prices win on any timestamp overlap (Series keeps the later entry).
            merged = Series.concat((forecast_series, real_series))
            return ResolvedSeries(
                series=merged,
                real_end=real_series.end if real_series else None,
                has_forecast=bool(forecast_series),
                data_status=data_status,
                data_updated=data_updated,
            )
        records = _read_attributes(hass, source, variables)
    elif source_type == SOURCE_TYPE_SERVICE:
        records = await _call_service(hass, source, variables)
    elif source_type == SOURCE_TYPE_TEMPLATE:
        records = _render_template_records(hass, source, variables)
    else:  # pragma: no cover - schema restricts the set
        raise ProfileError(f"Unknown source type: {source_type}")

    series = _map_records(records, series_map)
    return ResolvedSeries(series=series, real_end=series.end if series else None)


# --- source types ------------------------------------------------------------


def _read_attributes(
    hass: HomeAssistant, source: dict[str, Any], variables: dict[str, Any]
) -> list[dict[str, Any]]:
    """Read one or more list-valued attributes from one or more entities."""
    resolved = render(hass, source["entity"], variables)
    entity_ids = resolved if isinstance(resolved, list) else [resolved]
    attributes = render(hass, source["attributes"], variables)

    records: list[dict[str, Any]] = []
    missing: list[str] = []
    found = 0
    for entity_id in entity_ids:
        if not entity_id:
            continue
        state = hass.states.get(entity_id)
        if state is None:
            missing.append(entity_id)
            continue
        found += 1
        for attribute in attributes:
            value = state.attributes.get(attribute)
            if value is None:
                # Routinely absent rather than broken: `raw_tomorrow` is empty
                # until the market publishes, typically early afternoon.
                _LOGGER.debug("Attribute %s missing on %s", attribute, entity_id)
                continue
            if not isinstance(value, list):
                raise ProfileError(
                    f"Attribute '{attribute}' on {entity_id} is "
                    f"{type(value).__name__}, expected a list"
                )
            records.extend(value)

    if missing:
        # A partially-missing selection shortens the series instead of
        # failing the whole run: an extra forecast-day sensor that is briefly
        # unavailable must not cost the optimisation. Short coverage has its
        # own safety net -- build_payload warns whenever a series stops
        # before the horizon. Only a selection where *nothing* resolves is a
        # configuration error worth stopping for.
        if not found:
            raise ProfileError(f"Entity not found: {', '.join(missing)}")
        _LOGGER.warning(
            "Entity not found: %s; continuing with the remaining sources",
            ", ".join(missing),
        )
    return records


def _read_attributes_with_forecast(
    hass: HomeAssistant, source: dict[str, Any], variables: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None, datetime | None]:
    """Read known and forecast attribute lists separately, plus optional freshness metadata."""
    resolved = render(hass, source["entity"], variables)
    entity_ids = resolved if isinstance(resolved, list) else [resolved]
    real_attrs = render(hass, source["attributes"], variables)
    forecast_attrs = render(hass, source["forecast_attributes"], variables)

    real_records: list[dict[str, Any]] = []
    forecast_records: list[dict[str, Any]] = []
    missing: list[str] = []
    found = 0
    data_status: str | None = None
    data_updated: datetime | None = None

    for entity_id in entity_ids:
        if not entity_id:
            continue
        state = hass.states.get(entity_id)
        if state is None:
            missing.append(entity_id)
            continue
        found += 1
        if data_status is None and isinstance(
            raw_status := state.attributes.get("data_status"), str
        ):
            data_status = raw_status
        if data_updated is None and (raw_updated := state.attributes.get("data_updated")):
            try:
                data_updated = parse_utc(raw_updated)
            except (SeriesError, ValueError, TypeError):
                _LOGGER.debug("Ignoring unparseable data_updated on %s: %r", entity_id, raw_updated)
        for attrs, target in ((real_attrs, real_records), (forecast_attrs, forecast_records)):
            for attribute in attrs:
                value = state.attributes.get(attribute)
                if value is None:
                    _LOGGER.debug("Attribute %s missing on %s", attribute, entity_id)
                    continue
                if not isinstance(value, list):
                    raise ProfileError(
                        f"Attribute '{attribute}' on {entity_id} is "
                        f"{type(value).__name__}, expected a list"
                    )
                target.extend(value)

    if missing:
        if not found:
            raise ProfileError(f"Entity not found: {', '.join(missing)}")
        _LOGGER.warning(
            "Entity not found: %s; continuing with the remaining sources",
            ", ".join(missing),
        )
    return real_records, forecast_records, data_status, data_updated


def _is_time_value_map(value: Any) -> bool:
    """Whether *value* is a non-empty ``{timestamp: number-or-None}`` mapping.

    Kept narrow on purpose: a response path that lands on any other mapping
    is almost certainly a path stopping one level short, and is still reported.
    """
    return (
        isinstance(value, dict)
        and bool(value)
        and all(isinstance(key, str) for key in value)
        and all(
            item is None or (isinstance(item, int | float) and not isinstance(item, bool))
            for item in value.values()
        )
    )


async def _call_service(
    hass: HomeAssistant, source: dict[str, Any], variables: dict[str, Any]
) -> list[dict[str, Any]]:
    """Call a service that returns response data, once per requested day."""
    domain, _, service = str(source["service"]).partition(".")
    if not domain or not service:
        raise ProfileError(f"Invalid service name: {source['service']!r}")

    day_offsets: list[int] = source.get("for_days") or [0]
    today: date = dt_util.now().date()

    records: list[dict[str, Any]] = []
    for offset in day_offsets:
        day = today + timedelta(days=offset)
        scoped = {**variables, "day": day.isoformat(), "day_offset": offset}
        data = render(hass, source.get("data") or {}, scoped)

        try:
            response = await hass.services.async_call(
                domain, service, data, blocking=True, return_response=True
            )
        except Exception as err:
            # Tomorrow's data legitimately does not exist for most of the day;
            # a hard failure here would take down an otherwise fine run.
            if offset > 0:
                _LOGGER.debug(
                    "Service %s.%s returned no data for %s: %s",
                    domain,
                    service,
                    day,
                    err,
                )
                continue
            raise ProfileError(f"Service {domain}.{service} failed for {day}: {err}") from err

        extracted = _dig(response, render(hass, source.get("response_path"), scoped))
        if extracted is None:
            continue
        if _is_time_value_map(extracted):
            # Some actions (forecast_solar.get_forecast) answer with a flat
            # {timestamp: value} map rather than a list of records.
            extracted = [{"time": key, "value": value} for key, value in extracted.items()]
        if not isinstance(extracted, list):
            raise ProfileError(
                f"Service {domain}.{service} response path yielded "
                f"{type(extracted).__name__}, expected a list"
            )
        records.extend(extracted)
    return records


def _render_template_records(
    hass: HomeAssistant, source: dict[str, Any], variables: dict[str, Any]
) -> list[dict[str, Any]]:
    """Render the escape-hatch template, which must produce a list of records."""
    result = render(hass, source["value"], variables)
    if isinstance(result, str):
        raise ProfileError(
            "template source rendered to a string; it must produce a list of "
            "records (append `| tojson` if you are building one manually)"
        )
    if not isinstance(result, list):
        raise ProfileError(f"template source rendered to {type(result).__name__}, expected a list")
    return result


# --- mapping -----------------------------------------------------------------


def _map_records(records: list[Any], series_map: dict[str, Any] | None) -> Series:
    """Map raw records onto a Series using the profile's field mapping."""
    mapping = series_map or {}
    time_key = mapping.get("time", "time")
    value_key = mapping.get("value", "value")
    scale = float(mapping.get("scale", 1.0))
    offset = float(mapping.get("offset", 0.0))

    points: list[Point] = []
    skipped = 0
    for record in records:
        if not isinstance(record, dict):
            raise ProfileError(f"Expected record mappings, got {type(record).__name__}")
        if time_key not in record:
            raise ProfileError(
                f"Record has no '{time_key}' field; available fields: "
                f"{', '.join(sorted(map(str, record))) or '(none)'}"
            )
        raw_value = record.get(value_key)
        if raw_value is None:
            # A genuine gap (a missing settlement period) rather than a
            # misconfiguration; dropping it lets EMHASS interpolate.
            skipped += 1
            continue
        try:
            numeric = float(raw_value)
        except (TypeError, ValueError):
            raise ProfileError(f"Field '{value_key}' is not numeric: {raw_value!r}") from None
        points.append(Point(parse_utc(record[time_key]), numeric * scale + offset))

    if skipped:
        _LOGGER.debug("Skipped %d record(s) with no value", skipped)
    return Series(points)


def _dig(data: Any, path: str | None) -> Any:
    """Follow a dotted path into a service response."""
    if not path:
        return data
    current = data
    parts = str(path).split(".")
    index = 0
    while index < len(parts):
        if not isinstance(current, dict):
            raise ProfileError(
                f"Response path '{path}' expected a mapping, got {type(current).__name__}"
            )
        # Keys can contain dots themselves (entity ids such as ``weather.home``),
        # so take the shortest run of parts that names a key.
        for end in range(index + 1, len(parts) + 1):
            key = ".".join(parts[index:end])
            if key in current:
                current = current[key]
                index = end
                break
        else:
            available = ", ".join(sorted(map(str, current))) or "(empty)"
            raise ProfileError(f"Response path '{path}' not found; available keys: {available}")
    return current


# --- settings ----------------------------------------------------------------


def resolve_settings(
    hass: HomeAssistant, profile: Profile, options: dict[str, Any]
) -> dict[str, Any]:
    """Render the EMHASS settings a profile contributes to the payload."""
    return render(
        hass,
        profile.emhass_settings,
        _variables(profile, options, recorder_keep_days=recorder_keep_days(hass)),
    )


def recorder_keep_days(hass: HomeAssistant) -> int | None:
    """The recorder's ``purge_keep_days``, or None without a running recorder.

    Lets a profile size a history window to what Home Assistant actually keeps.
    """
    try:
        keep_days = get_instance(hass).keep_days
    except (KeyError, RuntimeError, AttributeError):
        return None
    return keep_days if isinstance(keep_days, int) else None


def resolve_network(
    hass: HomeAssistant, profile: Profile, options: dict[str, Any]
) -> dict[str, Any]:
    """Render a network profile's calendar/band/demand-charge blocks.

    The whole document is rendered in one pass, the same way ``resolve_settings``
    renders ``emhass:`` -- so a rate change is a template referencing ``options``,
    never a reason to touch the YAML. ``network_calendar.NetworkCalendar`` is what
    turns the rendered, still-loosely-typed result into something that can
    actually be matched against a timestamp; this function only ever renders.
    """
    variables = _variables(profile, options)
    energy_bands = render(hass, profile.energy_bands, variables)
    if profile.energy_bands_template:
        generated = render(hass, profile.energy_bands_template, variables)
        if not isinstance(generated, list) or not all(isinstance(band, dict) for band in generated):
            raise ProfileError(
                f"Profile '{profile.key}' energy_bands_template must render to a list of mappings"
            )
        energy_bands = [*generated, *energy_bands]
    return {
        "calendar": render(hass, profile.calendar, variables),
        "energy_bands": energy_bands,
        "demand_charge": render(hass, profile.demand_charge, variables),
        "demand_charges": render(hass, profile.demand_charges, variables),
        "capacity_limit": render(hass, profile.capacity_limit, variables),
        "flat_demand_charge": render(hass, profile.flat_demand_charge, variables),
    }


# --- inverter actions --------------------------------------------------------


def _rated_power_w(hass: HomeAssistant, profile: Profile, options: dict[str, Any]) -> float:
    """The inverter's rating, needed to express a setpoint as a percentage."""
    control = profile.control
    raw = render(hass, control.get("rated_power_w"), _variables(profile, options))
    try:
        rated = float(raw)
    except (TypeError, ValueError):
        raise ProfileError(
            f"Profile '{profile.key}' has power_unit '{control['power_unit']}' but "
            f"rated_power_w resolved to {raw!r}, which is not a number"
        ) from None
    if rated <= 0:
        raise ProfileError(
            f"Profile '{profile.key}' resolved rated_power_w to {rated}; a "
            "percentage of zero rated power is meaningless"
        )
    return rated


def convert_power(
    hass: HomeAssistant,
    profile: Profile,
    options: dict[str, Any],
    action: str,
    power_w: float,
    *,
    ceiling_w: float | None = None,
) -> float:
    """Turn EMHASS's signed watts into the number this profile's action writes.

    This lives in the engine rather than in every profile's templates on
    purpose. A profile author hand-rolling ``{{ power_w / rated * 10000 }}`` is
    how a hundred-fold error reaches somebody's battery, and the unit is
    something the hardware has rather than something the author should compute.

    EMHASS's convention on the way in is positive = discharge.

    ``ceiling_w`` is a hard limit on a charge or a discharge, in watts, for the
    phase guard: applied *after* the boost, and with the final rounding taken
    towards zero instead of to the nearest step, so the number written can
    never ask for more than the guard allowed. A 2550 W cap on a 100 W step is
    2500, not 2600.
    """
    control = profile.control
    magnitude = abs(float(power_w))
    capped = ceiling_w is not None and action in (MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE)

    # Charging loses something between the meter and the cells; a profile can
    # ask for proportionally more so that what arrives matches the plan.
    if action == MODE_FORCE_CHARGE:
        magnitude *= float(control["charge_boost"])
    if capped:
        magnitude = min(magnitude, max(float(ceiling_w), 0.0))

    if control["signed"]:
        if action == MODE_FORCE_CHARGE:
            value = -magnitude
        elif action == MODE_FORCE_DISCHARGE:
            value = magnitude
        else:
            value = 0.0
        if control["invert_sign"]:
            value = -value
    else:
        # Direction is carried by a mode select or by which service is called,
        # so the number is a magnitude and a negative one would be rejected.
        value = magnitude

    unit = control["power_unit"]
    if unit == POWER_UNIT_KW:
        value /= 1000.0
    elif unit in PERCENT_UNITS:
        rated = _rated_power_w(hass, profile, options)
        span = 100.0 if unit == POWER_UNIT_PERCENT else 10000.0
        value = value / rated * span
        # Asking for more than the inverter is rated for is a rejected write at
        # best; clamping keeps a plan that overshoots from failing outright.
        value = max(-span, min(span, value))

    step = float(profile.control_for(options)["round_to"])
    if step > 0 and capped:
        # The epsilon keeps 2500.0000001 W on a 100 W step from flooring to
        # 2400 -- float noise from the unit conversion, not real headroom.
        value = math.copysign(math.floor(abs(value) / step + 1e-9) * step, value)
    elif step > 0:
        value = round(value / step) * step
    if unit in PERCENT_UNITS:
        value = max(-span, min(span, value))
    return int(value) if step >= 1 and value == int(value) else value


def convert_curtail_power(
    hass: HomeAssistant,
    profile: Profile,
    options: dict[str, Any],
    curtail_w: float,
) -> float:
    """Turn a curtailment target in watts into this profile's curtail_unit.

    Mirrors convert_power's unit handling. No sign or charge_boost, though --
    a curtailment target is always a plain non-negative magnitude, never a
    direction.
    """
    control = profile.control
    magnitude = abs(float(curtail_w))

    unit = control["curtail_unit"]
    if unit == POWER_UNIT_KW:
        magnitude /= 1000.0
    elif unit in PERCENT_UNITS:
        rated = _rated_power_w(hass, profile, options)
        span = 100.0 if unit == POWER_UNIT_PERCENT else 10000.0
        magnitude = magnitude / rated * span
        magnitude = max(0.0, min(span, magnitude))

    step = float(profile.control_for(options)["round_to"])
    if step > 0:
        magnitude = round(magnitude / step) * step
    return int(magnitude) if step >= 1 and magnitude == int(magnitude) else magnitude


def action_variables(
    hass: HomeAssistant,
    profile: Profile,
    options: dict[str, Any],
    action: str,
    *,
    power_w: float = 0.0,
    curtail_w: float = 0.0,
    ceiling_w: float | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """The template scope one inverter action is rendered against."""
    control = profile.control
    defaults: dict[str, Any] = {
        "decision": {
            "action": action,
            "intent": "plan",
            "handback": False,
            "power_w": round(float(power_w)),
            "reason": "",
            "phase_cut_w": 0,
            "phase_guard_active": ceiling_w is not None,
        },
        "slot": {
            "start": None,
            "end": None,
            "duration_s": 0,
            "step_minutes": 0,
            "remaining_s": 0,
            "remaining_min_floor": 0,
            "remaining_min_ceil": 0,
        },
        "health": {
            "plan_usable": False,
            "plan_stale": False,
            "plan_degraded": False,
            "blind_sources": [],
            "control_enabled": False,
            "system_mode": "auto",
            "optim_status": None,
        },
        "plan": None,
        "last_applied": {
            "action": None,
            "power_w": 0,
            "handback": False,
            "at": None,
            "age_s": None,
            "override_active": False,
            "steps_by_id": {},
        },
    }
    if control.get("tou"):
        defaults["tou"] = empty_tou_schedule()
    return {
        "action": action,
        # Ready to write: converted to this profile's unit, signed if the
        # hardware wants a signed value, boosted and rounded. Use this one.
        "power": convert_power(hass, profile, options, action, power_w, ceiling_w=ceiling_w),
        # The raw plan value, EMHASS's convention, always watts and always
        # signed. For anything the conversion above cannot express.
        "power_w": round(float(power_w)),
        "magnitude_w": round(abs(float(power_w))),
        # How long to ask for, when the command carries its own lifetime.
        "duration_min": control["duration_min"],
        # Ready to write, converted to curtail_unit -- only for the actions it
        # means anything to. Computed unconditionally otherwise is how a
        # curtailment profile's rated_power_w template failing would break
        # rendering force_charge/force_discharge too.
        "curtail_w": (
            convert_curtail_power(hass, profile, options, curtail_w)
            if action in (ACTION_CURTAIL, ACTION_UNCURTAIL)
            else 0
        ),
        # Companion's "Block battery export to grid" setting, sent to EMHASS as
        # set_nodischarge_to_grid. A profile can use it to make a discharge
        # follow the house load instead of forcing a fixed power out.
        "no_discharge_to_grid": False,
        **defaults,
        **extra,
    }


def _is_truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0", "no", "off", "none")
    return bool(value)


def _coerce_min_remaining_s(raw: Any, action: str) -> float:
    if isinstance(raw, bool):
        raise ProfileError(f"Action '{action}' min_remaining_s must be a number, got bool")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ProfileError(
            f"Action '{action}' min_remaining_s resolved to {raw!r}, which is not a number"
        ) from None
    if not math.isfinite(value) or value < 0:
        raise ProfileError(f"Action '{action}' min_remaining_s must be >= 0, got {value}")
    return value


def render_action(
    hass: HomeAssistant,
    profile: Profile,
    options: dict[str, Any],
    action: str,
    *,
    continue_on_error: bool = False,
    errors_out: list[str] | None = None,
    **variables: Any,
) -> list[dict[str, Any]]:
    """Render one inverter action into concrete service calls.

    Rendering is deliberately separate from executing. The dry-run mode needs
    to know exactly what *would* be called without calling it, and the only way
    to be sure of that is for both paths to produce the calls the same way.
    """
    steps = profile.action_steps(action)
    if steps is None:
        raise ProfileError(
            f"Profile '{profile.key}' has no '{action}' action; it defines: "
            f"{', '.join(sorted(profile.actions)) or '(none)'}"
        )
    scope = _variables(
        profile,
        options,
        **action_variables(hass, profile, options, action, **variables),
    )
    for var_name, var_expr in profile.action_vars(action).items():
        try:
            scope[var_name] = render(hass, var_expr, scope)
        except ProfileError as err:
            if not continue_on_error:
                raise
            if errors_out is not None:
                errors_out.append(f"var '{var_name}': {err}")
            _LOGGER.error(
                "Profile '%s' var '%s' failed for '%s': %s", profile.key, var_name, action, err
            )

    rendered_steps: list[dict[str, Any]] = []
    for step in steps:
        try:
            if "when" in step:
                when_val = render(hass, step["when"], scope)
                if not _is_truthy(when_val):
                    continue
            step_template = {key: item for key, item in step.items() if key != "when"}
            rendered = render(hass, step_template, scope)
            # Required targets must fail before any service runs. This lets a
            # profile add a mandatory actuator without silently skipping its write
            # for installations still using options saved by an older profile.
            if rendered.pop("required_target", False) and _is_blank(rendered.get("target")):
                raise ProfileError(
                    f"Profile '{profile.key}' requires target {step.get('target')!r} "
                    f"for '{action}'; reconfigure the inverter entity options"
                )
            if "min_remaining_s" in rendered and rendered["min_remaining_s"] is not None:
                rendered["min_remaining_s"] = _coerce_min_remaining_s(
                    rendered["min_remaining_s"], action
                )
            rendered_steps.append(rendered)
        except ProfileError as err:
            if not continue_on_error:
                raise
            if errors_out is not None:
                errors_out.append(f"{step.get('service', 'step')}: {err}")
            _LOGGER.error(
                "Profile '%s' step '%s' failed to render for '%s': %s",
                profile.key,
                step.get("service", "step"),
                action,
                err,
            )
    return rendered_steps


def _is_blank(value: Any) -> bool:
    """Whether a rendered fragment carries nothing at all.

    An unset profile option renders to an empty string, so this is how a step
    aimed at ``{{ options.idle_script }}`` looks when the user genuinely has no
    idle script -- which the profile's own notes invite.
    """
    if isinstance(value, dict):
        return all(_is_blank(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_is_blank(item) for item in value)
    return value is None or (isinstance(value, str) and not value.strip())


def step_is_skipped(step: dict[str, Any]) -> bool:
    """Whether executing this rendered step would be skipped, not sent.

    True for a step that aims somewhere, but whose aim renders to nothing. A
    step with no aim at all is not skipped -- a service that takes no target is
    a perfectly ordinary thing for a profile to call.
    """
    data = step.get("data") or {}
    target = step.get("target") or {}
    # Where the call is aimed: `target:`, or the older
    # `data: {entity_id: ...}` form a hand-written profile may still use.
    aim = target or ({"entity_id": data["entity_id"]} if "entity_id" in data else None)
    return aim is not None and _is_blank(aim)


def strip_step_metadata(step: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a rendered step without engine-only metadata keys."""
    return {key: value for key, value in step.items() if key not in STEP_META_KEYS}


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def normalize_steps(steps: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Return non-skipped rendered steps stripped of engine metadata for comparison."""
    return tuple(strip_step_metadata(step) for step in steps if not step_is_skipped(step))


def step_state_key(step: dict[str, Any]) -> str:
    """Stable key identifying the target state slot a step writes to."""
    service = str(step.get("service") or "")
    target = step.get("target") or {}
    data = step.get("data") or {}
    aim = target or ({"entity_id": data["entity_id"]} if "entity_id" in data else {})
    group = service.partition(".")[0] if service in _TOGGLE_SERVICES else service
    return f"{group}:{_canonical_json(aim)}"


def without_skipped_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The steps that would actually be sent, dropping unset-target ones."""
    return [step for step in steps if not step_is_skipped(step)]


def steps_are_noop(steps: list[dict[str, Any]]) -> bool:
    """Whether a rendered action makes no service call at all.

    Every step skipped (an unset optional target) means the action did nothing,
    so nobody may report it as applied. An empty list is not "all skipped": it
    is an action that was never rendered.
    """
    return bool(steps) and all(step_is_skipped(step) for step in steps)


async def async_execute_steps(
    hass: HomeAssistant,
    steps: list[dict[str, Any]],
    *,
    continue_on_error: bool = False,
    slot_end: datetime | None = None,
    override_active: bool | None = None,
    is_restore: bool = False,
    force_refresh: bool = False,
    last_step_state: dict[str, dict[str, Any]] | None = None,
    skipped_deadline_out: list[dict[str, Any]] | None = None,
    skipped_deadline_indices: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Execute rendered service calls in order.

    A step that aims somewhere, but whose aim renders to nothing, is skipped
    rather than sent. Home Assistant validates ``entity_id: ""`` and rejects
    it, so sending one anyway turns an option the profile's own notes invite
    the user to leave unset into an error on every single apply. A step with
    no aim at all is left alone (see ``step_is_skipped``).

    Returns a list of records for steps that actually executed. When
    ``continue_on_error`` (or per-step ``continue_on_error: true``) is set,
    failures are collected and raised together as :class:`StepExecutionError`
    after the remaining steps have been attempted.
    """
    executed: list[dict[str, Any]] = []
    errors: list[str] = []

    for idx, step in enumerate(steps):
        service_name = str(step["service"])
        domain, _, service = service_name.partition(".")
        if not domain or not service:
            err_msg = f"Invalid service name: {step['service']!r}"
            if continue_on_error or step.get("continue_on_error"):
                _LOGGER.error(err_msg)
                errors.append(err_msg)
                continue
            raise ProfileError(err_msg)

        data = dict(step.get("data") or {})
        target = dict(step.get("target") or {})
        if step_is_skipped(step):
            _LOGGER.debug("Skipping %s: nothing to aim it at (unset option?)", service_name)
            continue

        override = step.get("override")
        if override == STEP_OVERRIDE_STOP and not is_restore and override_active is False:
            _LOGGER.debug("Skipping %s: no active override to stop", service_name)
            continue

        if slot_end is not None and not is_restore:
            remaining_s = (slot_end - dt_util.utcnow()).total_seconds()
            min_rem = step.get("min_remaining_s")
            if min_rem is not None and remaining_s < float(min_rem):
                _LOGGER.debug(
                    "Skipping %s: %.1fs remaining is below min_remaining_s %.1fs",
                    service_name,
                    remaining_s,
                    float(min_rem),
                )
                if skipped_deadline_out is not None:
                    skipped_deadline_out.append(step)
                if skipped_deadline_indices is not None:
                    skipped_deadline_indices.add(idx)
                continue
            if clamp_field := step.get("clamp_duration_to_slot"):
                max_min = int(remaining_s // 60)
                if max_min < 1:
                    _LOGGER.debug(
                        "Skipping %s: %.1fs remaining in slot (< 1 min)",
                        service_name,
                        remaining_s,
                    )
                    if skipped_deadline_out is not None:
                        skipped_deadline_out.append(step)
                    if skipped_deadline_indices is not None:
                        skipped_deadline_indices.add(idx)
                    continue
                if clamp_field in data:
                    raw_dur = data[clamp_field]
                    if isinstance(raw_dur, bool):
                        err_msg = f"Step {service_name} {clamp_field} must be numeric, got bool"
                        if continue_on_error or step.get("continue_on_error"):
                            _LOGGER.error(err_msg)
                            errors.append(err_msg)
                            continue
                        raise ProfileError(err_msg)
                    try:
                        dur_val = int(float(raw_dur))
                    except (TypeError, ValueError):
                        err_msg = f"Step {service_name} {clamp_field} is not numeric: {raw_dur!r}"
                        if continue_on_error or step.get("continue_on_error"):
                            _LOGGER.error(err_msg)
                            errors.append(err_msg)
                            continue
                        raise ProfileError(err_msg) from None
                    clamped = min(dur_val, max_min)
                    if clamped < 1:
                        _LOGGER.debug(
                            "Skipping %s: clamped %s is %d", service_name, clamp_field, clamped
                        )
                        if skipped_deadline_out is not None:
                            skipped_deadline_out.append(step)
                        if skipped_deadline_indices is not None:
                            skipped_deadline_indices.add(idx)
                        continue
                    data[clamp_field] = clamped

        state_key = step_state_key(step)
        fingerprint = {
            "service": service_name,
            "target": copy.deepcopy(target),
            "data": copy.deepcopy(data),
        }
        if (
            not is_restore
            and not force_refresh
            and step.get("skip_if_unchanged")
            and last_step_state is not None
            and last_step_state.get(state_key) == fingerprint
        ):
            _LOGGER.debug("Skipping %s: unchanged step state", service_name)
            continue

        try:
            await hass.services.async_call(
                domain,
                service,
                copy.deepcopy(data),
                blocking=True,
                target=copy.deepcopy(target),
            )
        except Exception as err:
            if continue_on_error or step.get("continue_on_error"):
                _LOGGER.error("Step %s failed: %s", service_name, err)
                errors.append(f"{service_name}: {err}")
                continue
            raise

        executed.append(
            {
                "service": service_name,
                "target": fingerprint["target"],
                "data": fingerprint["data"],
                "at": dt_util.utcnow().isoformat(),
                "id": step.get("id"),
                "override": override,
            }
        )
        if last_step_state is not None:
            last_step_state[state_key] = fingerprint

    if errors:
        raise StepExecutionError("; ".join(errors), executed=executed, errors=errors)
    return executed


def resolve_sensors(
    hass: HomeAssistant, profile: Profile, options: dict[str, Any]
) -> dict[str, str]:
    """Render the profile's role-to-entity mapping."""
    return render(hass, profile.sensors, _variables(profile, options))


def resolve_limits(
    hass: HomeAssistant, profile: Profile, options: dict[str, Any]
) -> dict[str, Any]:
    return render(hass, profile.limits, _variables(profile, options))
