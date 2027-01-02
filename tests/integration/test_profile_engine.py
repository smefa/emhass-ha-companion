"""Profile resolution against a live Home Assistant state machine.

Covers the parts of the engine that need templates, entity states, or service
calls, using the same recorded fixtures as the platform-independent tests.
"""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path

from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml
import pytest

from custom_components.emhass_companion.config_flow import _suggested_entities
from custom_components.emhass_companion.profiles import BUILTIN_ROOT, Profile
from custom_components.emhass_companion.profiles.engine import (
    action_variables,
    async_execute_steps,
    async_resolve_series,
    convert_curtail_power,
    convert_power,
    render,
    render_action,
    without_skipped_steps,
)
from custom_components.emhass_companion.profiles.schema import ProfileError, validate_document

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _builtin(key: str) -> Profile:
    kind, _, stem = key.partition("/")
    path = BUILTIN_ROOT / kind / f"{stem}.yaml"
    document = validate_document(load_yaml(str(path)))
    return Profile(key=key, path=str(path), kind=kind, name=document["name"], document=document)


def test_fronius_profile_exposes_write_frequency_options() -> None:
    profile = _builtin("inverter/fronius_gen24_native")
    control = profile.control_for({})
    assert (
        control["min_write_interval_s"],
        control["deadband_w"],
        control["round_to"],
    ) == (30, 100, 1)

    tuned = profile.control_for({"min_write_interval_s": 15, "deadband_w": 250, "round_to": 5})
    assert (
        tuned["min_write_interval_s"],
        tuned["deadband_w"],
        tuned["round_to"],
    ) == (15, 250, 5)

    for key in ("min_write_interval_s", "deadband_w", "round_to"):
        assert profile.document["options"][key]["advanced"] is True
        assert float(profile.document["options"][key]["default"]) == float(control[key])


# --- attribute sources -------------------------------------------------------


async def test_nordpool_custom_profile_resolves(hass: HomeAssistant) -> None:
    data = _fixture("nordpool_custom.json")
    hass.states.async_set(
        "sensor.nordpool",
        "0.84",
        {"raw_today": data["raw_today"], "raw_tomorrow": data["raw_tomorrow"]},
    )

    series = await async_resolve_series(
        hass, _builtin("price/nordpool_custom"), {"entity": "sensor.nordpool"}
    )

    assert len(series) == len(data["raw_today"]) + len(data["raw_tomorrow"])


async def test_missing_attribute_is_skipped_not_fatal(hass: HomeAssistant) -> None:
    """raw_tomorrow is simply absent until the market publishes."""
    data = _fixture("nordpool_custom.json")
    hass.states.async_set("sensor.nordpool", "0.84", {"raw_today": data["raw_today"]})

    series = await async_resolve_series(
        hass, _builtin("price/nordpool_custom"), {"entity": "sensor.nordpool"}
    )

    assert len(series) == len(data["raw_today"])


async def test_missing_entity_is_reported_clearly(hass: HomeAssistant) -> None:
    with pytest.raises(ProfileError, match=r"sensor\.nope"):
        await async_resolve_series(
            hass, _builtin("price/nordpool_custom"), {"entity": "sensor.nope"}
        )


async def test_solcast_profile_sums_multiple_entities(hass: HomeAssistant) -> None:
    """Today and tomorrow are separate entities whose series concatenate."""
    records = _fixture("solcast.json")["detailedForecast"]
    hass.states.async_set("sensor.today", "50", {"detailedForecast": records})
    hass.states.async_set("sensor.tomorrow", "40", {"detailedForecast": []})

    series = await async_resolve_series(
        hass,
        _builtin("pv/solcast"),
        {
            "entities": ["sensor.today", "sensor.tomorrow"],
            "estimate": "pv_estimate",
        },
    )

    assert len(series) == len(records)
    # kW in the source, W in the result.
    assert series.values[0] == pytest.approx(7374.9)


async def test_partially_missing_entities_shorten_instead_of_failing(
    hass: HomeAssistant,
) -> None:
    """One absent sensor out of several must not cost the whole optimisation.

    The Solcast default now includes the day-3 sensor for End SOC's tail
    analysis; a user who disables it (or an integration mid-reload) should get
    a shorter series and a warning, not a dead run. Only a selection where
    nothing resolves stays a hard error (covered above).
    """
    records = _fixture("solcast.json")["detailedForecast"]
    hass.states.async_set("sensor.today", "50", {"detailedForecast": records})

    series = await async_resolve_series(
        hass,
        _builtin("pv/solcast"),
        {
            "entities": ["sensor.today", "sensor.day3_gone"],
            "estimate": "pv_estimate",
        },
    )

    assert len(series) == len(records)


async def test_solcast_estimate_option_selects_the_field(hass: HomeAssistant) -> None:
    records = _fixture("solcast.json")["detailedForecast"]
    hass.states.async_set("sensor.today", "50", {"detailedForecast": records})

    p10 = await async_resolve_series(
        hass, _builtin("pv/solcast"), {"entities": ["sensor.today"], "estimate": "pv_estimate10"}
    )
    p90 = await async_resolve_series(
        hass, _builtin("pv/solcast"), {"entities": ["sensor.today"], "estimate": "pv_estimate90"}
    )

    assert p10.values[0] < p90.values[0]


# --- service sources ---------------------------------------------------------


async def test_service_source_iterates_days_and_digs_the_response(
    hass: HomeAssistant,
) -> None:
    calls: list[dict] = []

    async def _handler(call):
        calls.append(dict(call.data))
        return {
            "SE3": [
                {"start": f"{call.data['date']}T00:00:00+00:00", "price": 400.0},
                {"start": f"{call.data['date']}T01:00:00+00:00", "price": 500.0},
            ]
        }

    hass.services.async_register(
        "nordpool",
        "get_prices_for_date",
        _handler,
        supports_response=SupportsResponse.ONLY,
    )

    series = await async_resolve_series(
        hass, _builtin("price/nordpool_core"), {"config_entry": "abc", "area": "SE3"}
    )

    # Today and tomorrow, two records each.
    assert len(calls) == 2
    assert len(series) == 4
    # currency/MWh in, currency/kWh out.
    assert series.values[0] == pytest.approx(0.4)


