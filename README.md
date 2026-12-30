# EMHASS Companion - The easier way

**[EMHASS](https://github.com/davidusb-geek/emhass) is a powerful energy optimiser. Setting it up can be a nightmare.**

**This integration makes it easy and helps you start using "AI\*" for your home solar and battery i minutes.** 


EMHASS automatically analyzes your solar forecasts, household usage patterns, and dynamic grid pricing to schedule your batteries and heavy appliances for maximum financial savings.

🎬 **[Watch the Complete Beginner Installation Guide (YouTube)](https://youtu.be/wtoHoIQpen8)**
📖 **[Full documentation](https://smefa.github.io/emhass-ha-companion/)**
💬 **[Join the Discord](https://discord.gg/wvavNscm8)** for questions and feedback

\* (Not really AI but thats what everyone calls it. Rather MILP / MPC)
> The docs site has a plain, screen-by-screen [User Guide](https://smefa.github.io/emhass-ha-companion/guide/) alongside the technical reference below.

---

## Video: Complete Beginner Installation Guide

> [!TIP]
> **New to EMHASS Companion? Watch the step-by-step video walkthrough first.**
>
> [![EMHASS Companion: Complete Beginner Installation Guide](docs/assets/video-installation-guide.png)](https://youtu.be/wtoHoIQpen8)
>
> **[▶ Watch on YouTube: Complete Beginner Installation Guide](https://youtu.be/wtoHoIQpen8)**
>
> Walks through installing EMHASS and EMHASS Companion, connecting electricity prices, solar forecast, house load, battery and inverter, exploring the dashboard cards, and setting up your first deferrable load.

---

![Plan graph](docs/assets/graph.png)

## Installation

1. Install and start EMHASS (the add-on, or a container).

<!-- ha-marketplace:exclude-start -->

2. Add this repository to the Marketplace, then install **EMHASS Companion**. Either select the button below, or go to **Settings → Marketplace**, select **Add from link**, and enter `https://github.com/smefa/emhass-ha-companion`. (Home Assistant 2026.10 and older: add this repository to HACS as a custom repository, category Integration, and install from there.)

   <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=smefa&repository=emhass-ha-companion&category=integration" target="_blank">
     <img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open your Home Assistant instance and open a repository inside the Home Assistant Marketplace.">
   </a>

<!-- ha-marketplace:exclude-end -->

3. Restart Home Assistant.
4. **Settings → Devices & Services → Add Integration → EMHASS Companion**.

The add-on's address is filled in automatically if it is running.

## How it works

Home Assistant owns all state. EMHASS is treated as a **stateless calculator**: every run is sent its inputs and the Companion's settings through the API. EMHASS still keeps its own connection settings, a saved baseline configuration and any trained load-forecast model (see [Settings ownership](docs/settings_ownership.md)).

```
                 Home Assistant                        EMHASS
  ┌──────────────────────────────────────────┐         ┌──────────────────┐
  │ prices  ← your price integration         │         │                  │
  │ solar   ← your forecast integration      │──────▶  │   optimiser      │
  │ load    ← your power sensor              │ inputs  │                  │
  │ battery ← your inverter integration      │ +       │                  │
  │                                          │settings │                  │
  │ plan sensors, deferrable schedules       │◀──────  │  /api/v1/plan    │
  └──────────────────────────────────────────┘  plan   └──────────────────┘
```

Three consequences worth knowing:

**Your existing integrations are the data sources.** This integration ships no API clients. Prices come from existing price integrations, solar from Solcast or Forecast.Solar, hardware from whatever inverter integration you already run. See [Data sources](docs/data_sources.md).

**Configuration cannot drift.** The integration talks to EMHASS only through its HTTP API. Every optimisation request carries the static settings the integration owns, plus the live inputs, as runtime parameters, so what EMHASS has saved does not decide how a run behaves. Setup and reload no longer write any of your settings to EMHASS. (A consequence: EMHASS's own web UI can show values that differ from what the integration sends. The **Write settings to EMHASS** action saves them there on request; see [Settings ownership](docs/settings_ownership.md).)

**It ships unable to touch your hardware.** `switch.emhass_control_enabled` starts **off**. The integration computes and records what it *would* do so you can compare its judgement against your existing setup before handing anything over. See [Handing over control](docs/handing_over_control.md).

## Requirements

- Home Assistant 2026.7 or newer. Home Assistant 2026.12 or newer adds the Forecast.Solar solar source.
- **EMHASS 0.18.9 or newer** — Companion reads the optimisation plan through the JSON API. Battery reserve, heat pump maximum thermal power and heating curves require EMHASS 0.19.0 or newer. If you reach EMHASS through a custom domain or reverse proxy, add that name to the add-on option `emhass_allowed_hosts` (EMHASS 0.20+ refuses unknown server names with a 403).

Nothing else is required. No battery, no solar, no dynamic tariff and no supported inverter are each valid configurations.


## Setup

The config flow asks a few questions at a time, and only ever offers data sources you actually have installed: connect to EMHASS, electricity prices, buy/sell composition, solar forecast, house consumption, battery, and how often to recalculate.

If you have set up the Energy dashboard, its meters are suggested for you: the grid, solar and battery energy meters, and, when it has exactly one battery, the battery's charge level and power sensors and its capacity. Battery meters split per direction (Home Assistant 2026.12) are suggested where one sensor covers the whole direction. You can change any suggestion.

See **[docs/setup.md](docs/setup.md)** for the full flow, composing real tariffs from raw spot prices, and how the optimisation time step and schedule are chosen.

## Deferrable and thermal loads

A **deferrable load** is anything whose *timing* the optimiser may choose — a dishwasher, a car charger, a pool pump. Tell it the load needs three hours before morning and it decides which three. A **thermal load** is a variant whose *temperature* is controlled instead — a heat pump, direct electric heating — kept inside a comfort band you set rather than a fixed run time. A heat pump can also be set up as **Room, advanced heat pump**, described by the house and supply temperature, so EMHASS works out its efficiency and heat demand from the outdoor forecast. Each is added under **Settings → Devices & Services → EMHASS Companion**, becomes its own device, and exposes a `binary_sensor.<load>_should_run` to automate against.

See **[docs/deferrable_loads.md](docs/deferrable_loads.md)** and **[docs/thermal_loads.md](docs/thermal_loads.md)** for the entities, on-demand (event-triggered) loads, and calibration advice. There's also **[docs/surplus_loads.md](docs/surplus_loads.md)** for loads that only ever run on spare solar. It now supports deferrable loads without battery usage.

## Several batteries or inverters

Sites with more than one battery or inverter can plan them together, see each battery's plan on a dedicated card, and optionally control them, all behind separate off-by-default switches. Turn it on under **Configure → Advanced settings**. See **[docs/multiple_inverters.md](docs/multiple_inverters.md)**.

## Dashboard cards

Dashboard cards ship with the integration and register themselves automatically — a plan overview and a per-load view, both following your Home Assistant theme. See **[docs/dashboard_cards.md](docs/dashboard_cards.md)**.

## Entities

See **[docs/entities.md](docs/entities.md)** for the full list of sensors, switches and controls the integration creates.


## Data sources

Every source is a **YAML profile** — so adding support for another integration means writing one file, no release required.

| Kind | Profiles |
|---|---|
| Price | Nord Pool (core), Nord Pool (Marketplace), ENTSO-E, Amber, Tibber, Swiss Electricity Price (ElCom), Fixed price, Any entity attribute |
| Solar | Solcast, Forecast.Solar (HA 2026.12+), EMHASS built-in (Open-Meteo), Any entity attribute, No solar |
| Load | House load sensor, Any entity attribute, Typical household (no sensor needed) |
| Inverter | Deye, Ferroamp, Growatt, Sungrow, Sigenergy, Solax, Solis, Generic |
| Tariffs | Germany §14a Module 3 (manual), Amber Electric, Austria (demand), Dala Energi, Göteborg Energi |


See **[docs/data_sources.md](docs/data_sources.md)** for more detail, and **[docs/profiles.md](docs/profiles.md)** to write or contribute your own profile.

## Troubleshooting

See **[docs/troubleshooting.md](docs/troubleshooting.md)** — testing a data source in isolation, diagnosing a wrong-looking plan, and resolving an infeasible optimisation.

<!-- ha-marketplace:exclude-start -->

## Contributing

Development setup, native Ubuntu/T3 commands, tests and translations are in
[CONTRIBUTING.md](CONTRIBUTING.md). Local tests need no Docker or live Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Licence

Copyright (C) 2026 Tomas Smedberg.

Licensed under the GNU Affero General Public License, version 3 or later
([LICENSE](LICENSE)). It comes with no warranty. If you run a modified version
as a network service, the AGPL requires you to offer that service's users the
modified source.

<!-- ha-marketplace:exclude-start -->

Commits published before this change were made available under the MIT licence
and stay available under it. The AGPL applies from this commit onwards.

<!-- ha-marketplace:exclude-end -->

Not affiliated with the EMHASS project, which is licensed separately. This
integration talks to EMHASS over HTTP and includes none of its code.
