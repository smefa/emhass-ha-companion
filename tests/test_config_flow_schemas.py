"""The config flow's schemas must be constructible.

Selectors validate their own configuration on construction, so an out-of-range
`step` or a malformed selector raises only when the step is first rendered --
i.e. in front of a user, halfway through setup. Building every schema here
turns that into a test failure instead.
"""

from __future__ import annotations

from homeassistant.util.yaml import load_yaml
import pytest
import voluptuous as vol

from custom_components.emhass_companion.config_flow import (
    BATTERY_ADVANCED_KEYS,
    INVERTER_ADVANCED_KEYS,
    INVERTER_KEYS,
    STANDARD_TIME_STEPS,
    UNTESTED_NOTICE,
    _battery_blob_after_battery_form,
    _battery_blob_after_inverter_form,
    _battery_errors,
    _collect_grid,
    _collect_tariff,
    _default_profile_options,
    _flatten_sections,
    _grid_errors,
    _inverter_errors,
    _inverter_profile_selector,
    _load_picker_schema,
    _load_profile_selector,
    _nest_suggested,
    _profile_notes,
    _profile_picker_schema,
    _profile_selector,
    _tariff_errors,
    _tariff_side_schema,
    _time_step_options,
    _with_advanced,
    battery_schema,
    deferrable_schema,
    grid_schema,
    inverter_schema,
    price_forecast_options_schema,
    price_forecast_schema,
    tariff_side_schema,
    thermal_kind_schema,
    thermal_schema,
    water_tank_period_schema,
    water_tank_schema,
)
from custom_components.emhass_companion.const import (
    ADVANCED_SECTION,
    CONF_CAPACITY_COST_PER_KW,
    CONF_CHARGE_POWER_DERATING,
    CONF_COMPUTE_CURTAILMENT,
    CONF_GRID_EXPORT_LIMIT_ENTITY,
    CONF_GRID_IMPORT_LIMIT_ENTITY,
    CONF_HYBRID_INVERTER,
    CONF_INVERTER_AC_OUTPUT_MAX,
    CONF_MULTIPLIER,
    CONF_TIME_STEP,
    LOAD_PROFILE_CREATE_SENTINEL,
    PRICE_ADVANCED_PROFILES,
    PRICE_PROFILE_ORDER,
    PV_ADVANCED_PROFILES,
    RECURRENCE_ON_DEMAND,
    RECURRENCE_SURPLUS,
    TEMPERATURE_ADVANCED_PROFILES,
)
from custom_components.emhass_companion.profiles import BUILTIN_ROOT
from custom_components.emhass_companion.profiles.schema import Profile, validate_document


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_tariff_schema_builds(side):
    assert vol.Schema(_tariff_side_schema(side, {}))


def test_tariff_schema_builds_with_stored_values():
    stored = {"mode": "linear", "multiplier": 1.25, "adder": 0.5375}
    assert vol.Schema(_tariff_side_schema("buy", stored))


def test_thermal_model_picker_has_only_name_and_model():
    assert {str(key) for key in thermal_kind_schema({})} == {"name", "thermal_model"}
    assert vol.Schema(thermal_kind_schema({}))({"name": "Room"})["thermal_model"] == "room"


def _tank_settings():
    return {
        "temperature_sensor": "sensor.tank_temperature",
        "tank_volume_litres": 200,
        "nominal_power_w": 2000,
        "setback_temperature": 37,
        "comfort_temperature": 45,
        "max_temperature": 52,
        "hot_water_period_count": 2,
    }


@pytest.mark.parametrize("initial", [True, False])
def test_tank_schema_has_no_room_tuning_or_model_picker(initial):
    schema = water_tank_schema({}, initial=initial)
    keys = {str(key) for key in schema}
    assert not keys.intersection(
        {
            "sense",
            "heating_rate",
            "cooling_constant",
            "thermal_inertia",
            "thermal_model",
            "cop_curve",
        }
    )
    assert {"tank_volume_litres", "hot_water_period_count"} <= keys
    # Only the first setup offers the heater COP and comfort penalty, in Advanced.
    assert ("advanced" in keys) is initial
    if initial:
        section = next(value for key, value in schema.items() if str(key) == "advanced")
        assert {str(key) for key in section.schema.schema} == {
            "standby_loss_w",
            "heater_cop",
            "comfort_penalty",
        }
    assert not {"comfort_start", "comfort_end", "draw_start", "draw_end", "draw_energy_kwh"} & keys
    entity_owned = {
        "nominal_power_w",
        "setback_temperature",
        "comfort_temperature",
        "max_temperature",
    }
    assert entity_owned <= keys if initial else not entity_owned.intersection(keys)
    assert "standby_loss_w" not in keys


@pytest.mark.parametrize(
    ("field", "default"),
    [
        ("setback_temperature", 50),
        ("comfort_temperature", 60),
        ("max_temperature", 65),
        ("temperature_sensor", None),
    ],
)
def test_tank_temperature_defaults_and_required_sensor(field, default):
    schema = water_tank_schema({})
    data = {**_tank_settings(), "advanced": {}}
    marker = next(key for key in schema if str(key) == field)
    assert isinstance(marker, vol.Required)
    data.pop(field)
    if default is None:
        assert marker.default is vol.UNDEFINED
        with pytest.raises(vol.Invalid):
            vol.Schema(schema)(data)
    else:
        assert marker.default() == default
        assert vol.Schema(schema)(data)[field] == default
        stored_schema = water_tank_schema({field: default + 1})
        assert vol.Schema(stored_schema)(data)[field] == default + 1


def test_tank_advanced_defaults_are_an_immersion_element_with_hard_comfort():
    schema = vol.Schema(water_tank_schema({}))
    assert schema({**_tank_settings(), "advanced": {}})["advanced"] == {
        "standby_loss_w": 60,
        "heater_cop": 1.0,
        "comfort_penalty": 0.0,
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("standby_loss_w", -1),
        ("standby_loss_w", 1001),
        ("standby_loss_w", float("nan")),
        ("standby_loss_w", True),
        ("heater_cop", 0),
        ("heater_cop", 11),
        ("heater_cop", float("nan")),
        ("comfort_penalty", -1),
        ("comfort_penalty", 1001),
        ("comfort_penalty", float("inf")),
    ],
)
def test_tank_advanced_values_are_bounded_and_finite(field, value):
    with pytest.raises(vol.Invalid):
        vol.Schema(water_tank_schema({}))({**_tank_settings(), "advanced": {field: value}})


