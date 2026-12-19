"""Energy lands in the billing period it flowed in.

A meter reading says how much flowed *since the previous one*, so a reading
taken just after a boundary carries energy from both sides of it. These pin
the three places that has to be split or attributed right -- a demand bucket,
a price change, midnight -- and the clock tick that keeps a steady load from
going unrecorded when nothing changes state at all.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.emhass_companion.const import DOMAIN
from custom_components.emhass_companion.metering import Meter, MeterSpec, SavingsTracker
from custom_components.emhass_companion.peaks import AGGREGATE_MAX, PeakTracker
from custom_components.emhass_companion.savings import Ledger, Prices

POWER = "sensor.grid_power"
IMPORT = "sensor.grid_import_energy"
EXPORT = "sensor.grid_export_energy"


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"})
    entry.add_to_hass(hass)
    return entry


def _set(hass: HomeAssistant, entity_id: str, value: float, unit: str) -> None:
    hass.states.async_set(entity_id, str(value), {"unit_of_measurement": unit}, force_update=True)


def _peaks(hass: HomeAssistant) -> PeakTracker:
    return PeakTracker(
        hass,
        _entry(hass),
        Meter(POWER, kind="power"),
        interval=timedelta(hours=1),
        aggregate=AGGREGATE_MAX,
        top_n=1,
        distinct_days=False,
        in_window=lambda _when: True,
    )


# -- demand buckets -------------------------------------------------------------


async def test_a_reading_across_the_hour_is_split_between_the_buckets(
    hass: HomeAssistant, freezer
) -> None:
    """A steady 6 kW read once a minute, half a minute off the hour. The
    reading at 11:00:30 carries 30 s of the 10:00 hour; booked wholly to the
    new bucket, the hour read 5.95 kW."""
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(datetime(2026, 8, 3, 10, 0, tzinfo=UTC))
    _set(hass, POWER, 6000, "W")
    tracker = _peaks(hass)
    tracker.async_start()

    freezer.tick(timedelta(seconds=30))
    for _ in range(61):  # 10:00:30, 10:01:30, ..., 11:00:30
        _set(hass, POWER, 6000, "W")
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=1))

    assert tracker.current_aggregate_kw == pytest.approx(6.0)
    assert tracker.open_interval_kwh == pytest.approx(0.05)  # 11:00:00-11:00:30
    tracker.async_stop()


async def test_a_steady_load_that_never_changes_state_is_still_recorded(
    hass: HomeAssistant, freezer
) -> None:
    """Home Assistant fires no state change for an unchanged value. Without
    the clock tick a steady 6 kW was never settled, and once silent for longer
    than the restore gap, integrated as nothing at all."""
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(datetime(2026, 8, 3, 10, 0, tzinfo=UTC))
    _set(hass, POWER, 6000, "W")
    tracker = _peaks(hass)
    tracker.async_start()

    for _ in range(12):  # ticks at 10:05 ... 11:00
        freezer.tick(timedelta(minutes=5))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    assert tracker.current_aggregate_kw == pytest.approx(6.0)
    tracker.async_stop()


# -- the money ledger -------------------------------------------------------------

BOUNDARY = datetime(2026, 8, 3, 11, 0, tzinfo=UTC)


def _two_rate(when: datetime) -> Prices:
    return Prices(buy=1.0 if when < BOUNDARY else 3.0, sell=0.0)


def _savings(hass: HomeAssistant) -> SavingsTracker:
    return SavingsTracker(
        hass,
        _entry(hass),
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"), grid_export=Meter(EXPORT, kind="energy")
        ),
        soc_entity=None,
        capacity_kwh=None,
        prices=_two_rate,
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
    )


async def _started_savings(hass: HomeAssistant, freezer, when: datetime) -> SavingsTracker:
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(when)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    tracker = _savings(hass)
    tracker.async_start()
    return tracker


async def _read(hass: HomeAssistant, freezer, when: datetime, kwh: float) -> None:
    freezer.move_to(when)
    _set(hass, IMPORT, kwh, "kWh")
    await hass.async_block_till_done()


async def test_a_span_is_priced_at_the_rate_in_force_when_it_began(
    hass: HomeAssistant, freezer
) -> None:
    """Priced at the reading's own instant, the span a reading closes cost the
    *next* period's rate whenever a price change fell inside it -- the dear
    hour charged for energy drawn in the cheap one."""
    tracker = await _started_savings(hass, freezer, BOUNDARY - timedelta(minutes=1))

    await _read(hass, freezer, BOUNDARY + timedelta(seconds=20), 0.1)  # began at 1.0
    await _read(hass, freezer, BOUNDARY + timedelta(minutes=1), 0.2)  # began at 3.0

    assert tracker.ledger.actual_cost == pytest.approx(0.1 * 1.0 + 0.1 * 3.0)
    tracker.async_stop()


async def test_the_tick_on_the_boundary_starts_the_new_rate(hass: HomeAssistant, freezer) -> None:
    """With a settle on every boundary, no span straddles one: what the next
    reading carries flowed entirely after it."""
    tracker = await _started_savings(hass, freezer, BOUNDARY - timedelta(minutes=1))

    freezer.move_to(BOUNDARY)
    async_fire_time_changed(hass, BOUNDARY)
    await hass.async_block_till_done()
    await _read(hass, freezer, BOUNDARY + timedelta(seconds=20), 0.1)

    assert tracker.ledger.actual_cost == pytest.approx(0.1 * 3.0)
    tracker.async_stop()


async def test_energy_from_before_midnight_stays_on_the_day_it_flowed(
    hass: HomeAssistant, freezer
) -> None:
    tracker = await _started_savings(hass, freezer, datetime(2026, 8, 3, 23, 59, 30, tzinfo=UTC))

    # 30 of its 32 seconds were yesterday's; rolled over first, the ledger
    # booked all of it to today.
    await _read(hass, freezer, datetime(2026, 8, 4, 0, 0, 2, tzinfo=UTC), 0.5)

    assert tracker.ledger.day == "2026-08-04"
    assert tracker.ledger.imported_kwh == pytest.approx(0.0)
    tracker.async_stop()


async def test_midnight_rollover_publishes_reconciled_closing_day_before_reset(
    hass: HomeAssistant, freezer
) -> None:
    """Midnight rollover must publish the closing day's reconciled state before
    swapping in the new day's zeroed ledger so HA history sees the adjustment."""
    await hass.config.async_set_time_zone("UTC")
    start = datetime(2026, 8, 3, 23, 50, 0, tzinfo=UTC)
    freezer.move_to(start)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    _set(hass, "sensor.batt_charge", 0.0, "kWh")
    _set(hass, "sensor.batt_soc", 0.0, "%")

    tracker = SavingsTracker(
        hass,
        _entry(hass),
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"),
            grid_export=Meter(EXPORT, kind="energy"),
            battery_charge=Meter("sensor.batt_charge", kind="energy"),
        ),
        soc_entity="sensor.batt_soc",
        capacity_kwh=10.0,
        prices=lambda _when: Prices(buy=2.0, sell=0.5),
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
        battery_enabled=True,
    )
    published: list[tuple[str, float, float]] = []
    tracker.async_add_listener(
        lambda: published.append(
            (tracker.ledger.day, tracker.ledger.battery_savings, tracker.ledger.storage_carry)
        )
    )
    tracker.async_start()

    # Charge 2.0 kWh from grid at 2.0/kWh -> book = 2.0 kWh (4.0 value).
    # SOC only rises to 18% (1.8 kWh), so 0.2 kWh (0.4 value) is round-trip loss
    # that reconcile_storage() writes off at midnight.
    freezer.move_to(datetime(2026, 8, 3, 23, 55, 0, tzinfo=UTC))
    _set(hass, IMPORT, 2.0, "kWh")
    _set(hass, "sensor.batt_charge", 2.0, "kWh")
    _set(hass, "sensor.batt_soc", 18.0, "%")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, datetime(2026, 8, 3, 23, 55, 0, tzinfo=UTC))
    await hass.async_block_till_done()

    published.clear()
    midnight = datetime(2026, 8, 4, 0, 0, 5, tzinfo=UTC)
    freezer.move_to(midnight)
    async_fire_time_changed(hass, midnight)
    await hass.async_block_till_done()

    assert len(published) >= 2
    closing_day, closing_batt, closing_carry = published[0]
    opening_day, opening_batt, opening_carry = published[1]
    assert closing_day == "2026-08-03"
    assert closing_carry == pytest.approx(3.6)  # 1.8 kWh * 2.0/kWh after reconciling 0.2 kWh loss
    assert closing_batt == pytest.approx(-0.4)  # 0 - 4.0 + 3.6
    assert opening_day == "2026-08-04"
    assert opening_batt == pytest.approx(0.0)
    assert opening_carry == pytest.approx(0.0)
    tracker.async_stop()


