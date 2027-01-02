# Dashboard cards

The dashboard cards ship with the integration and register themselves automatically (no separate Marketplace install, and no way for cards and integration to drift to different versions). Additional compact status, overview, health and tariff cards are documented in [Additional dashboard cards](../lab_cards.md).

## Plan card

```yaml
type: custom:emhass-plan-card
```

The whole plan in one view: solar as a filled area, consumption and grid as lines, battery charge level and both prices below, and a row per deferrable load showing when it is scheduled to run. A vertical line marks *now*.

![The plan card: solar and consumption as a filled area and lines above, charge level and both prices below, and a row per deferrable load](../assets/plan-card.png)

## Horizon and briefing cards

Two alternative views of the same plan, both drawn as inline SVG with no charting library and following your Home Assistant light/dark theme. Both have a visual editor where every section can be switched off.

### Horizon card

```yaml
type: custom:emhass-horizon-card
history_hours: 3
horizon_hours: 24      # 0 or omitted = the whole plan
show_totals: false
```

Stacks panels on one time axis: power sources (solar, battery, grid) above zero and sinks (charging, export) below with house consumption as a line; buy price as a stepped line with cheapest and dearest labels; charge level; and a rail per deferrable load showing end times and deadlines. Moving the pointer shows a readout across all panels, and the past side is shaded.

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Energy plan` | Card heading |
| `show_readout`, `show_power`, `show_price`, `show_soc`, `show_loads`, `show_totals` | `true` | Switch a whole part off |
| `show_solar`, `show_battery`, `show_grid`, `show_house`, `show_sell`, `show_extremes` | `true` | Switch one series, or price labels, off |
| `history_hours` | `4` | How far back the window reaches; `0` starts at now |
| `horizon_hours` | `0` | How far ahead it reaches; `0` is the whole plan |
| `solar_entity`, `house_entity`, `grid_entity`, `battery_entity` | Companion's sensors | Measured power for the shaded past |
| `invert_battery` | `false` | Set `true` if `battery_entity` is positive while charging |
| `power_scale` | `auto` | `linear`, `compressed` (square-root axis), or `auto` (compresses only when a peak dwarfs the rest) |
| `price_scale` | `fit` | `fit` starts near the lowest buy price, `both` fits buy and export together, `zero` starts at zero |

The price colour can be themed with `--emh-studio-price`, alongside `--emh-studio-solar`, `--emh-studio-battery` and `--emh-studio-grid`.

### Briefing card

```yaml
type: custom:emhass-briefing-card
figure_4: price
agenda_items: 4
show_footer: false
```

A headline saying what the house is doing and until when, four live figures, thin lanes for price, solar, battery and loads on one axis, an agenda of what happens next (load starts, battery turns, cheapest and dearest prices, spare-solar window), and the money summary.

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Energy briefing` | Small heading |
| `show_headline`, `show_gauge`, `show_figures`, `show_price`, `show_solar`, `show_battery`, `show_loads`, `show_agenda`, `show_footer` | `true` | Switch a part off |
| `figure_1` to `figure_4` | `solar`, `house`, `battery`, `grid` | Any of: `solar`, `house`, `battery`, `grid`, `soc`, `price`, `sell_price`, `solar_ahead`, `surplus`, `balance`, `savings`, `cost_today`, `saved_today`, `loads`, or `none` |
| `history_hours` | `2` | How far back the lanes reach |
| `horizon_hours` | `0` | How far ahead the lanes and agenda reach; `0` is the whole plan |
| `agenda_items` | `6` | Maximum number of lines in the agenda |
| `solar_entity`, `battery_entity`, `invert_battery` | Companion's sensors | Measured power for the live figures and the solar lane's past |

## Economy card

```yaml
type: custom:emhass-economy-card
```

Today's energy balance and savings, the split between solar and battery savings, optional battery throughput and self-sufficiency details (per-battery rows appear when at least two metered batteries are present), a 24-hour forecast, totals, and a monthly trend (reading Home Assistant Recorder long-term statistics) in one card. Includes a visual editor to toggle each section. See [Cost and savings](../settings/cost_and_savings.md) for the meters that feed the daily figures.

