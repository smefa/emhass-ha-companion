"""Reading the house's own meters, and keeping the day's ledger.

Copyright (C) 2026 Tomas Smedberg.

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version. It is distributed without any warranty; see the LICENSE file at
the repository root for the full terms.

The Home Assistant half of the savings feature: subscriptions, unit handling,
persistence and the midnight rollover. All the money lives in :mod:`savings`,
which knows nothing about any of this.

Settling happens on **every state change of every source**, and on a
five-minute clock tick besides (``SETTLE_MINUTES``). Two things depend on
that resolution:

* ``max(net, 0)`` is only exact when the interval is short. Over a
  quarter-hour bucket, a house that imported for five minutes and exported for
  ten nets out to a single direction and the other side's money vanishes.
* Power integration is split at billing boundaries. Energy-counter updates
  can cover older spans, however: reading every meter on an event does not
  synchronise their measurement intervals. Counterfactual costs remain an
  estimate, explicitly reported as unreconciled in the sensor attributes.

Writing four sensor states on every meter update would be a different problem,
so publication is throttled separately (see ``_PUBLISH_INTERVAL``); the ledger
underneath is always current.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from .configuration import EmhassConfig
from .const import (
    CONF_BATTERY_CHARGE_ENERGY_ENTITY,
    CONF_BATTERY_DISCHARGE_ENERGY_ENTITY,
    CONF_BATTERY_POWER_ENTITY,
    CONF_GRID_EXPORT_ENERGY_ENTITY,
    CONF_GRID_IMPORT_ENERGY_ENTITY,
    CONF_METERING,
    CONF_METERING_ENABLED,
    CONF_PV_ENERGY_ENTITY,
    CONF_SOC_ENTITY,
    DOMAIN,
)
from .energy_counter import advance_counter
from .fleet import PRIMARY_BATTERY_ID
from .savings import (
    DailySummary,
    Forecast,
    IntervalEnergy,
    Ledger,
    Prices,
    forecast_costs,
    merge_interval_energy,
    summarize_history,
)

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION = 1

_PUBLISH_INTERVAL = timedelta(seconds=60)
"""How often the sensors are allowed to be rewritten.

The ledger updates on every meter tick; only publication is rate-limited.
Sixty seconds keeps the number feeling live without turning four monetary
sensors into a few hundred thousand recorder rows a day -- and a further
"did anything actually move" check below suppresses the quiet hours entirely.
"""

_PUBLISH_THRESHOLD = 0.005
"""Smallest change in any published figure worth a state write. Below the
second decimal every sensor here displays at, so nothing visible is lost, and
it is what stops a sleeping house writing an identical number all night."""

_SAVE_DELAY = 120
"""Seconds to coalesce ledger writes over. The ledger is rebuildable from the
meters within a day, so losing the last two minutes of it to a hard power cut
is not worth writing ``.storage`` on every meter tick."""

_RESTORE_MAX_GAP = timedelta(minutes=15)
"""How long a downtime may be before meter movement across it is disowned.

Under this, the energy is credited at the price in force when Home Assistant
came back -- a small error over a short gap, and much better than losing it.
Over it, there is no honest price to use (the gap likely spans an hour
boundary, possibly several), so the energy is counted into ``unpriced_kwh``
and left uncosted rather than priced at whatever the tariff happens to say now.
"""

_MAX_POWER_KW = 60.0
"""Upper sanity bound for a single residential meter reading, in kW.

Catches inverter/Modbus reconnect glitches (such as 65535 W sentinels or
wrong-unit spikes) before they can poison a day's ledger.
"""

_MIN_ENERGY_STEP_KWH = 15.0
"""Minimum single-step energy delta allowed even over very short intervals.

Quantised or burst-reporting energy counters can legitimately jump several kWh
between closely spaced events, while a true glitch (100+ kWh in seconds) is
rejected without advancing the baseline.
"""

_ALIGN_WINDOW = timedelta(seconds=60)
"""Window over which asynchronous energy-counter deltas are coalesced.

When a site has a battery and at least one cumulative energy counter, PV and
battery-charge counters often report seconds apart on independent polls.
Coalescing deltas within the same price period before calling ``Ledger.record``
keeps PV-surplus charging aligned with PV production instead of falling back to
the grid buy price.
"""

_MAX_HISTORY_DAYS = 1095
"""Maximum number of frozen daily rollups retained in ``.storage`` (~3 years)."""


SETTLE_MINUTES = tuple(range(0, 60, 5))
"""Minutes past the hour to settle on even when no source has moved.

