# Setup

When you add the integration, it asks a handful of questions, one screen at
a time. It only ever offers choices that match integrations you actually
have installed.

Every screen is listed below field by field, in the order it appears.

Most screens keep the questions nearly everyone has to answer at the top and put
the rest in one collapsed **Advanced settings** section at the bottom. The
defaults suit most houses, so you can leave it closed. Nothing you have to fill
in is ever hidden there. Where a screen is a list of sources, the common ones
are listed first and the others are in *Advanced settings*, numbered, with a
matching numbered explanation underneath. House consumption uses one list for
creating a house load sensor and selecting an existing source.

## 1. Connect

![The Connect to EMHASS step, with the EMHASS address prefilled and an empty API token field](../assets/install-connect-to-emhass.png)

- **EMHASS address** — where EMHASS is running, for example
  `http://192.168.1.10:5000`. Filled in for you if you use the add-on.
  `localhost` won't work: it only reaches Home Assistant's own container.

## 2. Electricity prices

Prices are set up over a few short pages. The first asks where the prices
come from:

![The Where do the prices come from step, with Nord Pool (Home Assistant core) selected](../assets/install-electricity-prices.png)

- **A fixed price** — you pay the same price every day, or one price for day
  and one for night. Nothing is fetched and no integration is needed.
- **An integration I already use** — the price changes by the hour. Pick one
  under **Which integration?**. Supported integrations you don't have
  installed are listed under **Not installed yet**; install one to use it for
  live prices. If you already have a compatible price entity, choose
  **Entity attribute**. The page links to **How to set it up**.
    - **Nord Pool (Home Assistant core)** — uses the core Nord Pool
      integration's `get_prices_for_date` action to fetch today's and
      tomorrow's day-ahead prices.
    - **Nord Pool (custom-components/nordpool)** — reads the `raw_today` /
      `raw_tomorrow` attributes of a sensor from the Nord Pool
      integration installed from the Marketplace.
    - **ENTSO-E** — reads the `prices` attribute of the ENTSO-E
      integration's average-price sensor.
    - **Tibber** — asks Tibber for the price series of one of your homes.
    - **Amber Electric** — uses the core Amber Electric integration's
      `get_forecasts` action to fetch the AEMO wholesale price.
    - **Amber Express** — reads the `forecast` attribute of a price sensor
      from the Amber Express custom integration.
    - **Swiss Electricity Price (ElCom)** — reads the `raw_today` /
      `raw_tomorrow` attributes of the ElCom tariff sensor.
    - **Entity attribute** — reads a price forecast from a
      list-valued attribute on any entity. The escape hatch for a price
      integration with no profile of its own, or a template sensor you build
      yourself.

A fixed price goes straight to its own settings and is then done. An
integration continues to **Buy price**, **Sell price** and the optional
forecast page.

> Don't see your integration? You're not stuck with this list — see
> **[Template additions](../template_additions.md)** to add your own price
> source.

### Configuring the integration

The next page asks for whatever that particular integration needs, and nothing
else:

![The Connect to Nord Pool (Home Assistant core) step, with Nord Pool configuration and price area](../assets/install-electricity-prices-config.png)

- **Nord Pool (Home Assistant core)** — **Nord Pool configuration** (which
  config entry to read) and **Price area** (the bidding zone, for example
  `SE3` or `NO1`). Prices come back per MWh and are scaled to per kWh for
  you.
- **Nord Pool (custom-components/nordpool)** — **Nord Pool sensor**, the one
  exposing `raw_today` / `raw_tomorrow`. This integration applies VAT and its
  own `additional_costs` template itself, so if you configured those, set the
  buy price on the next pages to *Yes, it is the full price* rather than
  adding them a second time.
- **ENTSO-E** — **ENTSO-E sensor**, usually the "Average price" one, since
  that's the sensor carrying the full `prices` attribute. Whether the values
  already include VAT depends on the ENTSO-E integration's own VAT setting.
