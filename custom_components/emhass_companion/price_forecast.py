"""Spot-price forecast used to fill the hours the real price source lacks.

A day-ahead source (Nord Pool and friends) stops at the end of the day it has
published, so for part of every day the horizon reaches past it. The payload
builder's last resort is to repeat yesterday; this module offers a better one
when the user has an eupowerprices.com key: a two-week hourly forecast for the
bidding zone.

Sources are providers in :data:`PROVIDERS`; adding one (outside the EU, say)
means a URL, an auth header and a parser that returns a Series. The fitting
below does not care what unit or currency a provider quotes.

The eupowerprices forecast is quoted in EUR/MWh, the user's price entity in whatever
currency and unit it likes, often with taxes folded in. Rather than configure
a conversion, the forecast is calibrated against the real prices themselves.
:class:`CalibrationHistory` keeps up to a week of hourly (real, forecast) pairs,
and their ratio of sums is the conversion: one factor that absorbs currency,
units and VAT, and is far steadier than any fit on a single day, whose price
level says little about tomorrow's. Until a couple of days have been
collected, the forecast is instead matched to the mean and spread of the
overlap with today's real prices.

Missing prices then use the converted forecast at a fixed
:data:`FORECAST_WEIGHT`; any remainder is blended with the previous-day repeat.
Replays against collected forecasts showed that today's overlap correlation
does not predict tomorrow's forecast skill, and that a low forecast weight
scrambles which hours look cheapest.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import itertools
import logging
import math
from statistics import mean
from typing import Any, Final

from aiohttp import ClientError, ClientSession, ClientTimeout

from .models import Point, Series, SeriesError, parse_utc

_LOGGER = logging.getLogger(__name__)

API_BASE: Final = "https://api.eupowerprices.com"
REQUEST_TIMEOUT: Final = ClientTimeout(total=30)

# The published forecast changes a few times a day at most; asking every few
# minutes would only spend the user's quota.
CACHE_TTL: Final = timedelta(hours=3)
# After a failed call, wait before trying again -- a run happens every few
# minutes and each would otherwise wait out the timeout.
RETRY_AFTER_FAILURE: Final = timedelta(minutes=15)
# How old a cached forecast may be and still be better than repeating
# yesterday, when the API cannot be reached.
STALE_LIMIT: Final = timedelta(hours=36)

MIN_OVERLAP_POINTS: Final = 12

# Share of the converted forecast in a blended price; the rest is the
# previous-day repeat. Replayed over collected forecasts, 0.85-1.0 gave the
# lowest error and best hour ordering for the day ahead; lower weights let
# yesterday's shape scramble which hours look cheapest. 1.0 keeps the provider's
# shape untouched and was within 1% of 0.85 on error.
FORECAST_WEIGHT: Final = 1.0
# How far back calibration pairs are kept, and how many distinct hours are
# needed before their ratio replaces the single-day fit.
CALIBRATION_WINDOW: Final = timedelta(days=7)
MIN_CALIBRATION_HOURS: Final = 48
# A history factor this many times away from today's own price/forecast ratio
# means the units changed under it (a price entity switched from SEK to öre,
# say), so it is ignored until the stale pairs age out.
MAX_FACTOR_DRIFT: Final = 5.0

CALIBRATION_HISTORY: Final = "history"
CALIBRATION_TODAY: Final = "today"


class PriceForecastError(Exception):
    """The forecast could not be fetched, read or fitted. Never fatal to a run."""


def parse_eupowerprices(data: Any) -> Series:
    """Read the ``/v1/forecasts/<AREA>/latest`` body into a EUR/MWh Series."""
    if not isinstance(data, dict):
        raise PriceForecastError("unexpected response shape")
    unit = data.get("unit")
    if unit != "EUR/MWh":
        # Guard rather than convert: the scale fit would hide a unit change,
        # and a silent factor-1000 change is the kind that is not noticed.
        raise PriceForecastError(f"unexpected price unit {unit!r}")
    rows = data.get("series")
    if not isinstance(rows, list):
        raise PriceForecastError("response has no series")
    points: list[Point] = []
    for row in rows:
        try:
            when = datetime.fromisoformat(str(row["ts_utc"]).replace("Z", "+00:00"))
            value = row["price_eur_mwh"]
            if value is None:
                continue
            price = float(value)
            if not math.isfinite(price):
                raise ValueError(f"non-finite price {value!r}")
            points.append(Point(when.astimezone(UTC), price))
        except (KeyError, TypeError, ValueError) as err:
            raise PriceForecastError(f"unreadable forecast row: {err}") from err
    if not points:
        raise PriceForecastError("forecast is empty")
    return Series(points)


parse_forecast = parse_eupowerprices


@dataclass(frozen=True, slots=True)
class ForecastProvider:
    """One forecast service: where to ask, how to authenticate, how to read."""

    key: str
    name: str
    url: Callable[[str], str]
    """The request URL for an area code."""
    headers: Callable[[str], dict[str, str]]
    """The request headers for an API key."""
    parse: Callable[[Any], Series]


PROVIDER_EUPOWERPRICES: Final = "eupowerprices"
PROVIDER_ENERGYPRICEFORECAST: Final = "energypriceforecast"
PROVIDER_NONE: Final = "none"

PROVIDERS: Final[dict[str, ForecastProvider]] = {
    PROVIDER_EUPOWERPRICES: ForecastProvider(
        key=PROVIDER_EUPOWERPRICES,
        name="eupowerprices.com",
        url=lambda area: f"{API_BASE}/v1/forecasts/{area}/latest",
        headers=lambda api_key: {"X-API-Key": api_key},
        parse=parse_eupowerprices,
    ),
}

ALL_PROVIDERS: Final[tuple[str, ...]] = (*PROVIDERS, PROVIDER_ENERGYPRICEFORECAST)


def parse_energypriceforecast(state: Any, now: datetime) -> Series:
    """Read an Energy Price Forecast EU sensor state into a Series.

    Combines ``raw_forecast`` with ``raw_today`` and ``raw_tomorrow`` (real
    prices win on any timestamp overlap) so calibration has full overlap with
    the user's primary price source.
    """
    if state is None or getattr(state, "state", None) in ("unavailable", "unknown"):
        raise PriceForecastError("price forecast sensor is unavailable")
    attributes = getattr(state, "attributes", None) or {}
    raw_updated = attributes.get("data_updated")
    if raw_updated:
        try:
            updated = parse_utc(raw_updated)
        except (SeriesError, ValueError, TypeError) as err:
            raise PriceForecastError(f"unreadable data_updated timestamp: {err}") from err
        if now.astimezone(UTC) - updated > STALE_LIMIT:
            raise PriceForecastError("price forecast sensor data is stale")
    elif attributes.get("data_status") == "stale":
        raise PriceForecastError("price forecast sensor data is stale")

    points: list[Point] = []
    # Forecast first, then published today/tomorrow so real prices win on overlap.
    for attr in ("raw_forecast", "raw_today", "raw_tomorrow"):
        rows = attributes.get(attr)
        if rows is None:
            continue
        if not isinstance(rows, list):
            raise PriceForecastError(f"attribute '{attr}' is not a list")
        for row in rows:
            if not isinstance(row, dict):
                raise PriceForecastError(f"unreadable forecast row in '{attr}'")
            try:
                raw_value = row.get("value")
                if raw_value is None:
                    continue
                when = parse_utc(row["start"])
                price = float(raw_value)
                if not math.isfinite(price):
                    raise ValueError(f"non-finite price {raw_value!r}")
                points.append(Point(when, price))
            except (KeyError, TypeError, ValueError, SeriesError) as err:
                raise PriceForecastError(f"unreadable forecast row: {err}") from err

    if not points:
        raise PriceForecastError("forecast is empty")
    return Series(points)


@dataclass(frozen=True, slots=True)
class ForecastFill:
    """A spot series extended with forecast points, and how it was fitted."""

    series: Series
    scale: float
    offset: float
    correlation: float
    forecast_weight: float
    overlap: int
    forecast_from: datetime
    calibration: str = CALIBRATION_TODAY
    """:data:`CALIBRATION_HISTORY` or :data:`CALIBRATION_TODAY`."""


def fill_with_forecast(
    spot: Series, forecast: Series, until: datetime, history_factor: float | None = None
) -> ForecastFill:
    """Extend ``spot`` with the converted forecast blended with the previous day.

    ``history_factor`` is :meth:`CalibrationHistory.factor`; when it is given
    and plausible it is the conversion (no offset). Otherwise the overlap's
    standard deviations and means are matched: unlike a regression slope,
    that scale does not also shrink with correlation. The forecast gets
    :data:`FORECAST_WEIGHT`, or all of it where there is no previous day to
    repeat; a flat overlap with no history leaves only the previous day.
    Raises :class:`PriceForecastError` for insufficient or invalid data.
    """
    if not spot:
        raise PriceForecastError("no real prices to fit the forecast against")
    if not forecast:
        raise PriceForecastError("forecast is empty")
    if any(not math.isfinite(point.value) for point in itertools.chain(spot, forecast)):
        raise PriceForecastError("prices contain non-finite values")
    pairs: list[tuple[float, float]] = []
    overlap_times: set[datetime] = set()
    for point in spot:
        if not forecast.start <= point.time <= forecast.end:
            continue
        forecast_value = forecast.value_at(point.time)
        if forecast_value is not None:
            pairs.append((point.value, forecast_value))
            overlap_times.add(point.time)
    # Counted in distinct forecast hours: a quarter-hourly spot series holds the
    # same hourly forecast value across four points, which is one observation.
    overlap_hours = len(
        {int(point.time.timestamp() // 3600) for point in spot if point.time in overlap_times}
    )
    if overlap_hours < MIN_OVERLAP_POINTS:
        raise PriceForecastError(
            f"only {overlap_hours} hours overlap the real prices (need {MIN_OVERLAP_POINTS})"
        )
    mean_real = mean(real for real, _ in pairs)
    mean_fore = mean(fore for _, fore in pairs)
    var_real = sum((real - mean_real) ** 2 for real, _ in pairs)
    var_fore = sum((fore - mean_fore) ** 2 for _, fore in pairs)
    scale = math.sqrt(var_real) / math.sqrt(var_fore) if var_fore > 0 else 0.0
    offset = mean_real - scale * mean_fore
    correlation = _correlation(pairs)
    if not (math.isfinite(scale) and math.isfinite(offset) and math.isfinite(correlation)):
        raise PriceForecastError("forecast could not be fitted")
    calibration = CALIBRATION_TODAY
    if _plausible_factor(history_factor, mean_real, mean_fore):
        assert history_factor is not None
        scale, offset, calibration = history_factor, 0.0, CALIBRATION_HISTORY
    # With no history, a flat overlap yields scale 0: the "forecast" would be a
    # flat line at today's mean, which is no forecast at all.
    forecast_weight = FORECAST_WEIGHT if scale > 0 else 0.0

    until = until.astimezone(UTC)
    spot_step = spot.step()
    real_end = spot.end + spot_step if spot_step is not None else None
    extra: list[Point] = []
    for point in forecast:
        if real_end is not None:
            if point.time < real_end:
                continue
        elif point.time <= spot.end:
            continue
        extra.append(Point(point.time, point.value * scale + offset))
        if point.time >= until:
            break
    if not extra:
        raise PriceForecastError("forecast does not reach past the real prices")
    # A null price is dropped when parsing; left in the gap, the series would
    # hold the previous price across it and still look like it covers the
    # horizon, which switches off the previous-day fallback.
    step = forecast.step() or timedelta(hours=1)
    # The hand-over gap is judged by the real source's own cadence: a missing
    # first forecast hour after quarter-hour prices is only 75 minutes.
    join_limit = (spot.step() or step) * 2
    if extra[0].time - spot.end > join_limit or _forecast_has_gaps(
        forecast, spot.start, extra[-1].time, step
    ):
        raise PriceForecastError("forecast has missing hours before the horizon")
    adjusted = Series(extra)
    repeated = spot.extended_with_previous_day(extra[-1].time, spot.step() or step)
    times = sorted(
        {point.time for point in extra}
        | {point.time for point in repeated if point.time >= extra[0].time}
    )
    # Where no real price exists a day earlier, the repeat is only a hold of the
    # final price (more than a day past the real prices, or before they began);
    # the forecast then stands alone.
    day = timedelta(days=1)
    blended: list[Point] = []
    for when in times:
        forecast_value = adjusted.value_at(when)
        previous_value = repeated.value_at(when)
        assert forecast_value is not None and previous_value is not None
        has_previous = spot.start <= when - day <= spot.end
        weight = forecast_weight if forecast_weight == 0 or has_previous else 1.0
        value = weight * forecast_value + (1 - weight) * previous_value
        if not math.isfinite(value):
            raise PriceForecastError("adjusted forecast contains non-finite prices")
        blended.append(Point(when, value))
    return ForecastFill(
        series=Series([*spot, *blended]),
        scale=scale,
        offset=offset,
        correlation=correlation,
        forecast_weight=forecast_weight,
        overlap=len(pairs),
        forecast_from=extra[0].time,
        calibration=calibration,
    )


def _forecast_has_gaps(
    forecast: Series, window_start: datetime, window_end: datetime, step: timedelta
) -> bool:
    """Whether ``forecast`` has missing slots in ``(window_start, window_end]``.

    Allows a one-way transition from a sub-hourly cadence (e.g. 15-min day-ahead
    prices) to hourly forecast slots on hour boundaries, while still rejecting
    deleted sub-hourly slots that revert back to the sub-hourly cadence.
    """
    hour = timedelta(hours=1)
    switched_to_hourly = False
    for earlier, later in itertools.pairwise(forecast):
        if later.time <= window_start:
            continue
        if earlier.time >= window_end:
            # If we just transitioned to hourly on the final checked interval,
            # peek at the immediately following interval so a 3-slot hole right
            # at the horizon cannot disguise itself as a cadence switch.
            if switched_to_hourly and later.time - earlier.time != hour:
                return True
            break
        gap = later.time - earlier.time
        if switched_to_hourly:
            if gap != hour:
                return True
            continue
        if gap <= step * 1.5:
            continue
        if (
            step < hour
            and gap == hour
            and earlier.time.minute == 0
            and later.time.minute == 0
        ):
            switched_to_hourly = True
            continue
        return True
    return False


def _plausible_factor(factor: float | None, mean_real: float, mean_fore: float) -> bool:
    if factor is None or not math.isfinite(factor) or factor <= 0:
        return False
    if mean_real <= 0 or mean_fore <= 0:
        return True  # no level to compare against (negative-price days)
    today = mean_real / mean_fore
    return 1 / MAX_FACTOR_DRIFT <= factor / today <= MAX_FACTOR_DRIFT


class CalibrationHistory:
    """Hourly (real price, forecast) pairs over the last week, for the conversion.

    Each hour keeps the latest pair seen: the real price is the mean of the
    entity's points in that hour, the forecast the latest issue's value for
    it. The provider's series reaches a couple of days back and the entity's
    covers today (and tomorrow once published), so the pairs accumulate from
    ordinary runs; they are persisted to span restarts. Pairs are tied to one
    provider and area and dropped if either changes.
    """

    def __init__(self, source: str) -> None:
        self._source = source
        self._pairs: dict[int, tuple[float, float]] = {}

    def __len__(self) -> int:
        return len(self._pairs)

    def update(self, spot: Series, forecast: Series) -> None:
        """Record the hours where ``spot`` and ``forecast`` both have prices."""
        buckets: dict[int, list[float]] = {}
        for point in spot:
            if math.isfinite(point.value):
                buckets.setdefault(int(point.time.timestamp() // 3600), []).append(point.value)
        for hour, values in buckets.items():
            when = datetime.fromtimestamp(hour * 3600, UTC)
            if not forecast.start <= when <= forecast.end:
                continue
            fore = forecast.value_at(when)
            if fore is not None and math.isfinite(fore):
                self._pairs[hour] = (mean(values), fore)
        if self._pairs:
            oldest = max(self._pairs) - int(CALIBRATION_WINDOW.total_seconds() // 3600)
            self._pairs = {hour: pair for hour, pair in self._pairs.items() if hour > oldest}

    def factor(self) -> float | None:
        """Real price per forecast unit, or None until there is enough history."""
        if len(self._pairs) < MIN_CALIBRATION_HOURS:
            return None
        real = sum(r for r, _ in self._pairs.values())
        fore = sum(f for _, f in self._pairs.values())
        magnitude = sum(abs(f) for _, f in self._pairs.values())
        # Mostly-negative or near-zero forecast sums make the ratio meaningless.
        if real <= 0 or fore <= 0 or fore < 0.25 * magnitude:
            return None
        factor = real / fore
        return factor if math.isfinite(factor) else None

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self._source,
            "pairs": [[hour, real, fore] for hour, (real, fore) in sorted(self._pairs.items())],
        }

    @classmethod
    def from_json(cls, source: str, data: Any) -> CalibrationHistory:
        history = cls(source)
        if not isinstance(data, dict) or data.get("source") != source:
            return history
        rows = data.get("pairs")
        for row in rows if isinstance(rows, list) else []:
            try:
                hour, real, fore = int(row[0]), float(row[1]), float(row[2])
            except (TypeError, ValueError, IndexError, OverflowError):
                continue
            if math.isfinite(real) and math.isfinite(fore):
                history._pairs[hour] = (real, fore)
        return history


def _correlation(pairs: list[tuple[float, float]]) -> float:
    mean_x = mean(real for real, _ in pairs)
    mean_y = mean(fore for _, fore in pairs)
    cov = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    var_x = sum((x - mean_x) ** 2 for x, _ in pairs)
    var_y = sum((y - mean_y) ** 2 for _, y in pairs)
    if var_x <= 0 or var_y <= 0:
        return 0.0
    return cov / math.sqrt(var_x * var_y)


@dataclass(frozen=True, slots=True)
class PriceForecastConfig:
    """The chosen provider and its connection settings."""

    provider: str
    api_key: str = ""
    area: str = ""
    entity_id: str = ""

    @property
    def calibration_source(self) -> str:
        """Stable identifier for calibration history (drops history if changed)."""
        if self.provider == PROVIDER_ENERGYPRICEFORECAST:
            return f"{self.provider}:{self.entity_id}"
        return f"{self.provider}:{self.area}"

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> PriceForecastConfig | None:
        """None unless the chosen provider's required fields are set."""
        data = data or {}
        provider = str(data.get("provider") or PROVIDER_NONE)
        if provider == PROVIDER_ENERGYPRICEFORECAST:
            entity_id = str(data.get("entity_id") or "").strip()
            if not entity_id:
                return None
            return cls(provider=provider, entity_id=entity_id)
        api_key = str(data.get("api_key") or "").strip()
        area = str(data.get("area") or "").strip().upper()
        if provider not in PROVIDERS or not api_key or not area:
            return None
        return cls(provider=provider, api_key=api_key, area=area)


