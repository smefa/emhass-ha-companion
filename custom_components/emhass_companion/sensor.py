"""Sensors exposing the current plan."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import math
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import battery_reserve
from .configuration import EmhassConfig
from .const import (
    ACTION_MIXED,
    BATTERY_ACTIONS,
    BATTERY_RESERVE_KEY,
    DEMAND_CHARGE_RATE_KEY,
    NET_HOUSE_LOAD_KEY,
    NETWORK_STATUS_ACTIVE,
    NETWORK_STATUS_NOT_CONFIGURED,
    NETWORK_STATUS_NOT_PRICED,
    NETWORK_STATUS_PEAK_TRACKING_OFF,
    NETWORK_STATUS_PROFILE_ERROR,
    NETWORK_TARIFF_BAND_KEY,
    NETWORK_TARIFF_STATUS_KEY,
    PEAK_HEADROOM_KEY,
    PERIOD_PEAK_KEY,
    PHASE_HEADROOM_KEY,
    SAVINGS_FORECAST_HOURS,
    SAVINGS_KEY_BATTERY_TODAY,
    SAVINGS_KEY_COST_TODAY,
    SAVINGS_KEY_FORECAST_COST,
    SAVINGS_KEY_FORECAST_SAVINGS,
    SAVINGS_KEY_SAVINGS_TODAY,
    SAVINGS_KEY_SOLAR_TODAY,
)
from .coordinator import DemandChargePricing, EmhassCoordinator, EmhassData, plan_soc_ahead
from .deferrable import DeferrableRuntime, state_to_watts
from .entity import EmhassEntity, EmhassLoadEntity
from .fleet import Battery, Inverter, build_topology_from_entry
from .fleet_plan import OPPOSING_FLOW_TOLERANCE_W
from .metering import SavingsTracker
from .models import FleetRow, Point, Series
from .naming import (
    emhass_series_payload,
    standard_names_enabled,
    standard_series_attribute,
)
from .network_calendar import HolidayCache, NetworkCalendar
from .peaks import PeakTracker
from .phase_guard import PhaseGuard
from .savings import Forecast, Ledger
from .smoothing import TimeWeightedAverage
from .surplus import current_block, total_energy_wh, window_of

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class EmhassSensorDescription(SensorEntityDescription):
    """Describes a sensor derived from the plan."""

    value_fn: Callable[[EmhassData, datetime], Any]
    series_fn: Callable[[EmhassData], Series] | None = None
    attrs_fn: Callable[[EmhassData], dict[str, Any]] | None = None
    # Attributes read off the configuration rather than the plan: which of the
    # user's own sensors measures what this one plans. The dashboard cards draw
    # the two against each other and cannot see config entry options at all --
    # they discover this integration's entities and read their attributes -- so
    # the planned sensor is where the pointer to its measured counterpart
    # belongs. See CONF_BATTERY_POWER_ENTITY.
    measured_fn: Callable[[EmhassConfig], dict[str, Any]] | None = None


def _plan_value(attribute: str) -> Callable[[EmhassData, datetime], Any]:
    def _value(data: EmhassData, now: datetime) -> Any:
        if data.plan is None or (row := data.plan.row_at(now)) is None:
            return None
        return getattr(row, attribute)

    return _value


def _plan_series(attribute: str) -> Callable[[EmhassData], Series]:
    def _series(data: EmhassData) -> Series:
        return data.plan.series(attribute) if data.plan else Series.empty()

    return _series


POWER_SENSORS: tuple[EmhassSensorDescription, ...] = (
    EmhassSensorDescription(
        key="pv_forecast",
        translation_key="pv_forecast",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_plan_value("p_pv"),
        series_fn=_plan_series("p_pv"),
    ),
    EmhassSensorDescription(
        key="load_forecast",
        translation_key="load_forecast",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_plan_value("p_load"),
        series_fn=_plan_series("p_load"),
    ),
    EmhassSensorDescription(
        key="grid_forecast",
        translation_key="grid_forecast",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        # Positive is import, negative is export, matching EMHASS's convention.
        value_fn=_plan_value("p_grid"),
        series_fn=_plan_series("p_grid"),
    ),
)

# Both are conditional upstream -- EMHASS only puts the column in the plan when
# the matching setting is on -- so they are created on the same condition here
# rather than sitting at a permanent zero on every other house.
CURTAILMENT_SENSOR: EmhassSensorDescription = EmhassSensorDescription(
    key="pv_curtailment",
    translation_key="pv_curtailment",
    entity_category=EntityCategory.DIAGNOSTIC,
    device_class=SensorDeviceClass.POWER,
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    # Positive is PV given up, never negative.
    value_fn=_plan_value("p_pv_curtailment"),
    series_fn=_plan_series("p_pv_curtailment"),
)

HYBRID_INVERTER_SENSOR: EmhassSensorDescription = EmhassSensorDescription(
    key="hybrid_inverter",
    translation_key="hybrid_inverter",
    entity_category=EntityCategory.DIAGNOSTIC,
    device_class=SensorDeviceClass.POWER,
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    # Positive is DC to AC, negative is AC to DC; see PlanRow.
    value_fn=_plan_value("p_hybrid_inverter"),
    series_fn=_plan_series("p_hybrid_inverter"),
)

BATTERY_SENSORS: tuple[EmhassSensorDescription, ...] = (
    EmhassSensorDescription(
        key="battery_power",
        translation_key="battery_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        # Positive is discharge, negative is charge.
        value_fn=_plan_value("p_batt"),
        series_fn=_plan_series("p_batt"),
        measured_fn=lambda config: {
            "measured_entity": config.battery_power_entity,
            # Whether that sensor is positive while charging, i.e. the opposite
            # of the convention this sensor's own value follows.
            "measured_invert": config.battery_power_invert,
        },
    ),
    EmhassSensorDescription(
        key="battery_soc",
        translation_key="battery_soc",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        # soc_percent, not soc: the scaling from EMHASS's fraction happens once,
        # in the model.
        value_fn=_plan_value("soc_percent"),
        series_fn=lambda data: data.plan.series("soc_percent") if data.plan else Series.empty(),
        measured_fn=lambda config: {"measured_entity": config.soc_entity},
        attrs_fn=lambda data: _soc_day_range_attributes(data),
    ),
    EmhassSensorDescription(
        key="end_soc_target",
        translation_key="end_soc_target",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement="%",
        suggested_display_precision=0,
        # A setpoint, not a measurement -- long-term statistics on it would be
        # noise, so deliberately no state_class.
        value_fn=lambda data, now: round(data.end_soc.soc * 100, 1) if data.end_soc else None,
        attrs_fn=lambda data: _end_soc_attributes(data),
    ),
)

# Per-unit values the plan sensors carry as an extra attribute on a multi-inverter
# site, keyed by sensor key: (attribute name, reader).
_FLEET_BREAKDOWNS: dict[str, tuple[str, Callable[[FleetRow], dict[str, float]]]] = {
    "battery_power": ("by_battery", lambda fleet: dict(fleet.battery_power_w)),
    "battery_soc": (
        "by_battery",
        lambda fleet: {k: round(v * 100.0, 1) for k, v in fleet.battery_soc.items()},
    ),
    "hybrid_inverter": ("by_inverter", lambda fleet: dict(fleet.inverter_power_w)),
    "pv_forecast": ("by_inverter", lambda fleet: dict(fleet.pv_power_w)),
}


def _end_soc_attributes(data: EmhassData) -> dict[str, Any]:
    """The explanation the target needs to be trusted -- see terminal.py."""
    if data.end_soc is None:
        return {}
    return {"reason": data.end_soc.reason, **data.end_soc.details}


def _soc_day_range_attributes(data: EmhassData) -> dict[str, Any]:
    """Today's planned SOC low/high, latched on the coordinator -- see DayRange.

    The published figures are the more extreme of the level the plan already
    reached today and the level the current plan still has ahead today. A
    forward-only reading of the forecast drops the morning peak once the
    optimiser moves past it, and keeping every forecast ever issued keeps a
    peak the plan has since revised away.
    """
    attrs: dict[str, Any] = {}
    day_range = data.soc_day_range
    if day_range is not None:
        _put_extreme(attrs, "day_low", day_range.low)
        _put_extreme(attrs, "day_high", day_range.high)
    if data.plan is not None:
        # The plan ahead, from now: the same question without what is already
        # behind us. Computed here, not on the coordinator, so it moves with
        # the clock between optimisation runs.
        low, high = plan_soc_ahead(data.plan.series("soc_percent"), dt_util.utcnow())
        _put_extreme(attrs, "ahead_low", low)
        _put_extreme(attrs, "ahead_high", high)
    return attrs


def _put_extreme(attrs: dict[str, Any], key: str, point: Point | None) -> None:
    if point is not None:
        attrs[key] = round(point.value, 1)
        attrs[f"{key}_at"] = dt_util.as_local(point.time).isoformat()


def _price_attributes(
    series: Series,
    source_end: datetime | None,
    projected: int,
    forecast_from: datetime | None = None,
) -> dict[str, Any]:
    """Extra attributes for a buy/sell price sensor."""
    attrs: dict[str, Any] = {"projected_periods": projected}
    if series:
        forecast_start = forecast_from
        if forecast_start is None and source_end is not None:
            forecast_start = next((p.time for p in series if p.time > source_end), None)
        if forecast_start is not None and any(p.time >= forecast_start for p in series):
            attrs["forecast_from"] = dt_util.as_local(forecast_start).isoformat()
    return attrs


PRICE_SENSORS: tuple[EmhassSensorDescription, ...] = (
    EmhassSensorDescription(
        key="buy_price",
        translation_key="buy_price",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda data, now: data.buy_price.value_at(now),
        series_fn=lambda data: data.buy_price,
        attrs_fn=lambda data: _price_attributes(
            data.buy_price,
            data.price_source_end,
            data.projected_periods.get("load_cost_forecast", 0),
            data.price_forecast_from,
        ),
    ),
    EmhassSensorDescription(
        key="sell_price",
        translation_key="sell_price",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda data, now: data.sell_price.value_at(now),
        series_fn=lambda data: data.sell_price,
        attrs_fn=lambda data: _price_attributes(
            data.sell_price,
            data.sell_price_source_end
            if data.sell_price_source_end is not None
            else data.price_source_end,
            data.projected_periods.get("prod_price_forecast", 0),
            data.sell_price_forecast_from,
        ),
    ),
)

DIAGNOSTIC_SENSORS: tuple[EmhassSensorDescription, ...] = (
    EmhassSensorDescription(
        key="optimization_status",
        translation_key="optimization_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data, now: data.last_run.status if data.last_run else None,
        attrs_fn=lambda data: _run_attributes(data),
    ),
    EmhassSensorDescription(
        key="plan_cost",
        translation_key="plan_cost",
        # EMHASS's own objective value, passed through unchanged so that the
        # standard-names option can publish it as `total_cost_fun_value` and
        # agree with the add-on's own sensor. Diagnostic because it is not
        # money anyone can total up -- its sign and meaning follow `costfun`
        # and its window follows whatever was last solved. See docs/savings.md
        # on why the cost tracking sensors are computed separately.
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda data, now: data.plan.total_cost if data.plan else None,
    ),
    EmhassSensorDescription(
        key="last_payload",
        translation_key="last_payload",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        # EMHASS's own configuration screen shows stale values by design, since
        # every run overrides it. This sensor is therefore the authoritative
        # answer to "what was EMHASS actually asked to solve".
        value_fn=lambda data, now: len(data.payload) or None,
        attrs_fn=lambda data: {
            "payload": data.payload,
            "warnings": data.warnings,
            "deferrable_order": data.payload_order,
            "deferrable_extra_rows": data.extra_row_names,
            "infeasibility": [finding.as_dict() for finding in data.last_infeasibility],
        },
    ),
)


def _deferred_watts(
    loads: Iterable[DeferrableRuntime], state_of: Callable[[str], State | None]
) -> float:
    """What ``loads`` are drawing right now, counting each source exactly once.

    Several loads can legitimately share one running source: an EV set up as
    both a scheduled charge and a surplus-only charge is the ordinary case,
    and both point at the charger's single meter. A meter measures everything
    behind it once, so summing per load subtracts that draw twice -- enough to
    hold NetHouseLoadSensor on its zero clamp for as long as the load runs,
    and to write a day of false zeros into the history a load forecast is
    later built from.

    Where loads sharing a source disagree about what its state means -- an
    on/off source is read as each load's own nominal power -- the largest
    reading wins. The source is one physical thing, so the most any of them
    claims it could be drawing is the honest reading of it.
    """
    by_source: dict[str, float] = {}
    for load in loads:
        source = load.running_source
        if source is None:
            continue
        watts = load.state_to_power(state_of(source)) or 0.0
        by_source[source] = max(by_source.get(source, 0.0), watts)
    return sum(by_source.values())


def _run_attributes(data: EmhassData) -> dict[str, Any]:
    if data.last_run is None:
        return {}
    return {
        "action": data.last_run.action,
        "infeasible": data.last_run.infeasible,
        "duration_seconds": data.last_run.duration_seconds,
        "emhass_version": data.last_run.emhass_version,
        "schema_version": data.last_run.schema_version,
        "error_message": data.last_run.error_message,
        "stage_times": data.last_run.stage_times,
        "warnings": data.warnings,
    }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator: EmhassCoordinator = entry.runtime_data.coordinator

    descriptions = [*POWER_SENSORS, *PRICE_SENSORS, *DIAGNOSTIC_SENSORS]
    # Battery sensors would be permanently None without a battery, so they are
    # simply not created rather than cluttering the device.
    if coordinator.reserve_basis() is not None:
        descriptions.extend(BATTERY_SENSORS)
        async_add_entities([BatteryReserveSensor(coordinator)])
    # Same reasoning as the battery sensors: EMHASS only emits these columns
    # when the matching setting is on, so anywhere else they would read a
    # permanent zero (curtailment) or nothing at all (hybrid inverter).
    if coordinator.config.grid.compute_curtailment:
        descriptions.append(CURTAILMENT_SENSOR)
    if coordinator.config.hybrid_inverter.enabled:
        descriptions.append(HYBRID_INVERTER_SENSOR)

    async_add_entities(EmhassSensor(coordinator, description) for description in descriptions)
    # Only a site with more than one inverter has a per-unit plan (one inverter
    # with several batteries is refused when the request is built).
    topology = build_topology_from_entry(entry)
    if len(topology.inverters) > 1:
        async_add_entities(
            [
                *(FleetBatteryPowerSensor(coordinator, battery) for battery in topology.batteries),
                *(FleetBatterySocSensor(coordinator, battery) for battery in topology.batteries),
                *(
                    FleetInverterPowerSensor(coordinator, inverter)
                    for inverter in topology.inverters
                ),
                FleetOpposingFlowSensor(coordinator),
            ]
        )
    async_add_entities(
        [
            EmhassDecisionSensor(coordinator),
            SolarSurplusSensor(coordinator),
            SolarSurplusEnergySensor(coordinator),
            SolarSurplusStartSensor(coordinator),
            SolarSurplusEndSensor(coordinator),
        ]
    )

    # Always created, unlike the entities below: its whole point is to answer
    # "is my network tariff on and working?" including when it is not.
    async_add_entities([NetworkTariffStatusSensor(coordinator)])

    # Only meaningful once a network profile with at least one band is
    # actually selected -- available() already reports unavailable without
    # one, but not creating the entity at all is better than a permanently
    # unavailable one on every install that has never heard of this feature.
    if coordinator.config.network and coordinator.network_calendar is not None:
        async_add_entities([NetworkTariffBandSensor(coordinator)])
        if coordinator.network_calendar.demand_charge is not None:
            async_add_entities([DemandChargeRateSensor(coordinator)])

    peak_tracker = entry.runtime_data.peak_tracker
    if peak_tracker is not None:
        async_add_entities(
            [
                PeriodPeakSensor(coordinator, peak_tracker),
                PeakHeadroomSensor(coordinator, peak_tracker),
            ]
        )

    if (phase_guard := coordinator.phase_guard) is not None:
        async_add_entities([PhaseHeadroomSensor(coordinator, phase_guard)])

    # Cost tracking is opt-in and degrades in steps rather than all at once:
    # without a grid meter there is no actual cost and so nothing to compare
    # against, so no sensors at all; with a grid meter but no PV meter the
    # solar/battery split cannot be drawn, so only the two totals appear. See
    # metering.MeterSpec.
    tracker: SavingsTracker = entry.runtime_data.tracker
    if tracker.meters.usable:
        # The split needs a solar meter to draw the middle world with. Without
        # one the two totals are still exact -- see savings.py on why neither
        # depends on the PV measurement -- so they are published alone rather
        # than withheld.
        split = tracker.meters.has_solar
        async_add_entities(
            SavingsSensor(
                coordinator,
                tracker,
                description,
                {battery.id: battery.name or battery.id for battery in topology.batteries},
            )
            for description in SAVINGS_SENSORS
            if split or description.key not in (SAVINGS_KEY_SOLAR_TODAY, SAVINGS_KEY_BATTERY_TODAY)
        )
    if tracker.meters.usable and tracker.meters.battery_ids:
        names = {battery.id: battery.name or battery.id for battery in topology.batteries}
        async_add_entities(
            BatteryEnergySensor(
                coordinator, tracker, battery_id, names.get(battery_id, battery_id), index
            )
            for battery_id in tracker.meters.battery_ids
            for index in (0, 1)
        )
    # The forecast sensors need no meters at all -- they price the plan, which
    # every entry has -- so they are created whether or not cost tracking was
    # ever configured.
    async_add_entities(
        SavingsForecastSensor(coordinator, tracker, description) for description in FORECAST_SENSORS
    )

    # Only present for an entry set up through "Create a house load sensor" --
    # every other load profile has nothing for it to subtract into.
    if total_entity := coordinator.config.house_load_total_entity:
        async_add_entities(
            [NetHouseLoadSensor(coordinator, total_entity, entry.runtime_data.loads.all())]
        )

    # These three were written, translated and unit-tested, but never actually
    # added to Home Assistant, so no load ever had them -- which is also why
    # the deferrable card had no schedule to draw.
    for load in entry.runtime_data.loads.all():
        entities: list[SensorEntity] = [
            LoadScheduledPowerSensor(coordinator, load),
            LoadNextStartSensor(coordinator, load),
            LoadRuntimeTodaySensor(coordinator, load),
            LoadDeferrableNumberSensor(coordinator, load),
        ]
        if load.is_water_tank:
            entities.append(LoadMeasuredTemperatureSensor(coordinator, load))
        if load.is_thermal:
            entities.append(LoadPlannedTemperatureSensor(coordinator, load))
        else:
            # Recurrence is a live setting, so a load can become a surplus load
            # long after setup; the sensor is created for every standard load
            # and reports unavailable until it is one.
            entities.append(LoadSurplusBudgetSensor(coordinator, load))
        async_add_entities(entities, config_subentry_id=load.subentry_id)


class EmhassSensor(EmhassEntity, SensorEntity):
    """A sensor reading one value out of the current plan."""

    entity_description: EmhassSensorDescription
    # The request payload alone outgrows Recorder's 16 KB attribute limit; it
    # stays on the live state and in diagnostics.
    _unrecorded_attributes = frozenset({"payload"})

    def __init__(
        self, coordinator: EmhassCoordinator, description: EmhassSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data, dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self.coordinator.data
        attributes: dict[str, Any] = {}

        if self.entity_description.series_fn is not None:
            # The forward-looking series is the whole point of an optimiser;
            # carrying it as an attribute is what lets a card draw the plan.
            series = self.entity_description.series_fn(data)
            attributes["forecast"] = series.to_attribute()
            self._add_standard_series(attributes, series)

        if self.entity_description.attrs_fn is not None:
            attributes.update(self.entity_description.attrs_fn(data))

        if self.entity_description.measured_fn is not None:
            attributes.update(self.entity_description.measured_fn(self.coordinator.config))

        # Multi-inverter plans only: single-inverter rows carry no fleet columns.
        if (
            self.entity_description.key in _FLEET_BREAKDOWNS
            and (plan := self.coordinator.fleet_plan()) is not None
            and (row := plan.row_at(dt_util.utcnow())) is not None
            and row.fleet is not None
        ):
            name, pick = _FLEET_BREAKDOWNS[self.entity_description.key]
            attributes[name] = pick(row.fleet)

        return attributes or None

    def _add_standard_series(self, attributes: dict[str, Any], series: Series) -> None:
        """Also carry the series in EMHASS's own shape, when asked to.

        Matching the entity id is only half of what a consumer written against
        EMHASS needs: it reads ``forecasts`` (or one of the per-quantity names)
        holding ``{"date": ..., "<object_id>": "<value>"}``, not this
        integration's ``forecast`` of ``{"time": ..., "value": ...}``. Added
        beside the native attribute rather than replacing it -- the cards read
        ``forecast``, and a user who turns this on to help a third party should
        not lose their own dashboard doing it.
        """
        if not standard_names_enabled(self.coordinator.config_entry):
            return
        standard = standard_series_attribute(self.entity_description.key)
        if standard is None:
            return
        attribute, value_key, decimals = standard
        # From the current timestep onward, as EMHASS slices it: a consumer
        # reading element 0 expects now, not the start of a day-ahead plan.
        now = dt_util.utcnow()
        attributes[attribute] = emhass_series_payload(
            [(point.time.isoformat(), point.value) for point in series if point.time >= now],
            value_key,
            decimals,
        )


class NetHouseLoadSensor(EmhassEntity, SensorEntity):
    """Whole-house power with every deferrable/thermal load's current draw subtracted.

    Backs the "House load sensor (without deferrables)" profile when
    it was auto-configured by the "Create a house load sensor" setup step,
    which points that profile's ``entity`` option at this sensor rather than
    asking the user to build their own subtracting template sensor. EMHASS
    pulls its load-forecast history straight from this entity's own recorded
    state, so it needs real, frequent state changes of its own -- unlike the
    rest of this device it therefore does not update from the coordinator
    (which only refreshes once per optimisation run), but from its own
    subscriptions to the total sensor and every load's running source.

    Reports a time-weighted average over the trailing
    ``config.time_step_minutes`` rather than the instantaneous reading: a raw
    power sensor can swing wildly between two samples a load forecast never
    sees, and averaging over the same resolution EMHASS plans and records
    history at keeps this sensor's recorded state consistent with what a
    forecast built from it actually means.
    """

    _attr_translation_key = "net_house_load"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: EmhassCoordinator,
        total_entity: str,
        loads: Iterable[DeferrableRuntime],
    ) -> None:
        super().__init__(coordinator, NET_HOUSE_LOAD_KEY)
        self._total_entity = total_entity
        self._loads = list(loads)
        self._average = TimeWeightedAverage()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._record_sample(dt_util.utcnow())
        sources = {self._total_entity}
        sources.update(source for load in self._loads if (source := load.running_source))
        self.async_on_remove(
            async_track_state_change_event(self.hass, list(sources), self._async_source_changed)
        )

    @callback
    def _async_source_changed(self, event: Event[EventStateChangedData]) -> None:
        self._record_sample(dt_util.utcnow())
        self.async_write_ha_state()

    def _record_sample(self, now: datetime) -> None:
        self._average.record(now, self._instantaneous_value(), self._window)

    @property
    def _window(self) -> timedelta:
        return timedelta(minutes=self.coordinator.config.time_step_minutes)

    def _instantaneous_value(self) -> float | None:
        total_state = self.hass.states.get(self._total_entity)
        if total_state is None:
            return None
        total = state_to_watts(total_state)
        if total is None:
            return None

        deferred = _deferred_watts(self._loads, self.hass.states.get)

        # Clamped rather than left negative: the total and each deferrable's
        # power sensor update on their own schedules, not in lockstep, so a
        # deferrable's reading can momentarily lead the total's -- a real
        # negative net load is not a state this sensor can ever mean.
        return max(total - deferred, 0.0)

    @property
    def available(self) -> bool:
        # Unlike the rest of this device (see EmhassEntity.available), this
        # sensor's whole value is the total entity's reading -- with nothing
        # to subtract from, reporting a number would just be the deferrables'
        # draw counted as free, silently wrong rather than absent.
        state = self.hass.states.get(self._total_entity)
        return state is not None and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE, "")

    @property
    def native_value(self) -> float | None:
        # Whole watts, matching the resolution a house power sensor actually
        # measures at. This entity rewrites on every change of every source
        # it watches -- several times a minute for a live power sensor -- and
        # an unrounded average differs somewhere around the twelfth decimal
        # every single time, so the recorder stores a row for each one even
        # when the load has not moved. Rounding keeps the frequent updates
        # the forecast history needs while letting genuinely unchanged
        # readings collapse into no-ops.
        now = dt_util.utcnow()
        average = self._average.average(now, self._window)
        return None if average is None else round(average)


class LoadDeferrableNumberSensor(EmhassLoadEntity, SensorEntity):
    """Which ``P_deferrable{k}`` this load is inside EMHASS.

    EMHASS names its deferrable loads by number and says nowhere which
    appliance a number belongs to -- its own charts, logs and the sensors it
    publishes are all ``P_deferrable0``, ``P_deferrable1``, and so on. Reading
    any of that against this integration means having the mapping to hand,
    which is what this sensor is for.

    It is meaningful as a stored number only because every configured load is
    now sent on every run, parked at zero hours when it wants nothing; before
    that, disabling one load silently renumbered the others.
    """

    _attr_translation_key = "deferrable_number"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "deferrable_number")

    @property
    def native_value(self) -> int | None:
        return self.deferrable_number

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "emhass_variable": f"P_deferrable{self.deferrable_number}",
            # What the load was in the plan currently in hand. Differs from the
            # number above only in the window between adding or removing a load
            # and the next optimisation.
            "in_current_plan": self.plan_index,
        }


class LoadScheduledPowerSensor(EmhassLoadEntity, SensorEntity):
    """The power EMHASS has scheduled for this load right now."""

    _attr_translation_key = "scheduled_power"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "scheduled_power")

    def _series(self) -> Series:
        data = self.coordinator.data
        if not data or data.plan is None or (index := self.plan_index) is None:
            return Series.empty()
        return data.plan.deferrable_series(index)

    @property
    def native_value(self) -> float:
        # No plan yet or before the first point still means "nothing
        # scheduled", which is a real 0 W, not an unknown state. Whole watts:
        # the solver's own arithmetic leaves noise like 210.10000000000002,
        # which payload.py already rounds away on the way out.
        return round(self._series().value_at(dt_util.utcnow()) or 0.0)

    def _cycles(self) -> list[dict[str, str]]:
        from .payload import operating_timesteps

        step = timedelta(minutes=self.coordinator.config.time_step_minutes)
        cycle = self.load.sequence_cycle
        blocks: list[tuple[datetime, datetime]] = []
        if cycle is not None:
            blocks.append((cycle.anchor, cycle.ends_at(self.coordinator.config.time_step_minutes)))
        count = operating_timesteps(
            self.load.operating_hours, self.coordinator.config.time_step_minutes
        )
        data = self.coordinator.data
        if data is not None and self.plan_index is not None:
            powers = (data.payload or {}).get("nominal_power_of_deferrable_loads", [])
            if self.plan_index < len(powers) and isinstance(powers[self.plan_index], list):
                count = len(powers[self.plan_index])
        points = list(self._series())
        skip_until = blocks[0][1] if blocks else None
        for point in points:
            if skip_until is not None and point.time < skip_until:
                continue
            if count and self.load.plan_runs_at(point.value):
                end = point.time + count * step
                blocks.append((point.time, end))
                skip_until = end
        return [{"start": start.isoformat(), "end": end.isoformat()} for start, end in blocks]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            **(
                {"power_sequence": list(self.load.power_sequence), "cycles": self._cycles()}
                if self.load.is_sequence or self.load.sequence_cycle
                else {}
            ),
            "schedule": self._series().to_attribute(),
            "emhass_deferrable": self.deferrable_number,
        }


class LoadMeasuredTemperatureSensor(EmhassLoadEntity, SensorEntity):
    """Expose the selected tank probe on the tank device's diagnostics card."""

    _attr_translation_key = "measured_temperature"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "measured_temperature")

    # EmhassLoadEntity subscribes to load notifications. The load registry
    # already tracks changes to the tank probe.

    @property
    def native_unit_of_measurement(self) -> str:
        state = (
            self.hass.states.get(self.load.temperature_sensor)
            if self.load.temperature_sensor
            else None
        )
        return (
            state.attributes.get("unit_of_measurement") if state else None
        ) or UnitOfTemperature.CELSIUS

    @property
    def native_value(self) -> float | None:
        state = (
            self.hass.states.get(self.load.temperature_sensor)
            if self.load.temperature_sensor
            else None
        )
        try:
            value = float(state.state) if state else float("nan")
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    @property
    def available(self) -> bool:
        return self.native_value is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"source_entity": self.load.temperature_sensor}


