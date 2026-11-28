"""Async client for the private Body Chief (bodychief.pl) web API.

The service publishes no API documentation; everything here was derived from a
HAR capture of a logged-in browser session and confirmed against the live API.

Conventions of the API:

* every call is a POST to ``{API_BASE}/{endpoint}`` with a JSON body
* the access token travels in the JSON body, not in a header
* payloads look like ``{"access_token": ..., "lang": "pl", "data": {...}}``
* a successful response is ``{"msg": ..., "type": "success", "value": ...}``
* an unknown endpoint returns an HTML error page instead of JSON

This module has no Home Assistant imports so it can be exercised standalone.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

_LOGGER = logging.getLogger(__name__)

API_BASE = "https://webapi.bodychief.pl/bodychief_api"

# Constants the web client sends verbatim; they are not per-user secrets.
CLIENT_ID = "testclient"
CLIENT_SECRET = "testpass"
DEFAULT_LANG = "pl"

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=45)

USER_AGENT = "HomeAssistant-BodyChief/0.1 (+https://github.com/Uszanowanko/body-chief-assistant)"

# Meal slots, keyed by the API's menu type id.
MEAL_SLOTS: dict[int, str] = {
    1: "I śniadanie",
    2: "II śniadanie",
    3: "Obiad",
    4: "Podwieczorek",
    5: "Kolacja",
}
MAIN_MEAL_SLOT = 3  # Obiad, used as the "headline" dish of a day.

# Body Chief publishes its deadlines in Polish local time, so they do not move
# with the Home Assistant instance's timezone.
SERVICE_TZ = ZoneInfo("Europe/Warsaw")

# "Menu musi zostac skomponowane najpozniej 48 godzin przed realizacja
# zamowienia (od poniedzialku do piatku do godziny 18.00, a w przypadku soboty
# do godziny 14.00)" - bodychief.pl. The regulamin states the same rule per
# weekday: Monday delivery closes Saturday 14:00, Tuesday closes Sunday 14:00.
# Both reduce to: two days before delivery, at 18:00, or 14:00 when that lands
# on a weekend. Miss it and the dietitians' default meal is delivered.
MENU_CHOICE_LEAD_DAYS = 2
MENU_CUTOFF_WEEKDAY = time(18, 0)
MENU_CUTOFF_WEEKEND = time(14, 0)

# An account can hold several orders at once - typically the diet running this
# week plus one bought ahead for the coming weeks. Every running order is polled
# in full; an upcoming order is only polled once it starts within this many days,
# so a diet bought months ahead does not trigger an expensive PDF render on
# every poll before there is anything to show for it.
UPCOMING_HORIZON_DAYS = 10


def menu_choice_deadline(delivery_day: date) -> datetime:
    """Return the moment the menu for ``delivery_day`` stops being editable.

    Christmas, Easter and New Year shift these deadlines and the integration
    has no way to know that calendar, so this is informational only. Whether a
    day can *really* still be changed comes from the API's own edit window.
    """
    cutoff_day = delivery_day - timedelta(days=MENU_CHOICE_LEAD_DAYS)
    cutoff = MENU_CUTOFF_WEEKEND if cutoff_day.weekday() >= 5 else MENU_CUTOFF_WEEKDAY
    return datetime.combine(cutoff_day, cutoff, tzinfo=SERVICE_TZ)


# Marks a meal in the order PDF that the user did not pick themselves.
_DEFAULT_DISH_MARKER = "(Danie domyślne)"
_PDF_DAY_RE = re.compile(r"Dzień\s+(\d{4}-\d{2}-\d{2})")
_PDF_FOOTER_RE = re.compile(r"^\d+\s+z\s+\d+$")  # "1 z 2" page footer
_PDF_MEAL_RE = re.compile(
    r"^(" + "|".join(re.escape(name) for name in MEAL_SLOTS.values()) + r")\s*:\s*(.+)$"
)


class BodyChiefApiError(Exception):
    """Raised for any Body Chief API failure."""


class BodyChiefAuthError(BodyChiefApiError):
    """Raised when authentication fails or the session has expired."""


@dataclass
class Dish:
    """A single dish that can be picked for a meal slot."""

    dish_id: str
    title: str
    description: str
    macros: str
    allergens: str
    tags: str
    image: str


@dataclass
class Meal:
    """One meal of one delivery day, as actually scheduled."""

    slot: int
    name: str
    title: str
    is_default: bool
    """True when the user did not pick this meal and the default is delivered."""


@dataclass
class DayMenu:
    """A delivery day of the active order."""

    day: date
    meals: dict[int, Meal] = field(default_factory=dict)
    day_id: str | None = None
    """``id_order_new_day``; only set while the day is still editable."""
    editable: bool = False
    selections: dict[int, str] = field(default_factory=dict)
    """Slot -> chosen dish id, ``"0"`` when nothing was picked. Editable days only."""
    order: Order | None = None
    """The order this delivery day belongs to; set once the data is assembled."""
    deadline: datetime | None = None
    """Exact choice cutoff when the backend publishes one (new system)."""
    raw: dict[str, Any] | None = field(default=None, repr=False)
    """The new system's diet-day object, needed to build a change request."""
    addons: list[Meal] = field(default_factory=list)
    """Meals added from other diets (new system only)."""

    @property
    def unplanned_slots(self) -> list[int]:
        """Slots still awaiting a choice, empty for non-editable days."""
        if not self.editable:
            return []
        return sorted(slot for slot, dish in self.selections.items() if dish in ("0", "", None))

    @property
    def needs_choice(self) -> bool:
        return bool(self.unplanned_slots)

    @property
    def main_dish(self) -> str | None:
        meal = self.meals.get(MAIN_MEAL_SLOT)
        return meal.title if meal else None

    @property
    def choice_deadline(self) -> datetime | None:
        """When choosing for this day closes; ``None`` once it is not editable."""
        if not self.editable:
            return None
        return self.deadline or menu_choice_deadline(self.day)

    def is_last_choice_day(self, now: datetime) -> bool:
        """True while ``now`` falls on the final calendar day for choosing.

        The comparison happens in Polish local time, since that is what the
        published cutoff refers to.
        """
        deadline = self.choice_deadline
        if deadline is None:
            return False
        local = now.astimezone(SERVICE_TZ)
        return local <= deadline and local.date() == deadline.date()


