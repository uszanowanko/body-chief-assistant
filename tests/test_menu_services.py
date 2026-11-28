"""Menu planning actions and the auto-pick before the choice deadline."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.bodychief.const import (
    CONF_AUTO_PICK,
    DOMAIN,
    EVENT_AUTO_SELECTED,
    SERVICE_AUTO_SELECT,
    SERVICE_GET_MENU_OPTIONS,
    SERVICE_SELECT_DISHES,
)


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> MockConfigEntry:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


async def _call(hass: HomeAssistant, service: str, **data):
    return await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=True
    )


async def test_get_menu_options_lists_editable_days(hass: HomeAssistant, setup_entry) -> None:
    resp = await _call(hass, SERVICE_GET_MENU_OPTIONS, start_date="2026-08-19", days=3)
    days = {d["date"]: d for d in resp["days"]}
    # Locked 19th is skipped; both editable days are reported.
    assert set(days) == {"2026-08-25", "2026-08-26"}
    day = days["2026-08-26"]
    obiad = next(m for m in day["meals"] if m["meal"] == "Obiad")
    assert {o["dish_id"] for o in obiad["options"]} == {"23", "33"}
    assert obiad["suggested_dish_id"] in {"23", "33"}
    # Slot 1 is already chosen, so it is not part of the proposal.
    assert "1" not in day["suggestion"]
    assert set(day["suggestion"]) == {"2", "3", "4", "5"}


async def test_select_dishes_routes_to_owning_system(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    resp = await _call(
        hass,
        SERVICE_SELECT_DISHES,
        selections=[
            {"date": "2026-08-26", "meal": "Obiad", "dish_id": "33"},
            {"date": "2026-08-26", "meal": "kolacja", "dish_id": "25"},
        ],
    )
    assert resp["applied"] == {"2026-08-26": {"Obiad": "Opcja B 3", "Kolacja": "Opcja A 5"}}
    payload = mock_client.async_set_dishes.call_args.args[1]
    assert payload["901"] == {1: "21", 2: "0", 3: "33", 4: "0", 5: "25"}


async def test_select_dishes_dry_run_changes_nothing(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    resp = await _call(
        hass,
        SERVICE_SELECT_DISHES,
        selections=[{"date": "2026-08-26", "meal": 3, "dish_id": "33"}],
        dry_run=True,
    )
    assert resp["dry_run"] is True
    mock_client.async_set_dishes.assert_not_called()


async def test_auto_select_fills_only_empty_slots(
    hass: HomeAssistant, setup_entry, mock_client
) -> None:
    events = []
    hass.bus.async_listen(EVENT_AUTO_SELECTED, events.append)
    await _call(hass, SERVICE_AUTO_SELECT, dates=["2026-08-26"])
    payload = mock_client.async_set_dishes.call_args.args[1]
    assert payload["901"][1] == "21"  # user's choice kept
    assert all(payload["901"][slot] != "0" for slot in (2, 3, 4, 5))
    assert payload["900"] == {1: "11", 2: "12", 3: "13", 4: "14", 5: "15"}
    await hass.async_block_till_done()
    assert events and events[0].data["manual"] is True


async def test_auto_pick_fires_before_deadline(
    hass: HomeAssistant, setup_entry, mock_client, freezer
) -> None:
    runtime = setup_entry.runtime_data
    autopick = runtime.autopick
    deadline = next(d for d in runtime.coordinator.data.days if d.day_id == "901").choice_deadline
    assert autopick.next_run == deadline - autopick.lead

    freezer.move_to(autopick.next_run + timedelta(seconds=1))
    with patch(
        "custom_components.bodychief.runtime.persistent_notification.async_create"
    ) as notify:
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    mock_client.async_set_dishes.assert_called_once()
    assert "automatycznie" in notify.call_args.args[1]
    # Each day is attempted once; the next timer waits for another day.
    assert autopick.next_run is None or autopick.next_run > dt_util.utcnow()


async def test_auto_pick_respects_choice_made_meanwhile(
    hass: HomeAssistant, setup_entry, mock_client, data, freezer
) -> None:
    """The run refreshes first: a choice made on the website wins."""
    runtime = setup_entry.runtime_data
    day = next(d for d in data.days if d.day_id == "901")
    day.selections = {1: "21", 2: "22", 3: "23", 4: "24", 5: "25"}

    freezer.move_to(runtime.autopick.next_run + timedelta(seconds=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    mock_client.async_set_dishes.assert_not_called()


async def test_auto_pick_can_be_disabled(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> None:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options={CONF_AUTO_PICK: False})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.runtime_data.autopick.next_run is None
