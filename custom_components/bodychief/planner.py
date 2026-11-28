"""Choosing dishes: rank the options of a meal and propose a whole day.

Used in two places: to suggest a menu when the user plans with Claude, and to
pick automatically shortly before the deadline when nothing was chosen.

The score is deliberately simple and explainable - every suggestion comes with
the reasons that produced it:

* **taste** - how often the user picked this dish (or a similar one) before
  versus passing it over, plus any star ratings they gave
* **nutrition** - protein density up, sugar, saturated fat and salt down,
  measured per 100 kcal so portion size does not dominate
* **variety** - avoid what was eaten in the last few days, and avoid the same
  main ingredient twice in one day
* **hard rules** - excluded allergens or words never get picked

No Home Assistant imports, so it can be tested and reused standalone.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .catalog import MEAL_NAMES, CatalogDish, Nutrition, normalize_title

_STOPWORDS = {
    "z",
    "ze",
    "i",
    "w",
    "na",
    "po",
    "do",
    "o",
    "a",
    "oraz",
    "od",
    "pod",
    "bez",
    "sosem",
    "sos",
    "sosie",
    "stylu",
    "smaku",
    "pieczywem",
    "pieczonym",
    "pieczoną",
    "pieczone",
    "warzywami",
    "warzyw",
    "surówką",
    "ziarnami",
    "żytnim",
    "domowe",
    "świeże",
}


def keywords(title: str) -> set[str]:
    """Content words of a dish name, crudely stemmed (first 5 letters)."""
    words = re.findall(r"[a-ząćęłńóśźż]+", normalize_title(title))
    return {w[:5] for w in words if len(w) > 2 and w not in _STOPWORDS}


@dataclass
class HistoryEntry:
    """One past meal: what was delivered and whether the user chose it."""

    day: date
    slot: int
    title: str
    chosen: bool
    """True when the user picked it, False when it was the default."""
    alternatives: list[str] = field(default_factory=list)
    """Titles that were on offer for the slot that day and not picked."""
    rating: float | None = None
    """1-5 stars if the user rated the dish."""

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "slot": self.slot,
            "title": self.title,
            "chosen": self.chosen,
            "alternatives": self.alternatives,
            "rating": self.rating,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> HistoryEntry:
        return cls(
            day=date.fromisoformat(raw["day"]),
            slot=int(raw["slot"]),
            title=raw["title"],
            chosen=bool(raw.get("chosen")),
            alternatives=list(raw.get("alternatives") or []),
            rating=raw.get("rating"),
        )


@dataclass
class Rules:
    """User preferences that steer the choice (set in the integration options)."""

    exclude_allergens: list[str] = field(default_factory=list)
    exclude_words: list[str] = field(default_factory=list)
    prefer_words: list[str] = field(default_factory=list)
    protein_weight: float = 1.0
    sugar_weight: float = 1.0
    variety_days: int = 5


@dataclass
class Scored:
    dish: CatalogDish
    score: float
    reasons: list[str]
    nutrition: Nutrition | None
    blocked: str | None = None

    def as_dict(self, kcal_level: int) -> dict[str, Any]:
        out: dict[str, Any] = {
            "dish_id": self.dish.dish_id,
            "title": self.dish.title,
            "score": round(self.score, 2),
            "reasons": self.reasons,
            "allergens": self.dish.allergens,
            "tags": self.dish.tags,
        }
        if self.nutrition:
            out["nutrition"] = self.nutrition.as_dict()
        if self.blocked:
            out["blocked"] = self.blocked
        return out


class TasteModel:
    """What the user likes, learned from their history."""

    def __init__(self, history: Iterable[HistoryEntry]) -> None:
        self.picked: Counter[str] = Counter()
        self.skipped: Counter[str] = Counter()
        self.word_picked: Counter[str] = Counter()
        self.word_skipped: Counter[str] = Counter()
        self.ratings: dict[str, list[float]] = {}
        self.recent: dict[str, date] = {}
        for h in history:
            key = normalize_title(h.title)
            if h.rating is not None:
                self.ratings.setdefault(key, []).append(float(h.rating))
            self.recent[key] = max(self.recent.get(key, h.day), h.day)
            if not h.chosen:
                continue
            self.picked[key] += 1
            self.word_picked.update(keywords(h.title))
            for alt in h.alternatives:
                akey = normalize_title(alt)
                if akey != key:
                    self.skipped[akey] += 1
                    self.word_skipped.update(keywords(alt))

    @property
    def size(self) -> int:
        return sum(self.picked.values())

    def score(self, title: str) -> tuple[float, list[str]]:
        key = normalize_title(title)
        reasons: list[str] = []
        s = 0.0
        if self.picked[key] or self.skipped[key]:
            p, k = self.picked[key], self.skipped[key]
            # Laplace-smoothed pick rate, centred on 0.
            rate = (p + 1) / (p + k + 2) - 0.5
            s += 3.0 * rate
            if p:
                reasons.append(f"wybrane wcześniej {p}×")
            if k and not p:
                reasons.append(f"pomijane {k}×")
        words = keywords(title)
        if words:
            wp = sum(self.word_picked[w] for w in words)
            ws = sum(self.word_skipped[w] for w in words)
            if wp + ws:
                s += 1.5 * ((wp + 1) / (wp + ws + 2) - 0.5)
                liked = [w for w in words if self.word_picked[w] > self.word_skipped[w]]
                if liked and not self.picked[key]:
                    reasons.append("podobne do lubianych")
        if key in self.ratings:
            avg = sum(self.ratings[key]) / len(self.ratings[key])
            s += (avg - 3) * 0.8
            reasons.append(f"ocena {avg:.1f}★")
        return s, reasons


def nutrition_score(n: Nutrition | None, rules: Rules) -> tuple[float, list[str]]:
    """Healthy-eating heuristics per 100 kcal of the portion."""
    if n is None or n.kcal <= 0:
        return 0.0, []
    per100 = 100.0 / n.kcal
    protein = n.protein * per100  # g / 100 kcal; 5+ is very good, 2 is poor
    sugars = n.sugars * per100  # 2.5+ is a dessert
    sat = n.fat_saturated * per100
    salt = n.salt * per100
    s = 0.0
    reasons = []
    s += rules.protein_weight * (protein - 4.0) * 0.6
    s -= rules.sugar_weight * max(sugars - 1.5, 0) * 0.5
    s -= max(sat - 1.0, 0) * 0.4
    s -= max(salt - 0.25, 0) * 2.0
    if protein >= 6:
        reasons.append("dużo białka")
    if sugars >= 3:
        reasons.append("dużo cukru")
    if salt >= 0.6:
        reasons.append("słone")
    return s, reasons


def _blocked(dish: CatalogDish, rules: Rules) -> str | None:
    allergens = {a.lower() for a in dish.allergens}
    for excluded in rules.exclude_allergens:
        if any(excluded.lower() in a for a in allergens):
            return f"alergen: {excluded}"
    text = f"{dish.title} {dish.ingredients}".lower()
    for word in rules.exclude_words:
        if word and word.lower() in text:
            return f"wykluczone: {word}"
    return None


def rank(
    options: list[CatalogDish],
    kcal_level: int,
    taste: TasteModel,
    rules: Rules,
    *,
    today: date | None = None,
    same_day_words: set[str] | None = None,
) -> list[Scored]:
    """Order the options of one meal slot, best first (blocked ones last)."""
    out: list[Scored] = []
    for dish in options:
        n = dish.nutrition_for(kcal_level)
        t_score, t_reasons = taste.score(dish.title)
        n_score, n_reasons = nutrition_score(n, rules)
        score = t_score + n_score
        reasons = t_reasons + n_reasons

        last = taste.recent.get(dish.key)
        if today and last and 0 <= (today - last).days <= rules.variety_days:
            score -= 2.0
            reasons.append(f"było {last:%d.%m}")
        if same_day_words and keywords(dish.title) & same_day_words:
            score -= 0.7
            reasons.append("podobne do innego dania tego dnia")
        lowered = dish.title.lower()
        for word in rules.prefer_words:
            if word and word.lower() in lowered:
                score += 1.0
                reasons.append(f"preferowane: {word}")
        if dish.default:
            # Dietitians' pick: a gentle tie-breaker towards a balanced day.
            score += 0.2
        out.append(Scored(dish, score, reasons, n, _blocked(dish, rules)))
    out.sort(key=lambda s: (s.blocked is not None, -s.score))
    return out


@dataclass
class DayPlan:
    day: date
    picks: dict[int, Scored]
    ranked: dict[int, list[Scored]]

    @property
    def totals(self) -> Nutrition:
        total = Nutrition(0, 0, 0, 0, 0, 0, 0)
        for s in self.picks.values():
            if s.nutrition:
                total = total + s.nutrition
        return total


def plan_day(
    day: date,
    options_by_slot: dict[int, list[CatalogDish]],
    kcal_level: int,
    taste: TasteModel,
    rules: Rules,
    *,
    slots: Iterable[int] | None = None,
    fixed: dict[int, CatalogDish] | None = None,
) -> DayPlan:
    """Pick one dish per slot, main meals first so snacks complement them.

    ``fixed`` holds slots the user already chose: they are kept as they are,
    but still count towards variety and the day's totals.
    """
    fixed = fixed or {}
    wanted = sorted(slots if slots is not None else options_by_slot)
    order = sorted(wanted, key=lambda s: (s not in (3, 5, 1), s))
    picks: dict[int, Scored] = {}
    ranked: dict[int, list[Scored]] = {}
    used_words: set[str] = set()
    for slot, dish in fixed.items():
        picks[slot] = Scored(dish, 0.0, ["Twój wybór"], dish.nutrition_for(kcal_level))
        used_words |= keywords(dish.title)
    for slot in order:
        if slot in fixed:
            continue
        options = options_by_slot.get(slot) or []
        if not options:
            continue
        r = rank(options, kcal_level, taste, rules, today=day, same_day_words=used_words)
        ranked[slot] = r
        best = next((s for s in r if s.blocked is None), None)
        if best is not None:
            picks[slot] = best
            used_words |= keywords(best.dish.title)
    return DayPlan(day=day, picks=dict(sorted(picks.items())), ranked=dict(sorted(ranked.items())))


def describe_plan(plan: DayPlan, kcal_level: int) -> dict[str, Any]:
    return {
        "date": plan.day.isoformat(),
        "suggestion": {
            MEAL_NAMES.get(slot, str(slot)): s.as_dict(kcal_level) for slot, s in plan.picks.items()
        },
        "totals": plan.totals.as_dict(),
    }


def history_window(history: list[HistoryEntry], until: date, days: int = 120) -> list[HistoryEntry]:
    start = until - timedelta(days=days)
    return [h for h in history if start <= h.day <= until]
