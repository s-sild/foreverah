#!/usr/bin/env python3
"""Build tracker/disenchant.json out of the toolkit's shared Skin.lua.

The bands, quantities and material ids are the WoW Forever client's own
(ItemDisenchantLoot, by way of DustFlip); the shares beside them were
counted in Forever rather than read out of the client, and the split on
epics was inferred from Wowhead's counts. Those three have different
standing and the file says so, so that a later reader knows which numbers
are worth re-deriving and which are not.

Read rather than retyped, because thirty bands of ids is exactly the sort
of thing that picks up a transcription error nobody notices until an
expected value is wrong.

    python3 tools/build_disenchant.py path/to/Skin.lua [--db forever_ah.sqlite3]
"""

import argparse
import json
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(os.path.dirname(HERE), "disenchant.json")


def lua_block(text, name):
    """The brace-balanced body of `name = { ... }`."""
    m = re.search(re.escape(name) + r"\s*=\s*\{", text)
    if not m:
        raise SystemExit(f"{name} not found")
    i, depth = m.end(), 1
    while depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    return text[m.end():i - 1]


def rows(body):
    """Each top-level { ... } inside a table body, as a list of tokens."""
    out, depth, start = [], 0, None
    for i, ch in enumerate(body):
        if ch == "{":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(body[start:i])
    return out


