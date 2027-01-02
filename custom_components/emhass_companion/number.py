"""Per-load numeric settings.

These use ``RestoreNumber`` rather than writing back into the config subentry.
Updating a config entry triggers a reload, which is far too heavy for a value
a user nudges from a dashboard; the subentry supplies the initial value and the
entity owns it thereafter.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
import math

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntityDescription,
    NumberMode,
    RestoreNumber,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_LAST_RUN_END,
    ATTR_NEXT_ELIGIBLE_RUN,
    CONF_NOMINAL_POWER_EDITED_AT,
    DOMAIN,
    ISSUE_THERMAL_UNREACHABLE,
)
from .coordinator import EmhassCoordinator
from .deferrable import DeferrableRuntime
from .entity import EmhassEntity, EmhassLoadEntity
from .hot_water_plan import PeriodEnergy, async_setup_period_entities
from .thermal import MAX_THERMAL_TEMPERATURE, MIN_THERMAL_TEMPERATURE

PARALLEL_UPDATES = 0

_INT_NUMBER_KEYS = frozenset({"surplus_priority", "max_startups"})


@dataclass(frozen=True, kw_only=True)
class LoadNumberDescription(NumberEntityDescription):
    """A number backed by one field of a deferrable load's live state."""

    get_fn: Callable[[DeferrableRuntime], float]
    set_fn: Callable[[DeferrableRuntime, float], None]

    step_is_time_step: bool = False
    """Take the step from the configured optimisation timestep instead of
    ``native_step``, for a value EMHASS can only honour in whole timesteps."""

    available_fn: Callable[[DeferrableRuntime], bool] | None = None
    """When this setting is actually consulted. A setting that another setting
    has made irrelevant reports unavailable, so the UI greys it out rather than
    accepting a value that would silently never be read."""

    applies_fn: Callable[[DeferrableRuntime], bool] | None = None
    """Whether this load has the setting at all. Unlike ``available_fn`` --
    which reacts to live state -- this is decided by what the load *is*, fixed
    at creation, so a setting that can never apply is simply not created
    rather than permanently greyed out."""


def _set_nominal_power(load: DeferrableRuntime, value: float) -> None:
    load.nominal_power_w = value


def _set_minimum_power(load: DeferrableRuntime, value: float) -> None:
    load.minimum_power_w = value


def _set_overhead_power(load: DeferrableRuntime, value: float) -> None:
    load.overhead_power_w = value


def _set_run_within(load: DeferrableRuntime, value: float) -> None:
    load.run_within_hours = value


def _set_minimum_hours_between_runs(load: DeferrableRuntime, value: float) -> None:
    load.minimum_hours_between_runs = value


def _set_operating_hours(load: DeferrableRuntime, value: float) -> None:
    load.operating_hours = value


def _set_energy_needed(load: DeferrableRuntime, value: float) -> None:
    load.energy_needed_kwh = value


def _set_surplus_headroom(load: DeferrableRuntime, value: float) -> None:
    load.surplus_headroom_w = value


def _set_surplus_priority(load: DeferrableRuntime, value: float) -> None:
    load.surplus_priority = int(value)


def _set_startup_penalty(load: DeferrableRuntime, value: float) -> None:
    load.startup_penalty = value


def _set_power_change_cost(load: DeferrableRuntime, value: float) -> None:
    load.power_change_cost = value


def _set_later_slot_penalty(load: DeferrableRuntime, value: float) -> None:
    load.later_slot_penalty = max(0.0, value)


def _set_max_startups(load: DeferrableRuntime, value: float) -> None:
    load.max_startups = int(value)


def _set_minimum_on_time(load: DeferrableRuntime, value: float) -> None:
    load.minimum_on_time_minutes = value


def _set_minimum_off_time(load: DeferrableRuntime, value: float) -> None:
    load.minimum_off_time_minutes = value


def _set_idle_power(load: DeferrableRuntime, value: float) -> None:
    load.idle_power_w = value


def _set_idle_time(load: DeferrableRuntime, value: float) -> None:
    load.idle_minutes = value


def _has_meter(load: DeferrableRuntime) -> bool:
    """Whether completion detection has anything to detect with.

    Without a power sensor the load's running source is the control entity,
    which reads as on because the integration just switched it on -- there is
    no reading that could ever say "finished", so the settings that would tune
    one are not created at all.
    """
    return not load.is_thermal and load.metered


