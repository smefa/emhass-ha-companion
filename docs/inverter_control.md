# Inverter control

How the battery's numbers ([capacity, SOC limits — Setup](setup.md#battery))
turn into an actual command on your hardware. This step is optional and
separate from the Battery step: leave it unset and the integration only ever
*reads* — the plan is yours to act on however you like.

Configure it under **Settings → Devices & Services → EMHASS Companion →
Configure → Inverter profile**.

![The Inverter profile step, listing None (read-only), built-in inverter profiles, and Scripts](assets/inverter-control-profile.png)

## How it works

1. **Pick an inverter profile.** A profile maps EMHASS's four battery
   decisions (charge, discharge, idle, self-consume) onto service calls
   against entities your own inverter integration already provides. This
   integration never talks to hardware directly.
2. **Confirm the entities** the profile asks for — a select, a number, a
   script, whatever that profile's hardware needs.
3. **Turn on `switch.emhass_control_enabled`** (ships **off**). Until you do,
   the executor still runs every cycle and records what it *would* have done
   on `sensor.*_battery_action` — see [Handing over control](handing_over_control.md)
   for that migration path and the safety behaviours (staleness watchdog,
   deadband, manual override, handover on shutdown) that apply once it's on.

Leave the profile unset and the battery is never touched, whatever the
control switch says.

## Profiles available today