async def test_service_source_tolerates_no_data_for_tomorrow(
    hass: HomeAssistant,
) -> None:
    """Tomorrow's prices do not exist for most of the day.

    The fake handler must fail for the *actual* tomorrow, computed the same
    way the code under test computes it -- not a hardcoded date, and not a
    date-string suffix, which previously matched "today" too on whatever day
    of the month happened to end in one of the chosen digits (this test broke
    on the 29th because "today" is literally 2026-07-29; it would have broken
    again on the 30th, 31st and 1st of any month).
    """
    tomorrow = (dt_util.now().date() + timedelta(days=1)).isoformat()

    async def _handler(call):
        if call.data["date"] == tomorrow:
            raise ValueError("no data")
        return {"SE3": [{"start": "2026-07-28T00:00:00+00:00", "price": 400.0}]}

    hass.services.async_register(
        "nordpool", "get_prices_for_date", _handler, supports_response=SupportsResponse.ONLY
    )

    # Today's call succeeds; tomorrow's fails and must not break the run.
    series = await async_resolve_series(
        hass, _builtin("price/nordpool_core"), {"config_entry": "abc", "area": "SE3"}
    )
    assert len(series) == 1


async def test_unknown_response_path_lists_the_available_keys(
    hass: HomeAssistant,
) -> None:
    async def _handler(call):
        return {"SE3": []}

    hass.services.async_register(
        "nordpool", "get_prices_for_date", _handler, supports_response=SupportsResponse.ONLY
    )

    with pytest.raises(ProfileError, match="SE3"):
        await async_resolve_series(
            hass, _builtin("price/nordpool_core"), {"config_entry": "abc", "area": "NO1"}
        )


async def test_response_path_digs_through_a_dotted_entity_id(hass: HomeAssistant) -> None:
    """`weather.home.forecast` must resolve `weather.home` as one key."""

    async def _handler(call):
        return {
            "weather.home": {
                "forecast": [
                    {"datetime": "2026-11-07T10:00:00+00:00", "temperature": 4.5},
                    {"datetime": "2026-11-07T11:00:00+00:00", "temperature": 5.0},
                ]
            }
        }

    hass.services.async_register(
        "weather", "get_forecasts", _handler, supports_response=SupportsResponse.ONLY
    )

    series = await async_resolve_series(
        hass, _builtin("temperature/weather_entity"), {"entity": "weather.home"}
    )
    assert list(series.values) == [4.5, 5.0]


async def test_forecast_solar_profile_maps_the_hourly_energy(hass: HomeAssistant) -> None:
    """get_forecast answers with flat {timestamp: value} maps, not records."""
    data = _fixture("forecast_solar.json")
    calls: list[dict] = []

    async def _handler(call):
        calls.append(dict(call.data))
        return data

    hass.services.async_register(
        "forecast_solar", "get_forecast", _handler, supports_response=SupportsResponse.ONLY
    )

    series = await async_resolve_series(
        hass, _builtin("pv/forecast_solar"), {"config_entry": "abc"}
    )

    assert calls == [{"config_entry": "abc", "resolution": "hourly"}]
    assert len(series) == len(data["wh_period"])
    # Wh over the hour, i.e. mean W -- not the instantaneous watts.
    assert list(series.values)[:3] == [23.0, 598.0, 1543.0]
    # Site-timezone keys are normalised to UTC.
    assert series.start == dt_util.parse_datetime("2026-06-15T02:00:00+00:00")


async def test_a_response_path_landing_on_a_nested_mapping_is_still_reported(
    hass: HomeAssistant,
) -> None:
    """Only a flat {timestamp: number} map is read as a series."""

    async def _handler(call):
        return {"wh_period": {"2026-06-15T04:00:00+02:00": {"value": 23}}}

    hass.services.async_register(
        "forecast_solar", "get_forecast", _handler, supports_response=SupportsResponse.ONLY
    )

    with pytest.raises(ProfileError, match="expected a list"):
        await async_resolve_series(hass, _builtin("pv/forecast_solar"), {"config_entry": "abc"})


async def test_forecast_solar_is_offered_only_where_the_action_exists(
    hass: HomeAssistant,
) -> None:
    """Before HA 2026.12 the integration has no get_forecast action."""
    from custom_components.emhass_companion.profiles import _is_detected

    profile = _builtin("pv/forecast_solar")
    hass.config.components.add("forecast_solar")
    assert not _is_detected(hass, profile)

    async def _handler(call):
        return {}

    hass.services.async_register(
        "forecast_solar", "get_forecast", _handler, supports_response=SupportsResponse.ONLY
    )
    assert _is_detected(hass, profile)


# --- typical household load ---------------------------------------------------


async def test_typical_household_profile_resolves_via_its_own_service(
    hass: HomeAssistant,
) -> None:
    """End-to-end through the integration's own registered service, not a mock.

    Exercises the whole path a real optimisation run takes: the profile's
    `average_w` option is rendered into the service call, the service (backed
    by typical_load.typical_day_records) computes two days of records, and the
    engine digs them out via `response_path: forecast`.
    """
    from custom_components.emhass_companion.services import async_register_services

    async_register_services(hass)

    series = await async_resolve_series(hass, _builtin("load/emhass_native"), {"average_w": 1200})

    # for_days: [0, 1] -- today and tomorrow, 48 half-hour records each.
    assert len(series) == 96
    assert series.step().total_seconds() == 30 * 60
    assert all(value >= 0 for value in series.values)


async def test_typical_household_profile_scales_with_average_w(hass: HomeAssistant) -> None:
    """Doubling the declared average must double the whole forecast."""
    from custom_components.emhass_companion.services import async_register_services

    async_register_services(hass)

    low = await async_resolve_series(hass, _builtin("load/emhass_native"), {"average_w": 600})
    high = await async_resolve_series(hass, _builtin("load/emhass_native"), {"average_w": 1200})

    assert sum(high.values) == pytest.approx(2 * sum(low.values), rel=0.01)


# --- template escape hatch ---------------------------------------------------


