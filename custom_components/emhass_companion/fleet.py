"""Immutable multi-inverter / multi-battery topology model and EMHASS derivation.

Phase 1 foundation for multi-battery and multi-inverter sites. Legacy entry
options (``options["battery"]``, ``options["pv"]``, ``options["inverter"]``,
``options["soc_entity"]``, ``options["pv_entity"]``) remain the sole stored
source for element 0: :func:`build_topology` projects them without copying or
mutating stored configuration.

EMHASS topology fields (``number_of_inverters``, ``battery_inverter_index``,
``pv_plant_inverter_index``) and inverter roles (hybrid, AC-coupled, PV-only)
are derived purely from order and attachments; users never type raw indices or
pick an inverter type manually.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
import hashlib
import json
import math
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .const import (
    CONF_BATTERY,
    CONF_BATTERY_ACTIVE_POWER_LOSS,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_POWER_INVERT,
    CONF_BATTERY_SELF_DISCHARGE_POWER,
    CONF_BATTERY_SOC_DEFICIT_COST,
    CONF_BATTERY_SOC_DEFICIT_THRESHOLD,
    CONF_BATTERY_SOC_FINAL_REWARD_FACTOR,
    CONF_BATTERY_SOC_SURPLUS_COST,
    CONF_BATTERY_SOC_SURPLUS_THRESHOLD,
    CONF_BATTERY_STRESS_COST,
    CONF_CHARGE_POWER_DERATING,
    CONF_FLEET_BATTERY,
    CONF_FLEET_CONTROL,
    CONF_FLEET_ENABLED,
    CONF_FLEET_LIMITS,
    CONF_FLEET_PV,
    CONF_HAS_BATTERY,
    CONF_HAS_SOLAR,
    CONF_INVERTER,
    CONF_INVERTER_AC_INPUT_MAX,
    CONF_INVERTER_AC_OUTPUT_MAX,
    CONF_INVERTER_EFFICIENCY_AC_DC,
    CONF_INVERTER_EFFICIENCY_DC_AC,
    CONF_INVERTER_ENABLED,
    CONF_INVERTER_NAME,
    CONF_INVERTER_PHASE,
    CONF_PROFILE,
    CONF_PROFILE_OPTIONS,
    CONF_PV,
    CONF_PV_ENTITY,
    CONF_SOC_ENTITY,
    CONF_USE_PRIMARY_PV,
    CONF_WEIGHT_BATTERY_CHARGE,
    CONF_WEIGHT_BATTERY_DISCHARGE,
    DEFAULT_AC_COUPLED_INVERTER_EFFICIENCY,
    DEFAULT_BATTERY_ACTIVE_POWER_LOSS,
    DEFAULT_BATTERY_SELF_DISCHARGE_POWER,
    DEFAULT_BATTERY_SOC_DEFICIT_COST,
    DEFAULT_BATTERY_SOC_DEFICIT_THRESHOLD,
    DEFAULT_BATTERY_SOC_FINAL_REWARD_FACTOR,
    DEFAULT_BATTERY_SOC_SURPLUS_COST,
    DEFAULT_BATTERY_SOC_SURPLUS_THRESHOLD,
    DEFAULT_BATTERY_STRESS_COST,
    DEFAULT_CHARGE_EFFICIENCY,
    DEFAULT_DISCHARGE_EFFICIENCY,
    DEFAULT_INVERTER_EFFICIENCY,
    DEFAULT_SOC_MAX,
    DEFAULT_SOC_MIN,
    DEFAULT_SOC_TARGET,
    DEFAULT_WEIGHT_BATTERY_CHARGE,
    DEFAULT_WEIGHT_BATTERY_DISCHARGE,
    SUBENTRY_TYPE_INVERTER,
    SUBENTRY_TYPE_PRIMARY_INVERTER,
)
from .models import (
    BatteryConfig,
    HybridInverterConfig,
    parse_active_power_loss,
    parse_charge_power_derating,
    parse_self_discharge_power,
    parse_soc_final_reward_factor,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

PRIMARY_INVERTER_ID = "inverter_0"
PRIMARY_BATTERY_ID = "battery_0"
PRIMARY_PV_ARRAY_ID = "pv_array_0"

PV_PROFILE_NONE = "pv/none"
PV_PROFILE_EMHASS_NATIVE = "pv/emhass_native"
_INVERTER_PROFILE_NONE = "none"

_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    return value


def _freeze_mapping(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not data:
        return _EMPTY_MAPPING
    return MappingProxyType({k: _freeze_value(v) for k, v in data.items()})


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


class TopologyError(ValueError):
    """Raised when a site topology violates EMHASS or Companion invariants."""

    def __init__(self, message: str, *, errors: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.errors: tuple[str, ...] = tuple(errors) if errors else (message,)


class InverterType(StrEnum):
    """Inverter role inferred strictly from attached batteries and PV arrays."""

    HYBRID = "hybrid"
    AC_COUPLED = "ac_coupled"
    PV_ONLY = "pv_only"


def derive_inverter_type(*, has_battery: bool, has_pv: bool) -> InverterType:
    """Infer an inverter's role from what is attached to it."""
    if has_battery and has_pv:
        return InverterType.HYBRID
    if has_battery:
        return InverterType.AC_COUPLED
    if has_pv:
        return InverterType.PV_ONLY
    raise TopologyError("An inverter must have at least one battery or PV array attached.")


@dataclass(frozen=True, slots=True)
class ForecastSource:
    """Immutable PV forecast profile selection."""

    profile: str | None = None
    options: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", _freeze_mapping(self.options))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> ForecastSource:
        raw = data or {}
        profile = raw.get(CONF_PROFILE) or None
        options = raw.get(CONF_PROFILE_OPTIONS) or {}
        return cls(profile=profile, options=options)

    def __bool__(self) -> bool:
        return bool(self.profile) and self.profile != PV_PROFILE_NONE

    def options_dict(self) -> dict[str, Any]:
        """The profile options as plain, mutable data (the stored shape)."""
        return {key: _thaw_value(value) for key, value in self.options.items()}


