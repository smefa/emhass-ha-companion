# Load groups

A load group expresses a shared constraint between two or more existing deferrable or thermal loads: a **shared power budget** (subpanel or fuse limit) or **mutual exclusion** (only one load may run at a time, such as an EV charger and an immersion heater on the same circuit). Without a group, EMHASS plans each load as if it had its own unconstrained circuit.

## Adding or editing a load group

Add the individual loads first, then open **Settings → Devices & Services → EMHASS Companion → Add load group** (or **Edit load group** on an existing group entry).

| Setting | Plain-language meaning |
| --- | --- |
| **Name** | Display name for the group (for example `Garage subpanel`). |
| **Loads in this group** | Select at least two existing deferrable or thermal loads. |
| **Only one may run at a time** | On if the loads must never overlap (mutual exclusion). |
| **Shared power budget** | Combined maximum watts the group may draw at once. Required unless **Only one may run at a time** is on. |

A group has no device or entities of its own; it lives as a subentry on the integration page.

## What EMHASS is told

Sent as `deferrable_load_groups`, one entry per group:

```json
{"names": ["deferrable0", "deferrable2"], "mutual_exclusion": false, "max_power": 3500}
```

Member loads are tracked by stable subentry ID, so renaming a load keeps it in the group. Removing a member load drops it from the group with a warning; if fewer than two valid members remain, the group itself is dropped with a warning. When no groups remain, `deferrable_load_groups` is omitted from requests.
