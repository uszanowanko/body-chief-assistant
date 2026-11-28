"""Config flow for Body Chief."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_AUTO_PICK,
    CONF_AUTO_PICK_LEAD,
    CONF_CLERK_CLIENT_TOKEN,
    CONF_CLERK_SESSION_ID,
    CONF_EXCLUDE_ALLERGENS,
    CONF_EXCLUDE_WORDS,
    CONF_LEGACY_PASSWORD,
    CONF_PREFER_WORDS,
    DEFAULT_AUTO_PICK_LEAD,
    DOMAIN,
)
from .gateway import ClerkSession, GatewayAuthError, GatewayCodeRequired, GatewayError

CONF_CODE = "code"

PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
    }
)
STEP_CODE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CODE): TextSelector(
            TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="one-time-code")
        )
    }
)


class BodyChiefConfigFlow(ConfigFlow, domain=DOMAIN):
    """Sign in to the Body Chief shop (e-mail + password, maybe an e-mail code)."""

    VERSION = 2

    def __init__(self) -> None:
        self._username = ""
        self._password = ""
        self._clerk: ClerkSession | None = None
        self._pending: GatewayCodeRequired | None = None

    async def _async_sign_in(self, username: str, password: str) -> str | None:
        """Return an error key, ``"code"`` when a one-time code is needed, or None."""
        self._username, self._password = username, password
        self._clerk = ClerkSession(async_get_clientsession(self.hass), username, password)
        try:
            await self._clerk.async_sign_in()
        except GatewayCodeRequired as pending:
            self._pending = pending
            return CONF_CODE
        except GatewayAuthError:
            return "invalid_auth"
        except GatewayError:
            return "cannot_connect"
        return None

    def _token_data(self) -> dict[str, Any]:
        assert self._clerk is not None
        return {
            CONF_CLERK_CLIENT_TOKEN: self._clerk.state.client_token,
            CONF_CLERK_SESSION_ID: self._clerk.state.session_id,
        }

    async def _async_finish(self) -> ConfigFlowResult:
        if self.source == "reauth":
            entry = self._get_reauth_entry()
            updates = {CONF_PASSWORD: self._password, **self._token_data()}
            if CONF_LEGACY_PASSWORD not in entry.data:
                updates[CONF_LEGACY_PASSWORD] = entry.data.get(CONF_PASSWORD)
            return self.async_update_reload_and_abort(entry, data_updates=updates)
        return self.async_create_entry(
            title=self._username,
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                # Accounts were migrated with their passwords; the old system
                # is simply ignored once it stops accepting the login.
                CONF_LEGACY_PASSWORD: self._password,
                **self._token_data(),
            },
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            await self.async_set_unique_id(username.lower())
            self._abort_if_unique_id_configured()
            error = await self._async_sign_in(username, user_input[CONF_PASSWORD])
            if error == CONF_CODE:
                return await self.async_step_code()
            if error is None:
                return await self._async_finish()
            errors["base"] = error
        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Clerk asked for a one-time code sent by e-mail (new device)."""
        assert self._pending is not None and self._clerk is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._clerk.async_submit_code(
                    self._pending.sign_in_id,
                    self._pending.client_token,
                    self._pending.strategy,
                    user_input[CONF_CODE].strip(),
                )
            except GatewayAuthError:
                errors["base"] = "invalid_code"
            except GatewayError:
                errors["base"] = "cannot_connect"
            else:
                return await self._async_finish()
        return self.async_show_form(
            step_id="code",
            data_schema=STEP_CODE_SCHEMA,
            description_placeholders={"email": self._pending.hint or self._username},
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Handle an expired or rejected session."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password again."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._async_sign_in(entry.data[CONF_USERNAME], user_input[CONF_PASSWORD])
            if error == CONF_CODE:
                return await self.async_step_code()
            if error is None:
                return await self._async_finish()
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            description_placeholders={CONF_USERNAME: entry.data[CONF_USERNAME]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return BodyChiefOptionsFlow()


class BodyChiefOptionsFlow(OptionsFlow):
    """Auto-pick and the healthy-eating rules used for suggestions."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        opts = self.config_entry.options
        text = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        schema = vol.Schema(
            {
                vol.Optional(CONF_AUTO_PICK, default=opts.get(CONF_AUTO_PICK, True)): (
                    BooleanSelector()
                ),
                vol.Optional(
                    CONF_AUTO_PICK_LEAD,
                    default=opts.get(CONF_AUTO_PICK_LEAD, DEFAULT_AUTO_PICK_LEAD),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=2,
                        max=180,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_EXCLUDE_ALLERGENS,
                    description={"suggested_value": opts.get(CONF_EXCLUDE_ALLERGENS, "")},
                ): text,
                vol.Optional(
                    CONF_EXCLUDE_WORDS,
                    description={"suggested_value": opts.get(CONF_EXCLUDE_WORDS, "")},
                ): text,
                vol.Optional(
                    CONF_PREFER_WORDS,
                    description={"suggested_value": opts.get(CONF_PREFER_WORDS, "")},
                ): text,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
