# Cost and savings

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Cost and savings**. It measures what grid electricity actually cost you today and what solar and your battery saved compared with a house with neither. For sites without a demand-charge network tariff, nothing here changes the optimisation.

If you use a [Network tariff](network_tariff.md) with a demand charge, turning **Track cost and savings** off (or leaving **Grid import (kWh)** unset) also removes the grid import meter used to build peak trackers, so MPC loses measured billing-period peak and interval history.

## Settings

| Setting | Plain-language meaning |
| --- | --- |
| **Track cost and savings** | Creates the daily metered cost and savings sensors (**Energy cost today**, **Savings today**, and, when solar is set, **Solar savings today** / **Battery savings today**). Turning it off removes those sensors and stops tracking; the **Forecast cost / savings next 24 h** sensors still work either way. |
| **Grid import (kWh)** *(Meters)* | Total energy bought from the grid (daily resetting counters work). Required for actual cost and savings, and also required for demand-charge peak tracking on [Network tariff](network_tariff.md). |
| **Grid export (kWh)** *(Meters)* | Total energy sold to the grid. Required together with grid import. |
| **Solar production (kWh)** *(Meters, optional)* | Splits total saving into **Solar savings today** and **Battery savings today**. Total saving is exact even without this meter. |
| **Battery charged (kWh)** *(Meters, optional)* | Total energy charged into the battery. |
| **Battery discharged (kWh)** *(Meters, optional)* | Total energy discharged from the battery. |

The collapsed **Meters** section is prefilled from your Home Assistant Energy dashboard. When you submit, the resolved entity IDs are saved so reorganising the Energy dashboard later cannot silently repoint your figures. If no grid import/export counters are found, the page tells you so you can set them under **Meters** (or add them to the Energy dashboard first).

For the accounting math, reconciliation checks and attribution limits, see [Cost and savings methodology](../savings.md).
