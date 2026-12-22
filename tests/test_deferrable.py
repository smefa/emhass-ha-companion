"""Tests for deferrable load live state.

The runtime accumulator and the mode override are the two places where a
mistake produces a load that quietly never runs, or one that runs twice as
long as it should.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

from homeassistant.core import State
import pytest

from custom_components.emhass_companion.const import (
    COMPLETION_CANCELLED,
    COMPLETION_COMPLETED,
    COMPLETION_CUT_SHORT,
    COMPLETION_FINISHED_EARLY,
    COMPLETION_NEVER_STARTED,
    LOAD_MODE_AUTO,
    LOAD_MODE_FORCE_ON,
    LOAD_TYPE_THERMAL,
    RECURRENCE_DAILY,
    RECURRENCE_ON_DEMAND,
    RECURRENCE_SURPLUS,
)
from custom_components.emhass_companion.deferrable import (
    BatteryLockout,
    DeferrableRegistry,
    DeferrableRuntime,
    resolve_should_run,
)
from custom_components.emhass_companion.models import Plan, PlanRow
from custom_components.emhass_companion.surplus import SurplusBudget

T0 = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)


def _load(**overrides) -> DeferrableRuntime:
    defaults = {
        "subentry_id": "abc",
        "name": "Dishwasher",
        "nominal_power_w": 2000.0,
        "operating_hours": 2.0,
    }
    return DeferrableRuntime(**{**defaults, **overrides})


# --- running detection -------------------------------------------------------


def test_running_threshold_is_a_fraction_of_nominal():
    assert _load(nominal_power_w=2000).running_threshold_w == 200


def test_running_threshold_has_a_floor():
    """A tiny nominal power must not make standby draw look like operation."""
    assert _load(nominal_power_w=50).running_threshold_w == 10


def test_power_above_threshold_starts_the_clock():
    load = _load()
    load.observe_power(1900, T0)
    assert load.is_running


def test_power_below_threshold_does_not():
    load = _load()
    load.observe_power(5, T0)
    assert not load.is_running


# --- runtime accumulation ----------------------------------------------------


def test_runtime_accumulates_across_runs():
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=45))
    assert load.elapsed_today(T0 + timedelta(hours=2)) == timedelta(minutes=45)

    load.observe_power(1900, T0 + timedelta(hours=2))
    load.observe_power(0, T0 + timedelta(hours=2, minutes=15))
    assert load.elapsed_today(T0 + timedelta(hours=3)) == timedelta(minutes=60)


def test_elapsed_includes_an_in_progress_run():
    load = _load()
    load.observe_power(1900, T0)
    assert load.elapsed_today(T0 + timedelta(minutes=20)) == timedelta(minutes=20)


def test_repeated_on_readings_do_not_restart_the_clock():
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(1950, T0 + timedelta(minutes=10))
    load.observe_power(1800, T0 + timedelta(minutes=20))
    assert load.elapsed_today(T0 + timedelta(minutes=30)) == timedelta(minutes=30)


def test_unavailable_sensor_stops_counting():
    """An unbounded open interval would otherwise inflate runtime forever."""
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(None, T0 + timedelta(minutes=10))
    assert not load.is_running
    assert load.elapsed_today(T0 + timedelta(hours=5)) == timedelta(minutes=10)


def test_midnight_reset_clears_the_counter():
    """EMHASS has no day boundary for completed timesteps; we supply one."""
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(hours=3))
    assert load.elapsed_today(T0 + timedelta(hours=4)) == timedelta(hours=3)

    load.reset_day(T0 + timedelta(hours=14))
    assert load.elapsed_today(T0 + timedelta(hours=15)) == timedelta()


def test_completed_timesteps_floors_to_whole_steps():
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=75))

    now = T0 + timedelta(hours=2)
    assert load.completed_timesteps(now, 30) == 2
    assert load.completed_timesteps(now, 15) == 5


def test_completed_timesteps_never_goes_negative():
    """A transition stamped a moment after the ``now`` a payload is built
    against -- the load switched on while the run was being assembled. Floor
    division would answer -1, which EMHASS 0.18 rejects outright."""
    load = _load()
    load.observe_power(1900, T0 + timedelta(milliseconds=300))

    assert load.completed_timesteps(T0, 15) == 0


# --- continuous on/off streaks (minimum on/off time) -------------------------


def test_continuous_on_timesteps_counts_from_running_since():
    load = _load()
    load.observe_power(1900, T0)
    now = T0 + timedelta(minutes=75)
    assert load.continuous_on_timesteps(now, 30) == 2
    assert load.continuous_on_timesteps(now, 15) == 5


def test_continuous_on_timesteps_is_zero_when_not_running():
    load = _load()
    assert load.continuous_on_timesteps(T0, 30) == 0


def test_continuous_off_timesteps_counts_from_off_since():
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=10))
    now = T0 + timedelta(minutes=10) + timedelta(minutes=75)
    assert load.continuous_off_timesteps(now, 30) == 2


def test_continuous_off_timesteps_is_zero_before_any_transition_is_observed():
    """No off_since yet -- the same conservative fallback runtime_today uses,
    rather than assuming the load has been off since the dawn of time."""
    load = _load()
    assert load.continuous_off_timesteps(T0, 30) == 0


def test_continuous_streaks_never_go_negative():
    """Both streaks are stamped from Home Assistant state changes, so either can
    land just after the ``now`` a payload is built against; -1 fails the whole
    optimisation in EMHASS 0.18, not just this load."""
    load = _load()
    load.observe_power(1900, T0 + timedelta(milliseconds=300))
    assert load.continuous_on_timesteps(T0, 15) == 0

    load.observe_power(0, T0 + timedelta(milliseconds=600))
    assert load.continuous_off_timesteps(T0, 15) == 0


def test_switching_on_clears_the_off_streak():
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=10))
    load.observe_power(1900, T0 + timedelta(minutes=20))
    assert load.continuous_off_timesteps(T0 + timedelta(minutes=30), 30) == 0
    assert load.continuous_on_timesteps(T0 + timedelta(minutes=30), 30) == 0


def test_switching_off_clears_the_on_streak():
    load = _load()
    load.observe_power(1900, T0)
    assert load.continuous_on_timesteps(T0 + timedelta(minutes=30), 30) == 1
    load.observe_power(0, T0 + timedelta(minutes=30))
    assert load.continuous_on_timesteps(T0 + timedelta(minutes=45), 30) == 0


# --- what tells a load it is running -----------------------------------------


def test_a_power_sensor_is_preferred_as_the_running_source():
    load = _load(power_sensor="sensor.dishwasher_power", control_entity="switch.dishwasher")
    assert load.running_source == "sensor.dishwasher_power"


def test_the_control_entity_is_the_running_source_without_a_meter():
    """EMHASS remembers nothing between runs, so *something* has to tell it the
    load already ran today. A metered load is ideal, but a load the executor
    switches on is a perfectly good signal -- and one the user already gave us."""
    load = _load(control_entity="switch.dishwasher")
    assert load.running_source == "switch.dishwasher"


def test_a_load_with_nothing_to_observe_has_no_running_source():
    assert _load().running_source is None


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("1900", 1900.0),
        ("0", 0.0),
        # An on/off source reads as the full nominal power, clearing
        # running_threshold_w by construction rather than by luck.
        ("on", 2000.0),
        ("off", 0.0),
        ("unavailable", None),
        ("unknown", None),
        ("", None),
        ("not a number", None),
    ],
)
def test_running_source_states_are_read_as_power(state, expected):
    load = _load(nominal_power_w=2000)
    assert load.state_to_power(State("switch.dishwasher", state)) == expected


def test_a_missing_running_source_state_is_no_reading():
    assert _load().state_to_power(None) is None


@pytest.mark.parametrize(
    ("raw", "unit", "expected_w"),
    [
        (1900, "W", 1900.0),
        (1.9, "kW", 1900.0),
        (0.0019, "MW", 1900.0),
        (1900000, "mW", 1900.0),
    ],
)
def test_a_power_sensor_in_another_unit_is_converted_to_watts(raw, unit, expected_w):
    """nominal_power_w and running_threshold_w are both watts -- a sensor
    reporting kW read without conversion would be 1000x too small, and the
    load would look permanently idle no matter how much power it draws."""
    load = _load(nominal_power_w=2000)
    state = State("sensor.dishwasher_power", str(raw), {"unit_of_measurement": unit})
    assert load.state_to_power(state) == pytest.approx(expected_w)


def test_a_power_sensor_with_no_unit_is_read_as_watts():
    load = _load(nominal_power_w=2000)
    state = State("sensor.dishwasher_power", "1900")
    assert load.state_to_power(state) == 1900.0


def test_an_unrecognised_unit_falls_back_to_the_raw_number():
    """A non-power unit on a power_sensor entity is a misconfiguration outside
    this integration's control -- using the raw number beats discarding the
    reading entirely."""
    load = _load(nominal_power_w=2000)
    state = State("sensor.dishwasher_power", "1900", {"unit_of_measurement": "bogus"})
    assert load.state_to_power(state) == 1900.0


def test_an_on_off_source_accumulates_runtime():
    load = _load(control_entity="switch.dishwasher")
    load.observe(State("switch.dishwasher", "on"), T0)
    load.observe(State("switch.dishwasher", "off"), T0 + timedelta(hours=1))

    assert load.elapsed_today(T0 + timedelta(hours=2)) == timedelta(hours=1)
    assert load.completed_timesteps(T0 + timedelta(hours=2), 30) == 2


# --- projection into the payload ---------------------------------------------


def test_time_window_is_omitted_when_the_switch_is_off():
    """The window switch, not a magic time value, decides whether it applies."""
    load = _load(use_time_window=False, earliest_start=time(22, 0), latest_end=time(6, 0))
    projected = load.to_load(T0, 30)
    assert projected.earliest_start is None
    assert projected.latest_end is None


def test_time_window_is_passed_when_the_switch_is_on():
    load = _load(use_time_window=True, earliest_start=time(22, 0), latest_end=time(6, 0))
    projected = load.to_load(T0, 30)
    assert projected.earliest_start == time(22, 0)
    assert projected.latest_end == time(6, 0)


def test_a_running_load_reports_its_state_but_not_its_power():
    """The state credits the startup; the power would pin the timestep.

    EMHASS reads def_current_power as an equality on timestep 0, so reporting an
    observed run there latches the load on: pinned this solve, therefore still
    running at the next, therefore pinned again, with price never getting a
    vote. Only a run this integration is commanding may go in that field, and
    an appliance that started on its own is not one.
    """
    load = _load()
    load.observe_power(1900, T0)

    projected = load.to_load(T0 + timedelta(minutes=10), 30)
    assert projected.current_state is True
    assert projected.current_power_w == 0.0


def test_a_timestep_the_plan_already_asked_for_is_pinned():
    """The optimiser placed this step itself, a cycle ago, at an index it was
    free to choose -- honouring it is what stops a block being re-litigated
    every 15 minutes. It cannot feed itself: the flag is only ever set from the
    previous plan, never from the pin it produces."""
    load = _load(plan_scheduled_now=True, plan_power_now_w=2000.0)
    load.observe_power(1900, T0)

    assert load.to_load(T0 + timedelta(minutes=10), 30).current_power_w == 2000.0


def test_a_planned_timestep_is_pinned_at_the_planned_power_not_nominal():
    """A modulating car planned at its 1400 W minimum must not be pinned at
    its 10 kW nominal: that demanded more than the live grid limit allowed at
    timestep 0 and made the whole problem infeasible."""
    load = _load(
        nominal_power_w=10000.0,
        minimum_power_w=1400.0,
        semi_continuous=False,
        plan_scheduled_now=True,
        plan_power_now_w=1400.0,
    )

    assert load.to_load(T0, 15).current_power_w == 1400.0


def test_an_idle_load_reports_no_current_power():
    projected = _load().to_load(T0, 30)
    assert projected.current_state is False
    assert projected.current_power_w == 0.0


def test_force_on_tells_emhass_the_load_is_on():
    projected = _load(mode=LOAD_MODE_FORCE_ON).to_load(T0, 30)
    assert projected.current_state is True


def test_force_on_pins_the_timestep_it_is_commanding():
    """The one run EMHASS must plan around rather than reconsider.

    The executor holds a forced load on whatever the plan says, so the rest of
    the horizon has to be solved knowing that timestep is already spent.
    """
    projected = _load(mode=LOAD_MODE_FORCE_ON).to_load(T0, 30)
    assert projected.current_power_w == 2000.0


def test_an_observed_run_does_not_force_the_min_on_remainder():
    """The other door into EMHASS's timestep-0 force, and the same argument.

    EMHASS pins max(0, def_minimum_on_time - def_current_on_timesteps) steps ON
    from t=0 and widens the window mask to fit them, so a truthful "just
    started" streak on a run nobody commanded turns a car that plugged itself
    in into a scheduled block at whatever the spot price happens to be.
    Reporting the minimum as already served leaves the remainder at zero.
    """
    load = _load(minimum_on_time_minutes=60)
    load.observe_power(1900, T0)

    projected = load.to_load(T0 + timedelta(minutes=10), 30)
    assert projected.current_state is True
    assert projected.current_on_timesteps >= projected.minimum_on_time_minutes / 30


def test_a_commanded_run_reports_its_real_on_time_streak():
    """The remainder is dwell-time protection for a block we chose, and has to
    keep working: only an *observed* run is refused."""
    load = _load(minimum_on_time_minutes=60, plan_scheduled_now=True)
    load.observe_power(1900, T0)

    assert load.to_load(T0 + timedelta(minutes=10), 30).current_on_timesteps == 0


def test_force_on_reports_its_real_on_time_streak():
    load = _load(minimum_on_time_minutes=60, mode=LOAD_MODE_FORCE_ON)
    load.observe_power(1900, T0)

    assert load.to_load(T0 + timedelta(minutes=10), 30).current_on_timesteps == 0


def test_a_long_observed_run_still_reports_the_longer_streak():
    """The clamp is a floor, not a replacement: a genuine streak past the
    minimum is still the truth EMHASS should have."""
    load = _load(minimum_on_time_minutes=30)
    load.observe_power(1900, T0)

    assert load.to_load(T0 + timedelta(hours=2), 30).current_on_timesteps == 4


def test_completed_timesteps_reach_the_payload():
    load = _load()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(hours=1))
    projected = load.to_load(T0 + timedelta(hours=2), 30)
    assert projected.completed_timesteps == 2


# --- mode override -----------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "scheduled", "expected"),
    [
        (LOAD_MODE_AUTO, True, True),
        (LOAD_MODE_AUTO, False, False),
        (LOAD_MODE_FORCE_ON, False, True),
        (LOAD_MODE_FORCE_ON, True, True),
    ],
)
def test_mode_overrides_the_schedule(mode, scheduled, expected):
    assert resolve_should_run(mode, scheduled) is expected


def test_mode_does_not_remove_a_load_from_the_optimisation():
    """Force on changes the signal, not what EMHASS is asked to solve.

    Parking a load is the Enabled switch's job. Conflating the two would
    silently change the problem whenever someone paused a load.
    """
    assert _load(mode=LOAD_MODE_FORCE_ON).to_load(T0, 30).wants_to_run is True


def test_force_run_arms_force_on():
    load = _load()
    load.force_run()
    assert load.mode == LOAD_MODE_FORCE_ON


def test_force_run_disarms_once_the_days_hours_are_reached():
    load = _load(operating_hours=1)
    load.force_run()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(hours=1))
    assert load.check_auto_disarm(T0 + timedelta(hours=1)) is True
    assert load.mode == LOAD_MODE_AUTO


def test_force_run_stays_armed_until_the_days_hours_are_reached():
    load = _load(operating_hours=1)
    load.force_run()
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=30))
    assert load.check_auto_disarm(T0 + timedelta(minutes=30)) is False
    assert load.mode == LOAD_MODE_FORCE_ON


def test_force_run_measures_against_the_whole_day_not_a_fresh_window():
    """Unlike a request, a forced run has no anchor of its own.

    Hours already run earlier today count towards disarming it -- pressing
    the button tops up what is left of today's target, it does not grant a
    fresh hour on top.
    """
    load = _load(operating_hours=1)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=45))
    load.force_run()
    assert load.check_auto_disarm(T0 + timedelta(minutes=45)) is False
    load.observe_power(1900, T0 + timedelta(minutes=45))
    load.observe_power(0, T0 + timedelta(hours=1))
    assert load.check_auto_disarm(T0 + timedelta(hours=1)) is True
    assert load.mode == LOAD_MODE_AUTO


# --- on-demand recurrence -----------------------------------------------------


def test_a_daily_load_participates_regardless_of_requested():
    load = _load(recurrence=RECURRENCE_DAILY)
    assert load.participates is True
    load.requested = True
    assert load.participates is True


def test_an_on_demand_load_only_participates_once_requested():
    load = _load(recurrence=RECURRENCE_ON_DEMAND)
    assert load.participates is False
    load.requested = True
    assert load.participates is True


def test_an_unrequested_on_demand_load_asks_for_nothing():
    """It is still described to EMHASS -- parked at zero hours, so that its
    deferrable number does not move -- but it wants no run time."""
    load = _load(recurrence=RECURRENCE_ON_DEMAND)
    assert load.to_load(T0, 30).wants_to_run is False


def test_a_requested_on_demand_load_asks_for_its_hours():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, requested=True)
    assert load.to_load(T0, 30).wants_to_run is True


def test_disabled_wins_over_a_request():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, requested=True, enabled=False)
    assert load.to_load(T0, 30).wants_to_run is False


def test_auto_disarm_is_a_no_op_for_a_daily_load():
    load = _load(recurrence=RECURRENCE_DAILY, requested=True, operating_hours=1)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(hours=1))
    assert load.check_auto_disarm(T0 + timedelta(hours=1)) is False
    assert load.requested is True


def test_auto_disarm_is_a_no_op_when_nothing_is_requested():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, operating_hours=1)
    assert load.check_auto_disarm(T0) is False


def test_auto_disarm_waits_for_the_target_to_be_reached():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, requested=True, operating_hours=1)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=30))
    assert load.check_auto_disarm(T0 + timedelta(minutes=30)) is False
    assert load.requested is True


def test_auto_disarm_clears_the_request_once_the_target_is_reached():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, operating_hours=1)
    load.request(T0)
    load.observe_command(True, T0)
    load.observe_power(1900, T0)
    load.observe_command(False, T0 + timedelta(hours=1))
    assert load.check_auto_disarm(T0 + timedelta(hours=1)) is True
    assert load.requested is False
    assert load.last_completion_reason == COMPLETION_COMPLETED


# --- deadlines ----------------------------------------------------------------


def test_a_daily_load_has_no_deadline_however_run_within_is_set():
    """A duration needs an instant to count from, and a daily load has none.

    "Within 4 h of a fixed 06:00 opening" is just a narrower window, which
    latest_end already expresses -- so run_within is not silently reinterpreted
    into one.
    """
    load = _load(recurrence=RECURRENCE_DAILY, run_within_hours=4)
    load.request(T0)
    assert load.deadline_at is None
    assert load.on_demand is False


def test_a_deadline_is_anchored_at_the_request_not_at_now():
    """The whole reason requested_at exists: a deadline recomputed from "now"
    on every optimisation would slide forward and never arrive."""
    load = _load(recurrence=RECURRENCE_ON_DEMAND, run_within_hours=6)
    load.request(T0)
    assert load.deadline_at == T0 + timedelta(hours=6)
    # An hour later it is still the same instant, not T0 + 7h.
    assert load.deadline_at == T0 + timedelta(hours=6)


def test_run_within_zero_means_no_deadline():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, run_within_hours=0)
    load.request(T0)
    assert load.deadline_at is None


def test_an_unrequested_on_demand_load_has_no_deadline():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, run_within_hours=4)
    assert load.deadline_at is None


def test_the_deadline_reaches_the_payload_snapshot():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, run_within_hours=4)
    load.request(T0)
    assert load.to_load(T0, 30).deadline_at == T0 + timedelta(hours=4)


def test_a_deadline_is_independent_of_the_time_window_switch():
    """The window is standing config, the deadline belongs to one request;
    both may apply, and the payload intersects them."""
    load = _load(recurrence=RECURRENCE_ON_DEMAND, run_within_hours=4)
    load.use_time_window = False
    load.earliest_start, load.latest_end = time(22, 0), time(6, 0)
    load.request(T0)
    snapshot = load.to_load(T0, 30)
    assert snapshot.earliest_start is None
    assert snapshot.deadline_at == T0 + timedelta(hours=4)


def test_strict_time_window_only_applies_when_windowed():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, run_within_hours=2)
    load.strict_time_window = True
    load.use_time_window = False
    load.request(T0)
    assert load.to_load(T0, 30).strict_time_window is False
    load.use_time_window = True
    assert load.to_load(T0, 30).strict_time_window is True


def test_roll_to_next_window_only_for_windowed_on_demand_loads():
    on_demand = _load(recurrence=RECURRENCE_ON_DEMAND)
    on_demand.use_time_window = True
    on_demand.earliest_start, on_demand.latest_end = time(8, 0), time(19, 0)
    on_demand.request(T0)
    assert on_demand.to_load(T0, 15).roll_to_next_window is True

    on_demand.use_time_window = False
    assert on_demand.to_load(T0, 15).roll_to_next_window is False

    on_demand.use_time_window = True
    on_demand.earliest_start = None
    assert on_demand.to_load(T0, 15).roll_to_next_window is False

    daily = _load(recurrence=RECURRENCE_DAILY)
    daily.use_time_window = True
    daily.earliest_start, daily.latest_end = time(8, 0), time(19, 0)
    assert daily.to_load(T0, 15).roll_to_next_window is False


def test_cancelling_clears_the_anchor_as_well_as_the_flag():
    load = _load(recurrence=RECURRENCE_ON_DEMAND, run_within_hours=4)
    load.request(T0)
    load.cancel()
    assert (load.requested, load.requested_at) == (False, None)
    assert load.deadline_at is None


# --- progress against a request rather than the calendar day -------------------


def test_a_request_that_outlives_midnight_is_not_re_run():
    """The bug deadlines would otherwise make ordinary.

    def_current_operating_timesteps comes from the runtime accumulator, and
    reset_day zeroes the per-day one. A request armed at 23:00 would then be
    credited zero completed steps after midnight, and EMHASS would schedule
    the whole target a second time.
    """
    load = _load(recurrence=RECURRENCE_ON_DEMAND, operating_hours=2)
    load.request(T0)
    load.observe_command(True, T0)
    load.observe_power(1900, T0)
    midnight = T0 + timedelta(hours=1)
    load.reset_day(midnight)
    later = midnight + timedelta(hours=1)

    assert load.elapsed_today(later) == timedelta(hours=1)  # day counter restarted
    assert load.elapsed_towards_target(later) == timedelta(hours=2)  # request did not
    assert load.completed_timesteps(later, 30) == 4


def test_the_day_reset_keeps_counting_a_load_that_is_still_running():
    """Closing the open span to bank it against yesterday must not also stop
    the accumulator: a control entity left on may not change state for hours."""
    load = _load()
    load.observe_power(1900, T0)
    load.reset_day(T0 + timedelta(hours=1))
    assert load.is_running is True
    assert load.elapsed_today(T0 + timedelta(hours=2)) == timedelta(hours=1)


def test_the_day_reset_does_not_fake_an_off_streak_for_a_still_running_load():
    """_stop's bookkeeping sets off_since as a side effect of closing the
    open span for yesterday's accounting -- reset_day must undo that, or a
    load that never actually switched off would look like it just did."""
    load = _load()
    load.observe_power(1900, T0)
    load.reset_day(T0 + timedelta(hours=1))
    assert load.continuous_off_timesteps(T0 + timedelta(hours=2), 30) == 0
    assert load.continuous_on_timesteps(T0 + timedelta(hours=2), 30) == 2


def test_a_run_already_under_way_only_counts_from_the_request():
    """The user asked for a fresh run; minutes that predate the request would
    disarm it early."""
    load = _load(recurrence=RECURRENCE_ON_DEMAND, operating_hours=2)
    load.observe_power(1900, T0)
    load.request(T0 + timedelta(hours=3))
    assert load.elapsed_since_request(T0 + timedelta(hours=4)) == timedelta(hours=1)


def test_a_run_that_finished_before_the_request_does_not_count_against_it():
    """The mirror of the case above, and the reason _stop clamps.

    A sourceless load replays its own plan, and after a restart
    plan_assumed_until is cold, so blocks stamped wholly before the request
    are replayed too. Crediting the negative gap would leave request_runtime
    below zero and hold the auto-disarm open past the run it already had.
    """
    load = _load(recurrence=RECURRENCE_ON_DEMAND, operating_hours=2)
    load.request(T0)
    rows = [
        PlanRow(timestamp=T0 - timedelta(minutes=20), deferrables=[2000.0]),
        PlanRow(timestamp=T0 - timedelta(minutes=10), deferrables=[0.0]),
    ]
    load.assume_from_plan(rows, 0, T0 + timedelta(minutes=15))

    assert load.request_runtime == timedelta()
    assert load.elapsed_since_request(T0 + timedelta(minutes=15)) == timedelta()


def test_an_armed_request_with_no_anchor_falls_back_to_the_day():
    """A request restored from before anchors existed. Per-day accounting is
    the behaviour it was armed under, so it still completes."""
    load = _load(recurrence=RECURRENCE_ON_DEMAND, operating_hours=1, requested=True)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(hours=1))
    assert load.check_auto_disarm(T0 + timedelta(hours=1)) is True


# --- what "should run" means when a load is not in the optimisation ------------


def test_an_excluded_load_participates_is_false_so_should_run_is_definite():
    """A disabled load, or an unrequested on-demand one, is not in the plan.

    That is a definite "do not run", not "we do not know" -- the plan is
    perfectly good, this load simply is not in it. See
    LoadShouldRunBinarySensor.
    """
    disabled = _load(enabled=False)
    assert disabled.enabled is False

    unrequested = _load(recurrence=RECURRENCE_ON_DEMAND, requested=False)
    assert unrequested.participates is False

    armed = _load(recurrence=RECURRENCE_ON_DEMAND, requested=True)
    assert armed.participates is True


# --- thermal loads -----------------------------------------------------------


def _thermal(**overrides) -> DeferrableRuntime:
    defaults = {
        "subentry_id": "hp",
        "name": "Heat pump",
        "load_type": LOAD_TYPE_THERMAL,
        "nominal_power_w": 3000.0,
    }
    return DeferrableRuntime(**{**defaults, **overrides})


def test_a_standard_load_projects_no_thermal_config():
    assert _load().to_load(T0, 30).thermal is None


def test_a_thermal_load_projects_its_live_comfort_band():
    """to_load reads the entity-owned values at request time, like every other
    optimiser input -- a dashboard tweak must reach the very next run."""
    load = _thermal()
    load.comfort_temperature = 22.0
    load.setback_temperature = 17.0
    load.max_temperature = 25.0
    load.heating_rate = 4.5
    load.cooling_constant = 0.2
    load.comfort_start = time(7, 0)
    load.comfort_end = time(21, 0)

    thermal = load.to_load(T0, 30, current_temperature=19.5).thermal
    assert thermal is not None
    assert thermal.comfort_temperature == 22.0
    assert thermal.setback_temperature == 17.0
    assert thermal.max_temperature == 25.0
    assert thermal.heating_rate == 4.5
    assert thermal.cooling_constant == 0.2
    assert thermal.comfort_start == time(7, 0)
    assert thermal.comfort_end == time(21, 0)
    assert thermal.current_temperature == 19.5


def test_an_unavailable_room_sensor_projects_no_start_temperature():
    thermal = _thermal().to_load(T0, 30, current_temperature=None).thermal
    assert thermal.current_temperature is None


def test_a_thermal_load_reports_no_completed_timesteps():
    """Completed work is measured against an operating-hours target, which a
    thermal load does not have. Reporting observed runtime anyway would tell
    EMHASS the (nonexistent) target is already partly served."""
    load = _thermal()
    load.observe_power(2900, T0)
    projected = load.to_load(T0 + timedelta(hours=2), 30)
    assert projected.completed_timesteps == 0
    # The observation itself still counts -- the runtime sensor shows it, and
    # current_state stops a spurious startup penalty.
    assert projected.current_state is True


def test_a_thermal_load_participates_every_day():
    """Its demand is the comfort band, which stands by nature."""
    load = _thermal()
    assert load.participates is True
    assert load.on_demand is False


def test_a_disabled_thermal_load_does_not_want_to_run():
    load = _thermal(enabled=False)
    assert load.to_load(T0, 30).wants_to_run is False


# --- surplus loads ------------------------------------------------------------


def _surplus(**overrides) -> DeferrableRuntime:
    """A pool: 800 W, on or off, armed and asking for spare solar."""
    defaults = {
        "name": "Pool",
        "nominal_power_w": 800.0,
        "recurrence": RECURRENCE_SURPLUS,
        "semi_continuous": True,
    }
    load = _load(**{**defaults, **overrides})
    load.request(T0)
    return load


def test_a_surplus_load_is_armed_by_the_same_switch_as_an_on_demand_one():
    load = _surplus()
    assert load.armable
    assert load.participates
    # ...but it is not "on demand": that gates the deadline-shaped settings,
    # which need a target run length to count down against.
    assert not load.on_demand
    assert load.deadline_at is None


def test_an_unarmed_surplus_load_asks_for_nothing():
    load = _load(recurrence=RECURRENCE_SURPLUS)
    assert not load.participates
    assert not load.to_load(T0, 15).wants_to_run


def test_a_surplus_load_sends_its_derived_hours_and_window():
    load = _surplus()
    load.operating_hours = 4.0  # configured, and deliberately ignored
    load.surplus_budget = SurplusBudget(
        hours=1.5, window_start=T0 + timedelta(hours=1), window_end=T0 + timedelta(hours=5)
    )

    projected = load.to_load(T0, 15)
    assert projected.operating_hours == 1.5
    assert projected.start_at == T0 + timedelta(hours=1)
    assert projected.end_at == T0 + timedelta(hours=5)


def test_a_surplus_load_ignores_its_standing_time_window():
    """Its window is the sun's, derived fresh from every plan."""
    load = _surplus(use_time_window=True, earliest_start=time(9, 0), latest_end=time(17, 0))
    load.surplus_budget = SurplusBudget(
        hours=1.0, window_start=T0, window_end=T0 + timedelta(hours=3)
    )

    projected = load.to_load(T0, 15)
    assert projected.earliest_start is None
    assert projected.latest_end is None


