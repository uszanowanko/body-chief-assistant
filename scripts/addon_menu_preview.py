#!/usr/bin/env python3
# ruff: noqa: E501
"""Podgląd posiłków do dobrania z innych diet Body Chief (nowy system).

Korzysta wyłącznie z publicznych endpointów bramki (bez logowania):
  /server/store/product-diets/additional-meals?meal_id=N   -> diety i ceny dobrań
  /dietary/days/dishes-date-range?dietId=&dateFrom=&dateTo= -> menu diety na dni

Użycie:
  python3 scripts/addon_menu_preview.py --from 2026-11-23 --days 7 --kcal 3000 \
      --meals 2,4 --out /tmp/podglad.html
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor

GATEWAY = "https://bodychief-api-gateway-fhqo2.ondigitalocean.app"
MEAL_NAMES = {1: "I śniadanie", 2: "II śniadanie", 3: "Obiad", 4: "Podwieczorek", 5: "Kolacja"}
UA = "HomeAssistant-BodyChief/0.2 (addon-menu-preview)"


def get(path: str):
    req = urllib.request.Request(
        GATEWAY + path, headers={"User-Agent": UA, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def kcal_value(label: str) -> int:
    return int(str(label).split()[0])


def pick_variant(variants: list[dict], kcal: int) -> dict:
    """Największy wariant kaloryczny nie większy niż kaloryczność użytkownika."""
    ok = [v for v in variants if kcal_value(v["kcal"]) <= kcal] or variants[:1]
    return max(ok, key=lambda v: kcal_value(v["kcal"]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--from", dest="date_from", default=(dt.date.today() + dt.timedelta(days=1)).isoformat()
    )
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--kcal", type=int, default=3000)
    ap.add_argument("--meals", default="2,4")
    ap.add_argument("--out", default="addon_menu_preview.html")
    ap.add_argument("--json", dest="json_out")
    a = ap.parse_args()

    start = dt.date.fromisoformat(a.date_from)
    end = start + dt.timedelta(days=a.days - 1)
    meals = [int(m) for m in a.meals.split(",")]

    # diet offers per meal slot: {meal: {diet_id: {...}}}
    offers: dict[int, dict[str, dict]] = {}
    diets: dict[str, str] = {}
    for m in meals:
        offers[m] = {}
        for p in (
            get(f"/server/store/product-diets/additional-meals?meal_id={m}")["products"]
            + get(
                f"/server/store/product-diets/additional-meals?meal_id={m}&has_selectable_menu=true"
            )["products"]
        ):
            v = pick_variant(p["variants"], a.kcal)
            did = str(p["bc_diet_id"])
            diets[did] = p["title"].removeprefix("Dieta ")
            offers[m][did] = {
                "kcal_variant": kcal_value(v["kcal"]),
                "price": v["calculated_amount"],
                "approx_kcal": v["metadata"].get("approx_kcal"),
            }

    def fetch(did: str):
        return did, get(
            f"/dietary/days/dishes-date-range?dietId={did}&dateFrom={start}&dateTo={end}"
        )

    with ThreadPoolExecutor(6) as ex:
        menus = dict(ex.map(fetch, diets))

    rows = []  # one entry per (date, meal, dish)
    for did, days in menus.items():
        for day in days:
            if not day.get("hasDayData"):
                continue
            date = day["date"][:10]
            for d in day["dishes"]:
                slot = int(str(d["code"]).split(".")[-1])
                if slot not in meals or did not in offers[slot]:
                    continue
                off = offers[slot][did]
                nv = {n["value"]: n for n in d.get("nutritionalValues", [])}
                n = nv.get(off["kcal_variant"]) or (nv[max(nv)] if nv else {})
                energy = round(n.get("energy") or off["approx_kcal"] or 0)
                rows.append(
                    {
                        "date": date,
                        "meal": slot,
                        "diet_id": did,
                        "diet": diets[did],
                        "dish": d["description"].strip(),
                        "ingredients": d.get("ingredients", ""),
                        "kcal": energy,
                        "protein": round(n.get("protein", 0), 1),
                        "price": off["price"],
                        "kcal_variant": off["kcal_variant"],
                        "allergens": [x["description"] for x in d.get("allergens", [])],
                        "tags": [x["description"] for x in d.get("tags", [])],
                        "img": (d.get("pictureUrls") or {}).get("CARD_SMALL"),
                        "default": d.get("default", True),
                    }
                )

    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)

    with open(a.out, "w", encoding="utf-8") as f:
        f.write(render(rows, start, end, meals, a.kcal))
    print(f"{len(rows)} pozycji -> {a.out}")


def render(rows, start, end, meals, kcal) -> str:
    wd = ["pon", "wt", "śr", "czw", "pt", "sob", "nd"]
    e = html.escape
    out = [
        f"""<!doctype html><html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dobrania Body Chief</title><style>