class LoadPlannedTemperatureSensor(EmhassLoadEntity, SensorEntity):
    """The temperature EMHASS expects this thermal load's room to be at now.

    EMHASS's docs suggest using exactly this as a climate entity's setpoint:
    the plan already accounts for price, so following the predicted trajectory
    is what realises the savings. The full trajectory rides along as a
    ``forecast`` attribute, same shape as every other planned series here.
    """

    _attr_translation_key = "planned_temperature"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "planned_temperature")

    def _series(self) -> Series:
        data = self.coordinator.data
        if not data or data.plan is None or (index := self.plan_index) is None:
            return Series.empty()
        return data.plan.temperature_series(index)

    @property
    def native_value(self) -> float | None:
        # Two decimals: finer than any thermal model this plans against can
        # honestly claim, and enough to keep a slow ramp visibly moving.
        planned = self._series().value_at(dt_util.utcnow())
        return None if planned is None else round(planned, 2)

    def _band(self) -> tuple[Series, Series] | None:
        """The comfort floor and ceiling the plan was solved against, per row.

        Rebuilt from the load's own settings rather than stored: the band is a
        pure function of them and the plan's first timestamp, and it is exactly
        what the optimiser was sent. None when the load has no band to draw (a
        disabled tank, or a tank whose temperature sensor is not readable).
        """
        if not self.load.enabled:
            return None
        data = self.coordinator.data
        if not data or data.plan is None or not data.plan.rows:
            return None
        rows = data.plan.rows
        try:
            current = (
                self.coordinator.loads.room_temperature(self.load)
                if self.load.is_water_tank
                else None
            )
            config = self.coordinator.effective_thermal_config(self.load, current)
            if config is None:
                return None
            minimums, maximums = config.comfort_band(
                rows[0].timestamp,
                timedelta(minutes=self.coordinator.config.time_step_minutes),
                len(rows),
            )
        except ValueError:
            return None
        return (
            Series(Point(row.timestamp, value) for row, value in zip(rows, minimums, strict=True)),
            Series(Point(row.timestamp, value) for row, value in zip(rows, maximums, strict=True)),
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes: dict[str, Any] = {"forecast": self._series().to_attribute()}
        if (band := self._band()) is not None:
            attributes["min_forecast"] = band[0].to_attribute()
            attributes["max_forecast"] = band[1].to_attribute()
        return attributes


class LoadNextStartSensor(EmhassLoadEntity, SensorEntity):
    """When this load is next scheduled to start."""

    _attr_translation_key = "next_start"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    # Why the state is unknown, exposed via extra_state_attributes so the
    # frontend card can show something better than a bare "unknown".
    _REASON_NO_PLAN = "no_plan"
    _REASON_ALREADY_RUNNING = "already_running"
    _REASON_NOT_SCHEDULED = "not_scheduled"

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "next_start")

    def _resolve(self) -> tuple[datetime | None, str | None]:
        data = self.coordinator.data
        if not data or data.plan is None or (index := self.plan_index) is None:
            return None, self._REASON_NO_PLAN

        threshold = self.load.running_threshold_w
        now = dt_util.utcnow()

        def _is_running(row) -> bool:
            return index < len(row.deferrables) and row.deferrables[index] > threshold

        # Seed from the plan's own answer to "is it running right now"
        # (row_at's hold-last semantics), not an assumption of True. Assuming
        # already-running silently swallowed the very next start whenever the
        # load was actually off and the immediately following timestep turns
        # it on -- exactly the case this sensor exists to report.
        #
        # row_at clamps a moment just before the plan to row zero, but row
        # zero has not started yet then. Seeding from it would hide a start
        # at row zero itself (and disagree with value_at, which reads 0 W
        # before the first point), so there the plan says nothing about the
        # present and the load's own measured state decides.
        current_row = data.plan.row_at(now)
        before_plan = bool(data.plan.rows) and now < data.plan.rows[0].timestamp
        if before_plan:
            previous_on = self.load.is_running
        else:
            previous_on = _is_running(current_row) if current_row is not None else False

        for row in data.plan.rows:
            if row.timestamp <= now:
                continue
            running = _is_running(row)
            if running and not previous_on:
                return row.timestamp, None
            previous_on = running

        reason = self._REASON_ALREADY_RUNNING if previous_on else self._REASON_NOT_SCHEDULED
        return None, reason

    @property
    def native_value(self) -> datetime | None:
        return self._resolve()[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        _, reason = self._resolve()
        return {"reason": reason} if reason else None


class LoadRuntimeTodaySensor(EmhassLoadEntity, RestoreSensor):
    """How long this load has run today.

    Fed back to EMHASS as ``def_current_operating_timesteps`` so it does not
    re-schedule work already done. EMHASS has no concept of a day boundary for
    that value, so the counter resets locally at midnight (at window close
    for daily scalar overnight loads).
    """

    _attr_translation_key = "runtime_today"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "runtime_today")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._restore_last_run_end()
        last = await self.async_get_last_sensor_data()
        if last is None or last.native_value is None:
            return
        # Restore within the same accounting day, including the morning half
        # of a daily scalar overnight window.
        #
        # The timestamp has to come from the *restored* state, not from
        # `hass.states.get(self.entity_id)`. At this point the state machine
        # holds either nothing or the placeholder the entity registry writes
        # for a not-yet-added entity, whose `last_updated` is this boot -- so
        # reading it there compared today against today and the guard never
        # fired once, which is what let yesterday's hours through as today's
        # and under-scheduled the load for the rest of the day.
        restored = await self.async_get_last_state()
        if restored is None:
            return
        try:
            elapsed = timedelta(hours=float(last.native_value))
        except (TypeError, ValueError):
            return
        # Judged in DeferrableRegistry.async_start, once the time entities
        # have restored the window that decides which day this belongs to.
        self.load.restored_runtime = (elapsed, restored.last_updated)

    async def _restore_last_run_end(self) -> None:
        restored = await self.async_get_last_state()
        raw = restored.attributes.get("last_run_end") if restored else None
        parsed = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
        if parsed is not None and (
            self.load.last_run_end is None or parsed > self.load.last_run_end
        ):
            self.load.last_run_end = parsed

    @property
    def native_value(self) -> float:
        return round(self.load.elapsed_today(dt_util.utcnow()).total_seconds() / 3600, 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        step = self.coordinator.config.time_step_minutes
        return {
            "completed_timesteps": self.load.completed_timesteps(dt_util.utcnow(), step),
            "currently_running": self.load.is_running,
            "power_sensor": self.load.power_sensor,
            "last_run_end": (
                self.load.last_run_end.isoformat() if self.load.last_run_end else None
            ),
        }


class SolarSurplusBase(EmhassEntity):
    """Shared reading of the plan's spare PV.

    All four surplus sensors answer questions about one series, so they compute
    it the same way -- through the coordinator, which is also where the budgets
    handed to EMHASS came from. A sensor that derived its own would eventually
    disagree with what the pool was actually given.
    """

    def _series(self) -> Series:
        return self.coordinator.surplus_series()

    def _step(self, series: Series) -> timedelta:
        return series.step() or timedelta(minutes=self.coordinator.config.time_step_minutes)

    def _window(self) -> tuple[datetime | None, datetime | None]:
        series = self._series()
        return window_of(series, self.coordinator.surplus_threshold_w, self._step(series))


class SolarSurplusSensor(SolarSurplusBase, SensorEntity):
    """PV the plan expects the house not to need, before any surplus load takes it.

    This is the quantity a "run it on spare sun only" load is entitled to:
    generation left after the house and after every *ordinary* scheduled
    deferrable. Deliberately independent of what the battery or the grid do
    with it -- a slot the battery is charging on is still spare PV, just PV
    the optimiser chose to put somewhere else for now, not proof the sun isn't
    up. So this is not the same as exported power: consuming it here may well
    forgo battery charge or export revenue the plan had earmarked for it, the
    same trade a surplus load always makes against the rest of the plan.
    """

    _attr_translation_key = "solar_surplus"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "solar_surplus")

    @property
    def native_value(self) -> float | None:
        # Whole watts, as for every other power figure this device reports.
        surplus = self._series().value_at(dt_util.utcnow())
        return None if surplus is None else round(surplus)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        series = self._series()
        start, end = self._window()
        return {
            "forecast": series.to_attribute(),
            "threshold": self.coordinator.surplus_threshold_w,
            "window_start": start.isoformat() if start else None,
            "window_end": end.isoformat() if end else None,
        }


