"""Resolve Companion-owned settings independently of action-specific live inputs."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
import math
from typing import Any

from packaging.version import InvalidVersion, Version

from .const import (
    CONF_SOLVER_MIP_REL_GAP,
    CONF_SOLVER_TIMEOUT,
    DEFAULT_SOLVER_MIP_REL_GAP,
    DEFAULT_SOLVER_TIMEOUT,
    LOAD_FORECAST_METHOD_NAIVE,
    LOAD_FORECAST_METHOD_WEEK_MEAN,
    MAX_ML_CUTOFF_HOURS,
    MIN_EMHASS_VERSION_BATTERY_ACTIVE_POWER_LOSS,
    MIN_EMHASS_VERSION_BATTERY_SELF_DISCHARGE,
    MIN_EMHASS_VERSION_FLEET,
    MIN_EMHASS_VERSION_ML_CUTOFF_HOURS,
    MIN_EMHASS_VERSION_WEEK_MEAN,
)
from .fleet import (
    PER_BATTERY_LIST_KEYS,
    PER_BATTERY_WEIGHT_KEYS,
    EmhassTopology,
    Topology,
    TopologyError,
    battery_lists,
    derive_emhass_topology,
    topology_warnings,
)
from .models import BatteryConfig, GridConfig, HybridInverterConfig
from .profiles.schema import ProfileError
from .util import version_at_least


@dataclass(frozen=True, slots=True)
class Setting:
    """An allowlisted action setting and its persistent configuration destination."""

    default: Any = None
    minimum_version: str = "0.17.9"
    persistent_name: str | None = None
    profile_override: bool = True


_SOLVER_SETTINGS = frozenset({CONF_SOLVER_TIMEOUT, CONF_SOLVER_MIP_REL_GAP})

_DEFAULTS: dict[str, Any] = {
    CONF_SOLVER_TIMEOUT: DEFAULT_SOLVER_TIMEOUT,
    CONF_SOLVER_MIP_REL_GAP: DEFAULT_SOLVER_MIP_REL_GAP,
    "num_threads": 0,
    "historic_days_to_retrieve": 2,
    "load_negative": False,
    "set_zero_min": True,
    "sensor_replace_zero": [],
    "sensor_linear_interp": [],
    "load_forecast_method": "typical",
    "weather_forecast_method": "open-meteo",
    "weather_forecast_pv_quantile_bias": 0.0,
    "open_meteo_cache_max_age": 30,
    "set_use_adjusted_pv": False,
    "adjusted_pv_regression_model": "LassoRegression",
    "adjusted_pv_solar_elevation_threshold": 10,
    "adjusted_pv_model_max_age": 24,
    "set_use_battery_identification": False,
    "battery_identification_trust_tier": "observe",
    "battery_identification_model_max_age": 24,
    "load_cost_forecast_method": "hp_hc_periods",
    "production_price_forecast_method": "constant",
    "load_peak_hour_periods": {},
    "load_peak_hours_cost": 0.1907,
    "load_offpeak_hours_cost": 0.1419,
    "photovoltaic_production_sell_price": 0.1419,
    "tariff_schedule_time_zone": "",
    "modules_per_string": [1],
    "strings_per_inverter": [1],
    "inverter_stress_cost": 0.0,
    "inverter_stress_segments": 10,
    "set_total_pv_sell": False,
    "cop_solver": "static",
    "cop_solver_tolerance": 0.5,
    "cop_hx_approach": 5.0,
}

# An empty value clears a feature in a request, but EMHASS's configuration page
# cannot render some of them: an empty ``load_peak_hour_periods`` stops it
# building every section after Tariff (Battery included). The saved copy gets
# EMHASS's own placeholder instead; it is inert while the request sends ``{}``.
_PERSISTENT_PLACEHOLDERS: dict[str, Any] = {
    "load_peak_hour_periods": {"period_hp_template": [{"start": "02:54"}, {"end": "15:24"}]},
}

SETTINGS = {name: Setting(default, persistent_name=name) for name, default in _DEFAULTS.items()}
for _name in (
    "optimization_time_step",
    "costfun",
    "set_use_pv",
    "num_lags",
    "model_type",
    "sklearn_model",
    "split_date_delta",
    "perform_backtest",
    "mlforecaster_weather_features",
    "var_model",
    "sensor_power_load_no_var_loads",
    "sensor_power_photovoltaics",
    "pv_module_model",
    "pv_inverter_model",
    "surface_tilt",
    "surface_azimuth",
    "set_use_battery",
    "battery_nominal_energy_capacity",
    "battery_charge_power_max",
    "battery_discharge_power_max",
    "battery_minimum_state_of_charge",
    "battery_maximum_state_of_charge",
    "battery_target_state_of_charge",
    "battery_charge_efficiency",
    "battery_discharge_efficiency",
    "set_nodischarge_to_grid",
    "set_nocharge_from_grid",
    "set_battery_first_priority",
    "set_battery_dynamic",
    "battery_dynamic_max",
    "battery_dynamic_min",
    "weight_battery_discharge",
    "weight_battery_charge",
    "battery_soc_deficit_threshold",
    "battery_soc_deficit_cost",
    "battery_soc_surplus_threshold",
    "battery_soc_surplus_cost",
    "battery_stress_cost",
    "battery_stress_segments",
    "inverter_is_hybrid",
    "inverter_ac_output_max",
    "inverter_ac_input_max",
    "inverter_efficiency_dc_ac",
    "inverter_efficiency_ac_dc",
    "compute_curtailment",
    "maximum_power_from_grid",
    "maximum_power_to_grid",
):
    SETTINGS[_name] = Setting(persistent_name=_name)
SETTINGS.update(
    {
        "optimization_time_step": Setting(
            persistent_name="optimization_time_step", profile_override=False
        ),
        "method_ts_round": Setting(persistent_name="method_ts_round", profile_override=False),
        "heat_topology": Setting({}, persistent_name="heat_topology", profile_override=False),
        "number_of_inverters": Setting(
            None, MIN_EMHASS_VERSION_FLEET, "number_of_inverters", False
        ),
        "number_of_batteries": Setting(1, "0.18.0", "number_of_batteries", False),
        "battery_inverter_index": Setting(
            None, MIN_EMHASS_VERSION_FLEET, "battery_inverter_index", False
        ),
        "pv_plant_inverter_index": Setting(
            None, MIN_EMHASS_VERSION_FLEET, "pv_plant_inverter_index", False
        ),
        "battery_charge_power_derating": Setting([], "0.18.3", "battery_charge_power_derating"),
        "battery_self_discharge_power": Setting(
            0.0, MIN_EMHASS_VERSION_BATTERY_SELF_DISCHARGE, "battery_self_discharge_power"
        ),
        "battery_active_power_loss": Setting(
            0.0, MIN_EMHASS_VERSION_BATTERY_ACTIVE_POWER_LOSS, "battery_active_power_loss"
        ),
        "mlforecaster_cutoff_hours": Setting(
            0, MIN_EMHASS_VERSION_ML_CUTOFF_HOURS, "mlforecaster_cutoff_hours"
        ),
        "battery_soc_final_reward_factor": Setting(
            0.0, "0.18.5", "battery_soc_final_reward_factor"
        ),
        "inverter_power_curve_dc_ac": Setting([], "0.18.5", "inverter_power_curve_dc_ac"),
        "inverter_power_curve_ac_dc": Setting([], "0.18.5", "inverter_power_curve_ac_dc"),
        "shared_thermal_tanks": Setting([], "0.18.6", profile_override=False),
        "capacity_charge_interval_timesteps": Setting(1, "0.18.2", profile_override=False),
        "tariff_schedule_time_zone": Setting("", "0.18.5", "tariff_schedule_time_zone"),
        "cop_solver": Setting("static", "0.18.6", "cop_solver"),
        "cop_solver_tolerance": Setting(0.5, "0.18.6", "cop_solver_tolerance"),
        "cop_hx_approach": Setting(5.0, "0.18.6", "cop_hx_approach"),
        "maximum_power_from_grid": Setting(
            persistent_name="maximum_power_from_grid", profile_override=False
        ),
        "maximum_power_to_grid": Setting(
            persistent_name="maximum_power_to_grid", profile_override=False
        ),
    }
)


FLEET_TOPOLOGY_SETTING_NAMES = frozenset(
    {
        "number_of_inverters",
        "battery_inverter_index",
        "pv_plant_inverter_index",
    }
)


ML_SETTING_NAMES = frozenset(
    {
        "optimization_time_step",
        "method_ts_round",
        "load_forecast_method",
        "sensor_power_load_no_var_loads",
        "var_model",
        "num_lags",
        "model_type",
        "sklearn_model",
        "split_date_delta",
        "perform_backtest",
        "mlforecaster_weather_features",
        "historic_days_to_retrieve",
        "load_negative",
        "set_zero_min",
        "sensor_replace_zero",
        "sensor_linear_interp",
        "weather_forecast_method",
        "open_meteo_cache_max_age",
    }
)

_ML_DEFAULTS = {
    "model_type": "long_train_data",
    "sklearn_model": "KNeighborsRegressor",
    "split_date_delta": "48h",
    "perform_backtest": False,
    "mlforecaster_weather_features": [],
}


def _validate_ml_cutoff_hours(raw: Any) -> int:
    """Validate ``mlforecaster_cutoff_hours`` as a whole number in ``0..MAX_ML_CUTOFF_HOURS``."""
    error = (
        f"mlforecaster_cutoff_hours must be a whole number between 0 and "
        f"{MAX_ML_CUTOFF_HOURS}, got {raw!r}."
    )
    if isinstance(raw, bool):
        raise ProfileError(error)
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ProfileError(error)
        value = int(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ProfileError(error)
        digits = text[1:] if text[0] in ("+", "-") else text
        if not (digits.isascii() and digits.isdigit()):
            raise ProfileError(error)
        value = int(text)
    else:
        raise ProfileError(error)
    if not 0 <= value <= MAX_ML_CUTOFF_HOURS:
        raise ProfileError(error)
    return value

ML_MODEL_SETTING_NAMES = ML_SETTING_NAMES - {
    "method_ts_round",
    "open_meteo_cache_max_age",
    "weather_forecast_method",
}


@dataclass(frozen=True, slots=True)
class EffectiveSettings:
    """Separate projections; callers receive copies so live updates cannot leak back."""

    values: dict[str, Any]
    profile_overrides: dict[str, Any]
    warnings: tuple[str, ...]

    def runtime(self) -> dict[str, Any]:
        """Project using public runtime names, not EMHASS's internal legacy names."""
        return deepcopy(self.values)

    def persistent(self) -> dict[str, Any]:
        """Project only allowlisted static values, never the completed action payload."""
        return {
            SETTINGS[name].persistent_name: deepcopy(
                _PERSISTENT_PLACEHOLDERS[name]
                if not value and name in _PERSISTENT_PLACEHOLDERS
                else value
            )
            for name, value in self.values.items()
            if SETTINGS[name].persistent_name is not None
        }