async def test_template_source_resolves(hass: HomeAssistant) -> None:
    """The escape hatch mirrors what users already write in rest_command."""
    hass.states.async_set(
        "sensor.custom",
        "1",
        {"prices": [{"t": "2026-07-28T10:00:00+00:00", "p": 1.5}]},
    )
    profile = Profile(
        key="price/custom",
        path="custom.yaml",
        kind="price",
        name="Custom",
        document=validate_document(
            {
                "name": "Custom",
                "kind": "price",
                "version": 1,
                "source": {
                    "type": "template",
                    "value": "{{ state_attr('sensor.custom','prices') }}",
                },
                "series": {"time": "t", "value": "p"},
            }
        ),
    )

    series = await async_resolve_series(hass, profile, {})

    assert series.values == (1.5,)


async def test_template_returning_a_scalar_is_reported(hass: HomeAssistant) -> None:
    profile = Profile(
        key="price/bad",
        path="bad.yaml",
        kind="price",
        name="Bad",
        document=validate_document(
            {
                "name": "Bad",
                "kind": "price",
                "version": 1,
                "source": {"type": "template", "value": "{{ 42 }}"},
                "series": {"time": "t", "value": "p"},
            }
        ),
    )

    with pytest.raises(ProfileError, match="expected a list"):
        await async_resolve_series(hass, profile, {})


# --- settings rendering ------------------------------------------------------


def test_render_keeps_non_string_leaves_typed(hass: HomeAssistant) -> None:
    """Numbers must reach EMHASS as numbers, not strings."""
    rendered = render(
        hass,
        {"a": "{{ options.n }}", "b": 5, "c": "plain", "d": ["{{ options.n }}"]},
        {"options": {"n": 42}},
    )
    assert rendered == {"a": 42, "b": 5, "c": "plain", "d": [42]}


# --- profiles added in phase 5 -----------------------------------------------


async def test_entsoe_profile_resolves(hass: HomeAssistant) -> None:
    data = _fixture("entsoe.json")
    hass.states.async_set("sensor.entsoe_average", "0.09", {"prices": data["prices"]})

    series = await async_resolve_series(
        hass, _builtin("price/entsoe"), {"entity": "sensor.entsoe_average"}
    )

    assert len(series) == len(data["prices"])
    assert series.values[0] == pytest.approx(0.1234)


async def test_elcom_profile_resolves(hass: HomeAssistant) -> None:
    data = _fixture("elcom.json")
    hass.states.async_set("sensor.elcom_price", "0.25", data)

    series = await async_resolve_series(
        hass, _builtin("price/elcom"), {"entity": "sensor.elcom_price"}
    )

    assert len(series) == 192
    assert series.values[0] == pytest.approx(0.25)
    assert series.values[-1] == pytest.approx(0.25 + 0.001 * 95)


async def test_sfoe_profile_resolves_with_negative_prices_and_empty_tomorrow(
    hass: HomeAssistant,
) -> None:
    data = _fixture("sfoe.json")
    hass.states.async_set("sensor.solar_reference_price_feedin_price_1", "0.19886", data)

    series = await async_resolve_series(
        hass,
        _builtin("price/sfoe"),
        {"entity": "sensor.solar_reference_price_feedin_price_1"},
    )

    assert len(series) == 5
    assert series.values[0] == pytest.approx(0.19886)
    assert series.values[2] == pytest.approx(-0.0154)
    assert series.values[3] == pytest.approx(-0.0215)
    assert series.values[-1] == pytest.approx(0.24105)


async def test_tibber_profile_digs_the_named_home(hass: HomeAssistant) -> None:
    data = _fixture("tibber.json")

    async def _handler(call):
        return data

    hass.services.async_register(
        "tibber", "get_prices", _handler, supports_response=SupportsResponse.ONLY
    )

    series = await async_resolve_series(hass, _builtin("price/tibber"), {"home": "Hemma"})

    assert len(series) == 3
    assert series.values[0] == pytest.approx(1.4321)


async def test_tibber_unknown_home_lists_the_real_ones(hass: HomeAssistant) -> None:
    """The home name comes from the Tibber app and is easy to get wrong."""

    async def _handler(call):
        return _fixture("tibber.json")

    hass.services.async_register(
        "tibber", "get_prices", _handler, supports_response=SupportsResponse.ONLY
    )

    with pytest.raises(ProfileError) as err:
        await async_resolve_series(hass, _builtin("price/tibber"), {"home": "Huset"})

    assert "Hemma" in str(err.value)
    assert "Sommarstuga" in str(err.value)


async def test_generic_price_profile_reads_two_attributes(hass: HomeAssistant) -> None:
    """Today and tomorrow commonly live on separate attributes."""
    data = _fixture("nordpool_custom.json")
    hass.states.async_set(
        "sensor.custom",
        "0.5",
        {"raw_today": data["raw_today"], "raw_later": data["raw_today"][:2]},
    )

    series = await async_resolve_series(
        hass,
        _builtin("price/generic_attribute"),
        {
            "entity": "sensor.custom",
            "attribute": "raw_today",
            "second_attribute": "raw_later",
            "time_field": "start",
            "value_field": "value",
            "scale": 1,
        },
    )

    # The two attributes overlap entirely, so duplicates collapse by timestamp.
    assert len(series) == len(data["raw_today"])


async def test_generic_price_profile_without_a_second_attribute(
    hass: HomeAssistant,
) -> None:
    """A blank second attribute must be skipped, not looked up as ""."""
    data = _fixture("nordpool_custom.json")
    hass.states.async_set("sensor.custom", "0.5", {"raw_today": data["raw_today"]})

    series = await async_resolve_series(
        hass,
        _builtin("price/generic_attribute"),
        {
            "entity": "sensor.custom",
            "attribute": "raw_today",
            "second_attribute": "",
            "time_field": "start",
            "value_field": "value",
            "scale": 1,
        },
    )

    assert len(series) == len(data["raw_today"])


async def test_generic_pv_profile_scales_to_watts(hass: HomeAssistant) -> None:
    records = _fixture("solcast.json")["detailedForecast"]
    hass.states.async_set("sensor.any_forecast", "5", {"forecast": records})

    series = await async_resolve_series(
        hass,
        _builtin("pv/generic_attribute"),
        {
            "entities": ["sensor.any_forecast"],
            "attribute": "forecast",
            "time_field": "period_start",
            "value_field": "pv_estimate",
            "scale": 1000,
        },
    )

    assert series.values[0] == pytest.approx(7374.9)