class SolarSurplusEnergySensor(SolarSurplusBase, SensorEntity):
    """How much spare solar is left in the current block.

    Usually the more useful trigger of the two: whether to start heating a pool
    or charge a car is a question about kilowatt-hours coming, not about the
    watts available at this instant. Cut at the same night gap ``window_of``
    is (see ``current_block``) -- otherwise, on a plan whose horizon reaches
    past midnight, this would count tomorrow's forecast too.
    """

    _attr_translation_key = "solar_surplus_energy"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "solar_surplus_energy")

    @property
    def native_value(self) -> float | None:
        # Only what is still ahead: energy already exported is not a budget
        # anything can be planned against.
        now = dt_util.utcnow()
        series = Series(point for point in self._series() if point.time >= now)
        if not series:
            return 0.0
        step = self._step(series)
        # To the watt-hour: a kWh budget carried to full float precision is
        # spurious detail on a figure derived from a forecast.
        return round(total_energy_wh(current_block(series, step), step) / 1000, 3)


class SolarSurplusStartSensor(SolarSurplusBase, SensorEntity):
    """When the plan's surplus first reaches the reporting threshold."""

    _attr_translation_key = "solar_surplus_start"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "solar_surplus_start")

    @property
    def native_value(self) -> datetime | None:
        return self._window()[0]