def tokens(row):
    """Split a row on commas that are not inside a nested brace."""
    out, depth, cur = [], 0, ""
    for ch in row:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def shares(tok, consts):
    """A share triple, named (A75) or written out ({ 0.75, 0.20, 0.05 })."""
    tok = tok.strip()
    if tok in consts:
        return consts[tok]
    if tok.startswith("{"):
        return [float(x) for x in tokens(tok.strip("{} ")) if x]
    raise SystemExit(f"unreadable shares: {tok!r}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("skin")
    ap.add_argument("--db", default=os.path.join(os.path.dirname(HERE),
                                                 "forever_ah.sqlite3"))
    args = ap.parse_args()

    text = open(args.skin, encoding="utf-8").read()

    # Named share triples, so A75 in a row resolves to its numbers.
    consts = {}
    for m in re.finditer(r"local\s+(\w+),\s*(\w+)\s*=\s*(\{[^}]*\}),\s*(\{[^}]*\})",
                         text):
        consts[m.group(1)] = [float(x) for x in tokens(m.group(3).strip("{} "))]
        consts[m.group(2)] = [float(x) for x in tokens(m.group(4).strip("{} "))]

    nexus = int(re.search(r"S\.NEXUS\s*=\s*(\d+)", text).group(1))
    nature = int(re.search(r"S\.DE_NATURE\s*=\s*(\d+)", text).group(1))
    nature_p = float(re.search(r"S\.DE_NATURE_CHANCE\s*=\s*([\d.]+)", text).group(1))
    salvager = float(re.search(r"S\.DE_SALVAGER_BONUS\s*=\s*([\d.]+)", text).group(1))
    min_ilvl = int(re.search(r"S\.DE_MIN_LEVEL\s*=\s*(\d+)", text).group(1))

    def num(tok):
        tok = tok.strip()
        if tok == "S.NEXUS":
            return nexus
        if tok in ("nil", ""):
            return None
        if tok == "true":
            return True
        return int(tok) if tok.isdigit() else float(tok)

    # ---- green ----------------------------------------------------------
    green = []
    for r in rows(lua_block(text, "S.DE_GREEN")):
        t = tokens(r)
        green.append({
            "lo": num(t[0]), "hi": num(t[1]),
            "dust": {"id": num(t[2]), "min": num(t[3]), "max": num(t[4])},
            "essence": {"id": num(t[5]), "min": num(t[6]), "max": num(t[7])},
            "shard": None if num(t[8]) is None else {"id": num(t[8])},
            "armor_shares": shares(t[9], consts),
            "weapon_shares": shares(t[10], consts),
            "weapon_essence": num(t[11]) if len(t) > 11 else None,
        })

    # ---- blue -----------------------------------------------------------
    blue = []
    for r in rows(lua_block(text, "S.DE_BLUE")):
        t = tokens(r)
        v = num(t[2])
        blue.append({"lo": num(t[0]), "hi": num(t[1]),
                     "like_green": v is True,
                     "shard": None if v is True else {"id": v}})

    # ---- epic -----------------------------------------------------------
    epic = []
    for r in rows(lua_block(text, "S.DE_EPIC")):
        t = tokens(r)
        e = {"lo": num(t[0]), "hi": num(t[1]),
             "main": {"id": num(t[2]), "min": num(t[3]), "max": num(t[4])},
             "chance": num(t[5]) if len(t) > 5 else 1.0,
             "alt": None}
        if len(t) > 6:
            e["alt"] = {"id": num(t[6]), "min": num(t[7]), "max": num(t[8])}
        epic.append(e)

    # ---- the two id lists ----------------------------------------------
    def idlist(name):
        m = re.search(r"local\s+" + name + r"\s*=\s*(.*?)\n(?=local|function|--)",
                      text, re.S)
        return "".join(re.findall(r'"([^"]*)"', m.group(1)))

    blocked, nat = idlist("DE_BLOCKED"), idlist("DE_NATURE")

    def count(spec):
        n = 0
        for a, b in re.findall(r"(\d+)-?(\d*),", spec):
            n += (int(b) - int(a) + 1) if b else 1
        return n

    # ---- names, so the file reads ---------------------------------------
    names = {}
    if os.path.isfile(args.db):
        conn = sqlite3.connect(args.db)
        for i, n in conn.execute("SELECT item_id, name FROM items "
                                 "WHERE name IS NOT NULL"):
            names[i] = n
    missing = []

    def name(entry):
        if not entry:
            return entry
        n = names.get(entry["id"])
        if n:
            entry["name"] = n
        else:
            missing.append(entry["id"])
        return entry

    for b in green:
        name(b["dust"]); name(b["essence"]); name(b["shard"])
        if b["weapon_essence"]:
            b["weapon_essence"] = name({"id": b["weapon_essence"]})
    for b in blue:
        name(b["shard"])
    for b in epic:
        name(b["main"]); name(b["alt"])

    out = {
        "_": [
            "What an item disenchants into on this server. Built by",
            "tools/build_disenchant.py out of the toolkit's shared Skin.lua,",
            "never edited by hand.",
            "",
            "Three kinds of number, and they are not equally solid:",
            "  bands, quantities and material ids come from the client's own",
            "    ItemDisenchantLoot, so they are as good as the game;",
            "  the shares were counted over 3,954 greens in Forever, so they",
            "    carry a sampling error of a few points per band;",
            "  the split on epics was inferred from Wowhead's Forever counts,",
            "    and is the softest number here. It decides whether a crafted",
            "    epic is worth breaking, so it is the one to re-derive first",
            "    if a row ever looks wrong.",
            "",
            "Keyed on ITEM level. Guides key on required level instead, which",
            "runs about five lower, because the game mostly hides item level",
            "outside the auction house. Same table, shifted.",
            "",
            "Quantities are the midpoint of the range. That is right rather",
            "than lazy: Wowhead's stack percentages are shares of all",
            "disenchants, not of the ones that gave that material, and",
            "dividing them through lands on the midpoint.",
        ],
        "keyed_on": "item_level",
        "min_ilvl": min_ilvl,
        "source": {
            "via": "gulliby-development/gulli-toolkit, Gulli-Fishing/Skin.lua",
            "from": "DustFlip (koenma-studio/DustFlip), MIT",
            "client_table": "ItemDisenchantLoot",
            "shares_counted_over": 3954,
        },
        "salvager": {
            "bonus": salvager,
            "note": "The Arcane Salvager's buff adds at most one unit of dust "
                    "or essence, half a unit on average. Shards are unaffected. "
                    "Off by default: it is a buff, not the base rate.",
        },
        "nature": {"id": nature, "name": names.get(nature),
                   "chance": nature_p, "ids": nat,
                   "note": "Hyjal Summit and Barrow Deeps epics give this too."},
        "blocked": blocked,
        "exclude_subclass": {"Weapon": ["Fishing Pole"], "Armor": ["Cosmetic"]},
        "exclude_slot": ["NON_EQUIP", "SHIRT", "TABARD", "BAG", "AMMO"],
        "green": green,
        "blue": blue,
        "epic": epic,
    }

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    print(f"green bands {len(green)}, blue {len(blue)}, epic {len(epic)}")
    print(f"blocked ids {count(blocked):,}, nature ids {count(nat):,}")
    if missing:
        print(f"no name for {len(set(missing))} material id(s): "
              f"{sorted(set(missing))}", file=sys.stderr)
    print(f"-> {OUT}")


if __name__ == "__main__":
    main()