async def test_asynchronous_pv_and_battery_counters_align_within_window(
    hass: HomeAssistant, freezer
) -> None:
    """Staggered PV and battery-charge energy updates within the alignment
    window are coalesced so PV charging is valued at the sell price."""
    await hass.config.async_set_time_zone("UTC")
    start = datetime(2026, 8, 3, 12, 0, 0, tzinfo=UTC)
    freezer.move_to(start)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    _set(hass, "sensor.pv_energy", 0.0, "kWh")
    _set(hass, "sensor.batt_charge", 0.0, "kWh")

    tracker = SavingsTracker(
        hass,
        _entry(hass),
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"),
            grid_export=Meter(EXPORT, kind="energy"),
            pv=Meter("sensor.pv_energy", kind="energy"),
            battery_charge=Meter("sensor.batt_charge", kind="energy"),
        ),
        soc_entity=None,
        capacity_kwh=None,
        prices=lambda _when: Prices(buy=2.0, sell=0.5),
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
        battery_enabled=True,
    )
    tracker.async_start()

    # PV updates 10 seconds before battery_charge on an independent poll.
    freezer.move_to(start + timedelta(seconds=5))
    _set(hass, "sensor.pv_energy", 1.0, "kWh")
    await hass.async_block_till_done()

    freezer.move_to(start + timedelta(seconds=15))
    _set(hass, "sensor.batt_charge", 1.0, "kWh")
    await hass.async_block_till_done()

    # Advance past the 60s alignment window to trigger the scheduled flush.
    flush_at = start + timedelta(seconds=65)
    freezer.move_to(flush_at)
    async_fire_time_changed(hass, flush_at)
    await hass.async_block_till_done()

    assert tracker.ledger.battery_book_kwh == pytest.approx(1.0)
    assert tracker.ledger.battery_book_value == pytest.approx(0.5)
    assert tracker.ledger.average_charge_price == pytest.approx(0.5)
    assert tracker.ledger.solar_savings == pytest.approx(0.5)
    assert tracker.ledger.battery_savings == pytest.approx(0.0)
    tracker.async_stop()


