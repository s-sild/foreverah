#!/usr/bin/env python3
"""Tests for forever_ah's reduction and storage. No network required."""

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import forever_ah as fa

checks = 0
failures = []


def check(label, got, want):
    global checks
    checks += 1
    if got != want:
        failures.append(f"{label}: got {got!r}, want {want!r}")


# ------------------------------------------------------------------------------
# market_price
# ------------------------------------------------------------------------------

check("market of nothing", fa.market_price([]), None)
check("market ignores zero price", fa.market_price([(0, 10)]), None)
check("market single listing", fa.market_price([(100, 10)]), 100)

# 1000 units at 100c, 1000 at 200c. Cheapest 15% = 300 units, all at 100c.
check("market takes cheapest slice",
      fa.market_price([(200, 1000), (100, 1000)]), 100)

# 100 units at 100c, 900 at 200c. 15% of 1000 = 150 units: 100@100 + 50@200.
# (100*100 + 50*200) / 150 = 20000/150 = 133
check("market weights across the boundary",
      fa.market_price([(100, 100), (200, 900)]), 133)

# A single cheap unit cannot drag the market price down to itself.
units = [(1, 1)] + [(1000, 999)]
mp = fa.market_price(units)
check("one baited unit barely moves market", mp > 900, True)
check("but min is still the bait", min(p for p, _ in units), 1)

# Weighting is by units, not listings: one 400-stack outweighs four singles.
check("weights by units not listings",
      fa.market_price([(100, 1), (100, 1), (100, 1), (100, 1), (50, 400)]), 50)


# ------------------------------------------------------------------------------
# reduce_auctions — item auctions carry a whole-lot buyout
# ------------------------------------------------------------------------------

item_payload = {
    "auctions": [
        {"id": 1, "item": {"id": 13444}, "buyout": 40000, "quantity": 1},
        {"id": 2, "item": {"id": 13444}, "buyout": 36000, "quantity": 1},
        # A 5-stack for 2g: 40s per unit, the cheapest per-unit price here.
        {"id": 3, "item": {"id": 13444}, "buyout": 200000, "quantity": 5},
        # Bid-only: counts as a listing but has no comparable unit price.
        {"id": 4, "item": {"id": 13444}, "bid": 1000, "quantity": 1},
        {"id": 5, "item": {"id": 13446}, "buyout": 5000, "quantity": 1},
        # Malformed rows must not crash or count.
        {"id": 6, "item": {}, "buyout": 999, "quantity": 1},
        {"id": 7, "buyout": 999, "quantity": 1},
    ]
}

red = fa.reduce_auctions(item_payload)
check("two items reduced", sorted(red.keys()), [13444, 13446])
check("bid-only counted as listing", red[13444]["listings"], 4)
check("quantity summed incl bid-only", red[13444]["quantity"], 8)
check("bid-only excluded from pricing", len(red[13444]["units"]), 3)
check("per-unit price from stack", (40000, 1) in red[13444]["units"], True)
check("stack divided to per-unit", (40000, 5) in red[13444]["units"], True)

final = {r["item_id"]: r for r in fa.finalise(red)}
check("min unit price is the stack", final[13444]["min_unit_price"], 36000)
check("listings carried through", final[13444]["listings"], 4)
check("second item priced", final[13446]["min_unit_price"], 5000)


# ------------------------------------------------------------------------------
# reduce_commodities — already per-unit
# ------------------------------------------------------------------------------

comm_payload = {
    "auctions": [
        {"id": 10, "item": {"id": 13463}, "unit_price": 4288, "quantity": 20},
        {"id": 11, "item": {"id": 13463}, "unit_price": 4300, "quantity": 200},
        {"id": 12, "item": {"id": 8831}, "unit_price": 1588, "quantity": 400},
        {"id": 13, "item": {"id": 8831}, "unit_price": 0, "quantity": 5},
    ]
}

comm = fa.reduce_commodities(comm_payload)
check("commodity items", sorted(comm.keys()), [8831, 13463])
check("commodity unit price kept as-is", (4288, 20) in comm[13463]["units"], True)
check("zero-price commodity dropped", comm[8831]["listings"], 1)
check("commodity quantity", comm[13463]["quantity"], 220)

cfinal = {r["item_id"]: r for r in fa.finalise(comm)}
check("commodity min", cfinal[13463]["min_unit_price"], 4288)


# ------------------------------------------------------------------------------
# merge
# ------------------------------------------------------------------------------

merged = fa.merge(red, comm)
check("merge keeps all items", sorted(merged.keys()), [8831, 13444, 13446, 13463])
overlap = fa.merge({1: {"units": [(10, 1)], "listings": 1, "quantity": 1}},
                   {1: {"units": [(5, 2)], "listings": 1, "quantity": 2}})
check("merge combines same item listings", overlap[1]["listings"], 2)
check("merge combines same item quantity", overlap[1]["quantity"], 3)
check("merge combines same item units", sorted(overlap[1]["units"]), [(5, 2), (10, 1)])



# ------------------------------------------------------------------------------
# ladder — order book depth
# ------------------------------------------------------------------------------

check("ladder of nothing", fa.ladder([], 5), [])

# Three price points, all fit within the level budget.
lad = fa.ladder([(100, 10), (200, 5), (150, 20)], 5)
check("ladder sorted ascending", [p for p, _, _ in lad], [100, 150, 200])
check("ladder quantities", [q for _, q, _ in lad], [10, 20, 5])
check("ladder cumulative", [c for _, _, c in lad], [10, 30, 35])

# Same price from several listings must collapse into one level.
lad = fa.ladder([(100, 10), (100, 5), (100, 1)], 5)
check("ladder merges equal prices", len(lad), 1)
check("ladder merged quantity", lad[0][1], 16)

# Past the level budget, the remainder folds into a final row so the
# cumulative total still reconciles with the item's quantity.
units = [(i * 100, 2) for i in range(1, 11)]
lad = fa.ladder(units, 3)
check("ladder respects level budget", len(lad), 4)
check("ladder tail reconciles", lad[-1][2], 20)
check("ladder tail quantity", lad[-1][1], 14)
check("ladder tail priced at first excluded level", lad[-1][0], 400)

check("ladder drops zero price", fa.ladder([(0, 5), (100, 2)], 5),
      [(100, 2, 2)])


# ------------------------------------------------------------------------------
# median_price — weighted by units, not listings
# ------------------------------------------------------------------------------

check("median of nothing", fa.median_price([]), None)
check("median single", fa.median_price([(100, 1)]), 100)
# 900 units at 100c, 100 at 500c: the median unit is a 100c one.
check("median weighted by units",
      fa.median_price([(100, 900), (500, 100)]), 100)
# Inverted: 100 units at 100c, 900 at 500c.
check("median follows the volume",
      fa.median_price([(100, 100), (500, 900)]), 500)
# Median differs from market: market takes the cheap tail, median the middle.
units = [(10, 100), (100, 100), (1000, 100)]
check("median is the middle level", fa.median_price(units), 100)
check("market is below median", fa.market_price(units) < fa.median_price(units), True)


# ------------------------------------------------------------------------------
# time_left and bid-only tracking
# ------------------------------------------------------------------------------

tl_payload = {"auctions": [
    {"id": 1, "item": {"id": 7068}, "buyout": 7800, "quantity": 1, "time_left": "SHORT"},
    {"id": 2, "item": {"id": 7068}, "buyout": 7900, "quantity": 1, "time_left": "SHORT"},
    {"id": 3, "item": {"id": 7068}, "buyout": 8000, "quantity": 1, "time_left": "VERY_LONG"},
    {"id": 4, "item": {"id": 7068}, "bid": 100, "quantity": 1, "time_left": "LONG"},
    {"id": 5, "item": {"id": 7068}, "buyout": 8100, "quantity": 1, "time_left": "NONSENSE"},
]}
r = fa.reduce_auctions(tl_payload)[7068]
check("time_left short counted", r["time_left"]["SHORT"], 2)
check("time_left very long counted", r["time_left"]["VERY_LONG"], 1)
check("time_left long counted", r["time_left"]["LONG"], 1)
check("unknown time_left ignored", sum(r["time_left"].values()), 4)
check("bid-only tracked", r["bid_only"], 1)
check("bid-only excluded from pricing", len(r["units"]), 4)

fin = fa.finalise({7068: r})[0]
check("finalise carries tl_short", fin["tl_short"], 2)
check("finalise carries bid_only", fin["bid_only"], 1)
check("finalise builds depth", len(fin["depth"]), 4)


# ------------------------------------------------------------------------------
# empty house — `auctions` is absent on houses 112, 115, 118
# ------------------------------------------------------------------------------

check("missing auctions key", fa.reduce_auctions({}), {})
check("null auctions key", fa.reduce_auctions({"auctions": None}), {})
check("empty commodities", fa.reduce_commodities({"auctions": None}), {})


# ------------------------------------------------------------------------------
# auction id capture is opt-in
# ------------------------------------------------------------------------------

check("ids off by default",
      fa.reduce_auctions(tl_payload)[7068]["auction_ids"], [])
check("ids captured when asked",
      sorted(fa.reduce_auctions(tl_payload, keep_ids=True)[7068]["auction_ids"]),
      [1, 2, 3, 4, 5])


# ------------------------------------------------------------------------------
# parse_money
# ------------------------------------------------------------------------------

check("parse gold silver", fa.parse_money("1g33s"), 13300)
check("parse silver copper", fa.parse_money("42s88c"), 4288)
check("parse gold only", fa.parse_money("150g"), 1500000)
check("parse bare copper", fa.parse_money("4288"), 4288)
check("parse with comma", fa.parse_money("1,234g"), 12340000)
check("parse uppercase", fa.parse_money("1G33S"), 13300)
try:
    fa.parse_money("abc")
    failures.append("parse_money accepted 'abc'")
except ValueError:
    pass
checks += 1

# ------------------------------------------------------------------------------
# money formatting
# ------------------------------------------------------------------------------

check("money none", fa.money(None), "-")
check("money copper", fa.money(77), "77c")
check("money silver", fa.money(377), "3s 77c")
check("money gold", fa.money(13300), "1g 33s")
check("money big gold", fa.money(12345678), "1,234g 56s")
check("money zero", fa.money(0), "0c")
# divmod borrows on negatives, so -41005 must not render as "-5g 89s"
check("money negative gold", fa.money(-41005), "-4g 10s")
check("money negative silver", fa.money(-3000), "-30s 00c")
check("money negative copper", fa.money(-77), "-77c")


# ------------------------------------------------------------------------------
# pct
# ------------------------------------------------------------------------------

check("pct none old", fa.pct(100, None), None)
check("pct zero old", fa.pct(100, 0), None)
check("pct none new", fa.pct(None, 100), None)
check("pct up", round(fa.pct(150, 100), 1), 50.0)
check("pct down", round(fa.pct(80, 100), 1), -20.0)


