# Deferrable loads

A deferrable load is anything whose **timing** EMHASS may move: a dishwasher, a car charger, a pool pump. Add one from **Settings → Devices & Services → EMHASS Companion → Add deferrable load**.

Settings-triggered optimisation waits **three seconds** after the last change (shared across all loads), so automations can update several fields before one solve runs. To make big multi-field changes cleanly without intermediate runs, turn **01. Enabled** off, update the fields, then turn it back on.

## Step 1: Add a deferrable load

![The Add a deferrable load dialog](../assets/deferrable-add-load.png)

| Setting | Plain-language meaning |
| --- | --- |
| **Name** | Display name for the appliance (becomes its device name). |
| **Runs** | Starting mode: **Every day** (needs set hours each day), **On demand** (runs only when requested for set hours), or **On spare solar** (uses leftover solar power while armed, with no fixed hours or window). You can switch modes later with **10. Recurrence** on the load's device page (note: a load with a comma-separated power sequence cannot switch to **On spare solar** until changed back to a single wattage). |

## Step 2: Load settings

These are the starting values. Once created, runtime, timing and model settings become live controls on the load's own device page; **Edit deferrable load** only edits identity and connected entities.

### Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **Power when running** | Watts drawn while on. For appliances with stepped programs (like a washing machine), enter comma-separated watts per optimisation step (for example `150, 2000, 2000, 300`); the last value repeats to fill *Hours needed*. Single number only for *On spare solar*. See [Sequence loads](../deferrable_loads.md#sequence-loads). |
| **Hours needed per day** *(Daily / On demand)* | Total hours to run, rounded to the nearest planning timestep. |
| **Earliest start / Latest finish** *(Daily / On demand)* | Daily window used only when **13. Restrict to a time window** is turned on. Finish may be earlier than start for overnight windows. |
| **Running sensor** *(optional)* | Power sensor (any unit) or on/off `binary_sensor` telling the optimiser whether the load actually ran (catches early finishes or missed starts). Without one or a control entity, EMHASS assumes the previous plan ran as scheduled. |
| **Control entity** *(optional)* | A `switch` or `input_boolean` Companion toggles automatically when **Control enabled** is on (also doubles as the running signal when there is no power sensor). Leave blank to automate using `binary_sensor.<load>_should_run`. |
| **Allowed times schedule** *(optional)* | Home Assistant Schedule helper for weekly allowed time blocks and optional per-block `max_power_w` limits. Requires EMHASS 0.18.9+. See [Weekly allowed times](#weekly-allowed-times). |
| **Power control (optional)** | Writable `number` entity (in W or kW) for an adjustable charger. Requires a start/stop **Control entity**, a real **Running sensor**, and **Runs at full power only** turned off. |

### Advanced settings

| Setting | Plain-language meaning |
| --- | --- |
| **Lowest power while running** | Minimum power (W) when **Runs at full power only** is off. |
| **Overhead power while running** | Fixed standby draw (W) while on that does not count toward energy delivered (for example EV charger electronics). Needs EMHASS 0.21.0+, **Runs at full power only** off, and lowest power above this value. |
| **Runs at full power only** | On for strict on/off loads (dishwasher, pump); off for variable-power loads (EV charger). |
| **Cost of starting** | Small penalty per start to discourage frequent on/off cycling. Ideal on spare solar to reduce cloud short-cycling without hard constraints. |
| **Power change cost** | Penalty per kW jump between consecutive timesteps for variable-power loads, smoothing rapid power swings. Needs EMHASS 0.21.0+ (0.22.0+ for measured room thermal loads) and **Runs at full power only** off. |
| **Later-slot penalty** *(on demand only)* | Penalty in `currency/kWh per hour` after the earliest eligible slot, breaking price ties in favour of running sooner. Needs EMHASS 0.22.0+ under the `profit` or `cost` objective. `0` disables it. |
| **Must run in one unbroken block** *(non-surplus)* | Forces the run into a single continuous block with no breaks. |
| **Most starts per plan** *(non-surplus)* | Caps how many times the load may start inside one plan (`0` = no cap). |
| **Minimum time on / Minimum time off** *(non-surplus)* | Minimum minutes the load must stay on or off after switching, protecting compressors (`0` = no minimum). |
| **Never run outside the time window** *(non-surplus)* | Off (default): an expired *Run within* deadline runs immediately even outside the time window. On: the time window is a hard limit and the load waits until it reopens. |
| **Energy needed** *(surplus only)* | Optional kWh target; the load stops requesting spare solar once delivered (`0` = take spare solar until **Requested** is turned off). |
| **Spare solar headroom** *(surplus only)* | Extra surplus watts required above the load's draw as a cloud buffer (default `300 W`). |
| **Surplus priority** *(surplus only)* | Order when multiple spare-solar loads compete (lowest number goes first; ties break by name). |

## Editing a load

Choose **Edit deferrable load** on the integration entry to change **Name**, **Power when running**, **Running sensor**, **Control entity**, **Allowed times schedule**, **Power control (optional)**, and **Never run outside the time window**. (**Never run outside the time window** appears on the Edit form for all deferrable loads, though its deadline behaviour only applies to non-surplus loads.) All other runtime knobs live on the load's device page.

## Load device page controls and sensors

![A load's Controls and Sensors](../assets/surplus-load-controls-sensors.png)

### Configuration entities

- **01. Enabled**: include this load in planning. Off parks it completely.
- **02. Hours needed per day**: total runtime (*Every day* and *On demand*).
- **03. Power when running**: text box accepting one watt value or a comma-separated sequence (for stepped loads).
- **04. Lowest power while running**: minimum modulating power when *12.* is off.
- **05. Earliest start** / **06. Latest finish**: window endpoints used when *13.* is on.
- **07. Run within**: deadline in hours from arming (*On demand* only).
- **08. Most starts per plan**: max starts per plan (`0` = unlimited).
- **09. Cost of starting**: penalty per start.
- **10. Recurrence**: *Every day* / *On demand* / *On spare solar* (switch modes anytime; loads using a comma-separated power sequence must be changed back to a single wattage before switching to *On spare solar*).
- **11. Must run in one unbroken block**: single continuous block toggle.
- **12. Runs at full power only**: strict on/off toggle.
- **13. Restrict to a time window**: enables *05.* and *06.*
- **14. Energy needed**: optional kWh cap (*On spare solar* only).
- **15. Spare solar headroom**: cloud margin in W (*On spare solar*).
- **16. Surplus priority**: claim order (*On spare solar*).
- **17. Minimum time on** / **18. Minimum time off**: compressor dwell protection (*Every day* and *On demand*).
- **19. Counts as finished below** / **20. Finished after idle for**: auto-finish detection for appliances whose power drops when done.
- **21. No battery for this load**: keeps the battery from feeding this load specifically (see [Battery lockout](../battery_lockout.md)).
- **22. Minimum hours between runs**: pauses the load for this many hours after its last confirmed run finishes (`0` = off).
- **23. Overhead power while running** / **24. Power change cost**: same as Advanced settings above.
- **25. Later-slot penalty**: penalty in `currency/kWh per hour` after the earliest eligible slot (*On demand* only, EMHASS 0.22.0+ under `profit` or `cost`). Anchors at zero in the first eligible slot (respecting time windows and weekly allowed-times masks) and works with dynamic prices and fixed/day-night tariffs.

### Controls, buttons and sensors

- **Requested** (switch): arms an *On demand* or *On spare solar* run; turning off cancels it.
- **Start as early as possible** (switch): *On spare solar* only (see below).
- **Run now** (button): forces the load on immediately (not available for *On spare solar*).
- **Next start**, **Running**, **Runtime today**, **Scheduled power**: live status and progress.
- **Should run** (`binary_sensor.<load>_should_run`): **the entity to automate against** when not using a built-in Control entity.
- **EMHASS deferrable number** (diagnostic): the slot (`P_deferrable0`, `P_deferrable1`, ...) used in EMHASS.
- **Spare solar budget** (diagnostic, *On spare solar* only): hours allowed by the last plan.

## Weekly allowed times

Weekly schedules restrict **when** a deferrable load may run (for example weekdays daytime, weekends later). Optional; requires EMHASS 0.18.9+.

1. In Home Assistant, go to **Settings → Devices & services → Helpers → Create helper → Schedule**.

![Search for Schedule in the Create helper dialog](../assets/schedule-create-helper.png){ width="600" }

2. Drag blocks onto each day. Blue blocks are allowed time; blank areas wait. Split overnight blocks at midnight (`22:00-24:00`, then `00:00-06:00`). Align edges to your planning timestep (e.g. `08:00`, `08:15`).

![A Schedule helper named Run times with different allowed blocks across the week](../assets/schedule-allowed-times.png){ width="600" }

3. Select the helper in **Allowed times schedule** when adding or editing the load.

If **Restrict to a time window** is also on, the load must satisfy **both** restrictions. Several loads can share one Schedule helper.

### Optional reduced charging power

For an adjustable charger, click a Schedule block and add under **Additional data**:

```yaml
max_power_w: 3000
```

Values are always in **watts** (`max_power_w: 0` blocks the load in that block). Wire **Control entity**, **Power control (optional)** (W or kW `number`), and **Running sensor**, then turn **Runs at full power only** off. Companion sets the power before starting and rounds down to the charger's increments. Fixed-power appliances wait when a block limit is below their normal power.

Missing or unavailable helpers or power controls block new starts (while leaving battery planning unaffected). **Run now** can start outside weekly blocks but still respects active block power limits. For internals, see [Deferrable loads internals](../deferrable_loads.md#weekly-allowed-times-and-power-limits).

## Spare solar (surplus loads)

A "surplus load" is simply a deferrable load with **Runs** (or **10. Recurrence**) set to **On spare solar**:

![Add a deferrable load, with Runs set to On spare solar](../assets/setup-deferrable.png)

Spare solar is a Companion feature: EMHASS has no native surplus mode, so Companion computes the surplus budget and asks EMHASS for an ordinary deferrable load.

![A surplus load's Configuration](../assets/surplus-load-configuration.png)

### Start as early as possible

Off by default. When **off**, EMHASS chooses the best moment inside the sunny stretch. When **on**, the load starts as soon as spare solar appears by deliberately claiming 5% to 25% less surplus energy (unless **14. Energy needed** is set, which is delivered in full). Off is usually better because early sun is thin and can cause brief grid imports on high-power loads. Turn it on when finishing early matters more (for example a car leaving at lunchtime).

![A surplus load's Diagnostic section](../assets/surplus-load-diagnostic.png)

Hub reporting sensors (**Spare solar**, **Spare solar energy**, **Spare solar from / until**, and **Spare solar** binary sensor) are always present on the hub device and use the display-only **Spare solar threshold** (each load still uses its own headroom setting).

### Example: EV charging on spare solar or on demand

One deferrable load can handle both modes by switching **10. Recurrence** between `surplus` and `on_demand` from an automation:

```yaml
alias: "EV: spare solar or on demand"
description: >-
  Charge on spare solar when plugged in. If the battery is below 60% and less
  than 10 kWh of spare solar is ahead, switch to on demand so EMHASS schedules
  the cheapest hours instead.
mode: single
triggers:
  - trigger: state
    entity_id: binary_sensor.car_plugged_in
    to: "on"
    id: plugged_in
  - trigger: state
    entity_id: binary_sensor.car_plugged_in
    to: "off"
    id: unplugged
  - trigger: time
    at: "18:00:00"
    id: evening_check
conditions: []
actions:
  - choose:
      - alias: Car unplugged (stop charging request)
        conditions:
          - condition: trigger
            id: unplugged
        sequence:
          - action: switch.turn_off
            target:
              entity_id: switch.ev_charger_requested
      - alias: Low battery and not enough spare solar (charge on demand)
        conditions:
          - condition: state
            entity_id: binary_sensor.car_plugged_in
            state: "on"
          - condition: numeric_state
            entity_id: sensor.car_battery_level
            below: 60
          - condition: numeric_state
            entity_id: sensor.emhass_companion_spare_solar_energy
            below: 10
        sequence:
          - action: select.select_option
            target:
              entity_id: select.ev_charger_10_recurrence
            data:
              option: on_demand
          - action: number.set_value
            target:
              entity_id: number.ev_charger_02_hours_needed_per_day
            data:
              value: 3
          - action: number.set_value
            target:
              entity_id: number.ev_charger_07_run_within
            data:
              value: 12
          - action: switch.turn_on
            target:
              entity_id: switch.ev_charger_requested
      - alias: Otherwise (charge on spare solar)
        conditions:
          - condition: state
            entity_id: binary_sensor.car_plugged_in
            state: "on"
        sequence:
          - action: select.select_option
            target:
              entity_id: select.ev_charger_10_recurrence
            data:
              option: surplus
          - action: switch.turn_on
            target:
              entity_id: switch.ev_charger_requested
```

Set **10. Recurrence** before turning **Requested** on. Re-running with the same mode and switch state is safe and does not reset progress or deadlines.

## Automating without a Control entity

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.dishwasher_should_run
    to: "on"
    id: start
  - trigger: state
    entity_id: binary_sensor.dishwasher_should_run
    to: "off"
    id: stop
actions:
  - choose:
      - conditions:
          - condition: trigger
            id: start
        sequence:
          - action: switch.turn_on
            target:
              entity_id: switch.dishwasher
      - conditions:
          - condition: trigger
            id: stop
        sequence:
          - action: switch.turn_off
            target:
              entity_id: switch.dishwasher
```

For an appliance that stops itself at the end of a cycle (such as many dishwashers), keep only the `start` trigger so turning `Should run` off does not interrupt an unfinished cycle.

## See also

- [Load groups](load_groups.md) for shared circuits or mutual exclusion across loads.
- Technical deep dives: [Deferrable loads internals](../deferrable_loads.md), [On-demand loads internals](../on_demand_loads.md), [Surplus loads internals](../surplus_loads.md), and [Battery lockout](../battery_lockout.md).
