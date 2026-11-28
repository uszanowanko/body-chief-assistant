"""Tests for the Body Chief entities."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bodychief.api import BodyChiefApiError


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> MockConfigEntry:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


async def test_setup_and_unload(hass: HomeAssistant, setup_entry: MockConfigEntry) -> None:
    assert setup_entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    await hass.async_block_till_done()
    assert setup_entry.state is ConfigEntryState.NOT_LOADED


async def test_diet_end_date_sensor(hass: HomeAssistant, setup_entry) -> None:
    state = hass.states.get("sensor.body_chief_diet_end_date")
    assert state is not None
    assert state.state == "2026-08-26"
    assert state.attributes["days_remaining"] == 7
    assert state.attributes["diet_name"] == "Wybór Menu 5 Posiłków 3000 kcal"
    assert state.attributes["status"] == "Zatwierdzony"
    assert state.attributes["concurrent_diets"] == 1


async def test_next_unplanned_day_sensor(hass: HomeAssistant, setup_entry) -> None:
    state = hass.states.get("sensor.body_chief_next_unplanned_day")
    assert state is not None
    # 2026-08-25 is fully picked, 2026-08-26 still misses four meals.
    assert state.state == "2026-08-26"
    assert state.attributes["unplanned_days"] == ["2026-08-26"]
    assert state.attributes["missing_meals"] == [
        "II śniadanie",
        "Obiad",
        "Podwieczorek",
        "Kolacja",
    ]


async def test_today_menu_sensor(hass: HomeAssistant, setup_entry) -> None:
    state = hass.states.get("sensor.body_chief_today_menu")
    assert state is not None
    assert state.state == "Danie 3"
    assert state.attributes["delivery"] is True
    assert len(state.attributes["meals"]) == 5
    assert all(meal["is_default"] for meal in state.attributes["meals"])


async def test_menu_choice_available_binary_sensor(hass: HomeAssistant, setup_entry) -> None:
    state = hass.states.get("binary_sensor.body_chief_menu_choice_available")
    assert state is not None
    assert state.state == "on"
    assert state.attributes["unplanned_days"] == ["2026-08-26"]
    assert state.attributes["unplanned_day_count"] == 1


async def test_menu_choice_last_day_is_off_well_before_the_cutoff(
    hass: HomeAssistant, setup_entry
) -> None:
    """The only unplanned day is 2026-08-26, which closes on 2026-08-24."""
    state = hass.states.get("binary_sensor.body_chief_menu_choice_last_day")
    assert state is not None
    assert state.state == "off"


async def test_menu_choice_deadline_sensor(hass: HomeAssistant, setup_entry) -> None:
    """Wednesday 2026-08-26 closes two days earlier, Monday at 18:00 Warsaw."""
    state = hass.states.get("sensor.body_chief_menu_choice_deadline")
    assert state is not None
    assert dt_util.parse_datetime(state.state) == datetime(
        2026, 8, 24, 18, 0, tzinfo=ZoneInfo("Europe/Warsaw")
    )
    assert state.attributes["delivery_date"] == "2026-08-26"
    assert state.attributes["missing_meals"] == [
        "II śniadanie",
        "Obiad",
        "Podwieczorek",
        "Kolacja",
    ]


async def test_calendar_lists_delivery_days(hass: HomeAssistant, setup_entry, mock_client) -> None:
    state = hass.states.get("calendar.body_chief_menu")
    assert state is not None
    # Today's delivery is fully planned, so its main dish is the summary.
    assert state.attributes["message"] == "Danie 3"

    component = hass.data["calendar"]
    entity = component.get_entity("calendar.body_chief_menu")
    events = await entity.async_get_events(
        hass,
        dt_util.as_utc(datetime(2026, 8, 17)),
        dt_util.as_utc(datetime(2026, 8, 27)),
    )
    assert [event.start.isoformat() for event in events] == [
        "2026-08-18",
        "2026-08-19",
        "2026-08-25",
        "2026-08-26",
    ]
    unplanned = events[-1]
    assert unplanned.summary == "Menu not chosen (4 meals)"
    assert "Obiad: Danie 3 (default)" in unplanned.description


async def test_entities_unavailable_between_diets(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> None:
    """No running order is a normal state, not a failure."""
    mock_client.async_get_data.return_value = None
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.body_chief_diet_end_date").state == STATE_UNAVAILABLE


async def test_setup_retries_when_api_is_down(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client
) -> None:
    mock_client.async_get_data.side_effect = BodyChiefApiError("boom")
    config_entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_new_entities_exist(hass: HomeAssistant, setup_entry) -> None:
    """Promotions, nutrition and the auto-pick timer are exposed."""
    ids = {s.entity_id for s in hass.states.async_all()}
    for suffix in ("best_promotion", "next_promotion", "automatic_menu_choice", "today_calories"):
        assert any(i.startswith("sensor.") and i.endswith(suffix) for i in ids), (suffix, ids)
    auto = next(s for s in hass.states.async_all() if s.entity_id.endswith("automatic_menu_choice"))
    assert auto.attributes["enabled"] is True
