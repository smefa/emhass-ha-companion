"""Tests for the runtime-parameter payload builder.

These cover the specific conventions that are easy to get wrong and produce a
plausible-looking but wrong plan rather than an error.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
import json
from pathlib import Path

from homeassistant.util import dt as dt_util
import pytest

from custom_components.emhass_companion.const import ACTION_DAYAHEAD, ACTION_MPC
from custom_components.emhass_companion.models import (
    BatteryConfig,
    DeferrableLoad,
    DeferrableLoadGroup,
    GridConfig,
    HybridInverterConfig,
    Point,
    Series,
)
from custom_components.emhass_companion.payload import (
    PayloadError,
    PayloadInputs,
    build_capacity_charge_window_mask,
    build_payload,
    in_window,
    operating_timesteps,
    resolve_grid_limit,
    resolve_load_window,
    window_to_timesteps,
)
from custom_components.emhass_companion.thermal import ThermalConfig

HALF_HOUR = timedelta(minutes=30)
DAY_STEPS = 48  # 24 hours at 30-minute resolution


def _local(year, month, day, hour, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=dt_util.DEFAULT_TIME_ZONE)


# --- window membership -------------------------------------------------------


@pytest.mark.parametrize(
    ("moment", "earliest", "latest", "expected"),
    [
        (time(12, 0), time(8, 0), time(18, 0), True),
        (time(7, 0), time(8, 0), time(18, 0), False),
        (time(18, 0), time(8, 0), time(18, 0), False),  # end is exclusive
        # Overnight windows are the case a naive comparison gets wrong.
        (time(23, 0), time(22, 0), time(6, 0), True),
        (time(2, 0), time(22, 0), time(6, 0), True),
        (time(12, 0), time(22, 0), time(6, 0), False),
        (time(6, 0), time(22, 0), time(6, 0), False),
        (time(12, 0), None, None, True),
        (time(12, 0), time(8, 0), None, True),
        (time(4, 0), None, time(6, 0), True),
    ],
)
def test_in_window(moment, earliest, latest, expected):
    assert in_window(moment, earliest, latest) is expected


# --- wall clock to timestep --------------------------------------------------


@pytest.mark.usefixtures("stockholm_timezone")
def test_no_window_is_unconstrained():
    assert window_to_timesteps(None, None, _local(2026, 7, 28, 12), HALF_HOUR, DAY_STEPS) == (0, 0)


@pytest.mark.usefixtures("stockholm_timezone")
def test_future_window_same_day():
    # 12:00 now, window 18:00-20:00 -> opens in 6h (12 steps), closes in 8h (16).
    assert window_to_timesteps(
        time(18, 0), time(20, 0), _local(2026, 7, 28, 12), HALF_HOUR, DAY_STEPS
    ) == (12, 16)


@pytest.mark.usefixtures("stockholm_timezone")
def test_overnight_window_already_open_may_start_now():
    # 23:00 inside a 22:00-06:00 window: the load may run immediately, and the
    # window closes 7 hours out. Pushing the start to tomorrow's 22:00 would
    # waste the cheap overnight hours entirely.
    assert window_to_timesteps(
        time(22, 0), time(6, 0), _local(2026, 7, 28, 23), HALF_HOUR, DAY_STEPS
    ) == (0, 14)


@pytest.mark.usefixtures("stockholm_timezone")
def test_overnight_window_not_yet_open():
    # 20:00, window 22:00-06:00 -> opens in 2h (4 steps), closes in 10h (20).
    assert window_to_timesteps(
        time(22, 0), time(6, 0), _local(2026, 7, 28, 20), HALF_HOUR, DAY_STEPS
    ) == (4, 20)


@pytest.mark.usefixtures("stockholm_timezone")
def test_window_end_beyond_horizon_is_unconstrained():
    # A 6-step horizon cannot reach 20:00, so the end constraint is dropped
    # rather than clamped to something EMHASS would misread.
    _, end = window_to_timesteps(time(18, 0), time(20, 0), _local(2026, 7, 28, 12), HALF_HOUR, 6)
    assert end == 0


@pytest.mark.usefixtures("stockholm_timezone")
def test_window_opening_beyond_horizon_is_dropped():
    assert window_to_timesteps(time(18, 0), time(20, 0), _local(2026, 7, 28, 12), HALF_HOUR, 4) == (
        0,
        0,
    )


@pytest.mark.usefixtures("stockholm_timezone")
def test_absolute_window_alone_becomes_indices():
    """A surplus load's derived window: absolute instants, no wall-clock pair."""
    start = _local(2026, 7, 28, 12)
    window = resolve_load_window(
        name="Pool",
        earliest=None,
        latest=None,
        deadline=None,
        grid_start=start,
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        start_at=start + timedelta(hours=2),
        end_at=start + timedelta(hours=6),
    )
    assert (window.start_index, window.end_index) == (4, 12)


@pytest.mark.usefixtures("stockholm_timezone")
def test_absolute_window_narrows_a_standing_one_but_never_widens_it():
    """Both are hard constraints, so only their intersection is safe.

    A surplus window running past a household's quiet-hours boundary must not
    silently extend it, and a quiet-hours window must not hand a surplus load
    timesteps the sun was never going to fill.
    """
    start = _local(2026, 7, 28, 6)
    window = resolve_load_window(
        name="Pool",
        earliest=time(10, 0),
        latest=time(18, 0),
        deadline=None,
        grid_start=start,
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        # Opens earlier and closes later than the standing window: neither end
        # should move.
        start_at=start + timedelta(hours=1),
        end_at=start + timedelta(hours=16),
    )
    assert (window.start_index, window.end_index) == (8, 24)


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_window_opening_moments_after_now_is_not_pushed_a_whole_step_out():
    """``grid_start`` is a literal run instant, almost never exactly on the
    step grid a derived window's absolute instants sit on. Ceiling any
    fractional remainder up used to discard nearly all of an already-open
    step whenever a run merely happened to launch a few seconds early --
    every run, not just an unlucky one.
    """
    grid_start = _local(2026, 7, 28, 12) - timedelta(seconds=5)
    window = resolve_load_window(
        name="Pool",
        earliest=None,
        latest=None,
        deadline=None,
        grid_start=grid_start,
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        start_at=grid_start + timedelta(seconds=5),  # opens at the clean half hour
        end_at=grid_start + timedelta(hours=4),
    )
    assert window.start_index == 0


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_window_opening_genuinely_mid_step_still_waits_for_the_next_one():
    """The other side of the same fix: rounding, not always-floor either --
    an opening past the halfway point of a step is still closer to the next
    one, and letting EMHASS treat that step as open would mean scheduling
    into a mostly-not-yet-open one."""
    start = _local(2026, 7, 28, 12)
    window = resolve_load_window(
        name="Pool",
        earliest=None,
        latest=None,
        deadline=None,
        grid_start=start,
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        start_at=start + timedelta(minutes=20),  # past the halfway point of a 30 min step
        end_at=start + timedelta(hours=4),
    )
    assert window.start_index == 1


@pytest.mark.usefixtures("stockholm_timezone")
def test_absolute_window_in_the_past_means_may_start_now():
    """The surplus window is derived from a plan that starts before "now"."""
    start = _local(2026, 7, 28, 12)
    window = resolve_load_window(
        name="Pool",
        earliest=None,
        latest=None,
        deadline=None,
        grid_start=start,
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        start_at=start - timedelta(hours=3),
        end_at=start + timedelta(hours=2),
    )
    assert (window.start_index, window.end_index) == (0, 4)


@pytest.mark.usefixtures("stockholm_timezone")
def test_indices_are_relative_to_launch_time():
    """The same wall-clock window yields different indices as the day passes.

    This is the whole reason the conversion is redone on every request instead
    of being computed once and stored.
    """
    early = window_to_timesteps(
        time(18, 0), time(20, 0), _local(2026, 7, 28, 10), HALF_HOUR, DAY_STEPS
    )
    later = window_to_timesteps(
        time(18, 0), time(20, 0), _local(2026, 7, 28, 14), HALF_HOUR, DAY_STEPS
    )
    assert early == (16, 20)
    assert later == (8, 12)


@pytest.mark.usefixtures("stockholm_timezone")
def test_window_across_dst_end_uses_wall_clock():
    """Europe/Stockholm gains an hour on 2026-10-25; 22:00->06:00 spans it.

    Users mean wall-clock times, so the window must still end at 06:00 local --
    which is 9 elapsed hours (18 half-hour steps) that night, not 8.
    """
    start, end = window_to_timesteps(
        time(22, 0), time(6, 0), _local(2026, 10, 24, 22), HALF_HOUR, DAY_STEPS
    )
    assert start == 0
    assert end == 18


# --- full payload ------------------------------------------------------------


def _series(start: datetime, hours: int, value: float) -> Series:
    return Series(Point(start + timedelta(minutes=30 * index), value) for index in range(hours * 2))


def _inputs(**overrides) -> PayloadInputs:
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    defaults = {
        "action": ACTION_MPC,
        "now": now,
        "time_step_minutes": 30,
        "horizon_steps": DAY_STEPS,
        "battery": BatteryConfig(),
        "grid": GridConfig(),
        "hybrid_inverter": HybridInverterConfig(),
        "backend_version": "0.18.8",
    }
    return PayloadInputs(**{**defaults, **overrides})


def test_mpc_sends_prediction_horizon_in_timesteps():
    payload = build_payload(_inputs()).payload
    assert payload["prediction_horizon"] == DAY_STEPS
    assert payload["optimization_time_step"] == 30
    assert "delta_forecast_daily" not in payload


def test_dayahead_sends_delta_forecast_in_days():
    payload = build_payload(_inputs(action=ACTION_DAYAHEAD)).payload
    assert payload["delta_forecast_daily"] == 1
    assert "prediction_horizon" not in payload


def test_cost_fun_defaults_to_profit():
    assert build_payload(_inputs()).payload["costfun"] == "profit"


def test_cost_fun_is_sent_verbatim():
    payload = build_payload(_inputs(cost_fun="self-consumption")).payload
    assert payload["costfun"] == "self-consumption"


def test_forecasts_are_sent_as_timestamp_maps_with_explicit_offsets():
    """Never bare lists: a mapping is resampled and aligned by EMHASS itself."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(pv=_series(now, 24, 5000.0)))

    forecast = result.payload["pv_power_forecast"]
    assert isinstance(forecast, dict)
    key = next(iter(forecast))
    assert key == "2026-07-28T10:00:00+00:00"
    assert forecast[key] == 5000.0
    # The forecast method is deliberately not set; EMHASS switches it to "list"
    # by itself when a forecast key is present.
    assert result.payload["weather_forecast_method"] == "open-meteo"


def test_mpc_blends_live_pv_into_the_current_forecast_step_only():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(pv=_series(now, 24, 5000.0), pv_live_w=7000.0))

    forecast = result.payload["pv_power_forecast"]
    values = list(forecast.values())
    assert values[0] == 6000.0  # 0.5 * 5000 + 0.5 * 7000, the default mix_beta
    assert values[1] == 5000.0


def test_mpc_blends_live_load_into_the_current_forecast_step_only():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(load=_series(now, 24, 1000.0), load_live_w=2000.0))

    forecast = result.payload["load_power_forecast"]
    values = list(forecast.values())
    assert values[0] == 1500.0  # 0.5 * 1000 + 0.5 * 2000, the default mix_beta
    assert values[1] == 1000.0


def test_mpc_blends_live_pv_into_now_even_when_the_series_starts_earlier():
    """Regression test for a real bug: a PV forecast fetched from a live
    profile commonly starts well before "now" (e.g. Solcast's "today" series
    starts at local midnight). Blending must correct the step covering
    "now", not the series' chronologically-first step, or the live reading
    corrects a timestep the MPC solver never looks at again.
    """
    series_start = datetime(2026, 7, 28, 0, 0, tzinfo=UTC)
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(now=now, pv=_series(series_start, 24, 5000.0), pv_live_w=7000.0))

    forecast = result.payload["pv_power_forecast"]
    assert forecast[series_start.isoformat()] == 5000.0  # untouched: it's in the past
    assert forecast[now.isoformat()] == 6000.0  # 0.5 * 5000 + 0.5 * 7000


def test_snow_factor_scales_the_whole_pv_forecast_before_the_live_blend():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(
        _inputs(pv=_series(now, 24, 5000.0), pv_live_w=200.0, pv_snow_factor=0.1)
    )
    values = list(result.payload["pv_power_forecast"].values())
    assert values[0] == 350.0  # 0.5 * (0.1 * 5000) + 0.5 * 200, live reading still counts
    assert set(values[1:]) == {500.0}


def test_snow_factor_scales_a_dayahead_forecast_too():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(
        _inputs(action=ACTION_DAYAHEAD, pv=_series(now, 24, 5000.0), pv_snow_factor=0.3)
    )
    assert set(result.payload["pv_power_forecast"].values()) == {1500.0}


def test_snow_factor_leaves_the_other_series_alone():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(
        _inputs(load=_series(now, 24, 1000.0), pv=_series(now, 24, 5000.0), pv_snow_factor=0.0)
    )
    assert set(result.payload["load_power_forecast"].values()) == {1000.0}
    assert set(result.payload["pv_power_forecast"].values()) == {0.0}


def test_power_forecasts_are_sent_as_whole_watts():
    """Profile math and the live blend both leave long float tails like
    1575.2129175703624 W. Sub-watt precision means nothing in a forecast and
    only bloats the request, so both power series go out rounded -- including
    the step the live value was blended into."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(
        _inputs(
            now=now,
            pv=_series(now, 24, 5000.4),
            pv_live_w=7000.9,
            load=_series(now, 24, 1575.2129175703624),
            load_live_w=1200.3,
            mix_beta=0.5,
        )
    )
    for key in ("pv_power_forecast", "load_power_forecast"):
        assert all(isinstance(value, int) for value in result.payload[key].values())
    assert result.payload["pv_power_forecast"][now.isoformat()] == 6001  # 0.5*5000.4+0.5*7000.9
    assert result.payload["load_power_forecast"][now.isoformat()] == 1388  # 0.5*1575.2+0.5*1200.3


def test_mpc_without_a_live_value_leaves_the_forecast_untouched():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(pv=_series(now, 24, 5000.0)))
    assert next(iter(result.payload["pv_power_forecast"].values())) == 5000.0


