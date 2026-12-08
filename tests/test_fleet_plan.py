"""Parsing a multi-inverter EMHASS plan against the request's id and index maps."""

from __future__ import annotations

from dataclasses import replace
import math

import pytest

from custom_components.emhass_companion.fleet import (
    Battery,
    Inverter,
    PVArray,
    RequestSnapshot,
    Topology,
    derive_emhass_topology,
    request_snapshot,
)
from custom_components.emhass_companion.fleet_plan import FleetPlanError, parse_fleet_plan
from custom_components.emhass_companion.models import LastRun, Plan
from tests.fleet_plan_data import OPPOSING_ROWS, STEPS, fleet_last_run, fleet_plan_response

SNAPSHOT = RequestSnapshot(
    inverter_ids=("inverter_0", "inverter_1", "inverter_2"),
    battery_ids=("battery_0", "battery_1"),
    pv_array_ids=("pv_array_0",),
    battery_inverter_index=(0, 1),
    pv_plant_inverter_index=(2,),
)


def _parse(response: dict, snapshot: RequestSnapshot = SNAPSHOT, **kwargs: object) -> Plan:
    plan = Plan.from_response(response)
    assert plan is not None
    return parse_fleet_plan(plan, response["plan"], snapshot, **kwargs)


def test_tester_shape_parses_into_rows_keyed_by_id() -> None:
    plan = _parse(fleet_plan_response())

    assert plan.snapshot == SNAPSHOT
    assert len(plan.rows) == STEPS
    assert plan.step.total_seconds() == 1800
    first = plan.rows[0]
    assert first.fleet is not None
    assert first.fleet.battery_power_w == {"battery_0": 100.0, "battery_1": 200.0}
    assert first.fleet.battery_soc == {"battery_0": 0.4, "battery_1": 0.5}
    assert first.fleet.battery_soc_deficit_cost == {"battery_0": 0.0, "battery_1": 0.0}
    assert first.fleet.battery_soc_surplus_cost == {"battery_0": 0.0, "battery_1": 0.0}
    # P_PV_{i} is named by inverter and only exists for the PV inverter.
    assert first.fleet.pv_power_w == {"inverter_2": 400.0}
    assert set(first.fleet.inverter_power_w) == {"inverter_0", "inverter_1", "inverter_2"}
    assert first.p_batt == 300.0
    assert first.p_hybrid_inverter == 700.0
    assert first.optim_status == "Optimal"


def test_opposing_flows_keep_their_columns_and_are_flagged_per_interval() -> None:
    plan = _parse(fleet_plan_response())

    for position, row in enumerate(plan.rows):
        assert row.fleet is not None
        assert row.fleet.opposing_flow is (position in OPPOSING_ROWS), position
    flagged = plan.rows[OPPOSING_ROWS[0]]
    assert flagged.fleet is not None
    assert flagged.fleet.battery_power_w == {"battery_0": 1500.0, "battery_1": -1500.0}
    assert flagged.fleet.opposing_flow_w == 1500.0
    assert flagged.p_batt == 0.0
    (warning,) = plan.warnings
    assert f"{len(OPPOSING_ROWS)} interval(s)" in warning
    assert "2026-07-28 15:00 UTC" in warning
    assert "not dispatched" in warning


def test_a_plan_without_opposing_flows_has_no_warning() -> None:
    response = fleet_plan_response()
    for position in OPPOSING_ROWS:
        record = response["plan"][position]
        record["P_batt_0"], record["P_batt_1"] = 100.0, 200.0
        record["P_batt"] = 300.0

    plan = _parse(response)

    assert plan.warnings == ()
    assert not any(row.fleet.opposing_flow for row in plan.rows if row.fleet)


