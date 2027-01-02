# Outdoor temperature

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Outdoor temperature**. It provides the outdoor temperature forecast used by **Room** and **Room, advanced heat pump** [thermal loads](thermal_loads.md) (immersion water tanks do not need it), and also supplies temperature history for [Snow on the panels](solar.md#snow-on-the-panels) when configured.

![The Outdoor temperature step](../assets/thermal-outdoor-temperature.png)

## Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **Temperature source** | Pick an installed Home Assistant **weather entity** offering an hourly forecast via `weather.get_forecasts` (daily-only forecasts are too coarse for heating schedules). |

## Advanced settings

| Setting | Plain-language meaning |
| --- | --- |
| **Other temperature source** | Choose **EMHASS built-in (Open-Meteo)** (requires your home location in Home Assistant **Settings → System → Home information** and solar forecast set to EMHASS built-in; cannot be used by *Room, advanced heat pump* or COP curves), or **Temperature forecast from an entity attribute** (reads a Celsius list attribute on any entity). |

## Source-specific follow-up pages

- **Home Assistant weather entity**: select the **Weather entity** providing hourly forecasts.
- **Temperature forecast from an entity attribute**: select **Forecast entity**, **Attribute name**, and under *Advanced* the **Timestamp field** and **Temperature field**. Values must be in degrees Celsius.
- **EMHASS built-in (Open-Meteo)**: no further fields.
