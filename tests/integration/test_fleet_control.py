"""Per-battery control of a multi-inverter site: gates, serial writes and restore."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    DOMAIN,
    MODE_FORCE_CHARGE,
    MODE_FORCE_DISCHARGE,
    MODE_IDLE,
    MODE_SELF_CONSUME,
)
from custom_components.emhass_companion.coordinator import EmhassData
from custom_components.emhass_companion.executor import BatteryCommand, Decision
from custom_components.emhass_companion.fleet import (
    Topology,
    control_signature,
    shared_actuator_errors,
)
from custom_components.emhass_companion.models import GridConfig
from custom_components.emhass_companion.phase_guard import FleetRequest, FleetSource, PhaseGuard
from tests.integration.test_executor import (
    INVERTER_OPTIONS,
    TEST_INVERTER_KEY,
    _test_inverter_profile,
)
from tests.integration.test_fleet_advice import _OPTIONS, _plan_at
from tests.integration.test_fleet_results import _tester_topology

_MODULES = ("sensor", "coordinator", "executor", "switch")


def _controlled(topology: Topology, *, shared: bool = False) -> Topology:
    inverters = []
    for index, inverter in enumerate(topology.inverters[:2]):
        options = {
            **INVERTER_OPTIONS,
            "mode_select": f"select.mode_{index}",
            "power_number": f"number.power_{index}",
        }
        if shared:
            options["mode_select"] = "select.mode_0"
        inverters.append(
            replace(inverter, control_profile=TEST_INVERTER_KEY, control_profile_options=options)
        )
    return replace(topology, inverters=(*inverters, *topology.inverters[2:]))


async def _setup(hass: HomeAssistant, monkeypatch, topology: Topology):
    for module in _MODULES:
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
    coordinator = entry.runtime_data.coordinator
    coordinator.profiles[TEST_INVERTER_KEY] = _test_inverter_profile()
    for index in range(2):
        hass.states.async_set(f"select.mode_{index}", "Self Consumption")
        hass.states.async_set(f"number.power_{index}", "0")
    for battery in topology.batteries:
        hass.states.async_set(battery.soc_entity, "50")
    return entry


def _record(hass: HomeAssistant) -> list[ServiceCall]:
    recorded: list[ServiceCall] = []

    async def _handler(call: ServiceCall) -> None:
        recorded.append(call)

    for domain, service in (("select", "select_option"), ("number", "set_value")):
        hass.services.async_register(domain, service, _handler)
    return recorded


async def _apply(hass, entry, topology, *, rows_ago=2, armed=True, extra=True, master=True):
    coordinator = entry.runtime_data.coordinator
    coordinator.data = EmhassData(
        plan=_plan_at(topology, rows_ago=rows_ago), last_success=dt_util.utcnow()
    )
    coordinator.control_enabled = master
    coordinator.fleet_armed_signature = control_signature(topology) if armed else None
    coordinator.battery_control_enabled = {"battery_1": extra}
    return await entry.runtime_data.executor.async_apply()


def _targets(calls: list[ServiceCall]) -> set[str]:
    return {str(call.data["entity_id"]) for call in calls}


async def test_each_battery_is_commanded_through_its_own_inverter(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    calls = _record(hass)

    decision = await _apply(hass, entry, topology)
    await hass.async_block_till_done()

    assert _targets(calls) >= {"select.mode_0", "select.mode_1"}
    # Row 2: battery_0 charges 100 W, battery_1 discharges 200 W (plan sign: + is charge).
    assert decision.batteries["battery_0"].action != decision.batteries["battery_1"].action
    assert decision.applied is True


async def test_each_fleet_write_fires_an_event_for_its_own_inverter(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    _record(hass)
    events = async_capture_events(hass, "emhass_companion_inverter_write")

    await _apply(hass, entry, topology)
    await hass.async_block_till_done()

    by_inverter = {e.data["inverter_id"]: e.data for e in events}
    assert set(by_inverter) == {"inverter_0", "inverter_1"}
    assert by_inverter["inverter_1"]["battery_ids"] == ["battery_1"]
    assert all(e.data["ok"] for e in events)


async def test_nothing_is_written_while_the_master_switch_is_off(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    calls = _record(hass)

    decision = await _apply(hass, entry, topology, master=False)

    assert calls == []
    assert decision.applied is False
    assert "batteries" in decision.as_attributes()


async def test_a_dry_run_fires_the_event_once_per_change_flagged_dry_run(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    calls = _record(hass)
    events = async_capture_events(hass, "emhass_companion_inverter_write")

    await _apply(hass, entry, topology, master=False)
    await _apply(hass, entry, topology, master=False)
    await hass.async_block_till_done()

    assert calls == []
    assert sorted(e.data["inverter_id"] for e in events) == ["inverter_0", "inverter_1"]
    assert all(e.data["dry_run"] and e.data["ok"] for e in events)


async def test_real_writes_are_not_flagged_dry_run(hass: HomeAssistant, monkeypatch) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    _record(hass)
    events = async_capture_events(hass, "emhass_companion_inverter_write")

    await _apply(hass, entry, topology)
    await hass.async_block_till_done()

    assert events
    assert not any(e.data["dry_run"] for e in events)


async def test_an_unarmed_site_is_not_commanded(hass: HomeAssistant, monkeypatch) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    calls = _record(hass)

    await _apply(hass, entry, topology, armed=False)
    assert calls == []

    # A changed profile option withdraws a previous arming.
    changed = _controlled(_tester_topology())
    inverter = replace(
        changed.inverters[0],
        control_profile_options={**changed.inverters[0].options_dict(), "idle_option": "Off"},
    )
    assert control_signature(replace(changed, inverters=(inverter, *changed.inverters[1:]))) != (
        control_signature(topology)
    )


async def test_an_extra_battery_with_its_switch_off_is_left_alone(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    calls = _record(hass)

    await _apply(hass, entry, topology, extra=False)
    await hass.async_block_till_done()

    targets = _targets(calls)
    assert "select.mode_0" in targets
    assert "select.mode_1" not in targets


async def test_a_stale_battery_reading_falls_back_to_self_consumption(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    hass.states.async_set(topology.batteries[1].soc_entity, "unavailable")
    _record(hass)

    decision = await _apply(hass, entry, topology)

    assert decision.batteries["battery_1"].action == "self_consume"
    assert "unavailable" in decision.batteries["battery_1"].reason


async def test_a_failed_write_stops_dispatch_and_restores_what_was_held(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _controlled(_tester_topology())
    entry = await _setup(hass, monkeypatch, topology)
    calls: list[ServiceCall] = []

    async def _fail_second(call: ServiceCall) -> None:
        calls.append(call)
        if str(call.data["entity_id"]).endswith("_1"):
            raise RuntimeError("boom")

    for domain, service in (("select", "select_option"), ("number", "set_value")):
        hass.services.async_register(domain, service, _fail_second)

    decision = await _apply(hass, entry, topology)
    await hass.async_block_till_done()

    assert decision.applied is False
    executor = entry.runtime_data.executor
    # The inverter that took its write is handed back; the one that cannot be stays held to retry.
    assert set(executor._fleet_owned) == {"battery:inverter_1"}
    assert [c for c in calls if str(c.data["entity_id"]) == "select.mode_0"][-1].data[
        "option"
    ] == "Self Consumption"


def test_two_inverters_sharing_an_actuator_are_refused() -> None:
    topology = _controlled(_tester_topology(), shared=True)
    assert shared_actuator_errors(topology)
    assert not shared_actuator_errors(_controlled(_tester_topology()))


_PHASE_GRID = GridConfig(
    phase_entities=("sensor.l1", "sensor.l2", "sensor.l3"), main_fuse_a=16, phase_margin_a=1.0
)


def _phase_site(topology: Topology, *, phases: tuple[str | None, str | None]) -> Topology:
    """The tester site with a power sensor and a fuse phase on each battery's inverter."""
    inverters = tuple(
        replace(inverter, phase=phases[index]) if index < 2 else inverter
        for index, inverter in enumerate(topology.inverters)
    )
    batteries = tuple(
        replace(battery, power_entity=f"sensor.bat_{index}")
        for index, battery in enumerate(topology.batteries)
    )
    return replace(topology, inverters=inverters, batteries=batteries)