@dataclass(frozen=True, slots=True)
class Inverter:
    """Immutable physical inverter specification.

    Role (hybrid / AC-coupled / PV-only) is derived from attachments inside a
    :class:`Topology`, never entered by the user or stored as a separate toggle.
    """

    id: str
    name: str
    ac_output_max_w: float = 0.0
    ac_input_max_w: float = 0.0
    efficiency_dc_ac: float = DEFAULT_INVERTER_EFFICIENCY
    efficiency_ac_dc: float = DEFAULT_INVERTER_EFFICIENCY
    control_profile: str | None = None
    control_profile_options: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)
    phase: str | None = None
    """Where the AC side sits on the main fuse: ``l1``/``l2``/``l3``, or ``all`` for a
    three-phase inverter. None means unknown, which the phase guard refuses to arbitrate."""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "control_profile_options", _freeze_mapping(self.control_profile_options)
        )

    @classmethod
    def new_ac_coupled(
        cls,
        *,
        id: str,
        name: str,
        ac_output_max_w: float = 0.0,
        ac_input_max_w: float = 0.0,
        efficiency_dc_ac: float = DEFAULT_AC_COUPLED_INVERTER_EFFICIENCY,
        efficiency_ac_dc: float = DEFAULT_AC_COUPLED_INVERTER_EFFICIENCY,
        control_profile: str | None = None,
        control_profile_options: Mapping[str, Any] | None = None,
    ) -> Inverter:
        """Build a battery inverter with Companion's lossy default in both directions."""
        return cls(
            id=id,
            name=name,
            ac_output_max_w=ac_output_max_w,
            ac_input_max_w=ac_input_max_w,
            efficiency_dc_ac=efficiency_dc_ac,
            efficiency_ac_dc=efficiency_ac_dc,
            control_profile=control_profile,
            control_profile_options=control_profile_options or _EMPTY_MAPPING,
        )

    def options_dict(self) -> dict[str, Any]:
        """The control profile options as plain, mutable data (the stored shape)."""
        return {key: _thaw_value(value) for key, value in self.control_profile_options.items()}

    @property
    def effective_ac_input_max_w(self) -> float:
        """AC input limit, falling back to output max when unset (matching EMHASS)."""
        return self.ac_input_max_w if self.ac_input_max_w > 0 else self.ac_output_max_w

    def derived_type(self, *, has_battery: bool, has_pv: bool) -> InverterType:
        """Infer hybrid / AC-coupled / PV-only from attached assets."""
        return derive_inverter_type(has_battery=has_battery, has_pv=has_pv)


