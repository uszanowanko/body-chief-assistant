"""Natural-language ordering: weekdays, delivery dates, variants, the cart."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from custom_components.bodychief.catalog import DietProduct
from custom_components.bodychief.order import (
    OrderError,
    OrderPlanner,
    match_product,
    parse_weekdays,
    pick_variant,
    plan_dates,
)

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, {0, 1, 2, 3, 4}),
        ("wt-pt", {1, 2, 3, 4}),
        ("wt-piątek", {1, 2, 3, 4}),
        ("wtorek - piątek", {1, 2, 3, 4}),
        ("od wtorku do piątku", {1, 2, 3, 4}),
        ("pn, śr i pt", {0, 2, 4}),
        ("pt-pn", {4, 5, 6, 0}),
        ("robocze", {0, 1, 2, 3, 4}),
        ("weekend", {5, 6}),
        ("codziennie", set(range(7))),
        ([1, "czw"], {1, 3}),
    ],
)
def test_parse_weekdays(text, expected) -> None:
    assert parse_weekdays(text) == expected


def test_parse_weekdays_rejects_nonsense() -> None:
    with pytest.raises(OrderError, match="xyz"):
        parse_weekdays("xyz")


def _calendar(start: date, days: int, **overrides) -> dict[date, dict]:
    out = {}
    for i in range(days):
        day = start + timedelta(days=i)
        cutoff = datetime.combine(day - timedelta(days=2), datetime.min.time(), UTC)
        out[day] = {
            "date": day.isoformat(),
            "implementation_date": cutoff.isoformat(),
            "is_delivery_disabled": False,
            "type": "weekend" if day.weekday() >= 5 else "normal",
        }
    for iso, patch in overrides.items():
        out[date.fromisoformat(iso.replace("_", "-"))].update(patch)
    return out


def test_plan_dates_skips_passed_cutoffs_and_other_weekdays() -> None:
    cal = _calendar(date(2026, 11, 22), 60)
    got = plan_dates(cal, 5, {1, 2, 3, 4}, date(2026, 11, 22), NOW)
    # Tue 24 has its cutoff at 22 00:00, already passed at 10:00.
    assert got == [
        date(2026, 11, 25),
        date(2026, 11, 26),
        date(2026, 11, 27),
        date(2026, 12, 1),
        date(2026, 12, 2),
    ]


def test_plan_dates_skips_disabled_days_and_weekday_holidays() -> None:
    cal = _calendar(
        date(2026, 12, 20),
        30,
        **{
            "2026_12_24": {"is_delivery_disabled": True},
            "2026_12_25": {"type": "holiday"},
        },
    )
    got = plan_dates(cal, 3, {3, 4}, date(2026, 12, 20), NOW)
    assert got == [date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 7)]


def test_plan_dates_sunday_rides_with_saturday() -> None:
    cal = _calendar(date(2026, 11, 28), 20)
    assert plan_dates(cal, 2, {6}, date(2026, 11, 28), NOW) == []
    assert plan_dates(cal, 4, {5, 6}, date(2026, 11, 28), NOW) == [
        date(2026, 11, 28),
        date(2026, 11, 29),
        date(2026, 12, 5),
        date(2026, 12, 6),
    ]


DETAILS = {
    "required_meals": ["1", "3"],
    "variants": [
        {"variant_id": "v1", "kcal": "1500 kcal", "meals": "1,2,3,4,5", "calculated_amount": 99.0},
        {"variant_id": "v2", "kcal": "2000 kcal", "meals": "1,2,3,4,5", "calculated_amount": 110.0},
        {
            "variant_id": "v3",
            "kcal": "2000 kcal",
            "meals": "1,3,5",
            "calculated_amount": 80.0,
            "promotion_amount": "72.0",
        },
    ],
}


def test_pick_variant() -> None:
    assert pick_variant(DETAILS, 2000, [5, 1, 3])["variant_id"] == "v3"
    with pytest.raises(OrderError, match="1500, 2000"):
        pick_variant(DETAILS, 1800, [1, 3, 5])
    with pytest.raises(OrderError, match="1,2"):
        pick_variant(DETAILS, 2000, [1, 2])


PRODUCTS = [
    DietProduct("prod_menu", 47, "Wybór Menu", True, 3, [1, 3]),
    DietProduct("prod_vege", 12, "Vege", False, 3, []),
    DietProduct("prod_vf", 13, "Vege + Fish", False, 3, []),
]


def test_match_product() -> None:
    assert match_product("wybór menu", PRODUCTS).product_id == "prod_menu"
    assert match_product("Dieta Vege", PRODUCTS).product_id == "prod_vege"
    assert match_product("fish", PRODUCTS).product_id == "prod_vf"
    assert match_product(47, PRODUCTS).product_id == "prod_menu"
    with pytest.raises(OrderError, match="Dostępne"):
        match_product("keto", PRODUCTS)


def _planner(cal: dict[date, dict]):
    gateway = AsyncMock()
    gateway.get.side_effect = lambda path, **kw: (
        {"delivery_calendar_entries": [e for d, e in cal.items() if d.year == kw["params"]["year"]]}
        if path.endswith("delivery-calendar")
        else {"cart": {"id": "cart_1", "total": 1440, "currency_code": "pln"}}
    )
    gateway.post.side_effect = lambda path, body=None, **kw: (
        {"cart_id": "cart_1"}
        if path == "/server/store/carts"
        else {"conflicts": []}
        if path.endswith("validate-diet-plan")
        else {}
    )
    catalog = AsyncMock()
    catalog.async_diet_products.return_value = PRODUCTS
    catalog.async_product_details.return_value = {"product": DETAILS}
    return OrderPlanner(gateway, catalog), gateway


async def test_draft_and_cart_never_pays() -> None:
    planner, gateway = _planner(_calendar(date(2026, 11, 22), 90))
    draft = await planner.async_draft(
        diet="Wybór Menu",
        kcal=2000,
        meals=[1, 3, 5],
        days=20,
        weekdays=parse_weekdays("wt-pt"),
        now=NOW,
    )
    assert len(draft.dates) == 20
    assert {d.weekday() for d in draft.dates} == {1, 2, 3, 4}
    assert draft.estimated_total == 1440.0  # promo price per day

    await planner.async_create_cart(draft)
    paths = [c.args[0] for c in gateway.post.call_args_list]
    assert paths == [
        "/server/store/carts",
        "/server/store/carts/cart_1/customer",
        "/server/store/carts/cart_1/validate-diet-plan",
        "/server/store/carts/cart_1",
    ]
    assert not any("payment" in p or "complete" in p for p in paths)
    body = gateway.post.call_args_list[-1].args[1]
    assert len(body["days"]) == 20
    assert body["days"][0]["configuration"] == [
        {"meal_id": "1", "dish_id": None},
        {"meal_id": "3", "dish_id": None},
        {"meal_id": "5", "dish_id": None},
    ]
    out = draft.as_dict()
    assert out["cart_url"] == "https://bodychief.pl/koszyk"
    assert "cart_1" in out["browser_snippet"]
    assert out["quote"] == {"total": 1440, "currency_code": "pln"}


async def test_draft_requires_mandatory_meals() -> None:
    planner, _ = _planner(_calendar(date(2026, 11, 22), 90))
    with pytest.raises(OrderError, match="wymaga"):
        await planner.async_draft(diet=47, kcal=2000, meals=[2, 4], days=5, weekdays={0}, now=NOW)


async def test_cart_rejected_by_shop() -> None:
    planner, gateway = _planner(_calendar(date(2026, 11, 22), 90))
    draft = await planner.async_draft(
        diet=47, kcal=2000, meals=[1, 3, 5], days=2, weekdays={2}, now=NOW
    )
    gateway.post.side_effect = lambda path, body=None, **kw: (
        {"cart_id": "cart_1"}
        if path == "/server/store/carts"
        else {"conflicts": [{"level": "ERROR", "message": "Brak dostaw"}]}
        if path.endswith("validate-diet-plan")
        else {}
    )
    with pytest.raises(OrderError, match="Brak dostaw"):
        await planner.async_create_cart(draft)
    assert draft.cart_id is None
