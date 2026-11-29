"""The customer's side of the new Body Chief system: orders, menu picks, add-ons.

Shapes come from the storefront's code (see ``gateway.py``). The order list is
Medusa's ``/store/customers/me/orders``; each order holds ``diet_plans``, each
plan holds ``days`` with a ``configuration`` (one dish per meal slot),
``additional_meals`` (meals bought from other diets) and ``utils``.

Every change - picking a dish, adding a meal from another diet - is the same
request: ``POST /orders/{id}/diet-plans/{plan}`` with the new state of the
affected days. ``validate-changes`` is its dry run and reports the price
difference and any conflict (past cutoff, dish unavailable, payment needed),
so it is always called first.

The orders are converted into the same :class:`~.api.Order` / :class:`~.api.DayMenu`
model the old system uses, so entities and services do not care which system
an order lives in.

No Home Assistant imports, so it can be exercised standalone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .api import MEAL_SLOTS, BodyChiefData, DayMenu, Dish, Meal, Order
from .catalog import Catalog, CatalogDish, DietProduct
from .gateway import SHOP_URL, Gateway, GatewayError

_LOGGER = logging.getLogger(__name__)

ORDERS_PAGE = 50
# Orders that ended longer ago than this are not loaded on every poll.
PAST_ORDER_DAYS = 3
FUTURE_DAYS = 60

ACTIVE_PLAN_STATUSES = {"new", "pending", "active"}
LIVE_DAY_STATUSES = {"scheduled"}
# Conflicts that make a change impossible; anything else is a warning.
BLOCKING_LEVELS = {"error", "blocking", "critical"}
PAYMENT_CODES = {"PRICING_DIFF_PAYMENT_REQUIRED"}


class ChangeRejected(GatewayError):
    """The shop refused a change (cutoff passed, dish unavailable, ...)."""

    def __init__(self, message: str, conflicts: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.conflicts = conflicts


@dataclass
class ChangeResult:
    """Outcome of a diet-plan change (or of its dry run)."""

    order_id: str
    diet_plan_id: str
    dry_run: bool
    price_diff: float = 0.0
    status: str | None = None
    """``confirmed``, or ``pending``/``requested`` when payment or approval is needed."""
    order_change_id: str | None = None
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    breakdown: list[dict[str, Any]] = field(default_factory=list)

    @property
    def payment_url(self) -> str | None:
        if self.order_change_id and self.status not in (None, "confirmed"):
            return f"{SHOP_URL}/order/{self.order_id}/order-change/{self.order_change_id}"
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "diet_plan_id": self.diet_plan_id,
            "dry_run": self.dry_run,
            "price_diff": self.price_diff,
            "status": self.status,
            "payment_url": self.payment_url,
            "conflicts": [
                {k: c.get(k) for k in ("code", "level", "day", "message")} for c in self.conflicts
            ],
        }


@dataclass
class AddonRequest:
    """One meal from another diet to add to one delivery day."""

    day: date
    slot: int
    dish: CatalogDish
    product_id: str
    variant_id: str
    kcal_level: int | None = None
    quantity: int = 1


def _day_of(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _int(value: Any) -> int | None:
    try:
        return int(str(value).split()[0])
    except (TypeError, ValueError, IndexError):
        return None


def _order_id(order: dict[str, Any]) -> str | None:
    """The order list names it ``order_id``, the single-order endpoint ``id``."""
    value = order.get("id") or order.get("order_id")
    return str(value) if value else None


def _is_slim(plan: dict[str, Any]) -> bool:
    """True when an active plan's days lack what the menu is built from."""
    if str(plan.get("status")) not in ACTIVE_PLAN_STATUSES:
        return False
    days = plan.get("days")
    if days is None:
        return True
    return any("configuration" not in d for d in days if isinstance(d, dict))


def _kcal_of(day: dict[str, Any], plan: dict[str, Any]) -> int | None:
    for source in (day, day.get("base_product") or {}, plan, plan.get("variant") or {}):
        values = source.get("variant_option_values") or {}
        if isinstance(values, dict) and (k := _int(values.get("kcal"))):
            return k
    return None