def test_a_surplus_load_reports_no_completed_timesteps():
    """Its budget is already "what is left", so subtracting progress again
    double-counts every hour served -- a pool two hours into a four-hour
    surplus would be told it needs two more and has done two, and would stop
    at noon with half the sun ahead of it."""
    load = _surplus()
    load.surplus_budget = SurplusBudget(
        hours=2.0, window_start=T0, window_end=T0 + timedelta(hours=4)
    )
    load.observe_power(800, T0)
    load.observe_power(0, T0 + timedelta(hours=2))

    assert load.elapsed_since_request(T0 + timedelta(hours=2)) == timedelta(hours=2)
    assert load.to_load(T0 + timedelta(hours=2), 15).completed_timesteps == 0


def test_a_surplus_load_with_nothing_to_spare_is_parked():
    """Zero hours *and* a window *and* a running state is the contradiction
    EMHASS answers by declaring the whole problem infeasible."""
    load = _surplus()
    assert load.surplus_budget.is_empty
    assert not load.to_load(T0, 15).wants_to_run


def test_a_surplus_load_stays_armed_after_running():
    """No operating-hours target means nothing for the on-demand rule to
    measure: an uncapped surplus load runs until the switch is turned off."""
    load = _surplus()
    load.observe_power(800, T0)
    load.observe_power(0, T0 + timedelta(hours=8))

    assert not load.check_auto_disarm(T0 + timedelta(hours=8))
    assert load.requested


