"""The options flow must not conflict with OptionsFlowWithReload.

`EmhassCompanionOptionsFlow` inherits `OptionsFlowWithReload`, which Home
Assistant core documents as: "It's not allowed to use this class if the
integration uses config entry update listeners." `async_setup_entry` used to
register one anyway (`entry.add_update_listener(...)`), which a newer Home
Assistant release started enforcing as a hard `ValueError` raised when the
options flow finishes -- turning every options save (not just tariff, any of
them) into a raw 500 "Unknown error occurred when trying to save" the moment
two independent reload mechanisms existed for the same entry. The listener
was pure redundancy: OptionsFlowWithReload already reloads the entry itself.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import InvalidData
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.config_flow import EmhassCompanionConfigFlow
from custom_components.emhass_companion.configuration import EmhassConfig
from custom_components.emhass_companion.const import (
    CONF_HOUSE_LOAD_TOTAL_ENTITY,
    CONF_LOAD,
    CONF_PRICE,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    CONF_PV,
    CONF_TARIFF,
    DOMAIN,
    NET_HOUSE_LOAD_KEY,
)


async def _setup_entry(hass: HomeAssistant, options: dict | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data={"url": "http://localhost:5000"}, options=options or {}
    )
    entry.add_to_hass(hass)

    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.17.9")
        # entity.py reads this real (non-async) property into DeviceInfo's
        # configuration_url; left unset it's a MagicMock, which HA's URL
        # validator rejects -- entity_platform swallows that per-entity, so
        # setup "succeeds" while silently adding zero entities.
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    return entry


async def test_saving_tariff_options_does_not_raise_the_reload_conflict(
    hass: HomeAssistant,
) -> None:
    """Reproduces the reported crash end to end, through the real flow manager."""
    entry = await _setup_entry(
        hass,
        {
            CONF_PRICE: {
                "profile": "price/fixed",
                "profile_options": {
                    "peak_cost": 0.3,
                    "offpeak_cost": 0.2,
                    "peak_start": "07:00:00",
                    "peak_end": "22:00:00",
                    "sell_price": 0.1,
                },
            }
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    assert "**ENTSO-E**" in result["description_placeholders"]["uninstalled_profiles"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "fixed", "advanced": {}},
    )

    assert result["step_id"] == "price_options"
    assert result["last_step"] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "peak_cost": 0.3,
            "offpeak_cost": 0.2,
            "peak_start": "07:00:00",
            "peak_end": "22:00:00",
            "sell_price": 0.1,
        },
    )

    assert result["type"] == "create_entry"


async def test_tariff_options_can_change_the_price_source(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    assert result["step_id"] == "tariff"
    assert result["last_step"] is False
    assert str(next(iter(result["data_schema"].schema))) == "price_kind"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "fixed", "advanced": {}},
    )
    assert result["step_id"] == "price_options"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"peak_cost": 0.3, "offpeak_cost": 0.2},
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_PRICE] == {
        "profile": "price/fixed",
        "profile_options": {
            "peak_cost": 0.3,
            "offpeak_cost": 0.2,
            "peak_start": "07:00:00",
            "peak_end": "22:00:00",
            "sell_price": 0,
        },
    }
    assert entry.options["tariff"] == {
        "buy": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
        "sell": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
    }
    assert entry.options["price_forecast"] == {}


async def test_integration_price_goes_through_buy_sell_and_forecast_pages(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "integration", "profile": "price/generic_attribute", "advanced": {}},
    )
    assert result["step_id"] == "price_options"
    assert result["last_step"] is False
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.prices", "attribute": "raw_today", "advanced": {}}
    )
    assert result["step_id"] == "buy_price"
    assert result["description_placeholders"]["integration"] == "Entity attribute"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"buy_mode": "linear", "buy_multiplier": 1.25, "buy_adder": 0.1, "advanced": {}},
    )
    assert result["step_id"] == "sell_price"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "sell_mode": "linear",
            "sell_multiplier": 1.0,
            "sell_adder": 0.0,
            "advanced": {"sell_template": "{{ spot - 0.05 }}"},
        },
    )
    assert result["step_id"] == "price_forecast"
    assert result["last_step"] is False
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"forecast_provider": "eupowerprices"},
    )
    assert result["step_id"] == "price_forecast_options"
    assert result["last_step"] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "forecast_api_key": "key",
            "forecast_area": "se3",
        },
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_PRICE][CONF_PROFILE] == "price/generic_attribute"
    assert entry.options["tariff"]["buy"] == {"mode": "linear", "multiplier": 1.25, "adder": 0.1}
    assert entry.options["tariff"]["sell"] == {
        "mode": "template",
        "multiplier": 1.0,
        "adder": 0.0,
        "template": "{{ spot - 0.05 }}",
    }
    assert entry.options["price_forecast"] == {
        "provider": "eupowerprices",
        "api_key": "key",
        "area": "SE3",
    }


async def test_tariff_options_can_reconfigure_the_current_price_source(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(
        hass,
        {
            CONF_PRICE: {
                CONF_PROFILE: "price/fixed",
                CONF_PROFILE_OPTIONS: {
                    "peak_cost": 0.3,
                    "offpeak_cost": 0.2,
                    "peak_start": "07:00:00",
                    "peak_end": "22:00:00",
                    "sell_price": 0.1,
                },
            }
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "fixed", "advanced": {}},
    )

    assert result["step_id"] == "price_options"
    assert result["last_step"] is True
    suggested = {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if getattr(key, "description", None)
    }
    assert suggested["peak_cost"] == 0.3
    assert suggested["offpeak_cost"] == 0.2

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "peak_cost": 0.4,
            "offpeak_cost": 0.2,
            "peak_start": "07:00:00",
            "peak_end": "22:00:00",
            "sell_price": 0.1,
        },
    )
    assert result["type"] == "create_entry"
    assert entry.options[CONF_PRICE][CONF_PROFILE_OPTIONS]["peak_cost"] == 0.4


async def test_current_custom_nord_pool_source_shows_its_saved_sensor(
    hass: HomeAssistant,
) -> None:
    MockConfigEntry(domain="nordpool", title="Nord Pool").add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            CONF_PRICE: {
                CONF_PROFILE: "price/nordpool_custom",
                CONF_PROFILE_OPTIONS: {"entity": "sensor.nordpool_price"},
            }
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "integration", CONF_PROFILE: "price/nordpool_custom", "advanced": {}},
    )

    assert result["step_id"] == "price_options"
    entity_key = next(key for key in result["data_schema"].schema if str(key) == "entity")
    assert entity_key.description["suggested_value"] == "sensor.nordpool_price"


async def test_separate_sell_price_source_elcom_and_sfoe_flow(hass: HomeAssistant) -> None:
    """Dynamic import (ElCom) + separate dynamic sell (SFOE) routes through sell_price_options."""
    MockConfigEntry(domain="elcom_tariffs", title="ElCom").add_to_hass(hass)
    MockConfigEntry(domain="solar_reference_price", title="SFOE").add_to_hass(hass)
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "price_kind": "integration",
            CONF_PROFILE: "price/elcom",
            "advanced": {"sell_profile": "price/sfoe"},
        },
    )
    assert result["step_id"] == "price_options"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.elcom_vario"}
    )
    assert result["step_id"] == "buy_price"
    assert result["description_placeholders"]["integration"] == "Swiss Electricity Price (ElCom)"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"buy_mode": "passthrough", "buy_multiplier": 1.0, "buy_adder": 0.0, "advanced": {}},
    )
    assert result["step_id"] == "sell_price_options"
    assert result["description_placeholders"]["profile"] == "Swiss Solar Reference Price (SFOE)"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.solar_reference_price_feedin_price_1"}
    )
    assert result["step_id"] == "sell_price"
    assert result["description_placeholders"]["integration"] == "Swiss Solar Reference Price (SFOE)"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sell_mode": "passthrough", "sell_multiplier": 1.0, "sell_adder": 0.0, "advanced": {}},
    )
    assert result["step_id"] == "price_forecast"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"forecast_provider": "none"}
    )
    assert result["type"] == "create_entry"
    assert entry.options[CONF_PRICE] == {
        CONF_PROFILE: "price/elcom",
        CONF_PROFILE_OPTIONS: {"entity": "sensor.elcom_vario"},
    }
    assert entry.options["sell_price"] == {
        CONF_PROFILE: "price/sfoe",
        CONF_PROFILE_OPTIONS: {"entity": "sensor.solar_reference_price_feedin_price_1"},
    }

    # Switching back to "Same as import" clears sell_price cleanly.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "price_kind": "integration",
            CONF_PROFILE: "price/elcom",
            "advanced": {"sell_profile": "same"},
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.elcom_vario"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"buy_mode": "passthrough", "buy_multiplier": 1.0, "buy_adder": 0.0, "advanced": {}},
    )
    assert result["step_id"] == "sell_price"
    assert result["description_placeholders"]["integration"] == "Swiss Electricity Price (ElCom)"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sell_mode": "passthrough", "sell_multiplier": 1.0, "sell_adder": 0.0, "advanced": {}},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"forecast_provider": "none"}
    )
    assert result["type"] == "create_entry"
    assert "sell_price" not in entry.options


async def test_fixed_import_with_dynamic_sell_price_skips_fixed_sell_and_buy_tariff(
    hass: HomeAssistant,
) -> None:
    """Fixed import + dynamic sell hides fixed sell_price, skips buy_price and price_forecast."""
    MockConfigEntry(domain="solar_reference_price", title="SFOE").add_to_hass(hass)
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "fixed", "advanced": {"sell_profile": "price/sfoe"}},
    )
    assert result["step_id"] == "price_options"
    assert result["last_step"] is False
    assert "sell_price" not in {str(k) for k in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"peak_cost": 0.3, "offpeak_cost": 0.2}
    )
    assert result["step_id"] == "sell_price_options"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.solar_reference_price_feedin_price_1"}
    )
    assert result["step_id"] == "sell_price"
    assert result["last_step"] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sell_mode": "passthrough", "sell_multiplier": 1.0, "sell_adder": 0.0, "advanced": {}},
    )
    assert result["type"] == "create_entry"
    assert entry.options[CONF_PRICE][CONF_PROFILE] == "price/fixed"
    assert entry.options["sell_price"] == {
        CONF_PROFILE: "price/sfoe",
        CONF_PROFILE_OPTIONS: {"entity": "sensor.solar_reference_price_feedin_price_1"},
    }


async def test_clearing_saved_sell_template_switches_to_passthrough(
    hass: HomeAssistant,
) -> None:
    """Clearing a previously saved sell formula (e.g. `{{ 0.06 }}`) lets the user
    switch to passthrough (`Yes, I get that price`) without re-injecting the old formula."""
    MockConfigEntry(domain="elcom_tariffs", title="ElCom").add_to_hass(hass)
    MockConfigEntry(domain="solar_reference_price", title="SFOE").add_to_hass(hass)
    entry = await _setup_entry(
        hass,
        options={
            CONF_TARIFF: {
                "buy": {"mode": "passthrough", "multiplier": 1.0, "adder": 0.0},
                "sell": {
                    "mode": "template",
                    "multiplier": 1.0,
                    "adder": 0.0,
                    "template": "{{ 0.06 }}",
                },
            }
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "price_kind": "integration",
            CONF_PROFILE: "price/elcom",
            "advanced": {"sell_profile": "price/sfoe"},
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.elcom_total_price"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"buy_mode": "passthrough", "buy_multiplier": 1.0, "buy_adder": 0.0, "advanced": {}},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.solar_reference_price_feedin_price_1"}
    )
    assert result["step_id"] == "sell_price"
    # User clears the formula editor (frontend omits sell_template) and picks passthrough.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sell_mode": "passthrough", "sell_multiplier": 1.0, "sell_adder": 0.0, "advanced": {}},
    )
    assert result["step_id"] == "price_forecast"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"forecast_provider": "none"}
    )
    assert result["type"] == "create_entry"
    assert entry.options[CONF_TARIFF]["sell"] == {
        "mode": "passthrough",
        "multiplier": 1.0,
        "adder": 0.0,
    }


async def test_energypriceforecast_forecast_only_is_listed_as_unusable_price_source(
    hass: HomeAssistant,
) -> None:
    """Installed forecast-only energypriceforecast is shown as unusable on the price page,
    while still available as an optional price-forecast provider."""
    from homeassistant.helpers import entity_registry as er

    epf_entry = MockConfigEntry(domain="energypriceforecast", title="EPF SE2")
    epf_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se2_series",
        config_entry=epf_entry,
        suggested_object_id="epf_se2_price_forecast_series",
    )
    hass.states.async_set(
        "sensor.epf_se2_price_forecast_series",
        "0.73",
        {
            "raw_today": [],
            "raw_tomorrow": [],
            "raw_forecast": [{"start": "2026-11-02T10:00:00+00:00", "value": 0.73}],
        },
    )

    entry = await _setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    assert result["step_id"] == "tariff"
    profile_selector = next(
        val for key, val in result["data_schema"].schema.items() if str(key) == "profile"
    )
    option_values = [opt["value"] for opt in profile_selector.config["options"]]
    assert "price/energypriceforecast" not in option_values
    notice = result["description_placeholders"]["uninstalled_profiles"]
    assert "Energy Price Forecast EU" in notice
    assert "cannot be used as a price source" in notice

    # Still usable on the optional price-forecast step.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "integration", "profile": "price/generic_attribute", "advanced": {}},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": "sensor.prices", "attribute": "raw_today", "advanced": {}}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"buy_mode": "passthrough", "buy_multiplier": 1.0, "buy_adder": 0.0, "advanced": {}},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sell_mode": "passthrough", "sell_multiplier": 1.0, "sell_adder": 0.0, "advanced": {}},
    )
    assert result["step_id"] == "price_forecast"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"forecast_provider": "energypriceforecast"}
    )
    assert result["step_id"] == "price_forecast_options"
    assert result["last_step"] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"forecast_entity": "sensor.epf_se2_price_forecast_series"}
    )
    assert result["type"] == "create_entry"
    assert entry.options["price_forecast"] == {
        "provider": "energypriceforecast",
        "entity_id": "sensor.epf_se2_price_forecast_series",
    }


async def test_energypriceforecast_with_real_prices_validates_sensor_and_skips_forecast_step(
    hass: HomeAssistant,
) -> None:
    """When energypriceforecast has published prices, it is selectable as a price source,
    rejects a forecast-only sensor on price_options, and skips the price_forecast step."""
    from homeassistant.helpers import entity_registry as er

    epf_real = MockConfigEntry(
        domain="energypriceforecast",
        title="EPF SE3",
        options={"own_price_entity": "sensor.nordpool_se3"},
    )
    epf_real.add_to_hass(hass)
    epf_only = MockConfigEntry(domain="energypriceforecast", title="EPF SE2")
    epf_only.add_to_hass(hass)

    registry = er.async_get(hass)
    real_ent = registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se3_series",
        config_entry=epf_real,
        suggested_object_id="epf_se3_price_forecast_series",
    )
    only_ent = registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se2_series",
        config_entry=epf_only,
        suggested_object_id="epf_se2_price_forecast_series",
    )
    hass.states.async_set(
        real_ent.entity_id,
        "0.80",
        {
            "raw_today": [{"start": "2026-11-02T10:00:00+00:00", "value": 0.80}],
            "raw_tomorrow": [],
            "raw_forecast": [{"start": "2026-11-03T00:00:00+00:00", "value": 0.70}],
        },
    )
    hass.states.async_set(
        only_ent.entity_id,
        "0.73",
        {
            "raw_today": [],
            "raw_tomorrow": [],
            "raw_forecast": [{"start": "2026-11-02T10:00:00+00:00", "value": 0.73}],
        },
    )

    entry = await _setup_entry(
        hass,
        {"price_forecast": {"provider": "eupowerprices", "api_key": "k", "area": "SE3"}},
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "integration", "profile": "price/energypriceforecast", "advanced": {}},
    )
    assert result["step_id"] == "price_options"

    # Picking the forecast-only sensor is rejected inline.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": only_ent.entity_id}
    )
    assert result["step_id"] == "price_options"
    assert result["errors"] == {"entity": "energypriceforecast_forecast_only"}

    # Picking the sensor with published prices proceeds and skips price_forecast.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entity": real_ent.entity_id}
    )
    assert result["step_id"] == "buy_price"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"buy_mode": "passthrough", "buy_multiplier": 1.0, "buy_adder": 0.0, "advanced": {}},
    )
    assert result["step_id"] == "sell_price"
    assert result["last_step"] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sell_mode": "passthrough", "sell_multiplier": 1.0, "sell_adder": 0.0, "advanced": {}},
    )
    assert result["type"] == "create_entry"
    assert entry.options[CONF_PRICE] == {
        CONF_PROFILE: "price/energypriceforecast",
        CONF_PROFILE_OPTIONS: {"entity": real_ent.entity_id},
    }
    assert entry.options["price_forecast"] == {}


async def test_energypriceforecast_entity_pickers_only_list_price_series_sensors(
    hass: HomeAssistant,
) -> None:
    """Both price_options and price_forecast_options narrow Energy Price Forecast EU
    pickers to spot/retail price sensors (even when temporarily unavailable),
    excluding helper and CO2 intensity sensors."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.emhass_companion.config_flow import price_forecast_options_schema

    epf_entry = MockConfigEntry(
        domain="energypriceforecast",
        title="EPF SE3",
        options={"own_price_entity": "sensor.nordpool_se3"},
    )
    epf_entry.add_to_hass(hass)
    registry = er.async_get(hass)

    # Before any price sensors are registered, selector falls back to unfiltered integration picker.
    fallback_schema = price_forecast_options_schema("energypriceforecast", hass=hass)
    fallback_selector = next(iter(fallback_schema.values()))
    assert "include_entities" not in fallback_selector.config

    series_ent = registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se3_series",
        config_entry=epf_entry,
        suggested_object_id="epf_se3_price_forecast_series",
        translation_key="price_series",
    )
    retail_ent = registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se3_retail",
        config_entry=epf_entry,
        suggested_object_id="epf_se3_current_retail_price",
        translation_key="retail_current_price",
    )
    co2_ent = registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se3_co2",
        config_entry=epf_entry,
        suggested_object_id="epf_se3_co2_intensity",
        translation_key="co2_intensity",
    )
    cheapest_ent = registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se3_cheapest",
        config_entry=epf_entry,
        suggested_object_id="epf_se3_cheapest_hour",
        translation_key="cheapest_hour",
    )
    avg_ent = registry.async_get_or_create(
        "sensor",
        "energypriceforecast",
        "se3_avg",
        config_entry=epf_entry,
        suggested_object_id="epf_se3_daily_average",
        translation_key="daily_average",
    )

    # One price sensor online, one temporarily unavailable (no raw_* attributes),
    # plus a CO2 sensor that exposes all three raw_* attributes.
    hass.states.async_set(
        series_ent.entity_id,
        "0.80",
        {"raw_today": [{"start": "2026-11-02T10:00:00+00:00", "value": 0.80}], "raw_forecast": []},
    )
    hass.states.async_set(retail_ent.entity_id, "unavailable", {})
    hass.states.async_set(
        co2_ent.entity_id,
        "42",
        {
            "unit_of_measurement": "gCO2eq/kWh",
            "raw_today": [{"start": "2026-11-02T10:00:00+00:00", "value": 42}],
            "raw_tomorrow": [],
            "raw_forecast": [{"start": "2026-11-03T00:00:00+00:00", "value": 38}],
        },
    )
    hass.states.async_set(cheapest_ent.entity_id, "0.45", {"unit_of_measurement": "SEK/kWh"})
    hass.states.async_set(avg_ent.entity_id, "0.75", {"unit_of_measurement": "SEK/kWh"})

    expected = sorted([series_ent.entity_id, retail_ent.entity_id])

    # Check primary price_options picker.
    entry = await _setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"price_kind": "integration", "profile": "price/energypriceforecast", "advanced": {}},
    )
    assert result["step_id"] == "price_options"
    entity_selector = next(
        val for key, val in result["data_schema"].schema.items() if str(key) == "entity"
    )
    assert entity_selector.config["include_entities"] == expected

    # Check optional price_forecast_options picker.
    forecast_schema = price_forecast_options_schema("energypriceforecast", hass=hass)
    forecast_selector = next(iter(forecast_schema.values()))
    assert forecast_selector.config["include_entities"] == expected