# ------------------------------------------------------------------------------
# storage round trip
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    db_path = os.path.join(tmp, "t.sqlite3")
    conn = fa.open_db(db_path)

    rows = fa.finalise(fa.merge(red, comm))
    snap = fa.store_snapshot(conn, 113, "eu", rows, "Wed, 03 Dec 2026 10:00:00 GMT")
    check("snapshot id assigned", snap, 1)

    stored = conn.execute("SELECT COUNT(*) n FROM prices").fetchone()["n"]
    check("all rows stored", stored, len(rows))

    got = conn.execute(
        "SELECT * FROM prices WHERE snapshot_id = ? AND item_id = 13463",
        (snap,)).fetchone()
    check("round trip min price", got["min_unit_price"], 4288)
    check("round trip quantity", got["quantity"], 220)
    check("round trip median", got["median_price"], 4300)

    # depth survived the round trip
    d = conn.execute(
        "SELECT * FROM depth WHERE snapshot_id = ? AND item_id = 13463 "
        "ORDER BY level", (snap,)).fetchall()
    check("depth rows stored", len(d), 2)
    check("depth level 0 is cheapest", d[0]["unit_price"], 4288)
    check("depth cumulative runs up", d[-1]["cum_quantity"], 220)
    check("depth reconciles with quantity", d[-1]["cum_quantity"], got["quantity"])

    # the cheapest-under-X query the depth table exists to answer
    under = conn.execute(
        "SELECT MAX(cum_quantity) c FROM depth WHERE snapshot_id = ? "
        "AND item_id = 13463 AND unit_price <= 4288", (snap,)).fetchone()
    check("units under a price", under["c"], 20)

    # auction ids are opt-in
    n_ids = conn.execute("SELECT COUNT(*) n FROM auction_ids").fetchone()["n"]
    check("no auction ids by default", n_ids, 0)

    id_rows = fa.finalise(fa.reduce_auctions(item_payload, keep_ids=True))
    snap_ids = fa.store_snapshot(conn, 113, "eu", id_rows, None)
    n_ids = conn.execute("SELECT COUNT(*) n FROM auction_ids").fetchone()["n"]
    check("auction ids stored when captured", n_ids, 5)

    # Same item, two snapshots: history accumulates rather than overwrites.
    fa.store_snapshot(conn, 113, "eu", rows, "Wed, 03 Dec 2026 11:00:00 GMT")
    hist = conn.execute(
        "SELECT COUNT(*) n FROM prices WHERE item_id = 13463").fetchone()["n"]
    check("history accumulates", hist, 2)

    # auction-id tail pruning keeps only the most recent snapshots
    fa.prune_auction_ids(conn, keep_snapshots=1)
    kept = conn.execute(
        "SELECT COUNT(DISTINCT snapshot_id) n FROM auction_ids").fetchone()["n"]
    check("auction id tail trimmed", kept, 1)
    fa.prune_auction_ids(conn, keep_snapshots=5)
    check("pruning an empty tail is safe", True, True)

    # meta
    fa.meta_set(conn, "last_modified:113", "Wed, 03 Dec 2026 11:00:00 GMT")
    conn.commit()
    check("meta round trip", fa.meta_get(conn, "last_modified:113"),
          "Wed, 03 Dec 2026 11:00:00 GMT")
    check("meta default", fa.meta_get(conn, "nope", "fallback"), "fallback")

    fa.meta_set(conn, "last_modified:113", "later")
    conn.commit()
    n = conn.execute("SELECT COUNT(*) n FROM meta").fetchone()["n"]
    check("meta upserts in place", n, 1)

    # watchlist + names, so the display commands have something to label
    conn.execute("INSERT INTO watch(item_id) VALUES(13463)")
    conn.execute("INSERT INTO items(item_id, name) VALUES(13463, 'Dreamfoil')")
    conn.commit()
    check("watch stored", conn.execute(
        "SELECT COUNT(*) n FROM watch").fetchone()["n"], 1)

    # display commands must run without raising on a populated db
    class A:
        db = db_path
        item = None

    class D:
        db = db_path
        item = 13463
        under = "50s"

    for fn, arg, label in ((fa.cmd_report, A(), "report"),
                           (fa.cmd_status, A(), "status"),
                           (fa.cmd_depth, D(), "depth")):
        try:
            fn(arg)
            checks += 1
        except SystemExit:
            checks += 1
        except Exception as exc:
            failures.append(f"{label} raised: {exc}")

    # prune must clear prices, depth and auction ids, not just prices
    conn.execute("UPDATE snapshots SET taken_at = 0")
    conn.commit()
    fa.prune(conn, keep_days=1)
    for table in ("prices", "depth", "auction_ids", "snapshots"):
        left = conn.execute(f"SELECT COUNT(*) n FROM {table}").fetchone()["n"]
        check(f"prune cleared {table}", left, 0)

    conn.close()

# ------------------------------------------------------------------------------
# recipes and craft margins
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    db2 = os.path.join(tmp, "m.sqlite3")
    conn = fa.open_db(db2)

    rid = fa.add_recipe(conn, "Test Brew", 999, 1, "Alchemy", 280,
                        [(100, 2, None), (101, 1, None), (102, 1, 30000)])
    conn.commit()
    check("recipe stored", conn.execute(
        "SELECT COUNT(*) n FROM recipes").fetchone()["n"], 1)
    check("reagents stored", conn.execute(
        "SELECT COUNT(*) n FROM recipe_reagents").fetchone()["n"], 3)

    # re-adding the same name replaces its reagents rather than duplicating
    fa.add_recipe(conn, "Test Brew", 999, 1, "Alchemy", 280,
                  [(100, 5, None), (102, 1, 30000)])
    conn.commit()
    check("recipe upserts by name", conn.execute(
        "SELECT COUNT(*) n FROM recipes").fetchone()["n"], 1)
    check("reagents replaced not appended", conn.execute(
        "SELECT COUNT(*) n FROM recipe_reagents").fetchone()["n"], 2)
    check("reagent quantity updated", conn.execute(
        "SELECT quantity FROM recipe_reagents WHERE item_id = 100").fetchone()["quantity"], 5)

    def snap_with(prices):
        rows = [{"item_id": i, "min_unit_price": p, "market_price": p,
                 "median_price": p, "quantity": 100, "listings": 5, "bid_only": 0,
                 "tl_short": 0, "tl_medium": 0, "tl_long": 0, "tl_very_long": 0,
                 "depth": [(p, 100, 100)], "auction_ids": []}
                for i, p in prices.items()]
        return fa.store_snapshot(conn, 113, "eu", rows, None)

    # product 999 sells 5g; reagents 5x100 @ 20s + vendor 3g = 1g + 3g = 4g
    snap_with({999: 50000, 100: 2000, 101: 999})
    snap = fa.latest_snapshot(conn)
    m = {r["name"]: r for r in fa.craft_margins(conn, snap)}["Test Brew"]
    check("margin cost includes vendor reagent", m["cost"], 5 * 2000 + 30000)
    check("margin revenue", m["revenue"], 50000)
    check("margin is revenue minus cost", m["margin"], 50000 - 40000)
    check("margin pct", round(m["margin_pct"]), 25)
    check("nothing missing", m["missing"], [])
    # No static record for 102 yet, so the seeded cost stands and says so.
    check("vendor source flagged", [g["source"] for g in m["reagents"]
                                    if g["item_id"] == 102],
          ["vendor, unverified"])

    # an unpriced reagent makes the margin unknowable rather than wrong
    fa.add_recipe(conn, "Test Brew", 999, 1, "Alchemy", 280,
                  [(100, 5, None), (555, 1, None), (102, 1, 30000)])
    conn.commit()
    m = {r["name"]: r for r in fa.craft_margins(conn, snap)}["Test Brew"]
    check("unpriced reagent blocks margin", m["margin"], None)
    check("unpriced reagent named", len(m["missing"]), 1)

    # the seed set loads and every reagent resolves to a recipe row
    for name, pid, qty, prof, skill, rg in fa.SEED_RECIPES:
        fa.add_recipe(conn, name, pid, qty, prof, skill, rg)
    conn.commit()
    check("seed recipes load", conn.execute(
        "SELECT COUNT(*) n FROM recipes").fetchone()["n"], len(fa.SEED_RECIPES) + 1)
    orphans = conn.execute(
        "SELECT COUNT(*) n FROM recipe_reagents g LEFT JOIN recipes r "
        "ON r.id = g.recipe_id WHERE r.id IS NULL").fetchone()["n"]
    check("no orphan reagents", orphans, 0)

    # movers filters out thin items. The earlier snapshot has to actually be
    # older than the window, or there is nothing to compare against.
    conn.execute("UPDATE snapshots SET taken_at = taken_at - 172800")
    conn.commit()
    snap_with({999: 60000, 100: 2000})
    snap2 = fa.latest_snapshot(conn)
    mv = fa.movers(conn, snap2, window=86400, min_quantity=1000, limit=10)
    check("volume filter excludes thin items", mv["risers"], [])
    mv = fa.movers(conn, snap2, window=86400, min_quantity=1, limit=10)
    check("mover found without the filter",
          any(r["item_id"] == 999 for r in mv["risers"]), True)

    # history and depth read back
    check("history returns points", len(fa.history(conn, 999, 30)) >= 2, True)
    check("depth rows returned", len(fa.depth_rows(conn, snap2, 999)), 1)

    # the API layer answers without a live server
    api = fa.build_api(db2)
    check("api routes present", sorted(api.keys()), [
        "/api/item", "/api/margins", "/api/movers", "/api/search",
        "/api/summary", "/api/watch"])
    summary = api["/api/summary"]({})
    check("api summary ready", summary["ready"], True)
    check("api summary has snapshot", summary["snapshot"]["house_id"], 113)
    api["/api/watch"]({"id": ["999"], "action": ["add"]})
    check("api watch adds", len(api["/api/summary"]({})["items"]), 1)
    api["/api/watch"]({"id": ["999"], "action": ["remove"]})
    check("api watch removes", len(api["/api/summary"]({})["items"]), 0)
    detail = api["/api/item"]({"id": ["999"], "days": ["30"]})
    check("api item detail", detail["item"]["item_id"], 999)
    check("api item history", len(detail["history"]) >= 2, True)
    check("api margins rows", len(api["/api/margins"]({})["rows"]) > 0, True)

    conn.close()

# an empty database must not crash the API
with tempfile.TemporaryDirectory() as tmp:
    api = fa.build_api(os.path.join(tmp, "empty.sqlite3"))
    check("empty db summary not ready", api["/api/summary"]({})["ready"], False)
    check("empty db movers empty", api["/api/movers"]({})["fallers"], [])
    check("empty db margins empty", api["/api/margins"]({})["rows"], [])
    check("empty db search empty", api["/api/search"]({"q": ["ab"]})["results"], [])


# ------------------------------------------------------------------------------
# a database holding two houses must not compare across them
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "two.sqlite3"))

    def snap_for(house, price, when):
        rows = [{"item_id": 13463, "min_unit_price": price, "market_price": price,
                 "median_price": price, "quantity": 500, "listings": 10,
                 "bid_only": 0, "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                 "tl_very_long": 0, "depth": [(price, 500, 500)], "auction_ids": []}]
        sid = fa.store_snapshot(conn, house, "eu", rows, None)
        conn.execute("UPDATE snapshots SET taken_at = ? WHERE id = ?", (when, sid))
        conn.commit()
        return sid

    now = int(time.time())
    # House 110 two days ago at 1g, house 111 yesterday at 5g, house 110 now at 1g.
    # A house-blind lookup would see 5g as "yesterday" and report -80%.
    snap_for(110, 10000, now - 2 * 86400)
    snap_for(111, 50000, now - 86400)
    snap_for(110, 10000, now)

    snap = fa.latest_snapshot(conn, 110)
    check("latest for a house picks that house", snap["house_id"], 110)

    rows = fa.item_rows(conn, snap, [13463])
    check("24h change ignores the other house", rows[0]["change_24h"], 0.0)

    back = fa.price_at(conn, 13463, now - 3600, 110)
    check("price_at scoped to house", back["min_unit_price"], 10000)
    back_other = fa.price_at(conn, 13463, now - 3600, 111)
    check("price_at sees the other house only when asked",
          back_other["min_unit_price"], 50000)

    h110 = fa.history(conn, 13463, 30, 110)
    check("history scoped to house", len(h110), 2)
    check("history excludes the other house's price",
          [p["min"] for p in h110], [10000, 10000])
    check("unscoped history still returns everything",
          len(fa.history(conn, 13463, 30)), 3)

    # the export must describe one house, not a blend
    out = os.path.join(tmp, "site")
    summary = fa.export_site(conn, out, history_days=30)
    import json as _json
    meta = _json.load(open(os.path.join(out, "meta.json")))
    check("export reports the newest house", meta["house_id"], 110)
    item = _json.load(open(os.path.join(out, "items", "13463.json")))
    check("exported history is single-house", len(item["history"]), 2)
    check("export wrote something", summary["items"], 1)
    check("an item with no stored tooltip exports none",
          "tooltip" in item, False)

    # ... and with one stored, the parsed lines reach the file the page reads
    conn.execute("INSERT INTO items(item_id, preview, preview_checked_at) "
                 "VALUES(?, ?, ?) ON CONFLICT(item_id) DO UPDATE SET "
                 "preview = excluded.preview",
                 (13463, _json.dumps({"item_class": {"name": "Trade Goods"},
                                      "item_subclass": {"name": "Herb"},
                                      "crafting_reagent": True}), 1))
    conn.commit()
    fa.export_site(conn, out, history_days=30)
    item = _json.load(open(os.path.join(out, "items", "13463.json")))
    check("a stored tooltip reaches the exported item",
          item["tooltip"]["kind"], "Trade Goods \u00b7 Herb")
    check("and keeps the reagent flag", item["tooltip"]["reagent"], True)

    conn.close()


# ------------------------------------------------------------------------------
# history is kept for the biggest markets, measured in gold not units
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "rank.sqlite3"))

    # A cheap stackable with many units against a dear item with few. Ranking
    # by unit count keeps the food and drops the orb; by value, the reverse.
    cheap_id, dear_id = 7001, 12811
    rows = []
    for iid, price, qty in ((cheap_id, 50, 5000), (dear_id, 69900, 449)):
        rows.append({"item_id": iid, "min_unit_price": price,
                     "market_price": price, "median_price": price,
                     "quantity": qty, "listings": 10, "bid_only": 0,
                     "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                     "tl_very_long": 0, "depth": [(price, qty, qty)],
                     "auction_ids": []})
    fa.store_snapshot(conn, 110, "eu", rows, None)
    conn.executemany("INSERT INTO items(item_id, name) VALUES(?, ?)",
                     [(cheap_id, "Bat Hachee"), (dear_id, "Righteous Orb")])
    conn.commit()

    check("cheap item has more units", 5000 > 449, True)
    check("dear item carries more gold", 449 * 69900 > 5000 * 50, True)

    saved = fa.HISTORY_ITEM_CAP
    try:
        fa.HISTORY_ITEM_CAP = 1          # only the single biggest market
        out = os.path.join(tmp, "site")
        fa.export_site(conn, out, history_days=30)
        written = sorted(os.listdir(os.path.join(out, "items")))
        check("the valuable item is tracked", "12811.json" in written, True)
        # Every item on the board gets a file now; what differs is the
        # resolution, so the question is which one is collapsed to a close
        # a day rather than which one exists.
        check("the thinner one gets a file too", "7001.json" in written, True)
        _fine = _json.load(open(os.path.join(out, "items", "12811.json")))
        _coarse = _json.load(open(os.path.join(out, "items", "7001.json")))
        check("the tracked item keeps every point",
              _fine.get("coarse"), None)
        check("and the other is marked coarse", _coarse.get("coarse"), True)
    finally:
        fa.HISTORY_ITEM_CAP = saved

    # latest.json still carries every item, ranked by value
    import json as _json
    first = _json.load(open(os.path.join(out, "latest.json")))["items"][0]
    check("latest is ordered by value listed", first["i"], dear_id)
    check("latest still holds both", len(_json.load(
        open(os.path.join(out, "latest.json")))["items"]), 2)

    conn.close()


