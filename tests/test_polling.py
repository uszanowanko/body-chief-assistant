"""Tests for the polling behaviour that keeps load off bodychief.pl."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bodychief.api import (
    BodyChiefApiClient,
    BodyChiefApiError,
    BodyChiefAuthError,
)
from custom_components.bodychief.const import DEFAULT_SCAN_INTERVAL, MAX_BACKOFF_MULTIPLIER
from custom_components.bodychief.gateway import GatewayAuthError


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> MockConfigEntry:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


async def test_polls_slowly_by_default(hass: HomeAssistant, setup_entry) -> None:
    """A cloud service we do not own should not be polled every few minutes."""
    interval = setup_entry.runtime_data.coordinator.update_interval
    assert interval >= DEFAULT_SCAN_INTERVAL


async def test_interval_is_jittered(hass: HomeAssistant, setup_entry) -> None:
    """Successive intervals must not be identical."""
    coordinator = setup_entry.runtime_data.coordinator
    seen = set()
    for _ in range(20):
        coordinator._reschedule()
        seen.add(coordinator.update_interval)
    assert len(seen) > 1


async def test_failures_back_off_and_recover(hass: HomeAssistant, setup_entry) -> None:
    coordinator = setup_entry.runtime_data.coordinator
    baseline = DEFAULT_SCAN_INTERVAL

    coordinator.client.legacy.async_get_data.side_effect = BodyChiefApiError("down")
    for _ in range(4):
        await coordinator.async_refresh()
    assert coordinator.update_interval > baseline * 2

    # Capped, not unbounded.
    for _ in range(10):
        await coordinator.async_refresh()
    assert coordinator.update_interval <= baseline * MAX_BACKOFF_MULTIPLIER + timedelta(hours=1)

    coordinator.client.legacy.async_get_data.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.update_interval < baseline * 2


async def test_bad_credentials_stop_polling(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client, mock_account
) -> None:
    """A rejected new-shop session needs the user, so never retry on our own."""
    mock_account.async_get_data.side_effect = GatewayAuthError("session revoked")
    config_entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert any(
        flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()
    )


async def test_old_system_rejection_is_not_fatal(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> None:
    """The old system is being switched off; losing it must not break the entry."""
    mock_client.async_get_data.side_effect = BodyChiefAuthError("Nieprawidłowy e-mail")
    config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    client = config_entry.runtime_data.client
    assert client.legacy_disabled_reason

    calls = mock_client.async_get_data.call_count
    await config_entry.runtime_data.coordinator.async_refresh()
    assert mock_client.async_get_data.call_count == calls


async def test_menu_pdf_is_cached_across_polls(order) -> None:
    """The PDF is rendered server-side; refetch only when it can have changed."""
    client = BodyChiefApiClient(AsyncMock(), "u", "p")
    client._token = "token"

    with (
        patch.object(client, "_async_call_pdf", AsyncMock(return_value=b"%PDF-")) as call_pdf,
        patch("custom_components.bodychief.api.parse_menu_pdf", return_value={}),
    ):
        await client.async_get_scheduled_menu(order)
        await client.async_get_scheduled_menu(order)
        await client.async_get_scheduled_menu(order)
        assert call_pdf.call_count == 1

        # A saved menu choice rotates the revision id, invalidating the cache.
        order.id_order_new = "9999"
        await client.async_get_scheduled_menu(order)
        assert call_pdf.call_count == 2


async def test_menu_pdf_cache_expires_at_midnight(order, freezer) -> None:
    """Today's menu changes when the date rolls over, even with no edits."""
    client = BodyChiefApiClient(AsyncMock(), "u", "p")
    client._token = "token"

    with (
        patch.object(client, "_async_call_pdf", AsyncMock(return_value=b"%PDF-")) as call_pdf,
        patch("custom_components.bodychief.api.parse_menu_pdf", return_value={}),
    ):
        await client.async_get_scheduled_menu(order)
        assert call_pdf.call_count == 1

        freezer.move_to("2026-08-20 09:00:00+02:00")
        assert date.today() == date(2026, 8, 20)
        await client.async_get_scheduled_menu(order)
        assert call_pdf.call_count == 2
