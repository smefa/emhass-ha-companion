# Setup

The config flow asks a few questions at a time, and **only ever offers data
sources you actually have installed**.

| Step | What it asks |
|---|---|
| Connect | Where EMHASS is |
| Where the prices come from | A fixed price, or an integration you already use, and its settings |
| Buy and sell prices | What you pay and are paid, compared with the integration's price |
| Solar forecast | Which forecast source — or *No solar* |
| House consumption | Which sensor, and how to forecast from it |
| Battery | Capacity and limits — or leave it off |
| Inverter | The inverter's AC power limits and conversion efficiencies |
| Inverter profile | Which profile writes the plan to hardware — or none, and stay read-only |
| Grid and schedule | Connection limits, curtailment, time resolution, how often to recalculate |

Most of these can be revisited any time from **Settings → Devices & Services
→ EMHASS Companion → Configure**:

![The Configure menu, listing House consumption, Battery, Grid and schedule, Buy and sell prices, Inverter, Inverter profile and Outdoor temperature](assets/setup-configure-menu.png)

**Inverter profile** is the same step as during setup — come back here to add
a profile you skipped, or to swap one. **Outdoor temperature** is only worth
visiting once you have a thermal load. Both are covered in
[Inverter control](inverter_control.md) and
[Thermal loads](thermal_loads.md) rather than here.

The electricity prices can be changed from **Configure → Buy and sell prices**.
It walks through the same pages as setup, with your current choices filled in.
The solar forecast source can be changed from **Configure → Solar forecast**.

## Advanced settings

Most forms keep the questions nearly everyone has to answer at the top and put
the rest in one collapsed **Advanced settings** section at the bottom. The
defaults suit most houses, so you can leave it closed: a form saved without
opening it stores those defaults. It opens by itself when an error points into
it, or when a picker's saved choice is in it.

- **Nothing you must fill in is hidden.** A field with no default always
  stays in the main view.
- **Source pickers** (price, solar, outdoor temperature) list the
  common sources first. The others are under *Advanced settings* and numbered,
  with a matching numbered explanation underneath. If none of the common
  sources is installed, all of them are listed together. House consumption uses
  one list for creating a house load sensor and choosing an existing source.
- **Storage is unchanged.** Settings you saved before still load and save the
  same way; moving a field into or out of *Advanced settings* never resets it.

## Connect

The first question, during initial setup, is simply where EMHASS is. The
add-on's address is filled in automatically if it's running; otherwise
enter it yourself (for example `http://192.168.1.10:5000`). Note that
`localhost` only ever reaches Home Assistant's own container, never the
machine or sibling add-on EMHASS runs in.

If EMHASS itself moves — a new host, a different port — change just that
via the integration's **Reconfigure** option, without touching anything
else you've configured:

![The Change the EMHASS address dialog, with a URL field and a note that everything else stays as configured](assets/setup-reconfigure-address.png)

## House consumption

How EMHASS should predict your household's baseline load:

![The House consumption step, with three source options](assets/setup-house-consumption.png)

- **Typical household profile (no sensor needed)** — a generic shape scaled
  to an average power you enter. See [Data sources](data_sources.md).
- **Load forecast from an entity attribute** — the escape hatch for any
  integration exposing a forecast as a list attribute.
- **House load sensor** — a real power sensor, most accurate once you have
  one that excludes your own deferrable loads.

## Buy and sell prices

Price integrations return **raw spot prices**. Composing your real prices happens
separately, because tariff structures differ enormously between markets and
change from year to year. The **Buy price** and **Sell price** pages each offer:

- **Yes, it is the full price** / **Yes, I get that price** — the price is used
  as it is. Some integrations bake fees in themselves; if yours does, do not
  add them twice.
- **No, add VAT and a fee** (buy) / **No, adjust it** (sell) — `price × factor +
  amount per kWh`. Use the factor for VAT and the amount for grid fees, energy
  tax and supplier markup.
