# Several batteries or inverters

For sites with more than one inverter (for example two AC-coupled battery inverters, or a solar-only inverter beside a hybrid battery inverter). Read-only use is safe, and all hardware writes stay off until you enable the safety switches yourself.

Requires **EMHASS 0.19.0 or newer**.

## Turn it on

Enable **Several batteries or inverters** under **Settings → Devices & Services → EMHASS Companion → Configure → [Advanced settings](advanced.md)**.

This adds **Add inverter** to the integration's **Add** menu and gives your first inverter its own **Primary inverter** row on the integration page. Switching the toggle off later keeps any inverters you already added.

## Primary inverter row

Your existing inverter becomes a row on the integration page with:

- **Name**: display label on the integrations page (does not rename entities).
- **Battery**, **Inverter limits** (with **Fuse phase**), and **Inverter profile**: the same screens described in [Battery](battery.md), [Inverter](inverter.md) and [Inverter profile](inverter_profile.md).

On a multi-inverter install, **Configure** replaces those three menu entries with a **Primary inverter** pointer directing you to this row. **Solar** stays under **Configure**. Deleting the row loses nothing: reload or restart restores it, or use **Add → Restore primary inverter**.

## Add or edit another inverter

Open **Add → Add inverter** (or **Edit inverter** on an existing row):

| Step | Settings | Plain-language meaning |
| --- | --- | --- |
| **Name and equipment** | **Name**, **There is a battery on this inverter**, **There is solar on this inverter**, **Move the existing solar array to this inverter** | Name the inverter and declare what connects to it. On a solar-only inverter, *Move the existing solar array to this inverter* re-homes the primary solar array here instead of the first inverter. |
| **Battery on this inverter** | Capacity, charge/discharge max, SOC sensor, battery power sensor, positive-when-charging, plus per-battery *Advanced settings* (SOC bounds, target, efficiencies, self-discharge, cycle/comfort/stress costs, leftover value) | Starts from your first battery's values. Plant-wide rules (grid-charge block, export block, End SOC mode, ramp limits, stress segments, self-consumption threshold, drain-first priority) stay on the primary **Battery** page. |
| **Solar forecast for this inverter** | Solar forecast source picker and options | Where this inverter's PV array gets its forecast. (EMHASS built-in Open-Meteo solar cannot be shared across multiple inverters; switch the primary solar source first if prompted.) |
| **Inverter limits** | **Maximum AC output**, **Maximum AC input**, **Fuse phase**, and *Advanced* DC/AC efficiencies | AC-coupled battery inverters default to `0.95` efficiency each way so lossless conversion cannot cycle energy for free between units. |
| **Control this battery** | **Inverter profile** and profile options | Leave blank to keep this battery advisory-only. |

## Hub entities added

- **Planned power of ...**, **Planned level of ...**, **Energy charged into ... today**, **Energy discharged from ... today** for each battery.
- **Planned AC power of ...** for each inverter.
- **Opposing battery flow**: power charged into one battery while another discharges.
- **Fleet control armed**, **... send commands** (per extra battery), and **... enabled** (per extra inverter, on by default; off excludes that inverter from planning and control).

The **[Batteries and inverters card](../install/dashboard_cards.md#batteries-and-inverters-card)** visualizes all of these.

## Letting Companion control multiple batteries

Four gates must be on before anything is written:

1. An **Inverter profile** is set for that battery.
2. **Control enabled** (master switch, ships off).
3. **Fleet control armed** (ships off; resets automatically whenever you add, remove or re-point a battery or inverter).
4. For every battery after the first, its own **... send commands** switch (ships off).

If two inverters would write to the same entity, neither is controlled.

## Fuse protection

Give each inverter a **Fuse phase** and each battery a **Battery power sensor**. Any battery missing either is handed back to its inverter's own logic when phase protection runs. See [Dynamic grid limits & phase guard](../grid_limits.md#several-inverters).

For architecture details, see [Several batteries & inverters internals](../multiple_inverters.md).
