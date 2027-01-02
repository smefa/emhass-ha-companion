"""Config and options flow.

The flow is split into short, single-topic steps. The complaint this
integration exists to answer is that EMHASS presents every option at once with
no indication of which apply to a given house; asking a handful of questions at
a time, and only ever offering data sources that are actually installed, is the
substance of that answer.
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import pairwise
import logging
import math
import re
from typing import Any, Final

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlowWithReload,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .api import EmhassAuthConfigurationError, EmhassAuthError, EmhassClient, EmhassError
from .configuration import EmhassConfig
from .const import (
    ADVANCED_SECTION,
    CONF_ADDER,
    CONF_ANNUAL_HDD,
    CONF_API_KEY,
    CONF_API_TOKEN,
    CONF_AREA,
    CONF_AVAILABILITY_SCHEDULE,
    CONF_BASE_TEMPERATURE,
    CONF_BATTERY_ACTIVE_POWER_LOSS,
    CONF_BATTERY_CHARGE_ENERGY_ENTITY,
    CONF_BATTERY_DISCHARGE_ENERGY_ENTITY,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_POWER_INVERT,
    CONF_BATTERY_SELF_DISCHARGE_POWER,
    CONF_BATTERY_SOC_DEFICIT_COST,
    CONF_BATTERY_SOC_DEFICIT_THRESHOLD,
    CONF_BATTERY_SOC_FINAL_REWARD_FACTOR,
    CONF_BATTERY_SOC_SURPLUS_COST,
    CONF_BATTERY_SOC_SURPLUS_THRESHOLD,
    CONF_BATTERY_STRESS_COST,
    CONF_BATTERY_STRESS_SEGMENTS,
    CONF_CARNOT_EFFICIENCY,
    CONF_CHARGE_EFFICIENCY,
    CONF_CHARGE_POWER_DERATING,
    CONF_CLEAR_API_TOKEN,
    CONF_COMFORT_END,
    CONF_COMFORT_PENALTY,
    CONF_COMFORT_START,
    CONF_COMFORT_TEMPERATURE,
    CONF_COMPUTE_CURTAILMENT,
    CONF_CONSTANT_COP,
    CONF_CONTROL_ENTITY,
    CONF_COOLING_CONSTANT,
    CONF_COP_CURVE,
    CONF_DAYAHEAD_FALLBACK_TIME,
    CONF_DISCHARGE_EFFICIENCY,
    CONF_DRAW_END,
    CONF_DRAW_ENERGY,
    CONF_DRAW_START,
    CONF_EARLIEST_START,
    CONF_EMHASS_STANDARD_NAMES,
    CONF_END_SOC_MODE,
    CONF_ENERGY_NEEDED,
    CONF_ENTITY_ID,
    CONF_FLEET_BATTERY,
    CONF_FLEET_CONTROL,
    CONF_FLEET_ENABLED,
    CONF_FLEET_LIMITS,
    CONF_FLEET_PV,
    CONF_FLOOR_AREA,
    CONF_GRID_EXPORT_ENERGY_ENTITY,
    CONF_GRID_EXPORT_LIMIT_ENTITY,
    CONF_GRID_IMPORT_ENERGY_ENTITY,
    CONF_GRID_IMPORT_LIMIT_ENTITY,
    CONF_GROUP_LOAD_IDS,
    CONF_GROUP_MAX_POWER,
    CONF_GROUP_MUTUAL_EXCLUSION,
    CONF_HAS_BATTERY,
    CONF_HAS_SOLAR,
    CONF_HEATER_COP,
    CONF_HEATING_CURVE,
    CONF_HEATING_RATE,
    CONF_HORIZON_HOURS,
    CONF_HOT_WATER_PERIOD_COUNT,
    CONF_HOT_WATER_PERIODS,
    CONF_HOUSE_LOAD_TOTAL_ENTITY,
    CONF_HYBRID_INVERTER,
    CONF_INERTIA_TIME_CONSTANT,
    CONF_INVERTER,
    CONF_INVERTER_AC_INPUT_MAX,
    CONF_INVERTER_AC_OUTPUT_MAX,
    CONF_INVERTER_EFFICIENCY_AC_DC,
    CONF_INVERTER_EFFICIENCY_DC_AC,
    CONF_INVERTER_PHASE,
    CONF_LATER_SLOT_PENALTY,
    CONF_LATEST_END,
    CONF_LOAD,
    CONF_MAIN_FUSE_A,
    CONF_MAX_STARTUPS,
    CONF_MAX_TEMPERATURE,
    CONF_MAX_THERMAL_POWER,
    CONF_METERING,
    CONF_METERING_ENABLED,
    CONF_MINIMUM_OFF_TIME,
    CONF_MINIMUM_ON_TIME,
    CONF_MINIMUM_POWER,
    CONF_MODE,
    CONF_MPC_INTERVAL,
    CONF_MULTIPLIER,
    CONF_NAME,
    CONF_NETWORK,
    CONF_NOMINAL_POWER,
    CONF_NOMINAL_POWER_EDITED_AT,
    CONF_OPERATING_HOURS,
    CONF_OVERHEAD_POWER,
    CONF_PHASE_ENTITIES,
    CONF_PHASE_LIMIT_WINDOW_MIN,
    CONF_PHASE_MARGIN_A,
    CONF_PHASE_VOLTAGE_ENTITY,
    CONF_PHASE_VOLTAGE_V,
    CONF_POWER_CHANGE_COST,
    CONF_POWER_CONTROL_ENTITY,
    CONF_POWER_SENSOR,
    CONF_POWER_SEQUENCE,
    CONF_PRICE,
    CONF_PRICE_FORECAST,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    CONF_PROVIDER,
    CONF_PV,
    CONF_PV_ENERGY_ENTITY,
    CONF_PV_ENTITY,
    CONF_RECURRENCE,
    CONF_SELL_PRICE,
    CONF_SEMI_CONTINUOUS,
    CONF_SENSE,
    CONF_SETBACK_TEMPERATURE,
    CONF_SHGC,
    CONF_SINGLE_CONSTANT,
    CONF_SOC_ENTITY,
    CONF_SOLVER,
    CONF_SOLVER_MIP_REL_GAP,
    CONF_SOLVER_TIMEOUT,
    CONF_SOURCE_TEMPERATURE,
    CONF_SPECIFIC_HEATING_DEMAND,
    CONF_STANDBY_LOSS,
    CONF_STARTUP_PENALTY,
    CONF_STRICT_TIME_WINDOW,
    CONF_SUPPLY_TEMPERATURE,
    CONF_SURPLUS_HEADROOM,
    CONF_SURPLUS_PRIORITY,
    CONF_TANK_VOLUME,
    CONF_TEMPERATURE,
    CONF_TEMPERATURE_SENSOR,
    CONF_TEMPLATE,
    CONF_THERMAL_INERTIA,
    CONF_THERMAL_MASS,
    CONF_THERMAL_MODEL,
    CONF_TIME_STEP,
    CONF_URL,
    CONF_USE_PRIMARY_PV,
    CONF_WEIGHT_BATTERY_CHARGE,
    CONF_WEIGHT_BATTERY_DISCHARGE,
    CONF_WINDOW_AREA,
    CONTROL_ENTITY_DOMAINS,
    DEFAULT_AC_COUPLED_INVERTER_EFFICIENCY,
    DEFAULT_BATTERY_ACTIVE_POWER_LOSS,
    DEFAULT_BATTERY_DYNAMIC_MAX,
    DEFAULT_BATTERY_DYNAMIC_MIN,
    DEFAULT_BATTERY_SELF_DISCHARGE_POWER,
    DEFAULT_BATTERY_SOC_DEFICIT_COST,
    DEFAULT_BATTERY_SOC_DEFICIT_THRESHOLD,
    DEFAULT_BATTERY_SOC_FINAL_REWARD_FACTOR,
    DEFAULT_BATTERY_SOC_SURPLUS_COST,
    DEFAULT_BATTERY_SOC_SURPLUS_THRESHOLD,
    DEFAULT_BATTERY_STRESS_COST,
    DEFAULT_BATTERY_STRESS_SEGMENTS,
    DEFAULT_CHARGE_EFFICIENCY,
    DEFAULT_COMFORT_PENALTY,
    DEFAULT_COMPUTE_CURTAILMENT,
    DEFAULT_DAYAHEAD_FALLBACK_TIME,
    DEFAULT_DISCHARGE_EFFICIENCY,
    DEFAULT_END_SOC_MODE,
    DEFAULT_GRID_EXPORT_MAX,
    DEFAULT_GRID_IMPORT_MAX,
    DEFAULT_HEATER_COP,
    DEFAULT_HORIZON_HOURS,
    DEFAULT_INVERTER_EFFICIENCY,
    DEFAULT_LATER_SLOT_PENALTY,
    DEFAULT_MPC_INTERVAL,
    DEFAULT_PHASE_LIMIT_WINDOW_MIN,
    DEFAULT_PHASE_MARGIN_A,
    DEFAULT_PHASE_VOLTAGE_V,
    DEFAULT_PRIMARY_INVERTER_TITLE,
    DEFAULT_SELF_CONSUME_THRESHOLD_W,
    DEFAULT_SOC_MAX,
    DEFAULT_SOC_MIN,
    DEFAULT_SOC_TARGET,
    DEFAULT_SOLVER_MIP_REL_GAP,
    DEFAULT_SOLVER_TIMEOUT,
    DEFAULT_SURPLUS_HEADROOM_W,
    DEFAULT_SURPLUS_PRIORITY,
    DEFAULT_TANK_VOLUME,
    DEFAULT_TIME_STEP,
    DEFAULT_URL,
    DEFAULT_WEIGHT_BATTERY_CHARGE,
    DEFAULT_WEIGHT_BATTERY_DISCHARGE,
    DISCORD_INVITE_URL,
    DOMAIN,
    END_SOC_MODES,
    INVERTER_FALLBACK_PROFILE,
    INVERTER_PHASES,
    ISSUES_URL,
    LOAD_PROFILE_CREATE_SENTINEL,
    LOAD_PROFILE_ORDER,
    LOAD_SUBENTRY_TYPES,
    MIN_EMHASS_VERSION,
    MIN_EMHASS_VERSION_FLEET,
    NETWORK_TARIFF_DOCS_URL,
    PRICE_ADVANCED_PROFILES,
    PRICE_DOCS_URL,
    PRICE_PROFILE_ORDER,
    PROFILE_KEY_LOAD_SENSOR,
    PROFILE_KIND_INVERTER,
    PROFILE_KIND_LOAD,
    PROFILE_KIND_NETWORK,
    PROFILE_KIND_PRICE,
    PROFILE_KIND_PV,
    PROFILE_KIND_TEMPERATURE,
    PV_ADVANCED_PROFILES,
    PV_PROFILE_ORDER,
    RECURRENCE_DAILY,
    RECURRENCE_ON_DEMAND,
    RECURRENCE_SURPLUS,
    RECURRENCES,
    SETUP_DOCS_URL,
    SUBENTRY_TYPE_DEFERRABLE,
    SUBENTRY_TYPE_INVERTER,
    SUBENTRY_TYPE_LOAD_GROUP,
    SUBENTRY_TYPE_PRIMARY_INVERTER,
    SUBENTRY_TYPE_THERMAL,
    TEMPERATURE_ADVANCED_PROFILES,
    TEMPERATURE_PROFILE_ORDER,
    THERMAL_MODEL_HEAT_PUMP_ROOM,
    THERMAL_MODEL_ROOM,
    THERMAL_MODEL_WATER_TANK,
)
from .fleet import (
    PV_PROFILE_EMHASS_NATIVE,
    PV_PROFILE_NONE,
    primary_inverter_row_wanted,
    primary_inverter_subentry_id,
)
from .forms import (
    flatten_picker as _flatten_picker,
)
from .forms import (
    flatten_sections as _flatten_sections,
)
from .forms import (
    nest_suggested as _nest_suggested,
)
from .forms import (
    with_advanced as _with_advanced,
)
from .heat_pump_room import (
    DEFAULT_ANNUAL_HDD,
    DEFAULT_BASE_TEMPERATURE,
    DEFAULT_CARNOT_EFFICIENCY,
    DEFAULT_INERTIA_HOURS,
    DEFAULT_SHGC,
    DEFAULT_SUPPLY_TEMPERATURE,
    MAX_INERTIA_HOURS,
    HeatPumpModel,
    parse_heating_curve,
)
from .metering import (
    async_energy_battery_defaults,
    async_energy_dashboard_defaults,
    has_grid_import_meter,
)
from .models import parse_charge_power_derating
from .naming import async_taken_standard_ids
from .price_forecast import (
    ALL_PROVIDERS,
    PROVIDER_ENERGYPRICEFORECAST,
    PROVIDER_NONE,
    PROVIDERS,
)
from .profiles import (
    Profile,
    ProfileError,
    async_load_profiles,
    async_resolve_series,
    available_profiles,
    unavailable_profiles,
)
from .tariff import MODE_LINEAR, MODE_PASSTHROUGH, MODE_TEMPLATE
from .thermal import (
    DEFAULT_COMFORT_END,
    DEFAULT_COMFORT_START,
    DEFAULT_COMFORT_TEMPERATURE,
    DEFAULT_COOLING_CONSTANT,
    DEFAULT_HEATING_RATE,
    DEFAULT_MAX_TEMPERATURE,
    DEFAULT_SETBACK_TEMPERATURE,
    DEFAULT_THERMAL_INERTIA,
    MAX_THERMAL_TEMPERATURE,
    MIN_THERMAL_TEMPERATURE,
    SENSE_HEAT,
    SENSES,
    parse_cop_curve,
)
from .util import version_at_least
from .water_tank import MAX_HOT_WATER_PERIODS

_LOGGER = logging.getLogger(__name__)


async def _async_validate_connection(
    hass: HomeAssistant, url: str, api_token: str = ""
) -> tuple[str, str]:
    """Check EMHASS is reachable and new enough. Returns (version, error_key)."""
    api_token = api_token.strip()
    if "\r" in api_token or "\n" in api_token:
        return "", "invalid_auth"
    client = EmhassClient(async_get_clientsession(hass), url, api_token)
    try:
        version = await client.async_get_version()
        if api_token or (version and version_at_least(version, "0.18.10")):
            await client.async_check_auth()
    except EmhassAuthError:
        return "", "invalid_auth"
    except EmhassAuthConfigurationError:
        return "", "auth_not_configured"
    except EmhassError as err:
        _LOGGER.debug("Cannot connect to EMHASS at %s: %s", url, err)
        return "", "cannot_connect"

    if not version:
        return "", "unknown_version"
    if not version_at_least(version, MIN_EMHASS_VERSION):
        return version, "version_too_old"
    return version, ""


async def _async_addon_url(hass: HomeAssistant) -> str | None:
    """Best-effort discovery of a locally installed EMHASS add-on.

    "localhost" only ever reaches Home Assistant's own container, never a
    sibling add-on's -- so a fallback default has to be either this discovered
    hostname or a URL the user types in themselves.

    Every step logs why it gave up. Discovery failing looks identical to
    having no add-on -- a URL field defaulted to localhost -- so without
    these there is nothing to read when it goes wrong.
    """
    try:
        from homeassistant.components.hassio import (
            AddonError,
            AddonManager,
            AddonState,
            get_supervisor_client,
        )
    except ImportError as err:  # pragma: no cover - not a supervised install
        _LOGGER.debug("Supervisor add-on API unavailable: %s", err)
        return None

    try:
        from homeassistant.helpers.hassio import is_hassio
    except ImportError:  # pragma: no cover - HA older than 2024.6
        from homeassistant.components.hassio import is_hassio  # type: ignore[no-redef]

    if not is_hassio(hass):
        _LOGGER.debug("Not a supervised install, cannot discover the EMHASS add-on")
        return None

    from .const import ADDON_NAME, DEFAULT_PORT

    try:
        installed = await get_supervisor_client(hass).addons.list()
    except Exception as err:  # noqa: BLE001 - best-effort discovery only
        _LOGGER.debug("Could not list installed add-ons: %s", err)
        return None

    slug = next((addon.slug for addon in installed if addon.name == ADDON_NAME), None)
    if slug is None:
        _LOGGER.debug("No add-on named %r among the %d installed", ADDON_NAME, len(installed))
        return None

    manager = AddonManager(hass, _LOGGER, ADDON_NAME, slug)
    try:
        info = await manager.async_get_addon_info()
    except AddonError as err:
        _LOGGER.debug("EMHASS add-on not available: %s", err)
        return None

    if info.state != AddonState.RUNNING or not info.hostname:
        _LOGGER.debug("EMHASS add-on %s is %s with hostname %r", slug, info.state, info.hostname)
        return None
    url = f"http://{info.hostname}:{DEFAULT_PORT}"
    _LOGGER.debug("Discovered the EMHASS add-on at %s", url)
    return url


async def _async_detect_time_step(
    hass: HomeAssistant, profiles: dict[str, Profile], price_selection: dict[str, Any]
) -> int | None:
    """Best-effort read of the chosen price source's native resolution.

    Nord Pool has published 15-minute prices since October 2025; other
    sources are still hourly. There is no reason to make someone count
    minutes between two price timestamps by hand when the profile they just
    picked already knows the answer -- this is only ever used to choose a
    *default*, never to silently override a value the user goes on to type.
    """
    profile = profiles.get(price_selection.get(CONF_PROFILE, ""))
    if profile is None or not profile.produces_series:
        return None

    try:
        series = await async_resolve_series(
            hass, profile, price_selection.get(CONF_PROFILE_OPTIONS) or {}
        )
    except ProfileError as err:
        _LOGGER.debug("Could not detect price resolution: %s", err)
        return None

    step = series.step()
    if step is None:
        return None
    minutes = round(step.total_seconds() / 60)
    return minutes if minutes > 0 else None


def _suggested_entities(hass: HomeAssistant, profile: Profile) -> dict[str, str]:
    """Pre-fill each option with the first suggested entity that exists.

    Deliberately not detection: this runs only after the user has already said
    which inverter they own, so a wrong guess shows up as a visibly wrong
    entity id in a form field rather than as a silently wrong control model.
    An option whose suggestions all miss is simply left blank.
    """
    suggestions: dict[str, str] = {}
    for key, option in profile.options.items():
        for entity_id in option.get("suggest") or []:
            if hass.states.get(entity_id) is not None:
                suggestions[key] = entity_id
                break
    return suggestions


_PROFILE_ORDER_BY_KIND: dict[str, tuple[str, ...]] = {
    PROFILE_KIND_PRICE: PRICE_PROFILE_ORDER,
    PROFILE_KIND_PV: PV_PROFILE_ORDER,
    PROFILE_KIND_TEMPERATURE: TEMPERATURE_PROFILE_ORDER,
}


def _rank_profiles(profiles: list[Profile], order: tuple[str, ...]) -> list[Profile]:
    """``profiles``, with anything named in ``order`` moved to the front.

    Used to put Nord Pool/Solcast (PRICE_PROFILE_ORDER/PV_PROFILE_ORDER) ahead
    of available_profiles()'s alphabetical file-load order, the same
    convention LOAD_PROFILE_ORDER already uses for the load picker. A profile
    not named in ``order`` sorts after these, in whatever order it was loaded.
    """
    rank = {key: index for index, key in enumerate(order)}
    return sorted(profiles, key=lambda profile: rank.get(profile.key, len(rank)))


def _profile_label(profile: Profile) -> str:
    """The picker label, marking a profile nobody has run on real hardware.

    The marker belongs in the label rather than only in the profile's notes
    because the picker is where the choice is actually made -- by the time the
    notes are on screen the inverter has already been chosen.
    """
    return f"{profile.name} — UNTESTED" if profile.untested else profile.name


UNTESTED_NOTICE = (
    "**This profile is untested.** It was written from the integration's source "
    "and the inverter's register map, but nobody has confirmed it against this "
    "hardware yet. Check the entities below, and watch the first few plans "
    "closely — the Control enabled switch hands it back at any time. Please "
    "report back either way so it can be marked as working.\n\n"
)


def _profile_notes(profile: Profile) -> str:
    """What the setup form shows above the entity fields."""
    notes = profile.notes or ""
    return f"{UNTESTED_NOTICE}{notes}" if profile.untested else notes


PEAK_TRACKING_NOTICE = (
    "**Peak tracking is off.** This tariff has a demand charge, but cost tracking "
    "with a grid import energy sensor isn't set up (Configure → Cost and savings). "
    "Without it the plan can't see the peak you've already reached this billing "
    "period, so it can't tell which peaks would actually raise the bill. The tariff "
    "still works.\n\n"
)


def _network_notes(profile: Profile, options: Mapping[str, Any]) -> str:
    """The network options form's notes, warning when its demand charge can't be tracked."""
    notes = _profile_notes(profile)
    has_demand = bool(
        profile.document.get("demand_charge") or profile.document.get("demand_charges")
    )
    if has_demand and not has_grid_import_meter(options):
        return f"{PEAK_TRACKING_NOTICE}{notes}"
    return notes


def _numbered(label: str, key: str, numbering: tuple[str, ...]) -> str:
    """``label`` prefixed with its fixed number, when ``key`` is one of ``numbering``.

    The number is the key's position in the tuple, not its position among the
    profiles that happen to be installed, so it always matches the numbered
    explanation in the translations.
    """
    return f"{numbering.index(key) + 1}. {label}" if key in numbering else label


PROFILE_NONE = "none"


def _profile_selector(
    profiles: list[Profile],
    order: tuple[str, ...] = (),
    *,
    numbering: tuple[str, ...] = (),
    none_option: tuple[str, str] | None = None,
) -> selector.SelectSelector:
    leading = (
        [selector.SelectOptionDict(value=none_option[0], label=none_option[1])]
        if none_option
        else []
    )
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            mode=selector.SelectSelectorMode.LIST,
            options=leading
            + [
                selector.SelectOptionDict(
                    value=profile.key,
                    label=_numbered(_profile_label(profile), profile.key, numbering),
                )
                for profile in _rank_profiles(profiles, order)
            ],
        )
    )


_ADVANCED_PROFILES_BY_KIND: dict[str, tuple[str, ...]] = {
    PROFILE_KIND_PRICE: PRICE_ADVANCED_PROFILES,
    PROFILE_KIND_TEMPERATURE: TEMPERATURE_ADVANCED_PROFILES,
    PROFILE_KIND_PV: PV_ADVANCED_PROFILES,
}


def _profiles_shown_first(kind: str, profiles: list[Profile]) -> list[Profile]:
    """The profiles the picker lists outside its Advanced section.

    Their descriptions go in the form text; the others are described by the
    section's own (static) translation. Everything, when the picker is flat.
    """
    hidden = _ADVANCED_PROFILES_BY_KIND.get(kind, ())
    basic = [profile for profile in profiles if profile.key not in hidden]
    return basic if basic and len(basic) < len(profiles) else profiles


def _profile_picker_schema(
    kind: str,
    profiles: list[Profile],
    *,
    current: str | None = None,
    advanced_open: bool = False,
) -> dict[Any, Any]:
    """The profile picker, with the less common sources in a collapsed section.

    Both lists write the same ``profile`` key. Reconfiguration uses
    ``_flatten_picker`` so a changed selection wins over the prefill. The basic list
    has no default: leaving both untouched is reported as ``profile_required``
    rather than silently picking something. When either list would be empty the
    picker stays one flat list.
    """
    order = _PROFILE_ORDER_BY_KIND.get(kind, ())
    hidden = _ADVANCED_PROFILES_BY_KIND.get(kind, ())
    basic = [profile for profile in profiles if profile.key not in hidden]
    advanced = [profile for profile in profiles if profile.key in hidden]
    if not basic or not advanced:
        return {
            vol.Required(CONF_PROFILE, description={"suggested_value": current}): _profile_selector(
                profiles, order
            )
        }

    def suggested(group: list[Profile]) -> dict[str, Any]:
        keys = {profile.key for profile in group}
        return {"suggested_value": current} if current in keys else {}

    return _with_advanced(
        {vol.Optional(CONF_PROFILE, description=suggested(basic)): _profile_selector(basic, order)},
        {
            vol.Optional(CONF_PROFILE, description=suggested(advanced)): _profile_selector(
                sorted(advanced, key=lambda profile: hidden.index(profile.key)),
                numbering=hidden,
            )
        },
        collapsed=not (advanced_open or current in {profile.key for profile in advanced}),
    )


def _inverter_profile_selector(profiles: list[Profile]) -> selector.SelectSelector:
    """The inverter picker: hardware A-Z, with the script fallback last.

    Alphabetical rather than ranked, because the user knows what they own and
    there is nothing to guess at. ``_rank_profiles`` cannot express this -- it
    moves names to the *front*, and what this list needs is one entry held at
    the back however many brands get added in front of it.
    """
    ranked = sorted(
        profiles,
        key=lambda profile: (profile.key == INVERTER_FALLBACK_PROFILE, profile.name.lower()),
    )
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            mode=selector.SelectSelectorMode.LIST,
            options=[
                selector.SelectOptionDict(value=PROFILE_NONE, label="None (read-only)"),
                *(
                    selector.SelectOptionDict(value=profile.key, label=_profile_label(profile))
                    for profile in ranked
                ),
            ],
        )
    )


def _default_profile_options(profile: Profile, *, skip: set[str] = frozenset()) -> dict[str, Any]:
    """A profile's declared option defaults, for a flow that skips its options form.

    Every other path into ``CONF_PROFILE_OPTIONS`` goes through that profile's
    own form, whose voluptuous schema bakes each option's ``default:`` in at
    submission -- so the stored dict always has every key populated, and nothing
    downstream (the ``emhass:``/``source:`` template rendering) expects otherwise.
    A flow that never shows that form has to fill it in the same way, or a
    profile option with no default resolves to an undefined Jinja value at
    render time instead of the string the profile author actually intended.
    """
    return {
        key: option["default"]
        for key, option in profile.options.items()
        if key not in skip and "default" in option
    }


LOAD_CREATE_LABEL: Final = "Create a house load sensor"


def _load_picker_schema(profiles: list[Profile], *, current: str | None = None) -> dict[Any, Any]:
    """One mutually exclusive choice for creating a sensor or using an existing source."""
    return {
        vol.Required(CONF_PROFILE, description={"suggested_value": current}): (
            _load_profile_selector(profiles)
        )
    }


def _load_profile_selector(profiles: list[Profile]) -> selector.SelectSelector:
    """The load-profile picker, with "Create a house load sensor" first.

    Also reorders the real profiles per LOAD_PROFILE_ORDER: available_profiles
    otherwise returns them in alphabetical file-load order (emhass_native,
    forecast_entity, sensor), which buries "point me at a sensor" -- the
    option most users with a whole-house meter want -- under two others.
    """
    order = {key: index for index, key in enumerate(LOAD_PROFILE_ORDER)}
    ranked = sorted(profiles, key=lambda profile: order.get(profile.key, len(order)))
    options = [
        selector.SelectOptionDict(value=LOAD_PROFILE_CREATE_SENTINEL, label=LOAD_CREATE_LABEL),
        *(selector.SelectOptionDict(value=profile.key, label=profile.name) for profile in ranked),
    ]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(mode=selector.SelectSelectorMode.LIST, options=options)
    )


def _tariff_side_schema(
    prefix: str,
    defaults: dict[str, Any],
    modes: tuple[str, ...] = (MODE_PASSTHROUGH, MODE_LINEAR),
) -> dict[Any, Any]:
    # A 0 export multiplier zeroes out the entire sell-price series, silently
    # discarding solar export revenue from every optimisation rather than
    # producing an obviously-wrong result -- treated as "not set" instead of
    # taken at face value. `or 1.0` catches both a genuinely absent key and
    # (the same dict.get gotcha fixed for `template` above) an already
    # persisted 0 or None, which `.get(key, default)` would otherwise hand
    # straight back.
    multiplier_default = defaults.get(CONF_MULTIPLIER, 1.0)
    if prefix == "sell":
        multiplier_default = multiplier_default or 1.0
    adder_default = defaults.get(CONF_ADDER, 0.0)
    mode_default = defaults.get(CONF_MODE, MODE_LINEAR)
    # A sell price left at factor 1 and amount 0 is the market price itself,
    # which the form calls "I get that price". A stored template is shown
    # under Advanced, so the radio falls back to the linear choice.
    if (
        prefix == "sell"
        and mode_default == MODE_LINEAR
        and multiplier_default == 1.0
        and not adder_default
    ):
        mode_default = MODE_PASSTHROUGH
    if mode_default not in modes:
        mode_default = MODE_LINEAR
    template_default = (defaults.get(CONF_TEMPLATE) or "").strip()
    # Use suggested_value rather than voluptuous default: a voluptuous default
    # re-injects the old formula whenever the user clears the editor (because
    # HA omits cleared optional fields and shows the default in gray), making a
    # saved custom formula impossible to remove.
    template_key = (
        vol.Optional(
            f"{prefix}_{CONF_TEMPLATE}",
            description={"suggested_value": template_default},
        )
        if template_default
        else vol.Optional(f"{prefix}_{CONF_TEMPLATE}")
    )
    return {
        vol.Required(f"{prefix}_{CONF_MODE}", default=mode_default): selector.SelectSelector(
            selector.SelectSelectorConfig(
                mode=selector.SelectSelectorMode.LIST,
                translation_key=f"{prefix}_price_mode",
                options=list(modes),
            )
        ),
        # "any" rather than a fixed step: NumberSelector rejects steps below
        # 0.001, and per-kWh prices routinely need more precision than that.
        vol.Optional(
            f"{prefix}_{CONF_MULTIPLIER}", default=multiplier_default
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=10, step="any", mode="box")
        ),
        vol.Optional(f"{prefix}_{CONF_ADDER}", default=adder_default): selector.NumberSelector(
            selector.NumberSelectorConfig(min=-100, max=100, step="any", mode="box")
        ),
        template_key: selector.TemplateSelector(),
    }


FORECAST_PROVIDER_FIELD: Final = "forecast_provider"
FORECAST_API_KEY_FIELD: Final = "forecast_api_key"
FORECAST_AREA_FIELD: Final = "forecast_area"
FORECAST_ENTITY_FIELD: Final = "forecast_entity"

TARIFF_ADVANCED_KEYS: Final = frozenset(f"{side}_{CONF_TEMPLATE}" for side in ("buy", "sell"))
"""The two price formulas: blank unless the user writes their own."""

PRICE_KIND_FIELD: Final = "price_kind"
PRICE_KIND_FIXED: Final = "fixed"
PRICE_KIND_INTEGRATION: Final = "integration"
PRICE_FIXED_PROFILE: Final = "price/fixed"
PRICE_ENERGYPRICEFORECAST_PROFILE: Final = "price/energypriceforecast"
ENERGYPRICEFORECAST_DOMAIN: Final = "energypriceforecast"
SELL_PROFILE_FIELD: Final = "sell_profile"
SELL_PROFILE_SAME: Final = "same"
PRICE_INTEGRATION_ORDER: Final = (
    "price/tibber",
    "price/nordpool_core",
    "price/nordpool_custom",
    "price/entsoe",
    "price/amberelectric",
    "price/amber_express",
    "price/elcom",
    "price/sfoe",
    PRICE_ENERGYPRICEFORECAST_PROFILE,
    "price/generic_attribute",
)
"""The order the integrations are listed in; the fixed price is its own choice."""


def tariff_side_schema(
    side: str, defaults: dict[str, Any], *, advanced_open: bool = False
) -> dict[Any, Any]:
    """One side's price page: the choice and its numbers, the formula under Advanced."""
    if defaults.get(CONF_MODE) != MODE_TEMPLATE and defaults.get(CONF_TEMPLATE):
        defaults = {k: v for k, v in defaults.items() if k != CONF_TEMPLATE}
    fields = _tariff_side_schema(side, defaults)
    basic = {k: v for k, v in fields.items() if str(k) not in TARIFF_ADVANCED_KEYS}
    advanced = {k: v for k, v in fields.items() if str(k) in TARIFF_ADVANCED_KEYS}
    return _with_advanced(
        basic, advanced, collapsed=not (advanced_open or bool(defaults.get(CONF_TEMPLATE)))
    )


