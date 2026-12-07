"""The shipped Growatt SPA profile: percent rates and the priority mode, per inverter."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import load_yaml

from custom_components.emhass_companion.profiles import BUILTIN_ROOT, Profile, render_action
from custom_components.emhass_companion.profiles.schema import validate_document

OPTIONS = {
    "priority_select": "select.spa1_priority_mode",
    "charge_rate_number": "number.spa1_charge_power_rate",
    "discharge_rate_number": "number.spa1_discharge_power_rate",
    "ac_charge_select": "select.spa1_ac_charge_enable",
    "rated_power_w": 3000,
    "load_first_option": "Load First",
    "battery_first_option": "Battery First",
    "grid_first_option": "Grid First",
    "ac_charge_enabled_option": "Enabled",
}


def _profile() -> Profile:
    path = BUILTIN_ROOT / "inverter" / "growatt_spa_modbus.yaml"
    document = validate_document(load_yaml(str(path)))
    return Profile(
        key="inverter/growatt_spa_modbus",
        path=str(path),
        kind="inverter",
        name=document["name"],
        document=document,
    )


def _by_entity(steps: list[dict]) -> dict[str, dict]:
    return {step["target"]["entity_id"]: step for step in steps}


def test_the_profile_is_marked_untested_and_has_no_idle() -> None:
    profile = _profile()
    assert profile.document["untested"] is True
    assert not profile.defines("idle")


def test_forced_charge_writes_a_percent_of_the_rating(hass: HomeAssistant) -> None:
    steps = _by_entity(render_action(hass, _profile(), OPTIONS, "force_charge", power_w=-1500))

    assert steps[OPTIONS["charge_rate_number"]]["data"]["value"] == 50
    assert steps[OPTIONS["ac_charge_select"]]["data"]["option"] == "Enabled"
    assert steps[OPTIONS["priority_select"]]["data"]["option"] == "Battery First"


def test_forced_discharge_uses_grid_first_and_the_discharge_rate(hass: HomeAssistant) -> None:
    steps = _by_entity(render_action(hass, _profile(), OPTIONS, "force_discharge", power_w=600))

    assert steps[OPTIONS["discharge_rate_number"]]["data"]["value"] == 20
    assert steps[OPTIONS["priority_select"]]["data"]["option"] == "Grid First"
    assert OPTIONS["charge_rate_number"] not in steps


def test_a_plan_above_the_rating_is_trimmed_to_full_rate(hass: HomeAssistant) -> None:
    steps = _by_entity(render_action(hass, _profile(), OPTIONS, "force_charge", power_w=-9000))

    assert steps[OPTIONS["charge_rate_number"]]["data"]["value"] == 100


def test_self_consume_only_hands_the_priority_back(hass: HomeAssistant) -> None:
    steps = render_action(hass, _profile(), OPTIONS, "self_consume")

    assert [(s["target"]["entity_id"], s["data"]["option"]) for s in steps] == [
        ("select.spa1_priority_mode", "Load First")
    ]
