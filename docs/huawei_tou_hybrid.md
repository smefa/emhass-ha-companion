# Huawei SUN2000 + LUNA2000 (TOU hybrid)

Experimental third inverter profile for one Huawei LUNA2000 battery, on a
15-minute EMHASS plan. This is a **completely new way of controlling the
battery**: instead of re-issuing a forced charge or discharge every slot like the
existing Huawei SUN2000 profile, it writes the plan into the battery's own
**time-of-use (TOU) periods** and lets the inverter run them natively. Forced
discharge is only used for planned export. No Home Assistant automation, helper,
Python change or replacement of the other Huawei profiles is necessary.

## Test status

Running on the author's SUN2000 + LUNA2000 installation (Sweden) and working
well so far. It has been tested in **winter**, with little or no PV: TOU charging
from the grid, house discharge and planned export via forced discharge. Parts
that depend on solar production cannot be verified until spring: PV surplus
priority in TOU (`charge` / `fed_to_grid`), export limiting/curtailment and
the interaction between PV charging and the total charging limit. The profile
therefore stays marked `untested` until those have been checked on hardware.

## Setup

!!! important "First time: select the new profile"
    The profile is not picked automatically, and an existing Huawei setup keeps
    using **Huawei SUN2000 M1 / MB0**. The first time, open Companion's inverter
    profile picker (**Settings → Devices & Services → EMHASS Companion →
    Configure**, or the primary-inverter row's Configure menu) and select
    **Huawei SUN2000 + LUNA2000 (TOU hybrid)**, then fill in the entities below.
    Keep `switch.emhass_control_enabled` off until the dry-run actions look right.

The profile ships with the Companion. To try a newer revision before a release, place
`huawei_tou_hybrid.yaml` in `/config/emhass_companion/profiles/inverter/` and reload the Companion integration.
Revision 2 has two new required entity choices; reselect/configure the profile
with control off before enabling it. Set the grid-only Huawei maximum charging
power to the wanted static ceiling (e.g. 5000 W) manually; the profile never touches
that number. In Companion's inverter profile picker select **Huawei SUN2000 + LUNA2000 (TOU
hybrid)**. In installations with a primary-inverter row the picker is in that
row's Configure menu. The following Huawei entities are examples from the
test installation; select the actual entities associated with the same battery.