class SolarSurplusEndSensor(SolarSurplusBase, SensorEntity):
    """When the plan's surplus was last above the reporting threshold.

    Spans any dips in between rather than closing at the first cloud: "spare
    sun until 15:30" is the answer worth having, and the gaps inside that are
    the optimiser's problem rather than the user's.
    """

    _attr_translation_key = "solar_surplus_end"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "solar_surplus_end")

    @property
    def native_value(self) -> datetime | None:
        return self._window()[1]


class LoadSurplusBudgetSensor(EmhassLoadEntity, SensorEntity):
    """What this surplus load was allowed to ask EMHASS for on the last run.

    The whole feature is a derivation the user never sees the inputs to, so
    this is the entity that makes it inspectable: a pool that is not running
    is either short of surplus, short of headroom, or beaten to it by a
    higher-priority load, and those look identical from the outside.
    """

    _attr_translation_key = "surplus_budget"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EmhassCoordinator, load: DeferrableRuntime) -> None:
        super().__init__(coordinator, load, "surplus_budget")

    @property
    def available(self) -> bool:
        return self.load.on_surplus

    @property
    def native_value(self) -> float | None:
        # Four decimals, as LoadRuntimeTodaySensor uses for the same unit --
        # well under a second of runtime.
        hours = self.load.surplus_budget.hours
        return None if hours is None else round(hours, 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        budget = self.load.surplus_budget
        remaining = self.load.remaining_energy_wh(dt_util.utcnow())
        return {
            "window_start": (budget.window_start.isoformat() if budget.window_start else None),
            "window_end": budget.window_end.isoformat() if budget.window_end else None,
            "energy_wh": round(budget.energy_wh, 1),
            "timesteps": budget.steps,
            # The threshold this load actually budgets against, which is not the
            # hub's reporting one and is the first thing to check when a load
            # gets nothing on an obviously sunny day.
            "run_floor_w": self.load.surplus_run_floor_w,
            "headroom_w": self.load.surplus_headroom_w,
            "qualifies_above_w": self.load.surplus_run_floor_w + self.load.surplus_headroom_w,
            "energy_remaining_wh": None if remaining is None else round(remaining, 1),
            # What was actually sent to EMHASS as this load's ceiling for the
            # run -- equal to nominal_power_w unless the load may modulate and
            # the day fell short of it. See surplus.allocate.
            "nominal_power_w": round(budget.nominal_w, 1),
        }


class EmhassDecisionSensor(EmhassEntity, SensorEntity):
    """What the executor last decided to do.

    This is what makes the dry-run gate useful rather than merely safe: while
    control is disabled the decision is still computed and shown here, along
    with the exact service calls it resolved to, so it can be compared against
    whatever automations are currently in charge before handing over.
    """

    _attr_translation_key = "battery_action"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [*BATTERY_ACTIONS, ACTION_MIXED]

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "battery_action")

    async def async_added_to_hass(self) -> None:
        # The coordinator's own notification is not enough here: it is what
        # *starts* the apply, so it always fires while `last_decision` is still
        # the previous one. Without this the published action trails the
        # commands actually sent to the inverter by a whole clock tick.
        await super().async_added_to_hass()
        executor = self.coordinator.config_entry.runtime_data.executor
        self.async_on_remove(executor.add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        decision = self.coordinator.config_entry.runtime_data.executor.last_decision
        return decision.action if decision else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        executor = self.coordinator.config_entry.runtime_data.executor
        decision = executor.last_decision
        attributes: dict[str, Any] = {
            "control_enabled": executor.control_enabled,
        }
        if decision is not None:
            attributes.update(decision.as_attributes())
        return attributes


class NetworkTariffBandSensor(EmhassEntity, SensorEntity):
    """Which energy band of the configured network profile is in force now.

    Unlike the plan-derived sensors above, this reads no plan at all -- a band
    is a pure function of wall-clock time and the profile's own calendar, so it
    changes on its own between optimisation runs (a weekday's high-load window
    opening at 07:00, say). It still refreshes on the coordinator's clock tick
    like every other ``EmhassEntity`` (see ``coordinator.async_start_clock``),
    which is exactly the update cadence a value that can change with no new
    data needs.
    """

    _attr_translation_key = NETWORK_TARIFF_BAND_KEY
    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, NETWORK_TARIFF_BAND_KEY)

    @property
    def _calendar(self) -> NetworkCalendar | None:
        return self.coordinator.network_calendar

    @property
    def _holidays(self) -> HolidayCache:
        return self.coordinator.holiday_cache

    @property
    def available(self) -> bool:
        return self._calendar is not None and bool(self._calendar.bands)

    @property
    def options(self) -> list[str] | None:
        calendar = self._calendar
        return [band.name for band in calendar.bands] if calendar else None

    @property
    def native_value(self) -> str | None:
        calendar = self._calendar
        if calendar is None:
            return None
        band = calendar.current_band(dt_util.utcnow(), self._holidays)
        return band.name if band else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        calendar = self._calendar
        if calendar is None:
            return None
        now = dt_util.utcnow()
        band = calendar.current_band(now, self._holidays)
        attributes: dict[str, Any] = {
            "adder": band.buy.adder if band else None,
            "multiplier": band.buy.multiplier if band else None,
        }
        change = calendar.next_change(now, self._holidays)
        if change is not None:
            when, next_band = change
            attributes["next_change"] = dt_util.as_local(when).isoformat()
            attributes["next_band"] = next_band.name if next_band else None
        if self._holidays.degraded:
            attributes["holiday_lookup_degraded"] = True
        return attributes


