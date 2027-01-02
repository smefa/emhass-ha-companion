"""Unit tests for the Phase 1 multi-battery / multi-inverter topology model."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import FrozenInstanceError
import math
from types import MappingProxyType

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.const import DOMAIN
from custom_components.emhass_companion.fleet import (
    PRIMARY_BATTERY_ID,
    PRIMARY_INVERTER_ID,
    PRIMARY_PV_ARRAY_ID,
    PV_PROFILE_EMHASS_NATIVE,
    PV_PROFILE_NONE,
    Battery,
    EmhassTopology,
    ForecastSource,
    Inverter,
    InverterType,
    PVArray,
    Topology,
    TopologyError,
    build_topology,
    build_topology_from_entry,
    derive_emhass_topology,
    derive_inverter_type,
    topology_warnings,
    validate_topology,
)


def _legacy_single_site_options() -> dict:
    return {
        "battery": {
            "use_battery": True,
            "capacity_wh": 10000,
            "charge_power_max_w": 5000,
            "discharge_power_max_w": 5000,
            "soc_min": 0.15,
            "soc_max": 0.95,
            "soc_target": 0.45,
            "charge_efficiency": 0.94,
            "discharge_efficiency": 0.93,
            "weight_battery_charge": 0.01,
            "weight_battery_discharge": 0.04,
            "battery_soc_final_reward_factor": 0.25,
            "hybrid_inverter": True,
            "inverter_ac_output_max_w": 10000,
            "inverter_ac_input_max_w": 8000,
            "inverter_efficiency_dc_ac": 0.97,
            "inverter_efficiency_ac_dc": 0.96,
        },
        "pv": {
            "profile": "pv/solcast",
            "profile_options": {
                "entity_today": "sensor.solcast_today",
                "entity_tomorrow": "sensor.solcast_tomorrow",
                "nested": {"a": [1, 2]},
            },
        },
        "inverter": {
            "profile": "inverter/generic_script",
            "profile_options": {"charge_script": "script.charge"},
        },
        "soc_entity": "sensor.battery_soc",
        "battery_power_entity": "sensor.battery_power",
        "battery_power_invert": True,
        "pv_entity": "sensor.pv_power",
    }


# --- immutability ------------------------------------------------------------


def test_models_are_immutable():
    topology = build_topology(_legacy_single_site_options())
    derived = derive_emhass_topology(topology)

    with pytest.raises(FrozenInstanceError):
        topology.inverters[0].name = "Changed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        topology.batteries[0].capacity_wh = 9999  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        topology.pv_arrays[0].inverter_id = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        topology.pv_arrays[0].forecast.profile = "pv/other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        topology.inverters = ()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        derived.number_of_inverters = 9  # type: ignore[misc]

    # Nested profile option mappings and lists are frozen too.
    with pytest.raises(TypeError):
        topology.pv_arrays[0].forecast.options["entity_today"] = "sensor.other"  # type: ignore[index]
    with pytest.raises(TypeError):
        topology.pv_arrays[0].forecast.options["nested"]["a"] = ()
    assert topology.pv_arrays[0].forecast.options["nested"]["a"] == (1, 2)
    with pytest.raises(TypeError):
        topology.inverters[0].control_profile_options["charge_script"] = "script.other"  # type: ignore[index]


# --- building topology from legacy options -----------------------------------


def test_legacy_config_produces_single_inverter_battery_and_pv_without_mutating_options():
    raw = _legacy_single_site_options()
    snapshot = deepcopy(raw)

    topology = build_topology(raw)

    assert raw == snapshot
    assert len(topology.inverters) == 1
    assert len(topology.batteries) == 1
    assert len(topology.pv_arrays) == 1
    assert not topology.is_fleet

    inv = topology.inverters[0]
    assert inv.id == PRIMARY_INVERTER_ID
    assert inv.ac_output_max_w == 10000.0
    assert inv.ac_input_max_w == 8000.0
    assert inv.efficiency_dc_ac == 0.97
    assert inv.efficiency_ac_dc == 0.96
    assert inv.control_profile == "inverter/generic_script"
    assert dict(inv.control_profile_options) == {"charge_script": "script.charge"}

    bat = topology.batteries[0]
    assert bat.id == PRIMARY_BATTERY_ID
    assert bat.inverter_id == PRIMARY_INVERTER_ID
    assert bat.capacity_wh == 10000.0
    assert bat.charge_power_max_w == 5000.0
    assert bat.discharge_power_max_w == 5000.0
    assert bat.soc_entity == "sensor.battery_soc"
    assert bat.power_entity == "sensor.battery_power"
    assert bat.power_invert is True
    assert bat.weight_battery_charge == 0.01
    assert bat.weight_battery_discharge == 0.04
    assert bat.soc_final_reward_factor == 0.25
    assert bat.soc_target == 0.45

    pv = topology.pv_arrays[0]
    assert pv.id == PRIMARY_PV_ARRAY_ID
    assert pv.inverter_id == PRIMARY_INVERTER_ID
    assert pv.forecast.profile == "pv/solcast"
    assert pv.forecast.options["entity_today"] == "sensor.solcast_today"
    assert pv.live_power_entity == "sensor.pv_power"

    derived = derive_emhass_topology(topology)
    assert derived == EmhassTopology(
        number_of_inverters=1,
        battery_inverter_index=(0,),
        pv_plant_inverter_index=(0,),
        inverter_types=(InverterType.HYBRID,),
        inverter_ids=(PRIMARY_INVERTER_ID,),
        battery_ids=(PRIMARY_BATTERY_ID,),
        pv_array_ids=(PRIMARY_PV_ARRAY_ID,),
    )


def test_build_topology_handles_mapping_proxy_and_config_entry():
    raw = _legacy_single_site_options()
    proxied = MappingProxyType(
        {
            **raw,
            "battery": MappingProxyType(raw["battery"]),
            "pv": MappingProxyType(raw["pv"]),
        }
    )
    topology = build_topology(proxied)
    assert len(topology.inverters) == 1
    assert len(topology.batteries) == 1
    assert len(topology.pv_arrays) == 1

    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"}, options=raw)
    assert build_topology_from_entry(entry) == topology


def test_legacy_battery_only_and_pv_only_and_empty_configs():
    # Battery only (pv/none or absent) -> 1 AC-coupled inverter, 1 battery, 0 PV arrays.
    bat_only_opts = _legacy_single_site_options()
    bat_only_opts["pv"] = {"profile": PV_PROFILE_NONE, "profile_options": {}}
    bat_only = build_topology(bat_only_opts)
    assert len(bat_only.inverters) == 1
    assert len(bat_only.batteries) == 1
    assert bat_only.pv_arrays == ()
    assert bat_only.inverter_type(PRIMARY_INVERTER_ID) is InverterType.AC_COUPLED
    assert derive_emhass_topology(bat_only).pv_plant_inverter_index == ()

    # PV only (use_battery False) -> 1 PV-only inverter, 0 batteries, 1 PV array.
    pv_only_opts = _legacy_single_site_options()
    pv_only_opts["battery"]["use_battery"] = False
    pv_only = build_topology(pv_only_opts)
    assert len(pv_only.inverters) == 1
    assert pv_only.batteries == ()
    assert len(pv_only.pv_arrays) == 1
    assert pv_only.inverter_type(PRIMARY_INVERTER_ID) is InverterType.PV_ONLY
    assert derive_emhass_topology(pv_only).battery_inverter_index == ()

    # Neither battery nor PV -> empty topology.
    empty = build_topology({})
    assert empty == Topology()
    assert derive_emhass_topology(empty) == EmhassTopology(
        number_of_inverters=0,
        battery_inverter_index=(),
        pv_plant_inverter_index=(),
        inverter_types=(),
        inverter_ids=(),
        battery_ids=(),
        pv_array_ids=(),
    )


def test_ac_input_falls_back_to_ac_output_when_unset():
    opts = _legacy_single_site_options()
    opts["battery"]["inverter_ac_input_max_w"] = 0
    topology = build_topology(opts)
    assert topology.inverters[0].ac_input_max_w == 10000.0
    assert Inverter(id="inv", name="Inv", ac_output_max_w=6000).effective_ac_input_max_w == 6000


# --- battery defaults inherited from battery 0 -------------------------------


def test_extra_battery_defaults_tuning_to_battery_0_and_allows_overrides():
    battery_0 = build_topology(_legacy_single_site_options()).batteries[0]

    inherited = Battery.with_defaults(
        id="battery_1",
        inverter_id="inverter_1",
        name="Growatt 2",
        capacity_wh=15000.0,
        charge_power_max_w=3000.0,
        discharge_power_max_w=3000.0,
        soc_entity="sensor.battery_2_soc",
        defaults_from=battery_0,
    )
    assert inherited.weight_battery_charge == battery_0.weight_battery_charge == 0.01
    assert inherited.weight_battery_discharge == battery_0.weight_battery_discharge == 0.04
    assert inherited.soc_final_reward_factor == battery_0.soc_final_reward_factor == 0.25
    assert inherited.soc_target == battery_0.soc_target == 0.45
    assert inherited.soc_min == battery_0.soc_min == 0.15
    assert inherited.soc_max == battery_0.soc_max == 0.95
    assert inherited.active_power_loss_w == 0.0

    overridden = Battery.from_dict(
        {
            "name": "Garage",
            "capacity_wh": 8000,
            "charge_power_max_w": 3000,
            "discharge_power_max_w": 3000,
            "soc_entity": "sensor.garage_soc",
            "weight_battery_discharge": 0.09,
            "battery_soc_final_reward_factor": 0.5,
            "soc_target": 0.6,
        },
        id="battery_1",
        inverter_id="inverter_1",
        defaults_from=battery_0,
    )
    assert overridden.weight_battery_charge == 0.01  # inherited from battery 0
    assert overridden.weight_battery_discharge == 0.09  # overridden
    assert overridden.soc_final_reward_factor == 0.5  # overridden
    assert overridden.soc_target == 0.6  # overridden


# --- EMHASS index derivation & multi-inverter topologies ---------------------


def test_issue_33_tester_topology_two_ac_batteries_and_separate_pv_inverter():
    """Tester case (#33): inv0=battery0 only (AC-coupled), inv1=battery1 only
    (AC-coupled), inv2=PV only with PV array 0 assigned to inv2.
    """
    legacy_opts = _legacy_single_site_options()
    battery_0 = build_topology(legacy_opts).batteries[0]

    inv1 = Inverter(
        id="inverter_1",
        name="Growatt 2",
        ac_output_max_w=3000,
        ac_input_max_w=3000,
        efficiency_dc_ac=0.95,
        efficiency_ac_dc=0.95,
    )
    inv2 = Inverter(
        id="inverter_2",
        name="Solis PV",
        ac_output_max_w=6000,
        efficiency_dc_ac=0.97,
    )
    bat1 = Battery.with_defaults(
        id="battery_1",
        inverter_id="inverter_1",
        name="Growatt 2 battery",
        capacity_wh=10000,
        charge_power_max_w=3000,
        discharge_power_max_w=3000,
        soc_entity="sensor.growatt2_soc",
        defaults_from=battery_0,
    )

    topology = build_topology(
        legacy_opts,
        extra_inverters=(inv1, inv2),
        extra_batteries=(bat1,),
        primary_pv_inverter_id="inverter_2",
    )

    assert topology.is_fleet
    assert len(topology.inverters) == 3
    assert len(topology.batteries) == 2
    assert len(topology.pv_arrays) == 1
    assert topology.pv_arrays[0].id == PRIMARY_PV_ARRAY_ID
    assert topology.pv_arrays[0].inverter_id == "inverter_2"
    assert topology.pv_arrays_for_inverter(PRIMARY_INVERTER_ID) == ()

    derived = derive_emhass_topology(topology)
    assert derived == EmhassTopology(
        number_of_inverters=3,
        battery_inverter_index=(0, 1),
        pv_plant_inverter_index=(2,),
        inverter_types=(
            InverterType.AC_COUPLED,
            InverterType.AC_COUPLED,
            InverterType.PV_ONLY,
        ),
        inverter_ids=(PRIMARY_INVERTER_ID, "inverter_1", "inverter_2"),
        battery_ids=(PRIMARY_BATTERY_ID, "battery_1"),
        pv_array_ids=(PRIMARY_PV_ARRAY_ID,),
    )


def test_one_battery_plus_three_pv_only_inverters():
    topology = Topology(
        inverters=(
            Inverter(id="inv_bat", name="Battery inverter", ac_output_max_w=5000),
            Inverter(id="inv_east", name="East PV", ac_output_max_w=4000),
            Inverter(id="inv_south", name="South PV", ac_output_max_w=6000),
            Inverter(id="inv_west", name="West PV", ac_output_max_w=4000),
        ),
        batteries=(
            Battery(
                id="bat_0",
                inverter_id="inv_bat",
                capacity_wh=15000,
                charge_power_max_w=5000,
                discharge_power_max_w=5000,
            ),
        ),
        pv_arrays=(
            PVArray(id="pv_east", inverter_id="inv_east", forecast=ForecastSource("pv/solcast")),
            PVArray(id="pv_south", inverter_id="inv_south", forecast=ForecastSource("pv/solcast")),
            PVArray(id="pv_west", inverter_id="inv_west", forecast=ForecastSource("pv/solcast")),
        ),
    )

    derived = derive_emhass_topology(topology)
    assert derived == EmhassTopology(
        number_of_inverters=4,
        battery_inverter_index=(0,),
        pv_plant_inverter_index=(1, 2, 3),
        inverter_types=(
            InverterType.AC_COUPLED,
            InverterType.PV_ONLY,
            InverterType.PV_ONLY,
            InverterType.PV_ONLY,
        ),
        inverter_ids=("inv_bat", "inv_east", "inv_south", "inv_west"),
        battery_ids=("bat_0",),
        pv_array_ids=("pv_east", "pv_south", "pv_west"),
    )


def test_shared_inverter_supports_two_batteries_and_multiple_pv_arrays():
    topology = Topology(
        inverters=(Inverter(id="inv_shared", name="Shared hybrid", ac_output_max_w=10000),),
        batteries=(
            Battery(id="bat_a", inverter_id="inv_shared", capacity_wh=10000),
            Battery(id="bat_b", inverter_id="inv_shared", capacity_wh=5000),
        ),
        pv_arrays=(
            PVArray(id="pv_a", inverter_id="inv_shared", forecast=ForecastSource("pv/solcast")),
            PVArray(id="pv_b", inverter_id="inv_shared", forecast=ForecastSource("pv/solcast")),
        ),
    )

    assert topology.is_fleet
    derived = derive_emhass_topology(topology)
    assert derived.number_of_inverters == 1
    assert derived.battery_inverter_index == (0, 0)
    assert derived.pv_plant_inverter_index == (0, 0)
    assert derived.inverter_types == (InverterType.HYBRID,)


def test_indices_follow_inverter_order_not_ids():
    topology = Topology(
        inverters=(
            Inverter(id="z_pv", name="PV first", ac_output_max_w=5000),
            Inverter(id="a_hybrid", name="Hybrid second", ac_output_max_w=8000),
        ),
        batteries=(Battery(id="b1", inverter_id="a_hybrid", capacity_wh=10000),),
        pv_arrays=(
            PVArray(id="p1", inverter_id="a_hybrid", forecast=ForecastSource("pv/solcast")),
            PVArray(id="p2", inverter_id="z_pv", forecast=ForecastSource("pv/solcast")),
        ),
    )

    derived = derive_emhass_topology(topology)
    assert derived.battery_inverter_index == (1,)
    assert derived.pv_plant_inverter_index == (1, 0)
    assert derived.inverter_types == (InverterType.PV_ONLY, InverterType.HYBRID)


# --- validation & error reporting --------------------------------------------


def test_derive_inverter_type_rejects_unattached():
    assert derive_inverter_type(has_battery=True, has_pv=True) is InverterType.HYBRID
    assert derive_inverter_type(has_battery=True, has_pv=False) is InverterType.AC_COUPLED
    assert derive_inverter_type(has_battery=False, has_pv=True) is InverterType.PV_ONLY
    with pytest.raises(TopologyError, match="battery or PV array"):
        derive_inverter_type(has_battery=False, has_pv=False)


def test_validate_topology_rejects_unattached_inverter():
    topology = Topology(
        inverters=(
            Inverter(id="inv0", name="Primary"),
            Inverter(id="inv1", name="Orphan"),
        ),
        batteries=(Battery(id="bat0", inverter_id="inv0", capacity_wh=10000),),
    )
    errors = validate_topology(topology)
    assert len(errors) == 1
    assert "Orphan" in errors[0]
    with pytest.raises(TopologyError, match="Orphan") as exc_info:
        derive_emhass_topology(topology)
    assert exc_info.value.errors == errors


def test_validate_topology_rejects_unknown_inverter_references():
    topology = Topology(
        inverters=(Inverter(id="inv0", name="Main"),),
        batteries=(
            Battery(id="bat0", inverter_id="inv0", capacity_wh=10000),
            Battery(id="bat1", inverter_id="missing_inv", capacity_wh=5000),
        ),
        pv_arrays=(PVArray(id="pv0", inverter_id="ghost_inv"),),
    )
    errors = validate_topology(topology)
    assert any("bat1" in err and "missing_inv" in err for err in errors)
    assert any("pv0" in err and "ghost_inv" in err for err in errors)


def test_validate_topology_rejects_duplicate_and_empty_ids():
    topology = Topology(
        inverters=(
            Inverter(id="inv0", name="A"),
            Inverter(id="inv0", name="B"),
            Inverter(id="  ", name="Blank"),
        ),
        batteries=(
            Battery(id="bat0", inverter_id="inv0"),
            Battery(id="bat0", inverter_id="inv0"),
            Battery(id="", inverter_id="inv0"),
        ),
        pv_arrays=(
            PVArray(id="pv0", inverter_id="inv0"),
            PVArray(id="pv0", inverter_id="inv0"),
            PVArray(id="", inverter_id="inv0"),
        ),
    )
    errors = validate_topology(topology)
    assert any("Duplicate inverter id 'inv0'" in err for err in errors)
    assert any("Inverter id must not be empty" in err for err in errors)
    assert any("Duplicate battery id 'bat0'" in err for err in errors)
    assert any("Battery id must not be empty" in err for err in errors)
    assert any("Duplicate PV array id 'pv0'" in err for err in errors)
    assert any("PV array id must not be empty" in err for err in errors)


def test_validate_topology_rejects_bad_numeric_and_soc_bounds():
    topology = Topology(
        inverters=(
            Inverter(
                id="inv0",
                name="BadInv",
                ac_output_max_w=-100,
                efficiency_dc_ac=1.2,
                efficiency_ac_dc=0.0,
            ),
        ),
        batteries=(
            Battery(
                id="bat0",
                inverter_id="inv0",
                capacity_wh=-50,
                soc_min=0.8,
                soc_max=0.2,
                soc_target=0.5,
                charge_efficiency=math.nan,
                weight_battery_discharge=math.inf,
            ),
        ),
    )
    errors = validate_topology(topology)
    assert any("ac_output_max_w" in err for err in errors)
    assert any("efficiency_dc_ac" in err for err in errors)
    assert any("efficiency_ac_dc" in err for err in errors)
    assert any("capacity_wh" in err for err in errors)
    assert any("soc_min" in err and "soc_max" in err for err in errors)
    assert any("charge_efficiency" in err for err in errors)
    assert any("weight_battery_discharge" in err for err in errors)

    bad_target = Topology(
        inverters=(Inverter(id="inv0", name="Inv"),),
        batteries=(
            Battery(id="bat0", inverter_id="inv0", soc_min=0.2, soc_max=0.8, soc_target=0.9),
        ),
    )
    assert any("soc_target" in err for err in validate_topology(bad_target))


def test_emhass_native_pv_allowed_single_inverter_but_rejected_in_fleet():
    single = Topology(
        inverters=(Inverter(id="inv0", name="Single"),),
        batteries=(Battery(id="bat0", inverter_id="inv0"),),
        pv_arrays=(
            PVArray(
                id="pv0", inverter_id="inv0", forecast=ForecastSource(PV_PROFILE_EMHASS_NATIVE)
            ),
        ),
    )
    assert validate_topology(single) == ()

    fleet = Topology(
        inverters=(
            Inverter(id="inv0", name="Bat"),
            Inverter(id="inv1", name="PV"),
        ),
        batteries=(Battery(id="bat0", inverter_id="inv0"),),
        pv_arrays=(
            PVArray(
                id="pv0", inverter_id="inv1", forecast=ForecastSource(PV_PROFILE_EMHASS_NATIVE)
            ),
        ),
    )
    errors = validate_topology(fleet)
    assert any(PV_PROFILE_EMHASS_NATIVE in err for err in errors)

    none_pv = Topology(
        inverters=(Inverter(id="inv0", name="PV"),),
        pv_arrays=(
            PVArray(id="pv0", inverter_id="inv0", forecast=ForecastSource(PV_PROFILE_NONE)),
        ),
    )
    assert any(PV_PROFILE_NONE in err for err in validate_topology(none_pv))


def test_topology_warnings_flags_lossless_cross_inverter_cycle():
    lossless = Topology(
        inverters=(
            Inverter(id="inv0", name="Inv A", efficiency_dc_ac=1.0, efficiency_ac_dc=0.95),
            Inverter(id="inv1", name="Inv B", efficiency_dc_ac=0.95, efficiency_ac_dc=1.0),
        ),
        batteries=(
            Battery(id="bat0", inverter_id="inv0", capacity_wh=10000),
            Battery(id="bat1", inverter_id="inv1", capacity_wh=10000),
        ),
    )
    warnings = topology_warnings(lossless)
    assert len(warnings) == 1
    assert "Inv A" in warnings[0] and "Inv B" in warnings[0]

    realistic = Topology(
        inverters=(
            Inverter(id="inv0", name="Inv A", efficiency_dc_ac=0.96, efficiency_ac_dc=0.95),
            Inverter(id="inv1", name="Inv B", efficiency_dc_ac=0.96, efficiency_ac_dc=0.95),
        ),
        batteries=(
            Battery(id="bat0", inverter_id="inv0", capacity_wh=10000),
            Battery(id="bat1", inverter_id="inv1", capacity_wh=10000),
        ),
    )
    assert topology_warnings(realistic) == ()


def _inverter_subentry(**data) -> dict:
    return {
        "name": "Growatt 2",
        "has_battery": True,
        "has_solar": False,
        "use_primary_pv": False,
        "battery": {
            "capacity_wh": 10000,
            "charge_power_max_w": 3000,
            "discharge_power_max_w": 3000,
            "soc_entity": "sensor.growatt2_soc",
        },
        "limits": {"inverter_ac_output_max_w": 3000, "inverter_ac_input_max_w": 3000},
        **data,
    }


def test_inverter_subentries_reproduce_the_issue_33_topology():
    """Two AC-coupled battery inverters plus a solar-only one carrying PV array 0."""
    legacy_opts = _legacy_single_site_options()
    legacy_opts["battery"].update({"hybrid_inverter": False, "charge_efficiency": 0.9})
    topology = build_topology(
        legacy_opts,
        inverter_subentries=(
            ("b1", "Growatt 2", _inverter_subentry()),
            (
                "pv1",
                "Solis",
                {
                    "name": "Solis",
                    "has_battery": False,
                    "has_solar": True,
                    "use_primary_pv": True,
                    "limits": {"inverter_ac_output_max_w": 5000},
                },
            ),
        ),
    )

    derived = derive_emhass_topology(topology)
    assert derived.number_of_inverters == 3
    assert derived.battery_inverter_index == (0, 1)
    assert derived.pv_plant_inverter_index == (2,)
    assert derived.inverter_types == (
        InverterType.AC_COUPLED,
        InverterType.AC_COUPLED,
        InverterType.PV_ONLY,
    )
    assert derived.inverter_ids[1:] == ("inverter_b1", "inverter_pv1")
    assert topology.pv_arrays[0].id == PRIMARY_PV_ARRAY_ID
    assert topology.pv_arrays[0].inverter_id == "inverter_pv1"


def test_subentry_battery_inherits_tuning_and_ac_coupled_efficiency_is_lossy():
    legacy_opts = _legacy_single_site_options()
    legacy_opts["battery"]["weight_battery_discharge"] = 0.07
    legacy_opts["battery"]["self_discharge_power_w"] = 40.0
    topology = build_topology(
        legacy_opts,
        inverter_subentries=(
            ("b1", "Growatt 2", _inverter_subentry()),
            (
                "b2",
                "Hybrid",
                _inverter_subentry(has_solar=True, name="Hybrid", pv={"profile": "pv/solcast"}),
            ),
        ),
    )

    first, second = topology.batteries[0], topology.batteries[1]
    assert first.self_discharge_power_w == 40.0
    assert second.self_discharge_power_w == 0.0
    assert second.weight_battery_discharge == 0.07
    assert second.soc_entity == "sensor.growatt2_soc"
    ac_coupled, hybrid = topology.inverters[1:]
    assert ac_coupled.efficiency_dc_ac == ac_coupled.efficiency_ac_dc == 0.95
    assert hybrid.efficiency_dc_ac != 0.95
    assert topology.inverter_type("inverter_b2") is InverterType.HYBRID
    assert [pv.id for pv in topology.pv_arrays] == [PRIMARY_PV_ARRAY_ID, "pv_array_b2"]


def test_only_the_first_subentry_can_take_over_pv_array_0():
    claim = {"has_battery": False, "has_solar": True, "use_primary_pv": True}
    topology = build_topology(
        _legacy_single_site_options(),
        inverter_subentries=(("a", "A", claim), ("b", "B", claim)),
    )

    assert topology.pv_arrays[0].inverter_id == "inverter_a"
    assert topology.pv_arrays_for_inverter("inverter_b") == ()
    assert validate_topology(topology)  # B has nothing attached


def test_disabled_inverter_subentry_is_left_out_of_topology():
    from types import SimpleNamespace

    def row(data):
        return SimpleNamespace(subentry_type="inverter", title="B", data=data)

    data = {"has_battery": True, "battery": {"capacity_wh": 5000}}
    entry = SimpleNamespace(
        options={},
        subentries={"b": row({**data, "enabled": False}), "c": row(data)},
    )
    ids = lambda t: {i.id for i in t.inverters}  # noqa: E731
    assert "inverter_b" not in ids(build_topology_from_entry(entry))
    assert "inverter_c" in ids(build_topology_from_entry(entry))
    assert "inverter_b" in ids(build_topology_from_entry(entry, include_disabled=True))
