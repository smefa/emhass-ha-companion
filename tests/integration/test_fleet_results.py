"""The coordinator's result side for a multi-inverter site.

A plan is bound to the id and index maps its request carried. It is never read
through the topology as it stands later, and never executed once that changed,
even when the battery and inverter counts are the same.
"""

from dataclasses import replace
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    ACTION_MPC,
    ENDPOINT_PLAN,
)
from custom_components.emhass_companion.coordinator import EmhassCoordinator
from custom_components.emhass_companion.fleet import Battery, Topology
from tests.fleet_plan_data import OPPOSING_ROWS, STEPS, fleet_last_run, fleet_plan_response
from tests.integration.test_fleet_requests import (
    _coordinator,
    _fleet,
    _series,
)


def _tester_topology(*, second_battery_id: str = "battery_1") -> Topology:
    """3 inverters, batteries on 0 and 1, PV on inverter 2 (one array)."""
    fleet = _fleet()
    first, second = fleet.batteries
    return Topology(
        inverters=fleet.inverters,
        batteries=(first, replace(second, id=second_battery_id)),
        pv_arrays=(fleet.pv_arrays[0],),
    )


async def _fleet_coordinator(
    hass: HomeAssistant, monkeypatch, topology: Topology
) -> tuple[EmhassCoordinator, dict]:
    coordinator = await _coordinator(hass, monkeypatch, topology)

    async def fake_series(selection, kind):
        return _series(500.0)

    monkeypatch.setattr(coordinator, "_series", fake_series)
    client = EmhassClient(AsyncMock(), "http://emhass.local:5000")
    replies: dict = {"plan": fleet_plan_response(steps=STEPS), "last_run": fleet_last_run()}

    async def request(method, path, **kwargs):
        return replies["plan"] if path == ENDPOINT_PLAN else replies["last_run"]

    monkeypatch.setattr(client, "async_run_action", AsyncMock(return_value="ok"))
    monkeypatch.setattr(client, "_request", request)
    coordinator.client = client
    return coordinator, replies


def _use_topology(monkeypatch, topology: Topology) -> None:
    monkeypatch.setattr(
        "custom_components.emhass_companion.coordinator.build_topology_from_entry",
        lambda _entry, **_kw: topology,
    )


async def test_plan_is_bound_to_the_snapshot_of_its_request(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, _ = await _fleet_coordinator(hass, monkeypatch, _tester_topology())

    data = await coordinator.async_run(ACTION_MPC)

    assert data.plan is not None
    assert data.plan.snapshot.battery_ids == ("battery_0", "battery_1")
    assert data.plan.snapshot.inverter_ids == ("inverter_0", "inverter_1", "inverter_2")
    assert data.plan.snapshot.battery_inverter_index == (0, 1)
    assert data.plan.snapshot.pv_plant_inverter_index == (2,)
    assert set(data.plan.rows[0].fleet.battery_power_w) == {"battery_0", "battery_1"}
    assert coordinator.plan_is_stale is False


async def test_count_mismatch_fails_loudly_and_publishes_nothing(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, replies = await _fleet_coordinator(hass, monkeypatch, _tester_topology())
    replies["plan"] = fleet_plan_response(batteries=3)

    with pytest.raises(UpdateFailed, match="P_batt_k"):
        await coordinator.async_run(ACTION_MPC)

    assert coordinator.data is None or coordinator.data.plan is None


async def test_non_finite_value_fails_loudly_and_keeps_the_previous_plan_out_of_reach(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, replies = await _fleet_coordinator(hass, monkeypatch, _tester_topology())
    coordinator.data = await coordinator.async_run(ACTION_MPC)
    good = coordinator.data.plan
    replies["plan"] = fleet_plan_response()
    replies["plan"]["plan"][3]["P_batt_1"] = float("nan")

    with pytest.raises(UpdateFailed, match="non-finite P_batt_1"):
        await coordinator.async_run(ACTION_MPC)

    assert coordinator.data.plan is good


async def test_same_count_battery_replacement_invalidates_the_retained_plan(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology_b = _tester_topology()
    coordinator, replies = await _fleet_coordinator(hass, monkeypatch, topology_b)
    coordinator.data = await coordinator.async_run(ACTION_MPC)
    assert coordinator.plan_is_stale is False

    # Battery B is swapped for battery C: same counts, same inverter, same index.
    topology_c = _tester_topology(second_battery_id="battery_c")
    assert len(topology_c.batteries) == len(topology_b.batteries)
    _use_topology(monkeypatch, topology_c)

    # The executor refuses a stale plan, so the old one must read as stale.
    assert coordinator.plan_is_stale is True

    # An infeasible run keeps the previous plan; here it must be dropped, not
    # mapped by index onto battery C.
    replies["last_run"] = fleet_last_run(infeasible=True)
    data = await coordinator.async_run(ACTION_MPC)
    assert data.plan is None

    # A feasible run answers for the new request and is keyed by the new ids.
    replies["last_run"] = fleet_last_run()
    data = await coordinator.async_run(ACTION_MPC)
    coordinator.data = data
    assert data.plan.snapshot.battery_ids == ("battery_0", "battery_c")
    assert set(data.plan.rows[0].fleet.battery_power_w) == {"battery_0", "battery_c"}
    assert coordinator.plan_is_stale is False

    # Reverting the topology invalidates that plan in turn.
    _use_topology(monkeypatch, topology_b)
    assert coordinator.plan_is_stale is True


async def test_retained_plan_is_stale_after_an_inverter_is_removed(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, _ = await _fleet_coordinator(hass, monkeypatch, _tester_topology())
    coordinator.data = await coordinator.async_run(ACTION_MPC)
    fleet = _tester_topology()
    single = Topology(
        inverters=fleet.inverters[:1],
        batteries=(Battery(id="battery_0", inverter_id="inverter_0", capacity_wh=10000),),
    )

    _use_topology(monkeypatch, single)

    assert coordinator.plan_is_stale is True


async def test_emhass_warnings_reach_the_published_data(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, replies = await _fleet_coordinator(hass, monkeypatch, _tester_topology())
    replies["last_run"] = fleet_last_run(warnings=["lossless inverter loop"])

    data = await coordinator.async_run(ACTION_MPC)

    assert "EMHASS: lossless inverter loop" in data.warnings


async def test_opposing_battery_flows_are_flagged_and_warned_about(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, _ = await _fleet_coordinator(hass, monkeypatch, _tester_topology())

    data = await coordinator.async_run(ACTION_MPC)

    assert data.plan.rows[0].fleet.opposing_flow is False
    assert data.plan.rows[OPPOSING_ROWS[0]].fleet.opposing_flow is True
    assert any("charging and discharging at the same time" in w for w in data.warnings)
    # The plan SOC is the capacity-weighted mean of the two equal batteries.
    assert data.plan.rows[0].soc == pytest.approx(0.45)


async def test_single_inverter_site_calls_the_client_without_a_snapshot(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator = await _coordinator(hass, monkeypatch, None)

    async def fake_series(selection, kind):
        return _series(500.0)

    monkeypatch.setattr(coordinator, "_series", fake_series)
    coordinator.client.async_optimize = AsyncMock(side_effect=UpdateFailed("stop after the call"))

    with pytest.raises(UpdateFailed):
        await coordinator.async_run(ACTION_MPC)

    (action, payload), kwargs = coordinator.client.async_optimize.await_args
    assert action == ACTION_MPC
    assert "number_of_inverters" not in payload
    assert kwargs == {}