def test_dayahead_never_blends_even_with_a_live_value_set():
    """A day-ahead forecast starts tomorrow -- there is no "now" to blend in."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            pv=_series(now, 24, 5000.0),
            pv_live_w=7000.0,
        )
    )
    assert next(iter(result.payload["pv_power_forecast"].values())) == 5000.0


def test_mix_beta_controls_how_much_the_live_value_wins():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(pv=_series(now, 24, 5000.0), pv_live_w=7000.0, mix_beta=1.0))
    assert next(iter(result.payload["pv_power_forecast"].values())) == 7000.0


def test_mpc_sends_alpha_beta_matching_mix_beta():
    """EMHASS applies its own live-value correction to the load forecast
    automatically on every naive-mpc-optim run, for any load profile that
    doesn't hand EMHASS an explicit list (i.e. every built-in profile except
    "Load forecast from an entity" and "Native EMHASS forecaster"). Left
    unset, alpha/beta default to a hard-coded 50/50 split inside EMHASS,
    completely disconnected from the mix_beta number entity -- so these must
    be sent explicitly, matching mix_beta, or the slider does nothing for
    that profile.
    """
    result = build_payload(_inputs(mix_beta=0.8))
    assert result.payload["alpha"] == pytest.approx(0.2)
    assert result.payload["beta"] == pytest.approx(0.8)


def test_dayahead_does_not_send_alpha_beta():
    """EMHASS never applies this correction outside naive-mpc-optim, so a
    day-ahead request has nothing to pin.
    """
    result = build_payload(_inputs(action=ACTION_DAYAHEAD, mix_beta=0.8))
    assert "alpha" not in result.payload
    assert "beta" not in result.payload


def test_short_forecast_produces_a_warning():
    """A short series is silently forward-filled by EMHASS, so we must warn.

    Nothing downstream errors: the plan comes back looking entirely healthy,
    built on a price that flat-lined at its last known value.
    """
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(buy_price=_series(now, 6, 1.5)))

    assert len(result.warnings) == 1
    assert "Buy price" in result.warnings[0]


def test_full_length_forecast_produces_no_warning():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(buy_price=_series(now, 25, 1.5)))
    assert result.warnings == []


def test_a_forecast_reaching_the_last_timestep_is_not_called_short():
    """``now`` is a raw utcnow(), so the horizon it defines is never on the grid.

    Every forecast series is, which used to make the coverage check fail by
    the seconds ``now`` happened to carry -- reporting "only covers until
    10:00, short of the 10:00 horizon" on every single run, in the same words
    used for a price source that stops tonight. The series here ends exactly
    on the last timestep boundary inside the horizon, which is as far as any
    grid-aligned source can ever reach.
    """
    now = datetime(2026, 7, 28, 10, 0, 37, 123456, tzinfo=UTC)
    step = timedelta(minutes=30)
    last = datetime(2026, 7, 28, 10, 0, tzinfo=UTC) + step * DAY_STEPS
    prices = Series(
        Point(datetime(2026, 7, 28, 10, 0, tzinfo=UTC) + step * index, 1.5)
        for index in range(DAY_STEPS + 1)
    )
    assert prices.end == last

    result = build_payload(_inputs(now=now, buy_price=prices, sell_price=prices))
    assert result.warnings == []


def test_a_genuinely_short_forecast_still_warns_from_an_off_grid_now():
    """Tolerating the final partial step must not swallow a real shortfall.

    A day-ahead price source that stops at midnight is short by hours, not by
    the fraction of a second above -- and that is the case the warning exists
    for.
    """
    now = datetime(2026, 7, 28, 10, 0, 37, 123456, tzinfo=UTC)
    result = build_payload(_inputs(now=now, buy_price=_series(now, 6, 1.5)))

    assert len(result.warnings) == 1
    assert "Buy price" in result.warnings[0]


def test_an_hourly_price_is_extended_onto_the_payloads_own_grid():
    """An hourly source under a 30-minute step would otherwise land short.

    ``extended_with_previous_day`` fills at the series' own spacing unless
    told otherwise, so an hourly price stops on the hour -- up to one whole
    price interval before a horizon that ends on a half hour, which read as a
    coverage failure for a source that had in fact been carried the whole way.
    """
    now = datetime(2026, 7, 28, 10, 30, 11, tzinfo=UTC)
    start = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
    # Yesterday plus today, hourly, ending at tonight's midnight -- Nord Pool
    # before its afternoon publication, with a day of history to repeat.
    hourly = Series(Point(start + timedelta(hours=index), 1.0 + index % 24) for index in range(48))

    result = build_payload(_inputs(now=now, buy_price=hourly))

    assert len(result.warnings) == 1
    assert "filled in by repeating the previous day" in result.warnings[0]
    projected = result.projected_periods["load_cost_forecast"]
    assert 0 < projected < 48
    assert f"({projected} of 48 periods projected, from " in result.warnings[0]
    assert "prod_price_forecast" not in result.projected_periods
    assert not any("short of the" in warning for warning in result.warnings)


def test_a_price_ending_at_the_last_grid_row_is_complete_and_sent_as_is():
    """The grid's last row starts a step before the horizon ends.

    A source whose final point is that row covers all 48 periods; asking for a
    point at the horizon's end itself warned, and padded the request with an
    extra entry, for a source that was complete.
    """
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    prices = _series(now, 24, 1.5)

    result = build_payload(_inputs(now=now, buy_price=prices))

    assert result.warnings == []
    assert len(result.payload["load_cost_forecast"]) == 48


def test_battery_disabled_still_sends_static_baseline():
    payload = build_payload(_inputs()).payload
    assert payload["set_use_battery"] is False
    assert payload["battery_nominal_energy_capacity"] == BatteryConfig().capacity_wh


def test_battery_enabled_sends_every_limit():
    battery = BatteryConfig(
        enabled=True,
        capacity_wh=25600,
        charge_power_max_w=10600,
        discharge_power_max_w=10600,
        soc_min=0.05,
        soc_max=0.95,
    )
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["set_use_battery"] is True
    assert payload["battery_nominal_energy_capacity"] == 25600
    assert payload["battery_minimum_state_of_charge"] == 0.05
    # A fraction, matching EMHASS -- not the percentage Home Assistant reports.
    assert payload["soc_init"] == 0.098
    # Sent explicitly so the horizon's net-throughput pin targets the current
    # SOC rather than relying on EMHASS's own soc_init fallback.
    assert payload["soc_final"] == 0.098


def test_battery_export_defaults_to_allowed():
    """EMHASS's own default for set_nodischarge_to_grid is True, which quietly
    blocks the battery from ever selling. An untouched battery must override
    that so export works unless someone turns it off deliberately."""
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["set_nodischarge_to_grid"] is False


def test_battery_export_block_rides_through_to_emhass():
    battery = BatteryConfig(enabled=True, capacity_wh=25600, no_discharge_to_grid=True)
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["set_nodischarge_to_grid"] is True


def test_battery_new_grid_flags_default_off():
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["set_nocharge_from_grid"] is False
    assert payload["set_battery_first_priority"] is False
    assert payload["set_battery_dynamic"] is False
    assert payload["battery_dynamic_max"] == 0.9
    assert payload["battery_dynamic_min"] == -0.9


def test_battery_new_grid_flags_ride_through_to_emhass():
    battery = BatteryConfig(
        enabled=True,
        capacity_wh=25600,
        no_charge_from_grid=True,
        battery_first_priority=True,
        dynamic_enabled=True,
        dynamic_max=0.5,
        dynamic_min=-0.3,
    )
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["set_nocharge_from_grid"] is True
    assert payload["set_battery_first_priority"] is True
    assert payload["set_battery_dynamic"] is True
    assert payload["battery_dynamic_max"] == 0.5
    assert payload["battery_dynamic_min"] == -0.3


def test_battery_charge_derating_is_sent_when_configured():
    battery = BatteryConfig(
        enabled=True,
        capacity_wh=25600,
        charge_power_max_w=10000,
        charge_power_derating=((0.5, 0.84), (0.7, 0.42), (0.9, 0.23)),
    )
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["battery_charge_power_derating"] == [
        [0.5, 0.84],
        [0.7, 0.42],
        [0.9, 0.23],
    ]


def test_battery_charge_derating_is_cleared_when_empty():
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["battery_charge_power_derating"] == []


def test_battery_charge_derating_is_omitted_on_an_old_backend():
    battery = BatteryConfig(
        enabled=True,
        capacity_wh=25600,
        charge_power_derating=((0.5, 0.84),),
    )
    payload = build_payload(
        _inputs(battery=battery, soc_init=0.098, send_charge_power_derating=False)
    ).payload
    assert "battery_charge_power_derating" not in payload


def test_battery_cycle_costs_default_to_priced_discharge():
    """The shipped discharge weight has to reach EMHASS, or a round trip is
    planned as if the wear it causes were free."""
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["weight_battery_discharge"] == 0.02
    assert payload["weight_battery_charge"] == 0.0


def test_battery_cycle_costs_ride_through_to_emhass():
    battery = BatteryConfig(
        enabled=True,
        capacity_wh=25600,
        weight_battery_discharge=0.06,
        weight_battery_charge=0.01,
    )
    payload = build_payload(_inputs(battery=battery, soc_init=0.098)).payload
    assert payload["weight_battery_discharge"] == 0.06
    assert payload["weight_battery_charge"] == 0.01


def test_battery_soc_and_stress_costs_default_to_the_shipped_values():
    """The deficit pair is live at its default and must arrive as a real
    constraint; the surplus pair and stress cost stay inert (cost 0 means
    EMHASS never builds their constraints at all)."""
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(_inputs(battery=battery, soc_init=0.5)).payload
    assert payload["battery_soc_deficit_threshold"] == 0.10
    assert payload["battery_soc_deficit_cost"] == 0.05
    assert payload["battery_soc_surplus_threshold"] == 0.90
    assert payload["battery_soc_surplus_cost"] == 0.0
    assert payload["battery_stress_cost"] == 0.0
    assert payload["battery_stress_segments"] == 10


def test_battery_soc_and_stress_costs_ride_through_to_emhass():
    battery = BatteryConfig(
        enabled=True,
        capacity_wh=25600,
        soc_deficit_threshold=0.30,
        soc_deficit_cost=0.02,
        soc_surplus_threshold=0.85,
        soc_surplus_cost=0.03,
        stress_cost=0.05,
        stress_segments=16,
    )
    payload = build_payload(_inputs(battery=battery, soc_init=0.5)).payload
    assert payload["battery_soc_deficit_threshold"] == 0.30
    assert payload["battery_soc_deficit_cost"] == 0.02
    assert payload["battery_soc_surplus_threshold"] == 0.85
    assert payload["battery_soc_surplus_cost"] == 0.03
    assert payload["battery_stress_cost"] == 0.05
    assert payload["battery_stress_segments"] == 16


def test_stress_segments_stays_an_int():
    """EMHASS slices PWL segments with it, so a float would be a type error."""
    battery = BatteryConfig(enabled=True, capacity_wh=25600, stress_cost=0.05)
    payload = build_payload(_inputs(battery=battery, soc_init=0.5)).payload
    assert isinstance(payload["battery_stress_segments"], int)


def test_capacity_charge_is_sent_even_without_a_battery():
    """It prices peak *grid* import, which deferrable loads can shave on their
    own -- so it must not be gated behind set_use_battery the way the battery
    cost knobs are."""
    payload = build_payload(_inputs(flat_demand_charge_per_kw=45.0)).payload
    assert payload["set_use_battery"] is False
    assert payload["capacity_cost_per_kw"] == 45.0


def test_capacity_charge_defaults_to_a_no_op():
    payload = build_payload(_inputs()).payload
    assert payload["capacity_cost_per_kw"] == 0.0


def test_network_demand_charge_prices_the_peak_on_mpc():
    """A network profile's effective rate owns the field entirely -- the
    unrelated flat number must not leak through underneath it (see network_tariffs_plan.md's "Band adders applied twice" guardrail,
    the same doctrine applied to this field instead)."""
    payload = build_payload(
        _inputs(
            flat_demand_charge_per_kw=999.0,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            current_period_peak_w=3200.0,
        )
    ).payload
    assert payload["capacity_cost_per_kw"] == 45.0
    assert payload["current_period_peak"] == 3200


def test_network_demand_charge_is_zeroed_on_dayahead():
    """current_period_peak and the (not-yet-sent) window mask are MPC-only in
    EMHASS, so a day-ahead run would otherwise price the whole horizon's peak
    with neither -- the exact distortion the feature exists to remove."""
    payload = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            current_period_peak_w=3200.0,
        )
    ).payload
    assert payload["capacity_cost_per_kw"] == 0.0
    assert "current_period_peak" not in payload


def test_network_demand_charge_zeroed_rather_than_falling_back_when_not_priceable():
    """`demand_charge_rate_per_kw=None` with the flag still set is the
    coordinator's "configured, but not safely priceable right now" case
    (backend too old, or a real window on a backend with no window mask) --
    it must zero the field, not fall back to the manual number."""
    payload = build_payload(
        _inputs(
            flat_demand_charge_per_kw=999.0,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=None,
        )
    ).payload
    assert payload["capacity_cost_per_kw"] == 0.0


def test_current_period_peak_omitted_without_a_tracker_reading():
    payload = build_payload(
        _inputs(network_demand_charge_configured=True, demand_charge_rate_per_kw=45.0)
    ).payload
    assert payload["capacity_cost_per_kw"] == 45.0
    assert "current_period_peak" not in payload


def test_network_demand_charge_sends_the_window_mask_on_mpc():
    """Phase 5: capacity_charge_window, aligned like every other per-timestep
    array -- see docs/network_tariffs_plan.md, "The window mask"."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    window_start = now + HALF_HOUR
    window_end = now + 3 * HALF_HOUR
    payload = build_payload(
        _inputs(
            now=now,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            demand_charge_window=lambda when: window_start <= when < window_end,
        )
    ).payload
    mask = payload["capacity_charge_window"]
    assert len(mask) == DAY_STEPS
    assert mask[0] == 0.0
    assert mask[1] == 1.0
    assert mask[2] == 1.0
    assert mask[3] == 0.0


def test_window_mask_omitted_without_a_predicate():
    """An all-day window, or a backend the coordinator has not confirmed can
    mask it -- either way, nothing the priced peak needs a mask for."""
    payload = build_payload(
        _inputs(network_demand_charge_configured=True, demand_charge_rate_per_kw=45.0)
    ).payload
    assert "capacity_charge_window" not in payload


def test_window_mask_omitted_on_dayahead():
    """capacity_charge_window is MPC-only in EMHASS, same restriction as
    current_period_peak."""
    payload = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            demand_charge_window=lambda when: True,
        )
    ).payload
    assert "capacity_charge_window" not in payload


def test_window_mask_omitted_when_the_peak_cannot_be_priced():
    """demand_charge_window is only ever set by the coordinator alongside a
    non-None rate, but build_payload must not send a mask for a peak it is
    not pricing even if a stray predicate were passed."""
    payload = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=None,
            demand_charge_window=lambda when: True,
        )
    ).payload
    assert "capacity_charge_window" not in payload


def test_build_capacity_charge_window_mask_aligns_like_load_cost_forecast():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    mask = build_capacity_charge_window_mask(
        in_window=lambda when: when.hour == 11,
        start=now,
        step=HALF_HOUR,
        count=6,
    )
    assert mask == [0.0, 0.0, 1.0, 1.0, 0.0, 0.0]


# --- capacity_charge_interval_timesteps / _current_interval_history (Step 6) --


def test_capacity_interval_keys_sent_on_mpc_when_timesteps_greater_than_one():
    """The regression the feature exists for: a 60min tariff over a 15min
    step reaches EMHASS as N=4, alongside the spread history."""
    payload = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            capacity_interval_timesteps=4,
            capacity_interval_history_w=[600.0, 600.0, 600.0],
        )
    ).payload
    assert payload["capacity_charge_interval_timesteps"] == 4
    assert payload["capacity_charge_current_interval_history"] == [600, 600, 600]


def test_capacity_interval_history_values_are_rounded_to_whole_watts():
    payload = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            capacity_interval_timesteps=4,
            capacity_interval_history_w=[599.6, 600.4],
        )
    ).payload
    assert payload["capacity_charge_current_interval_history"] == [600, 600]


def test_capacity_interval_history_defaults_to_empty_list():
    """m == 0 (solving exactly at an interval boundary) -- None must not
    reach EMHASS as null."""
    payload = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            capacity_interval_timesteps=4,
        )
    ).payload
    assert payload["capacity_charge_current_interval_history"] == []


def test_capacity_interval_resets_to_one_without_interval_history():
    """An instantaneous tariff must not inherit a saved rolling interval."""
    payload = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            capacity_interval_history_w=[600.0],  # must be ignored at N=1
        )
    ).payload
    assert payload["capacity_charge_interval_timesteps"] == 1
    assert "capacity_charge_current_interval_history" not in payload


def test_capacity_interval_resets_on_dayahead():
    """Day-ahead clears inherited intervals without sending live history."""
    payload = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            capacity_interval_timesteps=4,
            capacity_interval_history_w=[600.0, 600.0, 600.0],
        )
    ).payload
    assert payload["capacity_charge_interval_timesteps"] == 1
    assert "capacity_charge_current_interval_history" not in payload


def test_k2_demand_charges_send_list_shaped_runtime_keys():
    """EMHASS 0.18.3 multi-component: only a list of two or more rates
    selects K>1. Every runtime key must be length K (or a shared scalar N)."""
    now = datetime(2026, 1, 14, 10, 0, tzinfo=UTC)

    def hoglast(when: datetime) -> bool:
        local = when.astimezone().replace(tzinfo=None) if when.tzinfo else when
        return 7 <= local.hour < 19 and local.weekday() < 5

    def laglast(when: datetime) -> bool:
        return not hoglast(when)

    payload = build_payload(
        _inputs(
            now=now,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=[35.0, 11.6667],
            current_period_peak_w=[6000.0, 4000.0],
            demand_charge_window=[hoglast, laglast],
            capacity_interval_timesteps=4,
            capacity_interval_history_w=[[500.0], []],
            horizon_steps=8,
            time_step_minutes=15,
        )
    ).payload
    assert payload["capacity_cost_per_kw"] == [35.0, 11.6667]
    assert payload["current_period_peak"] == [6000, 4000]
    assert isinstance(payload["capacity_charge_window"], list)
    assert len(payload["capacity_charge_window"]) == 2
    assert len(payload["capacity_charge_window"][0]) == 8
    assert payload["capacity_charge_interval_timesteps"] == 4
    assert payload["capacity_charge_current_interval_history"] == [[500], []]