@pytest.mark.parametrize(
    "field",
    [
        "tank_volume_litres",
        "nominal_power_w",
        "setback_temperature",
        "comfort_temperature",
        "max_temperature",
        "hot_water_period_count",
    ],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), True])
def test_tank_numbers_must_be_finite(field, value):
    data = {**_tank_settings(), "advanced": {}}
    data[field] = value
    with pytest.raises(vol.Invalid):
        vol.Schema(water_tank_schema({}))(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tank_volume_litres", 0),
        ("nominal_power_w", 0),
        ("hot_water_period_count", 0),
        ("hot_water_period_count", 9),
        ("hot_water_period_count", 1.5),
        ("comfort_temperature", 96),
    ],
)
def test_tank_numbers_must_be_within_bounds(field, value):
    with pytest.raises(vol.Invalid):
        vol.Schema(water_tank_schema({}))({**_tank_settings(), "advanced": {}, field: value})


def test_tank_zero_consumption_supports_standby_only_and_cross_midnight():
    data = vol.Schema(water_tank_period_schema({}))(
        {"draw_energy_kwh": 0, "draw_start": "23:00:00", "draw_end": "01:00:00"}
    )
    assert data["draw_energy_kwh"] == 0
    assert data["draw_start"] == "23:00:00"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, True])
def test_period_energy_is_finite_nonnegative(value):
    with pytest.raises(vol.Invalid):
        vol.Schema(water_tank_period_schema({}))(
            {"draw_energy_kwh": value, "draw_start": "06:00:00", "draw_end": "08:00:00"}
        )


@pytest.mark.parametrize(("defaults", "expected"), [({}, 200), ({"tank_volume_litres": 150}, 150)])
@pytest.mark.parametrize("initial", [True, False])
def test_tank_volume_starts_at_a_realistic_size(defaults, expected, initial):
    schema = water_tank_schema(defaults, initial=initial)
    key = next(key for key in schema if str(key) == "tank_volume_litres")
    assert key.default() == expected


def test_tank_number_validation_retains_frontend_selector_serialization():
    from homeassistant.helpers import config_validation as cv

    schema = water_tank_schema({})
    validator = next(value for key, value in schema.items() if str(key) == "tank_volume_litres")
    serialized = cv.custom_serializer(validator)
    assert serialized["selector"]["number"]["unit_of_measurement"] == "L"


def test_whole_tank_form_serializes_without_replacing_global_number_selector():
    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers import selector
    from probatio import to_field_list

    original = selector.SELECTORS["number"]
    serialized = to_field_list(
        vol.Schema(water_tank_schema({})), custom_serializer=cv.custom_serializer
    )
    fields = {field["name"]: field for field in serialized}
    assert fields["tank_volume_litres"]["selector"]["number"]["unit_of_measurement"] == "L"
    advanced = {field["name"]: field for field in fields["advanced"]["schema"]}
    assert advanced["standby_loss_w"]["selector"]["number"]["max"] == 1000
    assert fields["hot_water_period_count"]["selector"]["number"]["min"] == 1
    assert fields["hot_water_period_count"]["selector"]["number"]["max"] == 8
    assert fields["temperature_sensor"]["selector"]["entity"]
    assert selector.SELECTORS["number"] is original is selector.NumberSelector


# --- export multiplier must never end up at 0 --------------------------------
# (schema-validation coverage for this lives in
# tests/integration/test_config_flow_schemas.py -- validating the full
# _tariff_side_schema dict always touches the template field too, which
# needs a real event loop.)


def test_collect_tariff_coerces_an_explicit_zero_sell_multiplier_to_one():
    """The schema's `min=0` does not reject 0 -- this is the other half of the
    fix, for a 0 actually typed into the field rather than left blank."""
    user_input = {
        "buy_mode": "linear",
        "buy_multiplier": 0,
        "buy_adder": 0.0,
        "sell_mode": "linear",
        "sell_multiplier": 0,
        "sell_adder": 0.0,
    }
    tariff = _collect_tariff(user_input)
    assert tariff["sell"][CONF_MULTIPLIER] == 1.0
    assert tariff["buy"][CONF_MULTIPLIER] == 0  # import is untouched


def test_collect_tariff_leaves_a_nonzero_sell_multiplier_alone():
    user_input = {
        "buy_mode": "linear",
        "sell_mode": "linear",
        "sell_multiplier": 1.25,
    }
    tariff = _collect_tariff(user_input)
    assert tariff["sell"][CONF_MULTIPLIER] == 1.25


def test_collect_tariff_never_persists_a_none_template():
    """A stored `None` (rather than an absent key) reintroduces the bug covered
    in tests/integration/test_config_flow_schemas.py.

    dict.get's fallback only applies when the key is missing entirely; a
    stored None survives every `.get(key, default)` read forever after.
    """
    user_input = {
        "buy_mode": "linear",
        "buy_multiplier": 1.0,
        "buy_adder": 0.0,
        "buy_template": "",  # left blank in the form
        "sell_mode": "linear",
        "sell_multiplier": 1.0,
        "sell_adder": 0.0,
        "sell_template": "",
    }
    tariff = _collect_tariff(user_input)
    assert "template" not in tariff["buy"]
    assert "template" not in tariff["sell"]


def test_collect_tariff_a_formula_wins_over_the_choice():
    tariff = _collect_tariff(
        {"buy_mode": "passthrough", "buy_template": "{{ spot * 2 }}"}, sides=("buy",)
    )
    assert tariff == {
        "buy": {"mode": "template", "multiplier": 1.0, "adder": 0.0, "template": "{{ spot * 2 }}"}
    }


