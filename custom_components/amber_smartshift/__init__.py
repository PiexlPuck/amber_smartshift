"""The Amber SmartShift integration for Home Assistant."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import AmberSmartShiftApiClient
from .cognito import AmberCognitoClient, CognitoTokens
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_EMAIL,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_SITE_ID,
    CONF_TOKEN_EXPIRES_AT,
    DEFAULT_OVERRIDE_DURATION_MINUTES,
    DOMAIN,
    OVERRIDE_VALUES,
)
from .coordinator import AmberSmartShiftCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BUTTON,
]

SERVICE_SET_OVERRIDE = "set_battery_override"
SERVICE_CANCEL_OVERRIDE = "cancel_battery_override"
SERVICE_REFRESH_PLAN = "refresh_plan"

SCHEMA_SET_OVERRIDE = vol.Schema(
    {
        vol.Required("action"): vol.In(OVERRIDE_VALUES),
        vol.Optional(
            "duration_minutes", default=DEFAULT_OVERRIDE_DURATION_MINUTES
        ): vol.All(vol.Coerce(int), vol.Range(min=5, max=1440)),
        vol.Optional("site_id"): cv.string,
    }
)

SCHEMA_SITE_OPTIONAL = vol.Schema(
    {
        vol.Optional("site_id"): cv.string,
    }
)


def _iter_coordinators(
    hass: HomeAssistant, site_id: str | None = None
) -> list[AmberSmartShiftCoordinator]:
    entries: dict[str, AmberSmartShiftCoordinator] = hass.data.get(DOMAIN, {})
    if site_id:
        return [c for c in entries.values() if c.site_id == site_id]
    return list(entries.values())


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Amber SmartShift from a config entry."""
    session = async_get_clientsession(hass)

    initial_tokens: CognitoTokens | None = None
    if entry.data.get(CONF_ID_TOKEN) and entry.data.get(CONF_REFRESH_TOKEN):
        initial_tokens = CognitoTokens(
            id_token=entry.data[CONF_ID_TOKEN],
            access_token=entry.data.get(CONF_ACCESS_TOKEN, ""),
            refresh_token=entry.data[CONF_REFRESH_TOKEN],
            expires_at=float(entry.data.get(CONF_TOKEN_EXPIRES_AT, 0)),
        )

    cognito = AmberCognitoClient(session=session, tokens=initial_tokens)

    @callback
    def _persist_refreshed_tokens(new_tokens: CognitoTokens) -> None:
        new_data = {
            **entry.data,
            CONF_ID_TOKEN: new_tokens.id_token,
            CONF_ACCESS_TOKEN: new_tokens.access_token,
            CONF_REFRESH_TOKEN: new_tokens.refresh_token,
            CONF_TOKEN_EXPIRES_AT: new_tokens.expires_at,
        }
        hass.config_entries.async_update_entry(entry, data=new_data)

    api = AmberSmartShiftApiClient(
        session=session,
        cognito=cognito,
        email=entry.data.get(CONF_EMAIL),
        password=entry.data.get(CONF_PASSWORD),
        on_token_refresh=_persist_refreshed_tokens,
    )

    coordinator = AmberSmartShiftCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_services(hass)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


def _async_register_services(hass: HomeAssistant) -> None:
    """Register custom Home Assistant actions for SmartShift battery overrides."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_OVERRIDE):
        return

    async def _handle_set_override(call: ServiceCall) -> None:
        action: str = call.data["action"]
        duration: int = call.data["duration_minutes"]
        site_id: str | None = call.data.get("site_id")
        for coord in _iter_coordinators(hass, site_id):
            await coord.async_trigger_override(action, duration)

    async def _handle_cancel_override(call: ServiceCall) -> None:
        site_id: str | None = call.data.get("site_id")
        for coord in _iter_coordinators(hass, site_id):
            await coord.async_cancel_override()

    async def _handle_refresh_plan(call: ServiceCall) -> None:
        site_id: str | None = call.data.get("site_id")
        for coord in _iter_coordinators(hass, site_id):
            coord.invalidate_financial_cache()
            await coord.async_request_refresh()

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_OVERRIDE,
        _handle_set_override,
        schema=SCHEMA_SET_OVERRIDE,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CANCEL_OVERRIDE,
        _handle_cancel_override,
        schema=SCHEMA_SITE_OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_PLAN,
        _handle_refresh_plan,
        schema=SCHEMA_SITE_OPTIONAL,
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        domain_data: dict[str, Any] = hass.data.get(DOMAIN, {})
        domain_data.pop(entry.entry_id, None)
        if not domain_data:
            for svc in (
                SERVICE_SET_OVERRIDE,
                SERVICE_CANCEL_OVERRIDE,
                SERVICE_REFRESH_PLAN,
            ):
                if hass.services.has_service(DOMAIN, svc):
                    hass.services.async_remove(DOMAIN, svc)
    return unload_ok