@pytest.mark.parametrize(
    ("powers", "flagged"),
    [
        ((40.0, -40.0), False),
        ((60.0, -60.0), True),
        ((500.0, -30.0), False),
        ((500.0, 400.0), False),
        ((0.0, 0.0), False),
        ((800.0, -300.0), True),
    ],
)
def test_opposing_flows_need_both_directions_above_the_tolerance(powers, flagged) -> None:
    response = fleet_plan_response()
    record = response["plan"][0]
    record["P_batt_0"], record["P_batt_1"] = powers
    record["P_batt"] = sum(powers)

    row = _parse(response).rows[0]

    assert row.fleet is not None
    assert row.fleet.opposing_flow is flagged


def test_a_total_that_differs_from_the_batteries_is_only_warned_about() -> None:
    response = fleet_plan_response()
    response["plan"][0]["P_batt"] = 900.0

    plan = _parse(response)

    assert plan.rows[0].p_batt == 900.0
    assert any("total battery power differs" in warning for warning in plan.warnings)


def test_rounding_in_the_total_is_not_reported() -> None:
    response = fleet_plan_response()
    response["plan"][0]["P_batt"] = 300.4

    assert _parse(response).warnings == tuple(_parse(fleet_plan_response()).warnings)


def test_the_plan_soc_is_the_capacity_weighted_mean_of_the_batteries() -> None:
    plan = _parse(fleet_plan_response(), capacities_wh=[10000.0, 30000.0])

    # (0.4 x 10 kWh + 0.5 x 30 kWh) / 40 kWh
    assert plan.rows[0].soc == pytest.approx(0.475)
    assert plan.rows[0].soc_percent == pytest.approx(47.5)


def test_the_plan_soc_is_left_alone_without_usable_capacities() -> None:
    assert _parse(fleet_plan_response()).rows[0].soc is None
    assert _parse(fleet_plan_response(), capacities_wh=[0.0, 0.0]).rows[0].soc is None


def test_capacities_that_do_not_match_the_batteries_refuse_the_plan() -> None:
    with pytest.raises(FleetPlanError, match="battery capacities"):
        _parse(fleet_plan_response(), capacities_wh=[10000.0])


def test_columns_are_rekeyed_by_the_snapshots_ids_not_by_position() -> None:
    swapped = replace(SNAPSHOT, battery_ids=("battery_0", "battery_2"))

    row = _parse(fleet_plan_response(), swapped).rows[0]

    assert row.fleet is not None
    assert set(row.fleet.battery_power_w) == {"battery_0", "battery_2"}
    assert row.fleet.battery_power_w["battery_2"] == 200.0


def test_cost_columns_are_optional_when_absent_everywhere() -> None:
    response = fleet_plan_response()
    for record in response["plan"]:
        for k in range(2):
            del record[f"soc_deficit_cost_{k}"]
            del record[f"soc_surplus_cost_{k}"]

    row = _parse(response).rows[0]

    assert row.fleet is not None
    assert row.fleet.battery_soc_deficit_cost == {}
    assert row.fleet.battery_soc_surplus_cost == {}


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda r: r.update({"P_batt_2": 0.0}), "P_batt_k"),
        (lambda r: r.pop("P_batt_1"), "P_batt_k"),
        (lambda r: r.pop("SOC_opt_1"), "SOC_opt_k"),
        (lambda r: r.update({"SOC_opt_2": 0.5}), "SOC_opt_k"),
        (lambda r: r.pop("soc_deficit_cost_1"), "soc_deficit_cost_k"),
        (lambda r: r.pop("soc_surplus_cost_0"), "soc_surplus_cost_k"),
        (lambda r: r.pop("P_PV_2"), "P_PV_i"),
        # PV is named by inverter: a column for a PV-less inverter is a mismatch.
        (lambda r: r.update({"P_PV_0": 0.0}), "P_PV_i"),
        (lambda r: r.pop("P_hybrid_inverter_1"), "P_hybrid_inverter_i"),
        (lambda r: r.update({"P_hybrid_inverter_3": 0.0}), "P_hybrid_inverter_i"),
        (lambda r: r.pop("P_batt"), "P_batt"),
        (lambda r: r.pop("P_hybrid_inverter"), "P_hybrid_inverter"),
    ],
)
def test_column_count_mismatch_refuses_the_plan(mutate, fragment: str) -> None:
    response = fleet_plan_response()
    mutate(response["plan"][0])

    with pytest.raises(FleetPlanError, match=fragment):
        _parse(response)


