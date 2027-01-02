# Battery

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Battery** (or under the **Primary inverter** row on multi-inverter installs). Leave **I have a battery** off if you have no home battery; everything else on this page is then ignored.

![The Battery step, with capacity, power limits, charge levels, SOC and power sensors, and collapsed Advanced settings](../assets/setup-battery.png)

If your Energy dashboard has exactly one battery, its usable capacity, SOC sensor and power sensor (using the plan's positive-when-discharging convention) are suggested automatically. When reconfiguring later, only empty fields are prefilled this way.

## Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **I have a battery** | Turns battery planning on or off. Off ignores every other setting on this page. |
| **Usable capacity** | Energy your battery can store, in Wh (for example `10000` for 10 kWh). |
| **Maximum charge power** | Battery's own maximum charging rate, in W. |
| **Maximum discharge power** | Battery's own maximum discharging rate, in W. |
| **Block battery export to grid** | On: the battery only covers the house and never sells to the grid. Solar surplus can still export and grid charging still works. Supported inverter profiles cap discharge to match. |
| **Minimum charge level** | Hard lower SOC limit (%) the optimiser will never plan below (default `5%`). |
| **Maximum charge level** | Hard upper SOC limit (%) the optimiser will never plan above (default `95%`). |
| **Battery SOC sensor** | Current state-of-charge sensor (%), read at the start of every run so plans begin from reality. |
| **Battery power sensor** *(optional)* | Live battery power sensor. Not read by the optimiser; used by dashboard cards to plot actuals against the plan and by the [phase guard](../grid_limits.md#three-phase-imbalance-the-phase-guard) to clamp forced charging. |
| **That sensor is positive when charging** | Turn on if your battery power sensor reports positive values while charging (the opposite of EMHASS's positive-when-discharging convention). |

## Advanced settings

Every field here has a working default, so you can leave this section closed unless you want to tune behaviour.

| Setting | Default | Plain-language meaning |
| --- | --- | --- |
| **Charge slower as the battery fills** | empty | Optional SOC taper table: each row sets "from this charge level (%), charge at most this % of maximum charge power". Empty keeps the flat maximum. Needs EMHASS 0.18.3+. |
| **Battery charge efficiency** | `0.95` | DC-side charging efficiency (separate from inverter AC/DC losses on the [Inverter](inverter.md) page). |
| **Battery discharge efficiency** | `0.95` | DC-side discharging efficiency. The page description calculates the combined round-trip efficiency including inverter losses. |
| **Battery self-discharge power** | `0 W` | Constant DC standby drain in watts while idle. EMHASS subtracts it from the SOC balance and recharges as needed to stay above minimum SOC. `0` turns it off. Needs EMHASS 0.21.0+. |
| **Battery active power loss** | `0 W` | Fixed power in watts lost while the battery charges or discharges (DC/DC stage and BMS active draw), paid only in timesteps where the battery moves so EMHASS avoids long low-power battery use. `0` turns it off. Needs EMHASS 0.22.0+. |
| **Discharge cycle cost** | `0.02` | Wear cost per kWh discharged, in your price currency, so the plan skips tiny unprofitable cycles. A rough estimate is battery price divided by warranted lifetime throughput (often `0.02` to `0.10` per kWh). |
| **Charge cycle cost** | `0` | Same wear cost per kWh charged. Leave at `0` if you already priced the full round trip into **Discharge cycle cost**, otherwise every stored kWh is charged twice. |
| **Low charge comfort level** | `10%` | Soft reserve threshold. Below this level the holding cost below applies, nudging the plan to keep a buffer without making it a hard limit. |
| **Cost of sitting below it** | `0.05` | Hourly penalty per kWh held below **Low charge comfort level**, in your price currency. Active by default because it is above `0`; set to `0` to turn off. |
| **High charge comfort level** | `90%` | Soft upper comfort threshold. Sitting near full ages lithium cells faster, so a cost here encourages filling late rather than early. |
| **Cost of sitting above it** | `0` | Hourly penalty per kWh held above **High charge comfort level**. Defaults to `0` (off), so the prefilled `90%` level has no effect until you raise this cost. |
| **Value of leftover energy** | `0` | Share (`0` to `1`) of the end-of-plan import price credited to spare kWh left above the End SOC target. `0` aims directly at the target and sells surplus; raising it lets the plan keep extra charge, making the target a minimum. Needs EMHASS 0.18.5+. See [End SOC](../end_soc.md#value-of-leftover-energy). |
| **Stress cost detail** | `10` | Number of straight-line segments (`2` to `50`) approximating the squared stress cost curve. Higher is more accurate but adds solver constraints; only matters when **High-power stress cost** is above `0`. |
| **High-power stress cost** | `0` | Penalises fast charging and discharging quadratically (half power costs a quarter as much), spreading a charge across several hours instead of one spike. Priced per kW at full power, per hour. `0` turns it off. |
| **Target charge level** | `20%` | End-of-horizon SOC level. In **Optimized** mode this is the reserve floor the computed target never plans below; in **Fixed % slider** mode it is the exact target aimed for. |
| **End SOC** | `Optimized` | How the end-of-horizon target is chosen: **Optimized** (computed from solar, price and load forecasts beyond the horizon), **Same as start** (always plan back to the current SOC), or **Fixed % slider** (always aim for **Target charge level**). See [End SOC](../end_soc.md). |
| **Self-consumption handoff threshold** | `100 W` | When planned grid power is within this many watts of zero, the battery is handed to the inverter's own self-consumption mode instead of a forced charge/discharge. Grid power must exceed **twice** this value before forcing resumes (hysteresis). Keep below your night base load, or small planned imports are drawn from the battery. `0` hands over only at zero grid exchange. |
| **Block charging from grid** | off | Limits battery charging to excess solar only; it will never buy grid power to charge. House supply and export are unaffected. |
| **Drain battery before grid import** | off | Soft preference to drain the battery (above minimum SOC) before importing from the grid. Mainly useful on flat tariffs; the optimiser can still import when necessary. |
| **Limit (dis)charge ramp rate** | off | Caps how much charge or discharge power may increase from one timestep to the next, using the two limits below. |
| **Max discharge ramp** | `90%` | Maximum discharge power increase per timestep as a % of maximum power (only used when ramp limiting is on). |
| **Max charge ramp** | `90%` | Maximum charge power increase per timestep as a % of maximum power (only used when ramp limiting is on). |

Actually commanding your battery hardware is configured separately on [Inverter profile](inverter_profile.md).
