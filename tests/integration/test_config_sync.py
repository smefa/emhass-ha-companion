"""Setup initialises EMHASS's baseline without persisting Companion settings.

Every ``/action/*`` request fails until EMHASS has a saved configuration, and
``/set-config`` is not additive (see ``test_api.py``), so setup still makes sure
one exists. It must carry no Companion setting, though: timestep, load sensor,
``var_model``, lags and the rest travel with each request, and only the manual
export writes them to the saved configuration.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient, EmhassConnectionError
from custom_components.emhass_companion.const import (
    ACTION_FORECAST_FIT,
    CONF_LOAD,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    DOMAIN,
)
from custom_components.emhass_companion.coordinator import EmhassCoordinator
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.profiles import async_load_profiles

LOAD_SENSOR = "sensor.house_load_without_emhass_consumers"


async def _coordinator(
    hass: HomeAssistant, *, method: str = "mlforecaster", time_step: int = 15
) -> EmhassCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options={
            "optimization_time_step": time_step,
            CONF_LOAD: {
                CONF_PROFILE: "load/sensor",
                CONF_PROFILE_OPTIONS: {"entity": LOAD_SENSOR, "method": method},
            },
        },
    )
    entry.add_to_hass(hass)

    loads = DeferrableRegistry(hass, entry)
    loads.sync()

    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = (await async_load_profiles(hass)).profiles
    return coordinator


# --- detecting mlforecaster ---------------------------------------------------


async def test_uses_mlforecaster_when_the_sensor_profile_picks_it(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass, method="mlforecaster")
    assert coordinator.uses_mlforecaster is True


@pytest.mark.parametrize("method", ["typical", "naive"])
async def test_does_not_use_mlforecaster_for_other_methods(
    hass: HomeAssistant, method: str
) -> None:
    coordinator = await _coordinator(hass, method=method)
    assert coordinator.uses_mlforecaster is False


async def test_does_not_use_mlforecaster_with_no_load_profile_chosen(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"})
    entry.add_to_hass(hass)
    loads = DeferrableRegistry(hass, entry)
    loads.sync()
    coordinator = EmhassCoordinator(hass, entry, AsyncMock(spec=EmhassClient), loads)
    coordinator.profiles = (await async_load_profiles(hass)).profiles

    assert coordinator.uses_mlforecaster is False


# --- what setup does to the saved configuration ---------------------------------


@pytest.mark.parametrize("method", ["mlforecaster", "typical"])
async def test_bootstrap_carries_no_companion_setting(hass: HomeAssistant, method: str) -> None:
    coordinator = await _coordinator(hass, method=method, time_step=15)

    await coordinator.async_ensure_emhass_baseline()

    coordinator.client.async_set_config_merged.assert_awaited_once_with({})


async def test_bootstrap_saves_the_active_configuration_back_unchanged(
    hass: HomeAssistant,
) -> None:
    """A timestep, load sensor or ML choice made in EMHASS survives a reload."""
    coordinator = await _coordinator(hass, method="mlforecaster", time_step=15)
    saved = {
        "optimization_time_step": 30,
        "sensor_power_load_no_var_loads": "sensor.chosen_in_emhass",
        "var_model": "sensor.chosen_in_emhass",
        "num_lags": 48,
        "solcast_api_key": "unrelated-secret",
    }
    client = EmhassClient(AsyncMock(), "http://localhost:5000")
    client.async_get_config = AsyncMock(return_value=dict(saved))
    client.async_set_config = AsyncMock()
    coordinator.client = client

    await coordinator.async_ensure_emhass_baseline()

    client.async_set_config.assert_awaited_once_with(saved)


async def test_bootstrap_creates_a_baseline_when_emhass_has_none(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass)
    client = EmhassClient(AsyncMock(), "http://localhost:5000")
    client.async_get_config = AsyncMock(return_value={})
    client.async_set_config = AsyncMock()
    coordinator.client = client

    await coordinator.async_ensure_emhass_baseline()

    client.async_set_config.assert_awaited_once_with({})


async def test_bootstrap_is_non_fatal_when_emhass_is_unreachable(hass: HomeAssistant) -> None:
    """EMHASS being briefly down at setup must not abort the whole integration."""
    coordinator = await _coordinator(hass)
    coordinator.client.async_set_config_merged = AsyncMock(
        side_effect=EmhassConnectionError("boom")
    )

    await coordinator.async_ensure_emhass_baseline()  # must not raise


# --- the fit button's own action ------------------------------------------------


async def test_run_forecast_fit_sends_the_sensor_and_method(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass, method="mlforecaster")

    await coordinator.async_run_forecast_fit()

    coordinator.client.async_run_action.assert_awaited_once()
    (action, params), _kwargs = coordinator.client.async_run_action.await_args
    assert action == ACTION_FORECAST_FIT
    assert params["load_forecast_method"] == "mlforecaster"
    assert params["sensor_power_load_no_var_loads"] == LOAD_SENSOR


async def test_week_mean_is_not_mlforecaster(hass: HomeAssistant) -> None:
    coordinator = await _coordinator(hass, method="week_mean")
    assert coordinator.uses_mlforecaster is False


async def test_set_load_forecast_method_drops_ml_cutoff_hours_on_fallback() -> None:
    from custom_components.emhass_companion.coordinator import _set_load_forecast_method

    settings = {
        "load_forecast_method": "mlforecaster",
        "historic_days_to_retrieve": 14,
        "mlforecaster_cutoff_hours": 6,
    }
    _set_load_forecast_method(settings, "list")
    assert settings["load_forecast_method"] == "list"
    assert "historic_days_to_retrieve" not in settings
    assert "mlforecaster_cutoff_hours" not in settings


async def test_builtin_scheduler_check_and_export(hass: HomeAssistant) -> None:
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import issue_registry as ir

    from custom_components.emhass_companion.const import ISSUE_BUILTIN_SCHEDULER_ENABLED

    coordinator = await _coordinator(hass, method="typical")
    coordinator.backend_version = "0.22.0"
    coordinator.client.async_get_config = AsyncMock(
        return_value={"scheduler_enabled": True, "optimization_time_step": 15}
    )
    coordinator.client.async_set_config = AsyncMock()

    await coordinator.async_check_builtin_scheduler()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED) is not None

    # Failed save keeps the issue active.
    coordinator.client.async_set_config = AsyncMock(side_effect=EmhassConnectionError("down"))
    with pytest.raises(HomeAssistantError):
        await coordinator.async_export_settings()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED) is not None

    # Successful export writes scheduler_enabled=False, counts it, and clears the issue.
    coordinator.client.async_set_config = AsyncMock()
    written = await coordinator.async_export_settings()
    saved = coordinator.client.async_set_config.await_args.args[0]
    assert saved["scheduler_enabled"] is False
    assert written >= 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED) is None

    # Recheck on older backend clears any stale issue without reading config.
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_BUILTIN_SCHEDULER_ENABLED,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_BUILTIN_SCHEDULER_ENABLED,
    )
    coordinator.backend_version = "0.21.0"
    coordinator.client.async_get_config.reset_mock()
    await coordinator.async_check_builtin_scheduler()
    coordinator.client.async_get_config.assert_not_called()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED) is None


async def test_sensor_profile_renders_week_mean_and_raw_ml_cutoff(hass: HomeAssistant) -> None:
    from custom_components.emhass_companion.profiles import resolve_settings

    loaded = (await async_load_profiles(hass)).profiles["load/sensor"]

    week_mean = resolve_settings(hass, loaded, {"entity": LOAD_SENSOR, "method": "week_mean"})
    assert week_mean["load_forecast_method"] == "week_mean"
    assert week_mean["mlforecaster_cutoff_hours"] is None

    ml_raw = resolve_settings(
        hass, loaded, {"entity": LOAD_SENSOR, "method": "mlforecaster", "ml_cutoff_hours": 1.5}
    )
    assert ml_raw["mlforecaster_cutoff_hours"] == 1.5

    ml_blank = resolve_settings(
        hass, loaded, {"entity": LOAD_SENSOR, "method": "mlforecaster", "ml_cutoff_hours": ""}
    )
    assert ml_blank["mlforecaster_cutoff_hours"] is None

    typical_cutoff = resolve_settings(
        hass, loaded, {"entity": LOAD_SENSOR, "method": "typical", "ml_cutoff_hours": 6}
    )
    assert typical_cutoff["mlforecaster_cutoff_hours"] is None


async def test_builtin_scheduler_periodic_recheck_triggers_after_interval(
    hass: HomeAssistant,
) -> None:
    from datetime import timedelta

    from homeassistant.helpers import issue_registry as ir
    from homeassistant.util import dt as dt_util

    from custom_components.emhass_companion.const import ISSUE_BUILTIN_SCHEDULER_ENABLED
    from custom_components.emhass_companion.coordinator import _BUILTIN_SCHEDULER_CHECK_INTERVAL

    coordinator = await _coordinator(hass, method="typical")
    coordinator.backend_version = "0.22.0"
    coordinator.client.async_get_config = AsyncMock(
        return_value={"scheduler_enabled": True, "optimization_time_step": 15}
    )
    await coordinator.async_check_builtin_scheduler()
    assert coordinator._builtin_scheduler_checked_at is not None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED) is not None

    # Simulate user turning it off in EMHASS and interval elapsing.
    coordinator.client.async_get_config = AsyncMock(
        return_value={"scheduler_enabled": False, "optimization_time_step": 15}
    )
    coordinator._builtin_scheduler_checked_at = (
        dt_util.utcnow() - _BUILTIN_SCHEDULER_CHECK_INTERVAL - timedelta(seconds=1)
    )
    await coordinator.async_check_builtin_scheduler()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BUILTIN_SCHEDULER_ENABLED) is None
