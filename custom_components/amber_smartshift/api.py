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
    QUERY_SITE_TARIFF_INFO,
    QUERY_SMARTSHIFT_STATE,
)

_LOGGER = logging.getLogger(__name__)


class AmberApiError(Exception):
    """Raised when an Amber GraphQL call fails."""


def _iso_utc(dt: datetime) -> str:
    """Format UTC datetime in ISO-8601 millisecond format matching JS toISOString()."""
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def _round_opt(val: Any, ndigits: int = 2) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val), ndigits)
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


def normalize_plan_intervals(
    raw_intervals: list[dict[str, Any]] | dict[str, Any] | None,
    max_energy_wh: float | None,
    period_kind: str = "forecast",
) -> list[dict[str, Any]]:
    """Flatten GraphQL SmartShift plan intervals into clean Home Assistant timeline dicts."""
    intervals = _as_dict_list(raw_intervals)
    if not intervals:
        return []
    out: list[dict[str, Any]] = []
    for item in intervals:
        battery_action: str | None = None
        battery_reason: str | None = None
        solar_action: str | None = None
        solar_reason: str | None = None

        decisions = _as_dict_list(item.get("actionDecisions"))
        for dec in decisions:
            tname = dec.get("__typename")
            if tname == "SmartShiftBatteryActionDecision":
                battery_action = dec.get("batteryAction")
                battery_reason = dec.get("reason")
            elif tname == "SmartShiftSolarActionDecision":
                solar_action = dec.get("solarAction")
                solar_reason = dec.get("reason")

        energy_wh = _round_opt(item.get("batteryEnergyWh"), 1)
        soc_pct = _round_opt(item.get("batteryStateOfChargePercentage"), 1)
        if soc_pct is None and energy_wh is not None and max_energy_wh and max_energy_wh > 0:
            soc_pct = round((float(energy_wh) / float(max_energy_wh)) * 100.0, 1)

        raw_descs = item.get("actionDescriptions")
        descriptions = (
            [str(d) for d in raw_descs if d is not None]
            if isinstance(raw_descs, list)
            else ([str(raw_descs)] if isinstance(raw_descs, str) else [])
        )
        has_activity = item.get("hasSmartShiftActivity")
        if has_activity is None:
            has_activity = bool(decisions or descriptions)
        else:
            has_activity = bool(has_activity or decisions or descriptions)

        gen_series = _as_dict(item.get("generalUsageSeriesPriceCents"))
        fit_series = _as_dict(item.get("feedInSeriesPriceCents"))

        entry: dict[str, Any] = {
            "period_start": item.get("periodStart"),
            "period_end": item.get("periodEnd"),
            "has_activity": has_activity,
            "projected_soc_pct": soc_pct,
            "general_price_cents": _round_opt(item.get("generalUsagePriceCents"), 2),
            "feed_in_price_cents": _round_opt(item.get("feedInPriceCents"), 2),
        }
        if battery_action:
            entry["battery_action"] = battery_action
        if battery_reason:
            entry["battery_reason"] = battery_reason
        if solar_action:
            entry["solar_action"] = solar_action
        if solar_reason:
            entry["solar_reason"] = solar_reason
        if descriptions:
            entry["action_descriptions"] = descriptions
        if soc_pct is None and energy_wh is not None:
            entry["battery_energy_wh"] = energy_wh
        solar_w = _round_opt(item.get("solarPowerW"), 0)
        if solar_w:
            entry["solar_power_w"] = int(solar_w)
        load_w = _round_opt(item.get("fixedLoadPowerW"), 0)
        if load_w:
            entry["load_power_w"] = int(load_w)
        opt_gen = _round_opt(gen_series.get("optimisationPrice"), 2)
        opt_fit = _round_opt(fit_series.get("optimisationPrice"), 2)
        if opt_gen is not None and opt_gen != entry["general_price_cents"]:
            entry["opt_general_price_cents"] = opt_gen
        if opt_fit is not None and opt_fit != entry["feed_in_price_cents"]:
            entry["opt_feed_in_price_cents"] = opt_fit
        out.append(entry)
    return out