- **Swiss Electricity Price (ElCom)** — **ElCom price sensor**. Prices
  already include levies and VAT, so use *Yes, it is the full price* on the
  buy price page.
- **Tibber** — **Home name**, exactly as it appears in the Tibber app.
  Tibber returns the *total* price, VAT included, so use *Yes, it is the
  full price* on the buy price page.
- **Amber Electric** — **Amber Electric account** (which config entry),
  **Channel** (General, Feed-in or Controlled load) and **Price field**:
  `spot_per_kwh`, the raw AEMO wholesale price (the default, use ordinary
  tariff settings to build up from it), or `per_kwh`, Amber's own all-in
  price for that channel (use *Yes, it is the full price*).
- **Amber Express** — **Amber Express price sensor**, the channel's price
  sensor from the Amber Express custom integration. Its `forecast` values
  already include fees, network charges and Amber's margin, so use *Yes, it
  is the full price*.
- **A fixed price** — **Day price** and **Night price** (price per kWh in
  each period; use the same number if you have one price), **Day starts at** /
  **Day ends at** and **Sell price** (what you're paid per kWh you send to the
  grid; 0 if you get nothing). A fixed price skips the buy price, sell price
  and forecast pages.
- **Entity attribute** — **Price entity**, **Attribute name**
  (the attribute holding the list, for example `raw_today`), **Second
  attribute** (optional — many integrations split today and tomorrow across
  two attributes), **Timestamp field** and **Price field** (the keys inside
  each record), and **Scale factor** (a multiplier to reach a price per kWh;
  use `0.001` if the source is priced per MWh).

### Entity attribute: your own price list

Use this when your price integration has no profile of its own, or when you
build the prices yourself in a template sensor. The entity needs an attribute
holding a list of prices, one record per hour (or per 15 minutes), for example:

```yaml
raw_today:
  - start: "2026-01-01T00:00:00+01:00"
    value: 0.82
  - start: "2026-01-01T01:00:00+01:00"
    value: 0.79
```

Fill in the page like this:

- **Price entity** — the entity that has the attribute.
- **Attribute name** — `raw_today` in the example. Add a **Second attribute**
  (for example `raw_tomorrow`) if tomorrow's prices are kept separately.
- **Timestamp field** and **Price field** — the keys inside each record
  (`start` and `value` in the example).
- **Scale factor** — a multiplier to get the price per kWh. Leave it at `1`
  if the values are already per kWh, or use `0.001` if they are per MWh.

Prices are read as standard decimal amounts in your own currency, not in
cents. If your source uses cents or öre, set the scale factor to `0.01`.

## 3. Buy and sell prices

For an integration, two pages turn the price it reports into what you actually
pay and get paid. A fixed price skips them.

**Buy price** — does the price from your integration already include VAT, grid
fees and your supplier's markup?

![The Buy price step, adding VAT and a fee per kWh](../assets/setup-buy-price.png)

- **Yes, it is the full price** — you pay exactly this per kWh.
- **No, add VAT and a fee** — the buy price is the price × **VAT factor** +
  **Fee per kWh**. For example, 25% VAT is a factor of `1.25`, and a fee can be
  added to every kWh. Use the same currency per kWh as the
  integration (€/kWh for a euro-denominated source, not ct/kWh).

**Sell price** — is the price from your integration what you are paid when you
sell?

![The Sell price step, using the integration price directly](../assets/setup-sell-price.png)

- **Yes, I get that price** — the market price, nothing added or taken off.
- **No, adjust it** — the price × **Factor** + **Amount per kWh**. A factor of
  `1` and an amount of `-0.05` means 5 cents less than the market price.

Each page has a collapsed **Advanced** section with **My own formula**, for
tiered or time-of-day prices. Leave it empty unless you need it: when it is
filled in, it replaces the choice above. `spot` (the price from your
integration) and `time` (your local time) are available.


