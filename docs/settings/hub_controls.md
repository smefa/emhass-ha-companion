# Hub controls & actions

The **EMHASS Companion** hub device holds everyday controls, diagnostic sensors and buttons that apply without opening **Configure** or reloading the integration. Find it under **Settings → Devices & Services → EMHASS Companion → 1 device**.

## Controls

- **Mode** (select): *Automatic*, *Self-consumption*, or *Idle*. Anything other than *Automatic* stops the executor from following both battery and load plans (even without an inverter profile) and holds that steady state until changed back. Scheduled optimisation solves continue normally in the background.
- **Control enabled** (switch): master gate on writing to hardware. **Ships off**.
- **Fleet control armed** (switch, several inverters only): consent to command multi-inverter batteries; resets automatically when the fleet topology changes. See [Several batteries or inverters](multiple_inverters.md).
- **... send commands** (switch, per extra battery): allows commanding that extra battery. Ships off. The primary battery has no separate send-commands switch, but still requires **Control enabled**, **Fleet control armed** (on multi-inverter sites), an inverter profile, and no entity-write conflicts.
- **... enabled** (switch, per extra inverter): on by default. Off excludes that inverter from planning and writes nothing to it (not a power switch).
- **Cost function** (select): optimiser goal:
    - *Maximize profit* (default): weighs import cost against export income.
    - *Minimize cost*: counts only import cost (use when export pays nothing).
    - *Maximize self-consumption*: keeps solar energy at home even when exporting pays better.
