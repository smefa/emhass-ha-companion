"""Tests for the Requested switch's restore-across-restart contract.

``requested_at`` surviving a restart is well covered elsewhere; what is not is
``request_runtime`` -- the progress made towards ``operating_hours`` since that
anchor. Losing it on restart makes an already-progressed (or even
already-satisfied) on-demand request look freshly armed again, with its
original, now stale, deadline -- the "deferrable not updating run time"
symptom.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from homeassistant.util import dt as dt_util

from custom_components.emhass_companion.const import COMPLETION_NEVER_STARTED
from custom_components.emhass_companion.deferrable import DeferrableRuntime
from custom_components.emhass_companion.switch import _requested_attrs, _restore_requested

T0 = datetime(2026, 8, 1, 10, 56, 22, tzinfo=UTC)


def _requested_attrs_at(load: DeferrableRuntime, now: datetime) -> dict:
    """_requested_attrs reads the clock; freeze it so the span is exact."""
    with patch.object(dt_util, "utcnow", return_value=now):
        return _requested_attrs(load)


def _load(**overrides) -> DeferrableRuntime:
    defaults = {
        "subentry_id": "dishwasher",
        "name": "Dishwasher",
        "nominal_power_w": 1101.0,
        "operating_hours": 1.0,
    }
    return DeferrableRuntime(**{**defaults, **overrides})


def test_requested_attrs_expose_the_runtime_made_so_far():
    load = _load()
    load.request(T0)
    load.request_runtime = timedelta(minutes=40)
    attrs = _requested_attrs(load)
    assert attrs["request_runtime_seconds"] == 2400.0


def test_restore_recovers_progress_made_before_a_restart():
    """The scenario this was added for.

    A load requested at T0 runs its full 1 h target, then Home Assistant
    restarts before the next refresh gets a chance to auto-disarm it. Restore
    must bring back not just *when* it was requested but *how much of it was
    already done*, or the load looks freshly armed against its original,
    now long-past, deadline forever.
    """
    before_restart = _load()
    before_restart.request(T0)
    before_restart.request_runtime = timedelta(hours=1)  # target fully met
    attrs = _requested_attrs(before_restart)

    # A fresh instance, as if re-created after restart: set_fn has already run
    # (arming a brand new, zero-progress request anchored at "now"), and
    # restore_fn is applied on top, exactly as LoadSwitch.async_added_to_hass
    # does it.
    after_restart = _load()
    after_restart.request(datetime(2026, 8, 1, 18, 0, tzinfo=UTC))
    _restore_requested(after_restart, attrs)

    assert after_restart.requested_at == T0
    assert after_restart.request_runtime == timedelta(hours=1)


def test_restore_leaves_a_fresh_request_alone_when_nothing_was_done_yet():
    load = _load()
    load.request(T0)
    attrs = _requested_attrs(load)
    assert attrs["request_runtime_seconds"] == 0.0

    restored = _load()
    restored.request(T0)
    _restore_requested(restored, attrs)
    assert restored.request_runtime == timedelta()


def test_restore_ignores_a_missing_runtime_attribute():
    """A request restored from before this attribute existed must not crash,
    and must not fabricate progress that was never recorded."""
    load = _load()
    load.request(T0)
    _restore_requested(load, {"requested_at": T0.isoformat()})
    assert load.request_runtime == timedelta()


def test_the_commanded_clock_survives_a_restart():
    """The clock a run is judged on, so losing it restarts the judgement."""
    before_restart = _load()
    before_restart.request(T0)
    before_restart.observe_command(True, T0)
    attrs = _requested_attrs_at(before_restart, T0 + timedelta(minutes=50))

    after_restart = _load()
    after_restart.request(T0 + timedelta(hours=8))
    _restore_requested(after_restart, attrs)

    assert after_restart.command_runtime == timedelta(minutes=50)


def test_an_open_command_span_is_not_rolled_back_by_a_restart():
    """request_runtime only banks closed spans; the commanded clock has to
    include the one still running, or every restart forgets the current block."""
    load = _load()
    load.request(T0)
    load.observe_command(True, T0)
    attrs = _requested_attrs_at(load, T0 + timedelta(minutes=20))
    assert attrs["command_runtime_seconds"] == 1200.0


def test_a_part_served_idle_window_survives_a_restart():
    """An appliance that finished a minute before a restart has already served
    most of its window; making it serve a fresh one is how a run that is
    plainly over stays armed for another quarter hour after every restart."""
    before_restart = _load(power_sensor="sensor.dishwasher_power")
    before_restart.request(T0)
    before_restart.observe_command(True, T0)
    before_restart.observe_power(1900, T0)
    before_restart.observe_power(0, T0 + timedelta(minutes=40))
    attrs = _requested_attrs(before_restart)

    after_restart = _load(power_sensor="sensor.dishwasher_power")
    after_restart.request(T0)
    _restore_requested(after_restart, attrs)

    assert after_restart.idle_since == T0 + timedelta(minutes=40)
    assert after_restart.seen_running is True


def test_readings_before_the_first_command_do_not_discard_the_restored_window():
    """Between a restart and the first executor apply nothing is known about
    what is being commanded -- which must not read as "not commanded"."""
    load = _load(power_sensor="sensor.dishwasher_power")
    load.request(T0)
    _restore_requested(
        load,
        {
            "requested_at": T0.isoformat(),
            "seen_running": True,
            "idle_since": (T0 + timedelta(minutes=40)).isoformat(),
        },
    )
    load.observe_power(0, T0 + timedelta(minutes=41))

    assert load.idle_since == T0 + timedelta(minutes=40)


def test_how_the_last_run_ended_outlives_the_run():
    """cancel() clears the request; "why did it stop" is asked afterwards."""
    load = _load()
    load.request(T0)
    load.cancel(COMPLETION_NEVER_STARTED, T0 + timedelta(hours=1))
    attrs = _requested_attrs(load)
    assert attrs["last_completion_reason"] == COMPLETION_NEVER_STARTED

    restored = _load()
    _restore_requested(restored, attrs)
    assert restored.last_completion_reason == COMPLETION_NEVER_STARTED
    assert restored.last_completion_at == T0 + timedelta(hours=1)


def _switch(load: DeferrableRuntime, key: str):
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.emhass_companion.switch import (
        LOAD_SWITCHES,
        LoadSwitch,
    )

    description = next(d for d in LOAD_SWITCHES if d.key == key)
    coordinator = MagicMock()
    coordinator.async_request_settings_refresh = AsyncMock()
    switch = LoadSwitch.__new__(LoadSwitch)
    switch.coordinator = coordinator
    switch.load = load
    switch.entity_description = description
    return switch, coordinator


async def test_repeated_turn_on_keeps_a_running_request_untouched():
    load = _load()
    load.request(T0)
    load.request_runtime = timedelta(minutes=30)
    load.seen_running = True
    switch, coordinator = _switch(load, "requested")

    await switch.async_turn_on()

    assert load.requested_at == T0
    assert load.request_runtime == timedelta(minutes=30)
    assert load.seen_running
    coordinator.async_request_settings_refresh.assert_not_awaited()


def test_restore_bridges_mid_program_across_restart_dip():
    """An unbroken metered on-demand load restarting during a low-power phase
    dip stays mid_program through the first solve and subsequent commanded
    solves until its idle window expires or it is commanded off."""
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    before = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
        operating_hours=1.5,
    )
    before.request(T0)
    before.observe_command(True, T0)
    before.observe_power(2200, T0)
    before.observe_power(5, T0 + timedelta(minutes=75))
    attrs = _requested_attrs_at(before, T0 + timedelta(minutes=76))

    after = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
        operating_hours=1.5,
    )
    after.request(T0 + timedelta(minutes=77))
    _restore_requested(after, attrs)
    after.observe_power(5, T0 + timedelta(minutes=77))

    # Before the first executor apply (commands_seen is False).
    assert after.mid_program(T0 + timedelta(minutes=77), 15) is True
    assert after.to_load(T0 + timedelta(minutes=77), 15).current_state is True

    # After the first executor apply keeps it on while still in the dip.
    after.observe_command(True, T0 + timedelta(minutes=78))
    assert after.mid_program(T0 + timedelta(minutes=80), 15) is True

    # Once the restored idle window expires, mid_program ends.
    assert after.mid_program(T0 + timedelta(minutes=90), 15) is False


def test_restore_bridges_mid_program_when_drawing_between_idle_and_running():
    """Between idle_threshold_w and running_threshold_w (e.g. 21 W drying),
    running_since is empty after restart, so mid_program holds current_state."""
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    before = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
        operating_hours=1.5,
    )
    before.request(T0)
    before.observe_command(True, T0)
    before.observe_power(2200, T0)
    before.observe_power(21, T0 + timedelta(minutes=75))
    attrs = _requested_attrs_at(before, T0 + timedelta(minutes=76))

    after = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
        operating_hours=1.5,
    )
    after.request(T0 + timedelta(minutes=77))
    _restore_requested(after, attrs)
    after.observe_power(21, T0 + timedelta(minutes=77))

    assert after.is_running is False
    assert after.mid_program(T0 + timedelta(minutes=77), 15) is True
    assert after.to_load(T0 + timedelta(minutes=77), 15).current_state is True


def test_restore_does_not_bridge_mid_program_without_prior_commanded_run():
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    load = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
    )
    load.request(T0)
    _restore_requested(
        load,
        {
            "requested_at": T0.isoformat(),
            "seen_running": True,
            "command_runtime_seconds": 0.0,
            "commanded": True,
        },
    )
    load.observe_power(5, T0 + timedelta(minutes=5))
    assert load.restored_mid_program is False
    assert load.mid_program(T0 + timedelta(minutes=5), 15) is False


def test_restore_does_not_bridge_mid_program_when_last_command_was_off():
    """Accumulated command_runtime and seen_running survive an off command,
    so a paused load must not be treated as mid_program on restart."""
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    before = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
    )
    before.request(T0)
    before.observe_command(True, T0)
    before.observe_power(2200, T0)
    before.observe_command(False, T0 + timedelta(minutes=30))
    attrs = _requested_attrs_at(before, T0 + timedelta(minutes=35))
    assert attrs["commanded"] is False

    after = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
    )
    after.request(T0 + timedelta(minutes=36))
    _restore_requested(after, attrs)
    after.observe_power(5, T0 + timedelta(minutes=36))

    assert after.restored_mid_program is False
    assert after.mid_program(T0 + timedelta(minutes=36), 15) is False


def test_unavailable_meter_suspends_restored_mid_program():
    """Without a valid live meter reading (at startup or after a dip), the
    restored bridge must suspend instead of holding on stale history."""
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    load = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
    )
    load.request(T0)
    _restore_requested(
        load,
        {
            "requested_at": T0.isoformat(),
            "seen_running": True,
            "command_runtime_seconds": 1800.0,
            "commanded": True,
        },
    )

    # No reading yet, or unavailable at startup -> suspended.
    assert load.mid_program(T0 + timedelta(minutes=31), 15) is False
    load.observe_power(None, T0 + timedelta(minutes=31))
    assert load.mid_program(T0 + timedelta(minutes=31), 15) is False

    # Valid dip reading arrives -> active.
    load.observe_power(5, T0 + timedelta(minutes=32))
    assert load.mid_program(T0 + timedelta(minutes=32), 15) is True

    # Sensor drops offline again -> suspended.
    load.observe_power(None, T0 + timedelta(minutes=33))
    assert load.mid_program(T0 + timedelta(minutes=33), 15) is False


def test_commanding_off_clears_restored_mid_program():
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    load = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
    )
    load.request(T0)
    _restore_requested(
        load,
        {
            "requested_at": T0.isoformat(),
            "seen_running": True,
            "command_runtime_seconds": 1800.0,
            "commanded": True,
        },
    )
    load.observe_power(5, T0 + timedelta(minutes=31))
    assert load.mid_program(T0 + timedelta(minutes=31), 15) is True

    load.observe_command(False, T0 + timedelta(minutes=31))
    assert load.restored_mid_program is False
    assert load.mid_program(T0 + timedelta(minutes=31), 15) is False

    # Re-commanding on later does not resurrect the pre-restart program.
    load.observe_command(True, T0 + timedelta(minutes=32))
    assert load.mid_program(T0 + timedelta(minutes=32), 15) is False


def test_dip_after_startup_running_before_first_command_stays_mid_program():
    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND

    load = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        single_constant=True,
    )
    load.request(T0)
    _restore_requested(
        load,
        {
            "requested_at": T0.isoformat(),
            "seen_running": True,
            "command_runtime_seconds": 1800.0,
            "commanded": True,
        },
    )
    # Drawing at startup, then dips before the first executor apply.
    load.observe_power(2000, T0 + timedelta(minutes=31))
    load.observe_power(5, T0 + timedelta(minutes=32))
    assert load.is_running is False
    assert load.mid_program(T0 + timedelta(minutes=32), 15) is True


def test_registry_start_clears_restored_mid_program_when_control_entity_is_off():
    from unittest.mock import MagicMock

    from homeassistant.const import STATE_OFF, STATE_ON

    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND
    from custom_components.emhass_companion.deferrable import DeferrableRegistry

    hass = MagicMock()
    states = {
        "switch.dishwasher": MagicMock(state=STATE_OFF),
        "sensor.dishwasher_power": MagicMock(state="5"),
    }
    hass.states.get.side_effect = states.get

    entry = MagicMock()
    entry.subentries = {}
    registry = DeferrableRegistry(hass, entry)
    load = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        control_entity="switch.dishwasher",
        single_constant=True,
    )
    load.request(T0)
    _restore_requested(
        load,
        {
            "requested_at": T0.isoformat(),
            "seen_running": True,
            "command_runtime_seconds": 1800.0,
            "commanded": True,
        },
    )
    registry._loads[load.subentry_id] = load

    now = T0 + timedelta(minutes=31)
    with (
        patch.object(dt_util, "utcnow", return_value=now),
        patch("custom_components.emhass_companion.deferrable.async_track_state_change_event"),
        patch("custom_components.emhass_companion.deferrable.async_track_time_change"),
    ):
        registry.async_start()

    assert load.restored_mid_program is False
    assert load.mid_program(now, 15) is False

    # Contrast: when the control entity is ON, restored_mid_program is preserved.
    states["switch.dishwasher"] = MagicMock(state=STATE_ON)
    load.restored_mid_program = True
    with (
        patch.object(dt_util, "utcnow", return_value=now),
        patch("custom_components.emhass_companion.deferrable.async_track_state_change_event"),
        patch("custom_components.emhass_companion.deferrable.async_track_time_change"),
    ):
        registry.async_start()

    assert load.restored_mid_program is True
    assert load.mid_program(now, 15) is True


def test_executor_apply_before_first_solve_holds_restored_mid_program():
    """A clock or availability tick before the startup MPC finishes must not
    turn off an unbroken restored run that is still short of its target."""
    from unittest.mock import MagicMock

    from custom_components.emhass_companion.const import RECURRENCE_ON_DEMAND
    from custom_components.emhass_companion.executor import Executor

    load = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        power_sensor="sensor.dishwasher_power",
        control_entity="switch.dishwasher",
        single_constant=True,
        operating_hours=1.5,
    )
    load.request(T0)
    _restore_requested(
        load,
        {
            "requested_at": T0.isoformat(),
            "seen_running": True,
            "command_runtime_seconds": 1800.0,
            "commanded": True,
        },
    )
    now = T0 + timedelta(minutes=31)
    load.observe_power(5, now)

    coordinator = MagicMock()
    coordinator.data = None
    coordinator.config.time_step_minutes = 15
    coordinator.loads.all.return_value = [load]

    hass = MagicMock()
    executor = Executor(hass, coordinator)

    with patch.object(dt_util, "utcnow", return_value=now):
        decisions = executor._decide_loads(use_plan=False)
    assert decisions[load.subentry_id] is True

    # Simulate the executor applying that hold, then a live burst and a second
    # pre-plan tick: still held on.
    load.observe_command(True, now)
    load.observe_power(2200, now + timedelta(minutes=1))
    with patch.object(dt_util, "utcnow", return_value=now + timedelta(minutes=2)):
        decisions = executor._decide_loads(use_plan=False)
    assert decisions[load.subentry_id] is True

    # Explicit disable still turns it off.
    load.enabled = False
    with patch.object(dt_util, "utcnow", return_value=now + timedelta(minutes=3)):
        decisions = executor._decide_loads(use_plan=False)
    assert decisions[load.subentry_id] is False


async def test_repeated_turn_off_keeps_the_last_completion():
    load = _load()
    load.last_completion_reason = COMPLETION_NEVER_STARTED
    switch, coordinator = _switch(load, "requested")

    await switch.async_turn_off()

    assert load.last_completion_reason == COMPLETION_NEVER_STARTED
    coordinator.async_request_settings_refresh.assert_not_awaited()


async def test_turn_on_from_off_arms_and_refreshes():
    load = _load()
    switch, coordinator = _switch(load, "requested")

    await switch.async_turn_on()

    assert load.requested
    coordinator.async_request_settings_refresh.assert_awaited_once()


async def test_requested_off_still_cancels_a_pending_sequence():
    load = _load()
    load.sequence_start_pending = True
    switch, _ = _switch(load, "requested")

    await switch.async_turn_off()

    assert not load.sequence_start_pending
