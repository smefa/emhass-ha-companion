# Inverter profile roadmap

*For contributors, and for anyone checking whether their inverter is on the
way. To configure battery control with what ships today, see
[Inverter profile](settings/inverter_profile.md).*

**Status:** the framework is built. The profile catalogue is meant to grow by
contribution, one inverter at a time, using
**[inverter_profile_template.yaml](inverter_profile_template.yaml)**, a single
self-contained file to copy. The goal was to make contributing an inverter
cheap, not to ship every inverter up front.

Built (schema `version: 2`, all tested):

- `control:` block: archetype, power unit, sign, lifetime, deadband, write floor (`min_write_interval_s`), `restore_required`, `restore_may_be_empty`
- engine-side unit conversion (`w` / `kw` / `percent_of_rated` / `percent_hundredths`)
  plus `charge_boost`, `invert_sign`, `round_to`, and per-profile advanced write-frequency options (`round_to`, `deadband_w`, `min_write_interval_s`)
- cooldown re-evaluation timer so commands held back by `min_write_interval_s` are re-checked against the latest plan once the cooldown expires
- lifetime-driven re-issue, replacing the single global deadband
- `prepare` once per session, `restore` on stale plan, control switch off, unload / reload, and `EVENT_HOMEASSISTANT_STOP`
- `suggest:` entity pre-fill in the setup form
- `required_target: true` on action steps so missing mandatory actuators fail before any step executes
- action-based capability fallback: missing `idle` or unset optional targets fall back to `self_consume` and record the reason on **Battery action**, and the curtailment grid option is only shown when `curtail`/`uncurtail` are defined
- `p_pv_curtailment` on `PlanRow`; `curtail` / `uncurtail` and schema support for paired `allow_grid_charge` / `block_grid_charge` action names
- `no_discharge_to_grid` passed to actions when *Block battery export to grid* is enabled
- `emhass_companion_inverter_write` event (including `dry_run: true` when control is off)
- multi-inverter support (see [Several batteries and inverters](multiple_inverters.md))

Shipped built-in inverter profiles (12 hardware profiles plus Scripts; 3 confirmed with `untested: false` and 9 marked `untested: true`):

- **Deye SUN-5K-25K-SG01HP3-EU** *(tested OK, user report)*: `davidrapan/ha-solarman` (`deye_p3`), dynamic TOU-toggle strategy.
- **Ferroamp EnergyHub** *(untested)*: `jonasbkarlsson/ferroamp_operation_settings`, cloud via the Ferroamp Portal, 30 s write floor.
- **Fronius GEN24** *(experimental, untested, revision 3)*: core Home Assistant Fronius integration. No write read-back, supports `no_discharge_to_grid` capped discharge, optional `grid_charge_switch`, and user-tunable write cadence; see [Fronius GEN24](#fronius-gen24).
- **Growatt MOD / MID TL3-XH** *(untested)*: `solax_modbus`, the first `tou_rewrite` profile and the first using `percent_of_rated`.
- **Growatt SPA 3000-6000TL-BL** *(untested)*: `0xAHA/Growatt_ModbusTCP` (SPA profile), `percent_of_rated` charge and discharge rates plus priority mode. Entity names come from a real SPA3000TL-BL install; Battery First charging is confirmed by the integration developer, while Grid First and 0 % Battery First idle hold remain untested. Supports `no_discharge_to_grid`, `restore_may_be_empty`, and user-tunable write cadence.
- **Huawei SUN2000 M1 / MB0 + LUNA2000** *(tested OK, user report)*: `wlcrs/huawei_solar`, `command_with_duration`, the first profile using `lifetime: expires` (including opt-in timed 0 W hold).
- **Sigenergy SigenStor** *(untested)*: `TypQxQ/Sigenergy-Local-Modbus`, the first profile to use `prepare`, and the first in kilowatts.
- **SolaX X3-Hybrid G4 / X3-Ultra** *(untested)*: `solax_modbus`, the first `signed_power` profile and the first using `invert_sign`.
- **Solis S6-EH3P Gen6 HV Hybrid** *(untested)*: `solax_modbus` (`plugin_solis_fb00`), separate charge and discharge power registers.
- **Sungrow iSolarCloud (Cloud API)** *(untested)*: `KRoperUK/sungrow-hass`, cloud API route with a single combined mode select and a 300 s write floor.
- **Sungrow SH-RT** *(validated)*: mkaiser's Modbus package or TCzerny's `ha-modbus-manager`. Validated against real hardware.
- **Sungrow SH-T 15-25 kW** *(untested)*: same packages and registers as SH-RT; a separate entry because of the 5000 W default power ceiling, the T-series export-limit scaling history, and the SBH pack's different Modbus path.
- **Scripts (works with any inverter)**: the fallback for anything without a dedicated profile yet, `version: 1`, given the pre-`control` defaults. Pinned to the bottom of the picker however many brands sit above it.

### Untested profiles are marked as such

The catalogue below used to say that shipping an unvalidated profile was worse
than shipping none, because the script escape hatch at least fails visibly.
That was the right instinct and the wrong conclusion: it left owners of the
most common inverters in Europe with nothing, in order to avoid a risk that a
label fixes.

So a profile now carries `untested: true` until somebody with the hardware
confirms it. That adds an **UNTESTED** suffix to the picker label and a warning
above the setup form, saying what it means and asking for a report back. The
alternative (a profile that looks exactly as trustworthy as a validated one) is
what actually makes the first person to try it an unwitting tester of writes to
their own battery.

Two things make this a fair trade rather than a gamble. Control is off until
the user turns it on, and turning it back off hands the inverter back
immediately. And every profile below was written from the integration's own
source and the inverter's register map, with the parts that could not be
confirmed from source written into that profile's notes rather than guessed
(sign conventions, scaling and gating prerequisites especially).

The older *mode select plus a power number* profile was removed once Sungrow
(the inverter it existed to approximate) got a real, correctly-shaped profile
of its own. It could not express Sungrow's actual control model (one select to
arm forced mode, a second to choose direction) in the first place; see finding
1 below. There is no longer a middle tier between "a profile for your exact
hardware" and "write a script": a generic single-select profile turned out to
be a worse fit for real hardware than either end of that spectrum.