async def test_settings_only_profiles_contribute_no_series(hass: HomeAssistant) -> None:
    """Profiles that delegate to EMHASS must not pretend to fetch anything."""
    from custom_components.emhass_companion.profiles import resolve_settings

    profile = _builtin("pv/emhass_native")
    assert profile.produces_series is False

    settings = resolve_settings(
        hass,
        profile,
        {
            "peak_power_w": 9500,
            "inverter_power_w": 8000,
            "surface_tilt": 30,
            "surface_azimuth": 180,
        },
    )
    assert settings["weather_forecast_method"] == "open-meteo"
    # Rendered as a number, not the string "9500".
    assert settings["pv_module_model"] == [9500]


# --- template errors are normalised, not raw exceptions ----------------------


async def test_a_malformed_template_raises_profileerror(hass: HomeAssistant) -> None:
    """Otherwise a typo in a user's own profile crashes as a raw exception.

    render() is the single function every source type funnels through
    (attributes, service, template, and settings/action rendering), so this
    one call site protects all of them.
    """
    with pytest.raises(ProfileError, match="Template error"):
        render(hass, "{{ this is not valid jinja %}", {})


async def test_an_undefined_reference_at_render_time_raises_profileerror(
    hass: HomeAssistant,
) -> None:
    """Valid syntax, but a variable the profile author typo'd.

    HA's Jinja environment renders a bare undefined reference as an empty
    string rather than raising (only a *warning* is logged), so the case that
    actually raises -- and the one worth guarding -- is calling a method on
    that undefined value, exactly as `options.typo.upper()` would if a profile
    author mistyped an option name and then used it.
    """
    with pytest.raises(ProfileError):
        render(hass, "{{ options.typo_ed_field.upper() }}", {"options": {}})


async def test_test_profile_service_reports_a_bad_template_instead_of_raising(
    hass: HomeAssistant,
) -> None:
    """The diagnostic service's whole purpose is a clean answer, not a crash."""
    from custom_components.emhass_companion.profiles.schema import Profile

    profile = Profile(
        key="price/broken",
        path="broken.yaml",
        kind="price",
        name="Broken",
        document=validate_document(
            {
                "name": "Broken",
                "kind": "price",
                "version": 1,
                "emhass": {"load_peak_hours_cost": "{{ 1 / 0 }}"},
            }
        ),
    )

    from custom_components.emhass_companion.profiles import resolve_settings

    with pytest.raises(ProfileError):
        resolve_settings(hass, profile, {})


# --- inverter power conversion -----------------------------------------------
#
# The unit a profile declares is the difference between 1500 W and 1500 % of
# rated. Each case here is a hundred-fold error delivered to a real battery if
# the conversion regresses.


def _control_profile(control: dict) -> Profile:
    document = validate_document(
        {
            "name": "Test inverter",
            "kind": "inverter",
            "version": 2,
            "control": control,
            "actions": {"self_consume": [{"service": "select.select_option"}]},
        }
    )
    return Profile(
        key="inverter/test", path="<test>", kind="inverter", name="Test inverter", document=document
    )


@pytest.mark.parametrize(
    ("control", "action", "power_w", "expected"),
    [
        # Watts, magnitude only: the direction is a mode select's job.
        ({}, "force_charge", -1500, 1500),
        ({}, "force_discharge", 1500, 1500),
        # Signed, EMHASS's convention: positive is discharge.
        ({"signed": True}, "force_charge", -1500, -1500),
        ({"signed": True}, "force_discharge", 1500, 1500),
        # Hardware that calls charging positive instead.
        ({"signed": True, "invert_sign": True}, "force_charge", -1500, 1500),
        # kW, for Sigenergy and Fox ESS.
        ({"power_unit": "kw", "round_to": 0.001}, "force_charge", -1500, 1.5),
        # Percent of rated, for GoodWe's eco_mode_power.
        (
            {"power_unit": "percent_of_rated", "rated_power_w": 10000},
            "force_charge",
            -1500,
            15,
        ),
        # Percent in hundredths, for Fronius SunSpec.
        (
            {"power_unit": "percent_hundredths", "rated_power_w": 10000},
            "force_charge",
            -1500,
            1500,
        ),
        # A charge boost covers conversion loss on the way to the cells.
        ({"charge_boost": 1.03}, "force_charge", -1000, 1030),
        # ...and applies to charging only.
        ({"charge_boost": 1.03}, "force_discharge", 1000, 1000),
        # Idle is zero however the profile is configured.
        ({"signed": True}, "idle", 0, 0),
    ],
)
def test_power_converts_to_the_unit_the_profile_declares(
    hass: HomeAssistant, control: dict, action: str, power_w: float, expected: float
) -> None:
    profile = _control_profile(control)
    assert convert_power(hass, profile, {}, action, power_w) == pytest.approx(expected)


def test_a_percentage_is_clamped_to_the_inverter_rating(hass: HomeAssistant) -> None:
    """A plan that overshoots should be clamped, not rejected by the inverter."""
    profile = _control_profile({"power_unit": "percent_of_rated", "rated_power_w": 5000})
    assert convert_power(hass, profile, {}, "force_charge", -9000) == 100


def test_percentage_rounding_cannot_exceed_the_inverter_rating(hass: HomeAssistant) -> None:
    profile = _control_profile(
        {
            "power_unit": "percent_of_rated",
            "rated_power_w": 5000,
            "round_to": 18,
        }
    )
    assert convert_power(hass, profile, {}, "force_charge", -5000) == 100


