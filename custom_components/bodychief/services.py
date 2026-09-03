"""Services for Body Chief."""

from __future__ import annotations

from datetime import date

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .api import MEAL_SLOTS, BodyChiefApiError
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DATE,
    ATTR_DISH_ID,
    ATTR_MEAL,
    DOMAIN,
    SERVICE_SELECT_DISH,
)
from .coordinator import BodyChiefConfigEntry, BodyChiefCoordinator

SELECT_DISH_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_DATE): cv.date,
        vol.Required(ATTR_MEAL): vol.Any(
            vol.All(vol.Coerce(int), vol.Range(min=1, max=len(MEAL_SLOTS))),
            vol.In(list(MEAL_SLOTS.values())),
        ),
        vol.Required(ATTR_DISH_ID): cv.string,
    }
)


def _resolve_coordinator(hass: HomeAssistant, call: ServiceCall) -> BodyChiefCoordinator:
    """Find the entry to act on, defaulting to the only loaded one."""
    entries: list[BodyChiefConfigEntry] = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]
    if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
        entries = [entry for entry in entries if entry.entry_id == entry_id]

    if not entries:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_loaded_entry")
    if len(entries) > 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="entry_required")
    return entries[0].runtime_data


def _resolve_slot(meal: int | str) -> int:
    if isinstance(meal, int):
        return meal
    return next(slot for slot, name in MEAL_SLOTS.items() if name == meal)


async def _async_select_dish(call: ServiceCall) -> None:
    """Pick a dish for one meal slot of one day."""
    coordinator = _resolve_coordinator(call.hass, call)
    data = coordinator.data
    if data is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_active_order")

    when: date = call.data[ATTR_DATE]
    slot = _resolve_slot(call.data[ATTR_MEAL])
    dish_id = call.data[ATTR_DISH_ID]

    day = data.day_for(when)
    if day is None or not day.editable or day.day_id is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="day_not_editable",
            translation_placeholders={"date": when.isoformat()},
        )

    options = data.catalog.get(when, {}).get(slot, [])
    if dish_id not in {dish.dish_id for dish in options}:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_dish",
            translation_placeholders={
                "dish_id": dish_id,
                "meal": MEAL_SLOTS[slot],
                "date": when.isoformat(),
            },
        )

    # The API replaces the whole submitted set for one order, so resend every
    # editable day of that order with its current choices and only the
    # requested slot changed. Other running orders are left untouched.
    target_order = day.order or data.order
    payload: dict[str, dict[int, str]] = {}
    for candidate in data.days:
        if not candidate.editable or candidate.day_id is None:
            continue
        if (candidate.order or target_order).order_id != target_order.order_id:
            continue
        slots = dict(candidate.selections)
        if candidate.day == when:
            slots[slot] = dish_id
        payload[candidate.day_id] = slots

    try:
        await coordinator.client.async_set_dishes(target_order, payload)
    except BodyChiefApiError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="save_failed",
            translation_placeholders={"error": str(err)},
        ) from err

    await coordinator.async_request_refresh()


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Body Chief services once."""
    if hass.services.has_service(DOMAIN, SERVICE_SELECT_DISH):
        return
    hass.services.async_register(
        DOMAIN, SERVICE_SELECT_DISH, _async_select_dish, schema=SELECT_DISH_SCHEMA
    )
