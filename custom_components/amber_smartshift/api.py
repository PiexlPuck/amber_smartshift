"""Async GraphQL API client for Amber SmartShift (backend.amber.com.au/graphql)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import logging
from typing import TYPE_CHECKING, Any

try:
    import aiohttp
except ImportError:  # pragma: no cover - fallback for standalone CLI without aiohttp
    aiohttp = None  # type: ignore[assignment]

if TYPE_CHECKING:
    import aiohttp

from .cognito import AmberCognitoClient, CognitoAuthError, CognitoTokens
from .const import (
    AMBER_ENV,
    AMBER_GRAPHQL_URL,
    MUTATION_ADD_BATTERY_OVERRIDE,
    MUTATION_CANCEL_BATTERY_OVERRIDE,
    MUTATION_TOGGLE_SOLAR_CURTAILMENT,
    MUTATION_UPDATE_AUTOMATION_SETTINGS,
    MUTATION_UPDATE_BATTERY_OVERRIDE,
    MUTATION_UPDATE_DEVICE_SETTINGS,
    MUTATION_UPDATE_MIN_RESERVE_LEVEL,
    MUTATION_UPDATE_STRATEGY_PROFILE,
    OVERRIDE_VALUES,
    QUERY_COST_AND_EARNINGS,
    QUERY_SETTINGS_SITES,
    QUERY_SMARTSHIFT_STATE,
)

_LOGGER = logging.getLogger(__name__)


class AmberApiError(Exception):
    """Raised when an Amber GraphQL call fails."""


def _iso_utc(dt: datetime) -> str:
    """Format UTC datetime in ISO-8601 millisecond format matching JS toISOString()."""
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def normalize_plan_intervals(
    raw_intervals: list[dict[str, Any]] | None,
    max_energy_wh: float | None,
) -> list[dict[str, Any]]:
    """Flatten GraphQL SmartShift plan intervals into clean Home Assistant dicts."""
    if not raw_intervals:
        return []
    out: list[dict[str, Any]] = []
    for item in raw_intervals:
        battery_action: str | None = None
        battery_reason: str | None = None
        solar_action: str | None = None
        solar_reason: str | None = None

        for dec in item.get("actionDecisions") or []:
            tname = dec.get("__typename")
            if tname == "SmartShiftBatteryActionDecision":
                battery_action = dec.get("batteryAction")
                battery_reason = dec.get("reason")
            elif tname == "SmartShiftSolarActionDecision":
                solar_action = dec.get("solarAction")
                solar_reason = dec.get("reason")

        energy_wh = item.get("batteryEnergyWh")
        soc_pct: float | None = None
        if energy_wh is not None and max_energy_wh and max_energy_wh > 0:
            soc_pct = round((float(energy_wh) / float(max_energy_wh)) * 100.0, 1)

        out.append(
            {
                "period_start": item.get("periodStart"),
                "period_end": item.get("periodEnd"),
                "battery_action": battery_action,
                "battery_reason": battery_reason,
                "solar_action": solar_action,
                "solar_reason": solar_reason,
                "action_descriptions": item.get("actionDescriptions") or [],
                "battery_energy_wh": energy_wh,
                "projected_soc_pct": soc_pct,
                "solar_power_w": item.get("solarPowerW"),
                "load_power_w": item.get("fixedLoadPowerW"),
                "general_price_cents": item.get("generalUsagePriceCents"),
                "feed_in_price_cents": item.get("feedInPriceCents"),
            }
        )
    return out


class AmberSmartShiftApiClient:
    """Client for Amber Electric's private GraphQL SmartShift API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        cognito: AmberCognitoClient,
        email: str | None = None,
        password: str | None = None,
        on_token_refresh: Callable[[CognitoTokens], Awaitable[None] | None] | None = None,
    ) -> None:
        self._session = session
        self.cognito = cognito
        self._email = email
        self._password = password
        self._on_token_refresh = on_token_refresh

    async def async_graphql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
    ) -> dict[str, Any]:
        """Execute an authenticated GraphQL request against backend.amber.com.au/graphql."""
        id_token, refreshed = await self.cognito.async_get_valid_id_token(
            email=self._email,
            password=self._password,
        )
        if refreshed and self._on_token_refresh and self.cognito.tokens:
            res = self._on_token_refresh(self.cognito.tokens)
            if isinstance(res, Awaitable):
                await res

        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables
        if operation_name is not None:
            payload["operationName"] = operation_name

        headers = {
            "Authorization": f"Bearer {id_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        timeout_arg = (
            aiohttp.ClientTimeout(total=30) if aiohttp is not None else 30
        )

        async with self._session.post(
            AMBER_GRAPHQL_URL,
            json=payload,
            headers=headers,
            timeout=timeout_arg,
        ) as resp:
            if resp.status in (401, 403):
                # Force token refresh once on 401/403
                if self.cognito.tokens:
                    self.cognito.tokens.expires_at = 0
                id_token, _ = await self.cognito.async_get_valid_id_token(
                    email=self._email,
                    password=self._password,
                )
                if self._on_token_refresh and self.cognito.tokens:
                    res = self._on_token_refresh(self.cognito.tokens)
                    if isinstance(res, Awaitable):
                        await res
                headers["Authorization"] = f"Bearer {id_token}"
                async with self._session.post(
                    AMBER_GRAPHQL_URL,
                    json=payload,
                    headers=headers,
                    timeout=timeout_arg,
                ) as retry_resp:
                    body = await retry_resp.json(content_type=None)
                    if retry_resp.status >= 400:
                        raise CognitoAuthError(
                            f"Unauthorized GraphQL request ({retry_resp.status}): {body}"
                        )
            else:
                body = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise AmberApiError(f"HTTP {resp.status} from Amber GraphQL: {body}")

        if not isinstance(body, dict):
            raise AmberApiError(f"Unexpected non-JSON GraphQL response: {body}")

        errors = body.get("errors")
        data = body.get("data")
        if errors and not data:
            messages = "; ".join(e.get("message", str(e)) for e in errors)
            raise AmberApiError(f"GraphQL error: {messages}")
        if errors:
            _LOGGER.debug("Partial GraphQL errors alongside data: %s", errors)

        return data or {}

    async def async_get_sites(self) -> list[dict[str, Any]]:
        """Return list of customer sites with siteId, fullAddress, nmi, and status."""
        data = await self.async_graphql(
            QUERY_SETTINGS_SITES,
            variables={},
            operation_name="Settings",
        )
        settings = data.get("settings") or {}
        sites = settings.get("sites") or []
        selected = settings.get("selectedSiteId")
        if not sites and selected:
            return [{"siteId": selected, "fullAddress": selected, "siteStatus": "ACTIVE"}]
        return sites

    async def async_get_smartshift_state(self, site_id: str) -> dict[str, Any]:
        """Fetch live telemetry, 24h SmartShift plan, active overrides, and settings."""
        data = await self.async_graphql(
            QUERY_SMARTSHIFT_STATE,
            variables={
                "siteId": site_id,
                "env": AMBER_ENV,
                "showSolarPrice": False,
            },
            operation_name="SmartShiftState",
        )
        return data

    async def async_get_cost_and_earnings(self, site_id: str) -> dict[str, Any]:
        """Fetch current billing period cost breakdown (costSoFar) and weekly/monthly/lifetime earnings (valueMetrics)."""
        return await self.async_graphql(
            QUERY_COST_AND_EARNINGS,
            variables={
                "siteId": site_id,
                "weekLimit": 1,
                "weekOffset": 0,
            },
            operation_name="SmartShiftCostAndEarnings",
        )

    async def async_add_battery_override(
        self,
        site_id: str,
        config_id: str,
        override_value: str,
        duration_minutes: int = 60,
    ) -> dict[str, Any]:
        """Start a manual SmartShift battery override ('charge', 'discharge', 'preserve-charge', 'self-consume')."""
        if override_value not in OVERRIDE_VALUES:
            raise AmberApiError(
                f"Invalid override_value '{override_value}'. Expected one of {OVERRIDE_VALUES}"
            )
        now = datetime.now(timezone.utc)
        valid_from = _iso_utc(now)
        valid_to = _iso_utc(now + timedelta(minutes=max(5, int(duration_minutes))))

        data = await self.async_graphql(
            MUTATION_ADD_BATTERY_OVERRIDE,
            variables={
                "input": {
                    "siteId": site_id,
                    "configId": config_id,
                    "overrideValue": override_value,
                    "validFrom": valid_from,
                    "validTo": valid_to,
                }
            },
            operation_name="SmartShiftAddBatteryOverride",
        )
        return (data.get("smartshift") or {}).get("addBatteryOverride") or {}

    async def async_update_battery_override(
        self,
        site_id: str,
        config_id: str,
        override_id: str,
        override_value: str,
        valid_from: str,
        duration_minutes: int,
    ) -> dict[str, Any]:
        """Update an active manual SmartShift battery override."""
        now = datetime.now(timezone.utc)
        valid_to = _iso_utc(now + timedelta(minutes=max(5, int(duration_minutes))))
        data = await self.async_graphql(
            MUTATION_UPDATE_BATTERY_OVERRIDE,
            variables={
                "input": {
                    "siteId": site_id,
                    "configId": config_id,
                    "overrideId": override_id,
                    "overrideValue": override_value,
                    "validFrom": valid_from,
                    "validTo": valid_to,
                }
            },
            operation_name="SmartShiftUpdateBatteryOverride",
        )
        return (data.get("smartshift") or {}).get("updateBatteryOverride") or {}

    async def async_cancel_battery_override(
        self,
        site_id: str,
        config_id: str,
        override_id: str,
    ) -> dict[str, Any]:
        """Cancel an active manual SmartShift battery override and return to automatic SmartShift."""
        data = await self.async_graphql(
            MUTATION_CANCEL_BATTERY_OVERRIDE,
            variables={
                "input": {
                    "siteId": site_id,
                    "configId": config_id,
                    "overrideId": override_id,
                }
            },
            operation_name="SmartShiftCancelBatteryOverride",
        )
        return (data.get("smartshift") or {}).get("cancelBatteryOverride") or {}

    async def async_set_optimisation_enabled(
        self,
        site_id: str,
        config_id: str,
        enabled: bool,
    ) -> dict[str, Any]:
        """Enable or disable SmartShift battery automation (global optimisation toggle)."""
        data = await self.async_graphql(
            MUTATION_UPDATE_DEVICE_SETTINGS,
            variables={
                "input": {
                    "siteId": site_id,
                    "deviceId": config_id,
                    "optimisationEnabled": bool(enabled),
                }
            },
            operation_name="UpdateSmartShiftDeviceSettings",
        )
        return data.get("updateSmartShiftDeviceSettings") or {}

    async def async_set_solar_curtailment(
        self,
        site_id: str,
        config_id: str,
        enabled: bool,
    ) -> dict[str, Any]:
        """Enable or disable SmartShift solar curtailment."""
        data = await self.async_graphql(
            MUTATION_TOGGLE_SOLAR_CURTAILMENT,
            variables={
                "input": {
                    "siteId": site_id,
                    "configId": config_id,
                    "enabled": bool(enabled),
                }
            },
            operation_name="ToggleSolarCurtailmentStatus",
        )
        return data.get("toggleSolarCurtailmentStatus") or {}

    async def async_set_strategy_profile(
        self,
        site_id: str,
        config_id: str,
        solver_strategy_name: str,
        profile: str,
    ) -> Any:
        """Update classic SmartShift strategy profile ('conservative', 'balanced', 'aggressive')."""
        data = await self.async_graphql(
            MUTATION_UPDATE_STRATEGY_PROFILE,
            variables={
                "input": {
                    "siteId": site_id,
                    "configId": config_id,
                    "solverStrategyName": solver_strategy_name,
                    "profile": profile,
                }
            },
            operation_name="SmartshiftBatteryStrategyProfileUpdate",
        )
        return data.get("smartshiftBatteryStrategyProfileUpdate")

    async def async_set_automation_settings(
        self,
        site_id: str,
        activity_level: str,
        home_reserve_percent: int,
        outage_reserve_levels: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Update migrated SmartShift Battery Mode settings ('patient', 'balanced', 'active')."""
        data = await self.async_graphql(
            MUTATION_UPDATE_AUTOMATION_SETTINGS,
            variables={
                "siteId": site_id,
                "activityLevel": activity_level,
                "homeReserveLevelPercent": int(home_reserve_percent),
                "outageReserveLevels": outage_reserve_levels,
            },
            operation_name="UpdateSmartshiftAutomationSettings",
        )
        return (data.get("smartshift") or {}).get("automationSettingsUpdate") or {}

    async def async_set_min_reserve_level(
        self,
        site_id: str,
        config_id: str,
        entity_id: str,
        min_reserve_level: int,
    ) -> Any:
        """Update battery minimum reserve percentage for classic SmartShift configs."""
        data = await self.async_graphql(
            MUTATION_UPDATE_MIN_RESERVE_LEVEL,
            variables={
                "input": {
                    "siteId": site_id,
                    "configId": config_id,
                    "entityId": entity_id,
                    "minReserveLevel": int(min_reserve_level),
                }
            },
            operation_name="SmartShiftMinReserveLevelUpdate",
        )
        return data.get("smartshiftBatteryMinReserveLevelUpdate")
