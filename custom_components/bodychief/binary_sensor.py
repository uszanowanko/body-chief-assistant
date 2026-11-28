"""Binary sensors for Body Chief."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import MEAL_SLOTS
from .coordinator import BodyChiefConfigEntry, BodyChiefCoordinator
from .entity import BodyChiefEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BodyChiefConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Body Chief binary sensors."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        [
            BodyChiefMenuChoiceAvailable(coordinator),
            BodyChiefMenuChoiceLastDay(coordinator),
        ]
    )


class BodyChiefMenuChoiceAvailable(BodyChiefEntity, BinarySensorEntity):
    """On while any day is still open for choosing and has meals left to pick."""

    _attr_translation_key = "menu_choice_available"

    def __init__(self, coordinator: BodyChiefCoordinator) -> None:
        super().__init__(coordinator, "menu_choice_available")

    @property
    def is_on(self) -> bool | None:
        if (data := self.coordinator.data) is None:
            return None
        return data.next_unplanned_day is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (data := self.coordinator.data) is None:
            return None
        unplanned = [day for day in data.days if day.needs_choice]
        return {
            "unplanned_days": [day.day.isoformat() for day in unplanned],
            "unplanned_day_count": len(unplanned),
        }


class BodyChiefMenuChoiceLastDay(BodyChiefEntity, BinarySensorEntity):
    """On during the final day to pick, before the dietitians' default is sent.

    Body Chief closes the choice two days before delivery, at 18:00 or 14:00
    when that falls on a weekend, and delivers a default meal for anything left
    unpicked. This turns on while that closing day is running.
    """

    _attr_translation_key = "menu_choice_last_day"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: BodyChiefCoordinator) -> None:
        super().__init__(coordinator, "menu_choice_last_day")

    @property
    def is_on(self) -> bool | None:
        if (data := self.coordinator.data) is None:
            return None
        return data.last_choice_day(dt_util.utcnow()) is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (data := self.coordinator.data) is None:
            return None
        day = data.last_choice_day(dt_util.utcnow())
        if day is None:
            return {"delivery_date": None, "deadline": None, "missing_meals": []}
        deadline = day.choice_deadline
        return {
            "delivery_date": day.day.isoformat(),
            "deadline": deadline.isoformat() if deadline else None,
            "missing_meals": [MEAL_SLOTS[slot] for slot in day.unplanned_slots],
        }
