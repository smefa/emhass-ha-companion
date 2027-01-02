# First-time setup

When you add EMHASS Companion, it walks you through a short wizard, one screen at a time. It only offers data sources that match integrations you actually have installed.

Most screens keep the everyday fields at the top and tuck optional tuning into one collapsed **Advanced settings** section at the bottom. Every field in that section has a working default, so you can leave it closed on your first run and come back later.

This page is a quick tour of the wizard in order. Each step links to its detailed **[Settings](../settings/index.md)** page where every field is explained.

| Step | What it asks | Details |
| --- | --- | --- |
| 1. Connect to EMHASS | EMHASS URL and API token | [Connection & API token](../settings/connection.md) |
| 2. Prices | Price source, buy/sell adjustments, and optional forecast | [Buy and sell prices](../settings/prices.md) |
| 3. Solar | PV forecast source and optional live PV power sensor | [Solar](../settings/solar.md) |
| 4. House consumption | Baseline load source and forecast method | [House consumption](../settings/house_consumption.md) |
| 5. Battery | Capacity, power limits, SOC bounds, and sensors (or turn off) | [Battery](../settings/battery.md) |
| 6. Inverter | AC power limits and conversion losses | [Inverter](../settings/inverter.md) |
| 7. Inverter profile | Optional hardware profile for battery control | [Inverter profile](../settings/inverter_profile.md) |
| 8. Grid and schedule | Import/export limits, time resolution, and planning schedule | [Grid and schedule](../settings/grid_schedule.md) |
| 9. EMHASS entity names | Shown only if Home Assistant already has legacy EMHASS sensors | [EMHASS entity names](../settings/entity_names.md) |

## 1. Connect to EMHASS

![The Connect to EMHASS step, with the EMHASS address prefilled and an empty API token field](../assets/install-connect-to-emhass.png)

Confirm the **EMHASS address**. If you run the EMHASS Supervisor add-on, the address on port `5000` is prefilled (do not use `localhost`, which only reaches Home Assistant's own container). For Docker or reverse-proxy setups, enter the EMHASS API URL as exposed to Home Assistant. For EMHASS 0.18.10 or later, paste your **API token** without the `Bearer` prefix. See [Connection & API token](../settings/connection.md).

## 2. Electricity prices

![The Where do the prices come from step, with Nord Pool (Home Assistant core) selected](../assets/install-electricity-prices.png)

Pick **A fixed price** (flat or day/night) or **An integration I already use** (Nord Pool, ENTSO-E, Tibber, Amber Electric, Amber Express, Energy Price Forecast EU, Swiss ElCom/SFOE, or any Entity attribute). Next, enter the settings for that source:

![The Connect to Nord Pool (Home Assistant core) step, with Nord Pool configuration and price area](../assets/install-electricity-prices-config.png)

For dynamic integrations, you then confirm **Buy price** (whether VAT and fees are already included) and **Sell price** (whether you receive the reported price as-is):

![The Buy price step, adding VAT and a fee per kWh](../assets/setup-buy-price.png)

![The Sell price step, using the integration price directly](../assets/setup-sell-price.png)

If your price source does not already include a multi-day forecast, an optional **Look further ahead** page lets you fill unpublished future hours. See [Buy and sell prices](../settings/prices.md) for every source option and template examples.

## 3. Solar

![The Solar step, with Solcast PV Forecast selected, a Live PV power sensor picked, and other sources under Advanced settings](../assets/setup-solar-temp.png)

Pick your solar forecast source (Solcast PV Forecast or Forecast.Solar on HA 2026.12+; EMHASS built-in, Entity attribute, and No solar are under **Advanced settings**), and optionally select a **Live PV power sensor** for MPC blending and snow detection.

![The Configure Solcast PV Forecast step, with four forecast sensors and the confidence level](../assets/setup-solcast-sensors.png)

See [Solar](../settings/solar.md) for every source option, MPC blending and snow-cover detection.

## 4. House consumption

![The House consumption step](../assets/setup-house-consumption.png)

Choose how EMHASS predicts baseline house consumption (excluding deferrable loads). If you only measure total house power, pick **Create a house load sensor** and Companion creates a net sensor for you automatically.

![The Configure House load sensor step, with the forecast method set to Machine-learning forecaster](../assets/setup-configure-house-load-sensor.png)

See [House consumption](../settings/house_consumption.md) for forecast methods and machine-learning training details.

## 5. Battery

![The Battery step](../assets/setup-battery.png)

Leave **I have a battery** off if you do not have one. If your Energy dashboard has a single battery, its capacity, charge level sensor and power sensor are suggested for you. Check the limits and leave **Advanced settings** closed unless you want to tune cycle costs, efficiencies, End SOC or grid-charging rules. See [Battery](../settings/battery.md).

## 6. Inverter

![The Inverter step, with shared hybrid inverter toggle, AC output and input limits, and collapsed Advanced settings](../assets/setup-inverter.png)

Set whether PV and battery share one **hybrid inverter** and enter the inverter's AC output and input limits. This step applies with or without a battery. See [Inverter](../settings/inverter.md).

## 7. Inverter profile

![The Inverter profile step, listing None (read-only), built-in inverter profiles, and Scripts](../assets/inverter-control-profile.png)

Optional: leave this unset (**None**) to disable inverter commands, or pick a built-in profile (or **Scripts**) to let Companion command your battery once you turn on **Control enabled**. Note that **Control enabled** also gates configured deferrable/thermal load controls, so keep **Control enabled** off if you want Companion to stay strictly read-only. See [Inverter profile](../settings/inverter_profile.md).

## 8. Grid and schedule

![The Grid connection and schedule step](../assets/setup-grid-schedule.png)

Enter your fixed **Maximum import power**, **Maximum export power**, and **Time resolution (minutes)** (auto-detected from your price source). Dynamic limit sensors, the three-phase fuse guard, PV curtailment, and recalculation schedule live under **Advanced settings**. See [Grid and schedule](../settings/grid_schedule.md).

## 9. EMHASS entity names (migration only)

Shown only when Home Assistant already has legacy EMHASS sensors. Leave it off unless you have existing dashboards or templates built against bare EMHASS entity IDs. See [EMHASS entity names](../settings/entity_names.md).

## What next

- **Change anything later** under **Settings → Devices & Services → EMHASS Companion → Configure** (see [Settings overview](../settings/index.md)). To move EMHASS to a new URL or update the API token, use **Reconfigure** instead.
- **Add cards** to your dashboard: see [Dashboard cards](dashboard_cards.md).
- **Add loads** under the integration's **Add** menu: see [Deferrable loads](../settings/deferrable_loads.md) and [Thermal loads](../settings/thermal_loads.md).
- **Watch before enabling control**: see [Handing over control](handing_over_control.md).
