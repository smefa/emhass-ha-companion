# Network tariffs

`tariff.py`'s buy/sell composition is the *supplier* side of a bill — a pure
function of `(spot, time)`, per kWh. A growing number of network operators
bill a second, structurally different side of the same bill: a per-kWh fee
that depends on a calendar rather than the spot market, and a **demand
(capacity) charge** on the highest power you drew in a window, over a whole
billing period. A planner that only sees per-kWh prices has no reason to avoid
a spike during that window — the energy is the same energy — and will happily
start the EV, the water heater and the heat pump in the same cheap timestep,
handing you a demand charge on top.

A **network profile** (`kind: network`) describes that second side: a
calendar, a set of time-of-day/season price bands, and a demand charge. It
stacks with an ordinary price profile rather than replacing it — a Tibber
household with a time-differentiated network fee runs both, and the buy price
EMHASS sees is `tariff(spot) + band_adder`.

Pick one under **Configure → Network tariff**, the same config-flow step every
other profile kind uses. Several ship built in:

- **Germany §14a EnWG Module 3 (manual)** — enter the low, standard and high
  grid-fee rates, then set the number of daily low/high time windows. Each
  window has its own start/end time and selected quarters. This is a manual
  template: it does not yet look up an operator or fetch tariff data.
- **Göteborg Energi** (`network/goteborg_energi`) — a high-load season and
  window (Nov–Mar, weekdays 07:00–20:00, red days excluded via the
  [Workday](https://www.home-assistant.io/integrations/workday/) integration)
  and a demand charge on the mean of the three highest hourly peaks, on three
  distinct days, inside it.
- **Amber Electric** (`network/amber_demand`) — a DNSP demand tariff as billed
  through Amber: the single highest 30-minute interval inside a daily window
  sets a per-kW charge for the whole month. Contributes no energy bands at all
  — Amber's per-kWh side is already the spot series `tariff.py` composes. The
  window and rate are entered by hand, off your plan page — Amber's own public
  API can say which interval is inside the window live, but neither the core
  `amberelectric` integration nor Amber Express passes that through, so
  there's currently nothing in Home Assistant for the profile to read it from.
  A `rest` sensor polling Amber's `/sites/{id}/prices` endpoint could expose
  `demandWindow`/`period`/`season` as attributes for a future `attributes`
  source to read, the same way `price/amber_express.yaml` already reads its
  price sensor's `forecast` attribute — but nothing wires that up today, so
  the window and rate above are entered by hand.
- **Austria** (`network/austria_demand`) — the SNE-G-V tariff from E-Control: the
  single highest 15-minute average power of the month, at any hour, sets a
  two-tier per-kW-per-month charge (first 10 kW at rate 1, only the part above
  at rate 2). It starts between January 2027 and July 2028
  depending on your network area, and the rate is entered by hand from your
  operator's sheet. It can also model the reduced SNAP (10:00–16:00,
  April–September) and WiNAP (23:00–05:00, October–March) energy windows if you
  enter your network energy price. Set the time resolution to 15 minutes while
  it is active. The flexible-draw discount is not modelled.
- **Dala Energi** (`network/dala_energi`) — two independent mean-of-top-3
  hourly peaks every month (höglast on weekday days, låglast otherwise; summer
  only equalises the rates) as a two-component demand charge, plus a flat
  transmission energy fee. Requires a Workday sensor. Set the
  time resolution to 60 minutes.
- **Flat demand charge** (`network/manual_demand_charge`) — one kr/kW charge on
  the worst import peak over the horizon. No window and no peak memory; a rough
  estimate for operators that bill the highest power at any hour.

Nothing on this page is specific to those utilities; see
[Writing a profile](profiles.md) to describe your own operator's tariff sheet
the same way.

### Germany §14a EnWG Module 3

Select **Germany §14a EnWG Module 3 (manual)** and enter the three rates in
€/kWh: Niederlasttarifstufe, Standardlasttarifstufe and Hochlasttarifstufe.
If the operator's price sheet gives ct/kWh, divide by 100 (for example,
0.95 ct/kWh is 0.0095 €/kWh).
If you previously configured this profile in ct/kWh, re-enter all three rates
in €/kWh after upgrading and before running optimization; old rates are not
converted automatically.
Then select the quarters in which your grid operator applies time-dependent
prices; this applies to the whole profile. In other quarters the
Standardlasttarifstufe is used all day. The next form is one time period: choose
Niederlasttarifstufe or Hochlasttarifstufe and its local start and end times.
Tick **Add another time period** to enter more, or **Remove this time period**
to drop a saved one. All times not covered by a period use the
Standardlasttarifstufe. Windows that cross midnight are supported; the end time
is exclusive.

