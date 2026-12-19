"""Only estimated prices within the next 24 hours warrant a health warning."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import DOMAIN
from custom_components.emhass_companion.coordinator import EmhassCoordinator
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.models import Point, Series
from custom_components.emhass_companion.price_forecast import PriceForecastError, fill_with_forecast

NOW = datetime(2026, 11, 2, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _coordinator(hass: HomeAssistant) -> EmhassCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={"price_forecast": {"provider": "eupowerprices", "api_key": "test", "area": "SE2"}},
    )
    entry.add_to_hass(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    return EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)


@pytest.mark.parametrize("flat", [False, True])
async def test_forecast_blend_keeps_source_end_and_reports_short_warning(hass, monkeypatch, flat):
    coordinator = _coordinator(hass)
    forecast = Series(Point(NOW + hour * HOUR, 50 + hour % 24) for hour in range(72))
    spot = Series(
        Point(NOW + hour * HOUR, 0.7 if flat else 0.01 * (50 + hour % 24)) for hour in range(23)
    )
    until = NOW + 48 * HOUR
    expected = fill_with_forecast(spot, forecast, until)
    monkeypatch.setattr(coordinator.price_forecast, "async_get", AsyncMock(return_value=forecast))
    series, source_end, warning = await coordinator._fill_spot_from_forecast(spot, NOW, until)
    assert list(series) == list(expected.series)
    assert source_end == spot.end
    if flat:
        assert warning.endswith(": previous-day prices.")
    else:
        assert f"{expected.forecast_weight:.0%} forecast" in warning
        assert f"{1 - expected.forecast_weight:.0%} previous day" in warning
    assert "correlation" not in warning
    assert "scale" not in warning and "offset" not in warning
    boundary = dt_util.as_local(expected.forecast_from)
    assert warning.startswith(f"Estimated prices from {boundary:%d %b %H:%M %Z}: ")
    assert len(warning) < 100
    assert list(series)[: len(spot)] == list(spot)


async def test_no_warning_for_forecast_beyond_tomorrows_published_prices(hass, monkeypatch):
    coordinator = _coordinator(hass)
    now = datetime(2026, 11, 3, 14, tzinfo=UTC)
    forecast = Series(Point(now + hour * HOUR, 50 + hour % 24) for hour in range(96))
    spot = Series(Point(point.time, point.value * 0.01) for point in list(forecast)[:33])
    monkeypatch.setattr(coordinator.price_forecast, "async_get", AsyncMock(return_value=forecast))
    await hass.config.async_set_time_zone("Europe/Stockholm")

    series, source_end, warning = await coordinator._fill_spot_from_forecast(
        spot, now, now + 72 * HOUR
    )

    assert source_end == spot.end
    assert warning is None
    assert series.end > spot.end
    assert list(series)[: len(spot)] == list(spot)
    assert series.value_at(now + 24 * HOUR) == spot.value_at(now + 24 * HOUR)


async def test_warning_uses_actual_first_forecast_point(hass, monkeypatch):
    coordinator = _coordinator(hass)
    forecast = Series(Point(NOW + hour * HOUR, 50 + hour % 24) for hour in range(72))
    spot = Series(
        Point(NOW + quarter * HOUR / 4, forecast.value_at(NOW + quarter * HOUR / 4) * 0.01)
        for quarter in range(95)
    )
    monkeypatch.setattr(coordinator.price_forecast, "async_get", AsyncMock(return_value=forecast))

    _, _, warning = await coordinator._fill_spot_from_forecast(spot, NOW, NOW + 48 * HOUR)

    boundary = dt_util.as_local(NOW + 24 * HOUR)
    assert warning.startswith(f"Estimated prices from {boundary:%d %b %H:%M %Z}: ")


async def test_invalid_forecast_preserves_the_real_source_and_explains_fallback(hass, monkeypatch):
    coordinator = _coordinator(hass)
    spot = Series(Point(NOW + hour * HOUR, 0.5) for hour in range(23))
    monkeypatch.setattr(
        coordinator.price_forecast,
        "async_get",
        AsyncMock(
            side_effect=PriceForecastError("forecast area does not match the configured area")
        ),
    )
    series, source_end, warning = await coordinator._fill_spot_from_forecast(
        spot, NOW, NOW + 48 * HOUR
    )
    assert series is spot
    assert source_end is None
    assert (
        warning == "Price forecast unavailable: forecast area does not match the configured area."
    )


@pytest.mark.parametrize("step_minutes", [15, 60])
@pytest.mark.parametrize("missing_last_interval", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_warning_threshold_counts_final_published_interval(
    hass, monkeypatch, step_minutes, missing_last_interval, failed
):
    coordinator = _coordinator(hass)
    step = timedelta(minutes=step_minutes)
    count = 24 * 60 // step_minutes - int(missing_last_interval)
    spot = Series(Point(NOW + index * step, 0.5 + index % 4 * 0.01) for index in range(count))
    forecast = Series(Point(NOW + hour * HOUR, 50 + hour % 24) for hour in range(72))
    getter = AsyncMock(
        side_effect=PriceForecastError("request failed") if failed else None,
        return_value=forecast,
    )
    monkeypatch.setattr(coordinator.price_forecast, "async_get", getter)

    series, source_end, warning = await coordinator._fill_spot_from_forecast(
        spot, NOW, NOW + 48 * HOUR
    )

    assert (warning is not None) == missing_last_interval
    getter.assert_awaited_once_with(NOW)
    if failed:
        assert series is spot
        assert source_end is None
    else:
        assert source_end == spot.end
        assert series.end > spot.end
        assert list(series)[: len(spot)] == list(spot)


async def test_calibration_pairs_accumulate_persist_and_convert_the_forecast(
    hass, monkeypatch, hass_storage
):
    from custom_components.emhass_companion.price_forecast import CALIBRATION_HISTORY

    coordinator = _coordinator(hass)
    await coordinator.async_load_price_calibration()
    forecast = Series(Point(NOW - 48 * HOUR + hour * HOUR, 50 + hour % 24) for hour in range(120))
    spot = Series(
        Point(NOW - 48 * HOUR + hour * HOUR, 0.011 * (50 + hour % 24)) for hour in range(70)
    )
    monkeypatch.setattr(coordinator.price_forecast, "async_get", AsyncMock(return_value=forecast))
    series, _, _ = await coordinator._fill_spot_from_forecast(spot, NOW, NOW + 48 * HOUR)
    assert len(coordinator.price_calibration) == 70
    assert coordinator.price_calibration.factor() == pytest.approx(0.011)
    expected = fill_with_forecast(spot, forecast, NOW + 48 * HOUR, 0.011)
    assert expected.calibration == CALIBRATION_HISTORY
    assert [p.value for p in series] == pytest.approx([p.value for p in expected.series])

    await coordinator._price_calibration_store.async_save(coordinator.price_calibration.to_json())
    restored = _coordinator(hass)
    restored._price_calibration_store = coordinator._price_calibration_store
    await restored.async_load_price_calibration()
    assert len(restored.price_calibration) == 70


async def test_coordinator_fills_spot_from_energypriceforecast_entity(hass: HomeAssistant):
    entity_id = "sensor.house_energy_price_forecast_eu_se2_price_forecast_series"
    raw_forecast = [
        {
            "start": (NOW + hour * HOUR).isoformat(),
            "end": (NOW + (hour + 1) * HOUR).isoformat(),
            "value": 0.5 + 0.02 * (hour % 24),
        }
        for hour in range(72)
    ]
    hass.states.async_set(
        entity_id,
        "0.5",
        {
            "data_status": "fresh",
            "data_updated": NOW.isoformat(),
            "raw_today": [],
            "raw_tomorrow": [],
            "raw_forecast": raw_forecast,
        },
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            "price_forecast": {
                "provider": "energypriceforecast",
                "entity_id": entity_id,
            }
        },
    )
    entry.add_to_hass(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)

    spot = Series(Point(NOW + hour * HOUR, 0.5 + 0.02 * (hour % 24)) for hour in range(18))
    series, source_end, warning = await coordinator._fill_spot_from_forecast(
        spot, NOW, NOW + 48 * HOUR
    )
    assert source_end == spot.end
    assert series.end >= NOW + 48 * HOUR
    assert warning is not None and "Estimated prices from" in warning


async def test_energypriceforecast_primary_profile_resolves_real_end_and_forecast(
    hass: HomeAssistant,
):
    from custom_components.emhass_companion.profiles import (
        async_load_profiles,
        async_resolve_series_with_meta,
    )

    loaded = await async_load_profiles(hass)
    profile = loaded.profiles["price/energypriceforecast"]
    entity_id = "sensor.epf_se3_price_forecast_series"
    hass.states.async_set(
        entity_id,
        "0.8",
        {
            "data_status": "fresh",
            "data_updated": NOW.isoformat(),
            "raw_today": [
                {"start": (NOW + hour * HOUR).isoformat(), "value": 0.8 + 0.01 * hour}
                for hour in range(14)
            ],
            "raw_tomorrow": [],
            "raw_forecast": [
                # Overlapping hour should lose to raw_today.
                {"start": (NOW + 13 * HOUR).isoformat(), "value": 9.99},
                {"start": (NOW + 14 * HOUR).isoformat(), "value": 0.65},
                {"start": (NOW + 15 * HOUR).isoformat(), "value": 0.70},
            ],
        },
    )
    resolved = await async_resolve_series_with_meta(hass, profile, {"entity": entity_id})
    assert resolved.has_forecast is True
    assert resolved.real_end == NOW + 13 * HOUR
    assert resolved.series.end == NOW + 15 * HOUR
    assert resolved.series.value_at(NOW + 13 * HOUR) == pytest.approx(0.93)
    assert resolved.series.value_at(NOW + 14 * HOUR) == pytest.approx(0.65)
    assert resolved.data_status == "fresh"
    assert resolved.data_updated == NOW


def _quarter_hour_slots(start: datetime, count: int, value_fn) -> list[dict[str, object]]:
    return [
        {
            "start": (start + timedelta(minutes=15 * i)).isoformat(),
            "end": (start + timedelta(minutes=15 * (i + 1))).isoformat(),
            "value": value_fn(i),
        }
        for i in range(count)
    ]


async def test_primary_energypriceforecast_extends_independent_sell_source(
    hass: HomeAssistant,
):
    """Energy Price Forecast EU as import also fills an independent sell source (SFOE)."""
    from custom_components.emhass_companion.const import (
        ACTION_MPC,
        CONF_PRICE,
        CONF_PROFILE,
        CONF_PROFILE_OPTIONS,
        CONF_SELL_PRICE,
        CONF_TIME_STEP,
    )
    from custom_components.emhass_companion.profiles import async_load_profiles

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    today_start = now - timedelta(hours=6)

    # SFOE has 24 h of 15-min slots (18 h remaining from now -> < 24 h, so warning fires).
    sfoe_today = _quarter_hour_slots(today_start, 96, lambda i: 0.08 + 0.01 * ((i // 4) % 12))
    # Energy Price Forecast EU has 24 h published + 48 h forecast (hourly).
    epf_today = [
        {"start": (today_start + h * HOUR).isoformat(), "value": 0.16 + 0.02 * (h % 12)}
        for h in range(24)
    ]
    epf_forecast = [
        {"start": (today_start + (24 + h) * HOUR).isoformat(), "value": 0.20 + 0.02 * (h % 12)}
        for h in range(48)
    ]
    hass.states.async_set(
        "sensor.epf_ch_price_forecast_series",
        "0.20",
        {
            "data_status": "fresh",
            "data_updated": now.isoformat(),
            "raw_today": epf_today,
            "raw_tomorrow": [],
            "raw_forecast": epf_forecast,
        },
    )
    hass.states.async_set(
        "sensor.sfoe_feedin",
        "0.10",
        {"raw_today": sfoe_today, "raw_tomorrow": []},
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            CONF_TIME_STEP: 15,
            "horizon_hours": 24,
            "tariff": {
                "buy": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
                "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
            },
            CONF_PRICE: {
                CONF_PROFILE: "price/energypriceforecast",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.epf_ch_price_forecast_series"},
            },
            CONF_SELL_PRICE: {
                CONF_PROFILE: "price/sfoe",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.sfoe_feedin"},
            },
        },
    )
    entry.add_to_hass(hass)
    loaded = await async_load_profiles(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = loaded.profiles

    inputs, built = await coordinator._build(ACTION_MPC)

    real_sfoe_end = today_start + timedelta(minutes=15 * 95)
    assert inputs.sell_price is not None
    assert inputs.sell_price.end > real_sfoe_end
    assert inputs.sell_price_source_end == real_sfoe_end
    assert built.projected_periods.get("prod_price_forecast", 0) == 0
    assert len(coordinator.sell_price_calibration) == 24
    assert len(coordinator.price_calibration) == 0
    assert any("Estimated sell prices from" in warning for warning in built.warnings)


async def test_optional_forecast_extends_both_buy_and_independent_sell_with_separate_calibration(
    hass: HomeAssistant,
):
    """ElCom + SFOE + Energy Price Forecast EU calibrates buy and sell separately."""
    from custom_components.emhass_companion.const import (
        ACTION_MPC,
        CONF_PRICE,
        CONF_PROFILE,
        CONF_PROFILE_OPTIONS,
        CONF_SELL_PRICE,
        CONF_TIME_STEP,
    )
    from custom_components.emhass_companion.profiles import async_load_profiles

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    today_start = now - timedelta(hours=6)

    # ElCom (~0.30 CHF/kWh) and SFOE (~0.10 CHF/kWh) both stop after 24 h.
    elcom_today = _quarter_hour_slots(today_start, 96, lambda i: 0.24 + 0.015 * ((i // 4) % 12))
    sfoe_today = _quarter_hour_slots(today_start, 96, lambda i: 0.08 + 0.005 * ((i // 4) % 12))
    epf_forecast = [
        {"start": (today_start + h * HOUR).isoformat(), "value": 0.16 + 0.01 * (h % 12)}
        for h in range(72)
    ]
    hass.states.async_set(
        "sensor.elcom_vario", "0.30", {"raw_today": elcom_today, "raw_tomorrow": []}
    )
    hass.states.async_set(
        "sensor.sfoe_feedin", "0.10", {"raw_today": sfoe_today, "raw_tomorrow": []}
    )
    hass.states.async_set(
        "sensor.epf_ch_price_forecast_series",
        "0.20",
        {
            "data_status": "fresh",
            "data_updated": now.isoformat(),
            "raw_today": [],
            "raw_tomorrow": [],
            "raw_forecast": epf_forecast,
        },
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            CONF_TIME_STEP: 15,
            "horizon_hours": 24,
            "tariff": {
                "buy": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
                "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
            },
            CONF_PRICE: {
                CONF_PROFILE: "price/elcom",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.elcom_vario"},
            },
            CONF_SELL_PRICE: {
                CONF_PROFILE: "price/sfoe",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.sfoe_feedin"},
            },
            "price_forecast": {
                "provider": "energypriceforecast",
                "entity_id": "sensor.epf_ch_price_forecast_series",
            },
        },
    )
    entry.add_to_hass(hass)
    loaded = await async_load_profiles(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = loaded.profiles

    inputs, built = await coordinator._build(ACTION_MPC)

    real_end = today_start + timedelta(minutes=15 * 95)
    assert inputs.buy_price is not None and inputs.buy_price.end > real_end
    assert inputs.sell_price is not None and inputs.sell_price.end > real_end
    assert inputs.price_source_end == real_end
    assert inputs.sell_price_source_end == real_end
    # Separate calibration histories keep buy (~1.5x forecast) and sell (~0.5x forecast) distinct.
    assert len(coordinator.price_calibration) == 24
    assert len(coordinator.sell_price_calibration) == 24
    future_t = today_start + 30 * HOUR
    assert inputs.buy_price.value_at(future_t) == pytest.approx(
        3.0 * inputs.sell_price.value_at(future_t), rel=0.05
    )
    assert any("Estimated prices from" in w for w in built.warnings)
    assert any("Estimated sell prices from" in w for w in built.warnings)

    # Persisted sell calibration restores cleanly across reloads.
    await coordinator._sell_price_calibration_store.async_save(
        coordinator.sell_price_calibration.to_json()
    )
    restored = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    restored._sell_price_calibration_store = coordinator._sell_price_calibration_store
    await restored.async_load_price_calibration()
    assert len(restored.sell_price_calibration) == 24


async def test_stale_primary_forecast_does_not_extend_independent_sell_source(
    hass: HomeAssistant,
):
    """A stale forecast-bearing import source must not be used to fill sell_spot."""
    from custom_components.emhass_companion.const import (
        ACTION_MPC,
        CONF_PRICE,
        CONF_PROFILE,
        CONF_PROFILE_OPTIONS,
        CONF_SELL_PRICE,
        CONF_TIME_STEP,
    )
    from custom_components.emhass_companion.profiles import async_load_profiles

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    today_start = now - timedelta(hours=6)
    sfoe_today = _quarter_hour_slots(today_start, 96, lambda i: 0.10 + 0.005 * ((i // 4) % 12))
    epf_today = [
        {"start": (today_start + h * HOUR).isoformat(), "value": 0.20 + 0.01 * (h % 12)}
        for h in range(24)
    ]
    epf_forecast = [
        {"start": (today_start + (24 + h) * HOUR).isoformat(), "value": 0.22 + 0.01 * (h % 12)}
        for h in range(48)
    ]
    hass.states.async_set(
        "sensor.epf_ch_price_forecast_series",
        "0.20",
        {
            "data_status": "stale",
            "raw_today": epf_today,
            "raw_tomorrow": [],
            "raw_forecast": epf_forecast,
        },
    )
    hass.states.async_set(
        "sensor.sfoe_feedin",
        "0.10",
        {"raw_today": sfoe_today, "raw_tomorrow": []},
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            CONF_TIME_STEP: 15,
            "horizon_hours": 24,
            "tariff": {
                "buy": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
                "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
            },
            CONF_PRICE: {
                CONF_PROFILE: "price/energypriceforecast",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.epf_ch_price_forecast_series"},
            },
            CONF_SELL_PRICE: {
                CONF_PROFILE: "price/sfoe",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.sfoe_feedin"},
            },
        },
    )
    entry.add_to_hass(hass)
    loaded = await async_load_profiles(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = loaded.profiles

    inputs, built = await coordinator._build(ACTION_MPC)

    real_sfoe_end = today_start + timedelta(minutes=15 * 95)
    assert inputs.sell_price is not None
    assert inputs.sell_price.end == real_sfoe_end
    assert inputs.sell_price_source_end == real_sfoe_end
    assert len(coordinator.sell_price_calibration) == 0
    assert "Price source data is stale." in built.warnings


async def test_hourly_sell_source_extended_by_quarter_hourly_forecast_preserves_final_hour(
    hass: HomeAssistant,
):
    """A 15-min forecast must not overwrite the last 45 min of an hourly export slot."""
    from custom_components.emhass_companion.const import (
        ACTION_MPC,
        CONF_PRICE,
        CONF_PROFILE,
        CONF_PROFILE_OPTIONS,
        CONF_SELL_PRICE,
        CONF_TIME_STEP,
    )
    from custom_components.emhass_companion.coordinator import EmhassData
    from custom_components.emhass_companion.metering import build_prices_callable
    from custom_components.emhass_companion.profiles import async_load_profiles

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    today_start = now - timedelta(hours=6)

    # Hourly export source (24 hourly slots; final slot starts at today_start + 23h and covers
    # until today_start + 24h).
    hourly_sell = [
        {"start": (today_start + h * HOUR).isoformat(), "value": 0.10 + 0.005 * (h % 12)}
        for h in range(24)
    ]
    final_hour_start = today_start + 23 * HOUR
    final_hour_end = today_start + 24 * HOUR
    final_hour_value = 0.10 + 0.005 * (23 % 12)

    # Quarter-hourly Energy Price Forecast EU primary source (24h published + 48h forecast at 15-min
    # cadence so the blended sell series has a 15-min modal step).
    epf_today = _quarter_hour_slots(
        today_start, 96, lambda i: 0.20 + 0.01 * ((i // 4) % 12) + 0.002 * (i % 4)
    )
    epf_forecast = _quarter_hour_slots(final_hour_end, 192, lambda i: 0.25 + 0.01 * ((i // 4) % 12))
    hass.states.async_set(
        "sensor.epf_ch_price_forecast_series",
        "0.20",
        {
            "data_status": "fresh",
            "data_updated": now.isoformat(),
            "raw_today": epf_today,
            "raw_tomorrow": [],
            "raw_forecast": epf_forecast,
        },
    )
    hass.states.async_set(
        "sensor.sfoe_hourly",
        "0.10",
        {"raw_today": hourly_sell, "raw_tomorrow": []},
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            CONF_TIME_STEP: 15,
            "horizon_hours": 24,
            "tariff": {
                "buy": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
                "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
            },
            CONF_PRICE: {
                CONF_PROFILE: "price/energypriceforecast",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.epf_ch_price_forecast_series"},
            },
            CONF_SELL_PRICE: {
                CONF_PROFILE: "price/sfoe",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.sfoe_hourly"},
            },
        },
    )
    entry.add_to_hass(hass)
    loaded = await async_load_profiles(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = loaded.profiles

    inputs, _ = await coordinator._build(ACTION_MPC)

    assert inputs.sell_price is not None
    assert inputs.sell_price_source_end == final_hour_start
    assert inputs.sell_price_valid_until == final_hour_end
    # Final published hourly slot stays intact across all 60 minutes (no 23:15/23:30/23:45 overwrite).
    for minutes in (0, 15, 30, 45):
        assert inputs.sell_price.value_at(
            final_hour_start + timedelta(minutes=minutes)
        ) == pytest.approx(final_hour_value)
    assert any(p.time == final_hour_end for p in inputs.sell_price)
    assert not any(final_hour_start < p.time < final_hour_end for p in inputs.sell_price)

    # Metering uses the exclusive cutoff from the unblended hourly sell source, not the 15-min
    # blended step.
    coordinator.data = EmhassData(
        buy_price=inputs.buy_price,
        sell_price=inputs.sell_price,
        sell_price_source_end=inputs.sell_price_source_end,
        sell_price_valid_until=inputs.sell_price_valid_until,
    )
    prices_fn = build_prices_callable(coordinator)
    priced = prices_fn(final_hour_start + timedelta(minutes=45))
    assert priced is not None
    assert priced.sell == pytest.approx(final_hour_value)
    assert prices_fn(final_hour_end) is None
