# Dashboard cards

The dashboard cards ship with the integration and register themselves as
separate per-family Lovelace resources (no separate Marketplace install, and no
way for the cards and the integration to drift to different versions). Additional
shipped cards for household overview, inverter status, optimiser health,
network tariffs and compact deferrable loads are documented in
[Additional dashboard cards](lab_cards.md).

**`custom:emhass-plan-card`** — the whole plan in one view: solar as a filled
area, consumption and grid as lines, battery charge level and both prices
below, and a row per deferrable load showing when it is scheduled to run. A
vertical marker shows *now*.

![The plan card: solar and consumption as a filled area and lines above, charge level and both prices below, and a row per deferrable load](assets/plan-card.png)

```yaml
type: custom:emhass-plan-card
```

**`custom:emhass-deferrable-card`** — one deferrable load: whether it should
run now, its scheduled power, next start, runtime today, a timeline of its
schedule, and the day-to-day controls — **Run now**, and on an on-demand or
surplus load **Requested** with its deadline or energy cap.

**Enabled** is deliberately not on the card. Turning it off takes the load out
of the optimisation entirely, which is a setup decision rather than a daily
one, and a switch that far-reaching does not belong under a thumb on a card
that gets tapped every day. The header still reads "Disabled" while it is off,
and the switch is on the load's own device page.

On a [sequence load](deferrable_loads.md#sequence-loads) the card shows a
running cycle as "Running · step 3 of 6", even through a 0 W step. *Ran
today* becomes the cycle step, then "Done" once the day's cycle has finished.
*Nominal power* shows the sequence's peak, and the run list shows one run per
cycle.

![A deferrable load card: scheduled power, next start, deadline and runtime today, over a timeline of the load's schedule](assets/deferrable-card.png)

```yaml
type: custom:emhass-deferrable-card
load: Dishwasher    # omit to show the first load
```

Both find their entities through the entity registry rather than by guessing
entity ids, so renaming an entity does not empty the card. Neither takes any
configuration beyond the above.

## Alternative plan and overview cards

Two more cards draw the same sensors a different way. They sit beside the plan
and overview cards rather than replacing them, and both have a visual editor
where every part can be switched off.

**`custom:emhass-horizon-card`** — the plan as stacked panels on one time axis:
where the power comes from (solar, battery, grid) above zero and where it goes
(charging, export) below it with the house consumption as a line; the buy
price as a stepped line with the cheapest and dearest named; the charge level;
and a rail per deferrable load with the time each run ends and, where the load
has one, its deadline. Move the pointer over it and the readout row shows
every value at that moment; the past side is shaded.

```yaml
type: custom:emhass-horizon-card
history_hours: 3
horizon_hours: 24      # 0 or omitted = the whole plan
show_totals: false
```

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Energy plan` | the card heading |
| `show_readout`, `show_power`, `show_price`, `show_soc`, `show_loads`, `show_totals` | `true` | switch a whole part off |
| `show_solar`, `show_battery`, `show_grid`, `show_house`, `show_sell`, `show_extremes` | `true` | switch one series, or the price labels, off |
| `history_hours` | `4` | how far back the window reaches; `0` starts at now |
| `horizon_hours` | `0` | how far ahead it reaches; `0` is the whole plan |
| `solar_entity`, `house_entity`, `grid_entity`, `battery_entity` | the Companion's sensors | measured power for the shaded past |
| `invert_battery` | `false` | for a `battery_entity` that is positive while charging |
| `power_scale` | `auto` | `linear`, `compressed` (a square-root axis that gives short peaks less height and the ordinary hours more), or `auto`, which compresses only when a peak dwarfs the rest. The caption says when the axis is compressed |
| `price_scale` | `fit` | `fit` starts the axis near the lowest buy price so small differences show; an export price far below it is then left to the readout. `both` fits buy and export together, `zero` starts at zero |

The price colour can be changed from a theme with `--emh-studio-price`, like
`--emh-studio-solar`, `--emh-studio-battery` and `--emh-studio-grid`.

**`custom:emhass-briefing-card`** — the plan to be read rather than studied: a
headline saying what the house is doing and until when, four live figures,
price / solar / battery / loads as thin lanes on one axis, an agenda of what
happens next (load starts, battery turns, the cheapest and dearest price, the
spare-solar window), and the money.

```yaml
type: custom:emhass-briefing-card
figure_4: price
agenda_items: 4
show_footer: false
```

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Energy briefing` | the small heading |
| `show_headline`, `show_gauge`, `show_figures`, `show_price`, `show_solar`, `show_battery`, `show_loads`, `show_agenda`, `show_footer` | `true` | switch a part off |
| `figure_1` … `figure_4` | `solar`, `house`, `battery`, `grid` | what each figure shows: also `soc`, `price`, `sell_price`, `solar_ahead`, `surplus`, `balance`, `savings`, `cost_today`, `saved_today`, `loads`, or `none` |
| `history_hours` | `2` | how far back the lanes reach |
| `horizon_hours` | `0` | how far ahead the lanes and the agenda reach; `0` is the whole plan |
| `agenda_items` | `6` | the most lines the agenda shows |
| `solar_entity`, `battery_entity`, `invert_battery` | the Companion's sensors | measured power for the live figures and the solar lane's past |

They are drawn as inline SVG with no charting library and no build step, and
they use Home Assistant's energy-dashboard CSS variables, so they follow your
theme in both light and dark mode.

## Batteries and inverters card

**`custom:emhass-fleet-card`** — status and plan graphs for a site with two or
more batteries or inverters. The other cards show the batteries as one
combined battery; this one opens it up: each battery's level, planned power,
energy charged and discharged today and whether its plan is sent to the
battery, each inverter's planned output, and one chart line per battery. It
shows a short notice on a single-battery site. The dashboard strategy adds it
as a **Batteries** view when it finds per-battery entities.

```yaml
type: custom:emhass-fleet-card
```

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Batteries and inverters` | the card heading |
| `show_summary` | `true` | combined battery power, charge level and inverter output |
| `show_batteries` | `true` | one row per battery |
| `show_inverters` | `true` | one row per inverter |
| `show_soc_chart` | `true` | planned charge level of every battery |
| `show_power_chart` | `true` | planned charge and discharge of every battery |
| `show_inverter_chart` | `false` | planned AC output of every inverter |
| `show_warnings` | `true` | batteries working against each other, and other plan warnings |
| `order` | all sections | list of the `show_*` keys above, in the order the sections appear; the editor lets you drag to reorder |

## Battery reserve card

**`custom:emhass-reserve-card`** — schedule a temporary minimum battery SoC
(EMHASS 0.19.0+ `soc_floor`), for example to hold a high charge ahead of a
storm or planned outage. Includes one-click presets (*Storm prep*, *Tonight*,
*Hold now*), a target SoC slider bounded to your configured battery limits,
start/end pickers, a live status banner with countdown, and **Clear** /
**Replan now** buttons.

```yaml
type: custom:emhass-reserve-card
```

| Option | Default | Does |
| --- | --- | --- |
| `title` | `Battery reserve` | the card heading |
| `entity` | auto-detected (`sensor.*_battery_reserve`) | override the battery reserve sensor entity |

> If you manage Lovelace resources in YAML rather than through the UI, the
> integration cannot register the modules for you. It logs the exact snippets to
> add at startup; look for them in the log after a restart.
