# Entities

## Hub

| Entity | |
|---|---|
| `sensor.*_planned_solar_production` | Planned PV, with the full series in its `forecast` attribute |
| `sensor.*_planned_house_consumption` | Planned load |
| `sensor.*_planned_grid_power` | Positive = import, negative = export |
| `sensor.*_planned_solar_curtailment` | PV the plan gives up. Only if *Let EMHASS curtail* is on |
| `sensor.*_planned_inverter_power` | AC side of a hybrid inverter: positive = DC to AC, negative = AC to DC. Only if you configured a hybrid inverter |
| `sensor.*_planned_battery_power` | Positive = discharge, negative = charge |
| `sensor.*_planned_battery_level` | Percent |
| `sensor.*_battery_reserve` | Temporary minimum battery SoC status: `off`, `scheduled` or `active` (EMHASS 0.19.0+ `soc_floor`). Attributes: `target_soc`, `start_time`, `end_time`, `reason`, `soc_min`, `soc_max`, `supported`. Only if you configured a battery |
| `sensor.*_end_soc_target` | The battery level the plan aims for at the horizon's end, with the why in its attributes (`reason`, `cover_energy_wh`, `cover_until`, `sale_blocked`, …) — see [End SOC](end_soc.md) |
| `sensor.*_import_price` / `*_export_price` | Composed prices |
| `sensor.*_optimisation_status` | Result of the last solve |
| `sensor.*_planned_cost` | EMHASS's own objective value for the current plan. Not money you can total up — see [Cost and savings](savings.md) |
| `sensor.*_energy_cost_today` | What the grid actually cost today, net of export income |
| `sensor.*_savings_today` | Today's saving against a house with no solar and no battery, with every input in its attributes |
| `sensor.*_solar_savings_today` / `*_battery_savings_today` | That saving split in two. Only if you configured a solar meter |
| `sensor.*_forecast_cost_24h` / `*_forecast_savings_24h` | The same, priced off the current plan for the next 24 hours |
| `sensor.*_battery_action` | What the executor did or would do, and why — see [Handing over control](handing_over_control.md) |
| `sensor.*_last_request_to_emhass` | The exact payload of the last optimisation request. Diagnostic, disabled by default — see [Troubleshooting](troubleshooting.md) |
| `sensor.*_network_tariff_status` | Diagnostic, always present: `not_configured`, `profile_error`, `peak_tracking_off`, `demand_charge_not_priced` or `active`. Attributes: `profile`, `bands`, `demand_charges`, `peak_trackers`, `holiday_lookup_degraded`, `not_priced_reason` |
| `sensor.*_network_tariff_band` | The active energy band's name, with the adder and next change in its attributes. Only if you configured a network tariff — see [Network tariffs](network_tariffs.md) |
| `sensor.*_demand_charge_rate` | The effective `capacity_cost_per_kw` a network tariff's demand charge prices out to right now, diagnostic. Only with a network tariff configured. With multi-component tariffs (EMHASS 0.18.3+), the native value is component 0; other components appear under a `components` attribute |
| `sensor.*_period_peak` | The demand-charge aggregate incurred so far this billing period. Only if the network tariff defines a demand charge |
| `sensor.*_peak_headroom` | How much more can be drawn before a new billing-period peak is set. Same condition as above |
| `number.*_peak_target` | The manual fallback ceiling used while a windowed demand charge can't yet be priced directly. Same condition as above |
| `sensor.*_phase_headroom` | Symmetric charging the main fuse's worst phase has room for right now, in W. Only if you configured a main fuse — see [Dynamic grid limits](grid_limits.md#three-phase-imbalance-the-phase-guard) |
| `binary_sensor.*_phase_guard_active` | On while a forced charge is being held below the plan to protect the main fuse. Same condition as above |
| `binary_sensor.*_panels_snow_covered` | Diagnostic. On while the solar forecast is being scaled down because the panels look snow covered — see [Snow on the panels](setup.md#snow-on-the-panels). Attributes: `state` (`covered` or `suspected`), `ratio`, `factor`, `since`, `source` |
| `binary_sensor.*_plan_out_of_date` | The plan is too old to act on |
| `binary_sensor.*_source_readings_unavailable` | One of the entities this integration reads has stopped reporting — see [Troubleshooting](troubleshooting.md#when-a-source-stops-reporting) |
| `switch.*_control_enabled` | Master gate on acting. Ships **off** |
| `select.*_mode` | Anything but *Automatic* suspends control |
| `button.*_recalculate_now` | Run on demand. Rebuilding the day-ahead plan and training the load forecaster are [actions](guide/actions.md) only |

Cost and savings entities only exist once you have pointed the integration at
your meters, under **Configure → Cost and savings** — see
[Cost and savings](savings.md).

Battery entities only exist if you configured a battery. Solar-surplus hub
entities (`sensor.*_solar_surplus*`) only exist once a surplus load does — see
[Surplus loads](surplus_loads.md). Network-tariff entities only exist once
you've selected a network profile under **Configure → Network tariff** — see
[Network tariffs](network_tariffs.md).

Actions for scripts and automations: `emhass_companion.run_mpc` (the
recalculate button), `emhass_companion.run_dayahead` and
`emhass_companion.train_load_forecaster`, which have no button.
`emhass_companion.set_snow_cover` overrides the snow detection, with no entity.
`emhass_companion.set_battery_reserve` and `emhass_companion.clear_battery_reserve`
schedule or cancel a temporary battery SoC reserve (EMHASS 0.19.0+ `soc_floor`,
reflected on `sensor.*_battery_reserve` and controllable from `custom:emhass-reserve-card`).
`emhass_companion.export_settings` (**Write settings to EMHASS**) is an action
only, with no button or entity; administrators only. See
[Hub controls](guide/hub_controls.md#write-settings-to-emhass). Every action is
described, with fields and examples, in [Actions](guide/actions.md).

## Several batteries or inverters

Only present once a second inverter has been added; see
[Several batteries and inverters](multiple_inverters.md).

| Entity | Kind | Meaning |
|---|---|---|
| Planned power of *battery* | sensor | planned battery power, positive discharging; attributes carry the setpoint, action and the plan series |
| Planned level of *battery* | sensor | planned charge level |
| Energy charged into / discharged from *battery* today | sensor | energy, resets at local midnight |
| Planned AC power of *inverter* | sensor | planned AC output |
| Opposing battery flow | sensor | power charged into one battery while another discharges |
| Fleet control armed | switch | consent to command the fleet; withdrawn when the topology changes |
| *Battery* send commands | switch | per extra battery; off by default |
| *Inverter* enabled | switch | per extra inverter; on by default. Off leaves it out of the plan and writes nothing to it (reloads the integration). Not a power switch |

## Deferrable and thermal loads

See [deferrable_loads.md](deferrable_loads.md) and
[thermal_loads.md](thermal_loads.md) for the per-load entities. Power
is a text entity (`text.<load>_power_when_running`), not a number: one value
is a constant load, several comma-separated values are a
[sequence](deferrable_loads.md#sequence-loads). Thermal loads keep a number.

## EMHASS entity names

If you are replacing a bare EMHASS install, your dashboards, template sensors
and automations are written against the entity ids EMHASS publishes under, and
nothing in Home Assistant will tell you those ids stopped being written.

**Settings → Devices & services → EMHASS Companion → Configure → EMHASS entity
names** switches the hub sensors over to those ids:

| Companion | EMHASS |
|---|---|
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

The last two rows of the first group only apply if you have those sensors —
they exist on the same condition EMHASS emits the column, so a house with no
hybrid inverter has neither the sensor nor the id.

`sensor.total_cost_profit_value` is **not** in this list. Modern EMHASS
publishes one cost entity, `total_cost_fun_value`, aggregating every
`cost_fun_*` column; the `_profit_` form is a legacy name from when that entity
was named after the chosen `costfun`.

The setup wizard offers this too, but only if EMHASS entities already exist —
otherwise it never asks, and the Companion's own names are used.

Matching the id is not enough on its own for anything that reads the forecast
series, so with the option on each of these sensors also carries the series in
EMHASS's shape — `forecasts` (or `battery_scheduled_power`,
`battery_scheduled_soc`, `unit_load_cost_forecasts`,
`unit_prod_price_forecasts`), a list of `{"date": …, "<object_id>": "<value>"}`
with values as strings, starting at the current timestep. The Companion's own
`forecast` attribute stays alongside it, because the dashboard cards read that.

Turning the option back off restores the ids the sensors had before, so it is
safe to try.

Two limits worth knowing:

- **Per-load sensors are not renamed.** EMHASS numbers those `P_deferrable0`,
  `P_deferrable1` and so on by load order, but a Home Assistant entity id never
  moves once assigned — adding or renaming a load would leave the number
  pointing at a different appliance, silently and permanently.
- **If EMHASS is still publishing, the ids are already taken.** Home Assistant
  will not move a sensor onto an occupied id, so those keep their Companion
  names and a repair notice names them. Turn off publishing in EMHASS (clear
  `publish_prefix`, or stop calling its publish-data action), delete the
  leftover entities, then reload EMHASS Companion.