# ------------------------------------------------------------------------------
# downsampling older history
# ------------------------------------------------------------------------------

now = int(time.time())
pts = [{"t": now - h * 3600, "min": h} for h in range(24 * 30)][::-1]
check("fixture spans 30 days hourly", len(pts), 720)

ds = fa.downsample(pts, full_days=7, now=now)
recent = [p for p in ds if p["t"] >= now - 7 * 86400]
older = [p for p in ds if p["t"] < now - 7 * 86400]
check("recent week kept hourly", len(recent), 7 * 24 + 1)
check("older days thinned to one each", len(older) <= 24, True)
check("downsample shrinks the series", len(ds) < len(pts), True)
check("still ordered by time", [p["t"] for p in ds], sorted(p["t"] for p in ds))
check("no duplicate timestamps", len(ds), len({p["t"] for p in ds}))
check("newest point survives", ds[-1]["t"], pts[-1]["t"])

# A day keeps its last point, not its first. The two points are anchored to
# midday rather than to the hour the suite happens to run: an hour either
# side of now crosses into the next UTC day whenever the clock is within an
# hour of midnight, and the pair then lands in two buckets and tests nothing
# it means to.
day = (now - 20 * 86400) // 86400 * 86400 + 43200
two = [{"t": day, "min": 1}, {"t": day + 3600, "min": 2}]
check("later point wins the day",
      fa.downsample(two, full_days=7, now=now)[0]["min"], 2)
check("downsample of nothing", fa.downsample([], now=now), [])
check("everything inside the window is untouched",
      len(fa.downsample(pts, full_days=60, now=now)), len(pts))


# ------------------------------------------------------------------------------
# the shared watchlist drives which items get a history file
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "watched.sqlite3"))

    # a thin item nobody would track by value, plus a fat one that always is
    thin_id, fat_id = 1288, 13463
    rows = []
    for iid, price, qty in ((thin_id, 150, 1091), (fat_id, 4700, 7881)):
        rows.append({"item_id": iid, "min_unit_price": price,
                     "market_price": price, "median_price": price,
                     "quantity": qty, "listings": 9, "bid_only": 0,
                     "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                     "tl_very_long": 0, "depth": [(price, qty, qty)],
                     "auction_ids": []})
    for _ in range(2):
        fa.store_snapshot(conn, 110, "eu", rows, None)
    conn.commit()

    import json as _json
    here = os.path.dirname(os.path.abspath(fa.__file__))
    user_path = os.path.join(here, "user.json")
    saved = open(user_path).read() if os.path.exists(user_path) else None
    try:
        # with the thin item watched, it must get a history file even though
        # the value cap would exclude it
        open(user_path, "w").write(_json.dumps(
            {"watch": [thin_id], "positions": []}))
        out = os.path.join(tmp, "a")
        old_cap = fa.HISTORY_ITEM_CAP
        fa.HISTORY_ITEM_CAP = 1          # by value, only the fat one qualifies
        try:
            fa.export_site(conn, out, history_days=30)
        finally:
            fa.HISTORY_ITEM_CAP = old_cap
        written = set(os.listdir(os.path.join(out, "items")))
        check("watched thin item is tracked", f"{thin_id}.json" in written, True)
        check("fat item still tracked", f"{fat_id}.json" in written, True)

        # a held position counts too, even unwatched
        open(user_path, "w").write(_json.dumps(
            {"watch": [], "positions": [{"i": thin_id, "q": 5, "c": 100}]}))
        out2 = os.path.join(tmp, "b")
        fa.HISTORY_ITEM_CAP = 1
        try:
            fa.export_site(conn, out2, history_days=30)
        finally:
            fa.HISTORY_ITEM_CAP = old_cap
        check("held item is tracked",
              f"{thin_id}.json" in set(os.listdir(os.path.join(out2, "items"))), True)

        # and the shared file is published for the site to read
        pub = _json.load(open(os.path.join(out2, "user.json")))
        check("user.json published", pub["positions"][0]["i"], thin_id)
        check("published entry is trimmed", sorted(pub["positions"][0]), ["c","i","q"])

        # Owned is published as bare ids, and survives a hand-edited file:
        # the list is round-tripped through the browser and typed into by
        # hand, so a string id or a repeat is expected, not exceptional.
        open(user_path, "w").write(_json.dumps(
            {"watch": [], "positions": [],
             "owned": [thin_id, str(thin_id), 0, "x", thin_id]}))
        out3 = os.path.join(tmp, "c")
        fa.export_site(conn, out3, history_days=30)
        pub = _json.load(open(os.path.join(out3, "user.json")))
        check("owned published", pub["owned"], [thin_id])
        check("owned de-duplicates and drops junk", len(pub["owned"]), 1)

        # an owned item need not be on a list, and its row still draws an icon
        check("owned ids are wanted for icons",
              thin_id in fa.shown_item_ids(conn,
                  {"watch": [], "positions": [], "owned": [thin_id]}), True)

        open(user_path, "w").write(_json.dumps({"watch": [], "positions": []}))
        out4 = os.path.join(tmp, "d")
        fa.export_site(conn, out4, history_days=30)
        pub = _json.load(open(os.path.join(out4, "user.json")))
        check("a file with no owned key still publishes one", pub["owned"], [])

        # neither watched nor held nor valuable: excluded
        open(user_path, "w").write(_json.dumps({"watch": [], "positions": []}))
        out3 = os.path.join(tmp, "c")
        fa.HISTORY_ITEM_CAP = 1
        try:
            fa.export_site(conn, out3, history_days=30)
        finally:
            fa.HISTORY_ITEM_CAP = old_cap
        # A file left behind would go on serving yesterday's prices, which
        # is worse than having none at all.
        _ghost = os.path.join(out3, "items", "999999.json")
        open(_ghost, "w").write("{}")
        fa.export_site(conn, out3, history_days=30)
        check("a file for an item no longer on the board is removed",
              os.path.exists(_ghost), False)

        _files = set(os.listdir(os.path.join(out3, "items")))
        check("unwatched thin item still gets a daily file",
              f"{thin_id}.json" in _files, True)
        check("and it is marked as such",
              _json.load(open(os.path.join(out3, "items",
                                           f"{thin_id}.json"))).get("coarse"),
              True)
    finally:
        if saved is not None:
            open(user_path, "w").write(saved)
        elif os.path.exists(user_path):
            os.remove(user_path)

    conn.close()


# ------------------------------------------------------------------------------
# cli parses
# ------------------------------------------------------------------------------

def parses(argv):
    """Run main() with a no-op handler so only parsing is exercised."""
    captured = {}

    def sink(args):
        captured["args"] = args

    import unittest.mock
    with unittest.mock.patch.object(fa, "cmd_houses", sink), \
         unittest.mock.patch.object(fa, "cmd_pull", sink), \
         unittest.mock.patch.object(fa, "cmd_report", sink), \
         unittest.mock.patch.object(fa, "cmd_watch", sink), \
         unittest.mock.patch.object(fa, "cmd_history", sink), \
         unittest.mock.patch.object(fa, "cmd_names", sink), \
         unittest.mock.patch.object(fa, "cmd_depth", sink), \
         unittest.mock.patch.object(fa, "cmd_serve", sink), \
         unittest.mock.patch.object(fa, "cmd_recipes", sink), \
         unittest.mock.patch.object(fa, "cmd_margins", sink), \
         unittest.mock.patch.object(fa, "cmd_check", sink), \
         unittest.mock.patch.object(fa, "cmd_status", sink):
        fa.main(argv)
    return captured.get("args")


check("default region is eu", parses(["status"]).region, "eu")
check("default ruleset is pvp", parses(["status"]).ruleset, 1)
check("house parsed", parses(["pull", "--house", "113"]).house, 113)
check("keep-days parsed", parses(["pull", "--house", "1", "--keep-days", "90"]).keep_days, 90)
check("force defaults off", parses(["pull", "--house", "1"]).force, False)
check("watch add list", parses(["watch", "--add", "1", "2"]).add, [1, 2])
check("history item", parses(["history", "13463", "--csv"]).item, 13463)
check("region override", parses(["--region", "us", "status"]).region, "us")

for bad in (["pull"], ["history"], ["--region", "mars", "status"], ["nonsense"]):
    try:
        parses(bad)
        failures.append(f"cli accepted bad args: {bad}")
    except SystemExit:
        pass
    checks += 1

check("names watched flag", parses(["names", "--watched"]).watched, True)
check("names limit", parses(["names", "--limit", "50"]).limit, 50)
check("names default workers", parses(["names"]).workers, 8)
check("names workers override", parses(["names", "--workers", "16"]).workers, 16)
check("names watched defaults off", parses(["names"]).watched, False)
check("depth item parsed", parses(["depth", "13463"]).item, 13463)
check("depth under parsed", parses(["depth", "1", "--under", "50s"]).under, "50s")
check("serve default port", parses(["serve"]).port, 8800)
check("serve binds localhost", parses(["serve"]).host, "127.0.0.1")
check("serve auto-pull off", parses(["serve"]).auto_pull, 0)
check("serve auto-pull set", parses(["serve", "--auto-pull", "60"]).auto_pull, 60)
check("recipes seed flag", parses(["recipes", "--seed"]).seed, True)
check("recipes vendor pair", parses(["recipes", "--vendor", "1", "3g"]).vendor, ["1", "3g"])
check("levels default 12", parses(["pull", "--house", "1"]).levels, 12)
check("auction-ids off by default", parses(["pull", "--house", "1"]).auction_ids, False)
check("auction-ids flag", parses(["pull", "--house", "1", "--auction-ids"]).auction_ids, True)

# ------------------------------------------------------------------------------
# vendor prices from Blizzard's static item record
# ------------------------------------------------------------------------------

check("no vendor floor without a sell price",
      fa.vendor_floor({"min": 100, "vendor_sell": None}), False)
check("no vendor floor without a buyout",
      fa.vendor_floor({"min": None, "vendor_sell": 100}), False)
check("vendor floor when listed under what a vendor pays",
      fa.vendor_floor({"min": 99, "vendor_sell": 100}), True)
check("no vendor floor at parity",
      fa.vendor_floor({"min": 100, "vendor_sell": 100}), False)
check("no vendor floor above it",
      fa.vendor_floor({"min": 101, "vendor_sell": 100}), False)
check("a zero sell price is not a floor",
      fa.vendor_floor({"min": 1, "vendor_sell": 0}), False)

# A database created before vendor prices existed must gain the columns
# rather than fail every query, because the live one is in a cache.
with tempfile.TemporaryDirectory() as tmp:
    import sqlite3 as _sq
    path = os.path.join(tmp, "legacy.sqlite3")
    old = _sq.connect(path)
    old.execute("CREATE TABLE items (item_id INTEGER PRIMARY KEY, name TEXT)")
    old.execute("INSERT INTO items(item_id, name) VALUES(6359, 'Firefin Snapper')")
    old.commit()
    old.close()

    conn = fa.open_db(path)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(items)")}
    for col in ("purchase_price", "sell_price", "stack", "checked_at"):
        check(f"migration added {col}", col in cols, True)
    check("migration kept the existing name", conn.execute(
        "SELECT name FROM items WHERE item_id = 6359").fetchone()["name"],
        "Firefin Snapper")
    check("a pre-existing row is unresolved so vendor prices get collected",
          conn.execute("SELECT checked_at FROM items WHERE item_id = 6359"
                       ).fetchone()["checked_at"], None)
    # opening twice must not try to add the columns again
    conn.close()
    conn = fa.open_db(path)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(items)")}
    # Derived, not a literal: a second open must not re-add a column, but a
    # migration added on purpose should not have to be counted again here.
    expected = 2 + sum(1 for t, _, _ in fa.MIGRATIONS if t == "items")
    check("migration is idempotent", len(cols), expected)
    check("and adds the icon columns", {"icon", "icon_checked_at"} <= cols, True)
    check("and adds the tooltip columns",
          {"preview", "preview_checked_at"} <= cols, True)
    conn.close()

import json

