#!/usr/bin/env python3
"""Build recipes/tailoring.json from the scraped Forever recipe list and route.

Two sources, read on the same day from two different Wowhead pages:

  recipes/tailoring_forever.txt   every recipe the client carries, in item ids
  recipes/tailoring_route.txt     Wowhead's 1-300 levelling route, in crafts

and writes two files: the book the Recipes tab prices, and the levelling
plan the Route tab prices, which is the existing profession-plan format and
so nets the crafts' resale against what the reagents cost.

The route records only "this recipe, this many times". Its materials are
derived here from the recipe list and then checked against the totals the
guide prints, which is the point of keeping the two files apart: a
transcription error shows up as a mismatch instead of as a shopping list
that is quietly wrong by one bolt of cloth.

    python3 tools/build_tailoring.py --db forever_ah.sqlite3
"""

import argparse
import json
import os
import sqlite3
import sys
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
RECIPES = os.path.join(os.path.dirname(HERE), "recipes")
SRC = os.path.join(RECIPES, "tailoring_forever.txt")
ROUTE = os.path.join(RECIPES, "tailoring_route.txt")
OUT = os.path.join(RECIPES, "tailoring.json")
PLAN = os.path.join(os.path.dirname(HERE), "professions", "tailoring.json")

# Threads, dyes and bleach: a general goods vendor stocks these without limit.
# Priced at the vendor's asking price rather than off the house, where four
# listings of Rune Thread can make a fifty-copper item look like five silver.
# Cloth, leather, essences and shards are NOT here: those are farmed or
# traded, whatever Blizzard's purchase_price says about them.
VENDOR_REAGENTS = {
    2320: "Coarse Thread",
    2321: "Fine Thread",
    4291: "Silken Thread",
    8343: "Heavy Silken Thread",
    14341: "Rune Thread",
    2324: "Bleach",
    2325: "Black Dye",
    2604: "Red Dye",
    2605: "Green Dye",
    6260: "Blue Dye",
    6261: "Orange Dye",
    4340: "Gray Dye",
    4341: "Yellow Dye",
    4342: "Purple Dye",
}

# What the guide prints for each step, transcribed from the rendered page.
# The build multiplies reagents by crafts and must land on exactly this; a
# name that resolves differently, or a count that is off, stops the build.
GUIDE_MATERIALS = {
    "Bolt of Linen Cloth": {"Linen Cloth": 108},
    "Brown Linen Vest": {"Bolt of Linen Cloth": 2, "Coarse Thread": 2},
    "Linen Belt": {"Bolt of Linen Cloth": 33, "Coarse Thread": 33},
    "Reinforced Linen Cape": {"Bolt of Linen Cloth": 14, "Coarse Thread": 21},
    "Bolt of Woolen Cloth": {"Wool Cloth": 36},
    "Woolen Cape": {"Bolt of Woolen Cloth": 27, "Fine Thread": 27},
    "Bolt of Silk Cloth": {"Silk Cloth": 40},
    "Double-stitched Woolen Shoulders": {"Bolt of Woolen Cloth": 57,
                                         "Fine Thread": 38},
    "Azure Silk Hood": {"Bolt of Silk Cloth": 14, "Blue Dye": 14,
                        "Fine Thread": 7},
    "Lesser Wizard's Robe": {"Bolt of Silk Cloth": 16, "Fine Thread": 16,
                             "Spider's Silk": 16},
    "Formal White Shirt": {"Bolt of Silk Cloth": 3, "Bleach": 2,
                           "Fine Thread": 1},
    "Bolt of Mageweave": {"Mageweave Cloth": 55},
    "Earthen Vest": {"Bolt of Silk Cloth": 33, "Elemental Earth": 11,
                     "Fine Thread": 22},
    "Robe of Power": {"Bolt of Mageweave": 20, "Elemental Earth": 20,
                      "Elemental Water": 20, "Elemental Fire": 20,
                      "Elemental Air": 20, "Silken Thread": 20},
    "Black Mageweave Vest": {"Bolt of Mageweave": 20, "Silken Thread": 30},
    "Orange Mageweave Shirt": {"Bolt of Mageweave": 11, "Orange Dye": 11,
                               "Heavy Silken Thread": 11},
    "Black Mageweave Gloves": {"Bolt of Mageweave": 34,
                               "Heavy Silken Thread": 34},
    "Bolt of Runecloth": {"Runecloth": 55},
    "Runecloth Belt": {"Bolt of Runecloth": 63, "Rune Thread": 21},
    "Runecloth Cloak": {"Bolt of Runecloth": 72, "Ironweb Spider Silk": 18,
                        "Rune Thread": 18},
    "Runecloth Boots": {"Bolt of Runecloth": 48, "Ironweb Spider Silk": 24,
                        "Rugged Leather": 48, "Rune Thread": 12},
    "Runecloth Cuffs": {"Bolt of Runecloth": 125, "Ironweb Spider Silk": 25,
                        "Rune Thread": 25},
    "Wisdom of the Timbermaw": {"Bolt of Runecloth": 64,
                                "Essence of Earth": 24,
                                "Living Essence": 24,
                                "Ironweb Spider Silk": 16},
    "Venomspew Gloves": {"Bolt of Runecloth": 28, "Small Brilliant Shard": 7,
                         "Essence of Air": 21, "Rune Thread": 42},
    "Venomspew Cord": {"Bolt of Runecloth": 54, "Small Brilliant Shard": 9,
                       "Essence of Air": 27, "Rune Thread": 54},
    "Venomspew Footpads": {"Bolt of Runecloth": 20, "Small Brilliant Shard": 4,
                           "Essence of Air": 12, "Rune Thread": 24},
}