class BatteryReserveSensor(EmhassEntity, SensorEntity):
    """Status of the temporary battery SoC reserve (EMHASS 0.19.0+ ``soc_floor``)."""

    _attr_translation_key = BATTERY_RESERVE_KEY
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(battery_reserve.STATUSES)

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, BATTERY_RESERVE_KEY)

    @property
    def native_value(self) -> str:
        now = dt_util.utcnow()
        reserve = self.coordinator.active_battery_reserve(now)
        if reserve is None:
            return battery_reserve.STATUS_OFF
        return reserve.status(now)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        reserve = self.coordinator.active_battery_reserve(now)
        basis = self.coordinator.reserve_basis()
        current_soc = basis.current_soc if basis else None
        current_soc_pct = round(current_soc * 100.0, 1) if current_soc is not None else None
        holding_below_target = (
            reserve is not None
            and reserve.is_active(now)
            and current_soc_pct is not None
            and current_soc_pct < reserve.target_soc_pct - 0.5
        )
        return {
            "target_soc": reserve.target_soc_pct if reserve else None,
            "start_time": reserve.start_at.isoformat() if reserve else None,
            "end_time": reserve.end_at.isoformat() if reserve else None,
            "reason": (reserve.reason or None) if reserve else None,
            "soc_min": round(basis.soc_min * 100.0, 1) if basis else None,
            "soc_max": round(basis.soc_max * 100.0, 1) if basis else None,
            "current_soc": current_soc_pct,
            "holding_below_target": holding_below_target,
            "mpc_only": True,
            "supported": self.coordinator.soc_floor_supported,
        }


class FleetSensor(EmhassEntity, SensorEntity):
    """Base for the read-only plan sensors that exist only on a multi-inverter site.

    Advisory: they restate the plan per battery and per inverter so the user's
    own automations can act on it. Nothing here writes to hardware. They read
    the plan only while it still matches the installed topology.
    """

    def _fleet_now(self) -> FleetRow | None:
        plan = self.coordinator.fleet_plan()
        row = plan.row_at(dt_util.utcnow()) if plan else None
        return row.fleet if row else None

    def _fleet_forecast(self, pick: Callable[[FleetRow], float | None]) -> list[dict[str, Any]]:
        plan = self.coordinator.fleet_plan()
        if plan is None:
            return []
        values = ((row.timestamp, pick(row.fleet)) for row in plan.rows if row.fleet is not None)
        return Series(
            Point(when, value) for when, value in values if value is not None
        ).to_attribute()


class FleetBatteryPowerSensor(FleetSensor):
    """One battery's planned power, with the setpoint it would be given."""

    _attr_translation_key = "fleet_battery_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: EmhassCoordinator, battery: Battery) -> None:
        super().__init__(coordinator, f"{battery.id}_planned_power")
        self._battery_id = battery.id
        self._battery_name = battery.name or battery.id
        self._inverter_id = battery.inverter_id
        self._attr_translation_placeholders = {"battery": self._battery_name}

    def _advisory_only(self) -> bool:
        topology = build_topology_from_entry(self.coordinator.config_entry)
        battery = next((b for b in topology.batteries if b.id == self._battery_id), None)
        if battery is None:
            return True
        executor = self.coordinator.config_entry.runtime_data.executor
        return executor.fleet_battery_blocker(topology, battery) is not None

    @property
    def native_value(self) -> float | None:
        fleet = self._fleet_now()
        return fleet.battery_power_w.get(self._battery_id) if fleet else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        fleet = self._fleet_now()
        power = fleet.battery_power_w.get(self._battery_id) if fleet else None
        attributes: dict[str, Any] = {
            "battery_id": self._battery_id,
            "battery_name": self._battery_name,
            "inverter_id": self._inverter_id,
            "advisory_only": self._advisory_only(),
            "forecast": self._fleet_forecast(lambda f: f.battery_power_w.get(self._battery_id)),
        }
        if fleet is None or power is None:
            return attributes
        # What the executor would command now: an interval with batteries working
        # against each other is held idle rather than dispatched.
        setpoint = 0.0 if fleet.opposing_flow else power
        if fleet.opposing_flow:
            action = "held"
        elif setpoint > OPPOSING_FLOW_TOLERANCE_W:
            action = "discharge"
        elif setpoint < -OPPOSING_FLOW_TOLERANCE_W:
            action = "charge"
        else:
            action = "idle"
        attributes.update(
            {"setpoint_w": setpoint, "action": action, "opposing_flow": fleet.opposing_flow}
        )
        return attributes