| Profile | Route | Notes |
|---|---|---|
| **Sungrow SH-RT hybrid** | mkaiser's Modbus package (Marketplace) or TCzerny's [ha-modbus-manager](https://github.com/TCzerny/ha-modbus-manager) | SH5.0RT–SH10RT. Needs local Modbus TCP — the cloud-based core Sungrow integration cannot write these registers |
| **Sungrow SH-T 15–25 kW** — *untested* | mkaiser's Modbus package (Marketplace) | SH15T–SH25T. Same registers as the SH-RT, but raise the package's `sungrow_modbus_battery_max_power` secret first — it defaults to 5000 W |
| **Huawei SUN2000 M1 / MB0** | `wlcrs/huawei_solar` (Marketplace) | Tested OK based on a user hardware report (M1 + LUNA2000). Needs the installer account and "elevate permissions" ticked at setup. Forced charge expires by itself and is re-issued each slot; optional timed 0 W battery hold |
| **Huawei SUN2000 + LUNA2000 (TOU hybrid)** — *experimental* | `wlcrs/huawei_solar` (Marketplace) | Writes native TOU periods from the 15-minute plan, keeps PV surplus priority, uses native discharge limits and a timed forced discharge for planned export. Single battery; stop other controllers. See [Huawei TOU hybrid](huawei_tou_hybrid.md) |
| **Deye SUN-5K–25K-SG01HP3-EU (ha-solarman)** | `davidrapan/ha-solarman` (Marketplace), `deye_p3` | Tested OK based on a user hardware report. TOU switching: off for charge/idle, on for discharge/self-consumption. Set all six TOU programs to Charging = Disabled and a low SOC (reporter uses 10) before enabling control; check actual pack voltage and current ceilings; not verified on every model/firmware |
| **SolaX X3-Hybrid G4 / X3-Ultra** — *untested* | `wills106/homeassistant-solax-modbus` (Marketplace) | The core `solax` integration is read-only. Every command needs the trigger button, and self-reverts when its autorepeat runs out |
| **Growatt SPA 3000–6000TL-BL** — *untested* | Growatt Modbus TCP, `0xAHA/Growatt_ModbusTCP` (HACS) with the SPA profile; not the cloud `growatt_server` | AC-coupled battery inverters, one entry per inverter. Charge and discharge rates are a percentage, so *Rated power* must match the unit. Idle is Battery First at a 0 % charge rate (untested), since several SPAs in Load First can cross-charge; optional Battery First period enable; "Leave inverter mode on restore" is optional See [several inverters](multiple_inverters.md) |
| **Growatt MOD / MID TL3-XH** — *untested* | `wills106/homeassistant-solax-modbus` (Marketplace) | No power setpoint; dedicates one time-of-use slot to the plan. Percentages, so it needs your rated power. No curtailment |
| **Sigenergy SigenStor** — *untested* | `TypQxQ/Sigenergy-Local-Modbus` (Marketplace) | Turn off the integration's read-only mode and enable the control entities first — they ship disabled. Direction from the EMS mode, magnitude from the ESS limits |
| **Ferroamp EnergyHub** — *untested* | `jonasbkarlsson/ferroamp_operation_settings` (Marketplace) | Cloud, through the Ferroamp Portal; every command ends by pressing the integration's Update button. Manual mode for forced charge, discharge and idle; Peak Shaving for self-consumption |
| **Fronius GEN24** — *experimental, untested* | Core Home Assistant Fronius integration | Uses the core integration's battery limit entities. **No read-back:** writes are not verified. See below |
| **Scripts (works with any inverter)** | any | The universal fallback — see below |

**Fronius GEN24 owners:** the *Fronius GEN24 (native Home Assistant Fronius
integration)* profile is experimental and *untested*. It drives the core
integration's battery limit numbers and switches. **It has no read-back:** the
integration does not verify its Modbus writes, so a refused write is not
noticed — watch the battery yourself. If you want every write verified, use
[the scripts recipe](fronius_gen24_scripts.md). Background is in the [roadmap](inverter_profile_roadmap.md#fronius-gen24-native-profile).
With *Block battery export to grid* on, a planned discharge is written as a cap
(the battery covers the house up to the planned power) rather than a forced
discharge, so a sudden drop in load does not push battery power to the grid.
PV surplus can still be exported.

Anything marked *untested* was written from the integration's source and the
inverter's register map, but nobody has confirmed it against that hardware
yet. They carry an **UNTESTED** marker in the picker and a warning on the
setup form. They are worth trying — with the Control enabled switch as your
undo — and reports back are what get the marker removed.

**Deye upgrade:** The TOU-toggle profile replaces the earlier Deye profile
under the same profile ID. Reconfigure the inverter to select its **Time of Use**
entity before enabling control. Existing voltage, current and work-mode options
are retained; review them for your installation. An unset TOU entity blocks
battery commands. A saved 51 V value on a 400 V pack allows roughly eight times
the intended current ceiling.

**Deye TOU programs:** the profile only toggles the global Time of Use. Before
enabling control, set Charging to Disabled and SOC to a low floor (the
reporter uses 10) on all six programs, and re-apply after changing them. The
same checklist is shown in the inverter setup step.

More ship as they get contributed. If yours isn't listed, **Scripts** is the
honest answer today, not a generic profile that doesn't quite match your
hardware — see [Inverter profile roadmap](inverter_profile_roadmap.md) for
what's planned and how to contribute one.

### Scripts — the fallback for any inverter

Point four script entities of your own at the four battery actions:

| Entity asked for | Called for |
|---|---|
| Self-consumption script | Normal operation, and the safe fallback whenever a plan goes stale |
| Charge script | Force charge |
| Discharge script | Force discharge |
| Idle script | Neither charging nor discharging |

Each script receives `power_w` (the requested power, in watts), plus `soc`
and `soc_target` as percentages, as script variables. The discharge script
also gets `no_discharge_to_grid`, true when *Block battery export to grid* is on:
cap the discharge at the house load then, rather than forcing it. Only the
self-consumption script is required, since the executor calls it whenever
the plan goes stale; leave any of the other three unset if your inverter
genuinely has no such mode, and that action is skipped instead of being
called with nothing to call.

## Step size and write frequency

How finely a profile steps the power, and how often it writes, is set by
`round_to`, `deadband_w` and `min_write_interval_s` in the profile's
`control:` block. Profiles may publish these as advanced options in the setup
or reconfigure form; the Fronius GEN24 and Growatt SPA profiles do this.
The profile file sets their defaults. See
[Step sizes and how often it writes](profiles.md#step-sizes-and-how-often-it-writes).

## Write event

Every write to an inverter fires an `emhass_companion_inverter_write` event, so
you can count writes, graph them or alert on failures with your own
automations. Writes the deadband or the "nothing changed" check suppress fire
nothing.

| Field | Meaning |
| --- | --- |
| `inverter_id`, `inverter_name` | Which inverter was written to. A single-inverter site is `inverter_0`. |
| `battery_ids` | The batteries the write commands (empty for a hand-back). |
| `kind` | `battery`, `curtailment` or `restore`. |
| `action` | The profile action, such as `charge`, `discharge`, `idle` or `self_consume`. |
| `power_w` | The power written, rounded to whole watts. |
| `ok`, `error` | Whether the service call succeeded, and why not. |
| `dry_run` | `true` when the control switch is off and the write was only simulated. |

To count one inverter's writes, trigger on the event with
`event_data: {inverter_id: inverter_1}` and increment a `counter` helper.

### Dry run

With the control switch **off**, the same event fires for every write that
would have gone out, with `dry_run: true` (and `ok: true`, `error: null`, since
nothing was attempted). It follows the same deadband, minimum interval and
re-issue rules as a real write, so a night with control off shows how many
register writes enabling it would cost. Count live writes only with
`condition: "{{ not trigger.event.data.dry_run }}"`; an existing automation
that doesn't check the field will also match dry-run events.

## Entities

| Entity | |
|---|---|
| `select.*_mode` | *Automatic* / *Self-consumption* / *Idle*. Anything but *Automatic* suspends the optimiser and holds that mode until changed back. Only steady states are offered — force charge/discharge stay optimiser-only decisions (`BATTERY_ACTIONS`), reportable on `sensor.*_battery_action` but not selectable |
| `switch.*_control_enabled` | Master gate on acting at all. Ships **off** |
| `sensor.*_battery_action` | What the executor did or would do this cycle, and why — its `steps` attribute is the literal service calls |

## Curtailment

Beyond the four battery actions, a profile can declare **curtail** /
**uncurtail** — driven by the plan's own PV-curtailment column, independent
of the battery decision. Not every profile supports it; the Sungrow profile
does, via its export-limit switch and number. Whether a given profile
supports it is documented in that profile's own notes, shown on the
confirmation step when you select it.

That column only exists when EMHASS is asked to optimise curtailment in the
first place — **Let EMHASS optimise PV curtailment** on the Grid and schedule
step, which the Companion sends with every run as `compute_curtailment`. With
it off there is no curtailment at all: the plan never asks for any, so nothing
is ever written.

There used to be a second, Companion-side rule here — curtail to zero whenever
the sell price was negative and the battery was full — from when
`compute_curtailment` could only be set by editing the add-on's configuration.
It was removed once that became a checkbox: EMHASS prices negative export
itself, including deciding *not* to curtail when exporting beats shedding, and
a fixed threshold running afterwards could only overrule that.

One case would want something like it back. EMHASS's curtailment is
continuous, and the executor turns it into an export cap in watts. A profile
whose `curtail_mode` is `zero_export_switch` has no such dial — the write is
on or off — so a plan asking to shed part of the array collapses to shedding
all export. No shipped profile uses that mode today; one that does would need
either a decision rule of its own or a way to tell EMHASS its curtailment is
all-or-nothing.

> Some inverters also separately permission charging from the grid at all,
> on top of the plan asking for it (Growatt's `allow_grid_charge`, Deye's
> `grid_charge_enabled`, and others). The built-in Deye, Growatt TL3-XH, Huawei
> and native Fronius profiles handle it themselves when you pick that entity in
> the profile options: a forced charge turns it on, and every other mode and
> handing control back turn it off. Leave the option blank and the profile
> never touches it. Other profiles don't manage it yet (see
> [Inverter profile roadmap](inverter_profile_roadmap.md)), so if your
> inverter gates grid charging, leave that gate open yourself, or a scheduled
> grid charge may be silently refused by the hardware.