async def test_load_forecast_method_is_reachable_and_saves(hass: HomeAssistant) -> None:
    """The load source (e.g. switching to mlforecaster) must be reconfigurable
    without re-adding the integration -- it used to only be set once, at
    initial setup, with no menu entry to revisit it.
    """
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": "load/sensor"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"entity": "sensor.house_load", "advanced": {"method": "mlforecaster"}},
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_LOAD] == {
        "profile": "load/sensor",
        "profile_options": {
            "entity": "sensor.house_load",
            "method": "mlforecaster",
        },
    }


async def test_load_step_preselects_create_a_sensor_when_that_is_how_it_was_set_up(
    hass: HomeAssistant,
) -> None:
    """ "House load sensor (without deferrables)" and "Create a house load sensor"
    both persist as profile "load/sensor" -- the latter just skips storing
    "entity" (it's resolved dynamically, see async_step_load_create). Without
    accounting for that, this step always preselected the plain profile, even
    for an entry actually built through the create flow.
    """
    entry = await _setup_entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_LOAD: {"profile": "load/sensor", "profile_options": {"method": "typical"}},
            "house_load_total_entity": "sensor.load_power",
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )

    (marker,) = (key for key in result["data_schema"].schema if key == "profile")
    assert marker.description["suggested_value"] == "__create__"


