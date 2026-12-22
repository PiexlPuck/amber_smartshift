"""DataUpdateCoordinator for Amber SmartShift."""
from __future__ import annotations

from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    AmberApiError,
    AmberSmartShiftApiClient,
    normalize_plan_intervals,
    normalize_price_windows,
    normalize_tariff_info,
)
from .cognito import CognitoAuthError
from .const import (
    CONF_SCAN_INTERVAL,
    CONF_SITE_ID,
    CONF_SITE_NAME,
    DEFAULT_OVERRIDE_DURATION_MINUTES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    NAME,
)

_LOGGER = logging.getLogger(__name__)

FINANCIAL_CACHE_TTL_SECONDS = 900  # Poll costSoFar, snapshots & valueMetrics every 15 minutes
TARIFF_CACHE_TTL_SECONDS = 21600  # Poll siteTariffInfo every 6 hours


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _as_dict(val: Any) -> dict[str, Any]:
    """Return val if it is a dict, otherwise an empty dict."""
    return val if isinstance(val, dict) else {}


def _as_dict_list(val: Any) -> list[dict[str, Any]]:
    """Normalize a single dict or list of dicts into a clean list[dict]."""
    if isinstance(val, dict):
        return [val]
    if isinstance(val, list):
        return [item for item in val if isinstance(item, dict)]
    return []


class AmberSmartShiftCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that polls Amber SmartShift live state, plan, settings, and financials."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: AmberSmartShiftApiClient,
    ) -> None:
        self.api = api
        self.site_id: str = config_entry.data[CONF_SITE_ID]
        self.site_name: str = config_entry.data.get(CONF_SITE_NAME) or self.site_id
        self.override_duration_minutes: int = DEFAULT_OVERRIDE_DURATION_MINUTES
        self._cached_financials: dict[str, Any] = {}
        self._financials_fetched_at: float = 0.0
        self._cached_tariff_info: dict[str, Any] = {}
        self._tariff_fetched_at: float = 0.0

        scan_seconds = config_entry.options.get(
            CONF_SCAN_INTERVAL,
            int(DEFAULT_SCAN_INTERVAL.total_seconds()),
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{self.site_id}",
            update_interval=timedelta(seconds=max(30, int(scan_seconds))),
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return Home Assistant DeviceInfo grouping all SmartShift entities for this site."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.site_id)},
            name=f"{NAME} ({self.site_name})",
            manufacturer="Amber Electric",
            model="SmartShift Cloud VPP",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://app.amber.com.au",
        )

    @property
    def strategy_config(self) -> dict[str, Any]:
        """Return smartshiftBatteryStrategyConfig dict."""
        return _as_dict(_as_dict(self.data).get("smartshiftBatteryStrategyConfig"))

    @property
    def smartshift_root(self) -> dict[str, Any]:
        """Return nested smartshift GraphQL object."""
        return _as_dict(_as_dict(self.data).get("smartshift"))

    @property
    def user_settings(self) -> dict[str, Any]:
        """Return smartshiftUserSettings dict."""
        return _as_dict(_as_dict(self.data).get("smartshiftUserSettings"))

    @property
    def live(self) -> dict[str, Any]:
        """Return smartshift.live telemetry dict."""
        return _as_dict(self.smartshift_root.get("live"))

    @property
    def live_metrics(self) -> dict[str, Any]:
        """Return today's cumulative SmartShiftMetricsWithInterval dict, if available."""
        lm = _as_dict(self.live.get("liveMetrics"))
        if lm.get("__typename") == "SmartShiftMetricsWithInterval":
            return lm
        return {}

    @property
    def during_control_summary(self) -> dict[str, Any]:
        """Return cost/energy summary accumulated during an active manual override."""
        info = _as_dict(self.smartshift_root.get("batteryOverridesInfo"))
        return _as_dict(info.get("duringControlSummary"))

    @property
    def cost_so_far(self) -> dict[str, Any]:
        """Return current billing cycle costSoFar breakdown dict."""
        return _as_dict(_as_dict(self.data).get("costSoFar"))

    @property
    def value_metrics(self) -> dict[str, Any]:
        """Return valueMetrics dict (weekly, monthly, and lifetime earnings/savings)."""
        return _as_dict(_as_dict(self.data).get("valueMetrics"))

    @property
    def snapshots(self) -> dict[str, Any]:
        """Return snapshots dict (periodSummary and lifetimeSavingSummary)."""
        return _as_dict(_as_dict(self.data).get("snapshots"))

    @property
    def normalized_tariffs(self) -> dict[str, Any]:
        """Return normalized siteTariffInfo dict."""
        return _as_dict(_as_dict(self.data).get("_normalized_tariffs"))

    @property
    def energy_and_price_summary(self) -> dict[str, Any]:
        """Return aggregated Grid Sent/Received kWh totals and Average Buy/Sell prices (c/kWh)."""
        return _as_dict(_as_dict(self.data).get("_energy_price_summary"))

    @property
    def value_metrics_cards(self) -> dict[str, dict[str, Any]]:
        """Return latest week's metricsCards indexed by __typename."""
        weeks = _as_dict_list(self.value_metrics.get("weeks"))
        if not weeks:
            return {}
        cards: dict[str, dict[str, Any]] = {}
        for card in _as_dict_list(weeks[0].get("metricsCards")):
            tname = card.get("__typename")
            if tname:
                # For UsageMetricsCard there may be multiple channels; keep 'general' or first
                if tname == "UsageMetricsCard" and tname in cards:
                    if str(card.get("usageChannelType", "")).lower() != "general":
                        continue
                cards[tname] = card
        return cards

    def invalidate_financial_cache(self) -> None:
        """Force the next coordinator refresh to re-fetch costSoFar, valueMetrics, and siteTariffInfo."""
        self._financials_fetched_at = 0.0
        self._tariff_fetched_at = 0.0

    def _compute_energy_and_price_summary(
        self, raw: dict[str, Any]
    ) -> dict[str, Any]:
        """Compute total power received/sent (kWh) and average buy/sell prices (c/kWh)."""
        ss = _as_dict(raw.get("smartshift"))
        live = _as_dict(ss.get("live"))
        lm = _as_dict(live.get("liveMetrics"))
        if lm.get("__typename") != "SmartShiftMetricsWithInterval":
            lm = {}

        today_import_kwh = _num(lm.get("siteImportKWh"))
        today_export_kwh = _num(lm.get("siteExportKWh"))
        today_import_cents = _num(lm.get("importCostsCents"))
        today_export_cents = _num(lm.get("exportEarningsCents"))

        today_avg_buy_cents = (
            round(today_import_cents / today_import_kwh, 2)
            if (today_import_cents is not None and today_import_kwh and today_import_kwh > 0.001)
            else None
        )
        today_avg_sell_cents = (
            round(today_export_cents / today_export_kwh, 2)
            if (today_export_cents is not None and today_export_kwh and today_export_kwh > 0.001)
            else None
        )

        # Parse costSoFar lineItems for current billing cycle kWh, $, and daily supply charges
        csf = _as_dict(raw.get("costSoFar"))
        csf_import_kwh = 0.0
        csf_import_aud = 0.0
        has_csf_import = False
        csf_export_kwh = 0.0
        csf_export_aud = 0.0
        csf_export_rate_cents: float | None = None
        has_csf_export = False
        daily_supply_cents = 0.0
        has_daily_supply = False

        for cat in _as_dict_list(csf.get("categories")):
            cat_tag = f"{cat.get('type') or ''} {cat.get('title') or ''}".lower()
            for li in _as_dict_list(cat.get("lineItems")):
                unit = str(li.get("unit") or "").strip().lower()
                qty = _num(li.get("quantity"))
                val_aud = _num(li.get("value"))
                rate = _num(li.get("rate"))
                li_tag = f"{cat_tag} {li.get('type') or ''} {li.get('description') or ''}".lower()

                if unit == "kwh" and qty is not None:
                    is_export = any(
                        w in li_tag for w in ("feed", "export", "solar", "fit")
                    )
                    if is_export:
                        has_csf_export = True
                        csf_export_kwh += abs(qty)
                        if val_aud is not None:
                            csf_export_aud += abs(val_aud)
                        if rate is not None and csf_export_rate_cents is None:
                            # rate on kWh lineItems may be in c/kWh or $/kWh
                            csf_export_rate_cents = (
                                abs(rate) * 100.0 if abs(rate) < 2.0 else abs(rate)
                            )
                    else:
                        has_csf_import = True
                        csf_import_kwh += abs(qty)
                        if val_aud is not None:
                            csf_import_aud += val_aud
                elif unit in ("day", "days"):
                    if rate is not None:
                        has_daily_supply = True
                        daily_supply_cents += rate * 100.0 if abs(rate) < 10.0 else rate
                    elif val_aud is not None and qty and qty > 0:
                        has_daily_supply = True
                        daily_supply_cents += (val_aud / qty) * 100.0

        # Parse snapshots.periodSummary (single CombinedSummary dict in Amber schema, or list of dicts)
        snaps = _as_dict(raw.get("snapshots"))
        snap_import_kwh = 0.0
        snap_import_cents = 0.0
        has_snap_import = False
        has_snap_import_cost = False
        snap_export_kwh = 0.0
        snap_export_cents = 0.0
        has_snap_export = False

        for ps in _as_dict_list(snaps.get("periodSummary")):
            ut = str(ps.get("usageType") or "").upper()
            ukwh = _num(ps.get("usageKwh"))
            ccents = _num(ps.get("costInCents"))
            if ut in ("GENERAL", "CONTROLLED_LOAD", "COMBINED", "") and ukwh is not None:
                has_snap_import = True
                snap_import_kwh += abs(ukwh)
                if ccents is not None and (ut in ("GENERAL", "CONTROLLED_LOAD") or ccents > 0):
                    has_snap_import_cost = True
                    snap_import_cents += ccents
            elif ut == "FEED_IN" and ukwh is not None:
                has_snap_export = True
                snap_export_kwh += abs(ukwh)
                if ccents is not None:
                    snap_export_cents += abs(ccents)

        lifetime_avg_buy = _num(
            _as_dict(snaps.get("lifetimeSavingSummary")).get("averagePriceInCents")
        )

        # Parse valueMetrics cards
        vm = _as_dict(raw.get("valueMetrics"))
        cards: dict[str, dict[str, Any]] = {}
        weeks = _as_dict_list(vm.get("weeks"))
        if weeks:
            for card in _as_dict_list(weeks[0].get("metricsCards")):
                tn = card.get("__typename")
                if tn:
                    if tn == "UsageMetricsCard" and tn in cards:
                        if str(card.get("usageChannelType", "")).lower() != "general":
                            continue
                    cards[tn] = card

        usage_card = cards.get("UsageMetricsCard") or {}
        fit_card = cards.get("FitMetricsCard") or {}
        sav_card = cards.get("SavingsMetricsCard") or {}
        bill_card = cards.get("CurrentBillMetricsCard") or {}

        weekly_import_kwh = _num(sav_card.get("weeklyImportKwh"))
        if weekly_import_kwh is None:
            weekly_import_kwh = _num(usage_card.get("weeklyUsageKwh1dp"))
        weekly_export_kwh = _num(fit_card.get("weeklyExportsKwh"))

        bill_import_kwh = (
            round(csf_import_kwh, 3)
            if has_csf_import
            else (round(snap_import_kwh, 3) if has_snap_import else None)
        )
        bill_export_kwh = (
            round(csf_export_kwh, 3)
            if has_csf_export
            else (round(snap_export_kwh, 3) if has_snap_export else None)
        )

        csf_avg_buy_cents = (
            round((csf_import_aud * 100.0) / csf_import_kwh, 2)
            if (has_csf_import and csf_import_kwh > 0.001 and csf_import_aud != 0)
            else None
        )
        csf_avg_sell_cents = (
            round((csf_export_aud * 100.0) / csf_export_kwh, 2)
            if (has_csf_export and csf_export_kwh > 0.001 and csf_export_aud > 0)
            else (
                round(csf_export_rate_cents, 2)
                if csf_export_rate_cents is not None
                else None
            )
        )

        snap_avg_buy_cents = (
            round(snap_import_cents / snap_import_kwh, 2)
            if (has_snap_import and has_snap_import_cost and snap_import_kwh > 0.001)
            else None
        )
        snap_avg_sell_cents = (
            round(snap_export_cents / snap_export_kwh, 2)
            if (has_snap_export and snap_export_kwh > 0.001)
            else None
        )

        bill_avg_buy = _num(bill_card.get("avgUsagePriceCentsPerKwh"))
        weekly_avg_buy = _num(usage_card.get("weeklyAvgUsagePriceCentsPerKwh"))
        monthly_avg_buy = _num(usage_card.get("monthlyAvgUsagePriceCentsPerKwh"))
        quarterly_avg_buy = _num(usage_card.get("quarterlyAvgUsagePriceCentsPerKwh"))
        half_year_avg_buy = _num(usage_card.get("halfYearAvgUsagePriceCentsPerKwh"))
        yearly_avg_buy = _num(usage_card.get("yearAvgUsagePriceCentsPerKwh"))

        weekly_avg_sell = _num(fit_card.get("weeklyAvgFitCentsPerKwh"))
        monthly_avg_sell = _num(fit_card.get("monthlyAvgFitCentsPerKwh"))
        quarterly_avg_sell = _num(fit_card.get("quarterlyAvgFitCentsPerKwh"))
        half_year_avg_sell = _num(fit_card.get("halfYearAvgFitCentsPerKwh"))
        yearly_avg_sell = _num(fit_card.get("yearAvgFitCentsPerKwh"))

        primary_avg_buy = next(
            (
                round(x, 2)
                for x in (
                    bill_avg_buy,
                    csf_avg_buy_cents,
                    monthly_avg_buy,
                    weekly_avg_buy,
                    snap_avg_buy_cents,
                    lifetime_avg_buy,
                )
                if x is not None
            ),
            None,
        )
        primary_avg_sell = next(
            (
                round(x, 2)
                for x in (
                    csf_avg_sell_cents,
                    monthly_avg_sell,
                    weekly_avg_sell,
                    snap_avg_sell_cents,
                )
                if x is not None
            ),
            None,
        )

        return {
            "today_import_kwh": round(today_import_kwh, 3) if today_import_kwh is not None else None,
            "today_export_kwh": round(today_export_kwh, 3) if today_export_kwh is not None else None,
            "today_avg_buy_cents": today_avg_buy_cents,
            "today_avg_sell_cents": today_avg_sell_cents,
            "bill_import_kwh": bill_import_kwh,
            "bill_export_kwh": bill_export_kwh,
            "snapshot_import_kwh": round(snap_import_kwh, 3) if has_snap_import else None,
            "snapshot_export_kwh": round(snap_export_kwh, 3) if has_snap_export else None,
            "weekly_import_kwh": round(weekly_import_kwh, 2) if weekly_import_kwh is not None else None,
            "weekly_export_kwh": round(weekly_export_kwh, 2) if weekly_export_kwh is not None else None,
            "primary_avg_buy_cents": primary_avg_buy,
            "primary_avg_sell_cents": primary_avg_sell,
            "bill_avg_buy_cents": round(bill_avg_buy, 2) if bill_avg_buy is not None else csf_avg_buy_cents,
            "bill_avg_sell_cents": csf_avg_sell_cents,
            "weekly_avg_buy_cents": round(weekly_avg_buy, 2) if weekly_avg_buy is not None else None,
            "monthly_avg_buy_cents": round(monthly_avg_buy, 2) if monthly_avg_buy is not None else None,
            "quarterly_avg_buy_cents": round(quarterly_avg_buy, 2) if quarterly_avg_buy is not None else None,
            "half_year_avg_buy_cents": round(half_year_avg_buy, 2) if half_year_avg_buy is not None else None,
            "yearly_avg_buy_cents": round(yearly_avg_buy, 2) if yearly_avg_buy is not None else None,
            "lifetime_avg_buy_cents": round(lifetime_avg_buy, 2) if lifetime_avg_buy is not None else None,
            "weekly_avg_sell_cents": round(weekly_avg_sell, 2) if weekly_avg_sell is not None else None,
            "monthly_avg_sell_cents": round(monthly_avg_sell, 2) if monthly_avg_sell is not None else None,
            "quarterly_avg_sell_cents": round(quarterly_avg_sell, 2) if quarterly_avg_sell is not None else None,
            "half_year_avg_sell_cents": round(half_year_avg_sell, 2) if half_year_avg_sell is not None else None,
            "yearly_avg_sell_cents": round(yearly_avg_sell, 2) if yearly_avg_sell is not None else None,
            "daily_supply_charge_cents": round(daily_supply_cents, 2) if has_daily_supply else None,
        }

    @property
    def plan(self) -> dict[str, Any]:
        """Return smartshift.plan dict."""
        return _as_dict(self.smartshift_root.get("plan"))

    @property
    def automation_settings(self) -> dict[str, Any]:
        """Return smartshift.automationSettings dict."""
        return _as_dict(self.smartshift_root.get("automationSettings"))

    @property
    def config_id(self) -> str | None:
        """Return active SmartShift battery configId required by control mutations."""
        cid = self.strategy_config.get("configId")
        if cid:
            return str(cid)
        bset = _as_dict(self.smartshift_root.get("batterySetting"))
        if bset.get("selectedConfigId"):
            return str(bset["selectedConfigId"])
        configs = _as_dict_list(bset.get("configs"))
        if configs and configs[0].get("configId"):
            return str(configs[0]["configId"])
        return None

    @property
    def effective_override(self) -> dict[str, Any] | None:
        """Return currently effective manual battery override, if any."""
        info = _as_dict(self.smartshift_root.get("batteryOverridesInfo"))
        eff = info.get("effectiveOverride")
        if isinstance(eff, dict) and eff.get("overrideId"):
            return eff
        return None

    @property
    def is_optimisation_enabled(self) -> bool:
        """Return True if SmartShift automatic battery optimisation is enabled."""
        status = str(self.strategy_config.get("status") or "").lower()
        killswitch = bool(self.strategy_config.get("globalKillswitchEnabled"))
        return status == "enabled" and not killswitch

    @property
    def normalized_forecast_plan(self) -> list[dict[str, Any]]:
        """Return normalized list of upcoming SmartShift plan intervals."""
        return _as_dict_list(_as_dict(self.data).get("_normalized_forecast"))

    @property
    def normalized_past_plan(self) -> list[dict[str, Any]]:
        """Return normalized list of recent past SmartShift plan intervals."""
        return _as_dict_list(_as_dict(self.data).get("_normalized_past"))

    @property
    def site_pricing(self) -> dict[str, Any]:
        """Return raw sitePricing GraphQL dict."""
        return _as_dict(_as_dict(self.data).get("sitePricing"))

    @property
    def price_timelines(self) -> dict[str, dict[str, Any]]:
        """Return normalized 30m and 5m price timelines keyed by channel ('GENERAL', 'FEED_IN', 'CONTROLLED_LOAD')."""
        return _as_dict(_as_dict(self.data).get("_normalized_prices"))

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch latest SmartShift state, telemetry, and 24h plan."""
        try:
            raw = await self.api.async_get_smartshift_state(self.site_id)
        except CognitoAuthError as err:
            raise ConfigEntryAuthFailed(f"Amber authentication failed: {err}") from err
        except AmberApiError as err:
            raise UpdateFailed(f"Error fetching Amber SmartShift state: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error communicating with Amber: {err}") from err

        if not isinstance(raw, dict):
            raw = {}

        ss = _as_dict(raw.get("smartshift"))
        live = _as_dict(ss.get("live"))
        plan = _as_dict(ss.get("plan"))
        max_wh = _num(live.get("batteryMaxEnergyWh"))
        fdata = _as_dict(plan.get("forecastData"))

        try:
            if fdata.get("__typename") == "PastAndForecastData":
                raw["_normalized_forecast"] = normalize_plan_intervals(
                    fdata.get("forecast"), max_wh, period_kind="forecast"
                )
                raw["_normalized_past"] = normalize_plan_intervals(
                    fdata.get("past"), max_wh, period_kind="past"
                )
            else:
                raw["_normalized_forecast"] = []
                raw["_normalized_past"] = []
        except Exception as err:
            _LOGGER.warning("Error normalizing Amber SmartShift plan intervals: %s", err)
            raw["_normalized_forecast"] = []
            raw["_normalized_past"] = []

        try:
            raw["_normalized_prices"] = normalize_price_windows(raw.get("sitePricing"))
        except Exception as err:
            _LOGGER.warning("Error normalizing Amber sitePricing timelines: %s", err)
            raw["_normalized_prices"] = {}

        now_mono = time.monotonic()
        if (
            not self._cached_financials
            or (now_mono - self._financials_fetched_at) >= FINANCIAL_CACHE_TTL_SECONDS
        ):
            try:
                fin = await self.api.async_get_cost_and_earnings(self.site_id)
                if isinstance(fin, dict) and fin:
                    self._cached_financials = fin
                    self._financials_fetched_at = now_mono
            except Exception as err:
                _LOGGER.debug(
                    "Non-fatal error fetching Amber cost/earnings metrics (using cache): %s",
                    err,
                )

        if self._cached_financials:
            raw["costSoFar"] = self._cached_financials.get("costSoFar")
            raw["valueMetrics"] = self._cached_financials.get("valueMetrics")
            raw["snapshots"] = self._cached_financials.get("snapshots")

        if (
            not self._cached_tariff_info
            or (now_mono - self._tariff_fetched_at) >= TARIFF_CACHE_TTL_SECONDS
        ):
            try:
                tinfo = await self.api.async_get_site_tariff_info(self.site_id)
                if isinstance(tinfo, dict) and tinfo:
                    self._cached_tariff_info = normalize_tariff_info(tinfo)
                    self._tariff_fetched_at = now_mono
            except Exception as err:
                _LOGGER.debug(
                    "Non-fatal error fetching Amber siteTariffInfo (using cache): %s",
                    err,
                )

        if self._cached_tariff_info:
            raw["_normalized_tariffs"] = self._cached_tariff_info

        try:
            raw["_energy_price_summary"] = self._compute_energy_and_price_summary(raw)
        except Exception as err:
            _LOGGER.warning(
                "Error computing Amber energy and price summary: %s",
                err,
                exc_info=True,
            )
            raw["_energy_price_summary"] = {}

        return raw

    async def async_trigger_override(
        self,
        override_value: str,
        duration_minutes: int | None = None,
    ) -> None:
        """Start or replace a manual SmartShift battery override, then refresh."""
        cid = self.config_id
        if not cid:
            raise AmberApiError("No SmartShift battery configId found for this site")

        dur = duration_minutes or self.override_duration_minutes
        eff = self.effective_override
        if eff and eff.get("overrideId"):
            # Cancel existing override first or update it cleanly
            try:
                await self.api.async_cancel_battery_override(
                    self.site_id, cid, str(eff["overrideId"])
                )
            except AmberApiError:
                _LOGGER.debug("Ignoring error cancelling prior override before adding new one")

        await self.api.async_add_battery_override(
            site_id=self.site_id,
            config_id=cid,
            override_value=override_value,
            duration_minutes=dur,
        )
        await self.async_request_refresh()

    async def async_cancel_override(self) -> None:
        """Cancel the active manual battery override, if any, and refresh."""
        cid = self.config_id
        eff = self.effective_override
        if not cid or not eff or not eff.get("overrideId"):
            return
        await self.api.async_cancel_battery_override(
            site_id=self.site_id,
            config_id=cid,
            override_id=str(eff["overrideId"]),
        )
        await self.async_request_refresh()
