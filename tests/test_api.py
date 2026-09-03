"""Tests for the Body Chief API client."""

from __future__ import annotations

from datetime import date

from custom_components.bodychief.api import BodyChiefData, DayMenu, parse_menu_text

# Mirrors the real document: a repeated page header, a "N z M" footer, dish
# names wrapping onto the next line, and typographic ligatures.
SAMPLE_PDF_TEXT = """1 z 2
Wybór Menu 5 Posiłków 3000 kcal
Szczegóły zamówienia - 1000000-1
Dzień 2026-08-18
I śniadanie: (Danie domyślne) Pasta z soczewicy i słonecznika z wieloziarnistym pieczywem
i ogórkiem *1
II śniadanie: (Danie domyślne) Ryż na mleku z sosem wiśniowym *7
Obiad: (Danie domyślne) Wołowina po burgundzku *7,9,12
Podwieczorek: (Danie domyślne) Deser a'la malinianka *1,7,8
Kolacja: (Danie domyślne) Zupa meksykańska *7
Dzień 2026-08-21
I śniadanie: Placuszki na keﬁrze z serkiem waniliowym *1,3,7
II śniadanie: Banoﬀee cup *5,7
Obiad: Gulasz z indyka z papryką i kopytkami *1,3,7
Podwieczorek: Warstwowa pianka *5,6,7,8
2 z 2
Wybór Menu 5 Posiłków 3000 kcal
Szczegóły zamówienia - 1000000-1
Kolacja: Tarta pomidorowa z sosem bazyliowym *1,3,7
"""


def test_parse_menu_text_extracts_every_day() -> None:
    menu = parse_menu_text(SAMPLE_PDF_TEXT)
    assert sorted(menu) == [date(2026, 8, 18), date(2026, 8, 21)]
    assert sorted(menu[date(2026, 8, 18)]) == [1, 2, 3, 4, 5]


def test_parse_menu_text_marks_default_dishes() -> None:
    menu = parse_menu_text(SAMPLE_PDF_TEXT)
    assert all(meal.is_default for meal in menu[date(2026, 8, 18)].values())
    assert not any(meal.is_default for meal in menu[date(2026, 8, 21)].values())
    assert "(Danie domyślne)" not in menu[date(2026, 8, 18)][1].title


def test_parse_menu_text_joins_wrapped_titles() -> None:
    menu = parse_menu_text(SAMPLE_PDF_TEXT)
    assert menu[date(2026, 8, 18)][1].title == (
        "Pasta z soczewicy i słonecznika z wieloziarnistym pieczywem i ogórkiem *1"
    )


def test_parse_menu_text_ignores_page_furniture() -> None:
    """Footers and repeated headers must not leak into a dish title."""
    menu = parse_menu_text(SAMPLE_PDF_TEXT)
    assert menu[date(2026, 8, 21)][4].title == "Warstwowa pianka *5,6,7,8"
    assert menu[date(2026, 8, 21)][5].title == "Tarta pomidorowa z sosem bazyliowym *1,3,7"


def test_parse_menu_text_normalises_ligatures() -> None:
    menu = parse_menu_text(SAMPLE_PDF_TEXT)
    assert "kefirze" in menu[date(2026, 8, 21)][1].title
    assert "Banoffee" in menu[date(2026, 8, 21)][2].title


def test_unplanned_slots_only_apply_to_editable_days() -> None:
    locked = DayMenu(day=date(2026, 8, 18), selections={1: "0"})
    editable = DayMenu(day=date(2026, 8, 26), editable=True, selections={1: "0", 2: "5"})

    assert locked.unplanned_slots == []
    assert not locked.needs_choice
    assert editable.unplanned_slots == [1]
    assert editable.needs_choice


def test_next_unplanned_day_skips_past_days(order, data: BodyChiefData) -> None:
    stale = DayMenu(day=date(2020, 1, 1), day_id="1", editable=True, selections={1: "0"})
    subject = BodyChiefData(orders=[order], days=[stale, *data.days], catalog=data.catalog)

    assert subject.next_unplanned_day is not None
    assert subject.next_unplanned_day.day == date(2026, 8, 26)


def test_days_remaining_never_negative(order) -> None:
    order.end_date = date(2020, 1, 1)
    assert order.days_remaining == 0