async def test_create_a_house_load_sensor_lets_you_pick_the_forecast_method(
    hass: HomeAssistant,
) -> None:
    """ "Create a house load sensor" used to jump straight from picking the
    total-power sensor to saving, silently defaulting "method" to "typical"
    with no form shown -- the same forecast-method choice the plain "House
    load sensor" profile gets was unreachable through this path.
    """
    entry = await _setup_entry(
        hass,
        {
            CONF_LOAD: {
                "profile": "load/sensor",
                "profile_options": {
                    "entity": "sensor.external_house_load",
                    "method": "mlforecaster",
                },
            },
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )
    (marker,) = result["data_schema"].schema
    assert marker.description["suggested_value"] == "load/sensor"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": "__create__"}
    )
    assert result["step_id"] == "load_create"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"house_load_total_entity": "sensor.total_house_power"}
    )
    assert result["step_id"] == "load_create_options"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"advanced": {"method": "mlforecaster"}}
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_LOAD] == {
        "profile": "load/sensor",
        "profile_options": {"method": "mlforecaster"},
    }
    assert entry.options["house_load_total_entity"] == "sensor.total_house_power"

    config = await _reload_and_get_config(hass, entry)
    registry_entity = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{NET_HOUSE_LOAD_KEY}"
    )
    assert registry_entity is not None
    assert config.load.options == {
        "entity": registry_entity,
        "method": "mlforecaster",
    }