## The goal

All inverters should eventually be listed by name. Until a given one is, the
script profile is the answer, never "approximate it with a generic profile that
doesn't quite match your hardware's actual shape."

The user should choose **their inverter**, and everything else should follow.

---

## What the research changed

Five brand surveys (Huawei, Sungrow, SolarEdge, Fronius, GoodWe, Deye/Sunsynk,
Growatt, SolaX, Fox ESS, Sigenergy, Ferroamp, Tesla, sonnen, Victron) plus a
survey of *how those brands are exposed in Home Assistant* produced six findings
that shaped the `version: 2` design (the original `version: 1` engine could not
express them).

### 1. Brand is the wrong key

Growatt alone spans three incompatible control schemes by inverter family: TOU
slots (SPH GEN3), TOU periods gated on a grid-charge enable (MOD GEN4), and a
signed ±100 % setpoint with a watchdog (WIT only). Deye, Sunsynk and Sol-Ark are
the same silicon under three badges. `wills106/homeassistant-solax-modbus` is
*one* Marketplace repo covering SolaX, Growatt, Sofar, Solis, Alpha ESS, Sunsynk/Deye
and more, with **per-plugin entity naming**, so one adapter for that repo is
impossible.

> A profile is keyed on **(how it is installed, model family)**, and *carries* a
> brand label for display. Brand is a grouping in the picker, never an identity.

### 2. There are five control archetypes, not one

| Archetype | Command shape | Examples |
|---|---|---|
| `signed_power` | one signed number, magnitude *and* direction | SolaX GEN4/5/6 (`remotecontrol_active_power`, ±30000 W), Sigenergy (`active_power_fixed_adjustment`, ±100 **kW**) |
| `mode_and_magnitude` | direction from a select, magnitude from a number | Sungrow, SolarEdge, GoodWe, Fox ESS |
| `command_with_duration` | a service call carrying power **and** a lifetime | Huawei (`forcible_charge`), Growatt WIT |
| `grid_setpoint` | the write is a *grid* target, not a battery one | Victron ESS `AcPowerSetPoint` |
| `tou_rewrite` | rewrite a time-of-use slot, no session concept | Deye/Sunsynk (Prog1-6), Growatt SPH/MOD |

### 3. Command lifetime is a property of the inverter

- **Huawei** forced charge **auto-reverts** after its `duration`, so it had to
  be re-issued before expiry. The original `executor.py` `_unchanged()` check
  would have suppressed that re-issue and let the battery fall back mid-plan.
- **Sungrow, GoodWe, Deye, Sigenergy** registers **persist forever**. Here the
  deadband is correct, but nothing must ever leave them stuck in forced mode.
- **SolaX and Fox ESS** have a *watchdog reload*: a countdown that must be
  refreshed or the inverter reverts on its own.
- **Victron** reverts to internal ESS control unless the setpoint is re-sent.

One global `DEFAULT_POWER_DEADBAND_W` could not serve all four.

### 4. Not everything is watts

- **GoodWe** `eco_mode_power` is **% of rated inverter power**.
- **Fronius** SunSpec `InWRte`/`OutWRte` are **% in hundredths** (0-10000).
- **Growatt** (most families) is % of rated.
- **Sigenergy** is **kW**; **Fox ESS** is kW.
- **Victron** needs a negative value encoded as unsigned 16-bit two's complement.

Every profile author hand-rolling `{{ (power_w / rated * 10000) | round }}` is
how a 100x error reaches somebody's inverter.

### 5. Forced control usually has a prerequisite, and grid charging a *separate* one

Nearly every brand gates control behind a mode that must be set first:
SolarEdge `storage_control_mode = Remote Control`, Victron ESS *External
control*, Sigenergy `remote_ems_enable`, SolaX `remotecontrol_power_control`.

Independently, **grid charging is usually a separate permission**: Growatt
`allow_grid_charge`, Deye `grid_charge_enabled`, SolarEdge `ac_charge_policy`,
Huawei `storage_power_of_charge_from_grid`, SolaX `remotecontrol_import_limit`.
EMHASS knows nothing about it. If it is off, EMHASS plans a cheap-hours grid
charge, the inverter quietly refuses, and without gating the executor does not
notice.

### 6. Auto-detection is not worth building: the user knows what they own

`detect: {integration: ...}` cannot be made to work reliably for inverters:

- **GoodWe core and `mletenay/home-assistant-goodwe-inverter` share the domain
  `goodwe`** (core was merged *from* that repo). The domain cannot distinguish
  them.
- **The Sungrow mkaiser package has no domain at all**: it is a core `modbus:`
  YAML package, and it is the most popular Sungrow route.
- **ESPHome and MQTT setups** (Solar Assistant is very common) have no
  brand-specific domain either.

Rather than build entity-shape fingerprinting to work around this, **inverter
profiles do not auto-detect at all.** The list is a plain list; the user picks
their own hardware, which they know and we can only guess at. Source profiles
(price, PV, load) keep `detect:`: there the question is "is Solcast installed",
which the domain genuinely answers.

> **Detection moves down a level: we do not guess the *model*, but once told the
> model we pre-fill the *entities*.** That is the `suggest:` mechanism in
> `options:`, and it is safe precisely because the user has already told us what
> the hardware is.

What survives from this finding is a **labelling** requirement, not a detection
one. Several core integrations expose good battery sensors and **cannot write a
setpoint at all**: `solaredge` (cloud), `fronius`, `growatt_server`, `powerwall`,
`enphase_envoy`, `solax`, `victron_ble`. A user picking "SolarEdge" and finding
control impossible is the worst outcome available, so each profile name states
the route it needs (for example *"SolarEdge Home Hybrid (needs solaredge-modbus-multi)"*),
and the profile notes explain when the required integration differs from the
obvious core integration of the same name.

---

## The design

### Selection: one question, then a confirmation

**Step 1: "Which inverter do you have?"**