- **Live value weight** (number, `0` to `1`, default `0.5`): weight given to live PV and house load readings in the first step of MPC runs (see [Solar](solar.md#blending-live-pvload-into-mpc)).
- **Spare solar threshold** (number, W, default `500`): display-only threshold for the hub's **Spare solar** reporting sensors (each surplus load uses its own headroom setting).
- **Peak target** (number, kW, only with a demand-charge network tariff): manual fallback peak ceiling prefilled from your current billing period's peak.

## Buttons

- **Recalculate now**: runs an MPC optimisation immediately from the current state (same as `emhass_companion.run_mpc`).

## Sensors

Each planning sensor carries the full series in its `forecast` attribute, which the dashboard cards read.

### The plan

- **Planned solar production**, **Planned house consumption**, **Planned grid power** (positive = import), **Planned battery power** (positive = discharge), **Planned battery level** (%).
- **End SOC target**: horizon-end battery target and reasoning in attributes (see [End SOC](../end_soc.md)).
- **Import price** / **Export price**: composed prices after multipliers, adders or templates.
- **Planned solar curtailment**: shown only when curtailment is enabled.
- **Planned inverter power**: AC power over the plan (hybrid inverter only).

### Money

- **Forecast cost next 24 h** / **Forecast savings next 24 h**: always present, with `hourly_cost`, `hourly_savings` and `covers_full_window`.
- **Energy cost today** / **Savings today**: metered day-to-date totals (requires [Cost and savings](cost_and_savings.md)).
- **Solar savings today** / **Battery savings today**: split shown when a solar meter is configured.

### Spare solar

Always present, using **Spare solar threshold** above:

- **Spare solar** (power sensor + binary sensor), **Spare solar energy** (kWh remaining in current daylight block), **Spare solar from** / **Spare solar until**.

### Checking on it

- **Battery action**: what the executor did (or would do) this cycle and why.
- **Optimisation status**: result of the last solve.
- **Plan out of date** (binary sensor): on when the plan is too old to act on.
- **Source readings unavailable** (binary sensor): on when an input entity stopped reporting; `blind_critical_entities` lists critical ones.
- **Planned cost**: EMHASS's raw objective value for the last solve (not a daily money total; use **Forecast cost next 24 h** for money).
- **Last request to EMHASS**: exact JSON payload of the last request (disabled by default; enable when troubleshooting).

### House load

- **House load (without deferrables)**: present only when you chose *Create a house load sensor* under [House consumption](house_consumption.md).

## Write settings to EMHASS

Because Companion sends its settings on every API call, EMHASS's own web UI can show older saved values. **`emhass_companion.export_settings`** (*administrators only*) copies Companion's static settings into EMHASS's saved configuration via the HTTP API so manual UI runs look closer to Companion's. Companion itself never needs this.

It reads EMHASS's current config, replaces only keys Companion owns (keeping connections, credentials, storage paths and unrelated settings untouched), and writes the result back. It **overwrites/clears** Companion-managed features including a saved heat topology, battery charge taper, inverter power curves, multi-battery toggle and placeholder tariff defaults if no profile sets them. It never writes live values (SOC, forecasts, temporary limits, deferrable loads, or the control switch). See [Settings ownership](../settings_ownership.md).

## Actions

Call these from **Developer tools → Actions**, scripts or automations. Administrator-only actions still work when called from scripts/automations with no user attached.

| Action | What it does | Fields | Who |
| --- | --- | --- | --- |
| [`emhass_companion.run_mpc`](#run_mpc) | Re-plans from the current state | none | anyone |
| [`emhass_companion.run_dayahead`](#run_dayahead) | Rebuilds the plan across the whole horizon | none | anyone |
| [`emhass_companion.train_load_forecaster`](#train_load_forecaster) | Retrains the ML load forecaster | none | anyone |
| [`emhass_companion.set_hot_water_plan`](#set_hot_water_plan) | Replaces a hot-water tank's whole plan | `device_id`, `periods` | anyone |
| [`emhass_companion.set_snow_cover`](#set_snow_cover) | Overrides snow-cover detection | `mode` | anyone |
| [`emhass_companion.set_battery_reserve`](#set_battery_reserve) | Schedules a temporary minimum battery SoC (EMHASS 0.19.0+) | `target_soc`, `start_time`, `end_time`, `reason` | anyone |
| [`emhass_companion.clear_battery_reserve`](#clear_battery_reserve) | Cancels any active or scheduled battery reserve | none | anyone |
| [`emhass_companion.export_settings`](#export_settings) | Saves Companion's static settings into EMHASS | none | administrators |
| [`emhass_companion.set_advanced_options`](#set_advanced_options) | Sets expert-only options kept out of the UI | `start_control_off` | administrators |
| [`emhass_companion.test_profile`](#test_profile) | Shows what a data source profile returns | `profile`, `options`, `limit` | administrators |
| [`emhass_companion.typical_load_forecast`](#typical_load_forecast) | Builds the *Typical household* forecast | `day`, `average_w` | anyone |

### run_mpc

Same as the **Recalculate now** button: runs an MPC optimisation immediately.

```yaml
action: emhass_companion.run_mpc
```

### run_dayahead

Runs a full optimisation across the whole planning horizon (normally triggered automatically at startup, when new prices arrive, or at the fallback time).

```yaml
action: emhass_companion.run_dayahead
```

### train_load_forecaster

Retrains EMHASS's ML load forecaster immediately. Only works when the forecast method is *Machine-learning forecaster*. Normally trains automatically (initially once history exists, on config changes, and weekly).

```yaml
action: emhass_companion.train_load_forecaster
```

### set_hot_water_plan

Replaces a water tank's periods atomically (1 to 8 periods). See [Thermal loads](thermal_loads.md#water-tank-with-an-immersion-heater) for fields and an example.

### set_snow_cover

Overrides [Snow on the panels](solar.md#snow-on-the-panels): `covered` (hold until measured output recovers), `clear` (hold until next snowfall), or `auto` (resume automatic detection).

```yaml
action: emhass_companion.set_snow_cover
data:
  mode: clear
```

### set_battery_reserve

Asks EMHASS 0.19.0+ (`naive-mpc-optim`) to keep battery SOC at or above `target_soc` (%) from `start_time` (defaults to now) until `end_time`.

```yaml
action: emhass_companion.set_battery_reserve
data:
  target_soc: 80
  start_time: "2026-11-02 20:00:00"
  end_time: "2026-11-03 08:00:00"
  reason: Storm warning
```

### clear_battery_reserve

Cancels any active or scheduled battery reserve and returns to normal optimisation.

```yaml
action: emhass_companion.clear_battery_reserve
```

### export_settings

*Administrators only.* See [Write settings to EMHASS](#write-settings-to-emhass) above before calling.

```yaml
action: emhass_companion.export_settings
```

### set_advanced_options

*Administrators only.* Persists expert-only options kept out of the UI. Call without fields and with `response_variable` to inspect current values.

- `start_control_off` (`false` by default): when `true`, `switch.emhass_companion_control_enabled` starts off after every HA restart or integration reload instead of restoring its previous ON state.

```yaml
action: emhass_companion.set_advanced_options
data:
  start_control_off: true
response_variable: result
```

### test_profile

*Administrators only.* Resolves a profile and returns its output (including resolved EMHASS settings, which can contain API keys). See [Troubleshooting](../troubleshooting.md) and [Writing a profile](../profiles.md).

```yaml
action: emhass_companion.test_profile
data:
  profile: price/nordpool_custom
  options:
    entity: sensor.nordpool_kwh_se3_sek_3_10_025
  limit: 10
response_variable: result
```

### typical_load_forecast

Internal helper backing the *Typical household* load profile. Listed because it appears in **Developer tools → Actions**.
