"""Read-only advice for a multi-inverter site, and the fleet-mode leftovers it depends on."""

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.configuration import EmhassConfig
from custom_components.emhass_companion.const import ACTION_MPC, DOMAIN
from custom_components.emhass_companion.coordinator import EmhassData
from custom_components.emhass_companion.fleet import Topology, request_snapshot
from custom_components.emhass_companion.fleet_plan import parse_fleet_plan
from custom_components.emhass_companion.models import Plan
from tests.fleet_plan_data import OPPOSING_ROWS, STEP, fleet_plan_response
from tests.integration.test_fleet_requests import _coordinator, _fleet
from tests.integration.test_fleet_results import _fleet_coordinator, _tester_topology

_OPTIONS = {
    "battery": {
        "use_battery": True,
        "capacity_wh": 10000,
        "charge_power_max_w": 3000,
        "discharge_power_max_w": 3000,
    },
    "pv": {"profile": "pv/solcast"},
    "soc_entity": "sensor.battery_soc",
}


def _plan_at(topology: Topology, *, rows_ago: int) -> Plan:
    """A tester-shaped plan whose row ``rows_ago`` is the one that covers now."""
    now = dt_util.utcnow()
    start = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
    response = fleet_plan_response(start=start - STEP * rows_ago)
    plan = Plan.from_response(response)
    assert plan is not None
    snapshot = request_snapshot(topology)
    assert snapshot is not None
    return parse_fleet_plan(plan, response["plan"], snapshot)


async def _setup(hass: HomeAssistant, monkeypatch, topology: Topology | None):
    if topology is not None:
        for module in ("sensor", "coordinator"):
            monkeypatch.setattr(
                f"custom_components.emhass_companion.{module}.build_topology_from_entry",
                lambda _entry, **_kw: topology,
            )
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"}, options=_OPTIONS)
    entry.add_to_hass(hass)
    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.19.0")
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def _publish(hass: HomeAssistant, entry, plan: Plan) -> None:
    coordinator = entry.runtime_data.coordinator
    coordinator.async_set_updated_data(EmhassData(plan=plan, last_success=dt_util.utcnow()))


def _state(hass: HomeAssistant, entry, unique_suffix: str):
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{unique_suffix}")
    assert entity_id is not None, unique_suffix
    return hass.states.get(entity_id)


async def test_a_single_inverter_site_gets_no_fleet_entities(
    hass: HomeAssistant, monkeypatch
) -> None:
    entry = await _setup(hass, monkeypatch, None)

    registry = er.async_get(hass)
    unique_ids = {
        e.unique_id for e in registry.entities.values() if e.config_entry_id == entry.entry_id
    }
    assert not any("planned_power" in uid or "opposing" in uid for uid in unique_ids)


async def test_a_fleet_site_shows_each_battery_and_inverter_and_holds_opposing_flows_idle(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _tester_topology()
    entry = await _setup(hass, monkeypatch, topology)
    # Row 11 covers now: the two batteries are moving in opposite directions.
    _publish(hass, entry, _plan_at(topology, rows_ago=OPPOSING_ROWS[1]))
    await hass.async_block_till_done()

    flagged = _state(hass, entry, "battery_0_planned_power")
    assert float(flagged.state) == 1500.0
    assert flagged.attributes["setpoint_w"] == 0.0
    assert flagged.attributes["action"] == "held"
    assert flagged.attributes["opposing_flow"] is True
    assert flagged.attributes["advisory_only"] is True
    assert len(flagged.attributes["forecast"]) == 48
    assert float(_state(hass, entry, "battery_1_planned_power").state) == -1500.0
    assert float(_state(hass, entry, "battery_1_planned_soc").state) > 50
    solis = _state(hass, entry, "inverter_2_planned_power")
    assert solis.attributes["pv_power_w"] > 0
    diagnostic = _state(hass, entry, "fleet_opposing_flow")
    assert float(diagnostic.state) == 1500.0
    assert diagnostic.attributes["flagged_count"] == len(OPPOSING_ROWS)
    assert "charging and discharging at the same time" in diagnostic.attributes["warnings"][0]

    # The existing plan sensors keep their totals and gain the per-unit breakdown.
    registry = er.async_get(hass)
    by_battery = hass.states.get(
        registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_battery_power")
    )
    assert set(by_battery.attributes["by_battery"]) == {"battery_0", "battery_1"}


async def test_outside_an_opposing_interval_the_setpoint_follows_the_plan(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _tester_topology()
    entry = await _setup(hass, monkeypatch, topology)
    _publish(hass, entry, _plan_at(topology, rows_ago=2))
    await hass.async_block_till_done()

    battery = _state(hass, entry, "battery_1_planned_power")
    assert battery.attributes["setpoint_w"] == 200.0
    assert battery.attributes["action"] == "discharge"
    assert float(_state(hass, entry, "fleet_opposing_flow").state) == 0.0


async def test_a_plan_for_a_replaced_topology_is_not_advertised(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _tester_topology()
    entry = await _setup(hass, monkeypatch, topology)
    _publish(hass, entry, _plan_at(topology, rows_ago=2))
    swapped = _tester_topology(second_battery_id="battery_c")
    monkeypatch.setattr(
        "custom_components.emhass_companion.coordinator.build_topology_from_entry",
        lambda _entry, **_kw: swapped,
    )
    entry.runtime_data.coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert _state(hass, entry, "battery_1_planned_power").state == "unknown"
    assert "by_battery" not in _state(hass, entry, "battery_power").attributes


async def test_the_reserve_leads_in_against_the_emptiest_battery(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator = await _coordinator(hass, monkeypatch, _fleet())

    basis = coordinator.reserve_basis()

    assert basis is not None
    # Battery 0 sits at 40 %, battery 1 at 80 %: battery 0 sets the lead-in.
    assert basis.current_soc == 0.4
    assert basis.hours_to_charge(0.8) > 0

    hass.states.async_set("sensor.battery_zero_soc", "unavailable")
    assert coordinator.reserve_basis().current_soc is None


async def test_snow_detection_pauses_with_several_arrays_and_says_so(
    hass: HomeAssistant, monkeypatch
) -> None:
    fleet = _tester_topology()
    topology = Topology(
        inverters=fleet.inverters,
        batteries=fleet.batteries,
        pv_arrays=_fleet().pv_arrays[:2],
    )
    coordinator, _ = await _fleet_coordinator(hass, monkeypatch, topology)
    hass.config_entries.async_update_entry(
        coordinator.config_entry,
        options={**coordinator.config_entry.options, "pv_entity": "sensor.site_pv"},
    )
    coordinator.config = EmhassConfig.from_entry(hass, coordinator.config_entry)
    before = coordinator.snow_cover

    data = await coordinator.async_run(ACTION_MPC)

    assert coordinator.snow_cover == before
    assert any("snow detection is paused" in warning for warning in data.warnings)
