"""Public catalogue of the new Body Chief system: menus, nutrition, prices, promotions.

Everything here works without an account. It is what lets the integration
show the macros of a day, compare dishes across diets before adding one, and
watch for promotions - none of which the old system exposed.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .gateway import Gateway

_LOGGER = logging.getLogger(__name__)

# Meal slots as the menu service numbers them (``/dietary/meals``).
MEAL_NAMES: dict[int, str] = {
    1: "I śniadanie",
    2: "II śniadanie",
    3: "Obiad",
    4: "Podwieczorek",
    5: "Kolacja",
}

WYBOR_MENU_DIET_ID = 47


def normalize_title(title: str) -> str:
    """Comparable form of a dish name.

    The old system's PDF appends allergen numbers (``*1,3,7``) and uses
    typographic ligatures; the new menu service sometimes leaves trailing
    spaces. Strip all of that so the same dish matches across sources.
    """
    text = unicodedata.normalize("NFKC", title or "")
    text = re.sub(r"\s*\*[\d,\s]*$", "", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


@dataclass(frozen=True)
class Nutrition:
    """Nutrition of one portion at one calorie level."""

    kcal: float
    protein: float
    fat: float
    fat_saturated: float
    carbs: float
    sugars: float
    salt: float

    def as_dict(self) -> dict[str, float]:
        return {
            "kcal": round(self.kcal),
            "protein": round(self.protein, 1),
            "fat": round(self.fat, 1),
            "fat_saturated": round(self.fat_saturated, 1),
            "carbs": round(self.carbs, 1),
            "sugars": round(self.sugars, 1),
            "salt": round(self.salt, 2),
        }

    def __add__(self, other: Nutrition) -> Nutrition:
        return Nutrition(
            *(getattr(self, f) + getattr(other, f) for f in Nutrition.__dataclass_fields__)
        )


ZERO = Nutrition(0, 0, 0, 0, 0, 0, 0)


@dataclass
class CatalogDish:
    """One dish of one diet on one day."""

    dish_id: str
    code: str
    slot: int
    title: str
    ingredients: str
    allergens: list[str]
    tags: list[str]
    nutrition: dict[int, Nutrition]
    """Calorie level (e.g. 3000) -> nutrition of the portion at that level."""
    image: str | None
    default: bool
    diet_id: int
    day: date
    portions: dict[int, tuple[int, int]] = field(default_factory=dict)
    """``calorieId`` -> (kcal value, ``mealId``); the ordering API wants the mealId."""

    @property
    def key(self) -> str:
        return normalize_title(self.title)

    def nutrition_for(self, kcal_level: int) -> Nutrition | None:
        """Nutrition at ``kcal_level``, else the nearest level below, else any."""
        if not self.nutrition:
            return None
        if kcal_level in self.nutrition:
            return self.nutrition[kcal_level]
        lower = [k for k in self.nutrition if k <= kcal_level]
        return self.nutrition[max(lower) if lower else min(self.nutrition)]

    def nutritional_meal_id(self, calorie_id: int | None, kcal_level: int | None = None):
        """The ``nutritional_meal_id`` to send for a portion, by kcal id or kcal value."""
        if calorie_id is not None and calorie_id in self.portions:
            return self.portions[calorie_id][1]
        if kcal_level is not None:
            for value, meal_id in self.portions.values():
                if value == kcal_level:
                    return meal_id
        return None


def _slot_of(code: str) -> int | None:
    """``"11.3"`` -> 3: the part after the dot is the meal slot."""
    try:
        return int(str(code).rsplit(".", 1)[-1])
    except ValueError:
        return None


def parse_dish(raw: dict[str, Any], diet_id: int, day: date) -> CatalogDish | None:
    slot = _slot_of(raw.get("code", ""))
    if slot is None:
        return None
    nutrition: dict[int, Nutrition] = {}
    portions: dict[int, tuple[int, int]] = {}
    for nv in raw.get("nutritionalValues") or []:
        try:
            if nv.get("calorieId") is not None and nv.get("mealId") is not None:
                portions[int(nv["calorieId"])] = (int(nv["value"]), int(nv["mealId"]))
            nutrition[int(nv["value"])] = Nutrition(
                kcal=float(nv.get("energy") or 0),
                protein=float(nv.get("protein") or 0),
                fat=float(nv.get("fat") or 0),
                fat_saturated=float(nv.get("fatSaturated") or 0),
                carbs=float(nv.get("carbohydrates") or 0),
                sugars=float(nv.get("sugars") or 0),
                salt=float(nv.get("salt") or 0),
            )
        except (KeyError, TypeError, ValueError):
            continue
    return CatalogDish(
        dish_id=str(raw.get("dishId") or raw.get("id")),
        code=str(raw.get("code")),
        slot=slot,
        title=(raw.get("description") or "").strip(),
        ingredients=(raw.get("ingredients") or "").strip(),
        allergens=[a.get("description", "") for a in raw.get("allergens") or []],
        tags=[t.get("description", "") for t in raw.get("tags") or []],
        nutrition=nutrition,
        image=(raw.get("pictureUrls") or {}).get("CARD_SMALL"),
        default=bool(raw.get("default", True)),
        diet_id=diet_id,
        day=day,
        portions=portions,
    )


@dataclass
class AddonOffer:
    """A meal of one diet that can be added to a day of another order."""

    diet_id: int
    diet_name: str
    product_id: str
    slot: int
    variant_id: str
    kcal_level: int
    price: float
    regular_price: float


@dataclass
class Promotion:
    code: str
    percent: float
    automatic: bool
    starts_at: datetime | None
    ends_at: datetime | None
    scope: str
    """``diet`` (diet days only), ``extras``, ``all`` (whole diet products) or ``order``."""
    min_days: int | None = None
    campaign: str | None = None

    def is_active(self, now: datetime) -> bool:
        return (self.starts_at is None or self.starts_at <= now) and (
            self.ends_at is None or now < self.ends_at
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "percent": self.percent,
            "automatic": self.automatic,
            "scope": self.scope,
            "starts_at": self.starts_at.isoformat() if self.starts_at else None,
            "ends_at": self.ends_at.isoformat() if self.ends_at else None,
            "min_days": self.min_days,
            "campaign": self.campaign,
        }


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_promotions(raw: dict[str, Any]) -> list[Promotion]:
    promos: list[Promotion] = []
    for p in raw.get("promotions") or []:
        if p.get("status") != "active":
            continue
        ext = p.get("promotion_extension") or {}
        if ext.get("hidden_from_web"):
            continue
        am = p.get("application_method") or {}
        try:
            percent = float(am.get("value") or (am.get("raw_value") or {}).get("value") or 0)
        except (TypeError, ValueError):
            percent = 0.0
        roles: set[str] = set()
        has_products = False
        for rule in am.get("target_rules") or []:
            if rule.get("attribute") == "items.metadata.diet_item_role":
                roles.update(v.get("value") for v in rule.get("values") or [])
            if rule.get("attribute") == "items.product.id":
                has_products = True
        if roles == {"day_base"}:
            scope = "diet"
        elif roles == {"extra"}:
            scope = "extras"
        elif has_products:
            scope = "all"
        else:
            scope = "order"
        min_days = None
        for cond in ext.get("conditions") or []:
            if cond.get("type") == "MIN_DIET_DAYS":
                min_days = (cond.get("config") or {}).get("min_days")
        campaign = p.get("campaign") or {}
        promos.append(
            Promotion(
                code=p.get("code", ""),
                percent=percent,
                automatic=bool(p.get("is_automatic")),
                starts_at=_dt(ext.get("starts_at")) or _dt(campaign.get("starts_at")),
                ends_at=_dt(ext.get("ends_at")) or _dt(campaign.get("ends_at")),
                scope=scope,
                min_days=min_days,
                campaign=campaign.get("name"),
            )
        )
    return promos


@dataclass
class DietProduct:
    product_id: str
    diet_id: int
    title: str
    selectable_menu: bool
    min_meals: int | None
    required_meals: list[int]
    variants: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


class Catalog:
    """Read-only access to the public parts of the new system."""

    def __init__(self, gateway: Gateway) -> None:
        self._gw = gateway

    async def async_day_dishes(self, diet_id: int, day: date) -> list[CatalogDish]:
        raw = await self._gw.get(
            "/dietary/days/dishes", params={"date": day.isoformat(), "dietId": diet_id}
        )
        return [d for d in (parse_dish(x, diet_id, day) for x in raw or []) if d]

    async def async_range_dishes(
        self, diet_id: int, start: date, end: date
    ) -> dict[date, list[CatalogDish]]:
        raw = await self._gw.get(
            "/dietary/days/dishes-date-range",
            params={"dietId": diet_id, "dateFrom": start.isoformat(), "dateTo": end.isoformat()},
        )
        out: dict[date, list[CatalogDish]] = {}
        for day in raw or []:
            if not day.get("hasDayData"):
                continue
            when = date.fromisoformat(str(day.get("date"))[:10])
            out[when] = [d for d in (parse_dish(x, diet_id, when) for x in day["dishes"]) if d]
        return out

    async def async_addon_offers(self, slot: int, kcal_level: int) -> list[AddonOffer]:
        """Diets whose ``slot`` meal can be added, priced at the closest level."""
        offers: dict[int, AddonOffer] = {}
        for selectable in ("false", "true"):
            raw = await self._gw.get(
                "/server/store/product-diets/additional-meals",
                params={"meal_id": slot, "has_selectable_menu": selectable},
            )
            for p in (raw or {}).get("products") or []:
                variants = p.get("variants") or []
                if not variants:
                    continue

                def level(v: dict[str, Any]) -> int:
                    try:
                        return int(str(v.get("kcal", "0")).split()[0])
                    except ValueError:
                        return 0

                fitting = [v for v in variants if level(v) <= kcal_level] or variants[:1]
                v = max(fitting, key=level)
                diet_id = int(p["bc_diet_id"])
                offers[diet_id] = AddonOffer(
                    diet_id=diet_id,
                    diet_name=str(p.get("title", "")).removeprefix("Dieta "),
                    product_id=p["id"],
                    slot=slot,
                    variant_id=v["variant_id"],
                    kcal_level=level(v),
                    price=float(v.get("calculated_amount") or 0),
                    regular_price=float(
                        v.get("original_amount") or v.get("calculated_amount") or 0
                    ),
                )
        return sorted(offers.values(), key=lambda o: o.diet_id)

    async def async_promotions(self) -> list[Promotion]:
        return parse_promotions(await self._gw.get("/server/store/promotions") or {})

    async def async_diet_products(self) -> list[DietProduct]:
        raw = await self._gw.get("/server/store/product-diets", params={"limit": 100})
        out = []
        for p in (raw or {}).get("products") or []:
            try:
                diet_id = int(p.get("bc_diet_id"))
            except (TypeError, ValueError):
                continue
            out.append(
                DietProduct(
                    product_id=p["id"],
                    diet_id=diet_id,
                    title=p.get("title", ""),
                    selectable_menu=bool(p.get("has_selectable_menu")),
                    min_meals=p.get("min_number_of_meals"),
                    required_meals=[int(m) for m in p.get("required_meals") or []],
                    variants=p.get("variants") or [],
                    raw=p,
                )
            )
        return out

    async def async_product_details(self, product_id: str) -> dict[str, Any]:
        return await self._gw.get(f"/server/store/product-diets/{product_id}/details")


def match_dish(title: str, options: list[CatalogDish]) -> CatalogDish | None:
    """Find ``title`` (from any source) among the options of one meal slot.

    Exact match on the normalized name first, then a prefix match (the old
    PDF sometimes shortens names), then the best word overlap if it is clear.
    """
    key = normalize_title(title)
    if not key or not options:
        return None
    for dish in options:
        if dish.key == key:
            return dish
    for dish in options:
        if dish.key.startswith(key) or key.startswith(dish.key):
            return dish
    words = set(re.findall(r"\w{3,}", key))
    best, best_score = None, 0.0
    for dish in options:
        other = set(re.findall(r"\w{3,}", dish.key))
        if not words or not other:
            continue
        score = len(words & other) / len(words | other)
        if score > best_score:
            best, best_score = dish, score
    return best if best_score >= 0.5 else None


def diet_id_from_name(name: str, products: list[DietProduct]) -> int | None:
    """Map an old-system diet name ("Wybór Menu 5 Posiłków 3000 kcal") to a diet id."""
    lowered = normalize_title(name)
    best: tuple[int, int] | None = None
    for p in products:
        title = normalize_title(p.title).removeprefix("dieta ")
        if title and title in lowered and (best is None or len(title) > best[0]):
            best = (len(title), p.diet_id)
    return best[1] if best else None


def kcal_from_name(name: str) -> int | None:
    match = re.search(r"(\d{3,4})\s*kcal", name or "", re.IGNORECASE)
    return int(match.group(1)) if match else None