@dataclass
class Order:
    """An order, i.e. one diet period."""

    order_id: str
    id_order_new: str
    order_count_id: str
    city_id: str
    stan_id: str
    diet_name: str
    start_date: date
    end_date: date
    status: str
    editable: bool
    can_change_dish: bool
    price_per_day: str
    source: str = "legacy"
    """``legacy`` (webapi.bodychief.pl) or ``new`` (the Medusa shop since 11.2026)."""
    diet_plan_id: str | None = None
    product_id: str | None = None
    diet_id: int | None = None
    """``bc_diet_id`` of the menu service, when known."""
    kcal: int | None = None
    bc_kcal_id: int | None = None

    @property
    def is_active(self) -> bool:
        return self.start_date <= date.today() <= self.end_date

    @property
    def days_remaining(self) -> int:
        return max((self.end_date - date.today()).days, 0)


@dataclass
class BodyChiefData:
    """Everything one poll of the API produces.

    An account can have more than one order in play at once (this week's diet
    plus one bought for the coming weeks). ``days`` merges the delivery days of
    every such order into one timeline, so "what is delivered today" resolves
    no matter which order owns today.
    """

    orders: list[Order]
    days: list[DayMenu]
    catalog: dict[date, dict[int, list[Dish]]]
    """Selectable dishes per editable day and slot."""

    @property
    def order(self) -> Order:
        """The headline order: the running one, else the nearest upcoming.

        Used for the single-value "current diet" sensors. With two diets
        running it is the one that started first; it rolls over to the next
        diet on its own when that one ends.
        """
        today = date.today()
        running = sorted(
            (o for o in self.orders if o.start_date <= today <= o.end_date),
            key=lambda o: o.start_date,
        )
        if running:
            return running[0]
        return min(self.orders, key=lambda o: o.start_date)

    @property
    def today(self) -> DayMenu | None:
        return self.day_for(date.today())

    def day_for(self, when: date) -> DayMenu | None:
        return next((day for day in self.days if day.day == when), None)

    @property
    def choice_deadline(self) -> datetime | None:
        """Deadline of the next day still awaiting a choice."""
        day = self.next_unplanned_day
        return day.choice_deadline if day else None

    def last_choice_day(self, now: datetime) -> DayMenu | None:
        """The unplanned day whose deadline falls today, if any."""
        return next(
            (
                day
                for day in sorted(self.days, key=lambda d: d.day)
                if day.needs_choice and day.is_last_choice_day(now)
            ),
            None,
        )

    @property
    def next_unplanned_day(self) -> DayMenu | None:
        today = date.today()
        return next(
            (
                day
                for day in sorted(self.days, key=lambda d: d.day)
                if day.day >= today and day.needs_choice
            ),
            None,
        )


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