State changes alone are not enough. Home Assistant reports a change only when
the value changes, so a steady load can leave a power sensor silent for longer
than ``_RESTORE_MAX_GAP`` -- and that span is then discarded as an outage.
And a boundary is only as sharp as the readings either side of it: every
billing boundary in use (an hour, a quarter-hour price or demand interval,
midnight) falls on one of these minutes, so a tick lands on each of them."""


def _as_float(state: State | None) -> float | None:
    """A finite numeric state, or None for anything that is not one.

    ``float()`` takes ``"nan"`` and ``"inf"`` too; either would poison every
    total it is added to for the rest of the day.
    """
    if state is None or state.state in ("unknown", "unavailable", "", "none", "None"):
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _energy_kwh(state: State | None) -> float | None:
    """A meter reading normalised to kWh.

    Unit conversion rather than an assumption: ``total_increasing`` energy
    sensors are published in Wh, kWh and MWh by different integrations, and a
    Wh meter read as kWh is a thousandfold error in the user's favour, which is
    exactly the kind of wrong nobody reports. A sensor carrying no unit at all
    is taken at face value as kWh -- the overwhelmingly common case for a
    hand-built template sensor, and the only guess available.
    """
    if (value := _as_float(state)) is None or state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit in (None, "", UnitOfEnergy.KILO_WATT_HOUR):
        return value
    try:
        return EnergyConverter.convert(value, unit, UnitOfEnergy.KILO_WATT_HOUR)
    except (ValueError, TypeError, HomeAssistantError):
        return None


def _power_kw(state: State | None) -> float | None:
    """A power reading normalised to kW, sign preserved.

    An unlabelled power sensor is assumed to be watts, the reverse of the
    energy default above and for the same reason: it is what these sensors
    overwhelmingly are.
    """
    if (value := _as_float(state)) is None or state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit in (None, ""):
        return value / 1000.0
    if unit == UnitOfPower.KILO_WATT:
        return value
    try:
        return PowerConverter.convert(value, unit, UnitOfPower.KILO_WATT)
    except (ValueError, TypeError, HomeAssistantError):
        return None


class Meter:
    """One quantity, read from either an energy counter or a power sensor.

    Both shapes are supported because both are what people have. An energy
    counter is strictly better -- the device integrated it at its own full
    resolution and we only difference it -- but plenty of houses only expose
    instantaneous power, and integrating that here is far better than refusing
    to compute anything.
    """

    def __init__(self, entity_id: str, *, kind: str, invert: bool = False) -> None:
        self.entity_id = entity_id
        self.kind = kind
        self.invert = invert
        self._last_value: float | None = None
        self._last_time: datetime | None = None
        self._last_change_time: datetime | None = None
        self._rejected_spike: tuple[float, datetime | None] | None = None

    @property
    def last_time(self) -> datetime | None:
        """When the reading the next :meth:`take` differences from was taken.

        The start of the span the next take's energy covers -- what a caller
        needs to split that energy across a boundary falling inside it.
        """
        return self._last_time

    # -- energy counters ------------------------------------------------------

    def _take_energy_from(self, state: State | None, now: datetime) -> float:
        reading = _energy_kwh(state)
        if reading is None or reading < 0:
            # Unavailable is not zero. Holding the previous reading means the
            # energy that flowed while the meter was out is picked up on the
            # next good sample instead of being lost -- and, because the same
            # branch also refuses to advance ``_last_time``, without pretending
            # it all happened in one instant.
            return 0.0
        obs_time = state.last_updated if state is not None else None
        if self._rejected_spike == (reading, obs_time):
            return 0.0
        new_baseline, moved = advance_counter(self._last_value, reading)
        if moved > 0 and self._last_change_time is not None:
            hours = max((now - self._last_change_time).total_seconds() / 3600, 0.0)
            max_kwh = max(_MIN_ENERGY_STEP_KWH, _MAX_POWER_KW * hours)
            if moved > max_kwh:
                self._rejected_spike = (reading, obs_time)
                _LOGGER.warning(
                    "Ignoring implausible energy jump of %.3f kWh on %s (limit %.3f kWh)",
                    moved,
                    self.entity_id,
                    max_kwh,
                )
                return 0.0
        self._rejected_spike = None
        if self._last_value is None or moved > 0:
            self._last_change_time = now
        self._last_value = new_baseline
        self._last_time = now
        return moved

    def _take_energy(self, hass: HomeAssistant, now: datetime) -> float:
        return self._take_energy_from(hass.states.get(self.entity_id), now)

    def resume_counter(self, historical: Meter, state: State | None, *, now: datetime) -> None:
        """Resume an energy counter at history's accepted high-water baseline.

        Called before live tracking starts. Movement up to the current reading
        belongs to the restart gap, not to a new priced live interval.
        """
        if self.kind != "energy":
            return
        self._last_value = historical._last_value
        self._last_time = now
        self._last_change_time = now
        self._rejected_spike = None
        self._take_energy_from(state, now)

    # -- power sensors --------------------------------------------------------

    def _take_power_from(self, state: State | None, now: datetime) -> float:
        reading = _power_kw(state)
        if reading is not None and abs(reading) > _MAX_POWER_KW:
            _LOGGER.warning(
                "Ignoring implausible power reading of %.3f kW on %s (limit %.1f kW)",
                reading,
                self.entity_id,
                _MAX_POWER_KW,
            )
            reading = None
        previous, since = self._last_value, self._last_time
        self._last_value = reading
        self._last_time = now
        if previous is None or since is None:
            return 0.0
        hours = (now - since).total_seconds() / 3600
        if hours <= 0:
            return 0.0
        if hours > _RESTORE_MAX_GAP.total_seconds() / 3600:
            # A gap this long is a restart or an unavailable sensor, not a
            # steady load. Holding the last power across it would invent
            # kilowatt-hours out of a sensor that was not reporting.
            return 0.0
        return previous * hours

    def _take_power(self, hass: HomeAssistant, now: datetime) -> float:
        return self._take_power_from(hass.states.get(self.entity_id), now)

    # -- shared ---------------------------------------------------------------

    def take_from(self, state: State | None, now: datetime) -> float:
        """:meth:`take`, given an already-known ``State`` instead of a live
        lookup.

        The seam a historical replay walks: the same reset/unit-conversion
        rules, driven from a recorder sample instead of ``hass.states.get``.
        """
        value = (
            self._take_energy_from(state, now)
            if self.kind == "energy"
            else self._take_power_from(state, now)
        )
        return -value if self.invert else value

    def take_signed_from(self, state: State | None, now: datetime) -> tuple[float, float]:
        """:meth:`take_signed`, given an already-known ``State``."""
        value = self.take_from(state, now)
        return max(value, 0.0), max(-value, 0.0)

    def take(self, hass: HomeAssistant, now: datetime) -> float:
        """Energy since the previous take, in kWh, and advance the state."""
        return self.take_from(hass.states.get(self.entity_id), now)

    def take_signed(self, hass: HomeAssistant, now: datetime) -> tuple[float, float]:
        """A signed source split into its two directions, ``(positive, negative)``.

        One sensor, two quantities: a grid meter reporting import as positive
        and export as negative, or a battery power sensor doing the same for
        discharge and charge. Splitting here rather than at the call site keeps
        the sign convention in one place -- and left-Riemann integration means
        the sign is constant across the sub-interval, so the split is exact.
        """
        return self.take_signed_from(hass.states.get(self.entity_id), now)

    def as_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "kind": self.kind,
            "last_value": self._last_value,
            "last_time": self._last_time.isoformat() if self._last_time else None,
        }

    @classmethod
    def seeded(
        cls,
        entity_id: str,
        *,
        kind: str,
        invert: bool = False,
        last_value: float | None,
        last_time: datetime | None,
    ) -> Meter:
        """A meter pre-loaded with a known reading.

        For a historical replay to resume from a gap's own starting point
        rather than baselining blind on its first sample, the way a fresh
        live :class:`Meter` always does.
        """
        meter = cls(entity_id, kind=kind, invert=invert)
        meter._last_value = last_value
        meter._last_time = last_time
        meter._last_change_time = last_time
        return meter

    def pending_gap(self, data: dict[str, Any] | None, *, now: datetime) -> datetime | None:
        """The stored ``last_time``, if :meth:`restore` would disown it right
        now -- else ``None``.

        Read-only mirror of the same gap test :meth:`restore` applies, for a
        caller that needs to know *which* meters have a gap worth
        reconstructing from history before :meth:`restore` mutates anything.
        """
        if not data or data.get("entity_id") != self.entity_id or data.get("kind") != self.kind:
            return None
        raw_time = data.get("last_time")
        when = dt_util.parse_datetime(raw_time) if isinstance(raw_time, str) else None
        if when is None or now - when > _RESTORE_MAX_GAP:
            return when
        return None

    def restore(self, hass: HomeAssistant, data: dict[str, Any] | None, *, now: datetime) -> float:
        """Re-adopt a stored reading, or disown it if too much time has passed.

        Returns the kWh that moved during the downtime and could *not* be
        priced, for the caller to count into ``unpriced_kwh``. Zero when the
        gap was short enough to price at the current tariff, or when nothing
        was restored.

        A current reading still below a retained correction baseline keeps
        that high-water mark even across a long gap, so later recovery cannot
        be counted twice. Its timestamp starts fresh at restoration.

        The entity id is checked as well as the timestamp: a user who repoints
        this quantity at a different meter has a stored reading that is a
        perfectly plausible number from an entirely different counter, and
        differencing across that would book the gap between two unrelated
        meters as an hour's consumption.
        """
        if not data or data.get("entity_id") != self.entity_id or data.get("kind") != self.kind:
            return 0.0
        raw_time = data.get("last_time")
        when = dt_util.parse_datetime(raw_time) if isinstance(raw_time, str) else None
        if when is None or now - when > _RESTORE_MAX_GAP:
            # Too long ago to price. For an energy counter the movement across
            # the gap is still knowable, so it is reported as unpriced rather
            # than dropped silently; for a power sensor there is nothing to
            # report, only a baseline to reset.
            missed = 0.0
            retained = None
            stored = data.get("last_value")
            if self.kind == "energy" and stored is not None:
                current = _energy_kwh(hass.states.get(self.entity_id))
                if current is not None and current >= stored:
                    missed = current - stored
                elif current is not None and current >= 0:
                    accepted, _ = advance_counter(stored, current)
                    if accepted == stored:
                        retained = stored
            self._last_value = retained
            self._last_time = now if retained is not None else None
            self._last_change_time = now if retained is not None else None
            self._rejected_spike = None
            return missed
        self._last_value = data.get("last_value")
        self._last_time = when
        self._last_change_time = when
        self._rejected_spike = None
        return 0.0


_EXTRA_PREFIX = "battery_power:"


@dataclass(slots=True)
class MeterSpec:
    """Which of the user's entities answers for which quantity.

    Built by :func:`build_meters` from the configuration. Every field is
    optional except the grid pair, because everything downstream degrades
    gracefully: no PV meter means no solar/battery split, no battery meters
    means no battery component, and the actual cost is computable from the
    grid alone.
    """

    grid_import: Meter | None = None
    grid_export: Meter | None = None
    pv: Meter | None = None
    battery_charge: Meter | None = None
    battery_discharge: Meter | None = None
    battery_power: Meter | None = None
    house_load: Meter | None = None
    # Power meters of the extra batteries on a fleet site, keyed by battery id.
    # Their flows add to the primary battery's, so the totals cover the fleet.
    extra_battery_power: dict[str, Meter] = field(default_factory=dict)

    @property
    def battery_ids(self) -> tuple[str, ...]:
        """Batteries with their own energy breakdown: only on a fleet site."""
        if not self.extra_battery_power:
            return ()
        primary = (PRIMARY_BATTERY_ID,) if self.battery_power or self.battery_charge else ()
        return (*primary, *self.extra_battery_power)

    def get_meter(self, name: str) -> Meter | None:
        """The meter stored under a ledger/store name, extras included."""
        if name.startswith(_EXTRA_PREFIX):
            return self.extra_battery_power.get(name[len(_EXTRA_PREFIX) :])
        return getattr(self, name)

    def set_meter(self, name: str, meter: Meter) -> None:
        if name.startswith(_EXTRA_PREFIX):
            self.extra_battery_power[name[len(_EXTRA_PREFIX) :]] = meter
        else:
            setattr(self, name, meter)

    @property
    def usable(self) -> bool:
        """Whether the grid side can be settled at all.

        The one hard requirement. Without it there is no actual cost, and
        without an actual cost there is nothing to compare a baseline against.

        Deliberately a *counter* pair with no power-sensor fallback. Anyone
        whose meter only reports instantaneous grid power has already had to
        build a Riemann-sum helper to use Home Assistant's own Energy
        dashboard, so offering a second, worse integration of the same signal
        here would add a field, a code path and a way to be quietly less
        accurate, for a house that does not exist.
        """
        return self.grid_import is not None and self.grid_export is not None

    @property
    def has_solar(self) -> bool:
        return self.pv is not None

    @property
    def has_battery(self) -> bool:
        return (
            self.battery_power is not None
            or (self.battery_charge is not None and self.battery_discharge is not None)
            or bool(self.extra_battery_power)
        )

    def entities(self) -> list[str]:
        return sorted(
            {
                meter.entity_id
                for meter in (
                    self.grid_import,
                    self.grid_export,
                    self.pv,
                    self.battery_charge,
                    self.battery_discharge,
                    self.battery_power,
                    self.house_load,
                    *self.extra_battery_power.values(),
                )
                if meter is not None
            }
        )

    def describe(self) -> dict[str, str]:
        """Which entity and which shape answered for each quantity.

        Published as a sensor attribute. A savings figure nobody can trace back
        to its inputs is a figure nobody will believe, and the difference
        between a metered and an integrated source is exactly the difference
        between "this is exact" and "this is as good as the sensor's update
        rate".
        """
        named = {
            "grid_import": self.grid_import,
            "grid_export": self.grid_export,
            "solar": self.pv,
            "battery_charge": self.battery_charge,
            "battery_discharge": self.battery_discharge,
            "battery_power": self.battery_power,
            "house_load": self.house_load,
        }
        named.update(
            {f"battery_power_{battery_id}": m for battery_id, m in self.extra_battery_power.items()}
        )
        return {
            name: f"{meter.entity_id} ({meter.kind})"
            for name, meter in named.items()
            if meter is not None
        }


def has_grid_import_meter(options: Mapping[str, Any] | None) -> bool:
    """Whether cost tracking is on with a grid-import energy sensor set.

    The same condition ``build_meters`` needs for ``grid_import``; the peak
    tracker (and so the Billing period peak sensor) depends on it.
    """
    metering = (options or {}).get(CONF_METERING) or {}
    return bool(
        metering.get(CONF_METERING_ENABLED, bool(metering))
        and metering.get(CONF_GRID_IMPORT_ENERGY_ENTITY)
    )


def build_meters(
    config: EmhassConfig,
    options: dict[str, Any] | None,
    extra_batteries: Sequence[Any] = (),
) -> MeterSpec:
    """Resolve the configuration into one meter per quantity.

    Two passes, in priority order. First the meters the user picked on the cost
    tracking screen, which are energy counters and therefore exact. Then, for
    any quantity still unanswered, the power sensors the entry already knows
    about for entirely different reasons -- the live PV feed used to correct
    the first forecast timestep, the whole-house sensor behind the net load
    sensor, the battery power sensor the dashboard cards draw.

    That second pass is what makes the feature work out of the box on a house
    that has never opened the new screen. Integrating a power sensor is less
    accurate than differencing a counter, which is why it is second and why
    :meth:`MeterSpec.describe` publishes which one actually answered.

    The grid is deliberately *not* given a fallback: no counter pair means no
    cost tracking. Deriving grid flow from load minus PV minus battery would
    produce a plausible number carrying three sensors' worth of error, on the
    one quantity that has to be right.

    House load has no field of its own on that screen either. The entry
    already asks for a whole-house power sensor for the load forecast, and the
    energy balance covers the houses that have none -- so a sixth question
    would only be asked of people who could already be answered.
    """
    metering = (options or {}).get(CONF_METERING) or {}
    if not metering.get(CONF_METERING_ENABLED, bool(metering)):
        # Off, or never set up. The forecast sensors still work -- they price
        # the plan, not the meters -- so this returns an empty spec rather than
        # nothing at all.
        return MeterSpec()

    def _energy(key: str) -> Meter | None:
        entity_id = metering.get(key)
        return Meter(entity_id, kind="energy") if entity_id else None

    spec = MeterSpec(
        grid_import=_energy(CONF_GRID_IMPORT_ENERGY_ENTITY),
        grid_export=_energy(CONF_GRID_EXPORT_ENERGY_ENTITY),
        pv=_energy(CONF_PV_ENERGY_ENTITY),
        battery_charge=_energy(CONF_BATTERY_CHARGE_ENERGY_ENTITY)
        if config.battery.enabled
        else None,
        battery_discharge=_energy(CONF_BATTERY_DISCHARGE_ENERGY_ENTITY)
        if config.battery.enabled
        else None,
    )

    if spec.pv is None and config.pv_live_entity:
        spec.pv = Meter(config.pv_live_entity, kind="power")
    if config.house_load_total_entity:
        spec.house_load = Meter(config.house_load_total_entity, kind="power")
    if (
        config.battery.enabled
        and spec.battery_charge is None
        and spec.battery_discharge is None
        and config.battery_power_entity
    ):
        # Normalised to EMHASS's convention here and nowhere else: positive is
        # discharge. ``battery_power_invert`` exists precisely because there is
        # no way to tell which way round a battery power sensor is from the
        # sensor itself.
        spec.battery_power = Meter(
            config.battery_power_entity, kind="power", invert=config.battery_power_invert
        )
    # Fleet batteries beyond the first have no energy counters in the form,
    # only a power sensor; each one's signed flow is integrated like the above.
    for battery in extra_batteries:
        if battery.power_entity:
            spec.extra_battery_power[battery.id] = Meter(
                battery.power_entity, kind="power", invert=battery.power_invert
            )
    return spec


def should_align_counters(meters: MeterSpec, *, battery_enabled: bool) -> bool:
    """Whether asynchronous energy-counter deltas should be coalesced over
    ``_ALIGN_WINDOW`` before pricing and PV-vs-grid battery attribution."""
    has_any_battery_meter = (
        meters.has_battery
        or meters.battery_charge is not None
        or meters.battery_discharge is not None
    )
    return (
        battery_enabled
        and has_any_battery_meter
        and any(
            meter is not None and meter.kind == "energy"
            for meter in (
                meters.pv,
                meters.battery_charge,
                meters.battery_discharge,
                meters.grid_import,
                meters.grid_export,
            )
        )
    )


def read_meters(
    meters: MeterSpec, now: datetime, state_of: Callable[[str], State | None]
) -> IntervalEnergy:
    """Take every configured meter once, in the shape :mod:`savings` settles.

    ``state_of`` is the only difference between a live settle and a
    historical replay: ``hass.states.get`` for one, a hold-last recorder
    lookup for the other. Everything else -- which meters are read, how a
    signed battery-power sensor is split, house_load's None-when-unconfigured
    fallback -- lives here once, shared by both.
    """
    imported = (
        meters.grid_import.take_from(state_of(meters.grid_import.entity_id), now)
        if meters.grid_import
        else 0.0
    )
    exported = (
        meters.grid_export.take_from(state_of(meters.grid_export.entity_id), now)
        if meters.grid_export
        else 0.0
    )

    if meters.battery_power is not None:
        # EMHASS's convention throughout this integration: positive is
        # discharge. ``battery_power_invert`` has already been folded into
        # the meter, so the sign here is always the same way round.
        discharge, charge = meters.battery_power.take_signed_from(
            state_of(meters.battery_power.entity_id), now
        )
    else:
        charge = (
            meters.battery_charge.take_from(state_of(meters.battery_charge.entity_id), now)
            if meters.battery_charge
            else 0.0
        )
        discharge = (
            meters.battery_discharge.take_from(state_of(meters.battery_discharge.entity_id), now)
            if meters.battery_discharge
            else 0.0
        )

    by_battery: dict[str, tuple[float, float]] = {}
    if meters.extra_battery_power:
        by_battery[PRIMARY_BATTERY_ID] = (charge, discharge)
    for battery_id, extra in meters.extra_battery_power.items():
        extra_discharge, extra_charge = extra.take_signed_from(state_of(extra.entity_id), now)
        by_battery[battery_id] = (extra_charge, extra_discharge)
        charge += extra_charge
        discharge += extra_discharge

    return IntervalEnergy(
        imported=imported,
        exported=exported,
        pv=meters.pv.take_from(state_of(meters.pv.entity_id), now) if meters.pv else 0.0,
        battery_charge=charge,
        battery_discharge=discharge,
        by_battery=by_battery,
        house_load=(
            meters.house_load.take_from(state_of(meters.house_load.entity_id), now)
            if meters.house_load
            else None
        ),
    )


@dataclass(frozen=True, slots=True)
class GapSeed:
    """One meter's own starting point for a historical replay.

    Mirrors the arguments to :meth:`Meter.seeded` exactly, because that is
    what a replay builds each of its scratch meters from -- never the live
    tracker's own :class:`Meter` objects.
    """

    entity_id: str
    kind: str
    invert: bool
    last_value: float | None
    last_time: datetime


@dataclass(frozen=True, slots=True)
class PendingGapReplay:
    """A restart gap noted at load time, waiting for real prices to replay
    against.

    Captured once in :meth:`SavingsTracker.async_load`, in memory only --
    never persisted, so a second restart before replay runs simply leaves
    today's standing write-off in place rather than compounding anything.
    """

    window_start: datetime
    window_end: datetime
    missed_kwh: float
    seeds: dict[str, GapSeed]
    prepared: bool = False
    history: dict[str, list[State]] | None = None


class SavingsTracker:
    """Keeps the day's ledger current and answers for the forecast.

    Owned by the config entry for its lifetime. The sensors subscribe to it
    rather than to the coordinator, because a meter tick is not an optimisation
    and waiting for the next solve to publish a cost would leave the numbers a
    quarter of an hour stale for no reason.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        meters: MeterSpec,
        *,
        soc_entity: str | None,
        capacity_kwh: float | None,
        storage_batteries: Sequence[tuple[str | None, float | None]] | None = None,
        prices: Callable[[datetime], Prices | None],
        plan_forecast: Callable[[datetime, timedelta], Forecast | None],
        add_price_listener: Callable[[CALLBACK_TYPE], CALLBACK_TYPE],
        battery_enabled: bool = True,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.meters = meters
        self._soc_entity = soc_entity
        self._capacity_kwh = capacity_kwh
        self._storage_batteries = (
            tuple(storage_batteries)
            if storage_batteries is not None
            else ((soc_entity, capacity_kwh),)
        )
        self._storage_scope_changed = False
        self._prices = prices
        self._plan_forecast = plan_forecast
        self._add_price_listener = add_price_listener
        self._battery_enabled = battery_enabled

        self.ledger = Ledger(day=_local_day(dt_util.utcnow()), battery_enabled=battery_enabled)
        self._store: Store[dict[str, Any]] = Store(
            hass, _STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_savings"
        )
        self._listeners: list[CALLBACK_TYPE] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._last_published: datetime | None = None
        self._last_snapshot: tuple[float, ...] = ()
        self._pending_gap: PendingGapReplay | None = None
        self._gap_replay_unsub: CALLBACK_TYPE | None = None
        # The prices in force at the previous settle: the start of the span
        # the next settle records.
        self._span_prices: Prices | None = None
        self._align_counters = should_align_counters(meters, battery_enabled=battery_enabled)
        self._pending_energy: IntervalEnergy | None = None
        self._pending_prices: Prices | None = None
        self._pending_since: datetime | None = None
        self._align_unsub: CALLBACK_TYPE | None = None
        self._history: dict[str, DailySummary] = {}

    # -- lifecycle ------------------------------------------------------------

    async def async_load(self) -> None:
        """Restore the ledger and the meter baselines from the last run."""
        stored = await self._store.async_load()
        now = dt_util.utcnow()
        if not stored:
            self._seed_storage(now)
            return

        self._history = {}
        raw_history = stored.get("history")
        if isinstance(raw_history, list):
            for item in raw_history:
                if (summary := DailySummary.from_dict(item)) is not None:
                    self._history[summary.day] = summary
            self._prune_history()

        raw_ledger = stored.get("ledger")
        ledger = Ledger.from_dict(raw_ledger)
        if stored.get("storage_scope_migration_pending") or self._storage_scope_changed_in(
            stored.get("storage_scope")
        ):
            ledger.stored_start_kwh = None
            ledger.stored_now_kwh = None
            self._storage_scope_changed = True
        today = _local_day(now)
        if ledger.day != today:
            # Home Assistant was down over midnight. Preserve yesterday's saved
            # battery_enabled flag (falling back to current settings only for
            # legacy ledgers that predate it), reconcile against the closing
            # ledger's last saved SOC when its storage scope is unchanged, and
            # freeze the closed day before starting today clean.
            if not isinstance(raw_ledger, Mapping) or "battery_enabled" not in raw_ledger:
                ledger.battery_enabled = self._battery_enabled
            if ledger.battery_enabled and ledger.stored_now_kwh is not None:
                ledger.reconcile_storage(ledger.stored_now_kwh)
            if ledger.day and ledger.day < today:
                self._record_closed_day(ledger)
            ledger = Ledger(
                day=today,
                battery_book_kwh=ledger.battery_book_kwh,
                battery_book_value=ledger.battery_book_value,
                battery_book_value_start=ledger.battery_book_value,
            )
        ledger.battery_enabled = self._battery_enabled
        self.ledger = ledger

        meter_state = stored.get("meters") or {}

        # One pass to see which meters have a gap worth reconstructing, before
        # the restore loop below mutates any of them. A gap is only replayed
        # as a whole: one meter with a fresh baseline (an entity reconfigured
        # mid-gap, say) means mixing a replayed meter with one still carrying
        # a live baseline, which is worse than leaving the lot unpriced.
        gap_seeds: dict[str, GapSeed] = {}
        all_gapped = True
        for name, meter in self._named_meters():
            data = meter_state.get(name)
            when = meter.pending_gap(data, now=now)
            if when is None:
                all_gapped = False
                continue
            gap_seeds[name] = GapSeed(
                entity_id=meter.entity_id,
                kind=meter.kind,
                invert=meter.invert,
                last_value=data.get("last_value"),
                last_time=when,
            )

        unpriced = 0.0
        for name, meter in self._named_meters():
            unpriced += meter.restore(self.hass, meter_state.get(name), now=now)
        if unpriced:
            _LOGGER.debug("Disowning %.3f kWh of meter movement across downtime", unpriced)
            self.ledger.unpriced_kwh += unpriced

        if all_gapped and gap_seeds:
            # Clamped to today: the ledger above already closed out any day
            # this gap crossed into, so there is nothing to replay it against.
            window_start = max(
                min(seed.last_time for seed in gap_seeds.values()),
                dt_util.start_of_local_day(now),
            )
            self._pending_gap = PendingGapReplay(
                window_start=window_start,
                window_end=now,
                missed_kwh=unpriced,
                seeds=gap_seeds,
            )
            from .metering_replay import async_prepare_gap

            self._pending_gap = await async_prepare_gap(self.hass, self.meters, self._pending_gap)
            self._gap_replay_unsub = self._add_price_listener(self._on_coordinator_updated)
            # Covers a reload where prices are already loaded -- otherwise
            # replay would wait for the next coordinator refresh for no
            # reason, even though the data it needs is already sitting there.
            self._on_coordinator_updated()

        self._seed_storage(now)

    def _seed_storage(self, now: datetime) -> None:
        """Fill in the battery's stored energy for whichever ends are missing."""
        stored = self._stored_kwh()
        if stored is None:
            return
        if not self._reconcile_storage_scope(stored, now):
            return
        if self.ledger.stored_start_kwh is None:
            self.ledger.stored_start_kwh = stored
        self.ledger.stored_now_kwh = stored

    def _storage_scope_changed_in(self, previous: Any) -> bool:
        """Whether the persisted ledger used a different set of batteries."""
        if previous is None:
            return len(self._storage_batteries) > 1
        if not isinstance(previous, list) or any(
            not isinstance(item, list) or len(item) != 2 for item in previous
        ):
            return True
        return tuple(tuple(item) for item in previous) != self._storage_batteries

    def _reconcile_storage_scope(self, stored_kwh: float, now: datetime) -> bool:
        """Rebase an old single-battery inventory without booking a false gain."""
        if not self._storage_scope_changed:
            return True
        ledger = self.ledger
        carry = ledger.battery_book_value - ledger.battery_book_value_start
        if ledger.battery_book_kwh is not None and ledger.battery_book_kwh > 0:
            unit_value = ledger.battery_book_value / ledger.battery_book_kwh
            book_value = stored_kwh * unit_value
        elif stored_kwh > 0:
            prices = self._prices(now) or self._span_prices
            if prices is None:
                return False
            book_value = stored_kwh * prices.buy
        else:
            book_value = 0.0
        ledger.battery_book_kwh = stored_kwh
        ledger.battery_book_value = book_value
        ledger.battery_book_value_start = book_value - carry
        ledger.stored_start_kwh = stored_kwh
        ledger.stored_now_kwh = stored_kwh
        self._storage_scope_changed = False
        return True

    @callback
    def async_start(self) -> None:
        """Subscribe to the meters and to midnight."""
        self.async_stop()
        entities = self.meters.entities()
        if self._battery_enabled:
            entities = sorted(
                {
                    *entities,
                    *(entity for entity, _ in self._storage_batteries if entity),
                }
            )
        if entities:
            self._unsubs.append(
                async_track_state_change_event(self.hass, entities, self._async_source_changed)
            )
        # A house can be quiet enough that no meter reports for minutes at a
        # time, and the day must still turn over on the hour it is supposed to.
        # Five seconds past, not on the stroke: the inverter's own daily meters
        # reset at midnight too, and letting theirs land first means the reset
        # is attributed to the day that is ending rather than the one starting.
        self._unsubs.append(
            async_track_time_change(self.hass, self._async_midnight, hour=0, minute=0, second=5)
        )
        # Settle on the clock as well as on the meters: see SETTLE_MINUTES.
        self._unsubs.append(
            async_track_time_change(self.hass, self._async_tick, minute=SETTLE_MINUTES, second=0)
        )
        # One immediate settle so a restart's baselines are taken now rather
        # than whenever the first meter next happens to move.
        self._settle(dt_util.utcnow(), flush=True)

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._align_unsub is not None:
            self._align_unsub()
            self._align_unsub = None

    async def async_shutdown(self) -> None:
        """Flush the ledger before the entry goes away."""
        self.async_stop()
        if self._gap_replay_unsub is not None:
            self._gap_replay_unsub()
            self._gap_replay_unsub = None
        self._settle(dt_util.utcnow(), flush=True)
        await self._store.async_save(self._data_to_save())

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    # -- gap replay -------------------------------------------------------------

    @callback
    def _on_coordinator_updated(self) -> None:
        """Fire once real prices cover the pending gap, then unsubscribe.

        Registered with ``add_price_listener`` only while ``_pending_gap`` is
        set, and also invoked once directly at the end of ``async_load`` --
        the same callback either way, since a reload can already have prices
        loaded and there is no reason to wait for the next coordinator tick.
        """
        pending = self._pending_gap
        if pending is None or self._prices(pending.window_end) is None:
            return
        if self._gap_replay_unsub is not None:
            self._gap_replay_unsub()
            self._gap_replay_unsub = None
        self.entry.async_create_background_task(
            self.hass, self._async_run_gap_replay(pending), "emhass_gap_replay", eager_start=False
        )

    async def _async_run_gap_replay(self, pending: PendingGapReplay) -> None:
        """Run the replay and fold its outcome back into the tracker.

        Imports :mod:`metering_replay` locally -- that module imports back
        from here at its own top level, so a module-level import here would
        be circular.
        """
        from . import metering_replay

        try:
            replayed = await metering_replay.async_replay_gap(
                self.hass, self.meters, self._prices, self.ledger, pending
            )
        except Exception:  # a failed replay must not corrupt the ledger or wedge the entry
            _LOGGER.exception("Replaying a restart gap failed; the write-off stands")
            replayed = False

        # Either way, this gap is resolved: on success it is now priced, and
        # on failure or an exception the existing write-off already stands
        # and there is nothing left to retry against.
        self._pending_gap = None
        if replayed:
            self._store.async_delay_save(self._data_to_save, _SAVE_DELAY)
            self._publish(force=True)

    # -- accumulation ---------------------------------------------------------

    @callback
    def _async_source_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._settle(dt_util.utcnow())

    @callback
    def _async_midnight(self, now: datetime) -> None:
        if not self._settle(now, flush=True):
            self._publish(force=True)

    @callback
    def _async_tick(self, _now: datetime) -> None:
        # The live clock, not the scheduled instant handed in: a meter tick
        # settled a moment after the boundary must not be followed by a take
        # stamped before it. Do not force-flush an open alignment bucket on a
        # flat-tariff 5-minute tick; price changes and midnight already flush.
        self._settle(dt_util.utcnow())

    @callback
    def _async_flush_pending(self, _now: datetime) -> None:
        self._align_unsub = None
        self._settle(dt_util.utcnow(), flush=True)

    def _flush_pending(self) -> None:
        """Record any coalesced energy deltas into the ledger and clear the buffer."""
        if self._align_unsub is not None:
            self._align_unsub()
            self._align_unsub = None
        if self._pending_energy is None:
            return
        pending, prices = self._pending_energy, self._pending_prices
        self._pending_energy = None
        self._pending_prices = None
        self._pending_since = None
        self.ledger.record(pending, prices)

    def _settle(self, now: datetime, *, flush: bool = False) -> bool:
        """Fold everything that moved since the last settle into the ledger.

        The energy taken here flowed *since the previous settle*, so it is
        priced at the tariff that was in force then and booked to the day it
        started in: the ledger rolls over only after it has been recorded.
        Pricing at ``now`` and rolling over first put the last seconds before
        every price boundary at the next period's price, and the last reading
        before midnight on the wrong day. The clock tick (``SETTLE_MINUTES``)
        puts a settle on every boundary, so no span straddles one by more
        than the tick's own latency.
        """
        # Read before recording, not after: the cost account opens itself on
        # the first priced interval and values whatever is already in the
        # battery at that moment, so it has to know how full the battery is
        # before that interval is folded in.
        if (stored := self._stored_kwh()) is not None and self._reconcile_storage_scope(
            stored, now
        ):
            self.ledger.stored_now_kwh = stored
            if self.ledger.stored_start_kwh is None:
                if self._pending_energy is None:
                    self.ledger.stored_start_kwh = stored
                else:
                    buffered_net = (
                        self._pending_energy.battery_charge
                        - self._pending_energy.battery_discharge
                    )
                    self.ledger.stored_start_kwh = max(stored - buffered_net, 0.0)

        # Looked up when the span opened, not now: by now the coordinator may
        # have replaced the price series with one that starts at this very
        # timestep, and no longer reaches back to the span's start. Only a
        # span with no recorded start (the first after a restart) falls back
        # to the price in force now -- the short-gap rule _RESTORE_MAX_GAP
        # describes.
        prices = self._span_prices if self._span_prices is not None else self._prices(now)
        next_prices = self._prices(now)
        energy = self._read_energy(now)

        if self._align_counters:
            if self._pending_energy is not None and prices != self._pending_prices:
                self._flush_pending()
            if energy:
                if self._pending_energy is None:
                    self._pending_energy = energy
                    self._pending_prices = prices
                    self._pending_since = now
                else:
                    self._pending_energy = merge_interval_energy(self._pending_energy, energy)
            should_flush = (
                flush
                or _local_day(now) != self.ledger.day
                or (
                    self._pending_energy is not None
                    and (
                        next_prices != self._pending_prices
                        or (
                            self._pending_since is not None
                            and now - self._pending_since >= _ALIGN_WINDOW
                        )
                    )
                )
            )
            if should_flush:
                self._flush_pending()
            elif self._pending_energy is not None and self._align_unsub is None:
                self._align_unsub = async_call_later(
                    self.hass, _ALIGN_WINDOW.total_seconds(), self._async_flush_pending
                )
        else:
            self.ledger.record(energy, prices)

        self._span_prices = next_prices

        rolled_over = self._roll_over(now)

        self._store.async_delay_save(self._data_to_save, _SAVE_DELAY)
        self._publish(force=rolled_over)
        return rolled_over

    def _read_energy(self, now: datetime) -> IntervalEnergy:
        """Take every meter once, in the shape :mod:`savings` settles."""
        return read_meters(self.meters, now, self.hass.states.get)

    def _roll_over(self, now: datetime) -> bool:
        """Start a fresh ledger when the local date has moved on.

        Checked on every settle rather than trusting the midnight timer alone:
        a restart at 00:05 would otherwise merge two days into one, and a
        machine that was asleep through midnight would never fire the timer at
        all.
        """
        today = _local_day(now)
        if self.ledger.day == today:
            return False
        self._flush_pending()
        stored = self._stored_kwh()
        # Yesterday's closing charge is today's opening one -- the battery does
        # not empty at midnight. The cost account crosses the boundary intact
        # too, reconciled first against what the SOC sensor says is actually in
        # there: that hand-over is the whole reason a cycle split across
        # midnight adds up, since today's discharge is debited at what
        # yesterday paid for it.
        self.ledger.reconcile_storage(stored)
        self._record_closed_day(self.ledger)
        _LOGGER.debug(
            "Closing savings ledger for %s: %.2f saved on %.2f actual cost",
            self.ledger.day,
            self.ledger.total_savings,
            self.ledger.actual_cost,
        )
        # Publish the reconciled closing day before replacing the ledger so
        # Home Assistant history records the closing adjustment.
        self._publish(force=True)
        self.ledger = Ledger(
            day=today,
            battery_enabled=self._battery_enabled,
            stored_start_kwh=stored,
            stored_now_kwh=stored,
            battery_book_kwh=self.ledger.battery_book_kwh,
            battery_book_value=self.ledger.battery_book_value,
            battery_book_value_start=self.ledger.battery_book_value,
        )
        return True

    def _stored_kwh(self) -> float | None:
        """Energy sitting in the configured batteries, from SOC and capacity."""
        if not self._battery_enabled:
            return None
        stored_kwh, _ = _storage_inventory(self._storage_batteries, self.hass.states.get)
        return stored_kwh

    # -- publication ----------------------------------------------------------

    def _publish(self, *, force: bool = False) -> None:
        """Tell the sensors, if enough has changed to be worth a state write."""
        now = dt_util.utcnow()
        if not force:
            if self._last_published is not None and now - self._last_published < _PUBLISH_INTERVAL:
                return
            snapshot = self._snapshot()
            if self._last_snapshot and all(
                abs(new - old) < _PUBLISH_THRESHOLD
                for new, old in zip(snapshot, self._last_snapshot, strict=True)
            ):
                # Nothing a user could see has moved. Skipping the write keeps
                # a sleeping house out of the recorder entirely.
                self._last_published = now
                return
            self._last_snapshot = snapshot
        else:
            self._last_snapshot = self._snapshot()
        self._last_published = now
        for listener in list(self._listeners):
            listener()

    def _snapshot(self) -> tuple[float, ...]:
        return (
            self.ledger.actual_cost,
            self.ledger.total_savings,
            self.ledger.solar_savings,
            self.ledger.battery_savings,
            sum(sum(own) for own in self.ledger.battery_kwh.values()),
        )

    # -- history --------------------------------------------------------------

    def _record_closed_day(self, ledger: Ledger) -> None:
        """Freeze one completed day into the daily rollup history."""
        if not ledger.day or ledger.day in self._history:
            return
        summary = DailySummary.from_ledger(ledger)
        if DailySummary.from_dict(summary.as_dict()) is None:
            return
        self._history[summary.day] = summary
        self._prune_history()

    def _prune_history(self) -> None:
        if len(self._history) <= _MAX_HISTORY_DAYS:
            return
        for day in sorted(self._history)[: len(self._history) - _MAX_HISTORY_DAYS]:
            del self._history[day]

    @property
    def history(self) -> list[DailySummary]:
        """Frozen completed daily summaries in chronological order."""
        return [self._history[day] for day in sorted(self._history)]

    @property
    def period_totals(self) -> dict[str, dict[str, Any]]:
        """Frozen completed days plus today, rolled up into 7d / month / all-time."""
        return summarize_history(self.history, self.ledger)

    # -- forecast -------------------------------------------------------------

    def forecast(self, window: timedelta = timedelta(hours=24)) -> Forecast | None:
        """The same three worlds, priced over the plan instead of the meters."""
        return self._plan_forecast(dt_util.utcnow(), window)

    # -- persistence ----------------------------------------------------------

    def _named_meters(self) -> list[tuple[str, Meter]]:
        return [
            (name, meter)
            for name, meter in (
                ("grid_import", self.meters.grid_import),
                ("grid_export", self.meters.grid_export),
                ("pv", self.meters.pv),
                ("battery_charge", self.meters.battery_charge),
                ("battery_discharge", self.meters.battery_discharge),
                ("battery_power", self.meters.battery_power),
                ("house_load", self.meters.house_load),
                *(
                    (f"{_EXTRA_PREFIX}{battery_id}", meter)
                    for battery_id, meter in self.meters.extra_battery_power.items()
                ),
            )
            if meter is not None
        ]

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        # Keep persisted meters and persisted ledger consistent if a delayed
        # store write fires while an alignment bucket is open.
        self._flush_pending()
        return {
            "ledger": self.ledger.as_dict(),
            "meters": {name: meter.as_dict() for name, meter in self._named_meters()},
            "storage_scope": [list(battery) for battery in self._storage_batteries],
            "storage_scope_migration_pending": self._storage_scope_changed,
            "history": [entry.as_dict() for entry in self.history],
        }


