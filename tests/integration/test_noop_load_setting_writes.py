"""Same-value writes to load settings are no-ops and do not queue solves."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    CONF_HOT_WATER_PERIODS,
    DOMAIN,
    SUBENTRY_TYPE_THERMAL,
)
from custom_components.emhass_companion.coordinator import EmhassCoordinator
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.hot_water_plan import (
    PeriodEnabled,
    PeriodEnergy,
    async_set_plan,
)
from custom_components.emhass_companion.number import LOAD_NUMBERS, LoadNumber
from custom_components.emhass_companion.select import LoadRecurrenceSelect
from custom_components.emhass_companion.text import LoadPowerText
from custom_components.emhass_companion.time import DEFAULT_EARLIEST, LOAD_TIMES, LoadTime


def _setup_load(hass, *, subentry_type="deferrable_load", data=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        subentries_data=[
            {
                "subentry_type": subentry_type,
                "title": "Load",
                "unique_id": "load",
                "data": data or {"recurrence": "on_demand", "nominal_power_w": 2000},
            }
        ],
    )
    entry.add_to_hass(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.async_request_settings_refresh = AsyncMock()
    load = loads.all()[0]
    load.enabled = True
    return entry, coordinator, load


async def test_number_same_value_is_noop_and_change_refreshes(hass):
    _, coordinator, load = _setup_load(hass)
    load.operating_hours = 7.0
    notified = Mock()
    load.add_listener(notified)

    hours = LoadNumber(
        coordinator, load, next(d for d in LOAD_NUMBERS if d.key == "operating_hours")
    )
    hours.hass = hass

    await hours.async_set_native_value(7)
    assert load.battery_lockout_stale_before is None
    notified.assert_not_called()
    coordinator.async_request_settings_refresh.assert_not_awaited()

    await hours.async_set_native_value(8)
    assert load.operating_hours == 8
    assert load.battery_lockout_stale_before is not None
    notified.assert_called_once()
    coordinator.async_request_settings_refresh.assert_awaited_once()


async def test_number_int_coercion_and_float_unit_roundoff_are_noops(hass):
    _, coordinator, load = _setup_load(
        hass,
        subentry_type=SUBENTRY_TYPE_THERMAL,
        data={
            "thermal_model": "room",
            "nominal_power_w": 2000,
            "comfort_temperature": 19.5,
            "setback_temperature": 17.0,
            "max_temperature": 24.0,
            "temperature_sensor": "sensor.room_temp",
            "control_entity": "switch.heater",
        },
    )
    load.max_startups = 2
    notified = Mock()
    load.add_listener(notified)

    max_startups = LoadNumber(
        coordinator, load, next(d for d in LOAD_NUMBERS if d.key == "max_startups")
    )
    max_startups.hass = hass
    await max_startups.async_set_native_value(2.0)
    coordinator.async_request_settings_refresh.assert_not_awaited()

    comfort = LoadNumber(
        coordinator, load, next(d for d in LOAD_NUMBERS if d.key == "comfort_temperature")
    )
    comfort.hass = hass
    # 67.1 °F converts to 19.499999999999996 °C in Home Assistant.
    with patch.object(comfort, "_check_thermal_reachability") as check_reachability:
        await comfort.async_set_native_value((67.1 - 32.0) * 5.0 / 9.0)
        check_reachability.assert_called_once()

    assert load.battery_lockout_stale_before is None
    notified.assert_not_called()
    coordinator.async_request_settings_refresh.assert_not_awaited()


async def test_time_fallback_write_to_unset_field_refreshes_then_repeat_is_noop(hass):
    _, coordinator, load = _setup_load(hass)
    assert load.earliest_start is None
    notified = Mock()
    load.add_listener(notified)

    earliest = LoadTime(coordinator, load, next(d for d in LOAD_TIMES if d.key == "earliest_start"))
    assert earliest.native_value == DEFAULT_EARLIEST

    # First write sets the previously unset field even though it matches the display fallback.
    await earliest.async_set_value(DEFAULT_EARLIEST)
    assert load.earliest_start == DEFAULT_EARLIEST
    assert load.battery_lockout_stale_before is not None
    notified.assert_called_once()
    coordinator.async_request_settings_refresh.assert_awaited_once()

    load.battery_lockout_stale_before = None
    notified.reset_mock()
    coordinator.async_request_settings_refresh.reset_mock()

    # Second write of the same time is now a no-op.
    await earliest.async_set_value(DEFAULT_EARLIEST)
    assert load.battery_lockout_stale_before is None
    notified.assert_not_called()
    coordinator.async_request_settings_refresh.assert_not_awaited()


async def test_recurrence_same_value_is_noop(hass):
    _, coordinator, load = _setup_load(hass)
    load.requested = True
    notified = Mock()
    load.add_listener(notified)

    recurrence = LoadRecurrenceSelect(coordinator, load)
    await recurrence.async_select_option("on_demand")

    assert load.requested is True
    assert load.battery_lockout_stale_before is None
    notified.assert_not_called()
    coordinator.async_request_settings_refresh.assert_not_awaited()


async def test_power_text_same_value_is_noop_and_validates_first(hass):
    _, coordinator, load = _setup_load(hass)
    notified = Mock()
    load.add_listener(notified)

    power = LoadPowerText(coordinator, load)
    await power.async_set_value("2000.0")
    assert load.battery_lockout_stale_before is None
    notified.assert_not_called()
    coordinator.async_request_settings_refresh.assert_not_awaited()

    # Real change to a 2-stage sequence refreshes.
    load.operating_hours = 1.0
    await power.async_set_value("2000, 1500")
    coordinator.async_request_settings_refresh.assert_awaited_once()

    load.battery_lockout_stale_before = None
    coordinator.async_request_settings_refresh.reset_mock()
    await power.async_set_value("2000,1500")
    assert load.battery_lockout_stale_before is None
    coordinator.async_request_settings_refresh.assert_not_awaited()

    # Validation still runs ahead of the equality check if runtime/timestep changed.
    load.operating_hours = 0.25
    with pytest.raises(ServiceValidationError):
        await power.async_set_value("2000, 1500")


async def test_hot_water_plan_same_value_canonical_comparison_and_malformed_repair(hass):
    entry, coordinator, load = _setup_load(
        hass,
        subentry_type=SUBENTRY_TYPE_THERMAL,
        data={
            "thermal_model": "water_tank",
            "tank_volume_litres": 200,
            "nominal_power_w": 2000,
            "standby_loss_w": 50,
            # Non-canonical stored dict: omits optional blank "name" and "enabled".
            CONF_HOT_WATER_PERIODS: [
                {"draw_start": "07:00:00", "draw_end": "08:00:00", "draw_energy_kwh": 2.0}
            ],
            "comfort_temperature": 45,
            "setback_temperature": 40,
            "max_temperature": 60,
            "temperature_sensor": "sensor.tank_temp",
            "control_entity": "switch.tank_heater",
        },
    )
    notified = Mock()
    load.add_listener(notified)

    enabled = PeriodEnabled(coordinator, load, 0)
    energy = PeriodEnergy(coordinator, load, 0)

    with patch.object(
        hass.config_entries,
        "async_update_subentry",
        wraps=hass.config_entries.async_update_subentry,
    ) as update_subentry:
        await enabled.async_turn_on()
        await energy.async_set_native_value(2.0)
        update_subentry.assert_not_called()
        assert load.battery_lockout_stale_before is None
        notified.assert_not_called()
        coordinator.async_request_settings_refresh.assert_not_awaited()

        # Real change persists and queues a refresh.
        await energy.async_set_native_value(2.5)
        update_subentry.assert_called_once()
        coordinator.async_request_settings_refresh.assert_awaited_once()

        # Malformed stored data can still be repaired by a valid replacement.
        update_subentry.reset_mock()
        coordinator.async_request_settings_refresh.reset_mock()
        load.hot_water_periods = [{"bad": "data"}]
        await async_set_plan(
            coordinator,
            load,
            [{"draw_start": "07:00:00", "draw_end": "08:00:00", "draw_energy_kwh": 2.5}],
        )
        update_subentry.assert_called_once()
        coordinator.async_request_settings_refresh.assert_awaited_once()
        assert entry.subentries[load.subentry_id].data[CONF_HOT_WATER_PERIODS][0]["name"] == ""
