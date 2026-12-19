"""Tests for :class:`Meter`'s state-agnostic core.

``take_from``/``take_signed_from`` are the seam a historical replay of a
restart gap walks: the same reset-detection and unit-conversion rules that
drive the live ticker, fed a recorder sample instead of a live
``hass.states.get`` lookup. These tests exercise that seam directly, with
hand-built ``State`` objects, so the live behavior stays pinned as that
replay is built on top of it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from homeassistant.core import State
import pytest

from custom_components.emhass_companion.metering import (
    _RESTORE_MAX_GAP,
    Meter,
    MeterSpec,
    build_forecast_callable,
    read_meters,
)
from custom_components.emhass_companion.models import Plan, PlanRow, Series
from custom_components.emhass_companion.savings import Ledger

T0 = datetime(2026, 8, 3, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize("battery_enabled", [False, True])
def test_forecast_callable_applies_battery_configuration(battery_enabled):
    plan = Plan(
        generated_at=T0,
        schema_version="1.0",
        rows=[
            PlanRow(
                timestamp=T0,
                p_load=1000,
                p_pv=3000,
                p_grid=0,
                unit_load_cost=2,
                unit_prod_price=0.5,
            )
        ],
    )
    coordinator = SimpleNamespace(
        data=SimpleNamespace(plan=plan, buy_price=Series.empty(), sell_price=Series.empty()),
        config=SimpleNamespace(battery=SimpleNamespace(enabled=battery_enabled, capacity_wh=0)),
        soc_percent=None,
    )

    forecast = build_forecast_callable(coordinator)(T0, timedelta(hours=1))
    assert forecast is not None
    assert forecast.battery_enabled is battery_enabled
    assert forecast.battery_savings == (-0.5 if battery_enabled else 0.0)


def test_forecast_callable_uses_fleet_storage_inventory():
    plan = Plan(
        generated_at=T0,
        schema_version="1.0",
        rows=[
            PlanRow(
                timestamp=T0,
                p_load=1000,
                p_pv=3000,
                p_grid=0,
                unit_load_cost=2,
                unit_prod_price=0.5,
                soc=0.5,
            )
        ],
    )
    states = {
        "sensor.primary_soc": State("sensor.primary_soc", "50"),
        "sensor.extra_soc": State("sensor.extra_soc", "25"),
    }
    coordinator = SimpleNamespace(
        data=SimpleNamespace(plan=plan, buy_price=Series.empty(), sell_price=Series.empty()),
        config=SimpleNamespace(battery=SimpleNamespace(enabled=True, capacity_wh=10_000)),
        soc_percent=50,
        hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
    )

    forecast = build_forecast_callable(
        coordinator,
        storage_batteries=(("sensor.primary_soc", 10.0), ("sensor.extra_soc", 20.0)),
    )(T0, timedelta(hours=1))

    assert forecast is not None
    assert forecast.storage_carry == pytest.approx(10.0)


def test_forecast_callable_forwards_live_carry_price():
    plan = Plan(
        generated_at=T0,
        schema_version="1.0",
        rows=[
            PlanRow(
                timestamp=T0,
                p_load=4000,
                p_pv=0,
                p_grid=0,
                p_batt=4000,
                unit_load_cost=2.0,
                unit_prod_price=0.5,
                soc=0.0,
            ),
            PlanRow(
                timestamp=T0 + timedelta(hours=1),
                p_load=0,
                p_pv=2000,
                p_grid=0,
                p_batt=-2000,
                unit_load_cost=2.0,
                unit_prod_price=0.5,
                soc=0.2,
            ),
        ],
    )
    coordinator = SimpleNamespace(
        data=SimpleNamespace(plan=plan, buy_price=Series.empty(), sell_price=Series.empty()),
        config=SimpleNamespace(battery=SimpleNamespace(enabled=True, capacity_wh=10_000)),
        soc_percent=40,
    )

    forecast = build_forecast_callable(coordinator, carry_price=lambda: 2.0)(
        T0, timedelta(hours=2)
    )

    assert forecast is not None
    assert forecast.storage_carry == pytest.approx(-7.0)


def _energy_state(value: float, unit: str | None = "kWh") -> State:
    attrs = {"unit_of_measurement": unit} if unit else {}
    return State("sensor.meter", str(value), attrs)


def _power_state(value: float, unit: str | None = "W") -> State:
    attrs = {"unit_of_measurement": unit} if unit else {}
    return State("sensor.power", str(value), attrs)


# --- energy counters -----------------------------------------------------------


def test_first_energy_sample_only_baselines():
    meter = Meter("sensor.meter", kind="energy")
    assert meter.take_from(_energy_state(10.0), T0) == 0.0


def test_energy_diffs_against_the_previous_sample():
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(10.0), T0)
    moved = meter.take_from(_energy_state(12.5), T0 + timedelta(minutes=5))
    assert moved == pytest.approx(2.5)


def test_energy_reset_is_the_post_reset_reading():
    # total_increasing counters are allowed to reset (an inverter's daily
    # meter rolling over at local midnight is the common case).
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(10.0), T0)
    moved = meter.take_from(_energy_state(1.2), T0 + timedelta(minutes=5))
    assert moved == pytest.approx(1.2)


@pytest.mark.parametrize("unit,scale", [("kWh", 1), ("Wh", 1000), ("MWh", 0.001)])
def test_energy_correction_retains_high_water_until_recovery(unit, scale):
    meter = Meter("sensor.meter", kind="energy")
    readings = [19.438, 19.433, 19.431, 19.435, 19.438, 19.446, 19.463]
    moved = [
        meter.take_from(_energy_state(reading * scale, unit), T0 + timedelta(seconds=index))
        for index, reading in enumerate(readings)
    ]
    assert moved == pytest.approx([0, 0, 0, 0, 0, 0.008, 0.017])
    assert sum(moved) == pytest.approx(0.025)


@pytest.mark.parametrize("reading,expected", [(9.0, 0), (8.999, 8.999), (0, 0)])
def test_energy_reset_threshold_and_zero_rebase(reading, expected):
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(10), T0)
    assert meter.take_from(_energy_state(reading), T0 + timedelta(seconds=1)) == pytest.approx(
        expected
    )
    baseline = 10 if reading == 9 else reading
    assert meter.as_dict()["last_value"] == pytest.approx(baseline)
    assert meter.take_from(_energy_state(10.1), T0 + timedelta(seconds=2)) == pytest.approx(
        10.1 - baseline
    )


def test_energy_correction_then_real_reset_starts_a_new_cycle():
    meter = Meter("sensor.meter", kind="energy")
    readings = [19.438, 19.433, 0.002, 0.007]
    moved = [
        meter.take_from(_energy_state(reading), T0 + timedelta(seconds=index))
        for index, reading in enumerate(readings)
    ]
    assert moved == pytest.approx([0, 0, 0.002, 0.005])


@pytest.mark.parametrize("invalid", [-1, float("nan"), float("inf")])
def test_invalid_energy_does_not_lower_high_water_or_advance_time(invalid):
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(19.438), T0)
    assert meter.take_from(_energy_state(invalid), T0 + timedelta(seconds=1)) == 0
    assert meter.last_time == T0
    assert meter.take_from(_energy_state(19.446), T0 + timedelta(seconds=2)) == pytest.approx(0.008)


def test_energy_correction_baseline_survives_serialization_restore_and_seed():
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(19.438), T0)
    meter.take_from(_energy_state(19.433), T0 + timedelta(seconds=1))
    stored = meter.as_dict()
    assert stored["last_value"] == 19.438
    restored = Meter("sensor.meter", kind="energy")
    assert restored.restore(_FakeHass(), stored, now=T0 + timedelta(seconds=2)) == 0
    seeded = Meter.seeded(
        "sensor.meter", kind="energy", last_value=stored["last_value"], last_time=meter.last_time
    )
    for resumed in (restored, seeded):
        assert resumed.take_from(_energy_state(19.435), T0 + timedelta(seconds=3)) == 0
        assert resumed.take_from(_energy_state(19.446), T0 + timedelta(seconds=4)) == pytest.approx(
            0.008
        )


@pytest.mark.parametrize("during_gap", [19.433, 19.435])
def test_long_gap_restore_retains_an_unrecovered_correction(during_gap):
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(19.438), T0)
    meter.take_from(_energy_state(19.433), T0 + timedelta(seconds=1))
    now = T0 + _RESTORE_MAX_GAP + timedelta(minutes=1)
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: _energy_state(during_gap)))
    restored = Meter("sensor.meter", kind="energy")
    assert restored.restore(hass, meter.as_dict(), now=now) == 0
    assert restored.as_dict()["last_value"] == 19.438
    assert restored.last_time == now
    assert restored.take_from(_energy_state(19.446), now + timedelta(seconds=1)) == pytest.approx(
        0.008
    )


def test_unavailable_energy_reading_holds_the_baseline():
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(10.0), T0)
    moved = meter.take_from(None, T0 + timedelta(minutes=5))
    assert moved == 0.0
    # The next good sample picks up everything that flowed in between --
    # last_time never advanced, so this is still a diff from 10.0.
    moved = meter.take_from(_energy_state(13.0), T0 + timedelta(minutes=10))
    assert moved == pytest.approx(3.0)


def test_energy_unit_conversion_from_watt_hours():
    meter = Meter("sensor.meter", kind="energy")
    meter.take_from(_energy_state(1000.0, unit="Wh"), T0)
    moved = meter.take_from(_energy_state(1500.0, unit="Wh"), T0 + timedelta(minutes=5))
    assert moved == pytest.approx(0.5)


def test_energy_invert_flips_the_sign():
    meter = Meter("sensor.meter", kind="energy", invert=True)
    meter.take_from(_energy_state(10.0), T0)
    moved = meter.take_from(_energy_state(12.5), T0 + timedelta(minutes=5))
    assert moved == pytest.approx(-2.5)


# --- power sensors ---------------------------------------------------------------


def test_first_power_sample_only_baselines():
    meter = Meter("sensor.power", kind="power")
    assert meter.take_from(_power_state(1000.0), T0) == 0.0


def test_power_integrates_the_held_previous_reading_over_elapsed_time():
    meter = Meter("sensor.power", kind="power")
    meter.take_from(_power_state(2000.0), T0)  # 2 kW held
    moved = meter.take_from(_power_state(1000.0), T0 + timedelta(minutes=6))
    assert moved == pytest.approx(0.2)  # 2 kW for 6 minutes (0.1 h)


def test_power_refuses_to_integrate_across_a_long_gap():
    meter = Meter("sensor.power", kind="power")
    meter.take_from(_power_state(2000.0), T0)
    moved = meter.take_from(_power_state(1000.0), T0 + _RESTORE_MAX_GAP + timedelta(minutes=1))
    assert moved == 0.0


# --- take_signed_from --------------------------------------------------------------


def test_take_signed_splits_into_positive_and_negative():
    # take_signed is for a single signed power sensor (a battery's, say) --
    # not an "energy" counter, where a falling reading means a reset rather
    # than a real negative flow.
    meter = Meter("sensor.power", kind="power")
    meter.take_from(_power_state(-2000.0), T0)  # baseline, holding -2 kW (charging)
    positive, negative = meter.take_signed_from(_power_state(1000.0), T0 + timedelta(minutes=6))
    assert positive == 0.0
    assert negative == pytest.approx(0.2)  # 2 kW charge for 6 minutes (0.1 h)


# --- replaying a sequence of historical states ------------------------------------


def test_a_reset_mid_sequence_is_caught_at_the_right_step():
    """The exact mechanic a gap replay depends on: walking several historical
    samples pairwise must catch a reset wherever it actually happened, not
    just when comparing the sequence's first and last values."""
    meter = Meter("sensor.meter", kind="energy")
    samples = [
        (_energy_state(8.0), T0),
        (_energy_state(9.5), T0 + timedelta(minutes=5)),  # +1.5
        (_energy_state(0.4), T0 + timedelta(minutes=10)),  # reset -> +0.4
        (_energy_state(2.0), T0 + timedelta(minutes=15)),  # +1.6
    ]
    moved = [meter.take_from(state, when) for state, when in samples]
    assert moved == [0.0, pytest.approx(1.5), pytest.approx(0.4), pytest.approx(1.6)]