| Setting | Example |
| --- | --- |
| Battery device | Batteries |
| Inverter device | Inverter (optional, for export limiting) |
| Maximum total battery charging power | `number.inverter_maximum_charging_power` |
| Charge from grid permission | `switch.batteries_charge_from_grid` |
| Maximum discharging power | `number.inverter_maximum_discharging_power` |
| Battery working mode | `select.batteries_working_mode` |
| Excess PV energy use in TOU | `select.batteries_excess_pv_energy_use_in_tou` |
| Existing Huawei TOU periods | `sensor.batteries_tou_charging_and_discharging_periods` |
| Normal total charging ceiling | 5000 W (within the actual register's maximum) |
| Normal discharge ceiling | 5000 W (within the actual register's maximum) |

Select Companion's **Planned battery power**, **Planned grid power**, **Plan
out of date**, **Source readings unavailable**, **Optimisation status**, and
**Mode** from the same Companion installation. Optionally select **Battery action**
for a best-effort two-minute grace after a reported successful TOU write. The existing forecast attribute
is the input, with timestamps and planned values in watts. The profile does
not require another sensor. Start in TOU mode and stop SEM, Tibber and other
controllers. The AC permission switch is normally enabled during valid TOU control.
First inspect the Companion dry-run action and the existing inverter settings
with control disabled. See [Test status](#test-status) for what has been verified on hardware.

## How the profile works

* Converts consecutive 15-minute battery-plan rows to charge (`+`) or
  discharge (`-`) periods, using the planned grid power to distinguish
  network charging from PV-only charging. Zero-power and PV-only gaps do
  not become grid-charge periods. Adjacent periods of the same direction
  are merged even when power changes. At local midnight the period splits
  and each line receives the correct weekday. The profile selects at most
  seven current/future windows in a rolling horizon up to 24 hours ahead.
* Reads the sensor's actual `Period 1`, `Period 2`, etc. attributes. A
  matching schedule is not rewritten. If readback is unavailable, the schedule
  is not written and grid charging permission is blocked. To clear old periods
  when the desired schedule is empty, write the BESS inert no-days period
  `00:00-00:14//+`. A readback of no effective periods already matches.
  See [BESS Huawei controller](https://github.com/JohanAlvedal/bess-manager/blob/main/core/bess/huawei_controller.py#L122-L127).
* Total battery charge is capped using `Maximum charging power`, including PV
  charging. Network charging power is separately capped by the static Huawei
  grid-only setting, not written by this profile. Ordinary TOU gaps do not
  require setting either power number to zero. A number is written only if its
  desired watt value differs from the current state. While idle or discharging
  and with a confirmed future schedule, pre-arm the first upcoming charge or
  discharge period’s planned power, up to 5000 W by default. Persistent
  self-consumption actions do not pre-arm future periods because unchanged
  actions are not periodically reissued by the existing executor.
* Normally leave AC charge permission enabled. If rewriting removes an existing
  charge period, temporarily turn AC charging off before writing the new list,
  then re-enable only after the blocking schedule service succeeds. A guard
  decision inhibiting a planned charge blocks AC permission instead of resetting
  the power number. Unavailable readback, inactive/manual control, stale or
  degraded planning also block AC permission. An unrelated static grid-only
  ceiling never changes.
* Normal discharge to support the house: use the native TOU discharge period
  and the requested cap in `Maximum discharging power`. A phase guard discharge
  may replace the current `+` period with a `-` period. Idle only sets discharge
  power to zero if an existing/current or unverified discharge window could
  otherwise discharge against the plan; when the schedule is confirmed the
  cap recovers to the next requested limit or normal ceiling.
* Battery export: if the Companion action is `force_discharge`, the plan
  requests positive battery power and negative grid power, and battery
  export is allowed, send `huawei_solar.forcible_discharge` with the
  requested capped watts and remaining minutes in the current quarter
  (rounded up, at most 15 minutes). Stop the timed override when moving to
  any other action. No change of working mode during TOU sessions.
* Select PV `charge` for planned battery charging and `fed_to_grid` for
  idle/discharge. When planning is unavailable or Companion returns to
  manual/self-consumption, stop the override, disable AC charging permission,
  restore the configured normal power ceilings if they differ, clear old TOU
  periods when readback permits, and hand back to native self-consumption where
  the action is dispatched. Manual idle clears the schedule and directs PV to
  the grid. The explicit restore action hands back on normal disable/unload.

## Existing engine limitations and first hardware test

This is deliberately YAML-only. Smefa's coordinator, strategy, executor,
profile loader, profile engine and schema are unchanged. The coordinator
runs at plan boundaries, on new plans and other existing control events;
it does not provide a one-minute-ahead scheduling hook. Pre-arm therefore
occurs on a preceding eligible action, not at a guaranteed one-minute lead.
A changed future plan with identical current action/power may wait until
an existing action is issued. The normal 100 W deadband and 5 s minimum
write interval remain. Timed actions use the existing expiry refresh mechanism with a one-minute refresh hint (eligible
for reuse after 30 seconds), because a forced override can begin late in a
quarter and expire at its end. The Huawei service still receives the remaining
minutes of that quarter, not the refresh hint. If the immediately preceding
command was sent in the final 30 seconds of a quarter, the next unchanged
command may still be suppressed by the engine; it can temporarily lapse until
another evaluation. Persistent `self_consume` is not refreshed. Readback is
compared on later dispatched actions, not polled after a write. The optional
last-action entity gives an identical reported successful TOU write a two-minute
grace. A changed schedule is never suppressed by that grace. This is best-effort:
if another decision overwrites that entity before the delayed Huawei readback,
a rapid control transition can still issue the same schedule again. There is no
separate persisted acknowledgement or polling timer in the profile.

Pre-armed charging allows the inverter to begin at schedule time before a
new instantaneous phase guard assessment. Verify this against the site's
fuse limit. A hard HA outage can leave TOU and pre-armed power limits active
and the weekday schedule repeats. A normal stop uses the restore actions;
if Companion cannot restore, disable grid charging/force override and
return the Huawei battery to a known safe working mode manually. There is
no autonomous failover watchdog in the YAML API. DST transition slots are
not programmed because repeated/skipped local hours cannot be represented
unambiguously; a plan containing those future slots will not arm grid
charging using this compiler.

Hardware observations for the first test: confirm readback latency, TOU
charging starts/stops, partial house discharge, force export stops at the
quarter change, the correct PV priority is applied, and phase guard blocks
AC charging permission when a charge is inhibited. Do not run two battery controllers
concurrently. The profile does not independently control charge/discharge
SOC targets; EMHASS/Huawei's existing constraints remain authoritative.
