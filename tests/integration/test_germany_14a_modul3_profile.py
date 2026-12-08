"""German §14a Module 3 rates render as quarter-specific network bands."""

from __future__ import annotations

from datetime import datetime

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.config_flow import EmhassCompanionOptionsFlow
from custom_components.emhass_companion.const import (
    CONF_NETWORK,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    DOMAIN,
)
from custom_components.emhass_companion.network_calendar import HolidayCache, NetworkCalendar
from custom_components.emhass_companion.profiles import _load_profiles, async_load_profiles
from custom_components.emhass_companion.profiles.engine import resolve_network

PROFILE_KEY = "network/germany_14a_modul_3"
OPTIONS = {
    "low_price_ct": 0.95,
    "standard_price_ct": 9.53,
    "high_price_ct": 15.65,
    "periods": [
        {
            "level": "low",
            "start": "00:00:00",
            "end": "07:00:00",
            "months": [1, 2, 3],
            "quarters": ["1"],
        },
        {
            "level": "high",
            "start": "15:00:00",
            "end": "20:00:00",
            "months": [4, 5, 6],
            "quarters": ["2"],
        },
    ],
}


def _profile(tmp_path):
    return _load_profiles(tmp_path / "profiles").profiles[PROFILE_KEY]


async def test_template_builds_low_high_bands_and_standard_fallback(
    hass: HomeAssistant, tmp_path
) -> None:
    profile = _profile(tmp_path)
    resolved = resolve_network(hass, profile, OPTIONS)
    calendar = NetworkCalendar.from_resolved(resolved)

    assert [band.name for band in calendar.bands] == [
        "Module 3 low period 1",
        "Module 3 high period 2",
        "standard",
    ]
    assert [band.buy.adder for band in calendar.bands] == pytest.approx([0.0095, 0.1565, 0.0953])
    assert calendar.bands[0].window.matches(datetime(2026, 1, 15, 2), is_holiday=False)
    assert not calendar.bands[0].window.matches(datetime(2026, 4, 15, 2), is_holiday=False)
    assert calendar.bands[1].window.matches(datetime(2026, 5, 15, 16), is_holiday=False)


async def test_overnight_period_keeps_the_quarter_of_its_start_date(
    hass: HomeAssistant, tmp_path
) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    options = {
        **OPTIONS,
        "periods": [
            {
                "level": "low",
                "start": "22:00:00",
                "end": "06:00:00",
                "months": [1, 2, 3],
                "quarters": ["1"],
            }
        ],
    }
    calendar = NetworkCalendar.from_resolved(resolve_network(hass, _profile(tmp_path), options))

    before_midnight, after_midnight = calendar.bands[:2]
    assert before_midnight.window.matches(datetime(2026, 3, 31, 23), is_holiday=False)
    assert after_midnight.window.matches(datetime(2026, 3, 31, 2), is_holiday=False)
    assert not after_midnight.window.matches(datetime(2026, 1, 1, 2), is_holiday=False)
    assert after_midnight.window.matches(datetime(2026, 4, 1, 2), is_holiday=False)
    assert not after_midnight.window.matches(datetime(2026, 4, 2, 2), is_holiday=False)
    change = calendar.next_change(dt_util.as_utc(datetime(2026, 1, 1, 22, 30)), HolidayCache())
    assert change is not None
    assert dt_util.as_local(change[0]).hour == 6


async def test_network_setup_collects_multiple_periods_and_maps_quarters(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={},
    )
    entry.add_to_hass(hass)
    flow = EmhassCompanionOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._network_key = PROFILE_KEY
    flow._network_profiles = (await async_load_profiles(hass)).profiles

    result = await flow.async_step_network_modul3_options(
        {
            "low_price_ct": 0.95,
            "standard_price_ct": 9.53,
            "high_price_ct": 15.65,
            "quarters": ["4", "1"],
        }
    )
    assert result["step_id"] == "network_modul3_period"
    first = await flow.async_step_network_modul3_period(
        {"level": "low", "start": "00:00:00", "end": "07:00:00", "add_another": True}
    )
    assert first["step_id"] == "network_modul3_period"
    result = await flow.async_step_network_modul3_period(
        {"level": "high", "start": "15:00:00", "end": "20:00:00", "add_another": False}
    )

    assert result["type"] is FlowResultType.MENU
    result = await flow.async_step_save()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = result["data"][CONF_NETWORK]
    assert saved[CONF_PROFILE] == PROFILE_KEY
    options = saved[CONF_PROFILE_OPTIONS]
    assert options["quarters"] == ["1", "4"]
    assert [period["months"] for period in options["periods"]] == [[1, 2, 3, 10, 11, 12]] * 2
    assert options["high_price_ct"] == 15.65


async def test_network_setup_can_remove_a_saved_period(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={CONF_NETWORK: {CONF_PROFILE: PROFILE_KEY, CONF_PROFILE_OPTIONS: OPTIONS}},
    )
    entry.add_to_hass(hass)
    flow = EmhassCompanionOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._network_key = PROFILE_KEY
    flow._network_profiles = (await async_load_profiles(hass)).profiles

    result = await flow.async_step_network_modul3_options(
        {"low_price_ct": 1, "standard_price_ct": 2, "high_price_ct": 3, "quarters": ["1", "2"]}
    )
    assert result["step_id"] == "network_modul3_period"
    result = await flow.async_step_network_modul3_period({"level": "low", "remove": True})
    assert result["step_id"] == "network_modul3_period"
    result = await flow.async_step_network_modul3_period(
        {"level": "high", "start": "15:00:00", "end": "20:00:00"}
    )

    result = await flow.async_step_save()
    periods = result["data"][CONF_NETWORK][CONF_PROFILE_OPTIONS]["periods"]
    assert len(periods) == 1
    assert periods[0]["level"] == "high"
    assert periods[0]["months"] == [1, 2, 3, 4, 5, 6]


async def test_network_setup_rejects_empty_periods(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={},
    )
    entry.add_to_hass(hass)
    flow = EmhassCompanionOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._network_key = PROFILE_KEY
    flow._network_profiles = (await async_load_profiles(hass)).profiles
    flow._network_modul3_existing_periods = []
    flow._network_modul3_periods = []
    flow._network_modul3_cursor = 0
    flow._network_modul3_options = {"quarters": ["1"]}

    result = await flow.async_step_network_modul3_period(
        {
            "level": "low",
            "start": "06:00:00",
            "end": "06:00:00",
        }
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_modul3_period"}


async def test_save_is_held_behind_a_menu_and_back_goes_one_page(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"}, options={})
    entry.add_to_hass(hass)
    flow = EmhassCompanionOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._network_key = PROFILE_KEY
    flow._network_profiles = (await async_load_profiles(hass)).profiles

    await flow.async_step_network_modul3_options()
    await flow.async_step_network_modul3_options(
        {"low_price_ct": 1, "standard_price_ct": 2, "high_price_ct": 3, "quarters": ["1"]}
    )
    result = await flow.async_step_network_modul3_period(
        {"level": "low", "start": "00:00:00", "end": "07:00:00"}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["save", "back"]

    result = await flow.async_step_back()
    assert result["step_id"] == "network_modul3_options"
    saved = await flow.async_step_save()
    assert saved["type"] is FlowResultType.CREATE_ENTRY
