"""Coordinator that gathers inputs, runs EMHASS, and holds the resulting plan."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import logging
import math
import re
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import SUN_EVENT_SUNRISE, UnitOfTemperature
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter
from packaging.version import InvalidVersion, Version

from . import battery_reserve, snow_cover
from .api import (
    EmhassApiError,
    EmhassAuthConfigurationError,
    EmhassAuthError,
    EmhassBusyError,
    EmhassClient,
    EmhassConnectionError,
    EmhassError,
)
from .configuration import EmhassConfig, ProfileSelection
from .const import (
    ACTION_DAYAHEAD,
    ACTION_FORECAST_FIT,
    ACTION_MPC,
    COMPLETION_NEVER_STARTED,
    CONF_GROUP_LOAD_IDS,
    CONF_GROUP_MAX_POWER,
    CONF_GROUP_MUTUAL_EXCLUSION,
    DEFAULT_COST_FUN,
    DEFAULT_MIX_BETA,
    DEFAULT_SURPLUS_THRESHOLD_W,
    DEGRADED_OPTIM_STATUSES,
    DOMAIN,
    EMHASS_CONF_LOAD_FORECAST_METHOD,
    EMHASS_CONF_SENSOR_LOAD,
    EMHASS_CONF_SENSOR_PV,
    EMHASS_CONF_VAR_MODEL,
    END_SOC_OPTIMIZED,
    INFEASIBLE_CAUSE_CODES,
    ISSUE_BUILTIN_SCHEDULER_ENABLED,
    ISSUE_HEAT_TOPOLOGY_REPLACES,
    ISSUE_LOAD_NEVER_STARTED,
    ISSUE_ML_FORECASTER_NOT_READY,
    ISSUE_ML_HISTORY_GAP,
    ISSUE_OPTIMIZATION_INFEASIBLE,
    ISSUE_PLAN_DEGRADED,
    ISSUE_PLAN_SCHEMA,
    ISSUE_PLAN_TIME_LIMITED,
    ISSUE_PV_TAIL_SHORT,
    ISSUE_RUN_FAILED,
    ISSUE_SOURCES_BLIND,
    ISSUE_TANK_BEHIND_SCHEDULE,
    LOAD_BOOTSTRAP_LOOKBACK,
    LOAD_FORECAST_METHOD_LIST,
    LOAD_FORECAST_METHOD_MLFORECASTER,
    LOAD_FORECAST_METHOD_TYPICAL,
    LOAD_MODE_FORCE_ON,
    MIN_EMHASS_VERSION_BUILTIN_SCHEDULER,
    MIN_EMHASS_VERSION_CAPACITY_INTERVAL,
    MIN_EMHASS_VERSION_CHARGE_DERATING,
    MIN_EMHASS_VERSION_DEMAND_CHARGE,
    MIN_EMHASS_VERSION_DEMAND_COMPONENTS,
    MIN_EMHASS_VERSION_DEMAND_WINDOW,
    MIN_EMHASS_VERSION_FLEET,
    MIN_EMHASS_VERSION_MAX_THERMAL_POWER,
    MIN_EMHASS_VERSION_SOC_FINAL_REWARD,
    MIN_EMHASS_VERSION_SOC_FLOOR,
    MIN_EMHASS_VERSION_SUPPLY_TEMPERATURE_PROFILE,
    ML_MIN_HISTORY_DAYS,
    MODE_AUTO,
    PROFILE_KEY_LOAD_SENSOR,
    PROFILE_KEY_PV_SOLCAST,
    PROFILE_KIND_LOAD,
    PROFILE_KIND_PRICE,
    PROFILE_KIND_PV,
    PROFILE_KIND_TEMPERATURE,
    SOLCAST_DAY3_ENTITY,
    SUBENTRY_TYPE_LOAD_GROUP,
    SUPPORTED_PLAN_SCHEMA_MAJOR,
    TIME_LIMITED_OPTIM_STATUS,
)
from .deferrable import DeferrableRegistry, DeferrableRuntime, state_to_watts
from .effective_settings import (
    FLEET_TOPOLOGY_SETTING_NAMES,
    ML_MODEL_SETTING_NAMES,
    ML_SETTING_NAMES,
    resolve_effective_settings,
    validate_fleet_topology,
)
from .fleet import (
    PRIMARY_PV_ARRAY_ID,
    Topology,
    TopologyError,
    aggregate_battery,
    aggregate_soc,
    build_topology_from_entry,
    request_snapshot,
)
from .health import SourceHealth
from .heat_pump_room import HeatPumpRoomConfig
from .infeasibility import Finding, Severity, diagnose, format_power, headline
from .models import (
    ROW_ZERO_FIRST,
    ROW_ZERO_LAST,
    ROW_ZERO_NEAREST,
    DeferrableLoad,
    DeferrableLoadGroup,
    LastRun,
    Plan,
    Point,
    Series,
    ceil_to_step,
    floor_to_step,
    row_zero_start,
)
from .network_calendar import HolidayCache, NetworkCalendar, NetworkCalendarError
from .payload import (
    PayloadError,
    PayloadInputs,
    PayloadResult,
    build_payload,
    def_availability_supported,
    outdoor_per_step,
    tank_window_occurrences,
)
from .peaks import PeakTracker, days_in_current_period, effective_rate_per_kw
from .phase_guard import PhaseGuard
from .price_forecast import (
    PROVIDER_ENERGYPRICEFORECAST,
    CalibrationHistory,
    EntityPriceForecastClient,
    PriceForecastClient,
    PriceForecastError,
    fill_with_forecast,
)
from .price_forecast import (
    STALE_LIMIT as PRICE_FORECAST_STALE_LIMIT,
)
from .profiles import (
    Profile,
    ProfileError,
    ResolvedSeries,
    async_load_profiles,
    async_resolve_series,
    async_resolve_series_with_meta,
    recorder_keep_days,
    resolve_network,
    resolve_settings,
)
from .smoothing import TimeWeightedAverage
from .surplus import seam_carry
from .tariff import native_tariff_series
from .terminal import (
    LOAD_SOURCE_LAST_PLAN,
    LOAD_SOURCE_PROFILE,
    EndSocDecision,
    annotate_final_reward,
    decide_end_soc,
)
from .terminal import (
    LOOKAHEAD as END_SOC_LOOKAHEAD,
)
from .thermal import ThermalConfig, step_average_power
from .util import schema_major, version_at_least
from .water_tank import TankShortfall, WaterTankConfig

try:
    # HA 2026.12+: logged at info level rather than as an error, since EMHASS
    # being down for a restart or an add-on update is routine.
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
except ImportError:  # Home Assistant before 2026.12
    UpdateFailedUnreachable = UpdateFailed  # type: ignore[assignment,misc]

_LOGGER = logging.getLogger(__name__)

# How long an auto-triggered fit failure (or a not-enough-history verdict) is
# trusted before checking again -- long enough that a persistently-down EMHASS
# isn't hammered with an expensive fit request every MPC cycle, short enough
# that recorder history crossing ML_MIN_HISTORY_DAYS is noticed the same day.
_ML_FIT_RETRY_COOLDOWN = timedelta(hours=1)
# A fitted model's weights are frozen: predictions take fresh lag values as
# input but never learn from them. Refitting weekly keeps it following the
# season and the household's habits, and matches the weekly cycle the model
# itself learns.
_ML_REFIT_INTERVAL = timedelta(days=7)
_ML_STORE_VERSION = 1
_SOC_DAY_STORE_VERSION = 1
_SNOW_STORE_VERSION = 1
_SNOW_SAVE_DELAY = 30
_PRICE_CALIBRATION_STORE_VERSION = 1
_PRICE_CALIBRATION_SAVE_DELAY = 60
_RESERVE_STORE_VERSION = 1
_TERMINAL_LOAD_STORE_VERSION = 1
_TERMINAL_LOAD_MAX_AGE = timedelta(hours=24)
_SETTINGS_REFRESH_DELAY = 3
_BUILTIN_SCHEDULER_CHECK_INTERVAL = timedelta(hours=6)

# How long the coordinator keeps building the load forecast itself after a run
# that left that job to EMHASS failed.
#
# A request carrying no ``load_power_forecast`` is the one shape that sends
# EMHASS back to Home Assistant for a day of history of its own accord (see
# _load_forecast_fallback), and everything about that fetch -- which entities,
# how much history, what it does when they are thin or missing -- lives in
# EMHASS's own persisted configuration, where this integration can neither see
# it nor fix it. When such a run fails there is therefore nothing to diagnose
# from here and no reason to expect the next one to fare better, so the load
# forecast comes back in-house until the cooldown lapses.
#
# An hour is several MPC cycles of running normally on our own series, while
# still re-testing EMHASS's own path often enough that a transient fault costs
# one degraded hour rather than lasting until the next restart. Each retry
# costs exactly one failed run, which is what stops this masking a real
# misconfiguration forever.
_NO_LIST_RETRY_COOLDOWN = timedelta(hours=1)

# EMHASS (0.18.8+) refuses a trained mlforecaster outright, with a 400, when the
# load sensor was unavailable or unknown during any timestep of the window the
# model reads, rather than feed interpolated values into it. The refusal lasts
# until that gap has aged out of the window -- up to two days -- however healthy
# the sensor is again in the meantime, so it is worth recognising: it is the
# one failure of EMHASS's own load path that is certain to repeat, and one the
# user can see the cause of. Matched loosely, since only the prefix is a stable
# part of the message; the sensor and the sample counts are optional extras.
_ML_HISTORY_REFUSAL = "ML load history is missing, stale or irregular"
_ML_HISTORY_GAP_DETAIL = re.compile(
    r"(?P<sensor>[\w.]+) was unavailable or unknown during \d+ "
    r"of the last (?P<samples>\d+) samples"
)
# EMHASS's ``_load_mlf_model`` logs one of these when the saved model file
# cannot be loaded: incompatible ``skforecast`` (0.21.0 upgraded to 0.28),
# unsigned pickle (0.20.0 HMAC signing), or a missing file after a data-folder
# reset. In every case our cached ``_ml_trained_settings`` is stale.
_ML_MODEL_UNUSABLE_PHRASES = (
    "run forecast-model-fit to fit it again",
    "the ml forecaster file was not found",
)


@dataclass(frozen=True, slots=True)
class MlHistoryGap:
    """What EMHASS said about the gap behind an ML load forecast refusal."""

    sensor: str | None
    samples: int | None


def ml_history_gap(message: str) -> MlHistoryGap | None:
    """Recognise EMHASS refusing mlforecaster over gaps in the load history."""
    if _ML_HISTORY_REFUSAL not in message:
        return None
    match = _ML_HISTORY_GAP_DETAIL.search(message)
    if match is None:
        return MlHistoryGap(None, None)
    return MlHistoryGap(match["sensor"], int(match["samples"]))


def ml_model_unusable(message: str) -> bool:
    """Recognise EMHASS failing because its saved mlforecaster model cannot be loaded."""
    lower = message.lower()
    return any(phrase in lower for phrase in _ML_MODEL_UNUSABLE_PHRASES)


class WaterTankError(UpdateFailed):
    """Local tank data/configuration failure before contacting the backend."""


@dataclass(slots=True)
class DemandChargeComponentPricing:
    """One demand-charge component's priced rate (or why it isn't priced)."""

    name: str | None
    sheet_rate: float | None
    rate_basis: str
    aggregate: str
    n: int
    effective_rate_per_kw: float | None = None
    windowed: bool = False
    interval_timesteps: int = 1
    reason: str | None = None


@dataclass(slots=True)
class DemandChargePricing:
    """What a network profile's demand charge prices out to right now, and
    why not when it doesn't. See ``EmhassCoordinator.demand_charge_pricing``.

    For K=1 the top-level fields mirror component 0 (existing sensors /
    payload). For K>1, :attr:`components` holds every component and the
    top-level fields still mirror component 0 for singular entity values.
    """

    sheet_rate: float | None
    rate_basis: str
    aggregate: str
    n: int
    effective_rate_per_kw: float | None = None
    """The rate to actually send as ``capacity_cost_per_kw`` for K=1, or
    component 0's rate when K>1. None means no component is being priced
    right now -- see ``reason``."""
    windowed: bool = False
    """Whether component 0 needs ``capacity_charge_window`` alongside it."""
    interval_timesteps: int = 1
    """N for component 0's ``capacity_charge_interval_timesteps``."""
    reason: str | None = None
    components: list[DemandChargeComponentPricing] = field(default_factory=list)

    @property
    def component_count(self) -> int:
        return (
            len(self.components) if self.components else (1 if self.sheet_rate is not None else 0)
        )

    @property
    def effective_rates(self) -> list[float] | None:
        """K effective rates when every component is priced; else None."""
        if not self.components:
            return [self.effective_rate_per_kw] if self.effective_rate_per_kw is not None else None
        rates = [c.effective_rate_per_kw for c in self.components]
        if any(rate is None for rate in rates):
            return None
        return [float(rate) for rate in rates]  # type: ignore[arg-type]

    @property
    def interval_timesteps_list(self) -> list[int]:
        if self.components:
            return [c.interval_timesteps for c in self.components]
        return [self.interval_timesteps]

    @property
    def any_windowed(self) -> bool:
        if self.components:
            return any(c.windowed for c in self.components)
        return self.windowed


@dataclass(slots=True)
class DayRange:
    """Today's planned SOC low and high.

    The number on the status card is the more extreme of two readings, not a
    forecast that once looked likely:

    * **Past** — plan rows whose time has already arrived, latched so a later
      run (whose series no longer looks back at them) cannot forget a peak or
      a trough the day already reached.
    * **Future** — the current series, for the rest of today only. These are
      recomputed every run. A peak the optimiser has since revised away must
      not keep winning just because an earlier plan mentioned it.

    ``low`` / ``high`` are that published answer. ``past_low`` / ``past_high``
    are only the latched half; tomorrow's rows are in neither.
    """

    day: date
    past_low: Point | None = None
    past_high: Point | None = None
    low: Point | None = None
    high: Point | None = None


def _more_extreme(current: Point | None, point: Point, *, high: bool) -> Point:
    """The tighter of the two, keeping ``current`` when the values tie."""
    if current is None:
        return point
    if high:
        return point if point.value > current.value else current
    return point if point.value < current.value else current


def soc_percent_from_state(state: State) -> float | None:
    """A planned-SOC sensor state as a percentage, or None when it is not one."""
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def recorded_soc_points(states: Iterable[State], now: datetime) -> list[Point]:
    """Planned-SOC samples already in force today, from recorder states.

    A state still in force at local midnight has ``last_changed`` yesterday.
    It counts, timestamped at midnight, because that was the level the day
    opened on. Anything after ``now`` is not history.
    """
    start = dt_util.start_of_local_day(dt_util.as_local(now))
    now_utc = dt_util.as_utc(now)
    points: list[Point] = []
    for state in states:
        value = soc_percent_from_state(state)
        if value is None:
            continue
        when = state.last_changed
        if when < start:
            when = start
        if when > now_utc:
            continue
        points.append(Point(dt_util.as_utc(when), value))
    return points


def latch_past_soc(day_range: DayRange, points: Iterable[Point]) -> None:
    """Fold already-elapsed samples into the past latch. Does not publish."""
    for point in points:
        day_range.past_low = _more_extreme(day_range.past_low, point, high=False)
        day_range.past_high = _more_extreme(day_range.past_high, point, high=True)


def publish_soc_day_range(day_range: DayRange, series: Series, now: datetime) -> None:
    """Publish today's low/high from the past latch and this series.

    Rows at or before ``now`` join the past latch: the next run drops them.
    Later rows today count toward this answer only, so a revised forecast
    does not leave a peak or a trough behind. Rows outside the local day,
    including tomorrow's, are ignored.
    """
    start = dt_util.start_of_local_day(dt_util.as_local(now))
    end = start + timedelta(days=1)
    now_utc = dt_util.as_utc(now)
    low = day_range.past_low
    high = day_range.past_high
    for point in series:
        if point.time < start or point.time >= end:
            continue
        if point.time <= now_utc:
            day_range.past_low = _more_extreme(day_range.past_low, point, high=False)
            day_range.past_high = _more_extreme(day_range.past_high, point, high=True)
        low = _more_extreme(low, point, high=False)
        high = _more_extreme(high, point, high=True)
    day_range.low = low
    day_range.high = high


def plan_soc_ahead(series: Series, now: datetime) -> tuple[Point | None, Point | None]:
    """The (low, high) planned level from ``now`` to the end of the plan.

    The counterpart to DayRange: forward-looking only, so a trough or peak the
    plan has already passed does not count. The row in force at ``now`` does,
    so a plan that only falls from here reports the current level as its high.
    Ties keep the earlier row. Cheap enough to call at render time, which is
    what keeps it honest between optimisation runs.
    """
    now_utc = dt_util.as_utc(now)
    in_force: Point | None = None
    ahead: list[Point] = []
    for point in series:
        if point.time <= now_utc:
            in_force = point
        else:
            ahead.append(point)
    if in_force is not None:
        ahead.insert(0, Point(now_utc, in_force.value))
    low: Point | None = None
    high: Point | None = None
    for point in ahead:
        low = _more_extreme(low, point, high=False)
        high = _more_extreme(high, point, high=True)
    return low, high


def _sum_series(series: Iterable[Series]) -> Series:
    """The series added on the union of their timestamps, each holding its last value."""
    present = [item for item in series if item]
    if len(present) <= 1:
        return present[0] if present else Series.empty()
    times = sorted({point.time for item in present for point in item})
    return Series(
        Point(when, sum(item.value_at(when) or 0.0 for item in present)) for when in times
    )


def _point_to_json(point: Point | None) -> dict[str, Any] | None:
    if point is None:
        return None
    return {"time": point.time.isoformat(), "value": point.value}


def _point_from_json(raw: Any) -> Point | None:
    if not isinstance(raw, dict):
        return None
    when = dt_util.parse_datetime(str(raw.get("time") or ""))
    try:
        value = float(raw["value"])
    except (KeyError, TypeError, ValueError):
        return None
    if when is None:
        return None
    return Point(dt_util.as_utc(when), value)


@dataclass(slots=True)
class EmhassData:
    """Everything the entities render from."""

    plan: Plan | None = None
    last_run: LastRun | None = None
    buy_price: Series = field(default_factory=Series.empty)
    sell_price: Series = field(default_factory=Series.empty)
    pv_forecast: Series = field(default_factory=Series.empty)
    load_forecast: Series = field(default_factory=Series.empty)
    payload: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    defaulted_forecast_methods: frozenset[str] = frozenset()
    projected_periods: dict[str, int] = field(default_factory=dict)
    """Price key -> periods of the last request filled from the previous day."""
    load_order: list[str] = field(default_factory=list)
    payload_order: list[str] = field(default_factory=list)
    """Subentry ids in the order of ``payload``'s real loads.

    Equal to ``load_order`` except after an infeasible run, which keeps the plan
    (and so ``load_order``) but reports the rejected request here."""
    extra_row_names: list[str] = field(default_factory=list)
    """Names of the internal rows appended to ``payload`` for later daily windows.

    Describes the request in ``payload`` (diagnostics only). The plan is already
    folded back to ``load_order``'s columns."""
    end_soc: EndSocDecision | None = None
    soc_day_range: DayRange | None = None
    last_action: str | None = None
    last_success: datetime | None = None
    price_source_end: datetime | None = None
    """How far the buy-price *source* reached this run, before ``buy_price``
    was trimmed to the horizon.

    The scheduler fires a day-ahead run when the price series gains a new day
    (``Scheduler._check_price_horizon``), and ``buy_price`` cannot answer that
    question: it is cut at ``horizon_end`` for publication, so once the source
    reaches past the horizon its end saturates there and grows only by one MPC
    interval per run -- never the six hours the trigger looks for. Recording
    the untrimmed end keeps the two concerns separate: ``buy_price`` describes
    what the plan covers, this describes what the market has published."""
    sell_price_source_end: datetime | None = None
    """How far an independent sell-price *source* reached this run, before
    ``sell_price`` was trimmed to the horizon. None when sell prices share the
    primary price source."""
    sell_price_valid_until: datetime | None = None
    """Exclusive end of the last real published sell-price interval, derived
    from the unblended sell source for live metering."""
    price_forecast_from: datetime | None = None
    """Start of the first forecast-only buy-price slot, computed before
    ``buy_price`` is trimmed to the rolling window."""
    sell_price_forecast_from: datetime | None = None
    """Start of the first forecast-only sell-price slot, computed before
    ``sell_price`` is trimmed to the rolling window."""
    last_infeasibility: list[Finding] = field(default_factory=list)
    """What infeasibility.py found when this run came back infeasible.

    Empty after a feasible run, and also when the checks found nothing or
    could not run. Shown in diagnostics and on the Last request sensor."""

    def deferrable_index(self, subentry_id: str) -> int | None:
        """Position of a load in EMHASS's ``P_deferrable{k}`` numbering."""
        try:
            return self.load_order.index(subentry_id)
        except ValueError:
            return None


