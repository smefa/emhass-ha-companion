"""Keep every phase of the main fuse inside its rating.

EMHASS plans one aggregate grid power; the main fuse is three fuses, one per
phase, each seeing only its own current. A battery charging evenly across the
phases while a single-phase heater runs on L1 can put L1 well past its fuse
with the aggregate comfortably inside the connection's total. Three things make
the plan alone unable to prevent that (docs/plan/phase_imbalance_safety.md):
it samples the phases once per solve, it assumes added load is symmetric, and
it sees an appliance's average power rather than its bursts.

So this module produces two numbers from the same per-phase readings:

* ``import_limit_w`` -- the aggregate import limit for the *plan*, the same
  worst-phase formula the hand-written template in docs/grid_limits.md used,
  but taken as the lowest value over a window rather than the reading at the
  instant of the solve. That is what a thermal fuse needs: worst case of the
  last half hour, not whatever the dishwasher happened to be doing at 22:00.
* ``charge_room_w`` -- how much battery charging fits *right now*, for the
  executor to clamp a forced charge with between plans. This is the real
  protection; the planner limit only makes it rarely needed.

The battery is what gets throttled: it is symmetric, it responds in seconds,
and charging a little less never hurts anything. The plan's charge is always
the aim: the guard lowers it as far as the phases force, preferably to a hold
at 0 W and only as a last resort to a discharge, and the plan's charge
returns when the phases have been clear for the release window. It never
hands the battery to self-consumption.

Everything above ``PhaseGuard`` is pure and unit-tested without Home Assistant.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.const import UnitOfElectricCurrent, UnitOfElectricPotential, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .const import (
    INVERTER_PHASE_ALL,
    MODE_FORCE_CHARGE,
    MODE_FORCE_DISCHARGE,
    MODE_IDLE,
    PHASE_GUARD_COMMAND_SETTLE_S,
    PHASE_GUARD_COMMAND_TRUST_S,
    PHASE_GUARD_FLEET_STALE_S,
    PHASE_GUARD_MAX_WRITE_INTERVAL_S,
    PHASE_GUARD_MIN_CHARGE_W,
    PHASE_GUARD_MIN_DISCHARGE_W,
    PHASE_GUARD_RECHECK_S,
    PHASE_GUARD_RELEASE_S,
    PHASE_GUARD_SKEW_S,
    PHASE_OVERLOAD_HEAVY,
    PHASE_OVERLOAD_LIGHT,
    PHASE_VOLTAGE_TOLERANCE,
    UNREADABLE_STATES,
)
from .models import GridConfig

_LOGGER = logging.getLogger(__name__)

# Why the real-time clamp cannot run (clamp_blocker). Also the suffix of the
# repair issue's translation key.
CLAMP_OFF_NO_BATTERY_SENSOR = "no_battery_sensor"
CLAMP_OFF_SLOW_PROFILE = "slow_profile"

OVERLOAD_NONE = "none"
OVERLOAD_LIGHT = "light"
OVERLOAD_HEAVY = "heavy"
_OVERLOAD_RANK = {OVERLOAD_NONE: 0, OVERLOAD_LIGHT: 1, OVERLOAD_HEAVY: 2}

_AMP_UNITS = {UnitOfElectricCurrent.AMPERE: 1.0, UnitOfElectricCurrent.MILLIAMPERE: 0.001}
_WATT_UNITS = {UnitOfPower.WATT: 1.0, UnitOfPower.KILO_WATT: 1000.0}
_VOLT_UNITS = {
    UnitOfElectricPotential.VOLT: 1.0,
    UnitOfElectricPotential.MILLIVOLT: 0.001,
    UnitOfElectricPotential.KILOVOLT: 1000.0,
}


# -- pure ---------------------------------------------------------------------


def reading(state: State | None) -> float | None:
    """A sensor's state as a finite number, or None.

    ``float()`` accepts ``"nan"`` and ``"inf"``, which a template sensor can
    produce from a division by zero. Neither is a reading: NaN compares false
    against every limit, so it would sail past the overload checks and only
    fail later, in a ``round()``, while ``inf`` reads as a phase infinitely
    loaded or a battery infinitely charging.
    """
    if state is None or state.state in UNREADABLE_STATES:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def to_amps(value: float, unit: str | None, voltage_v: float) -> float | None:
    """One phase reading as current, or None for a unit this cannot place.

    A missing or unfamiliar unit is refused rather than assumed: reading a
    current sensor as watts would make every phase look 230x emptier than it
    is, which is the one mistake a fuse guard must not make quietly.
    """
    if unit in _AMP_UNITS:
        return value * _AMP_UNITS[unit]
    if unit in _WATT_UNITS and voltage_v > 0:
        return value * _WATT_UNITS[unit] / voltage_v
    return None


def to_volts(value: float, unit: str | None, nominal_v: float) -> float | None:
    """A voltage reading in volts, or None unless it is a plausible phase voltage.

    Bounded rather than trusted: a line-to-line sensor (400 V) picked in place
    of a phase one would make every watt reading look like 40% fewer amps,
    which is the unsafe direction. Plausible means within
    ``PHASE_VOLTAGE_TOLERANCE`` of the configured nominal voltage. A missing
    unit is refused for the same reason ``to_amps`` refuses one.
    """
    if unit not in _VOLT_UNITS:
        return None
    volts = value * _VOLT_UNITS[unit]
    return volts if abs(volts - nominal_v) <= nominal_v * PHASE_VOLTAGE_TOLERANCE else None


def phase_import_limit_w(currents_a: Sequence[float], limit_a: float, voltage_v: float) -> float:
    """The aggregate import that puts the worst phase exactly at ``limit_a``.

    Load added symmetrically lands a third on each phase, so the worst phase
    reaches its limit after ``n * (limit - worst)`` more; the aggregate limit
    is today's total plus that. Phase readings are deliberately *not* clamped
    at zero -- an exporting phase really does lower what the others may import
    -- and the result is, since it only goes negative once a phase is already
    over and zero is the honest answer then. See docs/grid_limits.md.
    """
    n = len(currents_a)
    total = sum(currents_a)
    return max(total + n * limit_a - n * max(currents_a), 0.0) * voltage_v


def charge_headroom_w(
    currents_a: Sequence[float], limit_a: float, voltage_v: float, battery_w: float
) -> float:
    """How much symmetric battery charging fits right now. Negative when over.

    ``battery_w`` is the battery's measured power, positive while charging
    and negative while discharging. Its share is taken back out of each
    phase first, so the answer is the *total* charge that fits, not what
    fits on top of whatever the battery is doing now. Both signs matter: a
    charge left in would measure every cut against a reading that still
    contains it, and a discharge left out hides house load behind the
    battery's output -- the house then looks light, and switching from
    discharge to charge lands both the house and the charge on the phase.
    """
    n = len(currents_a)
    share_a = battery_w / (n * voltage_v)
    worst_base_a = max(current - share_a for current in currents_a)
    return n * (limit_a - worst_base_a) * voltage_v


def discharge_room_w(
    currents_a: Sequence[float], limit_a: float, voltage_v: float, battery_w: float
) -> float:
    """How much symmetric discharge fits before a phase passes the limit exporting.

    A discharge takes the same amount off every phase, so one that relieves an
    overloaded phase pushes the others the other way: a phase already
    exporting 13 A is at 17 A after the discharge that brings L1 back to 15 A.
    The fuse does not care which way the current runs. ``battery_w`` is the
    battery's measured power, positive while charging, taken out first exactly
    as in ``charge_headroom_w``. Zero when a phase is already at the limit.
    """
    n = len(currents_a)
    share_a = battery_w / (n * voltage_v)
    lowest_base_a = min(current - share_a for current in currents_a)
    return max(n * (limit_a + lowest_base_a) * voltage_v, 0.0)


def placement_indices(phase: str | None, phase_count: int) -> tuple[int, ...] | None:
    """The phases (0-based, L1 first) an inverter's AC side is wired to, or None.

    ``all`` is a three-phase inverter sharing its power evenly; on a
    single-phase connection it is simply the one phase. None for an unknown
    placement or one the connection does not have (L2 on a single-phase fuse):
    arbitration refuses rather than guesses where a battery's current goes.
    """
    if phase == INVERTER_PHASE_ALL:
        return tuple(range(phase_count)) if phase_count in (1, 3) else None
    if phase in ("l1", "l2", "l3"):
        index = int(phase[1]) - 1
        return (index,) if index < phase_count else None
    return None


@dataclass(frozen=True, slots=True)
class FleetBattery:
    """One battery's part in a fleet arbitration; watts, positive charging."""

    key: str
    phases: tuple[int, ...]
    planned_w: float
    measured_w: float