class FleetBatterySocSensor(FleetSensor):
    """One battery's planned state of charge."""

    _attr_translation_key = "fleet_battery_soc"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: EmhassCoordinator, battery: Battery) -> None:
        super().__init__(coordinator, f"{battery.id}_planned_soc")
        self._battery_id = battery.id
        self._battery_name = battery.name or battery.id
        self._capacity_wh = battery.capacity_wh
        self._soc_entity = battery.soc_entity
        self._attr_translation_placeholders = {"battery": self._battery_name}

    @property
    def native_value(self) -> float | None:
        fleet = self._fleet_now()
        soc = fleet.battery_soc.get(self._battery_id) if fleet else None
        return None if soc is None else round(soc * 100.0, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "battery_id": self._battery_id,
            "battery_name": self._battery_name,
            "capacity_wh": self._capacity_wh,
            "measured_entity": self._soc_entity,
            "forecast": self._fleet_forecast(
                lambda f: (
                    round(f.battery_soc[self._battery_id] * 100.0, 1)
                    if self._battery_id in f.battery_soc
                    else None
                )
            ),
        }


class FleetInverterPowerSensor(FleetSensor):
    """One inverter's planned AC power, and the PV it carries."""

    _attr_translation_key = "fleet_inverter_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: EmhassCoordinator, inverter: Inverter) -> None:
        super().__init__(coordinator, f"{inverter.id}_planned_power")
        self._inverter_id = inverter.id
        self._inverter_name = inverter.name or inverter.id
        self._attr_translation_placeholders = {"inverter": inverter.name or inverter.id}

    @property
    def native_value(self) -> float | None:
        fleet = self._fleet_now()
        return fleet.inverter_power_w.get(self._inverter_id) if fleet else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        fleet = self._fleet_now()
        attributes: dict[str, Any] = {
            "inverter_id": self._inverter_id,
            "inverter_name": self._inverter_name,
            "forecast": self._fleet_forecast(lambda f: f.inverter_power_w.get(self._inverter_id)),
        }
        if fleet is not None and self._inverter_id in fleet.pv_power_w:
            attributes["pv_power_w"] = fleet.pv_power_w[self._inverter_id]
        return attributes


class FleetOpposingFlowSensor(FleetSensor):
    """Where the plan has one battery charging while another discharges.

    Such intervals are held idle rather than dispatched. The plan's warnings
    ride along here, where the user building automations will look.
    """

    _attr_translation_key = "fleet_opposing_flow"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, "fleet_opposing_flow")

    @property
    def native_value(self) -> float | None:
        fleet = self._fleet_now()
        return fleet.opposing_flow_w if fleet else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        plan = self.coordinator.fleet_plan()
        flagged = (
            [
                row.timestamp.isoformat()
                for row in plan.rows
                if row.fleet is not None and row.fleet.opposing_flow
            ]
            if plan
            else []
        )
        return {
            "flagged_intervals": flagged,
            "flagged_count": len(flagged),
            "warnings": list(plan.warnings) if plan else [],
        }


class NetworkTariffStatusSensor(EmhassEntity, SensorEntity):
    """Whether the network tariff is set up and doing its job.

    ``not_configured`` -- no profile selected; ``profile_error`` -- one is
    selected but could not be resolved (see the log); ``peak_tracking_off`` --
    it has a demand charge but no grid-import energy meter, so the peak is
    not tracked; ``demand_charge_not_priced`` -- the demand charge cannot be
    priced yet (usually an EMHASS release too old); ``active`` -- everything
    it defines works.
    """

    _attr_translation_key = NETWORK_TARIFF_STATUS_KEY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        NETWORK_STATUS_NOT_CONFIGURED,
        NETWORK_STATUS_PROFILE_ERROR,
        NETWORK_STATUS_PEAK_TRACKING_OFF,
        NETWORK_STATUS_NOT_PRICED,
        NETWORK_STATUS_ACTIVE,
    ]

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, NETWORK_TARIFF_STATUS_KEY)

    @property
    def native_value(self) -> str:
        coordinator = self.coordinator
        if not coordinator.config.network.key:
            return NETWORK_STATUS_NOT_CONFIGURED
        calendar = coordinator.network_calendar
        if calendar is None:
            return NETWORK_STATUS_PROFILE_ERROR
        if calendar.demand_charges and not coordinator.peak_trackers:
            return NETWORK_STATUS_PEAK_TRACKING_OFF
        pricing = coordinator.demand_charge_pricing(dt_util.utcnow())
        if pricing is not None and pricing.effective_rate_per_kw is None:
            return NETWORK_STATUS_NOT_PRICED
        return NETWORK_STATUS_ACTIVE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        coordinator = self.coordinator
        calendar = coordinator.network_calendar
        pricing = coordinator.demand_charge_pricing(dt_util.utcnow())
        return {
            "not_priced_reason": pricing.reason if pricing else None,
            "profile": coordinator.config.network.key or None,
            "bands": len(calendar.bands) if calendar else 0,
            "demand_charges": len(calendar.demand_charges) if calendar else 0,
            "peak_trackers": len(coordinator.peak_trackers),
            "holiday_lookup_degraded": coordinator.holiday_cache.degraded,
        }


class DemandChargeRateSensor(EmhassEntity, SensorEntity):
    """The effective ``capacity_cost_per_kw`` a network profile's demand
    charge prices out to, or 0 with the reason it isn't priced right now.

    Reads no plan and no tracker -- see ``EmhassCoordinator.demand_charge_pricing``
    -- because the arithmetic depends only on the profile, the backend
    version and today's date, all of which change too rarely to need the
    tracker's own publish cadence. Refreshes on the coordinator's clock tick
    like ``NetworkTariffBandSensor``, for the same reason: the answer can
    change (a month rolling over changes ``days_in_period``; an add-on
    restart changes the backend version) with no new plan at all.
    """

    _attr_translation_key = DEMAND_CHARGE_RATE_KEY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EmhassCoordinator) -> None:
        super().__init__(coordinator, DEMAND_CHARGE_RATE_KEY)
        self._attr_native_unit_of_measurement = f"{coordinator.hass.config.currency}/kW"

    @property
    def _pricing(self) -> DemandChargePricing | None:
        return self.coordinator.demand_charge_pricing(dt_util.utcnow())

    @property
    def available(self) -> bool:
        return self._pricing is not None

    @property
    def native_value(self) -> float:
        pricing = self._pricing
        return (
            round(pricing.effective_rate_per_kw, 4)
            if pricing and pricing.effective_rate_per_kw
            else 0.0
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        pricing = self._pricing
        if pricing is None:
            return None
        attributes: dict[str, Any] = {
            "sheet_rate": pricing.sheet_rate,
            "rate_basis": pricing.rate_basis,
            "aggregate": pricing.aggregate,
            "n": pricing.n,
            "active": pricing.effective_rate_per_kw is not None,
            "masked": pricing.windowed,
            "reason": pricing.reason,
        }
        if len(pricing.components) > 1:
            attributes["components"] = [
                {
                    "name": component.name,
                    "sheet_rate": component.sheet_rate,
                    "effective_rate": (
                        round(component.effective_rate_per_kw, 4)
                        if component.effective_rate_per_kw is not None
                        else None
                    ),
                    "rate_basis": component.rate_basis,
                    "aggregate": component.aggregate,
                    "n": component.n,
                    "windowed": component.windowed,
                    "reason": component.reason,
                }
                for component in pricing.components
            ]
        tier = self._tier()
        if tier is not None:
            attributes["tier_limit_kw"], attributes["rate_above"] = tier
        return attributes

    def _tier(self) -> tuple[float, float] | None:
        """(limit kW, rate above it) when the profile prices a progressive tier.

        Such a profile sends two components -- rate 1, then rate 2 - rate 1 on
        a peak floored at the limit (``DemandCharge.min_peak_kw``) -- so the
        operator's rate 2 is the two sheet rates added back together.
        """
        calendar = self.coordinator.network_calendar
        pricing = self._pricing
        if calendar is None or pricing is None or len(calendar.demand_charges) != 2:
            return None
        base, upper = calendar.demand_charges
        if upper.min_peak_kw <= 0 or base.rate_per_kw is None or upper.rate_per_kw is None:
            return None
        return upper.min_peak_kw, base.rate_per_kw + upper.rate_per_kw


class PhaseHeadroomSensor(EmhassEntity, SensorEntity):
    """How much symmetric charging the main fuse's worst phase has room for.

    With the battery's own charge taken back out, so it reads the same whether
    the battery is charging or not: the total a battery, a three-phase EV
    charger or both together may draw right now. Negative means a phase is
    already past its limit by that much, before any charging at all.

    Meant for automations as much as for reading -- a charger automation the
    companion does not drive can hold back by it -- so it follows the meter,
    not the plan's cadence.
    """

    _attr_translation_key = PHASE_HEADROOM_KEY
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: EmhassCoordinator, phase_guard: PhaseGuard) -> None:
        super().__init__(coordinator, PHASE_HEADROOM_KEY)
        self.phase_guard = phase_guard

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.phase_guard.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self.phase_guard.available

    @property
    def native_value(self) -> float | None:
        headroom = self.phase_guard.headroom_w
        # Tens of watts: a P1 meter reports every second, and a state that
        # changes on every reading is recorder churn with no information in it.
        return None if headroom is None else round(headroom, -1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.phase_guard.as_attributes()


class PeakSensorBase(EmhassEntity, SensorEntity):
    """Shared plumbing for the demand-charge peak tracker's two sensors.

    Subscribes to the tracker rather than to the coordinator, for the same
    reason ``SavingsSensorBase`` does: a meter tick is not an optimisation,
    and a peak that only updated once per solve would lag the real one by up
    to an MPC interval.
    """

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EmhassCoordinator, peak_tracker: PeakTracker, key: str) -> None:
        super().__init__(coordinator, key)
        self.peak_tracker = peak_tracker

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        trackers = self.coordinator.peak_trackers or [self.peak_tracker]
        for tracker in trackers:
            self.async_on_remove(tracker.async_add_listener(self.async_write_ha_state))