def _energypriceforecast_installed(hass: HomeAssistant | None) -> bool:
    if hass is None:
        return True
    if ENERGYPRICEFORECAST_DOMAIN in hass.config.components:
        return True
    return bool(hass.config_entries.async_entries(ENERGYPRICEFORECAST_DOMAIN))


def _energypriceforecast_entity_has_real_prices(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether an Energy Price Forecast EU sensor has published prices (not forecast-only)."""
    state = hass.states.get(entity_id)
    if state is not None:
        raw_today = state.attributes.get("raw_today")
        if isinstance(raw_today, list) and len(raw_today) > 0:
            return True
    registry = er.async_get(hass)
    reg_entry = registry.async_get(entity_id)
    if reg_entry and reg_entry.config_entry_id:
        config_entry = hass.config_entries.async_get_entry(reg_entry.config_entry_id)
        if config_entry and config_entry.options.get("own_price_entity"):
            return True
    return False


_ENERGYPRICEFORECAST_SERIES_ATTRS: Final = ("raw_forecast", "raw_today", "raw_tomorrow")
_ENERGYPRICEFORECAST_PRICE_TRANSLATION_KEYS: Final = frozenset(
    {"price_series", "retail_current_price"}
)


def _is_energypriceforecast_price_entity(hass: HomeAssistant, reg_entry: er.RegistryEntry) -> bool:
    """Whether an Energy Price Forecast EU registry entry is a spot or retail price sensor."""
    if reg_entry.translation_key is not None:
        return reg_entry.translation_key in _ENERGYPRICEFORECAST_PRICE_TRANSLATION_KEYS
    # Fallback when translation_key is absent (e.g. older versions or test fixtures):
    # require a raw_* list attribute and exclude CO2/carbon intensity sensors.
    state = hass.states.get(reg_entry.entity_id)
    if state is None:
        return False
    if not any(
        isinstance(state.attributes.get(attr), list) for attr in _ENERGYPRICEFORECAST_SERIES_ATTRS
    ):
        return False
    unit = str(state.attributes.get("unit_of_measurement") or "").lower()
    return "co2" not in unit and "co2" not in reg_entry.entity_id.lower()


def _energypriceforecast_series_entities(hass: HomeAssistant | None) -> list[str]:
    """Return Energy Price Forecast EU spot/retail price sensor entity_ids."""
    if hass is None:
        return []
    entries = hass.config_entries.async_entries(ENERGYPRICEFORECAST_DOMAIN)
    entry_ids = {entry.entry_id for entry in entries}
    registry = er.async_get(hass)
    matched: list[str] = []
    for reg_entry in registry.entities.values():
        if reg_entry.domain != "sensor":
            continue
        if reg_entry.platform != ENERGYPRICEFORECAST_DOMAIN and (
            reg_entry.config_entry_id not in entry_ids
        ):
            continue
        if _is_energypriceforecast_price_entity(hass, reg_entry):
            matched.append(reg_entry.entity_id)
    return sorted(matched)


def _energypriceforecast_entity_selector(
    hass: HomeAssistant | None, current_entity: str | None = None
) -> selector.EntitySelector:
    """Entity selector scoped to Energy Price Forecast EU price-series sensors."""
    entities = _energypriceforecast_series_entities(hass)
    if entities:
        if current_entity and current_entity not in entities:
            entities = sorted([*entities, current_entity])
        return selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain="sensor",
                integration=ENERGYPRICEFORECAST_DOMAIN,
                include_entities=entities,
            )
        )
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            domain="sensor",
            integration=ENERGYPRICEFORECAST_DOMAIN,
        )
    )


def _filter_energypriceforecast_schema(
    schema: dict[Any, Any], hass: HomeAssistant | None, current_entity: str | None = None
) -> dict[Any, Any]:
    """Narrow the 'entity' selector on the Energy Price Forecast EU profile options form."""
    filtered = dict(schema)
    for key in list(filtered):
        if getattr(key, "schema", key) == "entity":
            filtered[key] = _energypriceforecast_entity_selector(hass, current_entity)
            break
    return filtered


def _energypriceforecast_has_real_prices(hass: HomeAssistant) -> bool:
    """Whether any Energy Price Forecast EU entry provides published prices."""
    entries = hass.config_entries.async_entries(ENERGYPRICEFORECAST_DOMAIN)
    for entry in entries:
        if entry.options.get("own_price_entity"):
            return True
    registry = er.async_get(hass)
    entry_ids = {entry.entry_id for entry in entries}
    for reg_entry in registry.entities.values():
        if reg_entry.domain != "sensor":
            continue
        if reg_entry.platform != ENERGYPRICEFORECAST_DOMAIN and (
            reg_entry.config_entry_id not in entry_ids
        ):
            continue
        if not _is_energypriceforecast_price_entity(hass, reg_entry):
            continue
        state = hass.states.get(reg_entry.entity_id)
        if state is None:
            continue
        raw_today = state.attributes.get("raw_today")
        if isinstance(raw_today, list) and len(raw_today) > 0:
            return True
    return False


def price_forecast_schema(
    forecast: dict[str, Any] | None = None, *, hass: HomeAssistant | None = None
) -> dict[Any, Any]:
    """Step 1 of the optional price-forecast flow: choose the provider."""
    forecast = forecast or {}
    current_provider = str(forecast.get(CONF_PROVIDER) or PROVIDER_NONE)
    options = [PROVIDER_NONE, *PROVIDERS]
    if _energypriceforecast_installed(hass) or current_provider == PROVIDER_ENERGYPRICEFORECAST:
        options.append(PROVIDER_ENERGYPRICEFORECAST)
    if current_provider not in options:
        current_provider = PROVIDER_NONE
    return {
        vol.Optional(FORECAST_PROVIDER_FIELD, default=current_provider): selector.SelectSelector(
            selector.SelectSelectorConfig(
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key="price_forecast_provider",
                options=options,
            )
        ),
    }


def price_forecast_options_schema(
    provider: str,
    forecast: dict[str, Any] | None = None,
    *,
    hass: HomeAssistant | None = None,
) -> dict[Any, Any]:
    """Step 2 of the optional price-forecast flow: provider-specific settings."""
    forecast = forecast or {}
    same_provider = forecast.get(CONF_PROVIDER) == provider
    if provider == PROVIDER_ENERGYPRICEFORECAST:
        default_entity = forecast.get(CONF_ENTITY_ID) if same_provider else None
        key = (
            vol.Required(FORECAST_ENTITY_FIELD, default=default_entity)
            if default_entity
            else vol.Required(FORECAST_ENTITY_FIELD)
        )
        return {
            key: _energypriceforecast_entity_selector(
                hass, str(default_entity) if default_entity else None
            ),
        }
    return {
        vol.Required(
            FORECAST_API_KEY_FIELD,
            default=(forecast.get(CONF_API_KEY) or "") if same_provider else "",
        ): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Required(
            FORECAST_AREA_FIELD,
            default=(forecast.get(CONF_AREA) or "") if same_provider else "",
        ): selector.TextSelector(),
    }


IDENTITY_TARIFF: Final = {
    side: {CONF_MODE: MODE_PASSTHROUGH, CONF_MULTIPLIER: 1.0, CONF_ADDER: 0.0}
    for side in ("buy", "sell")
}
"""Prices used as they come: what a fixed price needs."""


def _tariff_errors(
    user_input: dict[str, Any], sides: tuple[str, ...] = ("buy", "sell")
) -> dict[str, str]:
    """A side in Template mode needs its template.

    On "base": the template lives in the collapsed Advanced section, where a
    field-keyed error would not be seen.
    """
    for side in sides:
        if (
            user_input.get(f"{side}_{CONF_MODE}") == MODE_TEMPLATE
            and not (user_input.get(f"{side}_{CONF_TEMPLATE}") or "").strip()
        ):
            return {"base": "template_required"}
    return {}


def _collect_tariff(
    user_input: dict[str, Any], sides: tuple[str, ...] = ("buy", "sell")
) -> dict[str, Any]:
    tariff: dict[str, Any] = {}
    for side in sides:
        mode = user_input[f"{side}_{CONF_MODE}"]
        template = (user_input.get(f"{side}_{CONF_TEMPLATE}") or "").strip()
        # A formula under Advanced replaces the choice above it.
        if template:
            mode = MODE_TEMPLATE
        multiplier = user_input.get(f"{side}_{CONF_MULTIPLIER}", 1.0)
        # Export multiplier specifically: see the matching comment in
        # _tariff_side_schema. A blank submission already falls back to 1.0
        # via the schema default above; this catches an explicit 0 typed into
        # the field, which the schema's `min=0` does not reject.
        if side == "sell" and not multiplier:
            multiplier = 1.0
        adder = user_input.get(f"{side}_{CONF_ADDER}", 0.0)
        if mode == MODE_PASSTHROUGH:
            # The number fields are hidden values the user did not choose.
            multiplier, adder = 1.0, 0.0
        tariff[side] = {CONF_MODE: mode, CONF_MULTIPLIER: multiplier, CONF_ADDER: adder}
        # Omit rather than store None: an absent key falls back to "" the next
        # time this step loads (see the matching comment in
        # _tariff_side_schema); a stored None does not, because dict.get's
        # default only applies when the key itself is missing.
        if template:
            tariff[side][CONF_TEMPLATE] = template
    return tariff


def _collect_price_forecast(
    user_input: dict[str, Any], *, provider: str | None = None
) -> dict[str, str]:
    """The optional forecast settings for the chosen provider; empty unless complete."""
    chosen = str(provider or user_input.get(FORECAST_PROVIDER_FIELD) or PROVIDER_NONE)
    if chosen == PROVIDER_ENERGYPRICEFORECAST:
        entity_id = str(user_input.get(FORECAST_ENTITY_FIELD) or "").strip()
        if not entity_id:
            return {}
        return {CONF_PROVIDER: chosen, CONF_ENTITY_ID: entity_id}
    api_key = str(user_input.get(FORECAST_API_KEY_FIELD) or "").strip()
    area = str(user_input.get(FORECAST_AREA_FIELD) or "").strip().upper()
    if chosen not in PROVIDERS or not api_key or not area:
        return {}
    return {CONF_PROVIDER: chosen, CONF_API_KEY: api_key, CONF_AREA: area}


def _collect_grid(user_input: dict[str, Any]) -> dict[str, Any]:
    """The grid step's own keys, split out from the schedule ones beside them.

    Shared by setup and options so the two cannot drift -- a field the schema
    asks for and a handler drops is stuck at its default whatever anyone types.
    """
    return {
        "grid_import_max_w": user_input["grid_import_max_w"],
        "grid_export_max_w": user_input["grid_export_max_w"],
        CONF_COMPUTE_CURTAILMENT: user_input[CONF_COMPUTE_CURTAILMENT],
        # Absent when left blank (see _optional_blank), and stored as None
        # rather than dropped so that clearing the field in the options flow
        # actually clears it instead of leaving the old entity in place.
        CONF_GRID_IMPORT_LIMIT_ENTITY: user_input.get(CONF_GRID_IMPORT_LIMIT_ENTITY) or None,
        CONF_GRID_EXPORT_LIMIT_ENTITY: user_input.get(CONF_GRID_EXPORT_LIMIT_ENTITY) or None,
        # Same "None, not absent" rule, for the same reason: clearing the fuse
        # in the options flow is how the phase guard is turned off.
        **{key: user_input.get(key) or None for key in CONF_PHASE_ENTITIES},
        CONF_MAIN_FUSE_A: user_input.get(CONF_MAIN_FUSE_A) or None,
        CONF_PHASE_MARGIN_A: user_input.get(CONF_PHASE_MARGIN_A, DEFAULT_PHASE_MARGIN_A),
        CONF_PHASE_VOLTAGE_V: user_input.get(CONF_PHASE_VOLTAGE_V, DEFAULT_PHASE_VOLTAGE_V),
        CONF_PHASE_VOLTAGE_ENTITY: user_input.get(CONF_PHASE_VOLTAGE_ENTITY) or None,
        CONF_PHASE_LIMIT_WINDOW_MIN: user_input.get(
            CONF_PHASE_LIMIT_WINDOW_MIN, DEFAULT_PHASE_LIMIT_WINDOW_MIN
        ),
    }


def _grid_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """With a fuse set, the phase guard needs one phase or all three.

    The fuse is the switch: empty turns the guard off, and phase readings
    left in place then do nothing (and no guard entities exist to suggest
    otherwise). With a fuse, two phases out of three would leave the third
    unguarded, so that is refused rather than quietly accepted.
    """
    phases = [key for key in CONF_PHASE_ENTITIES if user_input.get(key)]
    fuse = user_input.get(CONF_MAIN_FUSE_A)
    if fuse and len(phases) not in (1, 3):
        return {"base": "phase_entities_incomplete"}
    if fuse and fuse <= user_input.get(CONF_PHASE_MARGIN_A, DEFAULT_PHASE_MARGIN_A):
        return {"base": "phase_margin_too_large"}
    return {}


class _PriceFlowMixin:
    """The buy and sell price pages, shared by first-run setup and the options flow.

    Page 1 (`_async_price_source_page`, reached from each flow's own entry
    step) picks a fixed price or an integration. Page 2 is the profile's own
    options. A fixed price ends there; an integration continues to the buy
    price, sell price and optional forecast pages. Nothing is stored until the
    last page, and the stored options keep their existing shape.
    """

    # True when finishing the price pages also finishes the whole flow.
    _PRICE_FLOW_ENDS = False

    def _init_price_draft(self) -> None:
        self._price_key: str = ""
        self._price_profile_options: dict[str, Any] = {}
        self._sell_price_key: str = ""
        self._sell_price_profile_options: dict[str, Any] = {}
        self._price_tariff: dict[str, Any] = {}
        self._price_forecast: dict[str, Any] = {}
        self._price_forecast_provider: str = PROVIDER_NONE

    def _skips_price_forecast(self) -> bool:
        """Whether the chosen buy-price profile skips the optional forecast step."""
        if self._price_key == PRICE_FIXED_PROFILE:
            return True
        profile = self._price_profile_map().get(self._price_key)
        return bool(profile and profile.includes_forecast)

    def _price_current(self) -> dict[str, Any]:
        raise NotImplementedError

    def _price_profile_map(self) -> dict[str, Profile]:
        raise NotImplementedError

    async def _async_price_finish(self) -> ConfigFlowResult:
        raise NotImplementedError

    async def _async_price_source_page(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        profiles = self._price_profile_map()
        choices = available_profiles(self.hass, profiles, PROFILE_KIND_PRICE)
        if not choices:
            # Should not happen: every kind ships an always-available profile.
            return self.async_abort(reason="no_profiles")
        integrations = _rank_profiles(
            [profile for profile in choices if profile.key != PRICE_FIXED_PROFILE],
            PRICE_INTEGRATION_ORDER,
        )
        integration_keys = {profile.key for profile in integrations}
        has_fixed = len(integrations) != len(choices)

        current = self._price_current()
        current_key = (current.get(CONF_PRICE) or {}).get(CONF_PROFILE)
        current_sell_key = (current.get(CONF_SELL_PRICE) or {}).get(CONF_PROFILE)

        epf_blocked: Profile | None = None
        if (
            PRICE_ENERGYPRICEFORECAST_PROFILE in integration_keys
            and current_key != PRICE_ENERGYPRICEFORECAST_PROFILE
            and current_sell_key != PRICE_ENERGYPRICEFORECAST_PROFILE
            and not _energypriceforecast_has_real_prices(self.hass)
        ):
            epf_blocked = next(
                p for p in integrations if p.key == PRICE_ENERGYPRICEFORECAST_PROFILE
            )
            integrations = [p for p in integrations if p.key != PRICE_ENERGYPRICEFORECAST_PROFILE]
            integration_keys = {profile.key for profile in integrations}

        suggested_kind = None
        suggested_key = None
        if current_key == PRICE_FIXED_PROFILE:
            suggested_kind = PRICE_KIND_FIXED
        elif current_key in integration_keys:
            suggested_kind, suggested_key = PRICE_KIND_INTEGRATION, current_key
        suggested_sell_key = (
            current_sell_key if current_sell_key in integration_keys else SELL_PROFILE_SAME
        )

        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_sections(user_input)
            suggested_kind = flat.get(PRICE_KIND_FIELD)
            suggested_key = flat.get(CONF_PROFILE)
            raw_sell = flat.get(SELL_PROFILE_FIELD)
            sell_key = raw_sell if raw_sell in integration_keys else ""
            suggested_sell_key = sell_key or SELL_PROFILE_SAME
            if suggested_kind == PRICE_KIND_FIXED and has_fixed:
                return await self._async_price_source_chosen(PRICE_FIXED_PROFILE, sell_key)
            if suggested_kind == PRICE_KIND_INTEGRATION and suggested_key in integration_keys:
                return await self._async_price_source_chosen(suggested_key, sell_key)
            errors["base"] = "price_profile_required"

        kinds = ([PRICE_KIND_FIXED] if has_fixed else []) + (
            [PRICE_KIND_INTEGRATION] if integrations else []
        )
        basic: dict[Any, Any] = {
            vol.Required(
                PRICE_KIND_FIELD,
                description={"suggested_value": suggested_kind},
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    mode=selector.SelectSelectorMode.LIST,
                    translation_key="price_kind",
                    options=kinds,
                )
            )
        }
        advanced: dict[Any, Any] = {}
        if integrations:
            integration_options = [
                selector.SelectOptionDict(value=profile.key, label=_profile_label(profile))
                for profile in integrations
            ]
            basic[vol.Optional(CONF_PROFILE, description={"suggested_value": suggested_key})] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        options=integration_options,
                    )
                )
            )
            advanced[
                vol.Optional(
                    SELL_PROFILE_FIELD,
                    default=SELL_PROFILE_SAME,
                    description={"suggested_value": suggested_sell_key},
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    options=[
                        selector.SelectOptionDict(
                            value=SELL_PROFILE_SAME,
                            label="Same as import",
                        ),
                        *integration_options,
                    ],
                )
            )
        schema = _with_advanced(basic, advanced, collapsed=suggested_sell_key == SELL_PROFILE_SAME)
        uninstalled = _rank_profiles(
            unavailable_profiles(self.hass, profiles, PROFILE_KIND_PRICE),
            PRICE_INTEGRATION_ORDER,
        )
        blocked_notice = (
            f"\n\n**Installed, cannot be used as a price source**\n"
            f"- **{epf_blocked.name}** — forecast only for your bidding zone "
            "(no published exchange prices). Link an *Own price source* in "
            "Energy Price Forecast EU to use it here, or pick it on the "
            "optional price-forecast step."
            if epf_blocked is not None
            else ""
        )
        uninstalled_notice = (
            "\n\n**Not installed yet**\n"
            + "\n".join(f"- **{profile.name}**" for profile in uninstalled)
            if uninstalled
            else ""
        )
        return self.async_show_form(
            last_step=False,
            step_id=step_id,
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={
                "docs": PRICE_DOCS_URL,
                "uninstalled_profiles": blocked_notice + uninstalled_notice,
            },
        )

    async def _async_price_source_chosen(self, key: str, sell_key: str) -> ConfigFlowResult:
        if key != self._price_key:
            self._price_key = key
            self._price_profile_options = {}
            self._price_tariff.pop("buy", None)
            self._price_forecast = {}
        if sell_key != self._sell_price_key:
            self._sell_price_key = sell_key
            self._sell_price_profile_options = {}
            self._price_tariff.pop("sell", None)
        return await self.async_step_price_options()

    async def async_step_price_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        profile = self._price_profile_map()[self._price_key]
        fixed = self._price_key == PRICE_FIXED_PROFILE
        has_sell_profile = bool(self._sell_price_key)
        errors: dict[str, str] = {}

        if user_input is not None or not profile.options:
            submitted = _flatten_sections(user_input) if user_input is not None else {}
            if (
                self._price_key == PRICE_ENERGYPRICEFORECAST_PROFILE
                and (entity_id := submitted.get("entity"))
                and not _energypriceforecast_entity_has_real_prices(self.hass, str(entity_id))
            ):
                errors["entity"] = "energypriceforecast_forecast_only"
            else:
                self._price_profile_options = submitted
                if fixed:
                    if has_sell_profile:
                        self._price_profile_options.setdefault("sell_price", 0)
                        self._price_tariff["buy"] = dict(IDENTITY_TARIFF["buy"])
                        self._price_forecast = {}
                        return await self.async_step_sell_price_options()
                    self._price_tariff = {
                        side: dict(rule) for side, rule in IDENTITY_TARIFF.items()
                    }
                    self._price_forecast = {}
                    return await self._async_price_finish()
                return await self.async_step_buy_price()

        stored_price = self._price_current().get(CONF_PRICE) or {}
        stored_profile_options = (
            _flatten_sections(user_input)
            if user_input is not None
            else (
                stored_price.get(CONF_PROFILE_OPTIONS) or {}
                if stored_price.get(CONF_PROFILE) == self._price_key
                else {}
            )
        )
        skip = {"sell_price"} if fixed and has_sell_profile else frozenset()
        schema = profile.selector_schema(hass=self.hass, skip=skip)
        if self._price_key == PRICE_ENERGYPRICEFORECAST_PROFILE:
            current_entity = stored_profile_options.get("entity")
            schema = _filter_energypriceforecast_schema(
                schema, self.hass, str(current_entity) if current_entity else None
            )
        return self.async_show_form(
            last_step=fixed and not has_sell_profile and self._PRICE_FLOW_ENDS,
            step_id="price_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(schema),
                _nest_suggested(stored_profile_options, profile.advanced_keys),
            ),
            errors=errors,
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
                "heading": "Your fixed price" if fixed else f"Connect to {profile.name}",
                "lead": "**What do you pay per kWh?**\n\n" if fixed else "",
            },
        )

    async def async_step_sell_price_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        profile = self._price_profile_map()[self._sell_price_key]
        errors: dict[str, str] = {}

        if user_input is not None or not profile.options:
            submitted = _flatten_sections(user_input) if user_input is not None else {}
            if (
                self._sell_price_key == PRICE_ENERGYPRICEFORECAST_PROFILE
                and (entity_id := submitted.get("entity"))
                and not _energypriceforecast_entity_has_real_prices(self.hass, str(entity_id))
            ):
                errors["entity"] = "energypriceforecast_forecast_only"
            else:
                self._sell_price_profile_options = submitted
                return await self.async_step_sell_price()

        stored_sell = self._price_current().get(CONF_SELL_PRICE) or {}
        stored_profile_options = (
            _flatten_sections(user_input)
            if user_input is not None
            else (
                stored_sell.get(CONF_PROFILE_OPTIONS) or {}
                if stored_sell.get(CONF_PROFILE) == self._sell_price_key
                else {}
            )
        )
        schema = profile.selector_schema(hass=self.hass)
        if self._sell_price_key == PRICE_ENERGYPRICEFORECAST_PROFILE:
            current_entity = stored_profile_options.get("entity")
            schema = _filter_energypriceforecast_schema(
                schema, self.hass, str(current_entity) if current_entity else None
            )
        return self.async_show_form(
            last_step=False,
            step_id="sell_price_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(schema),
                _nest_suggested(stored_profile_options, profile.advanced_keys),
            ),
            errors=errors,
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
                "heading": f"Connect to {profile.name}",
                "lead": "",
            },
        )

    async def async_step_buy_price(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_price_side_page("buy", user_input)

    async def async_step_sell_price(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_price_side_page("sell", user_input)

    async def _async_price_side_page(
        self, side: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        defaults = (
            self._price_tariff.get(side)
            or (self._price_current().get("tariff") or {}).get(side)
            or {}
        )
        if user_input is not None:
            flat = _flatten_sections(user_input)
            errors = _tariff_errors(flat, (side,))
            if not errors:
                self._price_tariff.update(_collect_tariff(flat, (side,)))
                if side == "buy":
                    if self._sell_price_key:
                        return await self.async_step_sell_price_options()
                    return await self.async_step_sell_price()
                if self._skips_price_forecast():
                    self._price_forecast = {}
                    return await self._async_price_finish()
                return await self.async_step_price_forecast()
            defaults = {
                key: flat[f"{side}_{key}"]
                for key in (CONF_MODE, CONF_MULTIPLIER, CONF_ADDER, CONF_TEMPLATE)
                if f"{side}_{key}" in flat
            }
        integration_key = (
            self._sell_price_key if side == "sell" and self._sell_price_key else self._price_key
        )
        ends_here = side == "sell" and self._skips_price_forecast() and self._PRICE_FLOW_ENDS
        return self.async_show_form(
            last_step=ends_here,
            step_id=f"{side}_price",
            data_schema=vol.Schema(tariff_side_schema(side, defaults, advanced_open=bool(errors))),
            errors=errors,
            description_placeholders={
                "integration": self._price_profile_map()[integration_key].name,
                "docs_url": SETUP_DOCS_URL,
            },
        )

    async def async_step_price_forecast(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            provider = str(user_input.get(FORECAST_PROVIDER_FIELD) or PROVIDER_NONE)
            if provider not in ALL_PROVIDERS:
                self._price_forecast = {}
                self._price_forecast_provider = PROVIDER_NONE
                return await self._async_price_finish()
            self._price_forecast_provider = provider
            return await self.async_step_price_forecast_options()
        forecast = self._price_forecast or self._price_current().get(CONF_PRICE_FORECAST)
        return self.async_show_form(
            last_step=False,
            step_id="price_forecast",
            data_schema=vol.Schema(price_forecast_schema(forecast, hass=self.hass)),
        )

    async def async_step_price_forecast_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        provider = self._price_forecast_provider
        if user_input is not None:
            self._price_forecast = _collect_price_forecast(user_input, provider=provider)
            return await self._async_price_finish()
        forecast = self._price_forecast or self._price_current().get(CONF_PRICE_FORECAST)
        return self.async_show_form(
            last_step=self._PRICE_FLOW_ENDS,
            step_id="price_forecast_options",
            data_schema=vol.Schema(
                price_forecast_options_schema(provider, forecast, hass=self.hass)
            ),
        )


class EmhassCompanionConfigFlow(_PriceFlowMixin, ConfigFlow, domain=DOMAIN):
    """Guided setup."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._options: dict[str, Any] = {}
        self._profiles: dict[str, Profile] = {}
        self._init_price_draft()

    # -- connection -----------------------------------------------------------

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        suggested = await _async_addon_url(self.hass) or DEFAULT_URL

        if user_input is not None:
            url = user_input[CONF_URL].rstrip("/")
            version, error = await _async_validate_connection(
                self.hass, url, user_input.get(CONF_API_TOKEN, "")
            )
            if error:
                errors["base"] = error
            else:
                self._data[CONF_URL] = url
                self._data[CONF_API_TOKEN] = user_input.get(CONF_API_TOKEN, "").strip()
                self._data["emhass_version"] = version
                self._profiles = (await async_load_profiles(self.hass)).profiles
                return await self.async_step_price()
            suggested = url

        return self.async_show_form(
            last_step=False,
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_URL, default=suggested): selector.TextSelector(),
                    vol.Optional(CONF_API_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"min_version": MIN_EMHASS_VERSION},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the EMHASS address without re-running the whole wizard.

        Everything else (price/pv/load sources, tariff, battery, grid) stays
        as configured -- only connectivity is in question here, so only
        connectivity is re-checked.
        """
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        suggested = entry.data[CONF_URL]

        if user_input is not None:
            url = user_input[CONF_URL].rstrip("/")
            # Credentials are scoped to the configured address. Never reuse
            # the old token for a newly entered host or proxy path.
            token = user_input.get(
                CONF_API_TOKEN,
                entry.data.get(CONF_API_TOKEN, "") if url == suggested.rstrip("/") else "",
            ).strip()
            if user_input.get(CONF_CLEAR_API_TOKEN):
                token = ""
            version, error = await _async_validate_connection(self.hass, url, token)
            if error:
                errors["base"] = error
            else:
                # Reload, not just update: the EmhassClient built in
                # async_setup_entry captured the old address and keeps using
                # it. Updating the entry alone leaves every request going to
                # the previous host until Home Assistant restarts -- which is
                # exactly the situation someone reaches this step to fix.
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_URL: url,
                        "emhass_version": version,
                        CONF_API_TOKEN: token,
                    },
                )
            suggested = url

        return self.async_show_form(
            last_step=True,
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_URL, default=suggested): selector.TextSelector(),
                    vol.Optional(CONF_API_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(CONF_CLEAR_API_TOKEN, default=False): selector.BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={"min_version": MIN_EMHASS_VERSION},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Opened from Home Assistant's authentication repair."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input[CONF_API_TOKEN].strip()
            version, error = await _async_validate_connection(
                self.hass, entry.data[CONF_URL], token
            )
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_API_TOKEN: token, "emhass_version": version}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
            description_placeholders={"min_version": MIN_EMHASS_VERSION},
        )

    # -- price ----------------------------------------------------------------

    async def async_step_price(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_price_source_page("price", user_input)

    def _price_current(self) -> dict[str, Any]:
        return self._options

    def _price_profile_map(self) -> dict[str, Profile]:
        return self._profiles

    async def _async_price_finish(self) -> ConfigFlowResult:
        self._options[CONF_PRICE] = {
            CONF_PROFILE: self._price_key,
            CONF_PROFILE_OPTIONS: self._price_profile_options,
        }
        if self._sell_price_key:
            self._options[CONF_SELL_PRICE] = {
                CONF_PROFILE: self._sell_price_key,
                CONF_PROFILE_OPTIONS: self._sell_price_profile_options,
            }
        else:
            self._options.pop(CONF_SELL_PRICE, None)
        self._options["tariff"] = self._price_tariff
        self._options[CONF_PRICE_FORECAST] = self._price_forecast
        return await self.async_step_pv()

    # -- solar ----------------------------------------------------------------

    async def async_step_pv(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        choices = available_profiles(self.hass, self._profiles, PROFILE_KIND_PV)
        if not choices:
            # Should not happen: every kind ships an always-available profile.
            return self.async_abort(reason="no_profiles")

        errors: dict[str, str] = {}
        current_pv_entity = self._options.get(CONF_PV_ENTITY)
        if user_input is not None:
            flat = _flatten_sections(user_input)
            pv_live = flat.get(CONF_PV_ENTITY) or None
            if CONF_PROFILE in flat:
                self._options[CONF_PV] = {
                    CONF_PROFILE: flat[CONF_PROFILE],
                    CONF_PROFILE_OPTIONS: {},
                }
                if pv_live:
                    self._options[CONF_PV_ENTITY] = pv_live
                else:
                    self._options.pop(CONF_PV_ENTITY, None)
                return await self.async_step_pv_options()
            errors["base"] = "profile_required"
            current_pv_entity = pv_live

        ranked = _rank_profiles(_profiles_shown_first(PROFILE_KIND_PV, choices), PV_PROFILE_ORDER)
        return self.async_show_form(
            last_step=False,
            step_id="pv",
            data_schema=vol.Schema(
                _pv_picker_schema(
                    choices,
                    current_pv_entity=current_pv_entity,
                    advanced_open=bool(errors),
                )
            ),
            errors=errors,
            description_placeholders={
                "profiles": "\n".join(
                    f"- **{profile.name}** — {profile.description or ''}" for profile in ranked
                )
            },
        )

    async def async_step_pv_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_profile_options_step(CONF_PV, "pv_options", user_input)

    # -- load -----------------------------------------------------------------

    async def async_step_load(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        choices = available_profiles(self.hass, self._profiles, PROFILE_KIND_LOAD)
        if not choices:
            # Should not happen: every kind ships an always-available profile.
            return self.async_abort(reason="no_profiles")

        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            if CONF_PROFILE not in user_input:
                errors["base"] = "profile_required"
            elif user_input[CONF_PROFILE] == LOAD_PROFILE_CREATE_SENTINEL:
                return await self.async_step_load_create()
            else:
                self._options[CONF_LOAD] = {
                    CONF_PROFILE: user_input[CONF_PROFILE],
                    CONF_PROFILE_OPTIONS: {},
                }
                return await self.async_step_load_options()

        return self.async_show_form(
            last_step=False,
            step_id="load",
            data_schema=vol.Schema(_load_picker_schema(choices)),
            errors=errors,
        )

    async def async_step_load_create(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Build "load/sensor" against a sensor this integration creates.

        Goes on to :meth:`async_step_load_create_options` rather than
        :meth:`async_step_load_options`: the profile it configures is fixed,
        and its own "entity" option is resolved dynamically at runtime
        (EmhassConfig._resolve_net_house_load_entity) rather than stored here,
        since the sensor's own entity id does not exist yet at this point in
        the flow -- so that one option is left out of the form the next step
        shows.
        """
        if user_input is not None:
            self._options[CONF_HOUSE_LOAD_TOTAL_ENTITY] = user_input[CONF_HOUSE_LOAD_TOTAL_ENTITY]
            return await self.async_step_load_create_options()

        return self.async_show_form(
            last_step=False,
            step_id="load_create",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOUSE_LOAD_TOTAL_ENTITY): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor", device_class="power")
                    )
                }
            ),
        )

    async def async_step_load_create_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        profile = self._profiles[PROFILE_KEY_LOAD_SENSOR]
        schema = profile.selector_schema(hass=self.hass, skip={"entity"})

        user_input = _flatten_sections(user_input) if user_input is not None else None
        if user_input is not None or not schema:
            self._options[CONF_LOAD] = {
                CONF_PROFILE: PROFILE_KEY_LOAD_SENSOR,
                CONF_PROFILE_OPTIONS: user_input
                or _default_profile_options(profile, skip={"entity"}),
            }
            return await self.async_step_battery()

        return self.async_show_form(
            last_step=False,
            step_id="load_create_options",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    async def async_step_load_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_profile_options_step(CONF_LOAD, "load_options", user_input)

    # -- plant ----------------------------------------------------------------

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            errors = _battery_errors(user_input)
            if not errors:
                self._options["battery"] = _battery_blob_after_battery_form(
                    self._options.get("battery"), _battery_storage_from_input(user_input)
                )
                if soc := user_input.get(CONF_SOC_ENTITY):
                    self._options[CONF_SOC_ENTITY] = soc
                if battery_power := user_input.get(CONF_BATTERY_POWER_ENTITY):
                    self._options[CONF_BATTERY_POWER_ENTITY] = battery_power
                    self._options[CONF_BATTERY_POWER_INVERT] = bool(
                        user_input.get(CONF_BATTERY_POWER_INVERT)
                    )
                return await self.async_step_inverter_settings()

        if user_input is not None:
            defaults = _battery_form_defaults(user_input)
        else:
            # First setup: whatever the Energy dashboard already knows about
            # the battery is offered as a starting point.
            defaults = await async_energy_battery_defaults(self.hass)
        return self.async_show_form(
            last_step=False,
            step_id="battery",
            data_schema=vol.Schema(battery_schema(defaults, advanced_open="base" in errors)),
            description_placeholders={
                "round_trip": _battery_efficiency_note(
                    {**(self._options.get("battery") or {}), **defaults}
                )
            },
            errors=errors,
        )

    async def async_step_inverter_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The inverter's own limits and losses, split from the battery form."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            errors = _inverter_errors(user_input)
            if not errors:
                self._options["battery"] = _battery_blob_after_inverter_form(
                    self._options.get("battery"), _inverter_storage_from_input(user_input)
                )
                return await self.async_step_inverter()

        defaults = (
            user_input if user_input is not None else dict(self._options.get("battery") or {})
        )
        return self.async_show_form(
            last_step=False,
            step_id="inverter_settings",
            data_schema=vol.Schema(inverter_schema(defaults)),
            errors=errors,
        )

    async def async_step_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how the plan is written to hardware, if it is at all.

        Optional, and skippable with a blank answer -- the integration is
        perfectly useful read-only. It comes before the grid step rather than
        being left to Configure afterwards because the grid step asks about
        curtailment, and whether curtailment is even a question depends on the
        profile chosen here defining a curtail/uncurtail pair.
        """
        choices = available_profiles(self.hass, self._profiles, PROFILE_KIND_INVERTER)

        if user_input is not None:
            key = user_input.get(CONF_PROFILE)
            if not key or key == PROFILE_NONE:
                self._options[CONF_INVERTER] = {}
                return await self.async_step_grid()
            self._options[CONF_INVERTER] = {CONF_PROFILE: key, CONF_PROFILE_OPTIONS: {}}
            return await self.async_step_inverter_options()

        return self.async_show_form(
            last_step=False,
            step_id="inverter",
            data_schema=vol.Schema(
                {vol.Optional(CONF_PROFILE): _inverter_profile_selector(choices)}
            ),
            description_placeholders={"issues": ISSUES_URL},
        )

    async def async_step_inverter_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        profile = self._profiles[self._options[CONF_INVERTER][CONF_PROFILE]]

        user_input = _flatten_sections(user_input) if user_input is not None else None
        if user_input is not None or not profile.options:
            self._options[CONF_INVERTER][CONF_PROFILE_OPTIONS] = user_input or {}
            return await self.async_step_grid()

        return self.async_show_form(
            last_step=False,
            step_id="inverter_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(_suggested_entities(self.hass, profile), profile.advanced_keys),
            ),
            description_placeholders={"profile": profile.name, "notes": _profile_notes(profile)},
        )

    async def async_step_grid(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        submitted: dict[str, Any] = {}
        if user_input is not None:
            submitted = user_input = _flatten_sections(user_input)
            errors = _grid_errors(user_input)
        if user_input is not None and not errors:
            self._options["grid"] = _collect_grid(user_input)
            self._options.update(
                {
                    key: user_input[key]
                    for key in (
                        CONF_TIME_STEP,
                        CONF_MPC_INTERVAL,
                        CONF_HORIZON_HOURS,
                        CONF_DAYAHEAD_FALLBACK_TIME,
                    )
                }
            )
            return await self.async_step_compatibility()

        detected = await _async_detect_time_step(
            self.hass, self._profiles, self._options.get(CONF_PRICE) or {}
        )
        if detected is None and self._options.get(CONF_SELL_PRICE):
            detected = await _async_detect_time_step(
                self.hass, self._profiles, self._options.get(CONF_SELL_PRICE) or {}
            )
        defaults = {CONF_TIME_STEP: detected} if detected else {}
        return self.async_show_form(
            last_step=not bool(async_taken_standard_ids(self.hass)),
            step_id="grid",
            data_schema=vol.Schema(
                grid_schema({**defaults, **submitted}, advanced_open=bool(errors))
            ),
            errors=errors,
            description_placeholders={
                "detected_resolution": (
                    f"\n\nDetected {detected}-minute resolution from your price "
                    "source and set it as the default below — change it if "
                    "you'd rather use something else."
                )
                if detected
                else ""
            },
        )

    # -- compatibility --------------------------------------------------------

    async def async_step_compatibility(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer EMHASS's own entity ids -- but only to someone migrating.

        Shown only when those entities are already present, which is the one
        situation where the answer is not obviously "no": this user has
        dashboards, templates or automations written against those ids, and
        this option is what keeps them working. Everybody else finishes at the
        previous step and never sees this, and can still turn it on later from
        the options menu.
        """
        existing = async_taken_standard_ids(self.hass)
        if not existing:
            return self._async_finish()

        if user_input is not None:
            self._options[CONF_EMHASS_STANDARD_NAMES] = user_input[CONF_EMHASS_STANDARD_NAMES]
            return self._async_finish()

        return self.async_show_form(
            last_step=True,
            step_id="compatibility",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_EMHASS_STANDARD_NAMES, default=False
                    ): selector.BooleanSelector()
                }
            ),
            description_placeholders={
                "existing": "\n".join(f"- `{entity_id}`" for entity_id in existing)
            },
        )

    def _async_finish(self) -> ConfigFlowResult:
        return self.async_create_entry(
            title="EMHASS Companion", data=self._data, options=self._options
        )

    # -- shared profile plumbing ---------------------------------------------

    async def _async_profile_step(
        self,
        kind: str,
        option_key: str,
        step_id: str,
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        choices = available_profiles(self.hass, self._profiles, kind)
        if not choices:
            # Should not happen: every kind ships an always-available profile.
            return self.async_abort(reason="no_profiles")

        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            if CONF_PROFILE in user_input:
                self._options[option_key] = {
                    CONF_PROFILE: user_input[CONF_PROFILE],
                    CONF_PROFILE_OPTIONS: {},
                }
                return await getattr(self, f"async_step_{step_id}_options")()
            errors["base"] = "profile_required"

        order = _PROFILE_ORDER_BY_KIND.get(kind, ())
        ranked = _rank_profiles(_profiles_shown_first(kind, choices), order)
        description_placeholders = {
            "profiles": "\n".join(
                f"- **{profile.name}** — {profile.description or ''}" for profile in ranked
            )
        }
        return self.async_show_form(
            last_step=False,
            step_id=step_id,
            data_schema=vol.Schema(
                _profile_picker_schema(kind, choices, advanced_open=bool(errors))
            ),
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def _async_profile_options_step(
        self, option_key: str, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        profile = self._profiles[self._options[option_key][CONF_PROFILE]]
        next_step = {
            CONF_PV: self.async_step_load,
            CONF_LOAD: self.async_step_battery,
        }[option_key]

        if not profile.options:
            return await next_step()

        if user_input is not None:
            self._options[option_key][CONF_PROFILE_OPTIONS] = _flatten_sections(user_input)
            return await next_step()

        return self.async_show_form(
            last_step=False,
            step_id=step_id,
            data_schema=vol.Schema(profile.selector_schema(hass=self.hass)),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    # -- options and subentries -----------------------------------------------

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> EmhassCompanionOptionsFlow:
        return EmhassCompanionOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Deferrable loads are subentries, not a count.

        Each load then gets its own device page, its own entities and
        independent removal -- none of which a "number of deferrable loads"
        setting can offer. Thermal loads are a type of their own so the UI
        offers "Add thermal load" as its own button, with its own questions.
        """
        types: dict[str, type[ConfigSubentryFlow]] = {
            SUBENTRY_TYPE_DEFERRABLE: DeferrableLoadSubentryFlow,
            SUBENTRY_TYPE_THERMAL: ThermalLoadSubentryFlow,
            SUBENTRY_TYPE_LOAD_GROUP: LoadGroupSubentryFlow,
        }
        # The multi-battery beta: hidden until switched on under Advanced, and
        # still offered while any Inverter subentry exists so one can be edited
        # or removed after the toggle goes off again.
        if config_entry.options.get(CONF_FLEET_ENABLED) or any(
            subentry.subentry_type == SUBENTRY_TYPE_INVERTER
            for subentry in config_entry.subentries.values()
        ):
            types[SUBENTRY_TYPE_INVERTER] = InverterSubentryFlow
        # The first inverter's row, offered while it exists (so it can be
        # edited) or should exist (so a deleted one can be brought back).
        if primary_inverter_subentry_id(config_entry) or primary_inverter_row_wanted(config_entry):
            types[SUBENTRY_TYPE_PRIMARY_INVERTER] = PrimaryInverterSubentryFlow
        return types


def _optional_blank(key: str, defaults: dict[str, Any]) -> vol.Optional:
    """An optional field that can genuinely be left empty.

    A ``default`` is fatal here: voluptuous fills the absent key with it and
    hands the result to the selector, and neither ``TimeSelector`` nor
    ``EntitySelector`` accepts an empty string -- so an empty default made a
    blank field fail with "Invalid time specified:" / "Entity is neither a
    valid entity ID nor a valid UUID" before the step ever ran. That also put
    the cleanup below out of reach, since the schema runs first.

    A *suggested* value prefills the form without becoming a value the schema
    has to validate, so a blank field simply arrives as an absent key.
    """
    if (current := defaults.get(key)) in (None, ""):
        return vol.Optional(key)
    return vol.Optional(key, description={"suggested_value": current})


def deferrable_kind_schema(defaults: dict[str, Any]) -> dict[Any, Any]:
    """The two questions that decide what the rest of the form should ask.

    A config flow cannot show or hide a field in reaction to another field in
    the *same* form, so a load whose recurrence changes which settings even
    apply has to be asked in two steps. Surplus is the case that forces it: a
    load taking whatever solar is spare has no operating hours and no time
    window at all -- both are derived from the plan (see docs/surplus_loads.md)
    -- and offering boxes whose contents are never read is worse than asking
    one extra question.
    """
    return {
        # Length-checked because the name becomes the subentry title: an empty
        # string passes TextSelector, then gets stripped by _clean_deferrable,
        # and the title lookup raises KeyError instead of a form error.
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): vol.All(
            selector.TextSelector(), vol.Length(min=1)
        ),
        vol.Required(
            CONF_RECURRENCE, default=defaults.get(CONF_RECURRENCE, RECURRENCE_DAILY)
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                mode=selector.SelectSelectorMode.LIST,
                translation_key="recurrence",
                options=list(RECURRENCES),
            )
        ),
    }


DEFERRABLE_ADVANCED_KEYS: Final = frozenset(
    {
        CONF_MINIMUM_POWER,
        CONF_OVERHEAD_POWER,
        CONF_SEMI_CONTINUOUS,
        CONF_STARTUP_PENALTY,
        CONF_POWER_CHANGE_COST,
        CONF_LATER_SLOT_PENALTY,
        CONF_SINGLE_CONSTANT,
        CONF_MAX_STARTUPS,
        CONF_MINIMUM_ON_TIME,
        CONF_MINIMUM_OFF_TIME,
        CONF_STRICT_TIME_WINDOW,
        CONF_ENERGY_NEEDED,
        CONF_SURPLUS_HEADROOM,
        CONF_SURPLUS_PRIORITY,
    }
)
"""Add-load fields kept in the collapsed Advanced section.

What stays up front is what every load needs: its power, its run time and
window, and the two entities. Only used when adding -- reconfigure is short
enough to stay flat."""

THERMAL_ADVANCED_KEYS: Final = frozenset(
    {CONF_HEATING_RATE, CONF_COOLING_CONSTANT, CONF_THERMAL_INERTIA, CONF_COP_CURVE}
)
"""The thermal model's tuning. All have defaults, so the section can stay closed."""


def _split_advanced(schema: dict[Any, Any], advanced_keys: frozenset[str]) -> dict[Any, Any]:
    basic = {k: v for k, v in schema.items() if str(k) not in advanced_keys}
    advanced = {k: v for k, v in schema.items() if str(k) in advanced_keys}
    return _with_advanced(basic, advanced)


def deferrable_schema(
    defaults: dict[str, Any],
    step_minutes: int = DEFAULT_TIME_STEP,
    *,
    initial: bool = True,
    recurrence: str = RECURRENCE_DAILY,
) -> dict[Any, Any]:
    """Fields for adding or reconfiguring a deferrable load.

    Split by who owns the value afterwards. The subentry owns what the load
    *is* -- its name, its meter, what the executor switches -- and only those
    fields appear when reconfiguring. Everything the optimiser is *told* is
    owned by an entity from the moment the load exists, so that an automation
    can change it without reloading the config entry; the fields here are the
    values a new load starts from, and re-offering them later would show an
    edit box whose contents the restored entity immediately overrides.

    The name is asked in :func:`deferrable_kind_schema` when adding, alongside
    the recurrence that decides which of the fields below are worth showing.
    Reconfiguring still offers it here, since renaming a load is one of the few
    things that step is for.
    """
    schema: dict[Any, Any] = {}

    if not initial:
        schema[vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, ""))] = vol.All(
            selector.TextSelector(), vol.Length(min=1)
        )

    power_default = defaults.get(CONF_POWER_SEQUENCE) or defaults.get(CONF_NOMINAL_POWER, 2000)
    if isinstance(power_default, (list, tuple)):
        power_default = ", ".join(f"{value:g}" for value in power_default)
    elif not isinstance(power_default, str):
        power_default = f"{float(power_default):g}"
    schema[vol.Required(CONF_NOMINAL_POWER, default=power_default)] = (
        selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=10, max=100000, step=10, unit_of_measurement="W", mode="box"
            )
        )
        if recurrence == RECURRENCE_SURPLUS
        else selector.TextSelector()
    )

    if initial:
        schema.update(
            {
                # Shown unconditionally even though it only bites when the load
                # is not semi-continuous: a config flow form cannot show or hide
                # a field in reaction to another field in the same form, and the
                # same call is already made for the hybrid inverter settings
                # below. The description says when it applies.
                vol.Optional(
                    CONF_MINIMUM_POWER, default=defaults.get(CONF_MINIMUM_POWER, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=100000, step=10, unit_of_measurement="W", mode="box"
                    )
                ),
                vol.Optional(
                    CONF_OVERHEAD_POWER, default=defaults.get(CONF_OVERHEAD_POWER, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=100000, step=10, unit_of_measurement="W", mode="box"
                    )
                ),
                vol.Required(
                    CONF_SEMI_CONTINUOUS, default=defaults.get(CONF_SEMI_CONTINUOUS, True)
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_STARTUP_PENALTY, default=defaults.get(CONF_STARTUP_PENALTY, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=100, step="any", mode="box")
                ),
                vol.Optional(
                    CONF_POWER_CHANGE_COST, default=defaults.get(CONF_POWER_CHANGE_COST, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=100, step="any", mode="box")
                ),
            }
        )
        if recurrence == RECURRENCE_ON_DEMAND:
            schema[
                vol.Optional(
                    CONF_LATER_SLOT_PENALTY,
                    default=defaults.get(CONF_LATER_SLOT_PENALTY, DEFAULT_LATER_SLOT_PENALTY),
                )
            ] = selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=10, step="any", mode="box")
            )

    if initial and recurrence == RECURRENCE_SURPLUS:
        # No hours and no window: both are derived from the exported power in
        # the plan on every run. What a surplus load takes instead is an
        # optional total, and a margin against PV forecast error.
        #
        # "Must run in one unbroken block" and "Most starts per plan" are left
        # out too. Both are hard constraints, and on a broken-cloud day they
        # drive the load straight through the gap between two peaks and import
        # to satisfy themselves; the startup penalty above buys the same
        # unbroken run on the days it is actually free. Neither is gone -- both
        # are still switches on the load, for anyone who wants them.
        schema.update(
            {
                vol.Optional(
                    CONF_ENERGY_NEEDED, default=defaults.get(CONF_ENERGY_NEEDED, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=500, step=0.5, unit_of_measurement="kWh", mode="box"
                    )
                ),
                vol.Optional(
                    CONF_SURPLUS_HEADROOM,
                    default=defaults.get(CONF_SURPLUS_HEADROOM, DEFAULT_SURPLUS_HEADROOM_W),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=10000, step=50, unit_of_measurement="W", mode="box"
                    )
                ),
                # Only matters with two or more surplus loads; harmless to ask
                # unconditionally since it defaults to the existing name order.
                vol.Optional(
                    CONF_SURPLUS_PRIORITY,
                    default=defaults.get(CONF_SURPLUS_PRIORITY, DEFAULT_SURPLUS_PRIORITY),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=100, step=1, mode="box")
                ),
            }
        )
    elif initial:
        schema.update(
            {
                # Stepped by the optimisation timestep, which is the only
                # granularity EMHASS can honour for a load that is either fully
                # on or fully off (see payload.operating_timesteps).
                vol.Required(
                    CONF_OPERATING_HOURS, default=defaults.get(CONF_OPERATING_HOURS, 2)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0,
                        max=24,
                        step=round(step_minutes / 60, 4),
                        unit_of_measurement="h",
                        mode="box",
                    )
                ),
                _optional_blank(CONF_EARLIEST_START, defaults): selector.TimeSelector(),
                _optional_blank(CONF_LATEST_END, defaults): selector.TimeSelector(),
                vol.Required(
                    CONF_SINGLE_CONSTANT, default=defaults.get(CONF_SINGLE_CONSTANT, False)
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_MAX_STARTUPS, default=defaults.get(CONF_MAX_STARTUPS, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=100, step=1, mode="box")
                ),
                # Minimum dwell time once the load switches on/off, protecting
                # compressor-driven loads from short-cycling. Excluded for
                # surplus loads for the same reason as max_startups above: both
                # are hard timing constraints a broken-cloud day can make
                # infeasible against a derived, not configured, run window.
                vol.Optional(
                    CONF_MINIMUM_ON_TIME, default=defaults.get(CONF_MINIMUM_ON_TIME, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=240, step=1, unit_of_measurement="min", mode="box"
                    )
                ),
                vol.Optional(
                    CONF_MINIMUM_OFF_TIME, default=defaults.get(CONF_MINIMUM_OFF_TIME, 0)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=240, step=1, unit_of_measurement="min", mode="box"
                    )
                ),
            }
        )

    schema.update(
        {
            # Two very different kinds of "yes/no" both belong here: a numeric
            # power sensor (state_to_power reads and unit-converts it) and a
            # binary_sensor (state_to_power already treats on/off as
            # nominal-or-zero -- the same path control_entity's fallback uses).
            # Not every load has a meter; a door/vibration/current-clamp
            # binary_sensor is often all that exists.
            _optional_blank(CONF_POWER_SENSOR, defaults): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    filter=[
                        {"domain": "sensor", "device_class": "power"},
                        {"domain": "binary_sensor"},
                    ]
                )
            ),
            _optional_blank(CONF_CONTROL_ENTITY, defaults): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=list(CONTROL_ENTITY_DOMAINS))
            ),
        }
    )
    schema.update(
        {
            _optional_blank(CONF_AVAILABILITY_SCHEDULE, defaults): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="schedule")
            ),
            _optional_blank(CONF_POWER_CONTROL_ENTITY, defaults): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="number")
            ),
        }
    )
    if not initial or recurrence != RECURRENCE_SURPLUS:
        schema[
            vol.Optional(
                CONF_STRICT_TIME_WINDOW,
                default=defaults.get(CONF_STRICT_TIME_WINDOW, False),
            )
        ] = selector.BooleanSelector()
    return _split_advanced(schema, DEFERRABLE_ADVANCED_KEYS) if initial else schema


