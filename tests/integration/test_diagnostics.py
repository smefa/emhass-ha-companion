"""The support bundle: every new section, redaction, and the log ring buffer.

Exercises the real ``async_setup_entry``/``async_unload_entry`` path -- not a
hand-built runtime-data stand-in like some other integration tests use --
because the log ring buffer this also checks is installed and torn down by
those two functions themselves, not by anything diagnostics.py owns.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import logging
from unittest.mock import AsyncMock, patch

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    CONF_NOMINAL_POWER,
    CONF_SOC_ENTITY,
    DOMAIN,
    SUBENTRY_TYPE_DEFERRABLE,
    SUBENTRY_TYPE_THERMAL,
)
from custom_components.emhass_companion.coordinator import DemandChargePricing
from custom_components.emhass_companion.diagnostics import async_get_config_entry_diagnostics
from custom_components.emhass_companion.executor import Decision
from custom_components.emhass_companion.log_ring import MAX_MESSAGE_CHARS
from custom_components.emhass_companion.metering import Meter
from custom_components.emhass_companion.models import LastRun, Plan, PlanRow, Point, Series
from custom_components.emhass_companion.peaks import Interval, PeakTracker
from custom_components.emhass_companion.savings import Ledger
from custom_components.emhass_companion.snow_cover import Sample, SnowCoverState

MISSING_ENTITY = "sensor.definitely_missing"


async def test_runtime_snapshots_include_feature_evidence_and_are_read_only(
    hass: HomeAssistant, freezer
):
    # A real MPC clock tick can record an executor decision during setup.
    # Keep this no-decision snapshot independent of the wall-clock slot.
    freezer.move_to(datetime(2026, 11, 14, 15, 29, 59, tzinfo=UTC))
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    now = datetime.now(UTC)
    coordinator.snow_cover = SnowCoverState(
        state="covered",
        ratio=0.1,
        snow_seen=now,
        samples=(Sample(now, timedelta(minutes=15), 3000, 300),),
        temperatures=((now, -2),),
    )
    coordinator._outdoor_forecast = Series((Point(now, -2),))
    coordinator.data.last_run = LastRun(
        status="ok",
        timestamp=now,
        action="naive-mpc-optim",
        duration_seconds=2,
        stage_times={"solve": 1.5},
    )
    coordinator.data.plan = Plan(
        generated_at=now,
        schema_version="1",
        rows=[PlanRow(timestamp=now, p_grid=1000, deferrables=(500,), temperatures={0: 21})],
    )
    coordinator.data.load_order = ["kept-plan-load"]
    coordinator.data.payload_order = ["rejected-request-load"]
    coordinator._ml_trained_settings = {"sensor": "sensor.house", "api_token": "hidden"}
    before = coordinator.snow_cover
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    runtime = diagnostics["runtime"]
    assert runtime["snow_cover"]["factor"] == 0.1
    assert runtime["snow_cover"]["samples"][0][1:] == [900, 3000, 300]
    assert runtime["snow_cover"]["temperature_gate_open"] is True
    assert runtime["thermal"]["outdoor_forecast"] == [{"time": now.isoformat(), "value": -2}]
    assert runtime["forecast"]["ml_trained_settings"]["api_token"] == REDACTED
    assert runtime["executor"] is None
    assert runtime["demand_charge"]["trackers"] == []
    assert not any("error" in value for value in runtime.values() if isinstance(value, dict))
    assert diagnostics["last_run"]["stage_times"] == {"solve": 1.5}
    assert diagnostics["plan"]["data"][0]["temperatures"] == {0: 21}
    assert diagnostics["plan"]["load_order"] == ["kept-plan-load"]
    assert diagnostics["deferrable_order"] == ["rejected-request-load"]
    assert coordinator.snow_cover is before
    decoded = json.loads(json.dumps(diagnostics))
    assert decoded["plan"]["data"][0]["temperatures"] == {"0": 21}


async def test_runtime_failure_is_isolated_and_executor_steps_are_redacted(hass: HomeAssistant):
    entry = await _setup_entry(hass)
    entry.runtime_data.coordinator.snow_cover = None
    entry.runtime_data.executor.last_decision = Decision(
        action="hold",
        power_w=0,
        reason="phase guard",
        steps=[{"service": "example", "data": {"password": "hidden"}}],
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert "error" in diagnostics["runtime"]["snow_cover"]
    decision = diagnostics["runtime"]["executor"]
    assert decision["reason"] == "phase guard"
    assert decision["steps"][0]["data"]["password"] == REDACTED
    assert "error" not in diagnostics["runtime"]["forecast"]


async def test_demand_charge_snapshot_contains_pricing_and_peak_evidence(hass: HomeAssistant):
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    tracker = PeakTracker(
        hass,
        entry,
        Meter("sensor.grid", kind="energy"),
        interval=timedelta(hours=1),
        aggregate="max",
        top_n=1,
        distinct_days=False,
        in_window=lambda _: True,
    )
    now = datetime.now(UTC)
    tracker._intervals = [Interval(now, now.date().isoformat(), 4.2)]
    tracker._current_start = now
    tracker._current_kwh = 0.5
    coordinator.peak_trackers = [tracker]
    before = tracker._data_to_save()
    with patch.object(
        coordinator,
        "demand_charge_pricing",
        return_value=DemandChargePricing(
            sheet_rate=100,
            rate_basis="monthly",
            aggregate="max",
            n=1,
            effective_rate_per_kw=20,
            reason="test",
        ),
    ):
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    demand = diagnostics["runtime"]["demand_charge"]
    assert demand["pricing"]["effective_rate_per_kw"] == 20
    assert demand["trackers"][0]["intervals"] == [tracker._intervals[0].as_dict()]
    assert demand["trackers"][0]["floor_kw"] == 4.2
    assert demand["trackers"][0]["current_kwh"] == 0.5
    assert demand["trackers"][0]["meter"]["entity_id"] == "sensor.grid"
    assert tracker._data_to_save() == before


async def test_no_battery_diagnostics_distinguish_baseline_from_raw_model(hass):
    entry = await _setup_entry(hass)
    entry.runtime_data.tracker.ledger = Ledger(
        battery_enabled=False,
        actual_cost=46.23,
        solar_only_cost=53.55,
        grid_only_cost=63.08,
        balance_residual_kwh=-0.089,
        unpriced_kwh=0.148,
    )

    section = (await async_get_config_entry_diagnostics(hass, entry))["savings"]
    assert section["ledger"]["solar_only_cost"] == 53.55
    assert section["derived"]["solar_only_baseline_cost"] == 46.23
    assert round(section["derived"]["accounting_difference"], 2) == 7.32
    assert round(section["derived"]["solar_savings"], 2) == 16.85
    assert section["derived"]["battery_savings"] == 0.0
    assert section["ledger"]["balance_residual_kwh"] == -0.089
    assert section["ledger"]["unpriced_kwh"] == 0.148


async def _setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        # A soc_entity that is never registered -- the "wrong entity id"
        # failure the entities section exists to catch.
        options={CONF_SOC_ENTITY: MISSING_ENTITY},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_DEFERRABLE,
                "title": "Dishwasher",
                "unique_id": "dishwasher",
                "data": {CONF_NOMINAL_POWER: 2000},
            },
            {
                "subentry_type": SUBENTRY_TYPE_THERMAL,
                "title": "Heat pump",
                "unique_id": "heat-pump",
                "data": {CONF_NOMINAL_POWER: 3000},
            },
        ],
    )
    entry.add_to_hass(hass)

    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.17.9")
        # What diagnostics' own backend probe reads at dump time -- includes a
        # coordinate, which redaction must strip before it reaches a public
        # issue tracker.
        client_cls.return_value.async_get_config = AsyncMock(
            return_value={"latitude": 59.3, "longitude": 18.0, "some_setting": "value"}
        )
        # entity.py reads this real (non-async) property into DeviceInfo's
        # configuration_url; left unset it's a MagicMock, which HA's URL
        # validator rejects.
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    return entry


async def test_every_new_section_is_present(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    for key in (
        "environment",
        "backend",
        "subentries",
        "entities",
        "custom_profiles",
        "logs",
        "triage",
        "fleet",
    ):
        assert key in diagnostics


async def test_fleet_section_reports_topology_and_the_excluded_inverter(
    hass: HomeAssistant,
) -> None:
    battery = {"has_battery": True, "battery": {"capacity_wh": 5000}}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={},
        subentries_data=[
            {
                "subentry_type": "inverter",
                "title": "Second",
                "unique_id": "second",
                "data": battery,
            },
            {
                "subentry_type": "inverter",
                "title": "Off",
                "unique_id": "off",
                "data": {**battery, "enabled": False},
            },
        ],
    )
    entry.add_to_hass(hass)
    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.17.9")
        client_cls.return_value.async_get_config = AsyncMock(return_value={})
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    fleet = (await async_get_config_entry_diagnostics(hass, entry))["fleet"]

    assert "error" not in fleet
    enabled = {inverter["name"]: inverter["enabled"] for inverter in fleet["inverters"]}
    assert enabled["Second"] is True
    assert enabled["Off"] is False
    assert fleet["arming"]["armed"] is False
    assert fleet["arming"]["site_blocker"]
    assert {battery["id"] for battery in fleet["batteries"]}.isdisjoint(
        {i["batteries"][0] for i in fleet["inverters"] if not i["enabled"]}
    )
    assert all(battery["blocker"] for battery in fleet["batteries"])


async def test_last_payload_is_still_top_level_where_the_old_script_expects_it(
    hass: HomeAssistant,
) -> None:
    """scripts/check_infeasibility.py and its tests read this key unchanged."""
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert "last_payload" in diagnostics
    assert "warnings" in diagnostics
    assert "deferrable_order" in diagnostics


async def test_subentries_include_both_the_deferrable_and_thermal_load(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    types = {item["subentry_type"] for item in diagnostics["subentries"]}
    assert types == {SUBENTRY_TYPE_DEFERRABLE, SUBENTRY_TYPE_THERMAL}
    # Sorted by type then title, so two bundles diff cleanly.
    assert diagnostics["subentries"] == sorted(
        diagnostics["subentries"], key=lambda item: (item["subentry_type"], item["title"])
    )


async def test_the_missing_entity_is_reported_as_not_existing(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    records = {item["entity_id"]: item for item in diagnostics["entities"] if "entity_id" in item}
    assert MISSING_ENTITY in records
    assert records[MISSING_ENTITY]["exists"] is False
    assert any("soc_entity" in path for path in records[MISSING_ENTITY]["referenced_by"])


async def test_the_missing_entity_is_flagged_in_triage(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert any(MISSING_ENTITY in finding["message"] for finding in diagnostics["triage"])


async def test_an_input_that_reached_emhass_by_no_route_is_flagged_in_triage(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    coordinator.data.payload = {}

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert any(
        "EMHASS was given no load forecast" in finding["message"] and finding["severity"] == "error"
        for finding in diagnostics["triage"]
    )


async def test_an_empty_series_emhass_computes_itself_is_not_flagged_in_triage(
    hass: HomeAssistant,
) -> None:
    """The load/sensor profile's ordinary shape.

    It contributes a sensor and a method name rather than points, and EMHASS
    builds the forecast server-side -- so an empty local series is correct
    here. Reporting it would be the same cried-wolf mistake as comparing
    forecast lengths against each other.
    """
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    coordinator.data.payload = {
        "load_forecast_method": "naive",
        "sensor_power_load_no_var_loads": "sensor.net_house_load",
    }

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert not any(
        "load forecast" in finding["message"] and finding["severity"] == "error"
        for finding in diagnostics["triage"]
    )


async def test_default_methods_do_not_hide_missing_forecast_sources(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    coordinator.data.payload = {
        "load_forecast_method": "typical",
        "load_cost_forecast_method": "hp_hc_periods",
        "production_price_forecast_method": "constant",
    }
    coordinator.data.defaulted_forecast_methods = frozenset(coordinator.data.payload)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    for label in ("load forecast", "buy price", "sell price"):
        assert any(
            f"EMHASS was given no {label}" in finding["message"] and finding["severity"] == "error"
            for finding in diagnostics["triage"]
        )


async def test_a_load_forecast_method_that_was_not_honoured_is_info_not_an_error(
    hass: HomeAssistant,
) -> None:
    """The wait for history is by design and self-resolving, so this must not
    read as something to go and fix.
    """
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    coordinator.config.load.options = {"method": "mlforecaster"}
    coordinator.data.payload = {"load_forecast_method": "naive"}

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    downgrade = [
        finding
        for finding in diagnostics["triage"]
        if "mlforecaster" in finding["message"] and "naive" in finding["message"]
    ]
    assert downgrade
    assert all(finding["severity"] == "info" for finding in downgrade)


async def test_latitude_in_the_emhass_config_comes_back_redacted(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    backend_config = diagnostics["backend"]["config"]
    assert backend_config["latitude"] == REDACTED
    assert backend_config["longitude"] == REDACTED
    # Deliberately not redacted -- an unrecognised key is not a coordinate or
    # a credential, so it stays visible for diffing against what was sent.
    assert backend_config["some_setting"] == "value"


async def test_backend_url_is_scrubbed_of_credentials_but_keeps_host_and_port(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["backend"]["url"] == "http://localhost:5000"


async def test_environment_reports_versions_and_no_coordinates(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    environment = diagnostics["environment"]
    assert environment["integration_version"]
    assert environment["home_assistant_version"]
    assert "latitude" not in environment
    assert "longitude" not in environment


async def test_logs_section_carries_records_from_this_integrations_logger(
    hass: HomeAssistant,
) -> None:
    """The ring buffer is installed by async_setup_entry and reachable from
    runtime_data, as the plan asks; a submodule logger (a child of the
    package logger) must reach it too, since that is where the interesting
    reasoning actually gets logged.
    """
    entry = await _setup_entry(hass)
    logging.getLogger("custom_components.emhass_companion.coordinator").warning(
        "diagnostics test marker"
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    messages = [record["message"] for record in diagnostics["logs"]]
    assert "diagnostics test marker" in messages


async def test_a_runaway_log_message_is_truncated(hass: HomeAssistant) -> None:
    """Bounding the record count is not enough when one record is the problem.

    Add-on discovery logs the Supervisor's whole store entry for EMHASS at
    debug level, and that carries the add-on's rendered long_description --
    several kilobytes of README in a single message, which in a real bundle
    outweighed every other record put together.
    """
    entry = await _setup_entry(hass)
    logging.getLogger("custom_components.emhass_companion.coordinator").warning("x" * 50_000)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    runaway = next(record for record in diagnostics["logs"] if record["message"].startswith("xxx"))
    assert len(runaway["message"]) < MAX_MESSAGE_CHARS + 100
    assert "48000 more characters" in runaway["message"]


async def test_the_log_handler_is_removed_when_the_entry_is_unloaded(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    logger = logging.getLogger("custom_components.emhass_companion")
    handler = entry.runtime_data.log_handler
    assert handler in logger.handlers

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert handler not in logger.handlers


async def test_a_credential_in_a_custom_profile_is_not_dumped_verbatim(
    hass: HomeAssistant, tmp_path
) -> None:
    """Profiles are the likeliest place in this integration for a secret.

    Their `emhass:` block is an unconstrained mapping, so a profile using
    EMHASS's own Solcast method has to put the key in the file -- and this
    section otherwise puts every byte of that file into a download users are
    told to attach to a public issue.
    """
    profiles = tmp_path / "emhass_companion" / "profiles" / "pv"
    profiles.mkdir(parents=True)
    (profiles / "mine.yaml").write_text(
        "kind: pv\n"
        "name: Mine\n"
        "# the comment survives\n"
        "emhass:\n"
        "  solcast_api_key: hunter2\n"
        "  solcast_rooftop_id: not-a-secret\n"
        "  weather_forecast_method: solcast\n"
    )
    hass.config.config_dir = str(tmp_path)

    entry = await _setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    profile = next(item for item in diagnostics["custom_profiles"] if "content" in item)
    assert "hunter2" not in profile["content"]
    assert REDACTED in profile["content"]
    # Everything that is not a credential still reads exactly as on disk --
    # the point of shipping the file at all is that somebody can read it.
    assert "# the comment survives" in profile["content"]
    assert "solcast_rooftop_id: not-a-secret" in profile["content"]
    assert "weather_forecast_method: solcast" in profile["content"]


async def test_a_credential_a_profile_contributed_to_the_payload_is_redacted(
    hass: HomeAssistant,
) -> None:
    """build_payload merges every selected profile's `emhass:` block in whole.

    So the payload can carry the same key that is redacted out of
    `backend.config` a few lines below it in the same bundle.
    """
    entry = await _setup_entry(hass)
    payload = entry.runtime_data.coordinator.data.payload
    payload["solcast_api_key"] = "hunter2"
    payload["optimization_time_step"] = 15

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["last_payload"]["solcast_api_key"] == REDACTED
    # Redaction must not cost the payload's actual troubleshooting value.
    assert diagnostics["last_payload"]["optimization_time_step"] == 15


async def test_an_infeasible_run_names_its_cause_in_triage(hass: HomeAssistant) -> None:
    from custom_components.emhass_companion.infeasibility import Finding, Severity
    from custom_components.emhass_companion.models import LastRun

    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    coordinator.data.last_run = LastRun(status="ok", infeasible=True)
    coordinator.data.last_infeasibility = [
        Finding(
            Severity.CRITICAL,
            "timestep0_deficit",
            "Timestep 0 cannot supply the loads pinned to it",
            "Car 10.0 kW pinned against a 7.1 kW grid limit.",
            {"pins": "Car 10.0 kW"},
        )
    ]

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["last_infeasibility"][0]["code"] == "timestep0_deficit"
    assert diagnostics["last_infeasibility"][0]["severity"] == "CRITICAL"
    assert any(
        "infeasible" in finding["message"] and "Timestep 0 cannot supply" in finding["message"]
        for finding in diagnostics["triage"]
    )


async def test_an_infeasible_run_with_no_finding_points_at_the_script(
    hass: HomeAssistant,
) -> None:
    from custom_components.emhass_companion.models import LastRun

    entry = await _setup_entry(hass)
    entry.runtime_data.coordinator.data.last_run = LastRun(status="ok", infeasible=True)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["last_infeasibility"] == []
    assert any("check_infeasibility.py" in finding["message"] for finding in diagnostics["triage"])


async def test_generated_house_load_health_uses_registry_id(hass: HomeAssistant) -> None:
    """Include a renamed generated sensor even without an options reference."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.emhass_companion.const import NET_HOUSE_LOAD_KEY

    entry = await _setup_entry(hass)
    registry = er.async_get(hass)
    record = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_{NET_HOUSE_LOAD_KEY}",
        config_entry=entry,
        suggested_object_id="renamed_house_load",
    )
    hass.states.async_set(
        record.entity_id,
        "unavailable",
        {
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
        },
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    health = next(e for e in diagnostics["entities"] if e.get("entity_id") == record.entity_id)
    assert health["state"] == "unavailable"
    assert health["registered"] is True
    assert health["disabled_by"] is None
    assert health["platform"] == DOMAIN
    assert health["config_entry_id"] == entry.entry_id
    assert health["unique_id"] == record.unique_id
    assert health["unit_of_measurement"] == "W"
    assert health["last_updated"] is not None
    assert "generated.house_load_sensor" in health["referenced_by"]

    registry.async_update_entity(record.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    hass.states.async_remove(record.entity_id)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    health = next(e for e in diagnostics["entities"] if e.get("entity_id") == record.entity_id)
    assert health["exists"] is False
    assert health["disabled"] is True
    assert health["disabled_by"] == "user"


async def test_runtime_load_and_payload_entities_are_included(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    coordinator.config.load.options = {"entity": "sensor.resolved_load"}
    coordinator.data.payload = {
        "sensor_power_load_no_var_loads": "sensor.previous_load",
        "sensor_power_photovoltaics": "sensor.runtime_pv",
    }
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    records = {e["entity_id"]: e for e in diagnostics["entities"] if "entity_id" in e}
    for entity in ("sensor.resolved_load", "sensor.previous_load", "sensor.runtime_pv"):
        assert records[entity]["exists"] is False
    assert (
        "resolved.load.profile_options.entity" in records["sensor.resolved_load"]["referenced_by"]
    )
    assert (
        "last_payload.sensor_power_load_no_var_loads"
        in records["sensor.previous_load"]["referenced_by"]
    )


async def test_third_party_identifiers_are_not_exposed(hass: HomeAssistant) -> None:
    from homeassistant.helpers import entity_registry as er

    entry = await _setup_entry(hass)
    registry = er.async_get(hass)
    record = registry.async_get_or_create(
        "sensor",
        "other_integration",
        "private-hardware-address",
        suggested_object_id="external_load",
        original_name="private-original-name",
    )
    entry.runtime_data.coordinator.config.load.options = {"entity": record.entity_id}
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    health = next(e for e in diagnostics["entities"] if e.get("entity_id") == record.entity_id)
    assert health["platform"] == "other_integration"
    assert health["unique_id"] is None
    assert health["config_entry_id"] is None
    assert health["original_name"] is None
    assert "private-hardware-address" not in json.dumps(diagnostics)


async def test_previous_payload_missing_entity_is_informational(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    entry.runtime_data.coordinator.data.payload = {
        "sensor_power_load_no_var_loads": "sensor.old_load",
        "var_model": "sensor.old_load",
    }
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    records = [e for e in diagnostics["entities"] if e.get("entity_id") == "sensor.old_load"]
    assert len(records) == 1
    assert records[0]["referenced_by"] == [
        "last_payload.sensor_power_load_no_var_loads",
        "last_payload.var_model",
    ]
    findings = [f for f in diagnostics["triage"] if "sensor.old_load" in f["message"]]
    assert findings and all(f["severity"] == "info" for f in findings)


async def test_runtime_lookup_failure_preserves_stored_entity_health(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    with patch(
        "custom_components.emhass_companion.diagnostics.walk_entity_candidates",
        side_effect=RuntimeError("failed lookup"),
    ):
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert any(e.get("entity_id") == MISSING_ENTITY for e in diagnostics["entities"])
    assert any("failed lookup" in e.get("error", "") for e in diagnostics["entities"])