def test_a_surplus_load_disarms_once_its_energy_cap_is_met():
    load = _surplus(energy_needed_kwh=1.6)  # 2 h at 800 W
    load.observe_power(800, T0)
    load.observe_power(0, T0 + timedelta(hours=2))

    assert load.delivered_energy_wh(T0 + timedelta(hours=2)) == 1600.0
    assert load.remaining_energy_wh(T0 + timedelta(hours=2)) == 0
    assert load.check_auto_disarm(T0 + timedelta(hours=2))
    assert not load.requested


def test_an_uncapped_surplus_load_has_no_remaining_energy_to_report():
    assert _surplus().remaining_energy_wh(T0) is None


def test_the_run_floor_follows_the_power_model():
    """A load that can only be on or off cannot use a timestep offering less
    than its nominal power; one that may modulate can go down to its floor."""
    assert _surplus(semi_continuous=True).surplus_run_floor_w == 800.0
    assert _surplus(semi_continuous=False, minimum_power_w=250.0).surplus_run_floor_w == 250.0


# --- how a run ends -----------------------------------------------------------
#
# The clock an on-demand run is judged on is commanded time, not measured time.
# ``_metered`` gives the load a power sensor, which is what separates "the
# appliance finished" from "the appliance was never switched on" -- and is the
# only reason any of the endings below other than COMPLETED can be reached.