def _set_comfort_temperature(load: DeferrableRuntime, value: float) -> None:
    load.comfort_temperature = value


def _set_setback_temperature(load: DeferrableRuntime, value: float) -> None:
    load.setback_temperature = value


def _set_max_temperature(load: DeferrableRuntime, value: float) -> None:
    load.max_temperature = value


def _set_heating_rate(load: DeferrableRuntime, value: float) -> None:
    load.heating_rate = value


def _set_cooling_constant(load: DeferrableRuntime, value: float) -> None:
    load.cooling_constant = value


def _set_thermal_inertia(load: DeferrableRuntime, value: float) -> None:
    load.thermal_inertia = value


def _set_standby_loss(load: DeferrableRuntime, value: float) -> None:
    load.standby_loss_w = value


def _set_heater_cop(load: DeferrableRuntime, value: float) -> None:
    load.heater_cop = value


def _set_comfort_penalty(load: DeferrableRuntime, value: float) -> None:
    load.comfort_penalty = value


def _is_water_tank(load: DeferrableRuntime) -> bool:
    return load.is_water_tank


def _is_room(load: DeferrableRuntime) -> bool:
    return load.is_measured_room


def _is_standard(load: DeferrableRuntime) -> bool:
    return not load.is_thermal


def _is_thermal(load: DeferrableRuntime) -> bool:
    return load.is_thermal


