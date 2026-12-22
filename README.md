# Amber SmartShift for Home Assistant

Custom Home Assistant integration (`amber_smartshift`) for **viewing Amber Electric's 24-hour SmartShift plan** and **controlling SmartShift directly from Home Assistant**—including manual battery overrides (*Charge*, *Dispatch/Discharge*, *Preserve Charge*, *Self-Consume*), SmartShift Automation on/off, Solar Curtailment on/off, battery reserve percentage, and SmartShift aggressiveness.

---

## ⚠️ Important Warnings & Disclaimers — Read Before Using

> [!CAUTION]
> **Unofficial, Unsupported & Fragile Private API Integration**
>
> * **One Amber Update Can Break Everything:** Unlike Amber's official public developer REST API (`api.amber.com.au/v1`), this integration talks to Amber Electric's **undocumented internal AWS Cognito and GraphQL endpoints** (`backend.amber.com.au/graphql`) used by the mobile app (`v6.33.0`). Amber does **not** support third-party access to these endpoints and may rename fields, alter GraphQL schemas, change Cognito client IDs/auth flows, or block non-app traffic at any time—**a single backend or app update from Amber can break part or all of this integration overnight without warning.**
> * **Best-Effort Maintenance:** I will **attempt to keep this integration working** as Amber updates their app and backend (feel free to open an issue on this repository if a breaking change occurs), but fixes cannot be guaranteed or immediate—please do not rely on this integration as your sole safety-critical control path.
> * **Not Affiliated with or Endorsed by Amber Electric:** Do **not** contact Amber Support or post issues on `amberelectric/public-api` if this integration stops working or behaves unexpectedly.
> * **Financial & Hardware Risk (Wholesale Market Exposure):** Triggering manual overrides (*Charge*, *Dispatch/Discharge*, *Preserve*, *Self-Consume*), toggling SmartShift automation or solar curtailment, or changing battery reserve percentages directly affects real-world grid imports/exports at live wholesale NEM spot prices. A broken automation, failed cancel command, or API schema change during a price spike or negative feed-in event can cost you real money or drain/fill your battery unexpectedly. **Always keep failsafe notifications and check the official Amber app.**
> * **Do Not Combine with Local Inverter Control While SmartShift Is Active:** If SmartShift automation is enabled, Amber's cloud VPP continuously sends dispatch targets to your inverter OEM cloud. Running competing local Modbus/API battery-control automations in Home Assistant at the same time will cause command conflicts and erratic inverter behaviour.
> * **Polling & Account Fair Use:** Keep the polling interval reasonable (default `60s`, avoid aggressive sub-30s polling or rapid mutation loops) to avoid hitting AWS API Gateway rate limits (`429 TooManyRequestsException`) or having your account flagged/throttled.
> * **Credentials Stored in Home Assistant:** Because Amber's personal `psk_...` developer tokens cannot access SmartShift endpoints, this integration authenticates via Cognito SRP using your Amber account email and password (and stores the resulting Cognito refresh token in Home Assistant's `.storage/core.config_entries`). Use entirely at your own risk.

---

## Features

* **Zero Extra Dependencies:** Pure-Python async AWS Cognito SRP login + automatic background `refreshToken` renewal.
* **SmartShift 24h Plan & "When Will It Do Something?" Sensors:**
  * `sensor.<site>_next_smartshift_action` — Shows the exact local time window and action of SmartShift's next scheduled intervention (e.g. `17:30–19:30 — Dispatching battery to grid` or `None scheduled (Self-Consume)`), plus `minutes_until_start` and `planned_events` (filtered strictly to active charge / dispatch / preserve / solar-curtailment windows, with passive self-consume noise stripped out).
  * `sensor.<site>_next_smartshift_action_time` — Native Home Assistant `timestamp` sensor for the start of the next scheduled SmartShift event (renders as `"in 2 hours"` / `"Today at 5:30 PM"` and works directly in Home Assistant `time` automation triggers).
  * `sensor.<site>_smartshift_plan` — Full `past` + 24h `forecast` intervals, `planned_events`, and contiguous `schedule_blocks` (with projected SoC `%`, battery Wh, solar W, house load W, prices, and decision reasons).
* **Full Grid Cost & Feed-In Price Timelines (Past + Live + 24h Forecast):**
  * `sensor.<site>_current_import_price` & `sensor.<site>_current_feed_in_price` include full stitched **`timeline_30m`** (past + current + ~24h forecast) and **`timeline_5m`** (high-resolution 5-minute intervals) attributes with `price_cents`, `predicted_cents`, `min_cents`/`max_cents` range bands, `demand_window`, and `renewables_pct`.
