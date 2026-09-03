"""Data update coordinator for Body Chief."""

from __future__ import annotations

import logging
import random
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import BodyChiefApiClient, BodyChiefApiError, BodyChiefAuthError, BodyChiefData
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_BACKOFF_MULTIPLIER,
    SCAN_INTERVAL_JITTER,
)

_LOGGER = logging.getLogger(__name__)

type BodyChiefConfigEntry = ConfigEntry[BodyChiefCoordinator]


class BodyChiefCoordinator(DataUpdateCoordinator[BodyChiefData | None]):
    """Polls the Body Chief API for the current order and its menu.

    ``data`` is ``None`` when the account has no running or upcoming order,
    which is a normal state between diet periods rather than an error.
    """

    config_entry: BodyChiefConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: BodyChiefConfigEntry,
        client: BodyChiefApiClient,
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
        except BodyChiefAuthError as err:
            # Never retry rejected credentials: repeated failed logins are what
            # makes bodychief.pl demand a captcha. Hand off to the reauth flow,
            # which stops polling until the user fixes the password.
            raise ConfigEntryAuthFailed(str(err)) from err
        except BodyChiefApiError as err:
            self._failures += 1
            self._reschedule()
            raise UpdateFailed(str(err)) from err

        self._failures = 0
        self._reschedule()
        return data