def fleet_scales(
    currents_a: Sequence[float],
    limit_a: float,
    voltage_v: float,
    batteries: Sequence[FleetBattery],
) -> tuple[float, float]:
    """The fractions of the planned charging and discharging that fit the phases.

    Each battery's measured power is taken back out of the phase it sits on,
    its planned power added, and every phase must stay within +-``limit_a``:
    the fuse does not care which way the current runs, and one inverter's
    discharge lands on the same phase as another's charge. Charging is cut
    first (``s_c``); discharging only as far as an exporting phase forces
    (``s_d``). Linear in both, so each is a closed-form minimum over the
    phases, settled by a few alternations since cutting one loosens the other.
    A phase already over its limit with every charge at zero stays over: the
    guard never invents a discharge on a fleet site.
    """
    count = len(currents_a)
    base = list(currents_a)
    charge = [0.0] * count
    discharge = [0.0] * count
    for battery in batteries:
        share = 1.0 / (len(battery.phases) * voltage_v)
        for phase in battery.phases:
            base[phase] -= battery.measured_w * share
            if battery.planned_w > 0:
                charge[phase] += battery.planned_w * share
            else:
                discharge[phase] += battery.planned_w * share
    s_c = s_d = 1.0
    for _ in range(4):
        s_c = min(
            [1.0]
            + [
                (limit_a - (base[p] + s_d * discharge[p])) / charge[p]
                for p in range(count)
                if charge[p] > 0
            ]
        )
        s_c = max(s_c, 0.0)
        s_d = min(
            [1.0]
            + [
                (base[p] + s_c * charge[p] + limit_a) / -discharge[p]
                for p in range(count)
                if discharge[p] < 0
            ]
        )
        s_d = max(s_d, 0.0)
    over = any(
        base[p] + s_c * charge[p] + s_d * discharge[p] > limit_a + 1e-9 for p in range(count)
    )
    if over and s_c > 0:
        # Cutting a discharge for an exporting phase can load another phase that
        # carries a charge, and the alternation need not settle: the charge
        # fraction that holds with no discharge always does.
        s_d = 0.0
        s_c = max(
            min([1.0] + [(limit_a - base[p]) / charge[p] for p in range(count) if charge[p] > 0]),
            0.0,
        )
    return s_c, s_d