LOAD_NUMBERS: tuple[LoadNumberDescription, ...] = (
    LoadNumberDescription(
        key="nominal_power",
        translation_key="nominal_power",
        device_class=NumberDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        # A step of 10 counts from the minimum, so a minimum of 1 would put the
        # whole scale on 1, 11, 21 ... and reject a round 2000 W. Start at one
        # step instead, which keeps the "must draw something" guard.
        native_min_value=10,
        native_max_value=100000,
        native_step=10,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.nominal_power_w,
        set_fn=_set_nominal_power,
        applies_fn=_is_thermal,
    ),
    LoadNumberDescription(
        key="minimum_power",
        translation_key="minimum_power",
        device_class=NumberDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=100000,
        native_step=10,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.minimum_power_w,
        set_fn=_set_minimum_power,
        # Only bites for a load that may modulate; a semi-continuous load is
        # either off or at its nominal power, and the floor is never read.
        available_fn=lambda load: not load.semi_continuous,
    ),
    LoadNumberDescription(
        key="overhead_power",
        translation_key="overhead_power",
        device_class=NumberDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=100000,
        native_step=10,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.overhead_power_w,
        set_fn=_set_overhead_power,
        applies_fn=_is_standard,
        available_fn=lambda load: (
            not load.semi_continuous and not load.single_constant and not load.is_sequence
        ),
    ),
    LoadNumberDescription(
        key="run_within",
        translation_key="run_within",
        native_unit_of_measurement=UnitOfTime.HOURS,
        native_min_value=0,
        native_max_value=48,
        native_step=0.25,
        step_is_time_step=True,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.run_within_hours,
        set_fn=_set_run_within,
        # A duration needs an instant to count from, and only a request
        # provides one. On a daily load "within 4 h" of a fixed opening is just
        # a narrower window, which Latest finish already says.
        available_fn=lambda load: load.on_demand,
        applies_fn=_is_standard,
    ),
    LoadNumberDescription(
        key="minimum_hours_between_runs",
        translation_key="minimum_hours_between_runs",
        native_unit_of_measurement=UnitOfTime.HOURS,
        native_min_value=0,
        native_max_value=2160,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.minimum_hours_between_runs,
        set_fn=_set_minimum_hours_between_runs,
        # A surplus load runs whenever the sun allows; it has no daily demand to
        # space out.
        available_fn=lambda load: not load.on_surplus,
        applies_fn=_is_standard,
    ),
    LoadNumberDescription(
        key="operating_hours",
        translation_key="operating_hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        native_min_value=0,
        native_max_value=24,
        native_step=0.25,
        step_is_time_step=True,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.operating_hours,
        set_fn=_set_operating_hours,
        # A thermal load has no run-time target: EMHASS derives its running
        # from the comfort band instead, and ignores operating hours entirely.
        applies_fn=_is_standard,
        # Nor does a surplus load. Its hours are whatever the exported power in
        # the last plan can feed, recomputed every run -- a number typed here
        # would simply never be read.
        available_fn=lambda load: not load.on_surplus,
    ),
    LoadNumberDescription(
        key="energy_needed",
        translation_key="energy_needed",
        device_class=NumberDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        native_min_value=0,
        native_max_value=500,
        native_step=0.5,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.energy_needed_kwh,
        set_fn=_set_energy_needed,
        applies_fn=_is_standard,
        # The one cap a surplus load takes: "put this much in and stop". Zero
        # means no cap, and the load runs on whatever is spare until its
        # request is turned off -- which is the pool's case, and the default.
        available_fn=lambda load: load.on_surplus,
    ),
    LoadNumberDescription(
        key="surplus_headroom",
        translation_key="surplus_headroom",
        device_class=NumberDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=10000,
        native_step=50,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.surplus_headroom_w,
        set_fn=_set_surplus_headroom,
        applies_fn=_is_standard,
        available_fn=lambda load: load.on_surplus,
    ),
    LoadNumberDescription(
        key="surplus_priority",
        translation_key="surplus_priority",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: float(load.surplus_priority),
        set_fn=_set_surplus_priority,
        applies_fn=_is_standard,
        available_fn=lambda load: load.on_surplus,
    ),
    LoadNumberDescription(
        key="comfort_temperature",
        translation_key="comfort_temperature",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=MIN_THERMAL_TEMPERATURE,
        native_max_value=MAX_THERMAL_TEMPERATURE,
        native_step=0.1,
        mode=NumberMode.BOX,
        get_fn=lambda load: load.comfort_temperature,
        set_fn=_set_comfort_temperature,
        applies_fn=_is_thermal,
    ),
    LoadNumberDescription(
        key="setback_temperature",
        translation_key="setback_temperature",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=MIN_THERMAL_TEMPERATURE,
        native_max_value=MAX_THERMAL_TEMPERATURE,
        native_step=0.1,
        mode=NumberMode.BOX,
        get_fn=lambda load: load.setback_temperature,
        set_fn=_set_setback_temperature,
        applies_fn=_is_thermal,
    ),
    LoadNumberDescription(
        key="max_temperature",
        translation_key="max_temperature",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=MIN_THERMAL_TEMPERATURE,
        native_max_value=MAX_THERMAL_TEMPERATURE,
        native_step=0.1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.max_temperature,
        set_fn=_set_max_temperature,
        applies_fn=_is_thermal,
    ),
    LoadNumberDescription(
        key="heating_rate",
        translation_key="heating_rate",
        native_unit_of_measurement="°C/h",
        native_min_value=0.01,
        native_max_value=20,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.heating_rate,
        set_fn=_set_heating_rate,
        applies_fn=_is_room,
    ),
    LoadNumberDescription(
        key="cooling_constant",
        translation_key="cooling_constant",
        native_min_value=0,
        native_max_value=2,
        native_step=0.001,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.cooling_constant,
        set_fn=_set_cooling_constant,
        applies_fn=_is_room,
    ),
    LoadNumberDescription(
        key="thermal_inertia",
        translation_key="thermal_inertia",
        native_unit_of_measurement=UnitOfTime.HOURS,
        native_min_value=0,
        native_max_value=6,
        native_step=0.25,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.thermal_inertia,
        set_fn=_set_thermal_inertia,
        applies_fn=_is_room,
    ),
    LoadNumberDescription(
        key="standby_loss",
        translation_key="standby_loss",
        device_class=NumberDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=1000,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.standby_loss_w,
        set_fn=_set_standby_loss,
        applies_fn=_is_water_tank,
    ),
    LoadNumberDescription(
        key="heater_cop",
        translation_key="heater_cop",
        native_min_value=0.1,
        native_max_value=10,
        native_step=0.05,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.heater_cop,
        set_fn=_set_heater_cop,
        applies_fn=_is_water_tank,
    ),
    LoadNumberDescription(
        key="comfort_penalty",
        translation_key="comfort_penalty",
        native_min_value=0,
        native_max_value=1000,
        native_step=0.1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.comfort_penalty,
        set_fn=_set_comfort_penalty,
        applies_fn=_is_water_tank,
    ),
    LoadNumberDescription(
        key="startup_penalty",
        translation_key="startup_penalty",
        native_min_value=0,
        native_max_value=100,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.startup_penalty,
        set_fn=_set_startup_penalty,
    ),
    LoadNumberDescription(
        key="power_change_cost",
        translation_key="power_change_cost",
        native_min_value=0,
        native_max_value=100,
        native_step=0.01,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.power_change_cost,
        set_fn=_set_power_change_cost,
        applies_fn=lambda load: _is_standard(load) or _is_room(load),
        available_fn=lambda load: (
            not load.semi_continuous and not load.single_constant and not load.is_sequence
        ),
    ),
    LoadNumberDescription(
        key="later_slot_penalty",
        translation_key="later_slot_penalty",
        native_min_value=0,
        native_max_value=10,
        native_step=0.001,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.later_slot_penalty,
        set_fn=_set_later_slot_penalty,
        applies_fn=_is_standard,
        available_fn=lambda load: load.on_demand,
    ),
    LoadNumberDescription(
        key="max_startups",
        translation_key="max_startups",
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: float(load.max_startups),
        set_fn=_set_max_startups,
    ),
    LoadNumberDescription(
        key="minimum_on_time",
        translation_key="minimum_on_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=0,
        native_max_value=240,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.minimum_on_time_minutes,
        set_fn=_set_minimum_on_time,
    ),
    LoadNumberDescription(
        key="minimum_off_time",
        translation_key="minimum_off_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=0,
        native_max_value=240,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.minimum_off_time_minutes,
        set_fn=_set_minimum_off_time,
    ),
    LoadNumberDescription(
        key="idle_power",
        translation_key="idle_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=1000,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.idle_power_w,
        set_fn=_set_idle_power,
        applies_fn=_has_meter,
        # Only an on-demand run ends by being finished. A daily load is judged
        # on the work its meter saw, and a surplus load is idle whenever a
        # cloud passes, which proves nothing about the car being charged.
        available_fn=lambda load: load.on_demand,
    ),
    LoadNumberDescription(
        key="idle_time",
        translation_key="idle_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=0,
        native_max_value=240,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        get_fn=lambda load: load.idle_minutes,
        set_fn=_set_idle_time,
        applies_fn=_has_meter,
        available_fn=lambda load: load.on_demand,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator: EmhassCoordinator = entry.runtime_data.coordinator
    async_setup_period_entities(entry, async_add_entities, PeriodEnergy)
    entities: list[EmhassEntity] = [SurplusThresholdNumber(coordinator), MixBetaNumber(coordinator)]
    if entry.runtime_data.peak_tracker is not None:
        # Same gate as sensor.PeriodPeakSensor/PeakHeadroomSensor: a demand
        # charge is configured and has a meter to track it, so the fallback
        # ceiling this entity supplies means something.
        entities.append(PeakTargetNumber(coordinator))
    async_add_entities(entities)
    for load in entry.runtime_data.loads.all():
        async_add_entities(
            (
                LoadNumber(coordinator, load, description)
                for description in LOAD_NUMBERS
                if description.applies_fn is None or description.applies_fn(load)
            ),
            config_subentry_id=load.subentry_id,
        )


class SurplusThresholdNumber(EmhassEntity, RestoreNumber):
    """What the hub's surplus sensors count as a surplus window.

    Reporting only. No load budgets against this: a load's own threshold is its
    power plus its own headroom, because "is there enough spare sun for the
    pool" and "...for the car" are different questions. This one exists so the
    surplus window shown on a dashboard, and triggered on by automations that
    care about the household rather than one appliance, is a number the user
    picked rather than one baked in.
    """

    _attr_translation_key = "surplus_threshold"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_native_min_value = 0
    _attr_native_max_value = 20000
    _attr_native_step = 50
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "surplus_threshold")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) is not None and (
            last.native_value is not None
        ):
            self.coordinator.surplus_threshold_w = last.native_value

    @property
    def native_value(self) -> float:
        return round(self.coordinator.surplus_threshold_w)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.surplus_threshold_w = value
        self.async_write_ha_state()
        # The surplus sensors read this off the coordinator, and nothing else
        # is going to tell them it moved.
        self.coordinator.async_update_listeners()


