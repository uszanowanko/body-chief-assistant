"""Tests for the Body Chief config flow (new shop: e-mail + password, maybe a code)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bodychief.const import (
    CONF_AUTO_PICK,
    CONF_AUTO_PICK_LEAD,
    CONF_CLERK_CLIENT_TOKEN,
    CONF_CLERK_SESSION_ID,
    CONF_EXCLUDE_WORDS,
    CONF_LEGACY_PASSWORD,
    DOMAIN,
)
from custom_components.bodychief.gateway import (
    ClerkSession,
    GatewayAuthError,
    GatewayCodeRequired,
    GatewayError,
)

USER_INPUT = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "hunter2"}


def _signed_in(self: ClerkSession) -> None:
    self.state.client_token = "client-token"
    self.state.session_id = "sess_1"


def _patch_sign_in(side_effect=None):
    async def _sign_in(self: ClerkSession) -> None:
        if side_effect is not None:
            raise side_effect
        _signed_in(self)

    return patch.object(ClerkSession, "async_sign_in", _sign_in)


def _patch_code(side_effect=None):
    async def _submit(self: ClerkSession, sign_in_id, client_token, strategy, code) -> None:
        if side_effect is not None:
            raise side_effect
        assert (sign_in_id, code) == ("sia_1", "123456")
        _signed_in(self)

    return patch.object(ClerkSession, "async_submit_code", _submit)


async def test_user_flow_creates_entry(hass: HomeAssistant, mock_client) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    with _patch_sign_in():
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "user@example.com"
    assert result["data"] == {
        **USER_INPUT,
        CONF_LEGACY_PASSWORD: "hunter2",
        CONF_CLERK_CLIENT_TOKEN: "client-token",
        CONF_CLERK_SESSION_ID: "sess_1",
    }
    assert result["result"].unique_id == "user@example.com"
    assert result["result"].version == 2


async def test_one_time_code_step(hass: HomeAssistant, mock_client) -> None:
    """A new device may be asked for a code sent by e-mail."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    pending = GatewayCodeRequired("sia_1", "ct", "email_code", "u***@example.com")
    with _patch_sign_in(side_effect=pending):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "code"
    assert result["description_placeholders"] == {"email": "u***@example.com"}

    with _patch_code(side_effect=GatewayAuthError("bad")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "000000"}
        )
    assert result["errors"] == {"base": "invalid_code"}

    with _patch_code():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": " 123456 "}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CLERK_SESSION_ID] == "sess_1"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (GatewayAuthError("nope"), "invalid_auth"),
        (GatewayError("offline"), "cannot_connect"),
    ],
)
async def test_user_flow_errors_are_recoverable(
    hass: HomeAssistant, mock_client, error: Exception, expected: str
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with _patch_sign_in(side_effect=error):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}

    with _patch_sign_in():
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_duplicate_account_aborts(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> None:
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with _patch_sign_in():
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_updates_password(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    with _patch_sign_in(side_effect=GatewayAuthError("nope")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "wrong"}
        )
    assert result["errors"] == {"base": "invalid_auth"}

    with _patch_sign_in():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "correct-horse"}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_PASSWORD] == "correct-horse"
    # The old system keeps the password it knew.
    assert config_entry.data[CONF_LEGACY_PASSWORD] == "hunter2"
    assert config_entry.data[CONF_CLERK_CLIENT_TOKEN] == "client-token"


async def test_options_flow(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_AUTO_PICK: False, CONF_AUTO_PICK_LEAD: 15, CONF_EXCLUDE_WORDS: "wątróbka"},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_AUTO_PICK] is False
    runtime = config_entry.runtime_data
    assert runtime.rules.exclude_words == ["wątróbka"]
    assert runtime.autopick.enabled is False
