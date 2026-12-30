# Technical

Deep dives, architecture notes, complete reference tables, custom profile authoring, and troubleshooting for EMHASS Companion.

If you are looking for plain-language explanations of what each screen and setting does, start with **[Settings](../settings/index.md)**. For installation and first-time setup, see **[Install](../install/index.md)**.

## Architecture & reference

- **[Settings ownership](../settings_ownership.md)**: which settings Companion sends per API call vs what EMHASS stores, ML model compatibility, and manual export.
- **[Data sources & profiles](../data_sources.md)**: complete list of all 41 built-in YAML profiles across price, solar, load, outdoor temperature, network tariffs and inverters.
- **[Entities](../entities.md)**: every hub, multi-inverter and load entity, plus legacy EMHASS entity ID mapping.

## Algorithms & models

- **[End SOC](../end_soc.md)**: how *Optimized* End SOC looks past the horizon and how *Value of leftover energy* works.
- **[Dynamic grid limits & phase guard](../grid_limits.md)**: live import/export limit sensors, three-phase imbalance protection and smoothing.
- **[Network tariffs internals](../network_tariffs.md)**: band evaluation, demand-charge pricing, windowed hard caps and version gating.
- **[Cost and savings methodology](../savings.md)**: counterfactual baseline math, battery charge carry-over and counter resets.
- **[Deferrable loads internals](../deferrable_loads.md)**: sequence loads, minimum on/off times and weekly allowed-time masks.
- **[On-demand loads internals](../on_demand_loads.md)**: deadlines, run-completion detection and stable deferrable numbering.
- **[Surplus loads internals](../surplus_loads.md)**: how spare solar budgets and *Start as early as possible* slack are computed.
- **[Thermal loads internals](../thermal_loads.md)**: room, advanced heat pump (`thermal_battery`) and immersion water tank models.
- **[Battery lockout](../battery_lockout.md)**: how *No battery for this load* derives and enforces discharge blocks.
- **[Several batteries & inverters internals](../multiple_inverters.md)**: fleet topology model, per-inverter plans and troubleshooting.

## Extending & profiles

- **[Writing a profile](../profiles.md)**: YAML profile schema, selectors, actions, testing and contributing.
- **[Template additions](../template_additions.md)**: adding custom price or solar profiles without a release.
- **[Fronius GEN24 scripts](../fronius_gen24_scripts.md)**: verified read-back scripts recipe for Fronius GEN24 owners.
- **[Inverter profile roadmap](../inverter_profile_roadmap.md)**: design notes, archetypes and verification status for inverter integrations.

## Cards & troubleshooting

- **[Additional dashboard cards](../lab_cards.md)**: overview, inverter status, optimiser health, network tariff and compact deferrable-load cards.
- **[Troubleshooting](../troubleshooting.md)**: diagnostics bundles, isolating profiles, infeasible plans and blind-sensor handling.
