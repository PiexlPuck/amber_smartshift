"""Config flow for Amber SmartShift integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import AmberApiError, AmberSmartShiftApiClient
from .cognito import (
    AmberCognitoClient,
    CognitoAuthError,
    CognitoChallengeRequired,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_EMAIL,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_SITE_ID,
    CONF_SITE_NAME,
    CONF_TOKEN_EXPIRES_AT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class AmberSmartShiftConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Amber SmartShift."""

    VERSION = 1

    def __init__(self) -> None:
        self._email: str = ""
        self._password: str = ""
        self._cognito: AmberCognitoClient | None = None
        self._challenge_name: str = ""
        self._challenge_session: str = ""
        self._challenge_username: str = ""
        self._sites: list[dict[str, Any]] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return options flow handler."""
        return AmberSmartShiftOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: Ask for Amber account email and password."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip()
            self._password = user_input[CONF_PASSWORD]
            session = async_get_clientsession(self.hass)
            self._cognito = AmberCognitoClient(session)

            try:
                await self._cognito.async_authenticate(self._email, self._password)
                return await self._async_fetch_sites_and_continue()
            except CognitoChallengeRequired as challenge:
                self._challenge_name = challenge.challenge_name
                self._challenge_session = challenge.session
                self._challenge_username = (
                    challenge.challenge_parameters.get("USER_ID_FOR_SRP")
                    or self._email
                )
                return await self.async_step_mfa()
            except CognitoAuthError as err:
                _LOGGER.warning("Amber Cognito authentication failed: %s", err)
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("Unexpected error during Amber authentication")
                errors["base"] = "cannot_connect"

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._email): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.EMAIL)
                ),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optional Step 1b: Handle MFA / OTP code if enabled on the account."""
        errors: dict[str, str] = {}

        if user_input is not None and self._cognito is not None:
            try:
                await self._cognito.async_respond_to_mfa_challenge(
                    challenge_name=self._challenge_name,
                    session=self._challenge_session,
                    username=self._challenge_username,
                    code=user_input["code"],
                )
                return await self._async_fetch_sites_and_continue()
            except CognitoAuthError as err:
                _LOGGER.warning("Amber MFA verification failed: %s", err)
                errors["base"] = "invalid_mfa"
            except Exception:
                _LOGGER.exception("Unexpected error during Amber MFA verification")
                errors["base"] = "cannot_connect"

        schema = vol.Schema(
            {
                vol.Required("code"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                )
            }
        )
        return self.async_show_form(
            step_id="mfa",
            data_schema=schema,
            errors=errors,
            description_placeholders={"challenge": self._challenge_name},
        )

    async def _async_fetch_sites_and_continue(self) -> ConfigFlowResult:
        """Fetch customer sites after authentication and either create entry or ask to pick site."""
        assert self._cognito is not None
        session = async_get_clientsession(self.hass)
        api = AmberSmartShiftApiClient(
            session=session,
            cognito=self._cognito,
            email=self._email,
            password=self._password,
        )
        try:
            self._sites = await api.async_get_sites()
        except (AmberApiError, CognitoAuthError) as err:
            _LOGGER.error("Failed to fetch Amber sites: %s", err)
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_EMAIL, default=self._email): str,
                        vol.Required(CONF_PASSWORD): str,
                    }
                ),
                errors={"base": "cannot_connect"},
            )

        if not self._sites:
            return self.async_abort(reason="no_sites")

        if len(self._sites) == 1:
            return await self._async_create_site_entry(self._sites[0])

        return await self.async_step_site()

    async def async_step_site(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: Select which Amber site to configure when account has multiple NMIs."""
        if user_input is not None:
            chosen_id = user_input[CONF_SITE_ID]
            chosen = next(
                (s for s in self._sites if s.get("siteId") == chosen_id),
                {"siteId": chosen_id, "fullAddress": chosen_id},
            )
            return await self._async_create_site_entry(chosen)

        options = [
            SelectOptionDict(
                value=str(s["siteId"]),
                label=(
                    f"{s.get('siteName') or s.get('fullAddress') or s['siteId']} "
                    f"({s.get('nmi') or s.get('siteStatus') or 'Site'})"
                ),
            )
            for s in self._sites
            if s.get("siteId")
        ]
        schema = vol.Schema(
            {
                vol.Required(CONF_SITE_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(step_id="site", data_schema=schema)

    async def _async_create_site_entry(self, site: dict[str, Any]) -> ConfigFlowResult:
        """Create the ConfigEntry with persisted Cognito tokens."""
        assert self._cognito is not None and self._cognito.tokens is not None
        site_id = str(site["siteId"])
        site_name = (
            site.get("siteName")
            or site.get("fullAddress")
            or site.get("nmi")
            or site_id
        )

        await self.async_set_unique_id(f"{DOMAIN}_{site_id}")
        self._abort_if_unique_id_configured()

        tokens = self._cognito.tokens
        data = {
            CONF_EMAIL: self._email,
            CONF_PASSWORD: self._password,
            CONF_SITE_ID: site_id,
            CONF_SITE_NAME: site_name,
            CONF_ID_TOKEN: tokens.id_token,
            CONF_ACCESS_TOKEN: tokens.access_token,
            CONF_REFRESH_TOKEN: tokens.refresh_token,
            CONF_TOKEN_EXPIRES_AT: tokens.expires_at,
        }
        return self.async_create_entry(
            title=f"Amber SmartShift ({site_name})",
            data=data,
        )


class AmberSmartShiftOptionsFlow(OptionsFlow):
    """Options flow to configure polling interval."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage polling options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_interval = self._entry.options.get(
            CONF_SCAN_INTERVAL,
            int(DEFAULT_SCAN_INTERVAL.total_seconds()),
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current_interval): NumberSelector(
                    NumberSelectorConfig(
                        min=30,
                        max=600,
                        step=15,
                        unit_of_measurement="seconds",
                        mode=NumberSelectorMode.BOX,
                    )
                )
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
