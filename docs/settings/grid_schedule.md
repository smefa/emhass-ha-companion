# Grid and schedule

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Grid and schedule**. It sets your main grid connection limits, fuse protection, PV curtailment and how often EMHASS recalculates plans.

Capacity (demand) charges are **not** on this screen; configure them under [Network tariff](network_tariff.md).

![The Grid connection and schedule step](../assets/setup-grid-schedule.png)

## Main fields

| Setting | Default | Plain-language meaning |
| --- | --- | --- |
| **Maximum import power** | `9000 W` | Fixed upper limit on power drawn from the grid, in W. |
| **Maximum export power** | `9000 W` | Fixed upper limit on power fed out to the grid, in W. |
| **Time resolution (minutes)** | auto-detected (fallback `15`) | Step size EMHASS plans at. Defaults to your price source's resolution (for example 15 minutes for current Nord Pool prices). Pick from the dropdown or type any number from `1` to `180`. Smaller steps capture more detail; larger steps solve faster. Changing it triggers retraining if you use the ML load forecaster. |

## Advanced settings

| Setting | Default | Plain-language meaning |
| --- | --- | --- |
| **Import limit sensor** *(optional)* | empty | Live sensor giving your usable import limit in W. Can only lower (never raise) **Maximum import power**. Useful for dynamic load balancing or grid curtailment orders. See [Dynamic grid limits](../grid_limits.md). |
| **Export limit sensor** *(optional)* | empty | Same for export in W. Can only lower **Maximum export power**. If PV curtailment is off, a limit below peak surplus solar can make plans infeasible. |
| **Phase L1 / L2 / L3 reading** *(optional)* | empty | Live meter readings per phase in W, kW or A (current is best). Fill all three for three-phase, or only **L1** for single-phase. Replaces a manual import-limit template. |
| **Main fuse per phase** *(optional)* | empty | Rating of each main fuse in amps (for example `16`, `20` or `25 A`). Leave empty to keep the phase guard off. With a [Battery power sensor](battery.md) set, forced charging is also clamped in real time if a phase nears its fuse. |
| **Fuse margin** | `0.3 A` | Safety margin kept below the fuse rating on every phase. Must be smaller than the fuse rating. |
| **Phase voltage** | `230 V` | Fixed voltage used to convert watt phase readings to amps (and fallback when the voltage sensor below is unavailable). |
| **Voltage sensor** *(optional)* | empty | Live phase voltage sensor used instead of **Phase voltage** when converting watts to amps (readings more than 20% off the fixed voltage are ignored). Not needed if phase readings are in amps. |
| **Phase limit look-back** | `10 min` | Uses the lowest phase limit seen over this window so cycling appliances (like a dishwasher between heating bursts) do not make the planner assume the whole fuse is free. `0` uses the live reading. |
| **Let EMHASS optimise PV curtailment** | off | Sends `compute_curtailment` with every run so EMHASS may shed unusable solar (including weighing negative export prices). Only turn on if your inverter profile supports curtailment; otherwise the plan assumes solar was shed when it still exported. |
| **Recalculate every** | `15 min` | How often model-predictive optimisation (MPC) re-runs from live state (`5` to `60` minutes). |
| **Planning horizon** | `24 h` | How many hours ahead each plan looks (`6` to `48` hours). Longer horizons see further ahead but solve more slowly; End SOC *Optimized* also looks past this horizon. |
| **Day-ahead fallback time** | `13:30` | Backup daily clock time for a full day-ahead plan if arriving prices do not trigger it automatically. |

## How scheduling works

- **Model-predictive (MPC):** re-optimises from current state every **Recalculate every** minutes.
- **Day-ahead:** event-driven across the full **Planning horizon** as soon as new prices arrive (typically around 13:00 for Nord Pool), using **Day-ahead fallback time** as a backstop.

The time step travels with every API request and does not overwrite EMHASS's saved configuration; see [Settings ownership](../settings_ownership.md#ml-settings-and-saved-model-compatibility).