STEP = 15


def _metered(**overrides) -> DeferrableRuntime:
    defaults = {
        "recurrence": RECURRENCE_ON_DEMAND,
        "power_sensor": "sensor.dishwasher_power",
        "operating_hours": 1.0,
    }
    return _load(**{**defaults, **overrides})


def _run(load: DeferrableRuntime, start: datetime) -> None:
    """Arm a request and start commanding the load, as the executor would."""
    load.request(start)
    load.observe_command(True, start)


def test_a_duty_cycling_load_is_judged_on_commanded_time_not_its_meter():
    """The bug this whole rule exists for.

    A dishwasher spends a third of its program under the running threshold --
    filling, soaking, draining. Measured against its meter it can finish a
    complete cycle having "run" only 40 minutes of the hour it was given, and
    the request never clears.
    """
    load = _metered()
    _run(load, T0)
    # 40 minutes of drawing power spread over a full commanded hour.
    load.observe_power(1900, T0)
    load.observe_power(5, T0 + timedelta(minutes=40))

    assert load.elapsed_today(T0 + timedelta(hours=1)) == timedelta(minutes=40)
    assert load.elapsed_commanded(T0 + timedelta(hours=1)) == timedelta(hours=1)
    assert load.check_auto_disarm(T0 + timedelta(hours=1), STEP) is True
    assert load.requested is False


