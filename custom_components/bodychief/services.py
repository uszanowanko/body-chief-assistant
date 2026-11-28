"""Services for Body Chief.

Most of them return data (``SupportsResponse``) so an assistant can plan
menus and orders in conversation: read the options, propose, then apply.
Nothing here ever pays: changes that cost money end with a payment link,
and new orders end as a cart for the user to check out.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import MEAL_SLOTS, BodyChiefData
from .client import ChangeError
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DATE,
    ATTR_DISH_ID,
    ATTR_MEAL,
    DOMAIN,
    SERVICE_ADD_ADDON_MEAL,
    SERVICE_AUTO_SELECT,
    SERVICE_GET_MENU_OPTIONS,
    SERVICE_PREPARE_ORDER,
    SERVICE_RATE_DISH,
    SERVICE_SELECT_DISH,
    SERVICE_SELECT_DISHES,
)
from .coordinator import BodyChiefConfigEntry, BodyChiefRuntime
from .gateway import GatewayError
from .order import OrderError, parse_weekdays
from .runtime import taste_for

SERVICE_GET_PROMOTIONS = "get_promotions"


def _meal(value: Any) -> int:
    if isinstance(value, int) or str(value).isdigit():
        slot = int(value)
        if slot in MEAL_SLOTS:
            return slot
    else:
        text = str(value).strip().lower()
        for slot, name in MEAL_SLOTS.items():
            if name.lower() == text:
                return slot
        aliases = {
            "śniadanie": 1,
            "sniadanie": 1,
            "i śniadanie": 1,
            "ii śniadanie": 2,
            "drugie śniadanie": 2,
            "lunch": 3,
            "obiad": 3,
            "podwieczorek": 4,
            "przekąska": 4,
            "kolacja": 5,
        }
        if text in aliases:
            return aliases[text]
    raise vol.Invalid(f"unknown meal {value!r}")


MEAL = vol.All(vol.Any(int, cv.string), _meal)
ENTRY = {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}

SELECT_DISH_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Required(ATTR_DATE): cv.date,
        vol.Required(ATTR_MEAL): MEAL,
        vol.Required(ATTR_DISH_ID): vol.Coerce(str),
    }
)

GET_MENU_OPTIONS_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Optional("dates"): vol.All(cv.ensure_list, [cv.date]),
        vol.Optional("start_date"): cv.date,
        vol.Optional("days", default=3): vol.All(vol.Coerce(int), vol.Range(min=1, max=14)),
        vol.Optional("meals"): vol.All(cv.ensure_list, [MEAL]),
        vol.Optional("include_addons", default=True): cv.boolean,
        vol.Optional("addon_limit", default=6): vol.All(vol.Coerce(int), vol.Range(min=0, max=30)),
        vol.Optional("only_editable", default=True): cv.boolean,
    }
)

SELECTION = vol.Schema(
    {
        vol.Required(ATTR_DATE): cv.date,
        vol.Required(ATTR_MEAL): MEAL,
        vol.Required(ATTR_DISH_ID): vol.Coerce(str),
    }
)
SELECT_DISHES_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Required("selections"): vol.All(cv.ensure_list, [SELECTION]),
        vol.Optional("dry_run", default=False): cv.boolean,
    }
)

AUTO_SELECT_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Optional("dates"): vol.All(cv.ensure_list, [cv.date]),
        vol.Optional("dry_run", default=False): cv.boolean,
        vol.Optional("overwrite", default=False): cv.boolean,
    }
)

ADDON = vol.Schema(
    {
        vol.Required(ATTR_DATE): cv.date,
        vol.Required(ATTR_MEAL): MEAL,
        vol.Required("diet_id"): vol.Coerce(int),
        vol.Required(ATTR_DISH_ID): vol.Coerce(str),
        vol.Optional("quantity", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=5)),
    }
)
ADD_ADDON_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Optional("items"): vol.All(cv.ensure_list, [ADDON]),
        vol.Optional(ATTR_DATE): cv.date,
        vol.Optional(ATTR_MEAL): MEAL,
        vol.Optional("diet_id"): vol.Coerce(int),
        vol.Optional(ATTR_DISH_ID): vol.Coerce(str),
        vol.Optional("quantity", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=5)),
        vol.Optional("confirm", default=False): cv.boolean,
    }
)

RATE_DISH_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Required("title"): cv.string,
        vol.Required("rating"): vol.All(vol.Coerce(float), vol.Range(min=1, max=5)),
    }
)

PREPARE_ORDER_SCHEMA = vol.Schema(
    {
        **ENTRY,
        vol.Optional("diet"): vol.Any(int, cv.string),
        vol.Optional("kcal"): vol.Coerce(int),
        vol.Optional("meals"): vol.All(cv.ensure_list, [MEAL]),
        vol.Required("days"): vol.All(vol.Coerce(int), vol.Range(min=1, max=99)),
        vol.Optional("weekdays"): vol.Any(cv.string, [vol.Any(int, cv.string)]),
        vol.Optional("start_date"): cv.date,
        vol.Optional("confirm", default=False): cv.boolean,
    }
)

PROMOTIONS_SCHEMA = vol.Schema(ENTRY)


def _runtime(hass: HomeAssistant, call: ServiceCall) -> BodyChiefRuntime:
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


def _data(runtime: BodyChiefRuntime) -> BodyChiefData:
    if (data := runtime.coordinator.data) is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_active_order")
    return data


def _fail(err: Exception) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="save_failed",
        translation_placeholders={"error": str(err)},
    )


async def _apply(
    runtime: BodyChiefRuntime, changes: dict[date, dict[int, str]], dry_run: bool
) -> dict[str, Any]:
    data = _data(runtime)
    try:
        result = await runtime.client.async_apply(data, changes, dry_run=dry_run)
    except ChangeError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="change_rejected",
            translation_placeholders={"error": str(err)},
        ) from err
    except GatewayError as err:
        raise _fail(err) from err
    if not dry_run:
        await runtime.coordinator.async_request_refresh()
    return result.as_dict()


async def _async_select_dish(call: ServiceCall) -> None:
    """Pick a dish for one meal slot of one day."""
    runtime = _runtime(call.hass, call)
    await _apply(
        runtime, {call.data[ATTR_DATE]: {call.data[ATTR_MEAL]: call.data[ATTR_DISH_ID]}}, False
    )


async def _async_select_dishes(call: ServiceCall) -> ServiceResponse:
    runtime = _runtime(call.hass, call)
    changes: dict[date, dict[int, str]] = {}
    for sel in call.data["selections"]:
        changes.setdefault(sel[ATTR_DATE], {})[sel[ATTR_MEAL]] = sel[ATTR_DISH_ID]
    return await _apply(runtime, changes, call.data["dry_run"])


async def _async_get_menu_options(call: ServiceCall) -> ServiceResponse:
    runtime = _runtime(call.hass, call)
    data = _data(runtime)
    only_editable = call.data["only_editable"]
    if dates := call.data.get("dates"):
        days = [d for d in data.days if d.day in set(dates)]
    else:
        today = dt_util.now().date()
        start = call.data.get("start_date")
        if start is None:
            nxt = data.next_unplanned_day
            start = nxt.day if nxt else today
        pool = [
            d
            for d in sorted(data.days, key=lambda d: d.day)
            if d.day >= start and (d.editable or not only_editable)
        ]
        days = pool[: call.data["days"]]
    reports = []
    for day in days:
        try:
            reports.append(
                await runtime.menu.async_day_report(
                    data,
                    day,
                    taste_for(runtime, day.day),
                    runtime.rules,
                    include_addons=call.data["include_addons"],
                    slots=call.data.get("meals"),
                    addon_limit=call.data["addon_limit"],
                )
            )
        except GatewayError as err:
            reports.append({"date": day.day.isoformat(), "error": str(err)})
    return {
        "days": reports,
        "history_size": len(runtime.history),
        "note": (
            "options = dania z Twojej diety, addons = dania z innych diet (płatne). "
            "suggestion = propozycja; zatwierdź przez bodychief.select_dishes."
        ),
    }


async def _async_auto_select(call: ServiceCall) -> ServiceResponse:
    runtime = _runtime(call.hass, call)
    if runtime.autopick is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_active_order")
    dates = call.data.get("dates")
    if dates is None:
        data = _data(runtime)
        dates = [d.day for d in data.days if d.needs_choice]
    try:
        return await runtime.autopick.async_run(
            dates=dates,
            dry_run=call.data["dry_run"],
            overwrite=call.data["overwrite"],
            manual=True,
        )
    except ChangeError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="change_rejected",
            translation_placeholders={"error": str(err)},
        ) from err


async def _async_add_addon_meal(call: ServiceCall) -> ServiceResponse:
    runtime = _runtime(call.hass, call)
    data = _data(runtime)
    items = list(call.data.get("items") or [])
    if not items:
        missing = [k for k in (ATTR_DATE, ATTR_MEAL, "diet_id", ATTR_DISH_ID) if k not in call.data]
        if missing:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="change_rejected",
                translation_placeholders={"error": "brak pól: " + ", ".join(missing)},
            )
        items = [
            {k: call.data[k] for k in (ATTR_DATE, ATTR_MEAL, "diet_id", ATTR_DISH_ID, "quantity")}
        ]
    requests = [
        {
            "date": i[ATTR_DATE],
            "slot": i[ATTR_MEAL],
            "diet_id": i["diet_id"],
            "dish_id": i[ATTR_DISH_ID],
            "quantity": i.get("quantity", 1),
        }
        for i in items
    ]
    confirm = call.data["confirm"]
    try:
        changes = await runtime.client.async_add_addons(data, requests, confirm=confirm)
    except ChangeError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="change_rejected",
            translation_placeholders={"error": str(err)},
        ) from err
    except GatewayError as err:
        raise _fail(err) from err
    if confirm:
        await runtime.coordinator.async_request_refresh()
    return {
        "confirmed": confirm,
        "changes": changes,
        "note": (
            "Bez confirm to tylko wycena. Po confirm zmiana czeka na płatność pod payment_url."
        ),
    }


async def _async_rate_dish(call: ServiceCall) -> ServiceResponse:
    runtime = _runtime(call.hass, call)
    runtime.history.set_rating(call.data["title"], call.data["rating"])
    await runtime.history.async_save()
    return {"title": call.data["title"], "rating": call.data["rating"]}


def _current_meals(data: BodyChiefData) -> list[int]:
    for day in sorted(data.days, key=lambda d: d.day, reverse=True):
        if day.selections:
            return sorted(day.selections)
        if day.meals:
            return sorted(day.meals)
    return list(MEAL_SLOTS)


async def _async_prepare_order(call: ServiceCall) -> ServiceResponse:
    runtime = _runtime(call.hass, call)
    data = runtime.coordinator.data
    diet: Any = call.data.get("diet")
    kcal = call.data.get("kcal")
    meals = call.data.get("meals")
    start = call.data.get("start_date")
    if data is not None:
        current = data.order
        cur_diet, cur_kcal = await runtime.menu.async_order_diet(current)
        diet = diet if diet is not None else cur_diet
        kcal = kcal or cur_kcal
        meals = meals or _current_meals(data)
        if start is None:
            last = max((d.day for d in data.days), default=None)
            if last is not None and last >= dt_util.now().date():
                start = last + timedelta(days=1)
    if diet is None or not kcal:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="change_rejected",
            translation_placeholders={"error": "Podaj dietę i kaloryczność"},
        )
    try:
        weekdays = parse_weekdays(call.data.get("weekdays"))
        draft = await runtime.orders.async_draft(
            diet=diet,
            kcal=int(kcal),
            meals=list(meals or MEAL_SLOTS),
            days=call.data["days"],
            weekdays=weekdays,
            start=start,
            today=dt_util.now().date(),
        )
        if call.data["confirm"]:
            draft = await runtime.orders.async_create_cart(draft)
    except OrderError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="change_rejected",
            translation_placeholders={"error": str(err)},
        ) from err
    except GatewayError as err:
        raise _fail(err) from err
    out = draft.as_dict()
    out["weekdays"] = sorted(weekdays)
    if not call.data["confirm"]:
        out["note"] = "To tylko wycena. confirm: true tworzy koszyk (bez płatności)."
    return out


async def _async_get_promotions(call: ServiceCall) -> ServiceResponse:
    runtime = _runtime(call.hass, call)
    await runtime.public.async_request_refresh()
    public = runtime.public.data
    if public is None:
        return {"active": [], "upcoming": []}
    return {
        "active": [p.as_dict() for p in public.active_promotions()],
        "upcoming": [p.as_dict() for p in public.upcoming_promotions()],
    }


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Body Chief services once."""
    if hass.services.has_service(DOMAIN, SERVICE_SELECT_DISH):
        return
    register = hass.services.async_register
    register(DOMAIN, SERVICE_SELECT_DISH, _async_select_dish, schema=SELECT_DISH_SCHEMA)
    for name, handler, schema, mode in (
        (
            SERVICE_GET_MENU_OPTIONS,
            _async_get_menu_options,
            GET_MENU_OPTIONS_SCHEMA,
            SupportsResponse.ONLY,
        ),
        (
            SERVICE_SELECT_DISHES,
            _async_select_dishes,
            SELECT_DISHES_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (SERVICE_AUTO_SELECT, _async_auto_select, AUTO_SELECT_SCHEMA, SupportsResponse.OPTIONAL),
        (
            SERVICE_ADD_ADDON_MEAL,
            _async_add_addon_meal,
            ADD_ADDON_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (SERVICE_RATE_DISH, _async_rate_dish, RATE_DISH_SCHEMA, SupportsResponse.OPTIONAL),
        (
            SERVICE_PREPARE_ORDER,
            _async_prepare_order,
            PREPARE_ORDER_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (SERVICE_GET_PROMOTIONS, _async_get_promotions, PROMOTIONS_SCHEMA, SupportsResponse.ONLY),
    ):
        register(DOMAIN, name, handler, schema=schema, supports_response=mode)
