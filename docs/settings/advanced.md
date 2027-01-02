# Advanced settings

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Advanced settings**. These settings tune EMHASS's optimiser solver (sent with every API call, overriding what is saved in EMHASS) and turn on multi-inverter mode.

## Settings

| Setting | Default | Plain-language meaning |
| --- | --- | --- |
| **Solver time limit** | `45 s` | Maximum seconds the solver may search before stopping (`lp_solver_timeout`, range `5` to `240` s; the HTTP request times out at 300 s). Raise this if long horizons or many loads and tanks hit time limits. |
| **Solver accepted gap** | `0.01` (1%) | Relative optimality gap at which the solver accepts a plan as good enough (`lp_solver_mip_rel_gap`, range `0` to `0.5`). Lower searches closer to the mathematical optimum (slower); higher finishes sooner. |
| **Several batteries or inverters** | off | Adds **Add inverter** to the integration's **Add** menu and exposes your first inverter as a **Primary inverter** row. Switching it off later keeps any inverters you already added. See [Several batteries or inverters](multiple_inverters.md). |

One additional expert-only option (`start_control_off`) is kept out of the UI on purpose and set through the administrator-only `emhass_companion.set_advanced_options` action. See [Hub controls & actions](hub_controls.md#set_advanced_options).
