# Entities

## Hub

| Entity | Description |
| --- | --- |
| `sensor.*_planned_solar_production` | Planned PV, with the full series in its `forecast` attribute |
| `sensor.*_planned_house_consumption` | Planned baseline house load |
| `sensor.*_planned_grid_power` | Positive = import, negative = export |
| `sensor.*_planned_solar_curtailment` | PV the plan gives up. Only if *Let EMHASS optimise PV curtailment* is on |
| `sensor.*_planned_inverter_power` | AC side of a hybrid inverter: positive = DC to AC, negative = AC to DC. Only if you configured a hybrid inverter |
| `sensor.*_planned_battery_power` | Positive = discharge, negative = charge. Only with a battery |
| `sensor.*_planned_battery_level` | Planned battery charge level (%). Only with a battery |
| `sensor.*_battery_reserve` | Temporary minimum battery SoC status: `off`, `scheduled` or `active` (EMHASS 0.19.0+ `soc_floor`). Attributes: `target_soc`, `start_time`, `end_time`, `reason`, `soc_min`, `soc_max`, `supported`. Only with a battery |
| `sensor.*_end_soc_target` | The battery level the plan aims for at the horizon's end, with reasoning in attributes (`reason`, `cover_energy_wh`, `cover_until`, `sale_blocked`, ...). See [End SOC](end_soc.md) |
| `sensor.*_import_price` / `*_export_price` | Composed buy and sell prices |
| `sensor.*_optimisation_status` | Result of the last solve |
| `sensor.*_planned_cost` | EMHASS's own objective value for the current plan. Not money you can total up; see [Cost and savings](savings.md) |
| `sensor.*_energy_cost_today` | Actual net grid cost today. Requires cost tracking enabled plus both grid import and export meters |
| `sensor.*_savings_today` | Today's saving against a house with no solar and no battery. Requires cost tracking enabled plus both grid import and export meters |
| `sensor.*_solar_savings_today` / `*_battery_savings_today` | Savings split between solar and battery. Requires cost tracking enabled, both grid meters, and a solar meter |
| `sensor.*_energy_charged_into_<battery>_today` / `*_energy_discharged_from_<battery>_today` | Daily energy into/out of each metered battery, resetting at local midnight. Created whenever cost tracking is usable and battery energy meters are configured (single- or multi-inverter) |
| `sensor.*_forecast_cost_next_24_h` / `*_forecast_savings_next_24_h` | Forecast cost and savings priced off the current plan for the next 24 hours |
| `sensor.*_spare_solar` | Current spare PV power (W) with full `forecast` attribute. Always present |
| `sensor.*_spare_solar_energy` | Remaining spare solar energy (kWh) in the current daylight block. Always present |
| `sensor.*_spare_solar_from` / `*_spare_solar_until` | Start and end timestamps of the current spare-solar reporting block. Always present |
| `binary_sensor.*_spare_solar` | On when spare solar is above **Spare solar threshold**. Always present |
| `sensor.*_house_load_without_deferrables` | Net house load created from total house power minus active deferrable loads. Only if *Create a house load sensor* was chosen |
| `sensor.*_battery_action` | What the executor did or would do, and why. See [Handing over control](install/handing_over_control.md) |
| `sensor.*_last_request_to_emhass` | Exact payload of the last optimisation request. Diagnostic, disabled by default. See [Troubleshooting](troubleshooting.md) |
| `sensor.*_network_tariff_status` | Diagnostic, always present: `not_configured`, `profile_error`, `peak_tracking_off`, `demand_charge_not_priced` or `active`. Attributes: `profile`, `bands`, `demand_charges`, `peak_trackers`, `holiday_lookup_degraded`, `not_priced_reason` |
| `sensor.*_network_tariff_band` | Active energy band name, with adder and next change in attributes. Only with a network tariff configured |
| `sensor.*_demand_charge_rate` | Effective `capacity_cost_per_kw` priced right now, diagnostic. Only with a network tariff defining a demand charge. Multi-component tariffs expose extra components under `components` |
| `sensor.*_period_peak` | Demand-charge aggregate incurred so far this billing period. Only with a demand-charge network tariff and grid import meter |
| `sensor.*_peak_headroom` | Headroom before setting a new billing-period peak. Same condition as above |
| `number.*_peak_target` | Manual fallback peak ceiling (kW) for demand-charge tariffs |
| `sensor.*_phase_headroom` | Symmetric charging room left on the main fuse's worst phase (W). Only if a main fuse is configured; see [Dynamic grid limits](grid_limits.md#three-phase-imbalance-the-phase-guard) |
| `binary_sensor.*_phase_guard_active` | On while forced charging is clamped below the plan to protect the main fuse. Same condition as above |
| `binary_sensor.*_panels_snow_covered` | Diagnostic. On while the solar forecast is scaled down for detected snow cover; see [Snow on the panels](settings/solar.md#snow-on-the-panels). Attributes: `state`, `ratio`, `factor`, `since`, `source` |
| `binary_sensor.*_plan_out_of_date` | On when the plan is too old to act on |
| `binary_sensor.*_source_readings_unavailable` | On when any input entity stopped reporting; see [Troubleshooting](troubleshooting.md#when-a-source-stops-reporting) |
| `switch.*_control_enabled` | Master gate on writing to hardware. Ships **off** |
| `select.*_mode` | *Automatic*, *Self-consumption* or *Idle*. Anything but *Automatic* suspends control |
| `select.*_cost_function` | Optimiser objective: *Maximize profit*, *Minimize cost* or *Maximize self-consumption* |
| `number.*_live_value_weight` | Weight (`0`-`1`, default `0.5`) blending live PV/load readings into the first MPC step |
| `number.*_spare_solar_threshold` | Display-only threshold (W, default `500`) for the hub's spare-solar reporting sensors |
| `button.*_recalculate_now` | Run an MPC optimisation immediately. Rebuilding day-ahead and retraining ML are [actions](settings/hub_controls.md#actions) only |

Cost and savings *today* entities exist only once enabled with meters under **Configure → [Cost and savings](settings/cost_and_savings.md)**. Battery entities exist only with a battery configured. Network-tariff entities (aside from `network_tariff_status`) exist only once a network profile is selected under **Configure → [Network tariff](settings/network_tariff.md)**.

Actions for scripts and automations (`run_mpc`, `run_dayahead`, `train_load_forecaster`, `set_snow_cover`, `set_battery_reserve`, `clear_battery_reserve`, `set_hot_water_plan`, `export_settings`, `set_advanced_options`, `test_profile`, `typical_load_forecast`) are all documented under [Hub controls & actions](settings/hub_controls.md#actions).

## Several batteries or inverters

Only present once a second inverter has been added; see [Several batteries & inverters internals](multiple_inverters.md) and [Several batteries or inverters](settings/multiple_inverters.md).

| Entity | Kind | Meaning |
| --- | --- | --- |
| Planned power of *battery* | sensor | Planned battery power, positive discharging; attributes carry setpoint, action and plan series |
| Planned level of *battery* | sensor | Planned charge level (%) |
| Planned AC power of *inverter* | sensor | Planned AC output |
| Opposing battery flow | sensor | Power charged into one battery while another discharges |
| Fleet control armed | switch | Consent to command the fleet; resets when topology changes |
| *Battery* send commands | switch | Per extra battery; ships off |
| *Inverter* enabled | switch | Per extra inverter; ships on. Off excludes it from planning and writes nothing (reloads integration) |

## Deferrable and thermal loads

See [Deferrable loads](settings/deferrable_loads.md), [Thermal loads](settings/thermal_loads.md), [Deferrable loads internals](deferrable_loads.md) and [Thermal loads internals](thermal_loads.md) for per-load entities. Deferrable load power is a text entity (`text.<load>_power_when_running`), accepting a single value or a comma-separated [sequence](deferrable_loads.md#sequence-loads); thermal loads use a number entity.

## EMHASS entity names

If you are replacing a bare EMHASS install, **Settings → Devices & services → EMHASS Companion → Configure → [EMHASS entity names](settings/entity_names.md)** switches hub plan sensors to EMHASS's own entity IDs:

| Companion | EMHASS |
| --- | --- |
| `sensor.*_planned_solar_production` | `sensor.p_pv_forecast` |
| `sensor.*_planned_house_consumption` | `sensor.p_load_forecast` |
| `sensor.*_planned_grid_power` | `sensor.p_grid_forecast` |
| `sensor.*_planned_battery_power` | `sensor.p_batt_forecast` |
| `sensor.*_planned_battery_level` | `sensor.soc_batt_forecast` |
| `sensor.*_planned_solar_curtailment` | `sensor.p_pv_curtailment` |
| `sensor.*_planned_inverter_power` | `sensor.p_hybrid_inverter` |
| `sensor.*_optimisation_status` | `sensor.optim_status` |
| `sensor.*_planned_cost` | `sensor.total_cost_fun_value` |
| `sensor.*_import_price` | `sensor.unit_load_cost` |
| `sensor.*_export_price` | `sensor.unit_prod_price` |

`sensor.p_pv_curtailment` is renamed only when curtailment is enabled, and `sensor.p_hybrid_inverter` is renamed only when a hybrid inverter is configured. `sensor.total_cost_profit_value` is not used because modern EMHASS publishes a single `total_cost_fun_value`.

With this option on, each renamed series sensor also publishes EMHASS-shaped forecast attributes (`forecasts`, `battery_scheduled_power`, `battery_scheduled_soc`, `unit_load_cost_forecasts`, `unit_prod_price_forecasts`) alongside Companion's `forecast` attribute. Scalar sensors (`optim_status` and `total_cost_fun_value`) do not carry forecast series attributes. Turning the option off restores the previous IDs.

Two limits apply:

- **Per-load sensors are not renamed.** EMHASS numbers them by load order (`P_deferrable0`, `P_deferrable1`, ...), and HA entity IDs do not move once assigned, so adding or renaming a load would silently mislabel appliances.
- **Occupied IDs keep Companion names.** If EMHASS is still publishing those IDs, a repair notice lists the conflicts. Turn off publishing in EMHASS (clear `publish_prefix` or stop calling its publish-data action), delete the leftover entities, and reload EMHASS Companion.