def validate_fleet_topology(
    topology: Topology | None, backend_version: str | None
) -> tuple[Topology, EmhassTopology] | None:
    """Validate a site topology for multi-inverter (fleet) settings.

    Returns ``None`` for single-inverter sites so the legacy scalar settings
    stay untouched. Raises :class:`TopologyError` for anything EMHASS would
    reject with a 400.
    """
    if topology is None or not topology.is_fleet:
        return None
    if len(topology.inverters) == 1:
        if len(topology.batteries) > 1:
            raise TopologyError(
                "Several batteries on one inverter are not supported yet; give each "
                "battery its own inverter."
            )
        raise TopologyError(
            "A subentry-owned inverter cannot be the only inverter. Keep the primary "
            "inverter or add another inverter."
        )
    if not backend_version or not version_at_least(backend_version, MIN_EMHASS_VERSION_FLEET):
        raise TopologyError(
            f"Multiple inverters need EMHASS {MIN_EMHASS_VERSION_FLEET} or newer with a "
            "reported version. Upgrade EMHASS and reload, or remove the extra inverters."
        )
    try:
        emhass = derive_emhass_topology(topology)
    except TopologyError as err:
        raise TopologyError(
            f"Multiple-inverter setup is invalid: {'; '.join(err.errors)}", errors=err.errors
        ) from err
    if not emhass.battery_ids or not emhass.pv_array_ids:
        # EMHASS requires both index lists to be non-empty above one inverter.
        raise TopologyError(
            "A site with several inverters needs at least one battery and one PV array: "
            "EMHASS refuses an empty battery or PV plant inverter index."
        )
    for inverter in topology.inverters:
        if inverter.ac_output_max_w <= 0:
            # EMHASS caps the inverter at this value, so zero would cut it off.
            raise TopologyError(
                f"Inverter {inverter.name or inverter.id!r} needs an AC output limit above 0 W."
            )
    return topology, emhass


