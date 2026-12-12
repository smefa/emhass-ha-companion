"""Binary sensors describing plan health."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import snow_cover
from .const import (
    LOAD_MODE_AUTO,
    LOAD_MODE_FORCE_ON,
    MODE_FORCE_CHARGE,
    MODE_FORCE_DISCHARGE,
    PHASE_GUARD_ACTIVE_KEY,
    SNOW_COVER_KEY,
)
from .coordinator import EmhassCoordinator
from .deferrable import DeferrableRuntime, resolve_should_run
from .entity import EmhassEntity, EmhassLoadEntity
from .load_availability import commanded_power, live_ceiling

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator: EmhassCoordinator = entry.runtime_data.coordinator
    async_add_entities(
        [
            EmhassPlanStaleBinarySensor(coordinator),
            SourcesBlindBinarySensor(coordinator),
            SolarSurplusBinarySensor(coordinator),
            SnowCoverBinarySensor(coordinator),
        ]
    )
    if coordinator.phase_guard is not None:
        async_add_entities([PhaseGuardActiveBinarySensor(coordinator)])

    for load in entry.runtime_data.loads.all():
        async_add_entities(
            [
                LoadShouldRunBinarySensor(coordinator, load),
                LoadRunningBinarySensor(coordinator, load),
            ],
            config_subentry_id=load.subentry_id,
        )


class EmhassPlanStaleBinarySensor(EmhassEntity, BinarySensorEntity):
    """Whether the current plan is too old to be acted on.

    This is what an executor gates on: a plan that has stopped being refreshed
    describes a world that no longer exists, and following it is worse than
    falling back to a safe default.
    """

    _attr_translation_key = "plan_stale"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "plan_stale")

    @property
    def is_on(self) -> bool:
        return self.coordinator.plan_is_stale

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        last_success = self.coordinator.data.last_success if self.coordinator.data else None
        return {
            "last_successful_run": (
                dt_util.as_local(last_success).isoformat() if last_success else None
            ),
            "stale_after": str(self.coordinator.config.stale_after),
        }


class SourcesBlindBinarySensor(EmhassEntity, BinarySensorEntity):
    """Whether any entity this integration reads from has stopped reporting.

    The companion-side answer to "why has it been doing nothing all afternoon".
    Every individual read already falls back on its own so that one dead sensor
    cannot take the optimisation down (see health.py), which is right, and
    which is exactly why the failure is otherwise invisible.

    On for *any* blind source, not just the ones that stand control down: a
    dead price sensor does not make the inverter unsafe, but it is still the
    reason tomorrow's plan is wrong, and an automation or a template wanting
    only the severe case can read ``blind_critical_entities``.
    """

    _attr_translation_key = "sources_blind"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "sources_blind")

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.health.blind)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.coordinator.health.report


class SnowCoverBinarySensor(EmhassEntity, BinarySensorEntity):
    """Whether the PV forecast is being scaled down for snow on the panels.

    On for ``covered`` and ``suspected`` alike: both multiply the forecast.
    The state attribute tells them apart (see snow_cover.py).
    """

    _attr_translation_key = SNOW_COVER_KEY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, SNOW_COVER_KEY)

    @property
    def is_on(self) -> bool:
        return self.coordinator.snow_cover.active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        cover = self.coordinator.snow_cover
        return {
            "state": cover.state,
            "ratio": None if cover.ratio is None else round(cover.ratio, 3),
            "factor": round(snow_cover.factor(cover), 3),
            "since": dt_util.as_local(cover.since).isoformat() if cover.since else None,
            "source": cover.source,
        }


class PhaseGuardActiveBinarySensor(EmhassEntity, BinarySensorEntity):
    """Whether the executor is holding the battery's charge below the plan.

    On whenever the latest decision was cut to keep the main fuse's worst
    phase inside its limit -- in dry-run too, so it can be watched before
    control is handed over. Rides the executor's own notification for the
    same reason the battery action sensor does: the coordinator's fires
    before the decision it would be describing exists.
    """

    _attr_translation_key = PHASE_GUARD_ACTIVE_KEY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, PHASE_GUARD_ACTIVE_KEY)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        executor = self.coordinator.config_entry.runtime_data.executor
        self.async_on_remove(executor.add_listener(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        decision = self.coordinator.config_entry.runtime_data.executor.last_decision
        return decision is not None and decision.phase_cut_w > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        decision = self.coordinator.config_entry.runtime_data.executor.last_decision
        if decision is None:
            return {}
        charging = decision.action == MODE_FORCE_CHARGE
        return {
            "planned_charge_w": round(decision.planned_charge_w),
            # What the guard lets the battery charge with: zero for a hold or a
            # discharge, which is reported on its own so the direction is clear.
            "allowed_charge_w": (
                (round(decision.power_w) if charging else 0) if decision.planned_charge_w else None
            ),
            "discharge_w": round(decision.power_w)
            if decision.planned_charge_w and decision.action == MODE_FORCE_DISCHARGE
            else 0,
            "cut_w": round(decision.phase_cut_w),
        }


class SolarSurplusBinarySensor(EmhassEntity, BinarySensorEntity):
    """Whether the plan expects spare solar right now.

    The household-level answer, against the hub's reporting threshold -- not
    the per-load one. A load's own question is "is there enough for *me*", and
    that is its ``should_run``, which comes from the optimiser rather than from
    here.
    """

    _attr_translation_key = "solar_surplus"

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "solar_surplus")

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.surplus_series().value_at(dt_util.utcnow())
        if value is None:
            # No plan, or one that does not reach now. "We do not know" and
            # "there is definitely no spare sun" lead to different automations.
            return None
        return value >= self.coordinator.surplus_threshold_w

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "surplus_w": self.coordinator.surplus_series().value_at(dt_util.utcnow()),
            "threshold": self.coordinator.surplus_threshold_w,
        }


class LoadShouldRunBinarySensor(EmhassLoadEntity, BinarySensorEntity):
    """Whether this load should be running right now.

    This is the entity to automate against. It combines the plan's answer with
    any manual override, and reports unknown rather than off when there is no
    usable plan -- "we do not know" and "definitely do not run" are different
    instructions, and conflating them silently keeps a load off.

    A load that was deliberately left out of the optimisation is the third
    case, and it is a definite *off*: the plan is perfectly good, this load
    simply is not in it, because it is disabled or is an on-demand load
    nobody has asked for. Reporting that as unknown leaves an automation
    unable to tell "I turned this off" from "the integration is broken", and
    leaves the load permanently unknown for as long as it stays off.
    """

    _attr_translation_key = "should_run"

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "should_run")

    @property
    def is_on(self) -> bool | None:
        if self.load.is_water_tank and self.coordinator.water_tank_error(self.load) is not None:
            return None
        if live_ceiling(self.hass, self.load) <= 0:
            return False
        if self.load.mode != LOAD_MODE_AUTO:
            return resolve_should_run(self.load.mode, False)
        if self.load.enabled and (
            self.load.sequence_cycle_active or self.load.sequence_start_pending
        ):
            return True
        if self.load.is_sequence and not self.load.sequence_owes(dt_util.utcnow()):
            return False
        if not self.load.enabled or not self.load.participates:
            return False
        if (scheduled := self._scheduled_power()) is None:
            return None
        return resolve_should_run(self.load.mode, self._plan_runs(scheduled))

    def _plan_runs(self, scheduled: float) -> bool:
        """Whether the plan's power for now is one the executor would act on."""
        if not self.load.plan_runs_at(scheduled):
            return False
        # A planned power under the power control's lowest setting runs nothing.
        return (
            not self.load.power_control_entity
            or commanded_power(self.hass, self.load, scheduled) > 0
        )

    @property
    def _reason(self) -> str:
        """Why the state is what it is -- the question this sensor provokes."""
        if (
            self.load.is_water_tank
            and (error := self.coordinator.water_tank_error(self.load)) is not None
        ):
            return error
        if live_ceiling(self.hass, self.load) <= 0:
            return "outside allowed times or power limit unavailable"
        if self.load.mode != LOAD_MODE_AUTO:
            return self.load.mode
        if not self.load.enabled:
            return "disabled"
        if not self.load.participates:
            return "not requested"
        if self.load.in_recurrence_delay(dt_util.utcnow()):
            return "waiting between runs"
        data = self.coordinator.data
        if not data or data.plan is None:
            return "no plan yet"
        if self.coordinator.plan_is_stale:
            return "plan is out of date"
        if self.coordinator.plan_is_degraded:
            return "plan is a fallback solve"
        if self.plan_index is None:
            return "not in the last optimisation"
        if (scheduled := self._scheduled_power()) is None:
            return "plan does not cover now"
        if self.load.plan_runs_at(scheduled) and not self._plan_runs(scheduled):
            return "planned power is below the power control's lowest setting"
        return "following the plan"

    def _scheduled_power(self) -> float | None:
        data = self.coordinator.data
        if (
            not data
            or data.plan is None
            or self.coordinator.plan_is_stale
            or self.coordinator.plan_is_degraded
        ):
            return None
        if (index := self.plan_index) is None:
            return None
        row = data.plan.row_at(dt_util.utcnow())
        if row is None or index >= len(row.deferrables):
            return None
        return row.deferrables[index]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            **(
                {
                    "power_sequence": list(self.load.power_sequence),
                    "sequence_step": min(
                        len(self.load.sequence_cycle.values),
                        self.load.sequence_cycle.elapsed(
                            dt_util.utcnow(), self.coordinator.config.time_step_minutes
                        )
                        + 1,
                    )
                    if self.load.sequence_cycle
                    else None,
                    "sequence_steps": len(self.load.sequence_cycle.values)
                    if self.load.sequence_cycle
                    else None,
                    "last_completed_day": self.load.last_completed_day.isoformat()
                    if self.load.last_completed_day
                    else None,
                    # Whether today's daily cycle is done, by the load's own
                    # window day: an overnight cycle counts for the evening it
                    # started, which the card cannot work out from a date.
                    "sequence_done": self.load.last_completed_day is not None
                    and self.load.last_completed_day == self.load.sequence_day(dt_util.utcnow()),
                }
                if self.load.is_sequence or self.load.sequence_cycle_active
                else {}
            ),
            "mode": self.load.mode,
            "run_now_active": self.load.enabled
            and (
                self.load.mode == LOAD_MODE_FORCE_ON
                or self.load.sequence_start_pending
                or (
                    self.load.sequence_cycle is not None
                    and self.load.sequence_cycle.source == "run_now"
                )
            ),
            "availability_schedule": self.load.availability_schedule,
            "power_limit_w": live_ceiling(self.hass, self.load),
            "scheduled_power": self._scheduled_power(),
            "currently_running": self.load.is_running,
            "reason": self._reason,
            "emhass_deferrable": self.deferrable_number,
        }


class LoadRunningBinarySensor(EmhassLoadEntity, BinarySensorEntity):
    """Whether this load is observed to be running right now.

    The counterpart to ``should_run``: what the load is actually doing, rather
    than what the plan wants. This is the state fed back to EMHASS as
    ``def_current_state``, and the runtime it accumulates becomes
    ``def_current_operating_timesteps`` -- EMHASS itself remembers nothing
    between runs, so without this it would happily re-schedule a wash cycle
    that finished an hour ago.

    Reports off, not unknown, when there is nothing to observe: "we have no
    way of knowing" and "not running" lead to the same request here, and an
    unknown state would only make the sensor useless in a template.
    """

    _attr_translation_key = "running"

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "running")

    @property
    def is_on(self) -> bool:
        return self.load.is_running

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        elapsed = self.load.elapsed_today(dt_util.utcnow())
        return {
            "running_source": self.load.running_source,
            "runtime_today": str(elapsed).split(".")[0],
            "completed_timesteps": self.load.completed_timesteps(
                dt_util.utcnow(), self.coordinator.config.time_step_minutes
            ),
        }
