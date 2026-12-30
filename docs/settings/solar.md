# Solar

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Solar**. It picks your PV production forecast source and optional live PV power sensor. Revisit it after updates too: a profile's default entity list can gain new entries that are offered here rather than applied automatically.

![The Solar step, with Solcast PV Forecast selected, a Live PV power sensor picked, and other sources under Advanced settings](../assets/setup-solar-temp.png)

## Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **Solar forecast source** | Common installed solar forecast integrations: **Solcast PV Forecast** or **Forecast.Solar (Home Assistant core)** (available on Home Assistant 2026.12 or newer). |
| **Live PV power sensor** *(optional)* | Your real-time PV power sensor. Sent to EMHASS as `sensor_power_photovoltaics` when fetching MPC history, blended into the first step of every MPC PV forecast (see [Blending live PV/load into MPC](#blending-live-pvload-into-mpc)), and used for [Snow on the panels](#snow-on-the-panels). |

## Advanced settings

| Setting | Plain-language meaning |
| --- | --- |
| **Other solar forecast source** | Choose **EMHASS built-in forecast (Open-Meteo)** (no API key or forecast integration needed), **Solar forecast from an entity attribute** (reads a list-valued attribute on any entity), or **No solar** (if you have no PV panels). |

If neither Solcast nor Forecast.Solar is installed, all available sources appear directly in the main list. Don't see your integration? See [Template additions](../template_additions.md).

## Source-specific follow-up pages

### Solcast PV Forecast

![The Configure Solcast PV Forecast step, with four forecast sensors and the confidence level](../assets/setup-solcast-sensors.png)

| Setting | Plain-language meaning |
| --- | --- |
| **Forecast sensors** | Select the Solcast daily forecast sensors. Today and tomorrow cover the plan horizon; adding `sensor.solcast_pv_forecast_forecast_day_3` lets [End SOC](../end_soc.md)'s *Optimized* mode see the next solar day past the horizon. Reading Solcast attributes is local and uses zero API calls. |
| **Confidence level** *(Advanced)* | Choose `P50` (central estimate), `P10` (pessimistic, avoids assuming sun that may not arrive), or `P90` (optimistic). |

### Forecast.Solar (Home Assistant core)

| Setting | Plain-language meaning |
| --- | --- |
| **Forecast.Solar configuration** | Select the Forecast.Solar integration entry to read. All its configured planes are summed automatically. Requires Home Assistant 2026.12 or newer. |

### EMHASS built-in forecast (Open-Meteo)

| Setting | Plain-language meaning |
| --- | --- |
| **Array peak power** | Total DC peak rating of your solar panels, in W. |
| **Inverter AC power** | Rated AC power of the PV inverter, in W. |
| **Panel tilt** | Tilt angle in degrees (`0` horizontal, `90` vertical). |
| **Panel azimuth** | Facing direction in degrees (`0` north, `90` east, `180` south, `270` west). |

### Solar forecast from an entity attribute

| Setting | Plain-language meaning |
| --- | --- |
| **Forecast entities** | Select every entity needed to cover your planning horizon. |
| **Attribute name** | Attribute holding the forecast list. |
| **Timestamp field** *(Advanced)* | Key inside each record for the timestamp. |
| **Power field** *(Advanced)* | Key inside each record for the PV power value. |
| **Scale factor** *(Advanced)* | Multiplier to reach watts (use `1000` if values are in kW). |

### No solar

Asks no further questions. EMHASS optimises around electricity prices, load and (if configured) your battery.

## Blending live PV/load into MPC

The first step of a model-predictive (MPC) plan covers the next few minutes, where a live sensor reading knows more than any forecast. If **Live PV power sensor** is set here, its current value is blended into the first step of every MPC PV forecast. House load is blended the same way automatically whenever the load source is *House load sensor* (see [House consumption](house_consumption.md)).

The **Live value weight** number on the hub device (`0` to `1`, default `0.5`) controls the blend: `0` uses the forecast unchanged, `1` uses only the live reading, and `0.5` splits them evenly. Day-ahead runs are never blended because they start at midnight, not now.

## Snow on the panels

Snow on the panels leaves the solar forecast high while actual production stays near zero. There is nothing to configure: when **Live PV power sensor** stays below about 20% of the raw forecast over an hour of real sun, and outdoor temperature has been at or below about +2 °C in the last 48 hours, the forecast is scaled down until output recovers above about 60%.

Temperature comes from your [Outdoor temperature](outdoor_temperature.md) source if set, otherwise from a weather entity in Home Assistant. When a weather entity is available, a shortfall only counts as snow if snowfall was reported in the cold since panels last produced normally, preventing unforecast fog from looking like snow. A thaw or rain relaxes the detection back to suspected until daylight settles it.

The diagnostic **Panels snow covered** binary sensor shows when this is active, and the Briefing and Status cards add a line. Use `emhass_companion.set_snow_cover` to override it manually (for example after sweeping the panels): see [Hub controls & actions](hub_controls.md#set_snow_cover).
