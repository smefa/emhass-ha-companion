# Thermal loads

A thermal load controls **temperature** instead of run time: a heat pump, electric heater, air conditioner or immersion hot-water tank. Add one under **Settings → Devices & Services → EMHASS Companion → Add thermal load**.

Step 1 asks for **Name** and **Model** (**Room**, **Room, advanced heat pump**, or **Water tank**). The model cannot be changed after creation.

Both room models require an outdoor temperature forecast configured under [Outdoor temperature](outdoor_temperature.md). Immersion water tanks do not need one.

## Room (default model)

![The Add a thermal load dialog](../assets/thermal-add-load.png)

### Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **Temperature sensor** | Room temperature sensor (strongly recommended; without it, every plan starts from a guessed temperature). |
| **Heats or cools** | Whether running raises temperature (heat pump, heater) or lowers it (air conditioner). |
| **Power when running** | Electrical power draw while active, in W. |
| **Comfort temperature** | Minimum temperature to hold during the comfort window (default range accepts 5 to 95 °C). May rise above this when power is cheap, never below. |
| **Setback temperature** | Lowest acceptable temperature outside the comfort window. |
| **Maximum temperature** | Hard upper ceiling at all times. The gap between comfort and max is the thermal storage EMHASS plays with. |
| **Comfort from / Comfort until** | Daily comfort window (may cross midnight). |
| **Running sensor** *(optional)* | Power sensor or on/off `binary_sensor`. With a **Response delay**, recent history also tracks heat already in transit (measure room heating only, not hot water). |
| **Control entity** *(optional)* | Switch or `input_boolean` Companion toggles when **Control enabled** is on. |

### Advanced settings

| Setting | Plain-language meaning |
| --- | --- |
| **Heating rate** | Degrees per hour at full power (°C/h). |
| **Heat loss constant** | Degrees lost per hour per °C difference to outdoor temperature (typically `0.05` well insulated to `0.3` draughty). |
| **Response delay** | Hours before turning on affects room temperature (for example concrete floor heating; `0` for radiators or fans). |
| **Heat pump COP curve** *(optional)* | Pairs of `"outdoor °C: COP"`, such as `7: 5.2, 0: 4.0, -10: 3.0`. Lowers the heating rate for cold forecasts. Needs a weather entity or entity attribute outdoor source (heating only). |

After setup, power, temperature band, comfort times and model tuning become live controls on the load's device page, alongside **Enabled**, time window, **Most starts per plan**, **Cost of starting**, **Power change cost** (when **Runs at full power only** is off; needs EMHASS 0.22.0+), and the **Planned temperature** sensor. **Edit thermal load** edits **Name**, **Temperature sensor**, **Heats or cools**, **Running sensor**, **Control entity**, and **Heat pump COP curve**.

## Room, advanced heat pump

Choose **Room, advanced heat pump** to describe your building instead of measuring a heating rate. EMHASS calculates heat pump COP and building heat demand from the outdoor forecast at each step. Heating only; requires **EMHASS 0.18.9+** and an outdoor source Companion can read directly (weather entity or entity attribute, not EMHASS built-in).

### Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **Room temperature sensor** | Required. Starting temperature for every plan (falls back to 20 °C if unavailable). |
| **Electrical power when running** | Electrical power draw (W); EMHASS multiplies it by the computed COP to get heat delivered. |
| **Comfort / Setback / Maximum temperature** & **Comfort starts / ends** | Same comfort band and schedule as *Room*. |
| **Thermal mass** | Concrete-equivalent heat storage volume in m³ (larger = slower temperature changes). |
| **Heated floor area** | Heated building area in m². |
| **Specific heating demand** | Annual heat demand per m² in kWh/m² (often `50` to `150` for a house). |
| **Supply temperature** | Fixed water temperature sent to radiators/floor heating (°C; default `35`). Used when no heating curve is set or on EMHASS older than 0.19.0. |
| **Heating curve** *(optional, EMHASS 0.19.0+)* | `"outdoor: supply"` °C pairs such as `15: 25, 0: 35, -15: 45`. Interpolated from the outdoor forecast per step. Cannot be combined with **Constant COP**; combining with **Source temperature** requires EMHASS 0.22.0+ (older versions fall back to **Supply temperature**). |
| **Running sensor / Control entity** | Optional, same as *Room*. |

### Advanced settings