class EntityPriceForecastClient:
    """Reads a price forecast from a local Home Assistant sensor entity."""

    def __init__(self, hass: Any, config: PriceForecastConfig) -> None:
        self._hass = hass
        self._config = config

    @property
    def config(self) -> PriceForecastConfig:
        return self._config

    async def async_get(self, now: datetime) -> Series:
        """Read and parse the configured entity's price forecast attributes."""
        state = self._hass.states.get(self._config.entity_id)
        return parse_energypriceforecast(state, now)


class PriceForecastClient:
    """Fetches and caches the forecast for one configured area."""

    def __init__(self, session: ClientSession, config: PriceForecastConfig) -> None:
        self._session = session
        self._config = config
        self._provider = PROVIDERS[config.provider]
        self._series: Series | None = None
        self._fetched: datetime | None = None
        self._failed: datetime | None = None

    @property
    def config(self) -> PriceForecastConfig:
        return self._config

    async def async_get(self, now: datetime) -> Series:
        """The forecast, from cache while fresh. Raises PriceForecastError."""
        if self._series is not None and self._fetched and now - self._fetched < CACHE_TTL:
            return self._series
        if self._failed and now - self._failed < RETRY_AFTER_FAILURE:
            return self._stale_or_raise(now, "recent request failed")
        try:
            series = self._provider.parse(await self._fetch())
        except PriceForecastError as err:
            self._failed = now
            _LOGGER.warning("Price forecast unavailable: %s", err)
            return self._stale_or_raise(now, str(err))
        self._series, self._fetched, self._failed = series, now, None
        return series

    def _stale_or_raise(self, now: datetime, reason: str) -> Series:
        if self._series is not None and self._fetched and now - self._fetched < STALE_LIMIT:
            return self._series
        raise PriceForecastError(reason)

    async def _fetch(self) -> Any:
        try:
            async with self._session.get(
                self._provider.url(self._config.area),
                headers=self._provider.headers(self._config.api_key),
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status in (401, 403):
                    raise PriceForecastError("the API key was refused")
                if response.status == 404:
                    raise PriceForecastError(f"area {self._config.area} is not available")
                if response.status != 200:
                    raise PriceForecastError(f"HTTP {response.status}")
                data = await response.json(content_type=None)
                if isinstance(data, dict):
                    area = data.get("area")
                    if area is not None and str(area).strip().upper() != self._config.area:
                        raise PriceForecastError("forecast area does not match the configured area")
                return data
        except (ClientError, TimeoutError, ValueError) as err:
            raise PriceForecastError(f"request failed: {err}") from err
