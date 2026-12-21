# Amber SmartShift for Home Assistant

Custom Home Assistant integration (`amber_smartshift`) for **viewing Amber Electric's 24-hour SmartShift plan** and **controlling SmartShift directly from Home Assistant**—including manual battery overrides (*Charge*, *Dispatch/Discharge*, *Preserve Charge*, *Self-Consume*), SmartShift Automation on/off, Solar Curtailment on/off, battery reserve percentage, and SmartShift aggressiveness.

---

## ⚠️ Important Warnings & Disclaimers — Read Before Using

> [!CAUTION]
> **Unofficial, Unsupported & Fragile Private API Integration**
>
> * **One Amber Update Can Break Everything:** Unlike Amber's official public developer REST API (`api.amber.com.au/v1`), this integration talks to Amber Electric's **undocumented internal AWS Cognito and GraphQL endpoints** (`backend.amber.com.au/graphql`) used by the mobile app (`v6.33.0`). Amber does **not** support third-party access to these endpoints and may rename fields, alter GraphQL schemas, change Cognito client IDs/auth flows, or block non-app traffic at any time—**a single backend or app update from Amber can break part or all of this integration overnight without warning.**
> * **Not Affiliated with or Endorsed by Amber Electric:** Do **not** contact Amber Support or post issues on `amberelectric/public-api` if this integration stops working or behaves unexpectedly.
> * **Financial & Hardware Risk (Wholesale Market Exposure):** Triggering manual overrides (*Charge*, *Dispatch/Discharge*, *Preserve*, *Self-Consume*), toggling SmartShift automation or solar curtailment, or changing battery reserve percentages directly affects real-world grid imports/exports at live wholesale NEM spot prices. A broken automation, failed cancel command, or API schema change during a price spike or negative feed-in event can cost you real money or drain/fill your battery unexpectedly. **Always keep failsafe notifications and check the official Amber app.**
> * **Do Not Combine with Local Inverter Control While SmartShift Is Active:** If SmartShift automation is enabled, Amber's cloud VPP continuously sends dispatch targets to your inverter OEM cloud. Running competing local Modbus/API battery-control automations in Home Assistant at the same time will cause command conflicts and erratic inverter behaviour.
> * **Polling & Account Fair Use:** Keep the polling interval reasonable (default `60s`, avoid aggressive sub-30s polling or rapid mutation loops) to avoid hitting AWS API Gateway rate limits (`429 TooManyRequestsException`) or having your account flagged/throttled.
> * **Credentials Stored in Home Assistant:** Because Amber's personal `psk_...` developer tokens cannot access SmartShift endpoints, this integration authenticates via Cognito SRP using your Amber account email and password (and stores the resulting Cognito refresh token in Home Assistant's `.storage/core.config_entries`). Use entirely at your own risk.

---

## Features

* **Zero Extra Dependencies:** Pure-Python async AWS Cognito SRP login + automatic background `refreshToken` renewal.
* **SmartShift 24h Plan (`sensor.<site>_smartshift_plan`):**
  * Current planned action state plus full `forecast` intervals and grouped `schedule_blocks` (start/end time, planned battery & solar decisions, decision reasons, projected battery Wh & SoC %, and forecast import/feed-in prices).
* **Live Behind-the-Meter Telemetry:**
  * Battery SoC (`%`), Stored Energy (`Wh`), Battery Power (`W`), Solar Power (`W`), Household Load (`W`), Grid Power (`W`), Live Import & Feed-In Prices (`c/kWh`), Renewables (`%`), Operating State, and Active Override status (including live cost/earnings accumulated during an active override).
* **Cost, Earnings & Bill Preview Sensors (`AUD` & `kWh`):**
  * **Today (Live, every 60s):** `Today Net Earnings` (`AUD`), `Today Import Cost` (`AUD`), `Today Export Earnings` (`AUD`), `Today Grid Import` (`kWh`), and `Today Grid Export` (`kWh`, with full solar/battery/load/grid kWh flow attributes).
  * **Billing Cycle & SmartShift Value (every 15m):** `Bill Period Cost So Far` (`AUD`, with full line-item category breakdown in attributes), `Forecast Bill This Period` (`AUD`), `Weekly Export Earnings` (`AUD`), `Monthly Export Earnings` (`AUD`), `Weekly SmartShift Savings` (`AUD`), and `Lifetime SmartShift Value` (`AUD`).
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

### 1. Upcoming SmartShift Schedule Table (Native Markdown Card)

```yaml
type: markdown
title: SmartShift Upcoming Plan
content: >
  **Now:** {{ states('sensor.amber_smartshift_my_home_operating_state') }}
  ({{ state_attr('sensor.amber_smartshift_my_home_operating_state', 'power_state_action_description') or 'Auto' }})
  {% set ov = states('sensor.amber_smartshift_my_home_active_override') %}
  {% if ov != 'none' %}
  ⚠️ **Manual Override Active:** `{{ ov }}` until {{ as_timestamp(state_attr('sensor.amber_smartshift_my_home_active_override', 'valid_to')) | timestamp_custom('%H:%M') }}
  {% endif %}

  | Time | Planned Action | SoC | Import / FiT | Reason |
  | :--- | :--- | :---: | :---: | :--- |
  {% for b in state_attr('sensor.amber_smartshift_my_home_smartshift_plan', 'schedule_blocks') or [] -%}
  | {{ as_timestamp(b.start) | timestamp_custom('%H:%M') }}–{{ as_timestamp(b.end) | timestamp_custom('%H:%M') }} | **{{ b.battery_action }}** | {{ b.start_soc_pct }}%→{{ b.end_soc_pct }}% | {{ b.general_price_cents | round(1) }}c / {{ b.feed_in_price_cents | round(1) }}c | {{ b.reason or '-' }} |
  {% endfor %}
```

### 2. 24-Hour Projected Battery SoC & Price Chart (`custom:apexcharts-card`)

```yaml
type: custom:apexcharts-card
header:
  show: true
  title: SmartShift 24h Battery & Price Plan
graph_span: 24h
span:
  start: minute
now:
  show: true
  label: Now
yaxis:
  - id: soc
    min: 0
    max: 100
    apex_config:
      title:
        text: "SoC %"
  - id: price
    opposite: true
    apex_config:
      title:
        text: "c/kWh"
series:
  - entity: sensor.amber_smartshift_my_home_smartshift_plan
    name: Projected Battery SoC (%)
    yaxis_id: soc
    type: area
    stroke_width: 2
    data_generator: |
      const forecast = entity.attributes.forecast || [];
      return forecast.map(p => [new Date(p.period_start).getTime(), p.projected_soc_pct]);
  - entity: sensor.amber_smartshift_my_home_smartshift_plan
    name: Import Price (c/kWh)
    yaxis_id: price
    type: line
    curve: stepline
    stroke_width: 2
    data_generator: |
      const forecast = entity.attributes.forecast || [];
      return forecast.map(p => [new Date(p.period_start).getTime(), p.general_price_cents]);
  - entity: sensor.amber_smartshift_my_home_smartshift_plan
    name: Feed-In Price (c/kWh)
    yaxis_id: price
    type: line
    curve: stepline
    stroke_width: 2
    data_generator: |
      const forecast = entity.attributes.forecast || [];
      return forecast.map(p => [new Date(p.period_start).getTime(), p.feed_in_price_cents]);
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

### 4. Example Home Assistant Automation (Preserve Battery While EV Charges)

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