# --- seeded ------------------------------------------------------------------------


def test_seeded_meter_resumes_instead_of_baselining():
    meter = Meter.seeded("sensor.meter", kind="energy", last_value=10.0, last_time=T0)
    moved = meter.take_from(_energy_state(12.0), T0 + timedelta(minutes=5))
    assert moved == pytest.approx(2.0)


def test_seeded_meter_with_no_reading_still_baselines_blind():
    meter = Meter.seeded("sensor.meter", kind="energy", last_value=None, last_time=None)
    assert meter.take_from(_energy_state(5.0), T0) == 0.0


# --- pending_gap ---------------------------------------------------------------


def test_pending_gap_is_none_for_a_mismatched_entity_or_kind():
    meter = Meter("sensor.meter", kind="energy")
    data = {
        "entity_id": "sensor.other",
        "kind": "energy",
        "last_value": 1.0,
        "last_time": T0.isoformat(),
    }
    assert meter.pending_gap(data, now=T0 + timedelta(hours=1)) is None

    data = {
        "entity_id": "sensor.meter",
        "kind": "power",
        "last_value": 1.0,
        "last_time": T0.isoformat(),
    }
    assert meter.pending_gap(data, now=T0 + timedelta(hours=1)) is None


def test_pending_gap_is_none_under_the_threshold():
    meter = Meter("sensor.meter", kind="energy")
    data = {
        "entity_id": "sensor.meter",
        "kind": "energy",
        "last_value": 1.0,
        "last_time": T0.isoformat(),
    }
    now = T0 + _RESTORE_MAX_GAP - timedelta(seconds=1)
    assert meter.pending_gap(data, now=now) is None