def test_k1_still_sends_scalars_not_single_element_lists():
    """Even on a backend that accepts lists, Companion keeps K=1 byte-identical."""
    payload = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            current_period_peak_w=3200.0,
            capacity_interval_timesteps=4,
            capacity_interval_history_w=[600.0, 600.0],
        )
    ).payload
    assert payload["capacity_cost_per_kw"] == 45.0
    assert payload["current_period_peak"] == 3200
    assert payload["capacity_charge_interval_timesteps"] == 4
    assert payload["capacity_charge_current_interval_history"] == [600, 600]
    assert not isinstance(payload["capacity_cost_per_kw"], list)


def test_k2_mixed_interval_n_sends_list_of_n():
    payload = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=[35.0, 11.6667],
            current_period_peak_w=[0.0, 0.0],
            capacity_interval_timesteps=[4, 2],
            capacity_interval_history_w=[[100.0], [200.0]],
        )
    ).payload
    assert payload["capacity_charge_interval_timesteps"] == [4, 2]
    assert payload["capacity_charge_current_interval_history"] == [[100], [200]]


def test_window_mask_is_constant_across_every_completed_interval_span():
    """At N>1 EMHASS bills a whole interval at once, so a window boundary
    falling mid-interval is unrepresentable -- a profile's window must stay
    aligned to the tariff's own measurement interval, which build_payload
    itself cannot enforce but must not silently corrupt either. With an
    hour-aligned window over a 15min step (N=4, one interval per hour), every
    4-element span is either all-in or all-out."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    mask = build_capacity_charge_window_mask(
        in_window=lambda when: when.hour == 11,
        start=now,
        step=timedelta(minutes=15),
        count=8,  # two hours = two interval spans
    )
    interval_timesteps = 4
    for start in range(0, len(mask), interval_timesteps):
        span = mask[start : start + interval_timesteps]
        assert len(set(span)) == 1, f"span {span} straddles an interval boundary"


def test_compute_curtailment_is_sent_when_configured():
    """EMHASS produces no P_PV_curtailment column without it, so the plan-driven
    branch of decide_curtailment depends on this reaching the run."""
    grid = GridConfig(compute_curtailment=True)
    assert build_payload(_inputs(grid=grid)).payload["compute_curtailment"] is True

    grid = GridConfig(compute_curtailment=False)
    assert build_payload(_inputs(grid=grid)).payload["compute_curtailment"] is False


def test_compute_curtailment_is_disabled_when_unset():
    """Sending False here would override an add-on-side setting the user never
    asked us to touch -- an unset entry must stay silent instead."""
    assert build_payload(_inputs()).payload["compute_curtailment"] is False


# --- live grid limits ---------------------------------------------------------


def test_a_live_grid_limit_may_lower_the_configured_one():
    assert resolve_grid_limit(6800.0, 11000.0) == 6800.0


def test_a_live_grid_limit_may_never_raise_the_configured_one():
    """The static number is the connection's physical rating. A sensor built on
    the wrong fuse size may make the plan cautious; it must not be able to plan
    through a fuse."""
    assert resolve_grid_limit(20000.0, 11000.0) == 11000.0


def test_no_live_reading_leaves_the_configured_limit_alone():
    assert resolve_grid_limit(None, 11000.0, floor_w=3000.0) == 11000.0


def test_a_live_grid_limit_is_floored_at_what_must_be_served():
    """Below the load that flows regardless, EMHASS answers "infeasible"
    instead of answering with a smaller plan."""
    assert resolve_grid_limit(200.0, 11000.0, floor_w=3000.0) == 3000.0


def test_the_floor_never_beats_the_ceiling():
    """A house forecast above the connection's rating is a separate problem;
    it must not raise the limit past what the connection can do."""
    assert resolve_grid_limit(500.0, 4000.0, floor_w=9000.0) == 4000.0


def test_grid_limits_are_sent_as_whole_watts():
    """EMHASS keeps these as integers in its own config; a float only shows up
    as noise in its log. Rounded down, since the number is a fuse rating."""
    payload = build_payload(_inputs(grid_import_limit_w=6800.4, grid_export_limit_w=1500.9)).payload
    assert payload["maximum_power_from_grid"] == 6800
    assert payload["maximum_power_to_grid"] == 1500
    assert isinstance(payload["maximum_power_from_grid"], int)
    assert isinstance(payload["maximum_power_to_grid"], int)


def test_a_live_import_limit_reaches_the_payload():
    payload = build_payload(_inputs(grid_import_limit_w=6800.0)).payload
    assert payload["maximum_power_from_grid"] == 6800.0


def test_a_live_export_limit_reaches_the_payload():
    payload = build_payload(_inputs(grid_export_limit_w=1500.0)).payload
    assert payload["maximum_power_to_grid"] == 1500.0


def test_grid_limits_fall_back_to_the_configured_numbers():
    grid = GridConfig(import_max_w=11000.0, export_max_w=10000.0)
    payload = build_payload(_inputs(grid=grid)).payload
    assert payload["maximum_power_from_grid"] == 11000.0
    assert payload["maximum_power_to_grid"] == 10000.0


def test_the_import_floor_comes_from_the_forecast_peak():
    """The peak, not the mean: EMHASS's limit binds one timestep at a time."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    load = Series(
        [Point(now, 400.0), Point(now + HALF_HOUR, 4200.0), Point(now + 2 * HALF_HOUR, 700.0)]
    )
    result = build_payload(_inputs(load=load, grid_import_limit_w=100.0))
    assert result.payload["maximum_power_from_grid"] == 4200.0
    assert any("4200 W" in warning for warning in result.warnings)


def test_the_import_floor_ignores_forecast_points_before_the_run():
    """A load series commonly starts at local midnight; a peak that has already
    happened says nothing about what the plan has to serve."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    load = Series([Point(now - HALF_HOUR, 9000.0), Point(now, 500.0)])
    payload = build_payload(_inputs(load=load, grid_import_limit_w=800.0)).payload
    assert payload["maximum_power_from_grid"] == 800.0


def test_the_import_floor_uses_the_live_load_when_there_is_no_forecast():
    """The load profiles that let EMHASS build its own forecast hand us no
    series at all, which is exactly when this is the only floor available."""
    payload = build_payload(_inputs(load_live_w=2500.0, grid_import_limit_w=900.0)).payload
    assert payload["maximum_power_from_grid"] == 2500.0


def test_an_unfloored_live_import_limit_is_not_reported():
    """The warning marks a limit that could not be honoured, so a sensor doing
    its job must not produce one on every run."""
    result = build_payload(_inputs(load_live_w=2500.0, grid_import_limit_w=6800.0))
    assert not any("import limit" in warning for warning in result.warnings)


# --- the windowed capacity limit array (network tariffs, mechanism 3) --------


def test_no_capacity_ceiling_configured_keeps_the_plain_scalar():
    """The common case -- no network profile, or one with no capacity concern
    -- must keep sending the scalar every other grid-limit test expects."""
    payload = build_payload(_inputs()).payload
    assert payload["maximum_power_from_grid"] == 9000  # DEFAULT_GRID_IMPORT_MAX
    assert isinstance(payload["maximum_power_from_grid"], int)


def test_capacity_limit_only_lowers_timesteps_inside_its_window():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    window_start = now + HALF_HOUR
    window_end = now + 3 * HALF_HOUR
    result = build_payload(
        _inputs(
            now=now,
            capacity_limit_w=4000.0,
            capacity_limit_window=lambda when: window_start <= when < window_end,
        )
    )
    array = result.payload["maximum_power_from_grid"]
    assert isinstance(array, list)
    assert len(array) == DAY_STEPS
    assert array[0] == 9000  # before the window: the plain scalar
    assert array[1] == 4000  # inside the window: the ceiling
    assert array[2] == 4000
    assert array[3] == 9000  # after the window


def test_capacity_limit_array_length_matches_horizon_steps_on_mpc():
    result = build_payload(
        _inputs(capacity_limit_w=4000.0, capacity_limit_window=lambda when: True)
    )
    assert len(result.payload["maximum_power_from_grid"]) == DAY_STEPS


def test_capacity_limit_array_length_is_whole_days_on_dayahead():
    """Not horizon_steps -- the array covers delta_forecast_daily whole days,
    which rounds a short horizon up. See docs/network_tariffs_plan.md,
    "Mechanism 3"."""
    result = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            horizon_steps=1,
            capacity_limit_w=4000.0,
            capacity_limit_window=lambda when: True,
        )
    )
    assert (
        len(result.payload["maximum_power_from_grid"]) == DAY_STEPS
    )  # one whole day, 30-min steps


def test_capacity_limit_is_floored_at_its_own_timesteps_forecast_load():
    """The floor is that timestep's own forecast load, not the horizon's peak
    -- a per-timestep cap below one hour's own draw makes the whole run
    infeasible, and EMHASS answers infeasible for the entire problem."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    load = Series(
        [Point(now, 1000.0), Point(now + HALF_HOUR, 5000.0), Point(now + 2 * HALF_HOUR, 1000.0)]
    )
    result = build_payload(
        _inputs(
            now=now,
            load=load,
            capacity_limit_w=2000.0,
            capacity_limit_window=lambda when: True,
        )
    )
    array = result.payload["maximum_power_from_grid"]
    assert array[0] == 2000  # 1000 W forecast fits under the 2000 W ceiling
    assert array[1] == 5000  # 5000 W forecast raises this one timestep only
    assert array[2] == 2000
    assert any("raised above its target" in warning for warning in result.warnings)


def test_demand_fallback_ceiling_applies_only_when_the_peak_is_unpriced():
    result = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=None,
            demand_fallback_ceiling_w=3000.0,
            demand_window=lambda when: True,
        )
    )
    array = result.payload["maximum_power_from_grid"]
    assert isinstance(array, list)
    assert all(value == 3000 for value in array)


def test_demand_fallback_ceiling_is_inert_once_the_peak_is_priced():
    """Once the priced peak is safe to send, the ceiling fallback must not
    also apply -- the two are mutually exclusive degrees of the same
    mechanism (see docs/network_tariffs_plan.md, "Version gating")."""
    result = build_payload(
        _inputs(
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=45.0,
            demand_fallback_ceiling_w=3000.0,
            demand_window=lambda when: True,
        )
    )
    assert result.payload["maximum_power_from_grid"] == 9000
    assert isinstance(result.payload["maximum_power_from_grid"], int)


def test_capacity_ceilings_compose_as_the_tighter_of_both():
    """An explicit capacity_limit and the demand-window fallback can both be
    configured at once; the array takes whichever is lower at each timestep."""
    result = build_payload(
        _inputs(
            capacity_limit_w=5000.0,
            capacity_limit_window=lambda when: True,
            network_demand_charge_configured=True,
            demand_charge_rate_per_kw=None,
            demand_fallback_ceiling_w=3000.0,
            demand_window=lambda when: True,
        )
    )
    assert all(value == 3000 for value in result.payload["maximum_power_from_grid"])


def test_battery_cycle_costs_remain_static_with_no_battery():
    """Static costs are inert when the battery is disabled."""
    battery = BatteryConfig(enabled=False, weight_battery_discharge=0.06)
    payload = build_payload(_inputs(battery=battery)).payload
    assert payload["weight_battery_discharge"] == 0.06
    assert payload["weight_battery_charge"] == battery.weight_battery_charge
    assert payload["set_nodischarge_to_grid"] == battery.no_discharge_to_grid


def test_a_chosen_end_soc_replaces_the_pin_to_start():
    """terminal.decide_end_soc's target rides through as soc_final."""
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(_inputs(battery=battery, soc_init=0.098, soc_final=0.42)).payload
    assert payload["soc_init"] == 0.098
    assert payload["soc_final"] == 0.42


# --- battery lockout -----------------------------------------------------------


def _load(battery_lockout_windows=(), **overrides) -> DeferrableLoad:
    defaults = {
        "subentry_id": "l1",
        "name": "Test load",
        "nominal_power_w": 1000.0,
        "operating_hours": 2.0,
    }
    return DeferrableLoad(
        **{**defaults, **overrides}, battery_lockout_windows=battery_lockout_windows
    )


def test_battery_lockout_baseline_stays_a_float_with_no_flagged_load():
    battery = BatteryConfig(enabled=True, weight_battery_discharge=0.05)
    payload = build_payload(_inputs(battery=battery, loads=[_load()])).payload
    assert payload["weight_battery_discharge"] == 0.05
    assert isinstance(payload["weight_battery_discharge"], float)


@pytest.mark.parametrize("baseline", [0.2, [0.2] * DAY_STEPS])
def test_profile_weight_cannot_replace_lockout_penalty(baseline):
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    load = _load(battery_lockout_windows=((now, now + HALF_HOUR),))
    payload = build_payload(
        _inputs(
            battery=BatteryConfig(enabled=True),
            loads=[load],
            extra_settings={"weight_battery_discharge": baseline, "costfun": "self-consumption"},
        )
    ).payload
    weights = payload["weight_battery_discharge"]
    assert weights[0] == pytest.approx(100000)
    assert weights[1:] == [0.2] * (DAY_STEPS - 1)


@pytest.mark.usefixtures("stockholm_timezone")
@pytest.mark.parametrize(
    ("mode", "start", "end"), [("first", 2, 4), ("nearest", 1, 3), ("last", 1, 3)]
)
def test_load_windows_follow_requested_row_zero(mode, start, end):
    load = _load(earliest_start=time(11, 30), latest_end=time(12), operating_hours=0.25)
    payload = build_payload(
        _inputs(
            now=_local(2026, 7, 28, 11, 8),
            time_step_minutes=15,
            row_zero_mode=mode,
            loads=[load],
        )
    ).payload
    assert payload["start_timesteps_of_each_deferrable_load"] == [start]
    assert payload["end_timesteps_of_each_deferrable_load"] == [end]


def test_configured_pv_does_not_switch_off_when_forecast_is_empty():
    payload = build_payload(_inputs(use_pv=True, pv=Series.empty())).payload
    assert payload["set_use_pv"] is True
    assert (
        build_payload(_inputs(use_pv=True, extra_settings={"set_use_pv": False})).payload[
            "set_use_pv"
        ]
        is False
    )


def test_battery_lockout_omitted_when_battery_disabled():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    load = _load(battery_lockout_windows=((now, now + HALF_HOUR),))
    payload = build_payload(_inputs(battery=BatteryConfig(enabled=False), loads=[load])).payload
    assert payload["weight_battery_discharge"] == BatteryConfig().weight_battery_discharge


def test_battery_lockout_prices_exactly_the_flagged_steps():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    battery = BatteryConfig(enabled=True, weight_battery_discharge=0.05)
    load = _load(battery_lockout_windows=((now + HALF_HOUR * 2, now + HALF_HOUR * 4),))
    payload = build_payload(_inputs(battery=battery, loads=[load])).payload
    weights = payload["weight_battery_discharge"]
    assert len(weights) == DAY_STEPS
    assert weights[:2] == [0.05, 0.05]
    assert weights[2] == pytest.approx(100.0)
    assert weights[3] == pytest.approx(100.0)
    assert all(value == 0.05 for value in weights[4:])


def test_battery_lockout_price_derived_from_horizon_buy_price():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    battery = BatteryConfig(enabled=True)
    load = _load(battery_lockout_windows=((now, now + HALF_HOUR),))
    buy_price = _series(now, 24, 6.0)
    payload = build_payload(_inputs(battery=battery, loads=[load], buy_price=buy_price)).payload
    assert payload["weight_battery_discharge"][0] == pytest.approx(600.0)


def test_battery_lockout_price_scales_for_self_consumption():
    """EMHASS's self-consumption bigM marks grid up 1000x; lockout must match.

    Without the markup a 100x max-buy lockout still loses ~10:1 to grid and the
    battery keeps feeding the flagged load — the live failure mode under
    costfun=self-consumption.
    """
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    battery = BatteryConfig(enabled=True)
    load = _load(battery_lockout_windows=((now, now + HALF_HOUR),))
    buy_price = _series(now, 24, 6.0)
    payload = build_payload(
        _inputs(
            battery=battery,
            loads=[load],
            buy_price=buy_price,
            cost_fun="self-consumption",
        )
    ).payload
    assert payload["weight_battery_discharge"][0] == pytest.approx(600_000.0)


def test_battery_lockout_price_floors_with_no_price_series():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    battery = BatteryConfig(enabled=True)
    load = _load(battery_lockout_windows=((now, now + HALF_HOUR),))
    payload = build_payload(_inputs(battery=battery, loads=[load])).payload
    assert payload["weight_battery_discharge"][0] == pytest.approx(100.0)