@dataclass(frozen=True, slots=True)
class Battery:
    """Immutable specification of one battery attached to an inverter."""

    id: str
    inverter_id: str
    name: str = ""
    capacity_wh: float = 0.0
    charge_power_max_w: float = 0.0
    discharge_power_max_w: float = 0.0
    self_discharge_power_w: float = DEFAULT_BATTERY_SELF_DISCHARGE_POWER
    active_power_loss_w: float = DEFAULT_BATTERY_ACTIVE_POWER_LOSS
    soc_entity: str | None = None
    power_entity: str | None = None
    power_invert: bool = False
    soc_min: float = DEFAULT_SOC_MIN
    soc_max: float = DEFAULT_SOC_MAX
    soc_target: float = DEFAULT_SOC_TARGET
    charge_efficiency: float = DEFAULT_CHARGE_EFFICIENCY
    discharge_efficiency: float = DEFAULT_DISCHARGE_EFFICIENCY
    charge_power_derating: tuple[tuple[float, float], ...] = ()
    weight_battery_charge: float = DEFAULT_WEIGHT_BATTERY_CHARGE
    weight_battery_discharge: float = DEFAULT_WEIGHT_BATTERY_DISCHARGE
    soc_final_reward_factor: float = DEFAULT_BATTERY_SOC_FINAL_REWARD_FACTOR
    stress_cost: float = DEFAULT_BATTERY_STRESS_COST
    soc_deficit_threshold: float = DEFAULT_BATTERY_SOC_DEFICIT_THRESHOLD
    soc_deficit_cost: float = DEFAULT_BATTERY_SOC_DEFICIT_COST
    soc_surplus_threshold: float = DEFAULT_BATTERY_SOC_SURPLUS_THRESHOLD
    soc_surplus_cost: float = DEFAULT_BATTERY_SOC_SURPLUS_COST

    @classmethod
    def from_legacy(
        cls,
        battery: BatteryConfig,
        *,
        inverter_id: str = PRIMARY_INVERTER_ID,
        soc_entity: str | None = None,
        power_entity: str | None = None,
        power_invert: bool = False,
        battery_id: str = PRIMARY_BATTERY_ID,
        name: str = "Battery",
    ) -> Battery:
        """Project legacy :class:`BatteryConfig` as element 0 without copying options."""
        return cls(
            id=battery_id,
            inverter_id=inverter_id,
            name=name,
            capacity_wh=battery.capacity_wh,
            charge_power_max_w=battery.charge_power_max_w,
            discharge_power_max_w=battery.discharge_power_max_w,
            self_discharge_power_w=battery.self_discharge_power_w,
            active_power_loss_w=battery.active_power_loss_w,
            soc_entity=soc_entity or None,
            power_entity=power_entity or None,
            power_invert=power_invert,
            soc_min=battery.soc_min,
            soc_max=battery.soc_max,
            soc_target=battery.soc_target,
            charge_efficiency=battery.charge_efficiency,
            discharge_efficiency=battery.discharge_efficiency,
            charge_power_derating=battery.charge_power_derating,
            weight_battery_charge=battery.weight_battery_charge,
            weight_battery_discharge=battery.weight_battery_discharge,
            soc_final_reward_factor=battery.soc_final_reward_factor,
            stress_cost=battery.stress_cost,
            soc_deficit_threshold=battery.soc_deficit_threshold,
            soc_deficit_cost=battery.soc_deficit_cost,
            soc_surplus_threshold=battery.soc_surplus_threshold,
            soc_surplus_cost=battery.soc_surplus_cost,
        )

    @classmethod
    def with_defaults(
        cls,
        *,
        id: str,
        inverter_id: str,
        name: str = "",
        capacity_wh: float = 0.0,
        charge_power_max_w: float = 0.0,
        discharge_power_max_w: float = 0.0,
        self_discharge_power_w: float = DEFAULT_BATTERY_SELF_DISCHARGE_POWER,
        active_power_loss_w: float = DEFAULT_BATTERY_ACTIVE_POWER_LOSS,
        soc_entity: str | None = None,
        defaults_from: Battery | None = None,
        power_entity: str | None = None,
        power_invert: bool = False,
        soc_min: float | None = None,
        soc_max: float | None = None,
        soc_target: float | None = None,
        charge_efficiency: float | None = None,
        discharge_efficiency: float | None = None,
        charge_power_derating: tuple[tuple[float, float], ...] | None = None,
        weight_battery_charge: float | None = None,
        weight_battery_discharge: float | None = None,
        soc_final_reward_factor: float | None = None,
        stress_cost: float | None = None,
        soc_deficit_threshold: float | None = None,
        soc_deficit_cost: float | None = None,
        soc_surplus_threshold: float | None = None,
        soc_surplus_cost: float | None = None,
    ) -> Battery:
        """Build a battery, inheriting omitted per-battery tuning from ``defaults_from``."""
        base = defaults_from
        return cls(
            id=id,
            inverter_id=inverter_id,
            name=name,
            capacity_wh=capacity_wh,
            charge_power_max_w=charge_power_max_w,
            discharge_power_max_w=discharge_power_max_w,
            self_discharge_power_w=self_discharge_power_w,
            active_power_loss_w=active_power_loss_w,
            soc_entity=soc_entity or None,
            power_entity=power_entity or None,
            power_invert=power_invert,
            soc_min=(
                soc_min
                if soc_min is not None
                else (base.soc_min if base is not None else DEFAULT_SOC_MIN)
            ),
            soc_max=(
                soc_max
                if soc_max is not None
                else (base.soc_max if base is not None else DEFAULT_SOC_MAX)
            ),
            soc_target=(
                soc_target
                if soc_target is not None
                else (base.soc_target if base is not None else DEFAULT_SOC_TARGET)
            ),
            charge_efficiency=(
                charge_efficiency
                if charge_efficiency is not None
                else (base.charge_efficiency if base is not None else DEFAULT_CHARGE_EFFICIENCY)
            ),
            discharge_efficiency=(
                discharge_efficiency
                if discharge_efficiency is not None
                else (
                    base.discharge_efficiency if base is not None else DEFAULT_DISCHARGE_EFFICIENCY
                )
            ),
            charge_power_derating=(
                charge_power_derating
                if charge_power_derating is not None
                else (base.charge_power_derating if base is not None else ())
            ),
            weight_battery_charge=(
                weight_battery_charge
                if weight_battery_charge is not None
                else (
                    base.weight_battery_charge
                    if base is not None
                    else DEFAULT_WEIGHT_BATTERY_CHARGE
                )
            ),
            weight_battery_discharge=(
                weight_battery_discharge
                if weight_battery_discharge is not None
                else (
                    base.weight_battery_discharge
                    if base is not None
                    else DEFAULT_WEIGHT_BATTERY_DISCHARGE
                )
            ),
            soc_final_reward_factor=(
                soc_final_reward_factor
                if soc_final_reward_factor is not None
                else (
                    base.soc_final_reward_factor
                    if base is not None
                    else DEFAULT_BATTERY_SOC_FINAL_REWARD_FACTOR
                )
            ),
            stress_cost=(
                stress_cost
                if stress_cost is not None
                else (base.stress_cost if base is not None else DEFAULT_BATTERY_STRESS_COST)
            ),
            soc_deficit_threshold=(
                soc_deficit_threshold
                if soc_deficit_threshold is not None
                else (
                    base.soc_deficit_threshold
                    if base is not None
                    else DEFAULT_BATTERY_SOC_DEFICIT_THRESHOLD
                )
            ),
            soc_deficit_cost=(
                soc_deficit_cost
                if soc_deficit_cost is not None
                else (
                    base.soc_deficit_cost if base is not None else DEFAULT_BATTERY_SOC_DEFICIT_COST
                )
            ),
            soc_surplus_threshold=(
                soc_surplus_threshold
                if soc_surplus_threshold is not None
                else (
                    base.soc_surplus_threshold
                    if base is not None
                    else DEFAULT_BATTERY_SOC_SURPLUS_THRESHOLD
                )
            ),
            soc_surplus_cost=(
                soc_surplus_cost
                if soc_surplus_cost is not None
                else (
                    base.soc_surplus_cost if base is not None else DEFAULT_BATTERY_SOC_SURPLUS_COST
                )
            ),
        )

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any] | None,
        *,
        id: str,
        inverter_id: str,
        defaults_from: Battery | None = None,
    ) -> Battery:
        """Build a battery from a raw mapping, defaulting omitted tuning to ``defaults_from``."""
        raw = data or {}

        def _opt_float(key: str) -> float | None:
            value = raw.get(key)
            return None if value is None else float(value)

        reward_raw = raw.get(CONF_BATTERY_SOC_FINAL_REWARD_FACTOR)
        reward = None if reward_raw is None else parse_soc_final_reward_factor(reward_raw)
        derating_raw = raw.get(CONF_CHARGE_POWER_DERATING)
        derating = None if derating_raw is None else parse_charge_power_derating(derating_raw)
        self_discharge = parse_self_discharge_power(raw.get(CONF_BATTERY_SELF_DISCHARGE_POWER))
        active_power_loss = parse_active_power_loss(raw.get(CONF_BATTERY_ACTIVE_POWER_LOSS))

        return cls.with_defaults(
            id=id,
            inverter_id=inverter_id,
            name=str(raw.get("name") or ""),
            capacity_wh=float(raw.get("capacity_wh", 0) or 0),
            charge_power_max_w=float(raw.get("charge_power_max_w", 0) or 0),
            discharge_power_max_w=float(raw.get("discharge_power_max_w", 0) or 0),
            self_discharge_power_w=self_discharge,
            active_power_loss_w=active_power_loss,
            soc_entity=raw.get(CONF_SOC_ENTITY) or None,
            power_entity=raw.get(CONF_BATTERY_POWER_ENTITY) or None,
            power_invert=bool(raw.get(CONF_BATTERY_POWER_INVERT, False)),
            defaults_from=defaults_from,
            soc_min=_opt_float("soc_min"),
            soc_max=_opt_float("soc_max"),
            soc_target=_opt_float("soc_target"),
            charge_efficiency=_opt_float("charge_efficiency"),
            discharge_efficiency=_opt_float("discharge_efficiency"),
            charge_power_derating=derating,
            weight_battery_charge=_opt_float(CONF_WEIGHT_BATTERY_CHARGE),
            weight_battery_discharge=_opt_float(CONF_WEIGHT_BATTERY_DISCHARGE),
            soc_final_reward_factor=reward,
            stress_cost=_opt_float(CONF_BATTERY_STRESS_COST),
            soc_deficit_threshold=_opt_float(CONF_BATTERY_SOC_DEFICIT_THRESHOLD),
            soc_deficit_cost=_opt_float(CONF_BATTERY_SOC_DEFICIT_COST),
            soc_surplus_threshold=_opt_float(CONF_BATTERY_SOC_SURPLUS_THRESHOLD),
            soc_surplus_cost=_opt_float(CONF_BATTERY_SOC_SURPLUS_COST),
        )