def test_pending_gap_returns_the_stored_time_once_over_the_threshold():
    meter = Meter("sensor.meter", kind="energy")
    data = {
        "entity_id": "sensor.meter",
        "kind": "energy",
        "last_value": 1.0,
        "last_time": T0.isoformat(),
    }
    now = T0 + _RESTORE_MAX_GAP + timedelta(seconds=1)
    assert meter.pending_gap(data, now=now) == T0


@pytest.mark.parametrize(
    ("last_time", "now_offset", "expect_gap"),
    [
        (T0.isoformat(), _RESTORE_MAX_GAP - timedelta(minutes=1), False),
        (T0.isoformat(), _RESTORE_MAX_GAP + timedelta(minutes=1), True),
    ],
)
def test_restore_agrees_with_pending_gap(last_time, now_offset, expect_gap):
    """restore() and pending_gap() must never disagree about which branch a
    given stored reading falls into -- replay's bookkeeping (step 3) trusts
    pending_gap() to know exactly which meters restore() is about to disown.
    """
    data = {
        "entity_id": "sensor.meter",
        "kind": "energy",
        "last_value": 1.0,
        "last_time": last_time,
    }
    now = T0 + now_offset

    probe = Meter("sensor.meter", kind="energy")
    took_gap_branch = probe.pending_gap(data, now=now) is not None
    assert took_gap_branch == expect_gap

    live = Meter("sensor.meter", kind="energy")
    live.restore(_FakeHass(), data, now=now)
    # The gap branch always nulls the baseline; the short-gap branch always
    # re-adopts the stored reading -- so the post-restore baseline state is
    # an independent witness that restore() took the same branch pending_gap
    # predicted.
    assert (live._last_value is None) == expect_gap


