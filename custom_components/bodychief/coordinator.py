"""Data update coordinators for Body Chief."""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import BodyChiefApiError, BodyChiefAuthError, BodyChiefData
from .catalog import Promotion
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_BACKOFF_MULTIPLIER,
    PUBLIC_SCAN_INTERVAL,
    SCAN_INTERVAL_JITTER,
)
from .gateway import GatewayAuthError, GatewayError

if TYPE_CHECKING:
    from .autopick import AutoPicker
    from .client import BodyChiefClient
    from .history import History
    from .menu import MenuService
    from .order import OrderPlanner
    from .planner import Rules

_LOGGER = logging.getLogger(__name__)


@dataclass
class BodyChiefRuntime:
    """Everything a loaded config entry owns."""

    coordinator: BodyChiefCoordinator
    public: BodyChiefPublicCoordinator
    client: BodyChiefClient
    menu: MenuService
    history: History
    rules: Rules
    orders: OrderPlanner
    autopick: AutoPicker | None = None
    tasks: list[Any] = field(default_factory=list)


type BodyChiefConfigEntry = ConfigEntry[BodyChiefRuntime]


class BodyChiefCoordinator(DataUpdateCoordinator[BodyChiefData | None]):
    """Polls both Body Chief systems for the current orders and their menus.

    ``data`` is ``None`` when the account has no running or upcoming order,
    which is a normal state between diet periods rather than an error.
    """

    config_entry: BodyChiefConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: BodyChiefConfigEntry,
        client: BodyChiefClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self.client = client
        self._failures = 0

    def _reschedule(self) -> None:
        """Pick the next interval, with jitter and failure backoff.

        Jitter keeps the requests from arriving on an exact schedule, and the
        backoff means a service outage is not met with undiminished polling.
        """
        multiplier = min(2**self._failures, MAX_BACKOFF_MULTIPLIER)
        jitter = random.uniform(0, SCAN_INTERVAL_JITTER.total_seconds())
        self.update_interval = timedelta(
            seconds=DEFAULT_SCAN_INTERVAL.total_seconds() * multiplier + jitter
        )

    async def _async_update_data(self) -> BodyChiefData | None:
        try:
            data = await self.client.async_get_data()
        except (BodyChiefAuthError, GatewayAuthError) as err:
            # Never retry rejected credentials: repeated failed logins lock the
            # account (Clerk) or trigger a captcha (old system). Hand off to
            # the reauth flow, which stops polling until the user acts.
            raise ConfigEntryAuthFailed(str(err)) from err
        except (BodyChiefApiError, GatewayError) as err:
            self._failures += 1
            self._reschedule()
            raise UpdateFailed(str(err)) from err

        self._failures = 0
        self._reschedule()
        return data


@dataclass
class PublicData:
    """Shop-wide information plus nutrition of the user's delivery days."""

    promotions: list[Promotion]
    nutrition: dict[date, dict[str, Any]]
    fetched: datetime

    def active_promotions(self, now: datetime | None = None) -> list[Promotion]:
        now = now or dt_util.utcnow()
        return [p for p in self.promotions if p.is_active(now)]

    def upcoming_promotions(self, now: datetime | None = None) -> list[Promotion]:
        now = now or dt_util.utcnow()
        return sorted(
            (p for p in self.promotions if p.starts_at and p.starts_at > now),
            key=lambda p: p.starts_at or now,
        )


class BodyChiefPublicCoordinator(DataUpdateCoordinator[PublicData]):
    """Promotions and per-day nutrition, from the shop's public endpoints."""

    config_entry: BodyChiefConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: BodyChiefConfigEntry,
        menu: MenuService,
        main: BodyChiefCoordinator,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_public",
            update_interval=PUBLIC_SCAN_INTERVAL,
        )
        self.menu = menu
        self.main = main

    async def _async_update_data(self) -> PublicData:
        promotions: list[Promotion] = []
        try:
            promotions = await self.menu.catalog.async_promotions()
        except GatewayError as err:
            if self.data is None:
                raise UpdateFailed(str(err)) from err
            promotions = self.data.promotions
            _LOGGER.debug("Keeping old promotions: %s", err)

        nutrition: dict[date, dict[str, Any]] = {}
        data = self.main.data
        if data is not None:
            today = dt_util.now().date()
            for day in data.days:
                if not today - timedelta(days=1) <= day.day <= today + timedelta(days=7):
                    continue
                try:
                    nutrition[day.day] = await self.menu.async_day_nutrition(data, day)
                except GatewayError as err:
                    _LOGGER.debug("No nutrition for %s: %s", day.day, err)
        return PublicData(promotions=promotions, nutrition=nutrition, fetched=dt_util.utcnow())