async def test_the_pv_profile_is_reachable_and_saves(hass: HomeAssistant) -> None:
    """Same set-once bug as the load source, in the solar forecast.

    Nothing but the initial wizard could touch it, so an install could never
    pick up an entity a profile template gained later -- Solcast's day-3
    sensor, which End SOC's Optimized mode needs to see the next solar day
    past the horizon.
    """
    entry = await _setup_entry(hass)
    # The Solcast profile only appears once its integration is detected.
    hass.config.components.add("solcast_solar")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "pv" in result["menu_options"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pv"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": "pv/solcast", "advanced": {}}
    )
    assert result["step_id"] == "pv_options"

    entities = [
        "sensor.solcast_pv_forecast_forecast_today",
        "sensor.solcast_pv_forecast_forecast_tomorrow",
        "sensor.solcast_pv_forecast_forecast_day_3",
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"entities": entities, "advanced": {"estimate": "pv_estimate"}}
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_PV] == {
        "profile": "pv/solcast",
        "profile_options": {"entities": entities, "estimate": "pv_estimate"},
    }


async def test_the_pv_step_suggests_what_is_stored_not_the_template_default(
    hass: HomeAssistant,
) -> None:
    """A changed template default is an offer, not a silent migration."""
    entry = await _setup_entry(hass)
    hass.config.components.add("solcast_solar")
    stored = [
        "sensor.solcast_pv_forecast_forecast_today",
        "sensor.solcast_pv_forecast_forecast_tomorrow",
    ]
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_PV: {
                "profile": "pv/solcast",
                "profile_options": {"entities": stored, "estimate": "pv_estimate"},
            },
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pv"}
    )
    (marker,) = (key for key in result["data_schema"].schema if key == "profile")
    assert marker.description["suggested_value"] == "pv/solcast"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": "pv/solcast", "advanced": {}}
    )
    (marker,) = (key for key in result["data_schema"].schema if key == "entities")
    assert marker.description["suggested_value"] == stored


