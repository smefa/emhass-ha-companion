# Inverter profile

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Inverter profile** (or under the **Primary inverter** row on multi-inverter installs). It connects EMHASS's battery plan to your actual inverter hardware. Leave it unset (**None**) to disable inverter commands completely (configured load control entities can still be switched when **Control enabled** is on; keep **Control enabled** off to prevent Companion from writing to any hardware).

![The Inverter profile step, listing None (read-only), built-in inverter profiles, and Scripts](../assets/inverter-control-profile.png)

## How it works

1. **Pick an inverter profile.** A profile maps EMHASS's four battery decisions (charge, discharge, idle, self-consume) onto service calls against entities provided by your existing inverter integration. Companion never talks to hardware directly.
2. **Confirm the entities** the chosen profile asks for (selects, numbers, switches, buttons, or your own scripts). Optional **Advanced settings** on that screen let you override fixed option names and, on profiles that expose them, tune write frequency (`Minimum seconds between writes`, `Deadband (W)`, `Rate step (%)`).
3. **Turn on Control enabled** (for example `switch.emhass_companion_control_enabled`, ships **off**). Until you do, Companion still evaluates every cycle and records what it *would* have done on **Battery action** (for example `sensor.emhass_companion_battery_action`). See [Handing over control](../install/handing_over_control.md) before enabling it.

Don't see your inverter? **Scripts** works with any inverter you can already control from Home Assistant, or you can write a custom YAML profile that survives updates: see [Writing a profile](../profiles.md).

## Built-in profiles (13)