def _bc_kcal_id(day: dict[str, Any], plan: dict[str, Any]) -> int | None:
    for source in (day.get("base_product") or {}, plan.get("product") or {}):
        ids = source.get("bc_kcal_ids")
        if isinstance(ids, list) and len(ids) == 1:
            return _int(ids[0])
        if isinstance(ids, (int, str)):
            return _int(ids)
    for source in (day.get("variant") or {}, plan.get("variant") or {}):
        if (v := _int((source.get("metadata") or {}).get("bc_kcal_id"))) is not None:
            return v
    return None


def _to_dish(d: CatalogDish) -> Dish:
    macros = ""
    if d.nutrition:
        n = d.nutrition[max(d.nutrition)]
        macros = f"B {n.protein:.0f} g, T {n.fat:.0f} g, W {n.carbs:.0f} g"
    return Dish(
        dish_id=d.dish_id,
        title=d.title,
        description=d.ingredients,
        macros=macros,
        allergens=", ".join(d.allergens),
        tags=", ".join(d.tags),
        image=d.image or "",
    )


class AccountClient:
    """Orders of the signed-in customer in the new system."""

    def __init__(self, gateway: Gateway, catalog: Catalog) -> None:
        self._gw = gateway
        self._catalog = catalog
        self._products: dict[str, DietProduct] = {}
        self._calendar: dict[tuple[str, int], dict[date, dict[str, Any]]] = {}
        self._calendar_at: dict[tuple[str, int], datetime] = {}

    # ----------------------------------------------------------------- reads

    async def async_raw_orders(self) -> list[dict[str, Any]]:
        orders: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = await self._gw.get(
                "/server/store/customers/me/orders",
                params={"limit": ORDERS_PAGE, "offset": offset, "order": "-created_at"},
                authenticated=True,
            )
            batch = (page or {}).get("orders") or []
            orders.extend(batch)
            offset += len(batch)
            if not batch or offset >= int((page or {}).get("count") or 0) or offset >= 200:
                return orders

    async def async_raw_order(self, order_id: str) -> dict[str, Any]:
        raw = await self._gw.get(f"/server/store/orders/{order_id}", authenticated=True)
        return (raw or {}).get("order") or raw or {}

    async def _products_by_id(self) -> dict[str, DietProduct]:
        if not self._products:
            try:
                self._products = {
                    p.product_id: p for p in await self._catalog.async_diet_products()
                }
            except GatewayError as err:
                _LOGGER.debug("Diet products unavailable: %s", err)
        return self._products

    async def async_delivery_calendar(self, product_id: str, year: int) -> dict[date, dict]:
        """``date -> entry`` with ``implementation_date`` (the edit cutoff)."""
        key = (product_id, year)
        fetched = self._calendar_at.get(key)
        if fetched and datetime.now() - fetched < timedelta(minutes=30):
            return self._calendar[key]
        raw = await self._gw.get(
            "/server/store/delivery-calendar",
            params={"year": year, "available_products": product_id},
        )
        entries = {}
        for e in (raw or {}).get("delivery_calendar_entries") or []:
            if (d := _day_of(e.get("date"))) is not None:
                entries[d] = e
        self._calendar[key] = entries
        self._calendar_at[key] = datetime.now()
        return entries

    async def async_get_data(self, today: date | None = None) -> BodyChiefData | None:
        """Running and upcoming diet plans, as the shared data model."""
        today = today or date.today()
        products = await self._products_by_id()
        orders: list[Order] = []
        days: list[DayMenu] = []
        catalog: dict[date, dict[int, list[Dish]]] = {}

        for raw_order in await self.async_raw_orders():
            plans = raw_order.get("diet_plans")
            if plans is None or any(_is_slim(p) for p in plans or []):
                # The order list carries trimmed days (no meals, product or
                # price); only the single-order endpoint has the full shape.
                if (order_id := _order_id(raw_order)) is None:
                    _LOGGER.warning("Listed order without an id: %s", sorted(raw_order))
                    full = {}
                else:
                    try:
                        full = await self.async_raw_order(order_id)
                    except GatewayError as err:
                        _LOGGER.warning("Order %s details unavailable: %s", order_id, err)
                        full = {}
                if full.get("diet_plans") is not None:
                    raw_order = full
                    plans = full["diet_plans"]
                elif plans is None:
                    continue
            for plan in plans or []:
                if str(plan.get("status")) not in ACTIVE_PLAN_STATUSES:
                    continue
                built = await self._build_plan(raw_order, plan, products, today)
                if built is None:
                    continue
                order, plan_days, plan_catalog = built
                orders.append(order)
                days.extend(plan_days)
                for when, by_slot in plan_catalog.items():
                    catalog.setdefault(when, {}).update(by_slot)

        if not orders:
            return None
        return BodyChiefData(
            orders=sorted(orders, key=lambda o: o.start_date),
            days=sorted(days, key=lambda d: d.day),
            catalog=catalog,
        )

    async def _build_plan(
        self,
        raw_order: dict[str, Any],
        plan: dict[str, Any],
        products: dict[str, DietProduct],
        today: date,
    ) -> tuple[Order, list[DayMenu], dict[date, dict[int, list[Dish]]]] | None:
        raw_days = [
            d
            for d in plan.get("days") or []
            if _day_of(d.get("date")) and str(d.get("status")) != "cancelled"
        ]
        if not raw_days:
            return None
        dates = sorted(_day_of(d["date"]) for d in raw_days)
        if dates[-1] < today - timedelta(days=PAST_ORDER_DAYS):
            return None

        product = plan.get("product") or {}
        base = next((d["base_product"] for d in raw_days if d.get("base_product")), {})
        product_id = plan.get("product_id") or product.get("id") or base.get("id")
        known = products.get(product_id or "")
        diet_id = (
            _int(product.get("bc_diet_id"))
            or _int(base.get("bc_diet_id"))
            or (known.diet_id if known else None)
        )
        selectable = bool(
            product.get("has_selectable_menu", known.selectable_menu if known else False)
        )
        title = (
            product.get("title") or base.get("title") or (known.title if known else "")
        ) or "Body Chief"
        kcal = _kcal_of(raw_days[0], plan)
        order = Order(
            order_id=str(_order_id(raw_order)),
            id_order_new=str(plan.get("id")),
            order_count_id=str(raw_order.get("display_id") or _order_id(raw_order)),
            city_id="",
            stan_id="",
            diet_name=f"{title} {kcal} kcal" if kcal else title,
            start_date=dates[0],
            end_date=dates[-1],
            status=str(plan.get("status")),
            editable=True,
            can_change_dish=selectable,
            price_per_day=str(raw_days[0].get("base_unit_price") or ""),
            source="new",
            diet_plan_id=str(plan.get("id")),
            product_id=product_id,
            diet_id=diet_id,
            kcal=kcal,
            bc_kcal_id=_bc_kcal_id(raw_days[0], plan),
        )

        window_start = max(dates[0], today - timedelta(days=PAST_ORDER_DAYS))
        window_end = min(dates[-1], today + timedelta(days=FUTURE_DAYS))
        menus: dict[date, list[CatalogDish]] = {}
        if diet_id is not None and window_start <= window_end:
            try:
                menus = await self._catalog.async_range_dishes(diet_id, window_start, window_end)
            except GatewayError as err:
                _LOGGER.debug("Menu of diet %s unavailable: %s", diet_id, err)
        addon_menus = await self._addon_menus(raw_days, window_start, window_end)

        cutoffs: dict[date, dict[str, Any]] = {}
        if product_id:
            for year in {d.year for d in dates if window_start <= d <= window_end}:
                try:
                    cutoffs.update(await self.async_delivery_calendar(product_id, year))
                except GatewayError as err:
                    _LOGGER.debug("Delivery calendar unavailable: %s", err)

        now = datetime.now().astimezone()
        out_days: list[DayMenu] = []
        catalog: dict[date, dict[int, list[Dish]]] = {}
        for raw in raw_days:
            when = _day_of(raw["date"])
            if when is None or not window_start <= when <= window_end:
                continue
            options = menus.get(when, [])
            by_id = {d.dish_id: d for d in options}
            meals: dict[int, Meal] = {}
            selections: dict[int, str] = {}
            menu_chosen = raw.get("has_selected_menu") is True
            for cfg in raw.get("configuration") or []:
                slot = _int(cfg.get("meal_id"))
                if slot not in MEAL_SLOTS:
                    continue
                dish_id = str(cfg.get("dish_id") or "").strip()
                picked = bool(cfg.get("is_customer_selected"))
                dish = by_id.get(dish_id)
                meals[slot] = Meal(
                    slot=slot,
                    name=MEAL_SLOTS[slot],
                    title=dish.title if dish else (cfg.get("dish_code") or dish_id),
                    is_default=not picked,
                )
                selections[slot] = dish_id if dish_id and (picked or menu_chosen) else "0"
            if not meals:
                # No configuration on the day: the diet's defaults get delivered.
                for dish in options:
                    if dish.default and dish.slot in MEAL_SLOTS and dish.slot not in meals:
                        meals[dish.slot] = Meal(
                            slot=dish.slot,
                            name=MEAL_SLOTS[dish.slot],
                            title=dish.title,
                            is_default=True,
                        )
                        selections[dish.slot] = "0"

            addons = []
            for extra in raw.get("additional_meals") or []:
                slot = _int(extra.get("meal_id"))
                extra_diet = _int((extra.get("product") or {}).get("bc_diet_id"))
                dish = next(
                    (
                        d
                        for d in addon_menus.get((extra_diet, when), [])
                        if d.dish_id == str(extra.get("dish_id"))
                    ),
                    None,
                )
                name = (extra.get("product") or {}).get("title", "")
                addons.append(
                    Meal(
                        slot=slot or 0,
                        name=f"{MEAL_SLOTS.get(slot or 0, 'Dodatek')} ({name})".strip(),
                        title=dish.title if dish else str(extra.get("dish_code") or ""),
                        is_default=False,
                    )
                )

            entry = cutoffs.get(when) or {}
            cutoff = _dt(entry.get("implementation_date"))
            open_for_edit = (
                str(raw.get("status")) in LIVE_DAY_STATUSES
                and when >= now.date()
                and not entry.get("is_delivery_disabled")
                and (cutoff is None or cutoff > now)
                and bool(entry or cutoff)
            )
            day = DayMenu(
                day=when,
                meals=meals,
                day_id=str(raw.get("id")) if open_for_edit else None,
                editable=open_for_edit and selectable,
                selections=selections if open_for_edit and selectable else {},
                order=order,
                deadline=cutoff,
                raw=raw,
                addons=addons,
            )
            if open_for_edit and selectable and options:
                catalog[when] = {
                    slot: [_to_dish(d) for d in options if d.slot == slot] for slot in MEAL_SLOTS
                }
            out_days.append(day)
        return order, out_days, catalog

    async def _addon_menus(
        self, raw_days: list[dict[str, Any]], start: date, end: date
    ) -> dict[tuple[int | None, date], list[CatalogDish]]:
        diets = {
            _int((extra.get("product") or {}).get("bc_diet_id"))
            for d in raw_days
            for extra in d.get("additional_meals") or []
        } - {None}
        out: dict[tuple[int | None, date], list[CatalogDish]] = {}
        for diet in diets:
            try:
                menus = await self._catalog.async_range_dishes(diet, start, end)
            except GatewayError:
                continue
            for when, dishes in menus.items():
                out[(diet, when)] = dishes
        return out

    # ---------------------------------------------------------------- writes

    @staticmethod
    def _utils(raw: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {k: u.get(k) for k in ("product_id", "variant_id", "quantity") if u.get(k) is not None}
            for u in raw.get("utils") or []
        ]

    @staticmethod
    def _config_entry(dish: CatalogDish, order: Order, slot: int, picked: bool) -> dict[str, Any]:
        return {
            "meal_id": str(slot),
            "dish_id": str(dish.dish_id),
            "dish_code": dish.code,
            "nutritional_meal_id": dish.nutritional_meal_id(order.bc_kcal_id, order.kcal),
            "is_customer_selected": picked,
        }

    def build_day_update(
        self,
        day: DayMenu,
        picks: dict[int, CatalogDish] | None = None,
        addons: list[AddonRequest] | None = None,
    ) -> dict[str, Any]:
        """The ``diet_days[]`` element for one day with ``picks`` and ``addons`` applied."""
        assert day.raw is not None and day.order is not None
        raw, order = day.raw, day.order
        update: dict[str, Any] = {"id": raw["id"]}
        if raw.get("variant_id"):
            update["variant_id"] = raw["variant_id"]
        if picks:
            configuration = []
            seen = set()
            for cfg in raw.get("configuration") or []:
                slot = _int(cfg.get("meal_id"))
                if slot in picks:
                    configuration.append(self._config_entry(picks[slot], order, slot, True))
                    seen.add(slot)
                else:
                    configuration.append(
                        {
                            k: cfg.get(k)
                            for k in (
                                "meal_id",
                                "dish_id",
                                "dish_code",
                                "nutritional_meal_id",
                                "is_customer_selected",
                            )
                        }
                    )
            for slot, dish in picks.items():
                if slot not in seen:
                    configuration.append(self._config_entry(dish, order, slot, True))
            update["configuration"] = configuration
            update["has_selected_menu"] = all(c.get("is_customer_selected") for c in configuration)
        else:
            update["has_selected_menu"] = bool(raw.get("has_selected_menu"))
        if addons:
            lines = [
                {
                    k: a.get(k)
                    for k in (
                        "id",
                        "meal_id",
                        "dish_id",
                        "dish_code",
                        "nutritional_meal_id",
                        "product_id",
                        "variant_id",
                        "quantity",
                    )
                    if a.get(k) is not None
                }
                for a in raw.get("additional_meals") or []
            ]
            for req in addons:
                existing = next(
                    (
                        line
                        for line in lines
                        if line.get("dish_id") == req.dish.dish_id
                        and line.get("variant_id") == req.variant_id
                    ),
                    None,
                )
                if existing is not None:
                    existing["quantity"] = int(existing.get("quantity") or 1) + req.quantity
                    continue
                lines.append(
                    {
                        "meal_id": str(req.slot),
                        "dish_id": req.dish.dish_id,
                        "dish_code": req.dish.code,
                        "nutritional_meal_id": req.dish.nutritional_meal_id(None, req.kcal_level)
                        or next(iter(req.dish.portions.values()), (0, None))[1],
                        "product_id": req.product_id,
                        "variant_id": req.variant_id,
                        "quantity": req.quantity,
                    }
                )
            update["additional_meals"] = lines
        update["utils"] = self._utils(raw)
        return update

    async def async_change(
        self, order: Order, updates: list[dict[str, Any]], *, dry_run: bool, allow_payment=False
    ) -> ChangeResult:
        """Validate, then (unless ``dry_run``) commit changes to one diet plan.

        A change that costs money is only committed with ``allow_payment``; it
        then waits on the shop's order-change page for the customer to pay.
        """
        base = f"/server/store/orders/{order.order_id}/diet-plans/{order.diet_plan_id}"
        check = await self._gw.post(
            f"{base}/validate-changes",
            {
                "updates": [
                    {"diet_day_id": u["id"], **{k: v for k, v in u.items() if k != "id"}}
                    for u in updates
                ],
                "show_pricing_on_error": True,
            },
            authenticated=True,
        )
        pricing = (check or {}).get("pricing") or {}
        conflicts = list((check or {}).get("conflicts") or [])
        result = ChangeResult(
            order_id=order.order_id,
            diet_plan_id=str(order.diet_plan_id),
            dry_run=dry_run,
            price_diff=float(pricing.get("diff") or 0),
            conflicts=conflicts,
            breakdown=list(pricing.get("breakdown") or []),
        )
        blocking = [
            c
            for c in conflicts
            if str(c.get("level", "")).lower() in BLOCKING_LEVELS
            and not (allow_payment and c.get("code") in PAYMENT_CODES)
        ]
        if blocking:
            raise ChangeRejected(
                "; ".join(str(c.get("message") or c.get("code")) for c in blocking), conflicts
            )
        if result.price_diff > 0 and not allow_payment:
            raise ChangeRejected(
                f"Zmiana kosztuje {result.price_diff:.2f} zł - potwierdź płatność", conflicts
            )
        if dry_run:
            return result
        committed = await self._gw.post(
            base, {"diet_days": updates}, authenticated=True, retry_on_disconnect=False
        )
        change = (committed or {}).get("order_change") or committed or {}
        result.status = change.get("status")
        result.order_change_id = change.get("id")
        return result