def _guard(hass: HomeAssistant, entry, topology: Topology, *, l1_w: float) -> PhaseGuard:
    for entity_id, watts in (("sensor.l1", l1_w), ("sensor.l2", 300), ("sensor.l3", 300)):
        hass.states.async_set(entity_id, str(watts), {"unit_of_measurement": "W"})
    for battery in topology.batteries:
        hass.states.async_set(battery.power_entity, "0", {"unit_of_measurement": "W"})
    guard = PhaseGuard(
        hass,
        _PHASE_GRID,
        battery_enabled=True,
        fleet_sources=[
            FleetSource(b.id, b.power_entity, b.power_invert) for b in topology.batteries
        ],
    )
    guard.async_update()
    entry.runtime_data.coordinator.phase_guard = guard
    return guard


async def test_two_inverters_on_one_phase_are_cut_together(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l1"))
    entry = await _setup(hass, monkeypatch, topology)
    _guard(hass, entry, topology, l1_w=1000)
    monkeypatch.setattr(
        "custom_components.emhass_companion.executor.decide_fleet_battery",
        lambda power, battery: (MODE_FORCE_CHARGE, 3000.0),
    )
    calls = _record(hass)

    decision = await _apply(hass, entry, topology)

    first, second = decision.batteries["battery_0"], decision.batteries["battery_1"]
    assert first.planned_w == second.planned_w == 3000
    # L1 carries 3450 W at most and already has 1000 W: 2450 W is left for both.
    assert first.power_w + second.power_w <= 2450 + 1e-6
    assert first.phase_cut_w > 0 and second.phase_cut_w > 0
    assert _targets(calls) >= {"select.mode_0", "select.mode_1"}


async def test_a_full_phase_holds_charging_at_zero_without_handing_it_back(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l2"))
    entry = await _setup(hass, monkeypatch, topology)
    _guard(hass, entry, topology, l1_w=3450)
    monkeypatch.setattr(
        "custom_components.emhass_companion.executor.decide_fleet_battery",
        lambda power, battery: (MODE_FORCE_CHARGE, 3000.0),
    )
    _record(hass)

    decision = await _apply(hass, entry, topology)

    assert decision.batteries["battery_0"].action == MODE_IDLE
    # Charging is scaled together, so a phase at its limit also holds the other charge.
    assert decision.batteries["battery_1"].action == MODE_IDLE


async def test_a_battery_without_a_known_phase_is_handed_back_not_passed_through(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", None))
    entry = await _setup(hass, monkeypatch, topology)
    _guard(hass, entry, topology, l1_w=300)
    _record(hass)

    decision = await _apply(hass, entry, topology)

    assert decision.batteries["battery_1"].action == MODE_SELF_CONSUME
    assert "phase placement is unknown" in decision.batteries["battery_1"].reason
    assert decision.batteries["battery_0"].action != MODE_SELF_CONSUME


async def test_lost_phase_readings_hand_every_battery_back(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l2"))
    entry = await _setup(hass, monkeypatch, topology)
    _guard(hass, entry, topology, l1_w=300)
    hass.states.async_set("sensor.l2", "unavailable")
    entry.runtime_data.coordinator.phase_guard.async_update()
    _record(hass)

    decision = await _apply(hass, entry, topology)

    assert {c.action for c in decision.batteries.values()} == {MODE_SELF_CONSUME}


async def test_unsigned_phase_readings_refuse_fleet_discharge(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l2"))
    entry = await _setup(hass, monkeypatch, topology)
    guard = _guard(hass, entry, topology, l1_w=300)
    for entity_id in _PHASE_GRID.phase_entities:
        hass.states.async_set(entity_id, "8", {"unit_of_measurement": "A"})
    guard.async_update()

    result = guard.arbitrate_fleet([FleetRequest("battery_0", "l1", -1000)])

    assert "battery_0" in result.refused
    assert "direction" in result.refused["battery_0"]


async def test_small_fleet_discharge_cut_triggers_retarget(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l2"))
    entry = await _setup(hass, monkeypatch, topology)
    guard = _guard(hass, entry, topology, l1_w=300)
    entry.runtime_data.coordinator.control_enabled = True
    monkeypatch.setattr(
        guard,
        "arbitrate_fleet",
        lambda _requests: SimpleNamespace(refused={}, allowed_w={"battery_0": -295.0}),
    )
    executor = entry.runtime_data.executor
    monkeypatch.setattr(executor, "_deadband_w", lambda: 100.0)
    decision = Decision(
        action=MODE_FORCE_DISCHARGE,
        batteries={
            "battery_0": BatteryCommand(
                action=MODE_FORCE_DISCHARGE, power_w=300.0, planned_w=-300.0
            ),
            "battery_1": BatteryCommand(action=MODE_SELF_CONSUME),
        },
    )

    assert executor._fleet_retarget_needed(decision, topology)


async def test_refused_fleet_control_retries_handover_from_applied_discharge(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l2"))
    entry = await _setup(hass, monkeypatch, topology)
    guard = _guard(hass, entry, topology, l1_w=300)
    entry.runtime_data.coordinator.control_enabled = True
    monkeypatch.setattr(
        guard,
        "arbitrate_fleet",
        lambda _requests: SimpleNamespace(
            rules=[], refused={"battery_0": "phase readings unavailable"}, allowed_w={}
        ),
    )
    executor = entry.runtime_data.executor
    inverter_id = topology.batteries[0].inverter_id
    executor._last_applied[f"battery:{inverter_id}"] = SimpleNamespace(
        action=MODE_FORCE_DISCHARGE, power_w=400.0
    )
    decision = Decision(
        action=MODE_FORCE_DISCHARGE,
        batteries={
            "battery_0": BatteryCommand(
                action=MODE_FORCE_DISCHARGE, power_w=300.0, planned_w=-300.0
            ),
            "battery_1": BatteryCommand(action=MODE_SELF_CONSUME),
        },
    )

    executor._arbitrate_fleet_phases(decision, topology)

    command = decision.batteries["battery_0"]
    assert command.action == MODE_SELF_CONSUME
    assert command.phase_cut_w >= 400.0
    assert executor._fleet_retarget_needed(decision, topology)


async def test_zero_watt_refusal_bypasses_interval_and_remains_retriable(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l2"))
    entry = await _setup(hass, monkeypatch, topology)
    guard = _guard(hass, entry, topology, l1_w=300)
    entry.runtime_data.coordinator.control_enabled = True
    monkeypatch.setattr(
        guard,
        "arbitrate_fleet",
        lambda _requests: SimpleNamespace(
            rules=[], refused={"battery_0": "phase readings unavailable"}, allowed_w={}
        ),
    )
    executor = entry.runtime_data.executor
    inverter_id = topology.batteries[0].inverter_id
    executor._last_applied[f"battery:{inverter_id}"] = SimpleNamespace(
        action=MODE_IDLE, power_w=0.0
    )
    decision = Decision(
        action=MODE_IDLE,
        batteries={
            "battery_0": BatteryCommand(action=MODE_IDLE),
            "battery_1": BatteryCommand(action=MODE_SELF_CONSUME),
        },
    )
    executor._arbitrate_fleet_phases(decision, topology)
    command = decision.batteries["battery_0"]
    assert command.safety_refusal
    assert command.phase_cut_w == 0.0
    assert executor._fleet_retarget_needed(decision, topology)

    issued = {}
    monkeypatch.setattr(executor, "_should_issue", lambda **kwargs: issued.update(kwargs) or False)
    inverter = topology.inverter_by_id(inverter_id)
    await executor._async_execute_fleet(
        decision,
        [
            SimpleNamespace(
                command=command,
                inverter=inverter,
                profile=None,
                target=SimpleNamespace(options={}),
            )
        ],
    )

    assert issued["safety_cut"]


async def test_a_stale_reading_between_serialized_writes_is_covered_by_the_command(
    hass: HomeAssistant, monkeypatch
) -> None:
    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l1"))
    entry = await _setup(hass, monkeypatch, topology)
    guard = _guard(hass, entry, topology, l1_w=2000)
    now = dt_util.utcnow()

    # battery_0 was just told to charge 3000 W but its sensor still reads idle.
    guard.note_command(3000, now, key="battery_0")
    result = guard.arbitrate_fleet(
        [FleetRequest("battery_0", "l1", 3000), FleetRequest("battery_1", "l1", 1500)], now
    )

    assert result.allowed_w["battery_1"] < 1500


async def test_fleet_handback_resolved_to_restore_bypasses_cooldown_and_invalidates_tou(
    hass: HomeAssistant, monkeypatch
) -> None:
    from datetime import timedelta

    from custom_components.emhass_companion.models import Plan
    from custom_components.emhass_companion.profiles import Profile
    from custom_components.emhass_companion.profiles.schema import validate_document

    topology = _phase_site(_controlled(_tester_topology()), phases=("l1", "l2"))
    entry = await _setup(hass, monkeypatch, topology)
    coordinator = entry.runtime_data.coordinator
    executor = entry.runtime_data.executor
    coordinator.control_enabled = True
    coordinator.fleet_armed_signature = control_signature(topology)
    coordinator.battery_control_enabled = {"battery_1": True}

    doc = validate_document(
        {
            "name": "Fleet TOU reconcile",
            "kind": "inverter",
            "version": 2,
            "control": {
                "archetype": "tou_rewrite",
                "dispatch": "reconcile",
                "min_write_interval_s": 300,
                "tou": {"horizon_hours": 24},
            },
            "actions": {
                "force_charge": [
                    {
                        "service": "select.select_option",
                        "target": {"entity_id": "{{ options.mode_select }}"},
                        "data": {"option": "Charge"},
                    }
                ],
                "self_consume": [
                    {
                        "service": "select.select_option",
                        "target": {"entity_id": "{{ options.mode_select }}"},
                        "data": {"option": "Self {{ tou.valid }}"},
                    }
                ],
                "restore": [
                    {
                        "service": "select.select_option",
                        "target": {"entity_id": "{{ options.mode_select }}"},
                        "data": {"option": "Restore {{ tou.valid }}"},
                    }
                ],
            },
        }
    )
    profile_key = topology.inverters[0].control_profile
    coordinator.profiles[profile_key] = Profile(
        key=profile_key, path="<test>", kind="inverter", name=doc["name"], document=doc
    )

    calls: list[dict] = []

    async def _svc(call) -> None:
        calls.append(dict(call.data))

    hass.services.async_register("select", "select_option", _svc)

    now = dt_util.utcnow()
    plan = Plan.from_response(
        {
            "status": "ok",
            "generated_at": now.isoformat(),
            "emhass_schema_version": "1.0",
            "plan": [
                {
                    "timestamp": now.isoformat(),
                    "P_batt": -2000,
                    "P_batt_0": -2000,
                    "P_batt_1": 0,
                }
            ],
        }
    )
    coordinator.data = EmhassData(plan=plan, last_success=now)
    # Apply an initial force_charge for battery_0 to populate _last_applied inside cooldown.
    inverter_id = topology.batteries[0].inverter_id
    executor._last_applied[f"battery:{inverter_id}"] = SimpleNamespace(
        action="force_charge", power_w=2000.0, at=now, handback=False, steps=None
    )

    # Mark battery_0 SOC unavailable -> per-battery handback resolved to `restore` must bypass
    # the 300 s cooldown and invalidate TOU even though site decision is healthy.
    hass.states.async_set(topology.batteries[0].soc_entity, "unavailable")
    decision = Decision(
        action=MODE_SELF_CONSUME,
        at=now + timedelta(seconds=5),
        batteries={
            "battery_0": BatteryCommand(action="force_charge", power_w=2000.0),
            "battery_1": BatteryCommand(action=MODE_SELF_CONSUME, power_w=0.0),
        },
    )
    await executor._async_apply_fleet(decision, topology)
    assert decision.batteries["battery_0"].action == "restore"
    assert {"entity_id": "select.mode_0", "option": "Restore False"} in calls
