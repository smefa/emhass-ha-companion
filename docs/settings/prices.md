# Buy and sell prices

Revisit this flow under **Settings → Devices & Services → EMHASS Companion → Configure → Buy and sell prices**. It walks through the same pages as initial setup with your saved values filled in. All prices are handled as standard decimal amounts in your chosen currency per kWh, not in cents or öre.

## 1. Where do the prices come from?

![The Where do the prices come from step, with Nord Pool (Home Assistant core) selected](../assets/install-electricity-prices.png)

| Setting | Plain-language meaning |
| --- | --- |
| **Prices come from** | **A fixed price** (same price every day, or one day and one night price) or **An integration I already use** (dynamic hourly or 15-minute prices). |
| **Which integration?** | Dropdown of installed supported integrations. Supported integrations not installed yet are listed for reference. |
| **Sell price source** *(Advanced)* | Leave as **Same as import** unless your export prices come from a separate integration (for example Swiss SFOE alongside an import tariff). |

A fixed price skips the **Buy price** and **Look further ahead** pages (and skips **Sell price** unless you selected a separate sell price source under *Advanced*).

Don't see your integration? See [Template additions](../template_additions.md).

## 2. Configuring the price source

![The Connect to Nord Pool (Home Assistant core) step, with Nord Pool configuration and price area](../assets/install-electricity-prices-config.png)

The next screen asks only for what your chosen source needs:

