"""Turn the current plan into actions.

This is the only module that writes anything. Everything it does is gated on
``switch.emhass_control_enabled``, which ships off: anyone installing this
already has working automations, and handing control to a newly configured
optimiser before watching it make sensible decisions is how a battery ends up
charging at the day's peak price.

While the gate is off the executor still computes and records exactly what it
*would* have done. That is the migration path -- run it alongside an existing
setup, compare the decisions, then hand over.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import math
from typing import Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_CURTAIL,
    ACTION_MIXED,
    ACTION_PREPARE,
    ACTION_RESTORE,
    ACTION_UNCURTAIL,
    COMMAND_REFRESH_FRACTION,
    DEFAULT_POWER_DEADBAND_W,
    EVENT_INVERTER_WRITE,
    LIFETIME_PERSISTENT,
    LOAD_MODE_FORCE_ON,
    MODE_AUTO,
    MODE_FORCE_CHARGE,
    MODE_FORCE_DISCHARGE,
    MODE_IDLE,
    MODE_SELF_CONSUME,
)
from .coordinator import EmhassCoordinator
from .deferrable import DeferrableRuntime, resolve_should_run
from .fleet import (
    PRIMARY_BATTERY_ID,
    PRIMARY_INVERTER_ID,
    Battery,
    Inverter,
    Topology,
    build_topology_from_entry,
    control_signature,
    shared_actuator_errors,
)
from .load_availability import PowerControl, commanded_power, live_ceiling
from .models import FleetRow
from .phase_guard import FleetRequest, clamp_blocker, clamp_charge
from .profiles import (
    Profile,
    ProfileError,
    async_execute_steps,
    render_action,
    steps_are_noop,
    without_skipped_steps,
)
from .strategy import decide_battery, decide_curtailment, decide_fleet_battery

_LOGGER = logging.getLogger(__name__)

# Keys into Executor._last_applied. Two independent write-suppression tracks,
# since a curtailment write must never be suppressed by the battery's deadband
# or vice versa -- they are different axes of the same inverter.
AXIS_BATTERY: Final = "battery"
AXIS_CURTAIL: Final = "curtail"
# Fleet sites hold one axis per physical inverter, named for it: ownership
# follows the hardware that was written to, not the battery or the plan.
FLEET_AXIS_PREFIX: Final = "battery:"
# Battery actions that hold an active forced state and therefore need periodic
# refresh on `expires` / `watchdog` profiles. `self_consume` hands control back
# to the inverter (the state an expiring command reverts to), and curtailment
# lives on its own axis with persistent export-limit registers.
_EXPIRING_ACTIONS: Final = frozenset({MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE, MODE_IDLE})
# Aggregate action of a fleet decision whose batteries are doing different things.


@dataclass(slots=True)
class BatteryCommand:
    """What one battery of a multi-inverter site was asked to do, and how it went."""

    action: str
    power_w: float = 0.0
    reason: str = ""
    applied: bool = False
    error: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    planned_w: float = 0.0
    """What the plan asked of this battery before the phase guard, positive charging."""

    phase_cut_w: float = 0.0
    """How much of ``planned_w`` the phase guard took away."""

    safety_refusal: bool = False

    def as_attributes(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "power_w": round(self.power_w),
            "reason": self.reason,
            "applied": self.applied,
            "error": self.error,
            "steps": self.steps,
            "planned_w": round(self.planned_w),
            "phase_cut_w": round(self.phase_cut_w),
        }


@dataclass(slots=True)
class Decision:
    """What the executor concluded, and why."""

    action: str
    power_w: float = 0.0
    reason: str = ""
    loads: dict[str, bool] = field(default_factory=dict)
    """Subentry id -> whether the load should be running."""

    applied: bool = False
    """False when the control gate is off, or nothing needed changing."""

    steps: list[dict[str, Any]] = field(default_factory=list)
    """The service calls this decision resolved to -- battery and curtailment
    both, in the order they would be applied."""

    error: str | None = None
    at: datetime | None = None

    curtail: bool | None = None
    """Whether to curtail export right now. None means not applicable: no
    inverter profile, or the profile defines no curtail/uncurtail actions --
    the set of actions a profile defines is its capability list, and reporting
    a would-be curtail decision for hardware that cannot act on it would be
    reporting a capability the install does not have."""

    curtail_w: float = 0.0

    rules: list[str] = field(default_factory=list)
    """Ordered, human-readable trace of which strategy rule fired. The old
    hand-written automation this replaces was a five-level nested `choose`
    with no way to tell which branch ran; this is what makes that visible on
    the sensor, in dry-run, before control is ever handed over."""

    planned_charge_w: float = 0.0
    """The forced charge the plan asked for, before the phase guard. Zero
    whenever the plan is not asking to charge, which is also how the guard
    knows there is nothing of this decision for it to revisit."""

    phase_cut_w: float = 0.0
    """How much of ``planned_charge_w`` the phase guard took away: the whole of
    it for a hold, and more than it for a discharge."""

    batteries: dict[str, BatteryCommand] = field(default_factory=dict)
    """Battery id -> command, on a multi-inverter site. Empty on a single-inverter site."""

    def as_attributes(self) -> dict[str, Any]:
        attributes = self._single_attributes()
        if self.batteries:
            attributes["batteries"] = {
                battery_id: command.as_attributes()
                for battery_id, command in self.batteries.items()
            }
        return attributes

    def _single_attributes(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "power_w": round(self.power_w),
            "reason": self.reason,
            "applied": self.applied,
            "loads": self.loads,
            "steps": self.steps,
            "error": self.error,
            "at": self.at.isoformat() if self.at else None,
            "curtail": self.curtail,
            "curtail_w": round(self.curtail_w),
            "rules": self.rules,
            "planned_charge_w": round(self.planned_charge_w),
            "phase_cut_w": round(self.phase_cut_w),
        }


@dataclass(slots=True)
class _Command:
    """The last command actually issued on one axis, and when."""

    action: str
    power_w: float
    at: datetime


@dataclass(frozen=True, slots=True)
class _Target:
    """What an action renders against: one inverter's options and its battery's state."""

    options: dict[str, Any]
    soc: float | None
    soc_target: float


@dataclass(frozen=True, slots=True)
class _Owned:
    """How one inverter was last written to, remembered so it can be handed back.

    Captured at write time rather than looked up from the topology at restore
    time: after a reconfigure the old profile and entities are the ones that
    still hold the inverter, and they are what must undo it.
    """

    profile_key: str
    target: _Target
    battery_name: str


@dataclass(slots=True)
class _FleetWrite:
    """One battery's resolved command, ready to be written through its inverter."""

    battery: Battery
    inverter: Inverter
    profile: Profile
    target: _Target
    command: BatteryCommand


