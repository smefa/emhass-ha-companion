# Writing a profile

A profile teaches EMHASS Companion how to read one data source, or how to drive one inverter. It is **data, not code**: a YAML file with no Python in it.

That choice is deliberate. A Python plugin folder inside the integration would be wiped by every update, is an arbitrary-code-execution surface, and breaks whenever Home Assistant changes an API. Profiles survive updates, are reviewable, are testable as fixtures, and need no Python to contribute.

## Where profiles live

```
custom_components/emhass_companion/profiles/builtin/<kind>/   shipped
<config>/emhass_companion/profiles/<kind>/                    yours
```

`<kind>` is `price`, `pv`, `load`, `temperature`, `inverter` or `network`.

Your directory is outside the integration, so **Marketplace (or HACS) updates never delete your files**. A file whose name matches a built-in *replaces* it, which means you can patch a broken built-in locally instead of waiting for a release.

Reload the integration after adding or editing a profile.

## Minimum shape

```yaml
name: Human readable name        # shown during setup
kind: price                      # price | pv | load | temperature | inverter | network
version: 1                       # 1 for source/temperature/network; 2 for inverter with control:
description: One line, shown when choosing a source.
```

A source profile must then do at least one of:

- define a **`source`** block, to fetch a time series itself, or
- define an **`emhass`** block, to hand the job to EMHASS's own forecasting

A profile doing neither is rejected at load time, because it would contribute nothing.

## `detect`: when to offer this profile

```yaml
detect:
  integration: solcast_solar      # only offered if this integration is loaded
```

```yaml
detect:
  any_integration: [nordpool, entsoe]
```

```yaml
detect:
  always: true                    # always offered
```

```yaml
detect:
  integration: forecast_solar
  service: forecast_solar.get_forecast  # and only once this action exists
```

This is what keeps the setup flow short: nobody is asked to choose between thirty sources when only two are installed.

## `options`: the questions asked during setup