def _storage_inventory(
    storage_batteries: Sequence[tuple[str | None, float | None]],
    state_of: Callable[[str], State | None],
) -> tuple[float | None, float | None]:
    """Return measured stored energy and total capacity for all configured batteries."""
    if not storage_batteries:
        return None, None
    if any(capacity is None or capacity <= 0 for _, capacity in storage_batteries):
        return None, None

    capacity_kwh = sum(capacity for _, capacity in storage_batteries if capacity is not None)
    stored_kwh = 0.0
    for entity_id, capacity in storage_batteries:
        if not entity_id or capacity is None:
            return None, capacity_kwh
        soc = _as_float(state_of(entity_id))
        if soc is None:
            return None, capacity_kwh
        stored_kwh += max(min(soc, 100.0), 0.0) / 100.0 * capacity
    return stored_kwh, capacity_kwh


def _local_day(when: datetime) -> str:
    """The local calendar date ``when`` falls on, as an ISO string.

    Local, not UTC: a user's "today" is their own midnight, and in most of
    Europe a UTC day boundary would cut the cheapest hours of the night in
    half -- which is precisely the part of the day this feature exists to
    measure.
    """
    return dt_util.as_local(when).date().isoformat()


def build_forecast_callable(
    coordinator: Any,
    *,
    storage_batteries: Sequence[tuple[str | None, float | None]] | None = None,
    carry_price: Callable[[], float | None] | None = None,
) -> Callable[[datetime, timedelta], Forecast | None]:
    """Bind :func:`savings.forecast_costs` to a coordinator's current data.

    A closure rather than a coordinator reference on the tracker, so the
    tracker stays testable without one and the coupling runs one way only.
    """

    def _forecast(now: datetime, window: timedelta) -> Forecast | None:
        data = coordinator.data
        if data is None:
            return None
        battery = coordinator.config.battery
        if storage_batteries is None:
            capacity_kwh = (battery.capacity_wh or 0.0) / 1000.0 if battery.enabled else None
            soc = coordinator.soc_percent
            stored = None if soc is None or not capacity_kwh else soc / 100.0 * capacity_kwh
            battery_enabled = battery.enabled
        else:
            stored, capacity_kwh = _storage_inventory(
                storage_batteries, coordinator.hass.states.get
            )
            battery_enabled = bool(storage_batteries)
        return forecast_costs(
            data.plan,
            start=now,
            window=window,
            buy=data.buy_price,
            sell=data.sell_price,
            stored_now_kwh=stored,
            capacity_kwh=capacity_kwh,
            battery_enabled=battery_enabled,
            carry_price_now=carry_price() if carry_price is not None else None,
        )

    return _forecast