def test_an_idle_load_finishes_early_once_the_idle_window_passes():
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=20))

    assert load.check_auto_disarm(T0 + timedelta(minutes=30), STEP) is False
    assert load.check_auto_disarm(T0 + timedelta(minutes=35), STEP) is True
    assert load.last_completion_reason == COMPLETION_FINISHED_EARLY
    assert load.last_completion_at == T0 + timedelta(minutes=35)


def test_a_gap_between_phases_is_not_the_end_of_the_program():
    """The dishwasher's own pauses are minutes long; the window is a timestep."""
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_power(5, T0 + timedelta(minutes=20))
    load.observe_power(1900, T0 + timedelta(minutes=23))

    assert load.idle_since is None
    assert load.check_auto_disarm(T0 + timedelta(minutes=40), STEP) is False
    assert load.requested is True


def test_a_low_power_phase_is_not_idle():
    """A drying phase draws far too little to start a run, but once one has
    started it is the program still running, and not remotely finished. Only
    the idle floor separates the two."""
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_power(30, T0 + timedelta(minutes=20))

    assert load.is_running is True
    assert load.idle_since is None
    assert load.check_auto_disarm(T0 + timedelta(minutes=50), STEP) is False


def test_an_unavailable_meter_is_not_an_idle_reading():
    """A plug that fell off the network says nothing about the appliance."""
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_power(None, T0 + timedelta(minutes=20))

    assert load.idle_since is None
    assert load.check_auto_disarm(T0 + timedelta(minutes=50), STEP) is False


def test_idle_only_counts_while_the_load_is_being_told_to_run():
    """A gap the plan itself left between two blocks of one run is idle for a
    reason that has nothing to do with the appliance."""
    load = _metered(operating_hours=2.0)
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_command(False, T0 + timedelta(minutes=30))
    load.observe_power(0, T0 + timedelta(minutes=31))

    assert load.idle_since is None
    assert load.check_auto_disarm(T0 + timedelta(hours=1), STEP) is False
    assert load.requested is True


def test_a_load_that_never_drew_a_watt_is_never_started_not_finished():
    load = _metered()
    _run(load, T0)
    load.observe_power(0, T0 + timedelta(minutes=1))

    # Idle from the start, but nothing has been seen to start.
    assert load.check_auto_disarm(T0 + timedelta(minutes=30), STEP) is False
    assert load.check_auto_disarm(T0 + timedelta(hours=1), STEP) is True
    assert load.last_completion_reason == COMPLETION_NEVER_STARTED


def test_a_load_still_drawing_at_its_target_is_held_not_cut():
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)

    at_target = T0 + timedelta(hours=1)
    assert load.in_completion_hold(at_target) is True
    assert load.check_auto_disarm(at_target, STEP) is False
    assert load.requested is True


def test_the_hold_lasts_one_timestep_and_then_cuts_short():
    """The signal that operating_hours is set shorter than the program needs."""
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)

    overrun = T0 + timedelta(hours=1, minutes=STEP)
    assert load.check_auto_disarm(overrun, STEP) is True
    assert load.last_completion_reason == COMPLETION_CUT_SHORT


def test_an_unmetered_load_ends_exactly_at_its_target():
    """Without a meter "still drawing" is our own command read back, so a load
    with no power sensor must never be held past its target."""
    load = _load(recurrence=RECURRENCE_ON_DEMAND, operating_hours=1.0)
    _run(load, T0)
    load.observe_power(1900, T0)

    at_target = T0 + timedelta(hours=1)
    assert load.in_completion_hold(at_target) is False
    assert load.check_auto_disarm(at_target, STEP) is True
    assert load.last_completion_reason == COMPLETION_COMPLETED


def test_reaching_the_target_and_going_idle_is_punctual_not_early():
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=50))

    assert load.check_auto_disarm(T0 + timedelta(hours=1, minutes=5), STEP) is True
    assert load.last_completion_reason == COMPLETION_COMPLETED


def test_the_user_turning_the_switch_off_is_recorded_as_cancelled():
    load = _metered()
    _run(load, T0)
    load.cancel(now=T0 + timedelta(minutes=10))
    assert load.last_completion_reason == COMPLETION_CANCELLED
    assert load.requested is False


def test_a_fresh_request_is_judged_on_its_own_evidence():
    """Neither the previous run's commanded time nor its latch may carry over."""
    load = _metered()
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_command(False, T0 + timedelta(minutes=40))

    _run(load, T0 + timedelta(hours=3))
    assert load.seen_running is False
    assert load.elapsed_commanded(T0 + timedelta(hours=3)) == timedelta()


def test_commanded_time_is_credited_from_the_request_not_before():
    """A load already being commanded when the request arrives starts the new
    run's clock at the request, not at whenever it was switched on."""
    load = _metered()
    load.observe_command(True, T0)
    load.request(T0 + timedelta(minutes=30))

    assert load.elapsed_commanded(T0 + timedelta(hours=1)) == timedelta(minutes=30)


def test_a_daily_load_is_still_judged_on_what_its_meter_saw():
    """Commanded time answers "was the deal honoured"; a daily load is asking
    whether the appliance did today's work, however that happened."""
    load = _load(recurrence=RECURRENCE_DAILY, operating_hours=1.0)
    load.observe_command(True, T0)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=40))

    assert load.elapsed_towards_target(T0 + timedelta(hours=1)) == timedelta(minutes=40)


def test_a_forced_run_ends_when_the_appliance_does():
    """Its measured target is unreachable for a duty-cycling load, which is how
    a forced run used to hold a load on until the next restart."""
    load = _metered()
    load.force_run(T0)
    load.observe_command(True, T0)
    load.observe_power(1900, T0)
    load.observe_power(0, T0 + timedelta(minutes=40))

    assert load.check_auto_disarm(T0 + timedelta(minutes=56), STEP) is True
    assert load.mode == LOAD_MODE_AUTO


def test_a_forced_run_that_never_starts_still_ends():
    load = _metered()
    load.force_run(T0)
    load.observe_command(True, T0)
    load.observe_power(0, T0)

    assert load.check_auto_disarm(T0 + timedelta(minutes=30), STEP) is False
    assert load.check_auto_disarm(T0 + timedelta(hours=1, minutes=STEP), STEP) is True
    assert load.mode == LOAD_MODE_AUTO