def test_battery_lockout_self_consumption_floor_also_scales():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    battery = BatteryConfig(enabled=True)
    load = _load(battery_lockout_windows=((now, now + HALF_HOUR),))
    payload = build_payload(
        _inputs(battery=battery, loads=[load], cost_fun="self-consumption")
    ).payload
    assert payload["weight_battery_discharge"][0] == pytest.approx(100_000.0)


def test_battery_lockout_unions_across_two_flagged_loads():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    battery = BatteryConfig(enabled=True, weight_battery_discharge=0.05)
    load_a = _load(subentry_id="a", battery_lockout_windows=((now, now + HALF_HOUR),))
    load_b = _load(
        subentry_id="b",
        battery_lockout_windows=((now + HALF_HOUR * 5, now + HALF_HOUR * 6),),
    )
    payload = build_payload(_inputs(battery=battery, loads=[load_a, load_b])).payload
    weights = payload["weight_battery_discharge"]
    assert weights[0] == pytest.approx(100.0)
    assert weights[5] == pytest.approx(100.0)
    assert weights[1] == 0.05
    assert weights[6] == 0.05


def test_battery_lockout_array_length_matches_capacity_array_steps_on_dayahead():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    battery = BatteryConfig(enabled=True)
    load = _load(battery_lockout_windows=((now, now + HALF_HOUR),))
    result = build_payload(_inputs(action=ACTION_DAYAHEAD, battery=battery, loads=[load]))
    # delta_forecast_daily rounds up to 1 whole day at 30-minute resolution.
    assert len(result.payload["weight_battery_discharge"]) == 48


# --- hybrid inverter -----------------------------------------------------------


def test_hybrid_inverter_disabled_still_sends_static_baseline():
    """Disabled must still assert the flag -- never leave it to EMHASS's own
    persisted config.json, the same reasoning as the battery flag above."""
    payload = build_payload(_inputs(hybrid_inverter=HybridInverterConfig(enabled=False))).payload
    assert payload["inverter_is_hybrid"] is False
    assert payload["inverter_ac_output_max"] == HybridInverterConfig().ac_output_max_w


def test_hybrid_inverter_enabled_sends_every_limit():
    hybrid = HybridInverterConfig(
        enabled=True,
        ac_output_max_w=5000,
        ac_input_max_w=6000,
        efficiency_dc_ac=0.97,
        efficiency_ac_dc=0.98,
    )
    payload = build_payload(_inputs(hybrid_inverter=hybrid)).payload
    assert payload["inverter_is_hybrid"] is True
    assert payload["inverter_ac_output_max"] == 5000
    assert payload["inverter_ac_input_max"] == 6000
    assert payload["inverter_efficiency_dc_ac"] == 0.97
    assert payload["inverter_efficiency_ac_dc"] == 0.98


def test_no_deferrable_loads_is_a_valid_configuration():
    payload = build_payload(_inputs()).payload
    assert payload["number_of_deferrable_loads"] == 0


@pytest.mark.usefixtures("stockholm_timezone")
def test_deferrable_arrays_are_parallel_to_load_order():
    """Every per-load array must line up with ``load_order`` index for index.

    ``load_order[k]`` is what tells the rest of the integration which subentry
    owns EMHASS's ``P_deferrable{k}`` column. If the arrays and that list ever
    disagree, each load silently gets another load's schedule.
    """
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=2000,
            operating_hours=2,
            semi_continuous=True,
        ),
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            operating_hours=3,
            semi_continuous=False,
            current_state=True,
        ),
    ]
    result = build_payload(_inputs(loads=loads))
    payload = result.payload

    # build_payload preserves the order it is given; choosing that order is the
    # coordinator's job, so that it stays stable across runs.
    assert result.load_order == ["dishwasher", "car"]
    assert payload["number_of_deferrable_loads"] == 2

    car = result.load_order.index("car")
    assert payload["nominal_power_of_deferrable_loads"][car] == 11000
    assert payload["operating_hours_of_each_deferrable_load"][car] == 3
    assert payload["treat_deferrable_load_as_semi_cont"][car] is False
    assert payload["def_current_state"][car] is True

    for key in (
        "nominal_power_of_deferrable_loads",
        "minimum_power_of_deferrable_loads",
        "operating_hours_of_each_deferrable_load",
        "operating_timesteps_of_each_deferrable_load",
        "start_timesteps_of_each_deferrable_load",
        "end_timesteps_of_each_deferrable_load",
        "treat_deferrable_load_as_semi_cont",
        "set_deferrable_load_single_constant",
        "set_deferrable_startup_penalty",
        "set_deferrable_max_startups",
        "def_minimum_on_time",
        "def_minimum_off_time",
        "def_current_state",
        "def_current_operating_timesteps",
        "def_current_on_timesteps",
        "def_current_off_timesteps",
        "deferrable_load_max_cost",
    ):
        assert len(payload[key]) == len(result.load_order), key


# --- operating hours must land on timestep boundaries ------------------------


@pytest.mark.parametrize(
    ("hours", "step_minutes", "expected_steps"),
    [
        (2, 30, 4),
        (2, 15, 8),
        (0, 30, 0),
        # Rounds to the nearest step ...
        (2.6, 30, 5),
        (0.4, 30, 1),
        # ... except that a non-zero request never rounds down to "never run".
        (0.1, 30, 1),
        (0.01, 60, 1),
    ],
)
def test_operating_hours_become_whole_timesteps(hours, step_minutes, expected_steps):
    assert operating_timesteps(hours, step_minutes) == expected_steps


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_run_time_off_the_timestep_grid_is_quantised_and_reported():
    """EMHASS enforces `sum(p) * dt == nominal * hours` as an equality.

    A semi-continuous load can only draw 0 or exactly its nominal power, so
    2.6 h at a 30-minute step has no solution at all -- EMHASS reports an
    infeasible problem rather than rounding. Quantising here is what keeps that
    from happening, and the warning is what stops it being a silent change.
    """
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            operating_hours=2.6,
            semi_continuous=True,
        )
    ]
    result = build_payload(_inputs(loads=loads))

    assert result.payload["operating_hours_of_each_deferrable_load"] == [2.5]
    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [5]
    assert any("2.5 h" in warning for warning in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_run_time_already_on_the_grid_is_not_reported():
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher", name="Dishwasher", nominal_power_w=2000, operating_hours=2
        )
    ]
    result = build_payload(_inputs(loads=loads))

    assert result.payload["operating_hours_of_each_deferrable_load"] == [2.0]
    assert result.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_an_off_grid_surplus_budget_is_quantised_without_a_warning():
    """A surplus load's hours are credit_wh / nominal_w -- essentially never on
    a timestep boundary. Unlike a user-typed value, that is not a mistake worth
    reporting on every solve, so the warning is skipped here even though the
    quantisation itself still happens."""
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            operating_hours=2.6,
            semi_continuous=True,
            hours_from_surplus_budget=True,
        )
    ]
    result = build_payload(_inputs(loads=loads))

    assert result.payload["operating_hours_of_each_deferrable_load"] == [2.5]
    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [5]
    assert result.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_exact_timesteps_are_sent_only_for_mpc():
    """EMHASS honours this key only on the branch that takes a prediction
    horizon (utils.treat_runtimeparams); it is absent from associations.csv, so
    the day-ahead request has to make do with the quantised hours."""
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher", name="Dishwasher", nominal_power_w=2000, operating_hours=2
        )
    ]

    mpc = build_payload(_inputs(loads=loads, action=ACTION_MPC)).payload
    dayahead = build_payload(_inputs(loads=loads, action=ACTION_DAYAHEAD)).payload

    assert mpc["operating_timesteps_of_each_deferrable_load"] == [4]
    assert "operating_timesteps_of_each_deferrable_load" not in dayahead
    assert dayahead["operating_hours_of_each_deferrable_load"] == [2.0]


# --- minimum power -----------------------------------------------------------


@pytest.mark.usefixtures("stockholm_timezone")
def test_minimum_power_is_sent_per_load():
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            minimum_power_w=1380,
            operating_hours=3,
            semi_continuous=False,
        )
    ]
    payload = build_payload(_inputs(loads=loads)).payload
    assert payload["minimum_power_of_deferrable_loads"] == [1380]


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_minimum_power_above_nominal_is_clamped():
    """A floor above the ceiling leaves no feasible power at all, and EMHASS
    reports that as an infeasible problem naming no load in particular."""
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=3000,
            minimum_power_w=5000,
            operating_hours=1,
            semi_continuous=False,
        )
    ]
    result = build_payload(_inputs(loads=loads))

    assert result.payload["minimum_power_of_deferrable_loads"] == [3000]
    assert any("minimum power" in warning for warning in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_overhead_power_and_power_change_cost_sent_on_0_21_0():
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            minimum_power_w=1380,
            overhead_power_w=250,
            operating_hours=3,
            semi_continuous=False,
            power_change_cost=0.05,
        ),
        DeferrableLoad(
            subentry_id="washer",
            name="Washer",
            nominal_power_w=2000,
            minimum_power_w=500,
            overhead_power_w=100,
            operating_hours=2,
            semi_continuous=True,
            power_change_cost=0.2,
        ),
        DeferrableLoad(
            subentry_id="parked",
            name="Parked",
            nominal_power_w=7000,
            minimum_power_w=1400,
            overhead_power_w=200,
            operating_hours=2,
            semi_continuous=False,
            power_change_cost=0.1,
            wants_to_run=False,
        ),
    ]
    result = build_payload(_inputs(loads=loads, backend_version="0.21.0"))

    assert result.payload["overhead_power_of_deferrable_loads"] == [250.0, 0.0, 0.0]
    assert result.payload["deferrable_power_change_cost"] == [0.05, 0.0, 0.0]
    assert not any("overhead" in w.lower() or "power change" in w.lower() for w in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
@pytest.mark.parametrize("version", [None, "0.20.0"])
def test_overhead_power_and_power_change_cost_omitted_below_0_21_0(version):
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            minimum_power_w=1380,
            overhead_power_w=250,
            operating_hours=3,
            semi_continuous=False,
            power_change_cost=0.05,
        )
    ]
    result = build_payload(_inputs(loads=loads, backend_version=version))

    assert "overhead_power_of_deferrable_loads" not in result.payload
    assert "deferrable_power_change_cost" not in result.payload
    assert any("Overhead power" in warning and "0.21.0" in warning for warning in result.warnings)
    assert any(
        "Power change cost" in warning and "0.21.0" in warning for warning in result.warnings
    )


@pytest.mark.usefixtures("stockholm_timezone")
def test_overhead_power_not_below_minimum_power_is_ignored_with_warning():
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            minimum_power_w=250,
            overhead_power_w=250,
            operating_hours=2,
            semi_continuous=False,
        )
    ]
    result = build_payload(_inputs(loads=loads, backend_version="0.21.0"))

    assert result.payload["overhead_power_of_deferrable_loads"] == [0.0]
    assert any("overhead power" in warning for warning in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_availability_fit_check_accounts_for_overhead_on_capped_steps():
    """With 4 kW nominal, 1 kW overhead, and two 30-min slots capped at 2 kW,
    gross availability sums to 1.0 step, but net energy delivery is only 2/3 of
    a step. Companion must park the load on 0.21.0+ rather than sending an
    infeasible MPC problem to EMHASS."""
    from custom_components.emhass_companion.load_availability import WeeklyAvailability

    # _inputs() starts at 2026-07-28 10:00 UTC = 12:00 Stockholm (Tuesday).
    # Allow only 12:00-13:00 (two 30-min slots) capped at 2000 W.
    schedule = WeeklyAvailability.parse(
        {"tuesday": [{"from": "12:00", "to": "13:00", "data": {"max_power_w": 2000.0}}]},
        nominal=4000.0,
    )
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=4000,
            minimum_power_w=1500,
            overhead_power_w=1000,
            operating_hours=0.5,  # 1 step
            semi_continuous=False,
        )
    ]
    base_inputs = _inputs(
        loads=loads,
        backend_version="0.21.0",
        load_availability={"car": schedule},
        load_power_controls={"car"},
    )
    result = build_payload(base_inputs)

    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [0]
    assert result.payload["def_availability"][0][:2] == [0.5, 0.5]
    assert any("cannot fit" in warning for warning in result.warnings)

    # Below 0.21.0, overhead is not sent so gross 0.5 + 0.5 = 1.0 step still fits.
    legacy = build_payload(
        _inputs(
            loads=loads,
            backend_version="0.20.0",
            load_availability={"car": schedule},
            load_power_controls={"car"},
        )
    )
    assert legacy.payload["operating_timesteps_of_each_deferrable_load"] == [1]


@pytest.mark.usefixtures("stockholm_timezone")
def test_repeat_window_row_surfaces_invalid_overhead_warning_when_today_is_parked():
    """When today's window has already closed (parking row 0 before overhead
    validation), tomorrow's emitted repeat row must still warn about invalid
    overhead."""
    # _inputs() starts at 12:00 Stockholm; 11:00-12:30 leaves only 30 min today
    # (< 1 h needed, so row 0 parks before overhead validation), while tomorrow's
    # full 90-min window emits a second row.
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            minimum_power_w=250,
            overhead_power_w=250,
            operating_hours=1,
            earliest_start=time(11, 0),
            latest_end=time(12, 30),
            semi_continuous=False,
            repeats_daily=True,
        )
    ]
    result = build_payload(_inputs(loads=loads, backend_version="0.21.0", horizon_steps=72))

    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [0, 2]
    assert result.payload["overhead_power_of_deferrable_loads"] == [0.0, 0.0]
    assert sum("overhead power" in warning for warning in result.warnings) == 1


@pytest.mark.usefixtures("stockholm_timezone")
def test_max_startups_is_sent_per_load():
    loads = [
        DeferrableLoad(
            subentry_id="heatpump",
            name="Heat pump",
            nominal_power_w=3000,
            operating_hours=4,
            max_startups=2,
        )
    ]
    payload = build_payload(_inputs(loads=loads)).payload
    assert payload["set_deferrable_max_startups"] == [2]


@pytest.mark.usefixtures("stockholm_timezone")
def test_minimum_on_off_time_is_converted_to_timesteps():
    """Minutes in, timesteps out -- reusing operating_timesteps() gives the
    same 0-stays-0, nonzero-floors-at-1-step semantics as operating hours."""
    loads = [
        DeferrableLoad(
            subentry_id="heatpump",
            name="Heat pump",
            nominal_power_w=3000,
            operating_hours=4,
            minimum_on_time_minutes=45,
            minimum_off_time_minutes=6,
        )
    ]
    payload = build_payload(_inputs(loads=loads, time_step_minutes=30)).payload
    # 45 min at a 30-minute step rounds to 1.5 steps -> 2; 6 min is nonzero so
    # it floors at 1 step rather than vanishing.
    assert payload["def_minimum_on_time"] == [2]
    assert payload["def_minimum_off_time"] == [1]


@pytest.mark.usefixtures("stockholm_timezone")
def test_minimum_on_off_time_zero_stays_zero():
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher", name="Dishwasher", nominal_power_w=2000, operating_hours=2
        )
    ]
    payload = build_payload(_inputs(loads=loads)).payload
    assert payload["def_minimum_on_time"] == [0]
    assert payload["def_minimum_off_time"] == [0]


@pytest.mark.usefixtures("stockholm_timezone")
def test_current_on_off_timesteps_pass_through_per_load():
    loads = [
        DeferrableLoad(
            subentry_id="heatpump",
            name="Heat pump",
            nominal_power_w=3000,
            operating_hours=4,
            current_on_timesteps=3,
            current_off_timesteps=0,
        )
    ]
    payload = build_payload(_inputs(loads=loads)).payload
    assert payload["def_current_on_timesteps"] == [3]
    assert payload["def_current_off_timesteps"] == [0]


# --- deferrable load groups ---------------------------------------------------


@pytest.mark.usefixtures("stockholm_timezone")
def test_load_group_names_resolve_by_load_order_position():
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher", name="Dishwasher", nominal_power_w=2000, operating_hours=2
        ),
        DeferrableLoad(subentry_id="car", name="Car", nominal_power_w=11000, operating_hours=3),
        DeferrableLoad(
            subentry_id="heater", name="Heater", nominal_power_w=1500, operating_hours=1
        ),
    ]
    groups = [
        DeferrableLoadGroup(
            subentry_id="group1",
            name="Fuse box",
            load_subentry_ids=("car", "heater"),
            max_power_w=3500,
        )
    ]
    payload = build_payload(_inputs(loads=loads, load_groups=groups)).payload

    assert payload["deferrable_load_groups"] == [
        {"names": ["deferrable1", "deferrable2"], "mutual_exclusion": False, "max_power": 3500}
    ]


