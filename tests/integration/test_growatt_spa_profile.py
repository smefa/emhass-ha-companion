"""The shipped Growatt SPA profile: percent rates and the priority mode, per inverter."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import load_yaml

from custom_components.emhass_companion.profiles import (
    BUILTIN_ROOT,
    Profile,
    render_action,
    step_is_skipped,
)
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
    "period_enable_select": "select.spa1_period_enable",
    "period_enabled_option": "Enabled",
    "period_disabled_option": "Disabled",
    "leave_priority_on_restore": False,
}


def _target(options: dict):
    from custom_components.emhass_companion.executor import _Target

    return _Target(options=options, soc=None, soc_target=None)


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


def test_idle_holds_in_battery_first_at_zero_charge_with_the_period_on(
    hass: HomeAssistant,
) -> None:
    profile = _profile()
    assert profile.document["untested"] is True
    steps = _by_entity(render_action(hass, profile, OPTIONS, "idle"))

    assert steps[OPTIONS["charge_rate_number"]]["data"]["value"] == 0
    assert steps[OPTIONS["priority_select"]]["data"]["option"] == "Battery First"
    assert steps[OPTIONS["period_enable_select"]]["data"]["option"] == "Enabled"


def test_restore_can_leave_the_priority_to_the_users_automations(hass: HomeAssistant) -> None:
    steps = _by_entity(render_action(hass, _profile(), OPTIONS, "restore"))
    assert steps[OPTIONS["priority_select"]]["data"]["option"] == "Load First"
    assert steps[OPTIONS["period_enable_select"]]["data"]["option"] == "Disabled"

    steps = render_action(
        hass, _profile(), {**OPTIONS, "leave_priority_on_restore": True}, "restore"
    )
    assert all(step_is_skipped(step) for step in steps)


def test_an_unset_period_enable_is_skipped(hass: HomeAssistant) -> None:
    unset = {k: v for k, v in OPTIONS.items() if k != "period_enable_select"}
    for options in ({**OPTIONS, "period_enable_select": ""}, unset):
        steps = render_action(hass, _profile(), options, "force_charge", power_w=-1500)
        assert sum(step_is_skipped(step) for step in steps) == 1


def test_an_unset_ac_charge_enable_is_skipped(hass: HomeAssistant) -> None:
    profile = _profile()
    option = profile.document["options"]["ac_charge_select"]
    assert option["required"] is False
    assert option["suggest"] == []

    unset = {k: v for k, v in OPTIONS.items() if k != "ac_charge_select"}
    for options in (
        {**OPTIONS, "ac_charge_select": ""},
        {**OPTIONS, "ac_charge_select": None},
        unset,
    ):
        raw = render_action(hass, profile, options, "force_charge", power_w=-1500)
        assert sum(step_is_skipped(step) for step in raw) == 1
        active = _by_entity([step for step in raw if not step_is_skipped(step)])
        assert set(active) == {
            OPTIONS["period_enable_select"],
            OPTIONS["charge_rate_number"],
            OPTIONS["priority_select"],
        }
        assert active[OPTIONS["charge_rate_number"]]["data"]["value"] == 50
        assert active[OPTIONS["priority_select"]]["data"]["option"] == "Battery First"


def test_leave_priority_default_is_a_real_false() -> None:
    option = _profile().document["options"]["leave_priority_on_restore"]
    assert option["default"] is False


def test_write_frequency_options_override_the_profile_control() -> None:
    profile = _profile()
    defaults = profile.control_for(OPTIONS)
    assert (defaults["deadband_w"], defaults["min_write_interval_s"]) == (150, 300)

    tuned = profile.control_for({**OPTIONS, "deadband_w": 400, "min_write_interval_s": 900})
    assert (tuned["deadband_w"], tuned["min_write_interval_s"]) == (400, 900)
    assert profile.control["deadband_w"] == 150


def test_the_profile_offers_the_write_frequency_options_with_the_profiles_own_values() -> None:
    options = _profile().document["options"]
    control = _profile().control
    for key in ("deadband_w", "min_write_interval_s", "round_to"):
        assert options[key]["advanced"] is True
        assert float(options[key]["default"]) == control[key]


def test_a_coarser_rate_step_rounds_the_written_rate(hass: HomeAssistant) -> None:
    steps = _by_entity(
        render_action(hass, _profile(), {**OPTIONS, "round_to": 10}, "force_charge", power_w=-1380)
    )
    assert steps[OPTIONS["charge_rate_number"]]["data"]["value"] == 50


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


def test_forced_discharge_uses_load_first_and_skips_rate_when_export_blocked(
    hass: HomeAssistant,
) -> None:
    raw = render_action(
        hass, _profile(), OPTIONS, "force_discharge", power_w=600, no_discharge_to_grid=True
    )
    assert sum(step_is_skipped(step) for step in raw) == 1
    active = [step for step in raw if not step_is_skipped(step)]
    assert [(s["target"]["entity_id"], s["data"]["option"]) for s in active] == [
        ("select.spa1_period_enable", "Disabled"),
        ("select.spa1_priority_mode", "Load First"),
    ]


def test_a_plan_above_the_rating_is_trimmed_to_full_rate(hass: HomeAssistant) -> None:
    steps = _by_entity(render_action(hass, _profile(), OPTIONS, "force_charge", power_w=-9000))

    assert steps[OPTIONS["charge_rate_number"]]["data"]["value"] == 100


def test_self_consume_is_load_first_with_the_period_off(hass: HomeAssistant) -> None:
    steps = render_action(hass, _profile(), OPTIONS, "self_consume")

    assert [(s["target"]["entity_id"], s["data"]["option"]) for s in steps] == [
        ("select.spa1_period_enable", "Disabled"),
        ("select.spa1_priority_mode", "Load First"),
    ]


def test_a_blank_restore_is_kept_rather_than_replaced_by_self_consume(
    hass: HomeAssistant,
) -> None:
    from custom_components.emhass_companion.executor import Executor

    profile = _profile()
    assert profile.control["restore_may_be_empty"] is True
    options = {**OPTIONS, "leave_priority_on_restore": True}
    executor = Executor.__new__(Executor)
    executor.hass = hass

    assert executor._resolve_restore_action(profile, _target(options)) == "restore"
