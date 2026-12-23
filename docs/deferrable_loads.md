# Deferrable loads

Settings-triggered optimisation waits for three seconds without further
changes. Each change restarts the timer, shared across all loads, so an
automation can update several settings before one solve uses the final values.
Settings save and entities update immediately. Automations with pauses longer
than three seconds can still trigger intermediate solves.

Parameter changes request optimisation only while the load's **Enabled**
switch is on. To batch changes in an automation, disable the load, update its
settings, then enable it. Both enable/disable transitions queue a plan refresh;
intermediate edits while disabled still save and update their entities.
This applies to standard and thermal loads, including hot-water plans.
Scheduled optimisations and explicit run actions continue normally.

A deferrable load is anything whose *timing* the optimiser may choose: a
dishwasher, a car charger, a pool pump. Tell it the load needs three hours
before morning and it decides which three.

Add them under **Settings → Devices & Services → EMHASS Companion → Add
deferrable load**. Each becomes its own device, with its own entities, added
and removed independently.

![The Add a deferrable load dialog: a name, and Runs — Every day, On demand, or On spare solar](assets/deferrable-add-load.png)

**Runs** is asked before anything else, because it decides which other
settings the load even has — see [on-demand loads](on_demand_loads.md) and
[surplus loads](surplus_loads.md) for the other two.

Setup asks only for things that rarely change — power, hours, whether it runs
at full power or can be modulated, whether it may be interrupted. Everything
you might change day to day becomes a control on the load's own page:

