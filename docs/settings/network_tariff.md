# Network tariff

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → Network tariff**. It teaches EMHASS about time-of-day grid fees and capacity (demand) charges beyond your per-kWh electricity price. It is optional and off by default.

## Network tariff profile

Choose **None** for a flat per-kWh grid fee, or pick one of the 6 built-in profiles:

- **Germany §14a EnWG Module 3 (manual)**: three time-dependent grid-fee levels (*Niederlast*, *Standardlast*, *Hochlast*) across selected quarters and repeating daily time periods.
- **Göteborg Energi (tidsindelad elnätsavgift)**: Swedish winter weekday high-load energy fee plus a demand charge on your three highest hourly peaks.
- **Dala Energi (effekttaxa)**: Swedish dual-peak tariff billing two monthly mean-of-top-3 peaks (höglast weekday days, låglast all other times) plus a flat transmission fee.
- **Amber Electric (demand tariff)**: Australian demand tariff with one daily window where your highest 30-minute draw sets a monthly charge.
- **Austria SNE-G-V (tiered demand charge)**: Austrian two-tier monthly 15-minute peak charge with optional SNAP and WiNAP reduced energy windows (starts 2027-2028 by network area; leave rates at `0` until active).
- **Flat demand charge (manual)**: single price per kW on the highest import power over the planning horizon (no time window or monthly peak memory).

None matches your operator? Write your own profile: see [Writing a profile](../profiles.md).

## Configuring each profile

### Germany §14a EnWG Module 3 (manual)

Configured in two steps:

| Step | Setting | Plain-language meaning |
| --- | --- | --- |
| **Step 1: Rates & quarters** | **Niederlasttarifstufe (€/kWh)** | Low-load grid-fee rate (divide ct/kWh by `100`, matching your forecast's tax basis). |
| | **Standardlasttarifstufe (€/kWh)** | Default rate used outside all configured windows and in unchecked quarters. |
| | **Hochlasttarifstufe (€/kWh)** | High-load grid-fee rate. |
| | **Quarters with time-dependent prices** | Quarters where your operator applies the time-dependent tariff (other quarters use Standard all day). |
| **Step 2+: Module 3 time period** *(repeating)* | **Tariff level** | `low` (*Niederlast*) or `high` (*Hochlast*). |
| | **From / Until** | Local start and exclusive end times (end may be earlier to cross midnight). |
| | **Remove this time period** | Discard this saved period instead of keeping it. |
| | **Add another time period** | Save this period and open another form for the next window. |

### Göteborg Energi

- **High-load / Low-load energy fee** (öre/kWh inside and outside the winter weekday window).
- **Demand charge** (kr/kW/month on the high-load peak).
- **Workday sensor**: a `binary_sensor` from the Home Assistant [Workday](https://www.home-assistant.io/integrations/workday/) integration for Sweden, with weekends/holidays excluded (add Christmas Eve and New Year's Eve under "Add holidays").

If you want a hard ceiling on grid import, set **Maximum import power** under [Grid and schedule](grid_schedule.md).

### Dala Energi

- **Transmission energy fee** (öre/kWh, flat).
- **Höglast demand charge (winter / summer)** and **Låglast demand charge** (kr/kW/month). Verify defaults against your current invoice.
- **Workday sensor**: a Swedish Workday `binary_sensor` configured for official Swedish red days only (do not add Christmas Eve or New Year's Eve unless your contract says otherwise).

### Amber Electric

- **Demand rate** ($/kW/day from your Amber plan page).
- **Demand window start / end** *(Advanced)*: daily window set by your distributor.
- **Months the window applies** *(Advanced)*: leave unticked for year-round, or tick seasonal months.

### Austria SNE-G-V

- **Demand charge, first tier** and **above the limit** (per kW/month), plus **Tier limit** *(Advanced, default `10 kW`)*.
- **Network energy price**, **SNAP reduction** and **WiNAP reduction** *(Advanced)*: only needed if you want reduced energy windows modelled. Leave energy price at `0` if your price source already includes network fees.

### Flat demand charge (manual)

- **Capacity (demand) charge**: price per kW on the worst import peak over the planning horizon, charged once on the peak (`0` turns it off).

After saving a network tariff, match **Time resolution** under **Configure → [Grid and schedule](grid_schedule.md)** to your tariff's metering interval (`60` min for Göteborg/Dala, `30` min for Amber, `15` min for Austria).

## Austria SNE-G-V in detail

Based on E-Control's press kit of 12 October 2026. The demand charge follows the highest 15-minute average import of the month, with no daily window. It starts between 1 January 2027 and 1 July 2028 depending on your network area (*Netzbereich*). Until your operator switches over, leave rates at `0`.

**Rates.** Set per network area in the Systemnutzungsentgelte-Tarifverordnung, entered per kW per month. A 15 kW peak costs 10 kW at rate 1 plus 5 kW at rate 2.

**How it is sent to EMHASS.** Sent as two components over the same peak: rate 1, and `(rate 2 - rate 1)` on the peak raised to at least the tier limit. That differs from your bill by a constant, so plans are identical. Day-ahead runs carry no peak memory, so they price the upper tier slightly high below the limit. Set **Time resolution** under [Grid and schedule](grid_schedule.md) to `15` minutes while active.

**Reduced energy windows.**

- **SNAP**: 10:00 to 16:00 from 1 April to 30 September (a 20% cut of the network energy price so far).
- **WiNAP**: 23:00 to 05:00 from 1 October to 31 March, from October 2027 (cut not finalised yet).

To use them, enter your network energy price (stacks on top of your price source). Leave it at `0` if your price source already includes network fees or you only want the demand charge.

**Not modelled:** the flexible-draw discount (about 25% off the regular demand price for flexible draw), the 10 kW connection allowance, and the transition from 90:10 to 50:50 energy-to-demand split.

To stop using a network tariff, open **Configure → Network tariff** and pick **None**.

## Resulting hub entities

- **Network tariff status** (diagnostic): always present (`not_configured`, `profile_error`, `peak_tracking_off`, `demand_charge_not_priced`, or `active`).
- **Network tariff band**: active energy band name, adder and next change time.
- **Demand charge rate** (diagnostic): effective `capacity_cost_per_kw` sent to EMHASS.
- **Billing period peak** and **Peak headroom**: require **Track cost and savings** enabled with a grid import meter under [Cost and savings](cost_and_savings.md).
- **Peak target** (number): manual fallback kW ceiling prefilled from your current period's peak (used by older backends or manual overrides).

## What this does not do

The optimiser only avoids *scheduling* peaks. It cannot stop a real-time spike when a kettle, oven and EV charger run together inside the same interval. Use **Peak headroom** in your own automations to react live.

For internal mechanics and version gating, see [Network tariffs internals](../network_tariffs.md).