# Steps whose output is not worth selling back, with the reason. Bolts are
# the exception that matters: every cloth step feeds the step above it, so
# counting their resale would both sell them and spend them.
KEEP = {
    "Bolt of Linen Cloth": "Spent on the next three steps, not sold.",
    "Bolt of Woolen Cloth": "Spent on the woollen steps above.",
    "Bolt of Silk Cloth": "Spent on the silk steps above.",
    "Bolt of Mageweave": "Spent on the mageweave steps above.",
    "Bolt of Runecloth": "Spent on every runecloth step above.",
}


def read_rows(path):
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#"):
            yield line.split("|")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(os.path.dirname(HERE),
                                                 "forever_ah.sqlite3"))
    args = ap.parse_args()

    names = {}
    if os.path.isfile(args.db):
        conn = sqlite3.connect(args.db)
        for i, n in conn.execute("SELECT item_id, name FROM items "
                                 "WHERE name IS NOT NULL AND name <> ''"):
            names[i] = n

    # A craft names itself in the scrape, so a bolt of cloth that has never
    # been listed can still be named as the reagent of the next recipe up.
    made_names = {int(p[1]): p[2] for p in read_rows(SRC) if p[1]}

    old_notes, old_cut = {}, 0.05
    if os.path.isfile(OUT):
        old = json.load(open(OUT, encoding="utf-8"))
        old_cut = old.get("ah_cut", 0.05)
        for r in old.get("recipes", []):
            if r.get("note"):
                old_notes[r["name"]] = r["note"]

    def resolve(rid):
        return names.get(rid) or VENDOR_REAGENTS.get(rid) or made_names.get(rid)

    recipes, dropped, by_name = [], [], {}
    for parts in read_rows(SRC):
        if len(parts) != 6:
            continue
        spell, made, name, skill, source, reagents = parts
        if not made or not reagents:
            dropped.append((name, "no craft or no reagents"))
            continue

        out, missing, raw = [], [], []
        for chunk in reagents.split(","):
            rid, _, cnt = chunk.partition("x")
            try:
                rid, cnt = int(rid), int(cnt or 1)
            except ValueError:
                continue
            raw.append((rid, cnt))
            nm = resolve(rid)
            if not nm:
                missing.append(rid)
                continue
            entry = [nm, cnt]
            if rid in VENDOR_REAGENTS:
                entry.append("vendor")
            out.append(entry)
        if missing:
            dropped.append((name, f"reagent id(s) {sorted(set(missing))} unknown"))
            continue

        rec = OrderedDict([("name", name)])
        if skill.isdigit():
            rec["skill"] = int(skill)
        rec["reagents"] = out
        rec["learned"] = source or "unknown"
        rec["confidence"] = "sourced"
        if name in old_notes:
            rec["note"] = old_notes[name]
        recipes.append(rec)
        by_name[name] = raw

    recipes.sort(key=lambda r: (-(r.get("skill") or 0), r["name"]))

    # The route, with its materials derived and then checked.
    route, problems = [], []
    for parts in read_rows(ROUTE):
        if len(parts) != 5:
            continue
        lo, hi, name, crafts, learned = parts
        crafts = int(crafts)
        raw = by_name.get(name)
        if raw is None:
            problems.append(f"{name}: not in the recipe list")
            continue
        mats, unknown = OrderedDict(), []
        for rid, cnt in raw:
            nm = resolve(rid)
            if not nm:
                unknown.append(rid)
                continue
            mats[nm] = mats.get(nm, 0) + cnt * crafts
        if unknown:
            problems.append(f"{name}: reagent id(s) {unknown} unknown")
            continue
        want = GUIDE_MATERIALS.get(name)
        if want is None:
            problems.append(f"{name}: no printed totals to check against")
        elif dict(mats) != want:
            problems.append(f"{name}: derived {dict(mats)} but the guide "
                            f"prints {want}")
        step = OrderedDict([
            ("from", int(lo)), ("to", int(hi)), ("recipe", name),
            ("crafts", crafts), ("learned", learned),
            # Named, not keyed by id: the exporter resolves names against
            # Blizzard's table, which is the same contract the other two
            # plans are written to.
            ("reagents", [([resolve(rid), cnt, "vendor"]
                           if rid in VENDOR_REAGENTS
                           else [resolve(rid), cnt]) for rid, cnt in raw]),
            ("confidence", "sourced"),
        ])
        if name in KEEP:
            step["keep"] = KEEP[name]
        route.append(step)

    if problems:
        print("route does not reconcile with the guide:", file=sys.stderr)
        for p in problems:
            print("   " + p, file=sys.stderr)
        return 1

    book = OrderedDict([
        ("_comment",
         "Every tailoring recipe Forever's client carries, built by "
         "tools/build_tailoring.py from recipes/tailoring_forever.txt, with "
         "Wowhead's 1-300 levelling route from recipes/tailoring_route.txt. "
         "Do not edit by hand: edit the lists and rebuild. Reagents are named "
         "here but were read as item ids, so Coarse Thread cannot be priced "
         "as Rune Thread. A third element \"vendor\" marks a reagent a vendor "
         "actually stocks; without it the reagent is priced from the auction "
         "house. Blizzard's purchase_price is NOT evidence of vendor "
         "availability. Route materials are reagents x crafts and were "
         "reconciled against the guide's own printed totals at build time."),
        ("profession", "Tailoring"),
        ("source", OrderedDict([
            ("primary", "Wowhead's Forever spell listing for Tailoring"),
            ("url", "https://www.wowhead.com/forever/spells/professions/tailoring"),
            ("read", "2026-12-26"),
            ("note", "All 423 rows the listing reports, of which the "
                     "proficiency ranks and any recipe whose reagents do not "
                     "resolve against Blizzard's item table are dropped at "
                     "build time."),
        ])),
        ("route_source", OrderedDict([
            ("primary", "Wowhead's Forever tailoring levelling guide"),
            ("url", "https://www.wowhead.com/forever/profession-leveling-guides/tailoring"),
            ("read", "2026-12-26"),
            ("note", "Wowhead's own average craft counts, which assume "
                     "starting from skill 1. The route optimises skill-ups "
                     "per craft, not gold."),
        ])),
        ("ah_cut", old_cut),
        ("recipes", recipes),
    ])

    plan = OrderedDict([
        ("_comment",
         "Tailoring 1-300 for WoW Forever, built by tools/build_tailoring.py "
         "from recipes/tailoring_route.txt and recipes/tailoring_forever.txt. "
         "Do not edit by hand: edit those and rebuild. Reagents are named, "
         "never given as item ids, which is the same contract the other plans "
         "are written to: the exporter resolves names against Blizzard's own "
         "item table, so a wrong id is not something this file can introduce. "
         "A third element \"vendor\" marks a reagent a vendor actually "
         "stocks. Quantities per craft are the client's, and crafts are "
         "Wowhead's averages; their product was reconciled against the "
         "guide's own printed material totals at build time. Steps carrying "
         "\"keep\" make cloth that the steps above them spend, so counting "
         "its resale would sell the same bolts twice."),
        ("profession", "Tailoring"),
        ("source", book["route_source"]),
        ("steps", route),
    ])

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(book, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    os.makedirs(os.path.dirname(PLAN), exist_ok=True)
    with open(PLAN, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, indent=1, ensure_ascii=False)
        fh.write("\n")

    print(f"{len(recipes)} recipes written to {OUT}")
    print(f"{len(route)} route steps written to {PLAN}")
    print("route reconciles with the guide's printed totals at every step")
    if dropped:
        print(f"{len(dropped)} dropped:")
        for n, why in dropped[:12]:
            print(f"   {n}: {why}")
        if len(dropped) > 12:
            print(f"   ... and {len(dropped) - 12} more")
    return 0


if __name__ == "__main__":
    sys.exit(main())