async def test_reconfigure_reloads_so_the_new_address_takes_effect(
    hass: HomeAssistant,
) -> None:
    """Updating the URL without a reload leaves the old client in charge.

    `EmhassClient` is built once, in `async_setup_entry`, from the address
    stored at that moment. A reconfigure that only wrote the entry back sent
    every subsequent request to the previous host until Home Assistant
    restarted -- which is exactly the state someone opens this step to escape.
    """
    entry = await _setup_entry(hass)
    old_client = entry.runtime_data.coordinator.client

    result = await entry.start_reconfigure_flow(hass)
    with (
        patch("custom_components.emhass_companion.EmhassClient") as client_cls,
        patch(
            "custom_components.emhass_companion.config_flow._async_validate_connection",
            AsyncMock(return_value=("0.17.9", None)),
        ),
    ):
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.17.9")
        client_cls.return_value.base_url = "http://elsewhere:5000"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"url": "http://elsewhere:5000"}
        )
        await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["url"] == "http://elsewhere:5000"
    # The reload is the point: a fresh client, built from the new address.
    assert entry.runtime_data.coordinator.client is not old_client


async def test_the_pv_picker_lists_solcast_first_and_the_rest_under_advanced(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)
    hass.config.components.add("solcast_solar")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pv"}
    )
    schema = result["data_schema"].schema
    (section_key,) = (key for key in schema if key == "advanced")
    assert set(schema[section_key].schema.schema) == {"profile"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"advanced": {"profile": "pv/none"}}
    )
    assert result["type"] == "create_entry"
    assert entry.options[CONF_PV]["profile"] == "pv/none"


