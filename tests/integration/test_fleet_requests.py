"""The coordinator's request side for a multi-inverter site: one PV fetch per array."""

from datetime import timedelta
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import ACTION_MPC, DOMAIN
from custom_components.emhass_companion.coordinator import EmhassCoordinator
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.fleet import (
    Battery,
    ForecastSource,
    Inverter,
    PVArray,
    Topology,
    build_topology,
)
from custom_components.emhass_companion.models import Point, Series
from custom_components.emhass_companion.profiles import async_load_profiles

PV_ZERO = "pv/solcast"
PV_ONE = "pv/forecast_solar"
PV_TWO = "pv/generic_attribute"
BATTERY_ZERO_SOC = "sensor.battery_zero_soc"
BATTERY_ONE_SOC = "sensor.battery_one_soc"


def _series(value: float) -> Series:
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    return Series(Point(start + timedelta(minutes=30 * i), value) for i in range(120))


async def _coordinator(
    hass: HomeAssistant, monkeypatch, topology: Topology | None
) -> EmhassCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            "battery": {
                "use_battery": True,
                "capacity_wh": 10000,
                "charge_power_max_w": 3000,
                "discharge_power_max_w": 3000,
            },
            "pv": {"profile": PV_ZERO},
            "soc_entity": BATTERY_ZERO_SOC,
        },
    )
    entry.add_to_hass(hass)
    registry = DeferrableRegistry(hass, entry)
    registry.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), registry)
    coordinator.backend_version = "0.19.0"
    coordinator.profiles = (await async_load_profiles(hass)).profiles
    if topology is not None:
        monkeypatch.setattr(
            "custom_components.emhass_companion.coordinator.build_topology_from_entry",
            lambda _entry, **_kw: topology,
        )
    hass.states.async_set(BATTERY_ZERO_SOC, "40")
    hass.states.async_set(BATTERY_ONE_SOC, "80")
    return coordinator


def _fleet() -> Topology:
    return Topology(
        inverters=(
            Inverter.new_ac_coupled(
                id="inverter_0", name="A", ac_output_max_w=3000, ac_input_max_w=3000
            ),
            Inverter.new_ac_coupled(
                id="inverter_1", name="B", ac_output_max_w=3000, ac_input_max_w=3000
            ),
            Inverter(id="inverter_2", name="Solis", ac_output_max_w=5000),
        ),
        batteries=(
            Battery(
                id="battery_0",
                inverter_id="inverter_0",
                capacity_wh=10000,
                charge_power_max_w=3000,
                discharge_power_max_w=3000,
                soc_entity=BATTERY_ZERO_SOC,
            ),
            Battery(
                id="battery_1",
                inverter_id="inverter_1",
                capacity_wh=10000,
                charge_power_max_w=3000,
                discharge_power_max_w=3000,
                soc_entity=BATTERY_ONE_SOC,
            ),
        ),
        pv_arrays=(
            PVArray(id="pv_array_0", inverter_id="inverter_2", forecast=ForecastSource(PV_ZERO)),
            PVArray(
                id="pv_array_1",
                inverter_id="inverter_2",
                forecast=ForecastSource(PV_ONE, {"estimate": "p50"}),
            ),
            PVArray(id="pv_array_2", inverter_id="inverter_1", forecast=ForecastSource(PV_TWO)),
        ),
    )


async def test_an_unavailable_battery_soc_sensor_fails_the_run_instead_of_guessing(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator = await _coordinator(hass, monkeypatch, _fleet())

    async def fake_series(selection, kind):
        return _series(1000.0 if kind == "pv" else 0.0)

    monkeypatch.setattr(coordinator, "_series", fake_series)
    hass.states.async_set(BATTERY_ONE_SOC, "unavailable")

    with pytest.raises(UpdateFailed, match="No SOC reading for battery_1"):
        await coordinator._build(ACTION_MPC)


async def test_each_pv_array_is_fetched_once_with_its_own_selection(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator = await _coordinator(hass, monkeypatch, _fleet())
    values = {PV_ZERO: 1000.0, PV_ONE: 300.0, PV_TWO: 200.0}
    fetched: list[tuple[str | None, dict]] = []

    async def fake_series(selection, kind):
        if kind == "pv":
            fetched.append((selection.key, selection.options))
            return _series(values[selection.key])
        return _series(0.0)

    monkeypatch.setattr(coordinator, "_series", fake_series)

    inputs, result = await coordinator._build(ACTION_MPC)

    assert sorted(key for key, _ in fetched) == [PV_ONE, PV_TWO, PV_ZERO]
    assert dict(fetched)[PV_ONE] == {"estimate": "p50"}
    assert set(inputs.pv_array_series) == {"pv_array_1", "pv_array_2"}
    forecast = result.payload["pv_power_forecast"]
    assert [bool(entry) for entry in forecast] == [False, True, True]
    assert result.payload["soc_init"] == [0.4, 0.8]
    assert result.payload["number_of_batteries"] == 2
    assert len(result.payload["soc_final"]) == 2
    assert result.payload["soc_final"][0] == result.payload["soc_final"][1]


async def test_single_inverter_site_fetches_its_one_pv_series(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator = await _coordinator(hass, monkeypatch, None)
    assert len(build_topology(coordinator.config_entry.options).inverters) == 1
    fetched: list[str | None] = []

    async def fake_series(selection, kind):
        if kind == "pv":
            fetched.append(selection.key)
        return _series(500.0)

    monkeypatch.setattr(coordinator, "_series", fake_series)

    inputs, result = await coordinator._build(ACTION_MPC)

    assert fetched == [PV_ZERO]
    assert inputs.pv_array_series == {}
    assert inputs.battery_soc == {}
    assert "number_of_inverters" not in result.payload
    assert isinstance(result.payload["soc_init"], float)
    assert isinstance(result.payload["battery_nominal_energy_capacity"], int | float)


async def test_an_extra_array_is_fetched_when_the_primary_pv_is_not_configured(
    hass: HomeAssistant, monkeypatch
) -> None:
    fleet = _fleet()
    fleet = Topology(
        inverters=fleet.inverters,
        batteries=fleet.batteries,
        pv_arrays=(fleet.pv_arrays[1],),
    )
    coordinator = await _coordinator(hass, monkeypatch, fleet)

    async def fake_series(selection, kind):
        return _series(300.0 if kind == "pv" and selection.key == PV_ONE else 0.0)

    monkeypatch.setattr(coordinator, "_series", fake_series)

    inputs, result = await coordinator._build(ACTION_MPC)

    assert set(inputs.pv_array_series) == {"pv_array_1"}
    assert result.payload["pv_plant_inverter_index"] == [2]
    assert [bool(entry) for entry in result.payload["pv_power_forecast"]] == [False, False, True]
