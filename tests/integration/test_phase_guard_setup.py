"""The phase guard wired up through a real config entry.

The executor's clamp itself is covered in test_executor.py; this is about the
plumbing around it -- the entities exist only when a fuse is configured, the
meter's own state changes reach the guard, and the grid form refuses half a
configuration.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed_exact,
)

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    DOMAIN,
    ISSUE_PHASE_CLAMP_OFF,
    PHASE_GUARD_SKEW_S,
)

PHASE_GRID = {
    "grid_import_max_w": 11000,
    "grid_export_max_w": 11000,
    "phase_l1_entity": "sensor.l1",
    "phase_l2_entity": "sensor.l2",
    "phase_l3_entity": "sensor.l3",
    "main_fuse_a": 16,
    "phase_margin_a": 1.0,
}


async def _setup_entry(
    hass: HomeAssistant, grid: dict[str, Any] | None, extra: dict[str, Any] | None = None
) -> MockConfigEntry:
    options: dict[str, Any] = dict(extra or {})
    if grid is not None:
        options["grid"] = grid
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"}, options=options)
    entry.add_to_hass(hass)

    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.17.9")
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def _set_phases(hass: HomeAssistant, l1: float, l2: float = 300, l3: float = 300) -> None:
    for entity_id, watts in (("sensor.l1", l1), ("sensor.l2", l2), ("sensor.l3", l3)):
        hass.states.async_set(entity_id, str(watts), {"unit_of_measurement": "W"})


def _entity_id(hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")


async def test_no_fuse_means_no_guard_and_no_entities(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass, None)

    assert entry.runtime_data.coordinator.phase_guard is None
    assert _entity_id(hass, entry, "sensor", "phase_headroom") is None
    assert _entity_id(hass, entry, "binary_sensor", "phase_guard_active") is None


async def test_meter_changes_reach_the_guard_and_its_sensor(hass: HomeAssistant) -> None:
    _set_phases(hass, 400)
    entry = await _setup_entry(hass, PHASE_GRID)
    guard = entry.runtime_data.coordinator.phase_guard
    assert guard is not None

    headroom_id = _entity_id(hass, entry, "sensor", "phase_headroom")
    assert headroom_id is not None
    # 3 x (3450 - 400) W.
    assert float(hass.states.get(headroom_id).state) == 9150

    _set_phases(hass, 2600)
    await hass.async_block_till_done()

    assert guard.headroom_w == pytest.approx(2550)
    state = hass.states.get(headroom_id)
    assert float(state.state) == 2550
    assert state.attributes["worst_phase"] == "L1"
    assert state.attributes["fuse_a"] == 16

    guard_active_id = _entity_id(hass, entry, "binary_sensor", "phase_guard_active")
    assert guard_active_id is not None


async def test_the_guard_sensor_reports_a_discharge_as_a_discharge(hass: HomeAssistant) -> None:
    """A 5000 W charge turned into a 3150 W discharge allows no charging at all."""
    from custom_components.emhass_companion.const import MODE_FORCE_DISCHARGE, MODE_IDLE
    from custom_components.emhass_companion.executor import Decision

    _set_phases(hass, 400)
    entry = await _setup_entry(hass, PHASE_GRID)
    executor = entry.runtime_data.executor
    guard_active_id = _entity_id(hass, entry, "binary_sensor", "phase_guard_active")

    executor._record(
        Decision(action=MODE_FORCE_DISCHARGE, power_w=3150, planned_charge_w=5000, phase_cut_w=8150)
    )
    await hass.async_block_till_done()
    attributes = hass.states.get(guard_active_id).attributes
    assert hass.states.get(guard_active_id).state == "on"
    assert attributes["allowed_charge_w"] == 0
    assert attributes["discharge_w"] == 3150
    assert attributes["cut_w"] == 8150

    executor._record(Decision(action=MODE_IDLE, power_w=0, planned_charge_w=5000, phase_cut_w=5000))
    await hass.async_block_till_done()
    attributes = hass.states.get(guard_active_id).attributes
    assert attributes["allowed_charge_w"] == 0
    assert attributes["discharge_w"] == 0


async def test_unloading_stops_listening_to_the_meter(hass: HomeAssistant) -> None:
    _set_phases(hass, 400)
    entry = await _setup_entry(hass, PHASE_GRID)
    guard = entry.runtime_data.coordinator.phase_guard

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    _set_phases(hass, 2600)
    await hass.async_block_till_done()

    assert guard.headroom_w == pytest.approx(9150)


async def _tick(hass: HomeAssistant, freezer: Any, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed_exact(hass)
    await hass.async_block_till_done()


async def _set_phase(hass: HomeAssistant, entity_id: str, watts: float) -> None:
    hass.states.async_set(entity_id, str(watts), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()


async def test_phases_seconds_apart_do_not_make_a_phantom_limit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A balanced car charge must not show up as all of it on L1.

    The meter writes L1, L2 and L3 seconds apart. The new L1 against the old
    L2 and L3 would give a 6.35 kW limit where the real one is 10.35 kW, and
    the plan's window would hold it for half an hour.
    """
    _set_phases(hass, 300, 300, 300)
    entry = await _setup_entry(hass, PHASE_GRID)
    guard = entry.runtime_data.coordinator.phase_guard
    # 3 x 15 A x 230 V: balanced, whatever the load.
    assert guard.import_limit_w == 10350

    await _tick(hass, freezer, 1)
    await _set_phase(hass, "sensor.l1", 2300)
    await _tick(hass, freezer, 3)
    await _set_phase(hass, "sensor.l2", 2300)
    await _tick(hass, freezer, 3)
    await _set_phase(hass, "sensor.l3", 2300)
    # The raw reading is whole again; the window only ever saw the whole one.
    assert guard.currents_a == pytest.approx((10.0, 10.0, 10.0))

    await _tick(hass, freezer, PHASE_GUARD_SKEW_S + 1)
    assert guard.import_limit_w == 10350