* **Live Behind-the-Meter Telemetry:**
  * Battery SoC (`%`), Stored Energy (`Wh`), Battery Power (`W`), Solar Power (`W`), Household Load (`W`), Grid Power (`W`), Live Import & Feed-In Prices (`c/kWh`), Renewables (`%`), Operating State, and Active Override status (including live cost/earnings accumulated during an active override).
* **Cost, Earnings & Bill Preview Sensors (`AUD` & `kWh`):**
  * **Today (Live, every 60s):** `Today Net Earnings` (`AUD`), `Today Import Cost` (`AUD`), `Today Export Earnings` (`AUD`), `Today Grid Import` (`kWh`), `Today Grid Export` (`kWh`), `Today Average Buy Price` (`c/kWh`), and `Today Average Sell Price` (`c/kWh`).
  * **Billing Cycle & Multi-Period Totals / Averages (every 15m):** `Bill Period Grid Import` (`kWh` received from grid), `Bill Period Grid Export` (`kWh` sent to grid), `Average Buy Price` (`c/kWh` — with bill-period, weekly, monthly, quarterly, half-year, yearly, and lifetime averages in attributes), `Average Sell Price` (`c/kWh` — with bill-period, weekly, monthly, quarterly, half-year, and yearly feed-in averages in attributes), `Bill Period Cost So Far` (`AUD`), `Forecast Bill This Period` (`AUD`), `Weekly Export Earnings` (`AUD`), `Monthly Export Earnings` (`AUD`), `Weekly SmartShift Savings` (`AUD`), and `Lifetime SmartShift Value` (`AUD`).
* **DNSP Network Tariff Pricing (`siteTariffInfo`):**
  * `sensor.<site>_active_import_network_tariff` (`c/kWh`) — Live time-of-day DNSP network tariff rate (`peak`, `shoulder`, `offPeak`, `solarSponge`, or `flat`), plus `in_demand_window`, active demand charge rate (`c/kW`), and daily supply charge (`c/day`).
  * `sensor.<site>_active_export_network_tariff` (`c/kWh`) — Live Two-Way / Time-of-Export (`TOETariff`) network solar export charge or export reward (`c/kWh`).
  * `sensor.<site>_network_tariff_schedule` — Full DNSP network name, tariff codes, and complete TOU / Time-of-Export / Block / Demand window tables in attributes.
* **Full SmartShift Controls:**
  * **Switches:** `SmartShift Automation` (on/off) and `Solar Curtailment` (on/off, when supported).
  * **Selects:** `Battery Control Mode` (`Auto (SmartShift)`, `Charge`, `Discharge (Dispatch)`, `Preserve Charge`, `Self-Consume`) and `SmartShift Aggressiveness` (`patient` / `balanced` / `active` or `conservative` / `balanced` / `aggressive`).
  * **Numbers:** `Manual Override Duration` (15–720 min) and `Battery Reserve Level` (`%`).
  * **Buttons:** One-tap `Charge Battery Now`, `Dispatch Battery Now`, `Preserve Battery Charge`, `Self-Consume Battery`, and `Cancel Battery Override`.
* **Automation Actions (Services):**
  * `amber_smartshift.set_battery_override` (`action`, `duration_minutes`, optional `site_id`)
  * `amber_smartshift.cancel_battery_override`
  * `amber_smartshift.refresh_plan`

---

## Installation

### HACS (Recommended)
1. Open **HACS** in Home Assistant.
2. Click the **3 dots** in the top-right corner and select **Custom repositories**.
3. Add `https://github.com/PiexlPuck/amber_smartshift` with category **Integration**.
4. Search for **Amber SmartShift** and click **Download**.
5. Restart Home Assistant, then go to **Settings -> Devices & Services -> Add Integration -> Amber SmartShift**.

### Manual Installation
1. Copy `custom_components/amber_smartshift` into your Home Assistant `/config/custom_components/amber_smartshift` folder.
2. Restart Home Assistant.
3. Go to **Settings -> Devices & Services -> Add Integration**, search for **Amber SmartShift**, and sign in with your Amber email and password.

### Test from Command Line First (Optional)
```bash
python3 cli_test.py --email you@example.com
```

---

## Ready-to-Use Lovelace Dashboard Cards