Currently, the picker is an alphabetical list of profiles with `None (read-only)`
at the top and `Scripts (works with any inverter)` pinned at the bottom. Each
profile's `name:` carries the integration route so users can distinguish local
Modbus from read-only cloud integrations. `brand`, `models`, and `requires` are
accepted schema metadata for docs and review, not yet rendered separately in the
picker.

```
Deye SUN-5K-25K-SG01HP3-EU       (needs davidrapan/ha-solarman)                     - TESTED OK (user report)
Ferroamp EnergyHub               (needs ferroamp_operation_settings, cloud)         - UNTESTED
Fox ESS H1 / H3                  (needs nathanmarlor/foxess_modbus)                 [not yet shipped]
Fronius GEN24                    (needs core Fronius integration, no read-back)     - EXPERIMENTAL, UNTESTED
GoodWe ET / EH                   (needs the goodwe integration)                     [not yet shipped]
Growatt MOD / MID TL3-XH         (needs solax_modbus, not growatt_server)           - UNTESTED
Growatt SPA 3000-6000TL-BL       (needs 0xAHA/Growatt_ModbusTCP)                    - UNTESTED
Huawei SUN2000 M1 / MB0          (needs wlcrs/huawei_solar)                         - TESTED OK (user report)
Sigenergy SigenStor              (needs Sigenergy-Local-Modbus)                     - UNTESTED
SolaX X3-Hybrid G4 / X3-Ultra    (needs solax_modbus, not core solax)               - UNTESTED
SolarEdge Home Hybrid            (needs solaredge-modbus-multi, not core solaredge) [not yet shipped]
Solis S6-EH3P Gen6 HV Hybrid     (needs solax_modbus, plugin_solis_fb00)            - UNTESTED
Sungrow iSolarCloud              (needs KRoperUK/sungrow-hass, cloud API)           - UNTESTED
Sungrow SH-RT                    (needs mkaiser Modbus or ha-modbus-manager)        [shipped, validated]
Sungrow SH-T 15-25 kW            (needs mkaiser Modbus or ha-modbus-manager)        - UNTESTED
-----
My inverter isn't listed
  Custom: call my scripts
```

The parenthetical is part of the profile name and always shown: it is the only
defence against someone picking their brand when the integration they have
installed is the read-only cloud one. The goal is every row above eventually
shipped; until then, the script profile is the honest answer, not a generic
approximation.

**Step 2: "Confirm the entities."**

The profile declares `options:`; the flow pre-fills each from the option's
`suggest:` patterns matched against entities that actually exist. Normally the
user reads a filled-in form and presses Next. A wrong suggestion is a visibly
wrong entity id in a form field, not a silently wrong control model. Any option
whose `suggest:` finds nothing is simply left blank for the user to fill.

**Step 3 (planned): "Use this model's defaults?"**

