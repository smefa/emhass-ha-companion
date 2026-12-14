# Several batteries and inverters (beta)

Companion can plan and, optionally, control a site with more than one battery
or inverter. The screen-by-screen steps are in the
[user guide](guide/multiple_inverters.md); this page is the reasoning.

## Model

The first inverter, battery and solar array are the ones in the normal
options flow, stored where they always were. Every further inverter is a
config subentry of type *Inverter*, listing what is behind it (a battery,
solar, or both). Nothing is copied: the topology is rebuilt from the entry
and its subentries whenever it is needed. On a multi-inverter install the first
inverter also gets a *Primary inverter* subentry. It stores only a display
name and is a second front door to the same options, so nothing moves and a
single-inverter install is untouched.

EMHASS is sent `number_of_inverters`, `battery_inverter_index` and
`pv_plant_inverter_index` derived from the order and attachments, never typed
by the user. An inverter's role follows from what is connected: hybrid when
battery and solar share it, AC-coupled for a battery alone, solar-only for
panels alone. Several batteries need EMHASS 0.19.0 or newer; the add-on is
refused with a clear message otherwise.

Settings EMHASS applies to all batteries at once (grid charging, export
rules, dynamic limits) stay on the main **Battery** form. Per-battery tuning
(charge levels, efficiencies, cycle and SOC costs) starts from the first
battery's values.

## Plan sensors

Per battery: planned power (positive discharging), planned level, energy
charged and discharged today. Per inverter: planned AC power. Plus **Opposing
battery flow**, which reports power charged into one battery while another
discharges, beyond a small tolerance. These are advisory restatements of the
plan; they exist only on a multi-inverter site and only read a plan that
still matches the installed topology.

Charged and discharged energy are kept by the [savings tracking](savings.md), which already covers the whole fleet; these sensors show how it split between the batteries.

## Control

Writing to hardware needs, per battery: a control profile, the master
**Control enabled** switch, the **Fleet control armed** switch and, for every
battery after the first, its own **… send commands** switch. Battery 0
follows the master switch alone, as a single-battery site always has.

Each extra inverter also has an **… enabled** switch, on by default. Turning it
off takes the inverter, its battery and its PV out of the plan and sends it
nothing; it keeps running on its own settings. It does not power the inverter
off, and it reloads the integration. Re-enabling needs no new arming.

**Fleet control armed** stores a fingerprint of every battery and inverter id
and each controlled inverter's profile, options and phase. Control is only
allowed while the fingerprint matches, and a restored *on* state is discarded
if it does not, so changing the topology always asks for new consent. Two
inverters that would write the same entity are both left uncontrolled.

The [phase guard](grid_limits.md#several-inverters) arbitrates all batteries
together.

## Growatt SPA

The built-in **Growatt SPA 3000–6000TL-BL** profile controls AC-coupled SPA
inverters through the `0xAHA/Growatt_ModbusTCP` integration, one profile per
inverter. Rates are a percentage of the rated power, so *Rated power* must
match the unit. Idle, and a phase-guard cut to zero, is *Battery First* at a
0 % charge rate rather than *Load First*, which could let one SPA discharge
into another's charge; this hold is untested. The optional *Battery First
period enable* select is switched on for charge and idle and off otherwise.
*Leave inverter mode on restore* (advanced, off by default) makes handing control
back write nothing, leaving the priority to your own lead/standby automations. Battery First charging is confirmed on hardware;
Grid First is untested.

## Dashboard

The [Batteries and inverters card](dashboard_cards.md#batteries-and-inverters-card)
shows all of this and has a **Batteries** view in the dashboard strategy.

## Troubleshooting

The diagnostics download has a `fleet` section: each inverter (enabled or not,
role, profile, limits), topology errors and warnings, whether control is armed
and what blocks it, each battery's live SOC and power with its send-commands
setting and blocker, the PV arrays, and whether the last plan matches the
current topology. Attach it to a bug report.