# ---- listings that vanish ------------------------------------------------------
def _churn_row(iid, ids):
    return {"item_id": iid, "min_unit_price": 100, "market_price": 110,
            "median_price": 105, "quantity": 10, "listings": len(ids),
            "bid_only": 0, "tl_short": 0, "tl_medium": 0, "tl_long": 0,
            "tl_very_long": len(ids), "depth": [(100, 10, 10)],
            "auction_ids": ids}

with tempfile.TemporaryDirectory() as tmp:
    _c = fa.open_db(os.path.join(tmp, "churn.sqlite3"))
    _s1 = fa.store_snapshot(_c, 110, "eu", [_churn_row(765, [1, 2, 3, 4])], None)
    _s2 = fa.store_snapshot(_c, 110, "eu", [_churn_row(765, [3, 4, 5])], None)
    _s3 = fa.store_snapshot(_c, 110, "eu", [_churn_row(765, [3, 4, 5])], None)
    _got = {r["snapshot_id"]: (r["gone"], r["added"]) for r in _c.execute(
        "SELECT snapshot_id, gone, added FROM prices")}

    # Unknown, not zero: there is no earlier snapshot to compare against.
    check("the first snapshot cannot know what moved", _got[_s1], (None, None))
    check("two listings left and one arrived", _got[_s2], (2, 1))
    # A quiet hour is a reading in its own right, and must not look like a gap.
    check("a quiet hour records zero, not null", _got[_s3], (0, 0))

    fa.prune_depth(_c, 2)
    check("depth keeps only the newest snapshots",
          sorted(r[0] for r in _c.execute(
              "SELECT DISTINCT snapshot_id FROM depth")), [_s2, _s3])
    check("pruning depth leaves the prices alone",
          _c.execute("SELECT COUNT(*) n FROM prices").fetchone()["n"], 3)

# ---- churn and downsampling a flow ---------------------------------------------
_now = 1765900000
_day = 86400
_pts = [
    # two older days, several points each, plus one inside the recent window
    {"t": _now - 20 * _day + 3600, "min": 100, "gone": 4},
    {"t": _now - 20 * _day + 7200, "min": 110, "gone": 6},
    {"t": _now - 19 * _day + 3600, "min": 120, "gone": 1},
    {"t": _now - 1 * _day, "min": 130, "gone": 9},
]
_out = fa.downsample(_pts, full_days=7, now=_now)
check("downsample keeps the recent point untouched", _out[-1]["gone"], 9)
check("and closes an older day on its last price", _out[0]["min"], 110)
check("but sums the vanished listings across it", _out[0]["gone"], 10)
check("a day with one point is unchanged", _out[1]["gone"], 1)

_none = fa.downsample([{"t": _now - 20 * _day, "min": 100, "gone": None}],
                      full_days=7, now=_now)
check("an unknown churn stays unknown", _none[0]["gone"], None)

# ---- tooltips -----------------------------------------------------------------
# Shapes taken from what the forever namespace actually returned, not invented.
_FLASK = json.dumps({
    "quality": {"type": "COMMON", "name": "Common"},
    "item_class": {"name": "Consumable"}, "item_subclass": {"name": "Flasks"},
    "is_subclass_hidden": True,
    "requirements": {"level": {"value": 50,
                               "display_string": "Requires Level 50"}},
    "spells": [{"spell": {"name": "Supreme Power", "id": 17628},
                "description": "Use: Increases damage done by magical spells "
                               "and effects by up to 150 for 2 hrs."}],
})
_HERB = json.dumps({
    "quality": {"type": "COMMON"}, "item_class": {"name": "Trade Goods"},
    "item_subclass": {"name": "Herb"}, "crafting_reagent": True,
})

tip = fa.tooltip_payload(_FLASK)
check("a flask keeps its use effect", tip["uses"], [
    "Use: Increases damage done by magical spells and effects by up to "
    "150 for 2 hrs."])
check("and its level requirement", tip["requires"], "Requires Level 50")
check("and names the subclass Blizzard marks hidden",
      tip["kind"], "Consumable \u00b7 Flasks")
check("a herb has no use effect", "uses" in fa.tooltip_payload(_HERB), False)
check("but is flagged a reagent", fa.tooltip_payload(_HERB)["reagent"], True)
check("a missing block is no tooltip", fa.tooltip_payload(None), None)
check("and malformed JSON is no tooltip", fa.tooltip_payload("{nope"), None)
check("an empty block is no tooltip", fa.tooltip_payload("{}"), None)
check("a list where an object belongs is no tooltip",
      fa.tooltip_payload("[1,2]"), None)

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "vendor.sqlite3"))

    # Firefin Snapper listed at 4c against a 5c vendor sell price: a floor.
    # Icecap listed well above its own, which is the normal case.
    rows = []
    for iid, price in ((6359, 4), (13467, 1374)):
        rows.append({"item_id": iid, "min_unit_price": price,
                     "market_price": price, "median_price": price,
                     "quantity": 100, "listings": 5, "bid_only": 0,
                     "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                     "tl_very_long": 0, "depth": [(price, 100, 100)],
                     "auction_ids": []})
    fa.store_snapshot(conn, 110, "eu", rows, None)
    conn.executemany(
        "INSERT INTO items(item_id, name, purchase_price, sell_price, stack, "
        "checked_at) VALUES(?, ?, ?, ?, ?, ?)",
        [(6359, "Firefin Snapper", 20, 5, 20, 1),
         (13467, "Icecap", 0, 250, 20, 1)])
    conn.commit()

    snap = fa.latest_snapshot(conn)
    by_id = {r["item_id"]: r for r in fa.item_rows(conn, snap)}
    check("item row carries the vendor buy price",
          by_id[6359]["vendor_buy"], 20)
    check("item row carries the vendor sell price",
          by_id[6359]["vendor_sell"], 5)
    check("item row carries the stack size", by_id[6359]["stack"], 20)
    check("the cheap listing is under the vendor floor",
          fa.vendor_floor(by_id[6359]), True)
    check("the normal listing is not", fa.vendor_floor(by_id[13467]), False)

    out = os.path.join(tmp, "site")
    fa.export_site(conn, out, history_days=30)
    import json as _json
    latest = {i["i"]: i for i in
              _json.load(open(os.path.join(out, "latest.json")))["items"]}
    check("export flags the vendor floor", latest[6359].get("vf"), 1)
    check("export leaves the flag off otherwise",
          "vf" in latest[13467], False)

    detail = _json.load(open(os.path.join(out, "items", "6359.json")))
    check("detail carries the vendor buy price", detail["vendor_buy"], 20)
    check("detail carries the vendor sell price", detail["vendor_sell"], 5)
    check("detail carries the stack size", detail["stack"], 20)

    conn.close()


# ------------------------------------------------------------------------------
# Blizzard's vendor price supersedes the seeded one in craft margins
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "margin.sqlite3"))

    # Product 900 made from one auctioned reagent and one vendor vial seeded
    # at 3g. Blizzard says the vial is 1g, so the craft is 2g cheaper.
    rows = []
    for iid, price in ((900, 100000), (901, 5000)):
        rows.append({"item_id": iid, "min_unit_price": price,
                     "market_price": price, "median_price": price,
                     "quantity": 10, "listings": 2, "bid_only": 0,
                     "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                     "tl_very_long": 0, "depth": [(price, 10, 10)],
                     "auction_ids": []})
    fa.store_snapshot(conn, 110, "eu", rows, None)
    cur = conn.execute(
        "INSERT INTO recipes(name, product_id, product_qty, profession, skill) "
        "VALUES('Test Brew', 900, 1, 'Alchemy', 300)")
    rid = cur.lastrowid
    conn.executemany(
        "INSERT INTO recipe_reagents(recipe_id, item_id, quantity, vendor_price) "
        "VALUES(?, ?, ?, ?)",
        [(rid, 901, 1, None), (rid, 902, 1, 30000)])
    conn.commit()

    snap = fa.latest_snapshot(conn)
    m = fa.craft_margins(conn, snap)[0]
    vial = [g for g in m["reagents"] if g["item_id"] == 902][0]
    check("seeded vendor cost used while unresolved", vial["unit"], 30000)
    check("and labelled as unverified", vial["source"], "vendor, unverified")
    check("cost is reagent plus seeded vial", m["cost"], 35000)

    conn.execute("INSERT INTO items(item_id, name, purchase_price, sell_price, "
                 "checked_at) VALUES(902, 'Test Vial', 10000, 2500, 1)")
    conn.commit()
    m = fa.craft_margins(conn, snap)[0]
    vial = [g for g in m["reagents"] if g["item_id"] == 902][0]
    check("Blizzard's figure supersedes the seeded one", vial["unit"], 10000)
    check("and is no longer flagged", vial["source"], "vendor")
    check("cost follows the real vial price", m["cost"], 15000)

    # A zero purchase_price means no vendor sells it, so it must not be
    # mistaken for a free reagent.
    conn.execute("UPDATE items SET purchase_price = 0 WHERE item_id = 902")
    conn.commit()
    vial = [g for g in fa.craft_margins(conn, snap)[0]["reagents"]
            if g["item_id"] == 902][0]
    check("a zero catalogue price falls back to the seed", vial["unit"], 30000)

    conn.close()


# ------------------------------------------------------------------------------
# a broken connection is not a verdict
# ------------------------------------------------------------------------------

import http.client as _hc
import urllib.error as _ue
import urllib.request as _ur

check("transient errors are still ApiErrors",
      issubclass(fa.TransientError, fa.ApiError), True)


class _Resp:
    """Context-manager stand-in whose read() fails the way a cut-off
    chunked body does: after the status line has already been accepted."""
    status = 200
    headers = {}

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): raise _hc.IncompleteRead(b"")


_real_urlopen = _ur.urlopen
try:
    calls = []

    def _broken(req, timeout=None):
        calls.append(1)
        return _Resp()

    _ur.urlopen = _broken
    raised = None
    try:
        fa._request("https://example.invalid/x")
    except Exception as exc:
        raised = exc
    check("a truncated body raises TransientError",
          isinstance(raised, fa.TransientError), True)
    check("and is retried once before giving up", len(calls), 2)

    # a real 404 is a verdict and must stay a plain ApiError
    calls.clear()

    def _missing(req, timeout=None):
        calls.append(1)
        raise _ue.HTTPError("https://example.invalid/x", 404, "Not Found",
                            {}, None)

    _ur.urlopen = _missing
    raised = None
    try:
        fa._request("https://example.invalid/x")
    except Exception as exc:
        raised = exc
    check("a 404 is an ApiError", isinstance(raised, fa.ApiError), True)
    check("a 404 is not transient",
          isinstance(raised, fa.TransientError), False)
    check("a 404 is not retried", len(calls), 1)
finally:
    _ur.urlopen = _real_urlopen


# ------------------------------------------------------------------------------
# health check
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "hc.sqlite3"))
    now = int(time.time())
    watched = [13463, 13467]
    for k in range(4):
        rows = [{"item_id": i, "min_unit_price": 100 + k, "market_price": 100,
                 "median_price": 100, "quantity": 50, "listings": 3,
                 "bid_only": 0, "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                 "tl_very_long": 0, "depth": [(100, 50, 50)], "auction_ids": []}
                for i in list(range(1, 1200)) + watched]
        fa.store_snapshot(conn, 110, "eu", rows, None)
        conn.execute("UPDATE snapshots SET taken_at = ? "
                     "WHERE id = (SELECT MAX(id) FROM snapshots)",
                     (now - (4 - k) * 3600,))
    conn.executemany("INSERT INTO watch(item_id) VALUES(?)",
                     [(i,) for i in watched])
    conn.commit()

    site = os.path.join(tmp, "site")
    fa.export_site(conn, site, history_days=30)
    # export copies the real user.json through; the check reads the exported
    # copy, so the fixture replaces it rather than depending on the repo file
    import json as _json
    with open(os.path.join(site, "user.json"), "w", encoding="utf-8") as fh:
        _json.dump({"watch": watched, "positions": [], "rev": 0}, fh)

    lines, problems = fa.health_report(conn, site)
    check("a healthy database reports no problems", problems, [])
    check("integrity is checked", any("integrity          ok" in l
                                      for l in lines), True)
    check("gaps are reported", any(l.startswith("longest gap")
                                   for l in lines), True)

    # a watched item with no history file must be caught, because that is
    # exactly the failure that left Large Venom Sac without a chart
    os.remove(os.path.join(site, "items", "13467.json"))
    _, problems = fa.health_report(conn, site)
    check("a watched item with no chart is a problem",
          any("13467" in p for p in problems), True)

    # a stalled pull must be caught too
    conn.execute("UPDATE snapshots SET taken_at = taken_at - 86400")
    conn.commit()
    _, problems = fa.health_report(conn, site)
    check("a stale newest snapshot is a problem",
          any("minutes old" in p for p in problems), True)

    conn.close()

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "empty.sqlite3"))
    _, problems = fa.health_report(conn, os.path.join(tmp, "nothing"))
    check("an empty database is a problem", problems, ["no snapshots stored"])
    conn.close()

check("check parses", parses(["check"]).site, "../docs/data")


