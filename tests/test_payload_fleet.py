"""Payload tests for multi-inverter (fleet) sites: per-inverter PV forecasts."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.emhass_companion.const import ACTION_DAYAHEAD, ACTION_MPC
from custom_components.emhass_companion.fleet import (
    PV_PROFILE_EMHASS_NATIVE,
    Battery,
    ForecastSource,
    Inverter,
    PVArray,
    Topology,
    build_topology,
)
from custom_components.emhass_companion.infeasibility import diagnose
from custom_components.emhass_companion.models import (
    BatteryConfig,
    GridConfig,
    HybridInverterConfig,
    Point,
    Series,
)
from custom_components.emhass_companion.payload import (
    PayloadError,
    PayloadInputs,
    build_payload,
)

START = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
STEP = timedelta(minutes=30)
STEPS = 48
PV_PROFILE = "pv/entity"


def _series(values: list[float], *, start: datetime = START) -> Series:
    return Series(Point(start + STEP * i, value) for i, value in enumerate(values))


def _battery(battery_id: str, inverter_id: str) -> Battery:
    return Battery(
        id=battery_id,
        inverter_id=inverter_id,
        capacity_wh=10000.0,
        charge_power_max_w=3000.0,
        discharge_power_max_w=3000.0,
    )


def _array(array_id: str, inverter_id: str, **kwargs) -> PVArray:
    return PVArray(
        id=array_id,
        inverter_id=inverter_id,
        forecast=ForecastSource(profile=PV_PROFILE),
        **kwargs,
    )


def _tester_topology() -> Topology:
    """Shape EMHASS 0.19 accepted for the #33 tester: 3 inverters, batteries on 0 and 1.

    Shows the accepted shape only. The limits are the tester's; the efficiencies
    are Companion defaults, not the tester's tuning.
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
    assert any("battery 0's values" in warning for warning in result.warnings)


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