class PeriodPeakSensor(PeakSensorBase):
    """The billed demand-charge aggregate so far this billing period."""

    _attr_translation_key = PERIOD_PEAK_KEY

    def __init__(self, coordinator: EmhassCoordinator, peak_tracker: PeakTracker) -> None:
        super().__init__(coordinator, peak_tracker, PERIOD_PEAK_KEY)

    @property
    def native_value(self) -> float:
        return round(self.peak_tracker.current_aggregate_kw, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        tracker = self.peak_tracker
        attributes: dict[str, Any] = {
            "period": tracker.period_key,
            "days_remaining": tracker.days_remaining,
            "floor_kw": round(tracker.floor_kw, 3),
            "contributing_intervals": [
                {
                    "start": dt_util.as_local(interval.start).isoformat(),
                    "local_day": interval.local_day,
                    "kw": round(interval.kw, 3),
                }
                for interval in tracker.contributing_intervals
            ],
        }
        trackers = self.coordinator.peak_trackers
        calendar = self.coordinator.network_calendar
        if len(trackers) > 1 and calendar is not None:
            attributes["components"] = [
                {
                    "name": (
                        calendar.demand_charges[i].name
                        if i < len(calendar.demand_charges)
                        else None
                    ),
                    "aggregate_kw": round(component.current_aggregate_kw, 3),
                    "floor_kw": round(component.floor_kw, 3),
                    "contributing_intervals": [
                        {
                            "start": dt_util.as_local(interval.start).isoformat(),
                            "local_day": interval.local_day,
                            "kw": round(interval.kw, 3),
                        }
                        for interval in component.contributing_intervals
                    ],
                }
                for i, component in enumerate(trackers)
            ]
        return attributes


class PeakHeadroomSensor(PeakSensorBase):
    """How much more can be drawn right now before a new peak raises the bill.

    The one sensor of this pair meant for automations more than for reading:
    "hold the EV charger back" needs a live number, not the plan's own
    quarter-hourly cadence. There is no metered live grid-import reading
    anywhere in this integration, though (the tracker's own meter accumulates
    energy, and calling its ``take()`` from here would double-count against
    the tracker) -- so "current draw" is read off the plan's own ``p_grid`` at
    ``now``, the same figure ``grid_forecast`` already publishes. That lags a
    real load spike by up to an MPC interval, which is an approximation worth
    stating rather than a claim of real-time accuracy.

    For K>1 the native value is the **minimum** headroom among components
    whose window contains now -- at night Dala's constraint is låglast, not
    höglast.
    """

    _attr_translation_key = PEAK_HEADROOM_KEY

    def __init__(self, coordinator: EmhassCoordinator, peak_tracker: PeakTracker) -> None:
        super().__init__(coordinator, peak_tracker, PEAK_HEADROOM_KEY)

    @property
    def _current_draw_kw(self) -> float | None:
        data = self.coordinator.data
        row = data.plan.row_at(dt_util.utcnow()) if data.plan else None
        if row is None or row.p_grid is None:
            return None
        # Export (negative p_grid) never eats into demand-charge headroom --
        # the charge is on import power only.
        return max(row.p_grid, 0.0) / 1000.0

    @property
    def available(self) -> bool:
        return self._current_draw_kw is not None

    @property
    def native_value(self) -> float | None:
        draw_kw = self._current_draw_kw
        if draw_kw is None:
            return None
        trackers = self.coordinator.peak_trackers
        calendar = self.coordinator.network_calendar
        if len(trackers) <= 1 or calendar is None:
            return round(self.peak_tracker.headroom_kw(draw_kw), 3)
        now = dt_util.utcnow()
        in_window = [
            tracker.headroom_kw(draw_kw)
            for index, tracker in enumerate(trackers)
            if calendar.in_demand_window(now, self.coordinator.holiday_cache, index=index)
        ]
        if not in_window:
            # Outside every window: no demand charge bites right now.
            return None
        return round(min(in_window), 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        draw_kw = self._current_draw_kw
        trackers = self.coordinator.peak_trackers
        calendar = self.coordinator.network_calendar
        if draw_kw is None or len(trackers) <= 1 or calendar is None:
            return None
        now = dt_util.utcnow()
        return {
            "components": [
                {
                    "name": (
                        calendar.demand_charges[i].name
                        if i < len(calendar.demand_charges)
                        else None
                    ),
                    "in_window": calendar.in_demand_window(
                        now, self.coordinator.holiday_cache, index=i
                    ),
                    "headroom_kw": round(tracker.headroom_kw(draw_kw), 3),
                }
                for i, tracker in enumerate(trackers)
            ]
        }


# --- Cost and savings ---------------------------------------------------------
#
# These read the tracker rather than the plan, so they are not
# CoordinatorEntity-driven like everything above: a meter tick is not an
# optimisation, and waiting for the next solve to publish a cost would leave
# the day's money a quarter of an hour stale for no reason. See metering.py.


def _round(value: float | None, digits: int = 3) -> float | None:
    """Attribute-friendly rounding.

    Raw accumulator floats carry a dozen meaningless digits; publishing them
    makes an attribute dump unreadable and every state write a diff.
    """
    return None if value is None else round(value, digits)


@dataclass(frozen=True, kw_only=True)
class SavingsSensorDescription(SensorEntityDescription):
    """Describes a sensor derived from the day's ledger."""

    value_fn: Callable[[Ledger], float]
    attrs_fn: Callable[[Ledger], dict[str, Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class ForecastSensorDescription(SensorEntityDescription):
    """Describes a sensor derived from pricing the plan ahead."""

    value_fn: Callable[[Forecast], float]
    attrs_fn: Callable[[Forecast], dict[str, Any]] | None = None


def _cost_attributes(ledger: Ledger) -> dict[str, Any]:
    return {
        "import_spend": _round(ledger.import_spend, 2),
        "export_income": _round(ledger.export_income, 2),
        "import_kwh": _round(ledger.imported_kwh),
        "export_kwh": _round(ledger.exported_kwh),
        "average_import_price": _round(ledger.average_import_price, 4),
        "average_export_price": _round(ledger.average_export_price, 4),
        # Non-zero means the day is understated: energy flowed while no price
        # was known for it. Published rather than hidden so an incomplete day
        # is visibly incomplete.
        "unpriced_kwh": _round(ledger.unpriced_kwh),
    }


def _savings_attributes(ledger: Ledger) -> dict[str, Any]:
    """Everything needed to check the headline by hand.

    A savings figure nobody can reconstruct is a savings figure nobody
    believes, so all three worlds and every input to them are here.
    """
    return {
        "actual_cost": _round(ledger.actual_cost, 2),
        "baseline_cost_grid_only": _round(ledger.grid_only_cost, 2),
        "baseline_cost_solar_only": _round(ledger.solar_only_baseline_cost, 2),
        "modeled_cost_solar_only": _round(ledger.solar_only_cost, 2),
        "solar_only_baseline_method": (
            "load_minus_pv_model" if ledger.battery_enabled else "measured_grid_without_battery"
        ),
        "solar_savings": _round(ledger.solar_savings, 2),
        "battery_savings": _round(ledger.battery_savings, 2),
        "battery_enabled": ledger.battery_enabled,
        "accounting_difference": _round(ledger.accounting_difference, 2),
        "source_intervals_reconciled": False,
        "storage_carry": _round(ledger.storage_carry, 2),
        "savings_excl_carry": _round(ledger.savings_excl_carry, 2),
        "import_kwh": _round(ledger.imported_kwh),
        "export_kwh": _round(ledger.exported_kwh),
        "solar_kwh": _round(ledger.pv_kwh),
        "house_load_kwh": _round(ledger.house_load_kwh),
        "battery_charge_kwh": _round(ledger.battery_charge_kwh),
        "battery_discharge_kwh": _round(ledger.battery_discharge_kwh),
        "self_sufficiency_percent": _round(ledger.self_sufficiency, 1),
        "unpriced_kwh": _round(ledger.unpriced_kwh),
        # Zero unless a measured house-load sensor disagrees with the energy
        # balance the other meters imply. The first thing to look at when a
        # number seems wrong -- see docs/savings.md.
        "balance_residual_kwh": _round(ledger.balance_residual_kwh),
    }


def _solar_attributes(ledger: Ledger) -> dict[str, Any]:
    return {
        "solar_kwh": _round(ledger.pv_kwh),
        "house_load_kwh": _round(ledger.house_load_kwh),
        "baseline_cost_grid_only": _round(ledger.grid_only_cost, 2),
        "baseline_cost_solar_only": _round(ledger.solar_only_baseline_cost, 2),
        "modeled_cost_solar_only": _round(ledger.solar_only_cost, 2),
        "accounting_difference": _round(ledger.accounting_difference, 2),
        "self_sufficiency_percent": _round(ledger.self_sufficiency, 1),
    }


def _battery_attributes(ledger: Ledger) -> dict[str, Any]:
    """The battery's own working, including the spread it actually captured.

    ``average_charge_price`` against ``average_discharge_price`` is the gross
    spread; the saving is that spread net of the round-trip loss below it,
    which is why both are here beside the headline rather than instead of it.
    """
    return {
        "battery_enabled": ledger.battery_enabled,
        "accounting_difference": _round(ledger.accounting_difference, 2),
        "source_intervals_reconciled": False,
        "battery_charge_kwh": _round(ledger.battery_charge_kwh),
        "battery_discharge_kwh": _round(ledger.battery_discharge_kwh),
        "round_trip_loss_kwh": _round(
            max(ledger.battery_charge_kwh - ledger.battery_discharge_kwh, 0.0)
        ),
        "average_charge_price": _round(ledger.average_charge_price, 4),
        "average_discharge_price": _round(ledger.average_discharge_price, 4),
        "storage_carry": _round(ledger.storage_carry, 2),
        "stored_start_kwh": _round(ledger.stored_start_kwh),
        "stored_now_kwh": _round(ledger.stored_now_kwh),
    }


SAVINGS_SENSORS: tuple[SavingsSensorDescription, ...] = (
    SavingsSensorDescription(
        key=SAVINGS_KEY_COST_TODAY,
        translation_key=SAVINGS_KEY_COST_TODAY,
        value_fn=lambda ledger: ledger.actual_cost,
        attrs_fn=_cost_attributes,
    ),
    SavingsSensorDescription(
        key=SAVINGS_KEY_SAVINGS_TODAY,
        translation_key=SAVINGS_KEY_SAVINGS_TODAY,
        value_fn=lambda ledger: ledger.total_savings,
        attrs_fn=_savings_attributes,
    ),
    SavingsSensorDescription(
        key=SAVINGS_KEY_SOLAR_TODAY,
        translation_key=SAVINGS_KEY_SOLAR_TODAY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda ledger: ledger.solar_savings,
        attrs_fn=_solar_attributes,
    ),
    SavingsSensorDescription(
        key=SAVINGS_KEY_BATTERY_TODAY,
        translation_key=SAVINGS_KEY_BATTERY_TODAY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda ledger: ledger.battery_savings,
        attrs_fn=_battery_attributes,
    ),
)


def _forecast_attributes(forecast: Forecast) -> dict[str, Any]:
    return {
        "hours_covered": _round(forecast.hours, 2),
        # False when the plan's horizon is shorter than the window asked for.
        # The sensor reports what the plan does cover rather than extrapolating
        # it, so this is what says the number is not a whole day.
        "covers_full_window": forecast.complete,
        "window_start": forecast.start.isoformat(),
        "window_end": forecast.end.isoformat(),
        "actual_cost": _round(forecast.actual_cost, 2),
        "baseline_cost_grid_only": _round(forecast.grid_only_cost, 2),
        "baseline_cost_solar_only": _round(forecast.solar_only_baseline_cost, 2),
        "modeled_cost_solar_only": _round(forecast.solar_only_cost, 2),
        "battery_enabled": forecast.battery_enabled,
        "solar_savings": _round(forecast.solar_savings, 2),
        "battery_savings": _round(forecast.battery_savings, 2),
        "storage_carry": _round(forecast.storage_carry, 2),
        "import_kwh": _round(forecast.import_kwh),
        "export_kwh": _round(forecast.export_kwh),
        "solar_kwh": _round(forecast.pv_kwh),
        "house_load_kwh": _round(forecast.load_kwh),
        # Planned cost and savings per clock hour. A single total cannot show
        # *why* a night is expensive or which hours the solar/battery earned
        # their keep; this is the shape a card draws.
        "hourly_cost": [
            {"time": when.isoformat(), "value": round(cost, 3)}
            for when, cost, _savings in forecast.hourly
        ],
        "hourly_savings": [
            {"time": when.isoformat(), "value": round(savings, 3)}
            for when, _cost, savings in forecast.hourly
        ],
    }


FORECAST_SENSORS: tuple[ForecastSensorDescription, ...] = (
    ForecastSensorDescription(
        key=SAVINGS_KEY_FORECAST_COST,
        translation_key=SAVINGS_KEY_FORECAST_COST,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda forecast: forecast.actual_cost,
        attrs_fn=_forecast_attributes,
    ),
    ForecastSensorDescription(
        key=SAVINGS_KEY_FORECAST_SAVINGS,
        translation_key=SAVINGS_KEY_FORECAST_SAVINGS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda forecast: forecast.total_savings,
        attrs_fn=_forecast_attributes,
    ),
)


class SavingsSensorBase(EmhassEntity, SensorEntity):
    """Shared plumbing for anything measured in money.

    The unit is Home Assistant's own configured currency rather than anything
    this integration knows. The tariff is composed from the user's own price
    entity and their own multipliers and adders; nothing upstream of here ever
    says what currency those are in, and asking again on the cost tracking
    screen would be asking a question Home Assistant has already answered.
    """

    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EmhassCoordinator, tracker: SavingsTracker, key: str) -> None:
        super().__init__(coordinator, key)
        self.tracker = tracker
        self._attr_native_unit_of_measurement = coordinator.hass.config.currency

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.tracker.async_add_listener(self.async_write_ha_state))


class SavingsSensor(SavingsSensorBase):
    """One figure from the day's ledger.

    ``TOTAL`` with an explicit ``last_reset`` rather than ``TOTAL_INCREASING``:
    savings can fall within a day (an hour of buying at the peak while the
    battery sat idle) and the cost sensor goes down every time the house
    exports, so a monotonic state class would read each of those as a meter
    reset and start the day over.

    That pairing is also what makes Home Assistant keep the per-day history
    itself, in its own long-term statistics -- which is why this feature ships
    no history of its own. Month and year totals come from the statistics card
    for free, and a second accumulator that could drift from the first would be
    a support burden for no new information.
    """

    entity_description: SavingsSensorDescription
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(
        self,
        coordinator: EmhassCoordinator,
        tracker: SavingsTracker,
        description: SavingsSensorDescription,
        battery_names: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(coordinator, tracker, description.key)
        self.entity_description = description
        self._battery_names = battery_names or {}

    @property
    def last_reset(self) -> datetime | None:
        """Local midnight of the day the ledger is accumulating.

        Derived from the ledger's own recorded day rather than from "today",
        so it stays right across the rollover and across a restart that
        restored a ledger written before midnight.
        """
        try:
            day = date.fromisoformat(self.tracker.ledger.day)
        except ValueError:
            return None
        return dt_util.start_of_local_day(day)

    @property
    def native_value(self) -> float:
        return round(self.entity_description.value_fn(self.tracker.ledger), 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is None:
            return None
        attributes = self.entity_description.attrs_fn(self.tracker.ledger)
        # Which entity, and which shape, answered for each quantity. A metered
        # source is exact; an integrated power sensor is only as good as its
        # update rate, and the difference is not visible anywhere else.
        attributes["sources"] = self.tracker.meters.describe()
        # The per-battery split, for the dashboard; only on a multi-battery site.
        if self.entity_description.key == SAVINGS_KEY_SAVINGS_TODAY:
            attributes["period_totals"] = self.tracker.period_totals
            if self.tracker.meters.battery_ids:
                attributes["batteries"] = [
                    {
                        "id": battery_id,
                        "name": self._battery_names.get(battery_id, battery_id),
                        "charged_kwh": round(kwh[0], 4),
                        "discharged_kwh": round(kwh[1], 4),
                    }
                    for battery_id in self.tracker.meters.battery_ids
                    for kwh in [self.tracker.ledger.battery_kwh.get(battery_id, [0.0, 0.0])]
                ]
        return attributes


class BatteryEnergySensor(SavingsSensorBase):
    """One battery's charge or discharge energy today, on a multi-battery site.

    The savings and total-energy sensors already cover the whole fleet; these
    show how that energy split between the batteries.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        coordinator: EmhassCoordinator,
        tracker: SavingsTracker,
        battery_id: str,
        battery_name: str,
        index: int,
    ) -> None:
        kind = "discharged" if index else "charged"
        super().__init__(coordinator, tracker, f"{battery_id}_{kind}_today")
        self._battery_id = battery_id
        self._index = index
        self._attr_translation_key = f"fleet_battery_{kind}_today"
        self._attr_translation_placeholders = {"battery": battery_name}
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    @property
    def last_reset(self) -> datetime | None:
        try:
            day = date.fromisoformat(self.tracker.ledger.day)
        except ValueError:
            return None
        return dt_util.start_of_local_day(day)

    @property
    def native_value(self) -> float:
        own = self.tracker.ledger.battery_kwh.get(self._battery_id)
        return round(own[self._index], 4) if own else 0.0


class SavingsForecastSensor(SavingsSensorBase):
    """One figure from pricing the plan ahead.

    No device class: Home Assistant only allows ``MONETARY`` with a ``TOTAL``
    state class, and this is not a total of anything -- it is an estimate of a
    window that moves with every run. It carries the currency as its unit and
    leaves it there.
    """

    entity_description: ForecastSensorDescription
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: EmhassCoordinator,
        tracker: SavingsTracker,
        description: ForecastSensorDescription,
    ) -> None:
        super().__init__(coordinator, tracker, description.key)
        self.entity_description = description

    @property
    def _forecast(self) -> Forecast | None:
        return self.tracker.forecast(timedelta(hours=SAVINGS_FORECAST_HOURS))

    @property
    def available(self) -> bool:
        # Unlike the rest of this device, which stays readable on purpose: an
        # estimate with no plan behind it is not stale, it does not exist, and
        # publishing a zero would read as "this day is free".
        return self._forecast is not None

    @property
    def native_value(self) -> float | None:
        forecast = self._forecast
        return None if forecast is None else round(self.entity_description.value_fn(forecast), 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        forecast = self._forecast
        if forecast is None or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(forecast)
