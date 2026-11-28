"""Sensors for Body Chief."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfMass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import MEAL_SLOTS
from .coordinator import (
    BodyChiefConfigEntry,
    BodyChiefCoordinator,
    BodyChiefPublicCoordinator,
    BodyChiefRuntime,
)
from .entity import BodyChiefEntity, BodyChiefPublicEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BodyChiefConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Body Chief sensors."""
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    public = runtime.public
    async_add_entities(
        [
            BodyChiefDietEndSensor(coordinator),
            BodyChiefNextUnplannedDaySensor(coordinator),
            BodyChiefTodayMenuSensor(coordinator),
            BodyChiefMenuChoiceDeadlineSensor(coordinator),
            BodyChiefAutoPickSensor(coordinator, runtime),
            BodyChiefPromotionSensor(public),
            BodyChiefNextPromotionSensor(public),
            *(BodyChiefNutritionSensor(public, key) for key in NUTRIENTS),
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


class BodyChiefAutoPickSensor(BodyChiefEntity, SensorEntity):
    """When the integration will pick forgotten meals by itself."""

    _attr_translation_key = "auto_pick"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: BodyChiefCoordinator, runtime: BodyChiefRuntime) -> None:
        super().__init__(coordinator, "auto_pick")
        self._runtime = runtime

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @property
    def native_value(self) -> datetime | None:
        picker = self._runtime.autopick
        return picker.next_run if picker and picker.enabled else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        picker = self._runtime.autopick
        return {
            "enabled": bool(picker and picker.enabled),
            "lead_minutes": int(picker.lead.total_seconds() // 60) if picker else None,
            "history_size": len(self._runtime.history),
        }


def _best(promotions: list) -> Any:
    diet = [p for p in promotions if p.scope in ("diet", "all", "order")]
    return max(diet or promotions, key=lambda p: p.percent, default=None)


class BodyChiefPromotionSensor(BodyChiefPublicEntity, SensorEntity):
    """The best discount on diets right now; all current and future ones as attributes."""

    _attr_translation_key = "promotion"
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator: BodyChiefPublicCoordinator) -> None:
        super().__init__(coordinator, "promotion")

    @property
    def native_value(self) -> float | None:
        best = _best(self.coordinator.data.active_promotions())
        return best.percent if best else 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        active = data.active_promotions()
        best = _best(active)
        return {
            "best_code": best.code if best else None,
            "best_ends_at": best.ends_at.isoformat() if best and best.ends_at else None,
            "active": [p.as_dict() for p in active],
            "upcoming": [p.as_dict() for p in data.upcoming_promotions()],
        }


class BodyChiefNextPromotionSensor(BodyChiefPublicEntity, SensorEntity):
    """When the next announced promotion starts."""

    _attr_translation_key = "next_promotion"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: BodyChiefPublicCoordinator) -> None:
        super().__init__(coordinator, "next_promotion")

    @property
    def native_value(self) -> datetime | None:
        upcoming = self.coordinator.data.upcoming_promotions()
        return upcoming[0].starts_at if upcoming else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        upcoming = self.coordinator.data.upcoming_promotions()
        return upcoming[0].as_dict() if upcoming else {}


NUTRIENTS: dict[str, tuple[str | None, SensorDeviceClass | None]] = {
    "kcal": (UnitOfEnergy.KILO_CALORIE, SensorDeviceClass.ENERGY),
    "protein": (UnitOfMass.GRAMS, None),
    "fat": (UnitOfMass.GRAMS, None),
    "carbs": (UnitOfMass.GRAMS, None),
}


class BodyChiefNutritionSensor(BodyChiefPublicEntity, SensorEntity):
    """Today's total of one nutrient over the delivered meals (tomorrow in attributes)."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: BodyChiefPublicCoordinator, key: str) -> None:
        super().__init__(coordinator, f"today_{key}")
        self._key = key
        self._attr_translation_key = f"today_{key}"
        unit, device_class = NUTRIENTS[key]
        self._attr_native_unit_of_measurement = unit
        if device_class is SensorDeviceClass.ENERGY:
            # kcal per day is not an energy meter; keep it a plain measurement.
            device_class = None
        self._attr_device_class = device_class
        self._attr_suggested_display_precision = 0

    def _day(self, offset: int) -> dict[str, Any] | None:
        when = dt_util.now().date() + timedelta(days=offset)
        return self.coordinator.data.nutrition.get(when)

    @property
    def native_value(self) -> float | None:
        day = self._day(0)
        if not day or not day.get("matched"):
            return None
        return (day.get("totals") or {}).get(self._key)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        today, tomorrow = self._day(0), self._day(1)
        out: dict[str, Any] = {
            "tomorrow": (tomorrow.get("totals") or {}).get(self._key) if tomorrow else None,
        }
        if self._key == "kcal":
            out["kcal_level"] = (today or tomorrow or {}).get("kcal_level")
            out["today"] = today
            out["tomorrow_totals"] = tomorrow.get("totals") if tomorrow else None
        return out