async def test_the_pv_picker_reports_no_choice_instead_of_guessing(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)
    hass.config.components.add("solcast_solar")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pv"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"advanced": {}})
    assert result["type"] == "form"
    assert result["errors"] == {"base": "profile_required"}


async def test_the_live_pv_sensor_lives_on_the_solar_step_and_survives_inverter_and_battery_saves(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pv"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": "pv/emhass_native"}
    )
    assert result["step_id"] == "pv_options"
    assert "pv_entity" in [str(key) for key in result["data_schema"].schema]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "peak_power_w": 5000,
            "inverter_power_w": 5000,
            "surface_tilt": 30,
            "surface_azimuth": 180,
            "pv_entity": "sensor.pv_now",
        },
    )
    assert result["type"] == "create_entry"
    assert entry.options["pv_entity"] == "sensor.pv_now"
    assert "pv_entity" not in entry.options["pv"]["profile_options"]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "inverter_settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "hybrid_inverter": False,
            "inverter_ac_output_max_w": 0,
            "advanced": {},
        },
    )
    assert result["type"] == "create_entry"
    assert entry.options["pv_entity"] == "sensor.pv_now"
    assert "pv_entity" not in entry.options["battery"]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "battery"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"use_battery": True, "capacity_wh": 10000, "advanced": {}}
    )
    assert result["type"] == "create_entry"
    assert entry.options["pv_entity"] == "sensor.pv_now"
    assert entry.options["battery"]["hybrid_inverter"] is False


async def test_live_pv_sensor_remains_editable_when_primary_is_no_solar_but_secondary_has_pv(
    hass: HomeAssistant,
) -> None:
    from homeassistant.config_entries import ConfigSubentry

    from custom_components.emhass_companion.const import (
        CONF_FLEET_PV,
        CONF_HAS_BATTERY,
        CONF_HAS_SOLAR,
        CONF_INVERTER_NAME,
        CONF_USE_PRIMARY_PV,
        SUBENTRY_TYPE_INVERTER,
    )

    entry = await _setup_entry(hass)
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data={
                CONF_INVERTER_NAME: "Garage",
                CONF_HAS_BATTERY: False,
                CONF_HAS_SOLAR: True,
                CONF_USE_PRIMARY_PV: False,
                CONF_FLEET_PV: {
                    "profile": "pv/generic_attribute",
                    "profile_options": {"entities": ["sensor.garage_pv"]},
                },
            },
            subentry_type=SUBENTRY_TYPE_INVERTER,
            title="Garage",
            unique_id="garage_inv",
        ),
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pv"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": "pv/none"}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "pv_options"
    assert [str(key) for key in result["data_schema"].schema] == ["pv_entity"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"pv_entity": "sensor.site_pv"}
    )
    assert result["type"] == "create_entry"
    assert entry.options["pv_entity"] == "sensor.site_pv"
    assert entry.options[CONF_PV] == {"profile": "pv/none", "profile_options": {}}


async def test_the_load_picker_has_one_mutually_exclusive_selector(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )
    schema = result["data_schema"].schema
    assert set(schema) == {"profile"}
    (marker,) = schema
    values = [o["value"] for o in schema[marker].config["options"]]
    assert values == ["__create__", "load/sensor", "load/emhass_native", "load/forecast_entity"]


async def test_the_load_picker_requires_a_choice(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], {})


async def _reload_and_get_config(hass: HomeAssistant, entry: MockConfigEntry) -> EmhassConfig:
    """Verify saved source choices survive an actual integration reload."""
    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version.return_value = "0.17.9"
        client_cls.return_value.base_url = "http://localhost:5000"
        await hass.async_block_till_done()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    return entry.runtime_data.coordinator.config


@pytest.mark.parametrize(
    ("profile", "profile_options"),
    [
        (
            "load/sensor",
            {
                "entity": "sensor.external_house_load",
                "method": "mlforecaster",
                "history_days": 30.0,
            },
        ),
        ("load/emhass_native", {"average_w": 800}),
    ],
)
async def test_switching_from_created_sensor_uses_the_selected_source_after_reload(
    hass: HomeAssistant,
    profile: str,
    profile_options: dict,
) -> None:
    entry = await _setup_entry(
        hass,
        {
            CONF_HOUSE_LOAD_TOTAL_ENTITY: "sensor.total_house_power",
            CONF_LOAD: {"profile": "load/sensor", "profile_options": {"method": "typical"}},
        },
    )
    generated_entity = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{NET_HOUSE_LOAD_KEY}"
    )
    assert generated_entity is not None
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )
    (marker,) = result["data_schema"].schema
    assert marker.description["suggested_value"] == "__create__"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": profile}
    )
    assert result["step_id"] == "load_options"
    # Merely navigating to the other source must not mutate the saved entry.
    assert entry.options[CONF_HOUSE_LOAD_TOTAL_ENTITY] == "sensor.total_house_power"
    user_input = dict(profile_options)
    advanced = {key: user_input.pop(key) for key in ("method", "history_days") if key in user_input}
    if advanced:
        user_input["advanced"] = advanced
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] == "create_entry"
    assert CONF_HOUSE_LOAD_TOTAL_ENTITY not in entry.options
    assert entry.options[CONF_LOAD] == {"profile": profile, "profile_options": profile_options}
    config = await _reload_and_get_config(hass, entry)
    assert config.load.key == profile
    assert config.load.options == profile_options
    assert not config.house_load_total_entity


