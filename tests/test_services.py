"""Tests for the bodychief.select_dish action."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bodychief.api import BodyChiefApiError
from custom_components.bodychief.const import DOMAIN, SERVICE_SELECT_DISH


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> MockConfigEntry:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


async def _call(hass: HomeAssistant, **data) -> None:
    await hass.services.async_call(DOMAIN, SERVICE_SELECT_DISH, data, blocking=True)


async def test_select_dish_preserves_other_choices(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    """The API replaces the whole set, so every editable day must be resent."""
    await _call(hass, date="2026-08-26", meal="Obiad", dish_id="23")

    order, payload = mock_client.async_set_dishes.call_args.args
    assert order.order_id == "1000"
    assert payload == {
        # untouched day keeps its existing picks
        "900": {1: "11", 2: "12", 3: "13", 4: "14", 5: "15"},
        # only the requested slot changes
        "901": {1: "21", 2: "0", 3: "23", 4: "0", 5: "0"},
    }


async def test_select_dish_accepts_slot_number(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    await _call(hass, date="2026-08-26", meal=3, dish_id="23")
    assert mock_client.async_set_dishes.call_args.args[1]["901"][3] == "23"


async def test_select_dish_refreshes_afterwards(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    before = mock_client.async_get_data.call_count
    await _call(hass, date="2026-08-26", meal="Obiad", dish_id="23")
    await hass.async_block_till_done()
    assert mock_client.async_get_data.call_count > before


async def test_select_dish_rejects_locked_day(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    with pytest.raises(ServiceValidationError, match="2026-08-19"):
        await _call(hass, date="2026-08-19", meal="Obiad", dish_id="23")
    mock_client.async_set_dishes.assert_not_called()


async def test_select_dish_rejects_unknown_day(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    with pytest.raises(ServiceValidationError):
        await _call(hass, date="2030-01-01", meal="Obiad", dish_id="23")
    mock_client.async_set_dishes.assert_not_called()


async def test_select_dish_rejects_dish_not_on_offer(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    with pytest.raises(ServiceValidationError, match="99999"):
        await _call(hass, date="2026-08-26", meal="Obiad", dish_id="99999")
    mock_client.async_set_dishes.assert_not_called()


async def test_select_dish_surfaces_api_failure(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    mock_client.async_set_dishes.side_effect = BodyChiefApiError("rejected")
    with pytest.raises(ServiceValidationError, match="rejected"):
        await _call(hass, date="2026-08-26", meal="Obiad", dish_id="23")


async def test_select_dish_without_active_order(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    setup_entry.runtime_data.coordinator.data = None
    with pytest.raises(ServiceValidationError):
        await _call(hass, date="2026-08-26", meal="Obiad", dish_id="23")


async def test_select_dish_only_resubmits_the_owning_order(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    """With two diets running, a save must touch only the diet that owns the day."""
    from datetime import date

    from custom_components.bodychief.api import (
        BodyChiefData,
        DayMenu,
        Dish,
        Meal,
        Order,
    )

    def _order(order_id: str) -> Order:
        return Order(
            order_id=order_id,
            id_order_new=f"n{order_id}",
            order_count_id=f"{order_id}-1",
            city_id="26",
            stan_id="1",
            diet_name=f"Diet {order_id}",
            start_date=date(2026, 8, 17),
            end_date=date(2026, 9, 30),
            status="Zatwierdzony",
            editable=True,
            can_change_dish=True,
            price_per_day="70.00",
        )

    week, ahead = _order("week"), _order("ahead")
    meal = Meal(slot=3, name="Obiad", title="x", is_default=False)
    data = BodyChiefData(
        orders=[week, ahead],
        days=[
            DayMenu(
                day=date(2026, 8, 25),
                meals={3: meal},
                day_id="900",
                editable=True,
                selections={1: "0", 2: "0", 3: "0", 4: "0", 5: "0"},
                order=week,
            ),
            DayMenu(
                day=date(2026, 9, 2),
                meals={3: meal},
                day_id="950",
                editable=True,
                selections={1: "0", 2: "0", 3: "0", 4: "0", 5: "0"},
                order=ahead,
            ),
        ],
        catalog={date(2026, 9, 2): {3: [Dish("77", "Opcja", "", "", "", "", "")]}},
    )
    setup_entry.runtime_data.coordinator.data = data

    await _call(hass, date="2026-09-02", meal="Obiad", dish_id="77")

    order, payload = mock_client.async_set_dishes.call_args.args
    assert order.order_id == "ahead"
    assert set(payload) == {"950"}