async def test_aligned_counters_flush_cleanly_at_price_boundary(
    hass: HomeAssistant, freezer
) -> None:
    """Buffered deltas from an older tariff period flush at that period's
    price rather than being mixed with the next tariff period."""
    await hass.config.async_set_time_zone("UTC")
    start = BOUNDARY - timedelta(seconds=30)
    freezer.move_to(start)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    _set(hass, "sensor.batt_charge", 0.0, "kWh")

    tracker = SavingsTracker(
        hass,
        _entry(hass),
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"),
            grid_export=Meter(EXPORT, kind="energy"),
            battery_charge=Meter("sensor.batt_charge", kind="energy"),
        ),
        soc_entity=None,
        capacity_kwh=None,
        prices=_two_rate,
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
        battery_enabled=True,
    )
    tracker.async_start()

    # 1.0 kWh grid charge before BOUNDARY (buy=1.0).
    freezer.move_to(BOUNDARY - timedelta(seconds=10))
    _set(hass, IMPORT, 1.0, "kWh")
    _set(hass, "sensor.batt_charge", 1.0, "kWh")
    await hass.async_block_till_done()

    # Boundary tick flushes the pre-boundary bucket at buy=1.0.
    freezer.move_to(BOUNDARY)
    async_fire_time_changed(hass, BOUNDARY)
    await hass.async_block_till_done()

    # 1.0 kWh grid charge after BOUNDARY (buy=3.0), flushed by shutdown.
    freezer.move_to(BOUNDARY + timedelta(seconds=10))
    _set(hass, IMPORT, 2.0, "kWh")
    _set(hass, "sensor.batt_charge", 2.0, "kWh")
    await hass.async_block_till_done()
    await tracker.async_shutdown()

    assert tracker.ledger.actual_cost == pytest.approx(1.0 * 1.0 + 1.0 * 3.0)
    assert tracker.ledger.battery_book_value == pytest.approx(4.0)
    assert tracker.ledger.average_charge_price == pytest.approx(2.0)


