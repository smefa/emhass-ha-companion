"""Day-ahead to MPC redirect for spanning water tanks, and day-ahead prior_heat."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from unittest.mock import AsyncMock

from homeassistant.core import State
from homeassistant.util import dt as dt_util
import pytest

from custom_components.emhass_companion import coordinator as coordinator_module
from custom_components.emhass_companion.configuration import EmhassConfig
from custom_components.emhass_companion.const import (
    ACTION_DAYAHEAD,
    ACTION_MPC,
    CONF_HORIZON_HOURS,
    CONF_TIME_STEP,
    LOAD_TYPE_THERMAL,
    RECURRENCE_DAILY,
    THERMAL_MODEL_ROOM,
    THERMAL_MODEL_WATER_TANK,
)
from custom_components.emhass_companion.models import LastRun
from tests.integration.test_executor import _build


def _configure_spanning_tank(coordinator, *, horizon_hours: int = 48, step_minutes: int = 15):
    coordinator.hass.config_entries.async_update_entry(
        coordinator.config_entry,
        options={
            **coordinator.config_entry.options,
            CONF_HORIZON_HOURS: horizon_hours,
            CONF_TIME_STEP: step_minutes,
        },
    )
    coordinator.config = EmhassConfig.from_entry(coordinator.hass, coordinator.config_entry)
    load = coordinator.loads.all()[0]
    load.load_type = LOAD_TYPE_THERMAL
    load.thermal_model = THERMAL_MODEL_WATER_TANK
    load.tank_volume_litres = 200.0
    load.standby_loss_w = 30.0
    load.comfort_temperature = 50.0
    load.setback_temperature = 40.0
    load.max_temperature = 55.0
    load.draw_start = time(7, 0)
    load.draw_end = time(8, 0)
    load.recurrence = RECURRENCE_DAILY
    load.use_time_window = True
    load.earliest_start = time(8, 45)
    load.latest_end = time(16, 14)
    load.nominal_power_w = 2000.0
    load.temperature_sensor = "sensor.dhw_temp"
    coordinator.hass.states.async_set("sensor.dhw_temp", "48")
    return load


@pytest.mark.usefixtures("stockholm_timezone")
async def test_spanning_water_tank_redirects_dayahead_to_mpc_with_mask(hass, monkeypatch):
    # 08:30 local (CEST, UTC+2), 15-minute steps, 48-hour horizon (192 steps).
    # Window 08:45-16:14 opens at step 1 (08:45) and closes at step 30 (16:00,
    # since 16:14 floors inside 16:00-16:15); day 2 opens at step 97 (08:45)
    # and closes at step 126 (16:00).
    frozen = datetime(2026, 7, 28, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: frozen)

    _executor, coordinator = await _build(hass, with_load=True)
    _configure_spanning_tank(coordinator, horizon_hours=48, step_minutes=15)
    coordinator.backend_version = "0.21.0"
    coordinator.client.async_optimize = AsyncMock(return_value=(LastRun(status="ok"), None))

    await coordinator.async_run(ACTION_DAYAHEAD)

    action, payload = coordinator.client.async_optimize.call_args.args
    assert action == ACTION_MPC
    assert payload["number_of_deferrable_loads"] == 1
    mask = payload["def_availability"][0]
    assert len(mask) == 192
    assert mask[0] == 0.0
    assert mask[1:30] == [1.0] * 29
    assert mask[30:97] == [0.0] * 67  # overnight gap closed
    assert mask[97:126] == [1.0] * 29
    assert mask[126:] == [0.0] * 66
    assert not any("between daily windows" in w for w in coordinator.data.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
async def test_single_window_tank_stays_on_dayahead(hass, monkeypatch):
    # 12-hour horizon from 08:30 local only covers today's 08:45-16:14 window.
    frozen = datetime(2026, 7, 28, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: frozen)

    _executor, coordinator = await _build(hass, with_load=True)
    _configure_spanning_tank(coordinator, horizon_hours=12, step_minutes=15)
    coordinator.backend_version = "0.21.0"
    coordinator.client.async_optimize = AsyncMock(return_value=(LastRun(status="ok"), None))

    await coordinator.async_run(ACTION_DAYAHEAD)

    action, payload = coordinator.client.async_optimize.call_args.args
    assert action == ACTION_DAYAHEAD
    assert "def_availability" not in payload


@pytest.mark.usefixtures("stockholm_timezone")
@pytest.mark.parametrize("reason", ["disabled", "recurrence_delay"])
async def test_parked_spanning_tank_stays_on_dayahead(hass, monkeypatch, reason):
    frozen = datetime(2026, 7, 28, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: frozen)

    _executor, coordinator = await _build(hass, with_load=True)
    load = _configure_spanning_tank(coordinator, horizon_hours=48, step_minutes=15)
    if reason == "disabled":
        load.enabled = False
    else:
        load.minimum_hours_between_runs = 24.0
        load.last_run_end = frozen - timedelta(hours=2)
    coordinator.backend_version = "0.21.0"
    coordinator.client.async_optimize = AsyncMock(return_value=(LastRun(status="ok"), None))

    await coordinator.async_run(ACTION_DAYAHEAD)

    action, payload = coordinator.client.async_optimize.call_args.args
    assert action == ACTION_DAYAHEAD
    assert "def_availability" not in payload


@pytest.mark.usefixtures("stockholm_timezone")
@pytest.mark.parametrize("version", ["0.18.8", None])
async def test_spanning_tank_does_not_redirect_without_0_18_9_backend(hass, monkeypatch, version):
    frozen = datetime(2026, 7, 28, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: frozen)

    _executor, coordinator = await _build(hass, with_load=True)
    _configure_spanning_tank(coordinator, horizon_hours=48, step_minutes=15)
    coordinator.backend_version = version
    coordinator.client.async_optimize = AsyncMock(return_value=(LastRun(status="ok"), None))

    if version is None:
        # Unknown backend fails water-tank preflight; still verify the redirect
        # helper itself does not treat None as 0.18.9+.
        assert coordinator._needs_mpc_for_dayahead(frozen) is False
        return

    await coordinator.async_run(ACTION_DAYAHEAD)

    action, payload = coordinator.client.async_optimize.call_args.args
    assert action == ACTION_DAYAHEAD
    assert "def_availability" not in payload
    assert any("between daily windows" in w for w in coordinator.data.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
async def test_lagged_room_sends_prior_heat_on_dayahead_without_redirecting(hass, monkeypatch):
    frozen = datetime(2026, 7, 28, 6, 30, tzinfo=UTC)
    step = timedelta(minutes=15)
    monkeypatch.setattr(dt_util, "utcnow", lambda: frozen)

    def fake_changes(_hass, _start, _end, entity_id, *_args):
        return {
            entity_id: [
                State(entity_id, "400", last_changed=frozen - 2 * step),
                State(entity_id, "1200", last_changed=frozen - step),
            ]
        }

    class FakeRecorder:
        async def async_add_executor_job(self, job):
            return job()

    monkeypatch.setattr(coordinator_module, "get_instance", lambda _hass: FakeRecorder())
    monkeypatch.setattr(coordinator_module.history, "state_changes_during_period", fake_changes)

    _executor, coordinator = await _build(hass, with_load=True)
    coordinator.hass.config_entries.async_update_entry(
        coordinator.config_entry,
        options={
            **coordinator.config_entry.options,
            CONF_HORIZON_HOURS: 24,
            CONF_TIME_STEP: 15,
        },
    )
    coordinator.config = EmhassConfig.from_entry(coordinator.hass, coordinator.config_entry)
    load = coordinator.loads.all()[0]
    load.load_type = LOAD_TYPE_THERMAL
    load.thermal_model = THERMAL_MODEL_ROOM
    load.thermal_inertia = 0.5  # 2 steps at 15 min
    load.nominal_power_w = 2000.0
    load.temperature_sensor = "sensor.room_temp"
    load.power_sensor = "sensor.room_heat_power"
    hass.states.async_set("sensor.room_temp", "20.5")
    hass.states.async_set("sensor.room_heat_power", "1200")
    coordinator.backend_version = "0.21.0"
    coordinator.client.async_optimize = AsyncMock(return_value=(LastRun(status="ok"), None))

    await coordinator.async_run(ACTION_DAYAHEAD)

    action, payload = coordinator.client.async_optimize.call_args.args
    assert action == ACTION_DAYAHEAD
    assert payload["def_load_config"][0]["thermal_config"]["prior_heat"] == [400.0, 1200.0]
