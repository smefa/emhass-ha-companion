"""A configured dynamic price source must not silently fall back to 0.1419.

When a series-producing price profile (e.g. ``price/generic_attribute``)
returns an empty, future-only, or expired series, Companion must refuse the
solve via ``ProfileError`` so the previous valid plan is preserved rather than
overwritten with an EMHASS solve on the 0.1419 default tariff.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    ACTION_DAYAHEAD,
    ACTION_MPC,
    CONF_PRICE,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    CONF_SELL_PRICE,
    CONF_TIME_STEP,
    DOMAIN,
    ISSUE_RUN_FAILED,
)
from custom_components.emhass_companion.coordinator import EmhassCoordinator, EmhassData
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.models import LastRun, Plan, PlanRow, Point, Series
from custom_components.emhass_companion.profiles import ProfileError, async_load_profiles
from custom_components.emhass_companion.schedule import Scheduler

NOW = datetime(2026, 12, 22, 13, 0, 0, tzinfo=UTC)
PRICE_ENTITY = "sensor.octopus_cosy_forecast"
SELL_ENTITY = "sensor.export_forecast"


def _slots(
    start: datetime, count: int, step_minutes: int = 30, value: float = 0.135944
) -> list[dict]:
    return [
        {
            "start": (start + timedelta(minutes=step_minutes * i)).isoformat(),
            "value": value,
        }
        for i in range(count)
    ]


async def _make_coordinator(
    hass: HomeAssistant,
    options: dict,
    *,
    client: AsyncMock | None = None,
) -> EmhassCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            CONF_TIME_STEP: 30,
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
    coordinator = EmhassCoordinator(hass, entry, client or AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = loaded.profiles
    return coordinator


def _generic_price_options(entity: str = PRICE_ENTITY) -> dict:
    return {
        CONF_PROFILE: "price/generic_attribute",
        CONF_PROFILE_OPTIONS: {
            "entity": entity,
            "attribute": "rates",
            "second_attribute": "",
            "time_field": "start",
            "value_field": "value",
            "scale": 1,
        },
    }


async def test_empty_dynamic_buy_price_fails_and_preserves_previous_plan(
    hass: HomeAssistant,
) -> None:
    """An empty rates attribute aborts before EMHASS and keeps the prior plan intact."""
    hass.states.async_set(PRICE_ENTITY, "INVALID", {"rates": []})
    client = AsyncMock(spec=EmhassClient)
    coordinator = await _make_coordinator(
        hass, {CONF_PRICE: _generic_price_options()}, client=client
    )

    previous_time = NOW - timedelta(minutes=15)
    previous_plan = Plan(
        generated_at=previous_time,
        schema_version="1.1",
        rows=[PlanRow(timestamp=previous_time, unit_load_cost=0.2772)],
    )
    previous_data = EmhassData(
        last_run=LastRun(status="ok", timestamp=previous_time, action=ACTION_MPC),
        plan=previous_plan,
        last_success=previous_time,
    )
    coordinator.data = previous_data
    coordinator._sent_load_list = False

    with (
        patch("custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=NOW),
        pytest.raises(UpdateFailed, match="returned no price data"),
    ):
        await coordinator._async_run(ACTION_MPC, notify=True)

    client.async_optimize.assert_not_awaited()
    assert coordinator.data is previous_data
    assert coordinator.data.last_success == previous_time
    # ProfileError must not arm EMHASS's unrelated load-history cooldown.
    assert coordinator._no_list_run_failed_at is None
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RUN_FAILED)
    assert issue is not None


async def test_future_only_dynamic_buy_price_is_rejected(hass: HomeAssistant) -> None:
    """A price series starting after the current optimisation row is rejected."""
    hass.states.async_set(
        PRICE_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW + timedelta(hours=1), 48)},
    )
    coordinator = await _make_coordinator(hass, {CONF_PRICE: _generic_price_options()})

    with (
        patch("custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=NOW),
        pytest.raises(ProfileError, match="does not cover the current optimisation interval"),
    ):
        await coordinator._build(ACTION_MPC)


async def test_expired_dynamic_buy_price_is_rejected(hass: HomeAssistant) -> None:
    """A past-only price series whose final interval ended at or before row zero is rejected."""
    # 30-minute slots ending at 12:30 -> final interval covers [12:30, 13:00), expired at 13:00.
    hass.states.async_set(
        PRICE_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW - timedelta(hours=12), 24, step_minutes=30)},
    )
    coordinator = await _make_coordinator(hass, {CONF_PRICE: _generic_price_options()})

    with (
        patch("custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=NOW),
        pytest.raises(ProfileError, match="has expired"),
    ):
        await coordinator._build(ACTION_MPC)


async def test_dynamic_buy_price_covering_current_slot_with_short_tail_succeeds(
    hass: HomeAssistant,
) -> None:
    """A valid current price that needs tail projection (e.g. before tomorrow publishes) works."""
    # Covers [12:00, 16:00) on 30-min steps — covers 13:00, short of the 24h horizon.
    hass.states.async_set(
        PRICE_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW - timedelta(hours=1), 8, step_minutes=30, value=0.135944)},
    )
    coordinator = await _make_coordinator(hass, {CONF_PRICE: _generic_price_options()})

    with patch("custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=NOW):
        inputs, built = await coordinator._build(ACTION_MPC)

    assert inputs.buy_price is not None
    assert "load_cost_forecast" in built.payload
    assert built.payload["load_cost_forecast"][NOW.isoformat()] == pytest.approx(0.1359)


async def test_coarser_hourly_source_covering_half_hour_step_succeeds(
    hass: HomeAssistant,
) -> None:
    """An hourly price at 13:00 covers the 13:30 step via its 1-hour interval."""
    now_half = NOW + timedelta(minutes=30)
    hass.states.async_set(
        PRICE_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW - timedelta(hours=2), 3, step_minutes=60, value=0.135944)},
    )
    coordinator = await _make_coordinator(hass, {CONF_PRICE: _generic_price_options()})

    with patch(
        "custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=now_half
    ):
        inputs, built = await coordinator._build(ACTION_MPC)

    assert inputs.buy_price is not None
    assert "load_cost_forecast" in built.payload


async def test_fixed_tariff_profile_is_unaffected(hass: HomeAssistant) -> None:
    """Settings-only fixed tariffs intentionally produce no series and still succeed."""
    coordinator = await _make_coordinator(
        hass,
        {
            CONF_PRICE: {
                CONF_PROFILE: "price/fixed",
                CONF_PROFILE_OPTIONS: {
                    "peak_cost": 0.35,
                    "offpeak_cost": 0.15,
                    "peak_start": "07:00:00",
                    "peak_end": "22:00:00",
                    "sell_price": 0.05,
                },
            }
        },
    )

    with patch("custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=NOW):
        _inputs, built = await coordinator._build(ACTION_MPC)

    assert built.payload["load_cost_forecast_method"] == "hp_hc_periods"
    assert built.payload["load_offpeak_hours_cost"] == pytest.approx(0.15)


async def test_unconfigured_price_profile_still_uses_fallback_warning(
    hass: HomeAssistant,
) -> None:
    """No price profile selected at all keeps the existing fallback warning behavior."""
    coordinator = await _make_coordinator(hass, {})

    with patch("custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=NOW):
        _inputs, built = await coordinator._build(ACTION_MPC)

    assert any("buy price" in w.lower() and "fallback tariff" in w.lower() for w in built.warnings)


async def test_expired_independent_sell_price_is_rejected(hass: HomeAssistant) -> None:
    """An expired independent dynamic sell source is also rejected."""
    hass.states.async_set(
        PRICE_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW - timedelta(hours=1), 48, step_minutes=30, value=0.25)},
    )
    hass.states.async_set(
        SELL_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW - timedelta(hours=6), 12, step_minutes=30, value=0.05)},
    )
    coordinator = await _make_coordinator(
        hass,
        {
            CONF_PRICE: _generic_price_options(PRICE_ENTITY),
            CONF_SELL_PRICE: _generic_price_options(SELL_ENTITY),
        },
    )

    with (
        patch("custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=NOW),
        pytest.raises(ProfileError, match=r"sell price profile .* has expired"),
    ):
        await coordinator._build(ACTION_MPC)


async def test_failed_dayahead_run_does_not_arm_cooldown(hass: HomeAssistant) -> None:
    """A failed day-ahead attempt does not stamp _last_dayahead or block recovery."""
    coordinator = AsyncMock()
    coordinator.async_run_dayahead = AsyncMock(side_effect=UpdateFailed("Data source error"))
    scheduler = Scheduler(hass, coordinator)

    assert await scheduler._async_run_dayahead("test failure") is False
    assert scheduler._last_dayahead is None
    assert scheduler._recently_ran_dayahead() is False


@pytest.mark.parametrize("action", [ACTION_MPC, ACTION_DAYAHEAD])
async def test_off_grid_time_checks_rounded_row_zero_not_wall_clock(
    hass: HomeAssistant, action: str
) -> None:
    """At 13:20 with 30-min steps (nearest -> 13:30), a series starting at 13:30 is valid,
    while one ending at 13:00 (valid until 13:30) is expired for row zero."""
    now_off_grid = NOW + timedelta(minutes=20)  # 13:20 -> nearest row_zero is 13:30

    # Starts at 13:30 (after wall-clock 13:20, but covers row_zero 13:30).
    hass.states.async_set(
        PRICE_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW + timedelta(minutes=30), 48, step_minutes=30, value=0.1359)},
    )
    coordinator = await _make_coordinator(hass, {CONF_PRICE: _generic_price_options()})
    with patch(
        "custom_components.emhass_companion.coordinator.dt_util.utcnow",
        return_value=now_off_grid,
    ):
        inputs, _built = await coordinator._build(action)
    assert inputs.buy_price is not None

    # Ends at 13:00 with 30-min cadence -> valid until 13:30 -> expired for row_zero 13:30.
    hass.states.async_set(
        PRICE_ENTITY,
        "CONFIRMED",
        {"rates": _slots(NOW - timedelta(hours=2), 5, step_minutes=30, value=0.25)},
    )
    with (
        patch(
            "custom_components.emhass_companion.coordinator.dt_util.utcnow",
            return_value=now_off_grid,
        ),
        pytest.raises(ProfileError, match="has expired"),
    ):
        await coordinator._build(action)


async def test_expired_raw_source_extended_by_configured_forecast_succeeds(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At midnight, yesterday's prices can calibrate a configured forecast covering row zero."""
    midnight = datetime(2026, 12, 23, 0, 0, 0, tzinfo=UTC)
    yesterday_start = midnight - timedelta(hours=24)
    # Raw spot covers yesterday 00:00..23:00 (hourly), ending at 00:00.
    raw_slots = _slots(yesterday_start, 24, step_minutes=60, value=0.20)
    for i, slot in enumerate(raw_slots):
        slot["value"] = 0.15 + 0.01 * (i % 6)
    hass.states.async_set(PRICE_ENTITY, "CONFIRMED", {"rates": raw_slots})

    coordinator = await _make_coordinator(
        hass,
        {
            CONF_PRICE: _generic_price_options(),
            "price_forecast": {"provider": "eupowerprices", "api_key": "test", "area": "SE2"},
        },
    )
    forecast = Series(
        Point(yesterday_start + timedelta(hours=h), 15.0 + (h % 6)) for h in range(72)
    )
    monkeypatch.setattr(coordinator.price_forecast, "async_get", AsyncMock(return_value=forecast))

    with patch(
        "custom_components.emhass_companion.coordinator.dt_util.utcnow", return_value=midnight
    ):
        inputs, built = await coordinator._build(ACTION_MPC)

    assert inputs.buy_price is not None
    assert "load_cost_forecast" in built.payload