# ------------------------------------------------------------------------------
# the folded tail row is marked as such
# ------------------------------------------------------------------------------

def _payload(units):
    rows = fa.ladder(units, fa.DEPTH_LEVELS)
    return fa.depth_payload([{"unit_price": p, "quantity": q,
                              "cum_quantity": c} for p, q, c in rows])

over = _payload([(100 + i, 10) for i in range(fa.DEPTH_LEVELS + 5)])
check("a folded book marks only its last row",
      [r[3] for r in over],
      [0] * fa.DEPTH_LEVELS + [1])
check("the fold carries every unit above the kept levels",
      over[-1][1], 50)
check("cumulative still reconciles to the whole book",
      over[-1][2], 10 * (fa.DEPTH_LEVELS + 5))
check("the fold is priced at the cheapest level inside it",
      over[-1][0], 100 + fa.DEPTH_LEVELS)

exact = _payload([(100 + i, 10) for i in range(fa.DEPTH_LEVELS)])
check("a book that fits marks nothing as folded",
      [r[3] for r in exact], [0] * fa.DEPTH_LEVELS)

short = _payload([(100, 10), (101, 10)])
check("a short book is unmarked too", [r[3] for r in short], [0, 0])


# ------------------------------------------------------------------------------
# named watchlists, with the old flat shape still accepted
# ------------------------------------------------------------------------------

check("a flat watch array becomes one list called Main",
      fa.user_lists({"watch": [1, 2, 3]}),
      [{"name": "Main", "items": [1, 2, 3]}])
check("an absent watchlist is an empty Main",
      fa.user_lists({}), [{"name": "Main", "items": []}])
check("named lists are kept as given",
      fa.user_lists({"lists": [{"name": "Main", "items": [1]},
                               {"name": "Shortlist", "items": [2, 3]}]}),
      [{"name": "Main", "items": [1]},
       {"name": "Shortlist", "items": [2, 3]}])
check("lists win over a stale flat array",
      fa.user_lists({"watch": [9], "lists": [{"name": "A", "items": [1]}]}),
      [{"name": "A", "items": [1]}])
check("an unnamed list still gets a name",
      fa.user_lists({"lists": [{"items": [1]}]})[0]["name"], "List 1")
check("ids from the file are coerced to int",
      fa.user_lists({"lists": [{"name": "A", "items": ["7"]}]})[0]["items"], [7])

check("every list contributes to the ids to keep",
      fa.watched_ids({"lists": [{"name": "A", "items": [1, 2]},
                                {"name": "B", "items": [3]}]}),
      [1, 2, 3])
check("an id on two lists is kept once",
      fa.watched_ids({"lists": [{"name": "A", "items": [1, 2]},
                                {"name": "B", "items": [2, 3]}]}),
      [1, 2, 3])
check("the old shape still yields its ids",
      fa.watched_ids({"watch": [5, 6]}), [5, 6])

# History must follow an item onto any list, not just the first one.
with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "lists.sqlite3"))
    for k in range(3):
        fa.store_snapshot(conn, 110, "eu", [
            {"item_id": i, "min_unit_price": 100 + k, "market_price": 100,
             "median_price": 100, "quantity": 5, "listings": 1, "bid_only": 0,
             "tl_short": 0, "tl_medium": 0, "tl_long": 0, "tl_very_long": 0,
             "depth": [(100, 5, 5)], "auction_ids": []}
            for i in (4444, 5555)], None)
    conn.commit()
    ids = fa.watched_ids({"lists": [{"name": "Main", "items": [4444]},
                                    {"name": "Shortlist", "items": [5555]}]})
    check("an item on a second list is still watched", 5555 in ids, True)
    conn.close()


# ------------------------------------------------------------------------------
# when Blizzard published the house, as opposed to when we asked
# ------------------------------------------------------------------------------

check("an HTTP date parses to an epoch",
      fa.published_at("Thu, 10 Dec 2026 14:17:51 GMT"), 1796912271)
check("no header means no publish time", fa.published_at(None), None)
check("an empty header too", fa.published_at(""), None)
check("an unparseable header is not fatal",
      fa.published_at("sometime last Tuesday"), None)

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "pub.sqlite3"))

    def _rows(price):
        return [{"item_id": i, "min_unit_price": price, "market_price": price,
                 "median_price": price, "quantity": 5, "listings": 1,
                 "bid_only": 0, "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                 "tl_very_long": 0, "depth": [(price, 5, 5)],
                 "auction_ids": []} for i in (1, 2)]

    fa.store_snapshot(conn, 110, "eu", _rows(100),
                      "Thu, 10 Dec 2026 14:17:51 GMT")
    conn.commit()
    site = os.path.join(tmp, "site")
    fa.export_site(conn, site, history_days=7)
    import json as _json
    meta = _json.load(open(os.path.join(site, "meta.json")))
    check("meta carries the publish time", meta["published_at"], 1796912271)
    check("and still carries the pull time",
          isinstance(meta["taken_at"], int), True)

    # Two snapshots in the same second: latest must be the newer one, or the
    # header would show a publish time the current prices never had.
    fa.store_snapshot(conn, 110, "eu", _rows(222), None)
    conn.commit()
    fa.export_site(conn, site, history_days=7)
    meta = _json.load(open(os.path.join(site, "meta.json")))
    check("the newest snapshot wins a same-second tie",
          meta["published_at"], None)
    conn.close()

# ------------------------------------------------------------------------------
# profession levelling plans
# ------------------------------------------------------------------------------

plans = fa.load_professions()
by_prof = {p["profession"]: p for p in plans}
check("every plan the folder holds loads",
      {"Alchemy", "Enchanting", "Tailoring"} - set(by_prof), set())

# Whatever professions the folder holds, each has to be a usable plan: the
# checks below are the contract, not a list of the files that exist today.
for name, plan in sorted(by_prof.items()):
    check(f"{name} names its source", bool(plan["source"]["url"]), True)
    # A plan starts where a new character starts and climbs. It need not
    # reach 300: tailoring stops at 230, which is where Mooncloth is learned
    # and above which the route needs patterns from four separate vendors.
    check(f"{name} starts at 1", plan["steps"][0]["from"], 1)
    check(f"{name} ends somewhere a trainer caps",
          200 <= plan["steps"][-1]["to"] <= 300, True)
    check(f"{name} has no band that skips or overlaps",
          all(a["to"] == b["from"]
              for a, b in zip(plan["steps"], plan["steps"][1:])), True)
    check(f"{name} moves the skill on every band",
          all(st["to"] > st["from"] for st in plan["steps"]), True)
    # Enchanting's 2-20 band is disenchanting: Wowhead lists it with no
    # recipe and no reagents, and it is a real part of the route rather
    # than a hole in the file, so an empty band is allowed as long as it
    # says why in its own keep line.
    for st in plan["steps"]:
        if st["crafts"] == 0 or not st["reagents"]:
            check(f"{name}'s craftless band at {st['from']} explains itself",
                  bool(st.get("keep") or st.get("note")), True)
        else:
            check(f"{name}'s band at {st['from']} has a count and reagents",
                  st["crafts"] > 0 and bool(st["reagents"]), True)

alch = by_prof["Alchemy"]

# Pricing: one reagent listed, one absent. The absent one must make the step
# unpriced rather than silently cheap.
rowA = {"item_id": 1, "name": "Silverleaf", "min": 100, "market": 150,
        "quantity": 50}
rowB = {"item_id": 2, "name": "Elixir of Minor Force", "min": 400,
        "market": 600, "quantity": 10}
by_name = {"silverleaf": rowA, "elixir of minor force": rowB}
static = {1: {"purchase_price": 0}, 2: {"purchase_price": 0}}
plan = {"profession": "T", "steps": [
    {"from": 1, "to": 12, "recipe": "Elixir of Minor Force", "crafts": 10,
     "reagents": [["Silverleaf", 1], ["Empty Vial", 1, "vendor"]]}]}
out = fa.price_profession(plan, by_name, static)
check("a missing reagent leaves the step unpriced",
      out["steps"][0]["cost"], None)
check("and is named", out["unpriced"], ["Empty Vial"])
check("the output is valued at the lowest buyout, not market",
      out["steps"][0]["back"], 4000)

by_name["empty vial"] = {"item_id": 3, "name": "Empty Vial", "min": 500,
                         "market": 700, "quantity": 99}
static[3] = {"purchase_price": 200}
out = fa.price_profession(plan, by_name, static)
check("the vendor price wins when it is cheaper",
      [r["via"] for r in out["steps"][0]["reagents"]], ["ah", "vendor"])

# purchase_price is not evidence that anyone sells the item: nearly every
# item carries one. A reagent the plan does not mark as stocked must price
# from the auction house even when its catalogue figure is lower.
herb = {"silverleaf": {"item_id": 1, "name": "Silverleaf", "min": 900,
                       "market": 900, "quantity": 7}}
cheap_catalogue = {1: {"purchase_price": 40}}
unmarked = {"profession": "T", "steps": [
    {"from": 1, "to": 2, "recipe": "X", "crafts": 10,
     "reagents": [["Silverleaf", 1]]}]}
got = fa.price_profession(unmarked, herb, cheap_catalogue)
check("an unmarked reagent ignores the catalogue price",
      got["steps"][0]["reagents"][0]["via"], "ah")
check("and costs what the market charges",
      got["steps"][0]["cost"], 9000)

marked = {"profession": "T", "steps": [
    {"from": 1, "to": 2, "recipe": "X", "crafts": 10,
     "reagents": [["Silverleaf", 1, "vendor"]]}]}
got = fa.price_profession(marked, herb, cheap_catalogue)
check("a marked reagent may use it", got["steps"][0]["cost"], 400)

# Every vendor-marked reagent in the shipped plan must be a vial: nothing
# else in Alchemy is actually stocked.
marked_names = {r[0] for st in fa.load_professions()[0]["steps"]
                for r in st["reagents"] if len(r) > 2}
check("only vials are marked vendor-stocked",
      marked_names, {"Empty Vial", "Leaded Vial", "Crystal Vial"})
check("cost uses the cheaper source, at market",
      out["steps"][0]["cost"], 10 * 150 + 10 * 200)
check("net is cost less what the crafts fetch",
      out["steps"][0]["net"], 3500 - 4000)
check("nothing is unpriced now", out["unpriced"], [])

kept = {"profession": "T", "steps": [
    {"from": 1, "to": 2, "recipe": "Elixir of Minor Force", "crafts": 1,
     "keep": "transmutes need it", "reagents": [["Silverleaf", 1]]}]}
out = fa.price_profession(kept, by_name, static)
check("a kept craft returns nothing", out["steps"][0]["back"], 0)
check("so its net is the full cost", out["steps"][0]["net"], 150)

# ------------------------------------------------------------------------------
# the recipe book
# ------------------------------------------------------------------------------

books = fa.load_recipe_books()
by_prof = {b["profession"]: b for b in books}
check("every book names its profession once",
      sorted(by_prof), sorted(b["profession"] for b in books))
check("alchemy and tailoring are both published",
      {"Alchemy", "Tailoring"} - set(by_prof), set())
book = by_prof["Alchemy"]
# The book is generated from recipes/alchemy_forever.txt, so the test asserts
# the contract rather than a list that changes whenever the list is rebuilt.
must_have = {"Major Mana Potion", "Greater Mana Potion", "Superior Mana Potion",
             "Flask of Supreme Power", "Flask of Distilled Wisdom",
             "Elixir of the Mongoose", "Transmute: Arcanite"}
check("the book is the whole profession, not a handful",
      len(book["recipes"]) > 100, True)
check("and holds the ones we checked by hand",
      must_have - {r["name"] for r in book["recipes"]}, set())
check("every recipe names at least one reagent",
      all(r["reagents"] for r in book["recipes"]), True)
check("no recipe is listed twice",
      len({r["name"] for r in book["recipes"]}), len(book["recipes"]))

# Reagents were read as ids and resolved to names at build time. The vials
# are the ones that matter: a Leaded Vial priced as a Crystal one would move
# a recipe's cost by an order of magnitude.
vendor = {g[0] for r in book["recipes"] for g in r["reagents"] if len(g) > 2}
check("only vials are vendor-stocked here",
      vendor - {"Crystal Vial", "Leaded Vial", "Empty Vial", "Imbued Vial"},
      set())
gmp = [r for r in book["recipes"] if r["name"] == "Greater Mana Potion"][0]
check("Greater Mana Potion takes the leaded vial",
      [g for g in gmp["reagents"] if "Vial" in g[0]], [["Leaded Vial", 1, "vendor"]])
smp = [r for r in book["recipes"] if r["name"] == "Superior Mana Potion"][0]
check("Superior Mana Potion takes the crystal one",
      [g for g in smp["reagents"] if "Vial" in g[0]], [["Crystal Vial", 1, "vendor"]])

check("every recipe names its skill",
      all(isinstance(r.get("skill"), int) for r in book["recipes"]), True)