@pytest.mark.usefixtures("stockholm_timezone")
def test_load_group_referencing_a_deleted_load_drops_it_with_a_warning():
    loads = [
        DeferrableLoad(subentry_id="car", name="Car", nominal_power_w=11000, operating_hours=3),
        DeferrableLoad(
            subentry_id="heater", name="Heater", nominal_power_w=1500, operating_hours=1
        ),
    ]
    groups = [
        DeferrableLoadGroup(
            subentry_id="group1",
            name="Fuse box",
            load_subentry_ids=("car", "heater", "no-longer-exists"),
            max_power_w=3500,
        )
    ]
    result = build_payload(_inputs(loads=loads, load_groups=groups))

    assert result.payload["deferrable_load_groups"] == [
        {"names": ["deferrable0", "deferrable1"], "mutual_exclusion": False, "max_power": 3500}
    ]
    assert any("no longer exists" in warning for warning in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_load_group_with_fewer_than_two_valid_members_is_dropped():
    loads = [
        DeferrableLoad(subentry_id="car", name="Car", nominal_power_w=11000, operating_hours=3),
    ]
    groups = [
        DeferrableLoadGroup(
            subentry_id="group1",
            name="Fuse box",
            load_subentry_ids=("car", "gone1", "gone2"),
            max_power_w=3500,
        )
    ]
    result = build_payload(_inputs(loads=loads, load_groups=groups))

    assert result.payload["deferrable_load_groups"] == []
    assert any("dropping the group" in warning for warning in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_load_group_mutual_exclusion_omits_max_power_when_unset():
    loads = [
        DeferrableLoad(subentry_id="car", name="Car", nominal_power_w=11000, operating_hours=3),
        DeferrableLoad(
            subentry_id="heater", name="Heater", nominal_power_w=1500, operating_hours=1
        ),
    ]
    groups = [
        DeferrableLoadGroup(
            subentry_id="group1",
            name="Fuse box",
            load_subentry_ids=("car", "heater"),
            mutual_exclusion=True,
        )
    ]
    payload = build_payload(_inputs(loads=loads, load_groups=groups)).payload

    assert payload["deferrable_load_groups"] == [
        {"names": ["deferrable0", "deferrable1"], "mutual_exclusion": True}
    ]


@pytest.mark.usefixtures("stockholm_timezone")
def test_no_load_groups_configured_sends_no_key_at_all():
    loads = [
        DeferrableLoad(subentry_id="car", name="Car", nominal_power_w=11000, operating_hours=3),
    ]
    payload = build_payload(_inputs(loads=loads)).payload
    assert payload["deferrable_load_groups"] == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_deferrable_load_max_cost_is_disabled_but_correctly_sized():
    """Companion has no per-load max-cost feature -- but must still send this.

    EMHASS's optimisation.py indexes this list with no bounds check, unlike
    every sibling array (all `k < len(...)` guarded). Leaving it to whatever is
    persisted in EMHASS's own config is how a load count increase turns into an
    uncaught IndexError and a 500 on every optimisation, rather than the clean
    "unlimited" behaviour a missing key would give.
    """
    loads = [
        DeferrableLoad(
            subentry_id=f"load{i}", name=f"Load {i}", nominal_power_w=1000, operating_hours=1
        )
        for i in range(3)
    ]
    payload = build_payload(_inputs(loads=loads)).payload

    assert payload["deferrable_load_max_cost"] == [0.0, 0.0, 0.0]


def test_a_load_that_wants_nothing_is_parked_rather_than_dropped():
    """Dropping it renumbered every load after it, so no automation or
    dashboard could refer to "deferrable 1" and mean anything durable."""
    loads = [
        DeferrableLoad(subentry_id="a", name="On", nominal_power_w=1000, operating_hours=1),
        DeferrableLoad(
            subentry_id="b",
            name="Off",
            nominal_power_w=2000,
            operating_hours=1,
            wants_to_run=False,
        ),
    ]
    result = build_payload(_inputs(loads=loads))
    payload = result.payload

    assert payload["number_of_deferrable_loads"] == 2
    assert result.load_order == ["a", "b"]
    # Parked: no run time, and nothing left that could make it run anyway.
    assert payload["operating_hours_of_each_deferrable_load"] == [1.0, 0.0]
    assert payload["operating_timesteps_of_each_deferrable_load"] == [2, 0]
    assert payload["def_current_state"] == [False, False]
    assert payload["def_current_operating_timesteps"] == [0, 0]
    # The rating stays truthful; EMHASS wants a positive power per load.
    assert payload["nominal_power_of_deferrable_loads"] == [1000, 2000]


def test_a_parked_load_never_contradicts_its_zero_hours():
    """Telling EMHASS a load is running, or has already run, while demanding it
    total zero energy is a contradiction -- and EMHASS answers a contradiction
    by declaring the whole problem infeasible."""
    loads = [
        DeferrableLoad(
            subentry_id="a",
            name="Off but running",
            nominal_power_w=2000,
            operating_hours=2,
            wants_to_run=False,
            current_state=True,
            current_power_w=2000.0,
            completed_timesteps=3,
            minimum_power_w=1500.0,
            single_constant=True,
        ),
    ]
    payload = build_payload(_inputs(loads=loads)).payload
    assert payload["def_current_state"] == [False]
    assert payload["def_current_operating_timesteps"] == [0]
    assert payload["minimum_power_of_deferrable_loads"] == [0.0]
    assert payload["set_deferrable_load_single_constant"] == [False]
    assert payload["operating_hours_of_each_deferrable_load"] == [0.0]


def test_a_parked_load_produces_no_warnings_about_its_window():
    """Its window is not being honoured, so complaining about it is noise."""
    loads = [
        DeferrableLoad(
            subentry_id="a",
            name="Off",
            nominal_power_w=1000,
            operating_hours=3,
            wants_to_run=False,
            earliest_start=time(22, 0),
            latest_end=time(23, 0),
        ),
    ]
    assert build_payload(_inputs(loads=loads)).warnings == []


# --- a currently-running single-constant load whose window moved on ----------


def test_a_currently_running_single_constant_load_is_not_pinned_to_a_future_window():
    """EMHASS pins a currently-on single-constant load to run from t=0 for its
    full requested duration, widening the window mask to make room -- an
    unbroken block can't be split. That is right when the window still covers
    now, but wrong when it has moved on: the load would be pinned to a fresh
    run it has no business starting immediately. Asking for 0 hours this cycle
    avoids the pin; the later block gets asked for normally once "now" reaches
    it.
    """
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    loads = [
        DeferrableLoad(
            subentry_id="pool",
            name="Pool",
            nominal_power_w=850,
            operating_hours=3,
            single_constant=True,
            current_state=True,
            current_power_w=850.0,
            start_at=now + timedelta(hours=2),
        ),
    ]
    result = build_payload(_inputs(now=now, loads=loads))
    payload = result.payload

    assert payload["operating_hours_of_each_deferrable_load"] == [0.0]
    assert payload["operating_timesteps_of_each_deferrable_load"] == [0]
    assert any("asking for 0 hours" in warning for warning in result.warnings)
    # Zero hours is necessary but not sufficient: Block A's pin is gated on
    # def_current_state and def_current_power is a hard equality on timestep
    # 0 whatever the operating requirement, so the load has to be parked
    # outright rather than merely zeroed.
    assert payload["def_current_state"] == [False]
    assert "def_current_power" not in payload
    assert payload["def_current_operating_timesteps"] == [0]
    assert payload["set_deferrable_load_single_constant"] == [False]


def test_a_currently_running_single_constant_load_keeps_its_hours_when_the_window_covers_now():
    """No change for the ordinary case: the window already covers now, so the
    pin is simply continuing the block that opened it."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    loads = [
        DeferrableLoad(
            subentry_id="pool",
            name="Pool",
            nominal_power_w=850,
            operating_hours=3,
            single_constant=True,
            current_state=True,
            current_power_w=850.0,
        ),
    ]
    result = build_payload(_inputs(now=now, loads=loads))

    assert result.payload["operating_hours_of_each_deferrable_load"] == [3.0]
    assert result.warnings == []


def test_a_future_window_only_zeroes_hours_for_single_constant_loads():
    """A non-single-constant load has no pin to avoid -- EMHASS's own
    current-power mechanism only ever forces a single timestep for it, not a
    fresh multi-hour block, so its hours are left alone."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=3000,
            operating_hours=3,
            single_constant=False,
            current_state=True,
            current_power_w=3000.0,
            start_at=now + timedelta(hours=2),
        ),
    ]
    payload = build_payload(_inputs(now=now, loads=loads)).payload

    assert payload["operating_hours_of_each_deferrable_load"] == [3.0]


def test_a_future_window_only_zeroes_hours_when_actually_running():
    """A load that has not started yet has no pin to avoid either -- it is
    not "currently on", so its future window is the ordinary, correct way to
    ask for it."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    loads = [
        DeferrableLoad(
            subentry_id="pool",
            name="Pool",
            nominal_power_w=850,
            operating_hours=3,
            single_constant=True,
            current_state=False,
            start_at=now + timedelta(hours=2),
        ),
    ]
    payload = build_payload(_inputs(now=now, loads=loads)).payload

    assert payload["operating_hours_of_each_deferrable_load"] == [3.0]


def test_a_window_opening_beyond_the_horizon_parks_the_load_instead_of_freeing_it():
    """0 is EMHASS's sentinel for "may start immediately", the same index a
    beyond-horizon window gets clamped to. Passing hours through with that
    index would let a quiet-hours load run mid-day on a short MPC horizon
    that can't see as far as its window -- it must be parked instead."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=1500,
            operating_hours=2,
            earliest_start=time(22, 0),
            latest_end=time(6, 0),
        ),
    ]
    # 4 steps of 30 minutes reaches 12:00 -- nowhere near tonight's 22:00.
    result = build_payload(_inputs(now=now, loads=loads, horizon_steps=4))
    payload = result.payload

    assert payload["operating_hours_of_each_deferrable_load"] == [0.0]
    assert payload["operating_timesteps_of_each_deferrable_load"] == [0]
    assert any("will not be scheduled to run this cycle" in warning for warning in result.warnings)
    # Parked, not merely zeroed -- same reasoning as the single-constant case.
    assert payload["def_current_state"] == [False]
    assert "def_current_power" not in payload
    assert payload["def_current_operating_timesteps"] == [0]


def test_a_zero_houred_load_is_parked_as_thoroughly_as_a_disabled_one():
    """Both routes to "ask for nothing this cycle" must clear the current-state
    trio, not just the hours.

    `_park` exists because telling EMHASS a load is running, or has already
    run, while demanding it total zero energy is the contradiction it answers
    by declaring the *whole problem* infeasible. `_describe` has two branches
    that reach the same "ask for nothing" conclusion -- a window past the
    horizon, and a running single-constant load whose window has moved on --
    and both have to land in the same place, or they reintroduce exactly the
    t=0 pin that def_current_power and the min-on-time remainder were already
    closed against.
    """
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    beyond_horizon = DeferrableLoad(
        subentry_id="dishwasher",
        name="Dishwasher",
        nominal_power_w=1500,
        operating_hours=2,
        earliest_start=time(22, 0),
        latest_end=time(6, 0),
        current_state=True,
        current_power_w=1500.0,
        completed_timesteps=2,
        minimum_on_time_minutes=60,
        current_on_timesteps=1,
    )
    moved_on = DeferrableLoad(
        subentry_id="pool",
        name="Pool",
        nominal_power_w=850,
        operating_hours=3,
        single_constant=True,
        current_state=True,
        current_power_w=850.0,
        completed_timesteps=2,
        minimum_on_time_minutes=60,
        current_on_timesteps=1,
        start_at=now + timedelta(hours=2),
    )
    for load in (beyond_horizon, moved_on):
        payload = build_payload(_inputs(now=now, loads=[load], horizon_steps=4)).payload
        assert payload["operating_hours_of_each_deferrable_load"] == [0.0], load.name
        assert payload["def_current_state"] == [False], load.name
        assert payload["def_current_operating_timesteps"] == [0], load.name
        assert payload["def_minimum_on_time"] == [0], load.name
        assert payload["def_current_on_timesteps"] == [0], load.name
        assert payload["set_deferrable_load_single_constant"] == [False], load.name
        # Omitted entirely rather than sent as zero: the key is only emitted
        # when some load actually reports commanded power.
        assert "def_current_power" not in payload, load.name


def test_profile_settings_can_override_defaults():
    """A "no solar" profile must be able to switch PV modelling off."""
    payload = build_payload(_inputs(extra_settings={"set_use_pv": False})).payload
    assert payload["set_use_pv"] is False


# --- deadlines, and their intersection with the window ------------------------


def _window(**overrides):
    kwargs = {
        "name": "Dishwasher",
        "earliest": None,
        "latest": None,
        "deadline": None,
        "grid_start": _local(2026, 7, 28, 20),
        "step": HALF_HOUR,
        "horizon_steps": DAY_STEPS,
        "operating_steps": 4,
    }
    return resolve_load_window(**{**kwargs, **overrides})


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_deadline_alone_bounds_the_end():
    # Requested at 20:00, within 4h -> may run from now until 00:00 (8 steps).
    window = _window(deadline=_local(2026, 7, 29, 0))
    assert (window.start_index, window.end_index) == (0, 8)
    assert window.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_deadline_and_a_window_intersect():
    """Quiet hours from 22:00 plus "within 6h" of a 20:00 request: the load may
    run between 22:00 and 02:00, and both constraints are real."""
    window = _window(earliest=time(22, 0), latest=time(6, 0), deadline=_local(2026, 7, 29, 2))
    assert (window.start_index, window.end_index) == (4, 12)


