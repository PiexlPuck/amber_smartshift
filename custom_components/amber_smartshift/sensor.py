"""Sensor entities for Amber SmartShift (24h Plan, Cost/Earnings, Override, and Live Telemetry)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import evaluate_active_tariff_now
from .const import DOMAIN
from .coordinator import AmberSmartShiftCoordinator

CURRENCY_AUD = "AUD"
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _to_float(val: Any) -> float | None:
    """Safely convert a GraphQL numeric scalar or value dict to float."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        cleaned = val.replace(",", "").strip()
        m = _NUM_RE.search(cleaned)
        return float(m.group(0)) if m else None
    if isinstance(val, dict):
        for k in ("value", "rawValue", "amount", "formatValue"):
            if k in val:
                return _to_float(val[k])
    return None


def _cents_to_aud(val: Any) -> float | None:
    """Convert a cents value to AUD dollars rounded to 2 decimal places."""
    num = _to_float(val)
    return round(num / 100.0, 2) if num is not None else None


def _dollars_to_aud(val: Any) -> float | None:
    """Round a dollar value to 2 decimal places."""
    num = _to_float(val)
    return round(num, 2) if num is not None else None


_PASSIVE_BATTERY_ACTIONS = {"", "NONE", "IDLE", "SELF_CONSUME", "SELF-CONSUME"}
_PASSIVE_SOLAR_ACTIONS = {"", "NONE", "IDLE", "NORMAL", "UNCURTAILED"}
_PASSIVE_DESCRIPTIONS = {"", "self consume", "self-consume", "self consuming", "self-consuming"}


def is_active_smartshift_interval(iv: dict[str, Any]) -> bool:
    """Return True if SmartShift is actively intervening (charging, dispatching, preserving, or curtailing)."""
    b_act = str(iv.get("battery_action") or "").strip().upper()
    s_act = str(iv.get("solar_action") or "").strip().upper()
    descs = [str(d).strip() for d in (iv.get("action_descriptions") or []) if str(d).strip()]

    if b_act and b_act not in _PASSIVE_BATTERY_ACTIONS:
        return True
    if s_act and s_act not in _PASSIVE_SOLAR_ACTIONS:
        return True
    if any(d.lower() not in _PASSIVE_DESCRIPTIONS for d in descs):
        return True
    if iv.get("has_activity") and not b_act and not descs:
        return True
    return False