def _fleet_inverter_settings(topology: Topology, emhass: EmhassTopology) -> dict[str, Any]:
    """Topology fields and per-inverter lists, always full length and sent together."""
    with_battery = {battery.inverter_id for battery in topology.batteries}
    return {
        "number_of_inverters": emhass.number_of_inverters,
        "number_of_batteries": len(emhass.battery_ids),
        "battery_inverter_index": list(emhass.battery_inverter_index),
        "pv_plant_inverter_index": list(emhass.pv_plant_inverter_index),
        "set_use_battery": bool(emhass.battery_ids),
        "inverter_ac_output_max": [inverter.ac_output_max_w for inverter in topology.inverters],
        # A PV-only inverter has no AC input; EMHASS ignores the entry.
        "inverter_ac_input_max": [
            inverter.effective_ac_input_max_w if inverter.id in with_battery else 0.0
            for inverter in topology.inverters
        ],
        "inverter_efficiency_dc_ac": [inverter.efficiency_dc_ac for inverter in topology.inverters],
        "inverter_efficiency_ac_dc": [inverter.efficiency_ac_dc for inverter in topology.inverters],
    }


def _fleet_battery_settings(
    values: dict[str, Any], topology: Topology, profile_overrides: Mapping[str, Any]
) -> list[str]:
    """Per-battery lists in battery order, always full length (see ``fleet.battery_lists``).

    A scalar sent at runtime overrides a configured list in EMHASS, so every
    allowlisted key goes out as a list even when the batteries are equal.
    Omitted tuning on batteries other than 0 was inherited from battery 0 when
    the battery was built (``Battery.with_defaults``). The SOC-final reward
    factor is one plant-wide scalar in EMHASS and stays battery 0's.
    """
    warnings: list[str] = []
    batteries = topology.batteries
    lists = battery_lists(batteries)
    ignored = sorted(
        key
        for key in profile_overrides
        if key in PER_BATTERY_LIST_KEYS or key in PER_BATTERY_WEIGHT_KEYS
    )
    if ignored:
        warnings.append(
            f"Profile settings {', '.join(ignored)} are ignored on a multiple-inverter "
            "site: each battery carries its own values."
        )
    for key in PER_BATTERY_LIST_KEYS:
        if key in values:
            values[key] = lists[key]
    for key in PER_BATTERY_WEIGHT_KEYS:
        values[key] = lists[key]
    if "battery_charge_power_derating" in values:
        tables = [battery.charge_power_derating for battery in batteries]
        if len(set(tables)) == 1:
            values["battery_charge_power_derating"] = [
                [round(soc, 4), round(fraction, 4)] for soc, fraction in tables[0]
            ]
        else:
            values["battery_charge_power_derating"] = []
            warnings.append(
                "Charge-power derating differs between the batteries and is not sent "
                "yet; every battery charges at its full power limit."
            )
    return warnings