def test_completed_timesteps_follow_the_commanded_clock():
    """The disarm and the payload have to be reading the same run."""
    load = _metered(operating_hours=2.0)
    _run(load, T0)
    load.observe_power(1900, T0)
    load.observe_power(5, T0 + timedelta(minutes=20))

    assert load.completed_timesteps(T0 + timedelta(hours=1), STEP) == 4


# --- plan commitments --------------------------------------------------------
#
# adopt_plan_commitments touches neither hass nor the entry, so these drive the
# registry's loads directly rather than standing up a config entry to reach a
# method that would ignore it.


def _registry(*loads: DeferrableRuntime) -> DeferrableRegistry:
    registry = DeferrableRegistry(None, None)
    registry._loads = {load.subentry_id: load for load in loads}
    return registry


def _plan(*deferrables: float) -> Plan:
    return Plan(
        generated_at=T0,
        schema_version="1.0",
        rows=[PlanRow(timestamp=T0, deferrables=tuple(deferrables))],
    )


def test_a_load_the_plan_asks_for_is_committed():
    load = _load()
    _registry(load).adopt_plan_commitments(_plan(1500.0), ["abc"], T0, untrusted=False)

    assert load.plan_scheduled_now is True
    assert load.plan_power_now_w == 1500.0


def test_a_load_the_plan_leaves_off_is_not():
    load = _load()
    _registry(load).adopt_plan_commitments(_plan(0.0), ["abc"], T0, untrusted=False)

    assert load.plan_scheduled_now is False


def test_a_stale_plan_commits_to_nothing():
    """Its rows were solved against prices that have since been superseded, so
    pinning from them is the same latch on a slower clock."""
    load = _load()
    _registry(load).adopt_plan_commitments(_plan(2000.0), ["abc"], T0, untrusted=True)

    assert load.plan_scheduled_now is False


def test_a_commitment_is_cleared_when_the_plan_stops_asking():
    load = _load()
    registry = _registry(load)
    registry.adopt_plan_commitments(_plan(2000.0), ["abc"], T0, untrusted=False)
    registry.adopt_plan_commitments(_plan(0.0), ["abc"], T0, untrusted=False)

    assert load.plan_scheduled_now is False


def test_a_load_missing_from_the_plans_order_is_not_committed():
    """Its index means nothing in that plan, so no row can speak for it."""
    load = _load()
    _registry(load).adopt_plan_commitments(_plan(2000.0), ["other"], T0, untrusted=False)

    assert load.plan_scheduled_now is False


def test_no_plan_at_all_clears_every_commitment():
    load = _load()
    registry = _registry(load)
    registry.adopt_plan_commitments(_plan(2000.0), ["abc"], T0, untrusted=False)
    registry.adopt_plan_commitments(None, [], T0, untrusted=False)

    assert load.plan_scheduled_now is False


def test_standby_draw_in_the_plan_is_not_a_commitment():
    """The same threshold that decides the load is running decides this."""
    load = _load(nominal_power_w=2000.0)
    _registry(load).adopt_plan_commitments(_plan(150.0), ["abc"], T0, untrusted=False)

    assert load.plan_scheduled_now is False


# --- battery lockout ---------------------------------------------------------
#
# apply_battery_lockout manages only the held (planned_held) half; the
# while_running half is computed live in to_load and tested separately below.


def _rows_plan(step_minutes: int, *rows: float) -> Plan:
    """A plan whose ``deferrables[0]`` follows ``rows``, one value per timestep."""
    step = timedelta(minutes=step_minutes)
    return Plan(
        generated_at=T0,
        schema_version="1.0",
        rows=[
            PlanRow(timestamp=T0 + step * index, deferrables=(value,))
            for index, value in enumerate(rows)
        ],
    )


def test_battery_lockout_disabled_load_gets_no_window():
    load = _load(battery_lockout_enabled=False)
    registry = _registry(load)
    plan = _rows_plan(15, 0.0, 2000.0, 2000.0, 0.0)

    registry.apply_battery_lockout(plan, ["abc"], T0, 15)

    assert load.battery_lockout is None


def test_battery_lockout_window_cleared_for_a_disabled_load():
    """A load that is switched off is parked out of the optimisation, so a
    window held over it would price the battery out for a run that cannot
    happen. Cleared outright, the same as turning the lockout switch off."""
    load = _load(enabled=False, battery_lockout_enabled=True)
    registry = _registry(load)
    plan = _rows_plan(15, 0.0, 2000.0, 2000.0, 0.0)

    registry.apply_battery_lockout(plan, ["abc"], T0, 15)

    assert load.battery_lockout is None


def test_battery_lockout_window_already_held_is_dropped_when_the_load_is_disabled():
    """Disabling takes effect at once rather than at the window's own end --
    the held window survives replan by design, so nothing else would drop it."""
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    plan = _rows_plan(15, 0.0, 2000.0, 2000.0, 0.0)
    registry.apply_battery_lockout(plan, ["abc"], T0, 15)
    assert load.battery_lockout is not None

    load.enabled = False
    registry.apply_battery_lockout(plan, ["abc"], T0 + timedelta(minutes=15), 15)

    assert load.battery_lockout is None


def test_battery_lockout_window_derived_from_plan_deferrable_column():
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    plan = _rows_plan(15, 0.0, 2000.0, 2000.0, 0.0)

    registry.apply_battery_lockout(plan, ["abc"], T0, 15)

    assert load.battery_lockout is not None
    assert load.battery_lockout.start == T0 + timedelta(minutes=15)
    # One step past the last qualifying row, matching SurplusBudget.window_end.
    assert load.battery_lockout.end == T0 + timedelta(minutes=45)


def test_battery_lockout_window_covers_one_block_not_the_gap_between_two():
    """Two disjoint blocks in one column must not collapse into one span.

    A plan routinely schedules a load twice in a horizon -- a pool pump on the
    morning and the afternoon shoulder. Taking first-start to last-end would
    price the battery out of the whole idle gap in between, which is the exact
    error planning/battery_lockaout_plan.md rules out for the held and
    while_running halves ("never merged into one span"), just reached from
    inside a single plan column.
    """
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    # On for two steps, off for four, on again for two.
    plan = _rows_plan(15, 2000.0, 2000.0, 0.0, 0.0, 0.0, 0.0, 2000.0, 2000.0)

    registry.apply_battery_lockout(plan, ["abc"], T0, 15)

    assert load.battery_lockout is not None
    assert load.battery_lockout.start == T0
    # One step past the first block's last row (T0+15) -- not past the
    # second block's, which would be T0+120.
    assert load.battery_lockout.end == T0 + timedelta(minutes=30)


def test_battery_lockout_window_skips_leading_idle_rows():
    """The block need not start at row zero; rows before it are just skipped."""
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    plan = _rows_plan(15, 0.0, 0.0, 2000.0, 2000.0, 0.0, 2000.0)

    registry.apply_battery_lockout(plan, ["abc"], T0, 15)

    assert load.battery_lockout is not None
    assert load.battery_lockout.start == T0 + timedelta(minutes=30)
    assert load.battery_lockout.end == T0 + timedelta(minutes=60)


def test_battery_lockout_load_missing_from_load_order_gets_no_window():
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    plan = _rows_plan(15, 2000.0)

    registry.apply_battery_lockout(plan, ["other"], T0, 15)

    assert load.battery_lockout is None


def test_battery_lockout_held_window_does_not_move_when_the_next_plan_schedules_elsewhere():
    """Test 0: the unlatched window moves on its own. Held must not chase it."""
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    first = _rows_plan(15, 0.0, 2000.0, 2000.0, 0.0)
    registry.apply_battery_lockout(first, ["abc"], T0, 15)
    held_after_first = load.battery_lockout

    later = _rows_plan(15, 2000.0, 2000.0, 0.0, 0.0)
    registry.apply_battery_lockout(later, ["abc"], T0, 15)

    assert load.battery_lockout == held_after_first


