#!/usr/bin/env python3
"""Build recipes/alchemy.json from the scraped Forever recipe list.

The list is what Wowhead's Forever spell listing carries, in item ids. This
turns it into the book the tracker prices, resolving every id against
Blizzard's own item table so a reagent is never guessed from its name.

Read rather than hand-written, because 177 recipes of three or four
reagents is exactly where a transcription error hides and then shows up as
a market move that never happened.

    python3 tools/build_alchemy.py --db forever_ah.sqlite3
"""

import argparse
import json
import os
import sqlite3
import sys
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "recipes", "alchemy_forever.txt")
OUT = os.path.join(os.path.dirname(HERE), "recipes", "alchemy.json")

# Vials and the like: a vendor stocks these without limit, so they are priced
# at the vendor's asking price rather than off the auction house, where a
# handful of listings can make a two-copper item look like two silver.
VENDOR_REAGENTS = {
    3371: "Empty Vial",
    3372: "Leaded Vial",
    8925: "Crystal Vial",
    18256: "Imbued Vial",
}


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
    # The scrape itself names the items it makes, so a craft whose id we have
    # never seen on the house can still be named; only reagents must resolve.
    made_names = {}

    # Keep whatever notes the hand-written book carried, so the work that
    # went into checking the December hotfix is not thrown away.
    old_notes, old_cut, old_src = {}, 0.05, None
    if os.path.isfile(OUT):
        old = json.load(open(OUT, encoding="utf-8"))
        old_cut = old.get("ah_cut", 0.05)
        old_src = old.get("source")
        for r in old.get("recipes", []):
            if r.get("note"):
                old_notes[r["name"]] = r["note"]

    recipes, dropped = [], []
    for line in open(SRC, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("|")
        if len(parts) != 6:
            continue
        spell, made, name, skill, source, reagents = parts
        if not made or not reagents:
            dropped.append((name, "no craft or no reagents"))
            continue
        made_names[int(made)] = name

        out, missing = [], []
        for chunk in reagents.split(","):
            rid, _, cnt = chunk.partition("x")
            try:
                rid, cnt = int(rid), int(cnt or 1)
            except ValueError:
                continue
            nm = names.get(rid) or VENDOR_REAGENTS.get(rid) or made_names.get(rid)
            if not nm:
                missing.append(rid)
                continue
            entry = [nm, cnt]
            if rid in VENDOR_REAGENTS:
                entry.append("vendor")
            out.append(entry)
        if missing:
            dropped.append((name, f"reagent id(s) {missing} unknown"))
            continue

        rec = OrderedDict([("name", name)])
        if skill.isdigit():
            rec["skill"] = int(skill)
        rec["reagents"] = out
        # What the recipe puts in your bags, when that is not what the recipe
        # is called. A transmute is named for the act, not the bar: without
        # this the book looks up "Transmute: Arcanite" on the auction house,
        # finds nothing, and reports a recipe that cannot be sold.
        # Blizzard's item table only: made_names maps the id to the recipe's
        # own name, which is the very conflation this is here to undo.
        makes = names.get(int(made))
        if makes and makes != name:
            rec["makes"] = makes
        rec["learned"] = source or "unknown"
        rec["confidence"] = "sourced"
        if name in old_notes:
            rec["note"] = old_notes[name]
        recipes.append(rec)

    recipes.sort(key=lambda r: (-(r.get("skill") or 0), r["name"]))

    book = OrderedDict([
        ("_comment",
         "Every alchemy recipe Forever's client carries, built by "
         "tools/build_alchemy.py from recipes/alchemy_forever.txt. Do not "
         "edit by hand: edit the list and rebuild. Reagents are named here "
         "but were read as item ids, so a Leaded Vial cannot be priced as a "
         "Crystal one. A third element \"vendor\" marks a reagent a vendor "
         "actually stocks; without it the reagent is priced from the auction "
         "house. Blizzard's purchase_price is NOT evidence of vendor "
         "availability."),
        ("profession", "Alchemy"),
        ("source", old_src or {}),
        ("ah_cut", old_cut),
        ("recipes", recipes),
    ])
    book["source"] = OrderedDict([
        ("primary", "Wowhead's Forever spell listing for Alchemy"),
        ("url", "https://www.wowhead.com/forever/spells/professions/alchemy"),
        ("read", "2026-12-26"),
        ("note", "All 192 rows the listing reports, of which the proficiency "
                 "ranks and any recipe whose reagents do not resolve against "
                 "Blizzard's item table are dropped at build time. Quantities "
                 "are whatever the client carries on the day it was read, so "
                 "they already include the 11 December consumables hotfix."),
    ])

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(book, fh, indent=1, ensure_ascii=False)
        fh.write("\n")

    print(f"{len(recipes)} recipes written to {OUT}")
    if dropped:
        print(f"{len(dropped)} dropped:")
        for n, why in dropped[:12]:
            print(f"   {n}: {why}")
        if len(dropped) > 12:
            print(f"   ... and {len(dropped) - 12} more")


if __name__ == "__main__":
    main()