class MixBetaNumber(EmhassEntity, RestoreNumber):
    """How much an MPC run trusts the live PV/load reading over the forecast.

    One slider rather than an independent alpha/beta pair: the two always sum
    to 1 in practice (see payload.build_payload, models.Series.blend_at), and
    a pair invites confusing combinations like 0.3/0.3 that don't mean what
    they look like. 0 is pure forecast, 1 is pure live reading, 0.5 is
    EMHASS's own default split for the same correction -- also sent as
    alpha/beta on every MPC run, since EMHASS applies its own version of this
    correction to the load forecast automatically and would otherwise use
    that hard-coded default regardless of this slider.
    """

    _attr_translation_key = "mix_beta"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 1
    _attr_native_step = 0.05
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "mix_beta")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) is not None and (
            last.native_value is not None
        ):
            self.coordinator.mix_beta = last.native_value

    @property
    def native_value(self) -> float:
        return self.coordinator.mix_beta

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.mix_beta = value
        self.async_write_ha_state()


class PeakTargetNumber(EmhassEntity, RestoreNumber):
    """The v0.18.0 fallback ceiling for a windowed demand charge.

    Only added when a network profile's demand charge has a peak tracker
    behind it (same gate as sensor.PeriodPeakSensor) -- there is nothing to
    hold anything under otherwise. Seeded from the tracker's current period
    aggregate the first time this entity is added ("hold what has already
    been paid for"), adjustable thereafter. A worse answer than the priced
    peak, and it stays inert once this backend can be trusted with the window
    mask -- ``payload.build_payload`` only reaches for it when
    ``coordinator.demand_charge_pricing`` says the peak cannot be safely
    priced right now. See docs/network_tariffs_plan.md, "Version gating".
    """

    _attr_translation_key = "peak_target"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_native_min_value = 0
    _attr_native_max_value = 50
    _attr_native_step = 0.1
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "peak_target")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) is not None and (
            last.native_value is not None
        ):
            self.coordinator.peak_target_kw = last.native_value
        elif self.coordinator.peak_tracker is not None:
            self.coordinator.peak_target_kw = self.coordinator.peak_tracker.current_aggregate_kw

    @property
    def native_value(self) -> float | None:
        return self.coordinator.peak_target_kw

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.peak_target_kw = value
        self.async_write_ha_state()