# market sits above min throughout, so a regression to lowest buyout fails.
by_name = {
  "dreamfoil": {"item_id": 1, "name": "Dreamfoil", "min": 5000,
                "market": 6000, "quantity": 100, "listings": 5},
  "icecap": {"item_id": 2, "name": "Icecap", "min": 2000, "market": 2500,
             "quantity": 50, "listings": 3},
  "crystal vial": {"item_id": 3, "name": "Crystal Vial", "min": 5000,
                   "market": 5500, "quantity": 9, "listings": 1},
  "major mana potion": {"item_id": 4, "name": "Major Mana Potion",
                        "min": 20000, "market": 24000, "quantity": 70,
                        "listings": 7},
}
static = {1: {"purchase_price": 100}, 2: {"purchase_price": 0},
          3: {"purchase_price": 300}, 4: {"purchase_price": 0}}
one = {"profession": "T", "ah_cut": 0.05, "recipes": [
    {"name": "Major Mana Potion", "skill": 295,
     "reagents": [["Dreamfoil", 2], ["Icecap", 1],
                  ["Crystal Vial", 1, "vendor"]]}]}
got = fa.price_recipe_book(one, by_name, static)["recipes"][0]
check("reagents cost market, vials cost vendor",
      got["cost"], 2 * 6000 + 2500 + 300)
check("the herb ignores its cheaper catalogue price",
      [g["via"] for g in got["reagents"]], ["ah", "ah", "vendor"])
check("revenue is the lowest buyout net of the auction house cut",
      got["net"], 19000)
check("profit is that less cost", got["profit"], 19000 - 14800)
check("margin is profit over cost", got["margin"],
      round(100 * 4200 / 14800, 1))

# A reagent nobody is selling must not read as a cheap craft.
del by_name["icecap"]
got = fa.price_recipe_book(one, by_name, static)["recipes"][0]
check("an unpriced reagent voids the cost", got["cost"], None)
check("and the profit", got["profit"], None)
check("and is named", got["unpriced"], ["Icecap"])


# ------------------------------------------------------------------------------
# repairing lowest buyouts against the order book kept beside them
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "rep.sqlite3"))

    # Lesser Mana Oil's shape: a cheap thing sold one at a time with a lone
    # lot far up the book. The filter that used to run here stored that lone
    # lot as the low; the order book beside it says otherwise.
    units = [(2299, 1)] + [(2398, 1)] * 95 + [(799900, 1)]
    rows = [{"item_id": 31, "min_unit_price": 799900,
             "market_price": fa.market_price(units),
             "median_price": 2398, "quantity": 97, "listings": 97,
             "bid_only": 0, "tl_short": 0, "tl_medium": 0, "tl_long": 0,
             "tl_very_long": 0, "depth": [(2299, 1, 1), (2398, 95, 96),
                                          (799900, 1, 97)],
             "auction_ids": []},
            # A row that is already right must come through untouched.
            {"item_id": 32, "min_unit_price": 500, "market_price": 600,
             "median_price": 600, "quantity": 40, "listings": 2,
             "bid_only": 0, "tl_short": 0, "tl_medium": 0, "tl_long": 0,
             "tl_very_long": 0, "depth": [(500, 20, 20), (700, 20, 40)],
             "auction_ids": []}]
    sid = fa.store_snapshot(conn, 110, "eu", rows, None)
    conn.commit()

    fixed, cleared, checked, snaps = fa.repair_min_from_depth(conn)
    check("only the reading that disagreed was touched", fixed, 1)
    check("nothing needed clearing while the book was there", cleared, 0)
    check("both readings were checked", checked, 2)
    check("it reports the snapshots it could reach", snaps, 1)
    got = dict(conn.execute(
        "SELECT item_id, min_unit_price FROM prices WHERE snapshot_id = ?",
        (sid,)).fetchall())
    check("the low is the cheapest the book actually holds", got[31], 2299)
    check("a correct low is left alone", got[32], 500)

    # Safe to run again, which is what makes it safe to leave in the pull.
    check("a second pass finds nothing", fa.repair_min_from_depth(conn)[:2], (0, 0))

    # A snapshot whose book has been pruned cannot be reached, and must not
    # be mangled on the strength of a book that is no longer there.
    bare = fa.store_snapshot(conn, 110, "eu", [
        {"item_id": 31, "min_unit_price": 999999, "market_price": 2400,
         "median_price": 2400, "quantity": 5, "listings": 5, "bid_only": 0,
         "tl_short": 0, "tl_medium": 0, "tl_long": 0, "tl_very_long": 0,
         "depth": [], "auction_ids": []}], None)
    conn.commit()
    _, cleared, _, _ = fa.repair_min_from_depth(conn)
    check("a low no book can vouch for is cleared, not guessed at",
          conn.execute("SELECT min_unit_price FROM prices WHERE snapshot_id = ?",
                       (bare,)).fetchone()["min_unit_price"], None)
    check("and it is counted as cleared", cleared, 1)
    # Cleared means the point leaves the history rather than reading as zero.
    check("a point with no low is not in the history",
          [h["t"] for h in fa.history(conn, 31, days=30, house_id=110)
           if h["min"] is None], [])
    check("the market price it sat beside is still there",
          conn.execute("SELECT market_price FROM prices WHERE snapshot_id = ?",
                       (bare,)).fetchone()["market_price"], 2400)
    conn.close()


# ------------------------------------------------------------------------------
# margin history: a recipe costed against every snapshot it can be costed in
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    conn = fa.open_db(os.path.join(tmp, "mh.sqlite3"))

    HERB, CAP, VIAL, POTION = 11, 12, 13, 14

    def mh_snap(when, herb, cap, potion, vial=True, gone=None):
        """One hour of the book. A None price means the item is not listed."""
        rows = []
        for item_id, price in ((HERB, herb), (CAP, cap), (VIAL, 9999),
                               (POTION, potion)):
            if price is None or (item_id == VIAL and not vial):
                continue
            rows.append({"item_id": item_id, "min_unit_price": price,
                         "market_price": price + 1000, "median_price": price,
                         "quantity": 10, "listings": 2, "bid_only": 0,
                         "tl_short": 0, "tl_medium": 0, "tl_long": 0,
                         "tl_very_long": 0, "depth": [(price, 10, 10)],
                         "auction_ids": []})
        sid = fa.store_snapshot(conn, 110, "eu", rows, None)
        conn.execute("UPDATE snapshots SET taken_at = ? WHERE id = ?",
                     (when, sid))
        if gone is not None:
            conn.execute("UPDATE prices SET gone = ? WHERE snapshot_id = ? "
                         "AND item_id = ?", (gone, sid, POTION))
        conn.commit()
        return sid

    now = int(time.time())
    mh_snap(now - 3 * 3600, 5000, 2000, 30000)
    mh_snap(now - 2 * 3600, 6000, 2000, 30000, gone=7)
    mh_snap(now - 1 * 3600, None, 2000, 30000)      # herb unlisted this hour
    mh_snap(now, 5000, 2000, 20000, gone=0)

    names = {"herb": {"item_id": HERB, "name": "Herb"},
             "cap": {"item_id": CAP, "name": "Cap"},
             "crystal vial": {"item_id": VIAL, "name": "Crystal Vial"},
             "potion": {"item_id": POTION, "name": "Potion"}}
    stat = {HERB: {"purchase_price": 100}, CAP: {"purchase_price": 0},
            VIAL: {"purchase_price": 300}, POTION: {"purchase_price": 0}}
    book = {"profession": "T", "ah_cut": 0.05, "recipes": [
        {"name": "Potion", "skill": 1,
         "reagents": [["Herb", 2], ["Cap", 1], ["Crystal Vial", 1, "vendor"]]}]}

    series = fa.margin_history(conn, book, names, stat, 30, 110)
    check("a series per craft", list(series), [POTION])
    pts = series[POTION]["points"]
    check("the hour with an unlisted reagent is dropped, not filled in",
          len(pts), 3)
    # market is min + 1000 here, so a regression to lowest buyout fails.
    check("reagents cost market and the vial costs the vendor",
          pts[0][1], 2 * 6000 + 3000 + 300)
    check("revenue is the lowest buyout less the cut", pts[0][2], 28500)
    check("a dearer herb raises the cost", pts[1][1], 2 * 7000 + 3000 + 300)
    check("points come out in time order", [p[0] for p in pts],
          sorted(p[0] for p in pts))
    check("vanish counts ride along, nulls included",
          [p[3] for p in pts], [None, 7, 0])
    check("the cut is published with the series", series[POTION]["cut"], 0.05)

    # The vial's catalogue price undercuts the market, so it must be taken;
    # the herb's must not, because nothing says a vendor stocks herbs.
    dear = dict(stat)
    dear[VIAL] = {"purchase_price": 99999999}
    series2 = fa.margin_history(conn, book, names, dear, 30, 110)
    check("a vial dearer at the vendor is bought at market instead",
          series2[POTION]["points"][0][1], 2 * 6000 + 3000 + 10999)

    # A recipe naming something never listed cannot be costed at any hour.
    ghost = {"profession": "T", "ah_cut": 0.05, "recipes": [
        {"name": "Potion", "skill": 1, "reagents": [["Nothing", 1]]}]}
    check("a recipe with an unknown reagent yields no series",
          fa.margin_history(conn, ghost, names, stat, 30, 110), {})

    # Scoped to a house, like every other read.
    other = fa.store_snapshot(conn, 111, "eu", [
        {"item_id": POTION, "min_unit_price": 1, "market_price": 1,
         "median_price": 1, "quantity": 1, "listings": 1, "bid_only": 0,
         "tl_short": 0, "tl_medium": 0, "tl_long": 0, "tl_very_long": 0,
         "depth": [(1, 1, 1)], "auction_ids": []}], None)
    conn.commit()
    check("the other house does not add points",
          len(fa.margin_history(conn, book, names, stat, 30, 110)[POTION]
              ["points"]), 3)

    # A window shorter than the history cuts it from the front.
    conn.execute("UPDATE snapshots SET taken_at = ? WHERE id = 1",
                 (now - 40 * 86400,))
    conn.commit()
    check("history older than the window is left out",
          len(fa.margin_history(conn, book, names, stat, 7, 110)[POTION]
              ["points"]), 2)

    conn.close()


# ------------------------------------------------------------------------------
# the export publishes a margin file per craft and clears the ones it stops
# writing
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    import json as _mj
    conn = fa.open_db(os.path.join(tmp, "mx.sqlite3"))
    out = os.path.join(tmp, "site")
    mdir = os.path.join(out, "margins")

    books = fa.load_recipe_books()
    first = books[0]["recipes"][0]
    made = first["name"]
    reagents = [g[0] for g in first["reagents"]]

    # Every name the first recipe mentions, listed, so it can be costed.
    catalogue = {made: 500000}
    for i, g in enumerate(reagents):
        catalogue[g] = 1000 * (i + 1)
    ids = {name: 9000 + i for i, name in enumerate(sorted(catalogue))}
    rows = [{"item_id": ids[name], "min_unit_price": price,
             "market_price": price, "median_price": price, "quantity": 20,
             "listings": 2, "bid_only": 0, "tl_short": 0, "tl_medium": 0,
             "tl_long": 0, "tl_very_long": 0, "depth": [(price, 20, 20)],
             "auction_ids": []}
            for name, price in catalogue.items()]
    fa.store_snapshot(conn, 110, "eu", rows, None)
    for name, item_id in ids.items():
        conn.execute("INSERT INTO items(item_id, name) VALUES(?, ?) "
                     "ON CONFLICT(item_id) DO UPDATE SET name = excluded.name",
                     (item_id, name))
    conn.commit()

    summary = fa.export_site(conn, out, history_days=30)
    written = sorted(os.listdir(mdir))
    check("the craft gets a margin file", f"{ids[made]}.json" in written, True)
    check("the summary counts the series it wrote",
          summary["margin_series"], len(written))
    check("and the points in them", summary["margin_points"] >= len(written),
          True)
    body = _mj.load(open(os.path.join(mdir, f"{ids[made]}.json")))
    check("the file names its craft", body["name"], made)
    check("a point is time, cost, net and vanished",
          len(body["points"][0]), 4)

    # A file for a craft the book no longer prices must not linger serving
    # last week's margin for ever.
    stale = os.path.join(mdir, "999999.json")
    open(stale, "w").write("{}")
    fa.export_site(conn, out, history_days=30)
    check("a margin file nobody writes any more is removed",
          os.path.exists(stale), False)
    check("the ones still written survive",
          os.path.exists(os.path.join(mdir, f"{ids[made]}.json")), True)

    conn.close()


# Every helper call has to match its definition. The workflow runs each step
# with `|| echo ... continuing`, so a TypeError inside a command is swallowed
# and the pull looks green while doing nothing — which is exactly how the icon
# step shipped broken.
import ast as _ast

_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "forever_ah.py"), encoding="utf-8").read()
_tree = _ast.parse(_src)
_defs = {n.name: n for n in _ast.walk(_tree)
         if isinstance(n, _ast.FunctionDef)}