async def test_cancelling_a_switch_from_created_sensor_preserves_its_configuration(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(
        hass,
        {
            CONF_HOUSE_LOAD_TOTAL_ENTITY: "sensor.total_house_power",
            CONF_LOAD: {"profile": "load/sensor", "profile_options": {"method": "mlforecaster"}},
        },
    )
    original = dict(entry.options)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"profile": "load/sensor"}
    )
    assert result["step_id"] == "load_options"
    hass.config_entries.options.async_abort(result["flow_id"])
    assert dict(entry.options) == original


async def test_legacy_total_sensor_setting_does_not_override_an_explicit_load_sensor(
    hass: HomeAssistant,
) -> None:
    """Entries saved before the picker fix must also respect the external sensor."""
    entry = await _setup_entry(
        hass,
        {
            CONF_HOUSE_LOAD_TOTAL_ENTITY: "sensor.total_house_power",
            CONF_LOAD: {
                "profile": "load/sensor",
                "profile_options": {
                    "entity": "sensor.external_house_load",
                    "method": "mlforecaster",
                },
            },
        },
    )
    assert (
        er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_{NET_HOUSE_LOAD_KEY}"
        )
        is not None
    )
    config = await _reload_and_get_config(hass, entry)
    assert config.load.options == {
        "entity": "sensor.external_house_load",
        "method": "mlforecaster",
    }


# --- single-battery golden snapshots (entities + options flow) ---------------

_SINGLE_SITE_GOLDEN_OPTIONS = {
    "battery": {
        "use_battery": True,
        "capacity_wh": 10000,
        "charge_power_max_w": 5000,
        "discharge_power_max_w": 5000,
        "soc_min": 0.1,
        "soc_max": 0.9,
        "soc_target": 0.5,
        "charge_efficiency": 0.95,
        "discharge_efficiency": 0.95,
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
        },
    },
    "grid": {
        "grid_import_max_w": 11000,
        "grid_export_max_w": 11000,
        "compute_curtailment": True,
    },
    "soc_entity": "sensor.battery_soc",
    "pv_entity": "sensor.pv_power",
}

_SINGLE_SITE_GOLDEN_ENTITIES = [
    (
        "binary_sensor",
        "single_site_golden_plan_stale",
        "binary_sensor.emhass_companion_plan_out_of_date",
    ),
    (
        "binary_sensor",
        "single_site_golden_snow_cover",
        "binary_sensor.emhass_companion_panels_snow_covered",
    ),
    (
        "binary_sensor",
        "single_site_golden_solar_surplus",
        "binary_sensor.emhass_companion_spare_solar",
    ),
    (
        "binary_sensor",
        "single_site_golden_sources_blind",
        "binary_sensor.emhass_companion_source_readings_unavailable",
    ),
    (
        "button",
        "single_site_golden_run_mpc",
        "button.emhass_companion_recalculate_now",
    ),
    (
        "number",
        "single_site_golden_mix_beta",
        "number.emhass_companion_live_value_weight",
    ),
    (
        "number",
        "single_site_golden_surplus_threshold",
        "number.emhass_companion_spare_solar_threshold",
    ),
    (
        "select",
        "single_site_golden_cost_fun",
        "select.emhass_companion_cost_function",
    ),
    (
        "select",
        "single_site_golden_system_mode",
        "select.emhass_companion_mode",
    ),
    (
        "sensor",
        "single_site_golden_battery_action",
        "sensor.emhass_companion_battery_action",
    ),
    (
        "sensor",
        "single_site_golden_battery_power",
        "sensor.emhass_companion_planned_battery_power",
    ),
    (
        "sensor",
        "single_site_golden_battery_reserve",
        "sensor.emhass_companion_battery_reserve",
    ),
    (
        "sensor",
        "single_site_golden_battery_soc",
        "sensor.emhass_companion_planned_battery_level",
    ),
    (
        "sensor",
        "single_site_golden_buy_price",
        "sensor.emhass_companion_import_price",
    ),
    (
        "sensor",
        "single_site_golden_end_soc_target",
        "sensor.emhass_companion_end_soc_target",
    ),
    (
        "sensor",
        "single_site_golden_forecast_cost_24h",
        "sensor.emhass_companion_forecast_cost_next_24_h",
    ),
    (
        "sensor",
        "single_site_golden_forecast_savings_24h",
        "sensor.emhass_companion_forecast_savings_next_24_h",
    ),
    (
        "sensor",
        "single_site_golden_grid_forecast",
        "sensor.emhass_companion_planned_grid_power",
    ),
    (
        "sensor",
        "single_site_golden_hybrid_inverter",
        "sensor.emhass_companion_planned_inverter_power",
    ),
    (
        "sensor",
        "single_site_golden_last_payload",
        "sensor.emhass_companion_last_request_to_emhass",
    ),
    (
        "sensor",
        "single_site_golden_load_forecast",
        "sensor.emhass_companion_planned_house_consumption",
    ),
    (
        "sensor",
        "single_site_golden_network_tariff_status",
        "sensor.emhass_companion_network_tariff_status",
    ),
    (
        "sensor",
        "single_site_golden_optimization_status",
        "sensor.emhass_companion_optimisation_status",
    ),
    (
        "sensor",
        "single_site_golden_plan_cost",
        "sensor.emhass_companion_planned_cost",
    ),
    (
        "sensor",
        "single_site_golden_pv_curtailment",
        "sensor.emhass_companion_planned_solar_curtailment",
    ),
    (
        "sensor",
        "single_site_golden_pv_forecast",
        "sensor.emhass_companion_planned_solar_production",
    ),
    (
        "sensor",
        "single_site_golden_sell_price",
        "sensor.emhass_companion_export_price",
    ),
    (
        "sensor",
        "single_site_golden_solar_surplus",
        "sensor.emhass_companion_spare_solar",
    ),
    (
        "sensor",
        "single_site_golden_solar_surplus_end",
        "sensor.emhass_companion_spare_solar_until",
    ),
    (
        "sensor",
        "single_site_golden_solar_surplus_energy",
        "sensor.emhass_companion_spare_solar_energy",
    ),
    (
        "sensor",
        "single_site_golden_solar_surplus_start",
        "sensor.emhass_companion_spare_solar_from",
    ),
    (
        "switch",
        "single_site_golden_control_enabled",
        "switch.emhass_companion_control_enabled",
    ),
]