- **Fixed price**: **Day price** and **Night price** (per kWh; enter the same number for a flat rate), **Day starts at**, **Day ends at**, and **Sell price** (omitted if you picked a separate sell price source).
- **Nord Pool (Home Assistant core)**: **Integration entry** and **Price area** (for example `SE3` or `NO1`). Prices per MWh are scaled to per kWh automatically.
- **Nord Pool (custom-components/nordpool)**: **Price sensor** exposing `raw_today` / `raw_tomorrow`. If VAT or `additional_costs` are already configured in that integration, choose *Yes, it is the full price* on the next page.
- **ENTSO-E**: **Price sensor** (usually the "Average price" sensor with the `prices` attribute). Match the buy-price choice to whether your ENTSO-E integration includes VAT.
- **Tibber**: **Home name** exactly as shown in the Tibber app. Tibber returns total VAT-included prices, so choose *Yes, it is the full price*.
- **Amber Electric**: **Integration entry**, **Channel** (General, Feed-in or Controlled load), and **Price field** *(Advanced)*: `spot_per_kwh` (raw wholesale default) or `per_kwh` (Amber's all-in price; choose *Yes, it is the full price*).
- **Amber Express**: **Price sensor**. Forecast values already include fees, network charges and margin, so choose *Yes, it is the full price*.
- **Energy Price Forecast EU**: **Price sensor** (`price_forecast_series` for raw spot prices, or `current_retail_price` if retail formulas are already applied in that integration). Includes forecast hours beyond published day-ahead prices automatically, so the separate *Look further ahead* page is skipped. If your bidding zone is forecast-only without an *Own price source* linked inside Energy Price Forecast EU, use it on the optional *Look further ahead* page instead.
- **Swiss Electricity Price (ElCom)**: **Price sensor**. Already includes levies and VAT, so choose *Yes, it is the full price*.
- **Swiss Solar Reference Price (SFOE)**: **Price sensor** exposing `raw_today` and `raw_tomorrow` (CHF/kWh feed-in series, including negative prices and any configured guarantee-of-origin surcharge). Choose *Yes, I get that price* for sell prices.
- **Entity attribute**: **Price sensor**, **Attribute name**, and under *Advanced*: **Second attribute**, **Timestamp field**, **Price field**, and **Scale factor**.

### Entity attribute: your own price list

Use **Entity attribute** when your price integration has no built-in profile, or when you build prices in a template sensor. The entity needs an attribute containing a list of timestamped prices (hourly or 15-minute):

```yaml
raw_today:
  - start: "2026-01-01T00:00:00+01:00"
    value: 0.82
  - start: "2026-01-01T01:00:00+01:00"
    value: 0.79
```

| Setting | Plain-language meaning |
| --- | --- |
| **Price sensor** | Entity holding the list attribute. |
| **Attribute name** | Attribute containing today's prices (`raw_today` above). |
| **Second attribute** *(Advanced, optional)* | Separate attribute for tomorrow's prices (for example `raw_tomorrow`). |
| **Timestamp field** *(Advanced)* | Key inside each item holding the timestamp (`start` above). |
| **Price field** *(Advanced)* | Key inside each item holding the price (`value` above). |
| **Scale factor** *(Advanced)* | Multiplier to reach price per kWh (`1` for per kWh, `0.001` for per MWh, `0.01` for cents or öre). |

## 3. Buy price

![The Buy price step, adding VAT and a fee per kWh](../assets/setup-buy-price.png)

| Setting | Plain-language meaning |
| --- | --- |
| **Does the price include everything?** | **Yes, it is the full price** (use the source as-is) or **No, add VAT and a fee** (apply `price * VAT factor + fee per kWh`). |
| **VAT factor** | Multiplier for VAT or taxes (for example `1.25` for 25% VAT). |
| **Fee per kWh** | Fixed grid/supplier fee added to every kWh, in the same currency per kWh as the source. |
| **My own formula** *(Advanced)* | Optional Jinja template using `spot` and `time` (local `datetime`). When filled in, it replaces the choice above. See [Template examples](#template-examples). |

## 4. Sell price

![The Sell price step, using the integration price directly](../assets/setup-sell-price.png)

| Setting | Plain-language meaning |
| --- | --- |
| **Is it the price you get?** | **Yes, I get that price** (use as-is) or **No, adjust it** (apply `price * factor + amount per kWh`). |
| **Factor** | Multiplier applied to the export price (usually `1`). |
| **Amount per kWh** | Offset added per kWh (for example `-0.05` for 5 cents below market price). |
| **My own formula** *(Advanced)* | Optional Jinja template using `spot` and `time`. Replaces the choice above when set. |

## 5. Look further ahead (optional)

Most day-ahead sources publish tomorrow only in the afternoon. This optional step fills unpublished future hours so plans can see further ahead. It is skipped for fixed prices or primary sources that already include a forecast (such as Energy Price Forecast EU).

| Setting | Plain-language meaning |
| --- | --- |
| **Forecast source** | **None** (skip and repeat yesterday's prices for missing hours), **eupowerprices.com (Europe)** (personal, non-commercial use only), or **Energy Price Forecast EU (integration)**. |
| **Area** *(eupowerprices.com)* | Bidding zone code such as `SE3`, `NO1` or `DE`. |
| **API key** *(eupowerprices.com)* | Your API key from [eupowerprices.com](https://eupowerprices.com). |
| **Forecast sensor** *(Energy Price Forecast EU)* | Pick `price_forecast_series` when extending a raw spot source, or `current_retail_price` only when matching a retail price source. |

### How forecast filling works

- The forecast is rescaled to match the mean and standard deviation of your real published prices over the overlapping window (it infers currency/unit scale and fixed offset; it is not a live FX conversion).
- Real published prices are never overwritten. Missing future hours blend the adjusted forecast with yesterday's repeat using weight `max(0, correlation)²` (flat or negatively correlated series use only yesterday's repeat).
- Fewer than 12 overlapping hours, non-finite values, missing hours, mismatched area, or a forecast that does not extend past your prices falls back to repeating yesterday with a warning.
- Forecasts are cached for 3 hours (failed requests wait 15 minutes before retry), and cached data stays usable for up to 36 hours if the API is unreachable.
- If you configure a separate export source without its own forecast (such as SFOE), Companion extends it with the available forecast using a separate calibration.

## Template examples

Paste any of these into **My own formula** under *Advanced* on **Buy price** or **Sell price**. `spot` is the raw price from your integration (in its unit and currency) and `time` is the local time of that slot. The template must output a single number.

Spot plus VAT, a supplier markup and a grid fee:

```jinja
{{ (spot + 0.05) * 1.25 + 0.30 }}
```

Peak weekday daytime grid fee (06:00 to 22:00) and cheaper night/weekend fee:

```jinja
{% set peak = time.weekday() < 5 and 6 <= time.hour < 22 %}
{{ spot * 1.25 + (0.60 if peak else 0.20) }}
```

Different grid fee in winter (November to March) than in summer:

```jinja
{% set winter = time.month in [11, 12, 1, 2, 3] %}
{{ spot * 1.25 + (0.45 if winter else 0.25) }}
```

Export: spot minus a fixed fee, never below zero:

```jinja
{{ [spot - 0.05, 0] | max }}
```

Export: a fixed feed-in price regardless of spot:

```jinja
{{ 0.60 }}
```

Export: a fixed feed-in price that drops to zero when spot is zero or negative:

```jinja
{{ 0.07 if spot > 0 else 0 }}
```

Import: a fixed price all day combined with a dynamic export template (set **VAT factor** to `0` and **Fee per kWh** to your all-in price, or choose *A fixed price* on step 1 with a separate sell source).

Reading another Home Assistant sensor:

```jinja
{{ spot + states('sensor.my_supplier_surcharge') | float(0) }}
```

Test templates in **Developer tools → Template** first by adding `{% set spot = 0.80 %}{% set time = now() %}` at the top.

> Tax and subsidy schemes change. Check your own numbers each year.