def test_battery_lockout_held_window_extends_when_the_same_block_grows():
    """A lengthening first block must push the latch end out, not leave a gap.

    Live failure: car stayed scheduled past the original held end while
    while_running was off, so later steps fell back to the normal discharge
    weight and the battery fed the car again.
    """
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    short = _rows_plan(15, 2000.0, 2000.0, 0.0, 0.0, 0.0, 0.0)
    registry.apply_battery_lockout(short, ["abc"], T0, 15)
    assert load.battery_lockout is not None
    assert load.battery_lockout.start == T0
    assert load.battery_lockout.end == T0 + timedelta(minutes=30)

    longer = _rows_plan(15, 2000.0, 2000.0, 2000.0, 2000.0, 0.0, 0.0)
    registry.apply_battery_lockout(longer, ["abc"], T0, 15)

    assert load.battery_lockout.start == T0
    assert load.battery_lockout.end == T0 + timedelta(minutes=60)


def test_battery_lockout_held_window_does_not_shrink_when_the_block_shortens():
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    long = _rows_plan(15, 2000.0, 2000.0, 2000.0, 2000.0, 0.0)
    registry.apply_battery_lockout(long, ["abc"], T0, 15)
    held_end = load.battery_lockout.end

    short = _rows_plan(15, 2000.0, 2000.0, 0.0, 0.0, 0.0)
    registry.apply_battery_lockout(short, ["abc"], T0, 15)

    assert load.battery_lockout.start == T0
    assert load.battery_lockout.end == held_end


def test_battery_lockout_held_window_does_not_jump_to_a_later_disjoint_block():
    """Growing coverage must not collapse the idle gap between two blocks."""
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    morning = _rows_plan(15, 2000.0, 2000.0, 0.0, 0.0, 0.0, 0.0)
    registry.apply_battery_lockout(morning, ["abc"], T0, 15)
    held_after_morning = load.battery_lockout

    # Previous plan now only shows the afternoon block -- no overlap with the
    # morning latch, so the latch must stay put until it expires on its own.
    afternoon_only = _rows_plan(15, 0.0, 0.0, 0.0, 0.0, 2000.0, 2000.0)
    registry.apply_battery_lockout(afternoon_only, ["abc"], T0, 15)

    assert load.battery_lockout == held_after_morning


def test_battery_lockout_settings_change_relatches_from_the_first_plan_after_it(monkeypatch):
    """A run_within edit that moves the block must move the latch with it.

    Live failure 2026-09-30: latch held tomorrow's midday block, the edit
    moved the car to tonight, and the disjoint-block rule kept the stale
    latch until it expired -- so the battery fed the car all night.
    """
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    tomorrow = _rows_plan(15, 0.0, 0.0, 0.0, 0.0, 2000.0, 2000.0)
    registry.apply_battery_lockout(tomorrow, ["abc"], T0, 15)
    assert load.battery_lockout is not None

    edited_at = T0 + timedelta(minutes=5)
    monkeypatch.setattr(
        "custom_components.emhass_companion.deferrable.dt_util.utcnow", lambda: edited_at
    )
    load.invalidate_battery_lockout()
    assert load.battery_lockout is None

    # The refresh the edit triggers still sees the pre-edit plan: no latch.
    registry.apply_battery_lockout(tomorrow, ["abc"], edited_at, 15)
    assert load.battery_lockout is None

    tonight = replace(
        _rows_plan(15, 2000.0, 2000.0, 0.0, 0.0, 0.0, 0.0),
        generated_at=edited_at + timedelta(seconds=10),
    )
    registry.apply_battery_lockout(tonight, ["abc"], edited_at, 15)

    assert load.battery_lockout is not None
    assert load.battery_lockout.start == T0
    assert load.battery_lockout.end == T0 + timedelta(minutes=30)
    assert load.battery_lockout_stale_before is None


def test_battery_lockout_latch_releases_once_now_reaches_its_end():
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    plan = _rows_plan(15, 2000.0, 0.0)
    registry.apply_battery_lockout(plan, ["abc"], T0, 15)
    end = load.battery_lockout.end

    # A later run with nothing scheduled: release must not immediately
    # re-derive a fresh window from a plan that no longer asks for anything.
    empty_plan = _rows_plan(15, 0.0, 0.0)
    registry.apply_battery_lockout(empty_plan, ["abc"], end, 15)

    assert load.battery_lockout is None


def test_battery_lockout_turning_the_switch_off_drops_the_held_window_immediately():
    load = _load(battery_lockout_enabled=True)
    registry = _registry(load)
    plan = _rows_plan(15, 0.0, 2000.0, 2000.0, 0.0)
    registry.apply_battery_lockout(plan, ["abc"], T0, 15)
    assert load.battery_lockout is not None

    load.battery_lockout_enabled = False
    registry.apply_battery_lockout(plan, ["abc"], T0, 15)

    assert load.battery_lockout is None


# --- battery lockout: windows fed to to_load ---------------------------------


def test_battery_lockout_windows_empty_when_disabled():
    load = _load(battery_lockout_enabled=False)
    load.running_since = T0
    assert load.to_load(T0, STEP).battery_lockout_windows == ()


def test_battery_lockout_windows_held_only_when_not_running():
    load = _load(battery_lockout_enabled=True)
    load.battery_lockout = BatteryLockout(start=T0, end=T0 + timedelta(minutes=30), derived_at=T0)
    windows = load.to_load(T0, STEP).battery_lockout_windows
    assert windows == ((T0, T0 + timedelta(minutes=30)),)


def test_battery_lockout_windows_while_running_only_with_no_held_window():
    load = _load(battery_lockout_enabled=True, operating_hours=1.0)
    load.running_since = T0

    windows = load.to_load(T0, STEP).battery_lockout_windows

    assert len(windows) == 1
    start, end = windows[0]
    assert start == T0
    assert end == T0 + timedelta(hours=1)


def test_battery_lockout_windows_are_kept_separate_when_disjoint():
    """A manual start well outside a not-yet-released held window must price
    only the two real spans, never the gap between them."""
    load = _load(battery_lockout_enabled=True, operating_hours=1.0)
    held_start = T0 + timedelta(hours=6)
    held_end = T0 + timedelta(hours=6, minutes=30)
    load.battery_lockout = BatteryLockout(start=held_start, end=held_end, derived_at=T0)
    load.running_since = T0

    windows = load.to_load(T0, STEP).battery_lockout_windows

    assert len(windows) == 2
    assert (held_start, held_end) in windows
    assert (T0, T0 + timedelta(hours=1)) in windows
    # Never collapsed into one span covering the gap between them.
    assert not any(start == held_start and end == T0 + timedelta(hours=1) for start, end in windows)


def test_battery_lockout_while_running_window_is_floored_at_one_step():
    load = _load(
        battery_lockout_enabled=True,
        recurrence=RECURRENCE_ON_DEMAND,
        operating_hours=1.0,
    )
    load.running_since = T0
    load.request(T0)
    load.command_runtime = timedelta(hours=1)  # already fully served

    windows = load.to_load(T0, STEP).battery_lockout_windows

    assert len(windows) == 1
    start, end = windows[0]
    assert end - start == timedelta(minutes=STEP)


def test_battery_lockout_while_running_excludes_thermal_loads():
    load = _load(
        subentry_id="heater",
        load_type=LOAD_TYPE_THERMAL,
        battery_lockout_enabled=True,
    )
    load.running_since = T0

    assert load.to_load(T0, STEP).battery_lockout_windows == ()


# --- an unbroken program between its phases ------------------------------------


def _program(**overrides) -> DeferrableRuntime:
    """A metered, unbroken, commanded dishwasher that has drawn real power."""
    defaults = {"single_constant": True, "nominal_power_w": 1101.0, "operating_hours": 1.5}
    load = _metered(**{**defaults, **overrides})
    _run(load, T0)
    load.observe_power(2200, T0)
    return load


def test_a_program_between_phases_is_still_running():
    """The 2026-10-10 cut: the 14:15 run caught the dishwasher at 21 W between
    its last heat burst and its tail, reported it as off, and EMHASS re-placed
    the rest of the run an hour later. The plug was cut with 15 % left."""
    load = _program()
    load.observe_power(21, T0 + timedelta(minutes=75))

    assert load.is_running is True
    assert load.to_load(T0 + timedelta(minutes=75), STEP).current_state is True


def test_standby_draw_does_not_start_a_run():
    """Starting still needs the running threshold: a display's 22 W after the
    plug is switched on is not a program."""
    load = _metered(nominal_power_w=1101.0)
    _run(load, T0)
    load.observe_power(22, T0)

    assert load.is_running is False
    assert load.seen_running is False