def build_prices_callable(coordinator: Any) -> Callable[[datetime], Prices | None]:
    """Bind the composed buy/sell series to a lookup by instant.

    Returns None whenever either series cannot answer -- before the first
    successful run of a restart, or in a hole in the price data. The ledger
    treats that as "count the energy, do not cost it", which is what makes an
    incomplete day visibly incomplete.
    """

    def _prices(now: datetime) -> Prices | None:
        data = coordinator.data
        if data is None:
            return None
        buy = data.buy_price.value_at(now) if data.buy_price else None
        if buy is None:
            return None
        sell = data.sell_price.value_at(now) if data.sell_price else None
        sell_configured = bool(getattr(getattr(coordinator, "config", None), "sell_price", None))
        if sell is None and (data.sell_price or sell_configured):
            return None
        sell_valid_until = getattr(data, "sell_price_valid_until", None)
        if isinstance(sell_valid_until, datetime):
            if now >= sell_valid_until:
                return None
        else:
            sell_end = getattr(data, "sell_price_source_end", None)
            if isinstance(sell_end, datetime) and data.sell_price:
                step = data.sell_price.step() or timedelta(
                    minutes=getattr(getattr(coordinator, "config", None), "time_step_minutes", 60)
                )
                if now >= sell_end + step:
                    return None
        return Prices(buy=float(buy), sell=float(sell if sell is not None else 0.0))

    return _prices