def extract_planned_events(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract and merge consecutive intervals where SmartShift has an active action scheduled."""
    events: list[dict[str, Any]] = []
    for iv in intervals:
        if not is_active_smartshift_interval(iv):
            continue

        b_act = iv.get("battery_action")
        s_act = iv.get("solar_action")
        descs = [str(d).strip() for d in (iv.get("action_descriptions") or []) if str(d).strip()]
        primary_action = b_act or s_act or (descs[0] if descs else "ACTIVE")
        description = descs[0] if descs else str(primary_action).replace("_", " ").title()
        reason = iv.get("battery_reason") or iv.get("solar_reason") or ""

        gen_c = _to_float(iv.get("general_price_cents"))
        fit_c = _to_float(iv.get("feed_in_price_cents"))

        if (
            events
            and events[-1]["end"] == iv.get("period_start")
            and events[-1]["action"] == primary_action
            and events[-1]["solar_action"] == s_act
        ):
            ev = events[-1]
            ev["end"] = iv.get("period_end")
            ev["end_soc_pct"] = iv.get("projected_soc_pct")
            ev["intervals"] += 1
            if gen_c is not None:
                ev["_gen_list"].append(gen_c)
            if fit_c is not None:
                ev["_fit_list"].append(fit_c)
        else:
            events.append(
                {
                    "start": iv.get("period_start"),
                    "end": iv.get("period_end"),
                    "action": str(primary_action),
                    "description": description,
                    "battery_action": b_act,
                    "solar_action": s_act,
                    "reason": reason,
                    "start_soc_pct": iv.get("projected_soc_pct"),
                    "end_soc_pct": iv.get("projected_soc_pct"),
                    "intervals": 1,
                    "_gen_list": [gen_c] if gen_c is not None else [],
                    "_fit_list": [fit_c] if fit_c is not None else [],
                }
            )

    for ev in events:
        gen_list = ev.pop("_gen_list")
        fit_list = ev.pop("_fit_list")
        ev["avg_import_cents"] = (
            round(sum(gen_list) / len(gen_list), 2) if gen_list else None
        )
        ev["avg_feed_in_cents"] = (
            round(sum(fit_list) / len(fit_list), 2) if fit_list else None
        )
        start_dt = dt_util.parse_datetime(str(ev["start"])) if ev.get("start") else None
        end_dt = dt_util.parse_datetime(str(ev["end"])) if ev.get("end") else None
        if start_dt and end_dt:
            ev["duration_minutes"] = max(
                0, int(round((end_dt - start_dt).total_seconds() / 60.0))
            )
        else:
            ev["duration_minutes"] = ev["intervals"] * 30
    return events


def summarize_action_blocks(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group consecutive forecast intervals with the same action into readable schedule blocks."""
    blocks: list[dict[str, Any]] = []
    for iv in intervals:
        action = (
            iv.get("battery_action")
            or (iv["action_descriptions"][0] if iv.get("action_descriptions") else None)
            or "SELF_CONSUME"
        )
        reason = iv.get("battery_reason") or ""
        solar_action = iv.get("solar_action")
        if (
            blocks
            and blocks[-1]["battery_action"] == action
            and blocks[-1]["solar_action"] == solar_action
        ):
            blocks[-1]["end"] = iv.get("period_end")
            blocks[-1]["end_soc_pct"] = iv.get("projected_soc_pct")
            blocks[-1]["intervals"] += 1
        else:
            blocks.append(
                {
                    "start": iv.get("period_start"),
                    "end": iv.get("period_end"),
                    "battery_action": action,
                    "reason": reason,
                    "solar_action": solar_action,
                    "start_soc_pct": iv.get("projected_soc_pct"),
                    "end_soc_pct": iv.get("projected_soc_pct"),
                    "general_price_cents": iv.get("general_price_cents"),
                    "feed_in_price_cents": iv.get("feed_in_price_cents"),
                    "intervals": 1,
                }
            )
    return blocks


@dataclass(frozen=True, kw_only=True)
class SmartShiftSensorDescription(SensorEntityDescription):
    """Describe a declarative sensor backed by AmberSmartShiftCoordinator."""

    value_fn: Callable[[AmberSmartShiftCoordinator], Any]
    attrs_fn: Callable[[AmberSmartShiftCoordinator], dict[str, Any]] | None = None


TELEMETRY_AND_FINANCIAL_SENSORS: tuple[SmartShiftSensorDescription, ...] = (
    # --- Live Telemetry ---
    SmartShiftSensorDescription(
        key="battery_soc",
        name="Battery State of Charge",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda c: _to_float(c.live.get("stateOfChargePercentage")),
    ),
    SmartShiftSensorDescription(
        key="battery_energy",
        name="Battery Stored Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda c: _to_float(c.live.get("batteryEnergyWh")),
    ),
    SmartShiftSensorDescription(
        key="battery_power",
        name="Battery Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-charging",
        value_fn=lambda c: _to_float(c.live.get("batteryPowerW")),
    ),
    SmartShiftSensorDescription(
        key="solar_power",
        name="Solar Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:solar-power",
        value_fn=lambda c: _to_float(c.live.get("solarPowerW")),
    ),
    SmartShiftSensorDescription(
        key="load_power",
        name="Household Load Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:home-lightning-bolt",
        value_fn=lambda c: _to_float(c.live.get("fixedLoadPowerW")),
    ),
    SmartShiftSensorDescription(
        key="site_power",
        name="Grid Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:transmission-tower",
        value_fn=lambda c: _to_float(c.live.get("sitePowerW")),
    ),
    SmartShiftSensorDescription(
        key="general_price",
        name="Current Import Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:currency-usd",
        value_fn=lambda c: (
            _dollars_to_aud(c.live.get("currentGeneralUsagePrice"))
            if c.live.get("currentGeneralUsagePrice") is not None
            else (
                (c.price_timelines.get("GENERAL") or {}).get("current") or {}
            ).get("price_cents")
        ),
        attrs_fn=lambda c: {
            "general_remark": c.site_pricing.get("generalRemark"),
            "spike_remark": c.site_pricing.get("spikeRemark"),
            "current_period": (c.price_timelines.get("GENERAL") or {}).get("current"),
            "forecast_alert": (c.price_timelines.get("GENERAL") or {}).get(
                "forecast_info"
            ),
            "timeline_30m": (c.price_timelines.get("GENERAL") or {}).get(
                "timeline_30m", []
            ),
            "timeline_5m": (c.price_timelines.get("GENERAL") or {}).get(
                "timeline_5m", []
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="feed_in_price",
        name="Current Feed-In Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:solar-panel",
        value_fn=lambda c: (
            _dollars_to_aud(c.live.get("currentFeedInPrice"))
            if c.live.get("currentFeedInPrice") is not None
            else (
                (c.price_timelines.get("FEED_IN") or {}).get("current") or {}
            ).get("price_cents")
        ),
        attrs_fn=lambda c: {
            "solar_remark": c.site_pricing.get("solarRemark"),
            "current_period": (c.price_timelines.get("FEED_IN") or {}).get("current"),
            "forecast_alert": (c.price_timelines.get("FEED_IN") or {}).get(
                "forecast_info"
            ),
            "timeline_30m": (c.price_timelines.get("FEED_IN") or {}).get(
                "timeline_30m", []
            ),
            "timeline_5m": (c.price_timelines.get("FEED_IN") or {}).get(
                "timeline_5m", []
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="renewables",
        name="Grid Renewables",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:leaf",
        value_fn=lambda c: (
            round(float(v), 1)
            if (v := _to_float(c.live.get("currentRenewablePercentage"))) is not None
            else None
        ),
    ),
    # --- Today's Live SmartShift Costs, Earnings & Energy (from smartshift.live.liveMetrics) ---
    SmartShiftSensorDescription(
        key="today_net_earnings",
        name="Today Net Earnings",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:cash-plus",
        value_fn=lambda c: _cents_to_aud(c.live_metrics.get("totalEarningsCents")),
        attrs_fn=lambda c: {
            "interval_start": c.live_metrics.get("intervalStart"),
            "interval_end": c.live_metrics.get("intervalEnd"),
            "total_earnings_cents": _to_float(c.live_metrics.get("totalEarningsCents")),
            "import_costs_cents": _to_float(c.live_metrics.get("importCostsCents")),
            "export_earnings_cents": _to_float(c.live_metrics.get("exportEarningsCents")),
            "import_costs_aud": _cents_to_aud(c.live_metrics.get("importCostsCents")),
            "export_earnings_aud": _cents_to_aud(c.live_metrics.get("exportEarningsCents")),
            "grid_to_load_kwh": _to_float(c.live_metrics.get("gridToFixedLoad")),
            "grid_to_battery_kwh": _to_float(c.live_metrics.get("gridToBattery")),
            "solar_to_load_kwh": _to_float(c.live_metrics.get("solarToFixedLoad")),
            "solar_to_battery_kwh": _to_float(c.live_metrics.get("solarToBattery")),
            "solar_to_grid_kwh": _to_float(c.live_metrics.get("solarToGrid")),
            "battery_to_load_kwh": _to_float(c.live_metrics.get("batteryToFixedLoad")),
            "battery_to_grid_kwh": _to_float(c.live_metrics.get("batteryToGrid")),
        },
    ),
    SmartShiftSensorDescription(
        key="today_import_cost",
        name="Today Import Cost",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:transmission-tower-import",
        value_fn=lambda c: _cents_to_aud(c.live_metrics.get("importCostsCents")),
        attrs_fn=lambda c: {
            "import_costs_cents": _to_float(c.live_metrics.get("importCostsCents")),
            "site_import_kwh": _to_float(c.live_metrics.get("siteImportKWh")),
            "grid_to_load_kwh": _to_float(c.live_metrics.get("gridToFixedLoad")),
            "grid_to_battery_kwh": _to_float(c.live_metrics.get("gridToBattery")),
        },
    ),
    SmartShiftSensorDescription(
        key="today_export_earnings",
        name="Today Export Earnings",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:transmission-tower-export",
        value_fn=lambda c: _cents_to_aud(c.live_metrics.get("exportEarningsCents")),
        attrs_fn=lambda c: {
            "export_earnings_cents": _to_float(c.live_metrics.get("exportEarningsCents")),
            "site_export_kwh": _to_float(c.live_metrics.get("siteExportKWh")),
            "battery_to_grid_kwh": _to_float(c.live_metrics.get("batteryToGrid")),
            "solar_to_grid_kwh": _to_float(c.live_metrics.get("solarToGrid")),
        },
    ),
    SmartShiftSensorDescription(
        key="today_grid_import",
        name="Today Grid Import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:transmission-tower-import",
        value_fn=lambda c: c.energy_and_price_summary.get("today_import_kwh"),
        attrs_fn=lambda c: {
            "today_avg_buy_cents_per_kwh": c.energy_and_price_summary.get(
                "today_avg_buy_cents"
            ),
            "grid_to_load_kwh": _to_float(c.live_metrics.get("gridToFixedLoad")),
            "grid_to_battery_kwh": _to_float(c.live_metrics.get("gridToBattery")),
        },
    ),
    SmartShiftSensorDescription(
        key="today_grid_export",
        name="Today Grid Export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:transmission-tower-export",
        value_fn=lambda c: c.energy_and_price_summary.get("today_export_kwh"),
        attrs_fn=lambda c: {
            "today_avg_sell_cents_per_kwh": c.energy_and_price_summary.get(
                "today_avg_sell_cents"
            ),
            "battery_to_grid_kwh": _to_float(c.live_metrics.get("batteryToGrid")),
            "solar_to_grid_kwh": _to_float(c.live_metrics.get("solarToGrid")),
        },
    ),
    SmartShiftSensorDescription(
        key="bill_period_grid_import",
        name="Bill Period Grid Import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:meter-electric",
        value_fn=lambda c: c.energy_and_price_summary.get("bill_import_kwh"),
        attrs_fn=lambda c: {
            "period_from": c.cost_so_far.get("from"),
            "period_to": c.cost_so_far.get("to"),
            "today_import_kwh": c.energy_and_price_summary.get("today_import_kwh"),
            "weekly_import_kwh": c.energy_and_price_summary.get("weekly_import_kwh"),
            "snapshot_period_import_kwh": c.energy_and_price_summary.get(
                "snapshot_import_kwh"
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="bill_period_grid_export",
        name="Bill Period Grid Export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:solar-power-variant",
        value_fn=lambda c: c.energy_and_price_summary.get("bill_export_kwh"),
        attrs_fn=lambda c: {
            "period_from": c.cost_so_far.get("from"),
            "period_to": c.cost_so_far.get("to"),
            "today_export_kwh": c.energy_and_price_summary.get("today_export_kwh"),
            "weekly_export_kwh": c.energy_and_price_summary.get("weekly_export_kwh"),
            "snapshot_period_export_kwh": c.energy_and_price_summary.get(
                "snapshot_export_kwh"
            ),
        },
    ),
    # --- Average Buy & Average Sell Prices (c/kWh) ---
    SmartShiftSensorDescription(
        key="today_average_buy_price",
        name="Today Average Buy Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:cart-arrow-down",
        value_fn=lambda c: c.energy_and_price_summary.get("today_avg_buy_cents"),
        attrs_fn=lambda c: {
            "today_import_kwh": c.energy_and_price_summary.get("today_import_kwh"),
            "today_import_cost_aud": _cents_to_aud(
                c.live_metrics.get("importCostsCents")
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="today_average_sell_price",
        name="Today Average Sell Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:cart-arrow-up",
        value_fn=lambda c: c.energy_and_price_summary.get("today_avg_sell_cents"),
        attrs_fn=lambda c: {
            "today_export_kwh": c.energy_and_price_summary.get("today_export_kwh"),
            "today_export_earnings_aud": _cents_to_aud(
                c.live_metrics.get("exportEarningsCents")
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="average_buy_price",
        name="Average Buy Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chart-line",
        value_fn=lambda c: c.energy_and_price_summary.get("primary_avg_buy_cents"),
        attrs_fn=lambda c: {
            "bill_period_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "bill_avg_buy_cents"
            ),
            "today_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "today_avg_buy_cents"
            ),
            "weekly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "weekly_avg_buy_cents"
            ),
            "monthly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "monthly_avg_buy_cents"
            ),
            "quarterly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "quarterly_avg_buy_cents"
            ),
            "half_year_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "half_year_avg_buy_cents"
            ),
            "yearly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "yearly_avg_buy_cents"
            ),
            "lifetime_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "lifetime_avg_buy_cents"
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="average_sell_price",
        name="Average Sell Price",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chart-areaspline",
        value_fn=lambda c: c.energy_and_price_summary.get("primary_avg_sell_cents"),
        attrs_fn=lambda c: {
            "bill_period_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "bill_avg_sell_cents"
            ),
            "today_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "today_avg_sell_cents"
            ),
            "weekly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "weekly_avg_sell_cents"
            ),
            "monthly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "monthly_avg_sell_cents"
            ),
            "quarterly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "quarterly_avg_sell_cents"
            ),
            "half_year_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "half_year_avg_sell_cents"
            ),
            "yearly_avg_cents_per_kwh": c.energy_and_price_summary.get(
                "yearly_avg_sell_cents"
            ),
        },
    ),
    # --- Active DNSP Network Tariff Pricing (c/kWh) ---
    SmartShiftSensorDescription(
        key="active_import_network_tariff",
        name="Active Import Network Tariff",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:TIMETABLE".lower(),
        value_fn=lambda c: evaluate_active_tariff_now(
            c.normalized_tariffs, dt_util.now()
        ).get("import_rate_cents"),
        attrs_fn=lambda c: (
            lambda ev: {
                "network_name": ev.get("network_name"),
                "tariff_code": ev.get("import_code"),
                "tariff_type": ev.get("import_type"),
                "description": ev.get("import_description"),
                "active_period": ev.get("import_period"),
                "in_demand_window": ev.get("in_demand_window"),
                "demand_period": ev.get("demand_period"),
                "demand_rate_cents_per_kw": ev.get("demand_rate_cents_per_kw"),
                "demand_unit": ev.get("demand_unit"),
                "demand_rate_period": ev.get("demand_rate_period"),
                "daily_supply_charge_cents": c.energy_and_price_summary.get(
                    "daily_supply_charge_cents"
                ),
            }
        )(evaluate_active_tariff_now(c.normalized_tariffs, dt_util.now())),
    ),
    SmartShiftSensorDescription(
        key="active_export_network_tariff",
        name="Active Export Network Tariff",
        native_unit_of_measurement="c/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:solar-panel-large",
        value_fn=lambda c: evaluate_active_tariff_now(
            c.normalized_tariffs, dt_util.now()
        ).get("export_rate_cents"),
        attrs_fn=lambda c: (
            lambda ev: {
                "network_name": ev.get("network_name"),
                "has_two_way_export_tariff": ev.get("has_two_way_export_tariff"),
                "tariff_code": ev.get("export_code"),
                "active_period": ev.get("export_period"),
            }
        )(evaluate_active_tariff_now(c.normalized_tariffs, dt_util.now())),
    ),
    # --- Weekly, Monthly & Lifetime SmartShift Earnings & Bill Forecast (from valueMetrics) ---
    SmartShiftSensorDescription(
        key="forecast_bill",
        name="Forecast Bill This Period",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        icon="mdi:receipt-text-clock",
        value_fn=lambda c: _dollars_to_aud(
            (c.value_metrics_cards.get("CurrentBillMetricsCard") or {}).get(
                "forecastBillThisBillPeriodDollars"
            )
        ),
        attrs_fn=lambda c: {
            "current_spend_aud": _dollars_to_aud(
                (c.value_metrics_cards.get("CurrentBillMetricsCard") or {}).get(
                    "currentSpendThisBillPeriodDollar"
                )
            ),
            "bill_period_start": (
                c.value_metrics_cards.get("CurrentBillMetricsCard") or {}
            ).get("thisBillPeriodStartFrom"),
            "avg_usage_price_cents_per_kwh": _to_float(
                (c.value_metrics_cards.get("CurrentBillMetricsCard") or {}).get(
                    "avgUsagePriceCentsPerKwh"
                )
            ),
            "has_demand_tariff": (
                c.value_metrics_cards.get("CurrentBillMetricsCard") or {}
            ).get("hasDemandTariff"),
        },
    ),
    SmartShiftSensorDescription(
        key="weekly_earnings",
        name="Weekly Export Earnings",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:cash-multiple",
        value_fn=lambda c: _cents_to_aud(
            (c.value_metrics_cards.get("EarningsMetricsCard") or {}).get(
                "weeklyEarningsCents"
            )
        ),
        attrs_fn=lambda c: {
            "weekly_earnings_cents": _to_float(
                (c.value_metrics_cards.get("EarningsMetricsCard") or {}).get(
                    "weeklyEarningsCents"
                )
            ),
            "monthly_earnings_aud": _cents_to_aud(
                (c.value_metrics_cards.get("EarningsMetricsCard") or {}).get(
                    "monthlyEarningsCents"
                )
            ),
            "weekly_exports_kwh": _to_float(
                (c.value_metrics_cards.get("FitMetricsCard") or {}).get(
                    "weeklyExportsKwh"
                )
            ),
            "weekly_avg_fit_cents_per_kwh": _to_float(
                (c.value_metrics_cards.get("FitMetricsCard") or {}).get(
                    "weeklyAvgFitCentsPerKwh"
                )
            ),
            "monthly_avg_fit_cents_per_kwh": _to_float(
                (c.value_metrics_cards.get("FitMetricsCard") or {}).get(
                    "monthlyAvgFitCentsPerKwh"
                )
            ),
            "period_label": (
                weeks[0].get("periodLabel")
                if (weeks := c.value_metrics.get("weeks"))
                and isinstance(weeks, list)
                and isinstance(weeks[0], dict)
                else None
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="monthly_earnings",
        name="Monthly Export Earnings",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:calendar-cash",
        value_fn=lambda c: _cents_to_aud(
            (c.value_metrics_cards.get("EarningsMetricsCard") or {}).get(
                "monthlyEarningsCents"
            )
        ),
    ),
    SmartShiftSensorDescription(
        key="weekly_savings",
        name="Weekly SmartShift Savings",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:piggy-bank",
        value_fn=lambda c: _cents_to_aud(
            (c.value_metrics_cards.get("SavingsMetricsCard") or {}).get(
                "weeklySavingCents"
            )
        ),
        attrs_fn=lambda c: {
            "last_week_savings_aud": _cents_to_aud(
                (c.value_metrics_cards.get("SavingsMetricsCard") or {}).get(
                    "lastWeekSavingCents"
                )
            ),
            "weekly_import_kwh": _to_float(
                (c.value_metrics_cards.get("SavingsMetricsCard") or {}).get(
                    "weeklyImportKwh"
                )
            ),
            "weekly_avg_usage_price_cents_per_kwh": _to_float(
                (c.value_metrics_cards.get("UsageMetricsCard") or {}).get(
                    "weeklyAvgUsagePriceCentsPerKwh"
                )
            ),
            "monthly_avg_usage_price_cents_per_kwh": _to_float(
                (c.value_metrics_cards.get("UsageMetricsCard") or {}).get(
                    "monthlyAvgUsagePriceCentsPerKwh"
                )
            ),
        },
    ),
    SmartShiftSensorDescription(
        key="lifetime_smartshift_value",
        name="Lifetime SmartShift Value",
        native_unit_of_measurement=CURRENCY_AUD,
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        icon="mdi:trophy-award",
        value_fn=lambda c: _dollars_to_aud(
            c.value_metrics.get("lifeTimeA4BValueDollars")
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Amber SmartShift sensors."""
    coordinator: AmberSmartShiftCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = [
        SmartShiftPlanSensor(coordinator),
        SmartShiftNextActionSensor(coordinator),
        SmartShiftNextActionTimeSensor(coordinator),
        SmartShiftPowerStateSensor(coordinator),
        SmartShiftActiveOverrideSensor(coordinator),
        SmartShiftBillCostSoFarSensor(coordinator),
        SmartShiftNetworkTariffSensor(coordinator),
    ]
    entities.extend(
        SmartShiftDeclarativeSensor(coordinator, desc)
        for desc in TELEMETRY_AND_FINANCIAL_SENSORS
    )
    async_add_entities(entities)


class SmartShiftBaseSensor(CoordinatorEntity[AmberSmartShiftCoordinator], SensorEntity):
    """Base sensor entity for Amber SmartShift."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AmberSmartShiftCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.site_id}_{key}"
        self._attr_device_info = coordinator.device_info


class SmartShiftPlanSensor(SmartShiftBaseSensor):
    """Sensor exposing SmartShift's 24h planned actions and projected battery trajectory."""

    _attr_name = "SmartShift Plan"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "plan")

    @property
    def native_value(self) -> str:
        forecast = self.coordinator.normalized_forecast_plan
        if forecast:
            first = forecast[0]
            if first.get("battery_action"):
                return str(first["battery_action"])
            if first.get("action_descriptions"):
                return str(first["action_descriptions"][0])
        plan = self.coordinator.plan
        return (
            plan.get("powerStateAction")
            or plan.get("powerStateActionTitle")
            or plan.get("powerState")
            or "unknown"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        plan = self.coordinator.plan
        raw_fdata = plan.get("forecastData")
        fdata = raw_fdata if isinstance(raw_fdata, dict) else {}
        forecast = self.coordinator.normalized_forecast_plan
        past = self.coordinator.normalized_past_plan
        recent_past = past[-6:]
        planned_events = extract_planned_events(forecast)
        return {
            "power_state": plan.get("powerState"),
            "power_state_description": plan.get("powerStateDescription"),
            "action": plan.get("powerStateAction"),
            "action_title": plan.get("powerStateActionTitle"),
            "action_description": plan.get("powerStateActionDescription"),
            "battery_max_energy_wh": self.coordinator.live.get("batteryMaxEnergyWh"),
            "forecast_intervals_count": len(forecast),
            "planned_events_count": len(planned_events),
            "planned_events": planned_events,
            "schedule_blocks": summarize_action_blocks(forecast),
            "forecast": forecast,
            "past": recent_past,
            "forecast_error": fdata.get("forecastError")
            if fdata.get("__typename") == "PastAndForecastData"
            else (fdata if fdata.get("__typename") == "SmartShiftDataError" else None),
        }


class SmartShiftNextActionSensor(SmartShiftBaseSensor):
    """Sensor showing the next time SmartShift is scheduled to actively intervene (charge/dispatch/preserve/curtail)."""

    _attr_name = "Next SmartShift Action"
    _attr_icon = "mdi:clock-fast"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "next_smartshift_action")

    def _upcoming_events(self) -> list[dict[str, Any]]:
        now = dt_util.utcnow()
        events = extract_planned_events(self.coordinator.normalized_forecast_plan)
        out: list[dict[str, Any]] = []
        for ev in events:
            end_dt = dt_util.parse_datetime(str(ev["end"])) if ev.get("end") else None
            if end_dt is None or end_dt > now:
                out.append(ev)
        return out

    @property
    def native_value(self) -> str:
        events = self._upcoming_events()
        if not events:
            return "None scheduled (Self-Consume)"

        nxt = events[0]
        now = dt_util.utcnow()
        start_dt = dt_util.parse_datetime(str(nxt["start"])) if nxt.get("start") else None
        end_dt = dt_util.parse_datetime(str(nxt["end"])) if nxt.get("end") else None
        label = nxt.get("description") or nxt.get("action") or "Active"

        if start_dt and end_dt:
            local_start = dt_util.as_local(start_dt).strftime("%H:%M")
            local_end = dt_util.as_local(end_dt).strftime("%H:%M")
            if start_dt <= now < end_dt:
                return f"Now until {local_end} — {label}"
            return f"{local_start}–{local_end} — {label}"
        return str(label)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        events = self._upcoming_events()
        recent_events = extract_planned_events(self.coordinator.normalized_past_plan)
        if not events:
            return {
                "has_upcoming_action": False,
                "is_active_now": False,
                "planned_events": [],
                "recent_events": recent_events,
            }

        nxt = events[0]
        now = dt_util.utcnow()
        start_dt = dt_util.parse_datetime(str(nxt["start"])) if nxt.get("start") else None
        end_dt = dt_util.parse_datetime(str(nxt["end"])) if nxt.get("end") else None
        is_active = bool(start_dt and end_dt and start_dt <= now < end_dt)
        mins_until = (
            0
            if is_active
            else (
                max(0, int(round((start_dt - now).total_seconds() / 60.0)))
                if start_dt
                else None
            )
        )

        return {
            "has_upcoming_action": True,
            "is_active_now": is_active,
            "next_action": nxt.get("action"),
            "description": nxt.get("description"),
            "battery_action": nxt.get("battery_action"),
            "solar_action": nxt.get("solar_action"),
            "reason": nxt.get("reason"),
            "next_start": dt_util.as_local(start_dt).isoformat() if start_dt else nxt.get("start"),
            "next_end": dt_util.as_local(end_dt).isoformat() if end_dt else nxt.get("end"),
            "minutes_until_start": mins_until,
            "duration_minutes": nxt.get("duration_minutes"),
            "start_soc_pct": nxt.get("start_soc_pct"),
            "end_soc_pct": nxt.get("end_soc_pct"),
            "avg_import_cents": nxt.get("avg_import_cents"),
            "avg_feed_in_cents": nxt.get("avg_feed_in_cents"),
            "planned_events": events,
            "recent_events": recent_events,
        }


class SmartShiftNextActionTimeSensor(SmartShiftBaseSensor):
    """Timestamp sensor for the start of the next scheduled SmartShift intervention."""

    _attr_name = "Next SmartShift Action Time"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-arrow-right"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "next_smartshift_action_time")

    @property
    def native_value(self) -> datetime | None:
        now = dt_util.utcnow()
        for ev in extract_planned_events(self.coordinator.normalized_forecast_plan):
            end_dt = dt_util.parse_datetime(str(ev["end"])) if ev.get("end") else None
            if end_dt is None or end_dt > now:
                start_dt = (
                    dt_util.parse_datetime(str(ev["start"]))
                    if ev.get("start")
                    else None
                )
                if start_dt and start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=dt_util.UTC)
                return start_dt
        return None


class SmartShiftPowerStateSensor(SmartShiftBaseSensor):
    """Sensor exposing SmartShift's live operating state and explanation."""

    _attr_name = "Operating State"
    _attr_icon = "mdi:lightning-bolt-circle"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "operating_state")

    @property
    def native_value(self) -> str:
        live = self.coordinator.live
        return (
            live.get("powerStateActionTitle")
            or live.get("powerState")
            or "unknown"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        live = self.coordinator.live
        cfg = self.coordinator.strategy_config
        auto = self.coordinator.automation_settings
        return {
            "power_state": live.get("powerState"),
            "power_state_description": live.get("powerStateDescription"),
            "power_state_action": live.get("powerStateAction"),
            "power_state_action_title": live.get("powerStateActionTitle"),
            "power_state_action_description": live.get("powerStateActionDescription"),
            "strategy_status": cfg.get("status"),
            "solver_strategy": cfg.get("solverStrategyName"),
            "strategy_profile": cfg.get("profile"),
            "activity_level": auto.get("activityLevel"),
            "home_reserve_percent": auto.get("homeReserveLevelPercent"),
            "global_killswitch": cfg.get("globalKillswitchEnabled"),
            "config_id": self.coordinator.config_id,
        }


class SmartShiftActiveOverrideSensor(SmartShiftBaseSensor):
    """Sensor showing any active manual or EV SmartShift battery override + live override cost/earnings."""

    _attr_name = "Active Override"
    _attr_icon = "mdi:hand-back-right"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "active_override")

    @property
    def native_value(self) -> str:
        eff = self.coordinator.effective_override
        if not eff:
            return "none"
        return str(eff.get("value") or "active")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        eff = self.coordinator.effective_override
        if not eff:
            return {"active": False}
        attrs: dict[str, Any] = {
            "active": True,
            "override_id": eff.get("overrideId"),
            "value": eff.get("value"),
            "state": eff.get("state"),
            "valid_from": eff.get("validFrom"),
            "valid_to": eff.get("validTo"),
            "estimated_start": eff.get("estimatedStartDate"),
            "estimated_end": eff.get("estimatedEndDate"),
            "is_ev_override": eff.get("isEvOverride"),
        }
        summary = self.coordinator.during_control_summary
        if summary:
            attrs["during_control_summary"] = summary
        return attrs


class SmartShiftBillCostSoFarSensor(SmartShiftBaseSensor):
    """Sensor exposing the current billing cycle net spend/credit and full category breakdown."""

    _attr_name = "Bill Period Cost So Far"
    _attr_native_unit_of_measurement = CURRENCY_AUD
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_icon = "mdi:receipt-text"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "bill_cost_so_far")

    @property
    def native_value(self) -> float | None:
        csf = self.coordinator.cost_so_far
        total = _dollars_to_aud(csf.get("total"))
        if total is not None:
            return total
        bill_card = (
            self.coordinator.value_metrics_cards.get("CurrentBillMetricsCard") or {}
        )
        return _dollars_to_aud(bill_card.get("currentSpendThisBillPeriodDollar"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        csf = self.coordinator.cost_so_far
        bill_card = (
            self.coordinator.value_metrics_cards.get("CurrentBillMetricsCard") or {}
        )
        recent_bill = (
            self.coordinator.value_metrics_cards.get("MostRecentBillMetricsCard") or {}
        )

        categories_out: list[dict[str, Any]] = []
        raw_cats = csf.get("categories")
        for cat in (raw_cats if isinstance(raw_cats, list) else []):
            if not isinstance(cat, dict):
                continue
            raw_items = cat.get("lineItems")
            categories_out.append(
                {
                    "title": cat.get("title"),
                    "type": cat.get("type"),
                    "total_aud": _dollars_to_aud(cat.get("total")),
                    "line_items": [
                        {
                            "description": li.get("description"),
                            "type": li.get("type"),
                            "quantity": _to_float(li.get("quantity")),
                            "unit": li.get("unit"),
                            "rate": _to_float(li.get("rate")),
                            "value_aud": _dollars_to_aud(li.get("value")),
                        }
                        for li in (raw_items if isinstance(raw_items, list) else [])
                        if isinstance(li, dict)
                    ],
                }
            )

        return {
            "period_from": csf.get("from") or bill_card.get("thisBillPeriodStartFrom"),
            "period_to": csf.get("to"),
            "duration": csf.get("duration"),
            "forecast_bill_aud": _dollars_to_aud(
                bill_card.get("forecastBillThisBillPeriodDollars")
            ),
            "avg_usage_price_cents_per_kwh": _to_float(
                bill_card.get("avgUsagePriceCentsPerKwh")
            ),
            "most_recent_bill_aud": _dollars_to_aud(
                recent_bill.get("monthlyBillDollar")
            ),
            "most_recent_bill_period": recent_bill.get("latestCompleteBillingPeriod"),
            "categories": categories_out,
        }


class SmartShiftNetworkTariffSensor(SmartShiftBaseSensor):
    """Sensor exposing the site's DNSP network tariff codes and full TOU/TOE/Block/Demand rate schedules."""

    _attr_name = "Network Tariff Schedule"
    _attr_icon = "mdi:file-document-outline"

    def __init__(self, coordinator: AmberSmartShiftCoordinator) -> None:
        super().__init__(coordinator, "network_tariff")

    @property
    def native_value(self) -> str:
        nt = self.coordinator.normalized_tariffs
        net = nt.get("network_name")
        raw_tariffs = nt.get("tariffs")
        codes = [
            str(t["code"])
            for t in (raw_tariffs if isinstance(raw_tariffs, list) else [])
            if isinstance(t, dict) and t.get("code")
        ]
        if net and codes:
            return f"{net} — {', '.join(codes)}"
        if net:
            return str(net)
        if codes:
            return ", ".join(codes)
        return "unknown"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        nt = self.coordinator.normalized_tariffs
        clean_tariffs: list[dict[str, Any]] = []
        raw_tariffs = nt.get("tariffs")
        for t in (raw_tariffs if isinstance(raw_tariffs, list) else []):
            if not isinstance(t, dict):
                continue
            item = {
                k: v
                for k, v in t.items()
                if k not in ("windows", "demand_windows")
            }
            if isinstance(t.get("windows"), list):
                item["windows"] = [
                    {
                        wk: wv
                        for wk, wv in w.items()
                        if wk not in ("raw_range", "season_ranges")
                    }
                    for w in t["windows"]
                    if isinstance(w, dict)
                ]
            if isinstance(t.get("demand_windows"), list):
                item["demand_windows"] = [
                    {
                        dk: dv
                        for dk, dv in dw.items()
                        if dk not in ("raw_range", "season_ranges")
                    }
                    for dw in t["demand_windows"]
                    if isinstance(dw, dict)
                ]
            clean_tariffs.append(item)

        return {
            "network_name": nt.get("network_name"),
            "daily_supply_charge_cents": self.coordinator.energy_and_price_summary.get(
                "daily_supply_charge_cents"
            ),
            "tariffs": clean_tariffs,
        }


class SmartShiftDeclarativeSensor(SmartShiftBaseSensor):
    """Sensor backed by a SmartShiftSensorDescription."""

    entity_description: SmartShiftSensorDescription

    def __init__(
        self,
        coordinator: AmberSmartShiftCoordinator,
        description: SmartShiftSensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is not None:
            return self.entity_description.attrs_fn(self.coordinator)
        return None