- **My own formula** — under the collapsed *Advanced* section. A Jinja template
  with `spot` and `time` (a local-time `datetime`) available, for tiered or
  time-of-day structures. When it is filled in, it replaces the choice above.

Enter amounts in the same currency per kWh as the integration.
For a euro-denominated source, use €/kWh rather than ct/kWh.

With **A fixed price** there is no spot price and the buy price, sell price and
forecast pages are skipped. The day and night prices are the buy price, and the
sell price is the one you enter. With no network tariff, EMHASS prices the run
from the fixed price directly.

### Template examples

Paste one of these into *My own formula* under *Advanced* on the Buy price or
Sell price page. `spot` is the
raw price from your integration, in the same unit and currency as that source
(so the result is too). `time` is the local time of the price being worked out,
so `time.hour` is your own clock, not UTC. The template must return a single
number.

Spot plus VAT, a supplier markup and a grid fee (same as Linear, written out):

```jinja
{{ (spot + 0.05) * 1.25 + 0.30 }}
```

A cheaper night rate and a dearer peak rate on top of spot (here the grid fee is
0.20 from 22:00 to 06:00, 0.60 from 06:00 to 22:00 on weekdays, otherwise 0.20):

```jinja
{% set peak = time.weekday() < 5 and 6 <= time.hour < 22 %}
{{ spot * 1.25 + (0.60 if peak else 0.20) }}
```

A different grid fee in winter (November to March) than in summer:

```jinja
{% set winter = time.month in [11, 12, 1, 2, 3] %}
{{ spot * 1.25 + (0.45 if winter else 0.25) }}
```

Export: spot minus a fixed fee, never below zero:

```jinja
{{ [spot - 0.05, 0] | max }}
```

Export: a fixed feed-in price whatever the spot price does:

```jinja
{{ 0.60 }}
```

Export: a fixed feed-in price, but nothing when the spot price is zero or
negative (common for newer home solar installations):

```jinja
{{ 0.07 if spot > 0 else 0 }}
```

Import: a fixed price all day, whatever the spot price does. Choose
**A fixed price** on the first page, or on the Buy price page choose
**No, add VAT and a fee** with the VAT factor `0` and the fee set to your
all-in price (energy plus network fee). Combined with a sell template such as the
ones above, this is a fixed buy price with a spot-dependent sell price.

A template can also read other entities, for example a price your supplier
publishes as a sensor:

```jinja
{{ spot + states('sensor.my_supplier_surcharge') | float(0) }}
```

If a template returns something that is not a number, the run fails with a
message saying so. Test a template in *Developer tools → Template* first,
adding `{% set spot = 0.80 %}{% set time = now() %}` at the top.

> Tax and subsidy schemes change. Nothing here is kept current for you — check
> your own numbers each year.

## Inverter

The inverter's own limits and losses. This step is always there, battery or not.

| Setting | Meaning |
|---|---|
| Shared inverter (hybrid) | On if PV and the battery share one inverter's AC-side power limit — true for most home battery systems. Off if they are two independent inverters, each with its own limit. Note: when hybrid is on, EMHASS treats the PV forecast as **DC** power (before inverter conversion losses and AC clipping) |
| Maximum AC output / input | Only asked if hybrid — the shared inverter's own throughput ceiling, separate from the battery's own charge/discharge limits |
| Fuse phase | Which phase of the main fuse the inverter is wired to (`all` = three-phase, split evenly). Used by the phase guard; left blank, the guard hands this battery back to the inverter's own logic. See [Dynamic grid limits](grid_limits.md) |
| DC to AC / AC to DC efficiency | Conversion losses, in the collapsed *Advanced settings* section |
| Live PV power sensor | Optional, in *Advanced settings*. See "Blending live PV/load into MPC" below |

## Battery

![The Battery step, with capacity, power limits, hybrid inverter fields, efficiencies and charge levels](assets/setup-battery.png)