async def test_flat_tariff_five_minute_tick_does_not_split_alignment(
    hass: HomeAssistant, freezer
) -> None:
    """A routine 5-minute tick under a flat tariff must not split PV at
    12:04:55 from its matching battery charge at 12:05:05."""
    await hass.config.async_set_time_zone("UTC")
    start = datetime(2026, 8, 3, 12, 4, 0, tzinfo=UTC)
    freezer.move_to(start)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    _set(hass, "sensor.pv_energy", 0.0, "kWh")
    _set(hass, "sensor.batt_charge", 0.0, "kWh")

    tracker = SavingsTracker(
        hass,
        _entry(hass),
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"),
            grid_export=Meter(EXPORT, kind="energy"),
            pv=Meter("sensor.pv_energy", kind="energy"),
            battery_charge=Meter("sensor.batt_charge", kind="energy"),
        ),
        soc_entity=None,
        capacity_kwh=None,
        prices=lambda _when: Prices(buy=2.0, sell=0.5),
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
        battery_enabled=True,
    )
    tracker.async_start()

    freezer.move_to(datetime(2026, 8, 3, 12, 4, 55, tzinfo=UTC))
    _set(hass, "sensor.pv_energy", 1.0, "kWh")
    await hass.async_block_till_done()

    # 5-minute tick fires on the stroke while price is unchanged.
    tick = datetime(2026, 8, 3, 12, 5, 0, tzinfo=UTC)
    freezer.move_to(tick)
    async_fire_time_changed(hass, tick)
    await hass.async_block_till_done()

    freezer.move_to(datetime(2026, 8, 3, 12, 5, 5, tzinfo=UTC))
    _set(hass, "sensor.batt_charge", 1.0, "kWh")
    await hass.async_block_till_done()

    await tracker.async_shutdown()
    assert tracker.ledger.battery_book_value == pytest.approx(0.5)
    assert tracker.ledger.battery_savings == pytest.approx(0.0)


async def test_late_first_soc_does_not_double_count_buffered_charge(
    hass: HomeAssistant, freezer
) -> None:
    """If SOC is unavailable at startup and first reports 1 kWh after a 1 kWh
    charge is already buffered, opening stock must not double-count that kWh."""
    await hass.config.async_set_time_zone("UTC")
    start = datetime(2026, 8, 3, 12, 0, 0, tzinfo=UTC)
    freezer.move_to(start)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    _set(hass, "sensor.batt_charge", 0.0, "kWh")
    hass.states.async_set("sensor.batt_soc", "unavailable")

    tracker = SavingsTracker(
        hass,
        _entry(hass),
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"),
            grid_export=Meter(EXPORT, kind="energy"),
            battery_charge=Meter("sensor.batt_charge", kind="energy"),
        ),
        soc_entity="sensor.batt_soc",
        capacity_kwh=10.0,
        prices=lambda _when: Prices(buy=2.0, sell=0.5),
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
        battery_enabled=True,
    )
    tracker.async_start()

    freezer.move_to(start + timedelta(seconds=5))
    _set(hass, IMPORT, 1.0, "kWh")
    _set(hass, "sensor.batt_charge", 1.0, "kWh")
    await hass.async_block_till_done()

    # SOC becomes available at 10% (1.0 kWh) while the 1.0 kWh charge is buffered.
    freezer.move_to(start + timedelta(seconds=10))
    _set(hass, "sensor.batt_soc", 10.0, "%")
    await hass.async_block_till_done()

    await tracker.async_shutdown()
    assert tracker.ledger.stored_start_kwh == pytest.approx(0.0)
    assert tracker.ledger.battery_book_kwh == pytest.approx(1.0)
    assert tracker.ledger.battery_book_value == pytest.approx(2.0)