@dataclass(frozen=True, slots=True)
class PVArray:
    """Immutable specification of one PV array attached to an inverter."""

    id: str
    inverter_id: str
    forecast: ForecastSource = field(default_factory=ForecastSource)
    name: str = ""
    live_power_entity: str | None = None
    forecast_is_ac: bool = False
    """The forecast is AC output. It is divided by the inverter's DC-AC efficiency
    before it is sent, since EMHASS applies that loss to the PV power again."""


@dataclass(frozen=True, slots=True)
class Topology:
    """Immutable site inverter/battery/PV topology.

    Tuple order defines the deterministic EMHASS indices when projected by
    :func:`derive_emhass_topology`.
    """

    inverters: tuple[Inverter, ...] = ()
    batteries: tuple[Battery, ...] = ()
    pv_arrays: tuple[PVArray, ...] = ()

    @property
    def is_fleet(self) -> bool:
        """Whether this site uses fleet topology, including one subentry inverter."""
        return (
            len(self.inverters) > 1
            or len(self.batteries) > 1
            or any(inverter.id != PRIMARY_INVERTER_ID for inverter in self.inverters)
            or any(battery.id != PRIMARY_BATTERY_ID for battery in self.batteries)
            or any(pv.id != PRIMARY_PV_ARRAY_ID for pv in self.pv_arrays)
        )

    def inverter_by_id(self, inverter_id: str) -> Inverter | None:
        for inverter in self.inverters:
            if inverter.id == inverter_id:
                return inverter
        return None

    def batteries_for_inverter(self, inverter_id: str) -> tuple[Battery, ...]:
        return tuple(battery for battery in self.batteries if battery.inverter_id == inverter_id)

    def pv_arrays_for_inverter(self, inverter_id: str) -> tuple[PVArray, ...]:
        return tuple(pv for pv in self.pv_arrays if pv.inverter_id == inverter_id)

    def inverter_type(self, inverter_id: str) -> InverterType:
        """Derive the role of ``inverter_id`` from its attachments."""
        inverter = self.inverter_by_id(inverter_id)
        if inverter is None:
            raise TopologyError(f"Unknown inverter id {inverter_id!r}.")
        return inverter.derived_type(
            has_battery=any(battery.inverter_id == inverter_id for battery in self.batteries),
            has_pv=any(pv.inverter_id == inverter_id for pv in self.pv_arrays),
        )


@dataclass(frozen=True, slots=True)
class EmhassTopology:
    """EMHASS topology indices and roles derived from a validated :class:`Topology`."""

    number_of_inverters: int
    battery_inverter_index: tuple[int, ...]
    pv_plant_inverter_index: tuple[int, ...]
    inverter_types: tuple[InverterType, ...]
    inverter_ids: tuple[str, ...]
    battery_ids: tuple[str, ...]
    pv_array_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RequestSnapshot:
    """The id and index maps one multi-inverter request was sent with.

    EMHASS numbers its result columns by position (``P_batt_0``, ``P_PV_2``), so
    a result is only meaningful against the maps its own request carried, never
    the topology as it stands when the answer arrives. Equality is the check
    that a plan still belongs to the current topology: it holds only if every
    battery, inverter and PV array id and every index map is unchanged, so a
    battery swapped for another one at the same position does not match.
    """

    inverter_ids: tuple[str, ...]
    battery_ids: tuple[str, ...]
    pv_array_ids: tuple[str, ...]
    battery_inverter_index: tuple[int, ...]
    pv_plant_inverter_index: tuple[int, ...]

    @classmethod
    def from_emhass(cls, emhass: EmhassTopology) -> RequestSnapshot:
        return cls(
            inverter_ids=emhass.inverter_ids,
            battery_ids=emhass.battery_ids,
            pv_array_ids=emhass.pv_array_ids,
            battery_inverter_index=emhass.battery_inverter_index,
            pv_plant_inverter_index=emhass.pv_plant_inverter_index,
        )

    @property
    def pv_inverter_indices(self) -> tuple[int, ...]:
        """Indices of the inverters that carry PV, which EMHASS names ``P_PV_{i}`` by."""
        return tuple(sorted(set(self.pv_plant_inverter_index)))


def request_snapshot(topology: Topology) -> RequestSnapshot | None:
    """The snapshot a request for ``topology`` would carry, ``None`` below two inverters.

    Raises :class:`TopologyError` for a multi-inverter topology that is invalid.
    """
    if len(topology.inverters) <= 1:
        return None
    return RequestSnapshot.from_emhass(derive_emhass_topology(topology))


