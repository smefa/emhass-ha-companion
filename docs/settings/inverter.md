# Inverter

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Inverter** (or under the **Primary inverter** row on multi-inverter installs). It sets the inverter's own AC limits and conversion losses, and applies whether or not you have a battery. Without a battery, only **Maximum AC output** matters.

The optional live PV power sensor lives on the [Solar](solar.md) page, not here.

![The Inverter step, with shared hybrid inverter toggle, AC output and input limits, and collapsed Advanced settings](../assets/setup-inverter.png)

## Main fields

| Setting | Plain-language meaning |
| --- | --- |
| **Shared inverter (hybrid)** *(single-inverter installs only)* | On if PV and the battery share one inverter's AC power limit (most home battery systems). Off if they are two separate inverters with independent limits. When on, EMHASS treats the PV forecast as **DC** power before inverter losses and clipping, and requires a positive AC output limit. |
| **Maximum AC output (discharge/export)** | Inverter's AC output ceiling in W, separate from the battery's own discharge limit. |
| **Maximum AC input (charge/import)** | Inverter's AC input ceiling in W (used when hybrid is on or on multi-inverter installs), separate from the battery's own charge limit. |
| **Fuse phase** *(multi-inverter installs only)* | Replaces **Shared inverter (hybrid)** when several inverters exist. Selects which main fuse phase the inverter is wired to (`L1`, `L2`, `L3`, or `All` for three-phase split evenly). Left blank, the phase guard hands this battery back to the inverter's own logic. See [Dynamic grid limits](../grid_limits.md#several-inverters). |

## Advanced settings

| Setting | Default | Plain-language meaning |
| --- | --- | --- |
| **DC to AC efficiency** | `0.97` (`0.95` on AC-coupled extra inverters) | Conversion efficiency from DC (panels/battery) to AC (house/grid). |
| **AC to DC efficiency** | `0.97` (`0.95` on AC-coupled extra inverters) | Conversion efficiency from AC (grid) to DC (battery charging). |