def resolve_effective_settings(
    *,
    battery: BatteryConfig,
    grid: GridConfig,
    hybrid: HybridInverterConfig,
    time_step_minutes: int,
    cost_fun: str,
    row_zero_mode: str,
    num_lags: int,
    profile_settings: dict[str, Any],
    backend_version: str | None,
    send_derating: bool = True,
    send_soc_final_reward: bool = True,
    use_pv: bool = False,
    solver_settings: dict[str, Any] | None = None,
    fleet: tuple[Topology, EmhassTopology] | None = None,
) -> EffectiveSettings:
    """Apply defaults, Companion settings, supported profiles, then invariants.

    Unknown versions get the integration's minimum-supported capability set.
    Backend connections, credentials and unrecognised keys never enter either
    projection, including when contributed by a custom profile.
    """
    values = {
        name: deepcopy(rule.default) for name, rule in SETTINGS.items() if rule.default is not None
    }
    values.update(_battery_settings(battery))
    values.update(_hybrid_inverter_settings(hybrid))
    values.update(
        {
            "optimization_time_step": time_step_minutes,
            "costfun": cost_fun,
            "method_ts_round": row_zero_mode,
            "num_lags": num_lags,
            "set_use_pv": use_pv,
            "compute_curtailment": bool(grid.compute_curtailment),
            "maximum_power_from_grid": grid.import_max_w,
            "maximum_power_to_grid": grid.export_max_w,
        }
    )
    overrides: dict[str, Any] = {}
    warnings: list[str] = []
    for name, value in profile_settings.items():
        if value is None:
            # A profile template renders `none` to contribute nothing, e.g. an
            # ML-only setting while another forecast method is selected.
            continue
        rule = SETTINGS.get(name)
        if rule is None or not rule.profile_override:
            warnings.append(f"Ignored unsupported profile setting {name!r}.")
            continue
        overrides[name] = deepcopy(value)
    values.update(overrides)
    if "mlforecaster_cutoff_hours" in overrides:
        cutoff = _validate_ml_cutoff_hours(overrides["mlforecaster_cutoff_hours"])
        values["mlforecaster_cutoff_hours"] = cutoff
        overrides["mlforecaster_cutoff_hours"] = cutoff
    # The user's own Advanced choice outranks a profile: it is the one place
    # they said what they want these limits to be.
    values.update(
        {
            name: value
            for name, value in (solver_settings or {}).items()
            if name in _SOLVER_SETTINGS and value is not None
        }
    )
    if values["load_forecast_method"] == "mlforecaster":
        for name, default in _ML_DEFAULTS.items():
            values.setdefault(name, deepcopy(default))
        try:
            history_days = int(values["historic_days_to_retrieve"])
        except (TypeError, ValueError):
            raise ProfileError(
                "historic_days_to_retrieve must be a whole number of days, got "
                f"{values['historic_days_to_retrieve']!r}."
            ) from None
        values["historic_days_to_retrieve"] = max(9, history_days)
    if not values["inverter_is_hybrid"]:
        for name in ("inverter_power_curve_dc_ac", "inverter_power_curve_ac_dc"):
            if overrides.get(name):
                overrides.pop(name)
                values[name] = []
                warnings.append(f"Ignored profile setting {name!r}: requires a hybrid inverter.")
    # Optimisation retrieves the load history under the load sensor's name and a
    # saved model indexes it by its own `var_model`, so the two must be the same
    # series: a model trained on another sensor would raise a KeyError at
    # prediction. The sensor is the single source; a differing override is dropped.
    sensor = values.get("sensor_power_load_no_var_loads")
    if sensor:
        if values.get("var_model", sensor) != sensor:
            overrides.pop("var_model", None)
            warnings.append(
                "Ignored profile setting 'var_model': it must match "
                "'sensor_power_load_no_var_loads'."
            )
        values["var_model"] = sensor
    try:
        version = Version(backend_version or "0.17.9")
    except InvalidVersion:
        version = Version("0.17.9")
    if (
        values.get("load_forecast_method") == LOAD_FORECAST_METHOD_WEEK_MEAN
        and version < Version(MIN_EMHASS_VERSION_WEEK_MEAN)
    ):
        values["load_forecast_method"] = LOAD_FORECAST_METHOD_NAIVE
        if "load_forecast_method" in overrides:
            overrides["load_forecast_method"] = LOAD_FORECAST_METHOD_NAIVE
        warnings.append(
            f"Load forecast method '{LOAD_FORECAST_METHOD_WEEK_MEAN}' requires EMHASS "
            f"{MIN_EMHASS_VERSION_WEEK_MEAN}+; using '{LOAD_FORECAST_METHOD_NAIVE}' instead."
        )
    for name in list(values):
        rule = SETTINGS[name]
        supported = version >= Version(rule.minimum_version)
        if name == "battery_charge_power_derating":
            supported = supported and send_derating
        elif name == "battery_soc_final_reward_factor":
            supported = supported and send_soc_final_reward
        if not supported:
            if name in overrides and not (
                name == "mlforecaster_cutoff_hours" and overrides[name] == 0
            ):
                warnings.append(
                    f"Ignored profile setting {name!r}: requires EMHASS {rule.minimum_version}+."
                )
            values.pop(name)
            overrides.pop(name, None)
    if fleet is not None:
        fleet_topology, emhass = fleet
        values.update(_fleet_inverter_settings(fleet_topology, emhass))
        values["set_use_pv"] = bool(fleet_topology.pv_arrays)
        if overrides.get("set_use_pv") is False:
            warnings.append(
                "Profile setting 'set_use_pv' is ignored on a fleet site: "
                "PV planning follows the attached PV arrays."
            )
        warnings.extend(topology_warnings(fleet_topology))
        if overrides.get("set_use_battery") is False:
            warnings.append(
                "Profile setting 'set_use_battery' is ignored on a multiple-inverter site: "
                "the batteries are always planned."
            )
        warnings.extend(_fleet_battery_settings(values, fleet_topology, overrides))
    return EffectiveSettings(values, overrides, tuple(warnings))


