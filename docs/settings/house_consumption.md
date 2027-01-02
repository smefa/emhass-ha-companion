# House consumption

Revisit this screen under **Settings → Devices & Services → EMHASS Companion → Configure → House consumption**. It tells EMHASS how to predict your household's baseline electricity use (excluding any deferrable loads Companion schedules itself).

![The House consumption step, listing the four load forecast source options](../assets/setup-house-consumption.png)

## Main screen

| Setting | Plain-language meaning |
| --- | --- |
| **Load forecast source** | Pick one of four options for baseline consumption: **Create a house load sensor**, **House load sensor (without deferrables)**, **Typical household profile (no sensor needed)**, or **Load forecast from an entity attribute**. All four share one list, so picking a new source replaces the previous one. |

## Source-specific follow-up pages

### Create a house load sensor

Choose this if you only measure **total** house power. Companion creates a new sensor (**House load (without deferrables)**) that takes your total power reading and subtracts whatever your deferrable loads are currently drawing, then forecasts from that sensor's history.

| Setting | Plain-language meaning |
| --- | --- |
| **Total house power sensor** | Your whole-house power sensor. It should exclude the battery's own charge/discharge power, because EMHASS plans the battery separately. |

After picking the sensor, you see the same **Forecast method** options described below under *House load sensor*.

### House load sensor (without deferrables)

Most accurate if you already have a power sensor that leaves out your deferrable loads. EMHASS learns from its history.

![The Configure House load sensor step, with the forecast method set to Machine-learning forecaster](../assets/setup-configure-house-load-sensor.png)

| Setting | Plain-language meaning |
| --- | --- |
| **House load sensor** | Power sensor representing your baseline house consumption without deferrable loads. Its live reading is also blended into the first step of MPC plans using the **Live value weight** hub control (see [Solar](solar.md#blending-live-pvload-into-mpc)). |
| **Forecast method** *(Advanced)* | Choose how EMHASS turns that sensor into a forecast: **Typical daily profile** (generic shape), **Naive (repeat yesterday)** (suits steady households), **Weekly mean (7-day average by time of day)** (averages the same local time of day across up to the 7 most recent days, mixing weekdays and weekends; needs EMHASS 0.22.0+, and at least 8 days of recorder history in Home Assistant is recommended because asking EMHASS for 8 days cannot recover data the recorder has purged or never collected, and shorter history averages the available days), or **Machine-learning forecaster** (trains on your own history). |
| **Training history** *(Advanced, ML only)* | Number of days the machine-learning model trains on. Leave blank for automatic: Home Assistant recorder `purge_keep_days` minus 1 day, clamped between 9 (EMHASS minimum) and 30 days. With HA's default 10 days, that is 9 days, so raising `purge_keep_days` to a few weeks usually improves accuracy. Enter a number to override. |
| **Switch to naive after** *(Advanced, ML only)* | Hours ahead after which ML load predictions switch from the trained ML model to naive same-time-of-day persistence (ML before the cutoff, naive at and after it). Leave blank or `0` to disable. Needs EMHASS 0.22.0+; changing it does not retrain the model. |

The machine-learning forecaster trains itself automatically once the sensor has enough history, retrains every week, and retrains after changes to the time step, load sensor, lag count or training history. Until the first training completes, Companion uses the sensor's recent readings as a fallback. You can trigger an immediate retrain with `emhass_companion.train_load_forecaster` (see [Hub controls & actions](hub_controls.md#train_load_forecaster)).

### Typical household profile (no sensor needed)

A generic daily curve scaled to an average power value. Useful when you have no house power sensor yet.

| Setting | Plain-language meaning |
| --- | --- |
| **Average power** | Your household's typical average draw in watts. A rough starting point is last year's bill in kWh divided by `8760`, times `1000`. |

### Load forecast from an entity attribute

Use this if another integration or template sensor already publishes a load forecast as a list-valued attribute.

| Setting | Plain-language meaning |
| --- | --- |
| **Forecast entity** | Entity carrying the forecast list attribute. |
| **Attribute name** | Attribute holding the forecast records. |
| **Timestamp field** *(Advanced)* | Key inside each record for the timestamp. |
| **Value field** *(Advanced)* | Key inside each record for the power value. |
| **Scale factor** *(Advanced)* | Multiplier to reach watts (use `1000` if values are in kW). |
