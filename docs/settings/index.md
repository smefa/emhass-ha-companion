# Settings

Every configuration screen in EMHASS Companion has its own sub-page here, explaining each setting briefly in plain language and separating everyday fields from collapsed **Advanced settings**.

![The Configure menu, listing House consumption, Solar, Battery, Inverter, Grid and schedule, Buy and sell prices, Inverter profile, Outdoor temperature, Network tariff, Cost and savings, EMHASS entity names, and Advanced settings](../assets/setup-configure-menu.png)

## Where settings live in Home Assistant

- **Reconfigure** (three-dot menu on the integration page): changes only the **EMHASS address** and **API token**. Everything else stays untouched.
- **Configure**: opens the menu shown above (12 settings pages). On a multi-inverter install, **Battery**, **Inverter**, and **Inverter profile** are replaced by **Primary inverter**, which points to your first inverter's own row on the integration page.
- **Add** menu on the integration page: adds **Deferrable loads**, **Thermal loads**, **Load groups**, and (when enabled) extra **Inverters**.
- **Hub device controls** (**Settings → Devices & Services → EMHASS Companion → 1 device**): everyday switches, selects, numbers, buttons and Home Assistant actions that change behaviour without reloading the integration.

## Form layout

Most forms keep the fields nearly everyone needs at the top and put optional tuning into one collapsed **Advanced settings** section at the bottom. Every field inside that section has a working default, so you can leave it closed. Nothing required is ever hidden there.

- A form expands **Advanced settings** automatically if a validation error points inside it, or if your saved choice lives inside it.
- Source pickers (solar, outdoor temperature) show the common installed integrations first and list the others under *Advanced settings*.
- Settings saved earlier remain stored unchanged when a field moves between main and *Advanced settings*.

## All settings pages

### Connection & Configure menu

| Page | What it covers |
| --- | --- |
| [Connection & API token](connection.md) | EMHASS URL, API token, Reconfigure and authentication repair |
| [House consumption](house_consumption.md) | Baseline household load source, net load sensor creation and ML forecast |
| [Solar](solar.md) | Solar forecast source, live PV power sensor, MPC blending and snow detection |
| [Battery](battery.md) | Battery capacity, power limits, SOC bounds, sensors and tuning costs |
| [Inverter](inverter.md) | Shared (hybrid) inverter toggle, AC limits, fuse phase and efficiencies |
| [Grid and schedule](grid_schedule.md) | Import/export limits, time resolution, phase guard, curtailment and schedule |
| [Buy and sell prices](prices.md) | Price sources, VAT/fees, custom templates and multi-day price forecasts |
| [Inverter profile](inverter_profile.md) | Built-in hardware profiles, Scripts fallback and write throttling |
| [Outdoor temperature](outdoor_temperature.md) | Weather forecast source for thermal loads and snow detection |
| [Network tariff](network_tariff.md) | Time-of-day grid fees, operator templates and demand charges |
| [Cost and savings](cost_and_savings.md) | Energy meters for today's actual cost and savings tracking |
| [EMHASS entity names](entity_names.md) | Optional legacy EMHASS entity IDs and forecast attribute compatibility |
| [Advanced settings](advanced.md) | Solver time limit, accepted optimality gap and multi-inverter toggle |

### Loads, inverters & hub controls

| Page | What it covers |
| --- | --- |
| [Deferrable loads](deferrable_loads.md) | Daily, on-demand and spare-solar loads, schedules and per-load controls |
| [Thermal loads](thermal_loads.md) | Room, advanced heat pump and immersion water tank loads |
| [Load groups](load_groups.md) | Shared power budget or mutual exclusion across two or more loads |
| [Several batteries or inverters](multiple_inverters.md) | Primary inverter row, additional inverters and fleet safety switches |
| [Hub controls & actions](hub_controls.md) | Live device controls, buttons, sensors, settings export and HA actions |
