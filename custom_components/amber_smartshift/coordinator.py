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

FINANCIAL_CACHE_TTL_SECONDS = 900  # Poll costSoFar & valueMetrics every 15 minutes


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
        return (self.data or {}).get("smartshiftBatteryStrategyConfig") or {}

    @property
    def smartshift_root(self) -> dict[str, Any]:
        """Return nested smartshift GraphQL object."""
        return (self.data or {}).get("smartshift") or {}

    @property
    def user_settings(self) -> dict[str, Any]:
        """Return smartshiftUserSettings dict."""
        return (self.data or {}).get("smartshiftUserSettings") or {}

    @property
    def live(self) -> dict[str, Any]:
        """Return smartshift.live telemetry dict."""
        return self.smartshift_root.get("live") or {}

    @property
    def live_metrics(self) -> dict[str, Any]:
        """Return today's cumulative SmartShiftMetricsWithInterval dict, if available."""
        lm = self.live.get("liveMetrics") or {}
        if lm.get("__typename") == "SmartShiftMetricsWithInterval":
            return lm
        return {}

    @property
    def during_control_summary(self) -> dict[str, Any]:
        """Return cost/energy summary accumulated during an active manual override."""
        info = self.smartshift_root.get("batteryOverridesInfo") or {}
        summary = info.get("duringControlSummary")
        return summary if isinstance(summary, dict) else {}

    @property
    def cost_so_far(self) -> dict[str, Any]:
        """Return current billing cycle costSoFar breakdown dict."""
        return (self.data or {}).get("costSoFar") or {}

    @property
    def value_metrics(self) -> dict[str, Any]:
        """Return valueMetrics dict (weekly, monthly, and lifetime earnings/savings)."""
        return (self.data or {}).get("valueMetrics") or {}

    @property
    def value_metrics_cards(self) -> dict[str, dict[str, Any]]:
        """Return latest week's metricsCards indexed by __typename."""
        weeks = self.value_metrics.get("weeks") or []
        if not weeks:
            return {}
        cards: dict[str, dict[str, Any]] = {}
        for card in weeks[0].get("metricsCards") or []:
            tname = card.get("__typename")
            if tname:
                # For UsageMetricsCard there may be multiple channels; keep 'general' or first
                if tname == "UsageMetricsCard" and tname in cards:
                    if str(card.get("usageChannelType", "")).lower() != "general":
                        continue
                cards[tname] = card
        return cards

    def invalidate_financial_cache(self) -> None:
        """Force the next coordinator refresh to re-fetch costSoFar and valueMetrics."""
        self._financials_fetched_at = 0.0

    @property
    def plan(self) -> dict[str, Any]:
        """Return smartshift.plan dict."""
        return self.smartshift_root.get("plan") or {}

    @property
    def automation_settings(self) -> dict[str, Any]:
        """Return smartshift.automationSettings dict."""
        return self.smartshift_root.get("automationSettings") or {}

    @property
    def config_id(self) -> str | None:
        """Return active SmartShift battery configId required by control mutations."""
        cid = self.strategy_config.get("configId")
        if cid:
            return str(cid)
        bset = self.smartshift_root.get("batterySetting") or {}
        if bset.get("selectedConfigId"):
            return str(bset["selectedConfigId"])
        configs = bset.get("configs") or []
        if configs and configs[0].get("configId"):
            return str(configs[0]["configId"])
        return None

    @property
    def effective_override(self) -> dict[str, Any] | None:
        """Return currently effective manual battery override, if any."""
        info = self.smartshift_root.get("batteryOverridesInfo") or {}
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
        return (self.data or {}).get("_normalized_forecast", [])

    @property
    def normalized_past_plan(self) -> list[dict[str, Any]]:
        """Return normalized list of recent past SmartShift plan intervals."""
        return (self.data or {}).get("_normalized_past", [])

    @property
    def site_pricing(self) -> dict[str, Any]:
        """Return raw sitePricing GraphQL dict."""
        return (self.data or {}).get("sitePricing") or {}

    @property
    def price_timelines(self) -> dict[str, dict[str, Any]]:
        """Return normalized 30m and 5m price timelines keyed by channel ('GENERAL', 'FEED_IN', 'CONTROLLED_LOAD')."""
        return (self.data or {}).get("_normalized_prices", {})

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

        ss = raw.get("smartshift") or {}
        live = ss.get("live") or {}
        plan = ss.get("plan") or {}
        max_wh = live.get("batteryMaxEnergyWh")
        fdata = plan.get("forecastData") or {}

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

        raw["_normalized_prices"] = normalize_price_windows(raw.get("sitePricing"))

        now_mono = time.monotonic()
        if (
            not self._cached_financials
            or (now_mono - self._financials_fetched_at) >= FINANCIAL_CACHE_TTL_SECONDS
        ):
            try:
                fin = await self.api.async_get_cost_and_earnings(self.site_id)
                if fin:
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