def thermal_schema(
    defaults: dict[str, Any], step_minutes: int = DEFAULT_TIME_STEP, *, initial: bool = True
) -> dict[Any, Any]:
    """Fields for adding or reconfiguring a thermal load.

    A thermal load is one whose *temperature* the optimiser controls rather
    than its run time: a heat pump, storage heating, an air conditioner. The
    same ownership split as :func:`deferrable_schema` applies -- the subentry
    owns what the load is (its name, its sensors, whether it heats or cools),
    while everything the optimiser is told (comfort band, physics) becomes a
    control on the load's page from the moment it exists.

    ``step_minutes`` is accepted for signature parity with
    :func:`deferrable_schema` -- nothing here is quantised by the timestep.
    """
    schema: dict[Any, Any] = {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): vol.All(
            selector.TextSelector(), vol.Length(min=1)
        ),
        # The room (or tank) the comfort band applies to. Optional but strongly
        # recommended: without it every plan starts from EMHASS's default
        # start temperature instead of the actual room.
        _optional_blank(CONF_TEMPERATURE_SENSOR, defaults): selector.EntitySelector(
            selector.EntitySelectorConfig(
                filter=[{"domain": "sensor", "device_class": "temperature"}]
            )
        ),
        vol.Required(
            CONF_SENSE, default=defaults.get(CONF_SENSE, SENSE_HEAT)
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key="sense",
                options=list(SENSES),
            )
        ),
    }

    if initial:
        schema.update(
            {
                vol.Required(
                    CONF_NOMINAL_POWER, default=defaults.get(CONF_NOMINAL_POWER, 2000)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=10, max=100000, step=10, unit_of_measurement="W", mode="box"
                    )
                ),
                vol.Required(
                    CONF_COMFORT_TEMPERATURE,
                    default=defaults.get(CONF_COMFORT_TEMPERATURE, DEFAULT_COMFORT_TEMPERATURE),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_THERMAL_TEMPERATURE,
                        max=MAX_THERMAL_TEMPERATURE,
                        step=0.1,
                        unit_of_measurement="°C",
                        mode="box",
                    )
                ),
                vol.Required(
                    CONF_SETBACK_TEMPERATURE,
                    default=defaults.get(CONF_SETBACK_TEMPERATURE, DEFAULT_SETBACK_TEMPERATURE),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_THERMAL_TEMPERATURE,
                        max=MAX_THERMAL_TEMPERATURE,
                        step=0.1,
                        unit_of_measurement="°C",
                        mode="box",
                    )
                ),
                vol.Required(
                    CONF_MAX_TEMPERATURE,
                    default=defaults.get(CONF_MAX_TEMPERATURE, DEFAULT_MAX_TEMPERATURE),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_THERMAL_TEMPERATURE,
                        max=MAX_THERMAL_TEMPERATURE,
                        step=0.1,
                        unit_of_measurement="°C",
                        mode="box",
                    )
                ),
                vol.Required(
                    CONF_COMFORT_START,
                    default=defaults.get(CONF_COMFORT_START, str(DEFAULT_COMFORT_START)),
                ): selector.TimeSelector(),
                vol.Required(
                    CONF_COMFORT_END,
                    default=defaults.get(CONF_COMFORT_END, str(DEFAULT_COMFORT_END)),
                ): selector.TimeSelector(),
                vol.Required(
                    CONF_HEATING_RATE,
                    default=defaults.get(CONF_HEATING_RATE, DEFAULT_HEATING_RATE),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0.1, max=20, step="any", unit_of_measurement="°C/h", mode="box"
                    )
                ),
                vol.Required(
                    CONF_COOLING_CONSTANT,
                    default=defaults.get(CONF_COOLING_CONSTANT, DEFAULT_COOLING_CONSTANT),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0, max=2, step="any", mode="box")
                ),
                vol.Optional(
                    CONF_THERMAL_INERTIA,
                    default=defaults.get(CONF_THERMAL_INERTIA, DEFAULT_THERMAL_INERTIA),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=6, step=0.25, unit_of_measurement="h", mode="box"
                    )
                ),
            }
        )

    schema.update(
        {
            _optional_blank(CONF_POWER_SENSOR, defaults): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    filter=[
                        {"domain": "sensor", "device_class": "power"},
                        {"domain": "binary_sensor"},
                    ]
                )
            ),
            _optional_blank(CONF_CONTROL_ENTITY, defaults): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=list(CONTROL_ENTITY_DOMAINS))
            ),
            _optional_blank(CONF_COP_CURVE, defaults): selector.TextSelector(),
        }
    )
    return _split_advanced(schema, THERMAL_ADVANCED_KEYS) if initial else schema