def test_a_run_ends_below_the_idle_floor_not_the_running_threshold():
    load = _program()
    load.observe_power(21, T0 + timedelta(minutes=75))
    load.observe_power(5, T0 + timedelta(minutes=80))

    assert load.is_running is False


def test_a_zero_idle_floor_cannot_hold_a_dead_meter_running():
    load = _program(idle_power_w=0.0)
    load.observe_power(0, T0 + timedelta(minutes=75))

    assert load.is_running is False


def test_an_unbroken_program_below_the_idle_floor_is_still_on_for_a_window():
    load = _program()
    load.observe_power(5, T0 + timedelta(minutes=75))

    assert load.is_running is False
    assert load.to_load(T0 + timedelta(minutes=75), STEP).current_state is True


def test_the_final_tail_keeps_the_program_on_until_the_idle_window_ends():
    load = _program()
    load.observe_power(0, T0 + timedelta(minutes=75))

    assert load.to_load(T0 + timedelta(minutes=80), STEP).current_state is True
    assert load.to_load(T0 + timedelta(minutes=90), STEP).current_state is False


def test_a_program_that_never_ran_is_not_reported_on():
    load = _metered(single_constant=True)
    _run(load, T0)
    load.observe_power(0, T0)

    assert load.to_load(T0 + timedelta(minutes=5), STEP).current_state is False


def test_a_stale_run_from_before_the_command_does_not_count():
    """Drawing power before we asked for it is the appliance's own doing."""
    load = _metered(single_constant=True)
    load.observe_power(2200, T0)
    load.observe_power(5, T0 + timedelta(minutes=10))
    load.observe_command(True, T0 + timedelta(minutes=20))

    assert load.to_load(T0 + timedelta(minutes=25), STEP).current_state is False


def test_a_load_that_may_be_split_is_not_reported_on_between_phases():
    load = _program(single_constant=False)
    load.observe_power(5, T0 + timedelta(minutes=75))

    assert load.to_load(T0 + timedelta(minutes=75), STEP).current_state is False


def test_an_unmetered_unbroken_load_is_not_reported_on_by_its_own_command():
    load = _load(single_constant=True, recurrence=RECURRENCE_ON_DEMAND)
    _run(load, T0)

    assert load.to_load(T0 + timedelta(minutes=5), STEP).current_state is False


def test_a_dip_at_the_target_is_held_not_completed_or_cut():
    """The same dip, met at the booked-hours boundary. Left to is_running the
    run was ended as completed and the executor cut the plug mid-program."""
    load = _program(operating_hours=1.0)
    at_target = T0 + timedelta(hours=1)
    load.observe_power(5, at_target)

    assert load.is_running is False
    assert load.in_completion_hold(at_target, STEP) is True
    assert load.check_auto_disarm(at_target, STEP) is False
    assert load.requested is True


def test_a_dip_does_not_outlast_the_hard_cut():
    """The hold is still bounded: one timestep past the target it is cut_short."""
    load = _program(operating_hours=1.0)
    overrun = T0 + timedelta(hours=1, minutes=STEP)
    load.observe_power(5, overrun)

    assert load.check_auto_disarm(overrun, STEP) is True
    assert load.last_completion_reason == COMPLETION_CUT_SHORT


# --- repeats_daily -----------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"use_time_window": False}, False),
        ({"recurrence": RECURRENCE_ON_DEMAND}, False),
        ({"recurrence": RECURRENCE_SURPLUS}, False),
        ({"latest_end": None}, False),
        ({"earliest_start": None}, False),
    ],
)
def test_repeats_daily_only_for_a_windowed_daily_load(overrides, expected):
    defaults = {
        "use_time_window": True,
        "earliest_start": time(14),
        "latest_end": time(18),
        "recurrence": RECURRENCE_DAILY,
    }
    load = _load(**{**defaults, **overrides})
    assert load.to_load(T0, 30).repeats_daily is expected


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"use_time_window": True, "earliest_start": None, "latest_end": None}, True),
        ({"use_time_window": True, "earliest_start": time(14), "latest_end": time(18)}, False),
        # One end set is still a window, not a calendar day.
        ({"use_time_window": True, "earliest_start": None, "latest_end": time(18)}, False),
        ({"recurrence": RECURRENCE_ON_DEMAND}, False),
        ({"recurrence": RECURRENCE_SURPLUS}, False),
    ],
)
def test_repeats_by_calendar_day_only_for_a_windowless_daily_load(overrides, expected):
    defaults = {"use_time_window": False, "recurrence": RECURRENCE_DAILY}
    load = _load(**{**defaults, **overrides})
    assert load.to_load(T0, 30).repeats_by_calendar_day is expected


# --- minimum hours between runs ----------------------------------------------


def test_next_eligible_run_attribute_follows_the_last_run():
    from types import SimpleNamespace

    from custom_components.emhass_companion.number import LoadNumber

    def attrs(load):
        fake = SimpleNamespace(
            load=load,
            entity_description=SimpleNamespace(key="minimum_hours_between_runs"),
        )
        return LoadNumber.extra_state_attributes.fget(fake)

    load = _load(minimum_hours_between_runs=96)
    assert attrs(load)["next_eligible_run"] is None
    load.confirm_run(T0)
    assert attrs(load)["next_eligible_run"] == (T0 + timedelta(hours=96)).isoformat()


def test_a_daily_load_waits_out_the_delay_after_its_run_ends():
    load = _load(minimum_hours_between_runs=72, operating_hours=1.0)
    load.observe_power(2000, T0)
    load.observe_power(0, T0 + timedelta(hours=1))
    assert load.check_auto_disarm(T0 + timedelta(hours=1, minutes=5)) is True
    assert load.last_run_end == T0 + timedelta(hours=1)

    assert load.in_recurrence_delay(T0 + timedelta(hours=72)) is True
    assert load.in_recurrence_delay(T0 + timedelta(hours=73)) is False
    assert load.to_load(T0 + timedelta(hours=2), 30).wants_to_run is False
    assert load.to_load(T0 + timedelta(hours=74), 30).wants_to_run is True


def test_a_run_finished_before_a_restart_still_starts_the_delay():
    load = _load(minimum_hours_between_runs=72, operating_hours=1.0)
    stopped = T0 + timedelta(hours=1)
    load.restored_runtime = (timedelta(hours=1), stopped)
    load.apply_restored_runtime(stopped + timedelta(minutes=30))
    assert load.check_auto_disarm(stopped + timedelta(minutes=35)) is True
    assert load.last_run_end == stopped


def test_a_daily_load_is_not_held_back_mid_run():
    load = _load(minimum_hours_between_runs=72, operating_hours=2.0)
    load.observe_power(2000, T0)
    load.observe_power(0, T0 + timedelta(hours=1))
    load.check_auto_disarm(T0 + timedelta(hours=1, minutes=5))
    assert load.last_run_end is None
    assert load.in_recurrence_delay(T0 + timedelta(hours=2)) is False


def test_a_missed_run_does_not_restart_the_delay():
    load = _load(
        recurrence=RECURRENCE_ON_DEMAND,
        minimum_hours_between_runs=72,
        power_sensor="sensor.p",
        last_run_end=T0,
    )
    load.request(T0 + timedelta(hours=80))
    load.cancel(COMPLETION_NEVER_STARTED, T0 + timedelta(hours=90))
    assert load.last_run_end == T0

    load.request(T0 + timedelta(hours=100))
    load.cancel(COMPLETION_CANCELLED, T0 + timedelta(hours=101))
    assert load.last_run_end == T0


@pytest.mark.parametrize(
    "reason", [COMPLETION_COMPLETED, COMPLETION_FINISHED_EARLY, COMPLETION_CUT_SHORT]
)
def test_an_on_demand_run_that_happened_starts_the_delay(reason):
    load = _load(recurrence=RECURRENCE_ON_DEMAND, minimum_hours_between_runs=24)
    load.request(T0)
    load.cancel(reason, T0 + timedelta(hours=2))
    assert load.in_recurrence_delay(T0 + timedelta(hours=10)) is True


def test_no_delay_when_minimum_hours_is_zero():
    load = _load(last_run_end=T0)
    assert load.in_recurrence_delay(T0 + timedelta(minutes=1)) is False
