#!/usr/bin/env python3
"""Isolate the getOrderDishRegularEdit failure.

Read-only. Runs the endpoint under four conditions to tell a stale keep-alive
connection apart from a genuine server-side rejection.

Usage:
    BODYCHIEF_USERNAME=... BODYCHIEF_PASSWORD=... python scripts/diag_edit.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import traceback
from pathlib import Path

import aiohttp


def _load_api():
    """Load the standalone api module by path.

    Importing it via ``sys.path`` would put the integration's ``calendar.py``
    ahead of the stdlib module of that name, breaking every later import of it.
    """
    path = Path(__file__).resolve().parents[1] / "custom_components" / "bodychief" / "api.py"
    spec = importlib.util.spec_from_file_location("bodychief_api", path)
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves the defining module out of sys.modules, so register
    # it before executing the body rather than after.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_api = _load_api()
BodyChiefApiClient = _api.BodyChiefApiClient


def report(label: str, err: BaseException | None, value: object = None) -> None:
    if err is None:
        keys = sorted(value.keys()) if isinstance(value, dict) else type(value).__name__
        print(f"  {label}: OK -> {keys}")
    else:
        print(f"  {label}: {type(err).__name__}: {err}")


async def call_edit(client: BodyChiefApiClient, order) -> tuple[BaseException | None, object]:
    try:
        return None, await client.async_get_edit_window(order)
    except Exception as err:  # noqa: BLE001 - diagnostic
        return err, None


async def main() -> int:
    username = os.environ.get("BODYCHIEF_USERNAME")
    password = os.environ.get("BODYCHIEF_PASSWORD")
    if not username or not password:
        print("Set BODYCHIEF_USERNAME and BODYCHIEF_PASSWORD", file=sys.stderr)
        return 2

    async with aiohttp.ClientSession() as session:
        client = BodyChiefApiClient(session, username, password)
        await client.async_login()
        print("login: ok")

        orders = await client.async_get_current_orders()
        if not orders:
            print("No active or upcoming order - nothing to diagnose.")
            return 0
        if len(orders) > 1:
            print(f"{len(orders)} orders in play; diagnosing the first one")
        order = orders[0]
        print(
            f"order {order.order_count_id}: {order.diet_name} "
            f"{order.start_date} -> {order.end_date} "
            f"can_change_dish={order.can_change_dish} editable={order.editable}"
        )
        print(
            f"  ids: id_order_new={order.id_order_new} order_id={order.order_id} "
            f"order_count_id={order.order_count_id} city_id={order.city_id} "
            f"stan_id={order.stan_id}"
        )

        print("\nA. edit window FIRST, on a warm connection (no PDF before it)")
        err, value = await call_edit(client, order)
        report("attempt 1", err, value)
        if err is not None:
            print("   -> retrying immediately on a fresh connection from the pool")
            err2, value2 = await call_edit(client, order)
            report("attempt 2", err2, value2)

        print("\nB. edit window on a brand-new session (cold connection)")
        async with aiohttp.ClientSession() as fresh:
            client2 = BodyChiefApiClient(fresh, username, password)
            await client2.async_login()
            err, value = await call_edit(client2, order)
            report("attempt 1", err, value)

        print("\nC. edit window immediately after the PDF render (the real sequence)")
        try:
            menu = await client.async_get_scheduled_menu(order)
            print(f"  PDF: OK -> {len(menu)} days")
        except Exception as err:  # noqa: BLE001
            print(f"  PDF: {type(err).__name__}: {err}")
        err, value = await call_edit(client, order)
        report("attempt 1", err, value)
        if err is not None:
            print("   -> retrying immediately")
            err2, value2 = await call_edit(client, order)
            report("attempt 2", err2, value2)
            if err2 is not None:
                traceback.print_exception(type(err2), err2, err2.__traceback__)

        print("\nD. raw POST, connection not reused (Connection: close)")
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(force_close=True)
        ) as nokeep:
            client3 = BodyChiefApiClient(nokeep, username, password)
            await client3.async_login()
            err, value = await call_edit(client3, order)
            report("attempt 1", err, value)

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