@pytest.mark.usefixtures("stockholm_timezone")
def test_the_window_still_binds_when_there_is_no_deadline():
    window = _window(earliest=time(22, 0), latest=time(6, 0))
    assert (window.start_index, window.end_index) == (4, 20)


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_deadline_before_the_window_opens_wins_and_says_so():
    """An explicit, dated request beats a standing preference. A request that
    silently does nothing for two hours is worse than one that breaks quiet
    hours audibly."""
    window = _window(
        earliest=time(22, 0),
        latest=time(6, 0),
        deadline=_local(2026, 7, 28, 21),
        operating_steps=2,
    )
    assert (window.start_index, window.end_index) == (0, 2)
    assert any("before its time window opens" in warning for warning in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_passed_deadline_is_scheduled_asap_not_whenever():
    """Falling through to EMHASS's 0 would turn a missed deadline into
    "unconstrained", which is the one answer nobody asked for."""
    window = _window(deadline=_local(2026, 7, 28, 19))
    assert window.start_index == 0
    assert window.end_index == 4  # exactly the run length, i.e. as soon as it fits
    assert any("already passed" in warning for warning in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_deadline_beyond_the_horizon_is_unconstrained():
    """And it starts binding on its own as later runs advance the horizon
    towards it -- which a recurring wall-clock window never does."""
    window = _window(deadline=_local(2026, 7, 30, 20))
    assert (window.start_index, window.end_index) == (0, 0)


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_window_too_narrow_for_the_run_names_the_load():
    """EMHASS reports an over-tight window as an infeasible *problem*, with no
    hint which load caused it -- and one load fails the whole optimisation."""
    window = _window(earliest=time(22, 0), latest=time(23, 0), operating_steps=4)
    assert window.too_narrow
    assert any("Dishwasher" in warning for warning in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_wide_enough_window_says_nothing():
    assert _window(earliest=time(22, 0), latest=time(6, 0), operating_steps=4).warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_the_deadline_reaches_the_payload():
    now = _local(2026, 7, 28, 20)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=2000,
            operating_hours=2,
            deadline_at=_local(2026, 7, 29, 0),
        ),
    ]
    payload = build_payload(_inputs(now=now, loads=loads)).payload
    assert payload["start_timesteps_of_each_deferrable_load"] == [0]
    assert payload["end_timesteps_of_each_deferrable_load"] == [8]


@pytest.mark.usefixtures("stockholm_timezone")
def test_payload_warnings_name_the_load_whose_window_is_too_tight():
    now = _local(2026, 7, 28, 20)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=2000,
            operating_hours=3,
            earliest_start=time(22, 0),
            latest_end=time(23, 0),
        ),
    ]
    result = build_payload(_inputs(now=now, loads=loads))
    assert any("Dishwasher" in warning for warning in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_an_occurrence_that_no_longer_fits_is_skipped_and_tomorrows_kept():
    """Sending a known-impossible requirement makes EMHASS reject the whole
    plan, battery and other loads included. Only today's occurrence is skipped:
    the window and runtime are not changed, and tomorrow's row is untouched."""
    now = _local(2026, 7, 28, 13, 20)
    loads = [
        DeferrableLoad(
            subentry_id="cooking",
            name="Cooking",
            nominal_power_w=3000,
            operating_hours=1,
            earliest_start=time(12, 0),
            latest_end=time(14, 0),
            repeats_daily=True,
        ),
    ]
    result = build_payload(_inputs(now=now, loads=loads, horizon_steps=DAY_STEPS * 2))
    payload = result.payload
    assert payload["operating_hours_of_each_deferrable_load"][0] == 0
    assert any(w.startswith("Cooking: needs") and "skipped" in w for w in result.warnings)
    assert payload["operating_hours_of_each_deferrable_load"][1:] == [1.0] * (
        len(payload["operating_hours_of_each_deferrable_load"]) - 1
    )


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_deadline_that_has_run_out_of_room_is_relaxed_not_sent_as_is():
    """The live failure this check was added for.

    A dishwasher needing 1 h with "within 1.25 h" has 15 minutes of slack. The
    deadline is anchored at the request, so the room left shrinks as the clock
    advances -- and a run that no longer fits makes the *whole problem*
    infeasible, taking the battery and every other load down with it.
    """
    now = _local(2026, 7, 28, 12, 45)
    window = resolve_load_window(
        name="Dishwasher",
        earliest=None,
        latest=None,
        deadline=_local(2026, 7, 28, 13, 30),  # 45 min left for a 60 min run
        grid_start=now,
        step=timedelta(minutes=15),
        horizon_steps=96,
        operating_steps=4,
    )
    assert window.end_index - window.start_index == 4  # room for the full run
    assert any("no longer leaves room" in warning for warning in window.warnings)
    assert not any("infeasible" in warning for warning in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_completed_timesteps_shrink_the_window_not_just_the_energy():
    """A load already partway through its run must not be treated by the
    window logic as if nothing had happened.

    Same shape as the deadline-run-out-of-room case above, but this time half
    the run is already done (completed_timesteps=2 of the 4 required). Only
    45 minutes (3 steps) remain before the deadline -- too little for the
    *full* 60-minute run, but plenty for the 30 minutes actually left.
    Crediting that progress only against def_current_operating_timesteps
    while leaving the window sized for the full run would force it to relax
    the deadline and restart a fresh full-width window pinned to "now" on
    every request, never converging.
    """
    now = _local(2026, 7, 28, 12, 45)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=1101,
            operating_hours=1.0,
            deadline_at=_local(2026, 7, 28, 13, 30),  # 45 min left
            completed_timesteps=2,  # 30 min of the 60 min run already done
        ),
    ]
    result = build_payload(_inputs(now=now, loads=loads, time_step_minutes=15))
    start = result.payload["start_timesteps_of_each_deferrable_load"][0]
    end = result.payload["end_timesteps_of_each_deferrable_load"][0]
    assert end - start == 3  # all the room the deadline actually has left
    assert not any("no longer leaves room" in warning for warning in result.warnings)
    # The full (uncredited) target still goes to EMHASS -- it does its own
    # decrement via def_current_operating_timesteps.
    assert result.payload["operating_hours_of_each_deferrable_load"] == [1.0]
    assert result.payload["def_current_operating_timesteps"] == [2]


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_standing_window_too_narrow_is_reported_not_overridden():
    """Unlike a deadline, a hard window is never widened: it is flagged so the
    caller can skip the occurrence rather than breach the user's quiet hours."""
    window = _window(earliest=time(22, 0), latest=time(23, 0), operating_steps=4)
    assert window.end_index - window.start_index == 2  # left as configured
    assert window.too_narrow
    assert any("needs 4 steps; only 2 remain before 23:00" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_holds_overnight_request_until_window_opens():
    """With strict_time_window, a 20:13 request (run_within=2h) stays pending
    overnight and schedules as early as feasible from 08:00."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 28, 22, 13),
        grid_start=_local(2026, 7, 28, 20, 0),
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        operating_steps=2,
        strict_time_window=True,
    )
    assert not window.too_narrow
    assert not window.closed
    assert not window.opens_beyond_horizon
    assert (window.start_index, window.end_index) == (24, 26)  # 08:00-09:00
    assert any("from 08:00 instead" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_still_honours_run_within_inside_window():
    """Inside 08:00-19:00, a 13:00 request with run_within=2h finishes by 15:00."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 28, 15, 0),
        grid_start=_local(2026, 7, 28, 13, 0),
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        operating_steps=2,
        strict_time_window=True,
    )
    assert (window.start_index, window.end_index) == (0, 4)  # 13:00-15:00
    assert window.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_parks_when_horizon_too_short_after_opening():
    """If the strict window opens near the end of the horizon with too few steps
    left for the cycle, park cleanly rather than sending an infeasible window."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 28, 22, 0),
        grid_start=_local(2026, 7, 28, 20, 0),
        step=HALF_HOUR,
        horizon_steps=25,  # ends at 08:30: only 1 step after 08:00 for a 2-step run
        operating_steps=2,
        strict_time_window=True,
    )
    assert window.too_narrow
    assert any("remain in the 25-step horizon" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_parks_when_horizon_too_short_with_unexpired_deadline():
    """Even when the deadline itself lies beyond the horizon, an opening with
    fewer remaining horizon steps than the cycle must park cleanly."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 29, 10, 0),
        grid_start=_local(2026, 7, 28, 20, 0),
        step=HALF_HOUR,
        horizon_steps=25,  # ends at 08:30: only 1 step after 08:00 for a 2-step run
        operating_steps=2,
        strict_time_window=True,
    )
    assert window.too_narrow
    assert any("remain in the 25-step horizon" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_uses_unconstrained_end_when_exact_fit_at_horizon():
    """When start_index + operating_steps == horizon_steps, end_index=0 gives
    EMHASS the remaining steps through the end of the horizon."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 28, 22, 0),
        grid_start=_local(2026, 7, 28, 20, 0),
        step=HALF_HOUR,
        horizon_steps=26,  # ends at 09:00: exactly 2 steps after 08:00
        operating_steps=2,
        strict_time_window=True,
    )
    assert not window.too_narrow
    assert (window.start_index, window.end_index) == (24, 0)


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_never_extends_past_latest_end():
    """A missed deadline inside a strict window that is narrower than the run
    must skip the occurrence instead of stretching past latest_end."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(8, 30),
        deadline=_local(2026, 7, 28, 22, 0),
        grid_start=_local(2026, 7, 28, 20, 0),
        step=HALF_HOUR,
        horizon_steps=DAY_STEPS,
        operating_steps=2,
        strict_time_window=True,
    )
    assert window.too_narrow
    assert window.end_index == 25  # capped at 08:30, never stretched to 09:00


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_opens_beyond_horizon_parks_without_deadline_warning():
    """When the strict window opens beyond the horizon, do not also emit a
    misleading 'deadline already passed' warning."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 28, 22, 0),
        grid_start=_local(2026, 7, 28, 20, 0),
        step=HALF_HOUR,
        horizon_steps=16,  # ends at 04:00, before 08:00
        operating_steps=2,
        strict_time_window=True,
    )
    assert window.opens_beyond_horizon
    assert not any("already passed" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_strict_time_window_reaches_the_payload():
    now = _local(2026, 7, 28, 20, 0)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=2000,
            operating_hours=1,
            earliest_start=time(8, 0),
            latest_end=time(19, 0),
            strict_time_window=True,
            deadline_at=_local(2026, 7, 28, 22, 0),
        ),
    ]
    payload = build_payload(_inputs(now=now, loads=loads)).payload
    assert payload["start_timesteps_of_each_deferrable_load"] == [24]
    assert payload["end_timesteps_of_each_deferrable_load"] == [26]


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_rolls_to_next_window_when_current_is_too_short():
    """Issue #83: armed at 18:30 with a strict 08:00-19:00 window and 48h horizon,
    a 4-step on-demand dishwasher rolls to tomorrow's window in a single row."""
    now = _local(2026, 7, 28, 18, 30)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=2000,
            operating_hours=1.0,
            earliest_start=time(8, 0),
            latest_end=time(19, 0),
            strict_time_window=True,
            roll_to_next_window=True,
        ),
    ]
    result = build_payload(_inputs(now=now, time_step_minutes=15, horizon_steps=192, loads=loads))
    assert result.payload["number_of_deferrable_loads"] == 1
    assert result.extra_rows == []
    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [4]
    # 18:30 -> tomorrow 08:00 is 13.5h = 54 steps; tomorrow 19:00 is 24.5h = 98 steps.
    assert result.payload["start_timesteps_of_each_deferrable_load"] == [54]
    assert result.payload["end_timesteps_of_each_deferrable_load"] == [98]
    assert result.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_rolls_when_current_window_has_less_than_one_step_left():
    """At 18:50 before 19:00 (window.closed), rolling still advances to tomorrow."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=None,
        grid_start=_local(2026, 7, 28, 18, 50),
        step=timedelta(minutes=15),
        horizon_steps=192,
        operating_steps=4,
        strict_time_window=True,
        roll_to_next_window=True,
    )
    assert not window.closed
    assert not window.too_narrow
    assert not window.opens_beyond_horizon
    # 18:50 -> 08:00 is 13h10m (52.67 steps -> round 53); -> 19:00 is 24h10m (96.67 -> floor 96).
    assert (window.start_index, window.end_index) == (53, 96)
    assert window.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_roll_preserves_explicit_deadline_inside_next_window():
    """A one-off deadline inside tomorrow's window still caps the rolled window."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 29, 15, 0),
        grid_start=_local(2026, 7, 28, 18, 30),
        step=timedelta(minutes=15),
        horizon_steps=192,
        operating_steps=4,
        strict_time_window=True,
        roll_to_next_window=True,
    )
    assert not window.too_narrow
    assert (window.start_index, window.end_index) == (54, 82)  # tomorrow 08:00-15:00
    assert window.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_roll_strict_window_honours_earliest_opportunity_for_missed_deadline():
    """With a strict window and a deadline before tomorrow's opening, rolling
    schedules at the earliest opportunity from tomorrow's opening with a warning."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 28, 21, 0),
        grid_start=_local(2026, 7, 28, 18, 30),
        step=timedelta(minutes=15),
        horizon_steps=192,
        operating_steps=4,
        strict_time_window=True,
        roll_to_next_window=True,
    )
    assert not window.too_narrow
    assert (window.start_index, window.end_index) == (54, 58)  # tomorrow 08:00-09:00
    assert any("from 08:00 instead" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
@pytest.mark.parametrize("strict_time_window", [True, False])
def test_on_demand_roll_parks_when_next_window_too_short_in_horizon(strict_time_window: bool):
    """If the rolled window opens near the horizon edge with fewer steps than
    the run needs, park cleanly even when strict_time_window is False."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=None,
        grid_start=_local(2026, 7, 28, 18, 30),
        step=timedelta(minutes=15),
        horizon_steps=56,  # ends at tomorrow 08:30: only 2 steps after 08:00
        operating_steps=4,
        strict_time_window=strict_time_window,
        roll_to_next_window=True,
    )
    assert window.too_narrow
    assert any("remain in the 56-step horizon" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_roll_parks_when_next_window_opens_beyond_horizon():
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=None,
        grid_start=_local(2026, 7, 28, 18, 30),
        step=timedelta(minutes=15),
        horizon_steps=48,  # ends at tomorrow 06:30, before 08:00
        operating_steps=4,
        strict_time_window=True,
        roll_to_next_window=True,
    )
    assert window.opens_beyond_horizon


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_roll_stops_after_one_next_window_if_standing_window_too_short():
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(8, 30),
        deadline=None,
        grid_start=_local(2026, 7, 28, 8, 15),
        step=timedelta(minutes=15),
        horizon_steps=192,
        operating_steps=4,
        strict_time_window=True,
        roll_to_next_window=True,
    )
    assert window.too_narrow
    assert any("needs 4 steps; only 2 remain before 08:30" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_daily_load_does_not_roll_today_into_tomorrow_window():
    """Daily loads still skip today's missed occurrence; tomorrow stays on its extra row."""
    now = _local(2026, 7, 28, 18, 30)
    loads = [
        DeferrableLoad(
            subentry_id="cooking",
            name="Cooking",
            nominal_power_w=3000,
            operating_hours=1.0,
            earliest_start=time(8, 0),
            latest_end=time(19, 0),
            strict_time_window=True,
            repeats_daily=True,
            roll_to_next_window=False,
        ),
    ]
    result = build_payload(_inputs(now=now, time_step_minutes=15, horizon_steps=192, loads=loads))
    assert result.payload["number_of_deferrable_loads"] == 2
    # Row 0 (today) is parked; row 1 (day 2) carries tomorrow's window.
    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [0, 4]
    assert result.payload["start_timesteps_of_each_deferrable_load"] == [0, 54]
    assert result.payload["end_timesteps_of_each_deferrable_load"] == [0, 98]
    assert any("only 2 remain before 19:00; skipped for this plan" in w for w in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_running_on_demand_load_does_not_roll_to_next_window():
    now = _local(2026, 7, 28, 18, 30)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=2000,
            operating_hours=1.0,
            earliest_start=time(8, 0),
            latest_end=time(19, 0),
            strict_time_window=True,
            roll_to_next_window=True,
            current_state=True,
            current_power_w=2000.0,
        ),
    ]
    result = build_payload(_inputs(now=now, time_step_minutes=15, horizon_steps=192, loads=loads))
    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [0]
    assert any("only 2 remain before 19:00; skipped for this plan" in w for w in result.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_roll_parks_when_non_strict_deadline_exceeds_horizon():
    """A rolled non-strict load whose relaxed deadline would exceed the horizon
    must park instead of clamping end_index below start_index + operating_steps."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=_local(2026, 7, 29, 8, 15),
        grid_start=_local(2026, 7, 28, 18, 30),
        step=timedelta(minutes=15),
        horizon_steps=56,  # ends at tomorrow 08:30: only 2 steps after 08:00
        operating_steps=4,
        strict_time_window=False,
        roll_to_next_window=True,
    )
    assert window.too_narrow
    assert any("remain in the 56-step horizon" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_after_window_close_parks_when_horizon_too_short_non_strict():
    """Once 19:00 has passed, the primary occurrence still guards against a
    horizon too short for the cycle after tomorrow's opening."""
    window = resolve_load_window(
        name="Dishwasher",
        earliest=time(8, 0),
        latest=time(19, 0),
        deadline=None,
        grid_start=_local(2026, 7, 28, 19, 30),
        step=timedelta(minutes=15),
        horizon_steps=52,  # ends at tomorrow 08:30: only 2 steps after 08:00
        operating_steps=4,
        strict_time_window=False,
        roll_to_next_window=True,
    )
    assert window.too_narrow
    assert any("remain in the 52-step horizon" in w for w in window.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_roll_skips_short_dst_spring_forward_night():
    """An 8-hour overnight load rolled at 05:30 before DST spring-forward skips
    the 7-hour spring-forward night and lands on the following 8-hour night."""
    window = resolve_load_window(
        name="EV",
        earliest=time(22, 0),
        latest=time(6, 0),
        deadline=None,
        grid_start=_local(2026, 3, 28, 5, 30),
        step=timedelta(minutes=15),
        horizon_steps=192,  # 48h real time -> 2026-03-30 06:30 CEST
        operating_steps=32,  # 8 hours
        strict_time_window=True,
        roll_to_next_window=True,
    )
    assert not window.too_narrow
    assert not window.closed
    assert not window.opens_beyond_horizon
    # 2026-03-29 22:00 CEST (39.5h = 158) to 2026-03-30 06:00 CEST (47.5h = 190).
    assert (window.start_index, window.end_index) == (158, 190)
    assert window.warnings == []


@pytest.mark.usefixtures("stockholm_timezone")
def test_on_demand_sequence_load_rolls_to_next_window():
    now = _local(2026, 7, 28, 18, 30)
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher",
            name="Dishwasher",
            nominal_power_w=2000,
            operating_hours=1.0,
            power_sequence=(2000.0, 500.0, 1800.0, 200.0),
            earliest_start=time(8, 0),
            latest_end=time(19, 0),
            strict_time_window=True,
            roll_to_next_window=True,
        ),
    ]
    result = build_payload(
        _inputs(
            now=now,
            time_step_minutes=15,
            horizon_steps=192,
            loads=loads,
            backend_version="0.19.0",
        )
    )
    assert result.payload["number_of_deferrable_loads"] == 1
    assert result.payload["operating_timesteps_of_each_deferrable_load"] == [4]
    assert result.payload["start_timesteps_of_each_deferrable_load"] == [54]
    assert result.payload["end_timesteps_of_each_deferrable_load"] == [98]
    assert result.warnings == []