def build_topology(
    options: Mapping[str, Any] | None,
    *,
    extra_inverters: Sequence[Inverter] = (),
    extra_batteries: Sequence[Battery] = (),
    extra_pv_arrays: Sequence[PVArray] = (),
    primary_pv_inverter_id: str | None = None,
    inverter_subentries: Sequence[tuple[str, str, Mapping[str, Any]]] = (),
) -> Topology:
    """Build an immutable :class:`Topology` from existing config-entry options.

    Legacy ``options["battery"]`` plus existing PV and inverter options form
    element 0 (``inverter_0``, ``battery_0``, ``pv_array_0``) without copying
    or mutating stored options. With a legacy single-battery + PV config and no
    extra assets, the returned topology has exactly one inverter, one battery,
    and one PV array.

    ``primary_pv_inverter_id`` allows PV array 0 to attach to a different
    inverter (e.g. a dedicated PV-only inverter) rather than being hard-bound
    to ``inverter_0``.

    ``inverter_subentries`` are ``(subentry_id, title, data)`` triples of the
    "Inverter" subentries, in creation order; each adds one inverter with its
    optional battery and solar array, and one of them may take over PV array 0.
    """
    opts = options or {}
    battery_raw = opts.get(CONF_BATTERY)
    battery_dict = dict(battery_raw) if isinstance(battery_raw, Mapping) else None
    battery_cfg = BatteryConfig.from_dict(battery_dict)
    hybrid_cfg = HybridInverterConfig.from_dict(battery_dict)
    pv_source = ForecastSource.from_dict(
        opts.get(CONF_PV) if isinstance(opts.get(CONF_PV), Mapping) else None
    )

    inverter_raw = opts.get(CONF_INVERTER)
    inverter_profile: str | None = None
    inverter_profile_options: Mapping[str, Any] = _EMPTY_MAPPING
    if isinstance(inverter_raw, Mapping):
        raw_profile = inverter_raw.get(CONF_PROFILE)
        if raw_profile and raw_profile != _INVERTER_PROFILE_NONE:
            inverter_profile = str(raw_profile)
            raw_opts = inverter_raw.get(CONF_PROFILE_OPTIONS)
            if isinstance(raw_opts, Mapping):
                inverter_profile_options = raw_opts

    has_primary_battery = battery_cfg.enabled
    has_primary_pv = bool(pv_source)
    primary_battery = (
        Battery.from_legacy(battery_cfg, inverter_id=PRIMARY_INVERTER_ID)
        if has_primary_battery
        else None
    )
    sub_inverters, sub_batteries, sub_pv_arrays, claimed_pv0 = _subentry_assets(
        inverter_subentries, primary_battery
    )
    extra_inverters = (*extra_inverters, *sub_inverters)
    extra_batteries = (*extra_batteries, *sub_batteries)
    extra_pv_arrays = (*extra_pv_arrays, *sub_pv_arrays)
    pv0_inverter_id = primary_pv_inverter_id or claimed_pv0 or PRIMARY_INVERTER_ID

    batteries: list[Battery] = []
    if has_primary_battery:
        batteries.append(
            Battery.from_legacy(
                battery_cfg,
                inverter_id=PRIMARY_INVERTER_ID,
                soc_entity=opts.get(CONF_SOC_ENTITY) or None,
                power_entity=opts.get(CONF_BATTERY_POWER_ENTITY) or None,
                power_invert=bool(opts.get(CONF_BATTERY_POWER_INVERT, False)),
            )
        )
    batteries.extend(extra_batteries)

    pv_arrays: list[PVArray] = []
    if has_primary_pv:
        pv_arrays.append(
            PVArray(
                id=PRIMARY_PV_ARRAY_ID,
                inverter_id=pv0_inverter_id,
                forecast=pv_source,
                name="Solar",
                live_power_entity=opts.get(CONF_PV_ENTITY) or None,
            )
        )
    pv_arrays.extend(extra_pv_arrays)

    primary_inverter_needed = (
        has_primary_battery
        or (has_primary_pv and pv0_inverter_id == PRIMARY_INVERTER_ID)
        or any(battery.inverter_id == PRIMARY_INVERTER_ID for battery in extra_batteries)
        or any(pv.inverter_id == PRIMARY_INVERTER_ID for pv in extra_pv_arrays)
    )

    inverters: list[Inverter] = []
    if primary_inverter_needed:
        inverters.append(
            Inverter(
                id=PRIMARY_INVERTER_ID,
                name="Inverter",
                ac_output_max_w=hybrid_cfg.ac_output_max_w,
                ac_input_max_w=hybrid_cfg.ac_input_max_w,
                efficiency_dc_ac=hybrid_cfg.efficiency_dc_ac,
                efficiency_ac_dc=hybrid_cfg.efficiency_ac_dc,
                control_profile=inverter_profile,
                control_profile_options=inverter_profile_options,
                phase=(battery_dict or {}).get(CONF_INVERTER_PHASE) or None,
            )
        )
    inverters.extend(extra_inverters)

    return Topology(
        inverters=tuple(inverters),
        batteries=tuple(batteries),
        pv_arrays=tuple(pv_arrays),
    )


def inverter_subentries_of(entry: ConfigEntry) -> tuple[tuple[str, str, Mapping[str, Any]], ...]:
    """The entry's "Inverter" subentries as ``(id, title, data)``, in creation order."""
    return tuple(
        (subentry_id, subentry.title, subentry.data)
        for subentry_id, subentry in getattr(entry, "subentries", {}).items()
        if subentry.subentry_type == SUBENTRY_TYPE_INVERTER
    )


def primary_inverter_subentry_id(entry: ConfigEntry) -> str | None:
    """The id of the first inverter's row, if it exists."""
    return next(
        (
            subentry_id
            for subentry_id, subentry in getattr(entry, "subentries", {}).items()
            if subentry.subentry_type == SUBENTRY_TYPE_PRIMARY_INVERTER
        ),
        None,
    )


def primary_inverter_row_wanted(entry: ConfigEntry) -> bool:
    """Whether the first inverter gets a row of its own on the integration page.

    Only on a multi-inverter install -- the toggle is on or an extra inverter
    exists -- and only when there is a battery or an inverter profile to
    configure there. Single-inverter installs never get one.
    """
    options = entry.options
    if not options.get(CONF_FLEET_ENABLED) and not inverter_subentries_of(entry):
        return False
    battery = options.get(CONF_BATTERY)
    inverter = options.get(CONF_INVERTER)
    return BatteryConfig.from_dict(
        dict(battery) if isinstance(battery, Mapping) else None
    ).enabled or bool(
        isinstance(inverter, Mapping)
        and inverter.get(CONF_PROFILE)
        and inverter.get(CONF_PROFILE) != _INVERTER_PROFILE_NONE
    )


def build_topology_from_entry(entry: ConfigEntry, *, include_disabled: bool = False) -> Topology:
    """Build a :class:`Topology` directly from a Home Assistant config entry.

    Inverters switched off through their "enabled" switch are left out unless
    ``include_disabled`` is set, so the plan and the executor never see them.
    """
    subentries = inverter_subentries_of(entry)
    if not include_disabled:
        subentries = tuple(
            row for row in subentries if row[2].get(CONF_INVERTER_ENABLED, True) is not False
        )
    return build_topology(entry.options, inverter_subentries=subentries)


def subentry_inverter_id(subentry_id: str) -> str:
    return f"inverter_{subentry_id}"


