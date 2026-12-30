"""Integration tests for persisting the last plan's p_load across restarts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.const import (
    CONF_LOAD,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    DOMAIN,
)
from custom_components.emhass_companion.coordinator import (
    _TERMINAL_LOAD_MAX_AGE,
    EmhassCoordinator,
)
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.models import Point, Series
from custom_components.emhass_companion.terminal import (
    LOAD_SOURCE_LAST_PLAN,
    LOAD_SOURCE_PROFILE,
)


def _coordinator(hass: HomeAssistant, entry: MockConfigEntry) -> EmhassCoordinator:
    client = AsyncMock(spec=EmhassClient)
    return EmhassCoordinator(hass, entry, client, DeferrableRegistry(hass, entry))


async def test_terminal_load_round_trip_across_restart(hass: HomeAssistant) -> None:
    """A saved p_load series is restored on a fresh coordinator before any run."""
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"})
    entry.add_to_hass(hass)

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    saved = Series(
        [
            Point(now, 1500.0),
            Point(now + timedelta(minutes=15), 1800.0),
        ]
    )

    first = _coordinator(hass, entry)
    await first._save_terminal_load(saved, now)

    restarted = _coordinator(hass, entry)
    assert restarted.data.plan is None
    await restarted.async_load_terminal_load()

    series, source = restarted._load_for_terminal(Series.empty(), now + timedelta(minutes=10))
    assert source == LOAD_SOURCE_LAST_PLAN
    assert series is not None
    assert list(series) == list(saved)


async def test_terminal_load_prefers_profile_over_persisted(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"})
    entry.add_to_hass(hass)

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    persisted = Series([Point(now, 1500.0)])
    profile = Series([Point(now, 2200.0)])

    coordinator = _coordinator(hass, entry)
    await coordinator._save_terminal_load(persisted, now)
    await coordinator.async_load_terminal_load()

    series, source = coordinator._load_for_terminal(profile, now)
    assert source == LOAD_SOURCE_PROFILE
    assert series == profile


async def test_terminal_load_discards_stale_store_on_load_and_use(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"})
    entry.add_to_hass(hass)

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    stale_time = now - _TERMINAL_LOAD_MAX_AGE - timedelta(minutes=1)
    saved = Series([Point(stale_time, 1200.0)])

    writer = _coordinator(hass, entry)
    await writer._save_terminal_load(saved, stale_time)

    reader = _coordinator(hass, entry)
    await reader.async_load_terminal_load()
    series, source = reader._load_for_terminal(Series.empty(), now)
    assert series is None
    assert source == LOAD_SOURCE_PROFILE

    # Also expires in memory if no fresh solve happens for >24h.
    fresh = _coordinator(hass, entry)
    await fresh._save_terminal_load(Series([Point(now, 1200.0)]), now)
    await fresh.async_load_terminal_load()
    expired, exp_source = fresh._load_for_terminal(
        Series.empty(), now + _TERMINAL_LOAD_MAX_AGE + timedelta(minutes=1)
    )
    assert expired is None
    assert exp_source == LOAD_SOURCE_PROFILE


async def test_terminal_load_ignores_corrupt_store(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "http://localhost:5000"})
    entry.add_to_hass(hass)

    coordinator = _coordinator(hass, entry)
    await coordinator._terminal_load_store.async_save(
        {
            "source": coordinator._terminal_load_source_signature(),
            "saved_at": datetime(2026, 12, 27, 22, 0, tzinfo=UTC).isoformat(),
            "points": [
                "bad",
                [123, 456],
                ["2026-12-27T22:00:00", 100.0],
                ["2026-12-27T22:00:00+00:00", True],
            ],
        }
    )
    await coordinator.async_load_terminal_load()
    series, _ = coordinator._load_for_terminal(Series.empty())
    assert series is None


async def test_terminal_load_discards_cache_when_load_source_changes(hass: HomeAssistant) -> None:
    """Changing the load sensor or forecast profile invalidates the persisted p_load."""
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    saved = Series([Point(now, 1500.0)])

    entry_a = MockConfigEntry(
        domain=DOMAIN,
        entry_id="shared_entry_id",
        data={"url": "http://localhost:5000"},
        options={
            CONF_LOAD: {
                CONF_PROFILE: "house_load_sensor",
                CONF_PROFILE_OPTIONS: {"entity_id": "sensor.load_a"},
            }
        },
    )
    entry_a.add_to_hass(hass)
    writer = _coordinator(hass, entry_a)
    await writer._save_terminal_load(saved, now)

    entry_b = MockConfigEntry(
        domain=DOMAIN,
        entry_id="shared_entry_id",
        data={"url": "http://localhost:5000"},
        options={
            CONF_LOAD: {
                CONF_PROFILE: "house_load_sensor",
                CONF_PROFILE_OPTIONS: {"entity_id": "sensor.load_b"},
            }
        },
    )
    reader = _coordinator(hass, entry_b)
    await reader.async_load_terminal_load()

    series, source = reader._load_for_terminal(Series.empty(), now)
    assert series is None
    assert source == LOAD_SOURCE_PROFILE