class _FakeHass:
    """A stand-in for HomeAssistant.states.get, used only by restore()'s
    energy-kind write-off branch when the gap is over threshold."""

    class states:  # mirrors hass.states' shape
        @staticmethod
        def get(entity_id: str) -> State | None:
            return None


# --- read_meters ---------------------------------------------------------------


def _states(mapping: dict[str, State]):
    return lambda entity_id: mapping.get(entity_id)


def test_read_meters_takes_every_configured_meter_once():
    meters = MeterSpec(
        grid_import=Meter("sensor.grid_import", kind="energy"),
        grid_export=Meter("sensor.grid_export", kind="energy"),
        pv=Meter("sensor.pv", kind="energy"),
        battery_charge=Meter("sensor.battery_charge", kind="energy"),
        battery_discharge=Meter("sensor.battery_discharge", kind="energy"),
    )
    # Baseline every meter first (its own first sample never counts).
    read_meters(
        meters,
        T0,
        _states(
            {
                "sensor.grid_import": _energy_state(10.0),
                "sensor.grid_export": _energy_state(1.0),
                "sensor.pv": _energy_state(5.0),
                "sensor.battery_charge": _energy_state(2.0),
                "sensor.battery_discharge": _energy_state(3.0),
            }
        ),
    )
    energy = read_meters(
        meters,
        T0 + timedelta(minutes=5),
        _states(
            {
                "sensor.grid_import": _energy_state(11.5),
                "sensor.grid_export": _energy_state(1.2),
                "sensor.pv": _energy_state(6.0),
                "sensor.battery_charge": _energy_state(2.4),
                "sensor.battery_discharge": _energy_state(3.9),
            }
        ),
    )
    assert energy.imported == pytest.approx(1.5)
    assert energy.exported == pytest.approx(0.2)
    assert energy.pv == pytest.approx(1.0)
    assert energy.battery_charge == pytest.approx(0.4)
    assert energy.battery_discharge == pytest.approx(0.9)
    assert energy.house_load is None  # unconfigured -> derived downstream, not measured here