*(Replace `amber_smartshift_my_home` below with your device's entity prefix shown in Home Assistant.)*

### 1. "When Will SmartShift Do Something?" Card (Native Markdown Card)

Shows only active scheduled SmartShift actions (charging, dispatching, preserving, or curtailing solar), plus a live countdown and full 24h block schedule:

```yaml
type: markdown
title: SmartShift Scheduled Actions
content: >
  **Now:** {{ states('sensor.amber_smartshift_my_home_operating_state') }}
  · **Next Action:** {{ states('sensor.amber_smartshift_my_home_next_smartshift_action') }}
  {% set mins = state_attr('sensor.amber_smartshift_my_home_next_smartshift_action', 'minutes_until_start') %}
  {% if mins is not none and mins > 0 %}(starts in **{{ mins }} min**){% endif %}
  {% set ov = states('sensor.amber_smartshift_my_home_active_override') %}
  {% if ov != 'none' %}
  ⚠️ **Manual Override Active:** `{{ ov }}` until {{ as_timestamp(state_attr('sensor.amber_smartshift_my_home_active_override', 'valid_to')) | timestamp_custom('%H:%M') }}
  {% endif %}

  {% set events = state_attr('sensor.amber_smartshift_my_home_next_smartshift_action', 'planned_events') or [] %}
  {% if events | count > 0 %}
  #### ⚡ Planned SmartShift Interventions
  | Time | Action | SoC | Avg Buy / FiT | Why |
  | :--- | :--- | :---: | :---: | :--- |
  {% for ev in events -%}
  | **{{ as_timestamp(ev.start) | timestamp_custom('%H:%M') }}–{{ as_timestamp(ev.end) | timestamp_custom('%H:%M') }}** | **{{ ev.description }}** | {{ ev.start_soc_pct }}%→{{ ev.end_soc_pct }}% | {{ ev.avg_import_cents }}c / {{ ev.avg_feed_in_cents }}c | {{ ev.reason or '-' }} |
  {% endfor %}
  {% else %}
  *No active grid charge, dispatch, or curtailment scheduled in the next 24h — battery will self-consume.*
  {% endif %}

  <details><summary>Full 24h Timeline Blocks</summary>

  | Time | Mode | SoC | Buy / FiT |
  | :--- | :--- | :---: | :---: |
  {% for b in state_attr('sensor.amber_smartshift_my_home_smartshift_plan', 'schedule_blocks') or [] -%}
  | {{ as_timestamp(b.start) | timestamp_custom('%H:%M') }}–{{ as_timestamp(b.end) | timestamp_custom('%H:%M') }} | {{ b.battery_action }} | {{ b.start_soc_pct }}%→{{ b.end_soc_pct }}% | {{ b.general_price_cents }}c / {{ b.feed_in_price_cents }}c |
  {% endfor %}
  </details>
```

### 2. Full Past + 24h Grid Cost, Feed-In Price & SmartShift Battery Timeline (`custom:apexcharts-card`)

Plots the complete **Grid Import Price** and **Feed-In Price** timelines (`timeline_30m`: past + current + 24h forecast), **Projected Battery SoC %**, and highlights **intervals where SmartShift is scheduled to take action**:

```yaml
type: custom:apexcharts-card
header:
  show: true
  title: Full Price & SmartShift Plan Timeline
graph_span: 28h
span:
  start: minute
  offset: -4h
now:
  show: true
  label: Now
yaxis:
  - id: soc
    min: 0
    max: 100
    apex_config:
      title:
        text: "Battery SoC %"
  - id: price
    opposite: true
    apex_config:
      title:
        text: "Price (c/kWh)"
series:
  - entity: sensor.amber_smartshift_my_home_current_import_price
    name: Grid Import Cost (c/kWh)
    yaxis_id: price
    type: line
    curve: stepline
    stroke_width: 2
    color: "#f59e0b"
    data_generator: |
      const tl = entity.attributes.timeline_30m || [];
      return tl.map(p => [new Date(p.start).getTime(), p.predicted_cents ?? p.price_cents]);
  - entity: sensor.amber_smartshift_my_home_current_feed_in_price
    name: Feed-In Price (c/kWh)
    yaxis_id: price
    type: line
    curve: stepline
    stroke_width: 2
    color: "#10b981"
    data_generator: |
      const tl = entity.attributes.timeline_30m || [];
      return tl.map(p => [new Date(p.start).getTime(), p.predicted_cents ?? p.price_cents]);
  - entity: sensor.amber_smartshift_my_home_smartshift_plan
    name: Projected Battery SoC (%)
    yaxis_id: soc
    type: area
    stroke_width: 2
    opacity: 0.2
    color: "#3b82f6"
    data_generator: |
      const past = entity.attributes.past || [];
      const forecast = entity.attributes.forecast || [];
      return [...past, ...forecast].map(p => [new Date(p.period_start).getTime(), p.projected_soc_pct]);
  - entity: sensor.amber_smartshift_my_home_smartshift_plan
    name: SmartShift Active Event (SoC %)
    yaxis_id: soc
    type: column
    color: "#a855f7"
    opacity: 0.45
    data_generator: |
      const forecast = entity.attributes.forecast || [];
      return forecast.map(p => [
        new Date(p.period_start).getTime(),
        p.has_activity ? (p.projected_soc_pct ?? 100) : null
      ]);
```

### 3. Current Bill Breakdown Card (Native Markdown Card)

```yaml
type: markdown
title: Amber Bill & Earnings Summary
content: >
  **Today Net:** ${{ states('sensor.amber_smartshift_my_home_today_net_earnings') }}
  (Import: ${{ states('sensor.amber_smartshift_my_home_today_import_cost') }} · Export: ${{ states('sensor.amber_smartshift_my_home_today_export_earnings') }})

  **Current Bill So Far:** ${{ states('sensor.amber_smartshift_my_home_bill_period_cost_so_far') }}
  (Forecast: ${{ states('sensor.amber_smartshift_my_home_forecast_bill_this_period') }})

  **SmartShift Value:** Weekly Earnings ${{ states('sensor.amber_smartshift_my_home_weekly_export_earnings') }} · Lifetime ${{ states('sensor.amber_smartshift_my_home_lifetime_smartshift_value') }}

  | Bill Category | Item | Qty | Rate | Total |
  | :--- | :--- | :---: | :---: | ---: |
  {% for cat in state_attr('sensor.amber_smartshift_my_home_bill_period_cost_so_far', 'categories') or [] -%}
    {% for li in cat.line_items or [] -%}
  | {{ cat.title }} | {{ li.description }} | {{ li.quantity }} {{ li.unit or '' }} | {{ li.rate or '-' }} | ${{ li.value_aud }} |
    {% endfor -%}
  {% endfor %}
```

### 4. Grid Energy Totals, Average Buy/Sell Prices & Network Tariff Card (Markdown)

```yaml
type: markdown
title: Grid Energy, Avg Prices & Network Tariff
content: >
  **Network Tariff:** {{ states('sensor.amber_smartshift_my_home_network_tariff_schedule') }}
  · **Now:** `{{ state_attr('sensor.amber_smartshift_my_home_active_import_network_tariff', 'active_period') }}`
  ({{ states('sensor.amber_smartshift_my_home_active_import_network_tariff') }} c/kWh{% if state_attr('sensor.amber_smartshift_my_home_active_import_network_tariff', 'in_demand_window') %}, ⚠️ **Demand Window Active**{% endif %})
  {% if state_attr('sensor.amber_smartshift_my_home_active_export_network_tariff', 'has_two_way_export_tariff') %}
  · **2-Way Export Tariff:** `{{ state_attr('sensor.amber_smartshift_my_home_active_export_network_tariff', 'active_period') }}` ({{ states('sensor.amber_smartshift_my_home_active_export_network_tariff') }} c/kWh)
  {% endif %}

  | Metric | Today | Bill Period | Weekly / Monthly Avg |
  | :--- | :---: | :---: | :---: |
  | **Power Received (Import)** | {{ states('sensor.amber_smartshift_my_home_today_grid_import') }} kWh | {{ states('sensor.amber_smartshift_my_home_bill_period_grid_import') }} kWh | {{ state_attr('sensor.amber_smartshift_my_home_bill_period_grid_import', 'weekly_import_kwh') or '-' }} kWh/wk |
  | **Power Sent (Export)** | {{ states('sensor.amber_smartshift_my_home_today_grid_export') }} kWh | {{ states('sensor.amber_smartshift_my_home_bill_period_grid_export') }} kWh | {{ state_attr('sensor.amber_smartshift_my_home_bill_period_grid_export', 'weekly_export_kwh') or '-' }} kWh/wk |
  | **Average Buy Price** | {{ states('sensor.amber_smartshift_my_home_today_average_buy_price') }} c/kWh | {{ states('sensor.amber_smartshift_my_home_average_buy_price') }} c/kWh | {{ state_attr('sensor.amber_smartshift_my_home_average_buy_price', 'weekly_avg_cents_per_kwh') or '-' }}c / {{ state_attr('sensor.amber_smartshift_my_home_average_buy_price', 'monthly_avg_cents_per_kwh') or '-' }}c |
  | **Average Sell Price** | {{ states('sensor.amber_smartshift_my_home_today_average_sell_price') }} c/kWh | {{ states('sensor.amber_smartshift_my_home_average_sell_price') }} c/kWh | {{ state_attr('sensor.amber_smartshift_my_home_average_sell_price', 'weekly_avg_cents_per_kwh') or '-' }}c / {{ state_attr('sensor.amber_smartshift_my_home_average_sell_price', 'monthly_avg_cents_per_kwh') or '-' }}c |
```

### 5. Example Home Assistant Automation (Preserve Battery While EV Charges)

```yaml
alias: "Preserve Home Battery When EV Starts Charging"
triggers:
  - trigger: state
    entity_id: binary_sensor.ev_charger_charging
    to: "on"
actions:
  - action: amber_smartshift.set_battery_override
    data:
      action: preserve-charge
      duration_minutes: 120
```
