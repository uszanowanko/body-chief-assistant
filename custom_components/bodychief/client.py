"""One client over both Body Chief systems.

Orders bought before November 2026 live in the old system
(``webapi.bodychief.pl``) until they run out; everything newer lives in the
new shop. The integration polls both and merges them into one timeline, and
routes every change to the system that owns the day.

No Home Assistant imports.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .account import AccountClient, AddonRequest, ChangeRejected
from .api import (
    MEAL_SLOTS,
    BodyChiefApiClient,
    BodyChiefApiError,
    BodyChiefAuthError,
    BodyChiefData,
    DayMenu,
    Order,
)
from .gateway import GatewayAuthError, GatewayError
from .menu import MenuService

_LOGGER = logging.getLogger(__name__)


class ChangeError(Exception):
    """A requested change cannot be made; the message is user-facing."""


@dataclass
class ApplyResult:
    """What happened to a batch of menu choices."""

    applied: dict[str, dict[str, str]] = field(default_factory=dict)
    """ISO date -> meal name -> dish title."""
    dry_run: bool = False
    changes: list[dict[str, Any]] = field(default_factory=list)
    """Per new-system diet plan: price difference, status, payment link."""

    def as_dict(self) -> dict[str, Any]:
        return {"dry_run": self.dry_run, "applied": self.applied, "changes": self.changes}


def merge_data(parts: list[BodyChiefData]) -> BodyChiefData | None:
    parts = [p for p in parts if p is not None]
    if not parts:
        return None
    orders: list[Order] = []
    by_date: dict[date, DayMenu] = {}
    catalog: dict = {}
    for part in parts:
        orders.extend(part.orders)
        catalog.update(part.catalog)
        for day in part.days:
            existing = by_date.get(day.day)
            # Two diets on one day: keep the editable one as the "main" day.
            if existing is None or (day.editable and not existing.editable):
                by_date[day.day] = day
    return BodyChiefData(
        orders=sorted(orders, key=lambda o: o.start_date),
        days=[by_date[d] for d in sorted(by_date)],
        catalog=catalog,
    )


class BodyChiefClient:
    """Polls both systems and applies changes to whichever owns a day."""

    def __init__(
        self,
        legacy: BodyChiefApiClient | None,
        account: AccountClient | None,
        menu: MenuService,
    ) -> None:
        self.legacy = legacy
        self.account = account
        self.menu = menu
        self.legacy_disabled_reason: str | None = None

    async def async_get_data(self) -> BodyChiefData | None:
        parts: list[BodyChiefData] = []
        errors: list[Exception] = []

        if self.account is not None:
            # Auth errors of the new system are fatal: they need the user.
            try:
                if (new := await self.account.async_get_data()) is not None:
                    parts.append(new)
            except GatewayAuthError:
                raise
            except GatewayError as err:
                errors.append(err)

        if self.legacy is not None and self.legacy_disabled_reason is None:
            try:
                if (old := await self.legacy.async_get_data()) is not None:
                    parts.append(old)
            except BodyChiefAuthError as err:
                if self.account is None:
                    raise
                # The old system is being switched off; once it stops letting
                # us in there is nothing left to fetch from it.
                _LOGGER.info("Old Body Chief system rejected the login, ignoring it: %s", err)
                self.legacy_disabled_reason = str(err)
            except BodyChiefApiError as err:
                errors.append(err)

        if errors and not parts:
            raise errors[0]
        for err in errors:
            _LOGGER.debug("Partial Body Chief update: %s", err)
        return merge_data(parts)

    # --------------------------------------------------------------- changes

    @staticmethod
    def _editable_day(data: BodyChiefData, when: date) -> DayMenu:
        candidates = [d for d in data.days if d.day == when and d.editable and d.day_id]
        if not candidates:
            raise ChangeError(f"Menu na {when.isoformat()} nie da się już zmienić")
        return candidates[0]

    async def async_apply(
        self,
        data: BodyChiefData,
        changes: dict[date, dict[int, str]],
        *,
        dry_run: bool = False,
    ) -> ApplyResult:
        """Pick dishes: ``{day: {slot: dish_id}}``, possibly across orders and systems."""
        result = ApplyResult(dry_run=dry_run)
        legacy: dict[str, tuple[Order, dict[date, dict[int, str]]]] = {}
        new: dict[str, tuple[Order, list[tuple[DayMenu, dict[int, Any]]]]] = {}

        for when, slots in sorted(changes.items()):
            day = self._editable_day(data, when)
            order = day.order or data.order
            applied: dict[str, str] = {}
            rich = await self.menu.async_own_options(data, day) if order.source == "new" else {}
            picks: dict[int, Any] = {}
            for slot, dish_id in slots.items():
                options = {d.dish_id: d for d in data.catalog.get(when, {}).get(slot, [])}
                if dish_id not in options:
                    raise ChangeError(
                        f"Danie {dish_id} nie jest do wyboru na {MEAL_SLOTS[slot]} {when}"
                    )
                applied[MEAL_SLOTS[slot]] = options[dish_id].title
                if order.source == "new":
                    match = next((d for d in rich.get(slot, []) if d.dish_id == dish_id), None)
                    if match is None or not match.code:
                        raise ChangeError(f"Brak danych dania {dish_id} w menu {when}")
                    picks[slot] = match
            result.applied[when.isoformat()] = applied
            if order.source == "new":
                new.setdefault(order.diet_plan_id or "", (order, []))[1].append((day, picks))
            else:
                legacy.setdefault(order.order_id, (order, {}))[1][when] = dict(slots)

        for order, days in new.values():
            assert self.account is not None
            updates = [self.account.build_day_update(day, picks=p) for day, p in days]
            try:
                change = await self.account.async_change(order, updates, dry_run=dry_run)
            except ChangeRejected as err:
                raise ChangeError(str(err)) from err
            result.changes.append(change.as_dict())

        for order, per_day in legacy.values():
            if dry_run:
                continue
            assert self.legacy is not None
            # The old API replaces the whole submitted set for one order, so
            # resend every editable day of it with only the requested slots
            # changed. Other orders are left untouched.
            payload: dict[str, dict[int, str]] = {}
            for candidate in data.days:
                if not candidate.editable or candidate.day_id is None:
                    continue
                if (candidate.order or order).order_id != order.order_id:
                    continue
                slots = dict(candidate.selections)
                slots.update(per_day.get(candidate.day, {}))
                payload[candidate.day_id] = slots
            try:
                await self.legacy.async_set_dishes(order, payload)
            except BodyChiefApiError as err:
                raise ChangeError(f"Zapis nie powiódł się: {err}") from err
        return result

    async def async_add_addons(
        self,
        data: BodyChiefData,
        requests: list[dict[str, Any]],
        *,
        confirm: bool,
    ) -> list[dict[str, Any]]:
        """Add meals of other diets. Without ``confirm`` only the price is checked.

        Each request: ``{date, slot, diet_id, dish_id, quantity}``. A confirmed
        change that costs money waits on the shop's page for payment; the
        returned ``payment_url`` leads there.
        """
        if self.account is None:
            raise ChangeError("Dodatki są dostępne tylko w nowym systemie")
        grouped: dict[str, tuple[Order, dict[date, list[AddonRequest]]]] = {}
        days: dict[date, DayMenu] = {}
        for req in requests:
            when: date = req["date"]
            day = next(
                (
                    d
                    for d in data.days
                    if d.day == when and d.day_id and d.order and d.order.source == "new"
                ),
                None,
            )
            if day is None:
                raise ChangeError(f"Do {when.isoformat()} nie da się dodać posiłku")
            order = day.order
            assert order is not None
            _, kcal = await self.menu.async_order_diet(order)
            slot = int(req["slot"])
            offers = await self.menu.async_offers(slot, kcal)
            offer = next((o for o in offers if o.diet_id == int(req["diet_id"])), None)
            if offer is None:
                raise ChangeError(f"Dieta {req['diet_id']} nie oferuje posiłku {MEAL_SLOTS[slot]}")
            menu = (await self.menu.async_menu(offer.diet_id, when, when)).get(when, [])
            dish = next(
                (d for d in menu if d.slot == slot and d.dish_id == str(req["dish_id"])), None
            )
            if dish is None:
                raise ChangeError(f"Danie {req['dish_id']} nie jest w menu {when.isoformat()}")
            grouped.setdefault(order.diet_plan_id or "", (order, {}))[1].setdefault(
                when, []
            ).append(
                AddonRequest(
                    day=when,
                    slot=slot,
                    dish=dish,
                    product_id=offer.product_id,
                    variant_id=offer.variant_id,
                    kcal_level=offer.kcal_level,
                    quantity=int(req.get("quantity") or 1),
                )
            )
            days[when] = day

        out = []
        for order, per_day in grouped.values():
            updates = [
                self.account.build_day_update(days[when], addons=reqs)
                for when, reqs in per_day.items()
            ]
            try:
                change = await self.account.async_change(
                    order, updates, dry_run=not confirm, allow_payment=True
                )
            except ChangeRejected as err:
                raise ChangeError(str(err)) from err
            out.append(change.as_dict())
        return out
