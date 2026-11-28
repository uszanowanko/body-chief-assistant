"""Persistent history of what the user ate and picked.

The planner learns taste from it. It is filled from three sources:

* a one-off import of every old-system order (its menu PDF says which meals
  were the dietitians' default and which the user picked)
* every poll afterwards (delivered days are recorded as they lock)
* star ratings given in the new panel, when available

For each recorded meal the other dishes that were on offer that day are kept
too, taken from the public menu of the diet - "picked X over Y" is a far
stronger signal than "ate X".
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .catalog import Catalog, CatalogDish, match_dish, normalize_title
from .planner import HistoryEntry

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
MAX_ENTRIES = 3000


class History:
    """HA-backed store of :class:`HistoryEntry` rows keyed by (day, slot)."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"bodychief.history.{entry_id}"
        )
        self._rows: dict[tuple[date, int], HistoryEntry] = {}
        self.legacy_imported = False
        self.ratings: dict[str, float] = {}

    async def async_load(self) -> None:
        raw = await self._store.async_load() or {}
        for row in raw.get("entries", []):
            try:
                entry = HistoryEntry.from_dict(row)
            except (KeyError, ValueError):
                continue
            self._rows[(entry.day, entry.slot)] = entry
        self.legacy_imported = bool(raw.get("legacy_imported"))
        self.ratings = dict(raw.get("ratings") or {})

    def _data(self) -> dict[str, Any]:
        rows = sorted(self._rows.values(), key=lambda e: (e.day, e.slot))[-MAX_ENTRIES:]
        return {
            "entries": [r.as_dict() for r in rows],
            "legacy_imported": self.legacy_imported,
            "ratings": self.ratings,
        }

    async def async_save(self) -> None:
        await self._store.async_save(self._data())

    @property
    def entries(self) -> list[HistoryEntry]:
        out = sorted(self._rows.values(), key=lambda e: (e.day, e.slot))
        for e in out:
            if (r := self.ratings.get(normalize_title(e.title))) is not None:
                e.rating = r
        return out

    def record(self, day: date, slot: int, title: str, chosen: bool, alternatives: list[str]):
        """Add or refresh one meal. Returns True when something changed."""
        new = HistoryEntry(day, slot, title, chosen, alternatives)
        old = self._rows.get((day, slot))
        if old and (old.title, old.chosen, old.alternatives) == (title, chosen, alternatives):
            return False
        self._rows[(day, slot)] = new
        return True

    def set_rating(self, title: str, rating: float) -> None:
        self.ratings[normalize_title(title)] = float(rating)

    def __len__(self) -> int:
        return len(self._rows)


async def async_record_days(
    history: History,
    catalog: Catalog,
    diet_id: int,
    days: dict[date, dict[int, tuple[str, bool]]],
) -> int:
    """Record delivered meals ``{day: {slot: (title, is_default)}}``.

    Alternatives come from the public menu of ``diet_id`` (fetched per range).
    Returns how many rows changed.
    """
    if not days:
        return 0
    start, end = min(days), max(days)
    menus: dict[date, list[CatalogDish]] = {}
    try:
        # The range endpoint is happy with a few weeks at once.
        cursor = start
        while cursor <= end:
            chunk_end = min(end, date.fromordinal(cursor.toordinal() + 27))
            menus.update(await catalog.async_range_dishes(diet_id, cursor, chunk_end))
            cursor = date.fromordinal(chunk_end.toordinal() + 1)
    except Exception as err:  # noqa: BLE001 - history is best effort
        _LOGGER.debug("Could not fetch menus for history: %s", err)

    changed = 0
    for day, meals in days.items():
        options = menus.get(day, [])
        for slot, (title, is_default) in meals.items():
            slot_options = [d for d in options if d.slot == slot]
            matched = match_dish(title, slot_options)
            name = matched.title if matched else title
            alternatives = [d.title for d in slot_options if d is not matched]
            # Only a choice among several options says anything about taste.
            chosen = (not is_default) and len(slot_options) > 1
            if history.record(day, slot, name, chosen, alternatives if chosen else []):
                changed += 1
    return changed