async def _async_energy_prefs(hass: HomeAssistant) -> Mapping[str, Any]:
    """The Energy dashboard's stored preferences, or ``{}`` if there are none.

    Only ever used for suggestions, so anything going wrong -- the energy
    component not set up, no preferences saved yet -- is not worth an error.
    """
    try:
        from homeassistant.components.energy import data as energy_data

        manager = await energy_data.async_get_manager(hass)
    except Exception:  # a suggestion is never worth an error
        _LOGGER.debug("No Energy dashboard preferences to pre-fill from", exc_info=True)
        return {}
    return getattr(manager, "data", None) or {}


def _sole_stat(source: Mapping[str, Any], *keys: str) -> str | None:
    """The one statistic set among *keys*, or ``None`` if none or several are."""
    stats = [stat for key in keys if (stat := source.get(key))]
    return stats[0] if len(stats) == 1 else None


async def async_energy_battery_defaults(hass: HomeAssistant) -> dict[str, Any]:
    """Pre-fill the battery form from the Energy dashboard's battery.

    The dashboard can know the battery's state-of-charge sensor (``stat_soc``),
    its usable capacity (a typed ``capacity`` in kWh or, since HA 2026.12, an
    ``entity_capacity`` sensor) and its power sensor (``stat_rate``, positive
    while discharging -- the same way round as EMHASS, so no inversion).

    Suggestions only, and only for a single battery: with several, neither a
    state of charge nor a power sensor can be picked for "the" battery.
    Returns ``capacity_wh`` and the entity option keys, each only when known.
    """
    prefs = await _async_energy_prefs(hass)
    batteries = [
        source for source in prefs.get("energy_sources") or [] if source.get("type") == "battery"
    ]
    if len(batteries) != 1:
        return {}
    battery = batteries[0]

    defaults: dict[str, Any] = {}
    for key, stat in (
        (CONF_SOC_ENTITY, battery.get("stat_soc")),
        (CONF_BATTERY_POWER_ENTITY, battery.get("stat_rate")),
    ):
        if stat and hass.states.get(stat) is not None:
            defaults[key] = stat

    capacity_kwh: float | None = None
    if (entity_id := battery.get("entity_capacity")) and (state := hass.states.get(entity_id)):
        try:
            capacity_kwh = EnergyConverter.convert(
                float(state.state),
                state.attributes.get("unit_of_measurement"),
                UnitOfEnergy.KILO_WATT_HOUR,
            )
        except (ValueError, TypeError, HomeAssistantError):
            capacity_kwh = None
    if capacity_kwh is None and isinstance(battery.get("capacity"), int | float):
        capacity_kwh = float(battery["capacity"])
    if capacity_kwh is not None and math.isfinite(capacity_kwh) and capacity_kwh > 0:
        defaults["capacity_wh"] = round(capacity_kwh * 1000)
    return defaults


