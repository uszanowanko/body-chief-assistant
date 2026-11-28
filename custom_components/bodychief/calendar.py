"""Calendar of upcoming Body Chief deliveries."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import DayMenu
from .coordinator import BodyChiefConfigEntry, BodyChiefCoordinator, BodyChiefRuntime
from .entity import BodyChiefEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BodyChiefConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Body Chief calendar."""
    runtime = entry.runtime_data
    async_add_entities([BodyChiefCalendar(runtime.coordinator, runtime)])


def _to_event(day: DayMenu, nutrition: dict[str, Any] | None = None) -> CalendarEvent:
    """Render one delivery day as an all-day event."""
    if day.needs_choice:
        summary = f"Menu not chosen ({len(day.unplanned_slots)} meals)"
    else:
        summary = day.main_dish or "Body Chief delivery"

    lines = [
        f"{meal.name}: {meal.title}" + (" (default)" if meal.is_default else "")
        for _, meal in sorted(day.meals.items())
    ]
    lines.extend(f"+ {addon.name}: {addon.title}" for addon in day.addons)
    totals = (nutrition or {}).get("totals")
    if totals and (nutrition or {}).get("matched"):
        lines.append(
            f"\n{totals['kcal']} kcal · B {totals['protein']} g · T {totals['fat']} g"
            f" · W {totals['carbs']} g"
        )
    deadline = day.choice_deadline
    if day.needs_choice and deadline:
        lines.append(f"Choose by {dt_util.as_local(deadline):%Y-%m-%d %H:%M}")
    return CalendarEvent(
        start=day.day,
        end=day.day + timedelta(days=1),
        summary=summary,
        description="\n".join(lines),
    )


class BodyChiefCalendar(BodyChiefEntity, CalendarEntity):
    """One all-day event per delivery day of the current order."""

    _attr_translation_key = "menu"

    def __init__(self, coordinator: BodyChiefCoordinator, runtime: BodyChiefRuntime) -> None:
        super().__init__(coordinator, "menu_calendar")
        self._runtime = runtime

    def _nutrition(self, day: DayMenu) -> dict[str, Any] | None:
        public = self._runtime.public.data
        return public.nutrition.get(day.day) if public else None

    @property
    def event(self) -> CalendarEvent | None:
        """The next upcoming delivery, today included."""
        if (data := self.coordinator.data) is None:
            return None
        today = dt_util.now().date()
        upcoming = sorted((day for day in data.days if day.day >= today), key=lambda d: d.day)
        return _to_event(upcoming[0], self._nutrition(upcoming[0])) if upcoming else None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return the delivery days that fall inside the requested range."""
        if (data := self.coordinator.data) is None:
            return []
        start, end = start_date.date(), end_date.date()
        return [
            _to_event(day, self._nutrition(day))
            for day in sorted(data.days, key=lambda d: d.day)
            if start <= day.day <= end
        ]
