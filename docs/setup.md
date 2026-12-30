# Setup

!!! tip "Prefer a video walkthrough?"
    Watch the **[Complete Beginner Installation Guide on YouTube](https://youtu.be/wtoHoIQpen8)**
    for a step-by-step tour of installing and configuring EMHASS Companion.

The config flow asks a few questions at a time, and **only ever offers data
sources you actually have installed**.

| Step | What it asks |
|---|---|
| Connect | Where EMHASS is, and its API token if authentication is enabled |
| Where the prices come from | A fixed price, or an integration you already use, and its settings |
| Buy and sell prices | What you pay and are paid, compared with the integration's price (skipped for a fixed price unless a separate sell price source is chosen) |
| Look further ahead (optional) | Optional multi-day price forecast for hours not yet published (skipped for a fixed price or a source that already includes a forecast) |
| Solar | Which forecast source (or *No solar*) and optional live PV power sensor |
| House consumption | Which sensor, and how to forecast from it |
| Battery | Capacity and limits, or leave it off |
| Inverter | The inverter's AC power limits and conversion efficiencies |
| Inverter profile | Which profile writes the plan to hardware, or none to stay read-only |
| Grid and schedule | Connection limits, curtailment, time resolution, how often to recalculate |
| EMHASS entity names | Shown only when Home Assistant already has EMHASS sensors, to optionally keep those entity IDs |

Most of these can be revisited any time from **Settings → Devices & Services
→ EMHASS Companion → Configure**:

![The Configure menu, listing House consumption, Solar forecast, Battery, Inverter, Grid and schedule, Buy and sell prices, Inverter profile, Outdoor temperature, Network tariff, Cost and savings, EMHASS entity names, and Advanced settings](assets/setup-configure-menu.png)

On a multi-inverter install, **Battery**, **Inverter**, and **Inverter profile**
are replaced in this menu by **Primary inverter**, which points to the first
inverter's own row on the integration page. See
[Several batteries and inverters](multiple_inverters.md).

## Form layout

Most forms keep the questions nearly everyone has to answer at the top and put
the rest in one collapsed **Advanced settings** section at the bottom. The
defaults suit most houses, so you can leave it closed: a form saved without
opening it stores those defaults. It opens by itself when an error points into
it, or when a picker's saved choice is in it.

- **Nothing you must fill in is hidden.** A field with no default always
  stays in the main view.
- **Source pickers** (solar, outdoor temperature) list the common sources
  first. The others are under *Advanced settings* and numbered, with a matching
  numbered explanation underneath. If none of the common sources is installed,
  all of them are listed together. Price uses a fixed-versus-integration choice
  with a dropdown of installed integrations (and *Sell price source* under
  *Advanced*), while house consumption uses one list for creating a house load
  sensor and choosing an existing source.
- **Storage is unchanged.** Settings you saved before still load and save the
  same way; moving a field into or out of *Advanced settings* never resets it.

## Connect

The first question during initial setup is where EMHASS is. The add-on's
address is filled in automatically if it is running; otherwise enter it
yourself (for example `http://192.168.1.10:5000`). Note that `localhost` only
ever reaches Home Assistant's own container, never the machine or sibling
add-on EMHASS runs in.

| Setting | Meaning |
|---|---|
| EMHASS address | URL of the EMHASS instance, for example `http://192.168.1.10:5000`. Filled automatically when the EMHASS add-on is running |
| API token | Required for EMHASS 0.18.10 or later. Paste only the token, without `Bearer`. See [EMHASS API authentication](emhass_api_authentication.md). On Reconfigure, leave untouched to keep the saved token for the same address |
| Remove saved token | Shown only on Reconfigure. Clears the saved token if EMHASS does not require authentication |

If EMHASS moves to a new host or port, change just the connection via the
integration's **Reconfigure** option, without touching anything else you have
configured:

![The Change the EMHASS connection dialog, with EMHASS address, API token, and Remove saved token](assets/setup-reconfigure-address.png)

## Configure

Each subsection below matches one entry in **Configure**, in the same order as
the menu.

### House consumption

How EMHASS predicts your household's baseline consumption:

![The House consumption step, listing the four load forecast source options](assets/setup-house-consumption.png)

| Setting | Meaning |
|---|---|
| Load forecast source | Choose how to supply the baseline house load: create a new house load sensor, pick an existing load sensor, use the typical household profile, or read a forecast from an entity attribute |
| Total house power sensor | Asked when you choose **Create a house load sensor**. Pick your total house power sensor (excluding battery charge/discharge power); Companion creates a new sensor that subtracts your active deferrable loads from it and uses that for the load forecast |

The built-in load sources are:

- **House load sensor**: a real power sensor, most accurate once you have one
  that excludes your deferrable loads. EMHASS learns from its history.
- **Typical household profile (no sensor needed)**: a generic daily shape
  scaled to an average power you enter. See [Data sources](data_sources.md).
- **Load forecast from an entity attribute**: the escape hatch for any
  integration exposing a forecast as a list attribute.

### Solar

Where the PV production forecast and optional live PV power sensor come from. Revisit this page to switch
sources or retune your current source (including picking up new default fields
added after an update).

| Setting | Meaning |
|---|---|
| Solar forecast source | Common installed solar forecast integrations (for example Solcast or Forecast.Solar) |
| Other solar forecast source | In *Advanced settings*: **EMHASS built-in** (weather-based forecast from your array parameters, no API key), **Entity attribute** (reads a list-valued attribute from any entity), or **No solar** (no PV array) |

After picking a source, the next page asks for that source's sensors or
parameters (see [Data sources](data_sources.md)) plus an optional **Live PV power sensor** (used as `sensor_power_photovoltaics` for MPC history fetching, for [Blending live PV/load into MPC](#blending-live-pvload-into-mpc), and for [Snow on the panels](#snow-on-the-panels)).

#### Blending live PV/load into MPC

An MPC run's very first forecast step covers the next few minutes, which a
live sensor reading knows better than any forecast. If a **Live PV power
sensor** is set under [Solar](#solar), its current
reading is blended into the first step of every MPC PV forecast. Load is
blended the same way automatically whenever the load profile is **House load
sensor** (**Configure → House consumption**); that profile already asks for a
live load-power sensor, so nothing extra is needed for it.

How much either blend trusts the live reading over the forecast is controlled
by the **Live value weight** number entity on the EMHASS Companion device (a
slider from 0 to 1): 0 uses the forecast untouched, 1 replaces the first step
entirely with the live reading, and 0.5 (the default) splits it evenly.
Day-ahead runs are never blended; a day-ahead forecast starts at midnight, not
now.

#### Snow on the panels

Snow on the panels leaves the solar forecast high and the output near zero.
There is nothing to configure: when measured output (the **Live PV power
sensor** under [Solar](#solar)) stays below about 20 % of the raw
forecast over an hour of real sun, and the outdoor temperature has been at or
below about +2 °C at some point in the last 48 hours, the whole forecast is
scaled by that ratio until output recovers above about 60 %. The temperature
comes from your outdoor temperature source if you set one, otherwise from a
weather entity in Home Assistant; with neither, and without the live sensor,
nothing is detected.

When a weather entity is available, a shortfall only counts as snow if that
entity has reported snowfall in the cold since the panels last produced
normally, so fog the forecast missed is not mistaken for snow. If the weather
source misses a snowfall, use the action below. Reported snowfall also makes
the plan discount the next sunny hours before any measurement exists. A thaw or
rain drops the call back to a suspicion until daylight settles it. The
thresholds are first guesses and have not been tuned. The diagnostic **Panels
snow covered** binary sensor shows when this is active, and the Briefing and
Status cards add a line. The `emhass_companion.set_snow_cover` action overrides
it: see [Actions](guide/actions.md#set_snow_cover).

### Battery

![The Battery step, with capacity, power limits, charge levels, SOC and power sensors, and collapsed Advanced settings](assets/setup-battery.png)

Leave **I have a battery** off and everything else on this page is ignored:
the optimiser plans around PV, load and price alone.

The main view has capacity, charge and discharge power, the charge levels, the
SOC and power sensors, and *Block battery export to grid*. Everything else on
this page is under *Advanced settings*: the charge taper, the two battery
efficiencies, self-discharge power, cycle and comfort costs, stress cost,
target charge level, End SOC, *Block charging from grid*, *Drain battery before
grid import*, the self-consumption threshold, and the ramp limits. The
inverter's own limits and the live PV sensor are on the [Inverter](#inverter)
step.

With exactly one battery on the Energy dashboard, the SOC sensor, power sensor
(its sign convention is the plan's, so *positive when charging* stays off) and
capacity are suggested from it. A capacity sensor is converted to Wh; if it is
unavailable, the capacity typed into the Energy dashboard is used. Reconfiguring
only fills fields that are empty.

| Setting | Meaning |
|---|---|
| I have a battery | Master toggle for battery planning. Off ignores everything else on this page |
| Usable capacity | Usable battery capacity in Wh |
| Maximum charge / discharge power | The battery's own charge and discharge limits in W |
| Block battery export to grid | On: the battery only covers the house and never sells to the grid. Solar surplus can still be exported and grid charging still works. Supported inverter profiles cap the discharge to match |
| Minimum / maximum charge level | Hard SOC bounds (%) the optimiser will never plan outside |
| Battery SOC sensor | Read at the start of every run so the plan starts from reality |
| Battery power sensor | Optional, and read by nothing in the optimisation. Dashboard cards draw it against the plan, and the phase guard uses it to clamp forced charging |
| That sensor is positive when charging | Which way round the battery power sensor counts. EMHASS's own convention is positive = discharging; getting this wrong labels a charging battery as discharging |
| Charge slower as the battery fills | Optional, in *Advanced settings*. SOC taper table: from this charge level, charge at most this % of maximum charge power. Empty keeps the flat maximum. Needs EMHASS 0.18.3 or newer |
| Battery charge / discharge efficiency | Optional, in *Advanced settings*. The battery's own DC-side efficiencies |
| Battery self-discharge power | Optional, in *Advanced settings*. Constant DC standby drain while idle, in watts (0 = off). Needs EMHASS 0.21.0 or newer |
| Discharge / charge cycle cost | In *Advanced settings*. What a kWh through the battery costs in wear. See below |
| Low / high charge comfort level | In *Advanced settings*. Levels the plan prefers to stay between, softly. See below |
| Cost of sitting below / above it | In *Advanced settings*. What that preference is worth, per kWh past the level per hour |
| Value of leftover energy | Optional, in *Advanced settings*. How much a kWh left above the End SOC target is worth, as a share of the import price at the end of the plan (0 keeps the default). Needs EMHASS 0.18.5 or newer |
| Stress cost detail | In *Advanced settings*. How finely the squared stress cost curve is approximated (10 is a good balance) |
| High-power stress cost | In *Advanced settings*. Discourages fast charge/discharge, growing with the square of the power. See below |
| End SOC | In *Advanced settings*. How the end-of-horizon level is chosen. See below |
| Target charge level | In *Advanced settings*. Where the optimiser aims to leave the battery at the end of the horizon (or the reserve floor when End SOC is *Optimized*) |
| Self-consumption handoff threshold | In *Advanced settings*. Grid-power deadband for handing the battery back to inverter self-consumption. See below |
| Drain battery before grid import | Optional, in *Advanced settings*. Soft preference to drain the battery before importing from the grid; mainly useful on a flat tariff |
| Limit (dis)charge ramp rate / Max discharge & charge ramp | Optional, in *Advanced settings*. Caps how much discharge or charge power may increase per timestep, as a % of max power |
| Block charging from grid | Optional, in *Advanced settings*. Restricts the battery to charging from excess solar only |

**Discharge cycle cost / charge cycle cost.** A battery that is worked hard
wears out sooner, and a plan that only reads prices will happily cycle for a
one-cent spread. These two put a number on that wear: a cost per kWh of
throughput, in the same currency as your prices, charged against the profit the
optimiser is trying to maximise. The plan then cycles only when the spread it
is chasing clears the cost.

Both default to **0** (EMHASS's own default, meaning cycle freely), so leaving
them alone changes nothing. A rough starting point for the discharge cost is
the battery's price divided by its warranted lifetime throughput, which usually
lands somewhere around 0.02 to 0.10 per kWh.

Set *one* of the two unless you know why you want both. The usual choice is the
discharge cost, priced for the whole round trip; filling in the charge cost as
well charges every stored kWh twice, which is a legitimate thing to want but
rarely what people mean.

**Charge comfort levels.** Two soft preferences about where the battery *sits*,
as opposed to the cycle costs above, which price how much energy moves through
it. Each is a threshold plus the price of being past it, charged per kWh beyond
the level for every hour spent there:

- **Low charge comfort level** / **cost of sitting below it**: nudges the plan
  to keep a reserve instead of running near empty.
- **High charge comfort level** / **cost of sitting above it**: sitting at
  full charge ages a lithium battery faster, so this pushes the plan to fill
  the battery late rather than early when the two cost the same.

These are preferences, not limits. Minimum and maximum charge level are hard
bounds the optimiser may never cross; these bend the plan and can always be
overridden when the economics clearly justify it, which also means they can
never make a plan infeasible.

Both costs default to **0**, which keeps the pre-filled 40% and 90% thresholds
inert: EMHASS only builds the constraint once the matching cost is above zero,
so the thresholds alone change nothing.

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
the horizon, deciding whether an overnight discharge is allowed to run the
battery down or has to leave it charged for tomorrow. Three modes:

- **Optimized**: computed fresh each run from the solar, price and load
  forecasts *beyond* the horizon. Target charge level then acts as a reserve
  floor the computed target never plans below.
- **Same as start**: always plans back to the level the battery is at now.
  The old fixed behaviour.
- **Fixed % slider**: always aims for Target charge level exactly.

The resulting target, and the reasoning behind it, is published on the **End
SOC target** sensor. See [End SOC](end_soc.md) for how *Optimized* decides.

**Value of leftover energy.** Optional, in the collapsed *Advanced settings*
section, 0 by default. With 0 the plan is penalised for ending above the End
SOC target as well as below it, so it sells spare energy to land on the target.
Above 0, each kWh left above the target is rewarded at that share of the import
price in the plan's last timestep, and the target becomes the least the plan
ends at. See [Value of leftover energy](end_soc.md#value-of-leftover-energy).

**Self-consumption handoff threshold.** When the plan's grid power is within
this many watts of zero, the battery is handed to the inverter's own
self-consumption mode instead of the plan's forced charge/discharge. Even a
large planned charge or discharge is overridden, because self-consumption
tracks real-time PV and load better than a forecast can at small imbalances.
Once handed over, grid power must exceed **twice** this value before the plan
can force the battery again, so it does not flip modes every recalculation.
The default is 100 W. Keep it below your night base load: a planned import
smaller than the threshold is covered from the battery, even in hours the plan
wanted to save the charge for. 0 hands over only when the plan wants no grid
exchange at all. This is not the same as the charge-level limits above, which
only bound what the optimiser may plan *between*.

Actually commanding the battery is a separate step: see
[Inverter profile](#inverter-profile) and [Inverter control](inverter_control.md).

### Inverter

![The Inverter step, with shared hybrid inverter toggle, AC output and input limits, and collapsed Advanced settings](assets/setup-inverter.png)

The inverter's own limits and losses. This step is always available, battery or
not (without a battery, only the maximum AC output matters).

| Setting | Meaning |
|---|---|
| Shared inverter (hybrid) | Shown on single-inverter installs. On if PV and the battery share one inverter's AC-side power limit (true for most home battery systems). Off if they are two independent inverters, each with its own limit. When hybrid is on, EMHASS treats the PV forecast as **DC** power (before inverter conversion losses and AC clipping) |
| Maximum AC output (discharge/export) | The inverter's AC output ceiling in W, separate from the battery's own discharge limit |
| Maximum AC input (charge/import) | The inverter's AC input ceiling in W (used when hybrid is on, ignored otherwise), separate from the battery's own charge limit |
| Fuse phase | Shown only on multi-inverter installs (replaces *Shared inverter (hybrid)*). Which phase of the main fuse the inverter is wired to (`L1`, `L2`, `L3`, or `All` for three-phase split evenly). Used by the phase guard; left blank, the guard hands this battery back to the inverter's own logic. See [Dynamic grid limits](grid_limits.md) |
| DC to AC / AC to DC efficiency | Conversion losses, in *Advanced settings* |

### Grid and schedule

![The Grid connection and schedule step, with import and export limits, time resolution, and collapsed Advanced settings](assets/setup-grid-schedule.png)

The main view has the fixed import and export limits and the time resolution.
Everything else on this page is under *Advanced settings*.

| Setting | Meaning |
|---|---|
| Maximum import power | Fixed upper limit on grid import in W |
| Maximum export power | Fixed upper limit on grid export in W |
| Time resolution (minutes) | Step size EMHASS plans at. Defaults to your price source's resolution; pick from the list or type any number of minutes |
| Import / Export limit sensor (optional) | In *Advanced settings*. Dynamic watt limits from sensors that can lower (never raise) the fixed limits above. See [Dynamic grid limits](grid_limits.md) |
| Phase L1 / L2 / L3 reading (optional) | In *Advanced settings*. Live per-phase meter readings (W, kW or A; current is best). Fill all three for three-phase, or only L1 for single-phase. Replaces a manual import-limit template |
| Main fuse per phase (optional) | In *Advanced settings*. Fuse rating in amps (for example 16, 20 or 25 A). Leave empty to turn the phase guard off |
| Fuse margin | In *Advanced settings*. Headroom kept below the fuse rating on every phase (default 0.3 A) |
| Phase voltage | In *Advanced settings*. Fixed voltage used to convert watt phase readings to amps (default 230 V), and fallback if the voltage sensor is unavailable |
| Voltage sensor (optional) | In *Advanced settings*. Live phase voltage from your meter for converting watt readings to amps (not needed if phase readings are already in A) |
| Phase limit look-back | In *Advanced settings*. Minutes over which the lowest phase limit is held for planning so cycling appliances do not fool the plan (0 uses the live reading) |
| Let EMHASS optimise PV curtailment | In *Advanced settings*, off by default. Sends `compute_curtailment` with every run so EMHASS can shed unusable solar |
| Recalculate every | In *Advanced settings*. Interval in minutes for MPC re-optimisation (default 15 minutes) |
| Planning horizon | In *Advanced settings*. How many hours ahead the optimiser plans |
| Day-ahead fallback time | In *Advanced settings*. Backstop clock time to run day-ahead optimisation if new prices never trigger it automatically |

**Time resolution.** Defaults to whatever your chosen price source publishes
at (Nord Pool has been 15-minute since October 2025; most other sources are
still hourly). Change it if you would rather trade detail for a faster solve.
This is only the *resolution EMHASS plans at*; how often the plan is
recalculated is separate. The time step travels with every request Companion
sends and does not overwrite EMHASS's saved configuration. If you use EMHASS's
machine-learning load forecaster, changing it makes the saved model unusable
until it is trained again (see
[Settings ownership](settings_ownership.md#ml-settings-and-saved-model-compatibility)).

**Capacity (demand) charges** are not set on this step any more: they live
under [Network tariff](#network-tariff). Choose **Flat demand charge (manual)**
there for a single price per kW across the planning horizon, or pick a grid
operator template if your operator bills inside a window.

**PV curtailment.** **Let EMHASS optimise PV curtailment** sends EMHASS's own
`compute_curtailment` with every run. With it on, the plan gains a
PV-curtailment column and the executor turns that into an export cap for an
inverter profile that supports one; with it off, nothing curtails at all. Turn
it on only if something can act on it: without a curtailment-capable inverter
profile, the plan assumes solar was shed that in reality still flows to the
grid. Negative sell prices are part of what EMHASS weighs here.

**Scheduling.** Two cadences run automatically:

- **Model-predictive**: re-optimises from the current state every 15 minutes
  by default (**Recalculate every**).
- **Day-ahead**: a full plan across the whole **Planning horizon**. It is
  **event-driven, not a fixed clock time**, firing as soon as the price series
  gains a new day, with **Day-ahead fallback time** as a backstop.

### Buy and sell prices

Walks through the same price pages as initial setup, with your current choices
filled in: source selection, source options, Buy price, Sell price, and the
optional price forecast.

| Page | Setting | Meaning |
|---|---|---|
| Where do the prices come from? | Prices come from | **A fixed price** (flat or day/night) or **An integration I already use** (Nord Pool, Tibber, ENTSO-E, Amber, Energy Price Forecast EU, Entity attribute, etc.) |
| | Which integration? | The price integration to read when using an integration |
| | Sell price source | In *Advanced*. Leave as *Same as import* unless sell prices come from a separate integration |
| Fixed price options | Day price / Night price / Day starts at / Day ends at / Sell price | Shown when **A fixed price** is chosen. Buy price and Price forecast pages are skipped; Sell price is also skipped unless a separate sell price source is selected under *Advanced* (in which case the *Sell price* field here is omitted) |
| Buy price | Does the price include everything? | **Yes, it is the full price** (use as-is) or **No, add VAT and a fee** (`price × VAT factor + fee per kWh`) |
| | VAT factor / Fee per kWh | Linear adjustment applied when *No, add VAT and a fee* is selected. Enter fees in the same currency per kWh as the integration (for example €/kWh, not ct/kWh) |
| | My own formula | In *Advanced*. A Jinja template with `spot` and `time` (local `datetime`) that replaces the choice above |
| Sell price | Is it the price you get? | **Yes, I get that price** (use as-is) or **No, adjust it** (`price × factor + amount per kWh`) |
| | Factor / Amount per kWh | Linear adjustment applied when *No, adjust it* is selected |
| | My own formula | In *Advanced*. A Jinja template with `spot` and `time` that replaces the choice above |
| Look further ahead (optional) | Forecast source | *None*, *eupowerprices.com (Europe)*, or *Energy Price Forecast EU (integration)* |
| Configure price forecast | Area / API key / Forecast sensor | Provider settings: bidding zone (e.g. `SE3`, `DE`) and API key for eupowerprices.com, or `*_price_forecast_series` / `*_current_retail_price` sensor for Energy Price Forecast EU |

#### Template examples

Paste one of these into *My own formula* under *Advanced* on the Buy price or
Sell price page. `spot` is the raw price from your integration, in the same
unit and currency as that source (so the result is too). `time` is the local
time of the price being worked out, so `time.hour` is your own clock, not UTC.
The template must return a single number.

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

> Tax and subsidy schemes change. Nothing here is kept current for you: check
> your own numbers each year.

#### Price forecast

A day-ahead source (Nord Pool, ENTSO-E and so on) only publishes up to the end
of the day it has announced, so part of every day the planning horizon reaches
past the real prices. By default the missing hours repeat the previous day.
With an [eupowerprices.com](https://eupowerprices.com) API key or the
[Energy Price Forecast EU](https://github.com/BackupBaTTerY/energypriceforecast-home-assistant)
HACS integration (`energypriceforecast`), you can fill them with a multi-day
forecast for your bidding zone instead.

Energy Price Forecast EU can also be chosen directly as your **primary price
source** if your bidding zone receives published exchange prices or you have
linked an *Own price source* (Nord Pool or ENTSO-e) inside Energy Price
Forecast EU. When used as the primary price source, forecast hours beyond the
published day-ahead prices are included automatically and the separate
**Look further ahead** step is skipped. If you also configure an independent
export price source without its own forecast (such as SFOE), Companion extends
that export series using the available forecast (from the optional forecast
provider or from the forecast-bearing import source) with a separate
calibration history. If your bidding zone is forecast-only and has no *Own
price source* linked, Companion lists Energy Price Forecast EU as unavailable
as a primary price source and directs you to use it on the optional
price-forecast step instead.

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
  price offset. If the forecast ends before the planning horizon, its available
  portion is still used and the existing payload back-fill handles the
  uncovered tail.
- The forecast is cached for 3 hours, a failed request is not retried for 15
  minutes, and a cached forecast up to 36 hours old is still used if the API
  is unreachable.

eupowerprices.com is for personal, non-commercial use only. Other providers
can be added in `price_forecast.py` (a URL, an auth header and a parser).

### Inverter profile

Chooses which profile writes the plan to your battery hardware, or leaves it
unset to stay read-only.

| Setting | Meaning |
|---|---|
| Inverter profile | Pick a built-in profile for your inverter model, **Scripts** for custom HA scripts, or leave blank for read-only planning. Nothing is written until you also turn on the **Control enabled** switch |

The next page asks for that profile's entities (mode selects, power numbers,
scripts, or optional advanced write-frequency settings). See
[Inverter control](inverter_control.md) for the full list of profiles and
safety behaviour.

### Outdoor temperature

Where the outdoor temperature forecast comes from. Only needed once you add a
thermal load (and also used for [Snow on the panels](#snow-on-the-panels) if
set).

| Setting | Meaning |
|---|---|
| Temperature source | Installed weather integrations offering a temperature forecast |
| Other temperature source | In *Advanced settings*: **EMHASS built-in** (needs your home location set in HA and solar forecast set to EMHASS built-in) or **Entity attribute** (reads a Celsius forecast from a list-valued attribute on any entity) |

See [Thermal loads](thermal_loads.md) for how outdoor temperature is used.

### Network tariff

Models time-of-use network fees and grid operator capacity (demand) charges.

| Setting | Meaning |
|---|---|
| Network tariff profile | Pick your grid operator's profile, **Flat demand charge (manual)** for a single price per kW, or leave blank if you only pay a flat per-kWh fee |

Depending on the profile you pick, the next page asks for operator-specific
rates or periods (for example, German §14a Module 3 asks for
*Niederlasttarifstufe*, *Standardlasttarifstufe*, *Hochlasttarifstufe*, the
applicable quarters, and one or more time windows). See
[Network tariffs](network_tariffs.md).

### Cost and savings

Tracks what the grid actually cost you, and what solar and the battery saved
compared with a house with neither. Measured from your own meters and prices;
nothing here changes the optimisation.

| Setting | Meaning |
|---|---|
| Track cost and savings | Creates the cost and savings sensors. Turning it off removes them and stops tracking (the next-24 h forecast sensors are unaffected) |
| Grid import (kWh) | In *Meters* (pre-filled from your Energy dashboard). Total energy bought from the grid; daily resetting counters work |
| Grid export (kWh) | In *Meters*. Total energy sold to the grid |
| Solar production (kWh) | In *Meters*, optional. Splits total saving into a solar part and a battery part (total saving does not depend on it) |
| Battery charged (kWh) | In *Meters*, optional. Energy into the battery |
| Battery discharged (kWh) | In *Meters*, optional. Energy out of the battery |

Meters read from your Energy dashboard are stored when you submit, so
reorganising that dashboard later cannot silently repoint them. See
[Cost and savings](savings.md).

### EMHASS entity names

Compatibility option for existing dashboards, templates, or automations built
against EMHASS's own sensor names.

| Setting | Meaning |
|---|---|
| Use EMHASS's entity names | Off by default, reversible. Renames the plan sensors to `p_pv_forecast`, `p_load_forecast`, `p_grid_forecast`, `p_batt_forecast`, `soc_batt_forecast`, `optim_status`, `total_cost_fun_value`, `unit_load_cost`, and `unit_prod_price` (plus `p_pv_curtailment` and `p_hybrid_inverter` where present) and publishes their forecast series in EMHASS's format. Per-load sensors keep their own names |

See [Entities](entities.md).

### Advanced settings

Solver limits sent with every run (overriding what is stored in EMHASS), plus
the toggle for multi-inverter sites.

| Setting | Meaning |
|---|---|
| Solver time limit | Seconds the solver may search before stopping (`lp_solver_timeout`). Default 45 s, maximum 240 s. Raise this if long horizons or many deferrable/thermal loads sometimes time out without a feasible plan |
| Solver accepted gap | Relative optimality gap at which the solver accepts a plan (`lp_solver_mip_rel_gap`). Default `0.01` (within 1% of the best possible cost). Lower can find a slightly better plan at the cost of longer solve times; higher finishes sooner |
| Several batteries or inverters | Adds **Add inverter** to the integration's **Add** menu and exposes the first inverter as a **Primary inverter** row. Switching it off again keeps inverters you already added. See [Several batteries and inverters](multiple_inverters.md) |
