"""Regression tests for EmhassCoordinator's plan-boundary one-shot clock."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.emhass_companion.api import EmhassClient
from custom_components.emhass_companion.binary_sensor import (
    EmhassPlanStaleBinarySensor,
    LoadShouldRunBinarySensor,
)
from custom_components.emhass_companion.const import (
    CONF_MPC_INTERVAL,
    CONF_NOMINAL_POWER,
    CONF_TIME_STEP,
    DOMAIN,
    LOAD_MODE_AUTO,
    SUBENTRY_TYPE_DEFERRABLE,
)
from custom_components.emhass_companion.coordinator import EmhassCoordinator, EmhassData
from custom_components.emhass_companion.deferrable import DeferrableRegistry
from custom_components.emhass_companion.models import Plan
from custom_components.emhass_companion.sensor import (
    LoadNextStartSensor,
    LoadScheduledPowerSensor,
)


def _plan_from_rows(generated_at: datetime, rows: list[tuple[datetime, float]]) -> Plan:
    plan = Plan.from_response(
        {
            "status": "ok",
            "generated_at": generated_at.isoformat(),
            "emhass_schema_version": "1.0",
            "plan": [
                {"timestamp": ts.isoformat(), "P_deferrable0": power}
                for ts, power in rows
            ],
        }
    )
    assert plan is not None
    return plan


async def _advance_to(hass: HomeAssistant, freezer, target: datetime) -> None:
    """Move mocked UTC time to ``target`` and fire scheduled HA timers."""
    freezer.move_to(target)
    async_fire_time_changed(hass, target)
    await hass.async_block_till_done()


class _PublishedState:
    """Records what an entity actually pushed via ``async_write_ha_state``."""

    def __init__(self, entity) -> None:
        self.entity = entity
        self.value: object = None
        self.attributes: dict | None = None
        self.writes = 0

    def record(self) -> None:
        self.writes += 1
        self.value = (
            self.entity.is_on
            if hasattr(self.entity, "is_on")
            else self.entity.native_value
        )
        self.attributes = self.entity.extra_state_attributes


async def _attach(hass: HomeAssistant, entity) -> _PublishedState:
    """Attach a CoordinatorEntity so coordinator pushes record its published state."""
    published = _PublishedState(entity)
    entity.hass = hass
    entity.async_write_ha_state = published.record
    await entity.async_added_to_hass()
    published.record()
    return published


@pytest.fixture
def make_coordinator(hass: HomeAssistant):
    """Build a coordinator whose clock is always stopped at teardown."""
    coordinators: list[EmhassCoordinator] = []

    def _build(
        *, time_step_minutes: int = 15, mpc_interval_minutes: int = 15
    ) -> tuple[EmhassCoordinator, str, AsyncMock]:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={"url": "http://localhost:5000"},
            options={
                CONF_TIME_STEP: time_step_minutes,
                CONF_MPC_INTERVAL: mpc_interval_minutes,
            },
            subentries_data=[
                {
                    "subentry_type": SUBENTRY_TYPE_DEFERRABLE,
                    "title": "Electric vehicle",
                    "unique_id": "electric_vehicle",
                    "data": {CONF_NOMINAL_POWER: 8772},
                }
            ],
        )
        entry.add_to_hass(hass)
        loads = DeferrableRegistry(hass, entry)
        loads.sync()
        subentry_id = next(iter(entry.subentries))
        load = loads.get(subentry_id)
        assert load is not None
        load.enabled = True
        load.requested = True
        load.mode = LOAD_MODE_AUTO

        client = AsyncMock(spec=EmhassClient)
        coordinator = EmhassCoordinator(hass, entry, client, loads)
        coordinators.append(coordinator)
        return coordinator, subentry_id, client

    yield _build
    for coordinator in coordinators:
        coordinator.async_stop_clock()


async def test_scheduled_power_updates_at_future_row_zero_without_new_solve(
    hass: HomeAssistant, freezer, make_coordinator
) -> None:
    """Published at 14:44:48 UTC with first row at 14:45:00 UTC -> updates at 14:45:00."""
    t_publish = datetime(2026, 12, 22, 14, 44, 48, tzinfo=UTC)
    t_slot = datetime(2026, 12, 22, 14, 45, 0, tzinfo=UTC)
    t_end = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)
    freezer.move_to(t_publish)

    coordinator, subentry_id, client = make_coordinator(time_step_minutes=15)
    load = coordinator.loads.get(subentry_id)
    assert load is not None
    load_notifications = 0

    def _on_load_notify() -> None:
        nonlocal load_notifications
        load_notifications += 1

    load.add_listener(_on_load_notify)

    sensor = LoadScheduledPowerSensor(coordinator, load)
    published = await _attach(hass, sensor)
    coordinator.async_start_clock()

    plan = _plan_from_rows(t_publish, [(t_slot, 8772.0), (t_end, 0.0)])
    coordinator.async_set_updated_data(
        EmhassData(plan=plan, last_success=t_publish, load_order=[subentry_id])
    )
    assert published.value == 0

    # Still before 14:45:00 -> stays at 0 W.
    await _advance_to(hass, freezer, datetime(2026, 12, 22, 14, 44, 59, tzinfo=UTC))
    assert published.value == 0

    # At 14:45:00 -> transitions to 8772 W with no new solve and no load notification.
    await _advance_to(hass, freezer, t_slot)
    assert published.value == 8772
    assert client.async_optimize.await_count == 0
    assert load_notifications == 0


async def test_should_run_and_next_start_update_at_plan_boundaries(
    hass: HomeAssistant, freezer, make_coordinator
) -> None:
    """Explicit 0 W row before start: should_run toggles on/off and next_start clears at start."""
    t_prev = datetime(2026, 12, 22, 14, 30, 0, tzinfo=UTC)
    t_publish = datetime(2026, 12, 22, 14, 44, 48, tzinfo=UTC)
    t_start = datetime(2026, 12, 22, 14, 45, 0, tzinfo=UTC)
    t_stop = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)
    freezer.move_to(t_publish)

    coordinator, subentry_id, _ = make_coordinator(time_step_minutes=15)
    load = coordinator.loads.get(subentry_id)
    assert load is not None

    should_run = await _attach(hass, LoadShouldRunBinarySensor(coordinator, load))
    next_start = await _attach(hass, LoadNextStartSensor(coordinator, load))
    coordinator.async_start_clock()

    plan = _plan_from_rows(t_publish, [(t_prev, 0.0), (t_start, 8772.0), (t_stop, 0.0)])
    coordinator.async_set_updated_data(
        EmhassData(plan=plan, last_success=t_publish, load_order=[subentry_id])
    )

    assert should_run.value is False
    assert next_start.value == t_start

    # Start boundary: should_run turns on and next_start clears elapsed start.
    await _advance_to(hass, freezer, t_start)
    assert should_run.value is True
    assert next_start.value is None
    assert next_start.attributes == {"reason": "not_scheduled"}

    # Stop boundary: should_run turns back off.
    await _advance_to(hass, freezer, t_stop)
    assert should_run.value is False


async def test_replacing_plan_cancels_old_boundary_on_both_publish_paths(
    hass: HomeAssistant, freezer, make_coordinator
) -> None:
    """Replacing the plan cancels the old timer via both async_set_updated_data and async_refresh."""
    t0 = datetime(2026, 12, 22, 14, 40, 0, tzinfo=UTC)
    t_old = datetime(2026, 12, 22, 14, 45, 0, tzinfo=UTC)
    t_new_a = datetime(2026, 12, 22, 14, 50, 0, tzinfo=UTC)
    t_new_b = datetime(2026, 12, 22, 14, 52, 0, tzinfo=UTC)
    freezer.move_to(t0)

    coordinator, subentry_id, _ = make_coordinator(time_step_minutes=15)
    ticks: list[datetime] = []
    coordinator.async_start_clock()

    # Path 1: async_set_updated_data replaces t_old with t_new_a.
    plan_a = _plan_from_rows(t0, [(t_old, 8772.0)])
    coordinator.async_set_updated_data(
        EmhassData(plan=plan_a, last_success=t0, load_order=[subentry_id])
    )
    plan_b = _plan_from_rows(t0, [(t_new_a, 8772.0)])
    coordinator.async_set_updated_data(
        EmhassData(plan=plan_b, last_success=t0, load_order=[subentry_id])
    )

    unsub = coordinator.async_add_listener(lambda: ticks.append(dt_util.utcnow()))
    try:
        # Old boundary must not fire.
        await _advance_to(hass, freezer, t_old)
        assert ticks == []

        # Path 2: async_refresh (_async_update_data return) replaces t_new_a with t_new_b.
        plan_c = _plan_from_rows(t_old, [(t_new_b, 8772.0)])
        with patch.object(
            coordinator,
            "_async_update_data",
            new=AsyncMock(
                return_value=EmhassData(
                    plan=plan_c, last_success=t_old, load_order=[subentry_id]
                )
            ),
        ):
            await coordinator.async_refresh()
        ticks.clear()

        # Replaced boundary t_new_a must not fire; t_new_b must fire.
        await _advance_to(hass, freezer, t_new_a)
        assert ticks == []

        await _advance_to(hass, freezer, t_new_b)
        assert ticks == [t_new_b]
    finally:
        unsub()


async def test_maintenance_tick_runs_without_future_plan_rows(
    hass: HomeAssistant, freezer, make_coordinator
) -> None:
    """Without a plan (or with no upcoming rows), listeners still tick every time_step_minutes."""
    t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)
    freezer.move_to(t0)

    coordinator, _, _ = make_coordinator(time_step_minutes=15)
    coordinator.async_start_clock()
    ticks: list[datetime] = []
    unsub = coordinator.async_add_listener(lambda: ticks.append(dt_util.utcnow()))
    try:
        await _advance_to(hass, freezer, t0 + timedelta(minutes=14, seconds=59))
        assert ticks == []

        await _advance_to(hass, freezer, t0 + timedelta(minutes=15))
        assert ticks == [t0 + timedelta(minutes=15)]

        await _advance_to(hass, freezer, t0 + timedelta(minutes=30))
        assert ticks == [t0 + timedelta(minutes=15), t0 + timedelta(minutes=30)]
    finally:
        unsub()


async def test_stale_deadline_fires_between_plan_rows(
    hass: HomeAssistant, freezer, make_coordinator
) -> None:
    """A plan going stale between row timestamps flips plan_stale at the exact cutoff."""
    t_publish = datetime(2026, 12, 22, 14, 44, 48, tzinfo=UTC)
    freezer.move_to(t_publish)

    coordinator, subentry_id, _ = make_coordinator(
        time_step_minutes=15, mpc_interval_minutes=7
    )
    t_stale = t_publish + coordinator.config.stale_after
    t_row0 = datetime(2026, 12, 22, 14, 45, 0, tzinfo=UTC)
    rows = [(t_row0 + timedelta(minutes=15 * i), 0.0) for i in range(6)]
    row_before_stale = max(ts for ts, _ in rows if ts < t_stale)
    row_after_stale = min(ts for ts, _ in rows if ts > t_stale)
    assert row_before_stale < t_stale < row_after_stale

    stale_sensor = await _attach(hass, EmhassPlanStaleBinarySensor(coordinator))
    coordinator.async_start_clock()

    plan = _plan_from_rows(t_publish, rows)
    coordinator.async_set_updated_data(
        EmhassData(plan=plan, last_success=t_publish, load_order=[subentry_id])
    )
    assert stale_sensor.value is False

    await _advance_to(hass, freezer, row_before_stale)
    assert stale_sensor.value is False

    # Exact stale cutoff between plan rows wakes the clock and flips plan_stale on.
    await _advance_to(hass, freezer, t_stale)
    assert stale_sensor.value is True


async def test_plan_publication_does_not_postpone_maintenance_on_sparse_plan(
    hass: HomeAssistant, freezer, make_coordinator
) -> None:
    """Publishing a sparse plan mid-interval still runs maintenance at the original deadline."""
    t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)
    t_pub = datetime(2026, 12, 22, 14, 10, 0, tzinfo=UTC)
    t_maint = datetime(2026, 12, 22, 14, 15, 0, tzinfo=UTC)
    t_sparse = datetime(2026, 12, 22, 14, 45, 0, tzinfo=UTC)
    freezer.move_to(t0)

    coordinator, subentry_id, _ = make_coordinator(time_step_minutes=15)
    coordinator.async_start_clock()

    # Publish a sparse plan 10 minutes later; maintenance must still fire at 14:15, not 14:25.
    freezer.move_to(t_pub)
    plan = _plan_from_rows(t_pub, [(t_sparse, 0.0)])
    coordinator.async_set_updated_data(
        EmhassData(plan=plan, last_success=t_pub, load_order=[subentry_id])
    )

    ticks: list[datetime] = []
    unsub = coordinator.async_add_listener(lambda: ticks.append(dt_util.utcnow()))
    try:
        await _advance_to(hass, freezer, t_maint)
        assert ticks == [t_maint]
    finally:
        unsub()


async def test_stop_clock_and_shutdown_cancel_pending_timer(
    hass: HomeAssistant, freezer, make_coordinator
) -> None:
    """Stopping the clock cancels the pending one-shot so no further ticks fire."""
    t0 = datetime(2026, 12, 22, 14, 44, 48, tzinfo=UTC)
    t_slot = datetime(2026, 12, 22, 14, 45, 0, tzinfo=UTC)
    freezer.move_to(t0)

    coordinator, subentry_id, _ = make_coordinator(time_step_minutes=15)
    coordinator.async_start_clock()
    plan = _plan_from_rows(t0, [(t_slot, 8772.0)])
    coordinator.async_set_updated_data(
        EmhassData(plan=plan, last_success=t0, load_order=[subentry_id])
    )

    ticks = MagicMock()
    unsub = coordinator.async_add_listener(ticks)
    try:
        await coordinator.async_shutdown()
        await _advance_to(hass, freezer, t_slot)
        ticks.assert_not_called()
    finally:
        unsub()