def test_read_meters_sums_extra_fleet_batteries_into_the_totals():
    meters = MeterSpec(
        grid_import=Meter("sensor.grid_import", kind="energy"),
        grid_export=Meter("sensor.grid_export", kind="energy"),
        battery_power=Meter("sensor.battery_0", kind="power"),
        extra_battery_power={"b1": Meter("sensor.battery_1", kind="power", invert=True)},
    )

    def readings(first: float, second: float):
        return _states(
            {
                "sensor.grid_import": _energy_state(10.0),
                "sensor.grid_export": _energy_state(1.0),
                "sensor.battery_0": _power_state(first),
                "sensor.battery_1": _power_state(second),
            }
        )

    read_meters(meters, T0, readings(-2000.0, 1000.0))
    energy = read_meters(meters, T0 + timedelta(minutes=6), readings(0.0, 0.0))
    # Battery 0 charges 2 kW; battery 1 reports +1 kW but is inverted, so it
    # charges too. Both are gross flows, not netted against each other.
    assert energy.battery_charge == pytest.approx(0.3)
    assert energy.battery_discharge == 0.0
    assert meters.has_battery
    assert "battery_power_b1" in meters.describe()
    assert energy.by_battery == {
        "battery_0": pytest.approx((0.2, 0.0)),
        "b1": pytest.approx((0.1, 0.0)),
    }

    ledger = Ledger()
    ledger.record(energy, None)
    restored = Ledger.from_dict(ledger.as_dict())
    assert restored.battery_kwh["b1"] == pytest.approx([0.1, 0.0])
    assert sum(own[0] for own in restored.battery_kwh.values()) == pytest.approx(
        restored.battery_charge_kwh
    )


def test_read_meters_splits_a_single_signed_battery_power_sensor():
    meters = MeterSpec(
        grid_import=Meter("sensor.grid_import", kind="energy"),
        grid_export=Meter("sensor.grid_export", kind="energy"),
        battery_power=Meter("sensor.battery_power", kind="power"),
        house_load=Meter("sensor.house_load", kind="power"),
    )
    read_meters(
        meters,
        T0,
        _states(
            {
                "sensor.grid_import": _energy_state(10.0),
                "sensor.grid_export": _energy_state(1.0),
                "sensor.battery_power": _power_state(-2000.0),  # charging
                "sensor.house_load": _power_state(500.0),
            }
        ),
    )
    energy = read_meters(
        meters,
        T0 + timedelta(minutes=6),
        _states(
            {
                "sensor.grid_import": _energy_state(10.0),
                "sensor.grid_export": _energy_state(1.0),
                "sensor.battery_power": _power_state(0.0),
                "sensor.house_load": _power_state(500.0),
            }
        ),
    )
    # -2 kW held for 6 minutes (0.1 h) -> 0.2 kWh, all charge, no discharge.
    assert energy.battery_charge == pytest.approx(0.2)
    assert energy.battery_discharge == 0.0
    # 0.5 kW held for 6 minutes -> 0.05 kWh, measured directly this time.
    assert energy.house_load == pytest.approx(0.05)