@dataclass(frozen=True, slots=True)
class FleetSource:
    """A battery's measured-power sensor on a multi-inverter site."""

    key: str
    entity: str | None
    invert: bool = False


@dataclass(slots=True)
class FleetRequest:
    """One battery asking the guard what it may be commanded to."""

    key: str
    phase: str | None
    planned_w: float
    """Positive charging, negative discharging, zero held."""


@dataclass(slots=True)
class FleetArbitration:
    """What the phases let each requested battery do right now."""

    allowed_w: dict[str, float] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)
    """Battery key -> why it cannot be arbitrated; it is not to be commanded."""

    rules: list[str] = field(default_factory=list)


def overload_level(worst_a: float, fuse_a: float) -> str:
    """How close a gG fuse is to blowing, from its rating and the worst phase.

    "light" is above the rating but within 1.25x, which a gG fuse holds for up
    to an hour; "heavy" is beyond that, where 1.5-2x blows it in minutes.
    """
    ratio = worst_a / fuse_a if fuse_a > 0 else 0.0
    if ratio > PHASE_OVERLOAD_HEAVY:
        return OVERLOAD_HEAVY
    if ratio > PHASE_OVERLOAD_LIGHT:
        return OVERLOAD_LIGHT
    return OVERLOAD_NONE


def clamp_blocker(
    *, battery_enabled: bool, battery_power_entity: str | None, min_write_interval_s: float
) -> str | None:
    """Why the real-time clamp cannot run on this install, or None if it can.

    * No battery power sensor. The battery's share has to be *measured*:
      a commanded charge the inverter is not drawing yet (ramping, a BMS
      taper, solar covering it on the DC side, a missed write) makes the
      house look lighter by that much, and a discharge cannot be known at
      all under self-consumption. Subtracting nothing instead undercuts
      every running charge and settles at about half of what fits.
    * A profile that cannot be written fast enough to carry a cut.

    The plan's import limit does not depend on either, and still applies.
    """
    if battery_enabled and not battery_power_entity:
        return CLAMP_OFF_NO_BATTERY_SENSOR
    if min_write_interval_s > PHASE_GUARD_MAX_WRITE_INTERVAL_S:
        return CLAMP_OFF_SLOW_PROFILE
    return None