# --- thermal loads -----------------------------------------------------------


def _thermal_load(subentry_id: str = "hp", **overrides) -> DeferrableLoad:
    defaults = {
        "subentry_id": subentry_id,
        "name": "Heat pump",
        "nominal_power_w": 3000,
        "operating_hours": 0,
        "thermal": ThermalConfig(current_temperature=19.5),
    }
    return DeferrableLoad(**{**defaults, **overrides})


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_thermal_load_sends_def_load_config_at_its_own_index():
    """The list must cover every load, empty for the ordinary ones -- EMHASS
    overwrites number_of_deferrable_loads with its length."""
    loads = [
        DeferrableLoad(
            subentry_id="dishwasher", name="Dishwasher", nominal_power_w=2000, operating_hours=2
        ),
        _thermal_load(),
    ]
    payload = build_payload(_inputs(loads=loads)).payload

    config = payload["def_load_config"]
    assert len(config) == 2
    assert config[0] == {}
    thermal = config[1]["thermal_config"]
    assert thermal["start_temperature"] == 19.5
    assert len(thermal["min_temperatures"]) == DAY_STEPS
    # A thermal load asks for no run time; its temperature is the demand.
    assert payload["operating_hours_of_each_deferrable_load"][1] == 0


@pytest.mark.usefixtures("stockholm_timezone")
@pytest.mark.parametrize(
    ("mode", "now", "row_zero"),
    [
        (
            "first",
            datetime(2026, 1, 15, 5, 20, tzinfo=UTC),
            datetime(2026, 1, 15, 5, 0, tzinfo=UTC),
        ),
        (
            "nearest",
            datetime(2026, 1, 15, 4, 50, tzinfo=UTC),
            datetime(2026, 1, 15, 5, 0, tzinfo=UTC),
        ),
    ],
)
def test_the_comfort_band_is_built_on_the_row_zero_timestep_grid(mode, now, row_zero):
    """`def_load_config` is a per-timestep array like every other one here, so
    it has to be indexed from the same origin.

    EMHASS stamps plan row zero on the grid -- at the nearest boundary by
    default (``method_ts_round``), which the coordinator learns from earlier
    plans -- not at the raw launch instant. A run launched at 01:15:33Z on a
    15-minute step produced a first row of 01:15:00Z, while one launched at
    11:07:33Z produced 11:15:00Z. Building the band from the raw launch
    instant instead put min_temperatures[i] at ``now + i*step`` while EMHASS
    reads it at ``row_zero + i*step``, sliding the comfort window and its
    setback ramp by up to a full timestep.

    Asserted against the band recomputed on each origin rather than against
    literal temperatures, so the test says exactly which grid is meant and
    stays true whatever local timezone the suite runs in.
    """
    step_minutes = 30
    step = timedelta(minutes=step_minutes)
    horizon_steps = 8
    thermal = ThermalConfig(
        sense="heat",
        heating_rate=3.0,
        comfort_temperature=21.0,
        setback_temperature=17.0,
        comfort_start=time(6, 15),
        comfort_end=time(22, 0),
        current_temperature=19.0,
    )
    payload = build_payload(
        _inputs(
            now=now,
            loads=[_thermal_load(thermal=thermal)],
            time_step_minutes=step_minutes,
            horizon_steps=horizon_steps,
            row_zero_mode=mode,
        )
    ).payload
    sent = payload["def_load_config"][0]["thermal_config"]["min_temperatures"]

    on_grid, _ = thermal.comfort_band(row_zero, step, horizon_steps)
    off_grid, _ = thermal.comfort_band(now, step, horizon_steps)

    assert sent == on_grid
    # The two really do differ here, so the assertion above is load-bearing:
    # a comfort start a quarter-step off the boundary is what separates them.
    assert on_grid != off_grid


def test_a_disabled_thermal_load_sends_no_temperature_demands():
    """Parked at zero hours *and* stripped of its comfort band: temperature
    targets are exactly the demand a parked load must not carry."""
    payload = build_payload(_inputs(loads=[_thermal_load(wants_to_run=False)])).payload
    assert payload["def_load_config"] == [{}]
    assert payload["number_of_deferrable_loads"] == 1


def test_an_outdoor_temperature_forecast_is_sent_when_provided():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(_inputs(outdoor_temperature=_series(now, 48, 15.0)))
    forecast = result.payload["outdoor_temperature_forecast"]
    assert isinstance(forecast, dict)
    assert forecast["2026-07-28T10:00:00+00:00"] == 15.0


# -- timestep-0 pins vs the grid import limit ------------------------------------


def _running(name: str, *, power: float, nominal: float, **fields) -> DeferrableLoad:
    return _load(
        subentry_id=name.lower(),
        name=name,
        nominal_power_w=nominal,
        current_state=True,
        current_power_w=power,
        **fields,
    )


def _pins(limit_w: float, house_w: float, *loads: DeferrableLoad) -> tuple[dict, list[str]]:
    result = build_payload(
        _inputs(loads=list(loads), grid_import_limit_w=limit_w, load_live_w=house_w)
    )
    return result.payload, result.warnings