Leave **I have a battery** off and everything else on this step is ignored —
the optimiser plans around PV, load and price alone.

The main view has capacity, charge and discharge power, the charge levels, the
SOC and power sensors, and *Block battery export to grid*. Everything else on this page
is under *Advanced settings*: the charge taper, the two battery efficiencies,
self-discharge power, cycle and comfort costs, stress cost, target charge
level, End SOC, *Block charging from grid*, *Drain battery before grid import*,
the self-consumption threshold and the ramp limits.
The inverter's own limits and the live PV sensor are on the
[Inverter](#inverter) step.

With exactly one battery on the Energy dashboard, the SOC sensor, power sensor
(its sign convention is the plan's, so *positive when charging* stays off) and
capacity are suggested from it. A capacity sensor is converted to Wh; if it is
unavailable, the capacity typed into the Energy dashboard is used. Reconfiguring
only fills fields that are empty.

| Setting | Meaning |
|---|---|
| Battery SOC sensor | Read at the start of every run so the plan starts from reality |
| Battery power sensor | Optional, and read by nothing in the optimisation. The dashboard cards draw it against the plan, and asking here means they each stop asking separately |
| That sensor is positive when charging | Which way round it counts. EMHASS's own convention is the opposite — positive is discharge — and getting it wrong labels a charging battery as discharging |
| Usable capacity | In Wh |
| Maximum charge / discharge power | The battery's own limits |
| Block battery export to grid | On: the battery only covers the house and never sells to the grid. Solar surplus can still be exported and grid charging still works. Supported inverter profiles cap the discharge to match |
| Charge slower as the battery fills | Optional SOC taper: from this charge level, charge at most this % of max. Empty keeps the flat maximum. |
| Battery charge / discharge efficiency | The battery's own DC-side efficiencies, in *Advanced settings* |
| Battery self-discharge power | Optional, in *Advanced settings*. Constant DC standby drain while idle, in watts (0 = off). Needs EMHASS 0.21.0 or newer |
| Minimum / maximum charge level | The optimiser will not plan the battery outside this range |
| Target charge level | Where the optimiser aims to leave the battery at the end of the horizon. What it means depends on End SOC below |
| End SOC | How that end-of-horizon level is chosen. See below |
| Value of leftover energy | Optional, in Advanced. How much a kWh left above the End SOC target is worth, as a share of the import price at the end of the plan. 0 keeps the old behaviour. |
| Discharge / charge cycle cost | What a kWh through the battery costs in wear. See below |
| Low / high charge comfort level | Levels the plan prefers to stay between, softly. See below |
| Cost of sitting below / above it | What that preference is worth, per kWh past the level per hour |
| Stress cost detail | How finely the stress cost curve is approximated — 10 is a good balance |
| High-power stress cost | Discourages fast charge/discharge, growing with the square of the power. See below |
| Self-consumption handoff threshold | See below |
| Drain battery before grid import | Optional, in *Advanced settings*. Soft preference to drain the battery before importing from the grid; mainly useful on a flat tariff |
| Limit (dis)charge ramp rate / Max discharge & charge ramp | Optional, in *Advanced settings*. Caps how much discharge or charge power may increase per timestep, as a % of max power |
| Block charging from grid | Optional, in *Advanced settings*. Restricts the battery to charging from excess solar only |

**Discharge cycle cost / charge cycle cost.** A battery that is worked hard
wears out sooner, and a plan that only reads prices will happily cycle for a
one-cent spread. These two put a number on that wear: a cost per kWh of
throughput, in the same currency as your prices, charged against the profit the
optimiser is trying to maximise. The plan then cycles only when the spread it
is chasing clears the cost.

Both default to **0** — EMHASS's own default, meaning cycle freely — so leaving
them alone changes nothing. A rough starting point for the discharge cost is
the battery's price divided by its warranted lifetime throughput, which usually
lands somewhere around 0.02–0.10 per kWh.

Set *one* of the two unless you know why you want both. The usual choice is the
discharge cost, priced for the whole round trip; filling in the charge cost as
well charges every stored kWh twice, which is a legitimate thing to want but
rarely what people mean.

**Charge comfort levels.** Two soft preferences about where the battery *sits*,
as opposed to the cycle costs above, which price how much energy moves through
it. Each is a threshold plus the price of being past it, charged per kWh beyond
the level for every hour spent there:

- **Low charge comfort level** / **cost of sitting below it** — nudges the plan
  to keep a reserve instead of running near empty.
- **High charge comfort level** / **cost of sitting above it** — sitting at
  full charge ages a lithium battery faster, so this pushes the plan to fill
  the battery late rather than early when the two cost the same.

These are preferences, not limits. Minimum and maximum charge level are hard
bounds the optimiser may never cross; these bend the plan and can always be
overridden when the economics clearly justify it, which also means they can
never make a plan infeasible.

Both costs default to **0**, which is what keeps the pre-filled 40% and 90%
thresholds inert — EMHASS only builds the constraint once the matching cost is
above zero, so the thresholds alone change nothing.

**High-power stress cost.** Discourages hammering the battery at full power.
The cost grows with the *square* of the power, so running at half power costs a
quarter as much, and the plan spreads a charge across several hours instead of
forcing it all into the single cheapest one. Priced per kW at full power, per
hour; **0** (the default) turns it off. It needs a non-zero charge or discharge
power limit above to do anything.

**Stress cost detail** is how finely EMHASS approximates that curve, in straight
line segments. Higher tracks the true cost more closely but adds constraints to
every optimisation; **10** is a good balance, and it only matters when the
stress cost is set.

**End SOC.** Which battery level the plan is required to reach at the end of
the horizon — the single constraint that decides whether an overnight
discharge is allowed to run the battery down, or has to leave it charged for
tomorrow. Three modes:

- **Optimized** — computed fresh each run from the solar, price and load
  forecasts *beyond* the horizon. Target charge level then acts as a reserve
  floor the computed target never plans below.
- **Same as start** — always plans back to the level the battery is at now.
  The old fixed behaviour.
- **Fixed % slider** — always aims for Target charge level exactly.

The resulting target, and the reasoning behind
it, is published on the **End SOC target** sensor. See
[End SOC](end_soc.md) for how *Optimized* decides.

**Value of leftover energy.** Optional, in the collapsed Advanced section, 0 by
default. With 0 the plan is penalised for ending above the End SOC target as
well as below it, so it sells spare energy to land on the target. Above 0, each
kWh left above the target is rewarded at that share of the import price in the
plan's last timestep, and the target becomes the least the plan ends at. See
[Value of leftover energy](end_soc.md#value-of-leftover-energy).

**Self-consumption handoff threshold.** When the plan's grid power is within
this many watts of zero, the battery is handed to the inverter's own
self-consumption mode instead of the plan's forced charge/discharge — even a
large planned charge or discharge is overridden, because self-consumption
tracks real-time PV and load better than a forecast can at small imbalances.
Once handed over, grid power must exceed **twice** this value before the plan
can force the battery again, so it doesn't flip modes every recalculation.
The default is 100 W. Keep it below your night base load: a planned import
smaller than the threshold is covered from the battery, even in hours the plan
wanted to save the charge for. 0 hands over only when the plan wants no grid
exchange at all.
This is not the same as the charge-level limits above, which only bound what
the optimiser may plan *between*.

Actually commanding the battery is a separate step — see
[Inverter control](inverter_control.md).

### Blending live PV/load into MPC

An MPC run's very first forecast step covers the next few minutes, which a
live sensor reading knows better than any forecast. If a **Live PV power
sensor** is set here, its current reading is blended into the first step of
every MPC PV forecast. Load is blended the same way automatically whenever
the load profile is **House load sensor** (Configure > House consumption) —
that profile already asks for a live load-power sensor, so nothing extra is
needed for it.

How much either blend trusts the live reading over the forecast is the
**Live value weight** number entity on the EMHASS Companion device (a slider
from 0 to 1): 0 uses the forecast untouched, 1 replaces the first step
entirely with the live reading, and 0.5 — the default — splits it evenly.
Day-ahead runs are never blended; a day-ahead forecast starts at midnight, not
now.

### Snow on the panels

Snow on the panels leaves the solar forecast high and the output near zero.
There is nothing to configure: when measured output (the **Live PV power
sensor** above) stays below about 20 % of the raw forecast over an hour of
real sun, and the outdoor temperature has been at or below about +2 °C at some
point in the last 48 hours, the whole forecast is scaled by that ratio until
output recovers above about 60 %. The temperature comes from your outdoor
temperature source if you set one, otherwise from a weather entity in Home
Assistant; with neither, and without the live sensor, nothing is detected.
When a weather entity is available, a shortfall only counts as snow if that
entity has reported snowfall in the cold since the panels last produced
normally, so fog the forecast missed is not mistaken for snow. If the weather
source misses a snowfall, use the action below. Reported snowfall also makes
the plan discount the next sunny hours before any measurement exists. A thaw or rain
drops the call back to a
suspicion until daylight settles it. The thresholds are first guesses and have
not been tuned. The diagnostic **Panels snow covered** binary sensor shows when
this is active, and the Briefing and Status cards add a line. The
`emhass_companion.set_snow_cover` action overrides it: see
[Actions](guide/actions.md#set_snow_cover).

## Time resolution

![The Grid connection and schedule step, with import/export limits, PV curtailment, time resolution, recalculation interval, planning horizon and day-ahead fallback time](assets/setup-grid-schedule.png)

The main view of **Grid and schedule** is the import and export limits and this
time step. The limit sensors, curtailment, recalculation interval, planning
horizon and day-ahead fallback time are under *Advanced settings*.

The **Grid and schedule** step defaults the optimisation time step to whatever
your chosen price source actually publishes at — Nord Pool has been 15-minute
since October 2025, most other sources are still hourly — detected
automatically, not something you have to work out yourself. Change it if
you'd rather trade detail for a faster solve; it isn't limited to a fixed
list, type any number of minutes.

This is only the *resolution EMHASS plans at*. How often the plan is
recalculated (below) is a separate setting. The time step travels with every
request the Companion sends; changing it does not write anything to EMHASS's
saved configuration. If you use EMHASS's machine-learning load forecaster,
changing it makes the saved model unusable until it is trained again (see
[Settings ownership](settings_ownership.md#ml-settings-and-saved-model-compatibility)).

A **capacity (demand) charge** is not set on this step any more: it belongs
with the network tariff. Choose **Flat demand charge (manual)** under
*Network tariff* and enter one price per kW. The plan then flattens its single
worst import peak over the whole planning horizon, with no time window and no
memory of the month's peak so far. If your operator bills inside a window,
pick a real tariff template such as Göteborg Energi instead. Entries that had
a capacity charge here are moved onto the manual option automatically.

**Let EMHASS optimise PV curtailment**, on the same step, is off by default.
It is EMHASS's own `compute_curtailment`, sent with every run rather than left
to the add-on's stored configuration, and it is the only curtailment switch
there is. With it on, the plan gains a PV-curtailment column and the executor
turns that into an export cap for an inverter profile that supports one; with
it off, nothing curtails at all.

Turn it on only if something can act on it. Without a curtailment-capable
inverter profile, the plan assumes solar was shed that in reality still flows
to the grid — a plan you cannot execute is worse than one that never tried.
Negative sell prices are part of what EMHASS weighs here: it decides for
itself when exporting into one is worse than shedding, and when it isn't.

## Scheduling

Two cadences:

- **Model-predictive** — re-optimises from the current state every 15 minutes
  by default.
- **Day-ahead** — a full plan across the whole horizon.

The day-ahead run is **event-driven, not a fixed clock time**. It fires when
the price series actually gains a new day. Markets publish at different hours
and publication slips; a fixed time means quietly optimising against
yesterday's prices whenever it does. A configurable fallback time exists as a
backstop.

## Price forecast

A day-ahead source (Nord Pool, ENTSO-E and so on) only publishes up to the end
of the day it has announced, so part of every day the planning horizon reaches
past the real prices. By default the missing hours repeat the previous day. If
you have an [eupowerprices.com](https://eupowerprices.com) API key you can
fill them with a two-week hourly forecast for your bidding zone instead.

Configure it on the last page of **Buy and sell prices** (also in the options
flow):

1. Choose **Forecast source**:
   - *None* (the default) — skip price forecasting.
   - *eupowerprices.com (Europe)* — requires an **API key** and bidding-zone
     **Area** (for example `SE3` or `DE`).
   - *Energy Price Forecast EU (integration)* — available when the
     [Energy Price Forecast EU](https://github.com/BackupBaTTerY/energypriceforecast-home-assistant)
     HACS integration (`energypriceforecast`) is installed. Pick its
     `*_price_forecast_series` sensor when filling a raw spot source (like
     Nord Pool), or `*_current_retail_price` only when matching a retail price
     source.
2. On the next page, enter the provider's settings.

Energy Price Forecast EU can also be chosen directly as your **primary price
source** if your bidding zone receives published exchange prices or you have
linked an *Own price source* (Nord Pool or ENTSO-e) inside Energy Price
Forecast EU. When used as the primary price source, forecast hours beyond the
published day-ahead prices are included automatically and the separate
**Look further ahead** step is skipped. If you also configure an independent
export price source without its own forecast (such as SFOE), Companion extends
that export series using the available forecast (from the optional forecast
provider or from the forecast-bearing import source) with a separate
calibration history. If your bidding zone is forecast-only
and has no *Own price source* linked, Companion lists Energy Price Forecast EU
as unavailable as a primary price source and directs you to use it on the
optional price-forecast step instead.

How the fill works:

- The forecast is quoted in EUR/MWh, your prices in whatever currency and unit
  you use, often with taxes folded in. Rather than a configured conversion, the
  forecast is rescaled to match the standard deviation and mean of your real
  prices over the hours where both exist. The positive scale and price offset
  infer currency/unit differences and fixed additions; they are not a live
  exchange-rate conversion. Unlike a regression slope, the scale does not
  flatten the forecast merely because correlation is weak.
- Only the hours after your source ends are filled. Real prices are never
  replaced, and the price-horizon observation still measures the real source.
- Missing prices blend the adjusted forecast with the existing previous-day
  repeat, retaining quarter-hour changes when your source provides them.
  The forecast weight is `max(0, correlation)²`: strong positive agreement
  gives it more influence, weak agreement gives it less. There is no longer
  a cutoff at 0.5. Flat or negatively correlated series use only the repeat.
  This weighting is a conservative heuristic, not a backtested confidence
  probability. Repeating follows the existing fixed 24-hour lookback, including
  its hold-last behaviour when no earlier point is available.
- Invalid data still falls back to the previous-day repeat: fewer than 12
  overlapping hours, non-finite prices, missing forecast hours, mismatched
  response area, or a forecast that does not extend your prices. A warning
  explains the fallback, or reports the blend weights, correlation, scale and
  price offset.
  If the forecast ends before the planning horizon, its available portion is
  still used and the existing payload back-fill handles the uncovered tail.
- The forecast is cached for 3 hours, a failed request is not retried for 15
  minutes, and a cached forecast up to 36 hours old is still used if the API
  is unreachable.

eupowerprices.com is for personal, non-commercial use only. Other providers
can be added in `price_forecast.py` (a URL, an auth header and a parser).

