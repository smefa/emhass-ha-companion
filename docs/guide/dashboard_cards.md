# Dashboard cards

Several cards ship with the integration and add themselves to Home Assistant —
no separate install, and nothing that can end up on a different version
than the integration itself. The tank temperature, batteries and inverters, and battery reserve
cards are described below.

## Plan card

```yaml
type: custom:emhass-plan-card
```

The whole plan in one view: solar as a filled area, consumption and grid as
lines, battery charge level and both prices below it, and a row per
deferrable load showing when it's scheduled to run. A vertical line marks
*now*.

![The plan card: solar and consumption as a filled area and lines above, charge level and both prices below, and a row per deferrable load](../assets/plan-card.png)

## Horizon and briefing cards

```yaml
type: custom:emhass-horizon-card
```

```yaml
type: custom:emhass-briefing-card
```

Two alternative looks at the same plan. The horizon card stacks power, price,
charge level and loads as panels on one time axis, with a readout that follows
the pointer. The briefing card says in words what the house is doing and until
when, then lists what happens next. Both have a visual editor where each part
can be switched off; the options are listed in
[the card reference](../dashboard_cards.md#alternative-plan-and-overview-cards).

## Deferrable load card

```yaml
type: custom:emhass-deferrable-card
load: Dishwasher    # omit to show the first load
```

One load at a time: whether it should run now, its scheduled power, next
start, runtime today, a timeline of its schedule, and its enable/mode
controls.

On a [sequence load](../deferrable_loads.md#sequence-loads) the card shows a
running cycle as "Running · step 3 of 6", even through a 0 W step. *Ran
today* becomes the cycle step, then "Done" once the day's cycle has finished.
*Nominal power* shows the sequence's peak, and the run list shows one run per
cycle.

![A deferrable load card: scheduled power, next start, deadline and runtime today, over a timeline of the load's schedule](../assets/deferrable-card.png)

## Tank temperature card

```yaml
type: custom:emhass-tank-card
load: Hot water tank    # omit to show the first thermal load
history_hours: 4        # how much recorded measurement to draw before now
```

The temperature plan of one thermal load, such as a hot-water tank: the
planned temperature as a stepped line between the minimum and maximum it was
told to stay inside. A tank heated in a burst while power is cheap and then
coasting down towards its floor is the plan working. A tank that has a
temperature sensor also gets its recorded reading drawn before *now*.

## Batteries and inverters card

```yaml
type: custom:emhass-fleet-card
```

For a site with two or more batteries or inverters. It shows a summary of the
combined battery, a row per battery (level, planned power, energy charged and
discharged today, and whether its plan is sent to the battery), a row per
inverter, any warnings such as batteries working against each other, and
charts of planned level and power with one line per battery. The dashboard
adds it as a **Batteries** view when it finds per-battery entities.

Every section can be switched off in the card editor, and you can drag the
sections into the order you want. Options are in the
[technical reference](../dashboard_cards.md#batteries-and-inverters-card).
See **[Several batteries or inverters](multiple_inverters.md)**.

## Battery reserve card

```yaml
type: custom:emhass-reserve-card
```

Schedule a temporary minimum battery state of charge (EMHASS 0.19.0+
`soc_floor`), for example before a storm or planned outage. Includes one-click
presets, a target SoC slider bounded to your battery's configured limits,
start/end pickers, a live status countdown, and Clear / Replan controls.

## Adding a card

In a dashboard, **Add card → search for "EMHASS"**, or paste the YAML above
into an existing view in YAML mode. The cards find their entities
automatically, so renaming an entity later won't break them.

> If you manage your dashboards entirely in YAML rather than through the
> UI, the integration can't register itself for you — check the log after a
> restart for the exact resource line to add.
