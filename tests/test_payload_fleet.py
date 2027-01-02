"""Payload tests for multi-inverter (fleet) sites: per-inverter PV forecasts."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from custom_components.emhass_companion import payload as payload_module
from custom_components.emhass_companion.battery_reserve import BatteryReserve
from custom_components.emhass_companion.const import ACTION_DAYAHEAD, ACTION_MPC
from custom_components.emhass_companion.fleet import (
    PER_BATTERY_LIST_KEYS,
    PER_BATTERY_WEIGHT_KEYS,
    PV_PROFILE_EMHASS_NATIVE,
    Battery,
    ForecastSource,
    Inverter,
    PVArray,
    Topology,
    build_topology,
    derive_emhass_topology,
    split_end_soc,
)
from custom_components.emhass_companion.infeasibility import diagnose
from custom_components.emhass_companion.models import (
    BatteryConfig,
    DeferrableLoad,
    GridConfig,
    HybridInverterConfig,
    Point,
    Series,
)
from custom_components.emhass_companion.payload import (
    PayloadError,
    PayloadInputs,
    _validate_fleet_request,
    build_payload,
)

START = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
STEP = timedelta(minutes=30)
STEPS = 48
PV_PROFILE = "pv/entity"
_NO_GRID_CHARGE = BatteryConfig(
    enabled=True,
    capacity_wh=10000.0,
    charge_power_max_w=3000.0,
    discharge_power_max_w=3000.0,
    no_charge_from_grid=True,
)


def _series(values: list[float], *, start: datetime = START) -> Series:
    return Series(Point(start + STEP * i, value) for i, value in enumerate(values))


def _battery(battery_id: str, inverter_id: str, **overrides) -> Battery:
    values = {
        "id": battery_id,
        "inverter_id": inverter_id,
        "capacity_wh": 10000.0,
        "charge_power_max_w": 3000.0,
        "discharge_power_max_w": 3000.0,
    }
    return Battery(**{**values, **overrides})


def _array(array_id: str, inverter_id: str, **kwargs) -> PVArray:
    return PVArray(
        id=array_id,
        inverter_id=inverter_id,
        forecast=ForecastSource(profile=PV_PROFILE),
        **kwargs,
    )


def _tester_topology() -> Topology:
    """Shape EMHASS 0.19 accepted for the #33 tester: 3 inverters, batteries on 0 and 1.

    Shows the accepted shape only: the AC limits are the tester's, and the
    efficiencies and battery values are Companion defaults. None of it is a
    default a user gets, and the tester's own tuning is not used.
    """
    return Topology(
        inverters=(
            Inverter.new_ac_coupled(
                id="inverter_0", name="Growatt 1", ac_output_max_w=3000, ac_input_max_w=3000
            ),
            Inverter.new_ac_coupled(
                id="inverter_1", name="Growatt 2", ac_output_max_w=3000, ac_input_max_w=3000
            ),
            Inverter(id="inverter_2", name="Solis", ac_output_max_w=5000),
        ),
        batteries=(_battery("battery_0", "inverter_0"), _battery("battery_1", "inverter_1")),
        pv_arrays=(_array("pv_array_0", "inverter_2", name="Solis"),),
    )


def _inputs(topology: Topology | None, **overrides) -> PayloadInputs:
    values = {
        "action": ACTION_MPC,
        "now": START,
        "time_step_minutes": 30,
        "horizon_steps": STEPS,
        "battery": BatteryConfig(
            enabled=True,
            capacity_wh=10000.0,
            charge_power_max_w=3000.0,
            discharge_power_max_w=3000.0,
        ),
        "grid": GridConfig(import_max_w=11000.0, export_max_w=11000.0),
        "hybrid_inverter": HybridInverterConfig(enabled=False),
        "topology": topology,
        "pv": _series([1234.6] * STEPS),
        "load": _series([500.0] * STEPS),
        "soc_init": 0.5,
        "backend_version": "0.19.0",
    }
    values.update(overrides)
    if topology is not None and "battery_soc" not in overrides:
        values["battery_soc"] = {battery.id: 0.5 for battery in topology.batteries}
    return PayloadInputs(**values)


def test_tester_topology_sends_per_inverter_lists_and_nested_pv():
    result = build_payload(_inputs(_tester_topology()))
    payload = result.payload

    assert payload["number_of_inverters"] == 3
    assert payload["number_of_batteries"] == 2
    assert payload["battery_inverter_index"] == [0, 1]
    assert payload["pv_plant_inverter_index"] == [2]
    assert payload["inverter_ac_output_max"] == [3000, 3000, 5000]
    assert payload["inverter_ac_input_max"] == [3000, 3000, 0]
    assert payload["inverter_efficiency_dc_ac"] == [0.95, 0.95, 0.97]
    assert payload["inverter_efficiency_ac_dc"] == [0.95, 0.95, 0.97]
    assert payload["set_use_pv"] is True
    assert payload["set_use_battery"] is True

    forecast = payload["pv_power_forecast"]
    assert [len(entry) for entry in forecast] == [0, 0, STEPS]
    assert forecast[0] == [] and forecast[1] == []
    assert forecast[2] == {(START + STEP * i).isoformat(): 1235 for i in range(STEPS)}
    assert not any("battery 0's values" in warning for warning in result.warnings)


def test_pv_array_may_sit_on_a_battery_inverter_with_the_others_empty():
    topology = Topology(
        inverters=(
            Inverter(id="inverter_0", name="Hybrid", ac_output_max_w=5000),
            Inverter.new_ac_coupled(
                id="inverter_1", name="Growatt", ac_output_max_w=3000, ac_input_max_w=3000
            ),
        ),
        batteries=(_battery("battery_0", "inverter_0"), _battery("battery_1", "inverter_1")),
        pv_arrays=(_array("pv_array_0", "inverter_0"),),
    )
    payload = build_payload(_inputs(topology)).payload

    assert payload["inverter_ac_input_max"] == [5000, 3000]
    assert isinstance(payload["pv_power_forecast"][0], dict)
    assert payload["pv_power_forecast"][1] == []


def test_arrays_on_one_inverter_are_summed_and_only_array_zero_gets_snow():
    topology = Topology(
        inverters=(
            Inverter(id="inverter_0", name="Hybrid", ac_output_max_w=6000),
            Inverter(id="inverter_1", name="Solar", ac_output_max_w=4000),
        ),
        batteries=(_battery("battery_0", "inverter_0"),),
        pv_arrays=(
            _array("pv_array_0", "inverter_1"),
            _array("pv_array_1", "inverter_1"),
            _array("pv_array_2", "inverter_0"),
        ),
    )
    other_start = START + STEP * 2
    result = build_payload(
        _inputs(
            topology,
            pv=_series([1000.0] * STEPS),
            pv_array_series={
                "pv_array_1": _series([300.0] * STEPS, start=other_start),
                "pv_array_2": _series([700.0] * STEPS),
            },
            pv_snow_factor=0.5,
            pv_live_w=2000.0,
        )
    )
    payload = result.payload

    assert payload["pv_plant_inverter_index"] == [1, 1, 0]
    nested = payload["pv_power_forecast"]
    assert nested[0] == {(START + STEP * i).isoformat(): 700 for i in range(STEPS)}
    # Array 0 is snowed to 500 W; array 1 starts two steps later and is left alone.
    assert nested[1][START.isoformat()] == 500
    assert nested[1][other_start.isoformat()] == 800
    # The live reading is the whole site's PV, so it is not blended into one array.
    assert any("live PV reading is not blended" in warning for warning in result.warnings)


def test_live_pv_is_blended_when_the_site_has_a_single_array():
    nested = build_payload(
        _inputs(_tester_topology(), pv=_series([1000.0] * STEPS), pv_live_w=2000.0)
    ).payload["pv_power_forecast"]

    assert nested[2][START.isoformat()] == 1500
    assert nested[2][(START + STEP).isoformat()] == 1000


def test_live_pv_is_blended_when_the_single_array_belongs_to_a_subentry():
    topology = Topology(
        inverters=(
            Inverter.new_ac_coupled(
                id="inverter_0", name="Battery", ac_output_max_w=3000, ac_input_max_w=3000
            ),
            Inverter(id="inverter_sub", name="Solar", ac_output_max_w=4000),
        ),
        batteries=(_battery("battery_0", "inverter_0"),),
        pv_arrays=(_array("pv_array_sub", "inverter_sub"),),
    )

    nested = build_payload(
        _inputs(
            topology,
            pv=None,
            pv_array_series={"pv_array_sub": _series([1000.0] * STEPS)},
            pv_live_w=2000.0,
        )
    ).payload["pv_power_forecast"]

    assert nested[1][START.isoformat()] == 1500
    assert nested[1][(START + STEP).isoformat()] == 1000


def test_diagnosis_reads_a_fleet_payload_as_one_bus():
    payload = build_payload(_inputs(_tester_topology())).payload

    # Must not raise on the list-valued limits or read the per-inverter list as steps.
    findings = diagnose(payload, now=START)
    assert not any(finding.code == "array_length" for finding in findings)


def test_ac_forecast_is_divided_by_the_inverters_dc_ac_efficiency():
    topology = Topology(
        inverters=(
            Inverter.new_ac_coupled(
                id="inverter_0", name="Battery", ac_output_max_w=3000, ac_input_max_w=3000
            ),
            Inverter(id="inverter_1", name="Solar", ac_output_max_w=4000, efficiency_dc_ac=0.8),
        ),
        batteries=(_battery("battery_0", "inverter_0"),),
        pv_arrays=(_array("pv_array_0", "inverter_1", forecast_is_ac=True),),
    )
    payload = build_payload(_inputs(topology, pv=_series([800.0] * STEPS))).payload

    assert set(payload["pv_power_forecast"][1].values()) == {1000}


def test_day_ahead_fleet_payload_has_the_same_shape():
    payload = build_payload(_inputs(_tester_topology(), action=ACTION_DAYAHEAD)).payload

    assert payload["number_of_inverters"] == 3
    assert payload["pv_power_forecast"][:2] == [[], []]


@pytest.mark.parametrize("version", ["0.18.11", None])
def test_fleet_payload_requires_emhass_0_19(version):
    with pytest.raises(PayloadError, match=r"EMHASS 0\.19\.0"):
        build_payload(_inputs(_tester_topology(), backend_version=version))


def test_fleet_refuses_the_emhass_native_pv_profile():
    topology = _tester_topology()
    topology = replace(
        topology,
        pv_arrays=(
            replace(
                topology.pv_arrays[0], forecast=ForecastSource(profile=PV_PROFILE_EMHASS_NATIVE)
            ),
        ),
    )
    with pytest.raises(PayloadError, match="emhass_native"):
        build_payload(_inputs(topology))


def test_fleet_refuses_a_pv_array_without_a_forecast():
    with pytest.raises(PayloadError, match="forecast for every PV array"):
        build_payload(_inputs(_tester_topology(), pv=None))


def test_fleet_refuses_an_inverter_without_an_ac_limit():
    topology = _tester_topology()
    topology = replace(
        topology, inverters=(*topology.inverters[:2], Inverter(id="inverter_2", name="Solis"))
    )
    with pytest.raises(PayloadError, match="AC output limit"):
        build_payload(_inputs(topology))


def test_fleet_refuses_a_site_without_pv():
    topology = Topology(
        inverters=(
            Inverter.new_ac_coupled(id="inverter_0", name="A", ac_output_max_w=3000),
            Inverter.new_ac_coupled(id="inverter_1", name="B", ac_output_max_w=3000),
        ),
        batteries=(_battery("battery_0", "inverter_0"), _battery("battery_1", "inverter_1")),
    )
    with pytest.raises(PayloadError, match="at least one battery and one PV array"):
        build_payload(_inputs(topology))


def test_fleet_respects_the_emhass_load_step_budget():
    topology = Topology(
        inverters=tuple(
            Inverter(id=f"inverter_{i}", name=f"Inverter {i}", ac_output_max_w=3000)
            for i in range(4)
        ),
        batteries=tuple(_battery(f"battery_{i}", f"inverter_{i}") for i in range(3)),
        pv_arrays=(_array("pv_array_0", "inverter_3"),),
    )
    with pytest.raises(PayloadError, match="at most 100000"):
        build_payload(_inputs(topology, horizon_steps=40000))


def test_single_inverter_topology_keeps_the_legacy_payload():
    options = {
        "battery": {"enabled": True, "capacity_wh": 10000},
        "pv": {"profile": PV_PROFILE},
    }
    topology = build_topology(options)
    assert len(topology.inverters) == 1

    with_topology = build_payload(_inputs(topology)).payload
    without = build_payload(_inputs(None)).payload

    assert with_topology == without
    assert "number_of_inverters" not in with_topology
    assert isinstance(with_topology["pv_power_forecast"], dict)


def test_several_batteries_on_one_inverter_are_refused_for_now():
    topology = Topology(
        inverters=(Inverter(id="inverter_0", name="Hybrid", ac_output_max_w=6000),),
        batteries=(_battery("battery_0", "inverter_0"), _battery("battery_1", "inverter_0")),
        pv_arrays=(_array("pv_array_0", "inverter_0"),),
    )
    with pytest.raises(PayloadError, match="one inverter"):
        build_payload(_inputs(topology))


def _with_batteries(*batteries: Battery) -> Topology:
    topology = _tester_topology()
    return replace(topology, batteries=batteries)


def test_every_battery_key_is_a_full_length_list_even_when_batteries_are_equal():
    payload = build_payload(_inputs(_tester_topology(), backend_version="0.22.0")).payload

    for key in PER_BATTERY_LIST_KEYS:
        assert isinstance(payload[key], list), key
        assert len(payload[key]) == 2, key
        assert payload[key][0] == payload[key][1], key
    for key in PER_BATTERY_WEIGHT_KEYS:
        assert payload[key] == [payload[key][0]] * 2, key
    assert payload["battery_charge_efficiency"] == [0.95, 0.95]
    assert payload["battery_nominal_energy_capacity"] == [10000.0, 10000.0]


def test_unequal_batteries_send_their_own_values_in_order():
    first = Battery.from_legacy(
        BatteryConfig(
            enabled=True,
            capacity_wh=10000.0,
            charge_power_max_w=3000.0,
            discharge_power_max_w=2500.0,
            soc_min=0.1,
            soc_max=0.9,
            soc_target=0.3,
            charge_efficiency=0.92,
            discharge_efficiency=0.93,
            weight_battery_discharge=0.05,
            stress_cost=0.4,
            soc_surplus_threshold=0.8,
            soc_surplus_cost=0.2,
        )
    )
    second = Battery.with_defaults(
        id="battery_1",
        inverter_id="inverter_1",
        capacity_wh=5000.0,
        charge_power_max_w=2000.0,
        discharge_power_max_w=2000.0,
        soc_max=0.8,
        weight_battery_charge=0.01,
        defaults_from=first,
    )
    payload = build_payload(_inputs(_with_batteries(first, second))).payload

    assert payload["battery_nominal_energy_capacity"] == [10000.0, 5000.0]
    assert payload["battery_charge_power_max"] == [3000.0, 2000.0]
    assert payload["battery_discharge_power_max"] == [2500.0, 2000.0]
    assert payload["battery_maximum_state_of_charge"] == [0.9, 0.8]
    # Omitted tuning on battery 1 comes from battery 0.
    assert payload["battery_minimum_state_of_charge"] == [0.1, 0.1]
    assert payload["battery_target_state_of_charge"] == [0.3, 0.3]
    assert payload["battery_charge_efficiency"] == [0.92, 0.92]
    assert payload["battery_discharge_efficiency"] == [0.93, 0.93]
    assert payload["battery_stress_cost"] == [0.4, 0.4]
    assert payload["battery_soc_surplus_threshold"] == [0.8, 0.8]
    assert payload["battery_soc_surplus_cost"] == [0.2, 0.2]
    assert payload["weight_battery_charge"] == [0.0, 0.01]
    assert payload["weight_battery_discharge"] == [0.05, 0.05]


def test_ac_coupled_inverters_and_batteries_default_below_unity():
    payload = build_payload(_inputs(_tester_topology())).payload

    assert payload["inverter_efficiency_dc_ac"][:2] == [0.95, 0.95]
    assert payload["inverter_efficiency_ac_dc"][:2] == [0.95, 0.95]
    assert 1.0 not in payload["battery_charge_efficiency"] + payload["battery_discharge_efficiency"]


def test_the_soc_final_reward_factor_stays_one_plant_wide_scalar():
    topology = _tester_topology()
    first = replace(topology.batteries[0], soc_final_reward_factor=0.3)
    second = replace(topology.batteries[1], soc_final_reward_factor=0.9)
    inputs = _inputs(
        replace(topology, batteries=(first, second)),
        battery=BatteryConfig(enabled=True, soc_final_reward_factor=0.3),
        send_soc_final_reward=True,
    )
    payload = build_payload(inputs).payload

    assert payload["battery_soc_final_reward_factor"] == 0.3


def test_differing_derating_tables_are_not_sent_and_say_so():
    topology = _tester_topology()
    first = replace(topology.batteries[0], charge_power_derating=((0.8, 0.5),))
    inputs = _inputs(
        replace(topology, batteries=(first, topology.batteries[1])), send_charge_power_derating=True
    )
    result = build_payload(inputs)

    assert result.payload["battery_charge_power_derating"] == []
    assert any("derating differs" in warning for warning in result.warnings)


def test_a_profile_override_of_a_battery_key_is_ignored_with_a_warning():
    result = build_payload(_inputs(_tester_topology(), extra_settings={"battery_stress_cost": 9.0}))

    assert result.payload["battery_stress_cost"] == [0.0, 0.0]
    assert any("battery_stress_cost" in warning for warning in result.warnings)


def test_soc_lists_follow_battery_order_with_the_end_target_split_by_capacity():
    topology = _with_batteries(
        _battery("battery_0", "inverter_0", capacity_wh=10000.0),
        _battery("battery_1", "inverter_1", capacity_wh=30000.0, soc_max=0.4),
    )
    payload = build_payload(
        _inputs(
            topology,
            soc_init=0.5,
            soc_final=0.5,
            battery_soc={"battery_0": 0.2, "battery_1": 0.6},
        )
    ).payload

    assert payload["soc_init"] == [0.2, 0.6]
    # Battery 1 cannot end above 40%, so battery 0 carries the rest of the 50%.
    assert payload["soc_final"] == [0.8, 0.4]
    capacities = payload["battery_nominal_energy_capacity"]
    held = sum(cap * soc for cap, soc in zip(capacities, payload["soc_final"], strict=True))
    assert held / sum(capacities) == pytest.approx(0.5)


def test_without_an_end_target_each_battery_ends_where_it_started():
    payload = build_payload(
        _inputs(_tester_topology(), battery_soc={"battery_0": 0.3, "battery_1": 0.7})
    ).payload

    assert payload["soc_init"] == payload["soc_final"] == [0.3, 0.7]


def test_a_battery_without_a_soc_reading_refuses_the_run():
    with pytest.raises(PayloadError, match=r"No SOC reading for battery_1"):
        build_payload(_inputs(_tester_topology(), soc_final=0.5, battery_soc={"battery_0": 0.3}))


def test_a_battery_without_a_soc_sensor_is_named_as_such():
    with pytest.raises(PayloadError, match=r"battery_0 \(no SOC sensor configured\)"):
        build_payload(_inputs(_tester_topology(), battery_soc={"battery_1": 0.3}))


def test_day_ahead_fleet_runs_also_need_every_soc():
    with pytest.raises(PayloadError, match="No SOC reading"):
        build_payload(_inputs(_tester_topology(), action=ACTION_DAYAHEAD, battery_soc={}))


def test_split_end_soc_stays_inside_each_batterys_band():
    batteries = (
        _battery("a", "x", capacity_wh=10000.0),
        _battery("b", "y", capacity_wh=10000.0, soc_min=0.3),
    )

    assert split_end_soc(batteries, 0.2) == [0.1, 0.3]
    assert split_end_soc(batteries, 0.99) == [0.95, 0.95]
    assert split_end_soc((_battery("a", "x", capacity_wh=0.0),), 0.5) == [0.5]


def test_fleet_sends_the_battery_reserve_as_one_floor_per_battery_and_says_so():
    reserve = BatteryReserve(target_soc_pct=60, start_at=START, end_at=START + 4 * STEP)
    result = build_payload(_inputs(_tester_topology(), battery_reserve=reserve))
    floors = result.payload["soc_floor"]

    assert len(floors) == 2
    assert floors[0] == floors[1] and floors[0] is not floors[1]
    assert len(floors[0]) == STEPS
    assert any(item == pytest.approx(0.6) for item in floors[0])
    assert any("applies to every battery individually" in warning for warning in result.warnings)
    _validate_fleet_request(
        result.payload, _tester_topology(), derive_emhass_topology(_tester_topology())
    )


def test_a_reserve_is_left_out_of_a_day_ahead_fleet_run():
    reserve = BatteryReserve(target_soc_pct=60, start_at=START, end_at=START + 4 * STEP)
    result = build_payload(
        _inputs(_tester_topology(), action=ACTION_DAYAHEAD, battery_reserve=reserve)
    )

    assert "soc_floor" not in result.payload


def _washer() -> DeferrableLoad:
    return DeferrableLoad(
        subentry_id="washer",
        name="Washer",
        nominal_power_w=2000,
        operating_hours=1,
        battery_lockout_windows=((START + STEP, START + 3 * STEP),),
    )


def test_fleet_lockout_windows_price_every_battery_on_its_own_baseline():
    first = replace(_battery("battery_0", "inverter_0"), weight_battery_discharge=0.02)
    second = replace(_battery("battery_1", "inverter_1"), weight_battery_discharge=0.05)
    topology = _with_batteries(first, second)
    result = build_payload(_inputs(topology, loads=[_washer()]))
    weights = result.payload["weight_battery_discharge"]

    assert len(weights) == 2
    locked = [index for index, weight in enumerate(weights[0]) if weight > 1]
    assert locked == [1, 2]
    for battery, baseline in zip(weights, (0.02, 0.05), strict=True):
        assert len(battery) == STEPS
        assert [weight for index, weight in enumerate(battery) if index not in locked] == (
            [baseline] * (STEPS - 2)
        )
        assert [battery[index] for index in locked] == [weights[0][1]] * 2
    _validate_fleet_request(result.payload, topology, derive_emhass_topology(topology))


def test_fleet_without_lockout_windows_keeps_the_per_battery_scalar_weights():
    payload = build_payload(_inputs(_tester_topology())).payload

    assert payload["weight_battery_discharge"] == [0.02, 0.02]


def test_a_lockout_that_names_no_window_leaves_the_weights_alone():
    load = replace(_washer(), battery_lockout_windows=())

    payload = build_payload(_inputs(_tester_topology(), loads=[load])).payload

    assert payload["weight_battery_discharge"] == [0.02, 0.02]


def test_snow_on_array_zero_only_is_said_when_several_arrays_exist():
    topology = Topology(
        inverters=(
            Inverter(id="inverter_0", name="Hybrid", ac_output_max_w=6000),
            Inverter(id="inverter_1", name="Solar", ac_output_max_w=4000),
        ),
        batteries=(_battery("battery_0", "inverter_0"),),
        pv_arrays=(_array("pv_array_0", "inverter_1"), _array("pv_array_1", "inverter_0")),
    )
    inputs = {"pv_array_series": {"pv_array_1": _series([700.0] * STEPS)}, "pv_snow_factor": 0.5}

    snowed = build_payload(_inputs(topology, **inputs))
    plain = build_payload(_inputs(topology, **{**inputs, "pv_snow_factor": 1.0}))
    single = build_payload(_inputs(_tester_topology(), pv_snow_factor=0.5))

    assert any("Snow cover scales PV array 0 only" in warning for warning in snowed.warnings)
    assert not any("Snow cover" in warning for warning in plain.warnings)
    assert not any("Snow cover" in warning for warning in single.warnings)
    assert snowed.payload["pv_power_forecast"][0] == plain.payload["pv_power_forecast"][0]


def test_each_inverters_pv_stays_on_its_own_index_under_snow():
    topology = Topology(
        inverters=(
            Inverter(id="inverter_0", name="Hybrid", ac_output_max_w=6000),
            Inverter(id="inverter_1", name="Solar", ac_output_max_w=4000),
        ),
        batteries=(_battery("battery_0", "inverter_0"),),
        pv_arrays=(_array("pv_array_0", "inverter_1"), _array("pv_array_1", "inverter_0")),
    )
    nested = build_payload(
        _inputs(
            topology,
            pv=_series([1000.0] * STEPS),
            pv_array_series={"pv_array_1": _series([700.0] * STEPS)},
            pv_snow_factor=0.5,
        )
    ).payload["pv_power_forecast"]

    assert nested[0][START.isoformat()] == 700
    assert nested[1][START.isoformat()] == 500


def test_a_battery_below_its_minimum_is_held_when_nothing_can_charge_it():
    result = build_payload(
        _inputs(
            _tester_topology(),
            pv=_series([0.0] * STEPS),
            battery=_NO_GRID_CHARGE,
            battery_soc={"battery_0": 0.02, "battery_1": 0.5},
        )
    )
    payload = result.payload

    assert payload["battery_minimum_state_of_charge"][0] == pytest.approx(0.02)
    assert payload["battery_minimum_state_of_charge"][1] > 0.02
    assert any(
        "battery_0" in warning and "nothing can charge it back" in warning
        for warning in result.warnings
    )
    assert not any("battery_1" in warning for warning in result.warnings)


def test_a_battery_below_its_minimum_is_left_alone_when_the_grid_can_charge_it():
    result = build_payload(
        _inputs(
            _tester_topology(),
            pv=_series([0.0] * STEPS),
            battery_soc={"battery_0": 0.02, "battery_1": 0.5},
        )
    )

    assert result.payload["battery_minimum_state_of_charge"][0] > 0.02
    assert not any("nothing can charge it back" in warning for warning in result.warnings)


def test_a_battery_below_its_minimum_is_left_alone_when_the_pv_surplus_covers_the_recovery():
    result = build_payload(
        _inputs(
            _tester_topology(),
            pv=_series([8000.0] * STEPS),
            load=_series([500.0] * STEPS),
            battery=_NO_GRID_CHARGE,
            battery_soc={"battery_0": 0.02, "battery_1": 0.5},
        )
    )

    assert result.payload["battery_minimum_state_of_charge"][0] > 0.02
    assert not any("nothing can charge it back" in warning for warning in result.warnings)


def test_two_deficient_batteries_share_one_pv_surplus():
    # 0.03 x 10 kWh / 0.95 = ~316 Wh each; a ~500 Wh surplus covers one, not both.
    pv = [500.0 + 500.0 / STEPS * 2] * STEPS
    result = build_payload(
        _inputs(
            _tester_topology(),
            pv=_series(pv),
            load=_series([500.0] * STEPS),
            battery=_NO_GRID_CHARGE,
            battery_soc={"battery_0": 0.02, "battery_1": 0.02},
        )
    )
    payload = result.payload

    assert payload["battery_minimum_state_of_charge"] == [0.02, 0.02]
    assert len([w for w in result.warnings if "nothing can charge it back" in w]) == 2


def test_a_battery_below_its_minimum_is_left_to_emhass_on_0_21_0_or_newer():
    result = build_payload(
        _inputs(
            _tester_topology(),
            pv=_series([0.0] * STEPS),
            battery=_NO_GRID_CHARGE,
            battery_soc={"battery_0": 0.02, "battery_1": 0.5},
            backend_version="0.21.0",
        )
    )

    assert result.payload["battery_minimum_state_of_charge"][0] > 0.02
    assert not any("nothing can charge it back" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("battery_charge_power_max", 3000.0),
        ("battery_minimum_state_of_charge", [0.05]),
        ("weight_battery_discharge", [0.02, "high"]),
        ("weight_battery_discharge", [[0.02], []]),
        ("soc_floor", [[0.5] * STEPS]),
        ("soc_floor", [[0.5] * STEPS, [0.5, 1.5] + [None] * (STEPS - 2)]),
        ("soc_init", 0.5),
        ("inverter_ac_output_max", [3000, 3000]),
        ("pv_power_forecast", {}),
        ("battery_inverter_index", [0, 3]),
    ],
)
def test_the_final_fleet_request_is_checked_for_list_shapes(key, value):
    topology = _tester_topology()
    result = build_payload(_inputs(topology))
    broken = {**result.payload, key: value}

    with pytest.raises(PayloadError, match=key):
        _validate_fleet_request(broken, topology, derive_emhass_topology(topology))


@pytest.mark.usefixtures("stockholm_timezone")
def test_step_budget_counts_the_later_window_rows_it_transmits(monkeypatch):
    load = DeferrableLoad(
        subentry_id="washer",
        name="Washer",
        nominal_power_w=2000,
        operating_hours=2,
        earliest_start=time(14),
        latest_end=time(18),
        repeats_daily=True,
    )
    inputs = _inputs(_tester_topology(), loads=[load], horizon_steps=96)
    result = build_payload(inputs)
    assert [row.name for row in result.extra_rows] == ["Washer (day 2)"]
    assert result.payload["number_of_deferrable_loads"] == 2
    # One real row, one later window and two batteries, over 96 steps.
    needed = (2 + 2) * 96

    monkeypatch.setattr(payload_module, "MAX_EMHASS_LOAD_STEPS", needed)
    assert build_payload(inputs).payload["number_of_batteries"] == 2
    monkeypatch.setattr(payload_module, "MAX_EMHASS_LOAD_STEPS", needed - 1)
    with pytest.raises(PayloadError, match=f"{needed} load steps"):
        build_payload(inputs)


def test_day_ahead_step_budget_uses_whole_days_of_steps(monkeypatch):
    inputs = _inputs(_tester_topology(), action=ACTION_DAYAHEAD)
    # 2 batteries over one day of 30-minute steps.
    monkeypatch.setattr(payload_module, "MAX_EMHASS_LOAD_STEPS", 2 * 48 - 1)
    with pytest.raises(PayloadError, match="96 load steps"):
        build_payload(inputs)


def test_a_profile_cannot_switch_the_batteries_off_on_a_multi_inverter_site():
    result = build_payload(_inputs(_tester_topology(), extra_settings={"set_use_battery": False}))

    assert result.payload["set_use_battery"] is True
    assert any("'set_use_battery' is ignored" in warning for warning in result.warnings)


def test_subentry_cannot_be_the_only_inverter():
    topology = Topology(
        inverters=(
            Inverter(
                id="inverter_sub",
                name="Added inverter",
                ac_output_max_w=4000,
                ac_input_max_w=4000,
            ),
        ),
        batteries=(
            _battery(
                "battery_sub",
                "inverter_sub",
                capacity_wh=9000,
                soc_min=0.15,
                soc_max=0.95,
            ),
        ),
        pv_arrays=(_array("pv_array_sub", "inverter_sub"),),
    )

    with pytest.raises(PayloadError, match="cannot be the only inverter"):
        build_payload(
            _inputs(
                topology,
                battery=BatteryConfig(enabled=False),
                battery_soc={"battery_sub": 0.5},
            )
        )


def test_a_profile_cannot_switch_pv_off_on_a_fleet_site():
    result = build_payload(_inputs(_tester_topology(), extra_settings={"set_use_pv": False}))

    assert result.payload["set_use_pv"] is True
    assert any("'set_use_pv' is ignored" in warning for warning in result.warnings)


def test_fleet_reserve_is_applied_when_primary_battery_is_disabled():
    reserve = BatteryReserve(target_soc_pct=60, start_at=START, end_at=START + 4 * STEP)

    result = build_payload(
        _inputs(
            _tester_topology(),
            battery=BatteryConfig(enabled=False),
            battery_reserve=reserve,
        )
    )

    assert len(result.payload["soc_floor"]) == 2
    assert any("applies to every battery individually" in warning for warning in result.warnings)


def test_fleet_self_discharge_power_sends_per_battery_list_on_0_21_0():
    first = replace(_battery("battery_0", "inverter_0"), self_discharge_power_w=30.0)
    second = replace(_battery("battery_1", "inverter_1"), self_discharge_power_w=55.0)
    topology = _with_batteries(first, second)

    payload = build_payload(_inputs(topology, backend_version="0.21.0")).payload

    assert payload["battery_self_discharge_power"] == [30.0, 55.0]


@pytest.mark.parametrize("version", ["0.19.0", "0.20.0"])
def test_fleet_self_discharge_power_is_omitted_below_0_21_0(version):
    first = replace(_battery("battery_0", "inverter_0"), self_discharge_power_w=30.0)
    second = replace(_battery("battery_1", "inverter_1"), self_discharge_power_w=55.0)
    topology = _with_batteries(first, second)

    payload = build_payload(_inputs(topology, backend_version=version)).payload

    assert "battery_self_discharge_power" not in payload


def test_fleet_active_power_loss_two_batteries_and_one_battery_across_two_inverters():
    from custom_components.emhass_companion.effective_settings import resolve_effective_settings

    first = replace(_battery("battery_0", "inverter_0"), active_power_loss_w=30.0)
    second = replace(_battery("battery_1", "inverter_1"), active_power_loss_w=55.0)
    two_batt = _with_batteries(first, second)

    payload_two = build_payload(_inputs(two_batt, backend_version="0.22.0")).payload
    assert payload_two["battery_active_power_loss"] == [30.0, 55.0]
    persistent_two = resolve_effective_settings(
        battery=BatteryConfig(enabled=True, capacity_wh=10000.0),
        grid=GridConfig(),
        hybrid=HybridInverterConfig(),
        time_step_minutes=30,
        cost_fun="profit",
        row_zero_mode="nearest",
        num_lags=48,
        profile_settings={},
        backend_version="0.22.0",
        fleet=(two_batt, derive_emhass_topology(two_batt)),
    ).persistent()
    assert persistent_two["battery_active_power_loss"] == [30.0, 55.0]

    old = build_payload(_inputs(two_batt, backend_version="0.21.0")).payload
    assert "battery_active_power_loss" not in old

    one_batt_two_inv = Topology(
        inverters=(
            Inverter(id="inverter_0", name="Hybrid", ac_output_max_w=5000),
            Inverter(id="inverter_1", name="PV", ac_output_max_w=5000),
        ),
        batteries=(replace(_battery("battery_0", "inverter_0"), active_power_loss_w=42.0),),
        pv_arrays=(_array("pv_array_0", "inverter_1"),),
    )
    payload_one = build_payload(
        _inputs(
            one_batt_two_inv,
            backend_version="0.22.0",
            pv_array_series={},
            pv=_series([1000.0] * STEPS),
        )
    ).payload
    assert payload_one["number_of_batteries"] == 1
    assert payload_one["battery_active_power_loss"] == [42.0]
    persistent_one = resolve_effective_settings(
        battery=BatteryConfig(enabled=True, capacity_wh=10000.0),
        grid=GridConfig(),
        hybrid=HybridInverterConfig(),
        time_step_minutes=30,
        cost_fun="profit",
        row_zero_mode="nearest",
        num_lags=48,
        profile_settings={},
        backend_version="0.22.0",
        fleet=(one_batt_two_inv, derive_emhass_topology(one_batt_two_inv)),
    ).persistent()
    assert persistent_one["battery_active_power_loss"] == [42.0]