def clamp_charge(
    planned_w: float, room_w: float | None, *, max_discharge_w: float = math.inf
) -> tuple[str, float, float, list[str]]:
    """Fit a planned forced charge under the room the phases leave.

    ``room_w`` is the symmetric charge that fits, negative when the worst
    phase is over its limit before any charging. Returns the action, the
    power to command, how many watts of the plan's charge were taken away,
    and the rules trace. The plan's charge is always the aim; this only gives
    way as far as the phases force it to, and never leaves the plan's
    direction by more than it has to:

    * the charge fits: as planned;
    * some room, but under ``PHASE_GUARD_MIN_CHARGE_W``: held at 0 W. Not
      self-consumption -- on a hybrid that lets the battery cover the house,
      feeding the very load that is overloading the phase;
    * over the limit by ``PHASE_GUARD_MIN_DISCHARGE_W`` or more even with the
      battery held: discharged by exactly the overage, the one case where
      holding is not enough. ``max_discharge_w`` bounds it (the battery's own
      maximum, what the exporting phases can take, zero for an inverter that
      cannot discharge or while the overload is not yet confirmed); a bound
      under the threshold means a hold instead.
    """
    if room_w is None or planned_w <= room_w:
        return MODE_FORCE_CHARGE, planned_w, 0.0, []
    if room_w >= PHASE_GUARD_MIN_CHARGE_W:
        return (
            MODE_FORCE_CHARGE,
            room_w,
            planned_w - room_w,
            [f"phase guard: charge capped {planned_w:.0f}W→{room_w:.0f}W"],
        )
    if room_w <= -PHASE_GUARD_MIN_DISCHARGE_W and max_discharge_w >= PHASE_GUARD_MIN_DISCHARGE_W:
        relief_w = min(-room_w, max_discharge_w)
        return (
            MODE_FORCE_DISCHARGE,
            relief_w,
            planned_w + relief_w,
            [
                f"phase guard: worst phase {-room_w:.0f}W over its limit with the battery "
                f"held, plan wants {planned_w:.0f}W of charging; discharging {relief_w:.0f}W"
            ],
        )
    return (
        MODE_IDLE,
        0.0,
        planned_w,
        [
            f"phase guard: room for {max(room_w, 0.0):.0f}W of charging, "
            f"plan wants {planned_w:.0f}W; holding the battery at 0W"
        ],
    )


class SlidingMin:
    """The lowest value a piecewise-constant reading took over a time window.

    A reading holds until the next one replaces it, so the minimum over the
    window includes the reading that was current when the window opened, not
    only the ones that arrived inside it -- a meter that has reported nothing
    for a minute has still been reporting its last value all along.

    Kept as a monotonic deque: anything not lower than a newer sample can
    never be the minimum again and is dropped on arrival, so memory stays
    small however often the meter reports.
    """

    def __init__(self, window: timedelta) -> None:
        self.window = window
        # [time, value, superseded_at]; values strictly increasing front to back.
        self._samples: deque[list[Any]] = deque()

    def add(self, at: datetime, value: float) -> None:
        if self._samples:
            # The newest sample is always at the back, whatever was dropped
            # before it, so this is the one reading the new one replaces.
            self._samples[-1][2] = at
        while self._samples and self._samples[-1][1] >= value:
            self._samples.pop()
        self._samples.append([at, value, None])

    def value(self, now: datetime) -> float | None:
        opens = now - self.window
        while self._samples and (ended := self._samples[0][2]) is not None and ended <= opens:
            self._samples.popleft()
        return self._samples[0][1] if self._samples else None

    def clear(self) -> None:
        self._samples.clear()


class SlidingMax:
    """The highest value a piecewise-constant reading took over a time window.

    The mirror of :class:`SlidingMin`, which it is built on.
    """

    def __init__(self, window: timedelta) -> None:
        self._negated = SlidingMin(window)

    def add(self, at: datetime, value: float) -> None:
        self._negated.add(at, -value)

    def value(self, now: datetime) -> float | None:
        lowest = self._negated.value(now)
        return None if lowest is None else -lowest

    def clear(self) -> None:
        self._negated.clear()


# -- Home Assistant -------------------------------------------------------------