class LoadNumber(EmhassLoadEntity, RestoreNumber):
    """One numeric setting of one deferrable load."""

    entity_description: LoadNumberDescription

    def __init__(
        self,
        coordinator: EmhassCoordinator,
        load: DeferrableRuntime,
        description: LoadNumberDescription,
    ) -> None:
        super().__init__(coordinator, load, description.key)
        if load.is_water_tank and description.key in ("comfort_temperature", "setback_temperature"):
            description = replace(
                description,
                translation_key={
                    "comfort_temperature": "tank_required_temperature",
                    "setback_temperature": "tank_standby_temperature",
                }[description.key],
            )
        self.entity_description = description
        if description.step_is_time_step:
            # EMHASS can only run a load for a whole number of timesteps, so
            # the arrows should land on values it can actually honour. The
            # payload quantises regardless (payload.operating_timesteps) --
            # this is about not inviting a value that has to be adjusted.
            self._attr_native_step = coordinator.config.time_step_minutes / 60

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # RestoreNumber, not RestoreEntity: the latter restores the formatted
        # state string rather than the native value.
        if (
            (last := await self.async_get_last_number_data()) is not None
            and last.native_value is not None
            and not (
                self.entity_description.key == "nominal_power"
                and await self._power_edited_since_last_state()
            )
        ):
            self.entity_description.set_fn(self.load, last.native_value)
        if self.entity_description.key == "minimum_hours_between_runs" and (
            last_state := await self.async_get_last_state()
        ):
            raw = last_state.attributes.get(ATTR_LAST_RUN_END)
            if raw and (parsed := dt_util.parse_datetime(str(raw))):
                self.load.confirm_run(parsed)

    @property
    def extra_state_attributes(self) -> dict[str, str | None] | None:
        # Carried here so the delay clock survives a restart; no daily load has
        # a Requested switch to hold it.
        if self.entity_description.key != "minimum_hours_between_runs":
            return None
        end = self.load.last_run_end
        hours = self.load.minimum_hours_between_runs
        # None until a run is confirmed: that is what starts the clock.
        eligible = end + timedelta(hours=hours) if end and hours > 0 else None
        return {
            ATTR_LAST_RUN_END: end.isoformat() if end else None,
            ATTR_NEXT_ELIGIBLE_RUN: eligible.isoformat() if eligible else None,
        }

    async def _power_edited_since_last_state(self) -> bool:
        """Whether reconfigure changed Power after this entity's last state.

        The subentry seeded the runtime with the edited value; restoring the
        older state would silently undo it.
        """
        entry = self.coordinator.config_entry
        subentry = entry.subentries.get(self.load.subentry_id) if entry else None
        edited_at = subentry.data.get(CONF_NOMINAL_POWER_EDITED_AT) if subentry else None
        if not edited_at:
            return False
        edited = dt_util.parse_datetime(str(edited_at))
        last_state = await self.async_get_last_state()
        if edited is None:
            return False
        return last_state is None or last_state.last_updated < edited

    @property
    def available(self) -> bool:
        if self.load.is_sequence and self.entity_description.key in {
            "minimum_power",
            "max_startups",
            "minimum_on_time",
            "minimum_off_time",
        }:
            return False
        # Settles on the first coordinator update after a restart: the fields
        # this reads are restored by *other* entities, which may not have been
        # added yet when this one first reports.
        if (available_fn := self.entity_description.available_fn) is None:
            return super().available
        return super().available and available_fn(self.load)

    @property
    def native_value(self) -> float:
        value = self.entity_description.get_fn(self.load)
        # A whole-number step can only land on whole numbers, so report an int.
        # `number` has no display-precision option; the state string *is* the
        # precision, and a float state stringifies as "1600.0", which the box
        # control renders through the locale ("1600,0" in Swedish).
        # (native_step, not step: the latter reaches for the unit, which is not
        # resolvable until the entity has been added to its platform.)
        step = self.native_step
        if step is not None and float(step).is_integer():
            return round(value)
        return value

    async def async_set_native_value(self, value: float) -> None:
        if self.load.is_sequence and self.entity_description.key == "operating_hours":
            from .deferrable import expand_power

            expand_power(self.load.power_values, value, self.coordinator.config.time_step_minutes)
        band_fields = ("setback_temperature", "comfort_temperature", "max_temperature")
        if (
            self.load.is_water_tank or self.load.is_heat_pump_room
        ) and self.entity_description.key in band_fields:
            setback, comfort, maximum = (
                value if key == self.entity_description.key else getattr(self.load, key)
                for key in band_fields
            )
            if not setback <= comfort <= maximum:
                raise ServiceValidationError(
                    "Water tank temperatures must satisfy lowest standby <= required hot water <= maximum"
                    if self.load.is_water_tank
                    else "Temperatures must satisfy setback <= comfort <= maximum"
                )
        current = self.entity_description.get_fn(self.load)
        if self.entity_description.key in _INT_NUMBER_KEYS:
            unchanged = int(value) == current
        else:
            unchanged = math.isclose(value, current, rel_tol=1e-9, abs_tol=1e-9)
        if unchanged:
            if self.load.is_measured_room:
                self._check_thermal_reachability()
            return
        self.entity_description.set_fn(self.load, value)
        self.load.invalidate_battery_lockout()
        self.load.notify()
        if self.load.enabled:
            await self.coordinator.async_request_settings_refresh()
        if self.load.is_measured_room:
            self._check_thermal_reachability()

    def _check_thermal_reachability(self) -> None:
        """Repair-issue warning if this load's own rates can't meet its schedule.

        Runs on every tuning change to a thermal load, since heating_rate,
        cooling_constant, the comfort/setback temperatures, and the comfort
        window are exactly the values that decide the answer. See
        ``ThermalConfig.first_unreachable_step`` for what this does and does
        not catch -- it is a cheap local hint, not a replacement for actually
        running the optimisation.
        """
        issue_id = f"{ISSUE_THERMAL_UNREACHABLE}_{self.load.subentry_id}"
        current = self.coordinator.loads.room_temperature(self.load)
        if current is None:
            # No sensor, or it is unavailable: nothing to replay from, and
            # deferrable.room_temperature already warned about this on its
            # own account.
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        thermal = self.coordinator.effective_thermal_config(self.load, current)
        result = (
            thermal.first_unreachable_step(
                current,
                dt_util.utcnow(),
                timedelta(minutes=self.coordinator.config.time_step_minutes),
                self.coordinator.config.horizon_steps,
            )
            if thermal is not None
            else None
        )

        if result is None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        moment, required, achievable = result
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_THERMAL_UNREACHABLE,
            translation_placeholders={
                "name": self.load.name,
                "heating_rate": f"{self.load.heating_rate:g}",
                "current": f"{current:.1f}",
                "required": f"{required:.1f}",
                "achievable": f"{achievable:.1f}",
                "time": dt_util.as_local(moment).strftime("%H:%M"),
            },
        )