def _first_forecast_time(series: Series | None, source_end: datetime | None) -> datetime | None:
    """First timestamp in ``series`` strictly after ``source_end``, or None."""
    if not series or source_end is None:
        return None
    return next((p.time for p in series if p.time > source_end), None)


def _set_load_forecast_method(settings: dict[str, Any], method: str) -> None:
    """Swap the request's load forecast method, e.g. to a fallback while ML is not ready.

    The load profile renders its ML training window only for mlforecaster; a
    fallback must not carry it, or a naive/typical run would ask EMHASS for
    weeks of history it has no use for.
    """
    if (
        settings.get(EMHASS_CONF_LOAD_FORECAST_METHOD) == LOAD_FORECAST_METHOD_MLFORECASTER
        and method != LOAD_FORECAST_METHOD_MLFORECASTER
    ):
        settings.pop("historic_days_to_retrieve", None)
        settings.pop("mlforecaster_cutoff_hours", None)
    settings[EMHASS_CONF_LOAD_FORECAST_METHOD] = method


def _profile_calibration_id(selection: ProfileSelection) -> str:
    """Stable identifier for a price profile selection in calibration history."""
    opts = ",".join(f"{key}={value}" for key, value in sorted(selection.options.items()))
    return f"{selection.key}:{opts}" if opts else str(selection.key or "")


def _sell_calibration_source(config: EmhassConfig) -> str:
    """Calibration-history key for an independent sell price extended by forecast."""
    if not config.sell_price:
        return ""
    sell_id = _profile_calibration_id(config.sell_price)
    if config.price_forecast:
        return f"{sell_id}|{config.price_forecast.calibration_source}"
    if config.price:
        return f"{sell_id}|primary:{_profile_calibration_id(config.price)}"
    return ""