def _battery_settings(battery: BatteryConfig) -> dict[str, Any]:
    return {
        "set_use_battery": battery.enabled,
        "battery_nominal_energy_capacity": battery.capacity_wh,
        "battery_charge_power_max": battery.charge_power_max_w,
        "battery_discharge_power_max": battery.discharge_power_max_w,
        "battery_self_discharge_power": battery.self_discharge_power_w,
        "battery_active_power_loss": battery.active_power_loss_w,
        "battery_minimum_state_of_charge": battery.soc_min,
        "battery_maximum_state_of_charge": battery.soc_max,
        "battery_target_state_of_charge": battery.soc_target,
        "battery_charge_efficiency": battery.charge_efficiency,
        "battery_discharge_efficiency": battery.discharge_efficiency,
        "set_nodischarge_to_grid": battery.no_discharge_to_grid,
        "set_nocharge_from_grid": battery.no_charge_from_grid,
        "set_battery_first_priority": battery.battery_first_priority,
        "set_battery_dynamic": battery.dynamic_enabled,
        "battery_dynamic_max": battery.dynamic_max,
        "battery_dynamic_min": battery.dynamic_min,
        "weight_battery_discharge": battery.weight_battery_discharge,
        "weight_battery_charge": battery.weight_battery_charge,
        "battery_soc_deficit_threshold": battery.soc_deficit_threshold,
        "battery_soc_deficit_cost": battery.soc_deficit_cost,
        "battery_soc_surplus_threshold": battery.soc_surplus_threshold,
        "battery_soc_surplus_cost": battery.soc_surplus_cost,
        "battery_stress_cost": battery.stress_cost,
        "battery_stress_segments": battery.stress_segments,
        "battery_charge_power_derating": [
            [round(soc, 4), round(fraction, 4)] for soc, fraction in battery.charge_power_derating
        ],
        "battery_soc_final_reward_factor": round(battery.soc_final_reward_factor, 4),
    }


def _hybrid_inverter_settings(hybrid: HybridInverterConfig) -> dict[str, Any]:
    return {
        "inverter_is_hybrid": hybrid.enabled,
        "inverter_ac_output_max": hybrid.ac_output_max_w,
        "inverter_ac_input_max": hybrid.ac_input_max_w,
        "inverter_efficiency_dc_ac": hybrid.efficiency_dc_ac,
        "inverter_efficiency_ac_dc": hybrid.efficiency_ac_dc,
    }