async def test_replay_walk_aligns_staggered_pv_and_battery_charge_counters() -> None:
    """Gap replay coalesces staggered PV and battery-charge counters just like
    live tracking so PV charging is valued at the sell price."""
    from custom_components.emhass_companion.metering_replay import _walk

    t0 = datetime(2026, 8, 3, 12, 0, 0, tzinfo=UTC)
    scratch = MeterSpec(
        grid_import=Meter.seeded(IMPORT, kind="energy", last_value=0.0, last_time=t0),
        grid_export=Meter.seeded(EXPORT, kind="energy", last_value=0.0, last_time=t0),
        pv=Meter.seeded("sensor.pv_energy", kind="energy", last_value=0.0, last_time=t0),
        battery_charge=Meter.seeded(
            "sensor.batt_charge", kind="energy", last_value=0.0, last_time=t0
        ),
    )
    fetched = {
        IMPORT: [State(IMPORT, "0.0", {"unit_of_measurement": "kWh"}, last_changed=t0)],
        EXPORT: [State(EXPORT, "0.0", {"unit_of_measurement": "kWh"}, last_changed=t0)],
        "sensor.pv_energy": [
            State(
                "sensor.pv_energy",
                "1.0",
                {"unit_of_measurement": "kWh"},
                last_changed=t0 + timedelta(seconds=5),
            )
        ],
        "sensor.batt_charge": [
            State(
                "sensor.batt_charge",
                "1.0",
                {"unit_of_measurement": "kWh"},
                last_changed=t0 + timedelta(seconds=15),
            )
        ],
    }
    ledger = Ledger(day="2026-08-03", battery_enabled=True)
    _walk(fetched, scratch, lambda _when: Prices(buy=2.0, sell=0.5), ledger)
    assert ledger.battery_book_kwh == pytest.approx(1.0)
    assert ledger.battery_book_value == pytest.approx(0.5)
    assert ledger.battery_savings == pytest.approx(0.0)


async def test_midnight_rollover_freezes_daily_rollup_and_persists_period_totals(
    hass: HomeAssistant, freezer
) -> None:
    """Rolling over at midnight freezes the reconciled day into history,
    persists it across reload, and freezes an overnight-down day on reload."""
    await hass.config.async_set_time_zone("UTC")
    entry = _entry(hass)
    day1 = datetime(2026, 8, 3, 23, 50, 0, tzinfo=UTC)
    freezer.move_to(day1)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    _set(hass, "sensor.pv_energy", 0.0, "kWh")

    def _make_tracker() -> SavingsTracker:
        return SavingsTracker(
            hass,
            entry,
            MeterSpec(
                grid_import=Meter(IMPORT, kind="energy"),
                grid_export=Meter(EXPORT, kind="energy"),
                pv=Meter("sensor.pv_energy", kind="energy"),
            ),
            soc_entity=None,
            capacity_kwh=None,
            prices=lambda _when: Prices(buy=2.0, sell=0.5),
            plan_forecast=lambda _now, _window: None,
            add_price_listener=lambda _listener: lambda: None,
            battery_enabled=False,
        )

    tracker = _make_tracker()
    await tracker.async_load()
    tracker.async_start()

    # Day 1: 1 kWh imported + 2 kWh PV -> actual_cost=2.0, solar_savings=4.0.
    freezer.move_to(datetime(2026, 8, 3, 23, 55, 0, tzinfo=UTC))
    _set(hass, IMPORT, 1.0, "kWh")
    _set(hass, "sensor.pv_energy", 2.0, "kWh")
    await hass.async_block_till_done()

    # Roll over to Day 2 (2026-08-04).
    day2 = datetime(2026, 8, 4, 0, 0, 5, tzinfo=UTC)
    freezer.move_to(day2)
    async_fire_time_changed(hass, day2)
    await hass.async_block_till_done()

    assert len(tracker.history) == 1
    assert tracker.history[0].day == "2026-08-03"
    assert tracker.history[0].total_savings == pytest.approx(4.0)

    # Day 2: 1 kWh PV self-consumed -> actual_cost=0.0, solar_savings=2.0.
    freezer.move_to(datetime(2026, 8, 4, 12, 0, 0, tzinfo=UTC))
    _set(hass, "sensor.pv_energy", 3.0, "kWh")
    await hass.async_block_till_done()
    assert tracker.period_totals["last_7_days"]["days"] == 2
    assert tracker.period_totals["last_7_days"]["total_savings"] == pytest.approx(6.0)
    assert tracker.period_totals["all_time"]["since"] == "2026-08-03"

    # Persist Day 2 and simulate HA being down across midnight into Day 3.
    await tracker.async_shutdown()
    freezer.move_to(datetime(2026, 8, 5, 8, 0, 0, tzinfo=UTC))
    reloaded = _make_tracker()
    await reloaded.async_load()
    assert [entry.day for entry in reloaded.history] == ["2026-08-03", "2026-08-04"]
    assert reloaded.period_totals["month"]["days"] == 3
    assert reloaded.period_totals["month"]["total_savings"] == pytest.approx(6.0)
    assert reloaded.period_totals["all_time"]["since"] == "2026-08-03"