async def test_single_battery_entity_ids_and_unique_ids_are_unchanged(
    hass: HomeAssistant,
) -> None:
    """Single-battery install registers the exact baseline entity set and IDs."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="single_site_golden",
        data={"url": "http://localhost:5000"},
        options=_SINGLE_SITE_GOLDEN_OPTIONS,
    )
    entry.add_to_hass(hass)

    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.18.9")
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    actual = sorted(
        (entity.domain, entity.unique_id, entity.entity_id)
        for entity in registry.entities.values()
        if entity.config_entry_id == entry.entry_id
    )
    assert actual == _SINGLE_SITE_GOLDEN_ENTITIES


async def test_single_battery_options_flow_menu_schemas_and_output_are_unchanged(
    hass: HomeAssistant,
) -> None:
    """Options menu, subentry types, battery/inverter forms and saved options stay identical."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="single_site_golden_flow",
        data={"url": "http://localhost:5000"},
        options=_SINGLE_SITE_GOLDEN_OPTIONS,
        version=EmhassCompanionConfigFlow.VERSION,
        minor_version=EmhassCompanionConfigFlow.MINOR_VERSION,
    )
    entry.add_to_hass(hass)

    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.18.9")
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert (EmhassCompanionConfigFlow.VERSION, EmhassCompanionConfigFlow.MINOR_VERSION) == (
            1,
            2,
        )
        assert sorted(EmhassCompanionConfigFlow.async_get_supported_subentry_types(entry)) == [
            "deferrable_load",
            "load_group",
            "thermal_load",
        ]

        init_result = await hass.config_entries.options.async_init(entry.entry_id)
        assert init_result["step_id"] == "init"
        assert init_result["menu_options"] == [
            "load",
            "pv",
            "battery",
            "inverter_settings",
            "grid",
            "tariff",
            "inverter",
            "temperature",
            "network",
            "metering",
            "compatibility",
            "advanced",
        ]

        bat_form = await hass.config_entries.options.async_configure(
            init_result["flow_id"], {"next_step_id": "battery"}
        )
        assert [str(key) for key in bat_form["data_schema"].schema] == [
            "use_battery",
            "capacity_wh",
            "charge_power_max_w",
            "discharge_power_max_w",
            "no_discharge_to_grid",
            "soc_min",
            "soc_max",
            "soc_entity",
            "battery_power_entity",
            "battery_power_invert",
            "advanced",
        ]
        bat_saved = await hass.config_entries.options.async_configure(
            bat_form["flow_id"],
            {
                "use_battery": True,
                "capacity_wh": 10000,
                "charge_power_max_w": 5000,
                "discharge_power_max_w": 5000,
                "no_discharge_to_grid": False,
                "soc_min": 0.1,
                "soc_max": 0.9,
                "soc_entity": "sensor.battery_soc",
                "battery_power_invert": False,
                "advanced": {},
            },
        )
        assert bat_saved["type"] == "create_entry"
        # Existing hybrid inverter fields inside options["battery"] survive untouched.
        assert entry.options["battery"]["hybrid_inverter"] is True
        assert entry.options["battery"]["inverter_ac_output_max_w"] == 10000
        assert entry.options["battery"]["inverter_ac_input_max_w"] == 8000

        init_result2 = await hass.config_entries.options.async_init(entry.entry_id)
        inv_form = await hass.config_entries.options.async_configure(
            init_result2["flow_id"], {"next_step_id": "inverter_settings"}
        )
        assert [str(key) for key in inv_form["data_schema"].schema] == [
            "hybrid_inverter",
            "inverter_ac_output_max_w",
            "inverter_ac_input_max_w",
            "advanced",
        ]
        inv_saved = await hass.config_entries.options.async_configure(
            inv_form["flow_id"],
            {
                "hybrid_inverter": True,
                "inverter_ac_output_max_w": 10000,
                "inverter_ac_input_max_w": 8000,
                "advanced": {
                    "inverter_efficiency_dc_ac": 0.97,
                    "inverter_efficiency_ac_dc": 0.96,
                },
            },
        )
        assert inv_saved["type"] == "create_entry"
        assert entry.options["battery"]["inverter_efficiency_dc_ac"] == 0.97
        assert entry.options["battery"]["inverter_efficiency_ac_dc"] == 0.96
        assert entry.options["pv_entity"] == "sensor.pv_power"
