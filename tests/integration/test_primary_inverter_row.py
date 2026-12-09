"""The first inverter's row on the integration page of a multi-inverter install."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.config_flow import (
    EmhassCompanionConfigFlow,
    async_primary_inverter_title,
)
from custom_components.emhass_companion.const import (
    CONF_FLEET_ENABLED,
    DOMAIN,
    SUBENTRY_TYPE_INVERTER,
    SUBENTRY_TYPE_PRIMARY_INVERTER,
)
from custom_components.emhass_companion.fleet import (
    build_topology_from_entry,
    primary_inverter_subentry_id,
)
from custom_components.emhass_companion.models import LastRun

OPTIONS = {
    "battery": {
        "use_battery": True,
        "capacity_wh": 10000,
        "charge_power_max_w": 3000,
        "discharge_power_max_w": 3000,
        "hybrid_inverter": True,
        "inverter_ac_output_max_w": 5000,
    },
    "soc_entity": "sensor.soc",
    "pv": {"profile": "pv/solcast", "profile_options": {}},
}


def _client() -> AsyncMock:
    client = AsyncMock(spec=EmhassClient)
    client.async_get_version = AsyncMock(return_value="0.19.0")
    client.base_url = "http://localhost:5000"
    client.async_optimize = AsyncMock(return_value=(LastRun(status="no-run"), None))
    return client


@pytest.fixture(autouse=True)
def _emhass_stub():
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        patch(
            "custom_components.emhass_companion.schedule.Scheduler.async_run_initial",
            new=AsyncMock(),
        ),
    ):
        yield


async def _setup(hass: HomeAssistant, options: dict) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_a_single_inverter_install_has_no_row(hass: HomeAssistant) -> None:
    entry = await _setup(hass, OPTIONS)

    assert primary_inverter_subentry_id(entry) is None
    assert SUBENTRY_TYPE_PRIMARY_INVERTER not in (
        EmhassCompanionConfigFlow.async_get_supported_subentry_types(entry)
    )


async def test_a_multi_inverter_install_gets_one_row_without_a_reload(
    hass: HomeAssistant,
) -> None:
    entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})

    subentry = entry.subentries[primary_inverter_subentry_id(entry)]
    assert subentry.title == "Inverter 1"
    assert dict(subentry.data) == {}
    assert SUBENTRY_TYPE_PRIMARY_INVERTER in (
        EmhassCompanionConfigFlow.async_get_supported_subentry_types(entry)
    )

    runtime = entry.runtime_data
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data is not runtime
    assert [s.subentry_type for s in entry.subentries.values()] == [SUBENTRY_TYPE_PRIMARY_INVERTER]

    # Not an extra inverter: the fleet topology is the one it always was.
    assert len(build_topology_from_entry(entry).inverters) == 1


async def test_a_pv_only_install_gets_no_row(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {"pv": OPTIONS["pv"], CONF_FLEET_ENABLED: True})

    assert primary_inverter_subentry_id(entry) is None


async def test_adding_the_row_by_hand_only_restores_a_deleted_one(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_PRIMARY_INVERTER), context={"source": SOURCE_USER}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"

    hass.config_entries.async_remove_subentry(entry, primary_inverter_subentry_id(entry))
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_PRIMARY_INVERTER), context={"source": SOURCE_USER}
    )
    assert result["type"] == "create_entry"
    assert result["title"] == "Inverter 1"


async def test_renaming_the_row_changes_nothing_else(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
    options = dict(entry.options)
    runtime = entry.runtime_data

    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_PRIMARY_INVERTER),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": primary_inverter_subentry_id(entry)},
    )
    assert flow["type"] == "menu"
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"next_step_id": "name"}
    )
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"name": "House (SPA1)"}
    )
    await hass.async_block_till_done()

    assert flow["type"] == "abort"
    assert entry.subentries[primary_inverter_subentry_id(entry)].title == "House (SPA1)"
    assert dict(entry.options) == options
    assert entry.runtime_data is runtime


async def test_the_row_edits_the_same_options_as_the_configure_menu(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
    runtime = entry.runtime_data

    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_PRIMARY_INVERTER),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": primary_inverter_subentry_id(entry)},
    )
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"next_step_id": "inverter_settings"}
    )
    assert flow["step_id"] == "inverter_settings"
    flow = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"inverter_ac_output_max_w": 4200, "advanced": {}}
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert flow["type"] == "abort"
    assert flow["reason"] == "reconfigure_successful"
    assert entry.options["battery"]["inverter_ac_output_max_w"] == 4200
    assert entry.runtime_data is not runtime
    assert [s.subentry_type for s in entry.subentries.values()] == [SUBENTRY_TYPE_PRIMARY_INVERTER]
    assert SUBENTRY_TYPE_INVERTER not in {s.subentry_type for s in entry.subentries.values()}


async def test_the_default_title_drops_the_connection_part(hass: HomeAssistant) -> None:
    options = {"inverter": {"profile": "inverter/growatt_spa_modbus"}}
    assert await async_primary_inverter_title(hass, options) == "Growatt SPA 3000-6000TL-BL"


async def test_the_configure_menu_points_at_the_row_only_while_it_exists(
    hass: HomeAssistant,
) -> None:
    single = await _setup(hass, OPTIONS)
    menu = await hass.config_entries.options.async_init(single.entry_id)
    assert {"battery", "inverter_settings", "inverter"} <= set(menu["menu_options"])
    assert "primary_inverter" not in menu["menu_options"]
    hass.config_entries.options.async_abort(menu["flow_id"])


async def test_a_multi_inverter_menu_swaps_three_entries_for_a_pointer(
    hass: HomeAssistant,
) -> None:
    entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})

    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert menu["type"] == "menu"
    assert "primary_inverter" in menu["menu_options"]
    assert not {"battery", "inverter_settings", "inverter"} & set(menu["menu_options"])
    assert {"load", "pv", "grid", "tariff", "advanced"} <= set(menu["menu_options"])

    form = await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": "primary_inverter"}
    )
    assert form["type"] == "form"
    assert form["description_placeholders"] == {"name": "Inverter 1"}
    back = await hass.config_entries.options.async_configure(form["flow_id"], {})
    assert back["type"] == "menu"
    hass.config_entries.options.async_abort(back["flow_id"])
