"""Tests for the public catalogue parsing and the dish planner."""

from __future__ import annotations

from datetime import UTC, date, datetime

from custom_components.bodychief.catalog import (
    CatalogDish,
    Nutrition,
    match_dish,
    normalize_title,
    parse_dish,
    parse_promotions,
)
from custom_components.bodychief.planner import HistoryEntry, Rules, TasteModel, plan_day, rank

DAY = date(2026, 11, 25)


def dish(title: str, slot: int = 2, *, protein=10.0, sugars=5.0, kcal=400.0, allergens=()):
    return CatalogDish(
        dish_id=title,
        code=f"11.{slot}",
        slot=slot,
        title=title,
        ingredients="",
        allergens=list(allergens),
        tags=[],
        nutrition={3000: Nutrition(kcal, protein, 10, 2, 50, sugars, 0.5)},
        image=None,
        default=False,
        diet_id=47,
        day=DAY,
    )


def test_parse_dish_reads_slot_and_nutrition() -> None:
    raw = {
        "dishId": "42246",
        "code": "11.3",
        "description": "Owsianka z malinami ",
        "allergens": [{"description": "Mleko"}],
        "tags": [{"description": "VEGE"}],
        "nutritionalValues": [
            {
                "value": 2500,
                "energy": 500,
                "protein": 20,
                "fat": 10,
                "carbohydrates": 60,
                "sugars": 9,
                "fatSaturated": 2,
                "salt": 0.3,
            },
            {
                "value": 3000,
                "energy": 600,
                "protein": 24,
                "fat": 12,
                "carbohydrates": 72,
                "sugars": 11,
                "fatSaturated": 2.4,
                "salt": 0.4,
            },
        ],
        "default": False,
    }
    d = parse_dish(raw, 47, DAY)
    assert d is not None
    assert (d.slot, d.title, d.allergens) == (3, "Owsianka z malinami", ["Mleko"])
    assert d.nutrition_for(3000).kcal == 600
    assert d.nutrition_for(2750).kcal == 500  # nearest level below
    assert d.nutrition_for(1000).kcal == 500  # nothing below -> smallest


def test_normalize_title_strips_pdf_allergen_suffix() -> None:
    assert normalize_title("Banoﬀee cup *5,7") == "banoffee cup"


def test_match_dish_handles_shortened_titles() -> None:
    options = [dish("Wołowina po burgundzku z kaszą gryczaną", 3), dish("Zupa meksykańska", 3)]
    assert match_dish("Wołowina po burgundzku *7,9", options) is options[0]
    assert match_dish("Coś zupełnie innego", options) is None


def test_parse_promotions_scopes_and_dates() -> None:
    raw = {
        "promotions": [
            {
                "code": "BlackWeek",
                "status": "active",
                "is_automatic": True,
                "application_method": {
                    "value": 32,
                    "target_rules": [{"attribute": "items.product.id", "values": [{"value": "p"}]}],
                },
                "promotion_extension": {
                    "starts_at": "2026-11-22T23:00:00.000Z",
                    "ends_at": "2026-11-29T23:00:00.000Z",
                },
                "campaign": {"name": "BlackWeek"},
            },
            {
                "code": "NOWY30",
                "status": "active",
                "is_automatic": True,
                "application_method": {
                    "value": 30,
                    "target_rules": [
                        {
                            "attribute": "items.metadata.diet_item_role",
                            "values": [{"value": "day_base"}],
                        }
                    ],
                },
                "promotion_extension": {
                    "ends_at": "2026-11-22T23:00:00.000Z",
                    "conditions": [{"type": "MIN_DIET_DAYS", "config": {"min_days": 7}}],
                },
            },
            {
                "code": "hidden",
                "status": "active",
                "promotion_extension": {"hidden_from_web": True},
            },
        ]
    }
    promos = {p.code: p for p in parse_promotions(raw)}
    assert set(promos) == {"BlackWeek", "NOWY30"}
    assert promos["BlackWeek"].scope == "all"
    assert promos["NOWY30"].scope == "diet" and promos["NOWY30"].min_days == 7
    before = datetime(2026, 11, 22, 12, tzinfo=UTC)
    assert not promos["BlackWeek"].is_active(before)
    assert promos["NOWY30"].is_active(before)


def test_taste_prefers_previously_picked_dishes() -> None:
    history = [
        HistoryEntry(date(2026, 10, d), 2, "Budyń jaglany", True, ["Krem z dyni"])
        for d in range(1, 4)
    ]
    options = [dish("Krem z dyni"), dish("Budyń jaglany")]
    ranked = rank(options, 3000, TasteModel(history), Rules(), today=DAY)
    assert ranked[0].dish.title == "Budyń jaglany"
    assert any("wybrane" in r for r in ranked[0].reasons)


def test_rank_penalises_sugar_and_rewards_protein() -> None:
    options = [dish("Deser", sugars=40, protein=5), dish("Twarożek", sugars=5, protein=30)]
    ranked = rank(options, 3000, TasteModel([]), Rules())
    assert ranked[0].dish.title == "Twarożek"


def test_rank_blocks_excluded_allergens() -> None:
    options = [dish("Sernik", protein=40, allergens=["Mleko i produkty"]), dish("Hummus")]
    ranked = rank(options, 3000, TasteModel([]), Rules(exclude_allergens=["mleko"]))
    assert ranked[0].dish.title == "Hummus"
    assert ranked[1].blocked == "alergen: mleko"


def test_rank_avoids_recent_repeats() -> None:
    history = [HistoryEntry(date(2026, 11, 23), 2, "Budyń jaglany", False)]
    options = [dish("Budyń jaglany"), dish("Krem z dyni")]
    ranked = rank(options, 3000, TasteModel(history), Rules(), today=DAY)
    assert ranked[0].dish.title == "Krem z dyni"


def test_plan_day_picks_every_slot_and_sums_totals() -> None:
    by_slot = {s: [dish(f"Danie {s}", s), dish(f"Inne {s}", s)] for s in range(1, 6)}
    plan = plan_day(DAY, by_slot, 3000, TasteModel([]), Rules())
    assert sorted(plan.picks) == [1, 2, 3, 4, 5]
    assert plan.totals.kcal == 2000
