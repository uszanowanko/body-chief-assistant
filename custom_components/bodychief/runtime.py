"""Background jobs of a loaded entry: history, auto-pick before deadlines."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .api import MEAL_SLOTS, BodyChiefApiError, BodyChiefData, DayMenu
from .catalog import diet_id_from_name
from .client import ChangeError
from .const import (
    CONF_AUTO_PICK,
    CONF_AUTO_PICK_LEAD,
    CONF_EXCLUDE_ALLERGENS,
    CONF_EXCLUDE_WORDS,
    CONF_PREFER_WORDS,
    DEFAULT_AUTO_PICK_LEAD,
    DOMAIN,
    EVENT_AUTO_SELECTED,
)
from .gateway import GatewayError
from .history import async_record_days
from .planner import Rules, TasteModel, history_window

if TYPE_CHECKING:
    from .coordinator import BodyChiefConfigEntry, BodyChiefRuntime

_LOGGER = logging.getLogger(__name__)

LEGACY_IMPORT_DAYS = 365
LEGACY_IMPORT_PAUSE = 3.0


def _split(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


def rules_from_options(options: dict[str, Any]) -> Rules:
    return Rules(
        exclude_allergens=_split(options.get(CONF_EXCLUDE_ALLERGENS)),
        exclude_words=_split(options.get(CONF_EXCLUDE_WORDS)),
        prefer_words=_split(options.get(CONF_PREFER_WORDS)),
    )


def taste_for(runtime: BodyChiefRuntime, until: date) -> TasteModel:
    return TasteModel(history_window(runtime.history.entries, until))


# --------------------------------------------------------------------- history


async def async_record_locked_days(runtime: BodyChiefRuntime, data: BodyChiefData) -> int:
    """Store meals of days that can no longer change (eaten or past cutoff)."""
    today = dt_util.now().date()
    per_diet: dict[int, dict[date, dict[int, tuple[str, bool]]]] = {}
    for day in data.days:
        if day.editable or day.day > today + timedelta(days=2) or not day.meals:
            continue
        order = day.order or data.order
        diet_id, _ = await runtime.menu.async_order_diet(order)
        if diet_id is None:
            continue
        per_diet.setdefault(diet_id, {})[day.day] = {
            slot: (meal.title, meal.is_default) for slot, meal in day.meals.items()
        }
    changed = 0
    for diet_id, days in per_diet.items():
        changed += await async_record_days(runtime.history, runtime.menu.catalog, diet_id, days)
    if changed:
        await runtime.history.async_save()
    return changed


async def async_import_legacy_history(runtime: BodyChiefRuntime) -> None:
    """One-off: learn taste from a year of old-system orders (menu PDFs)."""
    history = runtime.history
    legacy = runtime.client.legacy
    if history.legacy_imported or legacy is None:
        return
    try:
        orders = await legacy.async_get_orders()
        products = await runtime.menu.async_products()
    except (BodyChiefApiError, GatewayError) as err:
        _LOGGER.info("Old-system history import postponed: %s", err)
        return

    since = dt_util.now().date() - timedelta(days=LEGACY_IMPORT_DAYS)
    total = 0
    for order in sorted(orders, key=lambda o: o.start_date, reverse=True):
        if order.end_date < since:
            continue
        diet_id = diet_id_from_name(order.diet_name, products)
        if diet_id is None:
            _LOGGER.debug("No public diet for %s, skipping its history", order.diet_name)
            continue
        try:
            menu = await legacy.async_get_scheduled_menu(order)
        except BodyChiefApiError as err:
            _LOGGER.debug("No menu PDF for order %s: %s", order.order_id, err)
            continue
        days = {
            day: {slot: (meal.title, meal.is_default) for slot, meal in meals.items()}
            for day, meals in menu.items()
            if day >= since
        }
        total += await async_record_days(history, runtime.menu.catalog, diet_id, days)
        await asyncio.sleep(LEGACY_IMPORT_PAUSE)

    history.legacy_imported = True
    await history.async_save()
    _LOGGER.info("Imported %s meals from the old Body Chief system", total)


# -------------------------------------------------------------------- auto-pick


class AutoPicker:
    """Picks meals the user forgot, a few minutes before each deadline.

    Only empty slots are filled, using the same suggestion the menu report
    offers (history + healthy-eating rules). Each day is tried once per run.
    """

    def __init__(
        self, hass: HomeAssistant, entry: BodyChiefConfigEntry, runtime: BodyChiefRuntime
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.runtime = runtime
        self._unsub: CALLBACK_TYPE | None = None
        self._attempted: set[date] = set()
        self._running = False
        self.next_run: datetime | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.entry.options.get(CONF_AUTO_PICK, True))

    @property
    def lead(self) -> timedelta:
        return timedelta(
            minutes=int(self.entry.options.get(CONF_AUTO_PICK_LEAD, DEFAULT_AUTO_PICK_LEAD))
        )

    @callback
    def async_stop(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self.next_run = None

    def _pending(self, data: BodyChiefData | None) -> list[DayMenu]:
        if data is None:
            return []
        return [
            d
            for d in sorted(data.days, key=lambda d: d.day)
            if d.needs_choice and d.choice_deadline and d.day not in self._attempted
        ]

    @callback
    def async_schedule(self) -> None:
        """(Re)arm the timer for the nearest deadline. Called after each update."""
        self.async_stop()
        if not self.enabled:
            return
        now = dt_util.utcnow()
        for day in self._pending(self.runtime.coordinator.data):
            deadline = day.choice_deadline
            assert deadline is not None
            if deadline <= now:
                continue
            when = max(deadline - self.lead, now + timedelta(seconds=5))
            self.next_run = when
            self._unsub = async_track_point_in_utc_time(self.hass, self._async_fire, when)
            return

    async def _async_fire(self, _now: datetime) -> None:
        self._unsub = None
        self.next_run = None
        self.entry.async_create_background_task(
            self.hass, self.async_run(), f"{DOMAIN} auto-pick", eager_start=True
        )

    async def async_run(
        self,
        *,
        dates: list[date] | None = None,
        dry_run: bool = False,
        overwrite: bool = False,
        manual: bool = False,
    ) -> dict[str, Any]:
        """Pick for due days (or the given ``dates``). Returns what was chosen."""
        if self._running:
            return {"skipped": "already running"}
        self._running = True
        try:
            return await self._async_run(dates, dry_run, overwrite, manual)
        finally:
            self._running = False
            if not manual:
                self.async_schedule()

    async def _async_run(
        self, dates: list[date] | None, dry_run: bool, overwrite: bool, manual: bool
    ) -> dict[str, Any]:
        coordinator = self.runtime.coordinator
        if not manual:
            # Choices may have been made on the website in the meantime.
            await coordinator.async_refresh()
        data = coordinator.data
        if data is None:
            return {"applied": {}, "days": []}

        now = dt_util.utcnow()
        if dates is not None:
            wanted = [d for d in data.days if d.day in set(dates) and d.editable]
        else:
            wanted = [
                d
                for d in self._pending(data)
                if (dl := d.choice_deadline) and now < dl <= now + self.lead + timedelta(minutes=2)
            ]

        picks: dict[date, dict[int, str]] = {}
        reports: dict[str, Any] = {}
        for day in wanted:
            if not manual:
                self._attempted.add(day.day)
            slots = list(MEAL_SLOTS) if overwrite else day.unplanned_slots
            if not slots:
                continue
            report = await self.runtime.menu.async_day_report(
                data,
                day,
                taste_for(self.runtime, day.day),
                self.runtime.rules,
                include_addons=False,
                slots=slots,
            )
            chosen = {
                int(slot): s["dish_id"]
                for slot, s in report["suggestion"].items()
                if int(slot) in slots and s.get("dish_id")
            }
            if overwrite:
                for meal in report["meals"]:
                    if meal["suggested_dish_id"]:
                        chosen[meal["slot"]] = meal["suggested_dish_id"]
            if chosen:
                picks[day.day] = chosen
                reports[day.day.isoformat()] = report["suggestion_totals"]

        if not picks:
            return {"applied": {}, "days": []}
        try:
            result = await self.runtime.client.async_apply(data, picks, dry_run=dry_run)
        except ChangeError as err:
            if not manual:
                persistent_notification.async_create(
                    self.hass,
                    f"Nie udało się wybrać menu automatycznie: {err}",
                    title="Body Chief",
                    notification_id=f"{DOMAIN}_autopick_error",
                )
            raise
        out = {**result.as_dict(), "totals": reports}
        if not dry_run:
            self._notify(result.applied, manual)
            await coordinator.async_request_refresh()
        return out

    def _notify(self, applied: dict[str, dict[str, str]], manual: bool) -> None:
        if not applied:
            return
        self.hass.bus.async_fire(EVENT_AUTO_SELECTED, {"days": applied, "manual": manual})
        if manual:
            return
        lines = []
        for day, meals in sorted(applied.items()):
            lines.append(f"**{day}**")
            lines.extend(f"- {meal}: {title}" for meal, title in meals.items())
        persistent_notification.async_create(
            self.hass,
            "Termin wyboru mijał, więc menu zostało wybrane automatycznie:\n\n" + "\n".join(lines),
            title="Body Chief: menu wybrane automatycznie",
            notification_id=f"{DOMAIN}_autopick",
        )
