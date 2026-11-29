"""Reading orders of the new system into the shared data model."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from custom_components.bodychief.account import AccountClient
from custom_components.bodychief.catalog import CatalogDish, DietProduct

PRODUCT = "prod_wm"
TODAY = date(2026, 11, 28)
DAY = date(2026, 12, 1)


def _dish(slot: int, dish_id: str, title: str, default: bool) -> CatalogDish:
    return CatalogDish(
        dish_id=dish_id,
        code=f"11.{slot}",
        slot=slot,
        title=title,
        ingredients="",
        allergens=[],
        tags=[],
        nutrition={},
        image=None,
        default=default,
        diet_id=47,
        day=DAY,
    )


MENU = [_dish(s, f"{s}00", f"Default {s}", True) for s in range(1, 6)] + [
    _dish(s, f"{s}01", f"Other {s}", False) for s in range(1, 6)
]


class FakeCatalog:
    async def async_diet_products(self) -> list[DietProduct]:
        return [DietProduct(PRODUCT, 47, "Wybór Menu", True, None, [], [])]

    async def async_range_dishes(self, diet_id, start, end):
        assert diet_id == 47
        return {DAY: MENU}


def _full_day(configuration: list[dict[str, Any]] | None) -> dict[str, Any]:
    day: dict[str, Any] = {
        "id": "day1",
        "status": "scheduled",
        "date": "2026-12-01",
        "has_selected_menu": False,
        "base_unit_price": 101,
        "base_product": {
            "id": PRODUCT,
            "title": "Wybór Menu",
            "bc_diet_id": "47",
            "variant_option_values": {"kcal": "3000 kcal"},
        },
        "additional_meals": [],
        "utils": [],
    }
    if configuration is not None:
        day["configuration"] = configuration
    return day


CONFIG = [
    {"meal_id": str(s), "dish_id": f"{s}00", "is_customer_selected": False} for s in range(1, 6)
]


class FakeGateway:
    def __init__(self, listed_day: dict[str, Any], detail_day: dict[str, Any] | None) -> None:
        self.listed_day = listed_day
        self.detail_day = detail_day
        self.detail_calls = 0

    async def get(self, path: str, **kw: Any) -> Any:
        if path == "/server/store/customers/me/orders":
            plan = {"id": "dp1", "status": "new", "days": [self.listed_day]}
            return {
                "orders": [{"order_id": "order_1", "display_id": 1953430, "diet_plans": [plan]}],
                "count": 1,
            }
        if path == "/server/store/orders/order_1":
            self.detail_calls += 1
            if self.detail_day is None:
                return {"order": {"id": "order_1"}}
            plan = {"id": "dp1", "status": "new", "product_id": PRODUCT, "days": [self.detail_day]}
            return {"order": {"id": "order_1", "display_id": 1953430, "diet_plans": [plan]}}
        if path == "/server/store/delivery-calendar":
            return {
                "delivery_calendar_entries": [
                    {
                        "date": "2026-12-01T00:00:00.000Z",
                        "implementation_date": "2026-11-29T13:00:00.000Z",
                    }
                ]
            }
        raise AssertionError(path)


def _client(gw: FakeGateway) -> AccountClient:
    return AccountClient(gw, FakeCatalog())  # type: ignore[arg-type]


async def test_slim_listed_days_are_refetched_in_full(freezer) -> None:
    freezer.move_to(datetime(2026, 11, 28, 23, 0, tzinfo=UTC))
    slim = {"id": "day1", "status": "scheduled", "date": "2026-12-01"}
    gw = FakeGateway(slim, _full_day(CONFIG))

    data = await _client(gw).async_get_data(TODAY)

    assert gw.detail_calls == 1
    assert data is not None
    order = data.orders[0]
    assert order.diet_id == 47
    assert order.kcal == 3000
    assert order.diet_name == "Wybór Menu 3000 kcal"
    day = data.days[0]
    assert day.editable
    assert day.unplanned_slots == [1, 2, 3, 4, 5]
    assert day.meals[3].title == "Default 3"
    assert day.meals[3].is_default
    assert data.choice_deadline == datetime(2026, 11, 29, 13, 0, tzinfo=UTC)


async def test_days_without_configuration_show_the_diet_defaults(freezer) -> None:
    freezer.move_to(datetime(2026, 11, 28, 23, 0, tzinfo=UTC))
    gw = FakeGateway(_full_day([]), None)

    data = await _client(gw).async_get_data(TODAY)

    assert data is not None
    day = data.days[0]
    assert {s: m.title for s, m in day.meals.items()} == {s: f"Default {s}" for s in range(1, 6)}
    assert all(m.is_default for m in day.meals.values())
    assert day.unplanned_slots == [1, 2, 3, 4, 5]


async def test_full_listed_days_need_no_extra_request(freezer) -> None:
    freezer.move_to(datetime(2026, 11, 28, 23, 0, tzinfo=UTC))
    gw = FakeGateway(_full_day(CONFIG), _full_day(CONFIG))

    data = await _client(gw).async_get_data(TODAY)

    assert gw.detail_calls == 0
    assert data is not None and data.days[0].editable