def thermal_kind_schema(defaults: dict[str, Any]) -> dict[Any, Any]:
    """Choose the thermal model once, before asking model-specific questions."""
    return {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): vol.All(
            selector.TextSelector(), vol.Length(min=1)
        ),
        vol.Required(
            CONF_THERMAL_MODEL,
            default=defaults.get(CONF_THERMAL_MODEL, THERMAL_MODEL_ROOM),
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key="thermal_model",
                options=[
                    THERMAL_MODEL_ROOM,
                    THERMAL_MODEL_HEAT_PUMP_ROOM,
                    THERMAL_MODEL_WATER_TANK,
                ],
            )
        ),
    }


class _FiniteNumberSelector(selector.NumberSelector):
    """Keep number-selector serialization while rejecting nonfinite input."""

    def __call__(self, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise vol.Invalid("Expected a finite number")
        try:
            finite = math.isfinite(value)
        except OverflowError as err:
            raise vol.Invalid("Expected a finite number") from err
        if not finite:
            raise vol.Invalid("Expected a finite number")
        return super().__call__(value)


def water_tank_schema(
    defaults: dict[str, Any], step_minutes: int = DEFAULT_TIME_STEP, *, initial: bool = True
) -> dict[Any, Any]:
    """Immersion tank settings, with entity-owned values offered only at creation."""
    room_fields = thermal_schema(defaults, step_minutes, initial=initial)
    excluded = {
        CONF_SENSE,
        CONF_NAME,
        ADVANCED_SECTION,
        CONF_COMFORT_START,
        CONF_COMFORT_END,
        CONF_COP_CURVE,
    }
    if not initial:
        excluded.discard(CONF_NAME)
    schema = {key: value for key, value in room_fields.items() if str(key) not in excluded}
    schema.pop(next(key for key in schema if str(key) == CONF_TEMPERATURE_SENSOR))
    sensor_key = (
        vol.Required(CONF_TEMPERATURE_SENSOR, default=defaults[CONF_TEMPERATURE_SENSOR])
        if defaults.get(CONF_TEMPERATURE_SENSOR)
        else vol.Required(CONF_TEMPERATURE_SENSOR)
    )
    schema[sensor_key] = selector.EntitySelector(
        selector.EntitySelectorConfig(filter=[{"domain": "sensor", "device_class": "temperature"}])
    )
    if initial:
        for field, temperature in (
            (CONF_SETBACK_TEMPERATURE, 50),
            (CONF_COMFORT_TEMPERATURE, 60),
            (CONF_MAX_TEMPERATURE, 65),
        ):
            previous = next(key for key in schema if str(key) == field)
            validator = schema.pop(previous)
            schema[vol.Required(field, default=defaults.get(field, temperature))] = validator
    volume_key = vol.Required(
        CONF_TANK_VOLUME, default=defaults.get(CONF_TANK_VOLUME, DEFAULT_TANK_VOLUME)
    )
    schema[volume_key] = selector.NumberSelector(
        selector.NumberSelectorConfig(min=0.1, step="any", unit_of_measurement="L", mode="box")
    )
    periods = _stored_tank_periods(defaults)
    schema[vol.Required(CONF_HOT_WATER_PERIOD_COUNT, default=len(periods) or 1)] = vol.All(
        _FiniteNumberSelector(
            selector.NumberSelectorConfig(min=1, max=MAX_HOT_WATER_PERIODS, step=1, mode="box")
        ),
        vol.In(range(1, MAX_HOT_WATER_PERIODS + 1)),
    )
    basic = {
        key: _FiniteNumberSelector(value.config)
        if isinstance(value, selector.NumberSelector)
        else value
        for key, value in schema.items()
    }
    if not initial:
        return basic
    # All three are entity-owned from here on, so only the first setup offers them.
    return _with_advanced(
        basic,
        {
            vol.Required(
                CONF_STANDBY_LOSS, default=defaults.get(CONF_STANDBY_LOSS, 60)
            ): _FiniteNumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=1000, step="any", unit_of_measurement="W", mode="box"
                )
            ),
            vol.Required(
                CONF_HEATER_COP, default=defaults.get(CONF_HEATER_COP, DEFAULT_HEATER_COP)
            ): _FiniteNumberSelector(
                selector.NumberSelectorConfig(min=0.1, max=10, step="any", mode="box")
            ),
            vol.Required(
                CONF_COMFORT_PENALTY,
                default=defaults.get(CONF_COMFORT_PENALTY, DEFAULT_COMFORT_PENALTY),
            ): _FiniteNumberSelector(
                selector.NumberSelectorConfig(min=0, max=1000, step="any", mode="box")
            ),
        },
    )


def heat_pump_room_schema(
    defaults: dict[str, Any], step_minutes: int = DEFAULT_TIME_STEP, *, initial: bool = True
) -> dict[Any, Any]:
    """A room heated by a heat pump, described by EMHASS's ``thermal_battery`` model.

    No entity owns the building and heat pump settings, so they stay here on
    every edit. The power and comfort band become controls, as for a Room,
    and are offered only at creation.
    """
    room_fields = thermal_schema(defaults, step_minutes, initial=initial)
    excluded = {CONF_SENSE, CONF_NAME, ADVANCED_SECTION, CONF_COP_CURVE, CONF_TEMPERATURE_SENSOR}
    if not initial:
        excluded.discard(CONF_NAME)
    entity_fields = {CONF_POWER_SENSOR, CONF_CONTROL_ENTITY}
    schema = {
        key: value for key, value in room_fields.items() if str(key) not in excluded | entity_fields
    }
    sensor_key = (
        vol.Required(CONF_TEMPERATURE_SENSOR, default=defaults[CONF_TEMPERATURE_SENSOR])
        if defaults.get(CONF_TEMPERATURE_SENSOR)
        else vol.Required(CONF_TEMPERATURE_SENSOR)
    )
    schema[sensor_key] = selector.EntitySelector(
        selector.EntitySelectorConfig(filter=[{"domain": "sensor", "device_class": "temperature"}])
    )

    def number(key: str, default: float | None, **config: Any) -> tuple[Any, Any]:
        value = defaults.get(key, default)
        field = vol.Required(key) if value is None else vol.Required(key, default=value)
        return field, _FiniteNumberSelector(
            selector.NumberSelectorConfig(step="any", mode="box", **config)
        )

    def optional_number(key: str, **config: Any) -> tuple[Any, Any]:
        """Blank means unset, so the stored value is a suggestion, not a default."""
        value = defaults.get(key)
        return (
            vol.Optional(key, description={"suggested_value": value})
            if value is not None
            else vol.Optional(key),
            _FiniteNumberSelector(selector.NumberSelectorConfig(step="any", mode="box", **config)),
        )

    schema.update(
        dict(
            (
                number(CONF_THERMAL_MASS, None, min=0.1, max=10000, unit_of_measurement="m³"),
                number(CONF_FLOOR_AREA, None, min=1, max=10000, unit_of_measurement="m²"),
                number(
                    CONF_SPECIFIC_HEATING_DEMAND,
                    None,
                    min=0,
                    max=1000,
                    unit_of_measurement="kWh/m²",
                ),
                number(
                    CONF_SUPPLY_TEMPERATURE,
                    DEFAULT_SUPPLY_TEMPERATURE,
                    min=20,
                    max=80,
                    unit_of_measurement="°C",
                ),
            )
        )
    )
    schema[_optional_blank(CONF_HEATING_CURVE, defaults)] = selector.TextSelector()
    schema.update({key: value for key, value in room_fields.items() if str(key) in entity_fields})
    basic = {
        key: _FiniteNumberSelector(value.config)
        if isinstance(value, selector.NumberSelector)
        and not isinstance(value, _FiniteNumberSelector)
        else value
        for key, value in schema.items()
    }
    return _with_advanced(
        basic,
        dict(
            (
                number(CONF_CARNOT_EFFICIENCY, DEFAULT_CARNOT_EFFICIENCY, min=0.05, max=1),
                optional_number(CONF_CONSTANT_COP, min=1, max=8),
                optional_number(CONF_SOURCE_TEMPERATURE, min=-30, max=40, unit_of_measurement="°C"),
                number(
                    CONF_BASE_TEMPERATURE,
                    DEFAULT_BASE_TEMPERATURE,
                    min=5,
                    max=30,
                    unit_of_measurement="°C",
                ),
                number(CONF_ANNUAL_HDD, DEFAULT_ANNUAL_HDD, min=1, max=10000),
                number(
                    CONF_INERTIA_TIME_CONSTANT,
                    DEFAULT_INERTIA_HOURS,
                    min=0,
                    max=MAX_INERTIA_HOURS,
                    unit_of_measurement="h",
                ),
                optional_number(CONF_WINDOW_AREA, min=0, max=1000, unit_of_measurement="m²"),
                optional_number(
                    CONF_MAX_THERMAL_POWER, min=100, max=100000, unit_of_measurement="W"
                ),
                number(CONF_SHGC, DEFAULT_SHGC, min=0, max=1),
            )
        ),
    )


def _stored_tank_periods(defaults: dict[str, Any]) -> list[dict[str, Any]]:
    """Offer legacy consumption as one period without changing it on read."""
    if CONF_HOT_WATER_PERIODS in defaults:
        periods = defaults[CONF_HOT_WATER_PERIODS]
        return (
            [dict(period) for period in periods if isinstance(period, dict)][:MAX_HOT_WATER_PERIODS]
            if isinstance(periods, list)
            else []
        )
    fields = (CONF_DRAW_START, CONF_DRAW_END, CONF_DRAW_ENERGY)
    return (
        [{field: defaults[field] for field in fields}]
        if all(field in defaults for field in fields)
        else []
    )


def water_tank_period_schema(defaults: dict[str, Any]) -> dict[Any, Any]:
    """One repeatable setup page; consumption is per period, not per day."""
    schema = {
        vol.Optional(CONF_NAME, default=defaults.get(CONF_NAME, "")): selector.TextSelector(),
        vol.Optional("enabled", default=defaults.get("enabled", True)): selector.BooleanSelector(),
    }
    for field in (CONF_DRAW_START, CONF_DRAW_END, CONF_DRAW_ENERGY):
        key = (
            vol.Required(field, default=defaults[field])
            if field in defaults
            else vol.Required(field)
        )
        schema[key] = (
            _FiniteNumberSelector(
                selector.NumberSelectorConfig(
                    min=0, step="any", unit_of_measurement="kWh", mode="box"
                )
            )
            if field == CONF_DRAW_ENERGY
            else selector.TimeSelector()
        )
    return schema


def _clean_deferrable(user_input: dict[str, Any]) -> dict[str, Any]:
    """Drop empty optional fields so absent means "unset", not "midnight"."""
    data = {key: value for key, value in user_input.items() if value not in (None, "")}
    if CONF_NOMINAL_POWER in data:
        from .deferrable import parse_power

        values = parse_power(data[CONF_NOMINAL_POWER])
        data[CONF_NOMINAL_POWER] = max(values)
        if len(values) > 1:
            data[CONF_POWER_SEQUENCE] = list(values)
    return data


class DeferrableLoadSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure one deferrable load."""

    _schema = staticmethod(deferrable_schema)
    _kind_schema: Any = staticmethod(deferrable_kind_schema)
    """The first step's fields, or None for a load type with only one step."""

    _kind: dict[str, Any]
    """What the first step answered, carried into the second."""

    # Optional entity pickers that a reconfigure may clear: a blank field
    # arrives as an absent key, and must *remove* the stored value rather than
    # leave it behind.
    _clearable_keys: tuple[str, ...] = (
        CONF_POWER_SENSOR,
        CONF_CONTROL_ENTITY,
        CONF_AVAILABILITY_SCHEDULE,
        CONF_POWER_CONTROL_ENTITY,
    )

    @property
    def _step_minutes(self) -> int:
        return int(self._get_entry().options.get(CONF_TIME_STEP, DEFAULT_TIME_STEP))

    def _form_errors(self, data: dict[str, Any]) -> dict[str, str]:
        """Problems with a submitted form that its selectors cannot catch."""
        from homeassistant.exceptions import ServiceValidationError

        from .deferrable import expand_power, parse_power

        if power_control := data.get(CONF_POWER_CONTROL_ENTITY):
            if not data.get(CONF_CONTROL_ENTITY):
                return {CONF_POWER_CONTROL_ENTITY: "power_control_needs_switch"}
            # Only a number that is readable right now can be judged; one that
            # is offline while the form is filled in is checked at plan time.
            state = self.hass.states.get(power_control)
            if (
                state is not None
                and state.state not in ("unknown", "unavailable")
                and state.attributes.get("unit_of_measurement") not in ("W", "kW")
            ):
                return {CONF_POWER_CONTROL_ENTITY: "power_control_needs_power_unit"}
        if CONF_NOMINAL_POWER not in data:
            return {}
        try:
            values = parse_power(data[CONF_NOMINAL_POWER])
            if len(values) > 1:
                if data.get(CONF_RECURRENCE, RECURRENCE_DAILY) == RECURRENCE_SURPLUS:
                    return {CONF_NOMINAL_POWER: "sequence_not_supported"}
                expand_power(values, float(data.get(CONF_OPERATING_HOURS, 0)), self._step_minutes)
        except ServiceValidationError:
            return {CONF_NOMINAL_POWER: "invalid_power_sequence"}
        return {}

    def _placeholders(self) -> dict[str, str]:
        """Values the form's own text refers to.

        The timestep is worth stating outright: it is the granularity of every
        answer EMHASS can give, and it is configured two menus away from here.
        """
        step = self._step_minutes
        return {"time_step": str(step), "time_step_hours": f"{step / 60:g}"}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self._kind_schema is None:
            # One step: nothing asked here changes which fields follow.
            if user_input is not None:
                return self._create(_clean_deferrable(_flatten_sections(user_input)))
            return self.async_show_form(
                last_step=True,
                step_id="user",
                data_schema=vol.Schema(self._schema({}, self._step_minutes)),
                description_placeholders=self._placeholders(),
            )

        if user_input is not None:
            self._kind = _clean_deferrable(user_input)
            return await self.async_step_settings()

        return self.async_show_form(
            last_step=False,
            step_id="user",
            data_schema=vol.Schema(self._kind_schema({})),
            description_placeholders=self._placeholders(),
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The fields the recurrence chosen in the first step actually uses."""
        if user_input is not None:
            flat = {**self._kind, **_flatten_sections(user_input)}
            if errors := self._form_errors(flat):
                return self.async_show_form(
                    step_id="settings",
                    data_schema=vol.Schema(
                        self._schema(
                            flat,
                            self._step_minutes,
                            recurrence=self._kind.get(CONF_RECURRENCE, RECURRENCE_DAILY),
                        )
                    ),
                    errors=errors,
                    description_placeholders=self._placeholders(),
                )
            return self._create(_clean_deferrable(flat))

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                self._schema(
                    {},
                    self._step_minutes,
                    recurrence=self._kind.get(CONF_RECURRENCE, RECURRENCE_DAILY),
                )
            ),
            description_placeholders=self._placeholders(),
        )

    def _create(self, data: dict[str, Any]) -> SubentryFlowResult:
        # Entities for a load are built once, in async_setup_entry, from
        # entry.runtime_data.loads.all() -- creating a subentry here does
        # not by itself add anything. __init__.py's SIGNAL_CONFIG_ENTRY_CHANGED
        # listener is what schedules the reload, and deliberately not this
        # step: ConfigSubentryFlowManager.async_finish_flow only calls
        # async_add_subentry *after* this step returns, so reloading from
        # here would race it -- sometimes running before the subentry
        # exists to be picked up.
        return self.async_create_entry(title=data[CONF_NAME], data=data)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        entry = self._get_entry()
        runtime = getattr(entry, "runtime_data", None)
        load = (
            runtime.loads.get(subentry.subentry_id)
            if runtime and hasattr(runtime, "loads")
            else None
        )
        defaults = dict(subentry.data)
        if load is not None:
            defaults[CONF_NOMINAL_POWER] = load.nominal_power_w
            # The live Power, not the subentry's frozen seed: the Power text
            # entity may have been edited since.
            if load.is_sequence:
                defaults[CONF_POWER_SEQUENCE] = list(load.power_sequence)
            else:
                defaults.pop(CONF_POWER_SEQUENCE, None)
            defaults[CONF_OPERATING_HOURS] = load.operating_hours
            defaults[CONF_RECURRENCE] = load.recurrence

        if user_input is not None:
            # The fields this step no longer offers are still part of the
            # subentry -- they are what a load starts from, and dropping them
            # here would reset a load to the defaults on its next reload.
            submitted = {**defaults, **user_input}
            for key in self._clearable_keys:
                if key not in user_input:
                    submitted.pop(key, None)
            if errors := self._form_errors(submitted):
                return self.async_show_form(
                    step_id="reconfigure",
                    data_schema=vol.Schema(
                        self._schema(
                            {**subentry.data, **user_input}, self._step_minutes, initial=False
                        )
                    ),
                    errors=errors,
                    description_placeholders=self._placeholders(),
                )
            clean = _clean_deferrable(user_input)
            data = {**subentry.data, **clean}
            if CONF_NOMINAL_POWER in user_input:
                if CONF_POWER_SEQUENCE not in clean:
                    data.pop(CONF_POWER_SEQUENCE, None)
                if (clean.get(CONF_POWER_SEQUENCE) or [clean[CONF_NOMINAL_POWER]]) != (
                    defaults.get(CONF_POWER_SEQUENCE) or [defaults.get(CONF_NOMINAL_POWER)]
                ):
                    # An explicit Power edit. The reload seeds it from the
                    # subentry; the stamp stops the Power entity's restore from
                    # putting the old value back, and tells the entry to reload.
                    data[CONF_NOMINAL_POWER_EDITED_AT] = dt_util.utcnow().isoformat()

            for key in self._clearable_keys:
                if key not in user_input:
                    data.pop(key, None)
            return self.async_update_and_abort(
                self._get_entry(), subentry, title=data[CONF_NAME], data=data
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                self._schema(
                    defaults,
                    self._step_minutes,
                    initial=False,
                    **(
                        {"recurrence": defaults.get(CONF_RECURRENCE, RECURRENCE_DAILY)}
                        if self._schema is deferrable_schema
                        else {}
                    ),
                )
            ),
            description_placeholders=self._placeholders(),
        )


class ThermalLoadSubentryFlow(DeferrableLoadSubentryFlow):
    """Choose a room or immersion tank at creation; keep that model on edits."""

    _schema = staticmethod(thermal_schema)
    _kind_schema = staticmethod(thermal_kind_schema)
    _clearable_keys = (
        CONF_POWER_SENSOR,
        CONF_CONTROL_ENTITY,
        CONF_TEMPERATURE_SENSOR,
        CONF_COP_CURVE,
    )

    def _form_errors(self, data: dict[str, Any]) -> dict[str, str]:
        from homeassistant.exceptions import ServiceValidationError

        from .deferrable import parse_power

        if CONF_NOMINAL_POWER in data:
            try:
                if len(parse_power(data[CONF_NOMINAL_POWER])) > 1:
                    return {CONF_NOMINAL_POWER: "sequence_not_supported"}
            except ServiceValidationError:
                return {CONF_NOMINAL_POWER: "invalid_power_sequence"}
        try:
            parse_cop_curve(data.get(CONF_COP_CURVE))
        except ValueError:
            return {CONF_COP_CURVE: "invalid_cop_curve"}
        return {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if (
            user_input is not None
            and CONF_SENSE in user_input
            and user_input.get(CONF_THERMAL_MODEL, THERMAL_MODEL_ROOM) == THERMAL_MODEL_ROOM
        ):
            flat = _flatten_sections(user_input)
            if not self._form_errors(flat):
                return self._create(_clean_deferrable(flat))
            return self.async_show_form(
                last_step=False,
                step_id="user",
                data_schema=vol.Schema(thermal_kind_schema({}), extra=vol.ALLOW_EXTRA),
                errors={"base": "invalid_cop_curve"},
                description_placeholders=self._placeholders(),
            )
        if user_input is None:
            return self.async_show_form(
                last_step=False,
                step_id="user",
                data_schema=vol.Schema(thermal_kind_schema({}), extra=vol.ALLOW_EXTRA),
                description_placeholders=self._placeholders(),
            )
        return await super().async_step_user(
            {
                key: value
                for key, value in user_input.items()
                if key in (CONF_NAME, CONF_THERMAL_MODEL)
            }
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        model = self._kind.get(CONF_THERMAL_MODEL, THERMAL_MODEL_ROOM)
        if model == THERMAL_MODEL_ROOM:
            schema = {
                key: value
                for key, value in thermal_schema({}, self._step_minutes).items()
                if str(key) != CONF_NAME
            }
            if user_input is not None:
                flat = _flatten_sections(user_input)
                if not self._form_errors(flat):
                    return self._create({**_clean_deferrable(flat), **self._kind})
                schema = {
                    key: value
                    for key, value in thermal_schema(flat, self._step_minutes).items()
                    if str(key) != CONF_NAME
                }
                return self.async_show_form(
                    step_id="settings",
                    data_schema=vol.Schema(schema),
                    errors={"base": "invalid_cop_curve"},
                    description_placeholders=self._placeholders(),
                )
            return self.async_show_form(
                step_id="settings",
                data_schema=vol.Schema(schema),
                description_placeholders=self._placeholders(),
            )
        if model == THERMAL_MODEL_HEAT_PUMP_ROOM:
            return self._heat_pump_form("heat_pump_room", user_input, initial=True)
        return self._tank_form("water_tank", user_input, initial=True)

    async def async_step_heat_pump_room(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return self._heat_pump_form("heat_pump_room", user_input, initial=True)

    async def async_step_reconfigure_heat_pump_room(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return self._heat_pump_form("reconfigure_heat_pump_room", user_input, initial=False)

    def _heat_pump_form(
        self, step_id: str, user_input: dict[str, Any] | None, *, initial: bool
    ) -> SubentryFlowResult:
        stored = {} if initial else dict(self._get_reconfigure_subentry().data)
        schema = vol.Schema(heat_pump_room_schema(stored, self._step_minutes, initial=initial))
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = _clean_deferrable(_flatten_sections(schema(user_input)))
            except vol.Invalid as err:
                field = str(err.path[0]) if err.path else "base"
                errors["base" if field == ADVANCED_SECTION else field] = "invalid_heat_pump_value"
            else:
                merged = {**stored, **data}
                # A blank optional field clears the stored value, before validation.
                for key in (
                    CONF_POWER_SENSOR,
                    CONF_CONTROL_ENTITY,
                    CONF_HEATING_CURVE,
                    CONF_CONSTANT_COP,
                    CONF_SOURCE_TEMPERATURE,
                    CONF_WINDOW_AREA,
                    CONF_MAX_THERMAL_POWER,
                ):
                    if key not in data:
                        merged.pop(key, None)
                try:
                    curve = parse_heating_curve(merged.get(CONF_HEATING_CURVE))
                except ValueError:
                    errors[CONF_HEATING_CURVE] = "invalid_heating_curve"
                else:
                    if curve and merged.get(CONF_CONSTANT_COP) is not None:
                        errors[CONF_HEATING_CURVE] = "heating_curve_with_fixed_cop"
                    else:
                        try:
                            HeatPumpModel.from_data(merged)
                        except ValueError:
                            errors["base"] = "invalid_heat_pump_value"
                        else:
                            if initial and not (
                                data[CONF_SETBACK_TEMPERATURE]
                                <= data[CONF_COMFORT_TEMPERATURE]
                                <= data[CONF_MAX_TEMPERATURE]
                            ):
                                errors["base"] = "invalid_heat_pump_band"
                            else:
                                merged[CONF_SENSE] = SENSE_HEAT
                                if initial:
                                    return self._create({**merged, **self._kind})
                                return self.async_update_and_abort(
                                    self._get_entry(),
                                    self._get_reconfigure_subentry(),
                                    title=merged[CONF_NAME],
                                    data=merged,
                                )
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders=self._placeholders(),
        )

    async def async_step_water_tank(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return self._tank_form("water_tank", user_input, initial=True)

    def _tank_form(
        self, step_id: str, user_input: dict[str, Any] | None, *, initial: bool
    ) -> SubentryFlowResult:
        stored = {} if initial else dict(self._get_reconfigure_subentry().data)
        schema = vol.Schema(water_tank_schema(stored, self._step_minutes, initial=initial))
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = _clean_deferrable(_flatten_sections(schema(user_input)))
            except vol.Invalid as err:
                field = str(err.path[0]) if err.path else "base"
                errors["base" if field == ADVANCED_SECTION else field] = "invalid_tank_value"
            else:
                if initial and not (
                    data[CONF_SETBACK_TEMPERATURE]
                    <= data[CONF_COMFORT_TEMPERATURE]
                    <= data[CONF_MAX_TEMPERATURE]
                ):
                    errors["base"] = "invalid_tank_band"
                else:
                    self._tank_initial = initial
                    self._tank_period_count = int(data.pop(CONF_HOT_WATER_PERIOD_COUNT))
                    self._tank_existing_periods = _stored_tank_periods(stored)
                    self._tank_periods: list[dict[str, Any]] = []
                    self._tank_data = {**stored, **data}
                    if initial:
                        self._tank_data.update(self._kind)
                    for key in (CONF_POWER_SENSOR, CONF_CONTROL_ENTITY):
                        if key not in data:
                            self._tank_data.pop(key, None)
                    return self._tank_period_form(None)
        return self.async_show_form(
            last_step=False,
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders=self._placeholders(),
        )

    async def async_step_water_tank_period(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return self._tank_period_form(user_input)

    def _tank_period_form(self, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        index = len(self._tank_periods)
        defaults = (
            self._tank_existing_periods[index] if index < len(self._tank_existing_periods) else {}
        )
        schema = vol.Schema(water_tank_period_schema(defaults))
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                period = _clean_deferrable(schema(user_input))
            except vol.Invalid as err:
                errors[str(err.path[0]) if err.path else "base"] = "invalid_tank_value"
            else:
                self._tank_periods.append(period)
                if len(self._tank_periods) < self._tank_period_count:
                    return self._tank_period_form(None)
                data = {**self._tank_data, CONF_HOT_WATER_PERIODS: self._tank_periods}
                for key in (
                    CONF_DRAW_START,
                    CONF_DRAW_END,
                    CONF_DRAW_ENERGY,
                    CONF_COMFORT_START,
                    CONF_COMFORT_END,
                ):
                    data.pop(key, None)
                if self._tank_initial:
                    return self._create(data)
                return self.async_update_and_abort(
                    self._get_entry(),
                    self._get_reconfigure_subentry(),
                    title=data[CONF_NAME],
                    data=data,
                )
        return self.async_show_form(
            step_id="water_tank_period",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "period": str(index + 1),
                "count": str(self._tank_period_count),
            },
            last_step=index + 1 == self._tank_period_count,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        stored = self._get_reconfigure_subentry().data
        if stored.get(CONF_THERMAL_MODEL, THERMAL_MODEL_ROOM) == THERMAL_MODEL_WATER_TANK:
            return self._tank_form("reconfigure_water_tank", user_input, initial=False)
        if stored.get(CONF_THERMAL_MODEL) == THERMAL_MODEL_HEAT_PUMP_ROOM:
            return self._heat_pump_form("reconfigure_heat_pump_room", user_input, initial=False)
        if user_input is not None:
            user_input = {
                key: value for key, value in user_input.items() if key != CONF_THERMAL_MODEL
            }
        return await super().async_step_reconfigure(user_input)

    async def async_step_reconfigure_water_tank(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return self._tank_form("reconfigure_water_tank", user_input, initial=False)


def load_group_schema(
    defaults: dict[str, Any], load_options: list[selector.SelectOptionDict]
) -> dict[Any, Any]:
    """Fields for adding or reconfiguring a load group.

    A group is a relationship between existing deferrable-load subentries, not
    a load of its own -- it has no power, no run time, nothing the registry
    tracks. ``max_power_w`` is genuinely optional but only when mutual
    exclusion is on; that dependency is checked in the flow's step handler,
    not the schema, so the error can name the actual reason.
    """
    return {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): vol.All(
            selector.TextSelector(), vol.Length(min=1)
        ),
        vol.Required(
            CONF_GROUP_LOAD_IDS, default=defaults.get(CONF_GROUP_LOAD_IDS, [])
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                mode=selector.SelectSelectorMode.LIST,
                multiple=True,
                options=load_options,
            )
        ),
        vol.Required(
            CONF_GROUP_MUTUAL_EXCLUSION,
            default=defaults.get(CONF_GROUP_MUTUAL_EXCLUSION, False),
        ): selector.BooleanSelector(),
        _optional_blank(CONF_GROUP_MAX_POWER, defaults): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100000, step=10, unit_of_measurement="W", mode="box"
            )
        ),
    }


class LoadGroupSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure one load group.

    A group expresses a relationship between existing deferrable-load
    subentries -- a shared power budget or mutual exclusion -- rather than
    being a load itself, so it does not subclass DeferrableLoadSubentryFlow:
    the field shape is unrelated. It needs no entities of its own; Home
    Assistant already lists subentries under the integration's config entry.
    """

    def _load_options(self) -> list[selector.SelectOptionDict]:
        return [
            selector.SelectOptionDict(value=subentry_id, label=subentry.title)
            for subentry_id, subentry in self._get_entry().subentries.items()
            if subentry.subentry_type in LOAD_SUBENTRY_TYPES
        ]

    @staticmethod
    def _errors(data: dict[str, Any]) -> dict[str, str]:
        errors: dict[str, str] = {}
        if len(data.get(CONF_GROUP_LOAD_IDS, [])) < 2:
            errors[CONF_GROUP_LOAD_IDS] = "too_few_loads"
        elif not data.get(CONF_GROUP_MUTUAL_EXCLUSION) and CONF_GROUP_MAX_POWER not in data:
            errors[CONF_GROUP_MAX_POWER] = "max_power_required"
        return errors

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._errors(user_input)
            if not errors:
                return self.async_create_entry(title=user_input[CONF_NAME], data=user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(load_group_schema(user_input or {}, self._load_options())),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._errors(user_input)
            if not errors:
                return self.async_update_and_abort(
                    self._get_entry(), subentry, title=user_input[CONF_NAME], data=user_input
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                load_group_schema(user_input or dict(subentry.data), self._load_options())
            ),
            errors=errors,
        )


# -- multi-battery / multi-inverter beta ---------------------------------------

FLEET_BATTERY_BASIC_KEYS: Final = (
    "capacity_wh",
    "charge_power_max_w",
    "discharge_power_max_w",
    CONF_SOC_ENTITY,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_POWER_INVERT,
)
FLEET_BATTERY_ADVANCED_KEYS: Final = (
    "soc_min",
    "soc_max",
    "soc_target",
    CONF_CHARGE_EFFICIENCY,
    CONF_DISCHARGE_EFFICIENCY,
    CONF_BATTERY_SELF_DISCHARGE_POWER,
    CONF_BATTERY_ACTIVE_POWER_LOSS,
    CONF_WEIGHT_BATTERY_DISCHARGE,
    CONF_WEIGHT_BATTERY_CHARGE,
    CONF_BATTERY_SOC_SURPLUS_THRESHOLD,
    CONF_BATTERY_SOC_SURPLUS_COST,
    CONF_BATTERY_SOC_DEFICIT_THRESHOLD,
    CONF_BATTERY_SOC_DEFICIT_COST,
    CONF_BATTERY_SOC_FINAL_REWARD_FACTOR,
    CONF_BATTERY_STRESS_COST,
)
"""The per-battery fields of an Inverter subentry.

Everything EMHASS applies to *every* battery (grid-charge and export rules,
priority, dynamic limits, stress segments) is deliberately absent: it is set once
on the Battery form and cannot differ per battery."""

FLEET_LIMIT_BASIC_KEYS: Final = (
    CONF_INVERTER_AC_OUTPUT_MAX,
    CONF_INVERTER_AC_INPUT_MAX,
    CONF_INVERTER_PHASE,
)
FLEET_LIMIT_ADVANCED_KEYS: Final = (CONF_INVERTER_EFFICIENCY_DC_AC, CONF_INVERTER_EFFICIENCY_AC_DC)


def fleet_kind_schema(defaults: dict[str, Any], *, pv0_available: bool) -> dict[Any, Any]:
    """What is behind this inverter: a battery, solar, or both."""
    schema: dict[Any, Any] = {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): vol.All(
            selector.TextSelector(), vol.Length(min=1)
        ),
        vol.Required(
            CONF_HAS_BATTERY, default=defaults.get(CONF_HAS_BATTERY, True)
        ): selector.BooleanSelector(),
        vol.Required(
            CONF_HAS_SOLAR, default=defaults.get(CONF_HAS_SOLAR, False)
        ): selector.BooleanSelector(),
    }
    if pv0_available:
        schema[
            vol.Required(CONF_USE_PRIMARY_PV, default=defaults.get(CONF_USE_PRIMARY_PV, False))
        ] = selector.BooleanSelector()
    return schema


def fleet_battery_schema(
    defaults: dict[str, Any], *, advanced_open: bool = False
) -> dict[Any, Any]:
    """The battery behind an inverter: the Battery form without the plant-wide settings."""
    fields = _battery_fields(defaults)
    basic = {k: v for k, v in fields.items() if str(k) in FLEET_BATTERY_BASIC_KEYS}
    advanced = {k: v for k, v in fields.items() if str(k) in FLEET_BATTERY_ADVANCED_KEYS}
    return _with_advanced(basic, advanced, collapsed=not advanced_open)


def fleet_limits_schema(defaults: dict[str, Any], *, advanced_open: bool = False) -> dict[Any, Any]:
    """The inverter's own limits and losses; the hybrid toggle does not exist here."""
    fields = _inverter_fields(defaults)
    basic = {k: v for k, v in fields.items() if str(k) in FLEET_LIMIT_BASIC_KEYS}
    advanced = {k: v for k, v in fields.items() if str(k) in FLEET_LIMIT_ADVANCED_KEYS}
    return _with_advanced(basic, advanced, collapsed=not advanced_open)


def _fleet_battery_storage(user_input: dict[str, Any]) -> dict[str, Any]:
    """A submitted per-battery form as stored: percent to fractions, entities kept."""
    storage = _battery_storage_from_input(user_input)
    for key in (CONF_SOC_ENTITY, CONF_BATTERY_POWER_ENTITY):
        if user_input.get(key):
            storage[key] = user_input[key]
    if user_input.get(CONF_BATTERY_POWER_ENTITY):
        storage[CONF_BATTERY_POWER_INVERT] = bool(user_input.get(CONF_BATTERY_POWER_INVERT))
    return storage


def fleet_hybrid_hidden(entry: ConfigEntry) -> bool:
    """Whether the hybrid toggle is meaningless: EMHASS ignores it above one inverter."""
    from .fleet import build_topology_from_entry

    return len(build_topology_from_entry(entry).inverters) > 1


class InverterSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure one extra inverter and what hangs off it.

    Two questions decide the rest: is there a battery here, is there solar here.
    The inverter's role (hybrid, AC-coupled, solar-only) follows from the answers
    and EMHASS's index lists are derived from creation order, so nothing here
    asks for an index or a type.
    """

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._removed_keys: set[str] = set()
        self._pending_steps: list[str] = []
        self._pv_key: str = ""
        self._pv_profiles: dict[str, Profile] = {}
        self._control_key: str = ""
        self._control_profiles: dict[str, Profile] = {}

    @property
    def _stored(self) -> dict[str, Any]:
        if self.source == SOURCE_RECONFIGURE:
            return dict(self._get_reconfigure_subentry().data)
        return {}

    def _backend_version(self) -> str | None:
        entry = self._get_entry()
        runtime = getattr(entry, "runtime_data", None)
        coordinator = getattr(runtime, "coordinator", None)
        version = getattr(coordinator, "backend_version", None)
        return version or entry.data.get("emhass_version")

    def _pv0_available(self) -> bool:
        """The existing solar array, unless another inverter already took it over."""
        from .fleet import ForecastSource

        entry = self._get_entry()
        if not ForecastSource.from_dict(entry.options.get(CONF_PV)):
            return False
        own = (
            self._get_reconfigure_subentry().subentry_id
            if self.source == SOURCE_RECONFIGURE
            else None
        )
        return not any(
            subentry.subentry_type == SUBENTRY_TYPE_INVERTER
            and subentry.subentry_id != own
            and subentry.data.get(CONF_USE_PRIMARY_PV)
            for subentry in entry.subentries.values()
        )

    def _battery_defaults(self) -> dict[str, Any]:
        """Stored values, else battery 0's tuning (never its capacity, power or sensors)."""
        stored = self._stored.get(CONF_FLEET_BATTERY)
        if isinstance(stored, dict):
            return dict(stored)
        primary = self._get_entry().options.get("battery") or {}
        return {
            key: primary[key]
            for key in FLEET_BATTERY_ADVANCED_KEYS
            if key in primary
            and key
            not in (
                CONF_BATTERY_SOC_FINAL_REWARD_FACTOR,
                CONF_BATTERY_SELF_DISCHARGE_POWER,
                CONF_BATTERY_ACTIVE_POWER_LOSS,
            )
        }

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        version = self._backend_version()
        if version and not version_at_least(version, MIN_EMHASS_VERSION_FLEET):
            return self.async_abort(
                reason="emhass_too_old",
                description_placeholders={"min_version": MIN_EMHASS_VERSION_FLEET},
            )

        if (
            self.source != SOURCE_RECONFIGURE
            and (self._get_entry().options.get(CONF_PV) or {}).get(CONF_PROFILE)
            == PV_PROFILE_EMHASS_NATIVE
        ):
            return self.async_abort(reason="primary_pv_native")

        return await self._async_step_kind("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        version = self._backend_version()
        if version and not version_at_least(version, MIN_EMHASS_VERSION_FLEET):
            return self.async_abort(
                reason="emhass_too_old",
                description_placeholders={"min_version": MIN_EMHASS_VERSION_FLEET},
            )

        stored = self._stored
        self._data = {}
        self._removed_keys = set()
        self._pending_steps = []

        menu_options = ["details"]
        if stored.get(CONF_HAS_BATTERY):
            menu_options.append("battery")
        if stored.get(CONF_HAS_SOLAR) and not stored.get(CONF_USE_PRIMARY_PV):
            menu_options.append("solar")
        menu_options.append("limits")
        if stored.get(CONF_HAS_BATTERY):
            menu_options.append("control")
        return self.async_show_menu(step_id="reconfigure", menu_options=menu_options)

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._async_step_kind("details", user_input)

    async def _async_step_kind(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        pv0 = self._pv0_available()
        errors: dict[str, str] = {}
        if user_input is not None:
            solar = bool(user_input.get(CONF_HAS_SOLAR)) or bool(
                user_input.get(CONF_USE_PRIMARY_PV)
            )
            has_battery = bool(user_input.get(CONF_HAS_BATTERY))
            use_primary_pv = bool(user_input.get(CONF_USE_PRIMARY_PV)) and pv0
            if not has_battery and not solar:
                errors["base"] = "nothing_attached"
            else:
                name = user_input[CONF_NAME].strip()
                if self.source == SOURCE_RECONFIGURE:
                    name = name or self._get_reconfigure_subentry().title
                kind_data = {
                    CONF_NAME: name,
                    CONF_HAS_BATTERY: has_battery,
                    CONF_HAS_SOLAR: solar,
                    CONF_USE_PRIMARY_PV: use_primary_pv,
                }
                if self.source == SOURCE_RECONFIGURE:
                    stored = self._stored
                    self._data.update(kind_data)
                    self._removed_keys = set()
                    if not has_battery:
                        self._data.pop(CONF_FLEET_BATTERY, None)
                        self._data.pop(CONF_FLEET_CONTROL, None)
                        self._removed_keys.update({CONF_FLEET_BATTERY, CONF_FLEET_CONTROL})
                    if not (solar and not use_primary_pv):
                        self._data.pop(CONF_FLEET_PV, None)
                        self._removed_keys.add(CONF_FLEET_PV)
                    self._pending_steps = []
                    if has_battery and not stored.get(CONF_FLEET_BATTERY):
                        self._pending_steps.append("battery")
                    if solar and not use_primary_pv and not stored.get(CONF_FLEET_PV):
                        self._pending_steps.append("solar")
                    if has_battery and not stored.get(CONF_FLEET_BATTERY):
                        self._pending_steps.append("control")
                    if not stored.get(CONF_FLEET_LIMITS):
                        self._pending_steps.append("limits")
                else:
                    self._data = kind_data
                return await self._async_next("kind")

        return self.async_show_form(
            last_step=self.source == SOURCE_RECONFIGURE,
            step_id=step_id,
            data_schema=vol.Schema(
                fleet_kind_schema(
                    user_input or self._stored or {CONF_HAS_BATTERY: True}, pv0_available=pv0
                )
            ),
            errors=errors,
            description_placeholders={"min_version": MIN_EMHASS_VERSION_FLEET},
        )

    async def _async_next(self, after: str) -> SubentryFlowResult:
        """Skip the steps this inverter's answers make irrelevant."""
        if self.source == SOURCE_RECONFIGURE:
            if not self._pending_steps:
                return self._finish()
            step = self._pending_steps.pop(0)
            if step == "battery":
                return await self.async_step_battery()
            if step == "solar":
                return await self.async_step_solar()
            if step == "control":
                return await self.async_step_control()
            return await self.async_step_limits()
        if after == "kind" and self._data[CONF_HAS_BATTERY]:
            return await self.async_step_battery()
        if after in ("kind", "battery") and (
            self._data[CONF_HAS_SOLAR] and not self._data[CONF_USE_PRIMARY_PV]
        ):
            return await self.async_step_solar()
        if after != "control" and self._data[CONF_HAS_BATTERY]:
            return await self.async_step_control()
        return await self.async_step_limits()

    async def async_step_control(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """How this inverter's battery is commanded; blank keeps it advisory only."""
        profiles = (await async_load_profiles(self.hass)).profiles
        choices = available_profiles(self.hass, profiles, PROFILE_KIND_INVERTER)
        stored = self._stored.get(CONF_FLEET_CONTROL) or {}

        if user_input is not None:
            key = user_input.get(CONF_PROFILE)
            self._data.pop(CONF_FLEET_CONTROL, None)
            if key and key != PROFILE_NONE and key in profiles:
                self._control_key = key
                self._control_profiles = profiles
                return await self.async_step_control_options()
            self._removed_keys.add(CONF_FLEET_CONTROL)
            return await self._async_next("control")

        return self.async_show_form(
            last_step=False,
            step_id="control",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Optional(CONF_PROFILE): _inverter_profile_selector(choices)}),
                {CONF_PROFILE: stored.get(CONF_PROFILE)},
            ),
            description_placeholders={"issues": ISSUES_URL},
        )

    async def async_step_control_options(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        profile = self._control_profiles[self._control_key]
        if user_input is not None or not profile.options:
            self._removed_keys.discard(CONF_FLEET_CONTROL)
            self._data[CONF_FLEET_CONTROL] = {
                CONF_PROFILE: self._control_key,
                CONF_PROFILE_OPTIONS: _flatten_sections(user_input) if user_input else {},
            }
            return await self._async_next("control")

        stored = self._stored.get(CONF_FLEET_CONTROL) or {}
        suggested = (
            stored.get(CONF_PROFILE_OPTIONS) or {}
            if stored.get(CONF_PROFILE) == self._control_key
            else _suggested_entities(self.hass, profile)
        )
        return self.async_show_form(
            last_step=self.source == SOURCE_RECONFIGURE and not self._pending_steps,
            step_id="control_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(suggested, profile.advanced_keys),
            ),
            description_placeholders={"profile": profile.name, "notes": _profile_notes(profile)},
        )

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_sections(user_input)
            if (flat.get("capacity_wh") or 0) <= 0:
                errors["capacity_wh"] = "capacity_required"
            elif (flat.get("charge_power_max_w") or 0) <= 0 or (
                flat.get("discharge_power_max_w") or 0
            ) <= 0:
                errors["base"] = "battery_power_required"
            elif flat.get("soc_min", 0) > flat.get("soc_max", 100) or not (
                flat.get("soc_min", 0) <= flat.get("soc_target", 100) <= flat.get("soc_max", 100)
            ):
                errors["base"] = "soc_range_invalid"
            if not errors:
                self._data[CONF_FLEET_BATTERY] = _fleet_battery_storage(flat)
                return await self._async_next("battery")
            defaults = {**_battery_form_defaults(flat)}
        else:
            defaults = self._battery_defaults()
        return self.async_show_form(
            last_step=self.source == SOURCE_RECONFIGURE and not self._pending_steps,
            step_id="battery",
            data_schema=vol.Schema(fleet_battery_schema(defaults, advanced_open=bool(errors))),
            errors=errors,
        )

    async def async_step_solar(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        profiles = (await async_load_profiles(self.hass)).profiles
        choices = [
            profile
            for profile in available_profiles(self.hass, profiles, PROFILE_KIND_PV)
            if profile.key not in (PV_PROFILE_NONE, PV_PROFILE_EMHASS_NATIVE)
        ]
        if not choices:
            return self.async_abort(reason="no_profiles")

        stored = self._stored.get(CONF_FLEET_PV) or {}
        current = stored.get(CONF_PROFILE)
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_picker(user_input, current)
            if CONF_PROFILE in user_input:
                self._pv_key = user_input[CONF_PROFILE]
                self._pv_profiles = {profile.key: profile for profile in choices}
                return await self.async_step_solar_options()
            errors["base"] = "profile_required"

        ranked = _rank_profiles(_profiles_shown_first(PROFILE_KIND_PV, choices), PV_PROFILE_ORDER)
        return self.async_show_form(
            last_step=False,
            step_id="solar",
            data_schema=vol.Schema(
                _profile_picker_schema(
                    PROFILE_KIND_PV, choices, current=current, advanced_open=bool(errors)
                )
            ),
            errors=errors,
            description_placeholders={
                "profiles": "\n".join(
                    f"- **{profile.name}** — {profile.description or ''}" for profile in ranked
                )
            },
        )

    async def async_step_solar_options(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        profile = self._pv_profiles[self._pv_key]
        if user_input is not None or not profile.options:
            self._data[CONF_FLEET_PV] = {
                CONF_PROFILE: self._pv_key,
                CONF_PROFILE_OPTIONS: _flatten_sections(user_input) if user_input else {},
            }
            return await self._async_next("solar")

        stored = self._stored.get(CONF_FLEET_PV) or {}
        suggested = stored.get(CONF_PROFILE_OPTIONS) or {}
        if stored.get(CONF_PROFILE) != self._pv_key:
            suggested = {}
        return self.async_show_form(
            last_step=self.source == SOURCE_RECONFIGURE and not self._pending_steps,
            step_id="solar_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(suggested, profile.advanced_keys),
            ),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    async def async_step_limits(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_sections(user_input)
            if (flat.get(CONF_INVERTER_AC_OUTPUT_MAX) or 0) <= 0:
                errors[CONF_INVERTER_AC_OUTPUT_MAX] = "ac_output_required"
            else:
                self._data[CONF_FLEET_LIMITS] = {
                    key: flat[key]
                    for key in (*FLEET_LIMIT_BASIC_KEYS, *FLEET_LIMIT_ADVANCED_KEYS)
                    if key in flat
                }
                return self._finish()
            defaults = flat
        else:
            defaults = dict(self._stored.get(CONF_FLEET_LIMITS) or {})
            if not defaults:
                # A battery-only inverter is AC-coupled: lossless conversion in
                # both directions would let EMHASS cycle energy for free.
                current = {**self._stored, **self._data}
                lossy = bool(current.get(CONF_HAS_BATTERY)) and not bool(
                    current.get(CONF_HAS_SOLAR)
                )
                if lossy:
                    defaults = {
                        CONF_INVERTER_EFFICIENCY_DC_AC: DEFAULT_AC_COUPLED_INVERTER_EFFICIENCY,
                        CONF_INVERTER_EFFICIENCY_AC_DC: DEFAULT_AC_COUPLED_INVERTER_EFFICIENCY,
                    }
        return self.async_show_form(
            step_id="limits",
            data_schema=vol.Schema(fleet_limits_schema(defaults, advanced_open=bool(errors))),
            errors=errors,
        )

    def _finish(self) -> SubentryFlowResult:
        if self.source == SOURCE_RECONFIGURE:
            subentry = self._get_reconfigure_subentry()
            data = dict(subentry.data)
            for key in self._removed_keys:
                data.pop(key, None)
            data.update(self._data)
            title = data.get(CONF_NAME) or subentry.title
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title=title,
                data=data,
            )
        data = dict(self._data)
        return self.async_create_entry(title=data[CONF_NAME], data=data)


_SOC_PERCENT_FIELDS = (
    "soc_min",
    "soc_max",
    "soc_target",
    # EMHASS wants these as 0-1 fractions too, so they convert on the same path
    # as the sliders above rather than being stored in the form's own percent.
    CONF_BATTERY_SOC_DEFICIT_THRESHOLD,
    CONF_BATTERY_SOC_SURPLUS_THRESHOLD,
    # A percentage of the battery's own power max, same conversion.
    "battery_dynamic_max",
)


def _derating_form_rows(stored: Any) -> list[dict[str, int]]:
    """Stored ``[[soc, fraction], ...]`` as the form's percent rows.

    Form rows already in ``{soc_pct, charge_pct}`` shape (the error-redisplay
    path) are passed through so a rejected table is not wiped.
    """
    if isinstance(stored, list) and stored and isinstance(stored[0], dict):
        return stored
    pairs = parse_charge_power_derating(stored)
    return [
        {"soc_pct": round(soc * 100), "charge_pct": round(fraction * 100)}
        for soc, fraction in pairs
    ]


def _derating_storage_from_form(rows: Any) -> list[list[float]]:
    """Form percent rows as the stored ``[[soc, fraction], ...]`` table.

    Raises ``ValueError`` when a filled row is incomplete, out of range, or
    SOC is not strictly ascending -- the same faults EMHASS would drop the
    table for, surfaced here so the form can name the field.
    """
    if not rows:
        return []
    pairs: list[list[float]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("malformed")
        soc_raw = row.get("soc_pct")
        charge_raw = row.get("charge_pct")
        if soc_raw in (None, "") and charge_raw in (None, ""):
            continue
        if soc_raw in (None, "") or charge_raw in (None, ""):
            raise ValueError("incomplete")
        soc = float(soc_raw) / 100
        fraction = float(charge_raw) / 100
        if not 0 < soc < 1 or not 0 < fraction <= 1:
            raise ValueError("range")
        pairs.append([soc, fraction])
    for previous, current in pairwise(pairs):
        if current[0] <= previous[0]:
            raise ValueError("order")
    return pairs


def _battery_storage_from_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """The battery step's form values, as stored in options (and sent to EMHASS).

    ``soc_min``/``soc_max``/``soc_target`` are entered as percent in the form
    but stored as a 0-1 fraction, matching what EMHASS's own API expects
    (see payload.py) and what the rest of the integration assumes.
    ``battery_dynamic_min`` is entered as a positive ramp-magnitude percent --
    asking for a negative slider value would be unfriendly -- but EMHASS wants
    it negative, so it gets its own sign flip rather than joining
    ``_SOC_PERCENT_FIELDS``.
    """
    result = {
        key: value / 100 if key in _SOC_PERCENT_FIELDS else value
        for key, value in user_input.items()
        if key
        not in (
            CONF_SOC_ENTITY,
            CONF_BATTERY_POWER_ENTITY,
            CONF_BATTERY_POWER_INVERT,
            CONF_PV_ENTITY,
            CONF_CHARGE_POWER_DERATING,
        )
    }
    if "battery_dynamic_min" in result:
        result["battery_dynamic_min"] = -result["battery_dynamic_min"] / 100
    try:
        derating = _derating_storage_from_form(user_input.get(CONF_CHARGE_POWER_DERATING))
    except (TypeError, ValueError):
        derating = []
    if derating:
        result[CONF_CHARGE_POWER_DERATING] = derating
    return result


def _inverter_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Reject a hybrid inverter with no AC throughput.

    The toggle defaults on and the watt fields default to 0. Sending that pair
    to EMHASS caps PV and battery at the AC bus and makes the plan infeasible.
    The fields are inert when the toggle is off, so 0 is fine then.
    """
    errors: dict[str, str] = {}
    if user_input.get(CONF_HYBRID_INVERTER, True):
        ac_output = user_input.get(CONF_INVERTER_AC_OUTPUT_MAX) or 0
        if ac_output <= 0:
            errors[CONF_INVERTER_AC_OUTPUT_MAX] = "ac_output_required"
    return errors


def _battery_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Reject a bad charge taper."""
    errors: dict[str, str] = {}
    try:
        _derating_storage_from_form(user_input.get(CONF_CHARGE_POWER_DERATING))
    except (TypeError, ValueError):
        # On "base": the field lives in the collapsed Advanced section, where a
        # field-keyed error would not be seen. The message names the field.
        errors["base"] = "derating_not_ascending"
    return errors


def _battery_form_defaults(user_input: dict[str, Any]) -> dict[str, Any]:
    """Schema defaults from a submitted battery form.

    ``battery_schema`` expects stored 0-1 fractions for the percent fields, so
    the form values go through ``_battery_storage_from_input`` first. Entity
    ids live on the options blob rather than inside ``battery``, so they are
    copied back on.
    """
    return {
        **_battery_storage_from_input(user_input),
        CONF_SOC_ENTITY: user_input.get(CONF_SOC_ENTITY) or "",
        CONF_BATTERY_POWER_ENTITY: user_input.get(CONF_BATTERY_POWER_ENTITY) or "",
        CONF_BATTERY_POWER_INVERT: bool(user_input.get(CONF_BATTERY_POWER_INVERT)),
        # Keep the submitted rows, even if they failed validation -- converting
        # through storage would drop a misordered table and wipe the form.
        CONF_CHARGE_POWER_DERATING: user_input.get(CONF_CHARGE_POWER_DERATING) or [],
    }


def _battery_efficiency_note(defaults: dict[str, Any]) -> str:
    """The round trip the four efficiency fields multiply out to.

    HA's own form renderer has no way to recalculate this as a slider moves,
    so it reflects whatever is already saved (or the schema defaults, on
    first setup) rather than updating live -- save and reopen the step to see
    a change reflected here.
    """
    charge = defaults.get(CONF_CHARGE_EFFICIENCY, DEFAULT_CHARGE_EFFICIENCY)
    discharge = defaults.get(CONF_DISCHARGE_EFFICIENCY, DEFAULT_DISCHARGE_EFFICIENCY)
    inverter_ac_dc = defaults.get(CONF_INVERTER_EFFICIENCY_AC_DC, DEFAULT_INVERTER_EFFICIENCY)
    inverter_dc_ac = defaults.get(CONF_INVERTER_EFFICIENCY_DC_AC, DEFAULT_INVERTER_EFFICIENCY)
    round_trip = charge * discharge * inverter_ac_dc * inverter_dc_ac
    return (
        f"Round trip, grid to battery and back: "
        f"{charge:.3f} x {discharge:.3f} x {inverter_ac_dc:.3f} x {inverter_dc_ac:.3f} "
        f"~= {round_trip:.0%}."
    )


BATTERY_ADVANCED_KEYS: Final = frozenset(
    {
        CONF_CHARGE_POWER_DERATING,
        CONF_BATTERY_SELF_DISCHARGE_POWER,
        CONF_BATTERY_ACTIVE_POWER_LOSS,
        CONF_CHARGE_EFFICIENCY,
        CONF_DISCHARGE_EFFICIENCY,
        CONF_WEIGHT_BATTERY_DISCHARGE,
        CONF_WEIGHT_BATTERY_CHARGE,
        CONF_BATTERY_SOC_DEFICIT_THRESHOLD,
        CONF_BATTERY_SOC_DEFICIT_COST,
        CONF_BATTERY_SOC_SURPLUS_THRESHOLD,
        CONF_BATTERY_SOC_SURPLUS_COST,
        CONF_BATTERY_SOC_FINAL_REWARD_FACTOR,
        CONF_BATTERY_STRESS_SEGMENTS,
        CONF_BATTERY_STRESS_COST,
        CONF_END_SOC_MODE,
        "soc_target",
        "no_charge_from_grid",
        "self_consume_threshold_w",
        "battery_first_priority",
        "battery_dynamic",
        "battery_dynamic_max",
        "battery_dynamic_min",
    }
)
"""Battery fields kept in the collapsed Advanced section.

Every one has a working default, so the section can stay closed."""


def battery_schema(defaults: dict[str, Any], *, advanced_open: bool = False) -> dict[Any, Any]:
    """The battery form: the everyday fields, then one collapsed Advanced section.

    ``advanced_open`` expands the section, used when a validation error names a
    field inside it so the user is not left hunting for it.
    """
    fields = _battery_fields(defaults)
    basic = {k: v for k, v in fields.items() if str(k) not in BATTERY_ADVANCED_KEYS}
    advanced = {k: v for k, v in fields.items() if str(k) in BATTERY_ADVANCED_KEYS}
    return _with_advanced(basic, advanced, collapsed=not advanced_open)


def _battery_fields(defaults: dict[str, Any]) -> dict[Any, Any]:
    return {
        vol.Required(
            "use_battery", default=defaults.get("use_battery", False)
        ): selector.BooleanSelector(),
        vol.Optional(
            "capacity_wh", default=defaults.get("capacity_wh", 0)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=1000000, step=100, unit_of_measurement="Wh", mode="box"
            )
        ),
        vol.Optional(
            "charge_power_max_w", default=defaults.get("charge_power_max_w", 0)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100000, step=100, unit_of_measurement="W", mode="box"
            )
        ),
        vol.Optional(
            "discharge_power_max_w", default=defaults.get("discharge_power_max_w", 0)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100000, step=100, unit_of_measurement="W", mode="box"
            )
        ),
        vol.Optional(
            CONF_BATTERY_SELF_DISCHARGE_POWER,
            default=defaults.get(
                CONF_BATTERY_SELF_DISCHARGE_POWER, DEFAULT_BATTERY_SELF_DISCHARGE_POWER
            ),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=5000, step=1, unit_of_measurement="W", mode="box"
            )
        ),
        vol.Optional(
            CONF_BATTERY_ACTIVE_POWER_LOSS,
            default=defaults.get(
                CONF_BATTERY_ACTIVE_POWER_LOSS, DEFAULT_BATTERY_ACTIVE_POWER_LOSS
            ),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=5000, step=1, unit_of_measurement="W", mode="box"
            )
        ),
        # SOC-dependent charge ceiling (EMHASS 0.18.3+). Repeating rows of
        # "from this SOC, charge at most this % of max". Empty is the
        # default and keeps the flat maximum above. Stored as 0-1 pairs;
        # see _derating_storage_from_form.
        vol.Optional(
            CONF_CHARGE_POWER_DERATING,
            default=_derating_form_rows(defaults.get(CONF_CHARGE_POWER_DERATING)),
        ): selector.selector(
            {
                "object": {
                    "multiple": True,
                    "fields": {
                        "soc_pct": {
                            "required": True,
                            "label": "From this charge level",
                            "selector": {
                                "number": {
                                    "min": 1,
                                    "max": 99,
                                    "step": 1,
                                    "unit_of_measurement": "%",
                                    "mode": "box",
                                }
                            },
                        },
                        "charge_pct": {
                            "required": True,
                            "label": "Charge at most",
                            "selector": {
                                "number": {
                                    "min": 1,
                                    "max": 100,
                                    "step": 1,
                                    "unit_of_measurement": "%",
                                    "mode": "box",
                                }
                            },
                        },
                    },
                }
            }
        ),
        # EMHASS's own default is True, which silently blocks the battery from
        # ever selling -- even a plan that would otherwise discharge into a
        # price spike sits idle. Default False here so export works unless
        # deliberately turned off.
        vol.Required(
            "no_discharge_to_grid", default=defaults.get("no_discharge_to_grid", False)
        ): selector.BooleanSelector(),
        # Cell-level losses, the inverter's AC/DC pair lives on the Inverter
        # step, but all four multiply together into the round trip the description text
        # above the form works out (see _battery_efficiency_note). EMHASS
        # applies these on the DC side, inside the battery itself -- separate
        # from the inverter's own conversion loss.
        vol.Optional(
            CONF_CHARGE_EFFICIENCY,
            default=defaults.get(CONF_CHARGE_EFFICIENCY, DEFAULT_CHARGE_EFFICIENCY),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0.5, max=1.0, step=0.001, mode="slider")
        ),
        vol.Optional(
            CONF_DISCHARGE_EFFICIENCY,
            default=defaults.get(CONF_DISCHARGE_EFFICIENCY, DEFAULT_DISCHARGE_EFFICIENCY),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0.5, max=1.0, step=0.001, mode="slider")
        ),
        # Cycle cost per kWh of throughput, in the tariff's own currency.
        # Both default to 0.0 (EMHASS's default): no wear cost, so the plan
        # chases any price spread at all. A box rather than a slider -- the
        # useful range is a few cents wide and varies with battery chemistry
        # and the local price spread, so there is no sensible slider scale.
        vol.Optional(
            CONF_WEIGHT_BATTERY_DISCHARGE,
            default=defaults.get(CONF_WEIGHT_BATTERY_DISCHARGE, DEFAULT_WEIGHT_BATTERY_DISCHARGE),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=10, step=0.001, mode="box")
        ),
        vol.Optional(
            CONF_WEIGHT_BATTERY_CHARGE,
            default=defaults.get(CONF_WEIGHT_BATTERY_CHARGE, DEFAULT_WEIGHT_BATTERY_CHARGE),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=10, step=0.001, mode="box")
        ),
        # Dwell costs on the SOC level, each paired with the threshold it is
        # measured from. Thresholds are sliders in percent like soc_min/soc_max
        # (converted by _battery_storage_from_input); the costs are boxes, on
        # the same reasoning as the cycle costs above. Both costs default to 0,
        # which is what keeps the pre-filled thresholds inert.
        vol.Optional(
            CONF_BATTERY_SOC_DEFICIT_THRESHOLD,
            default=round(
                defaults.get(
                    CONF_BATTERY_SOC_DEFICIT_THRESHOLD, DEFAULT_BATTERY_SOC_DEFICIT_THRESHOLD
                )
                * 100
            ),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100, step=1, unit_of_measurement="%", mode="slider"
            )
        ),
        vol.Optional(
            CONF_BATTERY_SOC_DEFICIT_COST,
            default=defaults.get(CONF_BATTERY_SOC_DEFICIT_COST, DEFAULT_BATTERY_SOC_DEFICIT_COST),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=10, step=0.001, mode="box")
        ),
        vol.Optional(
            CONF_BATTERY_SOC_SURPLUS_THRESHOLD,
            default=round(
                defaults.get(
                    CONF_BATTERY_SOC_SURPLUS_THRESHOLD, DEFAULT_BATTERY_SOC_SURPLUS_THRESHOLD
                )
                * 100
            ),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100, step=1, unit_of_measurement="%", mode="slider"
            )
        ),
        vol.Optional(
            CONF_BATTERY_SOC_SURPLUS_COST,
            default=defaults.get(CONF_BATTERY_SOC_SURPLUS_COST, DEFAULT_BATTERY_SOC_SURPLUS_COST),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=10, step=0.001, mode="box")
        ),
        vol.Optional(
            CONF_BATTERY_SOC_FINAL_REWARD_FACTOR,
            default=defaults.get(
                CONF_BATTERY_SOC_FINAL_REWARD_FACTOR, DEFAULT_BATTERY_SOC_FINAL_REWARD_FACTOR
            ),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=1, step=0.05, mode="box")
        ),
        # C-rate penalty. Segments is a solver knob rather than a plant
        # property -- bounded well below EMHASS's unbounded read because each
        # extra segment adds two constraints per timestep per battery for
        # steadily less curve accuracy.
        vol.Optional(
            CONF_BATTERY_STRESS_SEGMENTS,
            default=defaults.get(CONF_BATTERY_STRESS_SEGMENTS, DEFAULT_BATTERY_STRESS_SEGMENTS),
        ): vol.All(
            selector.NumberSelector(
                selector.NumberSelectorConfig(min=2, max=50, step=1, mode="slider")
            ),
            vol.Coerce(int),
        ),
        vol.Optional(
            CONF_BATTERY_STRESS_COST,
            default=defaults.get(CONF_BATTERY_STRESS_COST, DEFAULT_BATTERY_STRESS_COST),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=10, step=0.001, mode="box")
        ),
        # Stored, and sent to EMHASS, as a 0-1 fraction -- the form shows
        # percent because a slider labelled "0.10" is not obviously "10%".
        # See _battery_storage_from_input for the conversion back.
        vol.Optional(
            "soc_min", default=round(defaults.get("soc_min", DEFAULT_SOC_MIN) * 100)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100, step=1, unit_of_measurement="%", mode="slider"
            )
        ),
        vol.Optional(
            "soc_max", default=round(defaults.get("soc_max", DEFAULT_SOC_MAX) * 100)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100, step=1, unit_of_measurement="%", mode="slider"
            )
        ),
        vol.Optional(
            "soc_target", default=round(defaults.get("soc_target", DEFAULT_SOC_TARGET) * 100)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100, step=1, unit_of_measurement="%", mode="slider"
            )
        ),
        # How the end-of-horizon SOC target is chosen (terminal.py). Sits next
        # to soc_target because that slider feeds both non-"Same as start"
        # modes: it is the reserve floor Optimized never plans below, and the
        # exact value "Fixed %" asks for.
        vol.Optional(
            CONF_END_SOC_MODE,
            default=defaults.get(CONF_END_SOC_MODE, DEFAULT_END_SOC_MODE),
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                mode=selector.SelectSelectorMode.DROPDOWN,
                options=list(END_SOC_MODES),
                translation_key="end_soc_mode",
            )
        ),
        # Below this |P_grid|, the plan wants no grid exchange at all -- the
        # battery is handed to the inverter's own self-consumption mode
        # instead of being forced. Not the same knob as soc_min/soc_max above:
        # those are what the optimiser may plan between, this is a real-time
        # mode choice read from the plan's own grid-power column.
        vol.Optional(
            "self_consume_threshold_w",
            default=defaults.get("self_consume_threshold_w", DEFAULT_SELF_CONSUME_THRESHOLD_W),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=5000, step=50, unit_of_measurement="W", mode="box"
            )
        ),
        _optional_blank(CONF_SOC_ENTITY, defaults): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class="battery")
        ),
        # Nothing in the optimisation reads this pair; the dashboard cards do.
        # Asked for here rather than on each card so that the sensor and, more
        # to the point, which way round it counts are answered once. See
        # CONF_BATTERY_POWER_ENTITY.
        _optional_blank(CONF_BATTERY_POWER_ENTITY, defaults): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class="power")
        ),
        vol.Optional(
            CONF_BATTERY_POWER_INVERT,
            default=defaults.get(CONF_BATTERY_POWER_INVERT, False),
        ): selector.BooleanSelector(),
        # EMHASS runtime flags with no counterpart above -- appended at the end
        # rather than grouped with the fields they relate to, so the order of
        # everything above stays stable for anyone who already has this form
        # memorised.
        vol.Required(
            "no_charge_from_grid", default=defaults.get("no_charge_from_grid", False)
        ): selector.BooleanSelector(),
        vol.Required(
            "battery_first_priority",
            default=defaults.get("battery_first_priority", False),
        ): selector.BooleanSelector(),
        vol.Required(
            "battery_dynamic", default=defaults.get("battery_dynamic", False)
        ): selector.BooleanSelector(),
        vol.Optional(
            "battery_dynamic_max",
            default=round(defaults.get("battery_dynamic_max", DEFAULT_BATTERY_DYNAMIC_MAX) * 100),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=100, step=1, unit_of_measurement="%", mode="slider"
            )
        ),
        vol.Optional(
            "battery_dynamic_min",
            default=round(
                abs(defaults.get("battery_dynamic_min", DEFAULT_BATTERY_DYNAMIC_MIN)) * 100
            ),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=100, step=1, unit_of_measurement="%", mode="slider"
            )
        ),
    }


