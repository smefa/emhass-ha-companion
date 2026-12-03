"""Pre-filling Companion forms from the Energy dashboard's preferences."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.emhass_companion.const import (
    CONF_BATTERY_CHARGE_ENERGY_ENTITY,
    CONF_BATTERY_DISCHARGE_ENERGY_ENTITY,
    CONF_BATTERY_POWER_ENTITY,
    CONF_SOC_ENTITY,
)
from custom_components.emhass_companion.metering import (
    async_energy_battery_defaults,
    async_energy_dashboard_defaults,
)

MANAGER = "homeassistant.components.energy.data.async_get_manager"


def _prefs(*sources):
    return AsyncMock(return_value=SimpleNamespace(data={"energy_sources": list(sources)}))


@pytest.fixture
def sensors(hass):
    for entity_id in (
        "sensor.bat_in",
        "sensor.bat_out",
        "sensor.bat_from_grid",
        "sensor.bat_from_solar",
        "sensor.bat_to_home",
        "sensor.bat_to_grid",
        "sensor.bat_soc",
        "sensor.bat_power",
    ):
        hass.states.async_set(entity_id, "1")
    hass.states.async_set("sensor.bat_capacity", "9500", {"unit_of_measurement": "Wh"})


async def test_total_battery_meters_still_suggested(hass, sensors):
    battery = {
        "type": "battery",
        "stat_energy_from": "sensor.bat_out",
        "stat_energy_to": "sensor.bat_in",
    }
    with patch(MANAGER, _prefs(battery)):
        defaults = await async_energy_dashboard_defaults(hass)
    assert defaults[CONF_BATTERY_DISCHARGE_ENERGY_ENTITY] == "sensor.bat_out"
    assert defaults[CONF_BATTERY_CHARGE_ENERGY_ENTITY] == "sensor.bat_in"


async def test_per_direction_battery_suggests_single_sensor_directions(hass, sensors):
    battery = {
        "type": "battery",
        "stat_energy_from_solar": "sensor.bat_from_solar",
        "stat_energy_to_home": "sensor.bat_to_home",
        "stat_energy_to_grid": "sensor.bat_to_grid",
    }
    with patch(MANAGER, _prefs(battery)):
        defaults = await async_energy_dashboard_defaults(hass)
    # Charge is measured by one sensor; discharge is split over two, and either
    # alone would undercount, so it is left for the user.
    assert defaults[CONF_BATTERY_CHARGE_ENERGY_ENTITY] == "sensor.bat_from_solar"
    assert CONF_BATTERY_DISCHARGE_ENERGY_ENTITY not in defaults


async def test_battery_form_defaults_from_single_battery(hass, sensors):
    battery = {
        "type": "battery",
        "stat_energy_from": "sensor.bat_out",
        "stat_energy_to": "sensor.bat_in",
        "stat_soc": "sensor.bat_soc",
        "stat_rate": "sensor.bat_power",
        "entity_capacity": "sensor.bat_capacity",
    }
    with patch(MANAGER, _prefs(battery)):
        defaults = await async_energy_battery_defaults(hass)
    assert defaults == {
        CONF_SOC_ENTITY: "sensor.bat_soc",
        CONF_BATTERY_POWER_ENTITY: "sensor.bat_power",
        "capacity_wh": 9500,
    }


async def test_battery_form_typed_capacity_and_missing_entities(hass, sensors):
    battery = {"type": "battery", "capacity": 10.24, "stat_soc": "sensor.gone"}
    with patch(MANAGER, _prefs(battery)):
        defaults = await async_energy_battery_defaults(hass)
    assert defaults == {"capacity_wh": 10240}


async def test_battery_form_unavailable_capacity_sensor_falls_back(hass, sensors):
    hass.states.async_set("sensor.bat_capacity", "unavailable", {"unit_of_measurement": "kWh"})
    battery = {"type": "battery", "entity_capacity": "sensor.bat_capacity", "capacity": 5}
    with patch(MANAGER, _prefs(battery)):
        defaults = await async_energy_battery_defaults(hass)
    assert defaults == {"capacity_wh": 5000}


async def test_battery_form_no_suggestion_for_several_batteries(hass, sensors):
    one = {"type": "battery", "stat_soc": "sensor.bat_soc", "capacity": 5}
    with patch(MANAGER, _prefs(one, dict(one))):
        assert await async_energy_battery_defaults(hass) == {}


async def test_no_energy_prefs_gives_no_suggestions(hass):
    with patch(MANAGER, AsyncMock(side_effect=RuntimeError("no energy"))):
        assert await async_energy_battery_defaults(hass) == {}
        assert await async_energy_dashboard_defaults(hass) == {}