async def test_a_load_that_stays_is_let_through_after_the_skew(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The filter hides a dip, not a real overload on one phase."""
    _set_phases(hass, 300, 300, 300)
    entry = await _setup_entry(hass, PHASE_GRID)
    guard = entry.runtime_data.coordinator.phase_guard

    await _set_phase(hass, "sensor.l1", 3800)  # 16.5 A on L1 alone
    assert guard.import_limit_w == 10350  # not yet believed

    await _tick(hass, freezer, PHASE_GUARD_SKEW_S + 1)
    # 3800 W and two 300 W phases at 230 V, worst phase against the 15 A limit.
    amps = (3800 / 230, 300 / 230, 300 / 230)
    expected = (sum(amps) + 3 * 15 - 3 * max(amps)) * 230
    assert guard.import_limit_w == pytest.approx(expected, abs=1)


async def test_a_load_longer_than_the_skew_is_seen_even_if_it_ends_between_checks(
    hass: HomeAssistant, freezer: Any
) -> None:
    _set_phases(hass, 300, 300, 300)
    entry = await _setup_entry(hass, PHASE_GRID)
    guard = entry.runtime_data.coordinator.phase_guard

    await _set_phase(hass, "sensor.l1", 3800)
    await _tick(hass, freezer, PHASE_GUARD_SKEW_S + 2)  # past the skew, between rechecks
    await _set_phase(hass, "sensor.l1", 300)

    assert guard.import_limit_w < 10350


async def test_an_empty_fuse_turns_the_guard_off_whatever_the_phases(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass, None)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "grid"}
    )
    base = {
        "grid_import_max_w": 11000,
        "grid_export_max_w": 11000,
        "optimization_time_step": "15",
    }
    phases = {
        "phase_l1_entity": "sensor.l1",
        "phase_l2_entity": "sensor.l2",
        "phase_l3_entity": "sensor.l3",
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, "advanced": phases}
    )
    assert result["type"] == "menu"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    assert result["type"] == "create_entry"
    assert entry.options["grid"]["main_fuse_a"] is None
    assert entry.options["grid"]["phase_l2_entity"] == "sensor.l2"


async def test_two_phases_with_a_fuse_are_refused(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass, None)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "grid"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "grid_import_max_w": 11000,
            "grid_export_max_w": 11000,
            "optimization_time_step": "15",
            "advanced": {
                "phase_l1_entity": "sensor.l1",
                "phase_l2_entity": "sensor.l2",
                "main_fuse_a": 16,
            },
        },
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "phase_entities_incomplete"}


async def test_a_battery_without_a_power_sensor_raises_a_repair(hass: HomeAssistant) -> None:
    entry = await _setup_entry(
        hass, PHASE_GRID, extra={"battery": {"use_battery": True, "capacity_wh": 10000}}
    )

    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PHASE_CLAMP_OFF)
    assert issue is not None
    assert issue.translation_key == "phase_clamp_off_no_battery_sensor"
    assert entry.runtime_data.coordinator.phase_guard is not None


async def test_no_repair_once_the_battery_is_measured(hass: HomeAssistant) -> None:
    await _setup_entry(
        hass,
        PHASE_GRID,
        extra={
            "battery": {"use_battery": True, "capacity_wh": 10000},
            "battery_power_entity": "sensor.battery_power",
        },
    )

    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PHASE_CLAMP_OFF) is None