INVERTER_KEYS: Final = frozenset(
    {
        CONF_HYBRID_INVERTER,
        CONF_INVERTER_AC_OUTPUT_MAX,
        CONF_INVERTER_AC_INPUT_MAX,
        CONF_INVERTER_EFFICIENCY_DC_AC,
        CONF_INVERTER_EFFICIENCY_AC_DC,
        CONF_INVERTER_PHASE,
    }
)
"""Everything the Inverter step owns inside the stored ``battery`` options.

The values stay in ``options["battery"]`` where they always lived, so the split
is a form change only: no migration, no new storage key."""

INVERTER_ADVANCED_KEYS: Final = frozenset(
    {CONF_INVERTER_EFFICIENCY_DC_AC, CONF_INVERTER_EFFICIENCY_AC_DC}
)
"""Inverter form fields kept in the collapsed Advanced section."""


def _pv_picker_schema(
    profiles: list[Profile],
    *,
    current: str | None = None,
    current_pv_entity: str | None = None,
    advanced_open: bool = False,
) -> dict[Any, Any]:
    """Build the Solar step form: forecast source picker plus optional live PV sensor."""
    schema = _profile_picker_schema(
        PROFILE_KIND_PV, profiles, current=current, advanced_open=advanced_open
    )
    advanced = schema.pop(ADVANCED_SECTION, None)
    schema[_optional_blank(CONF_PV_ENTITY, {CONF_PV_ENTITY: current_pv_entity or ""})] = (
        selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class="power")
        )
    )
    if advanced is not None:
        schema[ADVANCED_SECTION] = advanced
    return schema


def inverter_schema(
    defaults: dict[str, Any], *, advanced_open: bool = False, hide_hybrid: bool = False
) -> dict[Any, Any]:
    """The inverter form: the AC limits, then a collapsed Advanced section.

    ``hide_hybrid`` drops the hybrid toggle on a multi-inverter site, where
    EMHASS ignores it and infers each inverter's role from what is attached.
    """
    fields = _inverter_fields(defaults)
    # The phase placement only matters to the fleet phase guard, so a single
    # inverter site never sees it.
    hidden = {CONF_HYBRID_INVERTER} if hide_hybrid else {CONF_INVERTER_PHASE}
    fields = {k: v for k, v in fields.items() if str(k) not in hidden}
    basic = {k: v for k, v in fields.items() if str(k) not in INVERTER_ADVANCED_KEYS}
    advanced = {k: v for k, v in fields.items() if str(k) in INVERTER_ADVANCED_KEYS}
    return _with_advanced(basic, advanced, collapsed=not advanced_open)


def _inverter_fields(defaults: dict[str, Any]) -> dict[Any, Any]:
    return {
        # A hybrid inverter shares one AC-side throughput limit between PV and
        # battery. Defaults on (most home battery installs are hybrids); when
        # off, the fields below are collected but never sent to EMHASS (see
        # payload.py's _hybrid_inverter_settings) -- harmless to show
        # unconditionally, matching how the battery fields above already
        # behave when "use_battery" is off. When on, _battery_errors refuses a
        # 0 W output limit rather than let it reach EMHASS as a zero-capacity
        # hybrid.
        vol.Required(
            CONF_HYBRID_INVERTER, default=defaults.get(CONF_HYBRID_INVERTER, True)
        ): selector.BooleanSelector(),
        vol.Optional(
            CONF_INVERTER_AC_OUTPUT_MAX, default=defaults.get(CONF_INVERTER_AC_OUTPUT_MAX, 0)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100000, step=100, unit_of_measurement="W", mode="box"
            )
        ),
        vol.Optional(
            CONF_INVERTER_AC_INPUT_MAX, default=defaults.get(CONF_INVERTER_AC_INPUT_MAX, 0)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100000, step=100, unit_of_measurement="W", mode="box"
            )
        ),
        # Which fuse phase the inverter is wired to. Left blank, the phase guard
        # hands this inverter's battery back to its own logic rather than guess.
        _optional_blank(CONF_INVERTER_PHASE, defaults): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(INVERTER_PHASES),
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key="inverter_phase",
            )
        ),
        vol.Optional(
            CONF_INVERTER_EFFICIENCY_DC_AC,
            default=defaults.get(CONF_INVERTER_EFFICIENCY_DC_AC, DEFAULT_INVERTER_EFFICIENCY),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0.5, max=1.0, step=0.001, mode="slider")
        ),
        vol.Optional(
            CONF_INVERTER_EFFICIENCY_AC_DC,
            default=defaults.get(CONF_INVERTER_EFFICIENCY_AC_DC, DEFAULT_INVERTER_EFFICIENCY),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0.5, max=1.0, step=0.001, mode="slider")
        ),
    }


def _inverter_storage_from_input(user_input: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in user_input.items() if key in INVERTER_KEYS}


def _battery_blob_after_battery_form(
    stored: dict[str, Any] | None, part: dict[str, Any]
) -> dict[str, Any]:
    """The stored ``battery`` blob after the Battery form is saved.

    The battery form's keys are replaced by ``part`` (so a cleared field really
    clears); the Inverter form's keys are kept as they were.
    """
    kept = {k: v for k, v in (stored or {}).items() if k in INVERTER_KEYS}
    return {**kept, **part}


def _battery_blob_after_inverter_form(
    stored: dict[str, Any] | None, part: dict[str, Any]
) -> dict[str, Any]:
    """The stored ``battery`` blob after the Inverter form is saved."""
    kept = {k: v for k, v in (stored or {}).items() if k not in INVERTER_KEYS}
    return {**kept, **part}


METERING_SECTION: Final = "meters"
"""Section key the override pickers are nested under in the form payload."""

METERING_KEYS: Final = (
    CONF_GRID_IMPORT_ENERGY_ENTITY,
    CONF_GRID_EXPORT_ENERGY_ENTITY,
    CONF_PV_ENERGY_ENTITY,
    CONF_BATTERY_CHARGE_ENERGY_ENTITY,
    CONF_BATTERY_DISCHARGE_ENERGY_ENTITY,
)
"""The five meters, in the order they are shown.

Deliberately the Energy dashboard's own grid, solar and battery sources and
nothing else, which is what lets the whole screen collapse to one switch: the
answers are already on file, so they can be resolved rather than asked for.

Two fields that the first version of this screen had are gone on purpose:

* a **grid power** sensor, as a fallback for houses with no import/export
  counters. Those houses cannot use Home Assistant's own Energy dashboard
  either, so they have already built a Riemann-sum helper -- and offering a
  second, worse integration of the same signal is a field, a code path and a
  way to be quietly less accurate, for nobody.
* a **house consumption** counter. The entry already asks for a whole-house
  power sensor for the load forecast, and the energy balance covers the rest,
  so the question could only ever be asked of people already answered.

One tuple, read by the schema, the summary and the step that collects it, so a
field can never be offered and then dropped on save.
"""


def _metering_summary(resolved: dict[str, Any], config: EmhassConfig) -> str:
    """What the switch will actually use, written out for the description.

    The screen has one control, so this text is the only thing standing between
    the user and a number they cannot trace. It names every meter, says which
    were resolved from the Energy dashboard against which came from sensors
    already configured here, and -- most importantly -- says plainly when the
    grid pair is missing, since that is the one case where turning the switch
    on produces nothing at all.
    """
    labels = {
        CONF_GRID_IMPORT_ENERGY_ENTITY: "Grid import",
        CONF_GRID_EXPORT_ENERGY_ENTITY: "Grid export",
        CONF_PV_ENERGY_ENTITY: "Solar",
        CONF_BATTERY_CHARGE_ENERGY_ENTITY: "Battery charged",
        CONF_BATTERY_DISCHARGE_ENERGY_ENTITY: "Battery discharged",
    }
    lines = [
        f"- **{label}**: `{resolved[key]}`" for key, label in labels.items() if resolved.get(key)
    ]

    # The fallbacks are not on this form at all -- they are sensors the entry
    # already has for other reasons -- so they would be invisible without this.
    # Read straight off the config rather than through build_meters, which
    # answers for a *configured* entry and returns nothing while the switch is
    # still off, i.e. exactly when this screen is being looked at.
    if not resolved.get(CONF_PV_ENERGY_ENTITY) and config.pv_live_entity:
        lines.append(f"- **Solar**: `{config.pv_live_entity}` (your live PV sensor)")
    if config.house_load_total_entity:
        lines.append(
            f"- **House consumption**: `{config.house_load_total_entity}` (your house load sensor)"
        )
    else:
        lines.append("- **House consumption**: derived from the other meters")

    missing = not (
        resolved.get(CONF_GRID_IMPORT_ENERGY_ENTITY)
        and resolved.get(CONF_GRID_EXPORT_ENERGY_ENTITY)
    )
    if missing:
        return (
            "\n\n**No grid import/export counters were found**, and they are the one "
            "requirement -- without them there is no actual cost to compare anything "
            "against. Set them under *Meters* below, or add them to your Energy "
            "dashboard first and come back."
        )
    return "\n\nUsing:\n" + "\n".join(lines)


def metering_schema(defaults: dict[str, Any]) -> dict[Any, Any]:
    """The override pickers, shown collapsed.

    Every field optional, and pre-filled with whatever was resolved, so this
    section is empty-handed only for a house the Energy dashboard could not
    answer for. Filtered to the energy device class: these are counters, and
    offering the whole sensor domain would bury them.
    """
    energy = selector.EntitySelectorConfig(domain="sensor", device_class="energy")
    return {
        _optional_blank(key, defaults): selector.EntitySelector(energy) for key in METERING_KEYS
    }


STANDARD_TIME_STEPS = ("5", "10", "15", "20", "30", "60")


def _time_step_options(defaults: dict[str, Any]) -> list[str]:
    """The dropdown presets, plus whatever was detected or already stored.

    A price source's real resolution is not guaranteed to be one of the
    common values -- keeping it in the list (rather than only reachable via
    typing it in) is what makes the auto-detected default actually show up
    as a normal, selected option instead of looking unset.
    """
    options = set(STANDARD_TIME_STEPS)
    if (current := defaults.get(CONF_TIME_STEP)) is not None:
        options.add(str(current))
    return sorted(options, key=int)


def grid_schema(defaults: dict[str, Any], *, advanced_open: bool = False) -> dict[Any, Any]:
    basic: dict[Any, Any] = {
        vol.Required(
            "grid_import_max_w",
            default=defaults.get("grid_import_max_w", DEFAULT_GRID_IMPORT_MAX),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100000, step=100, unit_of_measurement="W", mode="box"
            )
        ),
        vol.Required(
            "grid_export_max_w",
            default=defaults.get("grid_export_max_w", DEFAULT_GRID_EXPORT_MAX),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100000, step=100, unit_of_measurement="W", mode="box"
            )
        ),
        # A fixed list would leave anyone whose price source publishes at some
        # other resolution stuck rounding to the nearest preset; custom_value
        # lets them type the real number instead. Coerced and range-checked
        # here rather than left as a free string, so a typo is a form error
        # now instead of a crash reading the config entry months later.
        vol.Required(
            CONF_TIME_STEP, default=str(defaults.get(CONF_TIME_STEP, DEFAULT_TIME_STEP))
        ): vol.All(
            selector.SelectSelector(
                selector.SelectSelectorConfig(
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    options=_time_step_options(defaults),
                    custom_value=True,
                )
            ),
            vol.Coerce(int),
            vol.Range(min=1, max=180),
        ),
    }
    advanced: dict[Any, Any] = {
        # Live overrides for the two numbers above, for a connection whose
        # usable limit is not constant -- most often an unbalanced three-phase
        # service, where the fuse that binds is the worst phase's, not the sum.
        # Not filtered on device_class="power" like soc_entity/pv_entity are:
        # what belongs here is nearly always a template sensor the user wrote,
        # and those are routinely declared without a device class, which would
        # leave the picker looking empty for exactly the people who need it.
        _optional_blank(CONF_GRID_IMPORT_LIMIT_ENTITY, defaults): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        ),
        _optional_blank(CONF_GRID_EXPORT_LIMIT_ENTITY, defaults): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        ),
        # The phase guard (phase_guard.py): the main fuse and the per-phase
        # readings it is checked against. Replaces the hand-written import
        # limit template above for a three-phase house, and adds the real-time
        # charge clamp a template cannot. Unfiltered by device class for the
        # same reason as the limit sensors -- and because W, kW and A are all
        # accepted, which no single device class covers.
        **{
            _optional_blank(key, defaults): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            )
            for key in CONF_PHASE_ENTITIES
        },
        _optional_blank(CONF_MAIN_FUSE_A, defaults): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=400, step=1, unit_of_measurement="A", mode="box"
            )
        ),
        vol.Required(
            CONF_PHASE_MARGIN_A,
            default=defaults.get(CONF_PHASE_MARGIN_A, DEFAULT_PHASE_MARGIN_A),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=10, step=0.1, unit_of_measurement="A", mode="box"
            )
        ),
        vol.Required(
            CONF_PHASE_VOLTAGE_V,
            default=defaults.get(CONF_PHASE_VOLTAGE_V, DEFAULT_PHASE_VOLTAGE_V),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=100, max=260, step=1, unit_of_measurement="V", mode="box"
            )
        ),
        # Filtered on device class, unlike the phase readings: every meter
        # integration that publishes a voltage declares it, and an
        # unfiltered picker is a long list to find one sensor in.
        _optional_blank(CONF_PHASE_VOLTAGE_ENTITY, defaults): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class="voltage")
        ),
        vol.Required(
            CONF_PHASE_LIMIT_WINDOW_MIN,
            default=defaults.get(CONF_PHASE_LIMIT_WINDOW_MIN, DEFAULT_PHASE_LIMIT_WINDOW_MIN),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=120, step=5, unit_of_measurement="min", mode="box"
            )
        ),
        # The only curtailment question there is: without this, no run ever
        # produces a P_PV_curtailment column, and strategy.decide_curtailment
        # has nothing to act on.
        vol.Required(
            CONF_COMPUTE_CURTAILMENT,
            default=defaults.get(CONF_COMPUTE_CURTAILMENT, DEFAULT_COMPUTE_CURTAILMENT),
        ): selector.BooleanSelector(),
        vol.Required(
            CONF_MPC_INTERVAL,
            default=defaults.get(CONF_MPC_INTERVAL, DEFAULT_MPC_INTERVAL),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=5, max=60, step=5, unit_of_measurement="min", mode="box"
            )
        ),
        vol.Required(
            CONF_HORIZON_HOURS,
            default=defaults.get(CONF_HORIZON_HOURS, DEFAULT_HORIZON_HOURS),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=6, max=48, step=1, unit_of_measurement="h", mode="box"
            )
        ),
        vol.Required(
            CONF_DAYAHEAD_FALLBACK_TIME,
            default=defaults.get(CONF_DAYAHEAD_FALLBACK_TIME, DEFAULT_DAYAHEAD_FALLBACK_TIME),
        ): selector.TimeSelector(),
    }
    return _with_advanced(basic, advanced, collapsed=not advanced_open)


async def async_primary_inverter_title(hass: HomeAssistant, options: Mapping[str, Any]) -> str:
    """What the first inverter's row is called until the user renames it."""
    inverter = options.get(CONF_INVERTER)
    key = inverter.get(CONF_PROFILE) if isinstance(inverter, Mapping) else None
    if key and key != PROFILE_NONE:
        profile = (await async_load_profiles(hass)).profiles.get(key)
        if profile is not None and profile.name:
            # Drop the trailing "(Growatt Modbus TCP)" connection part.
            return re.sub(r"\s*\([^()]*\)\s*$", "", profile.name) or profile.name
    return DEFAULT_PRIMARY_INVERTER_TITLE


class _PrimaryInverterStepsMixin:
    """The first inverter's questions, shared by the options flow and its own row.

    Its settings live in the entry options, so both the Configure menu and the
    row on the integration page edit the same stored values through the same
    forms. Whoever hosts the steps says where the entry comes from and what
    saving means.
    """

    _inverter_key: str
    _inverter_profiles: dict[str, Profile]

    @property
    def _primary_entry(self) -> ConfigEntry:
        raise NotImplementedError

    async def _async_save_primary(self, options: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def async_step_inverter(self, user_input: dict[str, Any] | None = None) -> Any:
        """Choose how the battery is actually commanded.

        Optional. Without a profile the integration only ever reads, and the
        plan is yours to act on however you like. Advanced users can add a
        YAML profile of their own for an inverter that has no built-in
        profile, rather than being limited to the shipped choices.
        """
        options = dict(self._primary_entry.options)
        profiles = (await async_load_profiles(self.hass)).profiles
        choices = available_profiles(self.hass, profiles, PROFILE_KIND_INVERTER)

        if user_input is not None:
            key = user_input.get(CONF_PROFILE)
            if not key or key == PROFILE_NONE:
                options[CONF_INVERTER] = {}
                return await self._async_save_primary(options)
            self._inverter_key = key
            self._inverter_profiles = profiles
            return await self.async_step_inverter_options()

        current = (options.get(CONF_INVERTER) or {}).get(CONF_PROFILE) or PROFILE_NONE
        return self.async_show_form(
            last_step=False,
            step_id="inverter",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_PROFILE, description={"suggested_value": current}
                    ): _inverter_profile_selector(choices)
                }
            ),
            description_placeholders={"issues": ISSUES_URL},
        )

    async def async_step_inverter_options(self, user_input: dict[str, Any] | None = None) -> Any:
        options = dict(self._primary_entry.options)
        profile = self._inverter_profiles[self._inverter_key]

        user_input = _flatten_sections(user_input) if user_input is not None else None
        if user_input is not None or not profile.options:
            options[CONF_INVERTER] = {
                CONF_PROFILE: self._inverter_key,
                CONF_PROFILE_OPTIONS: user_input or {},
            }
            return await self._async_save_primary(options)

        # What the user already answered wins; the profile's own suggestions
        # fill the rest. Having named their inverter, they should be reading a
        # filled-in form rather than typing entity ids.
        stored = (options.get(CONF_INVERTER) or {}).get(CONF_PROFILE_OPTIONS) or {}
        prefill = {**_suggested_entities(self.hass, profile), **stored}
        return self.async_show_form(
            step_id="inverter_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(prefill, profile.advanced_keys),
            ),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> Any:
        options = dict(self._primary_entry.options)
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            errors = _battery_errors(user_input)
            if not errors:
                options["battery"] = _battery_blob_after_battery_form(
                    options.get("battery"), _battery_storage_from_input(user_input)
                )
                options[CONF_SOC_ENTITY] = user_input.get(CONF_SOC_ENTITY) or None
                options[CONF_BATTERY_POWER_ENTITY] = (
                    user_input.get(CONF_BATTERY_POWER_ENTITY) or None
                )
                options[CONF_BATTERY_POWER_INVERT] = bool(user_input.get(CONF_BATTERY_POWER_INVERT))
                return await self._async_save_primary(options)
            defaults = _battery_form_defaults(user_input)
        else:
            defaults = {
                **options.get("battery", {}),
                CONF_SOC_ENTITY: options.get(CONF_SOC_ENTITY) or "",
                CONF_BATTERY_POWER_ENTITY: options.get(CONF_BATTERY_POWER_ENTITY) or "",
                CONF_BATTERY_POWER_INVERT: bool(options.get(CONF_BATTERY_POWER_INVERT)),
            }
            # Only blanks are filled from the Energy dashboard: a stored
            # answer, even one that differs from the dashboard, always wins.
            for key, value in (await async_energy_battery_defaults(self.hass)).items():
                if not defaults.get(key):
                    defaults[key] = value
                    if key == CONF_BATTERY_POWER_ENTITY:
                        # The dashboard's sensor is EMHASS's way round.
                        defaults[CONF_BATTERY_POWER_INVERT] = False
        return self.async_show_form(
            step_id="battery",
            data_schema=vol.Schema(battery_schema(defaults, advanced_open="base" in errors)),
            description_placeholders={
                "round_trip": _battery_efficiency_note({**options.get("battery", {}), **defaults})
            },
            errors=errors,
        )

    async def async_step_inverter_settings(self, user_input: dict[str, Any] | None = None) -> Any:
        options = dict(self._primary_entry.options)
        hide_hybrid = fleet_hybrid_hidden(self._primary_entry)
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            if hide_hybrid:
                # Not asked, but kept as stored for the day the extra inverters go.
                user_input[CONF_HYBRID_INVERTER] = (options.get("battery") or {}).get(
                    CONF_HYBRID_INVERTER, True
                )
            errors = _inverter_errors(user_input)
            if not errors:
                options["battery"] = _battery_blob_after_inverter_form(
                    options.get("battery"), _inverter_storage_from_input(user_input)
                )
                return await self._async_save_primary(options)

        defaults = user_input if user_input is not None else dict(options.get("battery") or {})
        return self.async_show_form(
            step_id="inverter_settings",
            data_schema=vol.Schema(inverter_schema(defaults, hide_hybrid=hide_hybrid)),
            errors=errors,
        )


