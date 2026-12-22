#!/usr/bin/env python3
"""Standalone CLI to verify Amber Cognito login and print live SmartShift plan & telemetry."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import importlib.util
import json
import os
from pathlib import Path
import sys
import types
from typing import Any
import urllib.error
import urllib.request


def _load_integration_submodules() -> tuple[Any, Any]:
    """Load cognito.py and api.py without triggering Home Assistant imports in __init__.py."""
    pkg_dir = Path(__file__).resolve().parent / "custom_components" / "amber_smartshift"
    pkg_name = "amber_smartshift_standalone"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(pkg_dir)]
    sys.modules[pkg_name] = pkg

    for sub in ("const", "cognito", "api"):
        spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.{sub}", pkg_dir / f"{sub}.py"
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"{pkg_name}.{sub}"] = mod
        spec.loader.exec_module(mod)

    return sys.modules[f"{pkg_name}.cognito"], sys.modules[f"{pkg_name}.api"]


class _StdlibResponse:
    """Minimal aiohttp-compatible response wrapper over urllib."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> _StdlibResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    async def json(self, content_type: Any = None) -> Any:
        txt = await self.text()
        return json.loads(txt) if txt else {}


class _StdlibAsyncSession:
    """Minimal aiohttp-compatible ClientSession fallback using Python stdlib urllib."""

    async def __aenter__(self) -> _StdlibAsyncSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def post(
        self,
        url: str,
        *,
        data: str | bytes | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        timeout: Any = 30,
    ) -> Any:
        timeout_sec = float(timeout) if isinstance(timeout, (int, float)) else 30.0
        if json is not None:
            import json as _json

            raw_body = _json.dumps(json).encode("utf-8")
        elif isinstance(data, str):
            raw_body = data.encode("utf-8")
        else:
            raw_body = data

        class _Ctx:
            def __init__(self) -> None:
                self._resp: _StdlibResponse | None = None

            async def __aenter__(self) -> _StdlibResponse:
                def _do_req() -> _StdlibResponse:
                    req = urllib.request.Request(
                        url,
                        data=raw_body,
                        headers=headers or {},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=timeout_sec) as r:
                            return _StdlibResponse(r.status, r.read())
                    except urllib.error.HTTPError as err:
                        return _StdlibResponse(err.code, err.read())

                self._resp = await asyncio.to_thread(_do_req)
                return self._resp

            async def __aexit__(self, *args: Any) -> None:
                return None

        return _Ctx()