| Option | Default | Does |
| --- | --- | --- |
| `show_tiles` | `true` | Today's balance, savings, solar and battery tiles |
| `show_breakdown` | `true` | Solar vs battery share breakdown |
| `show_battery_detail` | `true` | Average charge/discharge prices, round-trip loss and self-sufficiency |
| `show_checking` | `false` | Audit check for unpriced kWh and balance residual (off by default) |
| `show_forecast` | `true` | Next 24 hours cost and savings forecast |
| `show_totals` | `true` | Running totals |
| `show_trend` | `true` | Monthly cost and savings trend chart |

## Deferrable load card

```yaml
type: custom:emhass-deferrable-card
load: Dishwasher    # omit to show the first load
```

One deferrable load at a time: whether it should run now, its scheduled power, next start, runtime today, a timeline of its schedule, and the day-to-day controls (**Run now**, and on an on-demand or surplus load **Requested** with its deadline or energy cap).

**Enabled** is deliberately not on the card. Turning it off removes the load from the optimisation completely, which is a setup decision rather than a daily toggle. The header still reads "Disabled" while it is off, and the switch lives on the load's own device page.

On a [sequence load](../deferrable_loads.md#sequence-loads) the card shows a running cycle as "Running · step 3 of 6", even through a 0 W step. *Ran today* becomes the cycle step, then "Done" once the day's cycle finishes. *Nominal power* shows the sequence's peak, and the run list shows one run per cycle.

![A deferrable load card: scheduled power, next start, deadline and runtime today, over a timeline of the load's schedule](../assets/deferrable-card.png)

## Tank temperature card

```yaml
type: custom:emhass-tank-card
load: Hot water tank    # omit to show the first thermal load
history_hours: 4        # how much recorded measurement to draw before now
```

The temperature plan of one thermal load, such as a hot-water tank: the planned temperature as a stepped line between the minimum and maximum it must stay inside. A tank heated in a burst while power is cheap and coasting down toward its floor is the plan working. When a temperature sensor is configured, its recorded reading is drawn before *now*.

## Batteries and inverters card

```yaml
type: custom:emhass-fleet-card
```

Status and plan graphs for a site with two or more batteries or inverters. While the other cards treat batteries as one combined battery, this card shows a combined summary, one row per battery (level, planned power, energy charged and discharged today, and whether commands are sent), one row per inverter, warnings such as opposing battery flow, and charts with one line per battery. It shows a short notice on a single-battery site. The dashboard strategy adds it as a **Batteries** view when per-battery entities exist. See [Several batteries or inverters](../settings/multiple_inverters.md).

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Batteries and inverters` | Card heading |
| `show_summary` | `true` | Combined battery power, charge level and inverter output |
| `show_batteries` | `true` | One row per battery |
| `show_inverters` | `true` | One row per inverter |
| `show_soc_chart` | `true` | Planned charge level of every battery |
| `show_power_chart` | `true` | Planned charge and discharge of every battery |
| `show_inverter_chart` | `false` | Planned AC output of every inverter |
| `show_warnings` | `true` | Batteries working against each other, and other plan warnings |
| `order` | all sections | List of the `show_*` keys above in display order; the editor supports drag-to-reorder |

## Battery reserve card

```yaml
type: custom:emhass-reserve-card
```

Schedule a temporary minimum battery state of charge (EMHASS 0.19.0+ `soc_floor`), for example before a storm or planned outage. Includes one-click presets (*Storm prep*, *Tonight*, *Hold now*), a target SoC slider bounded to your configured battery limits, start/end pickers, a live status banner with countdown, and **Clear** / **Replan now** buttons.

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Battery reserve` | Card heading |
| `entity` | auto-detected (`sensor.*_battery_reserve`) | Override the battery reserve sensor entity |

## Adding a card

In a dashboard, choose **Add card** and search for **EMHASS**, or paste the YAML above into a view. Cards discover their default entities through the entity registry, so renaming an entity keeps automatic lookups working. If you set explicit entity overrides (for example `entity` on the Reserve card, or `solar_entity`, `house_entity`, `grid_entity` or `battery_entity` on Horizon/Briefing), those use the configured entity ID verbatim and must be updated if you rename them.

> If you manage Lovelace resources entirely in YAML rather than through the UI, the integration cannot register the modules automatically. Check the Home Assistant log after a restart for the exact resource lines to add.