@pytest.mark.parametrize("raw", ["nan", "inf"])
def test_a_non_finite_energy_reading_holds_the_baseline(raw: str):
    meter = Meter("sensor.e", kind="energy")
    meter.take_from(_energy_state(10.0), T0)
    assert meter.take_from(State("sensor.e", raw, {"unit_of_measurement": "kWh"}), T0) == 0.0
    assert meter.take_from(_energy_state(10.5), T0) == pytest.approx(0.5)


def test_power_glitch_spike_is_rejected_without_poisoning_next_interval():
    meter = Meter("sensor.power", kind="power")
    assert meter.take_from(_power_state(2000.0), T0) == 0.0
    # 6 minutes at 2 kW = 0.2 kWh; the 65535 W (65.535 kW) Modbus sentinel is
    # rejected so it is never stored as the next interval's held power.
    assert meter.take_from(_power_state(65535.0), T0 + timedelta(minutes=6)) == pytest.approx(0.2)
    assert meter.as_dict()["last_value"] is None
    # Recovery re-baselines cleanly rather than integrating 65.535 kW.
    assert meter.take_from(_power_state(2000.0), T0 + timedelta(minutes=12)) == 0.0
    assert meter.take_from(_power_state(2000.0), T0 + timedelta(minutes=18)) == pytest.approx(0.2)


def test_energy_glitch_spike_is_rejected_without_advancing_baseline():
    meter = Meter("sensor.energy", kind="energy")
    assert meter.take_from(_energy_state(100.0), T0) == 0.0
    # Implausible 4900 kWh jump in 1 minute is rejected without raising the
    # baseline, so the recovery to 100.5 kWh is not mistaken for a counter reset.
    assert meter.take_from(_energy_state(5000.0), T0 + timedelta(minutes=1)) == 0.0
    assert meter.as_dict()["last_value"] == pytest.approx(100.0)
    assert meter.take_from(_energy_state(100.5), T0 + timedelta(minutes=2)) == pytest.approx(0.5)


def test_energy_plausible_long_span_jump_is_accepted():
    meter = Meter("sensor.energy", kind="energy")
    assert meter.take_from(_energy_state(100.0), T0) == 0.0
    # 30 kWh over 1 hour is within the 60 kW residential cap.
    assert meter.take_from(_energy_state(130.0), T0 + timedelta(hours=1)) == pytest.approx(30.0)


def test_held_energy_spike_stays_rejected_and_unchanged_polls_do_not_block_batch_update():
    meter = Meter("sensor.energy", kind="energy")
    assert meter.take_from(_energy_state(100.0), T0) == 0.0
    spike = State("sensor.energy", "120.0", {"unit_of_measurement": "kWh"}, last_updated=T0)
    # 20 kWh in 1 minute is rejected.
    assert meter.take_from(spike, T0 + timedelta(minutes=1)) == 0.0
    # Holding the exact same spike state for 30 minutes must NOT make it pass later.
    assert meter.take_from(spike, T0 + timedelta(minutes=31)) == 0.0
    assert meter.as_dict()["last_value"] == pytest.approx(100.0)

    # Unchanged polls every minute must NOT reset the change-time clock used to
    # validate a legitimate 1-hour 20 kWh batched counter update.
    meter2 = Meter("sensor.energy2", kind="energy")
    unchanged = State("sensor.energy2", "100.0", {"unit_of_measurement": "kWh"}, last_updated=T0)
    assert meter2.take_from(unchanged, T0) == 0.0
    for minute in range(1, 60):
        assert meter2.take_from(unchanged, T0 + timedelta(minutes=minute)) == 0.0
    batched = State(
        "sensor.energy2",
        "120.0",
        {"unit_of_measurement": "kWh"},
        last_updated=T0 + timedelta(hours=1),
    )
    assert meter2.take_from(batched, T0 + timedelta(hours=1)) == pytest.approx(20.0)