class Executor:
    """Applies the plan to the user's own integrations."""

    def __init__(self, hass: HomeAssistant, coordinator: EmhassCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.last_decision: Decision | None = None
        self._last_applied: dict[str, _Command] = {}
        self._listeners: list[Callable[[], None]] = []
        # Whether `prepare` has run since control was last handed back. Some
        # inverters gate remote control behind a mode that has to be opened
        # once per session rather than before every write.
        self._prepared = False
        # Axes this executor may have written to since control was last handed
        # back. Marked *before* a write rather than after it succeeds: a
        # multi-step action that fails halfway (mode set, power write times
        # out) has still left the inverter somewhere it was not, and only a
        # restore puts it back. `_last_applied` cannot answer this -- it records
        # commands known to have landed, for the deadband. Cleared per axis
        # only by a restore that went through, so a handover that fails is
        # retried rather than forgotten.
        self._held: set[str] = set()
        # Every write to the inverter goes through here, one at a time. Applies
        # are fired from two independent sources -- every coordinator update
        # and every clock tick -- and a restore can be triggered from a third
        # (shutdown, unload, the control gate). Without this, two overlapping
        # applies interleave their reads and writes of `_last_applied`: both
        # see the same "last command", both decide the write is worth sending,
        # and the inverter gets the same command twice; worse, a restore
        # landing mid-apply hands control back and is then immediately undone
        # by the apply's own write, which is the state this executor is meant
        # to be incapable of leaving behind.
        self._lock = asyncio.Lock()
        # Set while a phase-guard re-apply is queued or running, so a meter
        # reporting every second queues one apply rather than a pile of them.
        self._phase_apply_pending = False
        # Inverter axis (FLEET_AXIS_PREFIX + id) -> how it was written. Same
        # lifetime as the matching entry in `_held`.
        self._fleet_owned: dict[str, _Owned] = {}
        self._fleet_prepared: set[str] = set()
        # What a gated (dry-run) cycle would have written, judged by the same
        # deadband and interval rules as a real write against this shadow of
        # `_last_applied`, which the gate never touches.
        self._dry_applied: dict[str, _Command] = {}
        # Single one-shot timer for the earliest pending min_write_interval_s
        # cooldown expiry, so a command suppressed by rate-limiting is
        # re-evaluated against the latest plan once the cooldown lapses.
        self._unsub_cooldown: Callable[[], None] | None = None
        self._cooldown_scheduled_at: datetime | None = None

    def _note_would_write(
        self,
        *,
        kind: str,
        inverter: Inverter | None = None,
        inverter_id: str | None = None,
        battery_ids: list[str] | None = None,
        axis: str,
        action: str,
        power_w: float,
        profile: Profile | None,
        options: Mapping[str, Any] | None,
        now: datetime,
        safety_cut: bool = False,
    ) -> None:
        """Announce a write the gate held back, if it would have gone out."""
        if self._should_issue(
            axis=axis,
            action=action,
            power_w=power_w,
            profile=profile,
            now=now,
            safety_cut=safety_cut,
            options=options,
            ledger=self._dry_applied,
        ):
            self._dry_applied[axis] = _Command(action, power_w, now)
            self._fire_write(
                kind,
                action,
                power_w,
                ok=True,
                dry_run=True,
                inverter=inverter,
                inverter_id=inverter_id,
                battery_ids=battery_ids,
            )

    # -- gates ----------------------------------------------------------------

    @property
    def control_enabled(self) -> bool:
        """Whether the executor may actually issue service calls."""
        return self.coordinator.control_enabled

    @property
    def system_mode(self) -> str:
        return self.coordinator.system_mode

    # -- change notification --------------------------------------------------

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for "a new decision has been taken".

        Entities showing the decision cannot ride the coordinator for this.
        The apply is scheduled *from* a coordinator listener, so by the time a
        new decision exists every ``CoordinatorEntity`` has already published
        the previous one -- which is how the action sensor came to say
        "force charge" for a full clock tick after the executor had already
        sent the inverter a stop.

        Routing the notification back through ``async_update_listeners`` is
        not an option either: ``_async_plan_updated`` is itself a coordinator
        listener, so every apply would schedule another one, forever.
        """
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def _record(self, decision: Decision) -> None:
        """Publish a decision as the current one, and say so."""
        self.last_decision = decision
        for listener in list(self._listeners):
            listener()

    # -- main entry point -----------------------------------------------------

    async def async_apply(self) -> Decision:
        """Decide what should happen now, and do it if permitted.

        Serialised against every other apply and against ``async_restore``:
        see ``_lock``. The decision itself is made inside the lock too, not
        just the writes -- deciding against a ``_last_applied`` that another
        apply is about to change is how the same command ends up sent twice.
        """
        async with self._lock:
            return await self._async_apply()

    async def _async_apply(self) -> Decision:
        decision = self._decide()
        decision.at = dt_util.utcnow()

        if (topology := self._fleet_topology()) is not None:
            return await self._async_apply_fleet(decision, topology)

        profile = self._inverter_profile()
        resolved_action = decision.action
        battery_steps: list[dict[str, Any]] = []
        curtail_action = ACTION_UNCURTAIL
        curtail_steps: list[dict[str, Any]] = []

        if profile is None:
            decision.curtail = None
        else:
            # A phase-guard cap is a ceiling on what is written, not just on
            # what was decided: the profile's boost and rounding come after
            # the clamp, and must not take the command back over it.
            ceiling_w = decision.power_w if decision.phase_cut_w else None
            write_w = (
                math.floor(decision.power_w) if ceiling_w is not None else round(decision.power_w)
            )
            resolved_action = self._resolve_action(profile, decision.action, write_w, ceiling_w)
            if resolved_action != decision.action:
                decision.rules.append(
                    f"{decision.action}→{resolved_action}: profile has no usable "
                    f"'{decision.action}' action"
                )
            try:
                battery_steps = render_action(
                    self.hass,
                    profile,
                    self.coordinator.config.inverter.options,
                    resolved_action,
                    power_w=write_w,
                    ceiling_w=ceiling_w,
                    soc=self.coordinator.soc_percent,
                    soc_target=self.coordinator.config.battery.soc_target * 100,
                    no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
                )
            except ProfileError as err:
                decision.error = str(err)
                _LOGGER.error("Cannot resolve inverter action: %s", err)

            if profile.defines(ACTION_CURTAIL) and profile.defines(ACTION_UNCURTAIL):
                curtail_action = ACTION_CURTAIL if decision.curtail else ACTION_UNCURTAIL
                try:
                    curtail_steps = render_action(
                        self.hass,
                        profile,
                        self.coordinator.config.inverter.options,
                        curtail_action,
                        power_w=0,
                        curtail_w=round(decision.curtail_w),
                        soc=self.coordinator.soc_percent,
                        soc_target=self.coordinator.config.battery.soc_target * 100,
                        no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
                    )
                except ProfileError as err:
                    decision.error = f"{decision.error}; {err}" if decision.error else str(err)
                    _LOGGER.error("Cannot resolve curtailment action: %s", err)
            else:
                # The set of actions a profile defines is its capability list:
                # no curtail/uncurtail pair means curtailment is not
                # applicable, not that it is off right now.
                decision.curtail = None

        if steps_are_noop(battery_steps):
            # _resolve_action found nothing to fall back to either: say so,
            # and send nothing, so nothing is recorded as applied.
            msg = (
                f"'{resolved_action}' has no target configured, so no command was sent; "
                "the inverter keeps its previous mode"
            )
            decision.error = f"{decision.error}; {msg}" if decision.error else msg
            _LOGGER.warning("Cannot apply inverter action: %s", msg)
            battery_steps = []

        decision.steps = without_skipped_steps([*battery_steps, *curtail_steps])

        if not self.control_enabled:
            # Turning the gate off mid-session is a handover, not just a stop:
            # a persistent-register inverter would otherwise sit in whatever
            # forced mode the last command left it in, indefinitely. Asked on
            # every gated cycle until it has gone through: a handover that
            # failed once (the inverter was briefly unreachable) is exactly
            # the one that still needs doing.
            if self._held:
                # Already holding _lock, so the unlocked body directly.
                await self._async_restore("control switch turned off")
            decision.reason = f"{decision.reason} (control disabled, not applied)"
            self._note_single_would_write(
                decision, profile, resolved_action, battery_steps, curtail_action, curtail_steps
            )
            # Nothing is being asked of any appliance while the gate is off, so
            # no run may go on being credited with commanded time. Left open,
            # a span would quietly run a request to completion during exactly
            # the period the integration was told to keep its hands off.
            for load in self.coordinator.loads.all():
                load.observe_command(False, decision.at or dt_util.utcnow())
            self._record(decision)
            _LOGGER.debug("Would apply %s: %s", decision.action, decision.reason)
            return decision

        self._dry_applied.clear()
        await self._async_execute(
            decision, resolved_action, battery_steps, curtail_action, curtail_steps
        )
        self._record(decision)
        return decision

    def _note_single_would_write(
        self,
        decision: Decision,
        profile: Profile | None,
        battery_action: str,
        battery_steps: list[dict[str, Any]],
        curtail_action: str,
        curtail_steps: list[dict[str, Any]],
    ) -> None:
        options = self.coordinator.config.inverter.options
        now = decision.at or dt_util.utcnow()
        for axis, action, power_w, steps in (
            (AXIS_BATTERY, battery_action, decision.power_w, battery_steps),
            (AXIS_CURTAIL, curtail_action, decision.curtail_w, curtail_steps),
        ):
            if steps:
                self._note_would_write(
                    kind="battery" if axis == AXIS_BATTERY else "curtailment",
                    inverter_id=PRIMARY_INVERTER_ID,
                    axis=axis,
                    action=action,
                    power_w=power_w,
                    profile=profile,
                    options=options,
                    now=now,
                )

    async def async_restore(self, reason: str) -> None:
        """Hand control of the battery, and any curtailment, back to the inverter.

        Runs on every path that ends a control session -- shutdown, unload, the
        control gate being switched off -- not just on a stale plan. For an
        inverter whose registers persist until changed, skipping this is what
        leaves a battery force-charging through the evening peak because Home
        Assistant restarted at the wrong moment. An export limit left in place
        is the same failure mode for money instead of the battery: silent and
        indefinite, so it is restored first, before the battery.

        Deliberately bypasses the deadband and the "nothing changed" check: the
        whole point is to write even when the last command still looks current.
        It also bypasses the control gate, because the gate being switched off
        is one of the things it has to react to -- checking it here would skip
        the handover in precisely the case the handover exists for. The two
        restores run independently so a failure in one still lets the other
        through.

        What it does check is whether this executor may have written to each
        axis since the last handover (``_held``) -- including a write that
        raised partway. Writing to an inverter we have never written to would
        mean a dry run reaching for the hardware on shutdown, and fighting
        whatever automation is actually in charge.

        Serialised against ``async_apply`` (see ``_lock``): a handover that
        interleaves with an in-flight apply is a handover the apply's own
        write immediately undoes.
        """
        async with self._lock:
            await self._async_restore(reason)

    async def _async_restore(self, reason: str) -> None:
        self.async_stop()
        await self._async_restore_fleet(reason)
        profile = self._inverter_profile()
        if profile is None or not self._held:
            return

        await self._async_restore_curtailment(profile, reason)
        await self._async_restore_battery(profile, reason)

    async def _async_restore_curtailment(self, profile: Profile, reason: str) -> None:
        if AXIS_CURTAIL not in self._held:
            return
        if not (profile.defines(ACTION_CURTAIL) and profile.defines(ACTION_UNCURTAIL)):
            # Nothing left to undo it with (the profile changed under us), and
            # asking again every cycle would not change that.
            self._held.discard(AXIS_CURTAIL)
            return

        try:
            steps = render_action(
                self.hass,
                profile,
                self.coordinator.config.inverter.options,
                ACTION_UNCURTAIL,
                power_w=0,
                curtail_w=0,
                soc=self.coordinator.soc_percent,
                soc_target=self.coordinator.config.battery.soc_target * 100,
                no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
            )
            if steps_are_noop(steps):
                # Unset target: nothing was undone, and asking again every
                # cycle would not change that.
                _LOGGER.warning(
                    "Cannot restore curtailment (%s): no target configured for '%s'",
                    reason,
                    ACTION_UNCURTAIL,
                )
                self._held.discard(AXIS_CURTAIL)
                return
            await async_execute_steps(self.hass, steps)
        except Exception as err:  # noqa: BLE001 - never let a shutdown path raise
            _LOGGER.error("Could not restore curtailment (%s): %s", reason, err)
            self._fire_write("restore", ACTION_UNCURTAIL, 0.0, ok=False, error=str(err))
            return
        self._fire_write("restore", ACTION_UNCURTAIL, 0.0, ok=True)

        # pop, not del: a write that raised partway is held without ever
        # having been recorded as applied.
        self._last_applied.pop(AXIS_CURTAIL, None)
        self._held.discard(AXIS_CURTAIL)
        _LOGGER.info("Restored curtailment: %s", reason)

    async def _async_restore_battery(self, profile: Profile, reason: str) -> None:
        if AXIS_BATTERY not in self._held:
            # Only curtailment was ever written. Handing back a battery we
            # never commanded is a write nobody asked for -- and, with the
            # handover retried until it goes through, one that would repeat
            # every cycle a curtailment restore keeps failing.
            return
        action = self._resolve_restore_action(profile)
        if not profile.defines(action):
            _LOGGER.debug("Profile %s defines no way to restore control", profile.key)
            self._held.discard(AXIS_BATTERY)
            return

        try:
            steps = render_action(
                self.hass,
                profile,
                self.coordinator.config.inverter.options,
                action,
                power_w=0,
                soc=self.coordinator.soc_percent,
                soc_target=self.coordinator.config.battery.soc_target * 100,
                no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
            )
            if steps_are_noop(steps):
                (_LOGGER.debug if profile.control.get("restore_may_be_empty") else _LOGGER.warning)(
                    "Cannot restore inverter control (%s): no target configured for '%s'",
                    reason,
                    action,
                )
                self._held.discard(AXIS_BATTERY)
                return
            await async_execute_steps(self.hass, steps)
        except Exception as err:  # noqa: BLE001 - never let a shutdown path raise
            _LOGGER.error("Could not restore inverter control (%s): %s", reason, err)
            self._fire_write("restore", action, 0.0, ok=False, error=str(err))
            return
        self._fire_write("restore", action, 0.0, ok=True)

        self._last_applied.pop(AXIS_BATTERY, None)
        self._note_guard_command(action, 0.0, dt_util.utcnow())
        self._held.discard(AXIS_BATTERY)
        self._prepared = False
        _LOGGER.info("Restored inverter control: %s", reason)

    # -- decision -------------------------------------------------------------

    def _decide(self) -> Decision:
        config = self.coordinator.config
        mode = self.system_mode

        if mode != MODE_AUTO:
            # A manual mode suspends the optimiser entirely rather than
            # competing with it. No plan is being followed, so there is no
            # basis for curtailing either -- uncurtail rather than leave
            # whatever the last automatic decision happened to set.
            #
            # Every selectable mode (SYSTEM_MODES) is a zero-power steady
            # state, so there is no manual power to work out: self-consumption
            # hands the battery to the inverter's own logic and idle stops it.
            return Decision(
                action=mode,
                power_w=0.0,
                reason="manual override",
                loads=self._decide_loads(use_plan=False),
                curtail=False,
                rules=["manual override active; uncurtailing"],
            )

        if blind := self.coordinator.blind_sources:
            # The readings this would command the inverter from have been gone
            # long enough to be a fault rather than a blip (health.py). The
            # plan itself is still fresh, so it is not stale -- it is worse
            # than stale: it was solved from a configured SOC constant that
            # has no relationship to how full the battery actually is, and
            # acting on it can push a full battery or flatten an empty one.
            #
            # The load schedule is left alone. Those rows are not made unsafe
            # by a missing battery reading, only less well timed, and stopping
            # every appliance in the house is a far bigger intervention than
            # this fault warrants.
            return Decision(
                action=MODE_SELF_CONSUME,
                reason=(
                    f"source readings unavailable ({', '.join(blind)}); "
                    "handing the battery back to the inverter"
                ),
                loads=self._decide_loads(use_plan=self._plan_usable()),
                curtail=False,
                rules=[f"{entity_id} is unavailable; not commanding blind" for entity_id in blind],
            )

        if self.coordinator.plan_is_degraded:
            # EMHASS calls a fallback solve healthy, but it is not the plan the
            # run asked for. Fall back as a missing plan does until a full
            # solve arrives.
            return Decision(
                action=MODE_SELF_CONSUME,
                reason="plan is a fallback solve; falling back to self-consumption",
                loads=self._decide_loads(use_plan=False),
                curtail=False,
                rules=["fallback solve is not acted on; uncurtailing"],
            )

        if not self._plan_usable():
            # A plan that stopped being refreshed describes a world that no
            # longer exists. Falling back beats continuing to follow it.
            return Decision(
                action=MODE_SELF_CONSUME,
                reason="no current plan; falling back to self-consumption",
                loads=self._decide_loads(use_plan=False),
                curtail=False,
                rules=["no current plan; uncurtailing"],
            )

        row = self.coordinator.data.plan.row_at(dt_util.utcnow())
        if row is None or row.p_batt is None:
            return Decision(
                action=MODE_SELF_CONSUME,
                reason="plan has no battery power for this moment",
                loads=self._decide_loads(use_plan=True),
                curtail=False,
                rules=["plan has no battery power for this moment; uncurtailing"],
            )

        fleet_site = self._fleet_topology()
        if fleet_site is not None and row.fleet is None:
            return Decision(
                action=MODE_SELF_CONSUME,
                reason="plan has no per-battery columns",
                loads=self._decide_loads(use_plan=True),
                curtail=False,
                rules=[
                    "multi-inverter site but the plan has no per-battery columns; not dispatched"
                ],
            )

        if row.fleet is not None and row.fleet.opposing_flow:
            # One battery charging while another discharges is not something to
            # command: dispatching the net would run both against each other.
            return Decision(
                action=MODE_SELF_CONSUME,
                reason="plan has batteries charging and discharging at once",
                loads=self._decide_loads(use_plan=True),
                curtail=False,
                rules=[
                    "plan has batteries moving in opposite directions "
                    f"({row.fleet.opposing_flow_w:.0f} W); not dispatched, uncurtailing"
                ],
            )

        if fleet_site is not None and row.fleet is not None:
            return self._decide_fleet(row.fleet, fleet_site)

        in_self_consume = (
            self.last_decision is not None and self.last_decision.action == MODE_SELF_CONSUME
        )
        action, power, battery_rules = decide_battery(row, config, in_self_consume=in_self_consume)
        planned_charge_w = power if action == MODE_FORCE_CHARGE else 0.0
        phase_cut_w = 0.0
        if planned_charge_w:
            action, power, phase_cut_w, phase_rules = self._phase_clamp(planned_charge_w)
            battery_rules.extend(phase_rules)
        curtail, curtail_w, curtail_rules = decide_curtailment(row)
        return Decision(
            action=action,
            power_w=power,
            reason=f"plan schedules {row.p_batt:.0f} W",
            loads=self._decide_loads(use_plan=True),
            curtail=curtail,
            curtail_w=curtail_w,
            rules=[*battery_rules, *curtail_rules],
            planned_charge_w=planned_charge_w,
            phase_cut_w=phase_cut_w,
        )

    def _phase_clamp(self, planned_w: float) -> tuple[str, float, float, list[str]]:
        """A planned forced charge, cut to what the main fuse's phases allow now.

        Only a forced charge is ever touched. Discharge and self-consumption
        both take load off the grid, and the plan's own import limit already
        covers the aggregate -- what it cannot see is the worst phase between
        two solves, which is what this is for.

        The result is a charge as planned, a lower charge, a hold at 0 W, or
        -- only when a phase is over its limit with the battery held -- a
        discharge. Never self-consumption: see ``clamp_charge``.
        """
        guard = self.coordinator.phase_guard
        if guard is None:
            return MODE_FORCE_CHARGE, planned_w, 0.0, []
        if blocker := self.phase_clamp_blocker():
            return (
                MODE_FORCE_CHARGE,
                planned_w,
                0.0,
                [f"phase guard: clamp off ({blocker}); charge not limited"],
            )
        if not guard.available:
            return (
                MODE_FORCE_CHARGE,
                planned_w,
                0.0,
                ["phase guard: phase readings unavailable; charge not limited"],
            )
        if not guard.charge_ready:
            return (
                MODE_FORCE_CHARGE,
                planned_w,
                0.0,
                ["phase guard: battery power unavailable; charge not limited"],
            )
        profile = self._inverter_profile()
        max_discharge_w = (
            min(self.coordinator.config.battery.discharge_power_max_w, guard.discharge_limit_w)
            if profile is not None and profile.defines(MODE_FORCE_DISCHARGE)
            else 0.0
        )
        return clamp_charge(planned_w, guard.charge_room_w, max_discharge_w=max_discharge_w)

    def phase_clamp_blocker(self) -> str | None:
        """Why the phase clamp cannot run here, or None. See clamp_blocker."""
        config = self.coordinator.config
        profile = self._inverter_profile()
        control = profile.control_for(config.inverter.options) if profile is not None else {}
        return clamp_blocker(
            battery_enabled=config.battery.enabled,
            battery_power_entity=config.battery_power_entity,
            min_write_interval_s=float(control.get("min_write_interval_s", 0)),
        )

    # -- phase guard ----------------------------------------------------------

    def _note_guard_command(self, action: str, power_w: float, at: datetime) -> None:
        """Tell the phase guard what the battery was just told to do, if anything fixed.

        Positive charging, as the guard counts it. Self-consumption, or any
        action without a setpoint, leaves the battery to the inverter: no
        command to compare a reading against.
        """
        guard = self.coordinator.phase_guard
        if guard is None:
            return
        command_w = {
            MODE_FORCE_CHARGE: power_w,
            MODE_IDLE: 0.0,
            MODE_FORCE_DISCHARGE: -power_w,
        }.get(action)
        guard.note_command(command_w, at)

    @callback
    def async_phase_changed(self) -> None:
        """React to a new phase reading between plans, if the clamp would move.

        Runs on every meter update, so it is only a comparison until there is
        something to do. A full apply rather than a battery-only write, so the
        published decision, the rules trace and the inverter never disagree.
        """
        if self._phase_apply_pending or not self._phase_retarget_needed():
            return
        self._phase_apply_pending = True
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self._async_phase_apply(), "emhass_phase_guard_apply", eager_start=False
        )

    async def _async_phase_apply(self) -> None:
        try:
            await self.async_apply()
        finally:
            self._phase_apply_pending = False

    def _fleet_retarget_needed(self, decision: Decision, topology: Topology) -> bool:
        """Whether a new phase reading moves any battery's cap away from what is running."""
        guard = self.coordinator.phase_guard
        if guard is None or not self.control_enabled or not decision.batteries:
            return False
        requests = [
            FleetRequest(
                battery.id,
                inverter.phase,
                decision.batteries[battery.id].planned_w,
            )
            for battery in topology.batteries
            if (command := decision.batteries.get(battery.id)) is not None
            and (inverter := topology.inverter_by_id(battery.inverter_id)) is not None
            and (command.planned_w or command.phase_cut_w or command.safety_refusal)
        ]
        if not requests:
            return False
        result = guard.arbitrate_fleet(requests)
        deadband = self._deadband_w()
        for request in requests:
            command = decision.batteries[request.key]
            if request.key in result.refused:
                if command.action != MODE_SELF_CONSUME:
                    return True
                battery = next(b for b in topology.batteries if b.id == request.key)
                inverter = topology.inverter_by_id(battery.inverter_id)
                last = (
                    self._last_applied.get(FLEET_AXIS_PREFIX + inverter.id)
                    if inverter is not None
                    else None
                )
                if last is not None and last.action != MODE_SELF_CONSUME:
                    return True
                continue
            allowed = result.allowed_w.get(request.key, request.planned_w)
            current = {
                MODE_FORCE_CHARGE: command.power_w,
                MODE_FORCE_DISCHARGE: -command.power_w,
            }.get(command.action, 0.0)
            # A cut is never within the deadband: the phase is over its limit.
            if abs(allowed - current) >= deadband or abs(allowed) < abs(current) - 1.0:
                return True
        return False

    def _phase_retarget_needed(self) -> bool:
        decision = self.last_decision
        guard = self.coordinator.phase_guard
        if guard is not None and decision is not None and decision.batteries:
            topology = self._fleet_topology()
            return topology is not None and self._fleet_retarget_needed(decision, topology)
        if guard is None or decision is None or not decision.planned_charge_w:
            return False
        if self.phase_clamp_blocker():
            return False
        if decision.action not in (MODE_FORCE_CHARGE, MODE_IDLE, MODE_FORCE_DISCHARGE):
            # The plan has moved on (manual mode, stale plan) since this
            # decision; the next regular apply owns it.
            return False
        action, power, _cut, _rules = self._phase_clamp(decision.planned_charge_w)
        deadband = self._deadband_w()
        if action != decision.action or abs(power - decision.power_w) >= deadband:
            return True
        # Decided, but not yet written: a profile's minimum write interval can
        # hold a cut back. Keep asking until it lands -- a change of action
        # whatever the watts (150 W of charge still has to become
        # self-consumption under a 200 W deadband), and a lowering by more
        # than the deadband (a discharge in either direction: too much of one
        # pushes the exporting phases over, too little leaves the overload).
        last = self._last_applied.get(AXIS_BATTERY)
        if not self.control_enabled or last is None:
            return False
        profile = self._inverter_profile()
        target = (
            self._resolve_action(profile, action, round(power)) if profile is not None else action
        )
        if last.action != target:
            return True
        if last.action == MODE_FORCE_CHARGE:
            return last.power_w - power >= deadband
        return last.action == MODE_FORCE_DISCHARGE and abs(power - last.power_w) >= deadband

    def _deadband_w(self) -> float:
        profile = self._inverter_profile()
        control = (
            profile.control_for(self.coordinator.config.inverter.options)
            if profile is not None
            else {}
        )
        return float(control.get("deadband_w", DEFAULT_POWER_DEADBAND_W))

    def _plan_usable(self) -> bool:
        """Whether there is a plan worth reading rows out of.

        Two callers, which is the whole reason it exists: the stale branch
        below asks so it can fall back, and the blind-sources branch above
        asks so it can keep following the load schedule while still refusing
        to command the battery. A degraded plan is not usable either, so the
        loads do not follow a fallback solve.
        """
        return (
            bool(self.coordinator.data and self.coordinator.data.plan)
            and not self.coordinator.plan_is_stale
            and not self.coordinator.plan_is_degraded
        )

    def _decide_loads(self, *, use_plan: bool) -> dict[str, bool]:
        """Whether each deferrable load should be running."""
        now = dt_util.utcnow()
        decisions: dict[str, bool] = {}
        for load in self.coordinator.loads.all():
            if not load.enabled:
                # Parked, not abandoned: the same answer its Should run sensor
                # gives (off, unless forced on). Skipping it instead left an
                # appliance that was running when it was disabled switched on,
                # and its commanded clock open -- an on-demand run went on
                # being credited while the sensor said "off, disabled".
                decisions[load.subentry_id] = resolve_should_run(load.mode, False)
                continue
            step = self.coordinator.config.time_step_minutes
            if (
                load.sequence_cycle_active
                or load.sequence_start_pending
                or load.restored_mid_program
            ) and load.check_auto_disarm(now, step):
                # Completion is time-based and must not wait for the next
                # optimisation: a failing solve never reaches the coordinator's
                # own disarm pass, and the hold below would keep the load on.
                load.notify()
            if live_ceiling(self.hass, load) <= 0:
                decisions[load.subentry_id] = False
                continue
            if load.sequence_cycle_active or load.sequence_start_pending:
                decisions[load.subentry_id] = True
                continue
            scheduled = self._scheduled(load) if use_plan else False
            if load.armable and not load.requested:
                # The plan outlives the request that produced it: a run that
                # ended -- finished, cancelled, or disarmed by
                # check_auto_disarm -- would otherwise keep being switched on
                # from the same stale rows until the next optimisation replaces
                # them. Not applied to a forced run, which is by definition
                # "run regardless".
                scheduled = False
            elif load.in_completion_hold(now, step):
                # Its target is met, so the plan has stopped asking for it, but
                # the appliance is still drawing: leaving it to the plan here
                # would cut power mid-program. check_auto_disarm ends this
                # within one timestep either way.
                scheduled = True
            elif (
                not use_plan
                and not ((data := getattr(self.coordinator, "data", None)) and data.plan)
                and (load.restored_mid_program or load.is_commanded)
                and load.on_demand
                and load.requested
                and load.single_constant
                and load.metered
                and (load.is_running or load.mid_program(now, step))
            ):
                # A clock or availability tick can fire before the startup
                # optimisation finishes. Hold a verified restored run through
                # that gap instead of cutting the appliance mid-cycle.
                scheduled = True
            decisions[load.subentry_id] = resolve_should_run(load.mode, scheduled)
        return decisions

    def _scheduled(self, load: DeferrableRuntime) -> bool:
        data = self.coordinator.data
        if data.plan is None or (index := data.deferrable_index(load.subentry_id)) is None:
            return False
        row = data.plan.row_at(dt_util.utcnow())
        if row is None or index >= len(row.deferrables):
            return False
        if load.is_sequence and not load.sequence_owes(dt_util.utcnow()):
            return False
        return load.plan_runs_at(row.deferrables[index])

    # -- execution ------------------------------------------------------------

    async def _async_execute(
        self,
        decision: Decision,
        resolved_action: str,
        battery_steps: list[dict[str, Any]],
        curtail_action: str,
        curtail_steps: list[dict[str, Any]],
    ) -> None:
        await self._async_apply_battery(decision, resolved_action, battery_steps)
        await self._async_apply_curtailment(decision, curtail_action, curtail_steps)
        await self._async_apply_loads(decision)

    async def _async_apply_battery(
        self, decision: Decision, resolved_action: str, steps: list[dict[str, Any]]
    ) -> None:
        if not steps:
            return

        profile = self._inverter_profile()
        now = dt_util.utcnow()
        if not self._should_issue(
            axis=AXIS_BATTERY,
            action=resolved_action,
            power_w=decision.power_w,
            profile=profile,
            now=now,
            options=self.coordinator.config.inverter.options,
        ):
            return

        # Before the first step, not after the last: see `_held`.
        self._held.add(AXIS_BATTERY)
        try:
            if profile is not None:
                await self._async_prepare(profile, decision)
            await async_execute_steps(self.hass, steps)
        except Exception as err:  # noqa: BLE001 - surfaced, and must not stop loads/curtail
            decision.error = str(err)
            _LOGGER.error("Failed to apply inverter action %s: %s", resolved_action, err)
            self._fire_write("battery", resolved_action, decision.power_w, ok=False, error=str(err))
            return
        self._fire_write("battery", resolved_action, decision.power_w, ok=True)

        self._last_applied[AXIS_BATTERY] = _Command(resolved_action, decision.power_w, now)
        # Timed from when the write landed: the settle window is about the
        # battery sensor catching up with it, not with the decision.
        self._note_guard_command(resolved_action, decision.power_w, dt_util.utcnow())
        decision.applied = True
        _LOGGER.info(
            "Applied %s at %.0f W (%s)", resolved_action, decision.power_w, decision.reason
        )

    async def _async_apply_curtailment(
        self, decision: Decision, curtail_action: str, steps: list[dict[str, Any]]
    ) -> None:
        if not steps or decision.curtail is None:
            return
        if steps_are_noop(steps):
            # Unset target: no call would be made, so there is nothing to record
            # (it would suppress the next real command through _should_issue).
            _LOGGER.debug("Skipping %s: no target configured", curtail_action)
            return

        profile = self._inverter_profile()
        now = dt_util.utcnow()
        if not self._should_issue(
            axis=AXIS_CURTAIL,
            action=curtail_action,
            power_w=decision.curtail_w,
            profile=profile,
            now=now,
            options=self.coordinator.config.inverter.options,
        ):
            return

        self._held.add(AXIS_CURTAIL)
        try:
            await async_execute_steps(self.hass, steps)
        except Exception as err:  # noqa: BLE001 - one bad axis must not stop the other
            decision.error = f"{decision.error}; {err}" if decision.error else str(err)
            _LOGGER.error("Failed to apply curtailment action %s: %s", curtail_action, err)
            self._fire_write(
                "curtailment", curtail_action, decision.curtail_w or 0.0, ok=False, error=str(err)
            )
            return
        self._fire_write("curtailment", curtail_action, decision.curtail_w or 0.0, ok=True)

        self._last_applied[AXIS_CURTAIL] = _Command(curtail_action, decision.curtail_w, now)
        decision.applied = True
        _LOGGER.info("Applied %s (%s)", curtail_action, decision.reason)

    async def _async_prepare(self, profile: Profile, decision: Decision) -> None:
        """Open the inverter's remote-control gate, once per session.

        SolarEdge needs its storage control mode set to Remote Control, Victron
        needs ESS switched to external control, Sigenergy needs remote EMS
        enabled. All of them are once-per-session rather than once-per-write.
        """
        if self._prepared or not profile.defines(ACTION_PREPARE):
            return
        steps = render_action(
            self.hass,
            profile,
            self.coordinator.config.inverter.options,
            ACTION_PREPARE,
            power_w=round(decision.power_w),
            soc=self.coordinator.soc_percent,
            soc_target=self.coordinator.config.battery.soc_target * 100,
            no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
        )
        await async_execute_steps(self.hass, steps)
        self._prepared = True
        _LOGGER.debug("Prepared %s for remote control", profile.key)

    @callback
    def async_stop(self) -> None:
        """Cancel any pending cooldown re-evaluation timer."""
        if self._unsub_cooldown is not None:
            self._unsub_cooldown()
            self._unsub_cooldown = None
        self._cooldown_scheduled_at = None

    @callback
    def _schedule_cooldown_reapply(self, when: datetime) -> None:
        """Schedule one re-evaluation when a write cooldown expires."""
        target = dt_util.as_utc(when)
        if (
            self._unsub_cooldown is not None
            and self._cooldown_scheduled_at is not None
            and self._cooldown_scheduled_at <= target
        ):
            return
        if self._unsub_cooldown is not None:
            self._unsub_cooldown()
        self._cooldown_scheduled_at = target
        self._unsub_cooldown = async_track_point_in_utc_time(
            self.hass, self._async_cooldown_expired, target
        )

    @callback
    def _async_cooldown_expired(self, _scheduled_at: datetime) -> None:
        self._unsub_cooldown = None
        self._cooldown_scheduled_at = None
        if not self.control_enabled:
            return
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self.async_apply(), "emhass_apply_cooldown", eager_start=False
        )

    def _should_issue(
        self,
        *,
        axis: str,
        action: str,
        power_w: float,
        profile: Profile | None,
        now: datetime,
        safety_cut: bool = False,
        options: Mapping[str, Any] | None = None,
        ledger: dict[str, _Command] | None = None,
    ) -> bool:
        """Whether this command is worth sending, on one axis.

        Three independent reasons to write, and one reason not to:

        * the action changed -- always sent, however small the power difference,
          because charging and discharging (or curtailing and not) are not
          interchangeable;
        * the power moved further than the deadband;
        * the last command is running out of time. An inverter whose forced mode
          carries its own duration reverts on its own, so an unchanged active
          forced battery command (``force_charge``, ``force_discharge``, ``idle``)
          still has to be re-sent before it lapses. Suppressing that as
          "unchanged" is how a battery quietly stops following the plan halfway
          through the evening. ``self_consume`` (handing control back) and
          curtailment are persistent states and are never refreshed on a timer.

        The one reason not to is a profile's own minimum write interval, for a
        bus that does not tolerate being hammered.

        Keyed by ``axis`` because the battery and curtailment writes are
        independent commands to the same inverter -- a curtailment change must
        never be suppressed by the battery's deadband, or vice versa.
        """
        control = profile.control_for(options) if profile is not None else {}
        last = (self._last_applied if ledger is None else ledger).get(axis)

        if last is None:
            return True

        age = (now - last.at).total_seconds()
        min_interval = float(control.get("min_write_interval_s", 0))
        in_cooldown = not safety_cut and age < min_interval

        changed = last.action != action
        if not changed:
            deadband = float(control.get("deadband_w", DEFAULT_POWER_DEADBAND_W))
            if abs(power_w - last.power_w) >= deadband:
                changed = True
            elif safety_cut and power_w < last.power_w:
                # A phase-guard cut is never within the deadband: leaving the old
                # setpoint running keeps a phase over its limit.
                changed = True
            elif (
                action in _EXPIRING_ACTIONS
                and control.get("lifetime", LIFETIME_PERSISTENT) != LIFETIME_PERSISTENT
            ):
                lifetime_s = float(control["duration_min"]) * 60
                if age >= lifetime_s * COMMAND_REFRESH_FRACTION:
                    _LOGGER.debug("Re-issuing %s %s before it expires", axis, action)
                    changed = True

        if not changed:
            _LOGGER.debug("Skipping %s %s: unchanged within the deadband", axis, action)
            return False

        if in_cooldown:
            _LOGGER.debug("Skipping %s %s: inside the minimum write interval", axis, action)
            if ledger is None:
                self._schedule_cooldown_reapply(last.at + timedelta(seconds=min_interval))
            return False

        return True

    async def _async_apply_loads(self, decision: Decision) -> None:
        now = decision.at or dt_util.utcnow()
        for subentry_id, should_run in decision.loads.items():
            load = self.coordinator.loads.get(subentry_id)
            if load is None:
                continue
            if load.is_water_tank and self.coordinator.water_tank_error(load) is not None:
                continue
            # The commanded clock ticks here and nowhere else: this is the one
            # point at which the decision is known to have been acted on. A
            # decision computed while the control gate is off never reaches
            # this method, and must not be credited as run time -- nothing was
            # asked of the appliance. A load with no control entity still
            # counts: its own automation follows the same decision through the
            # Should run binary sensor, so the decision is the command.
            should_run = should_run and live_ceiling(self.hass, load) > 0
            if load.power_control_entity and should_run:
                should_run = await self._async_set_load_power(load, decision)
            decision.loads[subentry_id] = should_run
            if not load.control_entity:
                load.observe_command(should_run, now)
                continue
            # A controlled one is credited with what the switch was actually
            # left in, after the call: a turn_on that failed (the plug is
            # offline) commanded nothing, and crediting it would let an
            # on-demand run "complete" without the appliance ever starting.
            running = await self._async_set_load(load, should_run, decision)
            load.observe_command(running, now)

    async def _async_set_load_power(self, load: DeferrableRuntime, decision: Decision) -> bool:
        """Set a charger ceiling before enabling it; never round a cap upwards."""
        state = self.hass.states.get(load.power_control_entity)
        try:
            control = PowerControl.from_state(state)
            power = load.nominal_power_w
            if load.mode != LOAD_MODE_FORCE_ON and not (
                load.sequence_start_pending or load.sequence_cycle_active
            ):
                data = self.coordinator.data
                index = data.deferrable_index(load.subentry_id) if data else None
                row = data.plan.row_at(dt_util.utcnow()) if data and data.plan else None
                planned = (
                    row.deferrables[index]
                    if row is not None and index is not None and index < len(row.deferrables)
                    else None
                )
                if (planned is None or planned <= 0) and load.in_completion_hold(
                    dt_util.utcnow(), self.coordinator.config.time_step_minutes
                ):
                    # The plan has stopped asking for a load whose target is
                    # met but which is still drawing (see _decide_loads). Hold
                    # the setpoint it is running at, still under the ceiling,
                    # rather than cutting it or jumping to full power.
                    planned = float(state.state) * control.scale
                if planned is None:
                    return False
                power = planned
            target_w = commanded_power(self.hass, load, power)
            if target_w <= 0:
                return False
            target = target_w / control.scale
            if not math.isclose(float(state.state), target, abs_tol=1e-6):
                await self.hass.services.async_call(
                    "number",
                    "set_value",
                    {"value": target},
                    blocking=True,
                    target={"entity_id": load.power_control_entity},
                )
                decision.applied = True
            return True
        except Exception as err:  # noqa: BLE001 - fail closed, then switch this load off
            decision.error = f"{load.name}: {err}"
            _LOGGER.error("Failed to set power for %s: %s", load.name, err)
            return False

    async def _async_set_load(
        self, load: DeferrableRuntime, should_run: bool, decision: Decision
    ) -> bool:
        """Switch one load, and say whether it is now commanded on.

        ``should_run`` when the switch is (or was just put) where the decision
        wants it; what the switch still says when the call failed; False when
        there is no switch to command at all.
        """
        entity_id = load.control_entity
        if load.is_water_tank and self.coordinator.water_tank_error(load) is not None:
            state = self.hass.states.get(entity_id) if entity_id else None
            return state is not None and state.state == "on"
        state = self.hass.states.get(entity_id)
        if state is None:
            _LOGGER.warning("Control entity %s for %s does not exist", entity_id, load.name)
            return False

        is_on = state.state == "on"
        if is_on == should_run:
            return should_run

        domain = entity_id.partition(".")[0]
        service = "turn_on" if should_run else "turn_off"
        try:
            await self.hass.services.async_call(
                domain, service, {}, blocking=True, target={"entity_id": entity_id}
            )
        except Exception as err:  # noqa: BLE001 - one bad load must not stop the rest
            decision.error = f"{load.name}: {err}"
            _LOGGER.error("Failed to switch %s: %s", load.name, err)
            return is_on

        decision.applied = True
        _LOGGER.info("Turned %s %s", load.name, "on" if should_run else "off")
        return should_run

    def _fire_write(
        self,
        kind: str,
        action: str,
        power_w: float,
        *,
        ok: bool,
        error: str | None = None,
        dry_run: bool = False,
        inverter: Inverter | None = None,
        inverter_id: str | None = None,
        battery_ids: list[str] | None = None,
    ) -> None:
        """Announce one write to an inverter, for users' own counters and automations.

        Fired once per attempt that reached the hardware path, never for a write
        the deadband or the unchanged check suppressed. With the control switch
        off it fires the same event with `dry_run` set, for what would have gone out.
        """
        if battery_ids is None:
            battery_ids = [PRIMARY_BATTERY_ID] if inverter is None and inverter_id is None else []
        if inverter is None:
            topology = build_topology_from_entry(self.coordinator.config_entry)
            wanted = inverter_id or PRIMARY_INVERTER_ID
            inverter = topology.inverter_by_id(wanted)
            inverter_id = wanted
        self.hass.bus.async_fire(
            EVENT_INVERTER_WRITE,
            {
                "inverter_id": inverter.id if inverter else inverter_id,
                "inverter_name": inverter.name if inverter else inverter_id,
                "battery_ids": battery_ids,
                "kind": kind,
                "action": action,
                "power_w": round(power_w),
                "ok": ok,
                "error": error,
                "dry_run": dry_run,
            },
        )

    # -- multi-inverter sites -------------------------------------------------

    def _fleet_topology(self) -> Topology | None:
        """The site's topology when it has more than one inverter, else None.

        Such a site never takes the single-inverter path: its batteries are
        commanded one by one through their own inverter's profile, so the
        aggregate P_batt is never written to inverter 0.
        """
        topology = build_topology_from_entry(self.coordinator.config_entry)
        return topology if len(topology.inverters) > 1 else None

    def _decide_fleet(self, fleet: FleetRow, topology: Topology) -> Decision:
        commands: dict[str, BatteryCommand] = {}
        for battery in topology.batteries:
            power = fleet.battery_power_w.get(battery.id)
            if power is None:
                commands[battery.id] = BatteryCommand(
                    MODE_SELF_CONSUME, reason="plan has no power for this battery"
                )
                continue
            action, watts = decide_fleet_battery(power, battery)
            commands[battery.id] = BatteryCommand(
                action, watts, reason=f"plan schedules {power:.0f} W"
            )
        return Decision(
            action=MODE_SELF_CONSUME,
            reason=f"plan schedules {sum(fleet.battery_power_w.values()):.0f} W across "
            f"{len(commands)} batteries",
            loads=self._decide_loads(use_plan=True),
            rules=["per-battery setpoints from the plan's own battery columns"],
            batteries=commands,
        )

    def _fleet_profile(self, inverter: Inverter | None) -> Profile | None:
        if inverter is None or not inverter.control_profile:
            return None
        return self.coordinator.profiles.get(inverter.control_profile)

    def _fleet_site_blocker(self, topology: Topology) -> str | None:
        """Why no battery of this site may be commanded right now, or None."""
        if errors := shared_actuator_errors(topology):
            return " ".join(errors)
        configured = build_topology_from_entry(self.coordinator.config_entry, include_disabled=True)
        if self.coordinator.fleet_armed_signature != control_signature(configured):
            return "fleet control is not armed for the site as it is now"
        return None

    def fleet_battery_blocker(self, topology: Topology, battery: Battery) -> str | None:
        """Why this battery would not be commanded right now, or None when it would."""
        if not self.control_enabled:
            return "the control switch is off"
        if blocker := self._fleet_site_blocker(topology):
            return blocker
        if self._fleet_profile(topology.inverter_by_id(battery.inverter_id)) is None:
            return "its inverter has no control profile"
        if battery.id != PRIMARY_BATTERY_ID and not self.coordinator.battery_control_enabled.get(
            battery.id, False
        ):
            return "its control switch is off"
        return None

    def _fleet_stale_reason(self, battery: Battery) -> str | None:
        for label, entity_id in (("SOC", battery.soc_entity), ("power", battery.power_entity)):
            if not entity_id:
                continue
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable", ""):
                return f"{label} reading {entity_id} is unavailable"
        return None

    def _fleet_target(self, inverter: Inverter, battery: Battery) -> _Target:
        soc: float | None = None
        if battery.soc_entity and (state := self.hass.states.get(battery.soc_entity)) is not None:
            try:
                soc = float(state.state)
            except ValueError:
                soc = None
        return _Target(
            options=inverter.options_dict(), soc=soc, soc_target=battery.soc_target * 100
        )

    async def _async_apply_fleet(self, decision: Decision, topology: Topology) -> Decision:
        """Command each battery through its own inverter, one write at a time."""
        decision.curtail = None
        for battery in topology.batteries:
            decision.batteries.setdefault(
                battery.id, BatteryCommand(decision.action, 0.0, decision.reason)
            )

        self._fallback_stale_batteries(decision, topology)
        self._arbitrate_fleet_phases(decision, topology)

        work: list[_FleetWrite] = []
        for battery in topology.batteries:
            command = decision.batteries[battery.id]
            inverter = topology.inverter_by_id(battery.inverter_id)
            profile = self._fleet_profile(inverter)
            if inverter is None or profile is None:
                command.reason = f"{command.reason}; no inverter profile, advisory only"
                continue
            label = battery.name or battery.id
            target = self._fleet_target(inverter, battery)
            ceiling_w = command.power_w if command.phase_cut_w else None
            write_w = (
                math.floor(command.power_w) if ceiling_w is not None else round(command.power_w)
            )
            resolved = self._resolve_action(
                profile, command.action, write_w, ceiling_w, target=target
            )
            if resolved != command.action:
                decision.rules.append(
                    f"{label}: {command.action}→{resolved}: profile has no usable "
                    f"'{command.action}' action"
                )
                command.action = resolved
            try:
                steps = render_action(
                    self.hass,
                    profile,
                    target.options,
                    command.action,
                    power_w=write_w,
                    ceiling_w=ceiling_w,
                    soc=target.soc,
                    soc_target=target.soc_target,
                    no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
                )
            except ProfileError as err:
                command.error = str(err)
                _LOGGER.error("Cannot resolve %s action for %s: %s", command.action, label, err)
                continue
            if steps_are_noop(steps):
                command.error = (
                    f"'{command.action}' has no target configured, so no command was sent"
                )
                continue
            command.steps = without_skipped_steps(steps)
            work.append(_FleetWrite(battery, inverter, profile, target, command))

        errors = [
            f"{battery.name or battery.id}: {decision.batteries[battery.id].error}"
            for battery in topology.batteries
            if decision.batteries[battery.id].error
        ]
        if errors:
            decision.error = "; ".join(errors)

        self._summarise_fleet(decision)
        decision.steps = [
            {"battery": item.battery.id, **step} for item in work for step in item.command.steps
        ]

        site_blocker = self._fleet_site_blocker(topology) if self.control_enabled else None
        allowed = [
            item for item in work if self.fleet_battery_blocker(topology, item.battery) is None
        ]
        allowed_axes = {FLEET_AXIS_PREFIX + item.inverter.id for item in allowed}
        if site_blocker:
            decision.rules.append(f"fleet control blocked: {site_blocker}")

        # Anything held that this cycle will not command is handed back first:
        # the gate went off, the battery's own switch did, or its profile went.
        await self._async_restore_fleet(
            "fleet control no longer permitted",
            axes={axis for axis in self._held if axis.startswith(FLEET_AXIS_PREFIX)} - allowed_axes,
        )

        if not self.control_enabled:
            decision.reason = f"{decision.reason} (control disabled, not applied)"
            for load in self.coordinator.loads.all():
                load.observe_command(False, decision.at or dt_util.utcnow())
            now = dt_util.utcnow()
            for item in work:
                self._note_would_write(
                    kind="battery",
                    inverter=item.inverter,
                    battery_ids=[item.battery.id],
                    axis=FLEET_AXIS_PREFIX + item.inverter.id,
                    action=item.command.action,
                    power_w=item.command.power_w,
                    profile=item.profile,
                    options=item.target.options,
                    now=now,
                    safety_cut=item.command.phase_cut_w > 0 or item.command.safety_refusal,
                )
            self._record(decision)
            _LOGGER.debug("Would apply fleet commands: %s", decision.reason)
            return decision

        self._dry_applied.clear()
        await self._async_execute_fleet(decision, allowed)
        await self._async_apply_loads(decision)
        self._record(decision)
        return decision

    def _fallback_stale_batteries(self, decision: Decision, topology: Topology) -> None:
        """Hand a battery whose SOC or power reading is gone back to its own logic."""
        for battery in topology.batteries:
            command = decision.batteries[battery.id]
            if command.action != MODE_SELF_CONSUME and (stale := self._fleet_stale_reason(battery)):
                label = battery.name or battery.id
                decision.rules.append(f"{label}: {stale}; handed back to self-consumption")
                command.action, command.power_w = MODE_SELF_CONSUME, 0.0
                command.reason = f"{stale}; handed back to self-consumption"

    def _fleet_phase_requests(self, decision: Decision, topology: Topology) -> list[FleetRequest]:
        """The batteries holding a setpoint the phase guard has to place on the fuse."""
        requests: list[FleetRequest] = []
        for battery in topology.batteries:
            command = decision.batteries[battery.id]
            # Recorded for every battery, controlled or not, so a dry run
            # shows what the plan asks for.
            command.planned_w = {
                MODE_FORCE_CHARGE: command.power_w,
                MODE_FORCE_DISCHARGE: -command.power_w,
            }.get(command.action, 0.0)
            inverter = topology.inverter_by_id(battery.inverter_id)
            if (
                inverter is None
                or command.action not in (MODE_FORCE_CHARGE, MODE_FORCE_DISCHARGE, MODE_IDLE)
                or self._fleet_profile(inverter) is None
                or (
                    battery.id != PRIMARY_BATTERY_ID
                    and not self.coordinator.battery_control_enabled.get(battery.id, False)
                )
            ):
                continue
            requests.append(FleetRequest(battery.id, inverter.phase, command.planned_w))
        return requests

    def _arbitrate_fleet_phases(self, decision: Decision, topology: Topology) -> None:
        """Fit every battery's setpoint under the main fuse's phases, together.

        A battery the guard cannot place or read is handed back to
        self-consumption rather than passed through: its charge is the one
        thing nobody could then account for. The rest are cut as far as the
        worst phase needs, to a hold at 0 W below the profile's useful minimum.
        """
        guard = self.coordinator.phase_guard
        if guard is None:
            return
        requests = self._fleet_phase_requests(decision, topology)
        if not requests:
            return
        result = guard.arbitrate_fleet(requests)
        decision.rules.extend(result.rules)
        for battery in topology.batteries:
            command = decision.batteries[battery.id]
            label = battery.name or battery.id
            if reason := result.refused.get(battery.id):
                decision.rules.append(
                    f"phase guard: {label}: {reason}; handed back to self-consumption"
                )
                inverter = topology.inverter_by_id(battery.inverter_id)
                last = (
                    self._last_applied.get(FLEET_AXIS_PREFIX + inverter.id)
                    if inverter is not None
                    else None
                )
                command.phase_cut_w = max(
                    command.phase_cut_w,
                    abs(command.planned_w),
                    last.power_w if last is not None and last.action != MODE_SELF_CONSUME else 0.0,
                )
                command.safety_refusal = True
                command.action, command.power_w = MODE_SELF_CONSUME, 0.0
                command.reason = f"phase guard: {reason}; handed back to self-consumption"
            elif (allowed := result.allowed_w.get(battery.id)) is not None:
                if allowed == command.planned_w:
                    continue
                command.phase_cut_w = abs(command.planned_w) - abs(allowed)
                command.reason = f"{command.reason}; phase guard cut it to {allowed:.0f} W"
                if allowed > 0:
                    command.action, command.power_w = MODE_FORCE_CHARGE, allowed
                elif allowed < 0:
                    command.action, command.power_w = MODE_FORCE_DISCHARGE, -allowed
                else:
                    command.action, command.power_w = MODE_IDLE, 0.0

    @staticmethod
    def _summarise_fleet(decision: Decision) -> None:
        """Describe the fleet as a whole in the decision's own aggregate fields."""
        commands = list(decision.batteries.values())
        actions = {command.action for command in commands}
        decision.action = actions.pop() if len(actions) == 1 else ACTION_MIXED
        decision.power_w = (
            sum(command.power_w for command in commands) if decision.action != ACTION_MIXED else 0.0
        )

    def _fleet_load_change_w(self, item: _FleetWrite) -> float:
        """How much more charging the fuse carries after this write; negative sorts first."""
        signed = {
            MODE_FORCE_CHARGE: item.command.power_w,
            MODE_FORCE_DISCHARGE: -item.command.power_w,
        }.get(item.command.action, 0.0)
        last = self._last_applied.get(FLEET_AXIS_PREFIX + item.inverter.id)
        before = {
            MODE_FORCE_CHARGE: last.power_w if last else 0.0,
            MODE_FORCE_DISCHARGE: -last.power_w if last else 0.0,
        }.get(last.action if last else "", 0.0)
        return signed - before

    async def _async_execute_fleet(self, decision: Decision, work: list[_FleetWrite]) -> None:
        """Write the commands in order. The first failure stops the rest and hands back all."""
        now = dt_util.utcnow()
        # Of the writes that go out, reductions of what the fuse carries come first: raising one battery
        # before the other has been lowered would hold both at the new setpoints
        # for the length of a write.
        issued = [
            item
            for item in work
            if self._should_issue(
                axis=FLEET_AXIS_PREFIX + item.inverter.id,
                action=item.command.action,
                power_w=item.command.power_w,
                profile=item.profile,
                now=now,
                safety_cut=item.command.phase_cut_w > 0 or item.command.safety_refusal,
                options=item.target.options,
            )
        ]
        if self.coordinator.phase_guard is not None:
            issued.sort(key=self._fleet_load_change_w)
        for item in issued:
            axis = FLEET_AXIS_PREFIX + item.inverter.id
            command = item.command

            # Before the first step, not after the last: see `_held`.
            self._held.add(axis)
            self._fleet_owned[axis] = _Owned(
                item.profile.key, item.target, item.battery.name or item.battery.id
            )
            try:
                if axis not in self._fleet_prepared and item.profile.defines(ACTION_PREPARE):
                    prepare = render_action(
                        self.hass,
                        item.profile,
                        item.target.options,
                        ACTION_PREPARE,
                        power_w=round(command.power_w),
                        soc=item.target.soc,
                        soc_target=item.target.soc_target,
                        no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
                    )
                    await async_execute_steps(self.hass, prepare)
                    self._fleet_prepared.add(axis)
                await async_execute_steps(self.hass, command.steps)
            except Exception as err:  # noqa: BLE001 - surfaced, then everything is handed back
                label = item.battery.name or item.battery.id
                command.error = str(err)
                self._fire_write(
                    "battery",
                    command.action,
                    command.power_w,
                    ok=False,
                    error=str(err),
                    inverter=item.inverter,
                    battery_ids=[item.battery.id],
                )
                decision.error = (
                    f"{decision.error}; {label}: {err}" if decision.error else (f"{label}: {err}")
                )
                _LOGGER.error("Failed to apply %s for %s: %s", command.action, label, err)
                decision.rules.append(
                    f"write to {label} failed; dispatch stopped and held inverters handed back"
                )
                for held in [a for a in self._last_applied if a.startswith(FLEET_AXIS_PREFIX)]:
                    del self._last_applied[held]
                await self._async_restore_fleet("a fleet write failed")
                decision.applied = False
                for other in decision.batteries.values():
                    other.applied = False
                return

            self._fire_write(
                "battery",
                command.action,
                command.power_w,
                ok=True,
                inverter=item.inverter,
                battery_ids=[item.battery.id],
            )
            self._last_applied[axis] = _Command(command.action, command.power_w, now)
            if (guard := self.coordinator.phase_guard) is not None:
                signed_w = {
                    MODE_FORCE_CHARGE: command.power_w,
                    MODE_IDLE: 0.0,
                    MODE_FORCE_DISCHARGE: -command.power_w,
                }.get(command.action)
                guard.note_command(signed_w, dt_util.utcnow(), key=item.battery.id)
            command.applied = True
            decision.applied = True
            _LOGGER.info(
                "Applied %s at %.0f W to %s (%s)",
                command.action,
                command.power_w,
                item.battery.name or item.battery.id,
                command.reason,
            )

    async def _async_restore_fleet(self, reason: str, axes: set[str] | None = None) -> None:
        """Hand the named inverters (default: every one held) back to their own control.

        One that cannot be handed back stays held, to be retried; it never stops
        the others.
        """
        for axis in sorted(self._held):
            if not axis.startswith(FLEET_AXIS_PREFIX) or (axes is not None and axis not in axes):
                continue
            owned = self._fleet_owned.get(axis)
            axis_inverter = axis[len(FLEET_AXIS_PREFIX) :]
            profile = self.coordinator.profiles.get(owned.profile_key) if owned else None
            if owned is None or profile is None:
                _LOGGER.warning("Cannot restore %s (%s): its profile is gone", axis, reason)
                self._forget_fleet_axis(axis)
                continue
            action = self._resolve_restore_action(profile, owned.target)
            if not profile.defines(action):
                self._forget_fleet_axis(axis)
                continue
            try:
                steps = render_action(
                    self.hass,
                    profile,
                    owned.target.options,
                    action,
                    power_w=0,
                    soc=owned.target.soc,
                    soc_target=owned.target.soc_target,
                    no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
                )
                if steps_are_noop(steps):
                    (
                        _LOGGER.debug
                        if profile.control.get("restore_may_be_empty")
                        else _LOGGER.warning
                    )(
                        "Cannot restore %s (%s): no target configured for '%s'",
                        owned.battery_name,
                        reason,
                        action,
                    )
                    self._forget_fleet_axis(axis)
                    continue
                await async_execute_steps(self.hass, steps)
            except Exception as err:  # noqa: BLE001 - never let a shutdown path raise
                _LOGGER.error("Could not restore %s (%s): %s", owned.battery_name, reason, err)
                self._fire_write(
                    "restore", action, 0.0, ok=False, error=str(err), inverter_id=axis_inverter
                )
                continue
            self._fire_write("restore", action, 0.0, ok=True, inverter_id=axis_inverter)
            self._forget_fleet_axis(axis)
            _LOGGER.info("Restored %s: %s", owned.battery_name, reason)

    def _forget_fleet_axis(self, axis: str) -> None:
        self._last_applied.pop(axis, None)
        self._held.discard(axis)
        self._fleet_owned.pop(axis, None)
        self._fleet_prepared.discard(axis)

    # -- profile --------------------------------------------------------------

    def _primary_target(self) -> _Target:
        return _Target(
            options=self.coordinator.config.inverter.options,
            soc=self.coordinator.soc_percent,
            soc_target=self.coordinator.config.battery.soc_target * 100,
        )

    def _action_unusable(
        self,
        profile: Profile,
        action: str,
        power_w: float = 0,
        ceiling_w: float | None = None,
        target: _Target | None = None,
    ) -> bool:
        """Whether the profile cannot do this action right now.

        Either it does not define it, or every step it renders to aims at an
        option the user left unset (an action that makes no call at all).
        Rendered with the power about to be written, so a target templated on
        it is judged on the real command.
        """
        if not profile.defines(action):
            return True
        target = target or self._primary_target()
        try:
            steps = render_action(
                self.hass,
                profile,
                target.options,
                action,
                power_w=power_w,
                ceiling_w=ceiling_w,
                soc=target.soc,
                soc_target=target.soc_target,
                no_discharge_to_grid=self.coordinator.config.battery.no_discharge_to_grid,
            )
        except ProfileError:
            # Not our call: the real render reports it, as an error.
            return False
        return steps_are_noop(steps)

    def _resolve_restore_action(self, profile: Profile, target: _Target | None = None) -> str:
        if profile.defines(ACTION_RESTORE) and (
            profile.control.get("restore_may_be_empty")
            or not self._action_unusable(profile, ACTION_RESTORE, target=target)
        ):
            return ACTION_RESTORE
        return MODE_SELF_CONSUME

    def _resolve_action(
        self,
        profile: Profile,
        action: str,
        power_w: float = 0,
        ceiling_w: float | None = None,
        target: _Target | None = None,
    ) -> str:
        """The action to actually render, when the plan's own choice is unusable.

        The set of actions a profile defines is its capability list
        (const.py): a profile with no ``idle`` is saying its hardware has no
        true standby, not that the executor should refuse a decision the plan
        legitimately produced. The same goes for an action the profile defines
        but whose target the user left unset (an optional script option): it
        would render to no call at all, and "applied" would then be a lie
        while the inverter kept whatever it was last told.

        Falls back to ``self_consume`` in both cases. For ``idle`` that is the
        long-standing substitution. For an unset ``force_charge`` or
        ``force_discharge`` it is the safe one: leaving the previous forced
        mode running (say a charge when the plan now wants a discharge) is the
        wrong outcome, and self-consumption is the inverter's own sensible
        behaviour in both directions. An action the profile does not define at
        all, other than ``idle``, has no substitute (forcing charge instead of
        discharge is the opposite decision) and is returned as is, to fail the
        render. If ``self_consume`` is unusable too, the action is returned as
        is, and the caller reports that nothing was sent.
        """
        if not self._action_unusable(profile, action, power_w, ceiling_w, target):
            return action
        if not profile.defines(action) and action != MODE_IDLE:
            return action
        if action != MODE_SELF_CONSUME and not self._action_unusable(
            profile, MODE_SELF_CONSUME, power_w, ceiling_w, target
        ):
            return MODE_SELF_CONSUME
        return action

    def _inverter_profile(self) -> Profile | None:
        selection = self.coordinator.config.inverter
        if not selection.key:
            return None
        return self.coordinator.profiles.get(selection.key)


__all__ = ["BatteryCommand", "Decision", "Executor"]
