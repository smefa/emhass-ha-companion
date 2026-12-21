"""The multi-battery beta GUI: the Advanced toggle and the Inverter subentry."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.config_flow import EmhassCompanionConfigFlow
from custom_components.emhass_companion.const import (
    CONF_FLEET_ENABLED,
    CONF_SOLVER_MIP_REL_GAP,
    CONF_SOLVER_TIMEOUT,
    DOMAIN,
    SUBENTRY_TYPE_INVERTER,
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


def _no_startup_run():
    """A fleet site has no PV forecast here, so the startup run would only retry."""
    return patch(
        "custom_components.emhass_companion.schedule.Scheduler.async_run_initial",
        new=AsyncMock(),
    )


def _client(version: str = "0.19.0") -> AsyncMock:
    client = AsyncMock(spec=EmhassClient)
    client.async_get_version = AsyncMock(return_value=version)
    client.base_url = "http://localhost:5000"
    client.async_optimize = AsyncMock(return_value=(LastRun(status="no-run"), None))
    return client


async def _setup(hass: HomeAssistant, options: dict | None = None, **entry_kwargs):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000", **entry_kwargs.pop("data", {})},
        options=OPTIONS if options is None else options,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _add_battery_inverter(
    hass: HomeAssistant, entry, name: str = "Growatt 2", control: dict | None = None
) -> dict:
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": name, "has_battery": True, "has_solar": False},
    )
    assert result["step_id"] == "battery"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "capacity_wh": 8000,
            "charge_power_max_w": 3000,
            "discharge_power_max_w": 3000,
            "soc_entity": "sensor.growatt2_soc",
            "advanced": {"soc_min": 15, "soc_max": 95, "soc_target": 60},
        },
    )
    assert result["step_id"] == "control"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"profile": control["profile"]} if control else {}
    )
    if control:
        assert result["step_id"] == "control_options"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], control["options"]
        )
    assert result["step_id"] == "limits"
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"inverter_ac_output_max_w": 3000, "inverter_ac_input_max_w": 3000, "advanced": {}},
    )


async def test_the_inverter_type_is_hidden_until_the_toggle_is_on(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass)
        assert SUBENTRY_TYPE_INVERTER not in (
            EmhassCompanionConfigFlow.async_get_supported_subentry_types(entry)
        )

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "advanced"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SOLVER_TIMEOUT: 45,
                CONF_SOLVER_MIP_REL_GAP: 0.01,
                CONF_FLEET_ENABLED: True,
            },
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()

        assert entry.options[CONF_FLEET_ENABLED] is True
        assert SUBENTRY_TYPE_INVERTER in (
            EmhassCompanionConfigFlow.async_get_supported_subentry_types(entry)
        )


async def test_adding_an_inverter_builds_the_topology_and_reloads(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        before = entry.runtime_data

        result = await _add_battery_inverter(hass, entry)
        assert result["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.runtime_data is not before
        topology = build_topology_from_entry(entry)
        assert [battery.name for battery in topology.batteries] == ["Battery", "Growatt 2"]
        assert topology.batteries[1].soc_min == 0.15
        assert topology.batteries[1].soc_entity == "sensor.growatt2_soc"
        assert topology.inverters[1].efficiency_dc_ac == 0.95

        # Editing one section from the menu reloads too and leaves the rest intact.
        reloaded = entry.runtime_data
        subentry_id = next(
            sid
            for sid, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_TYPE_INVERTER
        )
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        assert flow["type"] == "menu"
        assert flow["step_id"] == "reconfigure"
        assert flow["menu_options"] == ["details", "battery", "limits", "control"]

        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "battery"}
        )
        assert flow["step_id"] == "battery"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {
                "capacity_wh": 9000,
                "charge_power_max_w": 3000,
                "discharge_power_max_w": 3000,
                "advanced": {},
            },
        )
        assert flow["type"] == "abort"
        assert flow["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()

        assert entry.runtime_data is not reloaded
        updated = build_topology_from_entry(entry)
        assert updated.batteries[1].capacity_wh == 9000
        assert updated.inverters[1].ac_output_max_w == 3000
        assert updated.inverters[1].ac_input_max_w == 3000


async def test_the_inverter_type_stays_for_existing_inverters_after_the_toggle_goes_off(
    hass: HomeAssistant,
) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        await _add_battery_inverter(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)

        hass.config_entries.async_update_entry(entry, options=dict(OPTIONS))
        assert SUBENTRY_TYPE_INVERTER in (
            EmhassCompanionConfigFlow.async_get_supported_subentry_types(entry)
        )


async def test_an_old_emhass_refuses_the_inverter_flow(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client("0.18.9")),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        coordinator = entry.runtime_data.coordinator
        coordinator.backend_version = "0.18.9"

        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "emhass_too_old"


async def test_an_inverter_needs_a_battery_or_solar(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {"name": "Empty", "has_battery": False, "has_solar": False},
        )

    assert result["errors"] == {"base": "nothing_attached"}


async def test_a_solar_only_inverter_can_take_over_the_existing_array(
    hass: HomeAssistant,
) -> None:
    pv_options = {
        **OPTIONS,
        CONF_FLEET_ENABLED: True,
    }
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, pv_options)
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
        )
        assert "use_primary_pv" in {str(key) for key in result["data_schema"].schema}
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {"name": "Solis", "has_battery": False, "has_solar": True, "use_primary_pv": True},
        )
        assert result["step_id"] == "limits"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"inverter_ac_output_max_w": 5000, "advanced": {}}
        )
        assert result["type"] == "create_entry"

        topology = build_topology_from_entry(entry)
        assert topology.pv_arrays[0].inverter_id.startswith("inverter_")
        assert topology.pv_arrays[0].inverter_id != "inverter_0"

        # The array is taken: a second inverter is no longer offered it.
        second = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
        )
        assert "use_primary_pv" not in {str(key) for key in second["data_schema"].schema}
        hass.config_entries.subentries.async_abort(second["flow_id"])
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_hybrid_toggle_is_hidden_with_more_than_one_inverter(
    hass: HomeAssistant,
) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})

        async def shown_fields() -> set[str]:
            result = await hass.config_entries.subentries.async_init(
                (entry.entry_id, "primary_inverter"),
                context={
                    "source": SOURCE_RECONFIGURE,
                    "subentry_id": primary_inverter_subentry_id(entry),
                },
            )
            result = await hass.config_entries.subentries.async_configure(
                result["flow_id"], {"next_step_id": "inverter_settings"}
            )
            hass.config_entries.subentries.async_abort(result["flow_id"])
            return {str(key) for key in result["data_schema"].schema}

        assert "hybrid_inverter" in await shown_fields()

        await _add_battery_inverter(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert "hybrid_inverter" not in await shown_fields()


async def test_an_extra_inverter_can_be_given_a_control_profile(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        result = await _add_battery_inverter(
            hass,
            entry,
            control={
                "profile": "inverter/generic_script",
                "options": {"self_consume_script": "script.growatt_self"},
            },
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)

        extra = build_topology_from_entry(entry).inverters[1]
        assert extra.control_profile == "inverter/generic_script"
        assert extra.options_dict()["self_consume_script"] == "script.growatt_self"
        # Inverter 0 keeps its own (legacy) selection, untouched.
        assert build_topology_from_entry(entry).inverters[0].control_profile is None


async def test_primary_emhass_native_pv_blocks_a_second_inverter(hass: HomeAssistant) -> None:
    options = {**OPTIONS, CONF_FLEET_ENABLED: True, "pv": {"profile": "pv/emhass_native"}}
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, options)
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "primary_pv_native"


async def test_fleet_site_hides_emhass_native_from_the_solar_picker(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        await _add_battery_inverter(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "pv"}
        )

    assert result["step_id"] == "pv"
    offered = {
        option["value"]
        for field in result["data_schema"].schema.values()
        for option in getattr(field, "config", {}).get("options", [])
    }
    assert offered
    assert "pv/emhass_native" not in offered


async def test_reconfigure_menu_edits_each_section_independently(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        await _add_battery_inverter(
            hass,
            entry,
            name="SPA2",
            control={
                "profile": "inverter/generic_script",
                "options": {"self_consume_script": "script.spa2_self"},
            },
        )
        await hass.async_block_till_done(wait_background_tasks=True)

        subentry_id = next(
            sid
            for sid, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_TYPE_INVERTER
        )

        # 1. Rename via details without stepping through battery/control/limits.
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        assert flow["type"] == "menu"
        assert flow["menu_options"] == ["details", "battery", "limits", "control"]
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "details"}
        )
        assert flow["step_id"] == "details"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {"name": "SPA2 Renamed", "has_battery": True, "has_solar": False},
        )
        assert flow["type"] == "abort"
        assert flow["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.subentries[subentry_id].title == "SPA2 Renamed"
        topo = build_topology_from_entry(entry)
        assert topo.batteries[1].capacity_wh == 8000
        assert topo.inverters[1].control_profile == "inverter/generic_script"

        # 2. Edit inverter limits alone.
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "limits"}
        )
        assert flow["step_id"] == "limits"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {"inverter_ac_output_max_w": 3600, "inverter_ac_input_max_w": 2500, "advanced": {}},
        )
        assert flow["type"] == "abort"
        assert flow["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        topo = build_topology_from_entry(entry)
        assert topo.inverters[1].ac_output_max_w == 3600
        assert topo.inverters[1].ac_input_max_w == 2500
        assert topo.batteries[1].capacity_wh == 8000
        assert topo.inverters[1].control_profile == "inverter/generic_script"

        # 3. Clear inverter profile (advisory only) without touching battery or limits.
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "control"}
        )
        assert flow["step_id"] == "control"
        flow = await hass.config_entries.subentries.async_configure(flow["flow_id"], {})
        assert flow["type"] == "abort"
        assert flow["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        topo = build_topology_from_entry(entry)
        assert topo.inverters[1].control_profile is None
        assert topo.inverters[1].ac_output_max_w == 3600
        assert topo.batteries[1].capacity_wh == 8000


async def test_reconfigure_menu_adapts_to_inverter_equipment_and_newly_enabled_parts(
    hass: HomeAssistant,
) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})

        # Add a solar-only inverter that takes over the primary PV array.
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {"name": "Solis", "has_battery": False, "has_solar": True, "use_primary_pv": True},
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"inverter_ac_output_max_w": 5000, "advanced": {}}
        )
        assert flow["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)

        subentry_id = next(
            sid
            for sid, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_TYPE_INVERTER
        )

        # Solar-only using primary PV only shows details and limits.
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        assert flow["type"] == "menu"
        assert flow["menu_options"] == ["details", "limits"]

        # Enabling a battery on it prompts only the newly needed battery + control steps.
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "details"}
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {
                "name": "Solis Hybrid",
                "has_battery": True,
                "has_solar": True,
                "use_primary_pv": True,
            },
        )
        assert flow["step_id"] == "battery"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {
                "capacity_wh": 10000,
                "charge_power_max_w": 3000,
                "discharge_power_max_w": 3000,
                "soc_entity": "sensor.solis_soc",
                "advanced": {},
            },
        )
        assert flow["step_id"] == "control"
        flow = await hass.config_entries.subentries.async_configure(flow["flow_id"], {})
        assert flow["type"] == "abort"
        assert flow["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        topo = build_topology_from_entry(entry)
        assert topo.batteries[1].capacity_wh == 10000
        assert topo.inverters[1].ac_output_max_w == 5000

        # Now the menu includes battery and control, and disabling battery clears them immediately.
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        assert flow["menu_options"] == ["details", "battery", "limits", "control"]
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "details"}
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {"name": "Solis", "has_battery": False, "has_solar": True, "use_primary_pv": True},
        )
        assert flow["type"] == "abort"
        assert flow["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        assert len(build_topology_from_entry(entry).batteries) == 1
        assert "battery" not in entry.subentries[subentry_id].data
        assert "control" not in entry.subentries[subentry_id].data


async def test_reconfigure_menu_edits_dedicated_solar_forecast_directly(
    hass: HomeAssistant,
) -> None:
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})

        # Add a hybrid inverter with its own PV forecast source.
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER), context={"source": SOURCE_USER}
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {"name": "Hybrid 2", "has_battery": True, "has_solar": True, "use_primary_pv": False},
        )
        assert flow["step_id"] == "battery"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {
                "capacity_wh": 10000,
                "charge_power_max_w": 3000,
                "discharge_power_max_w": 3000,
                "soc_entity": "sensor.hybrid2_soc",
                "advanced": {},
            },
        )
        assert flow["step_id"] == "solar"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"profile": "pv/generic_attribute"}
        )
        assert flow["step_id"] == "solar_options"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {"entities": ["sensor.pv2_forecast"], "attribute": "detailedForecast", "advanced": {}},
        )
        assert flow["step_id"] == "control"
        flow = await hass.config_entries.subentries.async_configure(flow["flow_id"], {})
        assert flow["step_id"] == "limits"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"inverter_ac_output_max_w": 5000, "advanced": {}}
        )
        assert flow["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)

        subentry_id = next(
            sid
            for sid, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_TYPE_INVERTER
        )

        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        assert flow["type"] == "menu"
        assert flow["menu_options"] == ["details", "battery", "solar", "limits", "control"]

        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"next_step_id": "solar"}
        )
        assert flow["step_id"] == "solar"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {"profile": "pv/generic_attribute"}
        )
        assert flow["step_id"] == "solar_options"
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {
                "entities": ["sensor.pv2_forecast_v2"],
                "attribute": "detailedForecast",
                "advanced": {},
            },
        )
        assert flow["type"] == "abort"
        assert flow["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.subentries[subentry_id].data["pv"]["profile_options"]["entities"] == [
            "sensor.pv2_forecast_v2"
        ]
        topo = build_topology_from_entry(entry)
        assert topo.batteries[1].capacity_wh == 10000
        assert topo.inverters[1].ac_output_max_w == 5000


async def test_reconfigure_merges_into_latest_subentry_data_on_save(
    hass: HomeAssistant,
) -> None:
    """Opening two sections before saving either must not clobber the first save."""
    with (
        patch("custom_components.emhass_companion.EmhassClient", return_value=_client()),
        _no_startup_run(),
    ):
        entry = await _setup(hass, {**OPTIONS, CONF_FLEET_ENABLED: True})
        await _add_battery_inverter(hass, entry, name="SPA2")
        await hass.async_block_till_done(wait_background_tasks=True)

        subentry_id = next(
            sid
            for sid, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_TYPE_INVERTER
        )

        # Open Battery in one flow and Inverter limits in another before saving either.
        battery_flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        battery_flow = await hass.config_entries.subentries.async_configure(
            battery_flow["flow_id"], {"next_step_id": "battery"}
        )
        assert battery_flow["step_id"] == "battery"

        limits_flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_INVERTER),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
        )
        limits_flow = await hass.config_entries.subentries.async_configure(
            limits_flow["flow_id"], {"next_step_id": "limits"}
        )
        assert limits_flow["step_id"] == "limits"

        # Save limits first, then save battery.
        limits_done = await hass.config_entries.subentries.async_configure(
            limits_flow["flow_id"],
            {"inverter_ac_output_max_w": 3600, "inverter_ac_input_max_w": 2400, "advanced": {}},
        )
        assert limits_done["type"] == "abort"
        assert limits_done["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        battery_done = await hass.config_entries.subentries.async_configure(
            battery_flow["flow_id"],
            {
                "capacity_wh": 12000,
                "charge_power_max_w": 3000,
                "discharge_power_max_w": 3000,
                "advanced": {},
            },
        )
        assert battery_done["type"] == "abort"
        assert battery_done["reason"] == "reconfigure_successful"
        await hass.async_block_till_done(wait_background_tasks=True)

        topo = build_topology_from_entry(entry)
        assert topo.batteries[1].capacity_wh == 12000
        assert topo.inverters[1].ac_output_max_w == 3600
        assert topo.inverters[1].ac_input_max_w == 2400
