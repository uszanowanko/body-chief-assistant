"""Fixtures for the Body Chief tests."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bodychief.api import (
    BodyChiefData,
    DayMenu,
    Dish,
    Meal,
    Order,
)
from custom_components.bodychief.const import DOMAIN

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration from custom_components."""
    yield


@pytest.fixture(autouse=True)
def frozen_today(freezer):
    """Pin "today", since the fixtures below use fixed delivery dates."""
    freezer.move_to("2026-08-19 12:00:00+02:00")
    yield freezer


@pytest.fixture
def order() -> Order:
    """An order running from two days ago until a week from now."""
    return Order(
        order_id="1000",
        id_order_new="2000",
        order_count_id="1000-1",
        city_id="26",
        stan_id="1",
        diet_name="Wybór Menu 5 Posiłków 3000 kcal",
        start_date=date(2026, 8, 17),
        end_date=date(2026, 8, 26),
        status="Zatwierdzony",
        editable=True,
        can_change_dish=True,
        price_per_day="70.00",
    )


def _meals(titles: dict[int, tuple[str, bool]]) -> dict[int, Meal]:
    from custom_components.bodychief.api import MEAL_SLOTS

    return {
        slot: Meal(slot=slot, name=MEAL_SLOTS[slot], title=title, is_default=is_default)
        for slot, (title, is_default) in titles.items()
    }


@pytest.fixture
def data(order: Order) -> BodyChiefData:
    """Two locked days plus two editable ones, the later still unplanned."""
    locked_titles = {slot: (f"Danie {slot}", True) for slot in range(1, 6)}
    picked_titles = {slot: (f"Wybrane {slot}", False) for slot in range(1, 6)}

    days = [
        DayMenu(day=date(2026, 8, 18), meals=_meals(locked_titles), order=order),
        DayMenu(day=date(2026, 8, 19), meals=_meals(locked_titles), order=order),
        DayMenu(
            day=date(2026, 8, 25),
            meals=_meals(picked_titles),
            day_id="900",
            editable=True,
            selections={1: "11", 2: "12", 3: "13", 4: "14", 5: "15"},
            order=order,
        ),
        DayMenu(
            day=date(2026, 8, 26),
            meals=_meals({1: ("Wybrane 1", False), 3: ("Danie 3", True)}),
            day_id="901",
            editable=True,
            selections={1: "21", 2: "0", 3: "0", 4: "0", 5: "0"},
            order=order,
        ),
    ]
    catalog = {
        date(2026, 8, 25): {
            slot: [Dish(f"1{slot}", f"Wybrane {slot}", "", "", "", "", "")] for slot in range(1, 6)
        },
        date(2026, 8, 26): {
            slot: [
                Dish(f"2{slot}", f"Opcja A {slot}", "", "", "", "", ""),
                Dish(f"3{slot}", f"Opcja B {slot}", "", "", "", "", ""),
            ]
            for slot in range(1, 6)
        },
    }
    return BodyChiefData(orders=[order], days=days, catalog=catalog)


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """A configured Body Chief account."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="user@example.com",
        unique_id="user@example.com",
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "hunter2"},
    )


@pytest.fixture
def mock_catalog():
    """The public shop catalogue (menus, promotions); no network in tests."""
    with patch("custom_components.bodychief.Catalog", autospec=True) as mock:
        catalog = mock.return_value
        catalog.async_promotions = AsyncMock(return_value=[])
        catalog.async_diet_products = AsyncMock(return_value=[])
        catalog.async_day_dishes = AsyncMock(return_value=[])
        catalog.async_range_dishes = AsyncMock(return_value={})
        catalog.async_addon_offers = AsyncMock(return_value=[])
        catalog.async_product_details = AsyncMock(return_value={})
        yield catalog


@pytest.fixture
def mock_account():
    """The new shop account: no orders there unless a test adds some."""
    with patch("custom_components.bodychief.AccountClient", autospec=True) as mock:
        account = mock.return_value
        account.async_get_data = AsyncMock(return_value=None)
        yield account


@pytest.fixture
def mock_client(data: BodyChiefData, mock_catalog, mock_account):
    """Patch the old-system API client used by the integration."""
    with patch("custom_components.bodychief.BodyChiefApiClient", autospec=True) as mock:
        client = mock.return_value
        client.async_login = AsyncMock(return_value=None)
        client.async_get_data = AsyncMock(return_value=data)
        client.async_set_dishes = AsyncMock(return_value=None)
        client.async_get_orders = AsyncMock(return_value=[])
        yield client