def _subentry_assets(
    subentries: Sequence[tuple[str, str, Mapping[str, Any]]],
    primary_battery: Battery | None,
) -> tuple[list[Inverter], list[Battery], list[PVArray], str | None]:
    """Inverters, batteries and PV arrays described by "Inverter" subentries.

    A new battery inherits any tuning it does not set from battery 0, and a
    battery-only inverter defaults to Companion's lossy AC-coupled efficiency.
    Returns the id of the inverter that took over PV array 0, if any.
    """
    inverters: list[Inverter] = []
    batteries: list[Battery] = []
    pv_arrays: list[PVArray] = []
    claimed_pv0: str | None = None
    for subentry_id, title, data in subentries:
        inverter_id = subentry_inverter_id(subentry_id)
        name = str(data.get(CONF_INVERTER_NAME) or title or inverter_id)
        has_battery = bool(data.get(CONF_HAS_BATTERY))
        has_solar = bool(data.get(CONF_HAS_SOLAR))
        takes_pv0 = bool(data.get(CONF_USE_PRIMARY_PV)) and claimed_pv0 is None

        if has_battery:
            raw = data.get(CONF_FLEET_BATTERY)
            batteries.append(
                Battery.from_dict(
                    {**(raw if isinstance(raw, Mapping) else {}), "name": name},
                    id=f"battery_{subentry_id}",
                    inverter_id=inverter_id,
                    defaults_from=primary_battery,
                )
            )
        if has_solar and not takes_pv0:
            source = ForecastSource.from_dict(
                data.get(CONF_FLEET_PV) if isinstance(data.get(CONF_FLEET_PV), Mapping) else None
            )
            if source:
                pv_arrays.append(
                    PVArray(
                        id=f"pv_array_{subentry_id}",
                        inverter_id=inverter_id,
                        forecast=source,
                        name=name,
                    )
                )
        if takes_pv0:
            claimed_pv0 = inverter_id

        limits = data.get(CONF_FLEET_LIMITS)
        limits = limits if isinstance(limits, Mapping) else {}
        battery_only = has_battery and not has_solar and not takes_pv0
        default_efficiency = (
            DEFAULT_AC_COUPLED_INVERTER_EFFICIENCY if battery_only else DEFAULT_INVERTER_EFFICIENCY
        )
        control = data.get(CONF_FLEET_CONTROL)
        control = control if isinstance(control, Mapping) else {}
        control_profile = control.get(CONF_PROFILE) or None
        control_options = control.get(CONF_PROFILE_OPTIONS)
        inverters.append(
            Inverter(
                id=inverter_id,
                name=name,
                control_profile=str(control_profile) if has_battery and control_profile else None,
                control_profile_options=(
                    control_options if isinstance(control_options, Mapping) else _EMPTY_MAPPING
                ),
                ac_output_max_w=float(limits.get(CONF_INVERTER_AC_OUTPUT_MAX) or 0),
                ac_input_max_w=float(limits.get(CONF_INVERTER_AC_INPUT_MAX) or 0),
                efficiency_dc_ac=float(
                    limits.get(CONF_INVERTER_EFFICIENCY_DC_AC) or default_efficiency
                ),
                efficiency_ac_dc=float(
                    limits.get(CONF_INVERTER_EFFICIENCY_AC_DC) or default_efficiency
                ),
                phase=limits.get(CONF_INVERTER_PHASE) or None,
            )
        )
    return inverters, batteries, pv_arrays, claimed_pv0


def validate_topology(topology: Topology) -> tuple[str, ...]:
    """Validate ``topology`` and return clear error messages (empty when valid)."""
    errors: list[str] = []

    inverter_ids: set[str] = set()
    for inverter in topology.inverters:
        if not inverter.id or not inverter.id.strip():
            errors.append("Inverter id must not be empty.")
        elif inverter.id in inverter_ids:
            errors.append(f"Duplicate inverter id {inverter.id!r}.")
        else:
            inverter_ids.add(inverter.id)

        label = inverter.name or inverter.id or "<unnamed>"
        for field_name, value in (
            ("ac_output_max_w", inverter.ac_output_max_w),
            ("ac_input_max_w", inverter.ac_input_max_w),
        ):
            if not _is_finite_number(value) or value < 0:
                errors.append(
                    f"Inverter {label!r} has invalid {field_name}: {value!r} (must be >= 0)."
                )
        for field_name, value in (
            ("efficiency_dc_ac", inverter.efficiency_dc_ac),
            ("efficiency_ac_dc", inverter.efficiency_ac_dc),
        ):
            if not _is_finite_number(value) or not 0 < value <= 1:
                errors.append(
                    f"Inverter {label!r} has invalid {field_name}: {value!r} "
                    "(must be within (0, 1])."
                )

    battery_ids: set[str] = set()
    inverters_with_battery: set[str] = set()
    for battery in topology.batteries:
        if not battery.id or not battery.id.strip():
            errors.append("Battery id must not be empty.")
        elif battery.id in battery_ids:
            errors.append(f"Duplicate battery id {battery.id!r}.")
        else:
            battery_ids.add(battery.id)

        label = battery.name or battery.id or "<unnamed>"
        if battery.inverter_id not in inverter_ids:
            errors.append(
                f"Battery {label!r} ({battery.id!r}) references unknown inverter "
                f"{battery.inverter_id!r}."
            )
        else:
            inverters_with_battery.add(battery.inverter_id)

        for field_name, value in (
            ("capacity_wh", battery.capacity_wh),
            ("charge_power_max_w", battery.charge_power_max_w),
            ("discharge_power_max_w", battery.discharge_power_max_w),
            ("self_discharge_power_w", battery.self_discharge_power_w),
            ("active_power_loss_w", battery.active_power_loss_w),
            ("stress_cost", battery.stress_cost),
            ("soc_deficit_cost", battery.soc_deficit_cost),
            ("soc_surplus_cost", battery.soc_surplus_cost),
        ):
            if not _is_finite_number(value) or value < 0:
                errors.append(
                    f"Battery {label!r} has invalid {field_name}: {value!r} (must be >= 0)."
                )
        for field_name, value in (
            ("charge_efficiency", battery.charge_efficiency),
            ("discharge_efficiency", battery.discharge_efficiency),
        ):
            if not _is_finite_number(value) or not 0 < value <= 1:
                errors.append(
                    f"Battery {label!r} has invalid {field_name}: {value!r} "
                    "(must be within (0, 1])."
                )
        for field_name, value in (
            ("soc_min", battery.soc_min),
            ("soc_max", battery.soc_max),
            ("soc_target", battery.soc_target),
            ("soc_deficit_threshold", battery.soc_deficit_threshold),
            ("soc_surplus_threshold", battery.soc_surplus_threshold),
            ("soc_final_reward_factor", battery.soc_final_reward_factor),
        ):
            if not _is_finite_number(value) or not 0 <= value <= 1:
                errors.append(
                    f"Battery {label!r} has invalid {field_name}: {value!r} "
                    "(must be within [0, 1])."
                )
        if (
            _is_finite_number(battery.soc_min)
            and _is_finite_number(battery.soc_max)
            and battery.soc_min > battery.soc_max
        ):
            errors.append(
                f"Battery {label!r} has soc_min ({battery.soc_min}) > soc_max ({battery.soc_max})."
            )
        elif (
            _is_finite_number(battery.soc_min)
            and _is_finite_number(battery.soc_max)
            and _is_finite_number(battery.soc_target)
            and not battery.soc_min <= battery.soc_target <= battery.soc_max
        ):
            errors.append(
                f"Battery {label!r} has soc_target ({battery.soc_target}) outside "
                f"[{battery.soc_min}, {battery.soc_max}]."
            )
        for field_name, value in (
            ("weight_battery_charge", battery.weight_battery_charge),
            ("weight_battery_discharge", battery.weight_battery_discharge),
        ):
            if not _is_finite_number(value):
                errors.append(f"Battery {label!r} has non-finite {field_name}: {value!r}.")

    pv_ids: set[str] = set()
    inverters_with_pv: set[str] = set()
    multi_inverter = len(topology.inverters) > 1
    for pv in topology.pv_arrays:
        if not pv.id or not pv.id.strip():
            errors.append("PV array id must not be empty.")
        elif pv.id in pv_ids:
            errors.append(f"Duplicate PV array id {pv.id!r}.")
        else:
            pv_ids.add(pv.id)

        label = pv.name or pv.id or "<unnamed>"
        if pv.inverter_id not in inverter_ids:
            errors.append(
                f"PV array {label!r} ({pv.id!r}) references unknown inverter {pv.inverter_id!r}."
            )
        else:
            inverters_with_pv.add(pv.inverter_id)

        if pv.forecast.profile == PV_PROFILE_NONE:
            errors.append(
                f"PV array {label!r} uses {PV_PROFILE_NONE!r} and cannot be attached as solar."
            )
        elif multi_inverter and pv.forecast.profile == PV_PROFILE_EMHASS_NATIVE:
            errors.append(
                f"PV array {label!r} uses {PV_PROFILE_EMHASS_NATIVE!r}, which is not supported "
                "in multi-inverter fleet mode."
            )

    for inverter in topology.inverters:
        if (
            inverter.id in inverter_ids
            and inverter.id not in inverters_with_battery
            and inverter.id not in inverters_with_pv
        ):
            label = inverter.name or inverter.id
            errors.append(
                f"Inverter {label!r} ({inverter.id!r}) must have at least one battery "
                "or PV array attached."
            )

    return tuple(errors)