class BodyChiefApiClient:
    """Thin async wrapper around the Body Chief private API."""

    def __init__(self, session: aiohttp.ClientSession, username: str, password: str) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._token: str | None = None
        self._login_lock = asyncio.Lock()
        self._menu_cache: dict[tuple[str, date], dict[date, dict[int, Meal]]] = {}

    # ------------------------------------------------------------------ auth

    async def async_login(self) -> None:
        """Authenticate and remember the access token."""
        payload = {
            "username": self._username,
            "password": self._password,
            "lang": DEFAULT_LANG,
            "client_secret": CLIENT_SECRET,
            "client_id": CLIENT_ID,
            "grant_type": "password",
        }
        raw = await self._request_raw("login", payload)
        try:
            data = _decode_json(raw)
        except BodyChiefApiError as err:
            raise BodyChiefAuthError("Login response was not JSON") from err

        token = data.get("access_token")
        if not token:
            raise BodyChiefAuthError(data.get("msg") or "Login failed")
        self._token = token

    async def _async_ensure_token(self) -> str:
        async with self._login_lock:
            if self._token is None:
                await self.async_login()
        assert self._token is not None
        return self._token

    # --------------------------------------------------------------- requests

    async def _request_raw(
        self, endpoint: str, payload: dict[str, Any], *, retry_on_disconnect: bool = True
    ) -> bytes:
        """POST to an endpoint and return the raw body.

        Home Assistant shares one aiohttp session across every integration and
        keeps connections pooled for much longer than this server holds them
        open, so a POST can be written to a socket the server already closed.
        aiohttp surfaces that as ServerDisconnectedError and deliberately does
        not retry POSTs itself. Nothing reached the server in that case, so a
        read is safe to repeat on a fresh connection - a write is not, and
        passes ``retry_on_disconnect=False``.
        """
        url = f"{API_BASE}/{endpoint}"
        for attempt in (1, 2):
            try:
                async with self._session.post(
                    url,
                    json=payload,
                    timeout=REQUEST_TIMEOUT,
                    headers={
                        "Accept": "application/json, text/plain, */*",
                        # Identify honestly rather than impersonating a browser,
                        # so the traffic is recognisable to whoever runs the
                        # service.
                        "User-Agent": USER_AGENT,
                    },
                ) as response:
                    body = await response.read()
                break
            except aiohttp.ServerDisconnectedError as err:
                # Subclass of ClientError, so this has to be caught first.
                if attempt == 2 or not retry_on_disconnect:
                    raise BodyChiefApiError(f"Request to {endpoint} failed: {err}") from err
                _LOGGER.debug("Stale connection on %s, retrying on a new one", endpoint)
            except (TimeoutError, aiohttp.ClientError) as err:
                raise BodyChiefApiError(f"Request to {endpoint} failed: {err}") from err

        if body.lstrip().startswith(b"<!DOCTYPE"):
            # The API answers unknown endpoints with a generic HTML error page.
            raise BodyChiefApiError(f"Endpoint {endpoint} does not exist")
        return body

    async def _async_call(
        self,
        endpoint: str,
        data: dict[str, Any] | None = None,
        *,
        retry_on_disconnect: bool = True,
    ) -> Any:
        """Call an endpoint that returns the standard JSON envelope.

        Retries once after a fresh login, since access tokens expire after an
        hour and the API has no documented refresh flow we can rely on.
        """
        for attempt in (1, 2):
            token = await self._async_ensure_token()
            payload: dict[str, Any] = {"access_token": token, "lang": DEFAULT_LANG}
            if data is not None:
                payload["data"] = data

            body = _decode_json(
                await self._request_raw(endpoint, payload, retry_on_disconnect=retry_on_disconnect)
            )
            if body.get("type") == "success":
                return body.get("value")

            if attempt == 1 and _looks_like_auth_failure(body):
                _LOGGER.debug("Token rejected by %s, re-authenticating", endpoint)
                self._token = None
                continue
            raise BodyChiefApiError(f"{endpoint} failed: {_error_message(body)}")

        raise BodyChiefAuthError(f"{endpoint} failed after re-authenticating")

    async def _async_call_pdf(self, endpoint: str, data: dict[str, Any]) -> bytes:
        for attempt in (1, 2):
            token = await self._async_ensure_token()
            payload = {"access_token": token, "lang": DEFAULT_LANG, "data": data}
            body = await self._request_raw(endpoint, payload)
            if body.startswith(b"%PDF"):
                return body

            decoded = _decode_json(body)
            if attempt == 1 and _looks_like_auth_failure(decoded):
                self._token = None
                continue
            raise BodyChiefApiError(f"{endpoint} did not return a PDF: {_error_message(decoded)}")

        raise BodyChiefAuthError(f"{endpoint} failed after re-authenticating")

    # ------------------------------------------------------------------ reads

    async def async_get_orders(self) -> list[Order]:
        """Return every order on the account, newest first."""
        rows = await self._async_call("getOrderHistory")
        orders: list[Order] = []
        for row in rows or []:
            try:
                orders.append(
                    Order(
                        order_id=row["order_id"],
                        id_order_new=row["id_order_new"],
                        order_count_id=row["order_count_id"],
                        city_id=str(row["city_id"]),
                        stan_id=str(row["stan_id"]),
                        diet_name=row.get("diet_name", ""),
                        start_date=_parse_date(row["start_date"]),
                        end_date=_parse_date(row["end_date"]),
                        status=row.get("stan_name", ""),
                        editable=bool(row.get("editable")),
                        can_change_dish=bool(row.get("canChangeDish")),
                        price_per_day=str(row.get("price_per_day", "")),
                    )
                )
            except (KeyError, ValueError) as err:
                _LOGGER.debug("Skipping unparseable order row: %s", err)
        return orders

    async def async_get_current_orders(self) -> list[Order]:
        """Return every order in play: all running ones plus the next upcoming.

        More than one order can be running at the same time - typically the
        diet for this week and one bought ahead for the coming weeks. The next
        upcoming order is included too so the "next choice" and calendar
        entities keep working across the hand-over from one diet to the next.
        Sorted by start date; empty when the account has no current order.
        """
        orders = await self.async_get_orders()
        today = date.today()
        running = [o for o in orders if o.start_date <= today <= o.end_date]
        upcoming = sorted((o for o in orders if o.start_date > today), key=lambda o: o.start_date)
        selected = running + upcoming[:1]
        return sorted(selected, key=lambda o: o.start_date)

    async def async_get_edit_window(
        self, order: Order
    ) -> tuple[dict[date, dict[str, Any]], dict[date, dict[int, list[Dish]]]]:
        """Return per-day selections and the dish catalog for editable days."""
        value = await self._async_call(
            "getOrderDishRegularEdit",
            {
                "id_order_new": order.id_order_new,
                "order_count_id": order.order_count_id,
                "city_id": order.city_id,
                "stan_id": order.stan_id,
            },
        )

        selections: dict[date, dict[str, Any]] = {}
        for day in (value or {}).get("days_dishes", []):
            try:
                when = _parse_date(day["order_date"])
            except (KeyError, ValueError):
                continue
            selections[when] = {
                "day_id": day.get("id_order_new_day"),
                "dishes": {
                    int(slot): str(dish) for slot, dish in (day.get("dishes") or {}).items()
                },
            }

        catalog: dict[date, dict[int, list[Dish]]] = {}
        for day_str, by_slot in ((value or {}).get("dishes") or {}).items():
            try:
                when = _parse_date(day_str)
            except ValueError:
                continue
            catalog[when] = {
                int(slot): [_build_dish(entry) for entry in (options or {}).values()]
                for slot, options in (by_slot or {}).items()
            }
        return selections, catalog

    async def async_get_scheduled_menu(self, order: Order) -> dict[date, dict[int, Meal]]:
        """Return what is actually scheduled for every day of the order.

        This is the only source covering days whose edit window has already
        closed (including today), and it is served as a PDF that the server
        renders on demand - by far the most expensive call we make.

        The result is cached on ``(id_order_new, today)``. Saving a menu choice
        rotates ``id_order_new``, and nothing else can change what is scheduled,
        so those two values fully determine the document's content. In practice
        this turns dozens of renders a day into one or two.
        """
        cache_key = (order.id_order_new, date.today())
        if (cached := self._menu_cache.get(cache_key)) is not None:
            _LOGGER.debug("Reusing cached menu for order revision %s", order.id_order_new)
            return cached

        pdf = await self._async_call_pdf(
            "getOrderDishRegular",
            {
                "id_order_new": order.id_order_new,
                "order_id": order.order_id,
                "order_count_id": order.order_count_id,
                "city_id": order.city_id,
                "stan_id": order.stan_id,
            },
        )
        menu = parse_menu_pdf(pdf)
        # Only today's revisions stay useful; drop everything from earlier days.
        self._menu_cache = {
            key: value for key, value in self._menu_cache.items() if key[1] == cache_key[1]
        }
        self._menu_cache[cache_key] = menu
        return menu

    async def async_get_data(self) -> BodyChiefData | None:
        """Fetch everything the integration needs in one go.

        Every order that is running right now is polled in full and its
        delivery days are merged into one timeline. An upcoming order is only
        polled once it starts within ``UPCOMING_HORIZON_DAYS`` - before that it
        is carried along so the "current diet" sensors can see it coming, but
        rendering its menu PDF would be wasted work.
        """
        orders = await self.async_get_current_orders()
        if not orders:
            return None

        today = date.today()
        catalog: dict[date, dict[int, list[Dish]]] = {}
        days_by_date: dict[date, DayMenu] = {}

        for order in orders:
            days_ahead = (order.start_date - today).days
            if days_ahead > UPCOMING_HORIZON_DAYS:
                continue

            scheduled = await self.async_get_scheduled_menu(order)
            selections: dict[date, dict[str, Any]] = {}
            if order.can_change_dish:
                selections, order_catalog = await self.async_get_edit_window(order)
                catalog.update(order_catalog)

            for when in sorted(set(scheduled) | set(selections)):
                editable = selections.get(when)
                day = DayMenu(
                    day=when,
                    meals=scheduled.get(when, {}),
                    day_id=editable["day_id"] if editable else None,
                    editable=editable is not None,
                    selections=editable["dishes"] if editable else {},
                    order=order,
                )
                existing = days_by_date.get(when)
                # Two orders should never deliver on the same day; if they
                # somehow do, keep whichever one can still be edited.
                if existing is None or (day.editable and not existing.editable):
                    days_by_date[when] = day
                elif existing is not None:
                    _LOGGER.debug("Two orders both claim delivery on %s", when)

        days = [days_by_date[when] for when in sorted(days_by_date)]
        return BodyChiefData(orders=orders, days=days, catalog=catalog)

    # ----------------------------------------------------------------- writes

    async def async_set_dishes(self, order: Order, days: dict[str, dict[int, str]]) -> None:
        """Save menu choices.

        ``days`` maps ``id_order_new_day`` to a complete slot -> dish id map;
        the API expects all five slots per submitted day, with ``"0"`` meaning
        "no choice", so callers must merge in the day's existing selections.
        """
        await self._async_call(
            "saveOrderDishRegularEdit",
            {
                "order_id": order.order_id,
                "order_count_id": order.order_count_id,
                "city_id": order.city_id,
                "stan_id": order.stan_id,
                "diet_days_dishes": {
                    day_id: {str(slot): slots.get(slot, "0") for slot in MEAL_SLOTS}
                    for day_id, slots in days.items()
                },
            },
            # A dropped connection cannot be told apart from one the server
            # accepted and then closed, so never replay a menu save.
            retry_on_disconnect=False,
        )