To find your grid operator's tariff and time periods, enter your postal code at
[14a-atlas.de](https://www.14a-atlas.de/).

Use the same tax basis as the price forecast being optimised: if that forecast
already includes VAT, enter gross grid-fee rates; if it is net, enter net rates.
An overlapping period is resolved by the first period entered. The entered
times are applied to the price forecast's time points, so choose an
optimisation time step fine enough to represent the boundaries you need.

This profile does not identify a grid operator or automatically update its
price sheet. Verify rates and hours against the current tariff from your
operator, and update the configuration when it changes. A public operator
directory may be integrated later, but no list lookup is required for this
manual setup.

## Writing your own

Your operator is not listed? Save a YAML file as
`/config/emhass_companion/profiles/network/<name>.yaml`, reload the
integration, and it shows up in the **Network tariff** list next to the built-in
ones. Updates never touch that folder. The file copies the shape of the
built-in profiles above, so
[`goteborg_energi.yaml`](https://github.com/smefa/emhass-ha-companion/blob/main/custom_components/emhass_companion/profiles/builtin/network/goteborg_energi.yaml)
and `dala_energi.yaml` are the best starting points. The values you want to
change from the form go under `options:`, and the rest refers to them as
`{{ options.name }}`. Share a working one on the
[Discord](https://discord.gg/ugDwJwynC5) so others can reuse it.

**A day and night energy fee** (no demand charge). The first matching band
wins, so the exception comes first and the fallback last:

```yaml
name: My operator (day/night)
kind: network
version: 1
description: A higher energy fee on weekday daytime, a lower one otherwise.

detect:
  always: true

options:
  day_ore:
    name: Day fee
    description: öre/kWh, weekdays 06:00-22:00.
    default: 30.0
    selector: { number: { min: 0, max: 500, step: any, mode: box } }
  night_ore:
    name: Night fee
    description: öre/kWh at all other times.
    default: 12.0
    selector: { number: { min: 0, max: 500, step: any, mode: box } }

calendar:
  weekday:
    weekdays: [mon, tue, wed, thu, fri]

energy_bands:
  - name: day
    days: weekday
    hours: "06:00-22:00"
    buy: { adder: "{{ options.day_ore / 100 }}" }
  - name: night
    buy: { adder: "{{ options.night_ore / 100 }}" }
```

**A demand charge on the single highest hour** each month, at any time of day (leave out `window:`):

```yaml
name: My operator (monthly peak)
kind: network
version: 1
description: A per-kW charge on the highest hourly import of the month.

detect:
  always: true

options:
  kr_per_kw:
    name: Demand charge
    description: kr/kW/month, as on your invoice.
    default: 60.0
    selector: { number: { min: 0, max: 2000, step: any, mode: box } }

demand_charge:
  rate_per_kw: "{{ options.kr_per_kw }}"
  rate_basis: month
  measure:
    interval: 60min
    aggregate: max
  period: month
```

Check the sheet rate against your invoice, and use `aggregate: mean_top_n` with
`n:` if your operator averages several peaks, as Göteborg Energi does. A file
that does not load is reported as a repair issue naming the file and the key
at fault, and the other profiles keep working. The general rules for profile
files are in [Writing a profile](profiles.md).

## Energy bands

`energy_bands:` is a list of windows — a season (`months:`), a day-type
(`days:`, referencing a named `calendar:` entry), an hour range (`hours:`,
which may wrap midnight) — each carrying a `buy`/`sell` `multiplier`/`adder`.
First match wins, so the list reads like the tariff sheet does: exceptions
first, the unconditional fallback band last.

After the price profile composes `(buy, sell)`, the first matching band's
adder/multiplier is applied to every point — same series in, same series out.
Matching runs against **local** wall-clock time: "07:00–20:00" means your own
clock, not UTC, and the boundary correctly follows daylight saving in both
directions.

A day-type reference (`days: business_day`) resolves against Home Assistant's
[Workday](https://www.home-assistant.io/integrations/workday/) integration,
configured for your own country, subdivision and extra dates — this
integration ships no holiday calendar of its own. Every distinct local date in
the horizon is resolved once per run and cached for the lifetime of the
process (a public holiday calendar doesn't change once the year has passed).
If the Workday entity is unavailable or unconfigured, every day is treated as
a business day — the safe direction, since it over-prices a high-load band
rather than under-pricing it.

The **Network tariff band** sensor reports which band is in force right now,
with the adder, the next change, and the next band's name in its attributes.

## The demand charge

Two things make a sheet's demand-charge rate unsafe to send to EMHASS as-is.

**The rate needs converting.** EMHASS charges `rate × peak_import` **once per
optimisation** as `capacity_cost_per_kw`, so the number sent has to be the
*marginal cost, this horizon, of raising the billing period's measured peak by
one kW* — a different number for each tariff shape:

| Tariff | Sheet rate | Aggregation | Effective rate |
|---|---|---|---|
| Göteborg | 135 kr/kW/month | mean of top 3, distinct days | `135 / 3` = 45 kr/kW |
| Amber | $0.30/kW/day | single monthly max | `0.30 × days_in_month` ≈ $9/kW |

Sending Göteborg's undivided 135 would over-price today's peak threefold: a
new peak only displaces the current third-highest, so the bill only moves by a
third of the difference. Sending Amber's raw per-day figure would understate
the marginal cost by a factor of ~30: a new monthly max is charged for every
remaining day of the month. `rate_basis` (`month` or `day`) plus
`measure.aggregate`/`n` in the profile is what lets the integration compute
this instead of asking you to. The **Demand charge rate** diagnostic sensor
publishes the effective figure, with the sheet rate and the arithmetic in its
attributes — the answer to "why is the plan avoiding 17:00 so hard" is one
click away.

**The charge needs memory.** Sent alone, `capacity_cost_per_kw` prices the
peak import across the *entire* horizon with no memory of what has already
been incurred this billing period — so a run on the 20th of the month still
spends battery and defers loads to hold today under a level that was already
exceeded on the 3rd, buying nothing. A `peaks.py` tracker (shaped like
`metering.py`'s savings tracker: a `Store`, restore-on-restart, monthly
rollover at local midnight) maintains the billing period's qualifying
intervals and derives:

- **The billed aggregate** — `max` for a single-peak tariff (Amber), or the
  mean of the top *n* across distinct days for Göteborg's shape.
- **The floor** to send as `current_period_peak` — the level at which shaving
  starts to pay. For `mean_top_n`, that is `max(third_highest_across_days,
  today's_own_existing_peak)`: if today already holds one of the top three, a
  bigger peak today doesn't add a fourth entry, it replaces today's own, so
  fighting to stay under the (now superseded) third-highest would buy
  nothing.

The **Billing period peak** sensor reports the current aggregate, with every
contributing interval and days remaining in its attributes. The **Peak
headroom** sensor reports how much more can be drawn right now before a new
peak raises the bill — read off the plan's current grid-power row, so it lags
a real load spike by up to one MPC interval, but it's the one built for your
own automations to subscribe to (hold an EV charger back when the forecast
turns out wrong).

### Version gating

Both `current_period_peak` and the window that restricts the charge to its
own hours are runtime parameters EMHASS documents as MPC-only. The table
covers both supported backends (0.18.9 and newer) and legacy behavior for
existing entries that still point to older backends.

| Backend | What happens |
|---|---|
| **< 0.18.0** | Energy bands only; the demand-charge section of the config flow is shown disabled |
| **0.18.0** | Priced peak **only if the window is unrestricted** (all day, every day). A real window (Göteborg's, Amber's) has no `capacity_charge_window` to restrict it on this release, so pricing it unwindowed would over-shave every hour outside the window — instead, it falls back to the hard cap below |
| **0.18.1** | Windowed priced peak on MPC (`capacity_cost_per_kw` + `capacity_charge_window` + `current_period_peak`), the capped array on day-ahead. The floor and peak are still read at the optimizer's own timestep, not the tariff's measurement interval, which biases toward over-shaving on any tariff with a 60-minute (or longer) interval and a shorter EMHASS timestep |
| **0.18.2** | Same as 0.18.1, plus the peak is priced on the tariff's own measurement interval (`capacity_charge_interval_timesteps` + `capacity_charge_current_interval_history`) rather than the optimizer timestep, closing the 0.18.1 over-shaving gap |
| **0.18.3+** | Multi-component demand charges: `capacity_cost_per_kw` may be a list of independent rates (peak + shoulder, winter peak + all-year peak). Mean-of-top-3 stays one component at `rate / n`, never K=3. Below 0.18.3 a K>1 profile falls back to the hard-cap union of every component window |

The window mask (`capacity_charge_window`) landed on EMHASS's `master` branch
in August 2026 and reached a release in **0.18.1** (PR #1066) — on that
version or newer, a real window like Göteborg's prices cleanly, masked, and
the hard cap below is inert for it. On 0.18.0 the profile still runs the
middle row: the hard cap protects the window, and **Peak target** is what to
adjust. `capacity_cost_per_kw` is also forced to `0` on **day-ahead** runs
regardless of backend — both gating parameters only mean anything to
`naive-mpc-optim`, so a day-ahead run prices no peak at all and shapes the day
purely through the cap below; the MPC runs that follow correct it.

### Flat demand charge (manual)

The built-in **Flat demand charge (manual)** option takes a single kr/kW and
sends it as `capacity_cost_per_kw` on every run, day-ahead and MPC, priced
across the whole planning horizon. It has no window and no peak memory, so it
suits a rough estimate or an operator that bills the highest power at any
hour. If yours bills inside a window, use a real tariff template such as
Göteborg Energi. It replaces the old grid-step capacity charge, which
existing entries are migrated onto.

## The windowed hard cap

The **v0.18.0 fallback**, and the mechanism behind an explicit
`capacity_limit:` block (a subscribed capacity tier you're contractually
inside, independent of whether it's priced): `maximum_power_from_grid` sent as
a **per-timestep list** rather than a scalar — see
[Dynamic grid limits](grid_limits.md) for how it composes with the ordinary
scalar import limit. Every timestep inside the relevant window is capped at
`subscribed_kw − headroom_kw` (an explicit `capacity_limit`) or at the **Peak
target** number (the demand-window fallback); every timestep outside it keeps
the plain scalar.

**Peak target** (`number.*_peak_target`) is the ceiling enforced whenever the
demand charge is configured but cannot currently be priced — on 0.18.1+ that
is only ever a backend-version mismatch (the add-on reports older than it was
set up against) rather than the everyday case a real window used to be on
0.18.0. It's seeded from the tracker's current period aggregate the first time
it's added — hold what you've already paid for — and is yours to adjust. It's
a worse answer than the priced peak, and stays inert once the window mask
prices it instead. `capacity_limit:` itself is unaffected by any of this — a
subscribed tier is a hard ceiling by nature, not a fallback for anything.

A cap below a timestep's own forecast load would make the whole run
infeasible — EMHASS answers infeasible for the entire problem, not for that
timestep — so each element is floored at its own forecast load, and a run
warning names any timestep that had to be raised above its target.

## Entities

| Entity | Type | Notes |
|---|---|---|
| `sensor.*_network_tariff_status` | sensor, diagnostic | Always created. `not_configured` / `profile_error` / `peak_tracking_off` (demand charge but no grid-import meter, so no tracker; also raises the `peak_tracking_off` repair) / `demand_charge_not_priced` (from `demand_charge_pricing`) / `active` |
| `sensor.*_network_tariff_band` | sensor | Current band name; `adder`, `multiplier`, `next_change`, `next_band` attributes |
| `sensor.*_demand_charge_rate` | sensor, diagnostic | The effective `capacity_cost_per_kw`; `sheet_rate`, `rate_basis`, `aggregate`, `active`, `reason` attributes |
| `sensor.*_period_peak` | sensor (kW) | The billed aggregate so far this period; `period`, `days_remaining`, `floor_kw`, `contributing_intervals` attributes |
| `sensor.*_peak_headroom` | sensor (kW) | Current aggregate minus current draw |
| `number.*_peak_target` | number (kW) | The 0.18.0 fallback ceiling; also usable as a manual override |

The band and rate sensors exist whenever a network profile is selected; the
peak, headroom and peak-target entities exist only once that profile defines
a `demand_charge`.

## What this does not do

**None of this is real-time.** The optimiser plans against a load forecast
and re-plans every MPC interval; a kettle, an oven and a car on the same
half-hour will blow a demand window the plan believed was safe, and nothing
here stops it — the same boundary [Dynamic grid limits](grid_limits.md#smoothing)
draws for fuses: *anything that must be enforced in real time belongs in a
load-balancing device, not in a planner.* The plan avoids **scheduling**
peaks; the peak-headroom sensor lets your own automations react to
unscheduled ones. Neither is a guarantee.

**Savings don't credit it yet.** See
[Cost and savings, "What is deliberately not measured"](savings.md#what-is-deliberately-not-measured).

**End SOC doesn't know about it.** The [End SOC](end_soc.md) heuristic
values a stored kWh by what it displaces after the horizon; it doesn't reason
about a demand window opening past the horizon's end, so it can hand that
window an empty battery.

**Surplus and on-demand loads don't see it either.** Both push power into
windows the optimiser chose for price reasons; once a demand charge is active
those choices carry a second cost neither load type accounts for.

**Two deferrable loads that used to share a cheap hour may separate on their
own** once a demand charge is active — peak shaving and load spreading are the
same lever. That's the feature working, not a regression, but it will look
like one if you don't know it's on.
