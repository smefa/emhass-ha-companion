"""Tests for the ``emhass_companion.set_advanced_options`` action."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.const import SERVICE_TURN_ON, STATE_OFF, STATE_ON
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import CONF_START_CONTROL_OFF, DOMAIN
from custom_components.emhass_companion.diagnostics import _runtime_section
from custom_components.emhass_companion.services import SERVICE_SET_ADVANCED_OPTIONS


async def _setup(hass: HomeAssistant, options: dict[str, Any] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"url": "http://localhost:5000"},
        options=options or {},
    )
    entry.add_to_hass(hass)

    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.18.11")
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    return entry


def _control_entity_id(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{entry.entry_id}_control_enabled"
    )
    assert entity_id is not None
    return entity_id


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    with patch("custom_components.emhass_companion.EmhassClient") as client_cls:
        client_cls.return_value = AsyncMock(spec=EmhassClient)
        client_cls.return_value.async_get_version = AsyncMock(return_value="0.18.11")
        client_cls.return_value.base_url = "http://localhost:5000"
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()


async def test_non_admin_user_is_rejected(
    hass: HomeAssistant, hass_read_only_user: MockUser
) -> None:
    await _setup(hass)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_ADVANCED_OPTIONS,
            {CONF_START_CONTROL_OFF: True},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_admin_can_read_and_update_advanced_options(
    hass: HomeAssistant, hass_admin_user: MockUser
) -> None:
    entry = await _setup(hass, options={"fleet_enabled": True})
    admin_ctx = Context(user_id=hass_admin_user.id)

    # Empty call returns defaults without mutating options.
    initial = await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_ADVANCED_OPTIONS,
        {},
        blocking=True,
        return_response=True,
        context=admin_ctx,
    )
    assert initial == {CONF_START_CONTROL_OFF: False}
    assert entry.options == {"fleet_enabled": True}

    # Enable start_control_off; unrelated options are preserved.
    enabled = await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_ADVANCED_OPTIONS,
        {CONF_START_CONTROL_OFF: True},
        blocking=True,
        return_response=True,
        context=admin_ctx,
    )
    assert enabled == {CONF_START_CONTROL_OFF: True}
    assert entry.options == {"fleet_enabled": True, CONF_START_CONTROL_OFF: True}

    runtime = _runtime_section(entry.runtime_data.coordinator, entry)
    assert runtime["control"]["start_control_off"] is True

    # Disable removes the key cleanly.
    disabled = await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_ADVANCED_OPTIONS,
        {CONF_START_CONTROL_OFF: False},
        blocking=True,
        return_response=True,
        context=admin_ctx,
    )
    assert disabled == {CONF_START_CONTROL_OFF: False}
    assert entry.options == {"fleet_enabled": True}


async def test_automation_call_without_return_response_succeeds(hass: HomeAssistant) -> None:
    entry = await _setup(hass)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_ADVANCED_OPTIONS,
        {CONF_START_CONTROL_OFF: True},
        blocking=True,
    )
    assert entry.options.get(CONF_START_CONTROL_OFF) is True


async def test_control_switch_restores_on_by_default_across_reload(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    entity_id = _control_entity_id(hass, entry)

    await hass.services.async_call(
        "switch", SERVICE_TURN_ON, {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_ON

    await _reload(hass, entry)

    assert hass.states.get(entity_id).state == STATE_ON
    assert entry.runtime_data.coordinator.control_enabled is True


async def test_control_switch_starts_off_across_reload_when_enabled(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    entity_id = _control_entity_id(hass, entry)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_ADVANCED_OPTIONS,
        {CONF_START_CONTROL_OFF: True},
        blocking=True,
    )
    await hass.services.async_call(
        "switch", SERVICE_TURN_ON, {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_ON
    assert entry.runtime_data.coordinator.control_enabled is True

    await _reload(hass, entry)

    assert hass.states.get(entity_id).state == STATE_OFF
    assert entry.runtime_data.coordinator.control_enabled is False

    # Re-arming manually or via an external supervisor still works normally.
    await hass.services.async_call(
        "switch", SERVICE_TURN_ON, {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_ON
    assert entry.runtime_data.coordinator.control_enabled is True