def test_expired_token_envelope_is_treated_as_auth_failure() -> None:
    """An expired token answers with "Brak wymaganych danych" and no hint in msg."""
    from custom_components.bodychief.api import _looks_like_auth_failure

    assert _looks_like_auth_failure(
        {"status": "error", "error": "invalid_token", "msg": "Brak wymaganych danych"}
    )
    assert not _looks_like_auth_failure({"type": "error", "msg": "404"})


class _StubResponse:
    """Minimal stand-in for an aiohttp response used as an async context manager."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aenter__(self) -> _StubResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def read(self) -> bytes:
        return self._body


class _StubSession:
    """Replays a scripted sequence of results for successive POSTs."""

    def __init__(self, *results: object) -> None:
        self._results = list(results)
        self.calls: list[str] = []

    def post(self, url: str, **kwargs: object) -> object:
        self.calls.append(url.rsplit("/", 1)[-1])
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return _StubResponse(result)


def _client(session: _StubSession):
    from custom_components.bodychief.api import BodyChiefApiClient

    client = BodyChiefApiClient(session, "user@example.com", "pw")
    client._token = "token"
    return client


async def test_read_retries_once_on_a_stale_pooled_connection() -> None:
    """A connection the server already closed must not fail the whole poll."""
    import aiohttp

    session = _StubSession(
        aiohttp.ServerDisconnectedError("Server disconnected"),
        b'{"type": "success", "value": {"days_dishes": []}}',
    )
    value = await _client(session)._async_call("getOrderDishRegularEdit")

    assert session.calls == ["getOrderDishRegularEdit"] * 2
    assert value == {"days_dishes": []}


async def test_read_gives_up_after_a_second_disconnect() -> None:
    import aiohttp
    import pytest

    from custom_components.bodychief.api import BodyChiefApiError

    session = _StubSession(
        aiohttp.ServerDisconnectedError("Server disconnected"),
        aiohttp.ServerDisconnectedError("Server disconnected"),
    )
    with pytest.raises(BodyChiefApiError, match="Server disconnected"):
        await _client(session)._async_call("getOrderDishRegularEdit")

    assert len(session.calls) == 2


async def test_menu_save_is_never_replayed(order) -> None:
    """A dropped write may already have been applied, so it must not repeat."""
    import aiohttp
    import pytest

    from custom_components.bodychief.api import BodyChiefApiError

    session = _StubSession(
        aiohttp.ServerDisconnectedError("Server disconnected"),
        b'{"type": "success", "value": null}',
    )
    with pytest.raises(BodyChiefApiError, match="Server disconnected"):
        await _client(session).async_set_dishes(order, {"1": {3: "99"}})

    assert session.calls == ["saveOrderDishRegularEdit"]


def test_menu_choice_deadline_follows_the_published_rule() -> None:
    """Two days before delivery: 18:00 on a weekday, 14:00 on Sat/Sun.

    Body Chief's regulamin spells the same rule out per weekday - a Monday
    delivery closes Saturday 14:00, a Tuesday delivery closes Sunday 14:00.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from custom_components.bodychief.api import menu_choice_deadline

    warsaw = ZoneInfo("Europe/Warsaw")

    # Wednesday delivery -> Monday 18:00.
    assert menu_choice_deadline(date(2026, 8, 26)) == datetime(
        2026, 8, 24, 18, 0, tzinfo=warsaw
    )
    # Monday delivery -> Saturday 14:00.
    assert menu_choice_deadline(date(2026, 8, 31)) == datetime(
        2026, 8, 29, 14, 0, tzinfo=warsaw
    )
    # Tuesday delivery -> Sunday 14:00.
    assert menu_choice_deadline(date(2026, 9, 1)) == datetime(
        2026, 8, 30, 14, 0, tzinfo=warsaw
    )
    # Saturday delivery -> Thursday 18:00.
    assert menu_choice_deadline(date(2026, 9, 5)) == datetime(
        2026, 9, 3, 18, 0, tzinfo=warsaw
    )


