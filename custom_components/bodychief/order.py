"""Building a new diet order as a cart, up to (never including) payment.

"Dodaj mi dietę na 20 dni, wt-pt" becomes: pick the diet product and the
variant for the kcal level and meal set, take the first 20 deliverable days
on those weekdays from the shop's delivery calendar, then create a cart with
that diet plan. Address, consents and payment are left to the user on the
website: the shop keeps the cart id only in the browser (localStorage
``cart-storage``), so the result carries a one-line snippet that makes the
browser adopt the cart, plus the cart page URL.

No Home Assistant imports.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .catalog import Catalog, DietProduct, normalize_title
from .gateway import SHOP_URL, Gateway, GatewayError

_LOGGER = logging.getLogger(__name__)

REGION_ID = "reg_01KFFMCKAHD2P18NR2SYW464JY"
MAX_DAYS = 99
SEARCH_DAYS = 180

WEEKDAY_NAMES = {
    0: ("pn", "pon", "poniedzialek", "poniedziałek", "mon", "monday"),
    1: ("wt", "wto", "wtorek", "tue", "tuesday"),
    2: ("sr", "śr", "sro", "śro", "sroda", "środa", "wed", "wednesday"),
    3: ("cz", "czw", "czwartek", "thu", "thursday"),
    4: ("pt", "pia", "pią", "piatek", "piątek", "fri", "friday"),
    5: ("sb", "sob", "sobota", "sat", "saturday"),
    6: ("nd", "ndz", "nie", "niedz", "niedziela", "sun", "sunday"),
}
_NAME_TO_DAY = {name: day for day, names in WEEKDAY_NAMES.items() for name in names}


class OrderError(Exception):
    """The order cannot be prepared; the message is user-facing (Polish)."""


def _weekday(token: str) -> int:
    token = token.strip().lower().rstrip(".")
    if token.isdigit() and 1 <= int(token) <= 7:
        return int(token) - 1
    if token in _NAME_TO_DAY:
        return _NAME_TO_DAY[token]
    for name, day in _NAME_TO_DAY.items():
        if len(token) >= 3 and name.startswith(token):
            return day
    # Declined forms: "od wtorku do piątku", "w środy".
    for name, day in sorted(_NAME_TO_DAY.items(), key=lambda kv: -len(kv[0])):
        if len(name) >= 3 and token.startswith(name):
            return day
    raise OrderError(f"Nie rozumiem dnia tygodnia: {token!r}")


def parse_weekdays(value: Any) -> set[int]:
    """``"wt-pt"``, ``"pn,śr,pt"``, ``"robocze"``, ``[1, 2]`` -> Monday=0 set."""
    if value in (None, "", []):
        return {0, 1, 2, 3, 4}
    if isinstance(value, (list, tuple, set)):
        out: set[int] = set()
        for item in value:
            if isinstance(item, int):
                out.add(item % 7)
            else:
                out |= parse_weekdays(str(item))
        return out
    text = str(value).strip().lower()
    if text in ("robocze", "dni robocze", "weekdays", "pn-pt"):
        return {0, 1, 2, 3, 4}
    if text in ("wszystkie", "codziennie", "all", "daily", "cały tydzień"):
        return set(range(7))
    if text in ("weekend", "weekendy"):
        return {5, 6}
    text = re.sub(r"^od\s+", "", text)
    text = re.sub(r"\s+do\s+|\s*[-–]\s*", "-", text)
    out = set()
    for part in re.split(r"[,;/ ]+", text):
        part = part.strip()
        if not part or part in ("i", "oraz", "and"):
            continue
        if "-" in part or "–" in part:
            a, b = re.split(r"[-–]", part, maxsplit=1)
            start, end = _weekday(a), _weekday(b)
            day = start
            while True:
                out.add(day)
                if day == end:
                    break
                day = (day + 1) % 7
        else:
            out.add(_weekday(part))
    return out


def match_product(query: str | int, products: list[DietProduct]) -> DietProduct:
    if isinstance(query, int) or str(query).isdigit():
        for p in products:
            if p.diet_id == int(query):
                return p
        raise OrderError(f"Nie ma diety o numerze {query}")
    key = normalize_title(str(query)).removeprefix("dieta ").strip()
    exact = [p for p in products if normalize_title(p.title).removeprefix("dieta ") == key]
    if exact:
        return exact[0]
    partial = [p for p in products if key and key in normalize_title(p.title)]
    if len(partial) == 1:
        return partial[0]
    if partial:
        # "vege" matches Vege, Vege + Fish, Low IG Vege...: shortest title wins.
        return min(partial, key=lambda p: len(p.title))
    names = ", ".join(sorted(p.title for p in products))
    raise OrderError(f"Nie znam diety {query!r}. Dostępne: {names}")


def _kcal(value: Any) -> int | None:
    m = re.search(r"\d{3,4}", str(value or ""))
    return int(m.group(0)) if m else None


def pick_variant(details: dict[str, Any], kcal: int, meals: list[int]) -> dict[str, Any]:
    """The variant for a kcal level and a set of meal slots ("1,2,3,4,5")."""
    variants = details.get("variants") or []
    wanted = ",".join(str(m) for m in sorted(set(meals)))
    levels = sorted({k for v in variants if (k := _kcal(v.get("kcal")))})
    if kcal not in levels:
        raise OrderError(
            f"Ta dieta nie ma wariantu {kcal} kcal. Dostępne: " + ", ".join(str(k) for k in levels)
        )
    same_kcal = [v for v in variants if _kcal(v.get("kcal")) == kcal]
    for v in same_kcal:
        if str(v.get("meals") or "").replace(" ", "") == wanted:
            return v
    offered = sorted({str(v.get("meals")) for v in same_kcal}, key=len)
    raise OrderError(
        f"Ta dieta nie oferuje zestawu posiłków {wanted} przy {kcal} kcal. Możliwe: "
        + "; ".join(offered)
    )


def plan_dates(
    calendar: dict[date, dict[str, Any]],
    count: int,
    weekdays: set[int],
    start: date,
    now: datetime,
) -> list[date]:
    """First ``count`` deliverable days on ``weekdays`` from ``start``.

    A day needs a calendar entry, deliveries enabled and its cutoff ahead.
    Sunday boxes ride with Saturday's delivery, so a Sunday is only taken
    together with the Saturday before it.
    """

    def ok(day: date) -> bool:
        entry = calendar.get(day)
        if entry is None or entry.get("is_delivery_disabled"):
            return False
        cutoff = entry.get("implementation_date")
        if cutoff:
            try:
                when = datetime.fromisoformat(str(cutoff).replace("Z", "+00:00"))
            except ValueError:
                return False
            if when <= now:
                return False
        if day.weekday() < 5 and str(entry.get("type") or "normal") in ("weekend", "holiday"):
            # A holiday on a weekday is delivered as a weekend box.
            return 5 in weekdays and 6 in weekdays
        return True

    out: list[date] = []
    day = start
    end = start + timedelta(days=SEARCH_DAYS)
    while day <= end and len(out) < count:
        if day.weekday() in weekdays and ok(day):
            if day.weekday() == 6 and (day - timedelta(days=1)) not in out:
                day += timedelta(days=1)
                continue
            out.append(day)
        day += timedelta(days=1)
    return out


@dataclass
class OrderDraft:
    product_id: str
    diet: str
    diet_id: int
    variant_id: str
    kcal: int
    meals: list[int]
    dates: list[date]
    price_per_day: float | None
    promo_price_per_day: float | None
    cart_id: str | None = None
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    quote: dict[str, Any] | None = None

    @property
    def estimated_total(self) -> float | None:
        price = self.promo_price_per_day or self.price_per_day
        return round(price * len(self.dates), 2) if price is not None else None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "diet": self.diet,
            "diet_id": self.diet_id,
            "kcal": self.kcal,
            "meals": self.meals,
            "days": len(self.dates),
            "dates": [d.isoformat() for d in self.dates],
            "first_day": self.dates[0].isoformat() if self.dates else None,
            "last_day": self.dates[-1].isoformat() if self.dates else None,
            "price_per_day": self.price_per_day,
            "promo_price_per_day": self.promo_price_per_day,
            "estimated_total": self.estimated_total,
            "conflicts": self.conflicts,
            "cart_created": self.cart_id is not None,
        }
        if self.quote:
            out["quote"] = self.quote
        if self.cart_id:
            out["cart_id"] = self.cart_id
            out["cart_url"] = f"{SHOP_URL}/koszyk"
            out["browser_snippet"] = (
                "localStorage.setItem('cart-storage',JSON.stringify("
                f"{{state:{{cart_id:'{self.cart_id}',cart_owner_id:null}},version:0}}));"
                "location.href='/koszyk'"
            )
            out["next_steps"] = (
                "Koszyk jest gotowy, ale strona trzyma numer koszyka tylko w przeglądarce. "
                "Na bodychief.pl (zalogowany) wklej browser_snippet w konsoli przeglądarki "
                "albo poproś Claude, żeby otworzył koszyk w Chrome. Adres, zgody i płatność "
                "zostają po Twojej stronie."
            )
        return out


class OrderPlanner:
    """Turns a natural-language order into a cart."""

    def __init__(self, gateway: Gateway, catalog: Catalog) -> None:
        self._gw = gateway
        self._catalog = catalog

    async def _calendar(self, product_id: str, years: set[int]) -> dict[date, dict[str, Any]]:
        out: dict[date, dict[str, Any]] = {}
        for year in sorted(years):
            raw = await self._gw.get(
                "/server/store/delivery-calendar",
                params={"year": year, "available_products": product_id},
            )
            for e in (raw or {}).get("delivery_calendar_entries") or []:
                try:
                    out[date.fromisoformat(str(e.get("date"))[:10])] = e
                except ValueError:
                    continue
        return out

    async def async_draft(
        self,
        *,
        diet: str | int,
        kcal: int,
        meals: list[int],
        days: int,
        weekdays: set[int],
        start: date | None = None,
        today: date | None = None,
        now: datetime | None = None,
    ) -> OrderDraft:
        if not 1 <= days <= MAX_DAYS:
            raise OrderError(f"Liczba dni musi być od 1 do {MAX_DAYS}")
        if not weekdays:
            raise OrderError("Nie podano dni tygodnia")
        products = await self._catalog.async_diet_products()
        product = match_product(diet, products)
        details = await self._catalog.async_product_details(product.product_id)
        details = details.get("product", details) if isinstance(details, dict) else {}
        required = {int(m) for m in details.get("required_meals") or []}
        if missing := required - set(meals):
            raise OrderError(
                f"{product.title} wymaga posiłków: " + ", ".join(str(m) for m in sorted(missing))
            )
        variant = pick_variant(details, kcal, meals)

        now = now or datetime.now(UTC)
        today = today or now.date()
        first = max(start or today, today)
        calendar = await self._calendar(
            product.product_id, {first.year, (first + timedelta(days=SEARCH_DAYS)).year}
        )
        dates = plan_dates(calendar, days, weekdays, first, now)
        if len(dates) < days:
            raise OrderError(
                f"W kalendarzu dostaw jest tylko {len(dates)} wolnych dni na te dni tygodnia"
            )
        promo = variant.get("promotion_amount")
        return OrderDraft(
            product_id=product.product_id,
            diet=product.title,
            diet_id=product.diet_id,
            variant_id=variant["variant_id"],
            kcal=kcal,
            meals=sorted(set(meals)),
            dates=dates,
            price_per_day=variant.get("calculated_amount"),
            promo_price_per_day=float(promo) if promo else None,
        )

    @staticmethod
    def diet_body(draft: OrderDraft) -> dict[str, Any]:
        # Menus are chosen later (by the user, or the auto-pick): no dishes yet.
        return {
            "product_id": draft.product_id,
            "variant_id": draft.variant_id,
            "custom_name": None,
            "days": [
                {
                    "day": d.isoformat(),
                    "variant_id": draft.variant_id,
                    "has_selected_menu": False,
                    "configuration": [{"meal_id": str(m), "dish_id": None} for m in draft.meals],
                    "additional_meals": [],
                    "extras": [],
                    "utils": [],
                }
                for d in draft.dates
            ],
        }

    async def async_create_cart(self, draft: OrderDraft) -> OrderDraft:
        """Create a cart holding the diet. Never starts a payment."""
        created = await self._gw.post(
            "/server/store/carts", {"region_id": REGION_ID}, authenticated=True
        )
        cart_id = (created or {}).get("cart_id") or ((created or {}).get("cart") or {}).get("id")
        if not cart_id:
            raise OrderError("Sklep nie utworzył koszyka")
        body = self.diet_body(draft)
        try:
            await self._gw.post(f"/server/store/carts/{cart_id}/customer", authenticated=True)
        except GatewayError as err:
            _LOGGER.debug("Attaching the customer to the cart failed: %s", err)
        check = await self._gw.post(
            f"/server/store/carts/{cart_id}/validate-diet-plan", body, authenticated=True
        )
        conflicts = list((check or {}).get("conflicts") or [])
        draft.conflicts = conflicts
        if any(str(c.get("level", "")).upper() == "ERROR" for c in conflicts):
            msgs = "; ".join(str(c.get("message") or c.get("code")) for c in conflicts)
            raise OrderError(f"Sklep odrzucił dietę: {msgs}")
        await self._gw.post(
            f"/server/store/carts/{cart_id}",
            {**body, "shown_promotion_ids": []},
            authenticated=True,
        )
        draft.cart_id = cart_id
        try:
            cart = await self._gw.get(f"/server/store/carts/{cart_id}", authenticated=True)
            cart = (cart or {}).get("cart") or cart or {}
            draft.quote = {
                k: cart.get(k)
                for k in ("total", "subtotal", "discount_total", "item_total", "currency_code")
                if cart.get(k) is not None
            } or None
        except GatewayError as err:
            _LOGGER.debug("Cart read-back failed: %s", err)
        return draft
