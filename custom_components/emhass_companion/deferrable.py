"""Live state for deferrable loads.

Each deferrable load is a config subentry, and each gets a device. The
subentry stores what the user answered when adding the load; this module holds
the values they can change afterwards.

Those live values are *not* written back into the subentry. Updating a config
entry triggers a reload, which is far too heavy for something a user toggles
from a dashboard. Instead the registry here is the single source of truth at
runtime: entities read and write it, the coordinator reads it when building a
payload, and each entity persists its own value through ``Restore*Entity`` so
the registry can be repopulated after a restart.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import logging
import math
import re
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter, TemperatureConverter

from .const import (
    COMPLETION_CANCELLED,
    COMPLETION_COMPLETED,
    COMPLETION_CUT_SHORT,
    COMPLETION_FINISHED_EARLY,
    COMPLETION_NEVER_STARTED,
    CONF_AVAILABILITY_SCHEDULE,
    CONF_COMFORT_END,
    CONF_COMFORT_PENALTY,
    CONF_COMFORT_START,
    CONF_COMFORT_TEMPERATURE,
    CONF_CONTROL_ENTITY,
    CONF_COOLING_CONSTANT,
    CONF_COP_CURVE,
    CONF_DRAW_END,
    CONF_DRAW_ENERGY,
    CONF_DRAW_START,
    CONF_EARLIEST_START,
    CONF_ENERGY_NEEDED,
    CONF_HEATER_COP,
    CONF_HEATING_RATE,
    CONF_HOT_WATER_PERIODS,
    CONF_LATER_SLOT_PENALTY,
    CONF_LATEST_END,
    CONF_MAX_STARTUPS,
    CONF_MAX_TEMPERATURE,
    CONF_MINIMUM_OFF_TIME,
    CONF_MINIMUM_ON_TIME,
    CONF_MINIMUM_POWER,
    CONF_NOMINAL_POWER,
    CONF_NOMINAL_POWER_EDITED_AT,
    CONF_OPERATING_HOURS,
    CONF_OVERHEAD_POWER,
    CONF_POWER_CHANGE_COST,
    CONF_POWER_CONTROL_ENTITY,
    CONF_POWER_SENSOR,
    CONF_POWER_SEQUENCE,
    CONF_RECURRENCE,
    CONF_SEMI_CONTINUOUS,
    CONF_SENSE,
    CONF_SETBACK_TEMPERATURE,
    CONF_SINGLE_CONSTANT,
    CONF_STANDBY_LOSS,
    CONF_STARTUP_PENALTY,
    CONF_STRICT_TIME_WINDOW,
    CONF_SURPLUS_HEADROOM,
    CONF_SURPLUS_PRIORITY,
    CONF_TANK_VOLUME,
    CONF_TEMPERATURE_SENSOR,
    CONF_THERMAL_INERTIA,
    CONF_THERMAL_MODEL,
    CONFIRMED_RUN_REASONS,
    CONTROL_ENTITY_DOMAINS,
    DEFAULT_COMFORT_PENALTY,
    DEFAULT_HEATER_COP,
    DEFAULT_IDLE_MINUTES,
    DEFAULT_IDLE_POWER_W,
    DEFAULT_LATER_SLOT_PENALTY,
    DEFAULT_SURPLUS_HEADROOM_W,
    DEFAULT_SURPLUS_PRIORITY,
    DEFAULT_TIME_STEP,
    LOAD_MODE_AUTO,
    LOAD_MODE_FORCE_ON,
    LOAD_SUBENTRY_TYPES,
    LOAD_TYPE_STANDARD,
    LOAD_TYPE_THERMAL,
    RECURRENCE_DAILY,
    RECURRENCE_ON_DEMAND,
    RECURRENCE_SURPLUS,
    RECURRENCES,
    SUBENTRY_TYPE_THERMAL,
    THERMAL_MODEL_HEAT_PUMP_ROOM,
    THERMAL_MODEL_ROOM,
    THERMAL_MODEL_WATER_TANK,
)
from .heat_pump_room import HeatPumpModel, HeatPumpRoomConfig
from .models import BatteryConfig, DeferrableLoad, HybridInverterConfig, Plan, PlanRow, Series
from .payload import operating_timesteps
from .stored_time import parse_stored_time
from .surplus import (
    SurplusBudget,
    SurplusSpec,
    allocate,
    battery_reserved_series,
    current_block,
    night_cover_reserve_wh,
    surplus_series,
    total_energy_wh,
)
from .thermal import (
    DEFAULT_COMFORT_END,
    DEFAULT_COMFORT_START,
    DEFAULT_COMFORT_TEMPERATURE,
    DEFAULT_COOLING_CONSTANT,
    DEFAULT_HEATING_RATE,
    DEFAULT_MAX_TEMPERATURE,
    DEFAULT_SETBACK_TEMPERATURE,
    DEFAULT_THERMAL_INERTIA,
    SENSE_HEAT,
    CopCurve,
    ThermalConfig,
    parse_cop_curve,
)
from .water_tank import WaterTankConfig, _resolve_endpoint, hot_water_periods_from_data

_LOGGER = logging.getLogger(__name__)

# A load is considered running above this fraction of its nominal power, with a
# floor so that a standby draw of a few watts never counts as operation.
RUNNING_FRACTION = 0.10
RUNNING_FLOOR_W = 10.0


def state_to_watts(state: State) -> float | None:
    """Parse a state's numeric value as watts, converting from other power units.

    Shared by every reader of a raw power sensor (deferrable and otherwise):
    a `power` device class is not guaranteed to be W -- kW is just as common
    on a whole-appliance meter -- so a reading in another unit would otherwise
    come out 1000x wrong rather than merely absent.
    """
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None

    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit and unit != UnitOfPower.WATT:
        # Not a power unit HA recognises -- nothing sensible to convert
        # from, so fall through and use the raw number rather than
        # discarding a reading entirely.
        with suppress(HomeAssistantError):
            value = PowerConverter.convert(value, unit, UnitOfPower.WATT)
    return value


def parse_power(value: Any) -> tuple[float, ...]:
    """Parse the single Power field without accepting signs, exponents or empty stages."""
    text = str(value)
    if len(text) > 255 or not re.fullmatch(r"\s*\d+(\.\d+)?(\s*,\s*\d+(\.\d+)?)*\s*", text):
        raise ServiceValidationError("Power must contain watts separated by commas")
    values = tuple(float(part) for part in text.split(","))
    if values[0] < 10 or any(value > 100000 for value in values):
        raise ServiceValidationError(
            "First power must be at least 10 W; every value must be at most 100000 W"
        )
    if len(format_power(values)) > 255:
        raise ServiceValidationError("Power is too long; use fewer stages (the last value repeats)")
    return values


def format_power(values: tuple[float, ...]) -> str:
    """The Power field's text: ``1100`` or ``300, 1830, 118``."""
    return ", ".join(f"{value:g}" for value in values)


def expand_power(values: tuple[float, ...], hours: float, step_minutes: int) -> tuple[float, ...]:
    """Validate the runtime and repeat the last stage to fill it."""
    steps = operating_timesteps(hours, step_minutes)
    if 0 < steps < len(values):
        raise ServiceValidationError(
            f"Power has {len(values)} values, one per {step_minutes}-minute step, so it needs "
            f"at least {len(values) * step_minutes / 60:g} h of runtime; Operating hours is {hours:g} h."
        )
    return values + (values[-1],) * (steps - len(values)) if steps else ()


