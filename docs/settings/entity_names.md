# EMHASS entity names

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → EMHASS entity names**. It is also offered at the end of initial setup, but only when Home Assistant already has legacy EMHASS sensors.

## Settings

| Setting | Default | Plain-language meaning |
| --- | --- | --- |
| **Use EMHASS's entity names** | off | Reversible. Renames Companion's hub plan sensors to the entity IDs bare EMHASS uses (`p_pv_forecast`, `p_load_forecast`, `p_grid_forecast`, `p_batt_forecast`, `soc_batt_forecast`, `optim_status`, `total_cost_fun_value`, `unit_load_cost`, `unit_prod_price`, plus `p_pv_curtailment` and `p_hybrid_inverter` when present) and publishes forecast series in EMHASS's format alongside Companion's `forecast` attribute. |

Per-load sensors are never renamed, because EMHASS numbers them by load order (`P_deferrable0`, `P_deferrable1`, ...) and Home Assistant entity IDs do not move when loads are added or renamed.

If bare EMHASS is still publishing those entity IDs, the Configure page lists the conflicts and Companion keeps its own names for the conflicting sensors until you disable publishing in EMHASS, delete the leftover entities, and reload Companion.

See the full mapping table and attribute details in [Entities](../entities.md#emhass-entity-names).