Each option becomes a field, using any [Home Assistant selector](https://www.home-assistant.io/docs/blueprint/selectors/).

```yaml
options:
  entity:
    name: Nord Pool sensor
    description: The sensor exposing raw_today and raw_tomorrow.
    required: true                # default
    selector:
      entity:
        integration: nordpool
        domain: sensor
```

Answers are available everywhere else in the profile as `{{ options.<key> }}`.

### Keeping rarely-changed options out of the way: `advanced`

```yaml
options:
  attribute:
    name: Attribute name
    default: forecast
    selector: {text: {}}
  time_field:
    advanced: true            # default false
    name: Timestamp field
    default: datetime
    selector: {text: {}}
```

An option with `advanced: true` is shown in the form's collapsed **Advanced
settings** section instead of the main view. Use it for the format details of an
unusual sensor, fixed option names and other per-profile constants that the
default already gets right. The collapsed section still saves its defaults, and
the answers are stored and templated exactly as before.

**An advanced option must be safe to leave alone**, so it needs a `default`. A
profile that marks a required option without one as `advanced: true` is rejected
when it loads: a hidden field with no value would leave the form unable to save.
Anything the user has to fill in, such as the entity to read, stays in the main
view.

> Selector configuration is validated when the profile loads. Note `NumberSelector` rejects a `step` below `0.001`: use `step: any` for prices and scale factors.

## `source`: fetching a series

Three types. Anything they cannot express belongs in a `template` source, **not** in a new keyword.

### `attributes`: read list-valued attributes

The common case: an integration already exposes a forecast as an attribute.

```yaml
source:
  type: attributes
  entity: "{{ options.entity }}"      # a string, or a list of entity ids
  attributes: [raw_today, raw_tomorrow]   # concatenated in order
series:
  time: start
  value: value
```

A missing attribute is skipped with a debug log, not an error (`raw_tomorrow` is legitimately absent until the market publishes). A missing *entity* is an error.

That behaviour is also what lets one profile cover both the one-attribute and
two-attribute cases: list an optional second attribute whose name comes from an
option, and a blank value simply finds nothing and is skipped.

An `attributes` source may also declare `forecast_attributes` (a list of
attribute names carrying modelled forecast slots beyond known data, as in
`price/energypriceforecast.yaml`). Forecast records are merged with
`attributes`, with real records winning on any timestamp overlap.

### `service`: call an action that returns data

```yaml
source:
  type: service
  service: nordpool.get_prices_for_date
  for_days: [0, 1]                    # engine iterates; exposes {{ day }}
  data:
    config_entry: "{{ options.config_entry }}"
    date: "{{ day }}"
  response_path: "{{ options.area }}" # dotted path into the response
series:
  time: start
  value: price
  scale: 0.001                        # per MWh -> per kWh
```

A call for a *future* day that fails is skipped rather than failing the run, since tomorrow's data does not exist for most of the day. A failure on day `0` is an error.

The path should land on a list of records. An action that answers with a flat `{timestamp: number}` map instead, such as `forecast_solar.get_forecast`, is read as records with the fields `time` and `value`.

### `template`: the escape hatch

Must render to a list of records. This is deliberately the same thing people already write inside `rest_command` payloads, so porting an existing setup is copy-paste.

```yaml
source:
  type: template
  value: >
    {{ (state_attr('sensor.my_prices', 'today') or [])
       + (state_attr('sensor.my_prices', 'tomorrow') or []) }}
series:
  time: t
  value: p
```

## `series`: mapping records

```yaml
series:
  time: period_start     # field holding the timestamp
  value: pv_estimate     # field holding the number
  scale: 1000            # optional, default 1
  offset: 0              # optional, default 0, applied after scale
```

Every field may be a template, so a profile can expose the choice as an option rather than shipping one variant per combination:

```yaml
series:
  time: period_start
  value: "{{ options.estimate }}"     # pv_estimate / pv_estimate10 / pv_estimate90
  scale: 1000
```

Rules the engine applies:

- Timestamps **must carry a timezone**. Everything is normalised to UTC internally.
- Records are sorted; on duplicate timestamps the **later record wins** (concatenated "today" and "tomorrow" blocks often share a boundary).
- A record whose value is `null` is skipped as a data gap. A non-numeric value is an error.

Declare what you produced:

```yaml
unit: watts               # pv and load profiles
unit: currency_per_kwh    # price profiles: raw spot, before tariff composition
unit: celsius             # temperature profiles
```

Price profiles should return **raw spot**. Buy/sell composition is the user's tariff configuration. If your source already includes VAT and fees and cannot be made to exclude them, say so in `notes:` and tell users to select *Already includes costs*.

## `emhass`: contributing settings instead

For sources that fetch nothing and instead let EMHASS do the work:

```yaml
emhass:
  set_use_pv: true
  weather_forecast_method: open-meteo
  pv_module_model: ["{{ options.peak_power_w }}"]
```

Keys are allowlisted EMHASS static runtime settings, using current long names rather than legacy short aliases. Templates render with their real types, so numbers arrive as numbers, and also receive `{{ recorder_keep_days }}` (Home Assistant Recorder's `purge_keep_days`, or `None` if unavailable). See [settings ownership](settings_ownership.md) for supported settings and backend-version requirements.

Supported settings are merged into every optimisation request after the integration's defaults, so a profile can override a default, which is how *No solar* works. Profiles cannot override live inputs, load schedules/progress, timestep, rounding, battery count, topology or physical grid limits. Unknown, backend-owned, null and unsupported-version settings are ignored with key-only warnings. Backend credentials must never be placed in a profile.

## `inverter` profiles

Map options to your existing entities, and actions to service calls against your existing integration. This integration never talks to hardware directly.

```yaml
name: Example hybrid inverter
kind: inverter
version: 2
control:
  archetype: mode_and_magnitude
  power_unit: w
  lifetime: persistent
  deadband_w: 100
  min_write_interval_s: 0
  restore_required: true
sensors:
  battery_soc: "{{ options.soc_entity }}"
limits:
  battery_capacity_wh: 10000
actions:
  self_consume:
    - service: select.select_option
      target: {entity_id: "{{ options.mode_select }}"}
      data: {option: "Self Consumption"}
  force_charge:
    - service: number.set_value
      target: {entity_id: "{{ options.power_number }}"}
      data: {value: "{{ power }}"}
    - service: select.select_option
      target: {entity_id: "{{ options.mode_select }}"}
      data: {option: "Forced Charge"}
  force_discharge: ...
  idle: ...
```

`sensors:` and `limits:` are accepted by the schema and reserved for future
pre-fill; the config flow does not yet apply them automatically.

Action templates receive these variables:

- `{{ power }}`: ready to write, converted to the profile's `power_unit`, signed if `signed: true`, boosted, clamped, and rounded.
- `{{ power_w }}`: raw signed watts from the plan (EMHASS convention: negative = charge, positive = discharge).
- `{{ magnitude_w }}`: `abs(power_w)`, unconverted.
- `{{ duration_min }}`: from `control.duration_min`, for `expires` or `watchdog` profiles.
- `{{ curtail_w }}`: converted to `control.curtail_unit` (populated for `curtail` and `uncurtail`; `0` otherwise).
- `{{ soc }}` and `{{ soc_target }}`: current and target battery SOC percentages.
- `{{ no_discharge_to_grid }}`: true when *Block battery export to grid* is on in battery settings, so a discharge action can cap discharge at the house load instead of forcing it out.
- `{{ action }}`: the action name being rendered.
- `{{ options.<key> }}`: values from the setup form.
- `{{ decision }}`: `{action, intent, power_w, reason, phase_cut_w, phase_guard_active}`. `intent` is one of `plan`, `guard`, `manual`, or `fallback`.
- `{{ slot }}`: real current-slot boundaries and remaining time (`start`, `end`, `duration_s`, `step_minutes`, `remaining_s`, `remaining_min_floor`, `remaining_min_ceil`).
- `{{ health }}`: entry health (`plan_usable`, `plan_stale`, `plan_degraded`, `blind_sources`, `control_enabled`, `system_mode`, `optim_status`).
- `{{ plan }}`: entry-bound current and future plan rows (per-battery in fleet mode), or `None`.
- `{{ last_applied }}`: `{action, power_w, handback, at, age_s, override_active, steps_by_id}` reflecting what actually executed on this axis.
- `{{ tou }}`: compiled local-time TOU schedule when `control.tou` is configured (`valid`, `step_minutes`, `dst_clamped`, `truncated`, `windows`, `current_window`, `next_window`, `has_charge_window`, `has_discharge_window`, `has_grid_charge_window`, `current_charge_w`, `current_discharge_w`).

Any action can call `script.turn_on` instead, which covers inverters needing multi-step or conditional sequences without a plugin loader.

Curtailment actions must be paired: defining `curtail` without `uncurtail` (or vice versa) fails validation when the profile loads.

Action steps may set `required_target: true` when a missing actuator must block an action. The engine checks its rendered `target` before executing any steps and reports a profile error if it is blank. Other steps retain the optional blank-target skip behavior. The Deye and Huawei profiles use this to require reconfiguration when a mandatory target is missing.

### Schedule-based and TOU profiles

For TOU and schedule-based inverters, the engine provides opt-in primitives so profiles stay concise and avoid self-referential Companion entity pickers:

- `control.dispatch: reconcile` (default: `command`) compares normalized rendered steps against the last executed steps on that axis instead of only `(action, power_w)`. Transitions between healthy `self_consume` and safety/manual handback (`intent: fallback` or `manual`) are never suppressed, and bypass `min_write_interval_s` when entering handback. On `reconcile` profiles defining `restore`, handback routes through `restore` once instead of repeating on every fallback tick.
- `control.tou` compiles the plan into contiguous local-time windows using actual row boundaries (handling 15, 30, and 60 minute cadences), optional midnight splits (`24:00` or `23:59`), `max_windows` truncation, phase-guard floor-rounded current-slot caps, and DST handling (`clamp`, `drop_ambiguous`, or `reject`) without blacking out the whole horizon a day early.
- Shared `vars:` can be declared at the top level of an inverter profile or inside an action block (`{vars: {...}, steps: [...]}`). Variables are evaluated sequentially once per action before step rendering.
- Step metadata keys:
  - `when`: boolean or template evaluated before rendering targets/data; false omits the step.
  - `id`: optional name stored in `last_applied.steps_by_id` after the step actually executes.
  - `continue_on_error`: collect failures and continue running later steps (always active during `restore`).
  - `skip_if_unchanged`: skip a step during normal dispatch when the last executed call for that target matches (ignored during `restore`).
  - `override: start | stop`: tracks timed override ownership across restarts. `stop` is skipped outside `restore` when no override is active.
  - `min_remaining_s` and `clamp_duration_to_slot`: checked at dispatch time (after earlier blocking writes) so timed commands are floor-clamped to the slot end or skipped if too little time remains.
- Held axes and active overrides are persisted in Home Assistant storage per config entry so an orphaned schedule is restored on startup if control is disabled.
- The executor reports `battery_applied` and `curtail_applied` separately on the decision attributes alongside `applied` and `intent`.

> **Writing an inverter profile?** Start from
> **[inverter_profile_template.yaml](inverter_profile_template.yaml)**: one
> self-contained file covering the `control:` block, the unit conversions, the
> command-lifetime rules and a worked example per control model. It is a valid
> profile as it stands, and a test keeps it that way.

### Step sizes and how often it writes

Three `control:` settings decide how finely and how often a profile writes.
Set them in your profile. A profile can also let the user tune them in the
setup form: declare an `advanced` number option with the same name
(`round_to`, `deadband_w` or `min_write_interval_s`) and its value replaces the
profile's own. The Growatt SPA and Fronius GEN24 profiles do this.

| Setting | Unit | Does |
| --- | --- | --- |
| `round_to` | the profile's `power_unit` | the step the value is rounded to before writing. `power_unit: w` with `round_to: 100` writes 100 W steps; `percent_of_rated` with `round_to: 5` writes 5 % steps; `kw` with `round_to: 0.001` writes whole watts. Default `1`. |
| `deadband_w` | watts | an unchanged command is not re-sent, and a change smaller than this is ignored. A change of direction (charge to discharge) is always sent. Default `100`. |
| `min_write_interval_s` | seconds | the shortest time between writes from this profile; `0` means no limit. A larger value is the way to hold a setting longer and write less often. |

```yaml
control:
  power_unit: percent_of_rated
  rated_power_w: "{{ options.rated_power_w }}"
  round_to: 5               # 5 % steps
  deadband_w: 150
  min_write_interval_s: 900 # at most one write every 15 minutes
```

With `percent_of_rated`, the deadband is still in watts, so on a 3000 W
inverter a 150 W deadband is 5 %. Keep `round_to` and `deadband_w` in step
with each other: a deadband smaller than one step has no effect.

**When a write happens.** The executor checks on plan updates, plan row
boundaries, and phase-guard updates. A write is sent when the action changes,
when the power moves by at least `deadband_w`, or (for a command that expires)
when it is about to lapse. An unchanged command is skipped.
`min_write_interval_s` holds back writes until that time has passed since the
last write, and schedules a one-shot timer to re-evaluate the latest plan when
the cooldown expires. The one exception is a fuse-protection cut, which is sent
at once and ignores both the interval and the deadband.

## `network` profiles

A fourth structural shape, alongside a source profile (`source`/`emhass`) and
an `inverter` profile (`sensors`/`limits`/`actions`): a `network` profile
fetches nothing and delegates nothing. It describes a grid operator's
tariff calendar instead (time-of-day energy fees and a demand/capacity
charge) as at least one of `energy_bands`, `energy_bands_template`,
`demand_charge`, `demand_charges`, `flat_demand_charge` or `capacity_limit`.
A profile defining none of those is rejected the same way a source profile with
neither `source` nor `emhass` is.

`flat_demand_charge` is a single rate per kW priced across the whole planning
horizon, with no time window and no peak memory (used by
`network/manual_demand_charge.yaml`).

Singular `demand_charge:` is the K=1 form (Göteborg, Amber). Dual-peak
tariffs use `demand_charges:` (a list); do **not** model mean-of-top-3 as
K=3: that is still one component priced as `rate / n`. Complementary windows can use `window: {invert: <other name>}`.
Defining both `demand_charge` and `demand_charges` is rejected.

A progressive (tiered) charge on one peak is two components over the same
window: rate 1, and `rate 2 - rate 1` with `min_peak_kw: <tier limit>`. The
second component's peak is sent as `max(tracked peak, min_peak_kw)`, so it
prices only the part above the limit; its cost differs from the real bill by a
constant, which does not change the plan. Day-ahead runs send no peak memory,
so they lack that floor.

```yaml
name: Example network operator
kind: network
version: 1
calendar:
  business_day:
    weekdays: [mon, tue, wed, thu, fri]
    exclude_holidays: true
    holiday_entity: "{{ options.workday_entity }}"
energy_bands:
  - name: high load
    months: [11, 12, 1, 2, 3]
    days: business_day
    hours: "07:00-20:00"
    buy: {adder: "{{ options.high_load_fee }}"}
  - name: low load
    buy: {adder: "{{ options.low_load_fee }}"}
demand_charge:
  rate_per_kw: "{{ options.demand_rate }}"
  rate_basis: month          # month | day -- how the sheet rate is quoted
  window: {months: [11, 12, 1, 2, 3], days: business_day, hours: "07:00-20:00"}
  measure: {interval: 60min, aggregate: mean_top_n, n: 3, distinct_days: true}
  period: month
```

For profiles whose bands are entered as a variable-length list, use
`energy_bands_template:` to render a Jinja template to a list of band mappings.
The rendered list is placed before static `energy_bands`, which makes a static
unconditional band a convenient fallback. It has access to the same `options`
and `profile` variables as the other profile templates.

See [Network tariffs](network_tariffs.md) for what each block does once
resolved: the calendar semantics, how a sheet rate is converted to what
EMHASS is actually sent, and the built-in Göteborg Energi and Amber Electric
profiles as worked examples.

## Testing a profile

```yaml
action: emhass_companion.test_profile
data:
  profile: price/nordpool_custom
  limit: 20
response_variable: result
```

For source profiles, it returns the resolved series, the point count, the
detected step, any `emhass:` settings contributed, and any error. For
`network` profiles, it returns `bands`, `current_band`, `current_adjustment`,
and `has_demand_charge` (and any error). Use it rather than guessing: a YAML
source that silently yields nothing is much harder to diagnose than a Python
one that raises.

`options` is optional if the profile is already configured in your entry (it
falls back to your saved options for `price`, `pv`, `load`, `temperature`, or
`inverter` profiles). Note that `test_profile` does not yet dry-run inverter
actions: leave **Control enabled** off and inspect the **Battery action**
sensor's `steps` attribute instead.

Two things to know when calling it by hand. It is **administrators only**, because the settings it returns include whatever your profile put in its `emhass:` block, including an API key; an automation or script calling it is unaffected. And any `options:` you pass are checked against the profile's own `options:` declaration, so a typo comes back as a clear error instead of rendering as an empty string somewhere inside a template.

## Contributing a profile

1. Put the file in `custom_components/emhass_companion/profiles/builtin/<kind>/`.
2. Add a fixture in `tests/fixtures/`: a recorded attribute blob or service response from a real installation.
3. Add a test asserting the series it resolves to.

The fixture is required. It is what lets maintainers verify a profile for an integration none of them has installed, and it makes reviewing your PR mechanical rather than a matter of trust.

## Before writing a source profile: check there is a series to read

Not every integration exposes one. Many have only single-value sensors (production now, next hour, today's total) with no list attribute and no action returning a series, and a profile reading from them could not work. (Home Assistant's core `forecast_solar` was like that until 2026.12 added its `get_forecast` action.) The way around that is to have EMHASS query the underlying service directly instead, via an `emhass:` block, rather than going through the Home Assistant integration at all.

Look for one of these before starting:

- a list-valued attribute on some entity (most common), or
- an action returning response data containing a list, or a flat
  `{timestamp: number}` map

If neither exists, the source cannot be a `source` profile. It may still be
worth an `emhass:` profile if EMHASS itself can fetch it.

## Versioning

`revision` is an optional positive integer (default 1) that tracks the profile's own content. Bump it whenever the profile's behaviour changes, for example a different `min_write_interval_s`. It is independent of `version`.

`version: 2` is the current maximum profile schema version. Source, temperature, and network profiles (plus the `Scripts` inverter fallback) use `version: 1`, while inverter profiles with a `control:` block use `version: 2`. Both `1` and `2` are accepted; a profile declaring a version newer than the integration understands is rejected rather than being misread. The schema is a public API: changing the meaning of an existing key requires a version bump and a documented migration.