@dataclass(slots=True)
class SequenceCycle:
    """The immutable program snapshot and observations for one commanded cycle."""

    started_at: datetime
    anchor: datetime
    values: tuple[float, ...]
    source: str
    serves_request: bool = False
    seen_running: bool = False
    extension_granted: bool = False

    def ends_at(self, step_minutes: int) -> datetime:
        return self.started_at + timedelta(minutes=len(self.values) * step_minutes)

    def elapsed(self, row_zero: datetime, step_minutes: int) -> int:
        return min(
            len(self.values),
            max(0, int((row_zero - self.anchor).total_seconds() // (step_minutes * 60))),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at.isoformat(),
            "anchor": self.anchor.isoformat(),
            "values": list(self.values),
            "source": self.source,
            "serves_request": self.serves_request,
            "seen_running": self.seen_running,
            "extension_granted": self.extension_granted,
        }


@dataclass(frozen=True, slots=True)
class BatteryLockout:
    """A load's held battery-lockout window -- the ``planned_held`` half only.

    The ``while_running`` half needs no state of its own and is computed fresh
    in :meth:`DeferrableRuntime.to_load`; see
    planning/battery_lockaout_plan.md for why the two are never merged into
    one span.
    """

    start: datetime
    end: datetime
    derived_at: datetime


@dataclass(slots=True)
class DeferrableRuntime:
    """One deferrable load's live state."""

    subentry_id: str
    name: str
    power_sequence: tuple[float, ...] = ()
    sequence_cycle: SequenceCycle | None = None
    sequence_start_pending: bool = False
    last_completed_day: date | None = None
    _sequence_restored: bool = False
    sequence_step_minutes: int = DEFAULT_TIME_STEP
    power_edited_at: str | None = None
    """The subentry's reconfigure stamp this runtime was seeded from."""
    _save_sequence: Callable[[], None] | None = field(default=None, repr=False)

    @property
    def power_values(self) -> tuple[float, ...]:
        return self.power_sequence or (self.nominal_power_w,)

    @property
    def is_sequence(self) -> bool:
        return len(self.power_sequence) > 1

    @property
    def sequence_cycle_active(self) -> bool:
        return self.sequence_cycle is not None

    def sequence_changed(self) -> None:
        if self._save_sequence is not None:
            self._save_sequence()

    def sequence_owes(self, now: datetime) -> bool:
        return (
            self.enabled
            and self.participates
            and not self.in_recurrence_delay(now)
            and not (
                self.recurrence == RECURRENCE_DAILY
                and self.last_completed_day == self.sequence_day(now)
            )
        )

    def sequence_day(self, at: datetime) -> date:
        """The day whose daily run a moment belongs to.

        The local date, except in the early-morning half of a window that
        crosses midnight: a 22:00-06:00 cycle that started at 23:00 and ended
        at 01:00 is yesterday's run, and crediting it to the calendar date
        would leave the same window owing a second one.
        """
        local = dt_util.as_local(at)
        start, end = self.earliest_start, self.latest_end
        if (
            self.use_time_window
            and start is not None
            and end is not None
            and start > end
            and local.time() < end
        ):
            return local.date() - timedelta(days=1)
        return local.date()

    def sequence_startable(self, step_minutes: int) -> bool:
        """Whether the current Power and runtime give a cycle at all."""
        try:
            return bool(expand_power(self.power_values, self.operating_hours, step_minutes))
        except ServiceValidationError:
            return False

    # Owned by the subentry: what the load *is*, rather than what it is
    # currently being asked to do.
    load_type: str = LOAD_TYPE_STANDARD
    power_sensor: str | None = None
    control_entity: str | None = None
    availability_schedule: str | None = None
    power_control_entity: str | None = None
    strict_time_window: bool = False
    temperature_sensor: str | None = None
    sense: str = SENSE_HEAT
    thermal_model: str = THERMAL_MODEL_ROOM
    cop_curve: CopCurve = ()
    """Room heat pump COP against outdoor temperature, owned by the subentry."""
    heat_pump_model: HeatPumpModel | None = None
    """The building and heat pump of a heat pump room; None if incomplete."""
    effective_heat_pump_model: HeatPumpModel | None = None
    """Backend-adapted heat pump model synced for running-threshold checks."""
    max_thermal_power_supported: bool = False
    """Whether the connected EMHASS backend supports ``max_thermal_power`` (0.19.0+)."""
    max_forecast_cop: float | None = None
    """Highest COP forecast over the active horizon for this heat pump, if known."""
    later_slot_penalty: float = DEFAULT_LATER_SLOT_PENALTY
    tank_volume_litres: float = 0.0
    standby_loss_w: float = 0.0
    heater_cop: float = DEFAULT_HEATER_COP
    comfort_penalty: float = DEFAULT_COMFORT_PENALTY
    draw_start: time | None = None
    draw_end: time | None = None
    draw_energy_kwh: float = 0.0
    hot_water_periods: list[dict[str, Any]] | None = None

    # Thermal tuning, owned by entities like every other optimiser input. The
    # physics (rates, inertia) live here rather than in the subentry because
    # they are calibrated iteratively -- "my house warms faster than that" is a
    # dashboard adjustment, not a reconfiguration.
    heating_rate: float = DEFAULT_HEATING_RATE
    cooling_constant: float = DEFAULT_COOLING_CONSTANT
    thermal_inertia: float = DEFAULT_THERMAL_INERTIA
    comfort_temperature: float = DEFAULT_COMFORT_TEMPERATURE
    setback_temperature: float = DEFAULT_SETBACK_TEMPERATURE
    max_temperature: float = DEFAULT_MAX_TEMPERATURE
    comfort_start: time = DEFAULT_COMFORT_START
    comfort_end: time = DEFAULT_COMFORT_END

    # Owned by entities from here down.
    enabled: bool = True
    nominal_power_w: float = 0.0
    minimum_power_w: float = 0.0
    overhead_power_w: float = 0.0
    operating_hours: float = 0.0
    use_time_window: bool = False
    earliest_start: time | None = None
    latest_end: time | None = None
    semi_continuous: bool = True
    single_constant: bool = False
    startup_penalty: float = 0.0
    power_change_cost: float = 0.0
    max_startups: int = 0
    minimum_on_time_minutes: float = 0.0
    minimum_off_time_minutes: float = 0.0
    # Per-load battery lockout (planning/battery_lockaout_plan.md), entity-owned
    # like everything else here. Off emits nothing, regardless of whatever a
    # previous run latched into battery_lockout below.
    battery_lockout_enabled: bool = False
    # The held half of the lockout window only -- latched by
    # DeferrableRegistry.apply_battery_lockout and *not* reset every run, unlike
    # surplus_budget; see that method's docstring for why. The while_running
    # half needs no state of its own and is computed fresh in to_load.
    battery_lockout: BatteryLockout | None = field(default=None, repr=False)
    # Set by invalidate_battery_lockout when a setting of this load changes: no
    # plan generated before this instant may latch a held window, since it was
    # solved against the settings the user just replaced.
    battery_lockout_stale_before: datetime | None = field(default=None, repr=False)
    mode: str = LOAD_MODE_AUTO
    # When Run now was last pressed. Only a backstop for ending a forced run;
    # like ``mode`` itself it does not survive a restart, which already returns
    # the load to auto.
    forced_at: datetime | None = None

    # What counts as "finished" for an on-demand run, and for how long it has to
    # read that way. Only consulted for a load with a real power sensor -- see
    # :attr:`metered`. 0 minutes means one optimisation timestep.
    idle_power_w: float = DEFAULT_IDLE_POWER_W
    idle_minutes: float = DEFAULT_IDLE_MINUTES

    # Whether this load wants its operating_hours every day (the only
    # behaviour before this field existed) or only once armed by a request --
    # see docs/on_demand_loads.md. Entity-owned, like everything else below.
    recurrence: str = RECURRENCE_DAILY
    requested: bool = False

    # How long after a request the run must be finished. 0 means no deadline,
    # matching EMHASS's own convention that 0 is "unconstrained". Only
    # meaningful on demand: a duration needs an instant to count from, and a
    # daily load has no request event to anchor to -- for one of those, "within
    # 4 h of a fixed 06:00 opening" is just a narrower window, which latest_end
    # already expresses. See docs/on_demand_loads.md.
    run_within_hours: float = 0.0

    # Surplus loads only. The headroom is a margin against PV forecast error;
    # the energy cap is a total ("put 20 kWh in the car"), 0 meaning the load
    # simply runs on whatever is spare until its request is turned off.
    surplus_headroom_w: float = DEFAULT_SURPLUS_HEADROOM_W
    energy_needed_kwh: float = 0.0
    # Whether an armed run takes the front of the sunny stretch or is left for
    # EMHASS to place anywhere inside it. Not a second way to arm the load --
    # the request is still what decides *whether* it runs, this only decides
    # *when* inside what the sun allows. See surplus.allocate.
    start_asap: bool = False
    # Which surplus load claims a shared series first -- lower first, ties
    # broken by name (see DeferrableRegistry.apply_surplus). Meaningless with
    # only one surplus load.
    surplus_priority: int = DEFAULT_SURPLUS_PRIORITY

    # What surplus.allocate last decided this load may ask for. Re-derived from
    # the previous plan on every run, so it is never carried across cycles: an
    # empty budget is the correct answer before the first optimisation, and the
    # load parks itself until one exists.
    surplus_budget: SurplusBudget = field(default_factory=SurplusBudget)

    # Observed from the load's own power sensor.
    runtime_today: timedelta = timedelta()
    running_since: datetime | None = None
    # Symmetric to running_since -- "continuously off since". Neither survives
    # a restart (see continuous_on_timesteps/continuous_off_timesteps below),
    # the same conservative fallback runtime_today already uses.
    off_since: datetime | None = None
    # Last write of the restored runtime; stands in for a stop we never saw.
    restored_stop: datetime | None = None
    runtime_day: date | None = None
    # The runtime sensor's restored value and when it was written, held until
    # every platform has restored its settings: whether it belongs to today
    # depends on the window, which the time entities restore.
    restored_runtime: tuple[timedelta, datetime] | None = None

    # The anchor a deadline counts from, and progress measured against *it*
    # rather than the calendar day. A request armed at 23:00 outlives the
    # midnight reset (docs/on_demand_loads.md), so runtime_today would report
    # zero completed steps after midnight and EMHASS would re-schedule the
    # whole target -- running the load twice.
    requested_at: datetime | None = None
    request_runtime: timedelta = timedelta()

    # The commanded clock, and the two observations that judge it.
    #
    # An on-demand run is measured by how long it was *told* to run, not by how
    # long its meter saw it draw. The meter under-counts every appliance that
    # duty-cycles -- a dishwasher spends a third of its program filling, soaking
    # and draining below any sensible running threshold -- so a request judged
    # on measured time can outlive a finished cycle indefinitely, and keeps
    # asking EMHASS for hours it has already been given. Commanded time is also
    # what a load with no power sensor has always been judged on (state_to_power
    # reports nominal whenever the control entity is on), so this makes the
    # metered and unmetered paths agree rather than inventing a third rule.
    #
    # It is *commanded* time and not wall clock: a plan that splits a run across
    # two blocks must not be credited with the gap between them.
    commanded_since: datetime | None = None
    command_runtime: timedelta = timedelta()
    # Whether the executor has said anything about this load yet. False for the
    # whole of a restart until the first apply, and the difference between "we
    # are not commanding this load" and "we have not heard yet" -- readings
    # arriving in that gap must not be allowed to throw away a restored idle
    # window on the strength of a command nobody has issued.
    commands_seen: bool = field(default=False, repr=False)
    # Set when an armed on-demand request is restored after a restart with
    # prior commanded time and seen_running already latched. Bridges
    # mid_program() across a restart that lands during a low-power phase dip
    # (when running_since, off_since, and commanded_since are all empty).
    restored_mid_program: bool = field(default=False, repr=False)
    # Latched by the first reading at or above the running threshold since the
    # request was armed. Its absence is what separates "the appliance finished"
    # from "the appliance never started", which otherwise read identically: no
    # power now. Also what stops the fill phase at the very start of a program
    # being mistaken for the end of one.
    seen_running: bool = False
    # Continuously idle since -- idle meaning a *reading* below idle_power_w
    # while the load is being told to run. Both halves matter. An unavailable
    # sensor is not a reading, and a load nobody is asking to run is expected to
    # draw nothing; treating either as idle would call an interrupted run
    # finished.
    idle_since: datetime | None = None

    # Why the last run ended, and when. Outlives the request -- see cancel().
    last_completion_reason: str | None = None
    last_completion_at: datetime | None = None
    # The last few readings the run was judged on, for diagnostics only: the
    # sensor's own history says what it did, not what Companion saw of it.
    recent_readings: deque[tuple[datetime, float | None]] = field(
        default_factory=lambda: deque(maxlen=RECENT_READINGS), repr=False, compare=False
    )

    # Minimum hours between two runs, counted from the end of the last
    # *confirmed* run (see confirm_run). 0 means no delay. Unlike
    # last_completion_at this is not stamped by a run that never started, a
    # cancellation, or an unmetered no-show, so a missed run does not restart
    # the clock -- the delay is a rolling window from the last real run.
    minimum_hours_between_runs: float = 0.0
    last_run_end: datetime | None = None

    # How far the plan-trusting fallback below has already replayed. Only ever
    # advanced for a load with no running_source; irrelevant otherwise.
    plan_assumed_until: datetime | None = field(default=None, repr=False)

    # Whether the plan currently in force already asked for this load at this
    # moment -- refreshed once per cycle by the registry, never inferred here.
    # The distinction it carries is between a run this integration chose and one
    # that merely happened, and only the first may be pinned into EMHASS's
    # timestep 0. See to_load's current_power_w.
    plan_scheduled_now: bool = field(default=False, repr=False)
    # The power that plan chose for this moment, alongside the flag. A
    # modulating load may be planned well below nominal, and pinning nominal
    # instead can demand more than the grid limit allows at timestep 0.
    plan_power_now_w: float = field(default=0.0, repr=False)

    _listeners: list[Callable[[], None]] = field(default_factory=list, repr=False)

    # -- observation ----------------------------------------------------------

    @property
    def is_thermal(self) -> bool:
        """Whether the optimiser controls this load's temperature, not its run time."""
        return self.load_type == LOAD_TYPE_THERMAL

    @property
    def is_water_tank(self) -> bool:
        """Whether this is an explicitly configured immersion tank."""
        return self.is_thermal and self.thermal_model == THERMAL_MODEL_WATER_TANK

    @property
    def spans_daily_windows(self) -> bool:
        """Whether this water tank spans multiple daily heating windows."""
        return (
            self.recurrence == RECURRENCE_DAILY
            and self.use_time_window
            and self.is_water_tank
            and self.earliest_start is not None
            and self.latest_end is not None
        )

    @property
    def is_heat_pump_room(self) -> bool:
        """Whether this room is described by its building and heat pump."""
        return self.is_thermal and self.thermal_model == THERMAL_MODEL_HEAT_PUMP_ROOM

    @property
    def is_measured_room(self) -> bool:
        """A room described by its measured heating rate and cooling constant."""
        return self.is_thermal and not self.is_water_tank and not self.is_heat_pump_room

    @property
    def is_running(self) -> bool:
        return self.running_since is not None

    @property
    def participates(self) -> bool:
        """Whether this load has standing demand right now.

        A daily load always does, matching the only behaviour that existed
        before recurrence was a choice. An on-demand load has none until
        armed -- dropping out of participation while unrequested is what
        stops EMHASS being asked for operating_hours every day regardless of
        whether anyone needs it. A surplus load is armed the same way, and so
        needs no special case here.
        """
        return self.recurrence == RECURRENCE_DAILY or self.requested

    def in_recurrence_delay(self, now: datetime) -> bool:
        """Whether the minimum time since the last confirmed run has not passed."""
        if self.minimum_hours_between_runs <= 0 or self.last_run_end is None:
            return False
        return now < self.last_run_end + timedelta(hours=self.minimum_hours_between_runs)

    def confirm_run(self, at: datetime) -> None:
        """Record that a run really happened, ending at ``at``."""
        if self.last_run_end is None or at > self.last_run_end:
            self.last_run_end = at

    @property
    def on_demand(self) -> bool:
        """Whether a request is the thing that makes this load want to run.

        Also the gate on the *deadline*-shaped settings specifically:
        ``run_within_hours`` needs a target run length to count down against,
        which a surplus load does not have. Use :attr:`armable` for the
        question "does the Requested switch mean anything here".
        """
        return self.recurrence == RECURRENCE_ON_DEMAND

    @property
    def on_surplus(self) -> bool:
        """Whether this load's run time is derived from the plan's exports.

        The gate on everything a surplus load has taken over: its operating
        hours, time window and deadline are computed in :mod:`surplus`, so the
        entities offering them report unavailable rather than accepting values
        nothing will read.
        """
        return self.recurrence == RECURRENCE_SURPLUS

    @property
    def armable(self) -> bool:
        """Whether the Requested switch decides if this load runs.

        True for both request-driven recurrences. What differs is how the
        request *ends*: an on-demand run disarms itself once it has had its
        operating hours, while a surplus run keeps taking whatever is spare
        until either its energy cap is met or the switch is turned off.
        """
        return self.on_demand or self.on_surplus

    @property
    def metered(self) -> bool:
        """Whether this load has a meter of its own to be believed.

        Gated on the configured sensor and deliberately *not* on
        :attr:`running_source` or :attr:`is_running`: without a power sensor
        those fall back to the control entity, which is on because we just
        switched it on. That reading is our own intent handed back to us, and
        every completion rule below would be reading its own command as
        evidence -- "still drawing" would be permanently true, and the load
        would hold past its target every single run.
        """
        return self.power_sensor is not None

    @property
    def idle_threshold_w(self) -> float:
        """The reading below which this load counts as finished, not merely quiet.

        Clamped below the running threshold: an idle floor at or above the
        point where the load counts as running would make a load both running
        and finished at once, and the number entity's own maximum can be
        outrun by a later change to nominal_power_w.
        """
        return min(self.idle_power_w, self.running_threshold_w)

    def idle_window(self, step_minutes: int) -> timedelta:
        """How long a load must read idle before the run is called finished.

        One optimisation timestep by default, which is comfortably longer than
        the gaps a program leaves between its own phases and short enough to
        free the appliance within one planning cycle.
        """
        minutes = self.idle_minutes if self.idle_minutes > 0 else step_minutes
        return timedelta(minutes=minutes)

    @property
    def surplus_run_floor_w(self) -> float:
        """The power below which giving this load a timestep achieves nothing.

        A semi-continuous load can only be off or at its nominal power, so a
        timestep offering less than that is useless to it. One that may
        modulate can make do with anything down to its floor.
        """
        if self.semi_continuous:
            return self.nominal_power_w
        return self.minimum_power_w

    def delivered_energy_wh(self, now: datetime) -> float:
        """Energy delivered since the current request was armed.

        Exact for a semi-continuous load, which draws its nominal power or
        nothing. For one that may modulate this over-states delivery whenever
        it runs below nominal, so the cap is reached early and the load stops
        short rather than over-running -- the safe direction, and the reason
        the energy cap is documented as approximate for variable-power loads.
        """
        hours = self.elapsed_since_request(now).total_seconds() / 3600
        return hours * self.nominal_power_w

    def remaining_energy_wh(self, now: datetime) -> float | None:
        """What is left of an energy cap, or None when there is no cap."""
        if self.energy_needed_kwh <= 0:
            return None
        return max(self.energy_needed_kwh * 1000 - self.delivered_energy_wh(now), 0.0)

    @property
    def deadline_at(self) -> datetime | None:
        """When a pending request must be finished, or None for no deadline.

        Anchored at ``requested_at`` and *not* recomputed from "now": a
        deadline re-derived on every optimisation would slide forward with the
        clock and never arrive.
        """
        if not self.on_demand or not self.requested:
            return None
        if self.requested_at is None or self.run_within_hours <= 0:
            return None
        return self.requested_at + timedelta(hours=self.run_within_hours)

    def invalidate_battery_lockout(self) -> None:
        """Drop the held lockout window after a change to this load's settings.

        The held window is only ever extended, never moved (see
        :meth:`DeferrableRegistry.apply_battery_lockout`), so without this a
        run_within or time-window edit that moves the load's block leaves the
        latch pricing the old slot while the load runs unprotected in the new
        one (seen live 2026-09-30: latch on tomorrow midday, car moved to
        tonight). Clearing alone is not enough: the refresh the edit triggers
        still derives from the *previous* plan, which predates the edit, so
        that plan and any older one are barred from latching too.
        """
        self.battery_lockout = None
        self.battery_lockout_stale_before = dt_util.utcnow()

    @property
    def running_threshold_w(self) -> float:
        reference_w = self.nominal_power_w
        if (
            self.is_heat_pump_room
            and (model := self.effective_heat_pump_model or self.heat_pump_model) is not None
            and self.max_thermal_power_supported
        ):
            reference_w = model.min_capped_electrical_power_w(
                reference_w, self.minimum_power_w, max_cop=self.max_forecast_cop
            )
        return max(reference_w * RUNNING_FRACTION, RUNNING_FLOOR_W)

    def plan_runs_at(self, watts: float) -> bool:
        """Whether a plan row's power means "run now".

        A sequence's first stage may be as low as RUNNING_FLOOR_W (the parser's
        minimum), so it starts at that floor inclusive; 10 % of the peak would
        never start ``150, 2000``. Scalar loads keep their relative threshold.
        """
        if self.is_sequence:
            return watts >= RUNNING_FLOOR_W
        return watts > self.running_threshold_w

    @property
    def running_source(self) -> str | None:
        """The entity whose state says whether this load is running.

        A power sensor is the honest answer -- it measures the load rather than
        the intent. The control entity is a good enough stand-in when there is
        no meter: if it is on, then either the executor or the user's own
        automation switched the load on, which is exactly what EMHASS is being
        told. Tracking this ourselves is what lets EMHASS know work has already
        been done today; EMHASS keeps no history of its own between runs.
        """
        return self.power_sensor or self.control_entity

    def observe(self, state: State | None, now: datetime) -> None:
        """Fold a reading from this load's running source into the accumulator."""
        self.observe_power(self.state_to_power(state), now)

    def state_to_power(self, state: State | None) -> float | None:
        """Interpret a running-source state as watts, or None for "no reading"."""
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return None
        if state.state in (STATE_ON, STATE_OFF):
            # A switch, input_boolean or script only says on or off. Reading
            # "on" as the full nominal power is the same assumption EMHASS's
            # semi-continuous model makes, and clears running_threshold_w by
            # construction rather than by luck.
            return self.nominal_power_w if state.state == STATE_ON else 0.0
        return state_to_watts(state)

    def assume_from_plan(self, rows: Iterable[PlanRow], index: int, now: datetime) -> None:
        """Trust our own last plan in place of a reading nothing can provide.

        With no power sensor and no control entity, there is no way to observe
        this load at all -- so without this, ``completed_timesteps`` would stay
        0 forever and EMHASS would re-propose the full ``operating_hours``
        target on every MPC cycle for the rest of the day, never learning that
        an earlier window was already served (see docs/plan_output_schema.md
        and the "already running" discussion in the PR that added this).

        This is a deliberate trade: with a real running_source, EMHASS's
        knowledge tracks the physical world. Without one, it tracks *our own
        past recommendation* -- accurate only to the extent the plan was
        actually followed, with no way to notice if it was not. That is a much
        better default than pretending nothing ever ran, but it is still a
        guess, which is why a real source always wins when one exists (guarded
        by the caller checking ``running_source is None`` first).

        Replays exactly the newly-elapsed slice of ``rows`` -- the half-open
        interval ``(plan_assumed_until, now]`` -- through the same
        ``observe_power`` accumulator a live sensor would drive, so a plan that
        scheduled this load on and then off is folded into ``runtime_today``
        the same way a real reading crossing the threshold would be. Advancing
        the cursor to ``now`` unconditionally (not just to the last replayed
        row) is what keeps this idempotent if the same plan is handed back
        again next cycle, e.g. while EMHASS is repeatedly infeasible: rows
        already replayed are skipped, and once the plan's own horizon is behind
        us there is nothing left to assume, exactly as if the trail had gone
        cold.
        """
        since = self.plan_assumed_until
        for row in rows:
            if row.timestamp > now:
                break
            if since is not None and row.timestamp <= since:
                continue
            if index < len(row.deferrables):
                self.observe_power(row.deferrables[index], row.timestamp)
        self.plan_assumed_until = now

    def elapsed_today(self, now: datetime) -> timedelta:
        """Runtime so far today, including any in-progress run."""
        self._ensure_runtime_day(now)
        total = self.runtime_today
        if self.running_since is not None:
            total += self._daily_span(now)
        return total

    def _daily_span(self, now: datetime) -> timedelta:
        """Clip delayed plan replay to the current overnight accounting day."""
        start = self.running_since
        if self.runtime_uses_window_day and self.runtime_day is not None:
            start = max(start, self._window_close_at(self.runtime_day, now))
            return max(now - start, timedelta())
        return now - start

    def elapsed_since_request(self, now: datetime) -> timedelta:
        """Runtime since the pending request was armed.

        A run already in progress when the request arrived counts only from
        the request onwards: the user asked for a *fresh* run, and crediting
        minutes that predate the request would disarm it early.
        """
        if self.requested_at is None:
            return timedelta()
        total = self.request_runtime
        if self.running_since is not None:
            total += now - max(self.running_since, self.requested_at)
        return total

    def elapsed_commanded(self, now: datetime) -> timedelta:
        """How long this load has been told to run since the request was armed.

        The clock an on-demand run is judged against, on both sides of the
        question: it decides when the run is over *and* how many timesteps the
        payload credits as already done, so the disarm and EMHASS can never
        disagree about how far along the same run is.
        """
        total = self.command_runtime
        if self.commanded_since is not None:
            anchor = self.commanded_since
            if self.requested_at is not None:
                anchor = max(anchor, self.requested_at)
            total += now - anchor
        return total

    def elapsed_towards_target(self, now: datetime) -> timedelta:
        """Progress against whatever this load's target currently is.

        Commanded time for a pending on-demand run, measured time otherwise.
        The split is deliberate rather than an inconsistency. An on-demand run
        is a deal -- "you get 1.25 h of cheap electricity" -- and only the deal
        can say when it has been honoured; a daily load is asking a different
        question, "has this appliance done today's work", where a cycle the user
        started by hand counts and a commanded hour that never reached the
        appliance does not.

        A surplus load keeps measured time too: its target is an energy cap, not
        a run length, and commanded time cannot be compared against it.

        An armed request with no anchor falls back to the day. That pairing is
        not reachable through :meth:`request`, but a request restored from
        before anchors existed is exactly that, and per-day accounting is the
        behaviour it was armed under.
        """
        if self.requested and self.requested_at is not None:
            if self.on_demand:
                return self.elapsed_commanded(now)
            if self.armable:
                return self.elapsed_since_request(now)
        return self.elapsed_today(now)

    def observe_command(self, commanded: bool, now: datetime) -> None:
        """Fold the executor's decision for this load into the commanded clock.

        Called with what was actually commanded, from the one place that knows
        it was applied -- a decision computed while the control switch is off
        commands nothing, and must not be credited as run time.
        """
        if (
            commanded
            and self.is_sequence
            and self.sequence_cycle is None
            and (self.sequence_start_pending or self.sequence_owes(now))
        ):
            values = expand_power(
                self.power_values, self.operating_hours, self.sequence_step_minutes
            )
            if not values and self.sequence_start_pending:
                # Runtime set to zero after Run now: nothing to start, and a
                # pending start nothing can clear would hold the load on.
                self.sequence_start_pending = False
                self.sequence_changed()
            if values:
                seconds = self.sequence_step_minutes * 60
                anchor = datetime.fromtimestamp(
                    round(now.timestamp() / seconds) * seconds, tz=now.tzinfo
                )
                self.sequence_cycle = SequenceCycle(
                    now,
                    anchor,
                    values,
                    "run_now" if self.sequence_start_pending else "planned",
                    self.requested,
                    self.is_running if self.metered else False,
                )
                self.sequence_start_pending = False
                self.sequence_changed()
                self.notify()
        self.commands_seen = True
        if commanded:
            if self.commanded_since is None:
                self.commanded_since = now
            return
        self.restored_mid_program = False
        if self.commanded_since is None:
            return
        anchor = self.commanded_since
        if self.requested_at is not None:
            anchor = max(anchor, self.requested_at)
        self.command_runtime += max(now - anchor, timedelta())
        self.commanded_since = None
        # Not being asked to run is not evidence of having finished.
        self.idle_since = None

    @property
    def is_commanded(self) -> bool:
        return self.commanded_since is not None

    def mid_program(self, now: datetime, step_minutes: int) -> bool:
        """Whether an unbroken, metered load is between two phases of its program.

        ``is_running`` is a threshold crossing, so it is false for every dip a
        program takes below the running threshold: a dishwasher passes through
        3-20 W between phases and finishes on a ten-minute tail of 3-4 W.
        Reported as ``def_current_state`` that reads "off" to EMHASS, which
        pins a currently-on unbroken load for its whole remaining run and
        otherwise treats the run as finished and re-places the rest wherever
        is cheapest. The plan then stopped asking for the load at the next
        timestep and the executor cut a dishwasher with 15 % of its cycle left
        (seen live 2026-10-10).

        Judged by the same evidence as "finished", so the two cannot disagree:
        the load has run since it was last commanded on, and has not read idle
        for a whole idle window. Only a run we are commanding qualifies, which
        keeps an appliance that merely drew power on its own out of it, and
        only an unbroken one, since a load that may be split gains nothing
        from being called on.

        Across a restart that lands during a low-power dip, ``off_since`` and
        ``commanded_since`` are empty, so an armed on-demand request restored
        with prior commanded time and ``seen_running`` bridges the gap via
        ``restored_mid_program`` until live tracking takes over or the executor
        stops commanding it.
        """
        if (
            self.is_sequence
            or not self.single_constant
            or not self.metered
            or self.idle_for(now) >= self.idle_window(step_minutes)
        ):
            return False
        if (
            self.is_commanded
            and self.off_since is not None
            and self.commanded_since is not None
            and self.off_since >= self.commanded_since
        ):
            return True
        return (
            self.restored_mid_program
            and self.on_demand
            and self.requested
            and self.idle_counts
            and bool(self.recent_readings)
            and self.recent_readings[-1][1] is not None
        )

    @property
    def idle_counts(self) -> bool:
        """Whether an idle reading right now could mean the appliance finished.

        Only while the load is being told to run: a gap the plan itself left
        between two blocks of the same run is idle for a reason that has
        nothing to do with the appliance. The "not heard from yet" case counts
        as well, so that the readings arriving between a restart and the first
        executor apply cannot discard an idle window restored from before it.
        """
        return self.is_commanded or not self.commands_seen

    def observe_power(self, watts: float | None, now: datetime) -> None:
        """Fold a power reading into the runtime accumulator."""
        self._ensure_runtime_day(now)
        self.recent_readings.append((now, watts))
        if watts is None:
            # Treat an unavailable sensor as "stop counting" rather than
            # guessing; an unbounded open interval would inflate runtime. It is
            # not an idle reading either -- a plug that dropped off the network
            # tells us nothing about whether the appliance behind it finished.
            self._stop(now)
            self.idle_since = None
            return

        if watts >= self.running_threshold_w:
            if self.sequence_cycle is not None and not self.sequence_cycle.seen_running:
                self.sequence_cycle.seen_running = True
                self.sequence_changed()
            self.seen_running = True
            if self.is_commanded:
                self.restored_mid_program = False
            if self.running_since is None:
                self.running_since = now
                self.off_since = None
        elif not self._still_in_program(watts):
            self._stop(now)

        if watts >= self.idle_threshold_w or not self.idle_counts:
            # Above the idle floor the appliance is doing *something*, even if
            # too little to count as running -- a drying phase is not a finished
            # program. Uncommanded, an idle reading is only what we asked for.
            self.idle_since = None
        elif self.idle_since is None:
            self.idle_since = now

    def _still_in_program(self, watts: float) -> bool:
        """Whether a reading below the running threshold is still the same run.

        Starting needs the running threshold, which is what separates a program
        from the standby draw of a display. Stopping needs only the idle floor:
        a dishwasher passes through 3-20 W between phases and ends on a ten
        minute tail of 3-4 W, and that is still the program running. Ending the
        run at the running threshold told EMHASS an unbroken load was off in
        the middle of it, so the rest was re-placed hours later and the plug
        was cut (seen live 2026-10-10).

        Only an on-demand metered load, the only kind with an idle floor to
        configure. A floor of 0 W cannot hold a load on: a dead meter would
        keep it running forever.
        """
        return (
            self.on_demand
            and self.metered
            and self.running_since is not None
            and watts > 0
            and watts >= self.idle_threshold_w
        )

    def idle_for(self, now: datetime) -> timedelta:
        """How long this load has read idle while being told to run."""
        if self.idle_since is None:
            return timedelta()
        return max(now - self.idle_since, timedelta())

    def _stop(self, now: datetime) -> None:
        if self.running_since is None:
            return
        self.runtime_today += self._daily_span(now)
        if self.requested_at is not None:
            # Clamped for the same reason observe_command's clock is: a span
            # that closed before the request was armed owes it nothing. Without
            # this, assume_from_plan replaying a block stamped wholly before
            # requested_at -- which a cold plan_assumed_until does after a
            # restart -- subtracts the gap, under-crediting the run so the
            # auto-disarm fires late.
            self.request_runtime += max(
                now - max(self.running_since, self.requested_at), timedelta()
            )
        self.running_since = None
        self.off_since = now

    @property
    def runtime_uses_window_day(self) -> bool:
        """Daily scalar overnight loads carry their credit across midnight."""
        return (
            self.recurrence == RECURRENCE_DAILY
            and not self.is_thermal
            and not self.is_sequence
            and self.use_time_window
            and self.earliest_start is not None
            and self.latest_end is not None
            and self.earliest_start > self.latest_end
        )

    def apply_restored_runtime(self, now: datetime) -> None:
        """Take back the restored runtime if it is from this accounting day."""
        if self.restored_runtime is None:
            return
        elapsed, written_at = self.restored_runtime
        self.restored_runtime = None
        today = self.runtime_date(now)
        if self.runtime_date(written_at) == today:
            self.runtime_today = elapsed
            self.runtime_day = today
            self.restored_stop = written_at

    def runtime_date(self, at: datetime) -> date:
        """Accounting date used by both live progress and restart restore.

        For an overnight window, measured against the resolved close instant
        rather than the wall clock: on the autumn DST night a 02:30 close is
        the first 02:30, and 02:15 in the repeated hour already belongs to
        the new day.
        """
        local = dt_util.as_local(at)
        if self.runtime_uses_window_day and at < self._window_close_at(local.date(), at):
            return local.date() - timedelta(days=1)
        return local.date()

    def _window_close_at(self, day: date, now: datetime) -> datetime:
        """The UTC instant the window closes on ``day``, where accounting day ``day`` starts.

        Resolved like a water-tank endpoint: a close inside a spring-forward
        gap (02:30 on the last Sunday of March) is the first real instant
        after it, the same moment ``sequence_day`` moves on to the new day.
        UTC, so a DST night counts real time rather than wall-clock hours.
        """
        return _resolve_endpoint(
            datetime.combine(day, self.latest_end),  # type: ignore[arg-type]
            dt_util.as_local(now).tzinfo,  # type: ignore[arg-type]
        )

    def _ensure_runtime_day(self, now: datetime) -> None:
        if not self.runtime_uses_window_day:
            return
        day = self.runtime_date(now)
        if self.runtime_day is None:
            self.runtime_day = day
        elif day > self.runtime_day:
            # Split an open span at the local window close, not at the first
            # later sensor reading (or the midnight callback).
            self._restart_counter(self._window_close_at(day, now), day)

    def reset_day(self, now: datetime) -> None:
        """Start a new day's runtime accounting.

        EMHASS has no notion of a day boundary for
        ``def_current_operating_timesteps``; it is the caller's job to reset it,
        otherwise yesterday's hours keep suppressing today's schedule.

        A pending request is deliberately untouched -- neither the flag, the
        anchor, nor its progress. Overnight daily scalar counters restart at
        the window close; all other counters still restart at midnight.
        """
        if self.runtime_uses_window_day:
            # Midnight is not this load's day boundary. Catch up a counter
            # that missed its window close, splitting at that close, and
            # otherwise leave the running window day alone.
            self._ensure_runtime_day(now)
            return
        self._restart_counter(now, dt_util.as_local(now).date())

    def _restart_counter(self, now: datetime, day: date) -> None:
        was_running = self.is_running
        self._stop(now)
        self.runtime_today = timedelta()
        self.runtime_day = day
        self.restored_stop = None
        if was_running:
            # _stop closed the open span to bank it against yesterday; the load
            # itself is still on, so today's span starts now. Without this the
            # accumulator would sit idle until the source next changes state --
            # which for a control entity left on can be hours. _stop also set
            # off_since as a side effect of closing the span -- undo that, since
            # the load never actually went off.
            self.running_since = now
            self.off_since = None

    # -- requests -------------------------------------------------------------

    def request(self, now: datetime) -> None:
        """Arm an on-demand run, anchoring any deadline at ``now``.

        The anchor has to be set wherever the flag is, which is why this is a
        method rather than an attribute assignment: a bare ``requested = True``
        from the switch would leave a deadline with nothing to count from.
        """
        if self.sequence_cycle is not None:
            self.sequence_cycle.serves_request = True
            self.sequence_changed()
        self.requested = True
        self.requested_at = now
        self.request_runtime = timedelta()
        # A fresh run is judged on its own evidence. Carrying the previous run's
        # commanded time or its latch forward would have the new request start
        # already spent, or already believing an appliance it has not yet
        # switched on has drawn power.
        self.command_runtime = timedelta()
        self.commanded_since = now if self.is_commanded else None
        self.seen_running = False
        self.idle_since = None
        self.restored_mid_program = False
        if self.is_sequence:
            self.sequence_changed()

    def cancel(self, reason: str = COMPLETION_CANCELLED, now: datetime | None = None) -> None:
        """Clear a request, fulfilled or abandoned, along with its anchor.

        The reason is recorded outside everything this clears, because "why did
        it stop" is asked precisely when the switch is already off. Defaults to
        the user's own doing: every caller that is *not* the user reaching for
        the switch has a more specific reason to pass.
        """
        # A metered load that never drew a watt before the timeout was cut off
        # did not run, whatever the ending is called.
        ran = reason in CONFIRMED_RUN_REASONS and (
            reason != COMPLETION_CUT_SHORT or not self.metered or self.seen_running
        )
        if reason == COMPLETION_CANCELLED:
            self.sequence_cycle = None
            self.sequence_start_pending = False
            self.sequence_changed()
        self.requested = False
        self.requested_at = None
        self.request_runtime = timedelta()
        self.command_runtime = timedelta()
        self.commanded_since = None
        self.seen_running = False
        self.idle_since = None
        self.restored_mid_program = False
        self.last_completion_reason = reason
        self.last_completion_at = now or dt_util.utcnow()
        if ran:
            self.confirm_run(self.last_completion_at)
        if self.is_sequence:
            self.sequence_changed()

    def force_run(self, now: datetime | None = None) -> None:
        """Arm a direct run right now, bypassing both the plan and any request.

        Unlike ``request``, this has no anchor of its own: it disarms against
        ``elapsed_today`` in :meth:`check_auto_disarm`, the same target EMHASS
        itself is solving the load's day around, rather than a fresh window
        counted from the button press.

        ``forced_at`` is only a backstop for that rule -- see
        :meth:`check_auto_disarm` -- not a second target.
        """
        if self.is_sequence:
            if self.sequence_cycle is not None or self.sequence_start_pending:
                _LOGGER.info("%s: Run now absorbed by the existing sequence cycle", self.name)
                return
            expand_power(self.power_values, self.operating_hours, self.sequence_step_minutes)
            if self.operating_hours > 0:
                self.sequence_start_pending = True
                self.sequence_changed()
            return
        self.mode = LOAD_MODE_FORCE_ON
        self.forced_at = now or dt_util.utcnow()
        if not self.requested:
            # Same reasoning as request(): a run is judged on its own evidence.
            # Guarded, because a forced top-up of an already-armed request must
            # not throw away what that request has seen.
            self.seen_running = False
            self.idle_since = None

    def in_completion_hold(self, now: datetime, step_minutes: int = DEFAULT_TIME_STEP) -> bool:
        """Whether this run is over on paper but the appliance is still drawing.

        The reason the run is not simply ended at ``operating_hours``: the plan
        stops asking for the load the moment its target is met, and obeying
        that would cut power mid-program to any appliance whose cycle outlasts
        the hours it was given. The executor keeps such a load on -- for at most
        one more timestep, after which :meth:`check_auto_disarm` takes it away
        as ``cut_short``.

        Only a metered load can be held. Without a meter "still drawing" is our
        own command read back, so every run would hold to the hard cut.
        """
        return (
            not self.is_sequence
            and self.on_demand
            and self.requested
            and self.metered
            and (self.is_running or self.mid_program(now, step_minutes))
            and self.elapsed_towards_target(now) >= timedelta(hours=self.operating_hours)
        )

    def check_auto_disarm(self, now: datetime, step_minutes: int = DEFAULT_TIME_STEP) -> bool:
        """End a finished request or forced run. Returns True if either changed.

        No user automation can build this reliably: it needs the same elapsed
        accounting the payload itself is built from.

        An on-demand run ends on whichever of these comes first:

        * the appliance reads idle for a whole idle window, having been seen to
          draw power at least once -- the normal ending, and the only one that
          is right without anyone configuring a run length correctly;
        * the run had its whole target and the appliance is not drawing;
        * the run had its whole target and never drew a watt -- ``never_started``,
          the one ending that means the user's dishes are still dirty;
        * one timestep past the target, whatever the appliance is doing --
          ``cut_short``, the signal that operating_hours is set shorter than
          the program actually needs.

        A daily load has none of this: it has no request to clear, and "has
        today's work been done" is a question about the appliance, not about a
        deal, so it stays on measured time. A surplus load keeps its energy cap
        for the same reason its idle time proves nothing -- being idle under a
        cloud is what a surplus load *does*.
        """
        self.sequence_step_minutes = step_minutes
        if self.is_sequence or self.sequence_cycle is not None:
            # A sequence never uses force mode (Run now arms start_pending), but
            # a load reconfigured into a sequence may carry one over; nothing
            # below would ever clear it.
            changed = False
            if self.mode == LOAD_MODE_FORCE_ON:
                self.mode = LOAD_MODE_AUTO
                self.forced_at = None
                changed = True
            cycle = self.sequence_cycle
            if (
                cycle is None
                and self.sequence_start_pending
                and not self.sequence_startable(step_minutes)
            ):
                # The executor holds a pending start on; one that can no longer
                # become a cycle (runtime now zero or too short) would stay on.
                self.sequence_start_pending = False
                self.sequence_changed()
                return True
            if cycle is None or now < cycle.ends_at(step_minutes):
                return changed
            if self.metered and self.is_running and not cycle.extension_granted:
                cycle.extension_granted = True
                self.sequence_changed()
            if cycle.extension_granted and now < cycle.ends_at(step_minutes) + timedelta(
                minutes=step_minutes
            ):
                return changed
            reason = (
                COMPLETION_CUT_SHORT
                if cycle.extension_granted
                else COMPLETION_NEVER_STARTED
                if self.metered and not cycle.seen_running
                else COMPLETION_COMPLETED
            )
            if self.recurrence == RECURRENCE_DAILY:
                self.last_completed_day = self.sequence_day(cycle.anchor)
            self.sequence_cycle = None
            if cycle.serves_request and self.requested:
                self.cancel(reason, now)
            else:
                self.last_completion_reason = reason
                self.last_completion_at = now
                if reason in CONFIRMED_RUN_REASONS:
                    self.confirm_run(now)
            self.sequence_changed()
            return True
        changed = False
        target = timedelta(hours=self.operating_hours)
        idle_done = (
            self.metered
            and self.seen_running
            and self.idle_for(now) >= self.idle_window(step_minutes)
        )

        if self.mode == LOAD_MODE_FORCE_ON and (
            self.elapsed_today(now) >= target
            or idle_done
            # Backstop. Without it a forced run on a metered load that stalls
            # short of its target -- a duty-cycling appliance, or one that never
            # started at all -- holds the load on indefinitely, with no way back
            # to auto short of restarting Home Assistant.
            or (
                self.forced_at is not None
                and now - self.forced_at >= target + timedelta(minutes=step_minutes)
            )
        ):
            if self.elapsed_today(now) >= target or idle_done:
                self.confirm_run(now)
            self.mode = LOAD_MODE_AUTO
            self.forced_at = None
            changed = True

        if self.on_demand and self.requested:
            # Not elapsed_commanded directly: a request restored from before
            # anchors existed has no anchor for a commanded clock to start
            # from, and elapsed_towards_target keeps the per-day accounting
            # that such a request was armed under.
            elapsed = self.elapsed_towards_target(now)
            reason: str | None = None
            if elapsed >= target + timedelta(minutes=step_minutes):
                reason = COMPLETION_CUT_SHORT
            elif idle_done:
                # Idle *and* fully paid up is not an early finish, just a
                # punctual one.
                reason = COMPLETION_COMPLETED if elapsed >= target else COMPLETION_FINISHED_EARLY
            elif elapsed >= target:
                if self.metered and not self.seen_running:
                    reason = COMPLETION_NEVER_STARTED
                elif not (
                    self.metered and (self.is_running or self.mid_program(now, step_minutes))
                ):
                    reason = COMPLETION_COMPLETED
            if reason is not None:
                self.cancel(reason, now)
                changed = True

        if self.on_surplus and self.requested and self.remaining_energy_wh(now) == 0:
            self.cancel(COMPLETION_COMPLETED, now)
            changed = True
        # A daily load has no request whose end could say so: its run counts as
        # confirmed once the day's hours have been measured and it has stopped.
        if (
            self.recurrence == RECURRENCE_DAILY
            and self.minimum_hours_between_runs > 0
            and not self.is_running
            and not self.mid_program(now, step_minutes)
            and (stopped := self.off_since or self.restored_stop) is not None
            and (self.last_run_end is None or self.last_run_end < stopped)
            and target > timedelta()
            and self.elapsed_today(now) >= target
        ):
            self.confirm_run(stopped)
            changed = True
        return changed

    # -- payload --------------------------------------------------------------

    # All three of these are EMHASS inputs, and EMHASS 0.18 validates them as
    # non-negative -- one negative entry raises ValueError inside the add-on
    # and fails the whole optimisation with a 500, taking every other load and
    # the battery down with it. They can go negative by a single step without
    # anything being wrong: ``running_since``/``off_since`` come from Home
    # Assistant state-change timestamps, while ``now`` is captured once at the
    # top of a refresh, so a load that switches on *during* the seconds a run
    # takes to build its payload is stamped slightly after that ``now``. Floor
    # division then turns a delta of a few hundred milliseconds the wrong way
    # into -1. Clamping here rather than skewing ``now`` keeps the elapsed
    # helpers honest about what they measured; "0 whole timesteps" is also the
    # true answer in every case this catches.

    def completed_timesteps(self, now: datetime, step_minutes: int) -> int:
        elapsed = self.elapsed_towards_target(now).total_seconds() / 60
        return max(0, int(elapsed // step_minutes))

    def continuous_on_timesteps(self, now: datetime, step_minutes: int) -> int:
        """How many whole timesteps this load has been continuously on.

        0 until a transition is actually observed -- like ``runtime_today``,
        this does not survive a restart, and starting from 0 is the safe
        direction: it under-, never over-, counts an existing on-time streak.
        """
        if self.running_since is None:
            return 0
        return max(0, int((now - self.running_since).total_seconds() / 60 // step_minutes))

    @property
    def commanded_run(self) -> bool:
        """Whether the run in progress is one this integration asked for.

        A forced run, or a timestep the plan in force already scheduled --
        the two cases that cannot feed themselves, argued in :meth:`to_load`.
        Only these may be pinned into EMHASS's timestep 0.
        """
        return self.mode == LOAD_MODE_FORCE_ON or self.plan_scheduled_now

    def _pinned_power_w(self, nominal_power_w: float) -> float:
        """The power to pin into EMHASS's timestep 0, argued in :meth:`to_load`.

        A forced run pins nominal, because that is what the executor holds the
        load at. A planned timestep pins what the plan chose -- for a modulating
        load that can be its minimum, and pinning nominal instead once made
        timestep 0 infeasible against a live grid limit. Capped at the nominal
        this run sends, which a surplus budget may have clamped.
        """
        if self.mode == LOAD_MODE_FORCE_ON:
            return nominal_power_w
        if self.plan_scheduled_now:
            return min(self.plan_power_now_w, nominal_power_w)
        return 0.0

    def reported_on_timesteps(self, now: datetime, step_minutes: int) -> int:
        """The on-time streak to report as ``def_current_on_timesteps``.

        Truthful for a run we commanded. For one merely *observed*, the streak
        is reported as already satisfying the minimum on time, because EMHASS
        reads any shortfall as a force rather than as information: Block B of
        its optimization.py pins ``max(0, def_minimum_on_time - elapsed)``
        timesteps ON from t=0 and widens the load's window mask so neither its
        own hours nor the price can block them.

        With the 15-minute minimum a charger carries by default that is a
        single slot -- but it is the slot that starts the appliance, and once
        it lands in the plan the commitment feeds ``plan_scheduled_now`` next
        cycle and the load latches on at whatever the spot price happens to
        be. A car that started charging on its own is exactly the case
        :attr:`current_power_w` already refuses to pin; this is the same
        refusal at the other door into the same constraint.

        Only the *remainder* is suppressed. ``def_current_state`` stays
        truthful, so EMHASS still credits the startup rather than charging a
        penalty for a load that is visibly already running, and every other
        min-on/min-off constraint is untouched.
        """
        elapsed = self.continuous_on_timesteps(now, step_minutes)
        if self.commanded_run:
            return elapsed
        return max(elapsed, operating_timesteps(self.minimum_on_time_minutes / 60, step_minutes))

    def continuous_off_timesteps(self, now: datetime, step_minutes: int) -> int:
        """How many whole timesteps this load has been continuously off.

        Same restart caveat as :meth:`continuous_on_timesteps`.
        """
        if self.off_since is None:
            return 0
        return max(0, int((now - self.off_since).total_seconds() / 60 // step_minutes))

    def thermal_config(
        self, current_temperature: float | None
    ) -> ThermalConfig | WaterTankConfig | HeatPumpRoomConfig | None:
        """This load's thermal model, or None for an ordinary load.

        Built fresh on every request from the entity-owned live values, the
        same way every other optimiser input is read at request time.
        """
        if not self.is_thermal:
            return None
        if self.is_water_tank:
            if not self.enabled:
                return None
            if current_temperature is None:
                raise ValueError(f"Water tank {self.name}: a valid temperature is required")
            return WaterTankConfig(
                current_temperature=current_temperature,
                volume_litres=self.tank_volume_litres,
                nominal_power_w=self.nominal_power_w,
                standby_loss_w=self.standby_loss_w,
                heater_cop=self.heater_cop,
                comfort_penalty=self.comfort_penalty,
                comfort_temperature=self.comfort_temperature,
                setback_temperature=self.setback_temperature,
                max_temperature=self.max_temperature,
                comfort_start=self.comfort_start,
                comfort_end=self.comfort_end,
                draw_start=self.draw_start,
                draw_end=self.draw_end,
                draw_energy_kwh=self.draw_energy_kwh,
                periods=(
                    hot_water_periods_from_data(self.hot_water_periods)
                    if self.hot_water_periods is not None
                    else None
                ),
            )
        if self.is_heat_pump_room:
            # Like a disabled tank: a load that will not run blocks no plan.
            if not self.enabled:
                return None
            if self.heat_pump_model is None:
                raise ValueError(
                    f"{self.name}: the heat pump model settings are incomplete; "
                    "reconfigure the load"
                )
            return HeatPumpRoomConfig(
                model=self.heat_pump_model,
                nominal_power_w=self.nominal_power_w,
                comfort_temperature=self.comfort_temperature,
                setback_temperature=self.setback_temperature,
                max_temperature=self.max_temperature,
                comfort_start=self.comfort_start,
                comfort_end=self.comfort_end,
                current_temperature=current_temperature,
                minimum_power_w=min(self.minimum_power_w, self.nominal_power_w),
            )
        return ThermalConfig(
            sense=self.sense,
            heating_rate=self.heating_rate,
            cooling_constant=self.cooling_constant,
            thermal_inertia=self.thermal_inertia,
            comfort_temperature=self.comfort_temperature,
            setback_temperature=self.setback_temperature,
            max_temperature=self.max_temperature,
            comfort_start=self.comfort_start,
            comfort_end=self.comfort_end,
            current_temperature=current_temperature,
            cop_curve=self.cop_curve,
            nominal_power_w=self.nominal_power_w,
        )

    def to_load(
        self,
        now: datetime,
        step_minutes: int,
        current_temperature: float | None = None,
    ) -> DeferrableLoad:
        """Project the live state into what the payload builder consumes."""
        self.sequence_step_minutes = step_minutes
        windowed = self.use_time_window
        surplus = self.on_surplus
        budget = self.surplus_budget
        # The ceiling the budget's hours were actually computed against --
        # equal to nominal_power_w for a semi-continuous load, and clamped
        # down to the best surplus this run actually saw for one that may
        # modulate. Sending anything else would let EMHASS ask for power the
        # budget never accounted for. See surplus.allocate.
        nominal_power_w = (
            budget.nominal_w if surplus and not budget.is_empty else self.nominal_power_w
        )
        operating_hours = budget.hours if surplus else self.operating_hours

        return DeferrableLoad(
            subentry_id=self.subentry_id,
            name=self.name,
            nominal_power_w=max(self.power_values) if self.is_sequence else nominal_power_w,
            power_sequence=self.power_sequence,
            cycle_values=self.sequence_cycle.values if self.sequence_cycle else (),
            cycle_anchor=self.sequence_cycle.anchor if self.sequence_cycle else None,
            sequence_done=self.is_sequence and not self.sequence_owes(now),
            minimum_power_w=self.minimum_power_w,
            overhead_power_w=self.overhead_power_w,
            # A surplus load's run time is not a setting; it is however many
            # hours the exported power in the last plan can actually feed.
            operating_hours=operating_hours,
            hours_from_surplus_budget=surplus,
            earliest_start=self.earliest_start if windowed and not surplus else None,
            latest_end=self.latest_end if windowed and not surplus else None,
            strict_time_window=self.strict_time_window and windowed and not surplus,
            roll_to_next_window=(
                self.on_demand
                and windowed
                and not surplus
                and not self.is_thermal
                and self.earliest_start is not None
                and self.latest_end is not None
            ),
            # The window the surplus itself occupies, as absolute instants
            # rather than a recurring wall-clock pair: it is derived fresh from
            # this plan and means nothing tomorrow. Clamping to it is what keeps
            # EMHASS from placing the hours at 03:00 -- it has no idea they came
            # from sunshine, only that the load must run somewhere.
            start_at=budget.window_start if surplus else None,
            end_at=budget.window_end if surplus else None,
            # Independent of the window switch: a deadline is a property of one
            # request, the window a standing property of the appliance and the
            # household. Both may apply, and the payload intersects them.
            deadline_at=self.deadline_at,
            repeats_daily=(
                self.recurrence == RECURRENCE_DAILY
                and windowed
                and not surplus
                and not self.is_thermal
                and self.earliest_start is not None
                and self.latest_end is not None
            ),
            repeats_by_calendar_day=(
                self.recurrence == RECURRENCE_DAILY
                and not surplus
                and not self.is_thermal
                and (not windowed or (self.earliest_start is None and self.latest_end is None))
            ),
            spans_daily_windows=self.spans_daily_windows,
            semi_continuous=self.semi_continuous,
            single_constant=self.single_constant,
            startup_penalty=self.startup_penalty,
            power_change_cost=self.power_change_cost,
            later_slot_penalty=self.later_slot_penalty if self.on_demand else 0.0,
            max_startups=self.max_startups,
            minimum_on_time_minutes=self.minimum_on_time_minutes,
            minimum_off_time_minutes=self.minimum_off_time_minutes,
            current_on_timesteps=self.reported_on_timesteps(now, step_minutes),
            current_off_timesteps=self.continuous_off_timesteps(now, step_minutes),
            # Enabled/disabled and armed/unarmed are independent gates; both
            # must pass for this load to ask EMHASS for any run time. It is
            # still described in the payload either way, parked at zero hours,
            # so that its deferrable number never moves. A surplus load with
            # nothing to spare is parked for the same reason a disabled one
            # is: sending zero hours *and* a window and a running state is the
            # kind of contradiction EMHASS answers by declaring the whole
            # problem infeasible.
            wants_to_run=(
                self.enabled
                and self.participates
                and not (surplus and budget.is_empty)
                and not self.in_recurrence_delay(now)
            ),
            # A load that is already running should not be charged a startup
            # penalty again, nor be re-scheduled for work it has done today.
            # This is what credits the startup: EMHASS reads the flag straight
            # into its own current-state parameter.
            #
            # It is *not* inert beyond that, whatever an earlier revision of
            # this comment claimed. The flag is also the gate on EMHASS's
            # min-on-time remainder, which forces timestep 0 on whenever the
            # streak reported alongside it falls short of the minimum. That
            # door is closed in :meth:`reported_on_timesteps`, not here: the
            # startup credit is worth keeping and only the remainder is not.
            #
            # An unbroken program that has dipped below the running threshold
            # between phases is still running -- see :meth:`mid_program`.
            current_state=(
                self.is_running
                or self.mode == LOAD_MODE_FORCE_ON
                or self.mid_program(now, step_minutes)
            ),
            # Only ever a power this integration is itself commanding, never one
            # it has merely observed. EMHASS turns def_current_power into a hard
            # equality on timestep 0 -- p_deferrable[k][0] == this, plus a
            # forced-on binary that widens the load's own window mask to let it
            # through. Sent for being *seen* running it latches: the pin holds
            # the load on, so it is still running at the next solve, so the pin
            # re-applies, and price never gets a vote. The block the optimiser
            # actually wants keeps being re-placed a timestep further out while
            # the load burns its hours at whatever the spot price happens to be.
            #
            # Two commands qualify, and neither can feed itself. A forced run,
            # because the executor is holding the load on whatever the plan
            # says, so the horizon has to be solved around that timestep being
            # spent. And a timestep the plan in force already asked for --
            # which is a decision the optimiser reached against real prices one
            # cycle ago, at an index it was free to place, not the pinned index
            # it is being read back into. Honouring it is what keeps a block
            # continuing instead of being re-litigated every 15 minutes; a car
            # that started charging on its own satisfies neither, and stays the
            # optimiser's to schedule.
            current_power_w=self._pinned_power_w(nominal_power_w),
            # Completed work is measured against an operating-hours target,
            # which a thermal load does not have -- its temperature *is* its
            # state, reported through start_temperature instead.
            #
            # Nor does a surplus load, and here reporting progress would be
            # actively wrong. Its budget is derived from the *forward* surplus,
            # which shrinks on its own as the day's sunny timesteps fall behind
            # the horizon -- so the hours being sent are already "what is left".
            # Letting EMHASS subtract completed timesteps as well double-counts
            # every hour served: a pool that has run two of four surplus hours
            # would be told it needs two more and has already done two, and
            # would stop at noon with half the sun still ahead of it.
            completed_timesteps=(
                0 if self.is_thermal or surplus else self.completed_timesteps(now, step_minutes)
            ),
            thermal=self.thermal_config(current_temperature),
            battery_lockout_windows=self._battery_lockout_windows(
                now, step_minutes, operating_hours
            ),
        )

    def _battery_lockout_windows(
        self, now: datetime, step_minutes: int, operating_hours: float
    ) -> tuple[tuple[datetime, datetime], ...]:
        """This load's battery-lockout windows, held plus live.

        Up to two, never merged into one span -- see :class:`BatteryLockout`
        and planning/battery_lockaout_plan.md. The held half is whatever
        :meth:`DeferrableRegistry.apply_battery_lockout` last latched; the
        while_running half needs no plan and no state of its own, so it is
        computed fresh here from the current instant.
        """
        if not self.battery_lockout_enabled:
            return ()
        windows: list[tuple[datetime, datetime]] = []
        if self.battery_lockout is not None:
            windows.append((self.battery_lockout.start, self.battery_lockout.end))
        # A thermal load's demand is its comfort band, not an operating-hours
        # target -- there is no "remaining run time" for this half to measure.
        if self.is_running and not self.is_thermal:
            remaining_hours = max(
                operating_hours - self.elapsed_towards_target(now).total_seconds() / 3600,
                0.0,
            )
            steps = max(1, operating_timesteps(remaining_hours, step_minutes))
            windows.append((now, now + steps * timedelta(minutes=step_minutes)))
        return tuple(windows)

    # -- change notification --------------------------------------------------

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def notify(self) -> None:
        for listener in list(self._listeners):
            listener()


def _derive_held_window(
    plan: Plan, index: int, threshold_w: float, now: datetime, step: timedelta
) -> BatteryLockout | None:
    """The first contiguous block of ``plan`` where this load's column exceeds
    ``threshold_w``.

    Mirrors ``Executor._scheduled``'s single-row test, widened across
    consecutive rows to find that block's extent rather than just where "now"
    falls inside it. One step past the last qualifying row, matching
    ``SurplusBudget.window_end`` -- see ``allocate`` for why the extra step
    is there.

    The *first* block, and only that block -- deliberately not
    ``min(starts)..max(ends)`` across the whole column. A plan routinely
    schedules one load in two disjoint blocks (a pool pump on the morning and
    the afternoon shoulder, say), and collapsing those to one span would price
    the battery out of the entire idle gap between them. That is the same
    error planning/battery_lockaout_plan.md rules out for the held and
    while_running halves -- "never merged into one span" -- just reached from
    inside a single plan column instead of across the two sources. The later
    block is not lost: the held window releases once ``now`` reaches its end,
    and the next derivation picks the block that is then first.
    """
    block: list[datetime] = []
    for row in plan.rows:
        if index < len(row.deferrables) and row.deferrables[index] > threshold_w:
            block.append(row.timestamp)
        elif block:
            # A gap after the block has started ends it. Rows before the
            # first qualifying one are simply skipped.
            break
    if not block:
        return None
    return BatteryLockout(start=block[0], end=block[-1] + step, derived_at=now)


class DeferrableRegistry:
    """All deferrable loads for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._loads: dict[str, DeferrableRuntime] = {}
        self._unsubscribes: list[Callable[[], None]] = []
        # Remembered from the last coordinator-driven disarm check so the state
        # listener -- which has no access to the config -- judges idle windows
        # against the same timestep the optimisation runs on.
        self._step_minutes = DEFAULT_TIME_STEP
        self._sequence_store: Store | None = None

    async def async_load_sequences(self, step_minutes: int) -> None:
        self._step_minutes = step_minutes
        self._sequence_store = Store(
            self.hass, 1, f"emhass_companion.{self.entry.entry_id}.sequence_cycles"
        )
        stored = await self._sequence_store.async_load() or {}
        for load in self.all():
            load.sequence_step_minutes = step_minutes
            data = stored.get(load.subentry_id, {})
            load._sequence_restored = bool(data)
            if data:
                load.requested = bool(data.get("requested"))
                load.requested_at = (
                    datetime.fromisoformat(data["requested_at"])
                    if data.get("requested_at")
                    else None
                )
            try:
                if cycle := data.get("cycle"):
                    load.sequence_cycle = SequenceCycle(
                        datetime.fromisoformat(cycle["started_at"]),
                        datetime.fromisoformat(cycle["anchor"]),
                        tuple(cycle["values"]),
                        cycle["source"],
                        cycle["serves_request"],
                        cycle["seen_running"],
                        cycle.get("extension_granted", False),
                    )
                load.last_completed_day = (
                    date.fromisoformat(data["last_completed_day"])
                    if data.get("last_completed_day")
                    else None
                )
                # A load reconfigured to a single value has no cycle to start;
                # a pending start carried over would hold it on for good.
                load.sequence_start_pending = load.is_sequence and bool(data.get("start_pending"))
            except (KeyError, ValueError, TypeError):
                _LOGGER.warning("%s: invalid stored sequence cycle", load.name)
            load._save_sequence = self._save_sequences

    async def async_save_sequences(self) -> None:
        if self._sequence_store is not None:
            await self._sequence_store.async_save(self._sequence_data())

    def _sequence_data(self) -> dict[str, Any]:
        return {
            load.subentry_id: {
                "cycle": load.sequence_cycle.as_dict() if load.sequence_cycle else None,
                "start_pending": load.sequence_start_pending,
                "requested": load.requested,
                "requested_at": load.requested_at.isoformat() if load.requested_at else None,
                "last_completed_day": load.last_completed_day.isoformat()
                if load.last_completed_day
                else None,
            }
            for load in self.all()
            if load.is_sequence or load.sequence_cycle or load.last_completed_day
        }

    def _save_sequences(self) -> None:
        if self._sequence_store is None:
            return
        self._sequence_store.async_delay_save(self._sequence_data, 0)

    # -- lifecycle ------------------------------------------------------------

    def sync(self) -> None:
        """Rebuild the registry from the entry's subentries."""
        seen: set[str] = set()
        for subentry_id, subentry in self.entry.subentries.items():
            if subentry.subentry_type not in LOAD_SUBENTRY_TYPES:
                continue
            seen.add(subentry_id)
            data = dict(subentry.data)
            if (existing := self._loads.get(subentry_id)) is None:
                self._loads[subentry_id] = _from_subentry(
                    self.hass, subentry_id, subentry.subentry_type, subentry.title, data
                )
            else:
                _apply_subentry_fields(existing, subentry.subentry_type, subentry.title, data)

        for stale in set(self._loads) - seen:
            del self._loads[stale]

    @callback
    def async_start(self) -> None:
        """Begin observing whatever tells each load it is running."""
        # Before anything observes or disarms: both read today's runtime.
        started = dt_util.utcnow()
        for load in self._loads.values():
            load.apply_restored_runtime(started)
            if (
                load.restored_mid_program
                and load.control_entity
                and (ctrl := self.hass.states.get(load.control_entity)) is not None
                and ctrl.state == STATE_OFF
            ):
                load.restored_mid_program = False
        sources = {
            load.running_source: None for load in self._loads.values() if load.running_source
        }
        sources.update(
            {
                load.temperature_sensor: None
                for load in self._loads.values()
                if load.is_water_tank and load.temperature_sensor
            }
        )
        if sources:
            self._unsubscribes.append(
                async_track_state_change_event(self.hass, list(sources), self._async_source_changed)
            )
            # Seed from current state so a restart mid-run is not counted as off.
            now = dt_util.utcnow()
            for load in self._loads.values():
                if (source := load.running_source) is not None:
                    load.observe(self.hass.states.get(source), now)

        self.check_auto_disarm(dt_util.utcnow(), self._step_minutes)
        self._unsubscribes.append(
            async_track_time_change(self.hass, self._async_midnight, hour=0, minute=0, second=0)
        )

    @callback
    def async_stop(self) -> None:
        while self._unsubscribes:
            self._unsubscribes.pop()()

    # -- access ---------------------------------------------------------------

    def get(self, subentry_id: str) -> DeferrableRuntime | None:
        return self._loads.get(subentry_id)

    def all(self) -> list[DeferrableRuntime]:
        """Every load, in a stable order.

        The order defines which ``P_deferrable{k}`` column belongs to which
        load, so it must not depend on dictionary iteration order.
        """
        return sorted(self._loads.values(), key=lambda load: (load.name.lower(), load.subentry_id))

    def index_of(self, subentry_id: str) -> int | None:
        """This load's ``P_deferrable{k}`` number in EMHASS.

        Every configured load is sent on every run, parked at zero hours when
        it wants nothing (see ``payload._park``), so a load's position in the
        order above *is* its deferrable number -- fixed for as long as the load
        exists, and knowable before any optimisation has run.

        It still moves if a load is added or removed, since the order is by
        name; there is no way around that short of storing an assignment, and a
        load being added is a moment the user is present for.
        """
        for index, load in enumerate(self.all()):
            if load.subentry_id == subentry_id:
                return index
        return None

    @property
    def has_thermal(self) -> bool:
        """Whether any load has a temperature model."""
        return any(load.is_thermal for load in self._loads.values())

    @property
    def needs_outdoor_temperature(self) -> bool:
        """Only room models need an outdoor forecast; immersion tanks do not."""
        return any(load.is_thermal and not load.is_water_tank for load in self._loads.values())

    @property
    def has_surplus(self) -> bool:
        return any(load.on_surplus for load in self._loads.values())

    def surplus_indices(self, load_order: list[str]) -> list[int]:
        """Which ``P_deferrable{k}`` columns belong to surplus loads."""
        return [
            index
            for index, subentry_id in enumerate(load_order)
            if (load := self._loads.get(subentry_id)) is not None and load.on_surplus
        ]

    def surplus_series(self, plan: Plan | None, load_order: list[str]) -> Series:
        """Spare PV in ``plan``, before any surplus load consumes it."""
        if plan is None:
            return Series.empty()
        return surplus_series(plan, self.surplus_indices(load_order))

    def apply_surplus(
        self,
        plan: Plan | None,
        load_order: list[str],
        now: datetime,
        step_minutes: int,
        *,
        battery: BatteryConfig | None = None,
        hybrid: HybridInverterConfig | None = None,
        soc_now: float | None = None,
    ) -> None:
        """Re-derive every surplus load's budget from the previous plan.

        Called once per run, immediately before the payload reads the loads --
        the budget is an input to *this* request computed from the answer to the
        *last* one, which is what makes this a single solve per cycle rather
        than two (see the module docstring in :mod:`surplus`).

        Everything is recomputed from scratch, including a reset to an empty
        budget for loads that get nothing. Carrying a stale budget forward
        would leave a load asking for hours the sun no longer supports, and the
        one case where that happens constantly is the most dangerous one: no
        plan at all, immediately after a restart, when the honest answer is
        "ask for nothing until we have seen a plan".
        """
        # Priority order, not registry order: lower surplus_priority claims the
        # series first. self.all() is already name-ordered, and sorted() is
        # stable, so loads left at the default priority keep exactly the old
        # tie-break -- this changes nothing until someone sets a priority.
        surplus_loads = sorted(
            (load for load in self.all() if load.on_surplus),
            key=lambda load: load.surplus_priority,
        )
        for load in surplus_loads:
            load.surplus_budget = SurplusBudget()
        if plan is None or not surplus_loads:
            return

        step = timedelta(minutes=step_minutes)
        series = surplus_series(plan, self.surplus_indices(load_order))
        reserved = battery_reserved_series(plan)
        # Only what is still ahead of us. A timestep already elapsed cannot be
        # scheduled into, and counting it would inflate the budget by however
        # much sun has already been and gone.
        #
        # The cutoff is the row whose interval *contains* now, not the first
        # row strictly after it. The previous plan's rows are timestamped
        # against whatever instant *that* run captured as its own now, a few
        # seconds to either side of this run's -- so a strict >= comparison
        # drops the row that actually covers "now" on almost every cycle,
        # pushing every surplus load's window a full step later than the plan
        # itself says it should be, indefinitely (see surplus_loads.md).
        points = list(series)
        cutoff = next((point.time for point in reversed(points) if point.time <= now), now)
        series = Series(point for point in points if point.time >= cutoff)
        reserved = Series(point for point in reserved if point.time >= cutoff)

        specs = [
            SurplusSpec(
                subentry_id=load.subentry_id,
                nominal_w=load.nominal_power_w,
                run_floor_w=load.surplus_run_floor_w,
                semi_continuous=load.semi_continuous,
                headroom_w=load.surplus_headroom_w,
                max_energy_wh=load.remaining_energy_wh(now),
                start_asap=load.start_asap,
            )
            # surplus_loads is already priority-ordered, above.
            for load in surplus_loads
            if load.enabled and load.requested
        ]
        # What the battery must keep out of these loads' reach to carry the
        # house through the night on the far side of this block. Withheld from
        # the aggregate the loads share, never from the slots themselves --
        # see allocate's docstring for why that distinction is load-bearing.
        #
        # Absent battery config or a readable SOC there is no honest number to
        # withhold, and ``night_cover_reserve_wh`` returns None for a night it
        # cannot see. Both mean "no ceiling", which leaves the pre-existing
        # behaviour exactly as it was rather than guessing.
        allowance_wh: float | None = None
        if battery is not None and hybrid is not None and soc_now is not None:
            reserve_wh = night_cover_reserve_wh(plan, series, battery, hybrid, soc_now, step)
            if reserve_wh is not None:
                block_wh = total_energy_wh(current_block(series, step), step)
                allowance_wh = max(0.0, block_wh - reserve_wh)
                _LOGGER.debug(
                    "surplus night cover: block %.0f Wh, reserving %.0f Wh, "
                    "%.0f Wh left for surplus loads",
                    block_wh,
                    reserve_wh,
                    allowance_wh,
                )
        budgets = allocate(series, specs, step, reserved=reserved, allowance_wh=allowance_wh)
        for load in surplus_loads:
            if (budget := budgets.get(load.subentry_id)) is not None:
                load.surplus_budget = budget

    def apply_battery_lockout(
        self, plan: Plan | None, load_order: list[str], now: datetime, step_minutes: int
    ) -> None:
        """Latch or release each flagged load's held battery-lockout window.

        Called once per run, immediately after :meth:`apply_surplus`, with the
        *previous* plan and load order -- the same lagged pairing, and for the
        same reason: the window for *this* request has to come from the
        answer to the *last* one.

        Unlike ``surplus_budget``, the held window is **not** recomputed fresh
        every call. Test 0 (planning/battery_lockaout_plan.md) found the
        unlatched span moves between cycles with nothing external changing;
        replacing it every run would feed that jitter straight back into the
        next request. Once set it survives until ``now`` reaches its own end --
        whether or not the load ever actually drew power, since a load that
        never ran needs the same release or it would stay locked out forever.

        The one allowed mutation while held is a **monotonic end extend**: when
        the previous plan's first contiguous block still overlaps the latch and
        runs later than it, the end is pushed out to match. That covers a block
        that grows across MPC cycles (the car schedule lengthening past the
        original latch) without chasing a relocated start or collapsing two
        disjoint blocks into one span. The start never moves, and a
        non-overlapping later block is ignored until the current latch expires.

        A window is dropped outright rather than left to expire on its own
        whenever the load will not be running under it -- either the lockout
        switch is off or the load itself is disabled -- so both take effect
        immediately. The disabled case matters for the same reason the switch
        does: a disabled load is parked out of the optimisation entirely
        (``wants_to_run`` is False in :meth:`DeferrableRuntime.to_load`), so a
        window left standing would go on pricing the battery out of serving
        the house for a load that cannot run under it.
        """
        step = timedelta(minutes=step_minutes)
        for load in self._loads.values():
            if not load.battery_lockout_enabled or not load.enabled:
                load.battery_lockout = None
                continue
            if load.battery_lockout is not None and now >= load.battery_lockout.end:
                load.battery_lockout = None
            if plan is None:
                continue
            if load.battery_lockout_stale_before is not None:
                # Solved against settings since replaced -- wait for a plan
                # from after the edit; see invalidate_battery_lockout.
                if plan.generated_at < load.battery_lockout_stale_before:
                    continue
                load.battery_lockout_stale_before = None
            try:
                index = load_order.index(load.subentry_id)
            except ValueError:
                continue
            before = load.battery_lockout
            derived = _derive_held_window(plan, index, load.running_threshold_w, now, step)
            if before is None:
                load.battery_lockout = derived
            elif derived is not None:
                overlaps = derived.start < before.end and derived.end > before.start
                if overlaps and derived.end > before.end:
                    load.battery_lockout = BatteryLockout(
                        start=before.start,
                        end=derived.end,
                        derived_at=now,
                    )
            after = load.battery_lockout
            # The oscillation detector: whether the held window moves between
            # runs is the direct answer to "does it move with replan?" (Test 0,
            # Test D point 3). Only logged on an actual change, not every cycle
            # the window happens to already be set.
            changed = after is not None and (
                before is None or (before.start, before.end) != (after.start, after.end)
            )
            if changed:
                _LOGGER.info(
                    "%s: battery-lockout held window %s -> %s .. %s",
                    load.name,
                    "set" if before is None else "extended",
                    after.start.isoformat(),
                    after.end.isoformat(),
                )

    def to_loads(self, now: datetime, step_minutes: int) -> list[DeferrableLoad]:
        return [
            load.to_load(now, step_minutes, current_temperature=self.room_temperature(load))
            for load in self.all()
        ]

    def room_temperature(self, load: DeferrableRuntime) -> float | None:
        """The thermal load's current temperature, in Celsius, or None.

        Read live on every request so the plan starts from the actual room.
        None (no sensor configured, or it is unavailable) omits
        ``start_temperature`` from the payload and lets EMHASS fall back to its
        own default rather than planning from an invented reading.
        """
        if load.is_water_tank:
            if not load.enabled:
                return None
            state = (
                self.hass.states.get(load.temperature_sensor) if load.temperature_sensor else None
            )
            try:
                value = float(state.state) if state is not None else float("nan")
                unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else None
                if unit and unit != UnitOfTemperature.CELSIUS:
                    value = TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
            except (TypeError, ValueError, HomeAssistantError) as err:
                raise ValueError(f"Water tank {load.name}: temperature sensor is invalid") from err
            if not math.isfinite(value) or not 0 <= value <= 100:
                raise ValueError(
                    f"Water tank {load.name}: temperature sensor must report a finite 0-100 C reading"
                )
            return value
        if not load.is_thermal or not load.temperature_sensor:
            return None
        state = self.hass.states.get(load.temperature_sensor)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            _LOGGER.warning(
                "Temperature sensor %s for %s is unavailable; EMHASS will use "
                "its default start temperature",
                load.temperature_sensor,
                load.name,
            )
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        # EMHASS's thermal model works in Celsius; a Fahrenheit sensor read
        # raw would ask for a 70-degree living room.
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit and unit != UnitOfTemperature.CELSIUS:
            with suppress(HomeAssistantError):
                value = TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
        return value

    def assume_from_plan(self, plan: Plan | None, load_order: list[str], now: datetime) -> None:
        """Give every sourceless load a chance to trust the previous plan.

        Called once per run, with the *previous* run's plan and load order --
        the pairing that was actually in effect while that plan's now-elapsed
        rows played out. A load with a real running_source is skipped
        entirely; see :meth:`DeferrableRuntime.assume_from_plan` for why this
        is a last resort, not a default.
        """
        if plan is None:
            return
        for load in self._loads.values():
            if load.running_source is not None:
                continue
            try:
                index = load_order.index(load.subentry_id)
            except ValueError:
                continue
            load.assume_from_plan(plan.rows, index, now)

    def adopt_plan_commitments(
        self, plan: Plan | None, load_order: list[str], now: datetime, *, untrusted: bool
    ) -> None:
        """Record which loads the plan in force already asks for right now.

        Called once per run with the *previous* plan -- the same pairing
        :meth:`assume_from_plan` gets, and for a related reason: it is the only
        record of what this integration actually chose, as opposed to what the
        appliances happen to be doing. Only the former may be pinned into
        EMHASS's timestep 0, so without this the payload cannot tell a block it
        scheduled from a car someone plugged in.

        Reset first and unconditionally, so a load that drops out of the plan --
        or out of its load order -- stops being committed to rather than
        keeping the last answer it was given.

        An untrusted plan commits to nothing: a stale one, whose rows were
        solved against prices that have since been superseded, and a fallback
        solve, which the executor did not act on. Pinning from either is
        exactly the latch this flag exists to avoid, just with a slower clock.
        """
        for load in self._loads.values():
            load.plan_scheduled_now = False
            load.plan_power_now_w = 0.0
        if plan is None or untrusted:
            return
        row = plan.row_at(now)
        if row is None:
            return
        for load in self._loads.values():
            try:
                index = load_order.index(load.subentry_id)
            except ValueError:
                continue
            if index < len(row.deferrables):
                load.plan_scheduled_now = load.plan_runs_at(row.deferrables[index])
                if load.plan_scheduled_now:
                    load.plan_power_now_w = row.deferrables[index]

    def check_auto_disarm(self, now: datetime, step_minutes: int = DEFAULT_TIME_STEP) -> None:
        """Clear every request and forced run that has had what it asked for.

        Called once per run for *every* load, which is the whole point: this
        used to ride along inside :meth:`assume_from_plan`, and so inherited
        all three of its guards -- no previous plan, a load with a real
        running_source, a load absent from that plan's load order -- none of
        which has anything to do with whether a request is finished. The only
        other caller is the source listener, and that one fires solely on an
        observed running-to-stopped transition. Between them, a load that had
        a power sensor and never actually ran could not disarm at all: a forced
        run on it stayed armed indefinitely, with no way back to auto short of
        restarting Home Assistant.

        Safe to call unconditionally because the check is idempotent and only
        ever clears -- a request short of its target is left exactly as it was.
        """
        self._step_minutes = step_minutes
        for load in self._loads.values():
            if load.check_auto_disarm(now, step_minutes):
                load.notify()

    # -- events ---------------------------------------------------------------

    @callback
    def _async_source_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        state = event.data["new_state"]
        now = dt_util.utcnow()
        for load in self._loads.values():
            if load.is_water_tank and load.temperature_sensor == entity_id:
                load.notify()
            if load.running_source == entity_id:
                was_running = load.is_running
                load.observe(state, now)
                if load.is_running != was_running:
                    if not load.is_running:
                        load.check_auto_disarm(now, self._step_minutes)
                    load.notify()
                elif load.idle_since is not None and load.check_auto_disarm(
                    now, self._step_minutes
                ):
                    # An idle window ends without any transition to fire on: the
                    # appliance stopped long ago and the meter has been
                    # reporting the same nothing ever since. Re-checking on each
                    # reading while idle is what notices the window elapsing,
                    # rather than waiting for the next optimisation to come
                    # round to it.
                    load.notify()

    @callback
    def _async_midnight(self, now: datetime) -> None:
        for load in self._loads.values():
            load.reset_day(now)
            load.notify()
        _LOGGER.debug("Reset deferrable load runtime counters for the new day")


# --- helpers -----------------------------------------------------------------


# Every field a subentry only *seeds*, as (config key, runtime attribute).
# These are entity-owned from the moment the load exists, which is why
# _apply_subentry_fields leaves them alone -- so the subentry's copy is frozen
# at whatever the config flow last wrote while the value the optimiser uses
# lives on the number or select. Kept here, beside the seeding it mirrors, so
# that adding a field to _from_subentry and forgetting it here is a one-file
# mistake rather than a silent gap in every support bundle.
RECENT_READINGS: Final = 30

SEEDED_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    (CONF_RECURRENCE, "recurrence"),
    (CONF_NOMINAL_POWER, "nominal_power_w"),
    (CONF_MINIMUM_POWER, "minimum_power_w"),
    (CONF_OVERHEAD_POWER, "overhead_power_w"),
    (CONF_OPERATING_HOURS, "operating_hours"),
    (CONF_EARLIEST_START, "earliest_start"),
    (CONF_LATEST_END, "latest_end"),
    (CONF_SEMI_CONTINUOUS, "semi_continuous"),
    (CONF_SINGLE_CONSTANT, "single_constant"),
    (CONF_STARTUP_PENALTY, "startup_penalty"),
    (CONF_POWER_CHANGE_COST, "power_change_cost"),
    (CONF_LATER_SLOT_PENALTY, "later_slot_penalty"),
    (CONF_MAX_STARTUPS, "max_startups"),
    (CONF_MINIMUM_ON_TIME, "minimum_on_time_minutes"),
    (CONF_MINIMUM_OFF_TIME, "minimum_off_time_minutes"),
    (CONF_SURPLUS_HEADROOM, "surplus_headroom_w"),
    (CONF_ENERGY_NEEDED, "energy_needed_kwh"),
    (CONF_SURPLUS_PRIORITY, "surplus_priority"),
)

# Offered only for a thermal load, and seeded only for one.
SEEDED_THERMAL_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    (CONF_HEATING_RATE, "heating_rate"),
    (CONF_COOLING_CONSTANT, "cooling_constant"),
    (CONF_THERMAL_INERTIA, "thermal_inertia"),
    (CONF_COMFORT_TEMPERATURE, "comfort_temperature"),
    (CONF_SETBACK_TEMPERATURE, "setback_temperature"),
    (CONF_MAX_TEMPERATURE, "max_temperature"),
    (CONF_COMFORT_START, "comfort_start"),
    (CONF_COMFORT_END, "comfort_end"),
)


def live_settings(load: DeferrableRuntime) -> dict[str, Any]:
    """What the optimiser is actually told, for every entity-owned field.

    The counterpart to a subentry's ``data`` -- same keys, current values.
    """
    fields = SEEDED_FIELDS + (SEEDED_THERMAL_FIELDS if load.is_thermal else ())
    if load.is_heat_pump_room:
        fields = tuple(
            (key, attr)
            for key, attr in fields
            if attr not in {"heating_rate", "cooling_constant", "thermal_inertia"}
        )
    if load.is_water_tank:
        fields = (
            *(
                (key, attr)
                for key, attr in fields
                if attr not in {"heating_rate", "cooling_constant", "thermal_inertia"}
                and not (
                    load.hot_water_periods is not None and attr in {"comfort_start", "comfort_end"}
                )
            ),
            (CONF_STANDBY_LOSS, "standby_loss_w"),
            (CONF_HEATER_COP, "heater_cop"),
            (CONF_COMFORT_PENALTY, "comfort_penalty"),
        )
    return {key: getattr(load, attr, None) for key, attr in fields}


def _from_subentry(
    hass: HomeAssistant, subentry_id: str, subentry_type: str, title: str, data: dict
) -> DeferrableRuntime:
    load = DeferrableRuntime(subentry_id=subentry_id, name=title)
    _apply_subentry_fields(load, subentry_type, title, data)
    # Seed the entity-owned values; a restored entity overwrites these on start.
    load.nominal_power_w = float(data.get(CONF_NOMINAL_POWER, 0) or 0)
    load.minimum_power_w = float(data.get(CONF_MINIMUM_POWER, 0) or 0)
    load.overhead_power_w = max(0.0, float(data.get(CONF_OVERHEAD_POWER, 0) or 0))
    load.operating_hours = float(data.get(CONF_OPERATING_HOURS, 0) or 0)
    load.earliest_start = _parse_time(
        hass, data.get(CONF_EARLIEST_START), load=title, field="earliest start"
    )
    load.latest_end = _parse_time(hass, data.get(CONF_LATEST_END), load=title, field="latest end")
    load.use_time_window = load.earliest_start is not None or load.latest_end is not None
    load.semi_continuous = bool(data.get(CONF_SEMI_CONTINUOUS, True))
    load.single_constant = bool(data.get(CONF_SINGLE_CONSTANT, False))
    load.startup_penalty = float(data.get(CONF_STARTUP_PENALTY, 0) or 0)
    load.power_change_cost = max(0.0, float(data.get(CONF_POWER_CHANGE_COST, 0) or 0))
    load.later_slot_penalty = max(
        0.0, float(data.get(CONF_LATER_SLOT_PENALTY, DEFAULT_LATER_SLOT_PENALTY) or 0)
    )
    load.max_startups = int(data.get(CONF_MAX_STARTUPS, 0) or 0)
    load.minimum_on_time_minutes = float(data.get(CONF_MINIMUM_ON_TIME, 0) or 0)
    load.minimum_off_time_minutes = float(data.get(CONF_MINIMUM_OFF_TIME, 0) or 0)
    load.surplus_headroom_w = float(
        data.get(CONF_SURPLUS_HEADROOM, DEFAULT_SURPLUS_HEADROOM_W) or 0
    )
    load.energy_needed_kwh = float(data.get(CONF_ENERGY_NEEDED, 0) or 0)
    load.surplus_priority = int(data.get(CONF_SURPLUS_PRIORITY, DEFAULT_SURPLUS_PRIORITY) or 0)
    # Asked when the load is added, because it decides which of the fields
    # above are even offered. Entity-owned from then on, like the rest of these
    # -- the restored select overwrites this on start.
    recurrence = data.get(CONF_RECURRENCE)
    load.recurrence = recurrence if recurrence in RECURRENCES else RECURRENCE_DAILY
    if load.is_thermal:
        load.standby_loss_w = float(data.get(CONF_STANDBY_LOSS, 0))
        load.heater_cop = float(data.get(CONF_HEATER_COP, DEFAULT_HEATER_COP))
        load.comfort_penalty = float(data.get(CONF_COMFORT_PENALTY, DEFAULT_COMFORT_PENALTY))
        load.heating_rate = float(data.get(CONF_HEATING_RATE, DEFAULT_HEATING_RATE))
        load.cooling_constant = float(data.get(CONF_COOLING_CONSTANT, DEFAULT_COOLING_CONSTANT))
        load.thermal_inertia = float(data.get(CONF_THERMAL_INERTIA, DEFAULT_THERMAL_INERTIA))
        load.comfort_temperature = float(
            data.get(CONF_COMFORT_TEMPERATURE, DEFAULT_COMFORT_TEMPERATURE)
        )
        load.setback_temperature = float(
            data.get(CONF_SETBACK_TEMPERATURE, DEFAULT_SETBACK_TEMPERATURE)
        )
        load.max_temperature = float(data.get(CONF_MAX_TEMPERATURE, DEFAULT_MAX_TEMPERATURE))
        load.comfort_start = (
            _parse_time(hass, data.get(CONF_COMFORT_START), load=title, field="comfort start")
            or DEFAULT_COMFORT_START
        )
        load.comfort_end = (
            _parse_time(hass, data.get(CONF_COMFORT_END), load=title, field="comfort end")
            or DEFAULT_COMFORT_END
        )
        if load.is_water_tank:
            for key in (CONF_COMFORT_TEMPERATURE, CONF_SETBACK_TEMPERATURE, CONF_MAX_TEMPERATURE):
                if key not in data:
                    setattr(load, key, float("nan"))
    return load


def _apply_subentry_fields(
    load: DeferrableRuntime, subentry_type: str, title: str, data: dict
) -> None:
    """Refresh the fields the subentry owns, leaving entity-owned ones alone.

    Everything the optimiser is *told* -- powers, hours, window, semi-cont,
    startup limits, comfort band -- is entity-owned so an automation can change
    it without reloading the entry, which is why none of it is refreshed here.
    The subentry's copy is the value a newly created load starts from, and the
    subentry form stops offering it once the load exists.
    """
    load.power_sequence = tuple(data.get(CONF_POWER_SEQUENCE, ()))
    load.power_edited_at = data.get(CONF_NOMINAL_POWER_EDITED_AT)
    load.name = title
    load.load_type = (
        LOAD_TYPE_THERMAL if subentry_type == SUBENTRY_TYPE_THERMAL else LOAD_TYPE_STANDARD
    )
    load.power_sensor = data.get(CONF_POWER_SENSOR) or None
    load.control_entity = supported_control_entity(data.get(CONF_CONTROL_ENTITY))
    load.availability_schedule = data.get(CONF_AVAILABILITY_SCHEDULE) or None
    load.power_control_entity = data.get(CONF_POWER_CONTROL_ENTITY) or None
    load.strict_time_window = bool(data.get(CONF_STRICT_TIME_WINDOW, False))
    load.temperature_sensor = data.get(CONF_TEMPERATURE_SENSOR) or None
    load.sense = data.get(CONF_SENSE) or SENSE_HEAT
    load.thermal_model = data.get(CONF_THERMAL_MODEL, THERMAL_MODEL_ROOM)
    try:
        load.cop_curve = parse_cop_curve(data.get(CONF_COP_CURVE))
    except ValueError:
        # The form rejects a bad curve; a hand-edited one runs without it.
        load.cop_curve = ()
    try:
        load.heat_pump_model = (
            HeatPumpModel.from_data(data)
            if load.thermal_model == THERMAL_MODEL_HEAT_PUMP_ROOM
            else None
        )
    except ValueError:
        # The form rejects these; a hand-edited one is reported at request time.
        load.heat_pump_model = None
    load.effective_heat_pump_model = None
    load.tank_volume_litres = float(data.get(CONF_TANK_VOLUME, 0))
    load.draw_energy_kwh = float(data.get(CONF_DRAW_ENERGY, 0))
    load.hot_water_periods = (
        (data[CONF_HOT_WATER_PERIODS] or []) if CONF_HOT_WATER_PERIODS in data else None
    )
    for key in (CONF_DRAW_START, CONF_DRAW_END):
        value = data.get(key)
        try:
            parsed = value if isinstance(value, time) else time.fromisoformat(str(value))
        except (TypeError, ValueError):
            parsed = None
        setattr(load, key, parsed)


def supported_control_entity(entity_id: str | None) -> str | None:
    """The stored control entity, unless it is one we must not drive.

    The form only offers :data:`CONTROL_ENTITY_DOMAINS` now, but subentries
    created while it also offered scripts still hold one. Ignoring it here
    covers both uses in a single place: the executor stops re-firing the
    script on every apply, and ``running_source`` stops reporting a load as
    idle purely because its script is not currently executing. The user is
    told, rather than left wondering -- see ISSUE_SCRIPT_CONTROL_ENTITY.
    """
    if not entity_id:
        return None
    if entity_id.partition(".")[0] not in CONTROL_ENTITY_DOMAINS:
        _LOGGER.warning(
            "Ignoring control entity %s: only %s can be switched on and off to follow a plan",
            entity_id,
            " and ".join(CONTROL_ENTITY_DOMAINS),
        )
        return None
    return entity_id


def _parse_time(hass: HomeAssistant, value, *, load: str, field: str) -> time | None:
    """A stored window/comfort time, or None if it will not parse.

    Unreadable is treated as unset -- the load keeps its default window or
    comfort band -- rather than taking ``async_setup_entry`` down over one
    corrupted subentry. ``load``/``field`` are what turn that into a repair the
    user can act on; see :mod:`.stored_time`.
    """
    return parse_stored_time(hass, value, label=f"{load}: {field}")


def resolve_should_run(mode: str, scheduled: bool) -> bool:
    """Combine the plan's answer with any manual override.

    Only ``force_on`` exists: it can only ask for *more* than the plan already
    accounts for, which EMHASS's own conservatism already tolerates. Forcing a
    load *off* would leave the rest of the plan solved as if it were still
    running, which is why that mode was removed -- a user who wants a load
    left out of planning turns off its Enabled switch instead, which actually
    feeds back into what EMHASS solves.
    """
    if mode == LOAD_MODE_FORCE_ON:
        return True
    return scheduled