More template examples, such as a fixed import price combined with an export
price that drops to zero when the spot price is zero or negative, are in the
[Setup reference](../setup.md#template-examples).


### Forecast beyond tomorrow (optional)

Most price sources only publish up to the end of the day they have announced
(tomorrow's prices usually arrive in the afternoon). Until then the plan
repeats yesterday's prices for the missing hours. If you have an
[eupowerprices.com](https://eupowerprices.com) key, set these on the last
page:

- **Forecast source** — *eupowerprices.com (Europe)*, or *None*.
- **Area** — your bidding zone, for example `SE3` or `DE`.
- **API key** — your key.

The forecast is automatically scaled to your own price level and variation,
and only fills hours your source has not published yet. Those hours blend the
adjusted forecast with yesterday's prices: the forecast weight is the square
of its positive correlation with the published prices. Weak agreement reduces
its influence instead of rejecting it at a fixed threshold; flat or negatively
correlated prices use only yesterday's repeat. This is a conservative heuristic,
not a backtested confidence score. The health card reports the weights and fit.
Invalid data, missing hours, insufficient overlap, a forecast that does not
extend your prices, and a mismatched response area still cause a fallback with
an explanatory warning. Short forecasts fill their available portion; the
uncovered tail uses the existing price back-fill. Check that the forecast area
matches your price source. The service is for personal,
non-commercial use only.

## 4. Solar

![The Solar step, with Forecast.Solar (Home Assistant core) selected and other sources under Advanced settings](../assets/setup-solar-temp.png)

- **Solar forecast source**:
    - **Solcast PV Forecast** — reads the `detailedForecast` attribute of the
      Solcast integration's daily sensors.
    - **Forecast.Solar (Home Assistant core)** — fetches the hourly forecast
      for every configured plane from the core Forecast.Solar integration.
      Only listed on Home Assistant 2026.12 or newer, which added the action
      it reads.

  The other three sources are under **Advanced settings**, which stays
  collapsed until you open it (it opens by itself if one of them is already
  selected):

    - **EMHASS built-in forecast (Open-Meteo)** — EMHASS produces the
      forecast itself, from Open-Meteo weather data and a description of your
      array. No API key, no forecast integration needed.
    - **Solar forecast from an entity attribute** — reads a PV production
      forecast from a list-valued attribute on any entity.
    - **No solar** — if you have no PV array. Nothing further is asked, and
      the optimiser works on tariff and battery arbitrage alone.

> Don't see your integration? You're not stuck with this list — see
> **[Template additions](../template_additions.md)** to add your own solar
> source.

### Configuring the solar source

![The Configure Solcast PV Forecast step, with four forecast sensors and the confidence level](../assets/setup-solcast-sensors.png)

- **Solcast PV Forecast** — **Forecast sensors** (today and tomorrow cover
  the optimisation horizon; the later days let End SOC's *Optimized* mode see
  past it) and **Confidence level**: *P50* is the central estimate, *P10* is
  pessimistic — which biases the plan towards importing rather than assuming
  sun that may not arrive — and *P90* is optimistic. Reading is local and
  costs no Solcast API calls, so selecting more sensors than you need costs
  nothing.
- **Forecast.Solar (Home Assistant core)** — **Forecast.Solar
  configuration**: the Forecast.Solar entry to read. All its planes are
  already added together. The free tier covers today and tomorrow and
  refreshes hourly.
- **EMHASS built-in forecast (Open-Meteo)** — **Array peak power** (total DC
  peak power of your panels, in W), **Inverter AC power** (in W), **Panel
  tilt** (0 horizontal, 90 vertical) and **Panel azimuth** (0 north, 90 east,
  180 south, 270 west).
- **Solar forecast from an entity attribute** — **Forecast entities** (select
  every entity needed to cover your planning horizon), **Attribute name**,
  **Timestamp field**, **Power field** and **Scale factor** (values must end
  up in watts, so use `1000` if the source reports kW).

- **Live PV power sensor** (optional, shown for all solar sources except
  *No solar*) - its current reading is sent to EMHASS as
  `sensor_power_photovoltaics` when fetching MPC history, blended into the
  first step of every model-predictive PV forecast (weighted by the **Live
  value weight** number on the hub device), and used for snow-cover detection.
  Load is blended the same way automatically when the load source is *House
  load sensor*.

Changeable later under **Configure → Solar**, source and all. Worth
revisiting after an update: a source's default entity list can gain entries,
and those are offered there rather than applied for you. Solcast users should
add `sensor.solcast_pv_forecast_forecast_day_3`, which lets
[End SOC](../end_soc.md)'s *Optimized* mode see the next solar day past
the horizon instead of inferring it from the previous day.

## 5. House consumption

![The House consumption step](../assets/setup-house-consumption.png)

- **Load forecast source** — how EMHASS should predict your household's
  baseline load:
    - **Create a house load sensor** — pick this if the only thing you
      measure is *total* house power. It builds you a new sensor that keeps
      that reading minus whatever your deferrable loads are drawing at any
      moment, and forecasts from that.

  All four choices share one list, so selecting a source clears the previous
  selection:

    - **House load sensor** — most accurate, if you have one that already
      excludes your own deferrable loads.
    - **Typical household profile (no sensor needed)** — a generic daily
      shape, scaled to an average power you type in. Least accurate, but
      works with no sensor at all.
    - **Load forecast from an entity attribute** — for when you already
      generate a load prediction elsewhere and want EMHASS to consume it
      rather than forecast for itself.

### Configuring the load source

![The Configure House load sensor step, with the forecast method set to Machine-learning forecaster](../assets/setup-configure-house-load-sensor.png)

- **Create a house load sensor** — **Total house power sensor** first. It
  should exclude the *battery's* own charge/discharge power, which EMHASS
  plans separately. Then the same **Forecast method** question as below.
- **House load sensor** — **House load sensor** (power consumption excluding
  deferrable loads) and **Forecast method**:
    - *Typical daily profile* — a generic daily shape.
    - *Naive (repeat yesterday)* — repeats the last day. Suits stable
      households.
    - *Machine-learning forecaster* — trains on your own history and is the
      most accurate, but needs history to train on. The integration trains it
      itself once the sensor has enough history, and retrains it every week,
      because a trained model does not keep learning on its own. Until the
      first training it uses the sensor's recent readings. Changing the time
      step, load sensor or lag count makes the saved model unusable until it
      is trained again, which also happens automatically. To retrain right
      away, call the `emhass_companion.train_load_forecaster` action.
      **Training history** (under Advanced) sets how many days it trains on.
      Left empty, it is automatic: what the recorder keeps
      (`purge_keep_days`, 10 by default) minus one day, between 9 (the EMHASS
      minimum) and 30 days. With the recorder default that is 9 days, and the
      48-hour test split and the lag window leave only about 5-6 days to learn
      from, so raising `purge_keep_days` to a few weeks usually gives a better
      fit. Enter a number to override it, including more than 30 days. Days
      beyond what the recorder keeps add nothing, and the integration logs a
      warning when training asks for more. A change, including a new
      `purge_keep_days` under automatic, retrains the model.
- **Typical household profile** — **Average power**, your household's typical
  average draw in watts. The generic shape is scaled so its own average
  matches it. A rough starting point: last year's bill in kWh, divided by
  8760, times 1000.
- **Load forecast from an entity attribute** — **Forecast entity**,
  **Attribute name**, **Timestamp field**, **Value field** and **Scale
  factor** (use `1000` if the values are in kW).

## 6. Battery

![The Battery step](../assets/setup-battery.png)

Leave **I have a battery** off if you don't have one — everything else on
this screen is then ignored.

If your Energy dashboard has exactly one battery, its charge level sensor,
power sensor and capacity are filled in for you. Check them and change any
that are wrong. Later, under **Configure → Battery**, only empty fields are
filled this way.

Under **Advanced settings** you'll find the charge taper, the battery's own
efficiencies and self-discharge, the cycle, comfort and stress costs, the
target charge level, End SOC, blocking charging from the grid, drain-first
priority, the self-consumption threshold and the ramp limits. The inverter's
own settings are on the next screen.

- **Usable capacity** — in Wh.
- **Maximum charge power** / **Maximum discharge power** — the battery's own
  limits, in W.
- **Block battery export to grid**: when on, the battery only covers the house
  and never sells to the grid. Solar surplus can still be exported and grid
  charging still works. Supported inverter profiles (such as Fronius) cap the
  discharge to match.
- **Charge slower as the battery fills** — optional. A BMS often lowers the
  allowed charge current as the battery fills, so a plan that assumes full
  power the whole way starts too late. Each row is "from this charge level,
  charge at most this percent of Maximum charge power" — for example 50% →
  84%, 70% → 42%, 90% → 23%. Leave empty to keep the flat maximum.
- **Battery charge efficiency** / **Battery discharge efficiency**: the
  battery's own DC-side conversion efficiencies, in *Advanced settings*
  (separate from the inverter efficiencies on the next screen).
- **Battery self-discharge power**: optional, in *Advanced settings*. Constant
  DC power lost to battery and BMS standby drain while idle, in watts. EMHASS
  subtracts it from the state-of-charge balance and recharges as needed to stay
  above the minimum charge level. 0 turns it off (default). Needs EMHASS 0.21.0
  or newer.
- **Discharge cycle cost** / **Charge cycle cost** — what a kWh through the
  battery costs you in wear, in the same currency as your prices. The
  optimiser charges it against the profit it's chasing, so the battery only
  cycles when the price spread beats the wear. Both default to 0 (cycle
  freely); around 0.02–0.10 per kWh on the discharge side is a reasonable
  starting point. Set one of the two, not both — see
  [Setup reference](../setup.md#battery).
- **Low charge comfort level** / **Cost of sitting below it** — a soft
  preference for keeping a reserve, priced per kWh below the level per hour
  spent there. Unlike Minimum charge level this can be crossed when it's
  clearly worth it.
- **High charge comfort level** / **Cost of sitting above it** — the mirror
  image: sitting full ages the battery, so this makes the plan fill it late
  rather than early. Both costs default to 0, which leaves the pre-filled
  40%/90% levels doing nothing.
- **Stress cost detail** — how finely the stress cost curve below is
  approximated. 10 is a good balance; only matters if the stress cost is set.
- **High-power stress cost** — discourages fast charge/discharge. The cost
  grows with the square of the power, so the plan spreads a charge over
  several hours rather than forcing it into the cheapest one. 0 by default.
- **Minimum charge level** / **Maximum charge level** — the range the
  optimiser is allowed to plan within. Hard bounds, unlike the comfort
  levels above.
- **Target charge level** — where it aims to leave the battery at the end of
  the plan. What it means depends on **End SOC** below: with *Optimized* it's
  the reserve floor the computed target never plans below; with *Fixed %
  slider* it's the exact level aimed for.
- **End SOC** — how that end-of-horizon level is chosen:
    - *Optimized* — computed fresh each run from the solar, price and load
      forecasts beyond the horizon.
    - *Same as start* — always plans back to whatever level the battery is
      at now.
    - *Fixed % slider* — always aims for **Target charge level** above.

    See **[End SOC](../end_soc.md)** for
    how *Optimized* decides.
- **Value of leftover energy** — optional, in the collapsed *Advanced*
  section. By default the plan sells any energy above the End SOC target to
  land on it. Raise this (0 to 1) to let the plan keep spare energy instead,
  valued at that share of the import price at the end of the plan; the End
  SOC target then becomes the least it ends at. 0 keeps today's behaviour.
  See [End SOC](../end_soc.md#value-of-leftover-energy).
- **Self-consumption handoff threshold** — how close to zero the grid power
  needs to be before the battery is handed back to plain self-consumption
  instead of a forced charge/discharge. Once handed over, grid power must
  exceed *twice* this value before the plan can force the battery again, so
  it doesn't flip modes every recalculation. Default 100 W; keep it below
  your night base load, or a small planned import is covered from the
  battery. 0 hands over only when the plan wants no grid exchange at all.
- **Drain battery before grid import**: optional, in *Advanced settings*. Soft
  preference to use up the battery (above its minimum charge level) before
  importing from the grid. Mainly useful on a flat tariff; the optimiser can
  still import when needed so it never makes a plan infeasible.
- **Limit (dis)charge ramp rate** / **Max discharge ramp** / **Max charge
  ramp**: optional, in *Advanced settings*. Caps how much discharge or charge
  power may increase in a single timestep, as a percentage of the battery's
  maximum power. Off by default.
- **Block charging from grid**: optional, in *Advanced settings*. Restricts the
  battery to charging from excess solar only; it will never buy grid power to
  charge. House power and export are unaffected.
- **Battery SOC sensor** — read at the start of every plan.
- **Battery power sensor** — optional, and nothing in the optimisation
  reads it: EMHASS *plans* battery power rather than measuring it. The
  dashboard cards draw it against the plan, and answering it once here is
  what stops each card asking for the same sensor separately.
- **That sensor is positive when charging** — leave off for the usual
  convention, positive while discharging, which is the plan's own. This is
  the answer the cards cannot work out for themselves, which is why a card
  pointed straight at a sensor shows only magnitude.

## 7. Inverter

![The Inverter step, with shared hybrid inverter toggle, AC output and input limits, and collapsed Advanced settings](../assets/setup-inverter.png)

The inverter's own limits and losses. This step is always there, with or
without a battery.

- **Shared inverter (hybrid)** — on if PV and the battery share one
  inverter's AC-side limit (most home systems). Off if they're two separate
  inverters. When hybrid is on, EMHASS treats the PV forecast as **DC**
  power (before inverter conversion losses and AC clipping).
- **Maximum AC output (discharge/export)** / **Maximum AC input
  (charge/import)** — the shared inverter's own ceiling. Required while
  hybrid is on.
- **Fuse phase**: which phase of the main fuse this inverter is wired to (`all`
  for a three-phase inverter split evenly). Used by the phase guard; if left
  blank when phase protection is enabled, this battery is handed back to the
  inverter's own logic. See **[Dynamic grid limits](../grid_limits.md)**.
- **DC to AC efficiency** / **AC to DC efficiency** — conversion losses,
  under *Advanced settings*.

## 8. Inverter profile

Optional — pick **None** and the integration only ever reads, and
the plan is yours to act on however you like. You can switch back to **None**
later under Configure to remove a profile. Pick a profile and you're asked
for the entities it needs; nothing is written to your hardware until you also
turn on the **Control enabled** switch afterwards.

It comes before the grid step because the next step asks whether EMHASS
should plan PV curtailment, and that only pays off if something can carry the
plan out — which is a property of the profile you pick here.

See **[Inverter control](inverter_control.md)** for what each profile can do,
and for writing your own if yours isn't listed.

## 9. Grid and schedule

![The Grid connection and schedule step](../assets/setup-grid-schedule.png)

The main view is the two limits and the time resolution. Everything else here
is under **Advanced settings**.

- **Maximum import power** / **Maximum export power** — your connection's
  limits, in W.
- **Import limit sensor** / **Export limit sensor** — leave empty unless your
  usable limit moves for a reason other than phase imbalance: load balancing,
  a dynamic main fuse, a curtailment order from the network operator. Point
  them at a sensor giving the limit in W right now and it's used instead of
  the fixed number above. A sensor can only ever lower the fixed limit, never
  raise it.
- **Phase L1 / L2 / L3 reading**, **Main fuse per phase** — for a three-phase
  house, fill these in instead of writing a limit template. The plan gets the
  worst phase's limit, and a forced battery charge is cut within seconds if a
  phase gets close to its fuse. **Fuse margin**, **Phase voltage** and
  **Phase limit look-back** have sensible defaults. **Voltage sensor** is
  optional: pick your meter's phase voltage if your phase readings are in
  watts. See
  [Dynamic grid limits](../grid_limits.md#three-phase-imbalance-the-phase-guard).
- **Capacity (demand) charge** — only for network tariffs that bill your
  highest power draw, not just your energy. Enter the price per kW and the
  plan flattens its worst import peak instead of only chasing cheap hours.
  Charged once on the peak, not per hour. 0 by default, and it works with or
  without a battery.
- **Let EMHASS optimise PV curtailment** — off by default. Turn it on and
  EMHASS may shed solar it can't use profitably, and the plan gains a
  curtailment column for an inverter profile to follow. Only worth it if
  something can act on it: without a curtailment-capable inverter profile the
  plan assumes solar was shed that in reality still goes to the grid.
  Negative sell prices are part of what it weighs: with this on, EMHASS
  decides for itself when exporting into a negative price is worse than
  shedding, and when it isn't.
- **Time resolution (minutes)** — how finely the plan is divided. Filled in
  automatically to match your price source (15 minutes for current Nord Pool
  prices, 60 for most others). Pick from the list or type any number of
  minutes; a coarser step solves faster.
- **Recalculate every** — how often the plan is re-optimised, in minutes.
- **Planning horizon** — how many hours ahead it plans (6 to 48). Longer
  horizons see more of the price forecast but solve more slowly; End SOC
  *Optimized* then plans a further day beyond it.
- **Day-ahead fallback time** — backup time for the once-a-day full
  re-plan, in case new prices haven't shown up yet.

## Changing your mind later

Most of these can be revisited any time from **Settings → Devices &
Services → EMHASS Companion → Configure**:

![The Configure menu](../assets/setup-configure-menu.png)

The menu holds **House consumption**, **Solar**, **Battery**,
**Inverter**, **Grid and schedule**, **Buy and sell prices**, **Inverter
profile**, **Outdoor temperature**, **Network tariff**, **Cost and savings**,
**EMHASS entity names** and **Advanced settings**. The first eight are the
screens above; the rest:

- **Outdoor temperature** is only worth visiting once you have a thermal load
  — see **[Thermal loads](thermal_loads.md)**.
- **Inverter profile** is the same step you saw during setup, so this is
  where you go to add a profile you skipped, or to swap one.
- **Network tariff** — time-of-day network fees and demand charges, see
  **[Network tariffs](network_tariffs.md)**.
- **Cost and savings**: how today's cost and savings are measured. See
  **[Cost and savings](../savings.md)**.
- **EMHASS entity names**: renames the plan sensors to the ids EMHASS
  publishes under, for dashboards written against a bare EMHASS install. See
  **[EMHASS entity names](../entities.md#emhass-entity-names)**.
- **Advanced settings** — the solver time limit and accepted gap, and
  **Several batteries or inverters**, which adds an **Add inverter**
  entry to the Add menu. See
  **[Several batteries or inverters](multiple_inverters.md)**.

Change the electricity prices later from **Configure → Buy and sell prices**.
It walks through the same pages as setup, with your current choices filled in.

To move EMHASS itself to a different address, use **Reconfigure** instead —
everything else you've set up is left untouched:

![The Change the EMHASS connection dialog, with EMHASS address, API token, and Remove saved token](../assets/setup-reconfigure-address.png)

## Next

Add your first load — see **[Deferrable loads](deferrable_loads.md)** or
**[Thermal loads](thermal_loads.md)**. The controls on the integration's own
device are listed under **[Hub controls](hub_controls.md)**.