def test_a_rating_may_be_read_from_the_inverter_itself(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.rated", "8000")
    profile = _control_profile(
        {
            "power_unit": "percent_of_rated",
            "rated_power_w": "{{ states('sensor.rated') | float }}",
        }
    )
    assert convert_power(hass, profile, {}, "force_discharge", 4000) == 50


def test_an_unreadable_rating_is_reported_not_silently_zero(hass: HomeAssistant) -> None:
    profile = _control_profile(
        {"power_unit": "percent_of_rated", "rated_power_w": "{{ states('sensor.absent') }}"}
    )
    with pytest.raises(ProfileError, match="not a number"):
        convert_power(hass, profile, {}, "force_charge", -1000)


def test_actions_receive_both_the_converted_and_the_raw_value(hass: HomeAssistant) -> None:
    """`power_w` stays available for anything the conversion cannot express."""
    profile = _control_profile({"power_unit": "kw", "round_to": 0.001})
    scope = action_variables(hass, profile, {}, "force_charge", power_w=-2500)
    assert scope["power"] == pytest.approx(2.5)
    assert scope["power_w"] == -2500
    assert scope["magnitude_w"] == 2500


# --- curtailment power conversion ---------------------------------------------
#
# Mirrors the power_unit tests above: a curtailment target lives in its own
# `curtail_unit`, which is frequently a different register/unit than the
# battery setpoint on the same inverter.


@pytest.mark.parametrize(
    ("control", "curtail_w", "expected"),
    [
        ({}, 1200, 1200),  # plain watts, the default
        ({"curtail_unit": "kw", "round_to": 0.001}, 1200, 1.2),
        ({"curtail_unit": "percent_of_rated", "rated_power_w": 10000}, 1500, 15),
        ({"curtail_unit": "percent_hundredths", "rated_power_w": 10000}, 1500, 1500),
        # No sign: a curtailment target is always a plain magnitude.
        ({}, -1200, 1200),
    ],
)
def test_curtail_power_converts_to_the_unit_the_profile_declares(
    hass: HomeAssistant, control: dict, curtail_w: float, expected: float
) -> None:
    profile = _control_profile(control)
    assert convert_curtail_power(hass, profile, {}, curtail_w) == pytest.approx(expected)


def test_curtail_power_is_clamped_to_the_inverter_rating(hass: HomeAssistant) -> None:
    profile = _control_profile({"curtail_unit": "percent_of_rated", "rated_power_w": 5000})
    assert convert_curtail_power(hass, profile, {}, 9000) == 100


def test_curtail_w_is_zero_for_actions_curtailment_does_not_apply_to(hass: HomeAssistant) -> None:
    """Computing it unconditionally is how a curtailment profile's
    rated_power_w template failing would break rendering force_charge too."""
    profile = _control_profile({"curtail_unit": "percent_of_rated", "rated_power_w": 5000})
    scope = action_variables(hass, profile, {}, "force_charge", power_w=-1000, curtail_w=99999)
    assert scope["curtail_w"] == 0


def test_curtail_w_is_converted_for_the_curtail_action(hass: HomeAssistant) -> None:
    profile = _control_profile({"curtail_unit": "kw", "round_to": 0.001})
    scope = action_variables(hass, profile, {}, "curtail", curtail_w=1500)
    assert scope["curtail_w"] == pytest.approx(1.5)


# --- setup suggestions -------------------------------------------------------


def test_an_option_is_prefilled_with_a_suggestion_that_exists(hass: HomeAssistant) -> None:
    hass.states.async_set("select.ems_mode", "Self-consumption mode (default)")
    document = validate_document(
        {
            "name": "Test inverter",
            "kind": "inverter",
            "version": 2,
            "options": {
                "mode_select": {
                    "suggest": ["select.not_here", "select.ems_mode"],
                    "selector": {"entity": {"domain": "select"}},
                }
            },
            "actions": {"self_consume": [{"service": "select.select_option"}]},
        }
    )
    profile = Profile(
        key="inverter/test", path="<test>", kind="inverter", name="Test", document=document
    )
    assert _suggested_entities(hass, profile) == {"mode_select": "select.ems_mode"}


def test_an_option_whose_suggestions_all_miss_is_left_blank(hass: HomeAssistant) -> None:
    """A wrong guess must never be smuggled in as a real answer."""
    document = validate_document(
        {
            "name": "Test inverter",
            "kind": "inverter",
            "version": 2,
            "options": {
                "mode_select": {
                    "suggest": ["select.absent"],
                    "selector": {"entity": {"domain": "select"}},
                }
            },
            "actions": {"self_consume": [{"service": "select.select_option"}]},
        }
    )
    profile = Profile(
        key="inverter/test", path="<test>", kind="inverter", name="Test", document=document
    )
    assert _suggested_entities(hass, profile) == {}


# --- executing rendered steps -------------------------------------------------


@pytest.fixture
def service_calls(hass: HomeAssistant) -> list:
    """Record the calls a rendered action actually makes."""
    recorded: list = []

    async def _record(call) -> None:
        recorded.append(call)

    for domain, service in (("script", "turn_on"), ("homeassistant", "update_entity")):
        hass.services.async_register(domain, service, _record)
    return recorded


async def test_an_unset_script_option_skips_its_step_instead_of_failing(
    hass: HomeAssistant, service_calls: list
) -> None:
    """The generic-script profile invites leaving a mode's script unset.

    Only self_consume is required. Rendering `idle` without an idle script
    produces `entity_id: ""`, which Home Assistant rejects outright -- so
    sending it anyway would turn a documented configuration into an error on
    every apply, not a no-op.
    """
    profile = _builtin("inverter/generic_script")
    options = {"self_consume_script": "script.self_consume"}

    steps = render_action(hass, profile, options, "idle", power_w=0, soc=50, soc_target=80)
    await async_execute_steps(hass, steps)
    await hass.async_block_till_done()

    assert steps[0]["target"] == {"entity_id": ""}
    assert service_calls == []


async def test_a_step_whose_option_is_set_still_runs(
    hass: HomeAssistant, service_calls: list
) -> None:
    profile = _builtin("inverter/generic_script")
    options = {"self_consume_script": "script.self_consume"}

    steps = render_action(hass, profile, options, "self_consume", power_w=0, soc=50, soc_target=80)
    await async_execute_steps(hass, steps)
    await hass.async_block_till_done()

    assert [call.data["entity_id"] for call in service_calls] == ["script.self_consume"]


async def test_a_step_that_targets_nothing_at_all_is_left_alone(
    hass: HomeAssistant, service_calls: list
) -> None:
    """Skipping is about an *empty* aim, not about having no aim.

    A service that takes no target is an ordinary thing for a profile to
    call, and must not be swept up by the guard above.
    """
    await async_execute_steps(hass, [{"service": "homeassistant.update_entity"}])
    await hass.async_block_till_done()

    assert len(service_calls) == 1


# --- the shipped inverter profiles -------------------------------------------
#
# These assert the two things about a real profile that are silently
# catastrophic rather than merely broken: a setpoint written with the wrong
# sign charges when the plan said discharge, and a SolaX command that never
# reaches the trigger button looks like it worked while changing nothing.


def _options(profile: Profile) -> dict:
    """Every option at its declared default, as the config flow would store it."""
    return {
        key: option["default"] for key, option in profile.options.items() if "default" in option
    }


@pytest.mark.parametrize(
    ("action", "power_w", "expected"),
    [
        # SolaX calls charging positive; EMHASS calls discharging positive.
        # Getting this backwards buys power at the peak and sells at the trough.
        ("force_charge", -3000, 3000),
        ("force_discharge", 3000, -3000),
        ("idle", 0, 0),
    ],
)
def test_solax_writes_battery_power_with_solax_own_sign(
    hass: HomeAssistant, action: str, power_w: float, expected: float
) -> None:
    profile = _builtin("inverter/solax_gen4_gen5")
    options = {**_options(profile), "active_power_number": "number.ap"}
    steps = render_action(hass, profile, options, action, power_w=power_w)
    written = [
        step["data"]["value"]
        for step in steps
        if step["service"] == "number.set_value"
        and step.get("target", {}).get("entity_id") == "number.ap"
    ]
    assert written == [expected]


@pytest.mark.parametrize("action", ["force_charge", "force_discharge", "idle", "self_consume"])
def test_solax_presses_the_trigger_last(hass: HomeAssistant, action: str) -> None:
    """Every remote-control write is cached in Home Assistant until the button
    is pressed, so an action that does not end with it is a silent no-op."""
    profile = _builtin("inverter/solax_gen4_gen5")
    options = {**_options(profile), "trigger_button": "button.go"}
    steps = render_action(hass, profile, options, action, power_w=-1000)
    assert steps[-1]["service"] == "button.press"
    assert steps[-1]["target"]["entity_id"] == "button.go"


@pytest.mark.parametrize(
    ("action", "power_w"),
    [("force_charge", -2000), ("force_discharge", 2000)],
)
def test_huawei_asks_for_a_duration_it_will_outlive(
    hass: HomeAssistant, action: str, power_w: float
) -> None:
    """Huawei's forced charge expires on its own, so the duration it carries
    has to cover the slot the executor will re-issue within."""
    profile = _builtin("inverter/huawei_sun2000")
    options = {**_options(profile), "battery_device": "dev1"}
    steps = render_action(hass, profile, options, action, power_w=power_w)
    forced = [step for step in steps if step["service"].startswith("huawei_solar.forcible")]
    assert len(forced) == 1
    assert forced[0]["data"]["power"] == 2000
    assert forced[0]["data"]["duration"] == profile.control["duration_min"]


_GRID_CHARGE_PROFILES = {
    "inverter/fronius_gen24_native": {
        "charge_limit_number": "number.charge",
        "charge_limit_switch": "switch.charge",
        "discharge_limit_number": "number.discharge",
        "discharge_limit_switch": "switch.discharge",
    },
    "inverter/huawei_sun2000": {"battery_device": "dev1", "standby_mode": "timed_hold"},
}


@pytest.mark.parametrize("key", list(_GRID_CHARGE_PROFILES))
@pytest.mark.parametrize(
    "action", ["force_charge", "force_discharge", "idle", "self_consume", "restore"]
)
def test_grid_charging_is_only_on_for_a_forced_charge(
    hass: HomeAssistant, key: str, action: str
) -> None:
    """On before a forced charge draws from the grid, off after anything else."""
    profile = _builtin(key)
    # Huawei uses self_consume for restore.
    rendered = action if profile.defines(action) else "self_consume"
    options = {
        **_options(profile),
        **_GRID_CHARGE_PROFILES[key],
        "grid_charge_switch": "switch.grid_charge",
    }
    steps = render_action(hass, profile, options, rendered, power_w=-2000)
    grid = [
        (index, step["service"])
        for index, step in enumerate(steps)
        if step.get("target", {}).get("entity_id") == "switch.grid_charge"
    ]
    if action == "force_charge":
        assert grid == [(0, "switch.turn_on")]
    else:
        assert grid == [(len(steps) - 1, "switch.turn_off")]


@pytest.mark.parametrize("key", list(_GRID_CHARGE_PROFILES))
@pytest.mark.parametrize("action", ["force_charge", "self_consume"])
def test_unset_grid_charge_switch_is_never_touched(
    hass: HomeAssistant, key: str, action: str
) -> None:
    profile = _builtin(key)
    options = {**_options(profile), **_GRID_CHARGE_PROFILES[key]}
    unset = without_skipped_steps(render_action(hass, profile, options, action, power_w=-2000))
    options["grid_charge_switch"] = "switch.grid_charge"
    set_ = without_skipped_steps(render_action(hass, profile, options, action, power_w=-2000))
    assert len(unset) == len(set_) - 1
    assert [
        s for s in set_ if s.get("target", {}).get("entity_id") != "switch.grid_charge"
    ] == unset


def _fronius_limit_writes(steps: list[dict]) -> list[tuple[str, object]]:
    return [
        (step["target"]["entity_id"], step["data"]["value"])
        for step in without_skipped_steps(steps)
        if step["service"] == "number.set_value"
    ]


@pytest.mark.parametrize(
    ("variables", "expected"),
    [
        # Default (block export off): a forced minimum discharge.
        ({}, [("number.discharge", 100), ("number.charge", -40)]),
        # Block export on: a cap that only covers the house.
        (
            {"no_discharge_to_grid": True},
            [("number.discharge", 100), ("number.charge", 0), ("number.discharge", 40)],
        ),
    ],
)
def test_fronius_discharge_is_capped_when_grid_export_is_blocked(
    hass: HomeAssistant, variables: dict, expected: list
) -> None:
    profile = _builtin("inverter/fronius_gen24_native")
    options = {
        **_options(profile),
        **_GRID_CHARGE_PROFILES["inverter/fronius_gen24_native"],
        "rated_power_w": 5000,
    }
    steps = render_action(hass, profile, options, "force_discharge", power_w=2000, **variables)
    writes = _fronius_limit_writes(steps)
    assert writes == expected
    # The inverter refuses charge + discharge below zero at any point.
    limits = {"number.charge": 100, "number.discharge": 100}
    for entity_id, value in writes:
        limits[entity_id] = value
        assert sum(limits.values()) >= 0


@pytest.mark.parametrize("blocked", [False, True])
def test_discharge_script_is_told_whether_grid_export_is_blocked(
    hass: HomeAssistant, blocked: bool
) -> None:
    profile = _builtin("inverter/generic_script")
    options = {"force_discharge_script": "script.discharge"}
    steps = render_action(
        hass, profile, options, "force_discharge", power_w=2000, no_discharge_to_grid=blocked
    )
    assert steps[0]["data"]["variables"]["no_discharge_to_grid"] is blocked


def test_deye_converts_the_plan_into_a_current_limit(hass: HomeAssistant) -> None:
    """The plan is in watts and this hardware only caps amps, so the profile
    divides by the pack voltage -- and must never exceed the everyday ceiling."""
    profile = _builtin("inverter/deye_sg01hp3")
    options = {
        **_options(profile),
        "time_of_use_select": "select.tou",
        "charge_current_number": "number.charge",
        "discharge_current_number": "number.discharge",
    }
    steps = render_action(hass, profile, options, "force_charge", power_w=-4000)
    written = {
        step["target"]["entity_id"]: step["data"]["value"]
        for step in steps
        if step["service"] == "number.set_value"
    }
    # 4000 W over the default 400 V pack, and discharge held at zero so the
    # house cannot pull straight back out of a battery the plan is filling.
    assert written == {"number.charge": 10, "number.discharge": 0}


def test_deye_clamps_a_huge_plan_to_the_everyday_ceiling(hass: HomeAssistant) -> None:
    profile = _builtin("inverter/deye_sg01hp3")
    options = {
        **_options(profile),
        "time_of_use_select": "select.tou",
        "charge_current_number": "number.charge",
        "discharge_current_number": "number.discharge",
    }
    steps = render_action(hass, profile, options, "force_charge", power_w=-999_000)
    written = {
        step["target"]["entity_id"]: step["data"]["value"]
        for step in steps
        if step["service"] == "number.set_value"
    }
    # The schema stores an option default as a string, which is exactly why
    # every profile template here coerces before using one arithmetically.
    assert written["number.charge"] == int(profile.options["max_current_a"]["default"])


@pytest.mark.parametrize(
    ("control", "power_w", "ceiling_w", "expected"),
    [
        # Rounded to nearest, 2550 on a 100 W step would be 2600.
        ({"round_to": 100}, 2550, 2550, 2500),
        # A boost may not take the command back over the cap.
        ({"charge_boost": 1.1, "round_to": 100}, 2550, 2550, 2500),
        ({"charge_boost": 1.1}, 2550, 2550, 2550),
        # Below the cap, the boost still applies.
        ({"charge_boost": 1.1}, 2000, 2550, 2200),
        ({"power_unit": "kw", "round_to": 0.1}, 2550, 2550, 2.5),
        ({"power_unit": "percent_of_rated", "rated_power_w": 10000}, 2550, 2550, 25),
        # Float noise does not cost a whole step.
        ({"round_to": 100}, 2500.0000001, 2500.0000001, 2500),
    ],
)
def test_a_charge_ceiling_holds_after_boost_and_rounding(
    hass: HomeAssistant, control: dict, power_w: float, ceiling_w: float, expected: float
) -> None:
    profile = _control_profile(control)
    value = convert_power(hass, profile, {}, "force_charge", power_w, ceiling_w=ceiling_w)
    assert value == pytest.approx(expected)


def test_a_ceiling_holds_for_a_guard_discharge_too(hass: HomeAssistant) -> None:
    profile = _control_profile({"round_to": 100})
    assert convert_power(hass, profile, {}, "force_discharge", 2550, ceiling_w=2550) == 2500
    assert convert_power(hass, profile, {}, "force_discharge", 2550, ceiling_w=1000) == 1000


def test_without_a_ceiling_discharge_rounds_to_the_nearest_step(hass: HomeAssistant) -> None:
    profile = _control_profile({"round_to": 100})
    assert convert_power(hass, profile, {}, "force_discharge", 2550) == 2600


@pytest.mark.parametrize(
    ("action", "tou", "grid_service", "work_mode", "charge_a", "discharge_a"),
    [
        ("force_charge", "Disabled", "switch.turn_on", None, 10, 0),
        ("force_discharge", "Enabled", "switch.turn_off", "Export First", 0, 10),
        ("idle", "Disabled", "switch.turn_off", None, 0, 0),
        ("self_consume", "Enabled", "switch.turn_off", "Zero Export To CT", 180, 180),
    ],
)
def test_deye_tou_toggle_modes(
    hass: HomeAssistant,
    action: str,
    tou: str,
    grid_service: str,
    work_mode: str | None,
    charge_a: int,
    discharge_a: int,
) -> None:
    """Keep the reported workaround's mode permissions and current limits together."""
    profile = _builtin("inverter/deye_sg01hp3")
    options = {
        **_options(profile),
        "time_of_use_select": "select.tou",
        "grid_charge_switch": "switch.grid_charge",
        "work_mode_select": "select.work_mode",
        "energy_pattern_select": "select.energy_pattern",
        "charge_current_number": "number.charge",
        "discharge_current_number": "number.discharge",
    }
    steps = render_action(hass, profile, options, action, power_w=4000)
    assert steps[0] == {
        "service": "select.select_option",
        "target": {"entity_id": "select.tou"},
        "data": {"option": tou},
    }
    assert steps[1] == {
        "service": grid_service,
        "target": {"entity_id": "switch.grid_charge"},
    }
    written = {
        step["target"]["entity_id"]: step["data"]["value"]
        for step in steps
        if step["service"] == "number.set_value"
    }
    assert written == {"number.charge": charge_a, "number.discharge": discharge_a}
    modes = [
        step["data"]["option"]
        for step in steps
        if step["target"]["entity_id"] == "select.work_mode"
    ]
    assert modes == ([work_mode] if work_mode else [])
    patterns = [
        step["data"]["option"]
        for step in steps
        if step["target"]["entity_id"] == "select.energy_pattern"
    ]
    assert patterns == (
        [] if action == "idle" else ["Battery First" if action == "force_charge" else "Load First"]
    )


@pytest.mark.parametrize(("action", "expected_w"), [("curtail", 2500), ("uncurtail", 15000)])
def test_deye_tou_toggle_export_ceiling(hass: HomeAssistant, action: str, expected_w: int) -> None:
    profile = _builtin("inverter/deye_sg01hp3")
    options = {**_options(profile), "export_limit_number": "number.export_limit"}
    steps = render_action(hass, profile, options, action, curtail_w=2500)
    assert steps == [
        {
            "service": "number.set_value",
            "target": {"entity_id": "number.export_limit"},
            "data": {"value": expected_w},
        }
    ]


@pytest.mark.parametrize("action", ["force_charge", "force_discharge", "idle", "self_consume"])
@pytest.mark.parametrize("mapping", [None, "", "   "])
def test_deye_requires_tou_mapping_before_rendering(
    hass: HomeAssistant, action: str, mapping: str | None
) -> None:
    profile = _builtin("inverter/deye_sg01hp3")
    options = _options(profile)
    if mapping is not None:
        options["time_of_use_select"] = mapping
    with pytest.raises(ProfileError, match="time_of_use_select"):
        render_action(hass, profile, options, action, power_w=4000)


def test_action_vars_evaluate_sequentially_and_override_profile_vars(hass: HomeAssistant) -> None:
    doc = validate_document(
        {
            "name": "Vars demo",
            "kind": "inverter",
            "version": 2,
            "vars": {"base": 10, "doubled": "{{ base * 2 }}"},
            "actions": {
                "self_consume": {
                    "vars": {"base": 15, "label": "{{ base }}-{{ doubled }}"},
                    "steps": [
                        {
                            "service": "text.set_value",
                            "target": {"entity_id": "text.out"},
                            "data": {"value": "{{ label }}"},
                        }
                    ],
                }
            },
        }
    )
    profile = Profile(
        key="inverter/vars", path="<test>", kind="inverter", name="Vars", document=doc
    )
    steps = render_action(hass, profile, {}, "self_consume")
    assert steps[0]["data"]["value"] == "15-30"


def test_when_filters_steps_before_required_target(hass: HomeAssistant) -> None:
    doc = validate_document(
        {
            "name": "When demo",
            "kind": "inverter",
            "version": 2,
            "actions": {
                "self_consume": [
                    {
                        "when": "{{ false }}",
                        "required_target": True,
                        "service": "select.select_option",
                        "target": {"entity_id": ""},
                    },
                    {
                        "when": "yes",
                        "service": "select.select_option",
                        "target": {"entity_id": "select.mode"},
                        "data": {"option": "Self"},
                    },
                ]
            },
        }
    )
    profile = Profile(
        key="inverter/when", path="<test>", kind="inverter", name="When", document=doc
    )
    steps = render_action(hass, profile, {}, "self_consume")
    assert [step["target"]["entity_id"] for step in steps] == ["select.mode"]


async def test_continue_on_error_collects_render_and_execution_errors(
    hass: HomeAssistant,
) -> None:
    from custom_components.emhass_companion.profiles import StepExecutionError, async_execute_steps

    doc = validate_document(
        {
            "name": "Resilient demo",
            "kind": "inverter",
            "version": 2,
            "actions": {
                "restore": [
                    {
                        "service": "select.select_option",
                        "target": {"entity_id": "select.broken"},
                        "data": {"option": "{{ missing_var.attr }}"},
                    },
                    {
                        "service": "select.select_option",
                        "target": {"entity_id": "select.first"},
                        "data": {"option": "Off"},
                    },
                    {
                        "service": "select.select_option",
                        "target": {"entity_id": "select.second"},
                        "data": {"option": "Native"},
                    },
                ]
            },
        }
    )
    profile = Profile(key="inverter/res", path="<test>", kind="inverter", name="Res", document=doc)
    render_errors: list[str] = []
    steps = render_action(
        hass, profile, {}, "restore", continue_on_error=True, errors_out=render_errors
    )
    assert len(render_errors) == 1
    assert [s["target"]["entity_id"] for s in steps] == ["select.first", "select.second"]

    ran: list[str] = []

    async def _svc(call) -> None:
        entity_id = call.data["entity_id"]
        ran.append(entity_id)
        if entity_id == "select.first":
            raise RuntimeError("offline")

    hass.services.async_register("select", "select_option", _svc)
    with pytest.raises(StepExecutionError) as exc_info:
        await async_execute_steps(hass, steps, continue_on_error=True)

    assert ran == ["select.first", "select.second"]
    assert len(exc_info.value.errors) == 1
    assert [item["target"]["entity_id"] for item in exc_info.value.executed] == ["select.second"]


async def test_deadline_clamp_and_min_remaining_rechecked_at_dispatch(
    hass: HomeAssistant, freezer
) -> None:
    from datetime import UTC, datetime, timedelta

    from custom_components.emhass_companion.profiles import async_execute_steps

    t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    freezer.move_to(t0)
    slot_end = t0 + timedelta(seconds=175)  # 2 min 55 s left -> floor is 2 min

    recorded: list[tuple[str, dict]] = []

    async def _blocking(call) -> None:
        recorded.append((call.service, dict(call.data)))
        if call.service == "prep":
            freezer.move_to(t0 + timedelta(seconds=130))  # only 45 s left now

    hass.services.async_register("demo", "prep", _blocking)
    hass.services.async_register("demo", "export", _blocking)

    await async_execute_steps(
        hass,
        [
            {"service": "demo.prep", "data": {}},
            {
                "service": "demo.export",
                "clamp_duration_to_slot": "duration",
                "min_remaining_s": 60,
                "data": {"duration": 15},
            },
        ],
        slot_end=slot_end,
    )
    assert [name for name, _ in recorded] == ["prep"]

    # When plenty of time remains, duration is floor-clamped (2 min 55 s -> 2, not 3).
    recorded.clear()
    freezer.move_to(t0)
    await async_execute_steps(
        hass,
        [
            {
                "service": "demo.export",
                "clamp_duration_to_slot": "duration",
                "min_remaining_s": 60,
                "data": {"duration": 15},
            }
        ],
        slot_end=slot_end,
    )
    assert recorded == [("export", {"duration": 2})]