The schema accepts `limits:` (capacity, max charge/discharge, rated AC power)
and `sensors:`, intended to pre-fill Battery and hybrid-inverter settings
([`models.py`](https://github.com/smefa/emhass-ha-companion/blob/main/custom_components/emhass_companion/models.py)
`BatteryConfig`, `HybridInverterConfig`). This step is not wired into the config
flow yet.

### Schema: `version: 2` inverter profiles

The engine gains **no brand knowledge**. It gains a vocabulary for describing
*command semantics*, so the executor can decide **when** to write. **What** to
write stays in `actions:`, exactly as before.

```yaml
name: Sungrow SH-RT hybrid (Modbus package)
kind: inverter
version: 2

brand: Sungrow                    # schema metadata (docs/review)
models: [SH5.0RT, SH6.0RT, SH8.0RT, SH10RT]
requires: Sungrow-SHx Modbus package
docs: https://github.com/mkaiser/Sungrow-SHx-Inverter-Modbus-Home-Assistant

# No `detect:` block. Inverter profiles are always offered; the user picks.

control:
  archetype: mode_and_magnitude
  power_unit: w                   # w | kw | percent_of_rated | percent_hundredths
  lifetime: persistent            # persistent | expires | watchdog
  deadband_w: 100
  min_write_interval_s: 1         # never hammer a Modbus bus
  restore_required: true          # persistent registers MUST be handed back

# Defined `actions:` are the capability list (there is no `capabilities:` key).

options:                          # what step 2 asks about
  mode_select:
    name: EMS mode
    suggest: [select.ems_mode]
    selector: {entity: {domain: select}}
  direction_select:
    name: Forced charge/discharge
    suggest: [select.battery_forced_charge_discharge]
    selector: {entity: {domain: select}}
  power_number:
    suggest: [number.battery_forced_charge_discharge_power]
    selector: {entity: {domain: number}}

sensors:                          # accepted by schema, pre-fill not yet wired
  battery_soc: sensor.battery_level
  battery_power: sensor.battery_power
  grid_power: sensor.total_active_power
  pv_power: sensor.total_dc_power
  load_power: sensor.load_power

limits:                           # accepted by schema, pre-fill not yet wired
  battery_capacity_wh: "{{ states('sensor.battery_capacity_high_precision') | float * 1000 }}"
  charge_power_max_w: "{{ states('number.battery_max_charge_power') | float }}"
  discharge_power_max_w: "{{ states('number.battery_max_discharge_power') | float }}"

actions:
  prepare: []                     # nothing needed before forcing on Sungrow
  force_charge:
    - service: number.set_value
      target: {entity_id: "{{ options.power_number }}"}
      data: {value: "{{ power }}"}       # already unit-converted by the engine
    - service: select.select_option
      target: {entity_id: "{{ options.mode_select }}"}
      data: {option: Forced mode}
    - service: select.select_option
      target: {entity_id: "{{ options.direction_select }}"}
      data: {option: Forced charge}
  force_discharge: ...
  idle: ...
  self_consume: ...
  restore: *self_consume           # what to write when handing control back
  curtail:
    - service: switch.turn_on
      target: {entity_id: "{{ options.export_limit_switch }}"}
    - service: number.set_value
      target: {entity_id: "{{ options.export_limit_number }}"}
      data: {value: "{{ curtail_w }}"}
  uncurtail:
    - service: switch.turn_off
      target: {entity_id: "{{ options.export_limit_switch }}"}
```

Two deliberate constraints carried over from
[profiles.md](profiles.md): a profile is **data, never code**, and anything the
vocabulary cannot express falls back to a `script` action rather than a new
keyword.

### Unit conversion belongs in the engine

`control.power_unit` plus a `rated_power_w` option means the engine hands each
action a ready-to-write `{{ power }}`:

| `power_unit` | Engine renders |
|---|---|
| `w` | `1500` |
| `kw` | `1.5` |
| `percent_of_rated` | `15` (of a 10 kW unit) |
| `percent_hundredths` | `1500` |

`{{ power_w }}` stays available as the raw signed watts for anything unusual.

### Lifetime replaces the global deadband

The executor re-issues when **any** holds:

1. the action changed (never suppressed), or
2. `|Δpower| > control.deadband_w`, or
3. `lifetime != persistent` **and** the command is closer than half its lifetime
   to expiring.

For `lifetime: expires`, actions additionally receive `{{ duration_min }}`, sized
to cover the slot plus refresh margin, which is what makes Huawei's
`forcible_charge` work reliably instead of stopping partway through a plan.

### Restore is a first-class action, and runs on shutdown

`restore_required: true` brands (Sungrow, GoodWe, Deye, Sigenergy, and every
other persistent-register system) must never be left in forced mode. The
`restore` action runs on all four triggers (all implemented):

- plan going stale,
- **Control enabled** (for example `switch.emhass_companion_control_enabled`) being turned **off**,
- config entry unload / reload,
- `EVENT_HOMEASSISTANT_STOP`.

Profiles that coordinate externally can opt into `restore_may_be_empty: true`
when leaving the inverter mode untouched on restore is intentional (used by
Growatt SPA).

### Preconditions and the grid-charge gate

- `actions.prepare` runs before the first forced command of a session: SolarEdge
  into `Remote Control`, Victron into *External control*, Sigenergy
  `remote_ems_enable`, SolaX `remotecontrol_power_control`.
- The schema reserves paired `allow_grid_charge` / `block_grid_charge` action
  names for a future central gate. When built, the executor would assert the
  gate whenever the plan schedules grid charging, and raise a **repair issue**
  if the profile cannot.
- Until then, six built-in profiles manage grid-charge permission inline:
  Deye, Growatt TL3-XH, Huawei, and native Fronius turn the permission on in
  `force_charge` and off in other modes and `restore`; Solis S6-EH3P switches
  its storage mode select to allow grid charging on `force_charge` (and restores
  the default mode otherwise); Growatt SPA turns its AC-charge select on for
  `force_charge` only. The central gate should unify these once built.

### Honest degradation

The actions a profile defines are its capability list. Today the executor falls
back to `self_consume` when `idle` is omitted or an optional target is unset,
and records the reason on **Battery action** (for example
`sensor.emhass_companion_battery_action`). The curtailment option on the grid
step is only shown when the profile defines both `curtail` and `uncurtail`.

Still planned: setup-time warnings when a profile omits `force_charge` or
`force_discharge` (for example Tesla Powerwall, which has no watt setpoint).

---

## Remaining loose ends

Closed since the original design: `p_pv_curtailment` on `PlanRow` and
curtailment actions, `duration_min` / `curtail_w` / `no_discharge_to_grid` in
action templates, `required_target: true`, user-tunable write cadence options
with cooldown re-evaluation, action-based fallback to `self_consume`, and
`restore` on control-switch-off, unload, and `EVENT_HOMEASSISTANT_STOP`.

Still open:

| Gap | Location |
|---|---|
| `sensors:` and `limits:` are in the schema but have **no non-test callers** (`resolve_sensors` / `resolve_limits` are unused) | `profiles/engine.py` |
| `brand`, `models`, and `requires` are validated metadata but not yet rendered separately in the inverter picker | `config_flow.py` |
| `p_grid` exists on `PlanRow` but is never passed to an action, so a `grid_setpoint` profile is not yet possible | `executor.py` |
| Slot length is not passed to action templates (which currently receive `power`, `power_w`, `magnitude_w`, `duration_min`, `curtail_w`, `no_discharge_to_grid`, `soc`, `soc_target`, `action`, `options`) | `profiles/engine.py`, `executor.py` |
| `test_profile` on an inverter profile falls through to `produces_series == False` and returns a misleading "contributes EMHASS settings" note | `services.py` |
| Central `allow_grid_charge` / `block_grid_charge` gate and repair issue are not wired up yet (six profiles handle grid charging inline) | `executor.py` |
| Setup-time warning when a profile omits `force_charge` or `force_discharge` | `config_flow.py` |

## Build order

1. **Schema `version: 2`** (done): `brand`, `models`, `requires`, `control`, `options` with `suggest:`, `restore`, paired `allow_grid_charge` / `block_grid_charge`. `version: 1` profiles keep loading.
2. **Engine** (mostly done): unit conversion, `suggest:` prefill, `required_target: true`, `duration_min` / `curtail_w` / `no_discharge_to_grid` in the action scope. (`p_grid` and slot length still open.)
3. **Executor** (mostly done): lifetime-driven refresh, cooldown re-evaluation timer, `prepare`, `restore` on all four triggers, action-based fallback to `self_consume`, multi-inverter support. (Central grid-charge gate assertion still open.)
4. **Config flow** (done for selection + prefill): alphabetical picker and `suggest:` entity prefill are built; separate `brand`/`requires` rendering, optional `limits:` prefill step, and missing `force_charge`/`force_discharge` warning still open.
5. **Plan plumbing** (done): `p_pv_curtailment` on `PlanRow`, `curtail` / `uncurtail` actions.
6. **Profile catalogue** (in progress): 12 hardware profiles shipped (3 confirmed, 9 untested); Fox ESS, SolarEdge, and GoodWe remain from Phase 1.
7. **Contribution pipeline** (open): `test_profile` dry-run for inverter actions; a `dump_inverter_entities` diagnostic service to produce a fixture from a contributor's install.

## Catalogue

Scope is **current-generation DC-coupled hybrids from the major brands** (plus
notable AC-coupled systems like Growatt SPA when contributed). Rebadges
(Sol-Ark, Ginlong), legacy generations that lack a remote-control register
(SolaX GEN2/GEN3), and off-grid-only lines (Growatt SPF) are out; they are
served by the script escape hatch, not by a profile.

**Phase 1 (four of seven shipped, one validated, one tested OK):**

| Profile | Route | Archetype | Lifetime | Confidence |
|---|---|---|---|---|
| Sungrow SH-RT | mkaiser Modbus package or `ha-modbus-manager` | `mode_and_magnitude` | persistent | **shipped**: validated against a live install |
| Huawei SUN2000 M1 / MB0 | `wlcrs/huawei_solar` | `command_with_duration` | expires | **shipped, tested OK (user report)**: reported working on M1 + LUNA2000 (PR #94), including opt-in timed 0 W hold |
| SolaX X3-Hybrid G4 / X3-Ultra | `solax_modbus` | `signed_power` | watchdog | **shipped, untested**: one plugin serves both; entity ids may carry a "(mode 1)" suffix on a recent install |
| Fox ESS H1 / H3 | `nathanmarlor/foxess_modbus` | `mode_and_magnitude` | watchdog | not yet shipped (high confidence) |
| SolarEdge Home Hybrid | `solaredge_modbus_multi` | `mode_and_magnitude` | watchdog (writable timeout) | not yet shipped (high confidence) |
| GoodWe ET / EH | `goodwe` | `mode_and_magnitude` (% of rated) | persistent | not yet shipped (medium confidence; `eco_mode_power` is a percentage, easiest unit trap in the set) |
| Sigenergy SigenStor | `TypQxQ/Sigenergy-Local-Modbus` | `mode_and_magnitude` (kW) | persistent | **shipped, untested**: deliberately *not* `signed_power`: the signed setpoint's sign is undocumented and it targets AC output rather than the battery, so direction comes from the mode select instead |

These seven need only **three** archetypes: `signed_power`,
`mode_and_magnitude`, `command_with_duration`.

**Phase 2 and additional shipped profiles:**

| Profile | Route | Archetype | Status |
|---|---|---|---|
| Deye SUN-5K-25K-SG01HP3-EU | `davidrapan/ha-solarman` | `mode_and_magnitude` | **shipped, tested OK based on a user hardware report.** Toggles global TOU off for charge/idle and on for discharge/self-consumption, without rewriting the six programs, so the user must set all six to Charging = Disabled and a low SOC (reporter: 10) first; the setup step shows this checklist. Current limits are power ceilings; configure pack voltage. Not independently verified across every listed model/firmware |
| Ferroamp EnergyHub | `jonasbkarlsson/ferroamp_operation_settings` | `mode_and_magnitude` | **shipped, untested.** Goes through the Portal's operation settings rather than `henricm/ha-ferroamp`'s charge/discharge services, which sidesteps the undocumented sign: direction is the Battery power mode select, magnitude an unsigned reference. Cloud, so a 30 s write floor. Modelled on a user's working scripts (Manual + Charge/Discharge/Off, Peak Shaving for self-consumption) |
| Fronius GEN24 | Core Home Assistant Fronius integration | `mode_and_magnitude` (% of rated) | **shipped, experimental and untested (revision 3).** Uses the core integration's battery limit numbers and switches with no write read-back. See [Fronius GEN24](#fronius-gen24) |
| Growatt MOD / MID TL3-XH | `solax_modbus` | `tou_rewrite` | **shipped, untested.** Genuinely TOU-based (there is no setpoint register on this family), so it dedicates one slot to the plan and moves that slot's priority mode. Percentages of rated power, so it needs the nameplate rating. No curtailment: two candidate export-limit registers exist, in different units, and which one the family honours is unresolved |
| Growatt SPA 3000-6000TL-BL | `0xAHA/Growatt_ModbusTCP` | `mode_and_magnitude` (% of rated) | **shipped, untested.** AC-coupled battery inverters, one Companion inverter entry per unit. Entity names come from a real SPA3000TL-BL install. Battery First charging at ~2.8 kW is confirmed by the integration developer; Grid First and 0 % Battery First idle hold are untested. Supports `no_discharge_to_grid` (Load First instead of Grid First) and optional `restore_may_be_empty` |
| Solis S6-EH3P Gen6 HV Hybrid | `solax_modbus` (`plugin_solis_fb00`) | `mode_and_magnitude` | **shipped, untested.** Separate charge (43136) and discharge (43129) power registers, both capped at 9900 W in the integration. Autorepeat is handled inside the plugin while HA runs, so `restore_required` still applies. No curtailment |
| Sungrow iSolarCloud (Cloud API) | `KRoperUK/sungrow-hass` | `mode_and_magnitude` | **shipped, untested.** Cloud API route for plants without local Modbus access; single combined mode select and 300 s write floor to avoid iSolarCloud E998/E999 rate-limit backoff |
| Sungrow SH-T 15-25 kW | mkaiser Modbus package or `ha-modbus-manager` | `mode_and_magnitude` | **shipped, untested.** Same package and registers as SH-RT, separated because of the 5000 W default `sungrow_modbus_battery_max_power` ceiling, the SH15T export-limit scaling history, and the SBH pack's Modbus path |

Also not planned: Tesla Powerwall, sonnen, Victron (AC-coupled, and Powerwall
has no watt setpoint at all).

> **Note on the archetypes.** Shipping Deye and Growatt did not require the
> executor to learn `tou_rewrite` semantics after all. Growatt's profile expresses
> the whole slot rewrite (mode, times, enable flag, then the commit button) as
> ordinary service calls, and Deye toggles TOU without rewriting its programs.
> `tou_rewrite` remains a label on the `control:` block describing what the
> hardware is, not a code path in the executor.

## Verification status

Verified from source or official docs: entity ids, option strings and register
semantics for Sungrow, Huawei, SolarEdge, SolaX, Fox ESS, Sigenergy, GoodWe,
Deye, Growatt; EMHASS's own sign convention (`p_batt_forecast` negative =
charging).

**Sungrow SH-RT** is validated against this system. **Deye SG01HP3** and
**Huawei SUN2000 M1 + LUNA2000** are marked tested OK (`untested: false`) based
on user hardware reports. Other profiles retain their existing verification
status and document open questions in their own notes, where the person setting
it up will actually read it. The specific gaps, per profile:

| Profile | What is not confirmed |
|---|---|
| Sungrow SH-T | Register 13052 is Watts per Sungrow's V1.1.9 spec, which lists these models in the same table, but no field report from a T-series owner exists. The export-limit register has had a factor-of-ten bug on SH15T |
| Sungrow iSolarCloud | Exact `select.battery_mode` option strings and battery/grid power sensor sign conventions on a live plant; rate-limit behaviour under the 300 s write floor |
| Huawei | Reported working on one SUN2000 M1 + LUNA2000 (including opt-in timed 0 W hold and automatic expiry); MB0 models, surplus PV behaviour under timed hold, and behaviour across firmware versions remain unverified |
| Deye | The battery and grid power sign (the two integrations that read this hardware disagree, one negating what the other passes through). The TOU-toggle workaround is reported working with all six programs at Charging = Disabled and SOC 10; program times/power values and behavior across all listed models/firmware remain unverified |
| SolaX | Whether a recent install's entity ids carry the "(mode 1)" suffix the current display names imply |
| Solis S6-EH3P | Whether `battery_control_override_switch = Force charge` requires the "Self-Use" (grid-charging-allowed) gate open or bypasses it; raw `battery_power` (33149) and `meter_active_power_total` (33263) sign conventions relative to EMHASS |
| Growatt TL3-XH | Whether Battery First at a zero charge rate is a true idle; which of the two export-limit registers this family honours |
| Growatt SPA | Grid First forced discharge and Battery First 0 % idle hold (Battery First charging at ~2.8 kW is confirmed by the integration developer) |
| Sigenergy | Nothing load-bearing: the profile avoids the one undocumented fact (the signed setpoint's sign) rather than guessing it. Whether the per-inverter setpoint needs the plant-level enable is unconfirmed, but this profile uses the plant-level entities throughout |
| Ferroamp | Nothing load-bearing. Confirmed on a live install: a Portal Update reported as successful reaches the EnergyHub, and the `henricm/ha-ferroamp` sensors read battery power positive = discharging and grid power positive = importing, both matching EMHASS. The profile itself has not run yet; the mapping comes from that install's working scripts |
| Fronius GEN24 | Shipped as experimental `fronius_gen24_native` (core integration, no read-back). Hardware confirmation of every mode transition, the fallback timeout, and the capped discharge used when *Block battery export to grid* is on is still outstanding |

The earlier conclusion here (that shipping an unvalidated profile is worse than
shipping none) has been replaced by the `untested:` marking described at the
top of this document.

---

## Fronius GEN24

### Fronius GEN24 native profile

The core Home Assistant Fronius integration gained Modbus TCP battery control
(charge/discharge limit numbers and switches, plus an optional revert-if-HA-stops
fallback). A Symo GEN24 12.0 SC owner measured forced charge at 1,993 W and
980 W against 2,000 W and 1,000 W targets, and confirmed idle and the return to
self-consumption by hand.

`fronius_gen24_native` ships at `revision: 3` as an **experimental, untested**
profile supporting:

- `no_discharge_to_grid` capped discharge (when *Block battery export to grid* is on, charge limit `0` and discharge limit `+power` cap battery output to house load without forcing export),
- optional `grid_charge_switch` (enabled on forced charge, disabled in other modes and on restore), and
- user-tunable write cadence (`min_write_interval_s`, `deadband_w`, `round_to` under **Advanced settings**).

Its limitation is accepted and documented: there is no read-back of writes, so
users must monitor the battery. Still to confirm on hardware: every mode
transition, the capped discharge path, and the fallback timeout.
Self-consumption and restore write both limits back to 100 % and turn their
switches off (handing control to the inverter). For a route that reads every
write back, use the scripts recipe below.

### Fronius GEN24 scripts recipe

An alternative to the experimental native profile using the
[Scripts route](settings/inverter_profile.md#scripts-fallback), wired up for a
GEN24 specifically. **Every write is read back, and a write that did not stick
fails loudly** instead of leaving the plan and the hardware quietly disagreeing.

!!! warning "Written from source, not from hardware"

    The register addresses and semantics below were read out of working
    implementations (see [Provenance](#provenance)) and cross-checked against
    the SunSpec model 124 layout. Nobody has run *this recipe* against a GEN24.
    Work through [Before you trust it](#before-you-trust-it) with
    **Control enabled** (for example `switch.emhass_companion_control_enabled`)
    still **off**.

#### Prerequisites

In the inverter's web UI (`http://<inverter-ip>`), under **Communication →
Modbus**:

| Setting | Required value | Why |
|---|---|---|
| Modbus TCP | **on**, port 502 | The transport |
| SunSpec Model Type | **int + SF** | The addresses below are the int+SF map. The float map puts these registers somewhere else entirely, and you will read plausible nonsense |
| Inverter control via Modbus | **on** | Without it the writes are accepted and ignored (the first silent-failure mode) |
| Restrict control to IP | your HA host, or off | If set to something else, same outcome |

Then under **Components → Battery** (naming varies by firmware): if you want
the plan to ever charge from the grid, **allow battery charging from the grid**
must be on here *as well*. The Modbus register alone does not unlock it: the
two are AND-ed.

!!! note "One Modbus client at a time"

    A GEN24 accepts a small number of simultaneous Modbus TCP connections. If
    you already run `callifo/fronius_modbus`, point this recipe at the same
    inverter only after checking both stay connected, or drop that integration
    and read what you need from the sensors below.

#### The registers

All addresses are the raw wire addresses HA's `modbus:` integration expects,
with no ±1 adjustment. Unit (device) address is **1**.

| Address | Name | Type | Meaning |
|---|---|---|---|
| 40345 | `WChaMax` | uint16 | Max charge power, W. The denominator for every rate below |
| 40348 | `StorCtl_Mod` | uint16 | Bitfield: `1` = charge rate active, `2` = discharge rate active, `3` = both, `0` = Auto (rates ignored) |
| 40350 | `MinRsvPct` | uint16 | Minimum reserve, % ×100 |
| 40351 | `ChaState` | uint16 | SOC, % ×100 |
| 40355 | `OutWRte` | **int16** | Discharge rate, % of `WChaMax` ×100. **Negative = forced charge** |
| 40356 | `InWRte` | **int16** | Charge rate, % of `WChaMax` ×100 |
| 40358 | `InOutWRte_RvrtTms` | uint16 | Seconds until the inverter reverts the rates on its own. `0` = never |
| 40360 | `ChaGriSet` | uint16 | `0` = no grid charging, `1` = grid charging permitted |

40345, 40348, 40350, 40355, 40356 and 40360 are confirmed against a working
implementation. **40358 is derived** from the model 124 layout: it sits between
two confirmed anchors, and no implementation surveyed decodes it, which is
precisely why it is worth writing. Read it back before relying on it.

Two conventions worth stating out loud, because both are easy to get wrong:

- **The rates are percentages of `WChaMax`, in hundredths.** 3000 W on a 10 kW
  `WChaMax` is `3000 / 10000 × 10000` = `3000`. Not watts.
- **Forced charge is a *negative* `OutWRte`**, not a positive `InWRte`. A
  positive `InWRte` is a *ceiling* on charging, not a command to charge. This
  sign trick is undocumented by Fronius and cross-confirmed by three
  independent implementations.

#### Step 1: the read-back sensors

These are not decoration. They are how a write gets verified.

```yaml
# configuration.yaml
modbus:
  - name: fronius
    type: tcp
    host: 192.168.1.50      # your inverter
    port: 502
    delay: 5
    timeout: 5
    sensors:
      - name: Fronius WChaMax
        device_address: 1
        address: 40345
        data_type: uint16
        unit_of_measurement: W
        scan_interval: 300
      - name: Fronius StorCtl Mod
        device_address: 1
        address: 40348
        data_type: uint16
        scan_interval: 5
      - name: Fronius OutWRte
        device_address: 1
        address: 40355
        data_type: int16
        scan_interval: 5
      - name: Fronius InWRte
        device_address: 1
        address: 40356
        data_type: int16
        scan_interval: 5
      - name: Fronius RvrtTms
        device_address: 1
        address: 40358
        data_type: uint16
        scan_interval: 30
      - name: Fronius ChaGriSet
        device_address: 1
        address: 40360
        data_type: uint16
        scan_interval: 30
```

`data_type: int16` on 40355 and 40356 is load-bearing: read as `uint16`, a
forced charge of −30 % comes back as 62536 and every check below fails.

#### Step 2: write-and-verify

One helper script, used by all four actions:

```yaml
# scripts.yaml
fronius_write_verify:
  alias: "Fronius: write a register and verify it stuck"
  mode: queued
  max: 10
  fields:
    address: {selector: {number: {min: 0, max: 65535}}}
    value: {selector: {number: {min: 0, max: 65535}}}
    expected: {selector: {number: {min: -32768, max: 65535}}}
    readback: {selector: {entity: {}}}
  sequence:
    - action: modbus.write_register
      data:
        hub: fronius
        slave: 1
        address: "{{ address | int }}"
        value: "{{ value | int }}"
    - wait_template: >-
        {{ states(readback) | int(-99999) == expected | int }}
      timeout: "00:00:20"
      continue_on_timeout: true
    - if:
        - condition: template
          value_template: "{{ not wait.completed }}"
      then:
        - action: persistent_notification.create
          data:
            title: Fronius write did not stick
            message: >-
              Wrote {{ value }} to register {{ address }}; {{ readback }} still
              reads {{ states(readback) }} after 20 s, expected {{ expected }}.
        - stop: "Fronius register {{ address }} did not accept the write"
          error: true
```

Two things about this that matter:

- `modbus.write_register` validates its `value` as a **positive** integer, so a
  negative `OutWRte` has to be sent as its two's complement (`65536 - rate`).
  `expected` is separate from `value` for exactly this reason: you send 62536
  and read back −3000.
- Calling it as `action: script.fronius_write_verify` **waits** for it to
  finish, so a failed verification aborts the caller. `script.turn_on` would
  not, and the sequence would carry on writing into the dark.

#### Step 3: the four actions

```yaml
# scripts.yaml
emhass_fronius_charge:
  alias: "EMHASS: Fronius force charge"
  mode: queued
  max: 3
  sequence:
    - variables:
        wmax: "{{ states('sensor.fronius_wchamax') | float(0) }}"
        rate: >-
          {% set w = power_w | float(0) %}
          {% if wmax > 0 %}
            {{ [[ (w / wmax * 10000) | round(0) | int, 10000 ] | min, 0 ] | max }}
          {% else %}0{% endif %}
    - condition: template
      value_template: "{{ wmax > 0 }}"
    # The dead man's handle goes first: if the sequence dies after this point,
    # the inverter releases by itself instead of staying pinned.
    - action: script.fronius_write_verify
      data: {address: 40358, value: 900, expected: 900, readback: sensor.fronius_rvrttms}
    - action: script.fronius_write_verify
      data: {address: 40360, value: 1, expected: 1, readback: sensor.fronius_chagriset}
    - action: script.fronius_write_verify
      data:
        address: 40355
        value: "{{ (65536 - rate | int) % 65536 }}"
        expected: "{{ 0 - rate | int }}"
        readback: sensor.fronius_outwrte
    - action: script.fronius_write_verify
      data: {address: 40348, value: 2, expected: 2, readback: sensor.fronius_storctl_mod}

emhass_fronius_discharge:
  alias: "EMHASS: Fronius discharge"
  mode: queued
  max: 3
  sequence:
    - variables:
        wmax: "{{ states('sensor.fronius_wchamax') | float(0) }}"
        rate: >-
          {% set w = power_w | float(0) %}
          {% if wmax > 0 %}
            {{ [[ (w / wmax * 10000) | round(0) | int, 10000 ] | min, 0 ] | max }}
          {% else %}0{% endif %}
    - condition: template
      value_template: "{{ wmax > 0 }}"
    - action: script.fronius_write_verify
      data: {address: 40358, value: 900, expected: 900, readback: sensor.fronius_rvrttms}
    - action: script.fronius_write_verify
      data:
        address: 40355
        value: "{{ rate | int }}"
        expected: "{{ rate | int }}"
        readback: sensor.fronius_outwrte
    - action: script.fronius_write_verify
      data: {address: 40348, value: 2, expected: 2, readback: sensor.fronius_storctl_mod}

emhass_fronius_idle:
  alias: "EMHASS: Fronius idle"
  mode: queued
  max: 3
  sequence:
    - action: script.fronius_write_verify
      data: {address: 40358, value: 900, expected: 900, readback: sensor.fronius_rvrttms}
    - action: script.fronius_write_verify
      data: {address: 40355, value: 0, expected: 0, readback: sensor.fronius_outwrte}
    - action: script.fronius_write_verify
      data: {address: 40356, value: 0, expected: 0, readback: sensor.fronius_inwrte}
    - action: script.fronius_write_verify
      data: {address: 40348, value: 3, expected: 3, readback: sensor.fronius_storctl_mod}

emhass_fronius_self_consume:
  alias: "EMHASS: Fronius self-consumption"
  mode: queued
  max: 3
  sequence:
    # Release control first, then tidy up behind it.
    - action: script.fronius_write_verify
      data: {address: 40348, value: 0, expected: 0, readback: sensor.fronius_storctl_mod}
    - action: script.fronius_write_verify
      data: {address: 40355, value: 10000, expected: 10000, readback: sensor.fronius_outwrte}
    - action: script.fronius_write_verify
      data: {address: 40356, value: 10000, expected: 10000, readback: sensor.fronius_inwrte}
    - action: script.fronius_write_verify
      data: {address: 40360, value: 0, expected: 0, readback: sensor.fronius_chagriset}
```

`emhass_fronius_self_consume` is the one that earns the whole design. The
reported GEN24 desync (*inverter stays in forced recharge after Auto was
written*) is a failed write to 40348. Here that write is read back, and if the
inverter did not take it you get a notification and a failed script instead of
a battery quietly doing the opposite of the plan.

##### Why 900 seconds

`InOutWRte_RvrtTms` is a dead man's handle. At 900 s the inverter releases
control by itself roughly 15 minutes after HA stops writing: a crashed
Companion, a failed add-on, or a pulled network cable all end in Auto rather
than in a forced mode held forever. Set it comfortably longer than your
optimisation interval so a normal cycle always renews it before it fires; `0`
disables the revert entirely and is the wrong choice here, however tempting.

This is the register no surveyed implementation writes at all.

#### Step 4: wire it into the Companion

**Settings → Devices & Services → EMHASS Companion → Configure → Inverter
profile → Scripts**, then point the four fields at
`script.emhass_fronius_self_consume`, `script.emhass_fronius_charge`,
`script.emhass_fronius_discharge` and `script.emhass_fronius_idle`.

Only self-consumption is mandatory (it is what the executor falls back to when
a plan goes stale). Each script is called with `power_w`, `soc` and `soc_target`
as variables, and `force_discharge_script` also receives `no_discharge_to_grid`;
the scripts above use `power_w`.

#### Before you trust it

With **Control enabled** (for example `switch.emhass_companion_control_enabled`)
**off**, from Developer Tools → Actions:

1. Call `script.emhass_fronius_self_consume`. It should complete cleanly. If it
   raises here, nothing below is worth trying: fix the prerequisites first.
2. Call `script.emhass_fronius_charge` with `power_w: 2000`. Watch the actual
   battery power. Two failure modes to separate: the script raising (the write
   was refused, which is the design working) versus the script succeeding
   while the battery does nothing (the register took the value but the inverter
   is ignoring it; check *Inverter control via Modbus* and the grid-charge
   permission).
3. Check what you actually got. There is a live report of firmware **capping
   grid charge at roughly 500 W** on a GEN24 paired with a BYD HVM, with
   external control correctly enabled. If you ask for 2000 W and get 500 W,
   that is hardware, not this recipe, and the plan will be wrong by the
   difference every time it schedules a charge.
4. Call `script.emhass_fronius_discharge` with `power_w: 2000` while the house
   is drawing less than that, and watch. See below.
5. Leave it in a forced mode and stop touching it for 20 minutes. It should
   return to Auto on its own: that verifies 40358 really is the revert timer.

Only then turn control on, and read
[Handing over control](install/handing_over_control.md) first.

#### What this does not do

- **Discharge is a ceiling, not a target.** `StorCtl_Mod = 2` with a positive
  `OutWRte` caps how fast the battery *may* discharge; it does not force it to
  export. The battery will still only discharge to serve house load. If your
  plan expects forced discharge to grid, this recipe does not deliver it:
  Fronius exposes that as a separate extended control mode not reachable from
  these registers.
- **No curtailment.** PV export limiting lives in a different SunSpec model and
  is not wired up here.
- **No `WChaMax` management.** The recipe reads it as the denominator and never
  writes it.

#### Provenance

- Register addresses, types and scale factors: read from
  [`callifo/fronius_modbus`](https://github.com/callifo/fronius_modbus)'s
  Modbus client at HEAD (2026-08-01), which reads 24 registers from 40345;
  40358 falls inside that window and is never decoded.
- The mode/sign mapping, including forced charge as a negative `OutWRte`
  alongside `ChaGriSet = 1`:
  [evcc's `fronius-gen24.yaml`](https://github.com/evcc-io/evcc/blob/master/templates/definition/meter/fronius-gen24.yaml).
- The web-UI AND-gate on grid charging, and the ~500 W firmware cap: field
  reports from Fronius GEN24 owners.
- `modbus.write_register` argument validation and the `device_address` /
  `slave` split: Home Assistant core 2026.8.1.