def test_collect_tariff_full_price_drops_the_hidden_numbers():
    tariff = _collect_tariff(
        {"sell_mode": "passthrough", "sell_multiplier": 1.25, "sell_adder": 0.4}, sides=("sell",)
    )
    assert tariff == {"sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0}}


def test_template_choice_still_needs_a_formula():
    assert _tariff_errors({"buy_mode": "template"}, ("buy",)) == {"base": "template_required"}
    assert _tariff_errors({"buy_mode": "template", "buy_template": "{{ spot }}"}, ("buy",)) == {}


def test_sell_side_defaults_to_the_market_price_but_buy_to_adding_a_fee():
    def default_mode(side, stored):
        key = next(k for k in tariff_side_schema(side, stored) if str(k) == f"{side}_mode")
        return key.default()

    assert default_mode("sell", {}) == "passthrough"
    assert default_mode("buy", {}) == "linear"
    assert default_mode("sell", {"mode": "linear", "multiplier": 1.0, "adder": -0.05}) == "linear"


def test_battery_schema_builds():
    assert vol.Schema(battery_schema({}))


def test_hybrid_on_with_zero_ac_output_is_rejected():
    """The toggle defaults on and the watt field defaults to 0 -- that pair
    would send EMHASS a zero-capacity hybrid and make the plan infeasible."""
    assert _inverter_errors({CONF_HYBRID_INVERTER: True, CONF_INVERTER_AC_OUTPUT_MAX: 0}) == {
        CONF_INVERTER_AC_OUTPUT_MAX: "ac_output_required"
    }
    assert _inverter_errors({CONF_HYBRID_INVERTER: True}) == {
        CONF_INVERTER_AC_OUTPUT_MAX: "ac_output_required"
    }


def test_hybrid_on_with_a_positive_ac_output_is_accepted():
    assert _inverter_errors({CONF_HYBRID_INVERTER: True, CONF_INVERTER_AC_OUTPUT_MAX: 5000}) == {}


def test_hybrid_off_may_leave_ac_output_at_zero():
    """The watt fields are inert when the toggle is off, so 0 is not a plant."""
    assert _inverter_errors({CONF_HYBRID_INVERTER: False, CONF_INVERTER_AC_OUTPUT_MAX: 0}) == {}


def test_battery_schema_builds_with_a_derating_table():
    assert vol.Schema(
        battery_schema({CONF_CHARGE_POWER_DERATING: [[0.5, 0.84], [0.7, 0.42], [0.9, 0.23]]})
    )


def test_a_misordered_derating_table_is_rejected_on_the_form():
    assert _battery_errors(
        {
            CONF_CHARGE_POWER_DERATING: [
                {"soc_pct": 70, "charge_pct": 42},
                {"soc_pct": 50, "charge_pct": 84},
            ],
        }
    ) == {"base": "derating_not_ascending"}


def test_an_empty_derating_table_is_accepted():
    assert _battery_errors({CONF_CHARGE_POWER_DERATING: []}) == {}


def _advanced_keys(schema):
    inner = next(v for k, v in schema.items() if str(k) == ADVANCED_SECTION)
    return inner.schema.schema


def test_grid_schema_keeps_the_limits_and_time_step_basic():
    schema = grid_schema({})
    top = {str(key) for key in schema}
    assert {"grid_import_max_w", "grid_export_max_w", CONF_TIME_STEP} <= top
    assert ADVANCED_SECTION in top
    assert {str(k) for k in _advanced_keys(schema)} == {
        "grid_import_limit_entity",
        "grid_export_limit_entity",
        "phase_l1_entity",
        "phase_l2_entity",
        "phase_l3_entity",
        "main_fuse_a",
        "phase_margin_a",
        "phase_voltage_v",
        "phase_voltage_entity",
        "phase_limit_window_min",
        CONF_COMPUTE_CURTAILMENT,
        "mpc_interval_minutes",
        "horizon_hours",
        "dayahead_fallback_time",
    }


def test_an_unopened_advanced_section_submits_its_defaults():
    result = vol.Schema(grid_schema({}))(
        {"grid_import_max_w": 1, "grid_export_max_w": 1, CONF_TIME_STEP: "15", ADVANCED_SECTION: {}}
    )
    flat = _flatten_sections(result)
    assert ADVANCED_SECTION not in flat
    assert flat["horizon_hours"] and flat["mpc_interval_minutes"]
    assert flat[CONF_COMPUTE_CURTAILMENT] is False


def test_advanced_fields_without_a_default_are_optional():
    """Rule 1: a hidden field must stay valid untouched."""
    for key in _advanced_keys(grid_schema({})):
        assert not isinstance(key, vol.Required) or key.default is not vol.UNDEFINED, key


def test_flatten_picker_prefers_the_list_the_user_changed():
    """The prefilled list holds the current profile; a pick from the other wins."""
    from custom_components.emhass_companion.forms import flatten_picker

    # Current is in Advanced (prefilled); user picks Solcast in the basic list.
    both = {"profile": "pv/solcast", ADVANCED_SECTION: {"profile": "pv/custom"}}
    assert flatten_picker(both, "pv/custom")["profile"] == "pv/solcast"
    # Current is in the basic list; user picks from Advanced.
    both = {"profile": "pv/solcast", ADVANCED_SECTION: {"profile": "pv/custom"}}
    assert flatten_picker(both, "pv/solcast")["profile"] == "pv/custom"
    # Only one list answered, or both agree: unchanged behaviour.
    assert flatten_picker({"profile": "pv/solcast"}, "pv/custom")["profile"] == "pv/solcast"
    assert flatten_picker({ADVANCED_SECTION: {"profile": "pv/custom"}}, None)["profile"] == (
        "pv/custom"
    )


def test_flatten_sections_merges_and_drops_the_section_key():
    assert _flatten_sections({"a": 1, ADVANCED_SECTION: {"b": 2}}) == {"a": 1, "b": 2}
    assert _flatten_sections({"a": 1}) == {"a": 1}


def test_with_advanced_omits_an_empty_section():
    assert _with_advanced({"a": 1}, {}) == {"a": 1}


def test_nest_suggested_moves_advanced_keys_under_the_section():
    assert _nest_suggested({"a": 1, "b": 2}, {"b"}) == {"a": 1, ADVANCED_SECTION: {"b": 2}}
    assert _nest_suggested({"a": 1}, {"b"}) == {"a": 1}


def test_battery_schema_splits_basic_and_advanced():
    schema = battery_schema({})
    top = {str(k) for k in schema}
    assert {"use_battery", "capacity_wh", "soc_min", "soc_max"} <= top
    assert not top & INVERTER_KEYS
    advanced = {str(k) for k in _advanced_keys(schema)}
    assert advanced == set(BATTERY_ADVANCED_KEYS)
    assert not advanced & top


def test_battery_advanced_fields_are_valid_untouched():
    """Rule 1, and a basic-only save must keep every advanced default."""
    for key in _advanced_keys(battery_schema({})):
        assert not isinstance(key, vol.Required) or key.default is not vol.UNDEFINED, key
    result = vol.Schema(battery_schema({}))({"use_battery": True, ADVANCED_SECTION: {}})
    assert "charge_efficiency" in result[ADVANCED_SECTION]


def test_inverter_schema_splits_basic_and_advanced():
    schema = inverter_schema({})
    top = {str(k) for k in schema}
    assert {CONF_HYBRID_INVERTER, CONF_INVERTER_AC_OUTPUT_MAX, "inverter_ac_input_max_w"} <= top
    advanced = {str(k) for k in _advanced_keys(schema)}
    assert advanced == set(INVERTER_ADVANCED_KEYS)
    assert not advanced & top
    assert "pv_entity" not in top | advanced
    # The fuse phase is stored with the inverter settings but only asked on a multi-inverter site.
    assert set(INVERTER_KEYS) - {"inverter_phase"} == (top - {ADVANCED_SECTION} | advanced)
    assert "inverter_phase" not in top | advanced
    assert "inverter_phase" in {
        str(k) for k in inverter_schema({}, hide_hybrid=True) if str(k) != ADVANCED_SECTION
    }


def test_inverter_advanced_fields_are_valid_untouched():
    result = vol.Schema(inverter_schema({}))(
        {CONF_INVERTER_AC_OUTPUT_MAX: 5000, ADVANCED_SECTION: {}}
    )
    assert result[ADVANCED_SECTION]["inverter_efficiency_dc_ac"]


def test_the_two_forms_never_claim_the_same_stored_key():
    battery = {str(k) for k in battery_schema({})} | {
        str(k) for k in _advanced_keys(battery_schema({}))
    }
    assert not battery & INVERTER_KEYS


def test_saving_one_form_keeps_the_other_forms_stored_values():
    stored = {"capacity_wh": 10000, CONF_HYBRID_INVERTER: True, CONF_INVERTER_AC_OUTPUT_MAX: 5000}
    after_battery = _battery_blob_after_battery_form(stored, {"capacity_wh": 12000})
    assert after_battery == {
        "capacity_wh": 12000,
        CONF_HYBRID_INVERTER: True,
        CONF_INVERTER_AC_OUTPUT_MAX: 5000,
    }
    after_inverter = _battery_blob_after_inverter_form(
        stored, {CONF_HYBRID_INVERTER: False, CONF_INVERTER_AC_OUTPUT_MAX: 0}
    )
    assert after_inverter == {
        "capacity_wh": 10000,
        CONF_HYBRID_INVERTER: False,
        CONF_INVERTER_AC_OUTPUT_MAX: 0,
    }


def test_a_cleared_field_is_removed_from_the_stored_blob():
    stored = {"capacity_wh": 10000, CONF_CHARGE_POWER_DERATING: [[0.5, 0.8]]}
    assert _battery_blob_after_battery_form(stored, {"capacity_wh": 10000}) == {
        "capacity_wh": 10000
    }


def test_battery_section_opens_on_request():
    schema = battery_schema({}, advanced_open=True)
    section_key = next(k for k in schema if str(k) == ADVANCED_SECTION)
    assert schema[section_key].options["collapsed"] is False


def test_grid_schema_builds():
    assert vol.Schema(grid_schema({}))


def test_grid_schema_builds_with_a_detected_time_step():
    """The value async_step_grid passes in after detection must be renderable."""
    assert vol.Schema(grid_schema({CONF_TIME_STEP: 15}))


def test_the_grid_step_asks_only_about_emhass_curtailment():
    """The Companion's own negative-price rule is gone -- one curtailment
    question, and it is EMHASS's."""
    keys = {str(key) for key in _advanced_keys(grid_schema({}))}
    assert CONF_COMPUTE_CURTAILMENT in keys
    assert "curtail_on_negative_price" not in keys


def test_grid_step_no_longer_asks_for_a_capacity_charge():
    """It moved to the network tariff step ("Flat demand charge (manual)")."""
    assert CONF_CAPACITY_COST_PER_KW not in {str(key) for key in grid_schema({})}
    collected = _collect_grid(
        {"grid_import_max_w": 9000, "grid_export_max_w": 9000, CONF_COMPUTE_CURTAILMENT: True}
    )
    assert CONF_CAPACITY_COST_PER_KW not in collected
    assert collected[CONF_COMPUTE_CURTAILMENT] is True


def test_collect_grid_keeps_the_limit_sensors():
    submitted = {
        "grid_import_max_w": 9000,
        "grid_export_max_w": 9000,
        CONF_COMPUTE_CURTAILMENT: False,
        CONF_GRID_IMPORT_LIMIT_ENTITY: "sensor.phase_balanced_import_limit",
        CONF_GRID_EXPORT_LIMIT_ENTITY: "sensor.export_limit",
    }
    collected = _collect_grid(submitted)
    assert collected[CONF_GRID_IMPORT_LIMIT_ENTITY] == "sensor.phase_balanced_import_limit"
    assert collected[CONF_GRID_EXPORT_LIMIT_ENTITY] == "sensor.export_limit"


def test_a_blank_limit_sensor_is_stored_as_none():
    """_optional_blank drops the key entirely; storing None rather than nothing
    is what makes clearing the field in the options flow actually clear it."""
    collected = _collect_grid(
        {
            "grid_import_max_w": 9000,
            "grid_export_max_w": 9000,
            CONF_COMPUTE_CURTAILMENT: False,
        }
    )
    assert collected[CONF_GRID_IMPORT_LIMIT_ENTITY] is None
    assert collected[CONF_GRID_EXPORT_LIMIT_ENTITY] is None


# --- phase guard: main fuse + per-phase readings ------------------------------

_PHASES = {
    "phase_l1_entity": "sensor.l1",
    "phase_l2_entity": "sensor.l2",
    "phase_l3_entity": "sensor.l3",
}


def test_the_phase_guard_settings_live_in_the_advanced_section():
    keys = {str(key) for key in _advanced_keys(grid_schema({}))}
    assert {*_PHASES, "main_fuse_a", "phase_margin_a", "phase_voltage_v"} <= keys
    assert "phase_limit_window_min" in keys


def test_grid_section_opens_on_an_error():
    schema = grid_schema({}, advanced_open=True)
    section_key = next(k for k in schema if str(k) == ADVANCED_SECTION)
    assert schema[section_key].options["collapsed"] is False


def test_collect_grid_keeps_the_phase_guard():
    collected = _collect_grid(
        {
            "grid_import_max_w": 11000,
            "grid_export_max_w": 11000,
            CONF_COMPUTE_CURTAILMENT: False,
            **_PHASES,
            "main_fuse_a": 16,
            "phase_margin_a": 1.0,
        }
    )
    assert collected["phase_l3_entity"] == "sensor.l3"
    assert collected["main_fuse_a"] == 16
    assert collected["phase_voltage_v"] == 230.0
    assert collected["phase_voltage_entity"] is None


def test_a_cleared_fuse_is_stored_as_none_so_the_guard_turns_off():
    collected = _collect_grid(
        {"grid_import_max_w": 9000, "grid_export_max_w": 9000, CONF_COMPUTE_CURTAILMENT: False}
    )
    assert collected["main_fuse_a"] is None
    assert collected["phase_l1_entity"] is None


@pytest.mark.parametrize(
    ("submitted", "error"),
    [
        ({}, None),
        ({**_PHASES, "main_fuse_a": 16}, None),
        ({"phase_l1_entity": "sensor.l1", "main_fuse_a": 25}, None),
        (_PHASES, None),  # an empty fuse is the off switch
        (
            {"phase_l1_entity": "sensor.l1", "phase_l2_entity": "sensor.l2", "main_fuse_a": 16},
            "phase_entities_incomplete",
        ),
        ({"main_fuse_a": 16}, "phase_entities_incomplete"),
        ({**_PHASES, "main_fuse_a": 1, "phase_margin_a": 1.0}, "phase_margin_too_large"),
    ],
)
def test_the_phase_guard_is_all_or_nothing(submitted, error):
    assert _grid_errors(submitted) == ({"base": error} if error else {})


# --- time step: the dropdown offers presets plus whatever was detected -------


def test_time_step_options_include_every_standard_preset():
    options = _time_step_options({})
    assert set(STANDARD_TIME_STEPS) <= set(options)


def test_time_step_options_are_sorted_numerically_not_lexically():
    """Lexical sort would put "5" after "30" -- wrong order in the dropdown."""
    options = _time_step_options({})
    assert options == sorted(options, key=int)


def test_a_detected_value_outside_the_presets_is_added():
    """Nordpool's 15 minutes happens to be a preset; not every source will be."""
    options = _time_step_options({CONF_TIME_STEP: 20})
    assert "20" in options


def test_a_detected_value_already_a_preset_is_not_duplicated():
    options = _time_step_options({CONF_TIME_STEP: 15})
    assert options.count("15") == 1


def test_no_detected_value_still_offers_the_standard_presets():
    assert _time_step_options({}) == sorted(STANDARD_TIME_STEPS, key=int)


# --- time step: the field itself validates and coerces -----------------------


def _validate_time_step(raw):
    schema = vol.Schema(grid_schema({}))
    result = schema(
        {
            "grid_import_max_w": 9000,
            "grid_export_max_w": 9000,
            CONF_TIME_STEP: raw,
            ADVANCED_SECTION: {},
        }
    )
    return result[CONF_TIME_STEP]


def test_a_preset_value_is_coerced_to_int():
    assert _validate_time_step("30") == 30
    assert isinstance(_validate_time_step("30"), int)


def test_a_custom_typed_value_is_accepted():
    """The whole point: a resolution not in the preset list must still work."""
    assert _validate_time_step("22") == 22


def test_a_non_numeric_custom_value_is_rejected():
    with pytest.raises(vol.Invalid):
        _validate_time_step("not a number")


def test_an_out_of_range_value_is_rejected():
    with pytest.raises(vol.Invalid):
        _validate_time_step("0")
    with pytest.raises(vol.Invalid):
        _validate_time_step("500")


def test_profile_selector_builds():
    profiles = [
        Profile(key="price/a", path="a.yaml", kind="price", name="A", document={}),
        Profile(key="price/b", path="b.yaml", kind="price", name="B", document={}),
    ]
    assert _profile_selector(profiles)


def test_profile_selector_ranks_preferred_profiles_first():
    """See PRICE_PROFILE_ORDER/PV_PROFILE_ORDER: Nord Pool and Solcast lead
    the list rather than sorting alphabetically behind ENTSO-E/Tibber or
    forecast.solar."""
    profiles = [
        Profile(key="price/entsoe", path="a.yaml", kind="price", name="ENTSO-E", document={}),
        Profile(
            key="price/nordpool_custom",
            path="b.yaml",
            kind="price",
            name="Nord Pool (custom)",
            document={},
        ),
        Profile(
            key="price/nordpool_core",
            path="c.yaml",
            kind="price",
            name="Nord Pool (core)",
            document={},
        ),
    ]
    options = _profile_selector(profiles, PRICE_PROFILE_ORDER).config["options"]
    assert [option["value"] for option in options] == [
        "price/nordpool_core",
        "price/nordpool_custom",
        "price/entsoe",
    ]


def test_profile_selector_marks_an_untested_profile_in_its_label():
    """The picker is where the choice is made, so the warning has to be there.

    By the time the profile's notes are on screen the inverter has already
    been picked.
    """
    profiles = [
        Profile(
            key="inverter/tried",
            path="a.yaml",
            kind="inverter",
            name="Validated One",
            document={},
        ),
        Profile(
            key="inverter/untried",
            path="b.yaml",
            kind="inverter",
            name="Unvalidated One",
            document={"untested": True},
        ),
    ]
    labels = [option["label"] for option in _profile_selector(profiles).config["options"]]
    assert labels == ["Validated One", "Unvalidated One — UNTESTED"]


def test_untested_profile_notes_lead_with_the_warning():
    profile = Profile(
        key="inverter/untried",
        path="b.yaml",
        kind="inverter",
        name="Unvalidated One",
        document={"untested": True, "notes": "Pick the EMS mode select."},
    )
    notes = _profile_notes(profile)
    assert notes.startswith(UNTESTED_NOTICE)
    assert notes.endswith("Pick the EMS mode select.")


def test_a_tested_profile_gets_its_notes_unchanged():
    profile = Profile(
        key="inverter/tried",
        path="a.yaml",
        kind="inverter",
        name="Validated One",
        document={"notes": "Pick the EMS mode select."},
    )
    assert _profile_notes(profile) == "Pick the EMS mode select."


def test_inverter_picker_sorts_hardware_alphabetically_with_scripts_last():
    """The script fallback is what you reach for having failed to find your own
    inverter, so it belongs under the list rather than inside it."""
    profiles = [
        Profile(key="inverter/sungrow", path="a", kind="inverter", name="Sungrow", document={}),
        Profile(
            key="inverter/generic_script",
            path="b",
            kind="inverter",
            name="Scripts (works with any inverter)",
            document={},
        ),
        Profile(key="inverter/deye", path="c", kind="inverter", name="Deye", document={}),
    ]
    values = [option["value"] for option in _inverter_profile_selector(profiles).config["options"]]
    assert values == ["none", "inverter/deye", "inverter/sungrow", "inverter/generic_script"]


def test_inverter_picker_still_marks_untested_profiles():
    profiles = [
        Profile(
            key="inverter/deye", path="c", kind="inverter", name="Deye", document={"untested": True}
        ),
    ]
    labels = [option["label"] for option in _inverter_profile_selector(profiles).config["options"]]
    assert labels[1:] == ["Deye — UNTESTED"]


def test_profile_selector_with_no_order_keeps_the_given_order():
    profiles = [
        Profile(key="price/b", path="a.yaml", kind="price", name="B", document={}),
        Profile(key="price/a", path="b.yaml", kind="price", name="A", document={}),
    ]
    options = _profile_selector(profiles).config["options"]
    assert [option["value"] for option in options] == ["price/b", "price/a"]


@pytest.mark.parametrize("current", [None, LOAD_PROFILE_CREATE_SENTINEL, "load/sensor"])
def test_load_picker_uses_a_single_required_profile_choice(current):
    profiles = _picker_profiles("load", "load/sensor")
    schema = vol.Schema(_load_picker_schema(profiles, current=current))
    assert set(schema.schema) == {"profile"}
    (marker,) = schema.schema
    assert isinstance(marker, vol.Required)
    assert marker.description["suggested_value"] == current
    for value in [LOAD_PROFILE_CREATE_SENTINEL, "load/sensor"]:
        assert schema({"profile": value}) == {"profile": value}
    with pytest.raises(vol.Invalid):
        schema({"profile": LOAD_PROFILE_CREATE_SENTINEL, "advanced": {"profile": "load/sensor"}})


def test_load_profile_selector_puts_create_first_then_the_fixed_order():
    """See LOAD_PROFILE_ORDER: file-load order is alphabetical, not this."""
    profiles = [
        Profile(
            key="load/forecast_entity", path="a.yaml", kind="load", name="Forecast", document={}
        ),
        Profile(key="load/emhass_native", path="b.yaml", kind="load", name="Typical", document={}),
        Profile(key="load/sensor", path="c.yaml", kind="load", name="Sensor", document={}),
    ]
    options = _load_profile_selector(profiles).config["options"]
    assert [option["value"] for option in options] == [
        LOAD_PROFILE_CREATE_SENTINEL,
        "load/sensor",
        "load/emhass_native",
        "load/forecast_entity",
    ]


def test_load_profile_selector_sorts_unknown_profiles_after_the_fixed_ones():
    """A user-authored load profile has no place in LOAD_PROFILE_ORDER."""
    profiles = [
        Profile(key="load/sensor", path="a.yaml", kind="load", name="Sensor", document={}),
        Profile(key="load/custom", path="b.yaml", kind="load", name="Custom", document={}),
    ]
    options = _load_profile_selector(profiles).config["options"]
    assert [option["value"] for option in options] == [
        LOAD_PROFILE_CREATE_SENTINEL,
        "load/sensor",
        "load/custom",
    ]


def test_default_profile_options_uses_each_options_declared_default():
    profile = Profile(
        key="load/sensor",
        path="sensor.yaml",
        kind="load",
        name="Sensor",
        document={
            "options": {
                "entity": {"name": "Entity", "selector": {"entity": {}}},
                "method": {"name": "Method", "default": "typical", "selector": {"select": {}}},
            }
        },
    )
    assert _default_profile_options(profile, skip={"entity"}) == {"method": "typical"}


@pytest.mark.parametrize(
    "path",
    sorted(BUILTIN_ROOT.glob("*/*.yaml")),
    ids=lambda p: f"{p.parent.name}/{p.stem}",
)
def test_builtin_profile_options_render_as_a_schema(path):
    """Each profile's options must survive being turned into a form."""
    document = validate_document(load_yaml(str(path)))
    profile = Profile(
        key=f"{path.parent.name}/{path.stem}",
        path=str(path),
        kind=document["kind"],
        name=document["name"],
        document=document,
    )
    assert vol.Schema(profile.selector_schema()) is not None


def _picker_profiles(kind, *keys):
    return [Profile(key=key, path="x", kind=kind, name=key, document={}) for key in keys]


@pytest.mark.parametrize(
    ("kind", "hidden"),
    [
        ("price", PRICE_ADVANCED_PROFILES),
        ("pv", PV_ADVANCED_PROFILES),
        ("temperature", TEMPERATURE_ADVANCED_PROFILES),
    ],
)
def test_advanced_picker_profiles_are_real_builtin_profiles(kind, hidden):
    shipped = {f"{kind}/{path.stem}" for path in (BUILTIN_ROOT / kind).glob("*.yaml")}
    assert set(hidden) <= shipped


def test_a_picker_splits_only_while_the_main_list_has_something_in_it():
    everything = _picker_profiles("price", "price/tibber", *PRICE_ADVANCED_PROFILES)
    split = _profile_picker_schema("price", everything)
    assert {str(k) for k in split} == {"profile", ADVANCED_SECTION}

    only_hidden = _picker_profiles("price", *PRICE_ADVANCED_PROFILES)
    flat = _profile_picker_schema("price", only_hidden)
    assert {str(k) for k in flat} == {"profile"}


def test_the_picker_section_opens_for_a_saved_hidden_source():
    profiles = _picker_profiles("pv", "pv/solcast", "pv/none")
    closed = _profile_picker_schema("pv", profiles, current="pv/solcast")
    opened = _profile_picker_schema("pv", profiles, current="pv/none")
    key = next(k for k in closed if str(k) == ADVANCED_SECTION)
    assert closed[key].options["collapsed"] is True
    key = next(k for k in opened if str(k) == ADVANCED_SECTION)
    assert opened[key].options["collapsed"] is False


def _option_labels(schema, section: bool):
    top = next(k for k in schema if str(k) == ADVANCED_SECTION) if section else None
    fields = schema[top].schema.schema if section else schema
    (marker,) = (k for k in fields if str(k) == "profile")
    return {o["value"]: o["label"] for o in fields[marker].config["options"]}


def test_hidden_picker_sources_are_numbered_by_their_fixed_position():
    """An uninstalled source leaves a gap: the numbers must keep matching the
    numbered explanation in the translations."""
    profiles = _picker_profiles("price", "price/tibber", "price/fixed", "price/amber_express")
    schema = _profile_picker_schema("price", profiles)
    assert _option_labels(schema, section=True) == {
        "price/fixed": "1. price/fixed",
        "price/amber_express": "4. price/amber_express",
    }
    assert _option_labels(schema, section=False) == {"price/tibber": "price/tibber"}


def _builtin_profiles():
    for path in sorted(BUILTIN_ROOT.rglob("*.yaml")):
        document = validate_document(load_yaml(str(path)))
        yield Profile(
            key=f"{path.parent.name}/{path.stem}",
            path=str(path),
            kind=document["kind"],
            name=document["name"],
            document=document,
        )


def _every_form_schema():
    """Every form builder this integration has, in each variant it shows."""
    from custom_components.emhass_companion.const import RECURRENCES

    yield "grid", grid_schema({})
    yield "battery", battery_schema({})
    yield "inverter", inverter_schema({})
    yield "buy price", tariff_side_schema("buy", {})
    yield "sell price", tariff_side_schema("sell", {})
    yield "price forecast", price_forecast_schema()
    yield "price forecast options (eupowerprices)", price_forecast_options_schema("eupowerprices")
    yield (
        "price forecast options (energypriceforecast)",
        price_forecast_options_schema("energypriceforecast"),
    )
    yield "thermal", thermal_schema({})
    for recurrence in RECURRENCES:
        yield f"deferrable/{recurrence}", deferrable_schema({}, recurrence=recurrence)
    for kind, hidden in (
        ("price", PRICE_ADVANCED_PROFILES),
        ("pv", PV_ADVANCED_PROFILES),
        ("temperature", TEMPERATURE_ADVANCED_PROFILES),
    ):
        yield (
            f"{kind} picker",
            _profile_picker_schema(kind, _picker_profiles(kind, f"{kind}/other", *hidden)),
        )
    yield "load picker", _load_picker_schema(_picker_profiles("load", "load/sensor"))
    for profile in _builtin_profiles():
        yield f"profile {profile.key}", profile.selector_schema()


def test_no_hidden_field_is_required_without_a_default():
    """Rule 1, over every form: a collapsed section that is never opened submits
    only its defaults, so a field in it that has none would make the form
    unsavable."""
    checked = 0
    for name, schema in _every_form_schema():
        section = next((v for k, v in schema.items() if str(k) == ADVANCED_SECTION), None)
        if section is None:
            continue
        for key in section.schema.schema:
            checked += 1
            assert not isinstance(key, vol.Required) or key.default is not vol.UNDEFINED, (
                name,
                str(key),
            )
    assert checked > 50  # the walk actually reached the sections


def test_a_basic_only_save_keeps_stored_advanced_values():
    """Round trip: a form built from stored options, submitted the way Home
    Assistant sends an unopened section, must hand the stored values back."""
    battery = vol.Schema(
        battery_schema(
            {
                "charge_efficiency": 0.91,
                "weight_battery_discharge": 0.05,
                "self_consume_threshold_w": 250,
                "battery_first_priority": True,
            }
        )
    )({"use_battery": True, ADVANCED_SECTION: {}})[ADVANCED_SECTION]
    assert battery["charge_efficiency"] == 0.91
    assert battery["weight_battery_discharge"] == 0.05
    assert battery["self_consume_threshold_w"] == 250
    assert battery["battery_first_priority"] is True

    inverter = vol.Schema(
        inverter_schema({"inverter_efficiency_dc_ac": 0.93, "inverter_efficiency_ac_dc": 0.94})
    )({CONF_INVERTER_AC_OUTPUT_MAX: 5000, ADVANCED_SECTION: {}})[ADVANCED_SECTION]
    assert inverter["inverter_efficiency_dc_ac"] == 0.93
    assert inverter["inverter_efficiency_ac_dc"] == 0.94

    grid = _flatten_sections(
        vol.Schema(
            grid_schema({"horizon_hours": 12, "mpc_interval_minutes": 10, CONF_TIME_STEP: 15})
        )(
            {
                "grid_import_max_w": 9000,
                "grid_export_max_w": 9000,
                CONF_TIME_STEP: "15",
                ADVANCED_SECTION: {},
            }
        )
    )
    assert grid["horizon_hours"] == 12
    assert grid["mpc_interval_minutes"] == 10


def test_the_end_soc_reward_factor_lives_in_the_advanced_section():
    from custom_components.emhass_companion.const import CONF_BATTERY_SOC_FINAL_REWARD_FACTOR

    schema = battery_schema({})
    top = {str(k) for k in schema} - {ADVANCED_SECTION}
    advanced = {str(k) for k in _advanced_keys(schema)}
    assert CONF_BATTERY_SOC_FINAL_REWARD_FACTOR in advanced
    assert CONF_BATTERY_SOC_FINAL_REWARD_FACTOR not in top


def test_a_basic_only_save_keeps_the_stored_end_soc_reward_factor():
    section = vol.Schema(battery_schema({"battery_soc_final_reward_factor": 0.6}))(
        {"use_battery": True, ADVANCED_SECTION: {}}
    )[ADVANCED_SECTION]
    assert section["battery_soc_final_reward_factor"] == 0.6


def test_self_discharge_power_lives_in_advanced_for_primary_and_fleet_batteries():
    from custom_components.emhass_companion.config_flow import fleet_battery_schema
    from custom_components.emhass_companion.const import CONF_BATTERY_SELF_DISCHARGE_POWER

    for schema in (battery_schema({}), fleet_battery_schema({})):
        top = {str(k) for k in schema} - {ADVANCED_SECTION}
        advanced = {str(k) for k in _advanced_keys(schema)}
        assert CONF_BATTERY_SELF_DISCHARGE_POWER in advanced
        assert CONF_BATTERY_SELF_DISCHARGE_POWER not in top

    section = vol.Schema(battery_schema({"self_discharge_power_w": 40}))(
        {"use_battery": True, ADVANCED_SECTION: {}}
    )[ADVANCED_SECTION]
    assert section["self_discharge_power_w"] == 40


def test_room_offers_the_cop_curve_in_advanced_at_setup_and_flat_on_reconfigure():
    setup = thermal_schema({}, initial=True)
    advanced = next(value for key, value in setup.items() if str(key) == "advanced")
    assert "cop_curve" in {str(key) for key in advanced.schema.schema}
    assert "cop_curve" not in {str(key) for key in setup}
    assert "cop_curve" in {str(key) for key in thermal_schema({}, initial=False)}


def test_the_cop_curve_field_can_be_left_blank():
    schema = vol.Schema(thermal_schema({}, initial=False))
    assert "cop_curve" not in schema({"name": "Heat pump", "sense": "heat"})


def test_profile_selector_can_lead_with_a_none_option():
    """A list-mode select has no clear button, so removal needs an explicit option."""
    from custom_components.emhass_companion.config_flow import _profile_selector

    sel = _profile_selector([], none_option=("none", "None"))
    assert sel.config["options"][0]["value"] == "none"
    assert _profile_selector([]).config["options"] == []


def test_deferrable_offers_strict_time_window_in_advanced_at_setup_and_flat_on_reconfigure():
    setup = deferrable_schema({}, recurrence=RECURRENCE_ON_DEMAND, initial=True)
    advanced = next(value for key, value in setup.items() if str(key) == ADVANCED_SECTION)
    assert "strict_time_window" in {str(key) for key in advanced.schema.schema}
    assert "strict_time_window" not in {str(key) for key in setup}

    surplus_setup = deferrable_schema({}, recurrence=RECURRENCE_SURPLUS, initial=True)
    surplus_adv = next(
        value for key, value in surplus_setup.items() if str(key) == ADVANCED_SECTION
    )
    assert "strict_time_window" not in {str(key) for key in surplus_adv.schema.schema}

    assert "strict_time_window" in {str(key) for key in deferrable_schema({}, initial=False)}


def test_deferrable_offers_overhead_and_power_change_cost_in_advanced_at_setup():
    setup = deferrable_schema({}, initial=True)
    advanced = next(value for key, value in setup.items() if str(key) == ADVANCED_SECTION)
    adv_keys = {str(key) for key in advanced.schema.schema}
    assert {"overhead_power_w", "power_change_cost"} <= adv_keys
    assert "overhead_power_w" not in {str(key) for key in setup}
    assert "power_change_cost" not in {str(key) for key in setup}

    reconfigure_keys = {str(key) for key in deferrable_schema({}, initial=False)}
    assert "overhead_power_w" not in reconfigure_keys
    assert "power_change_cost" not in reconfigure_keys


def test_on_demand_deferrable_offers_later_slot_penalty_in_advanced_at_setup():
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    on_demand = deferrable_schema({}, recurrence=RECURRENCE_ON_DEMAND, initial=True)
    od_adv = next(value for key, value in on_demand.items() if str(key) == ADVANCED_SECTION)
    assert "later_slot_penalty" in {str(key) for key in od_adv.schema.schema}
    assert "later_slot_penalty" not in {str(key) for key in on_demand}

    daily = deferrable_schema({}, initial=True)
    daily_adv = next(value for key, value in daily.items() if str(key) == ADVANCED_SECTION)
    assert "later_slot_penalty" not in {str(key) for key in daily_adv.schema.schema}


def test_battery_schemas_include_active_power_loss_and_inverter_defaults_exclude_it():
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.emhass_companion.config_flow import (
        METERING_KEYS,
        InverterSubentryFlow,
        battery_schema,
        fleet_battery_schema,
        metering_schema,
    )
    from custom_components.emhass_companion.const import (
        CONF_BATTERY_ACTIVE_POWER_LOSS,
        DOMAIN,
    )

    assert CONF_BATTERY_ACTIVE_POWER_LOSS not in METERING_KEYS
    assert CONF_BATTERY_ACTIVE_POWER_LOSS not in {str(key) for key in metering_schema({})}

    for schema_fn in (battery_schema, fleet_battery_schema):
        schema = schema_fn({})
        adv = next(value for key, value in schema.items() if str(key) == ADVANCED_SECTION)
        assert CONF_BATTERY_ACTIVE_POWER_LOSS in {str(key) for key in adv.schema.schema}

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={"battery": {CONF_BATTERY_ACTIVE_POWER_LOSS: 40.0, "soc_min": 0.15}},
    )
    flow = InverterSubentryFlow()
    flow._get_entry = lambda: entry  # type: ignore[method-assign]
    flow.context = {"source": "user"}
    defaults = flow._battery_defaults()
    assert CONF_BATTERY_ACTIVE_POWER_LOSS not in defaults
    assert defaults["soc_min"] == 0.15