| Entity | |
|---|---|
| `binary_sensor.<load>_should_run` | **The one to automate against.** Unknown rather than off when there is no usable plan |
| `binary_sensor.<load>_running` | What the load is actually observed doing right now, from its power sensor or control entity. Off (not unknown) when there is nothing to observe |
| `sensor.<load>_scheduled_power` | Planned power now, with the full schedule in its `schedule` attribute |
| `sensor.<load>_next_start` | When it is next due to start |
| `sensor.<load>_runtime_today` | How long it has run today |
| `switch.<load>_enabled` | Include this load in the optimisation at all |
| `switch.<load>_restrict_to_a_time_window` | Whether the window below applies |
| `time.<load>_earliest_start` / `_latest_finish` | The window. May cross midnight |
| `text.<load>_power_when_running` | Power in W: one value, or a comma-separated [sequence](#sequence-loads) |
| `number.<load>_hours_needed_per_day` | |
| `number.<load>_minimum_hours_between_runs` | Keep the load out of the plan until this many hours have passed since its last confirmed run ended — see below. 0 = off |
| `number.<load>_minimum_on_time` / `_minimum_off_time` | Protects compressor-driven loads from short-cycling — see below |
| `switch.<load>_battery_lockout` | Price the battery out of discharging into this load's window — see [battery_lockout.md](battery_lockout.md) |
| `button.<load>_run_now` | Run this load immediately, regardless of recurrence. Unavailable on a surplus load — see [surplus_loads.md](surplus_loads.md) |

Two distinctions worth knowing, because conflating either causes confusion:

**Run now overrides the signal, not the plan.** Pressing it makes
`should_run` on immediately, but EMHASS still solves the rest of the plan
around its own schedule for the load, which is why it only asks for *more*
than the plan already accounts for — it clears itself once the load's
configured hours for the day are met, and there is deliberately no equivalent
"force off": that would leave the rest of the plan solved as if the load were
still running. To leave a load out of planning entirely, turn off its
**Enabled** switch instead. Keeping these separate means pausing a load never
silently changes the problem being solved.

It is unavailable on a **surplus** load, where "regardless of the plan" would
mean charging off the grid at midnight, and where the hours it clears itself
against are structurally zero — so it could not disarm itself either. *Start
as early as possible* is the equivalent there: it keeps the surplus gate and
only gives up the optimiser's freedom to place the run later in the day.

**A power sensor is optional but worth adding.** With one, the integration
can tell EMHASS the load is already running — so it is not charged a
start-up cost twice, and is not asked to repeat work it has already done
today. Runtime is counted from that sensor and reset at local midnight,
because EMHASS has no notion of a day boundary for it.

An *Every day* load with no time window is planned per local day. When the
plan reaches past midnight, today's hours have to fit before midnight, and each
further whole day in the plan asks for the load's full hours again. Late in the
day, today's hours are cut to what still fits. Any minimum off time is kept
after each midnight, so two days' runs never join into one.
If what is left of today is shorter than the load's minimum on time, and it
is not already running, today asks for nothing more. A window that has less
than one step left is treated as closed in the same way. Tomorrow still asks
for the full run.

Saving a change to a load with **Reconfigure** reloads the integration, so the
new switch, sensors and power take effect at once. A Run now in progress
carries over the reload. If you move a load to a new switch while Companion
has the old one switched on, Companion switches the old one off.

Automating against a load looks like:

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.dishwasher_should_run
    to: "on"
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.dishwasher
```

## Water tanks over several days

On a plan longer than one day, a water tank stays a single load with one
temperature trajectory. Companion also sends EMHASS a per-step availability
mask (`def_availability`), so the tank can only heat inside each local day's
*Earliest start* to *Latest finish* window, not overnight between them. This
needs EMHASS 0.18.9+ with `naive-mpc-optim`; when a spanning tank is active on
a supported backend, Companion automatically routes day-ahead triggers through
`naive-mpc-optim` so startup and price-arrival plans honour the same cutoffs.
On older backends Companion warns and keeps the single spanning window.

## Recurrence: daily vs on-demand

By default a load wants its configured hours every single day. Some loads
don't work like that — a hot water tank only needs heating once its
temperature has dropped, a dishwasher only after someone has loaded it.
Switch `select.<load>_recurrence` to *On demand* and the load wants nothing
until something arms it via `switch.<load>_requested` — typically an
automation reacting to a sensor or a button press. The load then enters the
plan until its hours are met, at which point the switch turns itself off.
An unfulfilled request survives past midnight, so a dishwasher loaded late
at night still runs in the cheap early-morning hours.

See [on_demand_loads.md](on_demand_loads.md) for the full mechanics, including
optional deadlines ("run within N hours").

`select.<load>_recurrence` actually has a third position, *On spare solar* —
see [surplus_loads.md](surplus_loads.md) for what that changes.

## Minimum hours between runs

A washing machine may only need to run every few days. Set
`number.<load>_minimum_hours_between_runs` (for example 72) and the load is not
submitted to EMHASS until that long after its last *confirmed* run ended. The
delay is a rolling window from that run, not a fixed schedule: if the load is
eligible but doesn't run, it stays eligible every cycle until it does.

- A run is confirmed when an on-demand request ends as *Completed*, *Finished
  early* or *Cut short*; or, on a daily load, when the day's *Hours needed* have
  been measured and the load has stopped. *Never started* and *Cancelled* do not
  start the delay.
- The delay may be longer than the optimisation horizon. The existing hours and
  time window still apply once the load is eligible again.
- *Run now* ignores the delay. `should_run` explains a held load with the reason
  `waiting between runs`.
- The time of the last confirmed run is kept in the number's `last_run_end`
  attribute and survives restarts. The `next_eligible_run` attribute shows when
  the delay ends; it stays empty until the first run has been confirmed, since
  that is what starts the clock. Not available on a surplus load.

## Sequence loads

Some appliances don't draw one steady power. A washing machine heats, then
washes, then spins, and a flat 2 kW in the plan would put its heating step
wherever it fits rather than where it is cheap. Enter **Power when running**
as a list instead, one value in W per optimisation step:

```text
150, 2000, 2000, 300, 0, 600
```

- The values run in order, one per step. The last value repeats until
  *Hours needed* is filled, so `500, 2000` with 1 h at 15-minute steps is
  `500, 2000, 2000, 2000`.
- The first value must be at least 10 W. That is the Companion's sign that
  the cycle has started. A later step may be 0 W, for a soak or a pause.
- *Hours needed* must cover at least one step per value. A list longer
  than the runtime is refused in the form.
- On an existing entry still using an unsupported backend older than 0.18.8,
  the load is left out of the plan with a warning and **Run now** is unavailable.
- *Every day* and *On demand* loads only. Spare-solar and thermal loads
  take a single value.

**A cycle is one run.** When the plan's start arrives, or you press
**Run now**, the Companion starts a cycle and holds the load on until the
cycle's last step, through 0 W and low stages. Each new plan gets the steps
that remain, from where the cycle has got to. Progress is saved, so a restart
of Home Assistant mid-cycle carries on rather than starting over. A planned
start and **Run now** share the same cycle: pressing **Run now** during a
cycle does nothing, and a planned start after **Run now** doesn't start a
second one.

- **Requests during a cycle.** An *On demand* load requested while a cycle
  is already running counts that cycle as the run for the request.
- **Finishing.** A cycle ends when its time is up, not when the load goes
  quiet. A low or 0 W step looks idle, so the early finish on idle that
  ordinary loads have is off here. A finished *Every day* cycle counts for
  that day.
- **Stopping.** Turn **Enabled** off, turn **Requested** off, or change
  **Recurrence**. The next cycle starts again from the first step.
- **Changing the sequence.** Edit the Power text entity
  (`text.<load>_power_when_running`) or use **Reconfigure** on the load. A
  change applies to the next cycle, not the one already running. Typing one
  value turns the load back into a constant one.
- **Ignored settings.** A sequence sets the power of every step, so
  *Lowest power while running*, *Runs at full power only*, *Must run in one
  unbroken block*, *Most starts per plan* and the minimum on/off times are
  unavailable on a sequence load.

**Entities.** `binary_sensor.<load>_should_run` stays on for the whole
cycle and has the attributes `power_sequence`, `sequence_step` (1-based) and
`sequence_steps` while a cycle runs, plus `last_completed_day` and
`sequence_done`. A cycle in an overnight window counts for the day the
window opened.
`binary_sensor.<load>_running` stays measured, so it reads off during a 0 W
step. `sensor.<load>_scheduled_power` has `power_sequence` and `cycles`, the
planned cycle blocks as `[{start, end}]`, so a 0 W step doesn't split one
cycle into two runs.

## Thermal loads

A thermal load is a variant whose *temperature* the optimiser controls rather
than its run time: a heat pump, direct electric heating, an air conditioner.
See [thermal_loads.md](thermal_loads.md) for the full detail and calibration
advice.

## Surplus loads

A load that only ever wants energy which would otherwise leave the house —
the motivating case is a pool heater. Armed with the same **Requested** switch
as an on-demand load, plus `switch.<load>_start_asap` (*Start as early as
possible*) to take the front of the sun rather than wherever in the day suits
it best — paid for by claiming a few per cent less of the day's surplus, which
is what leaves room in the window to move the run into. See
[surplus_loads.md](surplus_loads.md).

The mode is a Companion construct: EMHASS has no surplus mode, and a surplus
load reaches it as an ordinary deferrable with an hours target and a window
computed here.

## Minimum on/off time

`number.<load>_minimum_on_time` / `_minimum_off_time` give a compressor-driven
load (a heat pump, a freezer) a minimum dwell time once it switches on or off,
so the plan cannot ask it to cycle faster than the hardware allows. Both
default to zero (no minimum). They only apply to a daily or on-demand load —
a load on spare solar has no hard timing constraints, for the same reason it
has no maximum-startups setting: a broken-cloud day can make a hard timing
requirement infeasible against a run window the plan itself derives.

Sent to EMHASS as `def_minimum_on_time` / `def_minimum_off_time`, in the same
per-timestep units as the rest of the `def_*` settings. Each run also reports
back how long the load has already been continuously on or off, as
`def_current_on_timesteps` / `def_current_off_timesteps`, so a dwell time in
progress is still honoured correctly across restarts rather than resetting to
zero on every solve.

## Load groups

Two or more loads can share a circuit — a subpanel or fuse limit, or an EV
charger and an immersion heater that must never run together. See
[load_groups.md](load_groups.md).

## Battery lockout

`switch.<load>_battery_lockout` prices the battery out of discharging into
this one load's window, without changing how it serves everything else. Off
by default. See [battery_lockout.md](battery_lockout.md).

## Weekly allowed times and power limits

For a walkthrough with screenshots, see
[Weekly allowed times in the user guide](guide/deferrable_loads.md#weekly-allowed-times).

For different times on different weekdays, create a Home Assistant **Schedule**
helper under **Settings → Devices & services → Helpers → Create helper →
Schedule**. Draw the allowed blocks, then click each block to set exact times.
You can use several blocks per day. Split overnight periods at midnight, for
example Monday 22:00–24:00 and Tuesday 00:00–06:00.

Select this helper in the load's **Allowed times schedule** field when adding
or reconfiguring a standard deferrable load. Helpers can be shared between loads.
Outside its blocks the load waits; inside a block the optimiser chooses when
it runs. Leaving the field empty keeps the existing behaviour. If you also
use the load's existing time window, both restrictions apply.

Requires **EMHASS 0.18.9 or newer**. With an allowed-times schedule or power
control configured, day-ahead triggers use MPC over the configured planning
horizon, because EMHASS's day-ahead action does not support availability masks.
The full weekly schedule is read before every solve. Live helper state and
power-data changes update control immediately. A new plan is requested only
when something changed that the plan did not already hold: an edited schedule,
a helper or power control going offline or coming back, new power limits, or
a helper opening. A helper closing on time does not need one.

To set an optional maximum power for a block, enter this in its **Additional
data**:

```yaml
max_power_w: 3000
```

This means **at most 3,000 W**. Omitting it permits the load's normal power;
zero blocks the load. Limits above nominal power are capped at nominal. Invalid
or negative values are reported as input errors, and live control blocks the
load. A missing or unavailable helper also blocks it: that load is parked for
the plan with a warning, and the battery and other loads are still planned.

For an adjustable charger, select its writable **Power control** number entity
(in **W** or **kW**) and a **Control entity** that starts/stops charging. Switch
off **Runs at full power only** on the load, and set its minimum charging power.
Use a real power sensor to measure progress at changing power levels. Numbers
expressed in amps need a device-specific conversion and are not supported here.
Companion sets power before switching on, respects the number's minimum,
maximum and increments, and rounds limits down. If the limit is too low or
power control fails, the charger is switched off. Control must be enabled for
any hardware commands to run.

Fixed-power and sequence appliances cannot run at a fraction of their rated
power, so a reduced-power block is unavailable to them. An adjustable load
without a writable power control also waits during such a block. Each planning
slot uses the lowest ceiling across the entire slot; align helper boundaries
with the optimisation step to use the full allowed period. If the remaining
run cannot fit the available time and power, the load is parked for that plan
with a warning and its request stays pending.

**Run now** bypasses closed schedule periods, but still honours power limits
inside active blocks and unavailable helpers. A sequence already in progress
is allowed to finish when a block closes; its whole cycle must fit when planned.
The **Should run** sensor exposes `availability_schedule`, `power_limit_w` and
a reason when blocked. The existing **Scheduled power** sensor remains the
optimiser's plan, so live restrictions can be stricter than an older plan.

See the [Home Assistant Schedule documentation](https://www.home-assistant.io/integrations/schedule/)
for editing blocks and their additional data.
