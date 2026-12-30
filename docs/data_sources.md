# Data sources & profiles

Every data source, network tariff and inverter controller is a **YAML profile** (data, not code). Adding support for another integration means writing one file, which you can drop in locally without waiting for a release.

## Built-in profiles (41)

| Kind | Count | Built-in profiles |
| --- | --- | --- |
| **Price** | 11 | Nord Pool (Home Assistant core), Nord Pool (`custom-components/nordpool`), ENTSO-E, Tibber, Amber Electric, Amber Express, Energy Price Forecast EU, Swiss Electricity Price (ElCom), Swiss Solar Reference Price (SFOE), Fixed price, Entity attribute |
| **Solar** | 5 | Solcast PV Forecast, Forecast.Solar (HA 2026.12+), EMHASS built-in (Open-Meteo), Solar forecast from an entity attribute, No solar |
| **Load** | 3 | House load sensor (without deferrables), Typical household profile (no sensor needed), Load forecast from an entity attribute |
| **Outdoor temperature** | 3 | Home Assistant weather entity, EMHASS built-in (Open-Meteo), Temperature forecast from an entity attribute |
| **Network tariff** | 6 | Amber Electric (demand tariff), Austria SNE-G-V (tiered demand charge), Dala Energi (effekttaxa), Germany §14a EnWG Module 3 (manual), Göteborg Energi (tidsindelad elnätsavgift), Flat demand charge (manual) |
| **Inverter** | 13 | Deye SUN-5K-25K-SG01HP3-EU, Ferroamp EnergyHub, Fronius GEN24 (native), Growatt SPA 3000-6000TL-BL, Growatt MOD/MID TL3-XH, Huawei SUN2000 M1/MB0, Sigenergy SigenStor, SolaX X3-Hybrid G4/X3-Ultra, Solis S6-EH3P Gen6, Sungrow iSolarCloud, Sungrow SH-RT, Sungrow SH-T 15-25 kW, Scripts (works with any inverter) |

For setup details and caveats on every profile, see [Buy and sell prices](settings/prices.md), [Solar](settings/solar.md), [House consumption](settings/house_consumption.md), [Outdoor temperature](settings/outdoor_temperature.md), [Network tariff](settings/network_tariff.md) and [Inverter profile](settings/inverter_profile.md).

The **Entity attribute** profiles are the escape hatch: point them at any entity exposing a forecast as a list attribute, name the fields, and they work. If you get one working for an integration others use, consider contributing it as a named profile.

See [Writing a profile](profiles.md) to build your own or contribute one.