def _summarize_blocks(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for iv in intervals:
        action = (
            iv.get("battery_action")
            or (iv["action_descriptions"][0] if iv.get("action_descriptions") else None)
            or "SELF_CONSUME"
        )
        if blocks and blocks[-1]["action"] == action:
            blocks[-1]["end"] = iv.get("period_end")
            blocks[-1]["end_soc"] = iv.get("projected_soc_pct")
        else:
            blocks.append(
                {
                    "start": iv.get("period_start"),
                    "end": iv.get("period_end"),
                    "action": action,
                    "reason": iv.get("battery_reason") or "",
                    "start_soc": iv.get("projected_soc_pct"),
                    "end_soc": iv.get("projected_soc_pct"),
                    "import_c": iv.get("general_price_cents"),
                    "fit_c": iv.get("feed_in_price_cents"),
                }
            )
    return blocks


async def _run() -> None:
    cognito_mod, api_mod = _load_integration_submodules()

    parser = argparse.ArgumentParser(
        description="Test Amber SmartShift GraphQL API (view live telemetry, 24h plan, or send override)."
    )
    parser.add_argument("--email", default=os.environ.get("AMBER_EMAIL"), help="Amber login email")
    parser.add_argument("--password", default=os.environ.get("AMBER_PASSWORD"), help="Amber password")
    parser.add_argument("--site-id", help="Optional siteId (auto-selects first site if omitted)")
    parser.add_argument(
        "--override",
        choices=["charge", "discharge", "preserve-charge", "self-consume", "cancel"],
        help="Optional manual battery control command to send",
    )
    parser.add_argument("--duration", type=int, default=60, help="Override duration in minutes (default: 60)")
    parser.add_argument("--raw-json", action="store_true", help="Dump full raw GraphQL JSON response")
    args = parser.parse_args()

    email = args.email or input("Amber Email: ").strip()
    password = args.password or getpass.getpass("Amber Password: ")

    try:
        import aiohttp  # type: ignore[import-not-found]

        session_cm = aiohttp.ClientSession()
    except ImportError:
        session_cm = _StdlibAsyncSession()

    async with session_cm as session:
        cognito = cognito_mod.AmberCognitoClient(session)
        try:
            await cognito.async_authenticate(email, password)
        except cognito_mod.CognitoChallengeRequired as ch:
            code = input(f"Enter verification code ({ch.challenge_name}): ").strip()
            username = ch.challenge_parameters.get("USER_ID_FOR_SRP") or email
            await cognito.async_respond_to_mfa_challenge(
                ch.challenge_name, ch.session, username, code
            )

        api = api_mod.AmberSmartShiftApiClient(
            session, cognito, email=email, password=password
        )
        sites = await api.async_get_sites()
        if not sites:
            print("No sites found on this account.")
            return

        print("\n=== Sites ===")
        for s in sites:
            print(
                f" - {s.get('siteId')}: {s.get('fullAddress')} "
                f"(NMI: {s.get('nmi')}, Status: {s.get('siteStatus')})"
            )

        site_id = args.site_id or sites[0]["siteId"]
        state = await api.async_get_smartshift_state(site_id)
        financials = await api.async_get_cost_and_earnings(site_id)
        tariff_raw = await api.async_get_site_tariff_info(site_id)

        if args.raw_json:
            print(
                json.dumps(
                    {"state": state, "financials": financials, "tariffs": tariff_raw},
                    indent=2,
                )
            )
            return

        cfg = state.get("smartshiftBatteryStrategyConfig") or {}
        ss = state.get("smartshift") or {}
        live = ss.get("live") or {}
        lm = live.get("liveMetrics") or {}
        plan = ss.get("plan") or {}
        eff = (ss.get("batteryOverridesInfo") or {}).get("effectiveOverride")

        config_id = cfg.get("configId") or (ss.get("batterySetting") or {}).get(
            "selectedConfigId"
        )

        print(f"\n=== SmartShift Live ({site_id}) ===")
        print(f"  Config ID        : {config_id}")
        print(
            f"  Automation Status: {cfg.get('status')} "
            f"(Profile: {cfg.get('profile')}, Strategy: {cfg.get('solverStrategyName')})"
        )
        print(
            f"  Operating State  : {live.get('powerState')} — "
            f"{live.get('powerStateActionTitle')} ({live.get('powerStateActionDescription')})"
        )
        print(
            f"  Battery SoC      : {live.get('stateOfChargePercentage')}% "
            f"({live.get('batteryEnergyWh')} / {live.get('batteryMaxEnergyWh')} Wh)"
        )
        print(
            f"  Power Flows      : Battery={live.get('batteryPowerW')}W | "
            f"Solar={live.get('solarPowerW')}W | Load={live.get('fixedLoadPowerW')}W | "
            f"Grid={live.get('sitePowerW')}W"
        )
        print(
            f"  Live Prices      : Import={live.get('currentGeneralUsagePrice')} c/kWh | "
            f"Feed-In={live.get('currentFeedInPrice')} c/kWh"
        )
        if lm.get("__typename") == "SmartShiftMetricsWithInterval":
            net_aud = (lm.get("totalEarningsCents") or 0) / 100.0
            imp_aud = (lm.get("importCostsCents") or 0) / 100.0
            exp_aud = (lm.get("exportEarningsCents") or 0) / 100.0
            imp_kwh = lm.get("siteImportKWh") or 0
            exp_kwh = lm.get("siteExportKWh") or 0
            avg_buy = f"{(lm.get('importCostsCents') or 0) / imp_kwh:.2f}c" if imp_kwh > 0.001 else "n/a"
            avg_sell = f"{(lm.get('exportEarningsCents') or 0) / exp_kwh:.2f}c" if exp_kwh > 0.001 else "n/a"
            print(
                f"  Today Financials : Net=${net_aud:.2f} | Received={imp_kwh} kWh (${imp_aud:.2f}, Avg Buy {avg_buy}) | "
                f"Sent={exp_kwh} kWh (${exp_aud:.2f}, Avg Sell {avg_sell})"
            )
        print(f"  Active Override  : {eff if eff else 'None (Auto)'}")

        csf = (financials or {}).get("costSoFar") or {}
        vm = (financials or {}).get("valueMetrics") or {}
        if csf or vm:
            print("\n=== Bill, Cost & SmartShift Earnings ===")
            if csf:
                print(
                    f"  Bill Cost So Far : ${csf.get('total')} "
                    f"({csf.get('from')} -> {csf.get('to')}, {csf.get('duration')})"
                )
            if vm.get("lifeTimeA4BValueDollars") is not None:
                print(f"  Lifetime Value   : ${vm.get('lifeTimeA4BValueDollars')}")
            weeks = vm.get("weeks") or []
            if weeks:
                for card in weeks[0].get("metricsCards") or []:
                    t = card.get("__typename")
                    if t == "EarningsMetricsCard":
                        print(
                            f"  Export Earnings  : Weekly=${(card.get('weeklyEarningsCents') or 0)/100:.2f} | "
                            f"Monthly=${(card.get('monthlyEarningsCents') or 0)/100:.2f}"
                        )
                    elif t == "SavingsMetricsCard":
                        print(
                            f"  Weekly Savings   : ${(card.get('weeklySavingCents') or 0)/100:.2f} "
                            f"(Last week: ${(card.get('lastWeekSavingCents') or 0)/100:.2f})"
                        )
                    elif t == "CurrentBillMetricsCard":
                        print(
                            f"  Bill Forecast    : ${card.get('forecastBillThisBillPeriodDollars')} "
                            f"(Current spend: ${card.get('currentSpendThisBillPeriodDollar')})"
                        )

        fdata = plan.get("forecastData") or {}
        if fdata.get("__typename") == "PastAndForecastData":
            forecast = api_mod.normalize_plan_intervals(
                fdata.get("forecast"), live.get("batteryMaxEnergyWh"), period_kind="forecast"
            )
            active_only = [
                iv
                for iv in forecast
                if iv.get("has_activity")
                or (
                    iv.get("battery_action")
                    and str(iv["battery_action"]).upper() not in ("SELF_CONSUME", "NONE", "IDLE")
                )
                or iv.get("solar_action")
                or iv.get("action_descriptions")
            ]
            print(
                f"\n=== Scheduled SmartShift Active Interventions ({len(active_only)} active intervals) ==="
            )
            if active_only:
                for b in _summarize_blocks(active_only):
                    print(
                        f"  ⚡ {b['start']} -> {b['end']} | {b['action']:<16} | "
                        f"SoC: {b['start_soc']}%->{b['end_soc']}% | "
                        f"Buy: {b['import_c']}c / FiT: {b['fit_c']}c | {b['reason']}"
                    )
            else:
                print("  No active charge/dispatch/preserve/curtail interventions scheduled (Self-Consume).")

            blocks = _summarize_blocks(forecast)
            print(
                f"\n=== Full 24h SmartShift Plan ({len(forecast)} intervals / {len(blocks)} blocks) ==="
            )
            for b in blocks:
                print(
                    f"  {b['start']} -> {b['end']} | {b['action']:<16} | "
                    f"SoC: {b['start_soc']}%->{b['end_soc']}% | "
                    f"Buy: {b['import_c']}c / FiT: {b['fit_c']}c | {b['reason']}"
                )
        else:
            print("\n=== Plan Data ===", fdata)

        price_channels = api_mod.normalize_price_windows(state.get("sitePricing"))
        if price_channels:
            gen_30 = (price_channels.get("GENERAL") or {}).get("timeline_30m", [])
            fit_30 = (price_channels.get("FEED_IN") or {}).get("timeline_30m", [])
            gen_5 = (price_channels.get("GENERAL") or {}).get("timeline_5m", [])
            print(
                f"\n=== Price Timelines ===\n"
                f"  Grid Import (GENERAL): {len(gen_30)} x 30m intervals, {len(gen_5)} x 5m intervals\n"
                f"  Solar/Battery (FEED_IN): {len(fit_30)} x 30m intervals"
            )

        if tariff_raw:
            from datetime import datetime as _dt

            norm_t = api_mod.normalize_tariff_info(tariff_raw)
            active_t = api_mod.evaluate_active_tariff_now(norm_t, _dt.now().astimezone())
            print(
                f"\n=== Network Tariffs ({norm_t.get('network_name')}) ===\n"
                f"  Active Import Now: {active_t.get('import_code')} [{active_t.get('import_period')}] = "
                f"{active_t.get('import_rate_cents')} c/kWh "
                f"(Demand window active: {active_t.get('in_demand_window')})\n"
                f"  Active Export Now: {active_t.get('export_code') or 'Standard'} [{active_t.get('export_period')}] = "
                f"{active_t.get('export_rate_cents')} c/kWh"
            )

        if args.override:
            if not config_id:
                print("\nCannot send override: no SmartShift configId found on site.")
                return
            if args.override == "cancel":
                if eff and eff.get("overrideId"):
                    res = await api.async_cancel_battery_override(
                        site_id, config_id, eff["overrideId"]
                    )
                    print("\nCancelled override:", res)
                else:
                    print("\nNo active override to cancel.")
            else:
                res = await api.async_add_battery_override(
                    site_id=site_id,
                    config_id=config_id,
                    override_value=args.override,
                    duration_minutes=args.duration,
                )
                print(
                    f"\nStarted '{args.override}' override for {args.duration}m:", res
                )


if __name__ == "__main__":
    asyncio.run(_run())
