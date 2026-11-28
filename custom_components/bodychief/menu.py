"""Menu reports: what can be picked, what it contains, what we would pick.

This is the data behind planning with Claude ("wybieramy 3 dni") and behind
the automatic pick before the deadline. For a delivery day it produces:

* the options of the user's own diet per meal, with nutrition at the user's
  calorie level and the planner's score and reasons
* meals of the other diets that can be added to that slot, with price
* a suggestion for the day that keeps what the user already chose

It works for orders of both systems: the selectable dish ids come from the
order (``BodyChiefData.catalog``), nutrition comes from the public menu
service and is matched by name.

No Home Assistant imports.
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

from .api import MEAL_SLOTS, BodyChiefData, DayMenu, Order
from .catalog import (
    AddonOffer,
    Catalog,
    CatalogDish,
    DietProduct,
    Nutrition,
    diet_id_from_name,
    kcal_from_name,
    match_dish,
)
from .gateway import GatewayError
from .planner import Rules, TasteModel, plan_day, rank

_LOGGER = logging.getLogger(__name__)

WEEKDAYS = ["poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela"]
DEFAULT_KCAL = 2000
MENU_TTL = 2 * 3600
OFFER_TTL = 6 * 3600


def nutrition_row(n: Nutrition | None) -> dict[str, float] | None:
    if n is None:
        return None
    return {
        "kcal": round(n.kcal),
        "protein": round(n.protein, 1),
        "fat": round(n.fat, 1),
        "carbs": round(n.carbs, 1),
        "sugars": round(n.sugars, 1),
        "fat_saturated": round(n.fat_saturated, 1),
        "salt": round(n.salt, 2),
    }


def _total(items: list[Nutrition | None]) -> Nutrition:
    total = Nutrition(0, 0, 0, 0, 0, 0, 0)
    for n in items:
        if n is not None:
            total = total + n
    return total


class MenuService:
    """Cached access to public menus plus the report builder."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self._menus: dict[tuple[int, date], tuple[float, list[CatalogDish]]] = {}
        self._offers: dict[tuple[int, int], tuple[float, list[AddonOffer]]] = {}
        self._products: tuple[float, list[DietProduct]] | None = None

    # ------------------------------------------------------------ public data

    async def async_products(self) -> list[DietProduct]:
        if self._products and time.monotonic() - self._products[0] < OFFER_TTL:
            return self._products[1]
        products = await self.catalog.async_diet_products()
        self._products = (time.monotonic(), products)
        return products

    async def async_menu(self, diet_id: int, start: date, end: date) -> dict[date, list]:
        """Dishes of ``diet_id`` per day, fetching only what is not cached."""
        now = time.monotonic()
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        missing = [d for d in days if now - self._menus.get((diet_id, d), (0.0, []))[0] > MENU_TTL]
        if missing:
            fetched = await self.catalog.async_range_dishes(diet_id, min(missing), max(missing))
            for d in missing:
                self._menus[(diet_id, d)] = (now, fetched.get(d, []))
        return {d: self._menus[(diet_id, d)][1] for d in days}

    async def async_offers(self, slot: int, kcal: int) -> list[AddonOffer]:
        key = (slot, kcal)
        cached = self._offers.get(key)
        if cached and time.monotonic() - cached[0] < OFFER_TTL:
            return cached[1]
        offers = await self.catalog.async_addon_offers(slot, kcal)
        self._offers[key] = (time.monotonic(), offers)
        return offers

    async def async_order_diet(self, order: Order) -> tuple[int | None, int]:
        """Menu-service diet id and calorie level of an order."""
        diet_id = order.diet_id
        if diet_id is None:
            try:
                diet_id = diet_id_from_name(order.diet_name, await self.async_products())
            except GatewayError as err:
                _LOGGER.debug("Diet list unavailable: %s", err)
        kcal = order.kcal or kcal_from_name(order.diet_name) or DEFAULT_KCAL
        return diet_id, kcal

    # ------------------------------------------------------------- per day

    async def _public_day(self, order: Order, day: date) -> list[CatalogDish]:
        diet_id, _ = await self.async_order_diet(order)
        if diet_id is None:
            return []
        try:
            return (await self.async_menu(diet_id, day, day)).get(day, [])
        except GatewayError as err:
            _LOGGER.debug("Menu of %s unavailable: %s", day, err)
            return []

    async def async_own_options(
        self, data: BodyChiefData, day: DayMenu
    ) -> dict[int, list[CatalogDish]]:
        """Selectable dishes per slot, carrying the id the order expects."""
        order = day.order or data.order
        public = await self._public_day(order, day.day)
        out: dict[int, list[CatalogDish]] = {}
        for slot, dishes in (data.catalog.get(day.day) or {}).items():
            slot_public = [d for d in public if d.slot == slot]
            options = []
            for dish in dishes:
                matched = match_dish(dish.title, slot_public) or next(
                    (d for d in slot_public if d.dish_id == dish.dish_id), None
                )
                if matched is not None:
                    options.append(replace(matched, dish_id=dish.dish_id))
                else:
                    options.append(
                        CatalogDish(
                            dish_id=dish.dish_id,
                            code="",
                            slot=slot,
                            title=dish.title,
                            ingredients=dish.description,
                            allergens=[a for a in dish.allergens.split(", ") if a],
                            tags=[t for t in dish.tags.split(", ") if t],
                            nutrition={},
                            image=dish.image or None,
                            default=False,
                            diet_id=order.diet_id or 0,
                            day=day.day,
                        )
                    )
            if options:
                out[slot] = options
        return out

    async def async_delivered(
        self, data: BodyChiefData, day: DayMenu
    ) -> dict[int, tuple[str, CatalogDish | None]]:
        """What the day brings per slot: title plus the matched dish (for nutrition)."""
        order = day.order or data.order
        public = await self._public_day(order, day.day)
        out = {}
        for slot, meal in sorted(day.meals.items()):
            out[slot] = (meal.title, match_dish(meal.title, [d for d in public if d.slot == slot]))
        return out

    async def async_day_nutrition(self, data: BodyChiefData, day: DayMenu) -> dict[str, Any]:
        """Per-meal and total nutrition of a delivery day at the order's level."""
        _, kcal = await self.async_order_diet(day.order or data.order)
        delivered = await self.async_delivered(data, day)
        meals = []
        values = []
        for slot, (title, dish) in delivered.items():
            n = dish.nutrition_for(kcal) if dish else None
            values.append(n)
            meals.append({"meal": MEAL_SLOTS[slot], "dish": title, **(nutrition_row(n) or {})})
        for addon in day.addons:
            meals.append({"meal": addon.name, "dish": addon.title})
        return {
            "date": day.day.isoformat(),
            "kcal_level": kcal,
            "meals": meals,
            "matched": sum(1 for v in values if v is not None),
            "totals": nutrition_row(_total(values)),
        }

    async def async_addons(
        self,
        day: date,
        slots: list[int],
        kcal: int,
        own: dict[int, list[CatalogDish]],
        own_diet: int | None,
        taste: TasteModel,
        rules: Rules,
    ) -> dict[int, list[dict[str, Any]]]:
        """Meals of other diets per slot that are not already among the own options."""
        out: dict[int, list[dict[str, Any]]] = {}
        for slot in slots:
            try:
                offers = await self.async_offers(slot, kcal)
            except GatewayError as err:
                _LOGGER.debug("Add-on offers unavailable: %s", err)
                continue
            own_keys = {d.key for d in own.get(slot, [])}
            dishes: list[tuple[AddonOffer, CatalogDish]] = []
            for offer in offers:
                if offer.diet_id == own_diet:
                    continue
                try:
                    menu = (await self.async_menu(offer.diet_id, day, day)).get(day, [])
                except GatewayError:
                    continue
                for dish in menu:
                    if dish.slot == slot and dish.key not in own_keys:
                        dishes.append((offer, dish))
                        own_keys.add(dish.key)
            by_dish = {id(d): o for o, d in dishes}
            ranked = rank([d for _, d in dishes], kcal, taste, rules, today=day)
            out[slot] = [
                {
                    "diet": by_dish[id(s.dish)].diet_name,
                    "diet_id": by_dish[id(s.dish)].diet_id,
                    "dish_id": s.dish.dish_id,
                    "title": s.dish.title,
                    "price": by_dish[id(s.dish)].price,
                    "regular_price": by_dish[id(s.dish)].regular_price,
                    "portion_kcal_level": by_dish[id(s.dish)].kcal_level,
                    **(nutrition_row(s.dish.nutrition_for(by_dish[id(s.dish)].kcal_level)) or {}),
                    "allergens": s.dish.allergens,
                    "score": round(s.score, 2),
                    "reasons": s.reasons,
                    "blocked": s.blocked,
                    "product_id": by_dish[id(s.dish)].product_id,
                    "variant_id": by_dish[id(s.dish)].variant_id,
                }
                for s in ranked
            ]
        return out

    async def async_day_report(
        self,
        data: BodyChiefData,
        day: DayMenu,
        taste: TasteModel,
        rules: Rules,
        *,
        include_addons: bool = True,
        slots: list[int] | None = None,
        addon_limit: int = 8,
    ) -> dict[str, Any]:
        order = day.order or data.order
        diet_id, kcal = await self.async_order_diet(order)
        own = await self.async_own_options(data, day)
        delivered = await self.async_delivered(data, day)
        wanted = slots or list(MEAL_SLOTS)

        fixed: dict[int, CatalogDish] = {}
        for slot in wanted:
            chosen = day.selections.get(slot)
            if chosen and chosen != "0":
                fixed_dish = next((d for d in own.get(slot, []) if d.dish_id == chosen), None)
                if fixed_dish is not None:
                    fixed[slot] = fixed_dish
        plan = plan_day(day.day, own, kcal, taste, rules, slots=wanted, fixed=fixed)

        addons: dict[int, list[dict[str, Any]]] = {}
        if include_addons:
            addons = await self.async_addons(day.day, wanted, kcal, own, diet_id, taste, rules)

        meals = []
        for slot in wanted:
            title, dish = delivered.get(slot, (None, None))
            chosen = day.selections.get(slot)
            pick = plan.picks.get(slot)
            ranked = plan.ranked.get(slot, [])
            meals.append(
                {
                    "slot": slot,
                    "meal": MEAL_SLOTS[slot],
                    "current": {
                        "title": title,
                        "dish_id": chosen if chosen and chosen != "0" else None,
                        "customer_selected": bool(chosen and chosen != "0"),
                        **(nutrition_row(dish.nutrition_for(kcal)) if dish else {}),
                    }
                    if title or (chosen and chosen != "0")
                    else None,
                    "suggested_dish_id": pick.dish.dish_id if pick else None,
                    "suggested_title": pick.dish.title if pick else None,
                    "options": [
                        {
                            "dish_id": s.dish.dish_id,
                            "title": s.dish.title,
                            **(nutrition_row(s.nutrition) or {}),
                            "allergens": s.dish.allergens,
                            "score": round(s.score, 2),
                            "reasons": s.reasons,
                            **({"blocked": s.blocked} if s.blocked else {}),
                            **({"default": True} if s.dish.default else {}),
                        }
                        for s in ranked
                    ],
                    "addons": addons.get(slot, [])[:addon_limit],
                }
            )

        current = [d.nutrition_for(kcal) for _, d in delivered.values() if d is not None]
        deadline = day.choice_deadline
        return {
            "date": day.day.isoformat(),
            "weekday": WEEKDAYS[day.day.weekday()],
            "diet": order.diet_name,
            "system": order.source,
            "kcal_level": kcal,
            "editable": day.editable,
            "deadline": deadline.isoformat() if deadline else None,
            "addons_orderable": order.source == "new" and day.day_id is not None,
            "meals": meals,
            "suggestion": {
                str(slot): {"dish_id": s.dish.dish_id, "title": s.dish.title}
                for slot, s in plan.picks.items()
                if slot not in fixed
            },
            "suggestion_totals": nutrition_row(plan.totals),
            "current_totals": nutrition_row(_total(current)) if current else None,
        }
