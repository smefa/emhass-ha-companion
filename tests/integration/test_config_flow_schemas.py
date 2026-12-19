"""Config flow schemas that need a real Home Assistant event loop to validate.

`cv.template` (which `selector.TemplateSelector` calls) requires a running
event loop to look up `hass` internally; the plain-Python schema-construction
tests in tests/test_config_flow_schemas.py cannot reach it. This is exactly
what let the reported bug slip through: those tests only ever *built* the
schema, never *validated data against it* the way a real form submission does.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import load_yaml
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol

from custom_components.emhass_companion.config_flow import (
    EmhassCompanionConfigFlow,
    _tariff_side_schema,
)
from custom_components.emhass_companion.const import CONF_PROFILE
from custom_components.emhass_companion.profiles import (
    BUILTIN_ROOT,
    Profile,
    async_load_profiles,
    unavailable_profiles,
)
from custom_components.emhass_companion.profiles.schema import validate_document


async def test_tariff_schema_survives_a_previously_persisted_none_template(
    hass: HomeAssistant,
) -> None:
    """Reproduces the reported bug.

    Before the fix, `_collect_tariff` stored `template: None` (rather than
    omitting the key) whenever the field was left blank -- the normal case for
    "linear"/"passthrough" mode. Every time the tariff step was opened again
    afterwards, `_tariff_side_schema`'s `defaults.get(CONF_TEMPLATE, "")` read
    that stored None straight back out (dict.get's fallback only applies when
    the key is missing, not when it's present-but-None), baking `default=None`
    into the schema. Submitting the form without touching the template field
    (any blank optional field commonly gets omitted rather than sent as "")
    made voluptuous validate that None default through `TemplateSelector`,
    raising "template value is None" -- on a submission that never mentioned
    template, changing only cost settings like the multiplier or adder.
    """
    stored = {"mode": "linear", "multiplier": 1.0, "adder": 0.0, "template": None}
    schema = vol.Schema(_tariff_side_schema("buy", stored))

    result = schema({"buy_mode": "linear", "buy_multiplier": 1.5, "buy_adder": 0.1})

    assert not result.get("buy_template")


async def test_tariff_schema_allows_clearing_a_saved_template(
    hass: HomeAssistant,
) -> None:
    """Clearing a saved formula must not re-inject the old template via voluptuous default."""
    from custom_components.emhass_companion.config_flow import _collect_tariff

    stored = {"mode": "template", "multiplier": 1.0, "adder": 0.0, "template": "{{ 0.06 }}"}
    schema_dict = _tariff_side_schema("sell", stored)
    template_key = next(k for k in schema_dict if str(k) == "sell_template")
    assert template_key.default is vol.UNDEFINED
    assert template_key.description == {"suggested_value": "{{ 0.06 }}"}

    schema = vol.Schema(schema_dict)
    omitted = schema({"sell_mode": "passthrough"})
    assert "sell_template" not in omitted
    assert _collect_tariff(omitted, ("sell",)) == {
        "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0}
    }

    whitespace = schema({"sell_mode": "passthrough", "sell_template": "   "})
    assert _collect_tariff(whitespace, ("sell",)) == {
        "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0}
    }


# --- export multiplier must never end up at 0 --------------------------------


@pytest.mark.parametrize("stored", [{}, {"multiplier": 0}, {"multiplier": 0.0}])
def test_sell_multiplier_default_is_never_zero(hass: HomeAssistant, stored) -> None:
    """A 0 export multiplier zeroes out the whole sell-price series.

    Covers both a genuinely absent key (a fresh setup) and an already
    persisted 0 -- the same dict.get gotcha as the template bug: `.get(key,
    default)` only falls back when the key is missing, not when it's
    present-but-falsy.
    """
    schema = vol.Schema(_tariff_side_schema("sell", stored))
    result = schema({"sell_mode": "linear"})
    assert result["sell_multiplier"] == 1.0


def test_buy_multiplier_may_be_zero(hass: HomeAssistant) -> None:
    """Only export is special-cased; a 0 import multiplier is left alone."""
    schema = vol.Schema(_tariff_side_schema("buy", {"multiplier": 0}))
    result = schema({"buy_mode": "linear"})
    assert result["buy_multiplier"] == 0


@pytest.mark.parametrize(
    ("profile_key", "domain", "title"),
    [
        ("nordpool_core", "nordpool", "Nord Pool Belgium"),
        ("amberelectric", "amberelectric", "Amber Electric"),
    ],
)
async def test_price_profile_uses_standard_config_entry_dropdown(
    hass: HomeAssistant, profile_key: str, domain: str, title: str
) -> None:
    """HA's flow frontend can initialize a select field with matching entry IDs."""
    entry = MockConfigEntry(domain=domain, title=title)
    entry.add_to_hass(hass)
    MockConfigEntry(domain="sun", title="Sun").add_to_hass(hass)
    key = f"price/{profile_key}"
    path = BUILTIN_ROOT / f"{key}.yaml"
    document = validate_document(load_yaml(str(path)))
    flow = EmhassCompanionConfigFlow()
    flow.hass = hass
    flow._profiles = {key: Profile(key, str(path), "price", document["name"], document)}

    form = await flow.async_step_price({"price_kind": "integration", CONF_PROFILE: key})

    assert form["step_id"] == "price_options"
    field = form["data_schema"].schema[vol.Required("config_entry")]
    assert field.serialize()["selector"]["select"]["options"] == [
        {"value": entry.entry_id, "label": title}
    ]
    assert field(entry.entry_id) == entry.entry_id


async def test_price_setup_lists_uninstalled_provider_integrations(
    hass: HomeAssistant,
) -> None:
    flow = EmhassCompanionConfigFlow()
    flow.hass = hass
    flow._profiles = (await async_load_profiles(hass)).profiles

    form = await flow.async_step_price()
    uninstalled_names = form["description_placeholders"]["uninstalled_profiles"]

    assert uninstalled_names.startswith("\n\n**Not installed yet**")
    assert "**Nord Pool (Home Assistant core)**" in uninstalled_names
    assert "**ENTSO-E**" in uninstalled_names

    MockConfigEntry(domain="entsoe", title="ENTSO-E").add_to_hass(hass)
    remaining = unavailable_profiles(hass, flow._profiles, "price")
    assert "price/entsoe" not in {profile.key for profile in remaining}
    assert "price/fixed" not in {profile.key for profile in remaining}


async def test_first_run_fixed_price_skips_buy_sell_and_forecast_pages(
    hass: HomeAssistant,
) -> None:
    flow = EmhassCompanionConfigFlow()
    flow.hass = hass
    flow._profiles = (await async_load_profiles(hass)).profiles

    form = await flow.async_step_price({"price_kind": "fixed"})
    assert form["step_id"] == "price_options"
    assert form["last_step"] is False

    form = await flow.async_step_price_options({"peak_cost": 0.3, "offpeak_cost": 0.2})

    assert form["step_id"] == "pv"
    assert flow._options["price"]["profile"] == "price/fixed"
    assert flow._options["tariff"]["buy"]["mode"] == "passthrough"
    assert flow._options["price_forecast"] == {}


async def test_first_run_integration_price_needs_an_integration(hass: HomeAssistant) -> None:
    flow = EmhassCompanionConfigFlow()
    flow.hass = hass
    flow._profiles = (await async_load_profiles(hass)).profiles

    form = await flow.async_step_price({"price_kind": "integration"})
    assert form["step_id"] == "price"
    assert form["errors"] == {"base": "price_profile_required"}

    form = await flow.async_step_price(
        {"price_kind": "integration", CONF_PROFILE: "price/generic_attribute"}
    )
    assert form["step_id"] == "price_options"
    form = await flow.async_step_price_options(
        {"entity": "sensor.prices", "attribute": "raw_today"}
    )
    assert form["step_id"] == "buy_price"
    form = await flow.async_step_buy_price({"buy_mode": "passthrough"})
    assert form["step_id"] == "sell_price"
    form = await flow.async_step_sell_price({"sell_mode": "passthrough"})
    assert form["step_id"] == "price_forecast"
    assert form["last_step"] is False
    form = await flow.async_step_price_forecast({})

    assert form["step_id"] == "pv"
    assert flow._options["tariff"] == {
        "buy": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
        "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
    }


async def test_nordpool_core_area_is_a_dropdown_of_configured_areas(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain="nordpool", title="Nordpool", data={"areas": ["SE3", "SE4"]}
    ).add_to_hass(hass)
    key = "price/nordpool_core"
    path = BUILTIN_ROOT / f"{key}.yaml"
    document = validate_document(load_yaml(str(path)))
    flow = EmhassCompanionConfigFlow()
    flow.hass = hass
    flow._profiles = {key: Profile(key, str(path), "price", document["name"], document)}

    form = await flow.async_step_price({"price_kind": "integration", CONF_PROFILE: key})

    selector = form["data_schema"].schema[
        next(k for k in form["data_schema"].schema if k == "area")
    ]
    assert selector.config["options"] == ["SE3", "SE4"]