| Profile | Integration | Notes |
| --- | --- | --- |
| **Deye SUN-5K-25K-SG01HP3-EU hybrid** | `davidrapan/ha-solarman` (`deye_p3`) | Tested OK (user report). Uses global TOU switching: off for charge/idle, on for discharge/self-consumption. Set all six TOU programs to Charging = Disabled and a low SOC floor before enabling control; verify pack voltage and current ceilings (a saved 51 V on a 400 V pack allows ~8x intended current). Reconfigure to select **Time of Use** when upgrading from an older Deye profile. |
| **Ferroamp EnergyHub** - *untested* | `jonasbkarlsson/ferroamp_operation_settings` | Cloud via Ferroamp Portal; each command presses the integration's Update button. Manual mode for forced charge/discharge/idle; Peak Shaving for self-consumption. |
| **Fronius GEN24 (native)** - *experimental, untested* | Core HA Fronius integration | Uses native battery limit numbers and switches. **No read-back**: refused Modbus writes are not noticed. For verified writes, use the [Fronius GEN24 scripts recipe](../inverter_profile_roadmap.md#fronius-gen24-scripts-recipe). With *Block battery export to grid* on, planned discharge becomes a discharge cap instead of forced discharge. |
| **Growatt SPA 3000-6000TL-BL** - *untested* | `0xAHA/Growatt_ModbusTCP` (SPA profile) | AC-coupled battery inverters (not cloud `growatt_server`). Rates are percentages, so *Rated power* must match the unit. Idle uses Battery First at 0% charge rate; optional period enable and *Leave inverter mode on restore*. |
| **Growatt MOD / MID TL3-XH hybrid** - *untested* | `wills106/homeassistant-solax-modbus` | Dedicates one time-of-use slot to the plan. Percentage rates (requires rated power). No curtailment. |
| **Huawei SUN2000 M1 / MB0 + LUNA2000** | `wlcrs/huawei_solar` | Tested OK (user report, M1 + LUNA2000). Needs installer account with elevated permissions. Forced charge expires automatically and is re-issued each slot; optional timed 0 W battery hold. |
| **Sigenergy SigenStor** - *untested* | `TypQxQ/Sigenergy-Local-Modbus` | Disable the integration's read-only mode and enable the control entities first (they ship disabled). Direction from EMS mode, magnitude from ESS limits. |
| **SolaX X3-Hybrid G4 / X3-Ultra** - *untested* | `wills106/homeassistant-solax-modbus` | Core `solax` is read-only. Each command uses the trigger button and self-reverts when autorepeat expires. |
| **Solis S6-EH3P Gen6 HV Hybrid** - *untested* | `wills106/homeassistant-solax-modbus` (`plugin_solis_fb00.py`) | Separate charge (43136) and discharge (43129) power registers, both capped at 9900 W in the integration. No curtailment. `battery_power` and `battery_charge_direction` ship disabled; confirm battery and grid meter sign conventions before relying on them. |
| **Sungrow iSolarCloud (Cloud API)** - *untested* | `KRoperUK/sungrow-hass` | Cloud API (needs Developer Platform app + OAuth 2.0). Writes share the 5-minute polling API and rate limits (`min_write_interval_s: 300`). Supports curtailment via feed-in limitation. Prefer local Modbus (`SH-RT` / `SH-T`) if you have a WiNet-S dongle. Sensor IDs must be filled in manually in a local override; confirm sign conventions. |
| **Sungrow SH-RT Hybrid** | `mkaiser` Modbus package or `ha-modbus-manager` | SH5.0RT-SH10RT over local Modbus TCP (core cloud Sungrow cannot write these registers). Supports curtailment via export limit. |
| **Sungrow SH-T Hybrid 15-25 kW** - *untested* | `mkaiser` Modbus package | SH15T-SH25T. Same registers as SH-RT; raise `sungrow_modbus_battery_max_power` from its 5000 W default first. |
| **Scripts (works with any inverter)** | any | Universal fallback calling four HA scripts you provide (see below). |

Profiles marked *untested* carry an **UNTESTED** marker in the picker and a warning on the setup screen. Please report hardware test results on GitHub.

> Some inverters gate grid charging separately (for example `allow_grid_charge` or `grid_charge_enabled`). The built-in Deye, Growatt TL3-XH, Huawei and native Fronius profiles toggle that entity automatically when configured (on for forced charge, off otherwise and on restore). On other profiles, leave that gate open yourself or scheduled grid charges may be refused.

## Scripts fallback

| Field | Called for |
| --- | --- |
| **Self-consumption script** | Normal operation and safe fallback whenever a plan goes stale (strongly recommended). |
| **Charge script** | Forced charging. |
| **Discharge script** | Forced discharging. |
| **Idle script** | Neither charging nor discharging. |

Each script receives `power_w` (requested watts), `soc` (%), and `soc_target` (%). The discharge script also receives `no_discharge_to_grid` (`true` when *Block battery export to grid* is enabled, so you should cap discharge at house load rather than forcing export). Leaving any optional script blank skips that action.

## Step size, write frequency and events

Each profile defines `round_to`, `deadband_w`, and `min_write_interval_s` defaults in its `control:` block (see [Writing a profile](../profiles.md#step-sizes-and-how-often-it-writes)). Profiles such as Fronius GEN24 and Growatt SPA expose these under **Advanced settings**.

Every attempted write fires an `emhass_companion_inverter_write` event (suppressed deadband/no-change writes do not fire):

| Field | Meaning |
| --- | --- |
| `inverter_id`, `inverter_name` | Which inverter was written (`inverter_0` on single-inverter installs). |
| `battery_ids` | Batteries commanded (empty for a restore/hand-back). |
| `kind` | `battery`, `curtailment`, or `restore`. |
| `action` | Profile action (`charge`, `discharge`, `idle`, `self_consume`). |
| `power_w` | Written power in whole watts. |
| `ok`, `error` | Whether the service call succeeded and any error text. |
| `dry_run` | `true` when **Control enabled** is off (simulated write). Filter with `condition: "{{ not trigger.event.data.dry_run }}"` when counting live writes. |

## Curtailment

Profiles declaring `curtail` / `uncurtail` (such as Sungrow) act on the plan's PV-curtailment column when **Let EMHASS optimise PV curtailment** is turned on under [Grid and schedule](grid_schedule.md). With that toggle off, no curtailment commands are ever sent.

## Hub entities and multiple inverters

- **Mode** (`select.*_mode`): *Automatic*, *Self-consumption*, or *Idle*. Anything other than *Automatic* holds that steady state indefinitely.
- **Control enabled** (`switch.*_control_enabled`): master switch (ships **off**).
- **Battery action** (`sensor.*_battery_action`): last decision (or simulated decision) and literal service calls in `steps`.

On sites with multiple inverters, each inverter picks its own profile in **Control this battery** and requires **Fleet control armed** plus per-battery **... send commands** switches: see [Several batteries or inverters](multiple_inverters.md).