:root{{--bg:#faf8f5;--fg:#1d1b18;--mut:#6d675e;--card:#fff;--line:#e6e1d8;--acc:#2f6b4f;--best:#e7f3ec}}
@media (prefers-color-scheme:dark){{:root{{--bg:#17161a;--fg:#ecebe8;--mut:#a29d94;--card:#212026;--line:#34323a;--acc:#7cc4a0;--best:#1f3a2e}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,sans-serif;padding:16px}}
h1{{font-size:20px;margin:0 0 4px}} h2{{font-size:16px;margin:24px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}}
h3{{font-size:13px;margin:12px 0 6px;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}}
.mut{{color:var(--mut)}} .grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:8px}}
.c{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px;display:flex;gap:8px}}
.c.best{{background:var(--best);border-color:var(--acc)}}
.c img{{width:64px;height:64px;object-fit:cover;border-radius:6px;flex:none;background:var(--line)}}
.d{{font-weight:600}} .m{{font-size:12px;color:var(--mut)}} .p{{font-weight:700;color:var(--acc)}}
details summary{{cursor:pointer;font-size:12px;color:var(--mut)}}
</style></head><body>
<h1>Posiłki do dobrania z innych diet</h1>
<div class="mut">{start:%d.%m}–{end:%d.%m} · wariant dobrania ≤ {kcal} kcal · ceny regularne za 1 posiłek ·
zielone = najwięcej kcal za złotówkę w danym dniu</div>"""
    ]
    by_date: dict[str, dict[int, list]] = {}
    for r in rows:
        by_date.setdefault(r["date"], {}).setdefault(r["meal"], []).append(r)
    for date in sorted(by_date):
        d = dt.date.fromisoformat(date)
        out.append(f"<h2>{wd[d.weekday()]} {d:%d.%m}</h2>")
        for m in meals:
            items = sorted(
                by_date[date].get(m, []), key=lambda r: -r["kcal"] / max(r["price"], 0.01)
            )
            if not items:
                continue
            out.append(f"<h3>{MEAL_NAMES[m]}</h3><div class='grid'>")
            for i, r in enumerate(items):
                img = f"<img loading='lazy' src='{e(r['img'])}' alt=''>" if r["img"] else ""
                alg = ", ".join(r["allergens"]) or "—"
                out.append(
                    f"<div class='c{' best' if i == 0 else ''}'>{img}<div><div class='d'>{e(r['dish'])}</div>"
                    f"<div class='m'>{e(r['diet'])} · {r['kcal']} kcal · {r['protein']} g białka</div>"
                    f"<div><span class='p'>{r['price']:.2f} zł</span> <span class='m'>({r['kcal_variant']} kcal)</span></div>"
                    f"<details><summary>skład / alergeny</summary><div class='m'>{e(r['ingredients'])}<br>"
                    f"Alergeny: {e(alg)}</div></details></div></div>"
                )
            out.append("</div>")
    out.append("</body></html>")
    return "".join(out)


if __name__ == "__main__":
    main()