async def test_overnight_reload_preserves_saved_battery_flag_and_reconciles_soc(
    hass: HomeAssistant, freezer
) -> None:
    """When HA is down over midnight and battery is disabled before restart,
    yesterday is still frozen with its saved battery_enabled=True and
    reconciled against its last saved SOC."""
    await hass.config.async_set_time_zone("UTC")
    entry = _entry(hass)
    day1 = datetime(2026, 8, 3, 23, 50, 0, tzinfo=UTC)
    freezer.move_to(day1)
    _set(hass, IMPORT, 0.0, "kWh")
    _set(hass, EXPORT, 0.0, "kWh")
    _set(hass, "sensor.batt_charge", 0.0, "kWh")
    _set(hass, "sensor.batt_soc", 0.0, "%")

    day1_tracker = SavingsTracker(
        hass,
        entry,
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"),
            grid_export=Meter(EXPORT, kind="energy"),
            battery_charge=Meter("sensor.batt_charge", kind="energy"),
        ),
        soc_entity="sensor.batt_soc",
        capacity_kwh=10.0,
        prices=lambda _when: Prices(buy=2.0, sell=0.5),
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
        battery_enabled=True,
    )
    await day1_tracker.async_load()
    day1_tracker.async_start()

    # Charge 2.0 kWh from grid at 2.0/kWh; SOC reaches 18% (1.8 kWh).
    freezer.move_to(datetime(2026, 8, 3, 23, 55, 0, tzinfo=UTC))
    _set(hass, IMPORT, 2.0, "kWh")
    _set(hass, "sensor.batt_charge", 2.0, "kWh")
    _set(hass, "sensor.batt_soc", 18.0, "%")
    await hass.async_block_till_done()
    await day1_tracker.async_shutdown()

    # Next morning, battery has been disabled in config.
    freezer.move_to(datetime(2026, 8, 4, 8, 0, 0, tzinfo=UTC))
    day2_tracker = SavingsTracker(
        hass,
        entry,
        MeterSpec(
            grid_import=Meter(IMPORT, kind="energy"),
            grid_export=Meter(EXPORT, kind="energy"),
        ),
        soc_entity="sensor.batt_soc",
        capacity_kwh=10.0,
        prices=lambda _when: Prices(buy=2.0, sell=0.5),
        plan_forecast=lambda _now, _window: None,
        add_price_listener=lambda _listener: lambda: None,
        battery_enabled=False,
    )
    await day2_tracker.async_load()

    assert len(day2_tracker.history) == 1
    closed = day2_tracker.history[0]
    assert closed.day == "2026-08-03"
    # Reconciled 2.0 kWh -> 1.8 kWh: carry = 3.6, battery_savings = -0.4.
    assert closed.storage_carry == pytest.approx(3.6)
    assert closed.battery_savings == pytest.approx(-0.4)
    assert closed.total_savings == pytest.approx(-0.4)
    assert day2_tracker.ledger.battery_book_kwh == pytest.approx(1.8)
    assert day2_tracker.ledger.battery_book_value == pytest.approx(3.6)
