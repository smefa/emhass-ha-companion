"""Tests for an independent dynamic sell price source (e.g. ElCom + SFOE)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    ACTION_MPC,
    CONF_PRICE,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    CONF_SELL_PRICE,
    CONF_TIME_STEP,
    DOMAIN,
)
from custom_components.emhass_companion.coordinator import EmhassCoordinator, EmhassData
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.metering import build_prices_callable
from custom_components.emhass_companion.models import PlanRow, Point, Series
from custom_components.emhass_companion.profiles import async_load_profiles
from custom_components.emhass_companion.savings import _row_prices
from custom_components.emhass_companion.schedule import Scheduler
from custom_components.emhass_companion.terminal import _flatten_guesses, _PlanSlot


def _quarter_hour_slots(start: datetime, count: int, value_fn) -> list[dict[str, object]]:
    return [
        {
            "start": (start + timedelta(minutes=15 * i)).isoformat(),
            "end": (start + timedelta(minutes=15 * (i + 1))).isoformat(),
            "value": value_fn(i),
        }
        for i in range(count)
    ]


async def _make_coordinator(hass: HomeAssistant, options: dict) -> EmhassCoordinator:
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
            **options,
        },
    )
    entry.add_to_hass(hass)
    loaded = await async_load_profiles(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = loaded.profiles
    return coordinator


async def test_elcom_buy_and_sfoe_sell_compose_independently_with_negative_prices(
    hass: HomeAssistant,
) -> None:
    """Import (ElCom) and sell (SFOE) are fetched and projected independently."""
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    today_start = now - timedelta(hours=6)

    # ElCom has 48 hours published; SFOE only has 24 hours (no tomorrow yet) and includes
    # negative midday prices.
    elcom_today = _quarter_hour_slots(today_start, 96, lambda i: 0.25 + 0.0005 * i)
    elcom_tomorrow = _quarter_hour_slots(
        today_start + timedelta(hours=24), 96, lambda i: 0.28 + 0.0005 * i
    )
    sfoe_today = _quarter_hour_slots(today_start, 96, lambda i: -0.0215 if 40 <= i < 52 else 0.12)

    hass.states.async_set(
        "sensor.elcom_vario",
        "0.25",
        {"raw_today": elcom_today, "raw_tomorrow": elcom_tomorrow},
    )
    hass.states.async_set(
        "sensor.solar_reference_price_feedin_price_1",
        "0.12",
        {"raw_today": sfoe_today, "raw_tomorrow": []},
    )

    coordinator = await _make_coordinator(
        hass,
        {
            CONF_PRICE: {
                CONF_PROFILE: "price/elcom",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.elcom_vario"},
            },
            CONF_SELL_PRICE: {
                CONF_PROFILE: "price/sfoe",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.solar_reference_price_feedin_price_1"},
            },
        },
    )

    inputs, built = await coordinator._build(ACTION_MPC)

    assert inputs.buy_price is not None
    assert inputs.sell_price is not None
    assert inputs.sell_price_source_end == inputs.sell_price.end
    # Buy is fully covered (no projected periods); sell needed previous-day fill for the tail.
    assert built.projected_periods.get("load_cost_forecast", 0) == 0
    assert built.projected_periods.get("prod_price_forecast", 0) > 0
    # Negative sell prices survive into the EMHASS payload.
    prod_values = list(built.payload["prod_price_forecast"].values())
    assert min(prod_values) == pytest.approx(-0.0215)
    # Buy prices stay on ElCom's positive tariff.
    load_values = list(built.payload["load_cost_forecast"].values())
    assert min(load_values) >= 0.25


async def test_empty_independent_sell_source_does_not_reuse_buy_prices(
    hass: HomeAssistant,
) -> None:
    """When a configured sell source returns empty, it must not silently copy buy prices."""
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    elcom_today = _quarter_hour_slots(now - timedelta(hours=1), 192, lambda _: 0.30)

    hass.states.async_set("sensor.elcom_vario", "0.30", {"raw_today": elcom_today})
    hass.states.async_set(
        "sensor.solar_reference_price_feedin_price_1",
        "unknown",
        {"raw_today": [], "raw_tomorrow": []},
    )

    coordinator = await _make_coordinator(
        hass,
        {
            CONF_PRICE: {
                CONF_PROFILE: "price/elcom",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.elcom_vario"},
            },
            CONF_SELL_PRICE: {
                CONF_PROFILE: "price/sfoe",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.solar_reference_price_feedin_price_1"},
            },
        },
    )

    inputs, built = await coordinator._build(ACTION_MPC)

    assert inputs.buy_price is not None
    assert inputs.sell_price is None
    assert inputs.sell_price_source_end is None
    assert "prod_price_forecast" not in built.payload
    assert any("sell price" in warning.lower() for warning in built.warnings)


async def test_fixed_import_with_sfoe_sell_strips_fixed_sell_settings(
    hass: HomeAssistant,
) -> None:
    """Fixed import + SFOE sell keeps fixed buy settings and sends SFOE prod_price_forecast."""
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    sfoe_today = _quarter_hour_slots(now - timedelta(hours=1), 100, lambda _: -0.01)

    hass.states.async_set(
        "sensor.solar_reference_price_feedin_price_1",
        "-0.01",
        {"raw_today": sfoe_today, "raw_tomorrow": []},
    )

    coordinator = await _make_coordinator(
        hass,
        {
            CONF_PRICE: {
                CONF_PROFILE: "price/fixed",
                CONF_PROFILE_OPTIONS: {
                    "peak_cost": 0.35,
                    "offpeak_cost": 0.20,
                    "peak_start": "07:00:00",
                    "peak_end": "22:00:00",
                    "sell_price": 0,
                },
            },
            CONF_SELL_PRICE: {
                CONF_PROFILE: "price/sfoe",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.solar_reference_price_feedin_price_1"},
            },
        },
    )

    inputs, built = await coordinator._build(ACTION_MPC)

    assert inputs.buy_price is not None
    assert inputs.sell_price is not None
    assert "load_cost_forecast" in built.payload
    assert "prod_price_forecast" in built.payload
    assert min(built.payload["prod_price_forecast"].values()) == pytest.approx(-0.01)


async def test_sell_price_horizon_extension_fires_dayahead_run(hass: HomeAssistant) -> None:
    """A new day on an independent sell source triggers day-ahead even if buy did not move."""
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    run = AsyncMock()
    coordinator = MagicMock()
    coordinator.async_run_dayahead = run
    scheduler = Scheduler(hass, coordinator)

    coordinator.data = EmhassData(
        price_source_end=t0 + timedelta(hours=12),
        sell_price_source_end=t0 + timedelta(hours=12),
    )
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 0

    # SFOE publishes tomorrow while ElCom has not yet extended.
    coordinator.data = EmhassData(
        price_source_end=t0 + timedelta(hours=12),
        sell_price_source_end=t0 + timedelta(hours=36),
    )
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 1


async def test_sell_price_extension_during_cooldown_is_not_lost(hass: HomeAssistant) -> None:
    """Sell publication arriving within buy's cooldown fires once cooldown expires."""
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    run = AsyncMock()
    coordinator = MagicMock()
    coordinator.async_run_dayahead = run
    scheduler = Scheduler(hass, coordinator)

    coordinator.data = EmhassData(
        price_source_end=t0 + timedelta(hours=12),
        sell_price_source_end=t0 + timedelta(hours=12),
    )
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 0

    # Buy publishes first -> triggers run and starts cooldown.
    coordinator.data = EmhassData(
        price_source_end=t0 + timedelta(hours=36),
        sell_price_source_end=t0 + timedelta(hours=12),
    )
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 1

    # Sell publishes while cooldown is active -> suppressed, not lost.
    coordinator.data = EmhassData(
        price_source_end=t0 + timedelta(hours=36),
        sell_price_source_end=t0 + timedelta(hours=36),
    )
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 1

    # Once cooldown expires, the next update fires the deferred sell trigger.
    scheduler._last_dayahead = dt_util.utcnow() - timedelta(hours=2)
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 2