class EmhassCoordinator(DataUpdateCoordinator[EmhassData]):
    """Drives EMHASS on demand rather than on a fixed poll.

    ``update_interval`` is None: runs are triggered by the scheduler (day-ahead
    when prices land, MPC on an interval), by buttons, and by services.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: EmhassClient,
        loads: DeferrableRegistry,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,
        )
        self.client = client
        self.loads = loads
        self.config = EmhassConfig.from_entry(hass, entry)
        self.profiles: dict[str, Profile] = {}
        self.profile_errors: dict[str, str] = {}
        self.data = EmhassData()

        # The selected network (grid operator tariff) profile, resolved once
        # per profile/config reload rather than on every run: resolving it is
        # template rendering, not I/O, but the result is read far more often
        # (every band-sensor tick) than it changes. None when no network
        # profile is configured, or when the one configured no longer resolves
        # -- see _refresh_network_calendar.
        self.network_calendar: NetworkCalendar | None = None
        self.flat_demand_charge_per_kw: float = 0.0
        """The selected network profile's ``flat_demand_charge``, 0 when it has
        none. Sent as ``capacity_cost_per_kw`` unwindowed, on every run."""
        # Per-date red-day answers behind any `exclude_holidays` calendar,
        # shared between the band sensor and the demand-window predicate a
        # peak tracker is built against -- both need the same "is today a red
        # day" fact, and re-resolving it twice would double the
        # workday.check_date traffic for no benefit.
        self.holiday_cache = HolidayCache()
        # Only built when the user configured a price forecast provider.
        self.price_forecast: PriceForecastClient | EntityPriceForecastClient | None = (
            (
                EntityPriceForecastClient(hass, self.config.price_forecast)
                if self.config.price_forecast.provider == PROVIDER_ENERGYPRICEFORECAST
                else PriceForecastClient(async_get_clientsession(hass), self.config.price_forecast)
            )
            if self.config.price_forecast
            else None
        )
        # A week of (real price, forecast) pairs that converts the forecast into
        # the price entity's currency and unit. Persisted: it takes days to fill.
        self._price_calibration_source = (
            self.config.price_forecast.calibration_source if self.config.price_forecast else ""
        )
        self.price_calibration = CalibrationHistory(self._price_calibration_source)
        self._price_calibration_store: Store[dict[str, Any]] = Store(
            hass,
            _PRICE_CALIBRATION_STORE_VERSION,
            f"{DOMAIN}_{entry.entry_id}_price_calibration",
        )
        # Separate calibration history for an independent sell price source
        # extended by either the optional price forecast or a forecast-bearing
        # primary import source (e.g. Energy Price Forecast EU + SFOE).
        self._sell_price_calibration_source = _sell_calibration_source(self.config)
        self.sell_price_calibration = CalibrationHistory(self._sell_price_calibration_source)
        self._sell_price_calibration_store: Store[dict[str, Any]] = Store(
            hass,
            _PRICE_CALIBRATION_STORE_VERSION,
            f"{DOMAIN}_{entry.entry_id}_sell_price_calibration",
        )
        # Set once, right after the version probe in __init__.async_setup_entry
        # -- the same string _check_version already gates MIN_EMHASS_VERSION
        # against. None only for a coordinator built without going through
        # setup (unit tests), in which case the demand charge gate below is
        # conservative and treats it as unsupported.
        self.backend_version: str | None = None
        self._builtin_scheduler_checked_at: datetime | None = None
        self._water_tank_plan_blocked: str | None = None
        self._outdoor_forecast: Series = Series.empty()
        # Set once, right after __init__.async_setup_entry builds them (may be
        # empty -- see _build_peak_trackers). Held here, not just on
        # EmhassRuntimeData, because demand_charge_pricing / _build need each
        # tracker's floor on every MPC run. peak_tracker aliases [0].
        self.peak_trackers: list[PeakTracker] = []
        self.peak_tracker: PeakTracker | None = None
        # Set by __init__.async_setup_entry when the grid step has a main fuse
        # and phase readings. Read here for the plan's import limit and by the
        # executor for its charge clamp -- one set of readings for both.
        self.phase_guard: PhaseGuard | None = None

        # Owned by the control switch and the mode select. Held here rather than
        # read back out of the state machine so the executor never has to parse
        # entity states to find out whether it is allowed to act.
        self.control_enabled = False
        # Multi-inverter sites only. The master gate restores itself after a
        # reload, so on its own it would hand a changed fleet to the executor
        # unseen: fleet control also needs this signature (set by the arming
        # switch) to match the site as it is now, and each extra battery's own
        # switch. Never restored by the coordinator itself.
        self.fleet_armed_signature: str | None = None
        self.battery_control_enabled: dict[str, bool] = {}
        self.system_mode = MODE_AUTO
        # Owned by the surplus threshold number. Reporting only: it decides
        # what the hub's surplus sensors call a window, and nothing else. Each
        # load budgets against its own power plus its own headroom instead.
        self.surplus_threshold_w = DEFAULT_SURPLUS_THRESHOLD_W
        # One row of the outgoing plan, kept to bridge the gap between "now"
        # and the next horizon's first row; see surplus.seam_carry. In-memory
        # only -- after a restart the first run simply has nothing to bridge
        # with, the same as the end-SOC anchor above.
        self._surplus_carry: Series = Series.empty()
        # Owned by the mix beta number. Weight given to the live PV/load
        # reading when it is blended into the current naive-mpc-optim forecast
        # step; see payload.build_payload and models.Series.blend_at. Also
        # sent as alpha/beta so EMHASS's own automatic load-forecast
        # correction (fired server-side, independently of blend_at) uses the
        # same weight instead of its hard-coded 50/50 default.
        self.mix_beta = DEFAULT_MIX_BETA
        # Owned by number.PeakTargetNumber. The v0.18.0 fallback ceiling for a
        # windowed demand charge that cannot be safely priced (see
        # demand_charge_pricing) -- kW, seeded from the peak tracker's current
        # aggregate the first time the entity is added, adjustable thereafter.
        # None until that entity exists (no demand charge configured, or the
        # platform has not set up yet), in which case the fallback simply does
        # not apply -- see payload.build_payload's capacity_ceilings.
        self.peak_target_kw: float | None = None
        # Owned by the cost function select. EMHASS's optimisation objective:
        # profit, cost, or self-consumption; see payload.build_payload.
        self.cost_fun = DEFAULT_COST_FUN
        # The last end-SOC decision, fed back into terminal.decide_end_soc as
        # the hysteresis anchor. In-memory only: after a restart the first run
        # simply computes fresh.
        self._end_soc: EndSocDecision | None = None
        # Today's planned SOC low/high -- see DayRange. The past half is
        # persisted and, after a restart, filled back in from the planned-SOC
        # sensor's recorder history so a peak that already happened is not
        # replaced by whatever the forward series still has ahead.
        self._soc_day_range: DayRange | None = None
        # How the backend rounds a launch time to plan row zero. EMHASS
        # defaults to "nearest" and only takes the setting from its add-on
        # config, so it is learned from the plans it returns.
        self._row_zero_mode = ROW_ZERO_NEAREST
        self._soc_history_merged_day: date | None = None
        self._soc_day_store: Store[dict[str, Any]] = Store(
            hass, _SOC_DAY_STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_soc_day"
        )
        # Last plan's p_load series, persisted so a settings-only load profile
        # (such as mlforecaster) can still optimise end_soc_target on the very
        # first run after a Home Assistant restart instead of falling back to
        # soc_final = soc_init.
        self._last_plan_load: Series | None = None
        self._last_plan_load_saved_at: datetime | None = None
        self._last_plan_load_source: dict[str, Any] | None = None
        self._terminal_load_store: Store[dict[str, Any]] = Store(
            hass, _TERMINAL_LOAD_STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_terminal_load"
        )

        self._unsub_tick: Callable[[], None] | None = None
        self._unsub_clock_listener: Callable[[], None] | None = None
        self._clock_scheduled_at: datetime | None = None
        self._clock_maintenance_due: datetime | None = None
        self._unsub_settings_refresh: Callable[[], None] | None = None
        # Smooths the live PV entity the same way NetHouseLoadSensor smooths
        # its own reading: a single instantaneous sample at MPC-run time can
        # catch the entity mid-swing (a cloud edge, a noisy inverter
        # reading), which blend_at would then treat as the current state of
        # the world for the whole first forecast step.
        self._pv_live_average = TimeWeightedAverage()
        self._unsub_pv_live: Callable[[], None] | None = None

        # Watches every entity the config points at for one that has stopped
        # reporting. Constructed here rather than passed in so that nothing
        # holding a coordinator has to know it exists, but only started by
        # async_start_source_health -- a coordinator built and never started
        # (every unit test) watches nothing.
        self.health = SourceHealth(hass, entry)
        self._unsub_health: Callable[[], None] | None = None

        self._ml_trained_settings: dict[str, Any] | None = None
        self._ml_trained_at: datetime | None = None
        self._ml_last_attempt: datetime | None = None
        self._ml_fit_lock = asyncio.Lock()
        self._settings_export_lock = asyncio.Lock()
        # When a run that left the load forecast to EMHASS last failed, and
        # whether the run currently in flight is one of those. Both are plain
        # attributes rather than anything threaded through _build/_run because
        # _run_lock already serialises runs end to end, so there is only ever
        # one in flight to describe. In-memory only: after a restart the first
        # run tries EMHASS's own path again, which is the right default for a
        # fault that a restart may well have cleared.
        self._no_list_run_failed_at: datetime | None = None
        self._sent_load_list = True
        # One optimisation at a time. Runs arrive from four independent places
        # -- the MPC tick (via async_request_refresh), the day-ahead trigger,
        # the buttons and the services -- and a run is not a pure read: it
        # advances each load's accumulator from the plan currently in hand
        # (assume_from_plan), re-derives the surplus budgets from it, and
        # anchors the end-SOC hysteresis on the previous decision. Two runs
        # overlapping therefore both consume the same previous plan and both
        # mutate the shared registry state, and whichever finishes last
        # publishes over the other regardless of which started first.
        self._run_lock = asyncio.Lock()
        self._ml_store: Store[dict[str, Any]] = Store(
            hass, _ML_STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_ml_fit"
        )
        # Whether snow looks to be covering the panels, and the samples behind
        # that call (see snow_cover.py). Persisted: the state has to survive
        # midnight and restarts, and the samples hold the evidence for it.
        self.snow_cover = snow_cover.SnowCoverState()
        self._snow_store: Store[dict[str, Any]] = Store(
            hass, _SNOW_STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_snow_cover"
        )
        # Temporary battery SoC floor (EMHASS 0.19.0+ ``soc_floor``). Persisted
        # so a scheduled storm-prep reserve survives a Home Assistant restart.
        self.battery_reserve: battery_reserve.BatteryReserve | None = None
        self._reserve_store: Store[dict[str, Any]] = Store(
            hass, _RESERVE_STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_battery_reserve"
        )
        self._unsub_reserve_start: Callable[[], None] | None = None
        self._unsub_reserve_end: Callable[[], None] | None = None

    # -- surplus --------------------------------------------------------------

    def surplus_series(self) -> Series:
        """Spare PV in the current plan, before surplus loads take any.

        The series every surplus sensor renders, and the same one the budgets
        were derived from -- so what the dashboard shows and what the pool was
        actually given can never disagree.

        Fronted by the carried seam row, so the series covers "now" rather
        than starting one timestep into the future. Every surplus sensor
        reads through here for the reason in ``SolarSurplusBase``: one of
        them splicing privately is how they start disagreeing. The window the
        from/until sensors report can therefore open one step in the past --
        which is the honest description of a block already underway, and what
        those sensors showed anyway until the new plan pushed them forward.
        """
        if not self.data:
            return Series.empty()
        series = self.loads.surplus_series(self.data.plan, self.data.load_order)
        if not series:
            return series
        return Series.concat([self._surplus_carry, series])

    # -- lifecycle ------------------------------------------------------------

    async def async_request_settings_refresh(self) -> None:
        """Queue one solve after three seconds without further settings changes."""
        if self._shutdown_requested:
            return
        if self._unsub_settings_refresh is not None:
            self._unsub_settings_refresh()
        self._unsub_settings_refresh = async_call_later(
            self.hass, _SETTINGS_REFRESH_DELAY, self._async_refresh_settings
        )

    async def _async_refresh_settings(self, _now: datetime) -> None:
        """Run with the final settings, without the generic refresh cooldown."""
        self._unsub_settings_refresh = None
        await self.async_refresh()

    async def async_shutdown(self) -> None:
        """Cancel any queued settings solve and clock timers before shutting down."""
        if self._unsub_settings_refresh is not None:
            self._unsub_settings_refresh()
            self._unsub_settings_refresh = None
        self.async_stop_clock()
        self.async_stop_reserve_timers()
        await super().async_shutdown()

    @callback
    def async_start_clock(self) -> None:
        """Re-publish plan-derived entities as the plan's own clock advances.

        Every sensor that answers "right now" (should_run, scheduled power,
        next start, the planned series) reads the plan at ``utcnow()``. Those
        are ``CoordinatorEntity``s, so they are only written when listeners are
        notified; between runs their published state would otherwise stay
        frozen at the previous run's answer.

        A single UTC one-shot wakes at the earliest of:
        - the next strictly future row timestamp in the active plan (including
          a future row zero),
        - a maintenance deadline at most one timestep after the last clock tick
          (keeping executor upkeep and non-plan time-based sensors moving even
          when a plan is sparse, absent, or exhausted),
        - the retained plan's stale deadline.

        A coordinator listener reconciles the timer whenever published data
        changes (covering both ``async_set_updated_data`` and refresh returns)
        without postponing maintenance.
        """
        self.async_stop_clock()
        self._clock_maintenance_due = dt_util.utcnow() + timedelta(
            minutes=self.config.time_step_minutes
        )
        self._unsub_clock_listener = self.async_add_listener(self._async_reconcile_clock)
        self._async_reconcile_clock()

    @callback
    def async_stop_clock(self) -> None:
        if self._unsub_clock_listener is not None:
            self._unsub_clock_listener()
            self._unsub_clock_listener = None
        if self._unsub_tick is not None:
            self._unsub_tick()
            self._unsub_tick = None
        self._clock_scheduled_at = None
        self._clock_maintenance_due = None

    def _next_clock_deadline(self, now: datetime) -> datetime:
        """Earliest UTC wake time across plan rows, maintenance, and staleness."""
        now_utc = dt_util.as_utc(now)
        step = timedelta(minutes=self.config.time_step_minutes)
        if self._clock_maintenance_due is None or self._clock_maintenance_due <= now_utc:
            self._clock_maintenance_due = now_utc + step
        candidates = [self._clock_maintenance_due]
        data = self.data
        if data is not None:
            if data.plan is not None:
                next_row = data.plan.next_timestamp_after(now_utc)
                if next_row is not None:
                    candidates.append(next_row)
            if data.last_success is not None:
                stale_at = dt_util.as_utc(data.last_success) + self.config.stale_after
                if stale_at > now_utc:
                    candidates.append(stale_at)
        return min(candidates)

    @callback
    def _async_reconcile_clock(self) -> None:
        """Arm or move the one-shot clock timer to the earliest upcoming deadline."""
        if self._unsub_clock_listener is None:
            return
        target = self._next_clock_deadline(dt_util.utcnow())
        if self._unsub_tick is not None and self._clock_scheduled_at == target:
            return
        if self._unsub_tick is not None:
            self._unsub_tick()
        self._clock_scheduled_at = target
        self._unsub_tick = async_track_point_in_utc_time(self.hass, self._async_tick, target)

    @callback
    def async_start_pv_live_tracking(self) -> None:
        """Start smoothing the live PV entity, if one is configured.

        A single sample recorded now (rather than waiting for the entity's
        next state change) means the average is never empty for want of a
        first data point, the same reasoning as NetHouseLoadSensor seeding
        itself in async_added_to_hass.
        """
        self.async_stop_pv_live_tracking()
        entity_id = self.config.pv_live_entity
        if not entity_id:
            return
        self._record_pv_live_sample()
        self._unsub_pv_live = async_track_state_change_event(
            self.hass, [entity_id], self._async_pv_live_changed
        )

    @callback
    def async_stop_pv_live_tracking(self) -> None:
        if self._unsub_pv_live is not None:
            self._unsub_pv_live()
            self._unsub_pv_live = None

    @callback
    def async_start_source_health(self) -> None:
        """Start watching for source entities that have stopped reporting.

        The listener republishes every plan-derived entity and raises or
        clears the repair. Republishing looks heavier than it is -- it is the
        same ``async_update_listeners`` the clock tick already calls every
        timestep -- and it is what carries the news to both places that need
        it: the ``sources_blind`` binary sensor, and ``_async_plan_updated``
        in __init__, which schedules the apply that actually hands the
        inverter back. Routing the stand-down through the existing apply path
        rather than calling the executor from here keeps every write to the
        inverter behind that one lock.
        """
        self._unsub_health = self.health.add_listener(self._async_health_changed)
        self.health.async_start()

    @callback
    def async_stop_source_health(self) -> None:
        self.health.async_stop()
        if self._unsub_health is not None:
            self._unsub_health()
            self._unsub_health = None
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SOURCES_BLIND)

    @callback
    def _async_health_changed(self) -> None:
        self._track_blind_sources_issue()
        self.async_update_listeners()

    @property
    def soc_final_reward_supported(self) -> bool:
        """Whether the backend accepts ``battery_soc_final_reward_factor``.

        An unknown version counts as unsupported: sending an unknown
        optim_conf key to an older EMHASS is worse than leaving the knob inert.
        """
        return self.backend_version is not None and version_at_least(
            self.backend_version, MIN_EMHASS_VERSION_SOC_FINAL_REWARD
        )

    @property
    def row_zero_mode(self) -> str:
        """How EMHASS aligns step 0 for this backend."""
        return self._row_zero_mode

    @property
    def soc_floor_supported(self) -> bool:
        """Whether the backend accepts per-step ``soc_floor`` (EMHASS 0.19.0+)."""
        return self.backend_version is not None and version_at_least(
            self.backend_version, MIN_EMHASS_VERSION_SOC_FLOOR
        )

    @property
    def blind_sources(self) -> tuple[str, ...]:
        """Critical readings gone long enough that control must stand down."""
        return self.health.blind_critical

    def _track_blind_sources_issue(self) -> None:
        """Raise or clear the "a source stopped reporting" repair.

        Severity follows the consequence rather than the count: any blind
        source is worth telling the user about, but one of the readings the
        inverter is commanded from being gone means control has just been
        handed back, and that is an error whether it is one entity or twenty.
        """
        blind = self.health.blind
        if not blind:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SOURCES_BLIND)
            return
        critical = self.health.blind_critical
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_SOURCES_BLIND,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR if critical else ir.IssueSeverity.WARNING,
            translation_key=ISSUE_SOURCES_BLIND,
            translation_placeholders={
                "count": str(len(blind)),
                "minutes": f"{self.health.grace.total_seconds() / 60:g}",
                "entities": "\n".join(f"- `{entity_id}`" for entity_id in blind),
                "consequence": (
                    "The battery has been handed back to the inverter's own "
                    "self-consumption logic, because the readings it would be "
                    "commanded from are among these. Control resumes on its own "
                    "once they report again."
                    if critical
                    else "The plan is still being followed. Each of these falls "
                    "back to a configured default meanwhile, so the optimisation "
                    "is running on assumptions rather than measurements."
                ),
            },
        )

    @callback
    def _async_pv_live_changed(self, event: Event[EventStateChangedData]) -> None:
        self._record_pv_live_sample()

    def _record_pv_live_sample(self) -> None:
        entity_id = self.config.pv_live_entity
        if not entity_id:
            return
        state = self.hass.states.get(entity_id)
        value = (
            None
            if state is None or state.state in ("unknown", "unavailable", "")
            else self._parse_live_power(state, entity_id, "Live PV power")
        )
        self._pv_live_average.record(
            dt_util.utcnow(), value, timedelta(minutes=self.config.time_step_minutes)
        )

    @callback
    def _async_tick(self, _scheduled_at: datetime) -> None:
        # Not a refresh: no new data is fetched, the same plan is simply read
        # at the new time.
        self._unsub_tick = None
        self._clock_scheduled_at = None
        if self._unsub_clock_listener is None:
            return
        self._clock_maintenance_due = dt_util.utcnow() + timedelta(
            minutes=self.config.time_step_minutes
        )
        self.async_update_listeners()
        self._async_reconcile_clock()

    async def async_load_profiles(self) -> None:
        result = await async_load_profiles(self.hass)
        self.profiles = result.profiles
        self.profile_errors = result.errors
        self._refresh_network_calendar()

    def _refresh_network_calendar(self) -> None:
        """Recompute the resolved network profile after profiles or config change.

        Synchronous: rendering a profile's calendar/band blocks is template
        evaluation against ``options``, not I/O. Only the holiday lookups it
        depends on are async, and those live in ``self.holiday_cache``,
        refreshed separately on every run against whatever dates the horizon
        actually needs -- see ``_build``.
        """
        selection = self.config.network
        profile = self.profiles.get(selection.key) if selection.key else None
        self.flat_demand_charge_per_kw = 0.0
        if profile is None:
            self.network_calendar = None
            return
        try:
            resolved = resolve_network(self.hass, profile, selection.options)
            self.network_calendar = NetworkCalendar.from_resolved(resolved)
            self.flat_demand_charge_per_kw = max(
                0.0, float(resolved.get("flat_demand_charge") or 0.0)
            )
        except (ProfileError, NetworkCalendarError, TypeError, ValueError) as err:
            _LOGGER.warning("Network profile '%s' could not be resolved: %s", selection.key, err)
            self.network_calendar = None
            self.flat_demand_charge_per_kw = 0.0

    def demand_charge_pricing(self, now: datetime) -> DemandChargePricing | None:
        """What to send EMHASS for the selected network profile's demand
        charge right now, and why -- shared by ``_build`` (what is actually
        sent) and the rate diagnostic sensor (what a user is told).

        None when no network profile with a demand charge is selected at
        all. Otherwise always returns a result, with ``effective_rate_per_kw``
        left None and ``reason`` explaining why whenever the peak cannot be
        safely priced yet -- see docs/network_tariffs_plan.md's
        "Version gating" table. Gates, in order:

        * K>1 additionally needs ``MIN_EMHASS_VERSION_DEMAND_COMPONENTS``.
        * The backend must be new enough for ``current_period_peak``.
        * A *restricted* window additionally needs
          ``capacity_charge_window`` (``MIN_EMHASS_VERSION_DEMAND_WINDOW``).
        """
        calendar = self.network_calendar
        if calendar is None or not calendar.demand_charges:
            return None
        charges = calendar.demand_charges
        k = len(charges)

        def _component_base(demand) -> DemandChargeComponentPricing:
            return DemandChargeComponentPricing(
                name=demand.name,
                sheet_rate=demand.rate_per_kw,
                rate_basis=demand.rate_basis,
                aggregate=demand.measure.aggregate,
                n=demand.measure.n,
            )

        components = [_component_base(demand) for demand in charges]
        first = charges[0]
        base = DemandChargePricing(
            sheet_rate=first.rate_per_kw,
            rate_basis=first.rate_basis,
            aggregate=first.measure.aggregate,
            n=first.measure.n,
            components=components,
        )

        if any(demand.rate_per_kw is None for demand in charges):
            reason = "No demand charge rate configured on this profile."
            return replace(
                base,
                reason=reason,
                components=[replace(c, reason=reason) for c in components],
            )

        if k > 1 and (
            self.backend_version is None
            or not version_at_least(self.backend_version, MIN_EMHASS_VERSION_DEMAND_COMPONENTS)
        ):
            reason = (
                f"Needs EMHASS {MIN_EMHASS_VERSION_DEMAND_COMPONENTS}+ for "
                f"{k} demand-charge components; this add-on reports "
                f"{self.backend_version or 'an unknown version'}."
            )
            return replace(
                base,
                reason=reason,
                components=[replace(c, reason=reason) for c in components],
            )

        if self.backend_version is None or not version_at_least(
            self.backend_version, MIN_EMHASS_VERSION_DEMAND_CHARGE
        ):
            reason = (
                f"Needs EMHASS {MIN_EMHASS_VERSION_DEMAND_CHARGE}+; this add-on reports "
                f"{self.backend_version or 'an unknown version'}."
            )
            return replace(
                base,
                reason=reason,
                components=[replace(c, reason=reason) for c in components],
            )

        priced: list[DemandChargeComponentPricing] = []
        shared_reason: str | None = None
        for demand in charges:
            windowed = demand.window is not None and not demand.window.is_unrestricted
            if windowed and (
                self.backend_version is None
                or not version_at_least(self.backend_version, MIN_EMHASS_VERSION_DEMAND_WINDOW)
            ):
                shared_reason = (
                    "This EMHASS release cannot restrict the demand charge to the tariff's own "
                    "window, and pricing it unwindowed would over-shave every hour outside it. "
                    f"Needs EMHASS {MIN_EMHASS_VERSION_DEMAND_WINDOW}+; this add-on reports "
                    f"{self.backend_version or 'an unknown version'}."
                )
                break
            assert demand.rate_per_kw is not None
            rate = effective_rate_per_kw(
                rate_per_kw=demand.rate_per_kw,
                rate_basis=demand.rate_basis,
                aggregate=demand.measure.aggregate,
                n=demand.measure.n,
                days_in_period=days_in_current_period(now),
            )
            interval_timesteps = 1
            if self.backend_version is not None and version_at_least(
                self.backend_version, MIN_EMHASS_VERSION_CAPACITY_INTERVAL
            ):
                interval_timesteps = demand.measure.interval_timesteps(
                    self.config.time_step_minutes
                )
            priced.append(
                replace(
                    _component_base(demand),
                    effective_rate_per_kw=rate,
                    windowed=windowed,
                    interval_timesteps=interval_timesteps,
                )
            )

        if shared_reason is not None:
            return replace(
                base,
                reason=shared_reason,
                components=[replace(c, reason=shared_reason) for c in components],
            )

        first_priced = priced[0]
        return replace(
            base,
            effective_rate_per_kw=first_priced.effective_rate_per_kw,
            windowed=first_priced.windowed,
            interval_timesteps=first_priced.interval_timesteps,
            components=priced,
        )

    def _capacity_interval_history_w(
        self,
        now: datetime,
        step: timedelta,
        interval_timesteps: int,
        peak_tracker: PeakTracker | None = None,
    ) -> list[float]:
        """``capacity_charge_current_interval_history`` for the still-open interval.

        Spreads :attr:`PeakTracker.open_interval_kwh` flat across its ``m``
        elapsed timesteps -- this reproduces the completed-interval average
        EMHASS actually uses exactly, not approximately, because that average
        only ever depends on the history's *sum*. See
        planning/capacity_interval_plan.md's "Key design finding".

        Empty whenever the open interval cannot be trusted on this tick: no
        settle has happened yet (``open_interval_start`` is None), or ``m``
        falls outside ``0..interval_timesteps - 1`` (clock skew, a missed
        rollover). EMHASS then reads t0 as an interval boundary, which is the
        safe fallback -- an over-length vector would make it reject the whole
        payload instead.
        """
        tracker = peak_tracker if peak_tracker is not None else self.peak_tracker
        if interval_timesteps <= 1 or tracker is None:
            return []
        start = tracker.open_interval_start
        if start is None:
            _LOGGER.debug("Capacity interval history: no open interval settled yet")
            return []
        m = int((row_zero_start(now, step, self._row_zero_mode) - start) / step)
        if not 0 <= m < interval_timesteps:
            _LOGGER.debug(
                "Capacity interval history: elapsed timestep %d outside 0..%d, sending none",
                m,
                interval_timesteps - 1,
            )
            return []
        if m == 0:
            return []
        step_hours = step.total_seconds() / 3600
        entry_w = tracker.open_interval_kwh * 1000 / (m * step_hours)
        return [entry_w] * m

    async def async_load_ml_state(self) -> None:
        """Restore successful-fit settings; legacy sensor-only state needs refitting."""
        stored = await self._ml_store.async_load()
        if stored:
            self._ml_trained_settings = stored.get("trained_settings")
            if raw := stored.get("trained_at"):
                self._ml_trained_at = dt_util.parse_datetime(raw)

    async def async_load_snow_cover(self) -> None:
        """Restore the snow cover state saved before the last shutdown."""
        try:
            stored = await self._snow_store.async_load()
        except Exception:  # a damaged store must not block setup
            _LOGGER.debug("Could not load the snow cover state", exc_info=True)
            return
        self.snow_cover = snow_cover.from_json(stored)

    async def async_load_price_calibration(self) -> None:
        """Restore the price forecast calibration pairs, when a forecast is set."""
        if self.price_forecast is not None:
            try:
                stored = await self._price_calibration_store.async_load()
                self.price_calibration = CalibrationHistory.from_json(
                    self._price_calibration_source, stored
                )
            except Exception:  # a damaged store must not block setup
                _LOGGER.debug("Could not load the price forecast calibration", exc_info=True)
        if self._sell_price_calibration_source:
            try:
                stored = await self._sell_price_calibration_store.async_load()
                self.sell_price_calibration = CalibrationHistory.from_json(
                    self._sell_price_calibration_source, stored
                )
            except Exception:  # a damaged store must not block setup
                _LOGGER.debug("Could not load the sell price forecast calibration", exc_info=True)

    def _save_snow_cover(self) -> None:
        self._snow_store.async_delay_save(
            lambda: snow_cover.to_json(self.snow_cover), _SNOW_SAVE_DELAY
        )

    async def async_set_snow_cover_mode(self, mode: str) -> None:
        """Apply the ``set_snow_cover`` action and republish at once."""
        self.snow_cover = snow_cover.set_mode(self.snow_cover, mode, dt_util.utcnow())
        self._save_snow_cover()
        self.async_update_listeners()

    async def async_load_battery_reserve(self) -> None:
        """Restore a persisted battery reserve, discarding it if already expired."""
        try:
            stored = await self._reserve_store.async_load()
        except Exception:  # a damaged store must not block setup
            _LOGGER.debug("Could not load the battery reserve state", exc_info=True)
            return
        loaded = battery_reserve.from_json(stored)
        if loaded is not None and loaded.is_expired(dt_util.utcnow()):
            loaded = None
        self.battery_reserve = loaded
        self._schedule_reserve_timers()

    def active_battery_reserve(
        self, now: datetime | None = None
    ) -> battery_reserve.BatteryReserve | None:
        """Return the current or scheduled reserve, or ``None`` if absent/expired."""
        reserve = self.battery_reserve
        if reserve is None:
            return None
        if reserve.is_expired(now or dt_util.utcnow()):
            return None
        return reserve

    def reserve_basis(self) -> battery_reserve.ReserveBasis | None:
        """The battery figures a reserve is validated against, or ``None`` without a battery.

        A multi-inverter site holds every battery at the reserve target (see
        ``payload``), so all of them count, not battery 0 alone.
        """
        topology = build_topology_from_entry(self.config_entry)
        if topology.is_fleet and topology.batteries:
            return battery_reserve.ReserveBasis(
                batteries=tuple(
                    replace(
                        self.config.battery,
                        capacity_wh=battery.capacity_wh,
                        charge_power_max_w=battery.charge_power_max_w,
                        discharge_power_max_w=battery.discharge_power_max_w,
                        soc_min=battery.soc_min,
                        soc_max=battery.soc_max,
                        charge_efficiency=battery.charge_efficiency,
                        charge_power_derating=battery.charge_power_derating,
                    )
                    for battery in topology.batteries
                ),
                socs=tuple(
                    self._read_soc_entity(battery.soc_entity, fallback="no reserve lead-in")
                    if battery.soc_entity
                    else None
                    for battery in topology.batteries
                ),
            )
        if not self.config.battery.enabled:
            return None
        return battery_reserve.ReserveBasis(
            batteries=(self.config.battery,), socs=(self.current_battery_soc(),)
        )

    def current_battery_soc(self) -> float | None:
        """Current battery SoC as a 0-1 fraction, or ``None`` if unavailable."""
        if not self.config.battery.enabled or not self.config.soc_entity:
            return None
        state = self.hass.states.get(self.config.soc_entity)
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        try:
            return min(max(float(state.state) / 100.0, 0.0), 1.0)
        except ValueError:
            return None

    @callback
    def async_stop_reserve_timers(self) -> None:
        """Cancel any pending start/end boundary timers for the battery reserve."""
        if self._unsub_reserve_start is not None:
            self._unsub_reserve_start()
            self._unsub_reserve_start = None
        if self._unsub_reserve_end is not None:
            self._unsub_reserve_end()
            self._unsub_reserve_end = None

    @callback
    def _schedule_reserve_timers(self) -> None:
        """Schedule exact state transitions at the reserve's start and end."""
        self.async_stop_reserve_timers()
        now = dt_util.utcnow()
        reserve = self.active_battery_reserve(now)
        if reserve is None:
            return
        if reserve.start_at > now:
            self._unsub_reserve_start = async_track_point_in_utc_time(
                self.hass, self._async_reserve_started, reserve.start_at
            )
        if reserve.end_at > now:
            self._unsub_reserve_end = async_track_point_in_utc_time(
                self.hass, self._async_reserve_ended, reserve.end_at
            )

    @callback
    def _async_reserve_started(self, _now: datetime) -> None:
        self._unsub_reserve_start = None
        self.async_update_listeners()

    async def _async_reserve_ended(self, _now: datetime) -> None:
        self._unsub_reserve_end = None
        self.async_update_listeners()
        await self.async_request_settings_refresh()

    async def async_set_battery_reserve(self, reserve: battery_reserve.BatteryReserve) -> None:
        """Store a battery reserve window, republish, and trigger a replan."""
        self.battery_reserve = reserve
        await self._reserve_store.async_save(reserve.to_json())
        self._schedule_reserve_timers()
        self.async_update_listeners()
        await self.async_request_settings_refresh()

    async def async_clear_battery_reserve(self) -> None:
        """Clear any scheduled or active battery reserve, republish, and replan."""
        self.battery_reserve = None
        await self._reserve_store.async_save({})
        self.async_stop_reserve_timers()
        self.async_update_listeners()
        await self.async_request_settings_refresh()

    def _weather_entity(self) -> str | None:
        """The weather entity already in the configuration, if there is one.

        The outdoor temperature source's own, when it names one. Otherwise the
        first weather entity Home Assistant has, by entity id: no setting
        exists to pick a source for snow cover, and a weather entity is
        almost always for the home's own location.
        """
        entity_id = self._temperature_entity()
        if entity_id and entity_id.startswith("weather."):
            return entity_id
        return min(self.hass.states.async_entity_ids("weather"), default=None)

    def _temperature_entity(self) -> str | None:
        selection = self.config.temperature
        entity_id = selection.options.get("entity") if selection else None
        return entity_id if isinstance(entity_id, str) and entity_id else None

    def _read_outdoor_temperature(self) -> float | None:
        """Current outdoor temperature in degrees Celsius, from the existing source.

        The temperature source's own entity, then the weather entity: a
        ``temperature`` attribute, or a numeric state. Fahrenheit is converted.
        """
        for entity_id in (self._temperature_entity(), self._weather_entity()):
            state = self.hass.states.get(entity_id) if entity_id else None
            if state is None:
                continue
            unit = state.attributes.get("temperature_unit") or state.attributes.get(
                "unit_of_measurement"
            )
            for raw in (state.attributes.get("temperature"), state.state):
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    continue
                if unit == UnitOfTemperature.FAHRENHEIT:
                    value = TemperatureConverter.convert(
                        value, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
                    )
                return value
        return None

    def _read_weather_condition(self) -> str | None:
        entity_id = self._weather_entity()
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        return state.state

    def _update_snow_cover(
        self, now: datetime, pv: Series, pv_live_w: float | None, *, detect: bool = True
    ) -> float:
        """Advance the snow cover state from this run and return the PV factor.

        ``pv`` is the *raw* forecast, which is what the measured output is held
        against. Sensors are read here and the decision is the pure module's.
        ``detect`` off (several PV arrays) leaves only a manual override in effect.
        """
        if not pv:
            return 1.0
        if not detect or not self.config.pv_live_entity:
            # Nothing to measure against: weather alone could set a suspicion
            # that nothing would ever lift. Only a manual override applies.
            return snow_cover.factor(self.snow_cover)
        local_day = dt_util.as_local(now).date()
        peak_w = max(
            (p.value for p in pv if dt_util.as_local(p.time).date() == local_day), default=0.0
        )
        # One sample arrives per run, so it stands for the longer of the step
        # and the recalculation interval; otherwise an hourly recalculation on
        # a 15-minute step would never gather an hour of evidence.
        slot = max(
            timedelta(minutes=self.config.time_step_minutes),
            self.config.mpc_interval,
            snow_cover.SAMPLE_SLOT,
        )
        # The live value is an average over the step that just ended, so it is
        # held against the forecast for that same stretch, not the step ahead:
        # on a steep morning ramp the two differ enough to look like snow.
        averaged = timedelta(minutes=self.config.time_step_minutes)
        planned_w = pv.value_at(now - averaged / 2)
        if planned_w is None:
            planned_w = pv.value_at(now)
        sunrise = get_astral_event_date(self.hass, SUN_EVENT_SUNRISE, local_day)
        before = self.snow_cover
        self.snow_cover = snow_cover.advance(
            before,
            now=now,
            planned_w=planned_w,
            actual_w=pv_live_w,
            peak_w=peak_w,
            temperature_c=self._read_outdoor_temperature(),
            condition=self._read_weather_condition(),
            sunrise=sunrise,
            slot=slot,
        )
        if self.snow_cover != before:
            self._save_snow_cover()
        return snow_cover.factor(self.snow_cover)

    async def _async_save_ml_state(self) -> None:
        await self._ml_store.async_save(
            {
                "trained_settings": self._ml_trained_settings,
                "trained_at": self._ml_trained_at.isoformat() if self._ml_trained_at else None,
            }
        )

    async def _ml_refit_due(self) -> bool:
        """Whether the trained model is older than :data:`_ML_REFIT_INTERVAL`.

        State saved before the fit time was recorded has no age to go on, so its
        clock starts now -- one weekly cycle from the first run after upgrading,
        not an immediate refit of a model that may be a day old.
        """
        if self._ml_trained_at is None:
            self._ml_trained_at = dt_util.utcnow()
            await self._async_save_ml_state()
            return False
        return dt_util.utcnow() - self._ml_trained_at >= _ML_REFIT_INTERVAL

    def _ml_model_matches(self, settings: dict[str, Any]) -> bool:
        """Ignore request-grid and weather transport choices that do not train the model."""
        return self._ml_trained_settings is not None and all(
            settings.get(name) == self._ml_trained_settings.get(name)
            for name in ML_MODEL_SETTING_NAMES
        )

    def _forecast_profile_settings(self) -> dict[str, Any]:
        """Use identical profile precedence for training and optimisation."""
        settings: dict[str, Any] = {}
        for selection, kind in (
            (self.config.price, PROFILE_KIND_PRICE),
            (self.config.pv, PROFILE_KIND_PV),
            (self.config.load, PROFILE_KIND_LOAD),
        ):
            settings.update(self._settings(selection, kind))
        if self.config.sell_price:
            settings.pop("production_price_forecast_method", None)
            settings.pop("photovoltaic_production_sell_price", None)
            settings.update(self._settings(self.config.sell_price, PROFILE_KIND_PRICE))
        if self.loads.needs_outdoor_temperature:
            settings.update(self._settings(self.config.temperature, PROFILE_KIND_TEMPERATURE))
        return settings

    def _effective_ml_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Project the same static ML inputs used by the optimisation payload resolver."""
        config = self.config
        effective = resolve_effective_settings(
            battery=config.battery,
            grid=config.grid,
            hybrid=config.hybrid_inverter,
            time_step_minutes=config.time_step_minutes,
            cost_fun=DEFAULT_COST_FUN,
            row_zero_mode=self._row_zero_mode,
            num_lags=config.dayahead_num_lags,
            profile_settings=settings,
            backend_version=self.backend_version,
        )
        return {
            name: value for name, value in effective.runtime().items() if name in ML_SETTING_NAMES
        }

    def _persistent_baseline(self) -> tuple[dict[str, Any], tuple[str, ...]]:
        """The allowlisted static baseline and the warnings raised resolving it.

        Same inputs and profile precedence as an optimisation request, but only
        the persistent projection is kept: no live inputs, forecasts, grid
        safety limits or load progress can reach it.
        """
        config = self.config
        fleet = validate_fleet_topology(
            build_topology_from_entry(self.config_entry), self.backend_version
        )
        effective = resolve_effective_settings(
            battery=config.battery,
            grid=config.grid,
            hybrid=config.hybrid_inverter,
            time_step_minutes=config.time_step_minutes,
            cost_fun=self.cost_fun,
            row_zero_mode=self._row_zero_mode,
            num_lags=config.dayahead_num_lags,
            profile_settings=self._forecast_profile_settings(),
            backend_version=self.backend_version,
            send_derating=(
                self.backend_version is not None
                and version_at_least(self.backend_version, MIN_EMHASS_VERSION_CHARGE_DERATING)
            ),
            send_soc_final_reward=self.soc_final_reward_supported,
            # Configured enablement, not whether a series happens to be present.
            use_pv=True if fleet is not None else bool(config.pv.key),
            solver_settings=config.solver,
            fleet=fleet,
        )
        return effective.persistent(), effective.warnings

    @staticmethod
    def _export_failure(stage: str, err: EmhassError) -> str:
        """Describe a failed export step without quoting the response body."""
        if isinstance(err, EmhassBusyError):
            return "EMHASS is busy; try exporting again shortly"
        if isinstance(err, EmhassConnectionError):
            return f"could not reach EMHASS to {stage} its configuration"
        status = getattr(err, "status", None)
        return f"EMHASS refused to {stage} its configuration" + (
            f" (HTTP {status})" if status else ""
        )

    async def async_export_settings(self) -> int:
        """Write Companion's static settings into EMHASS's saved configuration.

        Manual only. Fetches the active configuration, overlays the allowlisted
        baseline and saves the whole result, because ``/set-config`` rebuilds
        from EMHASS's defaults and would reset every key left out. Unrelated
        settings, including credentials, therefore round-trip untouched.
        Returns the number of Companion-owned settings written.

        Raises :class:`HomeAssistantError` on any failure; nothing is reported
        as saved unless ``/set-config`` accepted the request. The fetched
        configuration is never logged or echoed in an error -- it holds the
        backend's secrets -- so failures carry the status code, not the body.
        This is :meth:`EmhassClient.async_set_config_merged` unrolled, because
        an empty answer from ``/get-config`` must stop the write rather than
        reset every other setting to EMHASS's defaults.
        """
        async with self._settings_export_lock:
            try:
                baseline, warnings = self._persistent_baseline()
            except (ProfileError, TopologyError) as err:
                raise HomeAssistantError(f"Settings were not written to EMHASS: {err}") from err
            if self.backend_version is not None and version_at_least(
                self.backend_version, MIN_EMHASS_VERSION_BUILTIN_SCHEDULER
            ):
                baseline["scheduler_enabled"] = False
            try:
                current = await self.client.async_get_config()
            except EmhassError as err:
                raise HomeAssistantError(
                    f"Settings were not written to EMHASS: {self._export_failure('read', err)}"
                ) from None
            if not isinstance(current, dict) or not current:
                raise HomeAssistantError(
                    "Settings were not written to EMHASS: it returned no active configuration"
                )
            merged = {**current, **baseline}
            if (
                "number_of_inverters" not in baseline
                and self.backend_version is not None
                and version_at_least(self.backend_version, MIN_EMHASS_VERSION_FLEET)
            ):
                # Single-inverter export: drop stale fleet topology keys so
                # /set-config resets them to EMHASS's packaged defaults instead
                # of pairing old multi-inverter indices with scalar limits.
                for key in FLEET_TOPOLOGY_SETTING_NAMES:
                    merged.pop(key, None)
            try:
                await self.client.async_set_config(merged)
            except EmhassError as err:
                raise HomeAssistantError(
                    f"Settings were not written to EMHASS: {self._export_failure('save', err)}"
                ) from None
            if "scheduler_enabled" in baseline:
                ir.async_delete_issue(self.hass, DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED)
                self._builtin_scheduler_checked_at = dt_util.utcnow()
        for warning in warnings:
            _LOGGER.warning("Settings export: %s", warning)
        _LOGGER.info("Wrote %d Companion settings to EMHASS", len(baseline))
        return len(baseline)

    def reload_config(self) -> None:
        self.config = EmhassConfig.from_entry(self.hass, self.config_entry)
        self._refresh_network_calendar()

    def load_forecast_settings(self) -> dict[str, Any]:
        """The ``emhass:`` settings the configured load profile contributes.

        Exposed (unlike the private ``_settings`` used for the other kinds)
        because the "train forecaster" action needs to know what the load profile
        resolves to before any run happens.

        A profile that no longer resolves degrades to ``{}`` here rather than
        raising, unlike the run path: every caller of this runs at setup
        (button platform), where a hard failure would cost the
        whole integration. The next run still fails loudly on the same
        condition -- see :meth:`_settings`.
        """
        try:
            return self._settings(self.config.load, PROFILE_KIND_LOAD)
        except ProfileError as err:
            _LOGGER.warning("Load profile settings unavailable at setup: %s", err)
            return {}

    @property
    def uses_mlforecaster(self) -> bool:
        """Whether the configured load profile trains EMHASS's own ML model.

        Gates the "Train load forecaster" action, which means nothing for the
        "typical"/"naive" methods or for a load profile that supplies its own
        forecast (``forecast_entity``), which never touch mlforecaster at all.
        """
        method = self.load_forecast_settings().get(EMHASS_CONF_LOAD_FORECAST_METHOD)
        return method == LOAD_FORECAST_METHOD_MLFORECASTER

    async def async_ensure_emhass_baseline(self) -> None:
        """Make sure EMHASS has a saved configuration for actions to run against.

        Every ``/action/*`` request fails until EMHASS has a ``params.pkl``,
        which ``/set-config`` creates. So this fetches the active configuration
        and saves it back unchanged: a no-op for a backend that already has
        one, and the minimal initialisation for one that does not.

        It deliberately carries no Companion setting. Timestep, rounding, ML
        and every other static value travel with each request (see
        :mod:`effective_settings`), and the manual export is the only thing
        that writes them to the saved configuration; a backend value the user
        chose is therefore never overwritten by a setup or reload.

        Failure is non-fatal during setup and logged for diagnosis. Runs also
        work against an existing baseline, so this is retried on the next
        reload rather than blocking the integration.
        """
        try:
            await self.client.async_set_config_merged({})
        except EmhassAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EmhassError as err:
            _LOGGER.warning(
                "Could not initialise the EMHASS configuration (%s); continuing "
                "setup. Actions need EMHASS to have a saved configuration -- "
                "reloading the integration will retry it.",
                err,
            )

    async def async_check_heat_topology(self) -> None:
        """Clear the obsolete repair: each request now disables saved topology."""
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_HEAT_TOPOLOGY_REPLACES)

    async def async_check_builtin_scheduler(self, config: dict[str, Any] | None = None) -> None:
        """Warn when EMHASS 0.22.0+ has its own built-in scheduler turned on."""
        if self.backend_version is None or not version_at_least(
            self.backend_version, MIN_EMHASS_VERSION_BUILTIN_SCHEDULER
        ):
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED)
            return
        if config is None:
            try:
                config = await self.client.async_get_config()
            except EmhassError as err:
                _LOGGER.debug("Could not check EMHASS scheduler_enabled state: %s", err)
                return
        if not isinstance(config, dict) or not config:
            return
        self._builtin_scheduler_checked_at = dt_util.utcnow()
        if config.get("scheduler_enabled") is True:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_BUILTIN_SCHEDULER_ENABLED,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_BUILTIN_SCHEDULER_ENABLED,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED)

    # -- deferrable loads -----------------------------------------------------

    def deferrable_loads(self, now: datetime) -> list[DeferrableLoad]:
        """Live deferrable loads, projected for a request at ``now``.

        Read from the registry rather than the subentries, because the values a
        user adjusts day to day live in entities; the subentry only seeds them.
        """
        tanks = [load for load in self.loads.all() if load.is_water_tank and load.enabled]
        backend_error = self._water_tank_backend_error() if tanks else None
        if backend_error:
            self._water_tank_plan_blocked = backend_error
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "water_tank_unsupported",
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="water_tank_unsupported",
                translation_placeholders={
                    "required": "0.18.8",
                    "version": self.backend_version or "unknown",
                },
            )
            raise WaterTankError(backend_error)
        ir.async_delete_issue(self.hass, DOMAIN, "water_tank_unsupported")
        projected = []
        for load in self.loads.all():
            issue_id = f"water_tank_invalid_{load.subentry_id}"
            try:
                temperature = self.loads.room_temperature(load)
                projected.append(load.to_load(now, self.config.time_step_minutes, temperature))
            except ValueError as err:
                if load.is_heat_pump_room:
                    raise UpdateFailed(str(err)) from err
                if not load.is_water_tank:
                    raise
                message = f"Water tank {load.name}: {err}"
                self._water_tank_plan_blocked = message
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key="water_tank_invalid",
                    translation_placeholders={"name": load.name, "reason": str(err)},
                )
                raise WaterTankError(message) from err
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        return projected

    async def _with_prior_heat(
        self, loads: list[DeferrableLoad], now: datetime
    ) -> list[DeferrableLoad]:
        """Give each lagged room the heat it already has in flight.

        With ``thermal_inertia`` of L steps, EMHASS's first L temperatures come
        only from the start temperature, cooling and ``prior_heat`` -- the
        load's average electrical input over each of the L steps before row
        zero, oldest first. Without it a room that has been heating looks as if
        it had been off, and a floor just above the start temperature becomes
        infeasible at the first step EMHASS holds. Read from the load's own
        power sensor history, since EMHASS asks for what the device drew, not
        what a previous plan intended. A load without a power sensor, or whose
        history cannot be read, is sent without it, as before.
        """
        step = timedelta(minutes=self.config.time_step_minutes)
        row_zero = row_zero_start(now, step, self._row_zero_mode)
        runtimes = {load.subentry_id: load for load in self.loads.all()}
        result = []
        for load in loads:
            thermal = load.thermal
            runtime = runtimes.get(load.subentry_id)
            lag = thermal.lag_steps(step) if isinstance(thermal, ThermalConfig) else 0
            if (
                lag
                and load.wants_to_run
                and runtime is not None
                and runtime.power_sensor
                and (prior := await self._recorded_step_power(runtime, row_zero, step, lag, now))
                is not None
            ):
                load = replace(load, thermal=replace(thermal, prior_heat=prior))
            result.append(load)
        return result

    async def _recorded_step_power(
        self,
        load: DeferrableRuntime,
        row_zero: datetime,
        step: timedelta,
        lag: int,
        now: datetime,
    ) -> tuple[float, ...] | None:
        """``load``'s mean measured power over each of the ``lag`` steps before row zero."""
        entity_id = load.power_sensor
        if entity_id is None:
            return None
        starts = [row_zero - step * (lag - index) for index in range(lag)]
        try:
            instance = get_instance(self.hass)
        except (KeyError, RuntimeError):
            return None

        def read() -> tuple[float, ...]:
            found = history.state_changes_during_period(
                self.hass,
                dt_util.as_utc(starts[0]),
                dt_util.as_utc(max(now, starts[0])),
                entity_id,
                False,  # no_attributes -- the unit decides W or kW
                False,  # descending
                None,  # limit
                True,  # include_start_time_state
            )
            readings = [
                (state.last_changed, load.state_to_power(state))
                for state in found.get(entity_id, [])
            ]
            return step_average_power(readings, starts, step)

        try:
            return await instance.async_add_executor_job(read)
        except Exception:  # a history probe must never break a run
            _LOGGER.debug("Could not read power history for %s", entity_id, exc_info=True)
            return None

    def _water_tank_backend_error(self) -> str | None:
        try:
            supported = Version(self.backend_version or "") >= Version("0.18.8")
        except InvalidVersion:
            supported = False
        if not supported:
            return (
                "Water tanks require EMHASS 0.18.8 or newer with a known version; "
                f"the backend reports {self.backend_version or 'unknown'}. Upgrade EMHASS and reload."
            )
        return None

    def effective_thermal_config(
        self, load: DeferrableRuntime, current_temperature: float | None
    ) -> ThermalConfig | WaterTankConfig | HeatPumpRoomConfig | None:
        """A load's thermal model as the last request saw it.

        For displays and checks, which must judge the same heating rate the
        optimiser was sent. Unscaled until a forecast has been fetched.
        """
        config = load.thermal_config(current_temperature)
        now = dt_util.utcnow()
        if isinstance(config, HeatPumpRoomConfig):
            config = config.for_backend(self.backend_version)
            if not self._outdoor_forecast:
                return config
            step = timedelta(minutes=self.config.time_step_minutes)
            start = row_zero_start(now, step, self._row_zero_mode)
            return config.with_outdoor_forecast(
                outdoor_per_step(self._outdoor_forecast, start, step, self.config.horizon_steps)
            )
        if not isinstance(config, ThermalConfig) or not config.cop_curve:
            return config
        horizon = timedelta(minutes=self.config.time_step_minutes * self.config.horizon_steps)
        window = self._outdoor_forecast.window_covering(now, now + horizon)
        if not window:
            return config
        step = timedelta(minutes=self.config.time_step_minutes)
        start = row_zero_start(now, step, self._row_zero_mode)
        return config.with_outdoor_forecast(
            window.values,
            outdoor_per_step(self._outdoor_forecast, start, step, self.config.horizon_steps),
        )

    def sync_heat_pump_thresholds(self, now: datetime | None = None) -> None:
        """Keep heat-pump running thresholds aligned with backend support and forecast COP."""
        supported = self.backend_version is not None and version_at_least(
            self.backend_version, MIN_EMHASS_VERSION_MAX_THERMAL_POWER
        )
        outdoor_values: tuple[float, ...] = ()
        if self._outdoor_forecast:
            step = timedelta(minutes=self.config.time_step_minutes)
            start = row_zero_start(now or dt_util.utcnow(), step, self._row_zero_mode)
            outdoor_values = outdoor_per_step(
                self._outdoor_forecast,
                start,
                step,
                self.config.horizon_steps,
            )
        for load in self.loads.all():
            if not load.is_heat_pump_room or load.heat_pump_model is None:
                continue
            adapted = load.heat_pump_model.for_backend(self.backend_version)
            load.effective_heat_pump_model = adapted
            load.max_thermal_power_supported = supported
            if outdoor_values:
                load.max_forecast_cop = max(adapted.cop(temp) for temp in outdoor_values)
            else:
                load.max_forecast_cop = None

    def water_tank_error(self, load: DeferrableRuntime) -> str | None:
        """Fail closed before tank dispatch, including between optimiser runs."""
        if not load.is_water_tank or not load.enabled:
            return None
        if error := self._water_tank_backend_error():
            self._water_tank_plan_blocked = error
            return error
        try:
            load.thermal_config(self.loads.room_temperature(load))
        except ValueError as err:
            self._water_tank_plan_blocked = f"Water tank {load.name}: {err}"
            return self._water_tank_plan_blocked
        return self._water_tank_plan_blocked

    def load_groups(self) -> list[DeferrableLoadGroup]:
        """Configured load groups, read straight from their subentries.

        Unlike loads, a group carries no live/restorable state of its own --
        it is stateless and cheap to rebuild on every call, so it is read
        directly from ``entry.subentries`` rather than mirrored into a
        registry.
        """
        return [
            DeferrableLoadGroup(
                subentry_id=subentry_id,
                name=subentry.title,
                load_subentry_ids=tuple(subentry.data.get(CONF_GROUP_LOAD_IDS, ())),
                max_power_w=subentry.data.get(CONF_GROUP_MAX_POWER),
                mutual_exclusion=bool(subentry.data.get(CONF_GROUP_MUTUAL_EXCLUSION, False)),
            )
            for subentry_id, subentry in self.config_entry.subentries.items()
            if subentry.subentry_type == SUBENTRY_TYPE_LOAD_GROUP
        ]

    # -- running --------------------------------------------------------------

    async def _async_update_data(self) -> EmhassData:
        return await self.async_run(ACTION_MPC, notify=False)

    async def async_run(self, action: str, *, notify: bool = True) -> EmhassData:
        """Gather inputs, run one EMHASS action, and store the result.

        Serialised against every other run through ``_run_lock``: a second
        caller waits for the one in flight rather than racing it. The publish
        is inside the lock as well, so the plan that is announced is always
        the one from the run that finished last, not whichever run's
        ``async_set_updated_data`` happened to be scheduled last.
        """
        async with self._run_lock:
            return await self._async_run(action, notify=notify)

    def _note_failed_run(self) -> None:
        """Record a failure that EMHASS's own load retrieval could be behind.

        Only a run that sent no load series of its own qualifies: those are
        the ones where EMHASS fetches a day of history itself, on entities and
        settings this integration does not control. A run that carried its own
        series had no such fetch to fail, so whatever went wrong there is not
        something falling back could fix -- and arming the cooldown for it
        would quietly disable EMHASS's forecaster over an unrelated fault.
        """
        if not self._sent_load_list:
            self._no_list_run_failed_at = dt_util.utcnow()

    async def _run_with_fallback_retry(
        self, action: str, *, _allow_model_refit: bool = True
    ) -> EmhassData:
        """Run once, and again at once if EMHASS refused its own ML forecast.

        Two refusals on a run that left the load forecast to EMHASS are worth
        handling immediately:

        - An unusable saved model (e.g. pickled with an older ``skforecast``
          before EMHASS 0.21.0, unsigned after 0.20.0, or missing): clear the
          cached trained state and retry once so
          :meth:`_resolve_load_forecast_method` retrains the model (or falls
          back cleanly if retraining fails). If the refitted run then hits a
          history gap, it still falls through to the gap handler below.
        - Gaps in the load history (see :func:`ml_history_gap`), which will
          keep repeating until the gap ages out: arm the cooldown, run again on
          the integration's own load series, and raise the gap repair.

        Every other failure is raised unchanged: it may well be unrelated to
        the load forecast, and retrying it would only hide it.
        """
        try:
            return await self._run(action)
        except EmhassApiError as err:
            if isinstance(err, EmhassBusyError | EmhassAuthError) or self._sent_load_list:
                raise
            detail = f"{err}\n{err.body}" if err.body else str(err)
            if _allow_model_refit and ml_model_unusable(detail):
                _LOGGER.warning(
                    "EMHASS could not load its saved ML forecaster model (%s); "
                    "clearing trained state and retrying",
                    err,
                )
                self._ml_trained_settings = None
                self._ml_trained_at = None
                self._ml_last_attempt = None
                await self._async_save_ml_state()
                return await self._run_with_fallback_retry(action, _allow_model_refit=False)
            gap = ml_history_gap(detail)
            if gap is None:
                raise
            self._note_failed_run()
            _LOGGER.warning(
                "EMHASS refused its ML load forecast (%s); running again now on "
                "the integration's own load series, and for the next %s",
                err,
                _NO_LIST_RETRY_COOLDOWN,
            )
            data = await self._run(action)
            # Only now: the repair says runs keep succeeding, which a failed
            # rerun would contradict -- that one is the run-failed repair's.
            self._track_ml_history_gap_issue(gap)
            return data

    async def _async_run(self, action: str, *, notify: bool) -> EmhassData:
        try:
            data = await self._run_with_fallback_retry(action)
        except WaterTankError as err:
            self._track_run_failed_issue(True, action, str(err))
            raise
        except ProfileError as err:
            # Deliberately not counted against EMHASS's own load forecast
            # below: a data source that could not be read is this side's
            # problem, and the request never reached EMHASS at all.
            self._track_run_failed_issue(True, action, str(err))
            raise UpdateFailed(f"Data source error: {err}") from err
        except EmhassAuthError as err:
            # The client starts the reauth repair for every protected endpoint.
            # A rejected credential is not a solve or load-forecast failure.
            raise ConfigEntryAuthFailed(str(err)) from err
        except EmhassAuthConfigurationError as err:
            raise UpdateFailed(str(err)) from err
        except EmhassBusyError as err:
            # Nothing ran: preserve the plan, forecaster eligibility and any
            # existing failure issue. This is contention, not a failed solve.
            raise UpdateFailed(str(err)) from err
        except EmhassError as err:
            self._note_failed_run()
            self._track_run_failed_issue(True, action, str(err))
            failure = (
                UpdateFailedUnreachable if isinstance(err, EmhassConnectionError) else UpdateFailed
            )
            raise failure(f"EMHASS error: {err}") from err
        except UpdateFailed as err:
            # Raised directly by _run() when EMHASS answers 200 but flags the
            # run itself as failed (last_run.status == "error"), rather than
            # rejecting the request outright.
            self._note_failed_run()
            self._track_run_failed_issue(True, action, str(err))
            raise

        self._track_run_failed_issue(False, action, "")
        if not self._sent_load_list:
            # EMHASS forecast the load itself, so whatever it refused before
            # it has accepted now.
            self._track_ml_history_gap_issue(None)
        # Last moment the outgoing plan is still self.data, whichever way this
        # run publishes: async_set_updated_data below, or the coordinator
        # storing what _async_update_data returns.
        self._surplus_carry = seam_carry(
            self.surplus_series(),
            self.loads.surplus_series(data.plan, data.load_order),
        )
        if notify:
            self.async_set_updated_data(data)
        return data

    def _learn_row_zero_mode(
        self, inputs: PayloadInputs, plan: Plan, sent_at: datetime | None = None
    ) -> None:
        """Work out how EMHASS rounds a launch time onto row zero.

        Only a run launched where the rounding modes disagree says anything:
        one in the second half of a step separates ``nearest`` from ``first``.
        Otherwise the current belief stands.
        """
        if not plan.rows:
            return
        step = timedelta(minutes=inputs.time_step_minutes)
        modes = (ROW_ZERO_NEAREST, ROW_ZERO_FIRST, ROW_ZERO_LAST)
        candidates = {mode: row_zero_start(inputs.now, step, mode) for mode in modes}
        if len(set(candidates.values())) == 1:
            return
        # Input gathering takes time, so EMHASS read its clock somewhere between
        # the two instants. If they round differently the observation is
        # ambiguous and teaches nothing.
        if sent_at is not None and any(
            row_zero_start(sent_at, step, mode) != candidates[mode] for mode in modes
        ):
            return
        matches = [mode for mode, start in candidates.items() if start == plan.rows[0].timestamp]
        if not matches or self._row_zero_mode in matches:
            return
        # A run just past the half-way point cannot tell "nearest" from "last".
        learned = ROW_ZERO_NEAREST if ROW_ZERO_NEAREST in matches else matches[0]
        _LOGGER.info("EMHASS rounds plan row zero '%s' (was '%s')", learned, self._row_zero_mode)
        self._row_zero_mode = learned

    def _needs_mpc_for_dayahead(self, now: datetime) -> bool:
        """Whether a day-ahead trigger must run as MPC to enforce load masks."""
        loads = self.loads.all()
        if any(load.availability_schedule or load.power_control_entity for load in loads):
            return True
        if not def_availability_supported(self.backend_version):
            return False
        step = timedelta(minutes=self.config.time_step_minutes)
        row_zero = row_zero_start(now, step, self._row_zero_mode)
        horizon_steps = self.config.horizon_steps
        return any(
            load.spans_daily_windows
            and load.enabled
            and not load.in_recurrence_delay(now)
            and len(
                tank_window_occurrences(
                    load.earliest_start,
                    load.latest_end,
                    row_zero,
                    step,
                    horizon_steps,
                    load.minimum_off_time_minutes,
                )
            )
            >= 2
            for load in loads
        )

    async def _run(self, action: str) -> EmhassData:
        if action == ACTION_DAYAHEAD and self._needs_mpc_for_dayahead(dt_util.utcnow()):
            action = ACTION_MPC
        inputs, built = await self._build(action)
        self._track_tank_behind_issues(built.tank_shortfalls)
        if (entity_id := self._unreadable_load_sensor(action, built.payload)) is not None:
            raise UpdateFailed(
                f"Load sensor {entity_id} is unavailable, so EMHASS has nothing "
                "to build a load forecast from. Check the integration that "
                "provides it."
            )
        sent_at = dt_util.utcnow()
        if built.snapshot is None:
            last_run, plan = await self.client.async_optimize(action, built.payload)
        else:
            last_run, plan = await self.client.async_optimize(
                action, built.payload, snapshot=built.snapshot
            )
        if plan is not None and last_run.ok and not last_run.infeasible:
            self._learn_row_zero_mode(inputs, plan, sent_at)

        findings: list[Finding] = []
        load_order = built.load_order
        last_success = dt_util.utcnow() if last_run.ok else None
        if last_run.status == "error":
            raise UpdateFailed(
                "EMHASS reported an error: "
                f"{last_run.error_message or '; '.join(last_run.errors) or 'unknown'}"
            )
        if last_run.infeasible:
            # A perfectly successful HTTP call can still carry an unusable plan.
            # Surfacing it keeps the executor from acting on nonsense.
            _LOGGER.warning(
                "EMHASS could not find a feasible solution for %s; keeping the previous plan",
                action,
            )
            previous = self.data
            plan = previous.plan if previous else None
            # The kept plan keeps its own age and its own deferrable numbering.
            # EMHASS still says status "ok" for an infeasible solve, so stamping
            # it fresh would let a run of failures hold an old plan executable
            # indefinitely, past the staleness watchdog that exists to stop
            # exactly that. And its P_deferrable{k} columns are numbered by the
            # request that produced them: read through this request's order, a
            # load added or removed since would switch on from its neighbour's
            # schedule.
            last_success = previous.last_success if previous else None
            load_order = previous.load_order if previous else built.load_order
            findings = self._diagnose_infeasible(built, action, inputs.now)
            self._track_infeasible_issue(True, action, findings)
        else:
            self._track_infeasible_issue(False, action)
            if last_run.status == "no-run":
                _LOGGER.warning(
                    "EMHASS reports no completed run after %s; the plan may be missing",
                    action,
                )

        if plan is not None and not self._schema_supported(plan):
            plan = None
        if plan is not None and plan.snapshot != built.snapshot:
            # A kept plan (after an infeasible run) or one EMHASS did not solve
            # for this request: its columns are numbered by another request's
            # maps, so reading them through this one would mis-attribute them.
            _LOGGER.warning(
                "Dropping the %s plan: it belongs to a different battery/inverter "
                "topology than the current request",
                action,
            )
            plan = None
        if plan is not None and built.extra_rows and not last_run.infeasible:
            # Success branch only: a kept plan is already folded and numbered
            # for its own request, so folding it again would corrupt it.
            folded = plan.folded(len(built.load_order), [row.parent for row in built.extra_rows])
            if folded is None:
                _LOGGER.warning(
                    "EMHASS returned a %s plan without the extra rows requested for "
                    "later daily windows; ignoring it",
                    action,
                )
            plan = folded
        self._track_degraded_plan_issue(action, plan)
        if (
            plan is not None
            and last_run.ok
            and not last_run.infeasible
            and plan.optim_status not in DEGRADED_OPTIM_STATUSES
        ):
            self._water_tank_plan_blocked = None

        # Trimmed to the horizon that was actually requested: profiles fetch
        # whatever their source publishes (a day-ahead tariff commonly hands
        # back tomorrow's prices too), which is longer than what got solved
        # whenever the horizon is shorter than a day. Left untrimmed, the
        # price sensors run past every plan-derived one (p_pv, p_load,
        # p_grid, p_batt all come from opt_res, capped at horizon_steps rows),
        # which is what stretched the dashboard cards' time window out past
        # where the plan itself stops.
        #
        # Cut on the timestep boundary at or before the run rather than on the
        # wall-clock instant it happened to start: cutting at `now` (a few
        # seconds later) left the price series starting one whole timestep
        # after the plan did, and the price sensors reading "unknown" for the
        # entire timestep in progress -- every run, indefinitely, since the
        # next run arrives before the gap closes. Not row zero: that can be the
        # next boundary, which would drop the price in force right now.
        step = timedelta(minutes=inputs.time_step_minutes)
        window_start = floor_to_step(inputs.now, step)
        horizon_end = window_start + step * inputs.horizon_steps

        if plan is not None:
            await self._prepare_soc_day_range(inputs.now)
            if self._soc_day_range is not None:
                publish_soc_day_range(self._soc_day_range, plan.series("soc_percent"), inputs.now)
                await self._save_soc_day_range()
            if last_run.ok and not last_run.infeasible:
                p_load = plan.series("p_load")
                if p_load:
                    self._last_plan_load = p_load
                    self._last_plan_load_saved_at = inputs.now
                    self._last_plan_load_source = self._terminal_load_source_signature()
                    await self._save_terminal_load(p_load, inputs.now)

        warnings = built.warnings
        if built.snapshot is not None:
            if last_run.errors:
                _LOGGER.warning(
                    "EMHASS reported errors for %s: %s", action, "; ".join(last_run.errors)
                )
            warnings = [*warnings, *(f"EMHASS: {message}" for message in last_run.warnings)]
            if plan is not None:
                warnings.extend(plan.warnings)

        buy_source_end = inputs.price_source_end or (
            inputs.buy_price.end if inputs.buy_price else None
        )
        sell_source_end = (
            inputs.sell_price_source_end
            if inputs.sell_price_source_end is not None
            else buy_source_end
        )

        if (
            self.backend_version is not None
            and version_at_least(self.backend_version, MIN_EMHASS_VERSION_BUILTIN_SCHEDULER)
            and (
                self._builtin_scheduler_checked_at is None
                or dt_util.utcnow() - self._builtin_scheduler_checked_at
                >= _BUILTIN_SCHEDULER_CHECK_INTERVAL
            )
        ):
            await self.async_check_builtin_scheduler()

        return EmhassData(
            plan=plan,
            last_run=last_run,
            # ...and window_covering, not window, so that a price series coarser
            # than the timestep (hourly prices are still the norm in most
            # markets) keeps the point in force at the boundary instead of
            # dropping it for having begun earlier.
            buy_price=inputs.buy_price.window_covering(window_start, horizon_end)
            if inputs.buy_price
            else Series.empty(),
            sell_price=inputs.sell_price.window_covering(window_start, horizon_end)
            if inputs.sell_price
            else Series.empty(),
            pv_forecast=inputs.pv or Series.empty(),
            load_forecast=inputs.load or Series.empty(),
            payload=built.payload,
            warnings=warnings,
            defaulted_forecast_methods=built.defaulted_forecast_methods,
            projected_periods=built.projected_periods,
            load_order=load_order,
            payload_order=built.load_order,
            extra_row_names=[row.name for row in built.extra_rows],
            end_soc=self._end_soc,
            soc_day_range=self._soc_day_range,
            last_action=action,
            # Before the trim above, deliberately -- see the field's docstring.
            price_source_end=buy_source_end,
            sell_price_source_end=inputs.sell_price_source_end,
            sell_price_valid_until=inputs.sell_price_valid_until,
            price_forecast_from=_first_forecast_time(inputs.buy_price, buy_source_end),
            sell_price_forecast_from=_first_forecast_time(inputs.sell_price, sell_source_end),
            # Only a genuinely successful solve counts. "no-run" trips the
            # staleness watchdog outright; infeasible leaves it counting down
            # from the kept plan's own solve (above). Either way the executor
            # stops acting on a plan that is no longer being renewed.
            last_success=last_success,
            last_infeasibility=findings,
        )

    async def _prepare_soc_day_range(self, now: datetime) -> None:
        """Make sure today's past latch exists before this run publishes.

        Restored from disk when the day matches, then filled from recorder
        history once per local day. History is what puts back a peak from
        earlier today after a restart: the forward series no longer contains
        it, and the previous process's memory is gone.
        """
        today = dt_util.as_local(now).date()
        if self._soc_day_range is None or self._soc_day_range.day != today:
            self._soc_day_range = await self._load_soc_day_range(today) or DayRange(day=today)
            self._soc_history_merged_day = None
        if self._soc_history_merged_day != today and await self._merge_recorded_soc(now):
            self._soc_history_merged_day = today

    async def _load_soc_day_range(self, today: date) -> DayRange | None:
        try:
            stored = await self._soc_day_store.async_load()
        except Exception:  # a missing store must not block the run
            _LOGGER.debug("Could not load the SOC day range", exc_info=True)
            return None
        if not isinstance(stored, dict) or stored.get("day") != today.isoformat():
            return None
        return DayRange(
            day=today,
            past_low=_point_from_json(stored.get("past_low")),
            past_high=_point_from_json(stored.get("past_high")),
        )

    def _planned_soc_entity_id(self) -> str | None:
        """The planned battery-level sensor, looked up so a rename still hits."""
        return er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.config_entry.entry_id}_battery_soc"
        )

    async def _merge_recorded_soc(self, now: datetime) -> bool:
        """Fold today's recorded planned SOC into the past latch.

        Returns whether history was actually consulted. False leaves the next
        run to try again -- the sensor may not be registered on the first
        cycle, and a recorder blip should not drop the rest of the day.
        """
        if self._soc_day_range is None:
            return False
        entity_id = self._planned_soc_entity_id()
        if entity_id is None:
            return False
        start = dt_util.start_of_local_day(dt_util.as_local(now))
        try:
            instance = get_instance(self.hass)
        except (KeyError, RuntimeError):
            return False

        def read() -> list[Point]:
            found = history.state_changes_during_period(
                self.hass,
                start,
                dt_util.as_utc(now),
                entity_id,
                True,  # no_attributes -- only the percentage is used
                False,  # descending
                None,  # limit
                True,  # include_start_time_state
            )
            return recorded_soc_points(found.get(entity_id, []), now)

        try:
            points = await instance.async_add_executor_job(read)
        except Exception:  # a history probe must never break a run
            _LOGGER.debug("Could not read today's planned SOC history", exc_info=True)
            return False
        latch_past_soc(self._soc_day_range, points)
        return True

    async def _save_soc_day_range(self) -> None:
        day_range = self._soc_day_range
        if day_range is None:
            return
        try:
            await self._soc_day_store.async_save(
                {
                    "day": day_range.day.isoformat(),
                    "past_low": _point_to_json(day_range.past_low),
                    "past_high": _point_to_json(day_range.past_high),
                }
            )
        except Exception:  # losing the latch is recoverable from history
            _LOGGER.debug("Could not store the SOC day range", exc_info=True)

    def _schema_supported(self, plan: Plan) -> bool:
        """Refuse a plan written to a schema major we do not understand.

        A major bump means a column was renamed or removed, or a unit or sign
        convention changed. Parsing it anyway would not raise -- it would
        quietly produce a plan with, say, an inverted battery sign, and the
        executor would act on it. Discarding the plan makes it stale instead,
        which the watchdog already handles safely.
        """
        major = schema_major(plan.schema_version)
        if major is None or major == SUPPORTED_PLAN_SCHEMA_MAJOR:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_PLAN_SCHEMA)
            return True

        _LOGGER.error(
            "EMHASS returned plan schema %s; this integration understands major "
            "%s. Ignoring the plan rather than risking a misread of it.",
            plan.schema_version,
            SUPPORTED_PLAN_SCHEMA_MAJOR,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_PLAN_SCHEMA,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_PLAN_SCHEMA,
            translation_placeholders={
                "found": str(plan.schema_version),
                "supported": str(SUPPORTED_PLAN_SCHEMA_MAJOR),
            },
        )
        return False

    def _diagnose_infeasible(
        self, built: PayloadResult, action: str, now: datetime
    ) -> list[Finding]:
        """Run infeasibility.py's checks on the request EMHASS just refused.

        Only ever called for an infeasible run, so it costs nothing on a
        normal one. A few loops over the horizon, cheap enough to run inline.
        Every finding goes to the log, where the repair issue points; the
        issue itself shows only the headline. A failure here must never cost
        the run, so it falls back to no findings and the generic issue text.
        """
        try:
            names = [
                subentry.title
                if (subentry := self.config_entry.subentries.get(subentry_id))
                else f"Deferrable {k}"
                for k, subentry_id in enumerate(built.load_order)
            ]
            names.extend(row.name for row in built.extra_rows)
            findings = diagnose(built.payload, load_names=names, warnings=built.warnings, now=now)
        except Exception:  # a diagnosis must never break a run
            _LOGGER.debug("Could not diagnose the infeasible %s run", action, exc_info=True)
            return []
        for finding in findings:
            _LOGGER.warning(
                "%s infeasible, %s: %s. %s",
                action,
                finding.severity.value,
                finding.title,
                finding.detail,
            )
        return findings

    def _track_infeasible_issue(
        self, infeasible: bool, action: str, findings: list[Finding] | None = None
    ) -> None:
        """Raise or clear the whole-integration infeasible-run repair.

        EMHASS reports infeasibility for the problem as a whole, with no hint
        at which load caused it, so this is one issue per integration rather
        than per load (contrast :meth:`LoadNumber._check_thermal_reachability`,
        which can name the offending load and so gets its own issue each).

        When infeasibility.py names a cause, the issue switches to that cause's
        own translation under the same issue id. Re-creating the issue updates
        it in place, so a changed cause replaces the old text and nothing is
        left behind to clear separately.
        """
        if not infeasible:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_OPTIMIZATION_INFEASIBLE)
            return
        translation_key = ISSUE_OPTIMIZATION_INFEASIBLE
        placeholders = {"action": action}
        top = headline(findings or [])
        if top is not None and top.code in INFEASIBLE_CAUSE_CODES:
            translation_key = f"{ISSUE_OPTIMIZATION_INFEASIBLE}_{top.code}"
            critical = sum(1 for f in findings or [] if f.severity is Severity.CRITICAL)
            placeholders = {**top.placeholders, "action": action, "total": str(critical)}
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_OPTIMIZATION_INFEASIBLE,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=translation_key,
            translation_placeholders=placeholders,
        )

    def _track_tank_behind_issues(self, shortfalls: dict[str, TankShortfall]) -> None:
        """Raise or clear the per-tank "cannot reach its target in time" warning.

        The request already carries a floor lowered to what the heater can
        reach (``WaterTankConfig.to_emhass``), so the run goes ahead; this only
        says the schedule is being missed. One issue per tank, cleared by the
        first request in which its schedule is reachable again.
        """
        tanks = [load for load in self.loads.all() if load.is_water_tank]
        # A deleted tank is never visited below, so sweep its leftover warning.
        prefix = f"{ISSUE_TANK_BEHIND_SCHEDULE}_"
        current = {f"{prefix}{load.subentry_id}" for load in tanks}
        for domain, issue_id in list(ir.async_get(self.hass).issues):
            if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in current:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        for load in tanks:
            issue_id = f"{prefix}{load.subentry_id}"
            shortfall = shortfalls.get(load.subentry_id)
            if shortfall is None:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_TANK_BEHIND_SCHEDULE,
                translation_placeholders={
                    "name": load.name,
                    "current": f"{shortfall.current:.1f}",
                    "required": f"{shortfall.required:.1f}",
                    "achievable": f"{shortfall.achievable:.1f}",
                    "time": shortfall.moment.strftime("%H:%M"),
                    "power": format_power(shortfall.power_w),
                },
            )

    def _track_never_started_issues(self) -> None:
        """Raise or clear the per-load "it never started" repair.

        One issue per load, like :meth:`LoadNumber._check_thermal_reachability`:
        only that appliance is affected, and the fix is its own -- a dishwasher
        whose own start button was never pressed, a plug that does not resume
        the program on power-up, a breaker left off.

        Read off ``last_completion_reason`` rather than raised from inside
        ``check_auto_disarm``, so that the runtime stays free of Home Assistant
        plumbing and the issue survives being recomputed every cycle: it is
        cleared by the next run that ends any other way, which is the only
        evidence that whatever was wrong has been dealt with.
        """
        for load in self.loads.all():
            issue_id = f"{ISSUE_LOAD_NEVER_STARTED}_{load.subentry_id}"
            if load.last_completion_reason != COMPLETION_NEVER_STARTED:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_LOAD_NEVER_STARTED,
                translation_placeholders={
                    "name": load.name,
                    "hours": f"{load.operating_hours:g}",
                },
            )

    def _track_run_failed_issue(self, failed: bool, action: str, message: str) -> None:
        """Raise or clear the whole-integration run-failed repair.

        Covers a run that errored outright -- EMHASS unreachable, it rejected
        the request, or raised internally -- as distinct from
        :meth:`_track_infeasible_issue`, where EMHASS answered normally but
        found no usable plan. Without this, such a failure was only a
        DataUpdateCoordinator warning in the log, easy to miss until stale
        data or a stuck plan made it obvious some time later.
        """
        if not failed:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_RUN_FAILED)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_RUN_FAILED,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_RUN_FAILED,
            translation_placeholders={"action": action, "error": message},
        )

    def _track_degraded_plan_issue(self, action: str, plan: Plan | None) -> None:
        """Raise or clear the repairs for a plan EMHASS solved only in part.

        EMHASS answers a time-limited solve and a relaxed fallback with status
        "ok", so nothing else would notice them. A relaxed plan's repair says
        why the executor is not acting on it; a time-limited one is followed,
        and its repair only points at the solver time limit. Both clear on the
        next full solve.
        """
        status = plan.optim_status if plan is not None else None
        if status == TIME_LIMITED_OPTIM_STATUS:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_PLAN_TIME_LIMITED,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_PLAN_TIME_LIMITED,
                translation_placeholders={"action": action},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_PLAN_TIME_LIMITED)
        if status is None or status not in DEGRADED_OPTIM_STATUSES:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_PLAN_DEGRADED)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_PLAN_DEGRADED,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_PLAN_DEGRADED,
            translation_placeholders={"action": action, "status": status},
        )

    def _track_pv_tail_issue(
        self, end_soc: EndSocDecision, pv: Series | None, horizon_end: datetime
    ) -> None:
        """Raise or clear the "add Solcast day 3" nudge.

        Only when the fix is genuinely one click away: Optimized mode is on,
        the PV forecast runs out within half a day past the horizon, the
        selected PV profile is Solcast, and its day-3 sensor exists but is not
        in the profile's entity list. Everything else -- other profiles, no
        such sensor -- just gets the honest ``pv_tail: assumed zero``
        annotation on the End SOC target sensor. Never a substitute for the
        heuristic's own degradation, which is safe (darkness is assumed, so
        the target only errs high).
        """
        selection = self.config.pv
        actionable = (
            end_soc.details.get("mode") == END_SOC_OPTIMIZED
            and "fallback" not in end_soc.details
            and (pv is None or not pv.covers(horizon_end + timedelta(hours=12)))
            and selection.key == PROFILE_KEY_PV_SOLCAST
            and self.hass.states.get(SOLCAST_DAY3_ENTITY) is not None
            and SOLCAST_DAY3_ENTITY not in (selection.options.get("entities") or [])
        )
        if not actionable:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_PV_TAIL_SHORT)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_PV_TAIL_SHORT,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_PV_TAIL_SHORT,
            translation_placeholders={"entity": SOLCAST_DAY3_ENTITY},
        )

    def _terminal_load_source_signature(self) -> dict[str, Any]:
        """Fingerprint of the configured load source for cache validation."""
        load_cfg = self.config.load
        return {
            "key": load_cfg.key,
            "options": dict(load_cfg.options),
        }

    async def async_load_terminal_load(self) -> None:
        """Restore the last plan's ``p_load`` series if still recent.

        Gives ``decide_end_soc`` a load shape on the first post-restart solve
        when the configured load profile delegates forecasting to EMHASS.
        """
        try:
            stored = await self._terminal_load_store.async_load()
        except Exception:  # a missing or corrupt store must not block setup
            _LOGGER.debug("Could not load persisted terminal load series", exc_info=True)
            return
        if not isinstance(stored, dict):
            return
        expected_source = self._terminal_load_source_signature()
        if stored.get("source") != expected_source:
            return
        saved_at_raw = stored.get("saved_at")
        saved_at = dt_util.parse_datetime(saved_at_raw) if isinstance(saved_at_raw, str) else None
        if saved_at is None or saved_at.tzinfo is None:
            return
        if dt_util.utcnow() - dt_util.as_utc(saved_at) > _TERMINAL_LOAD_MAX_AGE:
            return
        raw_points = stored.get("points")
        if not isinstance(raw_points, list):
            return
        points: list[Point] = []
        for item in raw_points:
            if not isinstance(item, list | tuple) or len(item) != 2:
                continue
            ts_raw, val = item
            ts = dt_util.parse_datetime(ts_raw) if isinstance(ts_raw, str) else None
            if (
                ts is None
                or ts.tzinfo is None
                or isinstance(val, bool)
                or not isinstance(val, int | float)
                or not math.isfinite(val)
            ):
                continue
            points.append(Point(time=dt_util.as_utc(ts), value=float(val)))
        if points:
            self._last_plan_load = Series(points)
            self._last_plan_load_saved_at = dt_util.as_utc(saved_at)
            self._last_plan_load_source = expected_source

    async def _save_terminal_load(self, series: Series, now: datetime) -> None:
        try:
            await self._terminal_load_store.async_save(
                {
                    "source": self._terminal_load_source_signature(),
                    "saved_at": dt_util.as_utc(now).isoformat(),
                    "points": [[point.time.isoformat(), point.value] for point in series],
                }
            )
        except Exception:  # losing the cache only affects the first post-restart run
            _LOGGER.debug("Could not store persisted terminal load series", exc_info=True)

    def _load_for_terminal(
        self, load: Series, now: datetime | None = None
    ) -> tuple[Series | None, str]:
        """The load series terminal.decide_end_soc should reason about.

        Most load profiles hand the companion a real forecast, used as-is.
        Settings-only ones ("House load sensor" among them) hand EMHASS the
        forecasting job instead and return nothing here -- EMHASS still
        computes a real forecast, it just never reaches the companion,
        except baked into the ``p_load`` column of whatever it last actually
        solved. Borrowing that column from the previous plan gives Optimized
        mode a genuine (if one-cycle-stale) household shape to work with,
        instead of falling back to same-as-start on every single run.

        The borrowed series' own timestamps land within the *current* run's
        horizon (last cycle's horizon, shifted by roughly one MPC interval),
        not in the tail past it -- but that is exactly what
        ``_optimized``'s existing "look 24h back" fallback already expects,
        so no further handling is needed once a series reaches it.
        """
        if load:
            return load, LOAD_SOURCE_PROFILE
        if self.data is not None and self.data.plan is not None:
            borrowed = self.data.plan.series("p_load")
            if borrowed:
                return borrowed, LOAD_SOURCE_LAST_PLAN
        if (
            self._last_plan_load
            and self._last_plan_load_source == self._terminal_load_source_signature()
        ):
            reference_now = now if now is not None else dt_util.utcnow()
            saved_at = self._last_plan_load_saved_at
            if (
                saved_at is None
                or dt_util.as_utc(reference_now) - saved_at <= _TERMINAL_LOAD_MAX_AGE
            ):
                return self._last_plan_load, LOAD_SOURCE_LAST_PLAN
        return None, LOAD_SOURCE_PROFILE

    async def _build(self, action: str) -> tuple[PayloadInputs, PayloadResult]:
        config = self.config
        now = dt_util.utcnow()
        step = timedelta(minutes=config.time_step_minutes)
        horizon_end = now + step * config.horizon_steps
        topology = build_topology_from_entry(self.config_entry)
        fleet_mode = len(topology.inverters) > 1
        # One fetch per PV array: array 0 is the configured PV profile, any
        # further array carries its own selection. Nothing extra is fetched on a
        # single-inverter site.
        extra_arrays = (
            [array for array in topology.pv_arrays if array.id != PRIMARY_PV_ARRAY_ID]
            if fleet_mode
            else []
        )
        spot_resolved, sell_resolved, pv, load, *extra_pv = await asyncio.gather(
            self._series_with_meta(config.price, PROFILE_KIND_PRICE),
            self._series_with_meta(config.sell_price, PROFILE_KIND_PRICE),
            self._series(config.pv, PROFILE_KIND_PV),
            self._series(config.load, PROFILE_KIND_LOAD),
            *(
                self._series(
                    ProfileSelection(
                        key=array.forecast.profile, options=array.forecast.options_dict()
                    ),
                    PROFILE_KIND_PV,
                )
                for array in extra_arrays
            ),
        )
        spot = spot_resolved.series
        sell_spot = sell_resolved.series
        self._require_non_empty_price_series(config.price, spot, side="buy")
        self._require_non_empty_price_series(config.sell_price, sell_spot, side="sell")
        pv_array_series = {
            array.id: series for array, series in zip(extra_arrays, extra_pv, strict=True)
        }

        # Only fetched once a thermal load exists: the outdoor forecast is what
        # the thermal model cools towards, and means nothing without one.
        outdoor = Series.empty()
        if self.loads.needs_outdoor_temperature and config.temperature:
            outdoor = await self._series(config.temperature, PROFILE_KIND_TEMPERATURE)
        self._outdoor_forecast = outdoor
        self.sync_heat_pump_thresholds(now)

        buy = sell = None
        network_warnings: list[str] = []
        price_warnings: list[str] = []
        price_source_end: datetime | None = None
        sell_price_source_end: datetime | None = None
        sell_price_valid_until: datetime | None = None
        # Past the horizon too: the end-SOC lookahead reads the day beyond it.
        fill_until = horizon_end + END_SOC_LOOKAHEAD
        if spot_resolved.has_forecast and spot:
            if spot_resolved.real_end is None:
                price_source_end = spot.start - timedelta(seconds=1)
                price_warnings.append("No published prices for today; using forecast prices.")
            else:
                price_source_end = spot_resolved.real_end
                real_until = spot_resolved.real_end + (spot.step() or timedelta())
                if spot_resolved.real_end < now:
                    price_warnings.append("No published prices for today; using forecast prices.")
                elif real_until < now + timedelta(hours=24):
                    forecast_from = next(
                        (p.time for p in spot if p.time > spot_resolved.real_end),
                        real_until,
                    )
                    price_warnings.append(
                        f"Estimated prices from {dt_util.as_local(forecast_from):%d %b %H:%M %Z}: "
                        "price source forecast."
                    )
        spot_stale = spot_resolved.data_status == "stale" or (
            spot_resolved.data_updated is not None
            and now - spot_resolved.data_updated > PRICE_FORECAST_STALE_LIMIT
        )
        if spot_stale:
            price_warnings.append("Price source data is stale.")
        if (
            spot
            and not spot_resolved.has_forecast
            and self.price_forecast is not None
            and not spot.covers(fill_until)
        ):
            spot, price_source_end, forecast_warning = await self._fill_spot_from_forecast(
                spot, now, fill_until
            )
            if forecast_warning:
                price_warnings.append(forecast_warning)
        self._require_active_price_coverage(
            config.price,
            spot,
            side="buy",
            now=now,
            step=step,
            real_end=spot_resolved.real_end,
            has_forecast=spot_resolved.has_forecast,
        )
        if config.sell_price:
            if spot:
                buy = config.tariff.buy.apply(self.hass, spot)
            elif (native := self._native_prices(now, fill_until, step)) is not None:
                buy = native[0]
            if sell_spot:
                raw_sell_step = sell_spot.step()
                sell_real_until = sell_spot.end + (raw_sell_step or timedelta())
                sell_filled_end: datetime | None = None
                if not sell_resolved.has_forecast and not sell_spot.covers(fill_until):
                    sell_forecast: Series | None = None
                    use_client = self.price_forecast is not None
                    if (
                        not use_client
                        and spot_resolved.has_forecast
                        and spot
                        and not spot_stale
                        and (
                            spot.end >= sell_real_until
                            if raw_sell_step is not None
                            else spot.end > sell_spot.end
                        )
                    ):
                        sell_forecast = spot
                    if use_client or sell_forecast is not None:
                        (
                            sell_spot,
                            sell_filled_end,
                            sell_forecast_warning,
                        ) = await self._fill_sell_from_forecast(
                            sell_spot, now, fill_until, forecast=sell_forecast
                        )
                        if sell_forecast_warning:
                            price_warnings.append(sell_forecast_warning)
                self._require_active_price_coverage(
                    config.sell_price,
                    sell_spot,
                    side="sell",
                    now=now,
                    step=step,
                    real_end=sell_resolved.real_end,
                    has_forecast=sell_resolved.has_forecast,
                )
                sell = config.tariff.sell.apply(self.hass, sell_spot)
                default_sell_step = raw_sell_step or timedelta(minutes=config.time_step_minutes)
                if sell_resolved.has_forecast:
                    if sell_resolved.real_end is None:
                        sell_price_source_end = sell.start - timedelta(seconds=1)
                        sell_price_valid_until = sell.start
                    else:
                        real_sell_step = (
                            Series(p for p in sell_spot if p.time <= sell_resolved.real_end).step()
                            or default_sell_step
                        )
                        sell_price_source_end = sell_resolved.real_end
                        sell_price_valid_until = sell_resolved.real_end + real_sell_step
                elif sell_filled_end is not None:
                    sell_price_source_end = sell_filled_end
                    sell_price_valid_until = sell_filled_end + default_sell_step
                else:
                    sell_price_source_end = sell.end
                    sell_price_valid_until = sell.end + default_sell_step
        elif spot:
            buy, sell = config.tariff.compose(self.hass, spot)
        elif (native := self._native_prices(now, fill_until, step)) is not None:
            buy, sell = native
        if (buy or sell) and self.network_calendar is not None:
            # Bands add the network operator's own energy-fee structure on
            # top of the supplier tariff `Tariff.compose` just produced --
            # same Series in, same Series out, so nothing downstream has to
            # know a network profile exists. Holiday dates are resolved
            # for exactly the dates this horizon touches (two or three,
            # normally), not the whole calendar year.
            dates: set[date] = set()
            if buy:
                dates.update(self.network_calendar.dates_in(buy))
            if sell:
                dates.update(self.network_calendar.dates_in(sell))
            entity_id = next(iter(self.network_calendar.holiday_entities()), None)
            network_warnings = await self.holiday_cache.async_ensure(self.hass, entity_id, dates)
            buy, sell = self.network_calendar.apply_bands(buy, sell, self.holiday_cache)

        pv_live_w = self._read_pv_live()
        # The live sensor measures the whole site, array 0's forecast only array 0.
        snow_detection_paused = (
            fleet_mode and len(topology.pv_arrays) > 1 and bool(self.config.pv_live_entity)
        )
        snow_pv = pv
        if fleet_mode and not snow_pv and len(topology.pv_arrays) == 1:
            snow_pv = pv_array_series.get(topology.pv_arrays[0].id) or pv
        pv_snow_factor = self._update_snow_cover(
            now, snow_pv, pv_live_w, detect=not snow_detection_paused
        )

        settings = self._forecast_profile_settings()
        if EMHASS_CONF_LOAD_FORECAST_METHOD in settings:
            method, load_bootstrap = await self._resolve_load_forecast_method(
                settings, now, horizon_end
            )
            _set_load_forecast_method(settings, method)
            if load_bootstrap is not None:
                load = load_bootstrap

        # EMHASS skips its own history fetch only when the load series is a list
        # and so is the weather forecast (a PV series was sent) -- or PV is off.
        pv_used = (
            bool(topology.pv_arrays)
            if fleet_mode
            else (bool(config.pv.key) and settings.get("set_use_pv", True) is not False)
        )
        if fleet_mode:
            pv_sent = bool(topology.pv_arrays) and all(
                bool(pv if array.id == PRIMARY_PV_ARRAY_ID else pv_array_series.get(array.id))
                for array in topology.pv_arrays
            )
        else:
            pv_sent = bool(pv)
        if action == ACTION_MPC and pv_used and (not load or not pv_sent):
            load = (
                await self._ensure_history_fetchable(
                    settings, now, horizon_end, bool(load), pv_sent=pv_sent
                )
                or load
            )

        # Whether this request will carry a load series at all -- read off the
        # same emptiness test payload.build_payload uses to decide whether to
        # emit ``load_power_forecast``, so the two can never disagree about
        # what was actually sent. A profile that supplies its own series
        # (forecast from an entity) counts here exactly like a bootstrap one:
        # what matters to EMHASS is only whether the key is present.
        self._sent_load_list = bool(load)

        # Sourceless loads (no power sensor, no control entity) get their
        # accumulator advanced from the *previous* run's plan before it is
        # replaced -- the only chance to see it, and the reason this must run
        # before deferrable_loads() below reads completed_timesteps out of it.
        if self.data is not None:
            self.loads.assume_from_plan(self.data.plan, self.data.load_order, now)
        # Which loads that same plan already commits to at this instant -- read
        # before it is replaced, for the same reason, and the only thing that
        # lets the payload distinguish a block this integration scheduled from
        # an appliance that started on its own. Unconditional: with no previous
        # data every load must be reset to uncommitted, not left as it was.
        self.loads.adopt_plan_commitments(
            self.data.plan if self.data else None,
            self.data.load_order if self.data else [],
            now,
            untrusted=self.plan_is_stale or self.plan_is_degraded,
        )
        # Every load, every cycle. Deliberately outside the branch above and
        # not folded back into assume_from_plan: a request or forced run that
        # has had what it asked for must clear itself whether or not there is a
        # previous plan, and whether or not this load is one of the sourceless
        # ones that plan could speak for. Ordered between the two calls because
        # it reads the accumulator assume_from_plan just advanced, and writes
        # the armed flag apply_surplus below reads back.
        self.loads.check_auto_disarm(now, config.time_step_minutes)
        self._track_never_started_issues()
        # Read before apply_surplus rather than beside decide_end_soc below:
        # the night-cover ceiling is sized against how full the battery already
        # is, so the budget cannot be derived without it. A pure state read
        # with nothing else riding on where it happens.
        if fleet_mode:
            battery_soc = self._read_battery_socs(topology)
            soc_init = aggregate_soc(topology.batteries, battery_soc)
            battery_view = aggregate_battery(config.battery, topology.batteries)
        else:
            battery_soc = {}
            soc_init = self._read_soc()
            battery_view = config.battery
        if self.data is not None:
            # Re-derive each surplus load's hours and window from the spare PV
            # the previous plan predicted. Must run *after*
            # assume_from_plan (whose accumulator feeds the energy cap) and
            # before deferrable_loads() below reads the budget back out.
            self.loads.apply_surplus(
                self.data.plan,
                self.data.load_order,
                now,
                config.time_step_minutes,
                battery=battery_view,
                hybrid=config.hybrid_inverter,
                soc_now=soc_init,
            )
            # Same lagged pairing, right beside it: latch or release each
            # flagged load's held battery-lockout window from the same
            # previous plan, before deferrable_loads() below projects it.
            self.loads.apply_battery_lockout(
                self.data.plan, self.data.load_order, now, config.time_step_minutes
            )
        end_soc: EndSocDecision | None = None
        if battery_view.enabled and soc_init is not None:
            load_for_terminal, load_source = self._load_for_terminal(load, now)
            # The end-of-horizon target must count on the same sun the plan
            # does, or a snowed-in house ends the horizon empty, waiting for
            # a replenishment the scaled forecast never promised.
            pv_expected = pv.scaled(pv_snow_factor) if pv and pv_snow_factor != 1.0 else pv
            if fleet_mode:
                pv_expected = _sum_series([pv_expected, *pv_array_series.values()])
            end_soc = decide_end_soc(
                mode=config.battery.end_soc_mode,
                soc_init=soc_init,
                battery=battery_view,
                now=now,
                horizon_end=horizon_end,
                step=step,
                pv=pv_expected or None,
                load=load_for_terminal,
                load_source=load_source,
                buy_price=buy,
                # Both sides of the meter: the shipping rule only lets the
                # night cover go early when selling it beats buying it back,
                # which needs the export price and the export limit.
                sell_price=sell,
                grid=config.grid,
                previous=self._end_soc,
                price_real_end=price_source_end,
            )
            self._track_pv_tail_issue(end_soc, pv or None, horizon_end)
            annotate_final_reward(
                end_soc,
                config.battery.soc_final_reward_factor,
                sent=self.soc_final_reward_supported,
                min_version=MIN_EMHASS_VERSION_SOC_FINAL_REWARD,
            )
        self._end_soc = end_soc

        demand_pricing = self.demand_charge_pricing(now)
        current_period_peak_w: float | list[float] | None = None
        capacity_interval_timesteps: int | list[int] = (
            demand_pricing.interval_timesteps if demand_pricing else 1
        )
        capacity_interval_history_w: list[float] | list[list[float]] | None = None
        rates = demand_pricing.effective_rates if demand_pricing else None
        trackers = self.peak_trackers or (
            [self.peak_tracker] if self.peak_tracker is not None else []
        )
        tier_floors = bool(
            self.network_calendar
            and any(charge.min_peak_kw > 0 for charge in self.network_calendar.demand_charges)
        )
        if (
            demand_pricing is not None
            and rates is not None
            and action == ACTION_MPC
            and (trackers or tier_floors)
        ):
            # Watts, matching every other power figure this integration sends
            # -- current_period_peak is MPC-only in EMHASS (see
            # docs/network_tariffs_plan.md, "Day-ahead versus MPC"), so a
            # day-ahead run gets no floor and no memory either way.
            charges = self.network_calendar.demand_charges if self.network_calendar else []
            # A component's tier limit floors its peak even when no tracker
            # backs it (no grid-import meter), or the upper tier would price
            # the whole peak. Trackers and rates that diverge are padded.
            peaks_w = [
                max(
                    trackers[i].floor_kw if i < len(trackers) else 0.0,
                    charges[i].min_peak_kw if i < len(charges) else 0.0,
                )
                * 1000
                for i in range(len(rates))
            ]
            ns = demand_pricing.interval_timesteps_list
            histories = [
                self._capacity_interval_history_w(
                    now,
                    step,
                    ns[i] if i < len(ns) else 1,
                    trackers[i] if i < len(trackers) else None,
                )
                for i in range(len(rates))
            ]
            if len(rates) == 1:
                current_period_peak_w = peaks_w[0]
                capacity_interval_timesteps = ns[0] if ns else 1
                capacity_interval_history_w = histories[0]
            else:
                current_period_peak_w = peaks_w
                capacity_interval_timesteps = ns[0] if ns and len(set(ns)) == 1 else ns
                capacity_interval_history_w = histories

        # Mechanism 3 (docs/network_tariffs_plan.md): the windowed hard cap.
        # Gated on the same version as the priced peak -- maximum_power_from_grid
        # as a *list* is verified from v0.18.0 on, same as current_period_peak,
        # and an older backend would either reject it or (per
        # _prepare_power_limit_array) silently collapse a wrong-length list to
        # its first element repeated, which is worse than not sending one.
        calendar = self.network_calendar
        capacity_limit_w: float | None = None
        capacity_limit_window: Callable[[datetime], bool] | None = None
        demand_fallback_ceiling_w: float | None = None
        demand_window: Callable[[datetime], bool] | None = None
        demand_charge_window: (
            Callable[[datetime], bool] | list[Callable[[datetime], bool]] | None
        ) = None
        array_capable = self.backend_version is not None and version_at_least(
            self.backend_version, MIN_EMHASS_VERSION_DEMAND_CHARGE
        )
        if array_capable and calendar is not None:
            if (
                calendar.capacity_limit is not None
                and calendar.capacity_limit.ceiling_kw is not None
            ):
                # An explicit subscribed-tier ceiling, independent of whether
                # the demand charge itself can be priced.
                capacity_limit_w = calendar.capacity_limit.ceiling_kw * 1000

                def capacity_limit_window(when: datetime) -> bool:
                    return calendar.in_capacity_window(when, self.holiday_cache)

            if (
                demand_pricing is not None
                and demand_pricing.sheet_rate is not None
                and demand_pricing.effective_rate_per_kw is None
                and self.peak_target_kw is not None
                and calendar.demand_charges
            ):
                # The peak cannot be safely priced right now (old backend, or
                # a real window this backend cannot mask) but a rate is
                # configured, so a windowed demand charge is still enforced --
                # as a ceiling instead of a price. See number.PeakTargetNumber.
                # For K>1 the fallback window is the union of every component.
                demand_fallback_ceiling_w = self.peak_target_kw * 1000

                def demand_window(when: datetime) -> bool:
                    return calendar.in_any_demand_window(when, self.holiday_cache)

            if (
                demand_pricing is not None
                and rates is not None
                and demand_pricing.any_windowed
                and calendar.demand_charges
            ):
                # The peak *is* being priced, and at least one component window
                # is restricted, so the mask must go with it -- see "The window
                # mask" in docs/network_tariffs_plan.md. demand_pricing already
                # confirmed the backend supports it before setting windowed.
                if len(calendar.demand_charges) == 1:

                    def demand_charge_window(when: datetime) -> bool:
                        return calendar.in_demand_window(when, self.holiday_cache)

                else:
                    demand_charge_window = [
                        (
                            lambda when, *, _i=index: calendar.in_demand_window(
                                when, self.holiday_cache, index=_i
                            )
                        )
                        for index in range(len(calendar.demand_charges))
                    ]

        from .load_availability import DAYS, PowerControl, WeeklyAvailability, async_read_schedule

        availability = {}
        power_limits = {}
        # One load whose helper or charger number cannot be read must not cost
        # the battery and every other load their plan: it is parked for this
        # run instead, matching the executor, which keeps it off (live_ceiling).
        unavailable: dict[str, str] = {}
        for scheduled_load in self.loads.all():
            if not scheduled_load.enabled:
                continue
            key = scheduled_load.subentry_id
            if scheduled_load.power_control_entity:
                if not scheduled_load.control_entity:
                    unavailable[key] = "power control requires a start/stop control entity"
                    continue
                try:
                    power_limits[key] = PowerControl.from_state(
                        self.hass.states.get(scheduled_load.power_control_entity)
                    )
                except ValueError as err:
                    unavailable[key] = str(err)
                    continue
                availability[key] = WeeklyAvailability.parse(
                    {day: [{"from": "00:00", "to": "24:00"}] for day in DAYS},
                    scheduled_load.nominal_power_w,
                )
            if scheduled_load.availability_schedule:
                try:
                    availability[key] = await async_read_schedule(
                        self.hass,
                        scheduled_load.availability_schedule,
                        scheduled_load.nominal_power_w,
                    )
                except Exception as err:  # noqa: BLE001 - any helper fault parks the load
                    if scheduled_load.sequence_cycle_active:
                        # A running cycle finishes whatever the helper says
                        # (live_ceiling), so its draw must stay in the plan.
                        continue
                    availability.pop(key, None)
                    power_limits.pop(key, None)
                    unavailable[key] = f"cannot read allowed times: {err}"

        loads = await self._with_prior_heat(self.deferrable_loads(now), now)
        inputs = PayloadInputs(
            load_availability=availability,
            load_power_limits=power_limits,
            load_unavailable=unavailable,
            load_schedule_overrides={
                load.subentry_id
                for load in self.loads.all()
                if load.mode == LOAD_MODE_FORCE_ON or load.sequence_start_pending
            },
            load_power_controls={
                load.subentry_id for load in self.loads.all() if load.power_control_entity
            },
            action=action,
            now=now,
            backend_version=self.backend_version,
            use_pv=bool(config.pv.key),
            num_lags=config.dayahead_num_lags,
            row_zero_mode=self._row_zero_mode,
            time_step_minutes=config.time_step_minutes,
            horizon_steps=config.horizon_steps,
            battery=config.battery,
            grid=config.grid,
            hybrid_inverter=config.hybrid_inverter,
            loads=loads,
            load_groups=self.load_groups(),
            pv=pv or None,
            load=load or None,
            buy_price=buy,
            sell_price=sell,
            price_source_end=price_source_end,
            sell_price_source_end=sell_price_source_end,
            sell_price_valid_until=sell_price_valid_until,
            outdoor_temperature=outdoor or None,
            soc_init=soc_init,
            battery_soc=battery_soc,
            topology=topology,
            pv_array_series=pv_array_series,
            soc_final=end_soc.soc if end_soc else None,
            pv_live_w=pv_live_w,
            pv_snow_factor=pv_snow_factor,
            load_live_w=self._read_load_live(),
            grid_import_limit_w=self._grid_import_limit_w(config),
            grid_export_limit_w=self._read_grid_limit(config.grid.export_limit_entity, "export"),
            mix_beta=self.mix_beta,
            cost_fun=self.cost_fun,
            extra_settings=settings,
            network_demand_charge_configured=demand_pricing is not None,
            flat_demand_charge_per_kw=self.flat_demand_charge_per_kw,
            demand_charge_rate_per_kw=(
                rates if rates is not None and len(rates) > 1 else (rates[0] if rates else None)
            ),
            current_period_peak_w=current_period_peak_w,
            capacity_interval_timesteps=capacity_interval_timesteps,
            capacity_interval_history_w=capacity_interval_history_w,
            capacity_limit_w=capacity_limit_w,
            capacity_limit_window=capacity_limit_window,
            demand_fallback_ceiling_w=demand_fallback_ceiling_w,
            demand_window=demand_window,
            demand_charge_window=demand_charge_window,
            send_charge_power_derating=(
                self.backend_version is not None
                and version_at_least(self.backend_version, MIN_EMHASS_VERSION_CHARGE_DERATING)
            ),
            send_soc_final_reward=self.soc_final_reward_supported,
            solver_settings=config.solver,
            battery_reserve=self.active_battery_reserve(now),
        )
        try:
            built = build_payload(inputs)
        except PayloadError as err:
            raise UpdateFailed(str(err)) from err
        if snow_detection_paused:
            built.warnings.append(
                "Automatic snow detection is paused: the live PV sensor measures the whole "
                "site and the site has several PV arrays. Only a manual snow cover override "
                "applies, to PV array 0."
            )
        for series, method, label in (
            (buy, "load_cost_forecast_method", "buy price"),
            (sell, "production_price_forecast_method", "sell price"),
        ):
            if not series and method in built.defaulted_forecast_methods:
                message = (
                    f"No configured {label} forecast is available; using Companion's "
                    "fallback tariff. Configure a price source before relying on this plan."
                )
                built.warnings.append(message)
                _LOGGER.warning(message)
        if network_warnings or price_warnings:
            built.warnings = [*price_warnings, *network_warnings, *built.warnings]
        return inputs, built

    # -- input gathering ------------------------------------------------------

    async def _fill_series_from_forecast(
        self,
        series: Series,
        now: datetime,
        until: datetime,
        *,
        calibration: CalibrationHistory,
        store: Store[dict[str, Any]],
        forecast: Series | None = None,
        unavailable_prefix: str,
        estimated_prefix: str,
    ) -> tuple[Series, datetime | None, str | None]:
        """Stretch ``series`` to ``until`` with ``forecast`` or ``self.price_forecast``.

        Returns ``(series, real_end, warning)``. ``real_end`` is where the real
        source stopped, set only when a forecast was actually used, so the
        price-horizon observation keeps measuring the source and not the fill.
        Any failure leaves ``series`` untouched: the payload builder then repeats
        the previous day as it always did. Warn only when published price
        intervals do not cover the next 24 hours, not for lookahead-only fills.
        """
        real_until = series.end + (series.step() or timedelta())
        warn = real_until < now + timedelta(hours=24)
        try:
            if forecast is None:
                assert self.price_forecast is not None
                forecast = await self.price_forecast.async_get(now)
            calibration.update(series, forecast)
            store.async_delay_save(calibration.to_json, _PRICE_CALIBRATION_SAVE_DELAY)
            fill = fill_with_forecast(series, forecast, until, calibration.factor())
        except PriceForecastError as err:
            return series, None, f"{unavailable_prefix}: {err}." if warn else None
        if not warn:
            return fill.series, series.end, None
        source = (
            f"{fill.forecast_weight:.0%} forecast, {1 - fill.forecast_weight:.0%} previous day"
            if fill.forecast_weight > 0
            else "previous-day prices"
        )
        return (
            fill.series,
            series.end,
            f"{estimated_prefix} {dt_util.as_local(fill.forecast_from):%d %b %H:%M %Z}: {source}.",
        )

    async def _fill_spot_from_forecast(
        self, spot: Series, now: datetime, until: datetime
    ) -> tuple[Series, datetime | None, str | None]:
        """Stretch ``spot`` to the horizon with the price forecast, if it can."""
        return await self._fill_series_from_forecast(
            spot,
            now,
            until,
            calibration=self.price_calibration,
            store=self._price_calibration_store,
            unavailable_prefix="Price forecast unavailable",
            estimated_prefix="Estimated prices from",
        )

    async def _fill_sell_from_forecast(
        self,
        sell_spot: Series,
        now: datetime,
        until: datetime,
        *,
        forecast: Series | None = None,
    ) -> tuple[Series, datetime | None, str | None]:
        """Stretch an independent ``sell_spot`` to the horizon with a forecast."""
        return await self._fill_series_from_forecast(
            sell_spot,
            now,
            until,
            calibration=self.sell_price_calibration,
            store=self._sell_price_calibration_store,
            forecast=forecast,
            unavailable_prefix="Sell price forecast unavailable",
            estimated_prefix="Estimated sell prices from",
        )

    def _native_prices(
        self, now: datetime, until: datetime, step: timedelta
    ) -> tuple[Series, Series] | None:
        """Buy and sell series for a price profile that EMHASS prices itself.

        The fixed tariff fetches nothing and hands EMHASS a peak / off-peak
        split instead, so without this the tariff adjustments and the network
        profile's energy fees were never applied to it. Only built when one
        of them would change a price: otherwise EMHASS keeps pricing the run
        from the same settings, exactly as before.
        """
        config = self.config
        if config.tariff.is_identity and self.network_calendar is None and not config.sell_price:
            return None
        native = native_tariff_series(
            self._settings(config.price, PROFILE_KIND_PRICE), now, until, step
        )
        if native is None:
            return None
        buy, sell = native
        return (
            config.tariff.buy.apply(self.hass, buy),
            config.tariff.sell.apply(self.hass, sell) if sell else sell,
        )

    async def _series(self, selection: ProfileSelection, kind: str) -> Series:
        profile = self._profile(selection, kind)
        if profile is None or not profile.produces_series:
            return Series.empty()
        return await async_resolve_series(self.hass, profile, selection.options)

    async def _series_with_meta(self, selection: ProfileSelection, kind: str) -> ResolvedSeries:
        profile = self._profile(selection, kind)
        if profile is None or not profile.produces_series:
            return ResolvedSeries(series=Series.empty())
        return await async_resolve_series_with_meta(self.hass, profile, selection.options)

    def _settings(self, selection: ProfileSelection, kind: str) -> dict[str, Any]:
        """The ``emhass:`` settings one configured profile contributes.

        Routed through :meth:`_profile` for the same reason :meth:`_series` is:
        a settings-only profile that no longer resolves (deleted, renamed)
        would otherwise contribute nothing *silently*, and the run would go out
        with EMHASS falling back to its own persisted config. Failing here means
        ``_async_run``'s ProfileError handler names the missing profile.
        """
        profile = self._profile(selection, kind)
        if profile is None:
            return {}
        return resolve_settings(self.hass, profile, selection.options)

    def _require_non_empty_price_series(
        self,
        selection: ProfileSelection,
        series: Series,
        *,
        side: str,
    ) -> None:
        """Refuse to fall back to the default tariff when a dynamic price source is empty.

        Settings-only profiles (such as ``price/fixed``) and unconfigured
        selections are left untouched.
        """
        profile = self._profile(selection, PROFILE_KIND_PRICE)
        if profile is None or not profile.produces_series:
            return
        if not series:
            raise ProfileError(
                f"The configured {side} price profile '{selection.key}' returned "
                "no price data; refusing to fall back to the default tariff."
            )

    def _require_active_price_coverage(
        self,
        selection: ProfileSelection,
        series: Series,
        *,
        side: str,
        now: datetime,
        step: timedelta,
        real_end: datetime | None = None,
        has_forecast: bool = False,
    ) -> None:
        """Ensure a configured dynamic price source covers the first optimisation row.

        Runs after any configured forecast fill (so an expired raw source can be
        extended by a valid forecast at midnight) and before payload-level
        previous-day repetition. Uses local tail cadence rather than the
        whole-series mode so mixed-cadence series (e.g. 15-minute real prices
        followed by hourly forecast slots) are judged by the trailing slot's
        own length, and rejects an interior gap between expired real prices and
        a later forecast segment.
        """
        profile = self._profile(selection, PROFILE_KIND_PRICE)
        if profile is None or not profile.produces_series or not series:
            return
        first_row = row_zero_start(now, step, self._row_zero_mode)
        if series.value_at(first_row) is None:
            raise ProfileError(
                f"The configured {side} price profile '{selection.key}' does not "
                "cover the current optimisation interval "
                f"(starts at {dt_util.as_local(series.start):%Y-%m-%d %H:%M %Z}, "
                f"need {dt_util.as_local(first_row):%Y-%m-%d %H:%M %Z})."
            )
        if first_row >= series.end:
            tail_step = series.tail_step() or step
            valid_until = series.end + tail_step
            if valid_until <= first_row:
                raise ProfileError(
                    f"The configured {side} price profile '{selection.key}' has expired "
                    f"(last interval ended at {dt_util.as_local(valid_until):%Y-%m-%d %H:%M %Z}, "
                    f"need {dt_util.as_local(first_row):%Y-%m-%d %H:%M %Z})."
                )
            return
        if has_forecast and real_end is not None and real_end <= first_row:
            next_forecast = next((p.time for p in series if p.time > real_end), None)
            if next_forecast is not None and first_row < next_forecast:
                real_series = Series(p for p in series if p.time <= real_end)
                real_step = real_series.tail_step() or step
                real_valid_until = real_end + real_step
                if real_valid_until <= first_row:
                    raise ProfileError(
                        f"The configured {side} price profile '{selection.key}' has a gap "
                        "covering the current optimisation interval "
                        f"(real prices ended at {dt_util.as_local(real_valid_until):%Y-%m-%d %H:%M %Z}, "
                        f"forecast resumes at {dt_util.as_local(next_forecast):%Y-%m-%d %H:%M %Z})."
                    )

    def _profile(self, selection: ProfileSelection, kind: str) -> Profile | None:
        if not selection.key:
            return None
        profile = self.profiles.get(selection.key)
        if profile is None:
            raise ProfileError(
                f"The configured {kind} profile '{selection.key}' is no longer "
                "available. Reconfigure the integration to choose another."
            )
        return profile

    @property
    def soc_percent(self) -> float | None:
        """Battery state of charge as a percentage, for inverter templates."""
        fraction = self._read_soc()
        return None if fraction is None else fraction * 100

    def _read_soc(self) -> float | None:
        """Current battery state of charge, as a fraction.

        Home Assistant reports SOC as a percentage; EMHASS wants a fraction.
        Converting here, once, is what keeps the two conventions from being
        mixed up downstream.
        """
        if not self.config.battery.enabled or not self.config.soc_entity:
            return None
        return self._read_soc_entity(self.config.soc_entity)

    def _read_battery_socs(self, topology: Topology) -> dict[str, float]:
        """Each battery's SOC fraction by battery id; a battery without a reading is absent."""
        socs: dict[str, float] = {}
        for battery in topology.batteries:
            if not battery.soc_entity:
                continue
            soc = self._read_soc_entity(battery.soc_entity, fallback="no plan is made")
            if soc is not None:
                socs[battery.id] = soc
        return socs

    def _read_soc_entity(
        self,
        entity_id: str,
        *,
        fallback: str = "EMHASS will fall back to its configured initial SOC",
    ) -> float | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            _LOGGER.warning("Battery SOC entity %s is unavailable; %s", entity_id, fallback)
            return None
        try:
            return min(max(float(state.state) / 100.0, 0.0), 1.0)
        except ValueError:
            _LOGGER.warning(
                "Battery SOC entity %s has a non-numeric state: %s",
                entity_id,
                state.state,
            )
            return None

    def _unreadable_load_sensor(self, action: str, payload: dict[str, Any]) -> str | None:
        """The load sensor EMHASS could not read this run, or None if it can.

        Every load method but ``list`` leaves EMHASS to fetch
        ``sensor_power_load_no_var_loads`` itself, and an MPC run blends that
        reading into its own first forecast step (see ``build_payload``). With
        the entity unavailable that blend is NaN, which EMHASS does not guard:
        it fails inside its forecaster with "cannot convert float NaN to
        integer" and answers 500 with an HTML error page naming neither the
        sensor nor the reason. The entity is ours to name, so the run stops
        here instead. The plan in hand is kept either way -- the difference is
        that this way the repair says which sensor to go and fix.

        Checked against the built payload rather than the configured profile
        so that what is verified is exactly what would have been sent.
        """
        if action != ACTION_MPC:
            return None
        if payload.get(EMHASS_CONF_LOAD_FORECAST_METHOD) == LOAD_FORECAST_METHOD_LIST:
            return None
        entity_id = payload.get(EMHASS_CONF_SENSOR_LOAD)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            return str(entity_id)
        return None

    def _grid_import_limit_w(self, config: EmhassConfig) -> float | None:
        """The live import limit: the phase guard's, a limit sensor's, or both.

        Both may be configured -- someone moving off a hand-written template
        may keep it for a while -- and then the lower one wins, since each is
        only ever allowed to make the plan more careful. None from both leaves
        the static limit in charge, as before.
        """
        candidates = [
            self._read_grid_limit(config.grid.import_limit_entity, "import"),
            self.phase_guard.import_limit_w if self.phase_guard is not None else None,
        ]
        readings = [value for value in candidates if value is not None]
        return min(readings) if readings else None

    def _read_grid_limit(self, entity_id: str | None, direction: str) -> float | None:
        """A live grid import/export limit, in watts, or None to use the static one.

        Read fresh rather than averaged like ``_read_pv_live``: the sensors
        this accepts are commonly templates over a house meter, and smoothing
        one that already smooths itself would only add lag to a limit whose
        whole point is to track the connection right now. Anyone feeding it a
        noisy raw reading is better served by a statistics helper on their
        side, where the window can match their own fuse's thermal behaviour.

        Every failure resolves to None, which ``payload.resolve_grid_limit``
        turns back into the configured static limit. A sensor that breaks must
        not be able to stop the plan.
        """
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            _LOGGER.warning(
                "Grid %s limit entity %s is unavailable; falling back to the "
                "configured static limit",
                direction,
                entity_id,
            )
            return None
        try:
            value = float(state.state)
        except ValueError:
            _LOGGER.warning(
                "Grid %s limit entity %s has a non-numeric state: %s",
                direction,
                entity_id,
                state.state,
            )
            return None
        if value < 0:
            # Both limits are magnitudes in EMHASS. A negative reading means
            # the sensor is signed the other way round, and passing it through
            # would clamp the limit to zero on every run.
            _LOGGER.warning(
                "Grid %s limit entity %s reads a negative power (%s W); it "
                "should report the limit as a positive number of watts",
                direction,
                entity_id,
                value,
            )
            return None
        return value

    def _read_pv_live(self) -> float | None:
        """PV power for blending into the MPC forecast, in watts.

        Averaged over the trailing ``time_step_minutes`` (see
        ``async_start_pv_live_tracking``) rather than read fresh here: a
        single sample taken at MPC-run time can catch the entity mid-swing
        (a cloud edge, a noisy inverter reading), which blend_at would then
        treat as the current state of the world for the whole first forecast
        step.
        """
        if not self.config.pv_live_entity:
            return None
        average = self._pv_live_average.average(
            dt_util.utcnow(), timedelta(minutes=self.config.time_step_minutes)
        )
        if average is None:
            _LOGGER.warning(
                "Live PV power entity %s is unavailable; the MPC forecast will "
                "not be blended with a live value this run",
                self.config.pv_live_entity,
            )
        return average

    def _read_load_live(self) -> float | None:
        """Current house load power, in watts, for blending into the MPC forecast.

        Only available through the "House load sensor" load profile
        (``load/sensor``) -- that is the one profile that already asks for a
        live load-power sensor (to build EMHASS's own history-based forecast
        from), so this reads the same entity rather than asking the user to
        pick it a second time. Any other load profile has no live sensor to
        read.
        """
        if self.config.load.key != PROFILE_KEY_LOAD_SENSOR:
            return None
        entity_id = self.config.load.options.get("entity")
        if not entity_id:
            return None
        return self._read_live_power(entity_id, "Live load power")

    def _read_live_power(self, entity_id: str, label: str) -> float | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            _LOGGER.warning(
                "%s entity %s is unavailable; the MPC forecast will not be "
                "blended with a live value this run",
                label,
                entity_id,
            )
            return None
        return self._parse_live_power(state, entity_id, label)

    def _parse_live_power(self, state: State, entity_id: str, label: str) -> float | None:
        try:
            return float(state.state)
        except ValueError:
            _LOGGER.warning(
                "%s entity %s has a non-numeric state: %s",
                label,
                entity_id,
                state.state,
            )
            return None

    # -- convenience ----------------------------------------------------------

    async def async_run_dayahead(self) -> None:
        await self.async_run(ACTION_DAYAHEAD)

    async def async_run_mpc(self) -> None:
        await self.async_run(ACTION_MPC)

    async def async_run_forecast_fit(self) -> None:
        """Train EMHASS's mlforecaster model on the configured load sensor's history.

        Deliberately bypasses :meth:`async_run`: a fit produces no plan and no
        ``last-run`` outcome worth storing in ``self.data``, it just trains and
        saves a model file. Fit and implicit prediction use the shared resolver,
        independently of EMHASS's saved configuration.
        """
        async with self._ml_fit_lock:
            try:
                await self._async_fit_forecast(self._forecast_profile_settings())
            except ProfileError as err:
                raise HomeAssistantError(f"Forecast model was not trained: {err}") from err

    async def _async_fit_forecast(self, settings: dict[str, Any]) -> None:
        runtime_params = self._effective_ml_settings(
            settings | {EMHASS_CONF_LOAD_FORECAST_METHOD: LOAD_FORECAST_METHOD_MLFORECASTER}
        )
        if not runtime_params.get(EMHASS_CONF_SENSOR_LOAD) or not runtime_params.get(
            EMHASS_CONF_VAR_MODEL
        ):
            raise EmhassError("Select a load sensor before training the load forecaster")
        self._warn_history_beyond_recorder(runtime_params.get("historic_days_to_retrieve"))
        self._ml_trained_settings = None
        self._ml_trained_at = None
        await self._async_save_ml_state()
        await self.client.async_run_action(ACTION_FORECAST_FIT, runtime_params)
        self._ml_trained_settings = runtime_params
        self._ml_trained_at = dt_util.utcnow()
        await self._async_save_ml_state()
        self._track_ml_not_ready_issue(False)

    def _warn_history_beyond_recorder(self, days: Any) -> None:
        """Log when the ML training window reaches past the recorder's purge.

        Not an error: EMHASS trains on whatever history exists, so the extra
        days only add nothing (and EMHASS may read from InfluxDB instead).
        """
        keep_days = recorder_keep_days(self.hass)
        if isinstance(days, int) and keep_days is not None and days > keep_days:
            _LOGGER.warning(
                "Load forecaster training asks for %d days of history, but the recorder "
                "keeps %d (purge_keep_days); the fit uses at most %d days unless EMHASS "
                "reads history from another source",
                days,
                keep_days,
                keep_days,
            )

    async def _has_history_since(self, entity_id: str, lookback: timedelta) -> bool:
        """Whether ``entity_id``'s recorder history reaches back ``lookback``.

        Mirrors exactly what EMHASS's own forecast-model-fit (for
        :data:`ML_MIN_HISTORY_DAYS`) would see when it pulls the same sensor's
        history through this same Home Assistant's history API -- so this
        never judges "ready" when the fit would not be, or vice versa (a purge
        policy shorter than the lookback would make them fail the same way
        regardless of what this reports).
        """
        try:
            instance = get_instance(self.hass)
        except (KeyError, RuntimeError):
            return False
        cutoff = dt_util.utcnow() - lookback
        try:
            states = await instance.async_add_executor_job(
                history.state_changes_during_period,
                self.hass,
                cutoff,
                cutoff + timedelta(minutes=1),
                entity_id,
                True,  # no_attributes
                False,  # descending
                1,  # limit
                True,  # include_start_time_state
            )
        except Exception:  # a history probe must never break a run
            _LOGGER.debug("Could not check recorder history for %s", entity_id, exc_info=True)
            return False
        return bool(states.get(entity_id))

    async def _has_enough_history(self, entity_id: str) -> bool:
        """Whether ``entity_id`` has :data:`ML_MIN_HISTORY_DAYS` of recorder history."""
        return await self._has_history_since(entity_id, timedelta(days=ML_MIN_HISTORY_DAYS))

    async def _recent_load_series(self, entity_id: str, now: datetime) -> Series:
        """``entity_id``'s own recorded power over the last :data:`LOAD_BOOTSTRAP_LOOKBACK`.

        Real measured watts, however little of it exists -- the raw material
        :meth:`_load_forecast_fallback` repeats forward to bootstrap a load
        forecast until a trained mlforecaster takes over.

        Averaged onto the optimisation timestep before it is returned, so the
        series is sized by the horizon rather than by how chattily the sensor
        reports (see :meth:`Series.resampled`).
        """
        try:
            instance = get_instance(self.hass)
        except (KeyError, RuntimeError):
            return Series.empty()
        cutoff = now - LOAD_BOOTSTRAP_LOOKBACK
        step = timedelta(minutes=self.config.time_step_minutes)

        def read() -> Series:
            """Fetch and reduce within the one executor job.

            The reduction belongs on this side of the thread boundary every
            bit as much as the fetch does. Two days of a house power sensor
            reporting every few seconds is tens of thousands of points, and
            building a Series from them -- let alone walking one forward a
            timestep at a time in extended_with_previous_day -- is long
            enough on a small host to cost Home Assistant its responsiveness
            on every single optimisation cycle.
            """
            states = history.state_changes_during_period(
                self.hass,
                cutoff,
                now,
                entity_id,
                False,  # no_attributes -- state_to_watts needs the unit
                False,  # descending
                None,  # limit
                True,  # include_start_time_state
            )
            points = [
                Point(state.last_changed, watts)
                for state in states.get(entity_id, [])
                if (watts := state_to_watts(state)) is not None
            ]
            return Series(points).resampled(step)

        try:
            return await instance.async_add_executor_job(read)
        except Exception:  # a history probe must never break a run
            _LOGGER.debug("Could not fetch recorder history for %s", entity_id, exc_info=True)
            return Series.empty()

    async def _load_forecast_fallback(
        self, sensor: str | None, now: datetime, horizon_end: datetime
    ) -> tuple[str, Series | None]:
        """What to actually send instead of "mlforecaster" for this run.

        Always a series this integration builds itself: whatever real readings
        the sensor already has, repeated a day at a time (:meth:`Series.
        extended_with_previous_day`) to cover the horizon, or -- for a sensor
        with no history at all yet -- its single current live reading held
        flat across it. Supplying a load series at all makes EMHASS use it
        verbatim regardless of the method named here (see
        payload.build_payload), so the method returned alongside it is
        informational only.

        Deliberately *not* EMHASS's own "naive" method, at any amount of
        history. Naive means sending no series at all, and a request carrying
        no ``load_power_forecast`` is precisely the one shape that makes
        ``naive-mpc-optim`` fetch a day of history from Home Assistant itself
        (EMHASS skips that fetch only when the load forecast is a list --
        ``_get_naive_mpc_history`` in its command_line.py). What that fetch
        asks for, and how it copes when the answer is thin, is decided by
        EMHASS's own persisted configuration, which this integration neither
        controls nor can inspect -- and a sensor young enough to still be on
        this fallback is exactly the one likeliest to come back too sparse to
        resample onto a full horizon.

        So the rung buys nothing and risks the run: "naive" is EMHASS
        repeating the last recorded day of the same sensor, out of the same
        recorder :meth:`_recent_load_series` reads, which is what is computed
        here anyway. Doing it in-house keeps the request self-contained all
        the way up to a trained mlforecaster -- and a fallback that needs the
        rest of the system to be healthy is not a fallback.

        Falls all the way back to EMHASS's own "typical" only when there is
        no sensor configured, or the sensor has never reported a usable
        reading at all -- there is nothing left to build a series from.
        """
        if not sensor:
            return LOAD_FORECAST_METHOD_TYPICAL, None

        step = timedelta(minutes=self.config.time_step_minutes)
        recent = await self._recent_load_series(sensor, now)
        if not recent:
            state = self.hass.states.get(sensor)
            live = state_to_watts(state) if state else None
            if live is None:
                return LOAD_FORECAST_METHOD_TYPICAL, None
            # Onto the same grid as the recorder path, so that a sensor with
            # no history yet does not start the horizon at an arbitrary
            # fraction of a second past the timestep boundary.
            recent = Series([Point(now, live)]).resampled(step)
        return LOAD_FORECAST_METHOD_LIST, recent.extended_with_previous_day(
            ceil_to_step(horizon_end, step), step
        )

    async def _resolve_load_forecast_method(
        self, settings: dict[str, Any], now: datetime, horizon_end: datetime
    ) -> tuple[str, Series | None]:
        """The load forecast method (and optional bootstrap series) to send this run.

        Passes ``settings[EMHASS_CONF_LOAD_FORECAST_METHOD]`` through unchanged
        (with no bootstrap series) unless it asks for mlforecaster and that has
        not been confirmed trained with the current effective settings.
        Sensor, timestep, lag, model and preprocessing changes require a new
        fit: runtime overrides cannot change an already trained model file.

        Falls back to :meth:`_load_forecast_fallback` until a fit against the
        current sensor actually succeeds, auto-triggering that fit itself the
        first time enough recorder history exists rather than waiting on the
        "Train load forecaster" action to be called by hand. A sensor with
        less than :data:`ML_MIN_HISTORY_DAYS` of history (most commonly a
        sensor "Create a house load sensor" only just built) is left alone
        until it has enough -- there is nothing to train on yet.

        A trained model is refitted every :data:`_ML_REFIT_INTERVAL`, because a
        fitted model never learns from the data it later predicts on. A failed
        refit does not keep the old model: it falls back and retries as for a
        first fit.

        Also falls back, whatever the configured method, for
        :data:`_NO_LIST_RETRY_COOLDOWN` after a run that left the forecast to
        EMHASS failed -- see :meth:`_note_failed_run`. That check comes first
        because it is not about mlforecaster in particular: "typical" and
        "naive" send no series either, and fail the same way for the same
        reason.
        """
        if settings.get(EMHASS_CONF_LOAD_FORECAST_METHOD) != LOAD_FORECAST_METHOD_MLFORECASTER:
            self._track_ml_history_gap_issue(None)
        if (
            self._no_list_run_failed_at is not None
            and now - self._no_list_run_failed_at < _NO_LIST_RETRY_COOLDOWN
        ):
            return await self._load_forecast_fallback(
                settings.get(EMHASS_CONF_SENSOR_LOAD), now, horizon_end
            )

        method = settings.get(EMHASS_CONF_LOAD_FORECAST_METHOD)
        if method != LOAD_FORECAST_METHOD_MLFORECASTER:
            return method, None

        effective = self._effective_ml_settings(settings)
        sensor = effective.get(EMHASS_CONF_SENSOR_LOAD)
        if sensor and self._ml_model_matches(effective):
            if (
                await self._ml_refit_due()
                and not self._ml_fit_lock.locked()
                and not self._ml_attempt_cooling_down(now)
            ):
                async with self._ml_fit_lock:
                    if await self._has_enough_history(effective[EMHASS_CONF_VAR_MODEL]):
                        if not await self._async_auto_fit(settings, sensor, now):
                            return await self._load_forecast_fallback(sensor, now, horizon_end)
                    else:
                        # A fit would fail, and clearing the working model first
                        # would then leave nothing -- e.g. after recorder
                        # retention was cut. Keep the old one, look again later.
                        self._ml_last_attempt = now
                if not self._ml_model_matches(effective):
                    return await self._load_forecast_fallback(sensor, now, horizon_end)
            self._track_ml_not_ready_issue(False)
            return method, None
        if not sensor:
            return await self._load_forecast_fallback(sensor, now, horizon_end)

        self._track_ml_not_ready_issue(True)
        if self._ml_fit_lock.locked() or self._ml_attempt_cooling_down(now):
            return await self._load_forecast_fallback(sensor, now, horizon_end)

        async with self._ml_fit_lock:
            if not await self._has_enough_history(effective[EMHASS_CONF_VAR_MODEL]):
                self._track_ml_not_ready_issue(True)
                return await self._load_forecast_fallback(sensor, now, horizon_end)

            if not await self._async_auto_fit(settings, sensor, now):
                return await self._load_forecast_fallback(sensor, now, horizon_end)

        if not self._ml_model_matches(effective):
            return await self._load_forecast_fallback(sensor, now, horizon_end)
        return method, None

    async def _ensure_history_fetchable(
        self,
        settings: dict[str, Any],
        now: datetime,
        horizon_end: datetime,
        has_load_series: bool = False,
        *,
        pv_sent: bool = True,
    ) -> Series | None:
        """Make the history fetch of a series-less MPC run succeed, or avoid it.

        With no load series in the request, ``naive-mpc-optim`` fetches recent
        history for the load sensor *and*, when PV is used, for
        ``sensor_power_photovoltaics`` -- and skips every day on which either
        has none. That setting otherwise comes from EMHASS's saved
        configuration, where it is the stock ``sensor.power_photovoltaics``
        unless someone renamed it, so the run died with "No data was retrieved
        for any day". It surfaced when the load forecaster finished training,
        the first time a request carried no series. The PV sensor is named
        here: the profile's own, else the live PV entity. With neither, nothing
        can satisfy the fetch, so when a PV series is sent the in-house load
        series is returned to send instead (which lets EMHASS skip history
        retrieval). With native PV forecasting (``pv_sent=False``), EMHASS
        fetches history regardless of whether a load series is sent, so falling
        back would only downgrade the load forecast without avoiding the fetch;
        in that case the configured load forecast is kept and EMHASS uses its
        own saved ``sensor_power_photovoltaics``.
        """
        if settings.get(EMHASS_CONF_SENSOR_PV):
            return None
        if self.config.pv_live_entity:
            settings[EMHASS_CONF_SENSOR_PV] = self.config.pv_live_entity
            return None
        sensor = settings.get(EMHASS_CONF_SENSOR_LOAD)
        if not sensor or has_load_series or not pv_sent:
            return None
        _LOGGER.warning(
            "No live PV sensor is configured (Configure -> Solar), so EMHASS cannot "
            "fetch the history it needs without a load series; sending the "
            "integration's own load series"
        )
        method, series = await self._load_forecast_fallback(sensor, now, horizon_end)
        _set_load_forecast_method(settings, method)
        return series

    def _ml_attempt_cooling_down(self, now: datetime) -> bool:
        return (
            self._ml_last_attempt is not None
            and now - self._ml_last_attempt < _ML_FIT_RETRY_COOLDOWN
        )

    async def _async_auto_fit(self, settings: dict[str, Any], sensor: str, now: datetime) -> bool:
        """Fit on the caller's behalf; the caller holds ``_ml_fit_lock``.

        Returns whether it succeeded. A failure is logged, not raised, so the
        run carries on with the in-house fallback forecast.
        """
        self._ml_last_attempt = now
        try:
            await self._async_fit_forecast(settings)
        except EmhassAuthError:
            raise
        except EmhassError as err:
            _LOGGER.warning(
                "Auto-training the load forecaster for %s failed (%s); "
                "falling back for this run instead",
                sensor,
                err,
            )
            return False
        return True

    def _track_ml_history_gap_issue(self, gap: MlHistoryGap | None) -> None:
        """Raise or clear the "ML load forecast paused by a sensor gap" repair.

        A warning, not an error: runs keep succeeding on the integration's own
        load series. EMHASS reads ``samples`` timesteps back, so the gap has
        aged out -- and the repair clears on the next run EMHASS forecasts by
        itself -- within that span of the sensor reporting steadily again.
        """
        if gap is None:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ML_HISTORY_GAP)
            return
        # EMHASS names the sensor and the window in every refusal so far; the
        # defaults only cover a reworded message (a setting name is
        # language-neutral, and two days is the longest window it reads).
        hours = gap.samples * self.config.time_step_minutes / 60 if gap.samples else 48
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_ML_HISTORY_GAP,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_ML_HISTORY_GAP,
            translation_placeholders={
                "sensor": gap.sensor or "sensor_power_load",
                "hours": f"{hours:g}",
            },
        )

    def _track_ml_not_ready_issue(self, not_ready: bool) -> None:
        """Raise or clear the "mlforecaster not trained yet" repair.

        Informational, not an error: runs keep succeeding on the "naive"/
        bootstrap fallback in the meantime (see _load_forecast_fallback), and
        this clears itself the moment a fit (auto- or button-triggered)
        against the current sensor succeeds.
        """
        if not not_ready:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ML_FORECASTER_NOT_READY)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_ML_FORECASTER_NOT_READY,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_ML_FORECASTER_NOT_READY,
            translation_placeholders={"days": str(ML_MIN_HISTORY_DAYS)},
        )

    @property
    def plan_is_stale(self) -> bool:
        if not self.data or self.data.last_success is None:
            return True
        if not self._plan_matches_topology():
            return True
        return dt_util.utcnow() - self.data.last_success >= self.config.stale_after

    def fleet_plan(self) -> Plan | None:
        """The retained multi-inverter plan, only while it still matches the installed topology."""
        plan = self.data.plan if self.data else None
        if plan is None or plan.snapshot is None or not self._plan_matches_topology():
            return None
        return plan

    def _plan_matches_topology(self) -> bool:
        """Whether the retained plan was solved for the topology as it stands now.

        A multi-inverter plan is numbered by the maps its request carried, so
        once a battery, inverter or PV array is added, removed or replaced it
        describes batteries that are no longer the ones installed -- even when
        the counts are unchanged. Such a plan counts as stale, which the
        executor already refuses to act on.
        """
        plan = self.data.plan if self.data else None
        if plan is None:
            return True
        try:
            current = request_snapshot(build_topology_from_entry(self.config_entry))
        except TopologyError:
            return False
        return plan.snapshot == current

    @property
    def plan_is_degraded(self) -> bool:
        """Whether the plan on hand is a fallback solve the executor must not act on."""
        plan = self.data.plan if self.data else None
        return plan is not None and plan.optim_status in DEGRADED_OPTIM_STATUSES