_bad = []
for _node in _ast.walk(_tree):
    if not isinstance(_node, _ast.Call):
        continue
    _name = getattr(_node.func, "id", None)
    if _name not in _defs or _name.startswith("cmd_"):
        continue
    if any(isinstance(a, _ast.Starred) for a in _node.args) or _node.keywords:
        continue                      # unpacked or keyword: not checkable here
    _spec = _defs[_name].args
    _required = len(_spec.args) - len(_spec.defaults)
    if _spec.vararg or _spec.kwonlyargs:
        continue
    if not (_required <= len(_node.args) <= len(_spec.args)):
        _bad.append(f"{_name}({len(_node.args)} given, "
                    f"{_required}-{len(_spec.args)} wanted)")
check("every internal call matches its definition", _bad, [])


# ------------------------------------------------------------------------------
# disenchanting
# ------------------------------------------------------------------------------

_de = fa.load_disenchant_table()
check("disenchant table loads", _de is not None, True)
check("table says what it is keyed on", _de["keyed_on"], "item_level")
check("table carries its provenance", bool(_de["source"]["client_table"]), True)

# Shares must sum to one, or an expected value is short of what the item
# really returns. The low band has no shard, so its third share is zero.
_sums = []
for _b in _de["green"]:
    for _k in ("armor_shares", "weapon_shares"):
        _p = round(sum(_b[_k]), 6)
        if _p != 1.0:
            _sums.append(f'{_b["lo"]}-{_b["hi"]} {_k}: {_p}')
    if _b["shard"] is None and _b["armor_shares"][2] != 0:
        _sums.append(f'{_b["lo"]}-{_b["hi"]}: a share for a shard it has not got')
check("every green band's shares sum to one", _sums, [])

# Bands must not overlap or the first match silently wins, and must not
# leave a hole an item could fall through.
_gaps = []
for _k in ("green", "blue", "epic"):
    _seen = sorted((b["lo"], b["hi"]) for b in _de[_k])
    for _i in range(1, len(_seen)):
        if _seen[_i][0] != _seen[_i - 1][1] + 1:
            _gaps.append(f'{_k}: {_seen[_i-1]} then {_seen[_i]}')
check("bands run on without overlap or hole", _gaps, [])

# The id lists are the client's refusals, and the counts are stated by the
# source they were built from. A short read here would quietly re-admit
# wands and relics to the board.
check("blocked list reads whole",
      len(fa.de_id_set(_de["blocked"])), 2524)
check("nature list reads whole",
      len(fa.de_id_set(_de["nature"]["ids"])), 212)
check("a wand is blocked", 11287 in fa.de_id_set(_de["blocked"]), True)

_blocked = fa.de_id_set(_de["blocked"])

# The gate: only worn and wielded gear of a covered level, never the
# client's refusals.
def _can(q, cls, sub, ilvl, slot, iid=None):
    return fa.can_disenchant(_de, q, cls, sub, ilvl, slot, iid, _blocked)

check("green chest is covered", _can("UNCOMMON", "Armor", "Cloth", 65, "CHEST"), True)
check("epic shield is covered", _can("EPIC", "Armor", "Shield", 61, "SHIELD"), True)
check("recipe is refused", _can("EPIC", "Recipe", None, 62, "NON_EQUIP"), False)
check("bag is refused", _can("EPIC", "Container", "Soul Bag", 65, "BAG"), False)
check("arrows are refused", _can("EPIC", "Projectile", "Arrow", 65, "AMMO"), False)
check("shirt is refused", _can("UNCOMMON", "Armor", "Cloth", 30, "SHIRT"), False)
check("tabard is refused", _can("UNCOMMON", "Armor", "Cloth", 30, "TABARD"), False)
check("fishing pole is refused",
      _can("UNCOMMON", "Weapon", "Fishing Pole", 30, "TWO_HAND"), False)
check("cosmetic armour is refused",
      _can("UNCOMMON", "Armor", "Cosmetic", 30, "CHEST"), False)
check("a blocked id is refused",
      _can("UNCOMMON", "Weapon", "Wand", 15, "RANGED", 11287), False)
check("common quality is not disenchanted",
      _can("COMMON", "Armor", "Cloth", 30, "CHEST"), False)
check("below the floor is refused", _can("UNCOMMON", "Armor", "Cloth", 4, "CHEST"), False)
check("an epic below the epic floor is refused",
      _can("EPIC", "Armor", "Cloth", 30, "CHEST"), False)
check("a green at that level is not",
      _can("UNCOMMON", "Armor", "Cloth", 30, "CHEST"), True)
check("no item level is refused", _can("UNCOMMON", "Armor", "Cloth", None, "CHEST"), False)
check("no slot known is refused", _can("UNCOMMON", "Armor", "Cloth", 30, None), False)

# Armour and weapons differ, and in two bands not even in the same essence.
_ya, _na = fa.disenchant_yields(_de, "UNCOMMON", "Armor", 58)
_yw, _nw = fa.disenchant_yields(_de, "UNCOMMON", "Weapon", 58)
check("armour is mostly dust", _ya[0]["p"], 0.775)
check("a weapon of that level is mostly essence", _yw[1]["p"], 0.75)
check("the shard at the top is thin, not a twentieth", _ya[2]["p"], 0.025)
check("a green needs its dust and essence priced", _na, 2)

_a25, _ = fa.disenchant_yields(_de, "UNCOMMON", "Armor", 25)
_w25, _ = fa.disenchant_yields(_de, "UNCOMMON", "Weapon", 25)
check("armour of 21-25 gives an astral essence",
      _a25[1]["name"], "Lesser Astral Essence")
check("a weapon of 21-25 gives a magic essence instead",
      _w25[1]["name"], "Greater Magic Essence")

# Forever's own band: a blue of 5-20 disenchants as a green does.
_b10, _ = fa.disenchant_yields(_de, "RARE", "Armor", 10)
check("a low blue gives what a green gives", len(_b10), 2)
check("and the green's dust with it", _b10[0]["name"], "Strange Dust")
_b40, _n40 = fa.disenchant_yields(_de, "RARE", "Armor", 40)
check("a blue above that is one shard", _b40[0]["name"], "Large Glowing Shard")
check("a shard every time", _b40[0]["p"], 1.0)
check("and it must be priced", _n40, 1)

# Epics are not all crystal, which is the number that decides whether
# breaking a crafted epic pays.
_e61, _ = fa.disenchant_yields(_de, "EPIC", "Armor", 61)
check("an epic is mostly a crystal", _e61[0]["name"], "Nexus Crystal")
check("but only three times in four", _e61[0]["p"], 0.75)
check("and shards the rest", _e61[1]["name"], "Large Brilliant Shard")
check("the two outcomes are all of them",
      round(_e61[0]["p"] + _e61[1]["p"], 6), 1.0)

# The Hyjal and Barrow Deeps epics carry one more.
_nature = fa.de_id_set(_de["nature"]["ids"])
_nid = sorted(_nature)[0]
_ynat, _ = fa.disenchant_yields(_de, "EPIC", "Armor", 61, _nid, _nature)
check("a nature epic gives one more", len(_ynat), 3)
check("and it is the essence of nature",
      _ynat[2]["name"], _de["nature"]["name"])

# Expected value: chance times units times the lowest buyout, net of cut.
_by = {
    16204: {"item_id": 16204, "min": 10000},
    16203: {"item_id": 16203, "min": 20000},
    14344: {"item_id": 14344, "min": 100000},
}
_ev = fa.disenchant_ev(_ya, _na, _by)
# 0.775*1.5*10000 + 0.20*1.5*20000 + 0.025*1*100000
check("gross expected value", _ev["gross"], int(round(0.775 * 1.5 * 10000
                                                      + 0.20 * 1.5 * 20000
                                                      + 0.025 * 100000)))
check("net takes the auction cut",
      _ev["net"], int(round(_ev["gross"] * 0.95)))
check("nothing unpriced", _ev["unpriced"], [])
check("no yields is no value", fa.disenchant_ev(None, 2, _by), None)

# An unpriced shard is rare enough to count as nothing; an unpriced dust
# is not, and says so.
_noshard = fa.disenchant_ev(_ya, _na, {k: v for k, v in _by.items() if k != 14344})
check("an unpriced shard does not spoil the row", _noshard["unpriced"], [])
check("and simply counts nothing",
      _noshard["gross"], int(round(0.775 * 1.5 * 10000 + 0.20 * 1.5 * 20000)))
_nodust = fa.disenchant_ev(_ya, _na, {14344: _by[14344]})
check("an unpriced dust is named", "Illusion Dust" in _nodust["unpriced"], True)

# Rows: the gate again over a board, and the ordering.
_rows = [
    {"item_id": 10, "name": "Green Chest", "quality": "UNCOMMON",
     "kind": "Armor \u00b7 Cloth", "slot": "CHEST", "ilvl": 58,
     "min": 1000, "quantity": 1, "listings": 1, "icon": None},
    {"item_id": 11, "name": "A Pattern", "quality": "EPIC",
     "kind": "Recipe \u00b7 Tailoring", "slot": "NON_EQUIP", "ilvl": 62,
     "min": 1000, "quantity": 1, "listings": 1, "icon": None},
    {"item_id": 11287, "name": "Lesser Magic Wand", "quality": "UNCOMMON",
     "kind": "Weapon \u00b7 Wand", "slot": "RANGED", "ilvl": 15,
     "min": 10, "quantity": 1, "listings": 1, "icon": None},
    {"item_id": 12, "name": "Dear Chest", "quality": "UNCOMMON",
     "kind": "Armor \u00b7 Cloth", "slot": "CHEST", "ilvl": 58,
     "min": 900000, "quantity": 1, "listings": 1, "icon": None},
]
_out = fa.disenchant_rows(_de, _rows, _by)
check("only gear the client breaks is listed",
      [r["name"] for r in _out], ["Green Chest", "Dear Chest"])
check("cheapest shows the widest spread", _out[0]["name"], "Green Chest")
check("spread is worth less the asking price",
      _out[0]["profit"], _ev["net"] - 1000)
check("a dear one shows a loss", _out[1]["profit"] < 0, True)
check("margin is against what you pay",
      _out[0]["margin"], round(100 * _out[0]["profit"] / 1000, 1))
check("the band is reported", _out[0]["band"], "56-60")
check("no table is no rows", fa.disenchant_rows(None, _rows, _by), [])


# ------------------------------------------------------------------------------
# judging a material's reading before an expected value is built on it
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as tmp:
    _c = fa.open_db(os.path.join(tmp, "de.sqlite3"))

    def _hist(item_id, series, t0=1_700_000_000):
        """series: [(min_unit_price, listings), ...] oldest first."""
        for n, (mn, lots) in enumerate(series):
            _c.execute("INSERT INTO snapshots(house_id, region, taken_at, "
                       "  item_count) VALUES(?, ?, ?, ?)",
                       (113, "eu", t0 + n * 3600, 1))
            sid = _c.execute("SELECT id FROM snapshots ORDER BY id DESC "
                             "LIMIT 1").fetchone()["id"]
            _c.execute("INSERT INTO prices(snapshot_id, item_id, "
                       "  min_unit_price, market_price, median_price, "
                       "  quantity, listings) VALUES(?, ?, ?, ?, ?, ?, ?)",
                       (sid, item_id, mn, mn, mn, lots * 10, lots))
        _c.commit()
        return fa.latest_snapshot(_c)

    # Steady for a day, then the book empties and the low jumps with it.
    _snap = _hist(1, [(2300, 200)] * 23 + [(9891, 63)])
    _j = fa.de_material_prices(_c, [1], _snap)[1]
    check("a refill is recognised", _j["suspect"], True)
    check("and the median stands in for it", _j["price"], 2300)
    check("the reading itself is still reported", _j["latest"], 9891)
    check("along with what the book usually is", _j["median_lots"], 200)

    # A real move: the price runs up but the book is as deep as ever. That
    # must come through, or the view would lag every genuine rally.
    _snap = _hist(2, [(2300, 200)] * 23 + [(9891, 200)])
    _j = fa.de_material_prices(_c, [2], _snap)[2]
    check("a real move is not set aside", _j["suspect"], False)
    check("and the new price is used", _j["price"], 9891)

    # A quiet hour: the book thins but the price holds. Also fine.
    _snap = _hist(3, [(2300, 200)] * 23 + [(2350, 40)])
    _j = fa.de_material_prices(_c, [3], _snap)[3]
    check("a thin book alone is not enough", _j["suspect"], False)
    check("and its price is used", _j["price"], 2350)

    # A collapse is as wrong as a spike, and in the direction that makes a
    # row look like a bargain rather than a fortune.
    _snap = _hist(4, [(2300, 200)] * 23 + [(400, 50)])
    _j = fa.de_material_prices(_c, [4], _snap)[4]
    check("a collapse is recognised too", _j["suspect"], True)
    check("and is replaced by the median", _j["price"], 2300)

    # Too little history to judge against: take the reading as it comes
    # rather than invent a verdict from three points.
    _snap = _hist(5, [(2300, 200)] * 2 + [(9891, 20)])
    _j = fa.de_material_prices(_c, [5], _snap)[5]
    check("too few readings to judge", _j["suspect"], False)
    check("so the reading stands", _j["price"], 9891)
    check("and it says how little it had", _j["readings"], 3)

    check("an item with no history at all is absent",
          fa.de_material_prices(_c, [999], _snap), {})
    check("nothing asked for is nothing judged",
          fa.de_material_prices(_c, [], _snap), {})