def test_flatten_guesses_keeps_buy_and_sell_independent() -> None:
    """Published negative sell slots keep their shape when buy is proxied, and vice versa."""
    t0 = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)
    slots = [
        _PlanSlot(t0, 500.0, buy=0.25, sell=0.10, proxied=False, sell_proxied=False),
        _PlanSlot(
            t0 + timedelta(hours=1),
            500.0,
            buy=0.35,
            sell=-0.05,
            proxied=True,
            sell_proxied=False,
        ),
        _PlanSlot(
            t0 + timedelta(hours=2),
            500.0,
            buy=0.15,
            sell=0.20,
            proxied=False,
            sell_proxied=True,
        ),
    ]

    notes = _flatten_guesses(slots)

    # Slot 1: buy was proxied (flattened to 0.35), sell was published (stays -0.05).
    assert slots[1].buy == pytest.approx(0.35)
    assert slots[1].sell == pytest.approx(-0.05)
    # Slot 2: buy was published (stays 0.15), sell was proxied (capped at published median 0.025).
    assert slots[2].buy == pytest.approx(0.15)
    assert slots[2].sell == pytest.approx(0.025)
    assert "guessed_buy" in notes
    assert "guessed_sell" in notes


def test_metering_and_savings_return_none_on_missing_independent_sell_price() -> None:
    """Negative sell prices are preserved; a missing configured sell price returns None."""
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    t_gap = t0 - timedelta(hours=2)

    buy = Series([Point(t_gap, 0.25), Point(t0, 0.30)])
    sell = Series([Point(t0, -0.0215)])

    coordinator = MagicMock()
    coordinator.config.sell_price = MagicMock(__bool__=lambda _self: True)
    coordinator.data = EmhassData(buy_price=buy, sell_price=sell)
    prices_fn = build_prices_callable(coordinator)

    # Covered instant preserves negative sell price.
    covered = prices_fn(t0)
    assert covered is not None
    assert covered.buy == pytest.approx(0.30)
    assert covered.sell == pytest.approx(-0.0215)

    # Instant before sell starts returns None (unpriced), not 0.0.
    assert prices_fn(t_gap) is None

    # Expired sell source (past final slot end) returns None instead of holding last value.
    sell_two = Series([Point(t0, -0.0215), Point(t0 + timedelta(minutes=15), 0.05)])
    coordinator.config.time_step_minutes = 15
    coordinator.data = EmhassData(
        buy_price=Series([Point(t0, 0.30), Point(t0 + timedelta(hours=2), 0.30)]),
        sell_price=sell_two,
        sell_price_source_end=t0 + timedelta(minutes=15),
    )
    assert prices_fn(t0 + timedelta(minutes=20)) is not None  # still inside final 15-min slot
    assert prices_fn(t0 + timedelta(minutes=30)) is None  # expired past final slot end

    # Configured sell source returning empty also returns None, not 0.0.
    coordinator.data = EmhassData(buy_price=buy, sell_price=Series.empty())
    assert prices_fn(t0) is None

    # Savings _row_prices mirrors the same rule for gaps in a populated sell series.
    row_gap = PlanRow(timestamp=t_gap)
    assert _row_prices(row_gap, buy, sell) is None
    row_ok = PlanRow(timestamp=t0)
    priced = _row_prices(row_ok, buy, sell)
    assert priced is not None
    assert priced.sell == pytest.approx(-0.0215)