def test_is_last_choice_day_spans_only_the_closing_day() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    warsaw = ZoneInfo("Europe/Warsaw")
    day = DayMenu(
        day=date(2026, 8, 26),  # closes Monday 2026-08-24 at 18:00
        editable=True,
        selections={1: "0", 2: "0", 3: "0", 4: "0", 5: "0"},
    )

    assert not day.is_last_choice_day(datetime(2026, 8, 23, 23, 0, tzinfo=warsaw))
    assert day.is_last_choice_day(datetime(2026, 8, 24, 9, 0, tzinfo=warsaw))
    assert day.is_last_choice_day(datetime(2026, 8, 24, 17, 59, tzinfo=warsaw))
    assert not day.is_last_choice_day(datetime(2026, 8, 24, 18, 1, tzinfo=warsaw))


def test_locked_days_have_no_deadline() -> None:
    """A day past its edit window is not something the user can act on."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    day = DayMenu(day=date(2026, 8, 19), editable=False)

    assert day.choice_deadline is None
    assert not day.is_last_choice_day(datetime(2026, 8, 17, 9, 0, tzinfo=ZoneInfo("Europe/Warsaw")))


def _order(order_id, start, end, **kw):
    from custom_components.bodychief.api import Order

    defaults = dict(
        id_order_new=f"n{order_id}",
        order_count_id=f"{order_id}-1",
        city_id="26",
        stan_id="1",
        diet_name=f"Diet {order_id}",
        status="Zatwierdzony",
        editable=True,
        can_change_dish=False,
        price_per_day="70.00",
    )
    defaults.update(kw)
    return Order(order_id=order_id, start_date=start, end_date=end, **defaults)


async def test_current_orders_keep_every_running_order_plus_next_upcoming(monkeypatch) -> None:
    """Today is 2026-08-19 (frozen). One finished, two running, two upcoming."""
    from custom_components.bodychief.api import BodyChiefApiClient

    orders = [
        _order("finished", date(2026, 8, 1), date(2026, 8, 10)),
        _order("week", date(2026, 8, 17), date(2026, 8, 21)),
        _order("ahead", date(2026, 8, 18), date(2026, 10, 30)),
        _order("soon", date(2026, 8, 24), date(2026, 9, 30)),
        _order("later", date(2026, 11, 1), date(2026, 12, 1)),
    ]
    client = BodyChiefApiClient.__new__(BodyChiefApiClient)

    async def _orders(self):
        return orders

    monkeypatch.setattr(BodyChiefApiClient, "async_get_orders", _orders)
    got = await BodyChiefApiClient.async_get_current_orders(client)

    assert [o.order_id for o in got] == ["week", "ahead", "soon"]


async def test_get_data_merges_days_and_today_comes_from_the_running_diet(monkeypatch) -> None:
    """The reported bug: an order ending later must not hide today's menu."""
    from custom_components.bodychief.api import BodyChiefApiClient, Meal

    week = _order("week", date(2026, 8, 17), date(2026, 8, 21))
    ahead = _order("ahead", date(2026, 8, 18), date(2026, 10, 30))
    far = _order("far", date(2026, 9, 5), date(2026, 11, 1))

    client = BodyChiefApiClient.__new__(BodyChiefApiClient)
    polled: list[str] = []

    async def _orders(self):
        return [week, ahead, far]

    def _obiad(title):
        return {3: Meal(slot=3, name="Obiad", title=title, is_default=True)}

    async def _menu(self, order):
        polled.append(order.order_id)
        if order.order_id == "week":
            return {
                date(2026, 8, 19): _obiad("Dzisiejszy obiad"),
                date(2026, 8, 21): _obiad("Piątek"),
            }
        return {date(2026, 8, 25): _obiad("Później")}

    monkeypatch.setattr(BodyChiefApiClient, "async_get_orders", _orders)
    monkeypatch.setattr(BodyChiefApiClient, "async_get_scheduled_menu", _menu)

    data = await BodyChiefApiClient.async_get_data(client)

    assert data is not None
    assert "far" not in polled  # starts >10 days out, not rendered yet
    assert [o.order_id for o in data.orders] == ["week", "ahead", "far"]
    assert data.order.order_id == "week"  # headline = earliest running
    assert data.today is not None
    assert data.today.main_dish == "Dzisiejszy obiad"
    assert data.today.order.order_id == "week"
    assert {d.day for d in data.days} == {
        date(2026, 8, 19),
        date(2026, 8, 21),
        date(2026, 8, 25),
    }