class PhaseGuard:
    """Live per-phase readings, and the two limits derived from them."""

    def __init__(
        self,
        hass: HomeAssistant,
        grid: GridConfig,
        *,
        battery_enabled: bool = False,
        battery_power_entity: str | None = None,
        battery_power_invert: bool = False,
        fleet_sources: Sequence[FleetSource] = (),
    ) -> None:
        self.hass = hass
        self.grid = grid
        self.battery_enabled = battery_enabled
        self.battery_power_entity = battery_power_entity
        self.battery_power_invert = battery_power_invert
        # Per-battery sensors of a multi-inverter site; ``battery_w`` is then
        # their sum, and a command is remembered per battery.
        self.fleet_sources = {source.key: source for source in fleet_sources}

        self.currents_a: tuple[float, ...] | None = None
        self.headroom_w: float | None = None
        # Symmetric discharge the most exporting phase can take, same basis as
        # headroom_w. See discharge_room_w.
        self.export_room_w: float | None = None
        # Measured battery power, positive charging; None when there is a
        # battery but no usable reading of it.
        self.battery_w: float | None = None
        # The executor's latest battery write (watts, positive charging) and
        # when it went out; None when the inverter decides for itself. See
        # note_command.
        self._command_w: float | None = None
        self._command_at: datetime | None = None
        self._fleet_commands: dict[str, tuple[float, datetime]] = {}
        # Fractions of a planned fleet charge / discharge that fitted, lowest
        # over the release window, per battery (same release rule as _charge_window).
        self._fleet_windows: dict[tuple[str, str], SlidingMin] = {}
        self.unreadable: list[str] = []
        self.overload = OVERLOAD_NONE
        # The voltage the latest reading was converted with, and whether it
        # was measured or the configured fallback.
        self.voltage_v = grid.phase_voltage_v
        self.voltage_measured = False
        self._warned_voltage = False
        self._charge_window = SlidingMin(timedelta(seconds=PHASE_GUARD_RELEASE_S))
        self._limit_window = SlidingMin(timedelta(minutes=max(grid.phase_limit_window_min, 0)))
        # The plan's limit is fed the highest of the last PHASE_GUARD_SKEW_S,
        # not the raw reading: the phases of one meter update land one after
        # another, and the mix of new and old in between is a dip no real load
        # makes. The charge cap is not: it cuts at once, and a phantom there
        # lasts one release window rather than the plan's whole one.
        self._limit_skew = SlidingMax(timedelta(seconds=PHASE_GUARD_SKEW_S))
        # A discharge is the one command that sends the battery's energy out on
        # a reading, and the phase meter and the battery sensor update
        # independently: a battery that stopped discharging, seen by the meter
        # before its own sensor, reads as a house 3 kW heavier than it is.
        # So a deep overload only counts once it has held for PHASE_GUARD_SKEW_S
        # (the highest headroom of that window is still below the threshold),
        # and, once counted, lasts as long as the release window says.
        self._room_skew = SlidingMax(timedelta(seconds=PHASE_GUARD_SKEW_S))
        self._room_since: datetime | None = None
        self._discharge_confirmed = False
        # Whether any phase is read from a current sensor, which usually carries
        # no direction: an exporting phase then looks like an importing one.
        self._unsigned_phases = False
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._warned_unreadable = False
        # The worst overload logged in the current episode, and when the phases
        # last went clear -- so a phase hovering at its rating is one warning,
        # not one per meter reading.
        self._episode_overload = OVERLOAD_NONE
        self._clear_since: datetime | None = None

    # -- lifecycle ------------------------------------------------------------

    @callback
    def async_start(self) -> None:
        watched = [*self.grid.phase_entities]
        if self.battery_power_entity:
            watched.append(self.battery_power_entity)
        watched.extend(source.entity for source in self.fleet_sources.values() if source.entity)
        self._unsubs.append(
            async_track_state_change_event(self.hass, watched, self._async_state_changed)
        )
        # Not only for a quiet meter: the release window has to expire on time
        # even when no reading changes, or a cut would outlast its cause.
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._async_recheck, timedelta(seconds=PHASE_GUARD_RECHECK_S)
            )
        )
        self.async_update()

    @callback
    def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def note_command(self, power_w: float | None, at: datetime, key: str | None = None) -> None:
        """Record a battery write: watts, positive charging, or None for no setpoint.

        Only lets a reading taken before the battery could have followed count
        as at least this much; see PHASE_GUARD_COMMAND_SETTLE_S. ``key`` names
        the battery on a multi-inverter site.
        """
        if key is not None:
            if power_w is None:
                self._fleet_commands.pop(key, None)
            else:
                self._fleet_commands[key] = (power_w, at)
            return
        self._command_w = power_w
        self._command_at = None if power_w is None else at

    @callback
    def _async_state_changed(self, _event: Event) -> None:
        self.async_update()

    @callback
    def _async_recheck(self, _now: datetime) -> None:
        self.async_update()

    # -- readings -------------------------------------------------------------

    @callback
    def async_update(self, now: datetime | None = None) -> None:
        """Take a fresh reading of every phase and tell whoever is listening."""
        now = now or dt_util.utcnow()
        self._read_voltage()
        currents, unreadable = self._read_phases()
        self.unreadable = unreadable
        if currents is None:
            # Fails open, like the import limit sensor it replaces: a meter
            # integration restarting must not stop the battery charging. The
            # windows are cleared rather than held, since a value held across
            # an outage describes nothing.
            if not self._warned_unreadable:
                _LOGGER.warning(
                    "Phase readings unavailable (%s); the phase guard is not limiting "
                    "charging until they return",
                    ", ".join(unreadable),
                )
                self._warned_unreadable = True
            self.currents_a = None
            self.headroom_w = None
            self.export_room_w = None
            self.battery_w = None
            self.overload = OVERLOAD_NONE
            self._charge_window.clear()
            self._limit_window.clear()
            self._limit_skew.clear()
            self._room_skew.clear()
            self._room_since = None
            self._discharge_confirmed = False
            self._fleet_windows.clear()
        else:
            if self._warned_unreadable:
                _LOGGER.info("Phase readings are back; the phase guard is active again")
                self._warned_unreadable = False
            limit_a = self.grid.phase_limit_a
            voltage = self.voltage_v
            self.currents_a = currents
            self.battery_w = self._read_total_battery_w(now) if self.battery_enabled else 0.0
            # Without a battery reading the headroom is only what fits on top
            # of whatever the battery is doing -- published, but never used to
            # clamp (charge_ready). The window is dropped rather than fed it.
            self.headroom_w = charge_headroom_w(currents, limit_a, voltage, self.battery_w or 0.0)
            if self.battery_w is None:
                self.export_room_w = None
            elif self._unsigned_phases:
                # Nothing says which way the current on a phase runs, so what an
                # exporting phase can still take cannot be known: no discharge.
                self.export_room_w = 0.0
            else:
                self.export_room_w = discharge_room_w(currents, limit_a, voltage, self.battery_w)
            # What the skew held until this reading is recorded first: a dip
            # that outlasted it may be pushed out by this very reading, and
            # would otherwise never reach the window.
            if (held := self._limit_skew.value(now)) is not None:
                self._limit_window.add(now, held)
            self._limit_skew.add(now, phase_import_limit_w(currents, limit_a, voltage))
            if self.battery_w is None:
                self._charge_window.clear()
                self._room_skew.clear()
                self._room_since = None
                self._discharge_confirmed = False
            else:
                self._charge_window.add(now, self.headroom_w)
                self._room_skew.add(now, self.headroom_w)
                if self._room_since is None:
                    self._room_since = now
                self._refresh_discharge_confirmation(now)
            if (steady := self._limit_skew.value(now)) is not None:
                self._limit_window.add(now, steady)
            self._track_overload(currents, now)

        for listener in list(self._listeners):
            listener()

    def _read_phases(self) -> tuple[tuple[float, ...] | None, list[str]]:
        currents: list[float] = []
        unreadable: list[str] = []
        unsigned = False
        for entity_id in self.grid.phase_entities:
            amps = None
            state = self.hass.states.get(entity_id)
            if state is not None and (value := reading(state)) is not None:
                unit = state.attributes.get("unit_of_measurement")
                unsigned = unsigned or unit in _AMP_UNITS
                amps = to_amps(value, unit, self.voltage_v)
            if amps is None:
                unreadable.append(entity_id)
            else:
                currents.append(amps)
        self._unsigned_phases = unsigned
        return (None if unreadable else tuple(currents)), unreadable

    def _read_voltage(self) -> None:
        """The live voltage if there is a sane one, else the configured number.

        Read on every update rather than subscribed to: the phase readings
        and the re-check timer already drive updates, and a voltage that
        changes by a volt every second is not a reason for one of its own.
        Falling back is logged once per outage, like the phase readings.
        """
        entity_id = self.grid.phase_voltage_entity
        volts = None
        if (
            entity_id
            and (state := self.hass.states.get(entity_id)) is not None
            and (value := reading(state)) is not None
        ):
            volts = to_volts(
                value, state.attributes.get("unit_of_measurement"), self.grid.phase_voltage_v
            )
        if entity_id and volts is None and not self._warned_voltage:
            _LOGGER.warning(
                "Voltage sensor %s is unavailable or out of range; converting phase "
                "readings at the configured %.0f V until it is back",
                entity_id,
                self.grid.phase_voltage_v,
            )
            self._warned_voltage = True
        elif volts is not None:
            self._warned_voltage = False
        self.voltage_measured = volts is not None
        self.voltage_v = volts if volts is not None else self.grid.phase_voltage_v

    def _read_total_battery_w(self, now: datetime) -> float | None:
        if not self.fleet_sources:
            return self._read_battery_w(now)
        readings = [self._read_fleet_w(source, now) for source in self.fleet_sources.values()]
        return None if any(value is None for value in readings) else sum(readings)

    def _read_fleet_w(self, source: FleetSource, now: datetime) -> float | None:
        """One fleet battery's measured power, positive charging; None when missing or stale."""
        if not source.entity:
            return None
        state = self.hass.states.get(source.entity)
        if (value := reading(state)) is None or state is None:
            return None
        if now - state.last_reported > timedelta(seconds=PHASE_GUARD_FLEET_STALE_S):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit not in _WATT_UNITS:
            return None
        watts = value * _WATT_UNITS[unit]
        measured = watts if source.invert else -watts
        command = self._fleet_commands.get(source.key)
        if command is None:
            return measured
        command_w, command_at = command
        if now - command_at > timedelta(seconds=PHASE_GUARD_COMMAND_TRUST_S):
            return measured
        if state.last_reported >= command_at + timedelta(seconds=PHASE_GUARD_COMMAND_SETTLE_S):
            return measured
        return max(measured, command_w)

    def _read_battery_w(self, now: datetime) -> float | None:
        """The battery's measured power, positive charging, or None.

        Measured, not the commanded setpoint, which the battery may not be
        drawing (see clamp_blocker) -- with one exception: a reading the
        battery sensor reported before it could reflect the latest write
        counts as no lower than that write (see _with_command). Errs safe in
        both directions on a DC-side sensor: a DC charge reads below its AC
        draw, and a DC discharge above its AC output, so either way the house
        looks slightly heavier than it is.
        """
        if not self.battery_power_entity:
            return None
        state = self.hass.states.get(self.battery_power_entity)
        if (value := reading(state)) is None or state is None:
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit not in _WATT_UNITS:
            return None
        watts = value * _WATT_UNITS[unit]
        # EMHASS's convention is positive for discharge; the invert option is
        # for a sensor that is positive while charging.
        measured = watts if self.battery_power_invert else -watts
        return self._with_command(measured, state, now)

    def _with_command(self, measured_w: float, state: State, now: datetime) -> float:
        """Raise a stale battery reading to the command the battery was just given.

        After a raise, the phase meter shows the new charge seconds before
        the battery sensor's next poll does, and the gap reads as house load:
        the guard would cut the raise it just made, release it a window
        later, and cut it again. A reading reported before the write had
        PHASE_GUARD_COMMAND_SETTLE_S to land is taken as no lower than the
        command, for PHASE_GUARD_COMMAND_TRUST_S at most -- a battery that
        does not follow (full, tapering) shows up on its next poll. Never
        lower than measured: after a cut, a stale higher reading is what the
        meter still carries until the battery has ramped down, and taking the
        lower command early would make the house look heavier and cut again.
        """
        if self._command_w is None or self._command_at is None:
            return measured_w
        if now - self._command_at > timedelta(seconds=PHASE_GUARD_COMMAND_TRUST_S):
            return measured_w
        if state.last_reported >= self._command_at + timedelta(
            seconds=PHASE_GUARD_COMMAND_SETTLE_S
        ):
            return measured_w
        return max(measured_w, self._command_w)

    def _refresh_discharge_confirmation(self, now: datetime) -> None:
        settled = self._room_skew.value(now)
        observed = self._room_since is not None and now - self._room_since >= timedelta(
            seconds=PHASE_GUARD_SKEW_S
        )
        if observed and settled is not None and settled <= -PHASE_GUARD_MIN_DISCHARGE_W:
            self._discharge_confirmed = True
        elif self._discharge_confirmed:
            # Held up by the release window, not by the latest reading: while a
            # discharge is working the readings briefly look better than they
            # are, because the meter moves before the battery sensor does.
            lowest = self._charge_window.value(now)
            self._discharge_confirmed = (
                lowest is not None and lowest <= -PHASE_GUARD_MIN_DISCHARGE_W
            )

    def _track_overload(self, currents: tuple[float, ...], now: datetime) -> None:
        fuse_a = self.grid.main_fuse_a or 0.0
        worst = max(currents)
        level = overload_level(worst, fuse_a)
        if level == OVERLOAD_NONE:
            self._clear_since = self._clear_since or now
            if now - self._clear_since >= timedelta(seconds=PHASE_GUARD_RELEASE_S):
                self._episode_overload = OVERLOAD_NONE
        else:
            self._clear_since = None
        if _OVERLOAD_RANK[level] > _OVERLOAD_RANK[self._episode_overload]:
            # Logged on the way in, and again only if it gets worse. Whether
            # the guard can do anything about it is the executor's business (it
            # may already have cut charging to nothing); this is the record
            # that it happened at all.
            self._episode_overload = level
            _LOGGER.warning(
                "L%d at %.1f A on a %.0f A main fuse (%s overload)",
                currents.index(worst) + 1,
                worst,
                fuse_a,
                level,
            )
        self.overload = level

    # -- outputs --------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self.currents_a is not None

    @property
    def charge_ready(self) -> bool:
        """Whether there is a measured basis for capping a charge right now."""
        return self.currents_a is not None and self.battery_w is not None

    @property
    def charge_room_w(self) -> float | None:
        """Symmetric charging that fits now, negative when a phase is over its limit.

        The lowest headroom of the release window: drops the moment a phase
        climbs, and only comes back up once the phases have stayed clear for
        the whole window. Unclamped, because how far over is what sizes a
        discharge.
        """
        if not self.charge_ready:
            return None
        return self._charge_window.value(dt_util.utcnow())

    @property
    def discharge_limit_w(self) -> float:
        """The most the guard may discharge now: zero until a deep overload is confirmed.

        Then bounded by what the most exporting phase can take on top of
        what it carries.
        """
        if not self.charge_ready or not self._discharge_confirmed or self.export_room_w is None:
            return 0.0
        return self.export_room_w

    @property
    def charge_cap_w(self) -> float | None:
        """Battery charging allowed now: ``charge_room_w``, never below zero."""
        value = self.charge_room_w
        return None if value is None else max(value, 0.0)

    @property
    def import_limit_w(self) -> float | None:
        """The plan's aggregate import limit: the lowest of the smoothing window."""
        if self.grid.phase_limit_window_min <= 0 and self.currents_a is not None:
            return self._limit_skew.value(dt_util.utcnow())
        value = self._limit_window.value(dt_util.utcnow())
        return None if value is None else round(value)

    # -- fleet arbitration ----------------------------------------------------

    def _phases_stale(self, now: datetime) -> bool:
        limit = timedelta(seconds=PHASE_GUARD_FLEET_STALE_S)
        for entity_id in self.grid.phase_entities:
            state = self.hass.states.get(entity_id)
            if state is None or now - state.last_reported > limit:
                return True
        return False

    def arbitrate_fleet(
        self, requests: Sequence[FleetRequest], now: datetime | None = None
    ) -> FleetArbitration:
        """What each requested battery may be commanded to without a phase passing its limit.

        A battery that cannot be placed on the fuse or read right now is
        refused, not passed through: a charge nobody can account for is
        exactly what overloads a phase. The rest are arbitrated together, the
        refused ones staying in the readings as the load they are. Charge and
        discharge fractions are held at their lowest over the release window,
        like the single-battery cap, so a heater cycling does not saw the
        inverters up and down.
        """
        now = now or dt_util.utcnow()
        result = FleetArbitration()
        currents = self.currents_a
        if currents is None:
            reason = "phase readings unavailable"
        elif self._phases_stale(now):
            reason = "phase readings are stale"
        else:
            reason = None
        if reason is not None:
            self._fleet_windows.clear()
            for request in requests:
                result.refused[request.key] = reason
            return result

        batteries: list[FleetBattery] = []
        for request in requests:
            placement = placement_indices(request.phase, len(currents))
            source = self.fleet_sources.get(request.key)
            measured = self._read_fleet_w(source, now) if source else None
            if placement is None:
                result.refused[request.key] = "its inverter's phase placement is unknown"
            elif measured is None:
                result.refused[request.key] = "its power reading is unavailable or stale"
            elif self._unsigned_phases and request.planned_w < 0:
                result.refused[request.key] = (
                    "phase readings do not report current direction; discharge refused"
                )
            else:
                batteries.append(FleetBattery(request.key, placement, request.planned_w, measured))
        if not batteries:
            return result

        s_c, s_d = fleet_scales(currents, self.grid.phase_limit_a, self.voltage_v, batteries)
        for battery in batteries:
            direction = "charge" if battery.planned_w > 0 else "discharge"
            fraction = s_c if battery.planned_w > 0 else s_d
            window = self._fleet_windows.setdefault(
                (battery.key, direction), SlidingMin(timedelta(seconds=PHASE_GUARD_RELEASE_S))
            )
            window.add(now, fraction)
            held = window.value(now)
            fraction = fraction if held is None else min(fraction, held)
            if battery.planned_w == 0:
                result.allowed_w[battery.key] = 0.0
                continue
            allowed = battery.planned_w * fraction
            floor = (
                PHASE_GUARD_MIN_CHARGE_W if battery.planned_w > 0 else PHASE_GUARD_MIN_DISCHARGE_W
            )
            if fraction < 1.0 and abs(allowed) < floor:
                allowed = 0.0
            if abs(allowed - battery.planned_w) >= 1.0:
                result.rules.append(
                    f"phase guard: {battery.key} {direction} {abs(battery.planned_w):.0f}W"
                    f"→{abs(allowed):.0f}W"
                )
            result.allowed_w[battery.key] = allowed
        return result

    def as_attributes(self) -> dict[str, Any]:
        currents = self.currents_a
        cap = self.charge_cap_w
        limit = self.import_limit_w
        return {
            "phase_currents_a": [round(current, 1) for current in currents] if currents else None,
            "worst_phase": f"L{currents.index(max(currents)) + 1}" if currents else None,
            "fuse_a": self.grid.main_fuse_a,
            "limit_a": self.grid.phase_limit_a,
            "voltage_v": round(self.voltage_v, 1),
            "voltage_measured": self.voltage_measured,
            "battery_w": None if self.battery_w is None else round(self.battery_w),
            "charge_cap_w": None if cap is None else round(cap),
            "discharge_limit_w": round(self.discharge_limit_w),
            "import_limit_w": None if limit is None else round(limit),
            "overload": self.overload,
            "unreadable": self.unreadable,
        }


__all__ = [
    "CLAMP_OFF_NO_BATTERY_SENSOR",
    "CLAMP_OFF_SLOW_PROFILE",
    "OVERLOAD_HEAVY",
    "OVERLOAD_LIGHT",
    "OVERLOAD_NONE",
    "FleetArbitration",
    "FleetBattery",
    "FleetRequest",
    "FleetSource",
    "PhaseGuard",
    "SlidingMax",
    "SlidingMin",
    "charge_headroom_w",
    "clamp_blocker",
    "clamp_charge",
    "discharge_room_w",
    "fleet_scales",
    "overload_level",
    "phase_import_limit_w",
    "placement_indices",
    "to_amps",
    "to_volts",
]