| Setting | Plain-language meaning |
| --- | --- |
| **Carnot efficiency** | Fraction of ideal Carnot COP achieved (default `0.4`; resulting COP is clipped to `1`-`8`). |
| **Constant COP** *(optional)* | Flat COP from your manual (for example B0/W35); overrides Carnot calculation while outdoor temperature still drives heat demand. |
| **Source temperature** *(optional)* | Fixed cold-side temperature in °C (for example ground-source brine) used in the Carnot formula instead of outdoor air. Sent natively as `source_temperature` on EMHASS 0.22.0+ (so it can combine with **Heating curve**); older versions send a fixed `efficiency` and fall back to **Supply temperature**. Ignored when **Constant COP** is set. |
| **Base temperature** | Outdoor temperature above which the house needs no heating (default `18 °C`). |
| **Annual heating degree days** | Annual HDD corresponding to your **Specific heating demand** (default `3000`). |
| **Thermal inertia** | Hours before delivered heat appears in room temperature (default `0`). |
| **Window area** *(optional)* | Effective sunny glazing area in m² (requires EMHASS solar irradiance forecast). |
| **Maximum heat output** *(optional, EMHASS 0.19.0+)* | Cap on thermal output in watts (not electrical). |
| **Solar heat gain coefficient** | Fraction of solar heat passing through windows (`0` to `1`, default `0.6`; used only with **Window area**). |

After setup, power, comfort temperatures and comfort times become device controls; building and heat pump settings stay on **Edit thermal load**.

## Water tank with an immersion heater

Models one tank with one electric immersion element (no outdoor forecast required, requires EMHASS to report its version).

### Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **Temperature sensor** | Required tank temperature sensor. Invalid or unavailable readings block new solves and switching for safety. |
| **Power when running** | Electrical heater draw in W. |
| **Required hot-water temperature** | Minimum temperature during hot-water periods (default `60 °C`). |
| **Lowest standby temperature** | Minimum temperature between periods (default `50 °C`). |
| **Maximum temperature** | Safe upper ceiling for your tank and element (default `65 °C`). Hardware thermostats remain authoritative. |
| **Tank volume** | Tank water capacity in litres (default `200 L`). |
| **Number of hot-water periods** | `1` to `8` daily usage periods, configured on the repeating pages that follow. |
| **Running sensor / Control entity** | Optional, same as *Room*. |

### Advanced settings

| Setting | Plain-language meaning |
| --- | --- |
| **Standby heat loss** | Constant tank heat loss to the room in W (default `60 W`). |
| **Heater COP** | Heat delivered per unit of electricity (`1.0` for an immersion element; roughly `2.5`-`3.5` for a heat-pump water heater). |
| **Comfort penalty** | `0` keeps required temperature a hard limit; above `0` makes it a priced target (only standby temp stays hard). |

### Repeating Hot-water period pages

For each period (`1` to `N`):

| Setting | Plain-language meaning |
| --- | --- |
| **Name** *(optional)* | Label such as `Morning` or `Evening`. |
| **Enabled** | Toggle this period on or off without losing its settings. |
| **Hot water needed from / until** | Local daily period where water must already be hot at start (may cross midnight; equal times mean all day). |
| **Estimated consumption for this period** | Heat withdrawn during this period in **kWh** (not heater electricity; overlapping periods add together). |

After setup, each period has start/end time, consumption and enable entities on the tank device. Automations can also replace all periods atomically with `emhass_companion.set_hot_water_plan`:

```yaml
action: emhass_companion.set_hot_water_plan
data:
  device_id: YOUR_TANK_DEVICE_ID
  periods:
    - name: Morning
      draw_start: "06:00:00"
      draw_end: "08:00:00"
      draw_energy_kwh: 3
      enabled: true
```

Use **Edit thermal load** to change tank volume, period count, sensors or control entity. Power, temperatures, standby loss, heater COP and comfort penalty stay as device controls.

## Quick calibration tips

- **Room heats too early**: lower **Heat loss constant** or raise **Heating rate**.
- **Room misses comfort at start**: lower **Heating rate** or check **Response delay** (and add a **Running sensor** if delay > 0).
- **Room never pre-heats**: widen the gap between **Comfort** and **Maximum temperature**.
- **Advanced heat pump cools too fast in plan**: raise **Thermal mass** or lower **Specific heating demand**.
- **Advanced heat pump runs too much**: lower **Specific heating demand** or check **Supply temperature** / **Heating curve**.

For model internals and EMHASS heat topology notes, see [Thermal loads internals](../thermal_loads.md).