async def test_mixed_cadence_trailing_hourly_slot_is_not_falsely_expired(
    hass: HomeAssistant,
) -> None:
    """15-min real prices followed by hourly forecast slots judge expiry by the trailing 1h step."""
    now_quarter = NOW + timedelta(minutes=15)  # 13:15
    # 96x 15-min slots (24h ending 11:45) + 2x 60-min slots (12:00, 13:00).
    quarter_slots = _slots(NOW - timedelta(hours=25), 96, step_minutes=15, value=0.20)
    hourly_tail = _slots(NOW - timedelta(hours=1), 2, step_minutes=60, value=0.14)
    hass.states.async_set(PRICE_ENTITY, "CONFIRMED", {"rates": quarter_slots + hourly_tail})
    coordinator = await _make_coordinator(
        hass, {CONF_TIME_STEP: 15, CONF_PRICE: _generic_price_options()}
    )

    with patch(
        "custom_components.emhass_companion.coordinator.dt_util.utcnow",
        return_value=now_quarter,
    ):
        inputs, _built = await coordinator._build(ACTION_MPC)

    assert inputs.buy_price is not None


async def test_real_to_forecast_gap_covering_row_zero_is_rejected(
    hass: HomeAssistant,
) -> None:
    """An expired real segment followed by a later forecast point must not mask a gap at row zero."""
    coordinator = await _make_coordinator(hass, {CONF_PRICE: _generic_price_options()})
    # Real prices end at 12:00 (1h step -> valid until 13:00); forecast resumes at 15:00.
    series = Series(
        [
            Point(NOW - timedelta(hours=2), 0.25),
            Point(NOW - timedelta(hours=1), 0.25),
            Point(NOW + timedelta(hours=2), 0.40),
        ]
    )

    with pytest.raises(ProfileError, match="has a gap covering the current optimisation interval"):
        coordinator._require_active_price_coverage(
            coordinator.config.price,
            series,
            side="buy",
            now=NOW,
            step=timedelta(minutes=30),
            real_end=NOW - timedelta(hours=1),
            has_forecast=True,
        )


