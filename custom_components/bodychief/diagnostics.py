"""Diagnostics for Body Chief: the shape of the orders, without personal data."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .account import _order_id
from .coordinator import BodyChiefConfigEntry

# Day fields whose values say nothing about the person; everything else is
# reported by key only.
_DAY_VALUES = ("status", "date", "has_selected_menu")


def _shape_day(day: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"keys": sorted(day)}
    out.update({k: day.get(k) for k in _DAY_VALUES if k in day})
    if isinstance(day.get("configuration"), list):
        out["configuration"] = [
            {k: c.get(k) for k in ("meal_id", "dish_id", "is_customer_selected")}
            for c in day["configuration"]
            if isinstance(c, dict)
        ]
    out["additional_meals"] = len(day.get("additional_meals") or [])
    return out


def _shape_plan(plan: dict[str, Any]) -> dict[str, Any]:
    days = [d for d in plan.get("days") or [] if isinstance(d, dict)]
    return {
        "keys": sorted(plan),
        "status": plan.get("status"),
        "product_id": plan.get("product_id"),
        "day_count": len(days),
        "day_statuses": sorted({str(d.get("status")) for d in days}),
        "first_day": _shape_day(days[0]) if days else None,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BodyChiefConfigEntry
) -> dict[str, Any]:
    """Raw order shapes as listed and as fetched one by one, plus the parsed result."""
    runtime = entry.runtime_data
    account = runtime.client.account
    orders: list[dict[str, Any]] = []
    error: str | None = None
    if account is not None:
        try:
            for raw in (await account.async_raw_orders())[:3]:
                oid = _order_id(raw)
                full = await account.async_raw_order(oid) if oid else {}
                orders.append(
                    {
                        "keys": sorted(raw),
                        "status": raw.get("status"),
                        "listed": [_shape_plan(p) for p in raw.get("diet_plans") or []],
                        "detail": [_shape_plan(p) for p in full.get("diet_plans") or []],
                    }
                )
        except Exception as err:  # noqa: BLE001 - diagnostics must not fail
            error = repr(err)

    data = runtime.coordinator.data
    parsed = None
    if data is not None:
        parsed = {
            "orders": [
                {
                    "diet": o.diet_name,
                    "start": o.start_date.isoformat(),
                    "end": o.end_date.isoformat(),
                    "status": o.status,
                    "diet_id": o.diet_id,
                    "kcal": o.kcal,
                    "selectable": o.can_change_dish,
                }
                for o in data.orders
            ],
            "days": [
                {
                    "day": d.day.isoformat(),
                    "meals": len(d.meals),
                    "editable": d.editable,
                    "unplanned": d.unplanned_slots,
                    "deadline": d.choice_deadline.isoformat() if d.choice_deadline else None,
                }
                for d in data.days[:10]
            ],
        }
    return {"orders": orders, "error": error, "parsed": parsed}