def test_a_mismatch_in_a_later_row_refuses_the_plan() -> None:
    response = fleet_plan_response()
    del response["plan"][STEPS - 1]["P_batt_1"]

    with pytest.raises(FleetPlanError, match="P_batt_k"):
        _parse(response)


def test_plan_with_fewer_batteries_than_requested_is_refused() -> None:
    with pytest.raises(FleetPlanError, match="P_batt_k"):
        _parse(fleet_plan_response(batteries=1))


@pytest.mark.parametrize("column", ["P_batt_0", "SOC_opt_1", "P_PV_2", "P_hybrid_inverter_2"])
@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, None, "n/a", ""])
def test_non_finite_values_refuse_the_plan(column: str, bad) -> None:
    response = fleet_plan_response()
    response["plan"][5][column] = bad

    with pytest.raises(FleetPlanError, match=f"non-finite {column}"):
        _parse(response)


@pytest.mark.parametrize("column", ["P_batt", "P_hybrid_inverter", "P_PV", "soc_surplus_cost_1"])
def test_non_finite_totals_and_costs_refuse_the_plan(column: str) -> None:
    response = fleet_plan_response()
    response["plan"][0][column] = math.nan

    with pytest.raises(FleetPlanError, match=f"non-finite {column}"):
        _parse(response)


def test_snapshot_matches_the_topology_it_was_derived_from() -> None:
    topology = Topology(
        inverters=(
            Inverter.new_ac_coupled(id="inverter_0", name="A", ac_output_max_w=3000),
            Inverter.new_ac_coupled(id="inverter_1", name="B", ac_output_max_w=3000),
            Inverter(id="inverter_2", name="Solis", ac_output_max_w=5000),
        ),
        batteries=(
            Battery(id="battery_0", inverter_id="inverter_0", capacity_wh=10000),
            Battery(id="battery_1", inverter_id="inverter_1", capacity_wh=10000),
        ),
        pv_arrays=(PVArray(id="pv_array_0", inverter_id="inverter_2"),),
    )

    assert request_snapshot(topology) == SNAPSHOT
    assert RequestSnapshot.from_emhass(derive_emhass_topology(topology)) == SNAPSHOT
    assert SNAPSHOT.pv_inverter_indices == (2,)


def test_a_replaced_battery_is_not_the_same_snapshot_even_with_equal_counts() -> None:
    replaced = replace(SNAPSHOT, battery_ids=("battery_0", "battery_2"))

    assert replaced != SNAPSHOT
    assert len(replaced.battery_ids) == len(SNAPSHOT.battery_ids)


def test_single_inverter_topology_has_no_snapshot() -> None:
    topology = Topology(
        inverters=(Inverter(id="inverter_0", name="Inverter", ac_output_max_w=5000),),
        batteries=(Battery(id="battery_0", inverter_id="inverter_0", capacity_wh=10000),),
    )

    assert request_snapshot(topology) is None


def test_last_run_reads_warnings_and_errors() -> None:
    last_run = LastRun.from_response(
        fleet_last_run(warnings=["lossless loop", None], errors=["boom"], error_message="boom")
    )

    assert last_run.warnings == ("lossless loop",)
    assert last_run.errors == ("boom",)
    assert last_run.infeasible is False


def test_last_run_without_warnings_or_errors_keeps_them_empty() -> None:
    last_run = LastRun.from_response({"status": "ok", "schema_version": "1.0"})

    assert last_run.warnings == ()
    assert last_run.errors == ()