async def async_energy_dashboard_defaults(hass: HomeAssistant) -> dict[str, str]:
    """Pre-fill the cost tracking form from Home Assistant's Energy dashboard.

    Anyone who can answer these questions has almost certainly answered them
    once already, in Settings > Dashboards > Energy, and asking a second time
    for the same four entity ids is how a setup screen earns a reputation for
    being tedious. These are suggestions only -- the form still shows them and
    the user still confirms.

    Deliberately tolerant. The energy component may not be set up, its
    preferences may be absent, and its stored schema has changed shape more
    than once (the legacy ``flow_from``/``flow_to`` lists against the current
    flat ``stat_energy_from``/``stat_energy_to``); none of that is worth an
    error on a screen whose whole purpose is to save the user some typing, so
    anything unrecognised simply yields no suggestion.
    """
    prefs = await _async_energy_prefs(hass)
    defaults: dict[str, str] = {}
    for source in prefs.get("energy_sources") or []:
        kind = source.get("type")
        if kind == "grid":
            # Legacy shape first: when both are present the flat keys are the
            # migrated truth, so taking them second lets them win.
            for flow in source.get("flow_from") or []:
                defaults.setdefault(CONF_GRID_IMPORT_ENERGY_ENTITY, flow.get("stat_energy_from"))
            for flow in source.get("flow_to") or []:
                defaults.setdefault(CONF_GRID_EXPORT_ENERGY_ENTITY, flow.get("stat_energy_to"))
            if stat := source.get("stat_energy_from"):
                defaults[CONF_GRID_IMPORT_ENERGY_ENTITY] = stat
            if stat := source.get("stat_energy_to"):
                defaults[CONF_GRID_EXPORT_ENERGY_ENTITY] = stat
        elif kind == "solar":
            if stat := source.get("stat_energy_from"):
                defaults[CONF_PV_ENERGY_ENTITY] = stat
        elif kind == "battery":
            # The Energy dashboard's naming is from the *house's* point of
            # view: energy "from" the battery is discharge, energy "to" it is
            # charge. Getting these the wrong way round would invert the whole
            # battery component, so it is worth spelling out.
            #
            # Since HA 2026.12 a battery may instead be measured per direction
            # (from grid / from solar in, to home / to grid out). This form
            # takes one meter each way, so a direction measured by a single
            # sensor is suggested and one split over two is left to the user:
            # either half alone would undercount.
            discharge = source.get("stat_energy_from") or _sole_stat(
                source, "stat_energy_to_home", "stat_energy_to_grid"
            )
            charge = source.get("stat_energy_to") or _sole_stat(
                source, "stat_energy_from_grid", "stat_energy_from_solar"
            )
            if discharge:
                defaults[CONF_BATTERY_DISCHARGE_ENERGY_ENTITY] = discharge
            if charge:
                defaults[CONF_BATTERY_CHARGE_ENERGY_ENTITY] = charge

    # Statistic ids that are not entity ids (external statistics, which the
    # dashboard also accepts) cannot be read from the state machine, so they
    # are no use as a suggestion here.
    return {
        key: value
        for key, value in defaults.items()
        if value and hass.states.get(value) is not None
    }