def topology_warnings(topology: Topology) -> tuple[str, ...]:
    """Non-fatal warnings for valid topologies (e.g. lossless cross-inverter loop)."""
    if len(topology.inverters) < 2:
        return ()
    inverters_with_battery = {battery.inverter_id for battery in topology.batteries}
    lossless_dc_ac = [inv for inv in topology.inverters if inv.efficiency_dc_ac >= 1.0]
    lossless_ac_dc = [
        inv
        for inv in topology.inverters
        if inv.id in inverters_with_battery and inv.efficiency_ac_dc >= 1.0
    ]
    for source in lossless_dc_ac:
        for sink in lossless_ac_dc:
            if source.id != sink.id:
                return (
                    f"Inverter {source.name or source.id!r} has lossless DC-AC efficiency "
                    f"(1.0) while {sink.name or sink.id!r} has lossless AC-DC efficiency "
                    "(1.0); EMHASS may cycle energy between inverters for free.",
                )
    return ()


def derive_emhass_topology(topology: Topology) -> EmhassTopology:
    """Validate ``topology`` and derive EMHASS index lists and inverter roles.

    Raises :class:`TopologyError` if ``topology`` fails validation.
    """
    errors = validate_topology(topology)
    if errors:
        raise TopologyError("; ".join(errors), errors=errors)

    index_by_inverter_id = {inv.id: idx for idx, inv in enumerate(topology.inverters)}
    inverters_with_battery = {battery.inverter_id for battery in topology.batteries}
    inverters_with_pv = {pv.inverter_id for pv in topology.pv_arrays}

    return EmhassTopology(
        number_of_inverters=len(topology.inverters),
        battery_inverter_index=tuple(
            index_by_inverter_id[battery.inverter_id] for battery in topology.batteries
        ),
        pv_plant_inverter_index=tuple(
            index_by_inverter_id[pv.inverter_id] for pv in topology.pv_arrays
        ),
        inverter_types=tuple(
            inv.derived_type(
                has_battery=inv.id in inverters_with_battery,
                has_pv=inv.id in inverters_with_pv,
            )
            for inv in topology.inverters
        ),
        inverter_ids=tuple(inv.id for inv in topology.inverters),
        battery_ids=tuple(battery.id for battery in topology.batteries),
        pv_array_ids=tuple(pv.id for pv in topology.pv_arrays),
    )


# EMHASS key -> Battery attribute. An explicit allowlist: only these keys go out
# as per-battery lists, so a new Battery field never reaches a request by accident.
# The lists are always full length: a runtime scalar overrides a configured list.
PER_BATTERY_LIST_KEYS: Mapping[str, str] = MappingProxyType(
    {
        "battery_nominal_energy_capacity": "capacity_wh",
        "battery_charge_power_max": "charge_power_max_w",
        "battery_discharge_power_max": "discharge_power_max_w",
        "battery_self_discharge_power": "self_discharge_power_w",
        "battery_active_power_loss": "active_power_loss_w",
        "battery_charge_efficiency": "charge_efficiency",
        "battery_discharge_efficiency": "discharge_efficiency",
        "battery_minimum_state_of_charge": "soc_min",
        "battery_maximum_state_of_charge": "soc_max",
        "battery_target_state_of_charge": "soc_target",
        "battery_stress_cost": "stress_cost",
        "battery_soc_deficit_threshold": "soc_deficit_threshold",
        "battery_soc_deficit_cost": "soc_deficit_cost",
        "battery_soc_surplus_threshold": "soc_surplus_threshold",
        "battery_soc_surplus_cost": "soc_surplus_cost",
    }
)
# Per-battery weights are read by EMHASS as one entry per battery, each a scalar.
PER_BATTERY_WEIGHT_KEYS: Mapping[str, str] = MappingProxyType(
    {
        "weight_battery_charge": "weight_battery_charge",
        "weight_battery_discharge": "weight_battery_discharge",
    }
)