class PrimaryInverterSubentryFlow(_PrimaryInverterStepsMixin, ConfigSubentryFlow):
    """The first inverter's row on the integration page of a multi-inverter install.

    Nothing about the inverter moves: the row is a front door to the settings
    the Configure menu already edits, so the inverter's entities, devices and
    stored options are exactly what they were. Rows are made at setup; adding
    one by hand only brings back a row that was deleted.
    """

    def __init__(self) -> None:
        self._inverter_key = ""
        self._inverter_profiles = {}

    @property
    def _primary_entry(self) -> ConfigEntry:
        return self._get_entry()

    async def _async_save_primary(self, options: dict[str, Any]) -> SubentryFlowResult:
        entry = self._get_entry()
        self.hass.config_entries.async_update_entry(entry, options=options)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reconfigure_successful")

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        entry = self._get_entry()
        if primary_inverter_subentry_id(entry) is not None:
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title=await async_primary_inverter_title(self.hass, entry.options), data={}
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["name", "battery", "inverter_settings", "inverter"],
        )

    async def async_step_name(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(), subentry, title=user_input[CONF_NAME].strip() or subentry.title
            )
        return self.async_show_form(
            step_id="name",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NAME, default=subentry.title): vol.All(
                        selector.TextSelector(), vol.Length(min=1)
                    )
                }
            ),
        )


class EmhassCompanionOptionsFlow(
    _PrimaryInverterStepsMixin, _PriceFlowMixin, OptionsFlowWithReload
):
    """Retune an existing entry.

    A menu rather than a re-run of the whole wizard: changing the grid export
    limit should not mean re-answering every question about price sources.
    """

    _PRICE_FLOW_ENDS = True

    @property
    def _primary_entry(self) -> ConfigEntry:
        return self.config_entry

    async def _async_save_primary(self, options: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(data=options)

    def __init__(self) -> None:
        self._inverter_key: str = ""
        self._inverter_profiles: dict[str, Profile] = {}
        self._temperature_key: str = ""
        self._temperature_profiles: dict[str, Profile] = {}
        self._network_key: str = ""
        self._network_profiles: dict[str, Profile] = {}
        self._load_key: str = ""
        self._load_profiles: dict[str, Profile] = {}
        self._pv_key: str = ""
        self._pv_profiles: dict[str, Profile] = {}
        self._house_load_total_entity: str = ""
        self._price_profiles: dict[str, Profile] = {}
        self._init_price_draft()

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # While the first inverter has its own row, one entry points there
        # instead of repeating its three questions here.
        has_row = primary_inverter_subentry_id(self.config_entry) is not None
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "load",
                "pv",
                *(["primary_inverter"] if has_row else ["battery", "inverter_settings"]),
                "grid",
                "tariff",
                *([] if has_row else ["inverter"]),
                "temperature",
                "network",
                "metering",
                "compatibility",
                "advanced",
            ],
        )

    async def async_step_primary_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tell the user where the first inverter's settings went."""
        if user_input is not None:
            return await self.async_step_init()
        row = primary_inverter_subentry_id(self.config_entry)
        title = (
            self.config_entry.subentries[row].title
            if row is not None
            else await async_primary_inverter_title(self.hass, self.config_entry.options)
        )
        return self.async_show_form(
            step_id="primary_inverter",
            data_schema=vol.Schema({}),
            description_placeholders={"name": title},
        )

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The LP solver limits, sent with every run.

        Its own menu entry, last in the list: these are tuning knobs for a
        problem that is slow or infeasible within the time allowed, not
        something describing the house.
        """
        options = dict(self.config_entry.options)
        stored = options.get(CONF_SOLVER) or {}
        stored_fleet = options.get(CONF_FLEET_ENABLED)
        if user_input is not None:
            options[CONF_SOLVER] = {
                CONF_SOLVER_TIMEOUT: int(user_input[CONF_SOLVER_TIMEOUT]),
                CONF_SOLVER_MIP_REL_GAP: float(user_input[CONF_SOLVER_MIP_REL_GAP]),
            }
            if user_input.get(CONF_FLEET_ENABLED):
                options[CONF_FLEET_ENABLED] = True
            else:
                options.pop(CONF_FLEET_ENABLED, None)
            return self.async_create_entry(data=options)

        return self.async_show_form(
            step_id="advanced",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SOLVER_TIMEOUT,
                        default=stored.get(CONF_SOLVER_TIMEOUT, DEFAULT_SOLVER_TIMEOUT),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=5, max=240, step=1, unit_of_measurement="s", mode="box"
                        )
                    ),
                    vol.Required(
                        CONF_SOLVER_MIP_REL_GAP,
                        default=stored.get(CONF_SOLVER_MIP_REL_GAP, DEFAULT_SOLVER_MIP_REL_GAP),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(min=0, max=0.5, step=0.001, mode="box")
                    ),
                    vol.Required(
                        CONF_FLEET_ENABLED, default=bool(stored_fleet)
                    ): selector.BooleanSelector(),
                }
            ),
        )

    async def async_step_metering(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn cost and savings tracking on, and say which meters it used.

        Its own step, and options-only rather than part of the setup wizard,
        because nothing in the optimisation depends on any of it: these are
        what the house *did*, and everything else the wizard asks for is what
        EMHASS should plan against. A user who never opens this screen loses
        the savings sensors and nothing else.

        **One visible field.** The five meters this needs are the Energy
        dashboard's own grid, solar and battery sources, so they are resolved
        from it and simply *shown* in the description; the pickers live in a
        collapsed section for the houses that resolution cannot answer. Asking
        five entity-picker questions whose answers were already on file was the
        first version of this screen and it was tedious for no gain.

        Resolving on submit and storing the result -- rather than looking the
        dashboard up at runtime -- is what the switch really buys. Otherwise a
        user reorganising their Energy dashboard next spring silently repoints
        a savings figure at a different meter, or breaks it outright, with
        nothing anywhere saying so.
        """
        options = dict(self.config_entry.options)
        stored = options.get(CONF_METERING) or {}
        suggested = await async_energy_dashboard_defaults(self.hass)
        resolved = {key: stored.get(key) or suggested.get(key) or "" for key in METERING_KEYS}

        if user_input is not None:
            overrides = user_input.get(METERING_SECTION) or {}
            options[CONF_METERING] = {
                CONF_METERING_ENABLED: user_input[CONF_METERING_ENABLED],
                # An override wins; anything left blank keeps whatever was
                # resolved, so clearing a field falls back rather than blanking
                # the quantity.
                **{key: (overrides.get(key) or resolved.get(key) or None) for key in METERING_KEYS},
            }
            return self.async_create_entry(data=options)

        config = EmhassConfig.from_entry(self.hass, self.config_entry)
        return self.async_show_form(
            step_id="metering",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_METERING_ENABLED,
                        default=bool(stored.get(CONF_METERING_ENABLED, bool(stored))),
                    ): selector.BooleanSelector(),
                    vol.Required(METERING_SECTION): section(
                        vol.Schema(metering_schema(resolved)), {"collapsed": True}
                    ),
                }
            ),
            description_placeholders={"found": _metering_summary(resolved, config)},
        )

    async def async_step_compatibility(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Whether to publish under EMHASS's own entity ids.

        Its own menu entry rather than a field on an existing step: every other
        entry here describes the house -- its battery, its prices, its
        inverter -- while this one only changes how the integration presents
        itself to Home Assistant. Folding it into `grid`, the nearest thing to
        a miscellaneous step, would make that step a junk drawer.
        """
        options = dict(self.config_entry.options)
        if user_input is not None:
            options[CONF_EMHASS_STANDARD_NAMES] = user_input[CONF_EMHASS_STANDARD_NAMES]
            return self.async_create_entry(data=options)

        taken = async_taken_standard_ids(self.hass, self.config_entry)
        return self.async_show_form(
            step_id="compatibility",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_EMHASS_STANDARD_NAMES,
                        default=options.get(CONF_EMHASS_STANDARD_NAMES, False),
                    ): selector.BooleanSelector()
                }
            ),
            description_placeholders={
                "conflicts": (
                    "\n\n**These ids are already taken**, most likely by EMHASS's own "
                    "publishing. Those sensors would keep their current names until you "
                    "turn that off:\n" + "\n".join(f"- `{entity_id}`" for entity_id in taken)
                )
                if taken
                else ""
            },
        )

    async def async_step_load(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the load forecast source, e.g. switching to/from mlforecaster.

        Unlike inverter/temperature, a load source is mandatory -- there is no
        "leave it unset" branch here.
        """
        options = dict(self.config_entry.options)
        profiles = (await async_load_profiles(self.hass)).profiles
        choices = available_profiles(self.hass, profiles, PROFILE_KIND_LOAD)

        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_sections(user_input)
            if CONF_PROFILE not in user_input:
                errors["base"] = "profile_required"
            elif user_input[CONF_PROFILE] == LOAD_PROFILE_CREATE_SENTINEL:
                self._load_profiles = profiles
                return await self.async_step_load_create()
            else:
                self._load_key = user_input[CONF_PROFILE]
                self._load_profiles = profiles
                return await self.async_step_load_options()

        load = options.get(CONF_LOAD) or {}
        current = load.get(CONF_PROFILE)
        if current == PROFILE_KEY_LOAD_SENSOR and "entity" not in (
            load.get(CONF_PROFILE_OPTIONS) or {}
        ):
            # "Create a house load sensor" also stores profile "load/sensor" (its
            # "entity" is resolved dynamically instead, see async_step_load_create),
            # so profile alone can't tell the two apart -- without this, this step
            # would always preselect "House load sensor (without deferrables)" even
            # when the entry was actually built through the create flow.
            current = LOAD_PROFILE_CREATE_SENTINEL
        return self.async_show_form(
            last_step=False,
            step_id="load",
            data_schema=vol.Schema(_load_picker_schema(choices, current=current)),
            errors=errors,
        )

    async def async_step_load_create(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Build "load/sensor" against a sensor this integration creates.

        Goes on to :meth:`async_step_load_create_options` rather than
        :meth:`async_step_load_options` -- see the matching step on the setup
        flow for why "entity" is left out of the form that shows.
        """
        if user_input is not None:
            self._house_load_total_entity = user_input[CONF_HOUSE_LOAD_TOTAL_ENTITY]
            return await self.async_step_load_create_options()

        current = self.config_entry.options.get(CONF_HOUSE_LOAD_TOTAL_ENTITY)
        return self.async_show_form(
            last_step=False,
            step_id="load_create",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_HOUSE_LOAD_TOTAL_ENTITY, description={"suggested_value": current}
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor", device_class="power")
                    )
                }
            ),
        )

    async def async_step_load_create_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        profile = self._load_profiles[PROFILE_KEY_LOAD_SENSOR]
        schema = profile.selector_schema(hass=self.hass, skip={"entity"})

        options = dict(self.config_entry.options)
        options[CONF_HOUSE_LOAD_TOTAL_ENTITY] = self._house_load_total_entity

        user_input = _flatten_sections(user_input) if user_input is not None else None
        if user_input is not None or not schema:
            options[CONF_LOAD] = {
                CONF_PROFILE: PROFILE_KEY_LOAD_SENSOR,
                CONF_PROFILE_OPTIONS: user_input
                or _default_profile_options(profile, skip={"entity"}),
            }
            return self.async_create_entry(data=options)

        stored = (options.get(CONF_LOAD) or {}).get(CONF_PROFILE_OPTIONS) or {}
        return self.async_show_form(
            step_id="load_create_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(schema), _nest_suggested(stored, profile.advanced_keys)
            ),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    async def async_step_load_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        profile = self._load_profiles[self._load_key]

        user_input = _flatten_sections(user_input) if user_input is not None else None
        if user_input is not None or not profile.options:
            # An existing source must no longer resolve to Companion's generated sensor.
            options.pop(CONF_HOUSE_LOAD_TOTAL_ENTITY, None)
            options[CONF_LOAD] = {
                CONF_PROFILE: self._load_key,
                CONF_PROFILE_OPTIONS: user_input or {},
            }
            return self.async_create_entry(data=options)

        stored = (options.get(CONF_LOAD) or {}).get(CONF_PROFILE_OPTIONS) or {}
        return self.async_show_form(
            step_id="load_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(stored, profile.advanced_keys),
            ),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    async def async_step_pv(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the solar forecast source, or just retune the current one.

        Set once at setup until now, which left an existing install with no
        way to pick up a profile template's newer defaults -- Solcast's day-3
        sensor among them, which End SOC's Optimized mode wants so it can see
        the next solar day past the horizon (see terminal.py).
        """
        options = dict(self.config_entry.options)
        profiles = (await async_load_profiles(self.hass)).profiles
        choices = available_profiles(self.hass, profiles, PROFILE_KIND_PV)
        current = (options.get(CONF_PV) or {}).get(CONF_PROFILE)
        if any(
            subentry.subentry_type == SUBENTRY_TYPE_INVERTER
            for subentry in self.config_entry.subentries.values()
        ):
            # Fleet mode rejects EMHASS's own PV forecast at run time.
            choices = [profile for profile in choices if profile.key != PV_PROFILE_EMHASS_NATIVE]
            if current == PV_PROFILE_EMHASS_NATIVE:
                current = None
        if not choices:
            # Should not happen: every kind ships an always-available profile.
            return self.async_abort(reason="no_profiles")

        errors: dict[str, str] = {}
        current_pv_entity = options.get(CONF_PV_ENTITY)
        if user_input is not None:
            user_input = _flatten_picker(user_input, current)
            pv_live = user_input.get(CONF_PV_ENTITY) or None
            if CONF_PROFILE in user_input:
                self._pv_key = user_input[CONF_PROFILE]
                self._pv_profiles = profiles
                self._pv_entity = pv_live
                return await self.async_step_pv_options()
            errors["base"] = "profile_required"
            current_pv_entity = pv_live

        ranked = _rank_profiles(_profiles_shown_first(PROFILE_KIND_PV, choices), PV_PROFILE_ORDER)
        return self.async_show_form(
            last_step=False,
            step_id="pv",
            data_schema=vol.Schema(
                _pv_picker_schema(
                    choices,
                    current=current,
                    current_pv_entity=current_pv_entity,
                    advanced_open=bool(errors),
                )
            ),
            errors=errors,
            description_placeholders={
                "profiles": "\n".join(
                    f"- **{profile.name}** — {profile.description or ''}" for profile in ranked
                )
            },
        )

    async def async_step_pv_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        profile = self._pv_profiles[self._pv_key]

        if user_input is not None or not profile.options:
            options[CONF_PV_ENTITY] = self._pv_entity
            options[CONF_PV] = {
                CONF_PROFILE: self._pv_key,
                CONF_PROFILE_OPTIONS: (
                    _flatten_sections(user_input) if user_input is not None else {}
                ),
            }
            return self.async_create_entry(data=options)

        # Suggest what is stored, not the template's defaults: a changed
        # default (day 3 arriving in the Solcast profile) is an offer, not
        # something to apply behind the user's back. Switching to a different
        # profile has nothing to carry over, so that starts from its defaults.
        stored = (options.get(CONF_PV) or {}).get(CONF_PROFILE_OPTIONS) or {}
        if (options.get(CONF_PV) or {}).get(CONF_PROFILE) != self._pv_key:
            stored = {}
        return self.async_show_form(
            step_id="pv_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(stored, profile.advanced_keys),
            ),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    async def async_step_temperature(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose where the outdoor temperature forecast comes from.

        Only consulted once a thermal load exists -- the forecast is what the
        thermal model cools towards.
        """
        options = dict(self.config_entry.options)
        profiles = (await async_load_profiles(self.hass)).profiles
        choices = available_profiles(self.hass, profiles, PROFILE_KIND_TEMPERATURE)

        current = (options.get(CONF_TEMPERATURE) or {}).get(CONF_PROFILE)
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_picker(user_input, current)
            if CONF_PROFILE in user_input:
                self._temperature_key = user_input[CONF_PROFILE]
                self._temperature_profiles = profiles
                return await self.async_step_temperature_options()
            errors["base"] = "profile_required"

        ranked = _rank_profiles(
            _profiles_shown_first(PROFILE_KIND_TEMPERATURE, choices), TEMPERATURE_PROFILE_ORDER
        )
        return self.async_show_form(
            last_step=False,
            step_id="temperature",
            data_schema=vol.Schema(
                _profile_picker_schema(
                    PROFILE_KIND_TEMPERATURE,
                    choices,
                    current=current,
                    advanced_open=bool(errors),
                )
            ),
            errors=errors,
            description_placeholders={
                "profiles": "\n".join(
                    f"- **{profile.name}** — {profile.description or ''}" for profile in ranked
                )
            },
        )

    async def async_step_temperature_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        profile = self._temperature_profiles[self._temperature_key]

        user_input = _flatten_sections(user_input) if user_input is not None else None
        if user_input is not None or not profile.options:
            options[CONF_TEMPERATURE] = {
                CONF_PROFILE: self._temperature_key,
                CONF_PROFILE_OPTIONS: user_input or {},
            }
            return self.async_create_entry(data=options)

        stored = (options.get(CONF_TEMPERATURE) or {}).get(CONF_PROFILE_OPTIONS) or {}
        return self.async_show_form(
            step_id="temperature_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(stored, profile.advanced_keys),
            ),
            description_placeholders={
                "profile": profile.name,
                "notes": _profile_notes(profile),
            },
        )

    async def async_step_network(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the grid operator's own tariff structure, if any.

        Optional, like the inverter step: without one selected, buy and sell
        prices are exactly what ``Tariff.compose`` already produced, which is
        the behaviour every entry had before this existed.
        """
        options = dict(self.config_entry.options)
        profiles = (await async_load_profiles(self.hass)).profiles
        choices = available_profiles(self.hass, profiles, PROFILE_KIND_NETWORK)

        if user_input is not None:
            key = user_input.get(CONF_PROFILE)
            if not key or key == PROFILE_NONE:
                options[CONF_NETWORK] = {}
                return self.async_create_entry(data=options)
            self._network_key = key
            self._network_profiles = profiles
            return await self.async_step_network_options()

        current = (options.get(CONF_NETWORK) or {}).get(CONF_PROFILE) or PROFILE_NONE
        # A list-mode select has no clear button, so "None" is an explicit
        # option; without it a chosen network tariff could never be removed.
        selector_ = _profile_selector(
            choices, none_option=(PROFILE_NONE, "None (no network tariff)")
        )
        return self.async_show_form(
            last_step=False,
            step_id="network",
            data_schema=vol.Schema(
                {vol.Optional(CONF_PROFILE, description={"suggested_value": current}): selector_}
            ),
            description_placeholders={
                "docs": NETWORK_TARIFF_DOCS_URL,
                "discord": DISCORD_INVITE_URL,
            },
        )

    async def async_step_network_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        profile = self._network_profiles[self._network_key]

        if self._network_key == "network/germany_14a_modul_3":
            return await self.async_step_network_modul3_options()

        user_input = _flatten_sections(user_input) if user_input is not None else None
        if user_input is not None or not profile.options:
            options[CONF_NETWORK] = {
                CONF_PROFILE: self._network_key,
                CONF_PROFILE_OPTIONS: user_input or {},
            }
            return self.async_create_entry(data=options)

        stored = (options.get(CONF_NETWORK) or {}).get(CONF_PROFILE_OPTIONS) or {}
        if (options.get(CONF_NETWORK) or {}).get(CONF_PROFILE) != self._network_key:
            stored = {}
        return self.async_show_form(
            step_id="network_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(profile.selector_schema(hass=self.hass)),
                _nest_suggested(stored, profile.advanced_keys),
            ),
            description_placeholders={
                "profile": profile.name,
                "notes": _network_notes(profile, options),
            },
        )

    async def async_step_network_modul3_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the three rates and the quarters the time-dependent tariff applies."""
        network = self.config_entry.options.get(CONF_NETWORK) or {}
        stored = network.get(CONF_PROFILE_OPTIONS) or {}
        if network.get(CONF_PROFILE) != self._network_key:
            stored = {}
        self._network_modul3_existing_periods = stored.get("periods") or []

        # Older entries kept the quarters on each period; use their union.
        quarters_default = stored.get("quarters") or sorted(
            {
                str(quarter)
                for period in self._network_modul3_existing_periods
                for quarter in period.get("quarters", [])
            }
        )
        profile = self._network_profiles[self._network_key]
        schema = profile.selector_schema(hass=self.hass)
        schema[vol.Required("quarters", default=quarters_default or ["1", "2", "3", "4"])] = (
            selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value=str(quarter), label=f"Q{quarter} ({months})"
                        )
                        for quarter, months in (
                            (1, "Jan-Mar"),
                            (2, "Apr-Jun"),
                            (3, "Jul-Sep"),
                            (4, "Oct-Dec"),
                        )
                    ],
                    multiple=True,
                    mode="list",
                )
            )
        )
        data_schema = self.add_suggested_values_to_schema(vol.Schema(schema), stored)

        errors: dict[str, str] = {}
        if user_input is not None:
            data = _flatten_sections(user_input)
            if not data.get("quarters"):
                errors["base"] = "invalid_modul3_quarters"
            else:
                data["quarters"] = sorted(str(quarter) for quarter in data["quarters"])
                self._network_modul3_options = data
                self._network_modul3_periods: list[dict[str, Any]] = []
                self._network_modul3_cursor = 0
                return await self.async_step_network_modul3_period()
            data_schema = self.add_suggested_values_to_schema(data_schema, user_input)

        return self.async_show_form(
            step_id="network_modul3_options",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "profile": profile.name,
                "notes": _network_notes(profile, self.config_entry.options),
                "atlas_url": "https://www.14a-atlas.de/",
            },
        )

    async def async_step_network_modul3_period(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect one low/high time window; a checkbox adds another or removes this one."""
        cursor = self._network_modul3_cursor
        existing = self._network_modul3_existing_periods
        defaults = existing[cursor] if cursor < len(existing) else {}
        remaining = cursor + 1 < len(existing)

        def _time_key(name: str) -> vol.Optional:
            return (
                vol.Optional(name, default=defaults[name])
                if name in defaults
                else vol.Optional(name)
            )

        schema: dict[Any, Any] = {
            vol.Required("level", default=defaults.get("level", "low")): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value="low", label="Niederlasttarifstufe"),
                        selector.SelectOptionDict(value="high", label="Hochlasttarifstufe"),
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            _time_key("start"): selector.TimeSelector(),
            _time_key("end"): selector.TimeSelector(),
        }
        if defaults:
            schema[vol.Optional("remove", default=False)] = selector.BooleanSelector()
        schema[vol.Optional("add_another", default=remaining)] = selector.BooleanSelector()

        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("remove"):
                valid = True
            else:
                start = dt_util.parse_time(str(user_input.get("start", "")))
                end = dt_util.parse_time(str(user_input.get("end", "")))
                valid = start is not None and end is not None and start != end
                if valid:
                    months_by_quarter = {
                        "1": [1, 2, 3],
                        "2": [4, 5, 6],
                        "3": [7, 8, 9],
                        "4": [10, 11, 12],
                    }
                    self._network_modul3_periods.append(
                        {
                            "level": user_input["level"],
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                            "months": sorted(
                                month
                                for quarter in self._network_modul3_options["quarters"]
                                for month in months_by_quarter[quarter]
                            ),
                        }
                    )
            if not valid:
                errors["base"] = "invalid_modul3_period"
            else:
                self._network_modul3_cursor += 1
                if user_input.get("add_another") or remaining:
                    return await self.async_step_network_modul3_period()
                options = dict(self.config_entry.options)
                options[CONF_NETWORK] = {
                    CONF_PROFILE: self._network_key,
                    CONF_PROFILE_OPTIONS: {
                        **self._network_modul3_options,
                        "periods": self._network_modul3_periods,
                    },
                }
                return self.async_create_entry(data=options)

        data_schema = vol.Schema(schema)
        if user_input is not None:
            data_schema = self.add_suggested_values_to_schema(data_schema, user_input)
        return self.async_show_form(
            step_id="network_modul3_period",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={"period": str(cursor + 1)},
            last_step=False,
        )

    async def async_step_grid(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        stored = options.get("grid", {})
        errors: dict[str, str] = {}
        submitted: dict[str, Any] = {}
        if user_input is not None:
            submitted = user_input = _flatten_sections(user_input)
            errors = _grid_errors(user_input)
        if user_input is not None and not errors:
            options["grid"] = _collect_grid(user_input)
            options.update(
                {
                    key: user_input[key]
                    for key in (
                        CONF_TIME_STEP,
                        CONF_MPC_INTERVAL,
                        CONF_HORIZON_HOURS,
                        CONF_DAYAHEAD_FALLBACK_TIME,
                    )
                }
            )
            return self.async_create_entry(data=options)

        return self.async_show_form(
            step_id="grid",
            data_schema=vol.Schema(
                grid_schema({**options, **stored, **submitted}, advanced_open=bool(errors))
            ),
            errors=errors,
        )

    async def async_step_tariff(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._price_profiles = (await async_load_profiles(self.hass)).profiles
        return await self._async_price_source_page("tariff", user_input)

    def _price_current(self) -> dict[str, Any]:
        return dict(self.config_entry.options)

    def _price_profile_map(self) -> dict[str, Profile]:
        return self._price_profiles

    async def _async_price_finish(self) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        options[CONF_PRICE] = {
            CONF_PROFILE: self._price_key,
            CONF_PROFILE_OPTIONS: self._price_profile_options,
        }
        if self._sell_price_key:
            options[CONF_SELL_PRICE] = {
                CONF_PROFILE: self._sell_price_key,
                CONF_PROFILE_OPTIONS: self._sell_price_profile_options,
            }
        else:
            options.pop(CONF_SELL_PRICE, None)
        options["tariff"] = self._price_tariff
        options[CONF_PRICE_FORECAST] = self._price_forecast
        return self.async_create_entry(data=options)
