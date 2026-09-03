#!/usr/bin/env python3
"""Exercise the Body Chief API client outside Home Assistant.

Read-only: logs in and prints the current order, the editable window and the
scheduled menu. Never writes anything back to the account.

Usage:
    BODYCHIEF_USERNAME=... BODYCHIEF_PASSWORD=... python scripts/smoke_test.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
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
MEAL_SLOTS = _api.MEAL_SLOTS
BodyChiefApiClient = _api.BodyChiefApiClient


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

        data = await client.async_get_data()
        if data is None:
            print("No active or upcoming order on this account.")
            return 0

        order = data.order
        print(
            f"\norder {order.order_count_id}: {order.diet_name}\n"
            f"  {order.start_date} -> {order.end_date} "
            f"({order.days_remaining} days left, status {order.status!r}, "
            f"can_change_dish={order.can_change_dish})"
        )

        print(f"\n{len(data.days)} delivery days:")
        for day in data.days:
            flags = []
            if day.editable:
                flags.append("editable")
            if day.needs_choice:
                flags.append(f"unplanned slots {day.unplanned_slots}")
            suffix = f"  [{', '.join(flags)}]" if flags else ""
            print(f"  {day.day}{suffix}")
            for slot in sorted(day.meals):
                meal = day.meals[slot]
                mark = " (default)" if meal.is_default else ""
                print(f"      {meal.name}: {meal.title}{mark}")

        today = data.today
        print(f"\ntoday: {today.day if today else 'no delivery'}")
        if today:
            print(f"  main dish: {today.main_dish}")

        nxt = data.next_unplanned_day
        print(f"next unplanned day: {nxt.day if nxt else 'none - everything picked'}")

        print("\ncatalog sizes:")
        for when in sorted(data.catalog):
            counts = {MEAL_SLOTS[s]: len(v) for s, v in sorted(data.catalog[when].items())}
            print(f"  {when}: {counts}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