def battery_lists(batteries: Sequence[Battery]) -> dict[str, list[float]]:
    """Per-battery request lists in battery order, one entry per battery."""
    return {
        key: [getattr(battery, attribute) for battery in batteries]
        for key, attribute in (*PER_BATTERY_LIST_KEYS.items(), *PER_BATTERY_WEIGHT_KEYS.items())
    }


def split_end_soc(batteries: Sequence[Battery], fleet_soc: float) -> list[float]:
    """Split a fleet end-SOC fraction into one target per battery, by capacity.

    The targets are equal where every battery's min..max band allows it, and a
    battery whose band excludes that level takes its nearest bound, the rest
    absorbing the difference, so the capacity-weighted mean stays ``fleet_soc``
    as far as the bands allow. Each target lies inside its battery's band.
    """
    lows = [battery.soc_min for battery in batteries]
    highs = [max(battery.soc_max, battery.soc_min) for battery in batteries]
    capacities = [max(battery.capacity_wh, 0.0) for battery in batteries]
    total = sum(capacities)
    if total <= 0:
        return [min(max(fleet_soc, lo), hi) for lo, hi in zip(lows, highs, strict=True)]

    def energy(level: float) -> float:
        return sum(
            cap * min(max(level, lo), hi)
            for cap, lo, hi in zip(capacities, lows, highs, strict=True)
        )

    wanted = fleet_soc * total
    low, high = min(lows), max(highs)
    for _ in range(60):
        mid = (low + high) / 2
        if energy(mid) < wanted:
            low = mid
        else:
            high = mid
    level = (low + high) / 2
    return [min(max(round(level, 4), lo), hi) for lo, hi in zip(lows, highs, strict=True)]


def aggregate_soc(batteries: Sequence[Battery], soc_by_id: Mapping[str, float]) -> float | None:
    """Capacity-weighted fleet SOC, or None when any battery's SOC is unknown."""
    if not batteries or any(battery.id not in soc_by_id for battery in batteries):
        return None
    total = sum(max(battery.capacity_wh, 0.0) for battery in batteries)
    if total <= 0:
        return None
    return sum(max(battery.capacity_wh, 0.0) * soc_by_id[battery.id] for battery in batteries) / (
        total
    )


def aggregate_battery(base: BatteryConfig, batteries: Sequence[Battery]) -> BatteryConfig:
    """The fleet read as one battery, for decisions that need a single battery.

    Capacity and power add up; bounds and efficiencies are capacity-weighted.
    Everything else (modes, flags, weights) stays as in ``base``.
    """
    total = sum(max(battery.capacity_wh, 0.0) for battery in batteries)
    if not batteries or total <= 0:
        return base

    def weighted(attribute: str) -> float:
        return (
            sum(
                max(battery.capacity_wh, 0.0) * getattr(battery, attribute) for battery in batteries
            )
            / total
        )

    return replace(
        base,
        enabled=True,
        capacity_wh=total,
        charge_power_max_w=sum(battery.charge_power_max_w for battery in batteries),
        discharge_power_max_w=sum(battery.discharge_power_max_w for battery in batteries),
        soc_min=weighted("soc_min"),
        soc_max=weighted("soc_max"),
        soc_target=weighted("soc_target"),
        charge_efficiency=weighted("charge_efficiency"),
        discharge_efficiency=weighted("discharge_efficiency"),
    )


_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


def _option_entities(value: Any) -> set[str]:
    """Every entity id found anywhere in one profile option value."""
    if isinstance(value, str):
        return {value} if _ENTITY_ID.match(value) else set()
    if isinstance(value, Mapping):
        return set().union(*(_option_entities(item) for item in value.values()), set())
    if isinstance(value, (list, tuple)):
        return set().union(*(_option_entities(item) for item in value), set())
    return set()


def shared_actuator_errors(topology: Topology) -> tuple[str, ...]:
    """Reasons fleet control must be refused because two batteries share an actuator.

    A setpoint is only meaningful for one battery when exactly one command
    channel reaches it. Two batteries on one inverter share its control
    entities, and two inverters whose profiles name the same entity would have
    each other's writes overwritten. Control is refused rather than guessed at;
    the plan stays advisory.
    """
    errors: list[str] = []
    by_inverter: dict[str, list[Battery]] = {}
    for battery in topology.batteries:
        by_inverter.setdefault(battery.inverter_id, []).append(battery)
    for inverter_id, batteries in by_inverter.items():
        if len(batteries) > 1:
            inverter = topology.inverter_by_id(inverter_id)
            label = (inverter.name if inverter else None) or inverter_id
            errors.append(
                f"Inverter {label!r} has {len(batteries)} batteries; one command channel "
                "cannot set them separately."
            )

    owner_by_entity: dict[str, str] = {}
    reported: set[frozenset[str]] = set()
    for inverter in topology.inverters:
        if not inverter.control_profile or inverter.id not in by_inverter:
            continue
        for entity_id in _option_entities(inverter.control_profile_options):
            other = owner_by_entity.setdefault(entity_id, inverter.id)
            pair = frozenset((other, inverter.id))
            if other != inverter.id and pair not in reported:
                reported.add(pair)
                names = [
                    (topology.inverter_by_id(inverter_id) or inverter).name or inverter_id
                    for inverter_id in (other, inverter.id)
                ]
                errors.append(
                    f"Inverters {names[0]!r} and {names[1]!r} both write to {entity_id}; "
                    "shared actuators are not controlled."
                )
    return tuple(errors)


def control_signature(topology: Topology) -> str:
    """A fingerprint of what fleet control would write to: arming is bound to it.

    Covers every battery and inverter id and each controlled inverter's profile
    and options, so adding, removing or replacing a battery, or retargeting an
    actuator, changes it and withdraws a previous arming.
    """
    document = {
        "batteries": [[battery.id, battery.inverter_id] for battery in topology.batteries],
        "inverters": [
            [
                inverter.id,
                inverter.control_profile,
                _thaw_value(inverter.control_profile_options),
                inverter.phase,
            ]
            for inverter in topology.inverters
        ],
    }
    return hashlib.sha256(json.dumps(document, sort_keys=True, default=str).encode()).hexdigest()[
        :16
    ]
