"""Sensors for Body Chief."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import MEAL_SLOTS
from .coordinator import BodyChiefConfigEntry, BodyChiefCoordinator
from .entity import BodyChiefEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BodyChiefConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Body Chief sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            BodyChiefDietEndSensor(coordinator),
            BodyChiefNextUnplannedDaySensor(coordinator),
            BodyChiefTodayMenuSensor(coordinator),
            BodyChiefMenuChoiceDeadlineSensor(coordinator),
        ]
    )


class BodyChiefDietEndSensor(BodyChiefEntity, SensorEntity):
    """When the current diet period ends."""

    _attr_translation_key = "diet_end_date"
    _attr_device_class = SensorDeviceClass.DATE

    def __init__(self, coordinator: BodyChiefCoordinator) -> None:
        super().__init__(coordinator, "diet_end_date")

    @property
    def native_value(self) -> date | None:
        if (data := self.coordinator.data) is None:
            return None
        return data.order.end_date

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (data := self.coordinator.data) is None:
            return None
        order = data.order
        return {
            "diet_name": order.diet_name,
            "start_date": order.start_date.isoformat(),
            "days_remaining": order.days_remaining,
            "status": order.status,
            "order_number": order.order_count_id,
            "price_per_day": order.price_per_day,
            "concurrent_diets": len(data.orders),
        }


class BodyChiefNextUnplannedDaySensor(BodyChiefEntity, SensorEntity):
    """The next delivery day that still needs meals picked."""

    _attr_translation_key = "next_unplanned_day"
    _attr_device_class = SensorDeviceClass.DATE

    def __init__(self, coordinator: BodyChiefCoordinator) -> None:
        super().__init__(coordinator, "next_unplanned_day")

    @property
    def native_value(self) -> date | None:
        if (data := self.coordinator.data) is None:
            return None
        day = data.next_unplanned_day
        return day.day if day else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (data := self.coordinator.data) is None:
            return None
        unplanned = [day for day in data.days if day.needs_choice]
        next_day = data.next_unplanned_day
        return {
            "unplanned_days": [day.day.isoformat() for day in unplanned],
            "unplanned_day_count": len(unplanned),
            "missing_meals": (
                [MEAL_SLOTS[slot] for slot in next_day.unplanned_slots] if next_day else []
            ),
        }


class BodyChiefTodayMenuSensor(BodyChiefEntity, SensorEntity):
    """What is being delivered today."""

    _attr_translation_key = "today_menu"

    def __init__(self, coordinator: BodyChiefCoordinator) -> None:
        super().__init__(coordinator, "today_menu")

    @property
    def native_value(self) -> str | None:
        if (data := self.coordinator.data) is None or (today := data.today) is None:
            return None
        # State strings are capped at 255 characters.
        return (today.main_dish or "")[:255] or None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (data := self.coordinator.data) is None:
            return None
        today = data.today
        if today is None:
            return {"delivery": False, "meals": []}
        return {
            "delivery": True,
            "meals": [
                {
                    "slot": meal.slot,
                    "name": meal.name,
                    "dish": meal.title,
                    "is_default": meal.is_default,
                }
                for _, meal in sorted(today.meals.items())
            ],
        }


class BodyChiefMenuChoiceDeadlineSensor(BodyChiefEntity, SensorEntity):
    """When the next outstanding menu choice closes.

    A timestamp rather than a countdown, so Home Assistant renders it as a
    relative time on its own and automations can trigger a fixed interval
    before it.
    """

    _attr_translation_key = "menu_choice_deadline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: BodyChiefCoordinator) -> None:
        super().__init__(coordinator, "menu_choice_deadline")

    @property
    def native_value(self) -> datetime | None:
        if (data := self.coordinator.data) is None:
            return None
        return data.choice_deadline

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (data := self.coordinator.data) is None:
            return None
        day = data.next_unplanned_day
        return {
            "delivery_date": day.day.isoformat() if day else None,
            "missing_meals": [MEAL_SLOTS[slot] for slot in day.unplanned_slots] if day else [],
        }