def test_pins_that_fit_the_import_limit_are_left_alone():
    car = _running("Car", power=1400, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    payload, warnings = _pins(7102, 900, car)
    assert payload["def_current_power"] == [1400]
    assert not [w for w in warnings if "pinned" in w]


def test_a_modulating_pin_is_shrunk_to_what_the_import_limit_leaves():
    """2026-10-01 22:00: the car pinned at 10 kW against a 7.1 kW live fuse
    limit with 900 W of house -- infeasible, the whole plan lost."""
    car = _running("Car", power=10000, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    payload, warnings = _pins(7102, 900, car)
    assert payload["def_current_power"] == [6202]
    assert any(w.startswith("Car: pinned at 10000 W") and "6202 W instead" in w for w in warnings)


def test_shrinking_shares_the_cut_and_leaves_an_on_off_load_whole():
    """A semi-continuous load is forced on at nominal, not pinned to a wattage,
    so it cannot give part of itself; the modulating one takes the cut."""
    car = _running("Car", power=10000, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    dishwasher = _running("Dishwasher", power=1100, nominal=1100)
    payload, _warnings = _pins(7102, 900, car, dishwasher)
    assert payload["def_current_power"] == [5102, 1100]


def test_a_pin_that_cannot_fit_even_at_its_minimum_is_released():
    car = _running("Car", power=10000, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    dishwasher = _running("Dishwasher", power=1100, nominal=1100)
    payload, warnings = _pins(2000, 900, car, dishwasher)
    # 1100 W left: not enough for the car's 1400 W minimum, enough for the
    # dishwasher -- which is released first (last load) and then taken back.
    assert payload["def_current_power"] == [0.0, 1100]
    assert any(w.startswith("Car:") and "not pinned this run" in w for w in warnings)
    assert not any(w.startswith("Dishwasher:") for w in warnings)


def test_nothing_left_pinned_sends_no_pins_at_all():
    car = _running("Car", power=10000, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    payload, _warnings = _pins(1000, 900, car)
    assert "def_current_power" not in payload


def test_a_single_constant_pin_is_not_counted():
    """EMHASS ignores def_current_power for a single-constant load, so it is
    neither part of the deficit nor something to shrink."""
    block = _running("Block", power=5000, nominal=5000, single_constant=True)
    payload, warnings = _pins(3000, 900, block)
    assert payload["def_current_power"] == [5000]
    assert not [w for w in warnings if "pinned" in w]


def test_day_ahead_pins_are_left_alone():
    car = _running("Car", power=10000, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    result = build_payload(
        _inputs(action=ACTION_DAYAHEAD, loads=[car], grid_import_limit_w=7102, load_live_w=900)
    )
    assert result.payload["def_current_power"] == [10000]


def test_the_house_load_comes_from_the_forecast_covering_timestep_zero():
    """The forecast goes out as a timestamp mapping, not a list. Read as a
    list it was never found, and the house counted as nothing: a 7102 W pin
    against a 7102 W limit, with 900 W of house on top, sailed through."""
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    car = _running("Car", power=7102, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    result = build_payload(
        _inputs(loads=[car], grid_import_limit_w=7102, load=_series(now, 24, 900.0))
    )
    assert result.payload["def_current_power"] == [6202]


def test_a_shrunk_pin_never_rounds_below_its_minimum():
    """Pins go out in whole watts, rounded down. A 1400.5 W minimum must not
    become a 1400 W pin -- below the minimum EMHASS holds the load to."""
    car = _running("Car", power=10000, nominal=11000, semi_continuous=False, minimum_power_w=1400.5)
    payload, warnings = _pins(2300, 900, car)  # 1400 W left: short of 1400.5
    assert "def_current_power" not in payload
    assert any(w.startswith("Car:") and "not pinned this run" in w for w in warnings)


def test_a_running_single_constant_block_is_taken_off_the_budget_first():
    """EMHASS holds a running single-constant load on at nominal from its
    state alone. It cannot be shrunk, so the pins have to fit around it."""
    block = _running("Block", power=0, nominal=3000, single_constant=True)
    car = _running("Car", power=5000, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    payload, _warnings = _pins(7102, 900, block, car)
    assert payload["def_current_power"] == [0.0, 3202]


def test_what_is_held_on_beyond_the_limit_is_reported_not_hidden():
    """A minimum on-time still owed keeps a load on at timestep 0 whatever its
    pin says. If that alone overruns the limit there is nothing left to shrink,
    and the warning says so instead of the plan just failing."""
    car = _running("Car", power=10000, nominal=11000, semi_continuous=False, minimum_power_w=1400)
    heater = _running(
        "Heater", power=1100, nominal=1100, minimum_on_time_minutes=60, current_on_timesteps=0
    )
    payload, warnings = _pins(1500, 900, car, heater)
    # Both pins released: the heater's own minimum on-time keeps it on anyway.
    assert "def_current_power" not in payload
    assert any("still needs 500 W" in w and "Heater 1100 W" in w for w in warnings)


def test_soc_final_reward_factor_zero_is_sent_explicitly():
    """0 is asserted on every request, so a value persisted in EMHASS's own
    config can never be the one that is active."""
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(_inputs(battery=battery, soc_init=0.5)).payload
    assert payload["battery_soc_final_reward_factor"] == 0.0


def test_soc_final_reward_factor_is_sent_when_set():
    battery = BatteryConfig(enabled=True, capacity_wh=25600, soc_final_reward_factor=0.7)
    payload = build_payload(_inputs(battery=battery, soc_init=0.5)).payload
    assert payload["battery_soc_final_reward_factor"] == 0.7


def test_soc_final_reward_factor_is_omitted_on_an_old_or_unknown_backend():
    battery = BatteryConfig(enabled=True, capacity_wh=25600, soc_final_reward_factor=0.7)
    payload = build_payload(
        _inputs(battery=battery, soc_init=0.5, send_soc_final_reward=False)
    ).payload
    assert "battery_soc_final_reward_factor" not in payload


def test_soc_final_reward_factor_is_static_without_a_battery():
    battery = BatteryConfig(enabled=False, soc_final_reward_factor=0.7)
    payload = build_payload(_inputs(battery=battery)).payload
    assert payload["battery_soc_final_reward_factor"] == 0.7


def test_battery_self_discharge_power_is_sent_on_emhass_0_21_0_or_newer():
    battery = BatteryConfig(enabled=True, capacity_wh=25600, self_discharge_power_w=45.0)
    payload = build_payload(
        _inputs(battery=battery, soc_init=0.5, backend_version="0.21.0")
    ).payload
    assert payload["battery_self_discharge_power"] == 45.0


def test_battery_self_discharge_power_zero_is_sent_explicitly_on_0_21_0():
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(
        _inputs(battery=battery, soc_init=0.5, backend_version="0.21.0")
    ).payload
    assert payload["battery_self_discharge_power"] == 0.0


@pytest.mark.parametrize("version", [None, "0.19.0", "0.20.0"])
def test_battery_self_discharge_power_is_omitted_below_0_21_0(version):
    battery = BatteryConfig(enabled=True, capacity_wh=25600, self_discharge_power_w=45.0)
    payload = build_payload(_inputs(battery=battery, soc_init=0.5, backend_version=version)).payload
    assert "battery_self_discharge_power" not in payload


def test_battery_active_power_loss_is_sent_on_emhass_0_22_0_or_newer():
    battery = BatteryConfig(enabled=True, capacity_wh=25600, active_power_loss_w=35.0)
    payload = build_payload(
        _inputs(battery=battery, soc_init=0.5, backend_version="0.22.0")
    ).payload
    assert payload["battery_active_power_loss"] == 35.0


def test_battery_active_power_loss_zero_is_sent_explicitly_on_0_22_0():
    battery = BatteryConfig(enabled=True, capacity_wh=25600)
    payload = build_payload(
        _inputs(battery=battery, soc_init=0.5, backend_version="0.22.0")
    ).payload
    assert payload["battery_active_power_loss"] == 0.0


@pytest.mark.parametrize("version", [None, "0.20.0", "0.21.0"])
def test_battery_active_power_loss_is_omitted_below_0_22_0(version):
    battery = BatteryConfig(enabled=True, capacity_wh=25600, active_power_loss_w=35.0)
    payload = build_payload(_inputs(battery=battery, soc_init=0.5, backend_version=version)).payload
    assert "battery_active_power_loss" not in payload


@pytest.mark.usefixtures("stockholm_timezone")
def test_room_power_change_cost_mixed_request_on_0_21_and_0_22():
    loads = [
        DeferrableLoad(
            subentry_id="car",
            name="Car",
            nominal_power_w=11000,
            minimum_power_w=1380,
            operating_hours=3,
            semi_continuous=False,
            power_change_cost=0.15,
        ),
        DeferrableLoad(
            subentry_id="room",
            name="Room",
            nominal_power_w=3000,
            minimum_power_w=500,
            overhead_power_w=100,
            operating_hours=3,
            semi_continuous=False,
            power_change_cost=0.20,
            thermal=ThermalConfig(heating_rate=2.0, current_temperature=19.5),
        ),
        DeferrableLoad(
            subentry_id="ev2",
            name="EV 2",
            nominal_power_w=7000,
            minimum_power_w=1400,
            operating_hours=2,
            semi_continuous=False,
            power_change_cost=0.05,
        ),
    ]

    old = build_payload(_inputs(loads=loads, backend_version="0.21.0"))
    assert old.payload["deferrable_power_change_cost"] == [0.15, 0.0, 0.05]
    assert old.payload["overhead_power_of_deferrable_loads"] == [0.0, 0.0, 0.0]
    assert any("thermal room" in w and "0.22.0" in w for w in old.warnings)

    new = build_payload(_inputs(loads=loads, backend_version="0.22.0"))
    assert new.payload["deferrable_power_change_cost"] == [0.15, 0.20, 0.05]
    assert new.payload["overhead_power_of_deferrable_loads"] == [0.0, 0.0, 0.0]
    assert not any("power change" in w.lower() for w in new.warnings)

    ancient = build_payload(_inputs(loads=loads, backend_version="0.20.0"))
    assert "deferrable_power_change_cost" not in ancient.payload
    assert any("0.21.0" in w for w in ancient.warnings)
    assert any("0.22.0" in w for w in ancient.warnings)


@pytest.mark.usefixtures("stockholm_timezone")
def test_later_slot_penalty_sparse_and_mixed_resolution_alignment():
    from custom_components.emhass_companion.payload import _aligned_bucket_values

    start = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    step = timedelta(minutes=15)
    # Mixed resolution: 5-min points inside the first hour, then sparse hourly prices.
    buy = Series(
        [
            Point(start, 1.00),
            Point(start + timedelta(minutes=5), 1.30),
            Point(start + timedelta(minutes=10), 1.60),
            Point(start + timedelta(hours=1), 2.00),
            Point(start + timedelta(hours=3), 3.00),
        ]
    )
    load = DeferrableLoad(
        subentry_id="ev",
        name="EV",
        nominal_power_w=3000,
        operating_hours=1.0,
        later_slot_penalty=0.001,
    )
    result = build_payload(
        _inputs(
            now=start,
            time_step_minutes=15,
            horizon_steps=16,
            buy_price=buy,
            loads=[load],
            backend_version="0.22.0",
            cost_fun="profit",
        )
    )
    per_load = result.payload["cost_forecast_per_deferrable_load"][0]
    assert isinstance(per_load, dict)
    keys = sorted(per_load)
    aligned_buy = _aligned_bucket_values(buy, start, step, -2, len(keys) - 2)
    for idx, ts in enumerate(keys):
        moment = datetime.fromisoformat(ts)
        hours_late = max(0.0, (moment - start).total_seconds() / 3600.0)
        assert per_load[ts] - aligned_buy[idx] == pytest.approx(hours_late * 0.001, abs=1e-12)


@pytest.mark.usefixtures("stockholm_timezone")
def test_later_slot_penalty_covers_five_minute_dst_fallback_dayahead():
    # Stockholm DST fall-back: 2026-10-25 has 25 local hours = 300 five-minute steps.
    local_start = datetime(2026, 10, 25, 0, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    start_utc = dt_util.as_utc(local_start)
    buy = Series([Point(start_utc + timedelta(hours=h), 1.0 + 0.01 * h) for h in range(26)])
    load = DeferrableLoad(
        subentry_id="ev",
        name="EV",
        nominal_power_w=3000,
        operating_hours=1.0,
        later_slot_penalty=0.01,
    )
    result = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            now=start_utc,
            time_step_minutes=5,
            horizon_steps=288,
            buy_price=buy,
            loads=[load],
            backend_version="0.22.0",
            cost_fun="cost",
        )
    )
    per_load = result.payload["cost_forecast_per_deferrable_load"][0]
    assert isinstance(per_load, dict)
    last_ts = max(datetime.fromisoformat(ts) for ts in per_load)
    # Must extend past the 25th hour (300 * 5 min) plus the 1-hour safety margin.
    assert last_ts >= start_utc + timedelta(hours=25, minutes=55)


@pytest.mark.usefixtures("stockholm_timezone")
def test_later_slot_penalty_follows_effective_costfun_and_masks_and_sequences():
    from custom_components.emhass_companion.load_availability import DAYS, WeeklyAvailability

    start = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    buy = Series([Point(start + timedelta(minutes=15 * i), 1.0) for i in range(16)])
    schedule = WeeklyAvailability.parse(
        {day: [{"from": "13:00", "to": "24:00"}] for day in DAYS}, 3000
    )
    # Stockholm is UTC+2 in July, so 10:00 UTC is 12:00 local; mask opens at 13:00 (step 4).
    ev = DeferrableLoad(
        subentry_id="ev",
        name="EV",
        nominal_power_w=3000,
        operating_hours=1.0,
        later_slot_penalty=0.02,
    )
    seq = DeferrableLoad(
        subentry_id="wash",
        name="Wash",
        nominal_power_w=2000,
        power_sequence=(500.0, 2000.0, 1000.0),
        operating_hours=0.75,
        later_slot_penalty=0.03,
    )
    running_seq = DeferrableLoad(
        subentry_id="runseq",
        name="RunningSeq",
        nominal_power_w=2000,
        power_sequence=(500.0, 2000.0),
        cycle_values=(500.0, 2000.0),
        cycle_anchor=start,
        operating_hours=0.5,
        later_slot_penalty=0.03,
    )

    suppressed = build_payload(
        _inputs(
            now=start,
            time_step_minutes=15,
            horizon_steps=16,
            buy_price=buy,
            loads=[ev],
            backend_version="0.22.0",
            cost_fun="profit",
            extra_settings={"costfun": "self-consumption"},
        )
    )
    assert suppressed.payload["cost_forecast_per_deferrable_load"] == [None]
    assert any("self-consumption" in w for w in suppressed.warnings)

    enabled = build_payload(
        _inputs(
            now=start,
            time_step_minutes=15,
            horizon_steps=16,
            buy_price=buy,
            loads=[ev, seq, running_seq],
            load_availability={"ev": schedule},
            backend_version="0.22.0",
            cost_fun="self-consumption",
            extra_settings={"costfun": "cost"},
        )
    )
    ev_map, seq_map, running_map = enabled.payload["cost_forecast_per_deferrable_load"]
    assert isinstance(ev_map, dict)
    assert isinstance(seq_map, dict)
    assert running_map is None
    # Mask blocks steps 0..3, so EV anchor is step 4 (11:00 UTC): 0 at step 4, +0.02 at step 8.
    assert ev_map[(start + timedelta(hours=1)).isoformat()] == pytest.approx(1.0)
    assert ev_map[(start + timedelta(hours=2)).isoformat()] == pytest.approx(1.02)
    # Sequence anchor is step 0 (10:00 UTC): 0 at step 0, +0.03 at step 4.
    assert seq_map[start.isoformat()] == pytest.approx(1.0)
    assert seq_map[(start + timedelta(hours=1)).isoformat()] == pytest.approx(1.03)


@pytest.mark.usefixtures("stockholm_timezone")
def test_later_slot_penalty_native_fixed_tariff_synthesizes_buy_only():
    start = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    load = DeferrableLoad(
        subentry_id="ev",
        name="EV",
        nominal_power_w=3000,
        operating_hours=1.0,
        later_slot_penalty=0.01,
    )
    result = build_payload(
        _inputs(
            now=start,
            time_step_minutes=15,
            horizon_steps=16,
            buy_price=None,
            sell_price=None,
            loads=[load],
            backend_version="0.22.0",
            cost_fun="profit",
            extra_settings={
                "load_cost_forecast_method": "hp_hc_periods",
                "load_peak_hours_cost": 0.25,
                "load_offpeak_hours_cost": 0.15,
                "load_peak_hour_periods": {},
                "production_price_forecast_method": "constant",
                "photovoltaic_production_sell_price": 0.05,
            },
        )
    )
    assert "load_cost_forecast" in result.payload
    assert "prod_price_forecast" not in result.payload
    per_load = result.payload["cost_forecast_per_deferrable_load"][0]
    assert isinstance(per_load, dict)
    assert per_load[start.isoformat()] == pytest.approx(0.15)
    assert per_load[(start + timedelta(hours=1)).isoformat()] == pytest.approx(0.16)

    unsupported = build_payload(
        _inputs(
            now=start,
            time_step_minutes=15,
            horizon_steps=16,
            buy_price=None,
            sell_price=None,
            loads=[load],
            backend_version="0.22.0",
            cost_fun="profit",
            extra_settings={"load_cost_forecast_method": "csv"},
        )
    )
    assert unsupported.payload["cost_forecast_per_deferrable_load"] == [None]
    assert any("buy price forecast" in w for w in unsupported.warnings)

    old = build_payload(
        _inputs(
            now=start,
            time_step_minutes=15,
            horizon_steps=16,
            buy_price=Series([Point(start, 0.2)]),
            loads=[load],
            backend_version="0.21.0",
            cost_fun="profit",
        )
    )
    assert old.payload["cost_forecast_per_deferrable_load"] == [None]
    assert any("0.22.0" in w for w in old.warnings)


# --- heat pump COP curve -------------------------------------------------------


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_cop_curve_scales_the_heating_rate_by_the_forecasts_coldest_hour():
    thermal = ThermalConfig(
        heating_rate=2.0, current_temperature=19.5, cop_curve=((7.0, 5.2), (-10.0, 3.0))
    )
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    payload = build_payload(
        _inputs(
            loads=[_thermal_load(thermal=thermal)],
            outdoor_temperature=_series(now, 24, -10.0),
        )
    ).payload

    assert payload["def_load_config"][0]["thermal_config"]["heating_rate"] == pytest.approx(
        2.0 * 3.0 / 5.2
    )


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_cop_curve_without_an_outdoor_forecast_fails_instead_of_sending_the_unscaled_rate():
    thermal = ThermalConfig(current_temperature=19.5, cop_curve=((7.0, 5.2), (-10.0, 3.0)))
    with pytest.raises(PayloadError, match=r"Heat pump.*outdoor temperature forecast"):
        build_payload(_inputs(loads=[_thermal_load(thermal=thermal)]))


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_room_without_a_cop_curve_is_unchanged_by_the_forecast():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    payload = build_payload(
        _inputs(loads=[_thermal_load()], outdoor_temperature=_series(now, 24, -10.0))
    ).payload
    assert payload["def_load_config"][0]["thermal_config"]["heating_rate"] == 3.0


@pytest.mark.usefixtures("stockholm_timezone")
def test_window_ending_inside_the_current_step_is_closed():
    """17:45 on a 15-minute grid, window ending 17:50: no whole step is left.

    Index 0 would mean "unconstrained" to EMHASS, so the window is flagged
    closed for the caller to park the load instead.
    """
    window = _window(
        earliest=time(8),
        latest=time(17, 50),
        grid_start=_local(2026, 7, 28, 17, 45),
        step=timedelta(minutes=15),
        operating_steps=4,
    )
    assert window.closed
    assert window.end_index == 0
    open_window = _window(
        earliest=time(8),
        latest=time(18, 0),
        grid_start=_local(2026, 7, 28, 17, 45),
        step=timedelta(minutes=15),
        operating_steps=1,
    )
    assert not open_window.closed
    assert open_window.end_index == 1


@pytest.mark.usefixtures("stockholm_timezone")
def test_a_passed_deadline_is_not_a_closed_window():
    """A deadline is relaxed to the earliest opportunity, not parked."""
    window = _window(deadline=_local(2026, 7, 28, 20, 10))
    assert not window.closed
    assert window.end_index > 0


# --- below-minimum SOC with no charge source (temporary, emhass#1443) ---------


def _low_soc_battery(**overrides) -> BatteryConfig:
    return BatteryConfig(**{"enabled": True, "capacity_wh": 14550, "soc_min": 0.10, **overrides})


def test_minimum_soc_is_held_at_soc_init_when_grid_charging_is_off():
    result = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            battery=_low_soc_battery(no_charge_from_grid=True),
            soc_init=0.0745,
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.0745
    assert result.payload["soc_init"] == 0.0745
    assert any("below its 10% minimum" in w for w in result.warnings)


def test_minimum_soc_is_held_when_a_hybrid_inverter_has_no_ac_input():
    result = build_payload(
        _inputs(
            battery=_low_soc_battery(),
            hybrid_inverter=HybridInverterConfig(enabled=True, ac_input_max_w=0),
            soc_init=0.05,
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.05


def test_minimum_soc_is_still_held_for_hybrid_zero_ac_input_on_emhass_0_21_0():
    """EMHASS 0.21.0's native waiver only checks set_nocharge_from_grid."""
    result = build_payload(
        _inputs(
            battery=_low_soc_battery(),
            hybrid_inverter=HybridInverterConfig(enabled=True, ac_input_max_w=0),
            soc_init=0.05,
            backend_version="0.21.0",
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.05
    assert any("below its 10% minimum" in w for w in result.warnings)


def test_minimum_soc_is_kept_when_the_grid_can_charge_the_battery():
    result = build_payload(
        _inputs(
            battery=_low_soc_battery(),
            hybrid_inverter=HybridInverterConfig(enabled=False),
            soc_init=0.05,
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.10
    assert not any("below its" in w for w in result.warnings)


def test_minimum_soc_is_kept_when_soc_is_in_band():
    result = build_payload(
        _inputs(battery=_low_soc_battery(no_charge_from_grid=True), soc_init=0.10)
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.10


def test_minimum_soc_is_kept_when_pv_surplus_can_recover_the_battery():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(
        _inputs(
            battery=_low_soc_battery(no_charge_from_grid=True),
            soc_init=0.0745,
            pv=_series(now, 24, 3000.0),
            load=_series(now, 24, 500.0),
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.10


def test_minimum_soc_is_held_when_snow_leaves_too_little_pv():
    now = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    result = build_payload(
        _inputs(
            battery=_low_soc_battery(no_charge_from_grid=True),
            soc_init=0.0745,
            pv=_series(now, 24, 3000.0),
            load=_series(now, 24, 500.0),
            pv_snow_factor=0.0,
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.0745


@pytest.mark.parametrize("backend_version", ["0.21.0", "0.22.0"])
def test_minimum_soc_workaround_is_skipped_on_emhass_0_21_0_or_newer(backend_version: str):
    result = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            battery=_low_soc_battery(no_charge_from_grid=True),
            soc_init=0.0745,
            backend_version=backend_version,
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.10
    assert not any("below its" in w for w in result.warnings)


@pytest.mark.parametrize("backend_version", [None, "0.20.0"])
def test_minimum_soc_workaround_still_applies_below_emhass_0_21_0(backend_version: str | None):
    result = build_payload(
        _inputs(
            action=ACTION_DAYAHEAD,
            battery=_low_soc_battery(no_charge_from_grid=True),
            soc_init=0.0745,
            backend_version=backend_version,
        )
    )
    assert result.payload["battery_minimum_state_of_charge"] == 0.0745
    assert any("below its 10% minimum" in w for w in result.warnings)


# --- single-site golden snapshots --------------------------------------------


@pytest.mark.usefixtures("stockholm_timezone")
def test_single_site_payloads_match_golden_snapshot_byte_for_byte():
    """Representative single-site payloads must remain byte-identical."""
    start = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)
    step = timedelta(minutes=30)

    def make_series(values: list[float]) -> Series:
        return Series(Point(start + step * i, value) for i, value in enumerate(values))

    pv = make_series([1200.0, 2400.0, 3600.0, 4200.0, 3800.0, 2900.0, 1500.0, 400.0] + [0.0] * 40)
    load = make_series([650.0 + (i % 4) * 100.0 for i in range(48)])
    buy = make_series([1.20 + (i % 6) * 0.15 for i in range(48)])
    sell = make_series([0.60 + (i % 6) * 0.08 for i in range(48)])

    configs = {
        "single_battery_hybrid_mpc": PayloadInputs(
            action=ACTION_MPC,
            now=start,
            time_step_minutes=30,
            horizon_steps=48,
            battery=BatteryConfig(
                enabled=True,
                capacity_wh=10000.0,
                charge_power_max_w=5000.0,
                discharge_power_max_w=5000.0,
                charge_power_derating=((0.8, 0.5),),
                soc_min=0.1,
                soc_max=0.9,
                soc_target=0.5,
                charge_efficiency=0.95,
                discharge_efficiency=0.95,
                weight_battery_discharge=0.02,
                weight_battery_charge=0.0,
                soc_final_reward_factor=0.3,
            ),
            grid=GridConfig(import_max_w=11000.0, export_max_w=11000.0, compute_curtailment=True),
            hybrid_inverter=HybridInverterConfig(
                enabled=True,
                ac_output_max_w=10000.0,
                ac_input_max_w=8000.0,
                efficiency_dc_ac=0.97,
                efficiency_ac_dc=0.96,
            ),
            loads=[
                DeferrableLoad(
                    subentry_id="dishwasher",
                    name="Dishwasher",
                    nominal_power_w=2000.0,
                    operating_hours=2.0,
                    earliest_start=time(13, 0),
                    latest_end=time(19, 0),
                )
            ],
            pv=pv,
            use_pv=True,
            load=load,
            buy_price=buy,
            sell_price=sell,
            soc_init=0.55,
            soc_final=0.60,
            pv_live_w=1500.0,
            load_live_w=700.0,
            backend_version="0.18.9",
        ),
        "single_battery_ac_coupled_dayahead": PayloadInputs(
            action=ACTION_DAYAHEAD,
            now=start,
            time_step_minutes=30,
            horizon_steps=48,
            battery=BatteryConfig(
                enabled=True,
                capacity_wh=15000.0,
                charge_power_max_w=3000.0,
                discharge_power_max_w=3000.0,
                soc_min=0.15,
                soc_max=0.95,
                soc_target=0.4,
                charge_efficiency=0.94,
                discharge_efficiency=0.94,
                weight_battery_discharge=0.03,
                weight_battery_charge=0.01,
            ),
            grid=GridConfig(import_max_w=17250.0, export_max_w=11000.0, compute_curtailment=False),
            hybrid_inverter=HybridInverterConfig(enabled=False),
            pv=pv,
            use_pv=True,
            load=load,
            buy_price=buy,
            sell_price=sell,
            soc_init=0.40,
            backend_version="0.18.9",
        ),
        "pv_only_no_battery_mpc": PayloadInputs(
            action=ACTION_MPC,
            now=start,
            time_step_minutes=30,
            horizon_steps=48,
            battery=BatteryConfig(enabled=False),
            grid=GridConfig(import_max_w=11000.0, export_max_w=11000.0, compute_curtailment=False),
            hybrid_inverter=HybridInverterConfig(enabled=False),
            pv=pv,
            use_pv=True,
            load=load,
            buy_price=buy,
            sell_price=sell,
            backend_version="0.18.9",
        ),
    }

    actual = (
        json.dumps(
            {name: build_payload(inp).payload for name, inp in configs.items()},
            sort_keys=True,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    golden_path = Path(__file__).parent / "fixtures" / "single_site_payload_golden.json"
    expected = golden_path.read_bytes()
    assert actual == expected
