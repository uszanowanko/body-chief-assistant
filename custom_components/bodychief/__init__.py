"""The Body Chief integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .account import AccountClient
from .api import BodyChiefApiClient
from .catalog import Catalog
from .client import BodyChiefClient
from .const import (
    CONF_CLERK_CLIENT_TOKEN,
    CONF_CLERK_SESSION_ID,
    CONF_LEGACY_PASSWORD,
    DOMAIN,
)
from .coordinator import (
    BodyChiefConfigEntry,
    BodyChiefCoordinator,
    BodyChiefPublicCoordinator,
    BodyChiefRuntime,
)
from .gateway import ClerkSession, ClerkState, Gateway
from .history import History
from .menu import MenuService
from .order import OrderPlanner
from .runtime import (
    AutoPicker,
    async_import_legacy_history,
    async_record_locked_days,
    rules_from_options,
)
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.CALENDAR, Platform.SENSOR]


def _clerk_state_saver(hass: HomeAssistant, entry: BodyChiefConfigEntry):
    @callback
    def _save(state: ClerkState) -> None:
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_CLERK_CLIENT_TOKEN: state.client_token,
                CONF_CLERK_SESSION_ID: state.session_id,
            },
        )

    return _save


async def async_setup_entry(hass: HomeAssistant, entry: BodyChiefConfigEntry) -> bool:
    """Set up Body Chief from a config entry."""
    session = async_get_clientsession(hass)
    username = entry.data[CONF_USERNAME]

    catalog = Catalog(Gateway(session))
    clerk = ClerkSession(
        session,
        username,
        entry.data[CONF_PASSWORD],
        ClerkState(entry.data.get(CONF_CLERK_CLIENT_TOKEN), entry.data.get(CONF_CLERK_SESSION_ID)),
        on_state_change=_clerk_state_saver(hass, entry),
    )
    account_gw = Gateway(session, clerk)
    menu = MenuService(catalog)

    legacy = None
    if legacy_password := entry.data.get(CONF_LEGACY_PASSWORD):
        legacy = BodyChiefApiClient(session, username, legacy_password)
    client = BodyChiefClient(legacy, AccountClient(account_gw, catalog), menu)

    coordinator = BodyChiefCoordinator(hass, entry, client)
    public = BodyChiefPublicCoordinator(hass, entry, menu, coordinator)
    history = History(hass, entry.entry_id)
    await history.async_load()

    runtime = BodyChiefRuntime(
        coordinator=coordinator,
        public=public,
        client=client,
        menu=menu,
        history=history,
        rules=rules_from_options(dict(entry.options)),
        orders=OrderPlanner(account_gw, catalog),
    )
    entry.runtime_data = runtime

    await coordinator.async_config_entry_first_refresh()
    # Promotions and nutrition are extras: a failure must not block setup.
    await public.async_refresh()

    autopick = AutoPicker(hass, entry, runtime)
    runtime.autopick = autopick
    entry.async_on_unload(autopick.async_stop)

    @callback
    def _on_update() -> None:
        if not coordinator.last_update_success:
            return
        autopick.async_schedule()
        if coordinator.data is not None:
            entry.async_create_background_task(
                hass,
                async_record_locked_days(runtime, coordinator.data),
                f"{DOMAIN} history",
            )
        hass.async_create_task(public.async_request_refresh())

    entry.async_on_unload(coordinator.async_add_listener(_on_update))
    _on_update()

    entry.async_create_background_task(
        hass, async_import_legacy_history(runtime), f"{DOMAIN} legacy history import"
    )

    options_seen = dict(entry.options)

    async def _on_entry_update(hass: HomeAssistant, updated: BodyChiefConfigEntry) -> None:
        # Data updates (persisted Clerk tokens) must not reload the entry.
        nonlocal options_seen
        if dict(updated.options) != options_seen:
            options_seen = dict(updated.options)
            await hass.config_entries.async_reload(updated.entry_id)

    entry.async_on_unload(entry.add_update_listener(_on_entry_update))
    async_setup_services(hass)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BodyChiefConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: BodyChiefConfigEntry) -> bool:
    """Version 1 held the old-system password only.

    The same e-mail and password usually work in the new shop (accounts were
    migrated); if not, the reauth flow asks for the new one and the old one
    stays as ``legacy_password`` for the old system's remaining orders.
    """
    if entry.version == 1:
        data: dict[str, Any] = dict(entry.data)
        data.setdefault(CONF_LEGACY_PASSWORD, data.get(CONF_PASSWORD))
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        _LOGGER.debug("Migrated Body Chief entry to version 2")
    return True
