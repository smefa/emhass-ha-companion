# EMHASS Companion

A Home Assistant integration that makes [EMHASS](https://github.com/davidusb-geek/emhass) usable without writing YAML.

EMHASS is an excellent energy optimiser with a difficult front door. Using it today means hand-building the same pile everyone else builds: `input_number` helpers in package files, `rest_command` entries with sprawling Jinja2 payloads, and a fleet of automations to schedule runs and act on results.

This integration answers that. Install the EMHASS add-on, install this, answer a short config flow, and get a working optimised home.

!!! tip "New here?"
    The **[User Guide](guide/index.md)** is a plain, screen-by-screen
    walkthrough — what each button and field does, nothing more. The rest of
    this site is the **technical reference**: the reasoning behind each
    setting, and how the integration works internally.

!!! note "Status: early"
    Plan retrieval, scheduling, deferrable loads, dashboard cards and battery control are implemented. Control ships **off** — see [Handing over control](handing_over_control.md).

## How it works

Home Assistant owns all state. EMHASS is treated as a **stateless calculator**: every run is sent its inputs and the Companion's settings through the API. EMHASS still keeps its own connection settings, a saved baseline configuration and any trained load-forecast model (see [Settings ownership](settings_ownership.md)).

```
                 Home Assistant                        EMHASS
  ┌────────────────────────────────────────┐        ┌──────────────────┐
  │ prices  ← your price integration       │        │                  │
  │ solar   ← your forecast integration    │──────▶ │   optimiser      │
  │ load    ← your power sensor            │ inputs │                  │
  │ battery ← your inverter integration    │ +      │                  │
  │                                        │settings│                  │
  │ plan sensors, deferrable schedules     │◀────── │  /api/v1/plan    │
  └────────────────────────────────────────┘  plan  └──────────────────┘
```

Three consequences worth knowing:

**Your existing integrations are the data sources.** This integration ships no API clients. Prices come from your Nord Pool / ENTSO-E / Tibber integration, solar from Solcast or Forecast.Solar, hardware from whatever inverter integration you already run. Reading Solcast's cached forecast attribute costs **zero** API calls, so re-optimising every few minutes never touches your daily quota. See [Data sources](data_sources.md).

**Configuration cannot drift.** The integration talks to EMHASS only through its HTTP API. Every optimisation request carries the static settings the integration owns, plus the live inputs, as runtime parameters, so what EMHASS has saved does not decide how a run behaves. Setup and reload no longer write any of your settings to EMHASS. (A consequence: EMHASS's own web UI can show values that differ from what the integration sends. The *Last request to EMHASS* diagnostic sensor is the authoritative record, and the **Write settings to EMHASS** action saves the static values there on request; see [Settings ownership](settings_ownership.md) and [Hub controls](guide/hub_controls.md#write-settings-to-emhass).)

**It ships unable to touch your hardware.** `switch.emhass_control_enabled` starts **off**. You almost certainly arrive with working automations; the integration computes and records what it *would* do so you can compare its judgement against your existing setup before handing anything over. See [Handing over control](handing_over_control.md).

## Requirements

- Home Assistant 2026.7 or newer. Home Assistant 2026.12 or newer adds the Forecast.Solar solar source, and logs EMHASS being unreachable (for example during an add-on update) as information rather than an error.
- **EMHASS 0.18.9 or newer** — Companion reads the optimisation plan through the JSON API. Battery reserve, heat pump maximum thermal power and heating curves require EMHASS 0.19.0 or newer. EMHASS 0.20.0 is supported. If you reach EMHASS through a custom domain or reverse proxy, add that name to the add-on option `emhass_allowed_hosts` (EMHASS 0.20 refuses unknown server names with a 403).

Nothing else is required. No battery, no solar, no dynamic tariff and no supported inverter are each valid configurations.

## Installation

1. Install and start EMHASS (the add-on, or a container).
2. Add this repository to the Marketplace, then install **EMHASS Companion**. Either select the button below, or go to **Settings → Marketplace**, select **Add from link**, and enter `https://github.com/smefa/emhass-ha-companion`. (Home Assistant 2026.10 and older: add this repository to HACS as a custom repository, category Integration, and install from there.)

   <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=smefa&repository=emhass-ha-companion&category=integration" target="_blank">
     <img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open your Home Assistant instance and open a repository inside the Home Assistant Marketplace.">
   </a>

3. Restart Home Assistant.
4. **Settings → Devices & Services → Add Integration → EMHASS Companion**.

The add-on's address is filled in automatically if it is running.

## Where to go next

- **[Setup](setup.md)** — the config flow, composing tariffs from raw spot prices, and how the schedule is chosen.
- **[Deferrable loads](deferrable_loads.md)** and **[Thermal loads](thermal_loads.md)** — the entities each load type creates, on-demand loads, and calibration advice. **[Surplus loads](surplus_loads.md)** covers loads that only ever run on spare solar.
- **[Dashboard cards](dashboard_cards.md)** — the plan overview and per-load cards that register automatically.
- **[Entities](entities.md)** — the full list of sensors, switches and controls.
- **[Cost and savings](savings.md)** — what today actually cost, what it saved against a house with no solar and no battery, and what the next 24 hours look like.
- **[Handing over control](handing_over_control.md)** — the migration path and safety behaviours.
- **[Inverter control](inverter_control.md)** — configuring battery control: profiles available today, and the scripts fallback for any inverter. Fronius GEN24 owners want the [scripts recipe](fronius_gen24_scripts.md).
- **[Several batteries and inverters](multiple_inverters.md)** (beta) — planning and controlling more than one battery or inverter.
- **[Network tariffs](network_tariffs.md)** — time-of-day network fees and demand (capacity) charges, for operators that bill more than a flat per-kWh rate.
- **[Data sources](data_sources.md)** and **[Writing a profile](profiles.md)** — what ships built in, and how to add your own.
- **[Troubleshooting](troubleshooting.md)** — isolating a data source, diagnosing a wrong-looking plan, resolving an infeasible optimisation.

## Contributing

Development setup, tests and translations are in [CONTRIBUTING.md](https://github.com/smefa/emhass-ha-companion/blob/main/CONTRIBUTING.md).

## Licence

Copyright (C) 2026 Tomas Smedberg.

Licensed under the GNU Affero General Public License, version 3 or later ([LICENSE](https://github.com/smefa/emhass-ha-companion/blob/main/LICENSE)). It comes with no warranty. If you run a modified version as a network service, the AGPL requires you to offer that service's users the modified source.

Not affiliated with the EMHASS project, which is licensed separately. This integration talks to EMHASS over HTTP and includes none of its code.