async def test_failed_horizon_extension_dayahead_retries_on_next_update(
    hass: HomeAssistant,
) -> None:
    """A failed horizon-triggered day-ahead leaves the extension pending so the next update retries."""
    run = AsyncMock(side_effect=[UpdateFailed("transient outage"), None])
    coordinator = AsyncMock()
    coordinator.async_run_dayahead = run
    scheduler = Scheduler(hass, coordinator)

    coordinator.data = EmhassData(price_source_end=NOW + timedelta(hours=12))
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 0

    # New day arrives, but day-ahead fails on transient outage.
    coordinator.data = EmhassData(price_source_end=NOW + timedelta(hours=36))
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 1
    assert scheduler._last_dayahead is None

    # Next MPC update sees the same extended horizon and retries day-ahead successfully.
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 2
    assert scheduler._last_dayahead is not None

    # Subsequent update does not re-trigger once succeeded.
    scheduler._check_price_horizon()
    await hass.async_block_till_done()
    assert run.await_count == 2


async def test_overlapping_failed_dayahead_runs_do_not_arm_cooldown(
    hass: HomeAssistant,
) -> None:
    """Two overlapping failed day-ahead attempts leave _last_dayahead None."""
    import asyncio

    gate = asyncio.Event()

    async def _slow_fail() -> None:
        await gate.wait()
        raise UpdateFailed("transient")

    coordinator = AsyncMock()
    coordinator.async_run_dayahead = AsyncMock(side_effect=_slow_fail)
    scheduler = Scheduler(hass, coordinator)

    t1 = asyncio.create_task(scheduler._async_run_dayahead("first"))
    t2 = asyncio.create_task(scheduler._async_run_dayahead("second"))
    await asyncio.sleep(0)
    assert scheduler._dayahead_in_flight == 2

    gate.set()
    results = await asyncio.gather(t1, t2)
    assert results == [False, False]
    assert scheduler._dayahead_in_flight == 0
    assert scheduler._last_dayahead is None