def _build_dish(entry: dict[str, Any]) -> Dish:
    return Dish(
        dish_id=str(entry.get("id_dish_regular", "")),
        title=entry.get("title", ""),
        description=entry.get("description", ""),
        macros=entry.get("dish_makro", ""),
        allergens=entry.get("dish_allergens", ""),
        tags=entry.get("tags", ""),
        image=entry.get("dish_plate", ""),
    )


def _looks_like_auth_failure(body: dict[str, Any]) -> bool:
    """Decide whether a failed response means "log in again".

    An expired token answers with a different envelope than the usual one:
    ``{"status": "error", "error": "invalid_token", "msg": "Brak wymaganych
    danych"}`` - note the message says "missing data" and never mentions the
    token, so the ``error`` field has to be inspected as well.
    """
    if str(body.get("error", "")).lower() in ("invalid_token", "expired_token", "invalid_grant"):
        return True
    lowered = str(body.get("msg", "")).lower()
    return any(hint in lowered for hint in ("token", "autoryzac", "unauthorized", "401"))


def _error_message(body: dict[str, Any]) -> str:
    return str(body.get("msg") or body.get("error") or "unknown error")


def _decode_json(body: bytes) -> dict[str, Any]:
    import json

    try:
        decoded = json.loads(body)
    except ValueError as err:
        raise BodyChiefApiError("Response was not valid JSON") from err
    if not isinstance(decoded, dict):
        raise BodyChiefApiError("Unexpected response shape")
    return decoded