# The judged price flows into the expected value, and the row says which
# material it had to set aside rather than swapping it silently.
_ys, _nd = fa.disenchant_yields(_de, "UNCOMMON", "Armor", 58)
_judged = {
    16204: {"price": 2300, "latest": 9891, "suspect": True},
    16203: {"price": 20000, "latest": 20000, "suspect": False},
    14344: {"price": 100000, "latest": 100000, "suspect": False},
}
_gev = fa.disenchant_ev(_ys, _nd, _judged)
check("the stood-in price is the one used",
      _gev["yields"][0]["unit"], 2300)
check("the row names what it set aside", _gev["set_aside"], ["Illusion Dust"])
check("and keeps the reading it rejected",
      _gev["yields"][0]["latest"], 9891)
check("a material it trusted is not flagged",
      "suspect" in _gev["yields"][1], False)
check("nothing set aside reads empty",
      fa.disenchant_ev(_ys, _nd, _by)["set_aside"], [])


# ------------------------------------------------------------------------------
# what the 24h and 7d figures are measured against
# ------------------------------------------------------------------------------

# Market against market: the going rate now against the going rate then,
# like for like. A lowest buyout is one seller, so reading it against an
# old market would mix that seller's undercutting into a figure meant to
# describe the item. The bases only differ when min and market differ,
# which is why this fixture keeps them well apart.
with tempfile.TemporaryDirectory() as _btmp:
    _bconn = fa.open_db(os.path.join(_btmp, "basis.sqlite3"))

    def _reading(mn, mk, when):
        _r = [{"item_id": 13463, "min_unit_price": mn, "market_price": mk,
               "median_price": mk, "quantity": 500, "listings": 10,
               "bid_only": 0, "tl_short": 0, "tl_medium": 0, "tl_long": 0,
               "tl_very_long": 0, "depth": [(mn, 500, 500)],
               "auction_ids": []}]
        _sid = fa.store_snapshot(_bconn, 110, "eu", _r, None)
        _bconn.execute("UPDATE snapshots SET taken_at = ? WHERE id = ?",
                       (when, _sid))
        _bconn.commit()

    _bnow = int(time.time())
    # A week ago the market was 100g, a day ago 200g, now 400g. The low
    # sits well under it throughout and moves on its own path.
    _reading(10000, 1000000, _bnow - 7 * 86400)
    _reading(20000, 2000000, _bnow - 86400)
    _reading(50000, 4000000, _bnow)

    _brows = fa.item_rows(_bconn, fa.latest_snapshot(_bconn, 110), [13463])
    check("24h change is market against market", _brows[0]["change_24h"], 100.0)
    check("7d change is market against market", _brows[0]["change_7d"], 300.0)
    # The low against the old market reads -97.5%, the low against the old
    # low +150%. Both have been the rule here at some point; neither is now.
    check("not the low against the old market",
          round(_brows[0]["change_24h"], 1) == round(fa.pct(50000, 2000000), 1),
          False)
    check("not the low against the old low",
          round(_brows[0]["change_24h"], 1) == round(fa.pct(50000, 20000), 1),
          False)
    check("the low is still reported beside it", _brows[0]["min"], 50000)
    check("and the market it was measured on", _brows[0]["market"], 4000000)


# ------------------------------------------------------------------------------
# an answer about the item, versus the server declining to answer
# ------------------------------------------------------------------------------

# Every status used to arrive as a plain ApiError, so a lookup refused under
# load was recorded as "Blizzard has no such item" and never asked again.
# That is how thousands of real items ended up nameless after a backfill ran
# into rate limiting. Only a 404 says anything about the item.
import io as _io
import urllib.error as _ue
import urllib.request as _ur

check("only a 404 is an answer about the item", set(fa.ABSENT_STATUS), {404})

def _raises(code):
    def boom(req, **kw):
        raise _ue.HTTPError(req.full_url if hasattr(req, "full_url") else "u",
                            code, "nope", {}, _io.BytesIO(b"{}"))
    return boom

_real_urlopen = _ur.urlopen
try:
    for _code, _want, _why in ((404, False, "a 404 retires the item"),
                               (429, True, "a rate limit does not"),
                               (500, True, "nor a server error"),
                               (503, True, "nor an outage"),
                               (502, True, "nor a bad gateway")):
        _ur.urlopen = _raises(_code)
        try:
            fa._request("https://example.invalid/x")
            _got = None
        except fa.TransientError:
            _got = True
        except fa.ApiError:
            _got = False
        check(_why, _got, _want)
finally:
    _ur.urlopen = _real_urlopen

# A transient failure must leave no trace on the item, or the next run will
# skip it; only a real absence writes a checked_at.
check("TransientError is still an ApiError",
      issubclass(fa.TransientError, fa.ApiError), True)


# ------------------------------------------------------------------------------
# putting failed lookups back in the queue, reversibly
# ------------------------------------------------------------------------------

with tempfile.TemporaryDirectory() as _rtmp:
    _rc = fa.open_db(os.path.join(_rtmp, "recheck.sqlite3"))
    # three nameless items that were asked and refused, one good one, and
    # one already in the queue.
    _rc.executemany(
        "INSERT INTO items(item_id, name, checked_at) VALUES(?, ?, ?)",
        [(1, None, 1000), (2, "", 1000), (3, None, 2000),
         (4, "Dreamfoil", 1000), (5, None, None)])
    _rc.commit()

    _label, _n = fa.recheck_names(_rc, "t1")
    check("every refused lookup goes back in the queue", _n, 3)
    check("the label is the one asked for", _label, "t1")
    _q = [r[0] for r in _rc.execute(
        "SELECT item_id FROM items WHERE checked_at IS NULL ORDER BY item_id")]
    check("and they are the ones queued", _q, [1, 2, 3, 5])
    check("a resolved item is left alone",
          _rc.execute("SELECT checked_at FROM items WHERE item_id=4"
                      ).fetchone()[0], 1000)
    check("what was cleared is saved first",
          _rc.execute("SELECT COUNT(*) FROM items_backup WHERE label='t1'"
                      ).fetchone()[0], 3)

    # Something resolves in the meantime; a revert still puts back exactly
    # what was taken, which is the point of saving it.
    _rc.execute("UPDATE items SET name='Found It', checked_at=9999 "
                "WHERE item_id=1")
    _rc.commit()
    _back = fa.revert_recheck(_rc, "t1")
    check("the revert restores every saved row", _back, 3)
    check("including one that had since changed",
          _rc.execute("SELECT name, checked_at FROM items WHERE item_id=1"
                      ).fetchone()[:2], (None, 1000))
    check("an untouched item is still untouched",
          _rc.execute("SELECT name FROM items WHERE item_id=4"
                      ).fetchone()[0], "Dreamfoil")
    check("an item never in the backup keeps its place in the queue",
          _rc.execute("SELECT checked_at FROM items WHERE item_id=5"
                      ).fetchone()[0], None)
    check("reverting a label that was never saved does nothing",
          fa.revert_recheck(_rc, "nope"), 0)

    _l2, _n2 = fa.recheck_names(_rc, "t2", limit=2)
    check("a limit is respected", _n2, 2)
    check("nothing left to recheck reports nothing",
          fa.recheck_names(fa.open_db(os.path.join(_rtmp, "empty.sqlite3")),
                           "t3")[1], 0)



# ------------------------------------------------------------------------------
# a recipe is priced by what it makes, not by what it is called
# ------------------------------------------------------------------------------

# "Transmute: Arcanite" is a spell; "Arcanite Bar" is the thing with a price.
# Pricing by the recipe's name found nothing on the house, reported the craft
# as unsellable, and the view that hides recipes which do not pay hid every
# transmute in the game.
_mk_book = {"profession": "Test", "ah_cut": 0.05, "recipes": [
    {"name": "Transmute: Widget", "makes": "Widget Bar", "skill": 275,
     "reagents": [["Widget Ore", 1]], "learned": "Vendor",
     "confidence": "sourced"},
    {"name": "Widget Flask", "skill": 300, "reagents": [["Widget Ore", 2]],
     "learned": "Trainer", "confidence": "sourced"},
]}
_mk_by_name = {
    "widget ore":  {"item_id": 1, "market": 100, "min": 100,
                    "quantity": 50, "listings": 50},
    "widget bar":  {"item_id": 2, "market": 900, "min": 1000,
                    "quantity": 9, "listings": 9},
    "widget flask": {"item_id": 3, "market": 400, "min": 500,
                     "quantity": 4, "listings": 4},
}
_mk = fa.price_recipe_book(_mk_book, _mk_by_name, {})
_mk_rows = {r["name"]: r for r in _mk["recipes"]}

check("a transmute is priced by the bar it makes",
      _mk_rows["Transmute: Widget"]["sells"], 1000)
check("and carries that item's id, so its chart is its own",
      _mk_rows["Transmute: Widget"]["id"], 2)
check("and books the profit net of the cut",
      _mk_rows["Transmute: Widget"]["profit"], int(round(1000 * 0.95)) - 100)
check("a recipe named after its own output still works",
      _mk_rows["Widget Flask"]["sells"], 500)
check("a transmute is not reported unsellable",
      _mk_rows["Transmute: Widget"]["profit"] is None, False)


# ------------------------------------------------------------------------------
# items Blizzard will not describe
# ------------------------------------------------------------------------------

_wh = fa.load_wowhead_items()
check("the fallback file loads", len(_wh) > 250, True)
check("an epic world drop is in it", _wh[14553]["name"], "Sash of Mercy")
check("with its item level", _wh[14553]["ilvl"], 61)
check("its quality", _wh[14553]["quality"], "EPIC")
check("its kind", _wh[14553]["kind"], "Armor \u00b7 Leather")
check("and the slot the disenchant gate reads", _wh[14553]["slot"], "WAIST")
check("a weapon's subclass maps too",
      _wh[944]["kind"], "Weapon \u00b7 Staves")
check("a fishing pole is recognisable as one",
      _wh[285094]["kind"], "Weapon \u00b7 Fishing Pole")
check("an item with no subclass keeps just its class",
      _wh[3475]["kind"], "Armor")
check("a missing file is simply no fallback",
      fa.load_wowhead_items("/nonexistent/items.txt"), {})

# The fallback fills a hole; it never speaks over Blizzard.
with tempfile.TemporaryDirectory() as _ftmp:
    _fc = fa.open_db(os.path.join(_ftmp, "fallback.sqlite3"))
    _fr = [{"item_id": 14553, "min_unit_price": 100, "market_price": 100,
            "median_price": 100, "quantity": 1, "listings": 1, "bid_only": 0,
            "tl_short": 0, "tl_medium": 0, "tl_long": 0, "tl_very_long": 0,
            "depth": [(100, 1, 1)], "auction_ids": []},
           {"item_id": 99999, "min_unit_price": 100, "market_price": 100,
            "median_price": 100, "quantity": 1, "listings": 1, "bid_only": 0,
            "tl_short": 0, "tl_medium": 0, "tl_long": 0, "tl_very_long": 0,
            "depth": [(100, 1, 1)], "auction_ids": []}]
    fa.store_snapshot(_fc, 110, "eu", _fr, None)
    # Blizzard knows the second one and not the first.
    _fc.execute("INSERT INTO items(item_id, name, checked_at) VALUES(?, ?, ?)",
                (99999, "Blizzard's Own Name", 1))
    _fc.commit()
    _frows = {r["item_id"]: r for r in
              fa.item_rows(_fc, fa.latest_snapshot(_fc, 110))}
    check("a hole is filled from the fallback",
          _frows[14553]["name"], "Sash of Mercy")
    check("and the row says where it came from",
          _frows[14553]["from_wowhead"], True)
    check("the fallback supplies the item level too",
          _frows[14553]["ilvl"], 61)
    check("Blizzard's own name is not overwritten",
          _frows[99999]["name"], "Blizzard's Own Name")
    check("and that row is not marked",
          "from_wowhead" in _frows[99999], False)
    check("an item neither source knows is still a number",
          fa.item_rows(_fc, fa.latest_snapshot(_fc, 110), [99999],
                       fallback={})[0]["name"], "Blizzard's Own Name")

# The point of the item level and slot: these items can now be disenchanted.
_dtable = fa.load_disenchant_table()
_ys, _need = fa.disenchant_yields(_dtable, _wh[14553]["quality"], "Armor",
                                  _wh[14553]["ilvl"])
check("a filled-in epic reaches the disenchant table", bool(_ys), True)
check("and lands in the band its item level says",
      fa.de_tier(_dtable["epic"], _wh[14553]["ilvl"])["lo"], 61)


print(f"{checks} checks run")
if failures:
    print(f"\n{len(failures)} FAILURES:")
    for f in failures:
        print("  -", f)
    sys.exit(1)
print("all passed")