def normalize_price_windows(
    site_pricing: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Normalize sitePricing 30m and 5m meterWindows into stitched past+current+forecast timelines per channel."""
    if not isinstance(site_pricing, dict) or not site_pricing:
        return {}

    channels: dict[str, dict[str, Any]] = {}

    def _convert_period(
        p: dict[str, Any], sign: float, kind: str
    ) -> dict[str, Any]:
        raw_price = p.get("kwhPriceInCents")
        ml_price = p.get("mlKwhPriceInCents")
        prange = _as_dict(p.get("mlKwhPriceRange")) or _as_dict(p.get("kwhPriceRange"))
        p_min = prange.get("minInCents")
        p_max = prange.get("maxInCents")

        price = _round_opt(float(raw_price) * sign, 2) if raw_price is not None else None
        pred = _round_opt(float(ml_price) * sign, 2) if ml_price is not None else price
        lo = _round_opt(float(p_min) * sign, 2) if p_min is not None else None
        hi = _round_opt(float(p_max) * sign, 2) if p_max is not None else None
        if lo is not None and hi is not None and lo > hi:
            lo, hi = hi, lo

        item: dict[str, Any] = {
            "start": p.get("start"),
            "price_cents": price,
            "period": kind,
        }
        if pred is not None and pred != price:
            item["predicted_cents"] = pred
        if lo is not None:
            item["min_cents"] = lo
        if hi is not None:
            item["max_cents"] = hi
        if p.get("indicator") and str(p.get("indicator")).upper() != "NEUTRAL":
            item["indicator"] = p.get("indicator")
        if p.get("renewablePercentage") is not None and kind != "past":
            item["renewables_pct"] = _round_opt(p.get("renewablePercentage"), 0)
        if p.get("demandWindow"):
            item["demand_window"] = True
        if p.get("estimate") and kind == "current":
            item["estimate"] = True
        return item

    for res_key, field_name in (
        ("timeline_30m", "meterWindows"),
        ("timeline_5m", "fiveMinMeterWindows"),
    ):
        for win in _as_dict_list(site_pricing.get(field_name)):
            utype = str(win.get("usageType") or "").upper()
            if not utype:
                continue
            # Amber's MarketPeriod stores FEED_IN with retailer-cost sign (-1 = credit/earnings)
            sign = -1.0 if utype == "FEED_IN" else 1.0
            ch = channels.setdefault(
                utype,
                {
                    "forecast_info": None,
                    "current": None,
                    "timeline_30m": [],
                    "timeline_5m": [],
                },
            )
            if win.get("forecastInformation") and not ch["forecast_info"]:
                ch["forecast_info"] = win.get("forecastInformation")

            stitched: list[dict[str, Any]] = []
            prev_list = _as_dict_list(win.get("previousPeriods"))
            # Keep last 10 previous 30m (5h) / 6 previous 5m (30m) so total sensor attrs stay well under HA's 16KB limit
            max_prev = 10 if res_key == "timeline_30m" else 6
            for p in prev_list[-max_prev:]:
                stitched.append(_convert_period(p, sign, "past"))

            cur = win.get("currentPeriod")
            if isinstance(cur, dict):
                cur_item = _convert_period(cur, sign, "current")
                stitched.append(cur_item)
                if res_key == "timeline_30m" or ch["current"] is None:
                    ch["current"] = cur_item

            for p in _as_dict_list(win.get("forecastPeriods")):
                stitched.append(_convert_period(p, sign, "forecast"))

            ch[res_key] = stitched

    return channels


def _fmt_hhmm(hm: dict[str, Any] | None) -> str | None:
    if not isinstance(hm, dict) or hm.get("hour") is None:
        return None
    return f"{int(hm['hour']):02d}:{int(hm.get('minute') or 0):02d}"


def _fmt_time_range(rng: dict[str, Any] | None) -> str:
    if not isinstance(rng, dict):
        return "00:00-24:00"
    start = _fmt_hhmm(rng.get("from"))
    end = _fmt_hhmm(rng.get("to"))
    if not start or not end:
        return "00:00-24:00"
    return f"{start}-{end}"


def _date_in_season_ranges(
    now_local: datetime, ranges: list[dict[str, Any]] | dict[str, Any] | None
) -> bool:
    """Return True if local month/day falls inside any of the season date ranges (handles year wrap like Nov-Mar)."""
    range_list = _as_dict_list(ranges)
    if not range_list:
        return True
    cur_md = (now_local.month, now_local.day)
    for r in range_list:
        fr = _as_dict(r.get("from"))
        to = _as_dict(r.get("to"))
        if not (fr.get("month") and to.get("month")):
            return True
        start_md = (int(fr["month"]), int(fr.get("day") or 1))
        end_md = (int(to["month"]), int(to.get("day") or 31))
        if start_md <= end_md:
            if start_md <= cur_md <= end_md:
                return True
        else:
            # Wraps across New Year (e.g., Dec 1 -> Feb 28)
            if cur_md >= start_md or cur_md <= end_md:
                return True
    return False


def _day_matches(now_local: datetime, day_type: str | None) -> tuple[bool, int]:
    """Return (matches, specificity_score) for a tariff day rule ('weekday', 'weekend', 'allWeek', 'default')."""
    d = str(day_type or "allWeek").strip()
    dl = d.lower()
    is_weekend = now_local.weekday() >= 5
    if dl == "allweek":
        return True, 1
    if dl in ("weekday", "workday", "weekdays"):
        return (not is_weekend), 3
    if dl in ("weekend", "weekendholiday", "weekends"):
        return is_weekend, 3
    if dl == "default":
        return True, 0
    # Specific weekday names
    wday_names = (
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    )
    if dl in wday_names:
        return (now_local.weekday() == wday_names.index(dl)), 4
    return False, 0


def _time_in_range(now_local: datetime, rng: dict[str, Any] | None) -> tuple[bool, bool]:
    """Return (matches, has_explicit_range) for a tariff time-of-day window."""
    if not isinstance(rng, dict):
        return True, False
    fr = _as_dict(rng.get("from"))
    to = _as_dict(rng.get("to"))
    if fr.get("hour") is None or to.get("hour") is None:
        return True, False
    cur_m = now_local.hour * 60 + now_local.minute
    start_m = int(fr["hour"]) * 60 + int(fr.get("minute") or 0)
    end_m = int(to["hour"]) * 60 + int(to.get("minute") or 0)
    if end_m == 0 and int(to["hour"]) == 0 and start_m > 0:
        end_m = 24 * 60
    if start_m == end_m:
        return True, True
    if start_m < end_m:
        return (start_m <= cur_m < end_m), True
    # Overnight window (e.g. 22:00 -> 07:00)
    return (cur_m >= start_m or cur_m < end_m), True


def normalize_tariff_info(
    raw_tariff_info: dict[str, Any] | None,
) -> dict[str, Any]:
    """Normalize siteTariffInfo into clean structured schedules for Home Assistant."""
    if not isinstance(raw_tariff_info, dict) or not raw_tariff_info:
        return {}

    network_name = raw_tariff_info.get("networkName")
    formatted_tariffs: list[dict[str, Any]] = []

    for t in _as_dict_list(raw_tariff_info.get("tariffs")):
        tname = t.get("__typename") or ""
        entry: dict[str, Any] = {
            "kind": tname,
            "code": t.get("code"),
            "type": t.get("type"),
            "description": t.get("description"),
            "has_demand": bool(t.get("hasDemand")),
        }

        if tname == "GeneralTariff":
            entry["flat_price_cents_per_kwh"] = _round_opt(t.get("priceKWH"), 3)
        elif tname == "BlockTariff":
            entry["blocks"] = [
                {
                    "block": b.get("block"),
                    "price_cents_per_kwh": _round_opt(b.get("priceKWH"), 3),
                    "threshold": b.get("threshold"),
                }
                for b in _as_dict_list(t.get("blocks"))
            ]
        elif tname in ("TOUTariff", "TOETariff"):
            season_key = "tou" if tname == "TOUTariff" else "toe"
            windows: list[dict[str, Any]] = []
            for s in _as_dict_list(t.get(season_key)):
                s_name = s.get("season") or "allSeasons"
                s_ranges = s.get("range")
                day_groups = _as_dict_list(s.get("rules"))
                for day_group in day_groups:
                    d_name = day_group.get("day") or "allWeek"
                    for rule in _as_dict_list(day_group.get("rules")):
                        windows.append(
                            {
                                "season": s_name,
                                "season_ranges": s_ranges,
                                "day": d_name,
                                "period": rule.get("period") or "default",
                                "window": _fmt_time_range(rule.get("range")),
                                "raw_range": rule.get("range"),
                                "price_cents_per_kwh": _round_opt(
                                    rule.get("priceKWH"), 3
                                ),
                            }
                        )
            entry["windows"] = windows

        demand_windows: list[dict[str, Any]] = []
        for ds in _as_dict_list(t.get("demand")):
            s_name = ds.get("season") or "allSeasons"
            s_ranges = ds.get("range")
            for day_group in _as_dict_list(ds.get("rules")):
                d_name = day_group.get("day") or "allWeek"
                for rule in _as_dict_list(day_group.get("rules")):
                    period = str(rule.get("period") or "peak")
                    if period.lower() == "none":
                        continue
                    demand_windows.append(
                        {
                            "season": s_name,
                            "season_ranges": s_ranges,
                            "day": d_name,
                            "period": period,
                            "window": _fmt_time_range(rule.get("range")),
                            "raw_range": rule.get("range"),
                            "price_cents_per_kw": _round_opt(
                                rule.get("pricePerKW"), 3
                            ),
                            "unit": rule.get("unit"),
                            "rate_period": rule.get("ratePeriod"),
                        }
                    )
        if demand_windows:
            entry["demand_windows"] = demand_windows

        formatted_tariffs.append(entry)

    return {
        "network_name": network_name,
        "tariffs": formatted_tariffs,
    }


def evaluate_active_tariff_now(
    normalized_tariffs: dict[str, Any],
    now_local: datetime,
) -> dict[str, Any]:
    """Evaluate active import rate, export (two-way) rate, and demand window at now_local."""
    normalized_tariffs = _as_dict(normalized_tariffs)
    result: dict[str, Any] = {
        "network_name": normalized_tariffs.get("network_name"),
        "import_code": None,
        "import_type": None,
        "import_description": None,
        "import_period": None,
        "import_rate_cents": None,
        "export_code": None,
        "export_period": "none",
        "export_rate_cents": 0.0,
        "has_two_way_export_tariff": False,
        "in_demand_window": False,
        "demand_period": None,
        "demand_rate_cents_per_kw": None,
        "demand_unit": None,
        "demand_rate_period": None,
    }

    for t in _as_dict_list(normalized_tariffs.get("tariffs")):
        ttype = str(t.get("type") or "")
        kind = t.get("kind")

        # Check demand windows on any active primary/export tariff
        for dw in _as_dict_list(t.get("demand_windows")):
            if str(dw.get("period") or "").lower() == "none":
                continue
            if not _date_in_season_ranges(now_local, dw.get("season_ranges")):
                continue
            d_ok, _ = _day_matches(now_local, dw.get("day"))
            if not d_ok:
                continue
            t_ok, _ = _time_in_range(now_local, dw.get("raw_range"))
            if t_ok and (dw.get("price_cents_per_kw") or 0) > 0:
                result["in_demand_window"] = True
                result["demand_period"] = dw.get("period")
                result["demand_rate_cents_per_kw"] = dw.get("price_cents_per_kw")
                result["demand_unit"] = dw.get("unit")
                result["demand_rate_period"] = dw.get("rate_period")

        # Export / Time-of-Export tariff
        if kind == "TOETariff" or ttype == "timeOfExport":
            result["has_two_way_export_tariff"] = True
            result["export_code"] = t.get("code")
            best_score = -1
            for w in _as_dict_list(t.get("windows")):
                s_ranges = w.get("season_ranges")
                if not _date_in_season_ranges(now_local, s_ranges):
                    continue
                d_ok, d_score = _day_matches(now_local, w.get("day"))
                if not d_ok:
                    continue
                t_ok, explicit_t = _time_in_range(now_local, w.get("raw_range"))
                if not t_ok:
                    continue
                s_score = 2 if s_ranges else (0 if w.get("season") == "default" else 1)
                p_score = 0 if w.get("period") == "default" else 2
                score = s_score * 100 + d_score * 10 + (5 if explicit_t else 0) + p_score
                if score > best_score:
                    best_score = score
                    raw_rate = w.get("price_cents_per_kwh") or 0.0
                    period = str(w.get("period") or "free")
                    # In Amber TOE: exportCharge is a charge (negative impact on FiT), exportReward is a credit
                    signed_rate = -abs(raw_rate) if period == "exportCharge" else raw_rate
                    result["export_period"] = period
                    result["export_rate_cents"] = round(signed_rate, 3)
            if best_score < 0:
                result["export_period"] = "free"
                result["export_rate_cents"] = 0.0
            continue

        # Skip controlledLoad or pure feedIn when selecting primary general import tariff
        if ttype in ("controlledLoad", "controlledLoadTimeOfUse", "feedIn", "premiumFeedIn"):
            continue

        if result["import_code"] is None:
            result["import_code"] = t.get("code")
            result["import_type"] = ttype or kind
            result["import_description"] = t.get("description")

            if kind == "GeneralTariff":
                result["import_period"] = "flat"
                result["import_rate_cents"] = t.get("flat_price_cents_per_kwh")
            elif kind == "BlockTariff":
                blocks = _as_dict_list(t.get("blocks"))
                result["import_period"] = "block_1"
                result["import_rate_cents"] = (
                    blocks[0].get("price_cents_per_kwh") if blocks else None
                )
            elif kind == "TOUTariff":
                best_score = -1
                for w in _as_dict_list(t.get("windows")):
                    s_ranges = w.get("season_ranges")
                    if not _date_in_season_ranges(now_local, s_ranges):
                        continue
                    d_ok, d_score = _day_matches(now_local, w.get("day"))
                    if not d_ok:
                        continue
                    t_ok, explicit_t = _time_in_range(now_local, w.get("raw_range"))
                    if not t_ok:
                        continue
                    s_score = 2 if s_ranges else (0 if w.get("season") == "default" else 1)
                    p_score = 0 if w.get("period") == "default" else 2
                    score = s_score * 100 + d_score * 10 + (5 if explicit_t else 0) + p_score
                    if score > best_score:
                        best_score = score
                        result["import_period"] = w.get("period")
                        result["import_rate_cents"] = w.get("price_cents_per_kwh")

    return result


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
            err_items = errors if isinstance(errors, list) else [errors]
            messages = "; ".join(
                e.get("message", str(e)) if isinstance(e, dict) else str(e)
                for e in err_items
            )
            raise AmberApiError(f"GraphQL error: {messages}")
        if errors:
            _LOGGER.debug("Partial GraphQL errors alongside data: %s", errors)

        return _as_dict(data)

    async def async_get_sites(self) -> list[dict[str, Any]]:
        """Return list of customer sites with siteId, fullAddress, nmi, and status."""
        data = await self.async_graphql(
            QUERY_SETTINGS_SITES,
            variables={},
            operation_name="Settings",
        )
        settings = _as_dict(data.get("settings"))
        sites = _as_dict_list(settings.get("sites"))
        selected = settings.get("selectedSiteId")
        if not sites and selected:
            return [{"siteId": selected, "fullAddress": selected, "siteStatus": "ACTIVE"}]
        return sites

    async def async_get_smartshift_state(self, site_id: str) -> dict[str, Any]:
        """Fetch live telemetry, 24h SmartShift plan, full price timelines, active overrides, and settings."""
        data = await self.async_graphql(
            QUERY_SMARTSHIFT_STATE,
            variables={
                "siteId": site_id,
                "env": AMBER_ENV,
                "showSolarPrice": True,
                "numberOfPrevFiveMinPeriods": 12,
            },
            operation_name="SmartShiftState",
        )
        return data

    async def async_get_cost_and_earnings(self, site_id: str) -> dict[str, Any]:
        """Fetch current billing period cost breakdown (costSoFar), snapshots, and earnings (valueMetrics)."""
        return await self.async_graphql(
            QUERY_COST_AND_EARNINGS,
            variables={
                "siteId": site_id,
                "weekLimit": 1,
                "weekOffset": 0,
            },
            operation_name="SmartShiftCostAndEarnings",
        )

    async def async_get_site_tariff_info(self, site_id: str) -> dict[str, Any]:
        """Fetch DNSP network tariff schedules (General, TOU, Time-of-Export, Block, and Demand rules)."""
        data = await self.async_graphql(
            QUERY_SITE_TARIFF_INFO,
            variables={"siteId": site_id},
            operation_name="SiteTariffInfo",
        )
        return _as_dict(data.get("siteTariffInfo"))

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