def parse_menu_pdf(pdf: bytes) -> dict[date, dict[int, Meal]]:
    """Extract the scheduled menu out of the order PDF.

    The document repeats a ``Dzień YYYY-MM-DD`` heading followed by one line
    per meal. Meals the customer did not pick carry a ``(Danie domyślne)``
    prefix. Long dish names wrap onto continuation lines, and every page
    carries a ``N z M`` footer plus the diet name and order number as a header
    - those must not be mistaken for a continuation.
    """
    from pypdf import PdfReader

    try:
        reader = PdfReader(BytesIO(pdf))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as err:  # pypdf raises a wide range of parsing errors
        raise BodyChiefApiError(f"Could not read the menu PDF: {err}") from err

    return parse_menu_text(text)


def parse_menu_text(text: str) -> dict[date, dict[int, Meal]]:
    """Turn the text extracted from the order PDF into a per-day menu."""
    import unicodedata

    # The PDF uses typographic ligatures (Banoﬀee, keﬁr); fold them to ASCII
    # equivalents so dish titles match what the JSON endpoints return.
    text = unicodedata.normalize("NFKC", text)

    lines = [line.strip() for line in text.splitlines()]
    # Everything before the first day heading is page furniture that repeats on
    # each page; remember it so it never gets appended to a wrapped dish name.
    first_day = next((i for i, line in enumerate(lines) if _PDF_DAY_RE.match(line)), len(lines))
    page_furniture = {line for line in lines[:first_day] if line}

    slot_by_name = {name: slot for slot, name in MEAL_SLOTS.items()}
    menu: dict[date, dict[int, Meal]] = {}
    current_day: date | None = None
    current_meal: Meal | None = None

    for line in lines:
        if not line or line in page_furniture or _PDF_FOOTER_RE.match(line):
            continue

        if day_match := _PDF_DAY_RE.match(line):
            current_day = _parse_date(day_match.group(1))
            current_meal = None
            menu.setdefault(current_day, {})
            continue

        if current_day is None:
            continue

        if meal_match := _PDF_MEAL_RE.match(line):
            name, title = meal_match.group(1), meal_match.group(2).strip()
            is_default = title.startswith(_DEFAULT_DISH_MARKER)
            if is_default:
                title = title[len(_DEFAULT_DISH_MARKER) :].strip()
            slot = slot_by_name[name]
            current_meal = Meal(slot=slot, name=name, title=title, is_default=is_default)
            menu[current_day][slot] = current_meal
        elif current_meal is not None:
            # Continuation of a dish name that wrapped onto the next line.
            current_meal.title = f"{current_meal.title} {line}".strip()

    return menu
