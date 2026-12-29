#!/usr/bin/env python3
"""
forever_ah — auction house history for WoW: Forever, from Blizzard's own API.

Pulls a whole auction house, reduces it to one row per item, and appends a
timestamped snapshot to a SQLite database. Run it hourly from cron or Task
Scheduler and you accumulate real price and quantity history with no game
client involved.

Data source: Blizzard Game Data API, namespace dynamic-forever-{region}.
Auction houses live under rulesets rather than realms:

    /data/wow/ruleset/index
    /data/wow/ruleset/{ruleset}/auctions/            <- trailing slash required
    /data/wow/ruleset/{ruleset}/auctions/{house}
    /data/wow/ruleset/{ruleset}/auctions/{house}/commodities

Every ruleset currently exposes the same houses with identical auctions, so one
house fetch covers your faction regardless of which ruleset path you use.

Setup:
    1. Register an app at https://develop.battle.net/access/clients
    2. export BNET_CLIENT_ID=...  BNET_CLIENT_SECRET=...
    3. python3 forever_ah.py houses          # find your house id
    4. python3 forever_ah.py pull --house 113
    5. cron it hourly

Stdlib only. No pip install.
"""

import argparse
import base64
import gzip
from email.utils import parsedate_to_datetime
import http.client
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

OAUTH_HOST = "https://oauth.battle.net/token"
API_HOST = "https://{region}.api.blizzard.com"
USER_AGENT = "forever-ah/1.0 (personal price history)"

DEFAULT_DB = os.path.expanduser("~/.forever_ah.sqlite3")
DEFAULT_REGION = "eu"
DEFAULT_RULESET = 1          # 1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP

# Share of the cheapest units averaged into the "market" price. TSM-style
# weighting: the very lowest buyout is noisy and easily baited, so the
# quantity-weighted average of the cheapest slice is the more honest number.
MARKET_SLICE = 0.15


# ------------------------------------------------------------------------------
# http
# ------------------------------------------------------------------------------

class ApiError(RuntimeError):
    pass


class TransientError(ApiError):
    """The server never gave a verdict about the thing being asked for.

    A subclass of ApiError so existing handlers are unaffected, but worth
    telling apart where a failure gets recorded. A 404 means an item is
    genuinely absent and should never be asked for again; a dropped
    connection means nothing at all, and recording it as a miss would lose
    the item permanently.

    A throttle or a server error is the same kind of nothing. Every status
    used to arrive here as a plain ApiError, so a lookup refused under load
    was written down as "Blizzard has no such item" and never asked again —
    which is how thousands of perfectly real items ended up nameless after
    a long backfill ran into rate limiting.
    """


# Only a 404 is an answer about the item. Everything else is the server
# declining to answer, so the item keeps its place in the queue.
ABSENT_STATUS = frozenset({404})


# One retry, because a truncated body is usually the connection and not the
# server. Beyond that the caller decides, since the right answer differs
# between a snapshot pull and a name lookup.
_RETRYABLE = (http.client.IncompleteRead, http.client.HTTPException,
              ConnectionError, TimeoutError, ValueError)


def _request(url, headers=None, data=None, timeout=120, _retry=True):
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Accept-Encoding", "gzip")
    for k, v in (headers or {}).items():
        req.add_header(k, v)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return resp.status, resp.headers, raw
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return 304, exc.headers, b""
        try:
            body = exc.read()[:400]
        except Exception:
            body = b"<unreadable>"
        if exc.code not in ABSENT_STATUS:
            raise TransientError(
                f"HTTP {exc.code} for {url}: {body!r}") from exc
        raise ApiError(f"HTTP {exc.code} for {url}: {body!r}") from exc
    except urllib.error.URLError as exc:
        if _retry:
            time.sleep(1)
            return _request(url, headers, data, timeout, _retry=False)
        raise TransientError(f"cannot reach {url}: {exc.reason}") from exc
    except _RETRYABLE as exc:
        # Raised out of resp.read() or gzip, after the status line was already
        # accepted, so none of the handlers above see it.
        if _retry:
            time.sleep(1)
            return _request(url, headers, data, timeout, _retry=False)
        raise TransientError(f"broken response from {url}: {exc!r}") from exc


def get_token(client_id, client_secret):
    """Client-credentials flow. Tokens last ~24h; we just fetch one per run."""
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
    status, _, raw = _request(
        OAUTH_HOST,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=body,
    )
    if status != 200:
        raise ApiError(f"token request returned {status}")
    return json.loads(raw)["access_token"]


def api_get(path, token, region, namespace, if_modified_since=None):
    """GET a Game Data path. Returns (payload_or_None, last_modified).

    payload is None when the server answers 304 Not Modified, which is the
    normal case when polling more often than the data refreshes.
    """
    base = API_HOST.format(region=region)
    sep = "&" if "?" in path else "?"
    url = f"{base}{path}{sep}" + urllib.parse.urlencode({
        "namespace": namespace,
        "locale": "en_GB",
    })
    headers = {"Authorization": f"Bearer {token}"}
    if if_modified_since:
        headers["If-Modified-Since"] = if_modified_since

    status, resp_headers, raw = _request(url, headers=headers)
    if status == 304:
        return None, if_modified_since
    return json.loads(raw), resp_headers.get("Last-Modified")


# ------------------------------------------------------------------------------
# reduction
# ------------------------------------------------------------------------------

def market_price(units):
    """Quantity-weighted average price of the cheapest MARKET_SLICE of units.

    `units` is a list of (unit_price, quantity), any order. Returns an integer
    in copper, or None when there is nothing listed.

    The slice is computed on units, not on listings, so one seller with 400
    stacked herbs carries the weight their volume deserves rather than counting
    the same as a single-item listing.
    """
    rows = sorted((p, q) for p, q in units if p > 0 and q > 0)
    if not rows:
        return None

    total_units = sum(q for _, q in rows)
    take = max(1, int(total_units * MARKET_SLICE))

    spent = 0
    counted = 0
    for price, qty in rows:
        if counted >= take:
            break
        use = min(qty, take - counted)
        spent += price * use
        counted += use

    return spent // counted if counted else None


TIME_LEFT_BUCKETS = ("SHORT", "MEDIUM", "LONG", "VERY_LONG")


def _blank():
    return {
        "units": [],          # (unit_price, quantity) per priced auction
        "listings": 0,
        "quantity": 0,
        "bid_only": 0,
        "time_left": {b: 0 for b in TIME_LEFT_BUCKETS},
        "auction_ids": [],
    }


def reduce_auctions(payload, keep_ids=False):
    """Collapse an item-auctions payload into {item_id: row}.

    Item auctions carry a bid/buyout for the whole lot, so the per-unit price is
    buyout / quantity. Auctions with no buyout are bid-only: a bid is not a
    price you can pay, so they are counted as listings and tracked separately
    but kept out of pricing.

    `auctions` is absent on empty houses, so .get() is load-bearing here.
    """
    per_item = {}

    for auc in payload.get("auctions") or []:
        item = auc.get("item") or {}
        item_id = item.get("id")
        if not item_id:
            continue

        row = per_item.setdefault(item_id, _blank())
        qty = auc.get("quantity") or 0
        row["listings"] += 1
        row["quantity"] += qty

        tl = auc.get("time_left")
        if tl in row["time_left"]:
            row["time_left"][tl] += 1

        if keep_ids and auc.get("id"):
            row["auction_ids"].append(auc["id"])

        buyout = auc.get("buyout")
        if not buyout or qty <= 0:
            row["bid_only"] += 1
            continue

        row["units"].append((buyout // qty, qty))

    return per_item


def reduce_commodities(payload, keep_ids=False):
    """Collapse a commodities payload into {item_id: row}.

    Commodities are already per-unit priced, which is why they need their own
    branch rather than being folded into the item-auction path.
    """
    per_item = {}

    for auc in payload.get("auctions") or []:
        item = auc.get("item") or {}
        item_id = item.get("id") if isinstance(item, dict) else item
        unit = auc.get("unit_price")
        qty = auc.get("quantity") or 0
        if not item_id or not unit or qty <= 0:
            continue

        row = per_item.setdefault(item_id, _blank())
        row["listings"] += 1
        row["quantity"] += qty
        row["units"].append((unit, qty))

        tl = auc.get("time_left")
        if tl in row["time_left"]:
            row["time_left"][tl] += 1

        if keep_ids and auc.get("id"):
            row["auction_ids"].append(auc["id"])

    return per_item


def merge(*maps):
    """Merge per-item maps. An item can appear in both payloads of one house."""
    out = {}
    for m in maps:
        for item_id, row in m.items():
            dst = out.setdefault(item_id, _blank())
            dst["units"].extend(row["units"])
            dst["listings"] += row["listings"]
            dst["quantity"] += row["quantity"]
            dst["bid_only"] += row.get("bid_only", 0)
            dst["auction_ids"].extend(row.get("auction_ids", []))
            for b, n in row.get("time_left", {}).items():
                dst["time_left"][b] = dst["time_left"].get(b, 0) + n
    return out


# The ladder keeps this many distinct price points; anything above them is
# folded into one final row. Export marks that row so the site can say so
# rather than showing it as a wall of stock at a single price.
DEPTH_LEVELS = 12


def ladder(units, levels):
    """Collapse units into the cheapest `levels` distinct price points.

    Returns [(unit_price, qty_at_that_price, cumulative_qty), ...] ascending.
    This is the order book depth: how many units sit at each price, and how
    many you would sweep up buying everything to that price.

    Everything above the last level is folded into a final row, so the
    cumulative total always reconciles with the item's quantity.
    """
    if not units:
        return []

    by_price = {}
    for price, qty in units:
        if price > 0 and qty > 0:
            by_price[price] = by_price.get(price, 0) + qty

    ordered = sorted(by_price.items())
    out, cumulative = [], 0

    for price, qty in ordered[:levels]:
        cumulative += qty
        out.append((price, qty, cumulative))

    rest = ordered[levels:]
    if rest:
        tail_qty = sum(q for _, q in rest)
        cumulative += tail_qty
        out.append((rest[0][0], tail_qty, cumulative))

    return out


def median_price(units):
    """Price of the median unit. Weighted by quantity, not by listing."""
    rows = sorted((p, q) for p, q in units if p > 0 and q > 0)
    if not rows:
        return None
    total = sum(q for _, q in rows)
    target, seen = total / 2.0, 0
    for price, qty in rows:
        seen += qty
        if seen >= target:
            return price
    return rows[-1][0]


def finalise(per_item, levels=DEPTH_LEVELS):
    """Turn raw per-item rows into the values we store."""
    rows = []
    for item_id, row in per_item.items():
        prices = [p for p, _ in row["units"]]
        tl = row.get("time_left", {})
        rows.append({
            "item_id": item_id,
            "min_unit_price": min(prices) if prices else None,
            "market_price": market_price(row["units"]),
            "median_price": median_price(row["units"]),
            "quantity": row["quantity"],
            "listings": row["listings"],
            "bid_only": row.get("bid_only", 0),
            "tl_short": tl.get("SHORT", 0),
            "tl_medium": tl.get("MEDIUM", 0),
            "tl_long": tl.get("LONG", 0),
            "tl_very_long": tl.get("VERY_LONG", 0),
            "depth": ladder(row["units"], levels),
            "auction_ids": row.get("auction_ids", []),
        })
    return rows


# ------------------------------------------------------------------------------
# storage
# ------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id            INTEGER PRIMARY KEY,
    house_id      INTEGER NOT NULL,
    region        TEXT    NOT NULL,
    taken_at      INTEGER NOT NULL,
    last_modified TEXT,
    item_count    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS prices (
    snapshot_id    INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    item_id        INTEGER NOT NULL,
    min_unit_price INTEGER,
    market_price   INTEGER,
    median_price   INTEGER,
    quantity       INTEGER NOT NULL,
    listings       INTEGER NOT NULL,
    bid_only       INTEGER NOT NULL DEFAULT 0,
    tl_short       INTEGER NOT NULL DEFAULT 0,
    tl_medium      INTEGER NOT NULL DEFAULT 0,
    tl_long        INTEGER NOT NULL DEFAULT 0,
    tl_very_long   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (snapshot_id, item_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_prices_item ON prices(item_id);

-- Order book depth: the cheapest N price points per item per snapshot.
-- level 0 is the cheapest. cum_quantity is the running total, so
-- "how many can I buy under 50s" is one row lookup rather than a sum.
CREATE TABLE IF NOT EXISTS depth (
    snapshot_id   INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    item_id       INTEGER NOT NULL,
    level         INTEGER NOT NULL,
    unit_price    INTEGER NOT NULL,
    quantity      INTEGER NOT NULL,
    cum_quantity  INTEGER NOT NULL,
    PRIMARY KEY (snapshot_id, item_id, level)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_depth_item ON depth(item_id);

-- Optional, experimental: auction ids per snapshot. Whether Blizzard keeps an
-- auction's id stable between snapshots is not documented, so this is here to
-- find out rather than to rely on.
CREATE TABLE IF NOT EXISTS auction_ids (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    auction_id  INTEGER NOT NULL,
    item_id     INTEGER NOT NULL,
    PRIMARY KEY (snapshot_id, auction_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS items (
    item_id        INTEGER PRIMARY KEY,
    name           TEXT,
    -- Blizzard's own figures, from the same static item record as the name,
    -- so they cost no extra requests. purchase_price is what a vendor charges
    -- IF one stocks the item; most items carry a non-zero figure and are sold
    -- by nobody, so it is a ceiling on vendor supply, not proof of it.
    -- sell_price is what any vendor pays you, and is always real: it is a
    -- hard floor under the auction house.
    purchase_price INTEGER,
    sell_price     INTEGER,
    stack          INTEGER,
    -- When the static record was last fetched. A 404 leaves name NULL, and
    -- this column is what stops those being retried every run.
    checked_at     INTEGER
);

CREATE TABLE IF NOT EXISTS watch (
    item_id INTEGER PRIMARY KEY,
    note    TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- What an item row held before a recheck cleared it, so putting thousands of
-- items back in the lookup queue can be undone without reaching for a release
-- backup and losing every price recorded since.
CREATE TABLE IF NOT EXISTS items_backup (
    label      TEXT    NOT NULL,
    saved_at   INTEGER NOT NULL,
    item_id    INTEGER NOT NULL,
    name       TEXT,
    checked_at INTEGER,
    PRIMARY KEY (label, item_id)
);

-- Recipes, so the tracker can price a craft against its reagents and tell you
-- when something trades below the cost of making the next one.
CREATE TABLE IF NOT EXISTS recipes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    product_id  INTEGER NOT NULL,
    product_qty INTEGER NOT NULL DEFAULT 1,
    profession  TEXT,
    skill       INTEGER
);

CREATE TABLE IF NOT EXISTS recipe_reagents (
    recipe_id    INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    item_id      INTEGER NOT NULL,
    quantity     INTEGER NOT NULL,
    -- Set for reagents bought from a vendor at a fixed price, in copper.
    -- A vendor reagent has no auction price to look up and never goes on sale.
    vendor_price INTEGER,
    PRIMARY KEY (recipe_id, item_id)
) WITHOUT ROWID;
"""


# Columns added after the first database was already in service. CREATE TABLE
# IF NOT EXISTS leaves an existing table alone, so new columns have to be
# added explicitly or every run would fail against the cached database.
# A tooltip is live server data: a hotfix can retune a flask without the item
# changing in any other way. Two weeks is far below the pace anything has
# actually changed at, and still costs only the drawn items.
TOOLTIP_MAX_AGE = 14 * 24 * 3600

MIGRATIONS = [
    ("items", "purchase_price", "INTEGER"),
    ("items", "sell_price", "INTEGER"),
    ("items", "stack", "INTEGER"),
    ("items", "checked_at", "INTEGER"),
    # Blizzard serves the icon from a second endpoint, so it is fetched
    # separately and only for items actually shown. icon_checked_at retires a
    # miss the same way checked_at does for names.
    ("items", "icon", "TEXT"),
    ("items", "icon_checked_at", "INTEGER"),
    # Blizzard's preview_item: the contents of the in-game tooltip. Kept as
    # the raw JSON so a later reader can take more out of it than the export
    # currently does, and scoped, like icons, to items a view draws.
    ("items", "preview", "TEXT"),
    ("items", "preview_checked_at", "INTEGER"),
    # Item level, which sits at the top of the item response rather than
    # inside preview_item, so it has to be kept separately. It is the key
    # a disenchant table is read by, together with quality and class.
    ("items", "ilvl", "INTEGER"),
    # Listings that vanished since the previous snapshot, and new ones that
    # appeared. A vanished auction either sold or expired, which cannot be
    # told apart one by one, but in aggregate this is the only demand signal
    # Blizzard's data allows: it publishes no sales. NULL where the previous
    # snapshot carried no ids, because unknown is not the same as none.
    ("prices", "gone", "INTEGER"),
    ("prices", "added", "INTEGER"),
]


def migrate(conn):
    """Add any column the schema has gained since this database was created."""
    for table, column, decl in MIGRATIONS:
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    conn.commit()


def open_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def meta_get(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def store_snapshot(conn, house_id, region, rows, last_modified):
    cur = conn.execute(
        "INSERT INTO snapshots(house_id, region, taken_at, last_modified, item_count) "
        "VALUES(?, ?, ?, ?, ?)",
        (house_id, region, int(time.time()), last_modified, len(rows)),
    )
    snap_id = cur.lastrowid

    conn.executemany(
        "INSERT INTO prices(snapshot_id, item_id, min_unit_price, market_price, "
        "median_price, quantity, listings, bid_only, tl_short, tl_medium, "
        "tl_long, tl_very_long) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(snap_id, r["item_id"], r["min_unit_price"], r["market_price"],
          r["median_price"], r["quantity"], r["listings"], r["bid_only"],
          r["tl_short"], r["tl_medium"], r["tl_long"], r["tl_very_long"])
         for r in rows],
    )

    conn.executemany(
        "INSERT INTO depth(snapshot_id, item_id, level, unit_price, quantity, "
        "cum_quantity) VALUES(?, ?, ?, ?, ?, ?)",
        [(snap_id, r["item_id"], lvl, price, qty, cum)
         for r in rows
         for lvl, (price, qty, cum) in enumerate(r["depth"])],
    )

    ids = [(snap_id, aid, r["item_id"])
           for r in rows for aid in r.get("auction_ids", [])]
    if ids:
        conn.executemany(
            "INSERT OR IGNORE INTO auction_ids(snapshot_id, auction_id, item_id) "
            "VALUES(?, ?, ?)", ids)
        record_churn(conn, snap_id, house_id, region)

    conn.commit()
    return snap_id


def record_churn(conn, snap_id, house_id, region):
    """Count listings that vanished and appeared since the previous snapshot.

    Blizzard publishes no sales. An auction that was there an hour ago and is
    gone now either sold or expired; the two cannot be separated one by one,
    but the aggregate is the closest thing to a demand curve this data has.

    Left NULL rather than zero when the previous snapshot holds no ids: a
    first run, or a gap, means unknown, and a zero there would read as a dead
    hour that never happened.
    """
    prev = conn.execute(
        "SELECT id FROM snapshots WHERE house_id = ? AND region = ? "
        "AND id < ? ORDER BY id DESC LIMIT 1",
        (house_id, region, snap_id)).fetchone()
    if not prev:
        return
    prev_id = prev["id"]
    if not conn.execute("SELECT 1 FROM auction_ids WHERE snapshot_id = ? "
                        "LIMIT 1", (prev_id,)).fetchone():
        return

    # One pass per direction over an indexed table beats pulling both id sets
    # into Python, which at a few hundred thousand listings is the difference
    # between a second and a minute.
    gone = {r["item_id"]: r["n"] for r in conn.execute(
        "SELECT item_id, COUNT(*) n FROM auction_ids a "
        "WHERE a.snapshot_id = ? AND NOT EXISTS ("
        "  SELECT 1 FROM auction_ids b WHERE b.snapshot_id = ? "
        "  AND b.auction_id = a.auction_id) GROUP BY item_id",
        (prev_id, snap_id))}
    added = {r["item_id"]: r["n"] for r in conn.execute(
        "SELECT item_id, COUNT(*) n FROM auction_ids a "
        "WHERE a.snapshot_id = ? AND NOT EXISTS ("
        "  SELECT 1 FROM auction_ids b WHERE b.snapshot_id = ? "
        "  AND b.auction_id = a.auction_id) GROUP BY item_id",
        (snap_id, prev_id))}

    # Every item priced in this snapshot gets a number, including the zeros:
    # an item nobody touched is a real observation, not a missing one.
    conn.executemany(
        "UPDATE prices SET gone = ?, added = ? "
        "WHERE snapshot_id = ? AND item_id = ?",
        [(gone.get(iid, 0), added.get(iid, 0), snap_id, iid)
         for iid in {r["item_id"] for r in conn.execute(
             "SELECT item_id FROM prices WHERE snapshot_id = ?", (snap_id,))}])


def prune(conn, keep_days):
    cutoff = int(time.time()) - keep_days * 86400
    stale = "(SELECT id FROM snapshots WHERE taken_at < ?)"
    for table in ("prices", "depth", "auction_ids"):
        conn.execute(f"DELETE FROM {table} WHERE snapshot_id IN {stale}", (cutoff,))
    conn.execute("DELETE FROM snapshots WHERE taken_at < ?", (cutoff,))
    conn.commit()


def prune_depth(conn, keep_snapshots):
    """Hold a short tail of the order book.

    Every query against depth is scoped to one snapshot id, and the export
    writes the ladder from the current one, so nothing reads past the newest.
    The rest is deliberate backup: half a day of raw ladders to fall back on,
    against the 87% of the database an unbounded tail was costing.
    """
    rows = conn.execute(
        "SELECT DISTINCT snapshot_id FROM depth "
        "ORDER BY snapshot_id DESC LIMIT ?", (keep_snapshots,)).fetchall()
    if not rows:
        return
    keep = [r["snapshot_id"] for r in rows]
    marks = ",".join("?" * len(keep))
    conn.execute(f"DELETE FROM depth WHERE snapshot_id NOT IN ({marks})", keep)
    conn.commit()


def prune_auction_ids(conn, keep_snapshots):
    """Auction ids are bulky and only useful for diffing against the previous
    snapshot, so keep a short tail rather than the whole history."""
    rows = conn.execute(
        "SELECT DISTINCT snapshot_id FROM auction_ids "
        "ORDER BY snapshot_id DESC LIMIT ?", (keep_snapshots,)).fetchall()
    if not rows:
        return
    keep = [r["snapshot_id"] for r in rows]
    placeholders = ",".join("?" * len(keep))
    conn.execute(
        f"DELETE FROM auction_ids WHERE snapshot_id NOT IN ({placeholders})", keep)
    conn.commit()


# ------------------------------------------------------------------------------
# formatting
# ------------------------------------------------------------------------------

def money(copper):
    """Copper as g/s/c. Negatives format as a signed magnitude, because
    divmod on a negative borrows and would render -41005 as '-5g 89s'."""
    if copper is None:
        return "-"
    copper = int(copper)
    sign = "-" if copper < 0 else ""
    g, rem = divmod(abs(copper), 10000)
    s, c = divmod(rem, 100)
    if g:
        return f"{sign}{g:,}g {s:02d}s"
    if s:
        return f"{sign}{s}s {c:02d}c"
    return f"{sign}{c}c"


def pct(new, old):
    if not old or new is None:
        return None
    return (new - old) / old * 100.0


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")


# ------------------------------------------------------------------------------
# commands
# ------------------------------------------------------------------------------

def credentials():
    cid = os.environ.get("BNET_CLIENT_ID")
    secret = os.environ.get("BNET_CLIENT_SECRET")
    if not cid or not secret:
        sys.exit("set BNET_CLIENT_ID and BNET_CLIENT_SECRET "
                 "(register an app at https://develop.battle.net/access/clients)")
    return cid, secret


def cmd_houses(args):
    token = get_token(*credentials())
    ns = f"dynamic-forever-{args.region}"

    rulesets, _ = api_get("/data/wow/ruleset/index", token, args.region, ns)
    print("rulesets:")
    for rs in rulesets.get("rulesets", rulesets.get("results", [])):
        rid = rs.get("id")
        name = rs.get("name") or rs.get("ruleset", {}).get("name") or "?"
        print(f"  {rid:>3}  {name}")

    path = f"/data/wow/ruleset/{args.ruleset}/auctions/"
    index, _ = api_get(path, token, args.region, ns)
    print(f"\nauction houses under ruleset {args.ruleset}:")
    for house in index.get("auctions", index.get("auction_houses", [])):
        hid = house.get("id")
        name = house.get("name")
        if isinstance(name, dict):
            name = name.get("en_GB") or next(iter(name.values()), "?")
        print(f"  {hid:>4}  {name}")
    print("\nPick your faction's house and pass it as --house.")


def cmd_pull(args):
    conn = open_db(args.db)
    token = get_token(*credentials())
    ns = f"dynamic-forever-{args.region}"
    base = f"/data/wow/ruleset/{args.ruleset}/auctions/{args.house}"

    lm_key = f"last_modified:{args.house}"
    previous = None if args.force else meta_get(conn, lm_key)

    items, lm_items = api_get(base, token, args.region, ns, previous)
    if items is None:
        print(f"unchanged since {previous} — nothing to store")
        return

    per_item = reduce_auctions(items, keep_ids=args.auction_ids)

    try:
        commodities, _ = api_get(base + "/commodities", token, args.region, ns)
        if commodities:
            per_item = merge(
                per_item, reduce_commodities(commodities, keep_ids=args.auction_ids))
    except ApiError as exc:
        print(f"note: commodities unavailable ({exc})", file=sys.stderr)

    if not per_item:
        print(f"house {args.house} returned no auctions — houses 112, 115 and 118 "
              f"are known to be empty. Run `houses` and pick another.")
        return

    others = [r["house_id"] for r in conn.execute(
        "SELECT DISTINCT house_id FROM snapshots WHERE house_id != ?",
        (args.house,))]
    if others:
        print(f"note: this database already holds house(s) "
              f"{', '.join(str(h) for h in others)}. Comparisons are scoped "
              f"per house, so history for {args.house} starts from this "
              f"snapshot. Use a separate --db per house to keep them apart.",
              file=sys.stderr)

    rows = finalise(per_item, levels=args.levels)
    snap_id = store_snapshot(conn, args.house, args.region, rows, lm_items)
    if lm_items:
        meta_set(conn, lm_key, lm_items)
        conn.commit()

    print(f"snapshot {snap_id}: {len(rows):,} items, "
          f"{sum(r['listings'] for r in rows):,} listings, "
          f"{sum(len(r['depth']) for r in rows):,} depth rows")

    if args.auction_ids:
        prune_auction_ids(conn, args.keep_id_snapshots)
    if args.keep_depth_snapshots:
        prune_depth(conn, args.keep_depth_snapshots)
    if args.keep_days:
        prune(conn, args.keep_days)


def cmd_report(args):
    conn = open_db(args.db)

    latest = conn.execute(
        "SELECT * FROM snapshots ORDER BY taken_at DESC LIMIT 1").fetchone()
    if not latest:
        sys.exit("no snapshots yet — run `pull` first")

    watched = [r["item_id"] for r in conn.execute("SELECT item_id FROM watch")]
    if args.item:
        watched = args.item
    if not watched:
        sys.exit("watchlist empty — add items with `watch --add <id>`, "
                 "or pass --item <id>")

    def at(item_id, seconds_ago):
        row = conn.execute(
            "SELECT p.market_price FROM prices p JOIN snapshots s "
            "ON s.id = p.snapshot_id WHERE p.item_id = ? AND s.taken_at <= ? "
            "ORDER BY s.taken_at DESC LIMIT 1",
            (item_id, latest["taken_at"] - seconds_ago)).fetchone()
        return row["market_price"] if row else None

    print(f"snapshot {iso(latest['taken_at'])} UTC  house {latest['house_id']}  "
          f"{latest['item_count']:,} items\n")
    print(f"{'item':>8}  {'name':<30} {'min buyout':>13} {'24h':>8} {'7d':>8} "
          f"{'qty':>8} {'lots':>6}")
    print("-" * 90)

    for item_id in watched:
        row = conn.execute(
            "SELECT * FROM prices WHERE snapshot_id = ? AND item_id = ?",
            (latest["id"], item_id)).fetchone()
        name = conn.execute(
            "SELECT name FROM items WHERE item_id = ?", (item_id,)).fetchone()
        label = (name["name"] if name and name["name"] else "") or ""

        if not row:
            print(f"{item_id:>8}  {label:<30} {'not listed':>13}")
            continue

        # Market against market, as on the site. The low is still the
        # column on the left, because that is what you would pay.
        d1 = pct(row["market_price"], at(item_id, 86400))
        d7 = pct(row["market_price"], at(item_id, 7 * 86400))
        print(f"{item_id:>8}  {label:<30} {money(row['min_unit_price']):>13} "
              f"{(f'{d1:+.1f}%' if d1 is not None else '-'):>8} "
              f"{(f'{d7:+.1f}%' if d7 is not None else '-'):>8} "
              f"{row['quantity']:>8,} {row['listings']:>6,}")


def cmd_watch(args):
    conn = open_db(args.db)
    if args.add:
        conn.executemany("INSERT OR IGNORE INTO watch(item_id) VALUES(?)",
                         [(i,) for i in args.add])
        conn.commit()
        print(f"added {len(args.add)} item(s)")
    if args.remove:
        conn.executemany("DELETE FROM watch WHERE item_id = ?",
                         [(i,) for i in args.remove])
        conn.commit()
        print(f"removed {len(args.remove)} item(s)")
    if args.name:
        item_id, name = args.name[0], " ".join(args.name[1:])
        conn.execute("INSERT INTO items(item_id, name) VALUES(?, ?) "
                     "ON CONFLICT(item_id) DO UPDATE SET name = excluded.name",
                     (int(item_id), name))
        conn.commit()
        print(f"{item_id} = {name}")
    if not (args.add or args.remove or args.name):
        rows = conn.execute(
            "SELECT w.item_id, i.name FROM watch w "
            "LEFT JOIN items i ON i.item_id = w.item_id "
            "ORDER BY w.item_id").fetchall()
        if not rows:
            print("watchlist empty")
        for r in rows:
            print(f"{r['item_id']:>8}  {r['name'] or ''}")


def cmd_history(args):
    conn = open_db(args.db)
    snap = latest_snapshot(conn)
    rows = conn.execute(
        "SELECT s.taken_at, p.min_unit_price, p.market_price, p.quantity, "
        "p.listings FROM prices p JOIN snapshots s ON s.id = p.snapshot_id "
        "WHERE p.item_id = ? AND s.house_id = ? ORDER BY s.taken_at",
        (args.item, snap["house_id"] if snap else -1)).fetchall()
    if not rows:
        sys.exit(f"no history for item {args.item}")

    if args.csv:
        print("timestamp_utc,min_unit_price_copper,market_price_copper,quantity,listings")
        for r in rows:
            print(f"{iso(r['taken_at'])},{r['min_unit_price'] or ''},"
                  f"{r['market_price'] or ''},{r['quantity']},{r['listings']}")
        return

    print(f"{'when (UTC)':<18} {'min buyout':>13} {'market':>13} {'qty':>8} {'lots':>6}")
    print("-" * 64)
    for r in rows:
        print(f"{iso(r['taken_at']):<18} {money(r['min_unit_price']):>13} "
              f"{money(r['market_price']):>13} {r['quantity']:>8,} {r['listings']:>6,}")


def cmd_depth(args):
    """Show the order book for one item at the latest snapshot."""
    conn = open_db(args.db)

    snap = conn.execute(
        "SELECT * FROM snapshots ORDER BY taken_at DESC LIMIT 1").fetchone()
    if not snap:
        sys.exit("no snapshots yet — run `pull` first")

    price = conn.execute(
        "SELECT * FROM prices WHERE snapshot_id = ? AND item_id = ?",
        (snap["id"], args.item)).fetchone()
    if not price:
        sys.exit(f"item {args.item} not listed in snapshot {snap['id']}")

    name = conn.execute(
        "SELECT name FROM items WHERE item_id = ?", (args.item,)).fetchone()
    label = (name["name"] if name and name["name"] else f"item {args.item}")

    rows = conn.execute(
        "SELECT * FROM depth WHERE snapshot_id = ? AND item_id = ? ORDER BY level",
        (snap["id"], args.item)).fetchall()

    print(f"{label}  —  {iso(snap['taken_at'])} UTC\n")
    print(f"min {money(price['min_unit_price'])}   "
          f"market {money(price['market_price'])}   "
          f"median {money(price['median_price'])}")
    print(f"{price['quantity']:,} units across {price['listings']:,} listings"
          + (f", {price['bid_only']:,} bid-only" if price["bid_only"] else ""))

    tl = (price["tl_short"], price["tl_medium"],
          price["tl_long"], price["tl_very_long"])
    if any(tl):
        print(f"time left: {tl[0]} short, {tl[1]} medium, {tl[2]} long, "
              f"{tl[3]} very long")

    print(f"\n{'price':>13} {'units':>9} {'cumulative':>11}  depth")
    print("-" * 56)

    peak = max((r["quantity"] for r in rows), default=1)
    for r in rows:
        bar = "#" * max(1, int(r["quantity"] * 22 / peak))
        print(f"{money(r['unit_price']):>13} {r['quantity']:>9,} "
              f"{r['cum_quantity']:>11,}  {bar}")

    if args.under:
        limit = parse_money(args.under)
        row = conn.execute(
            "SELECT MAX(cum_quantity) c FROM depth WHERE snapshot_id = ? "
            "AND item_id = ? AND unit_price <= ?",
            (snap["id"], args.item, limit)).fetchone()
        got = row["c"] or 0
        print(f"\n{got:,} units available at or under {money(limit)}")


def parse_money(text):
    """'1g33s', '42s88c', '150g' or a bare number of copper -> copper."""
    text = text.strip().lower().replace(",", "").replace(" ", "")
    if text.isdigit():
        return int(text)

    total, num = 0, ""
    units = {"g": 10000, "s": 100, "c": 1}
    for ch in text:
        if ch.isdigit():
            num += ch
        elif ch in units:
            total += int(num or 0) * units[ch]
            num = ""
        else:
            raise ValueError(f"cannot read {text!r} as money")
    if num:
        total += int(num)
    return total


def recheck_names(conn, label=None, limit=None):
    """Put nameless items back in the lookup queue, reversibly.

    An item whose lookup failed carries a checked_at and no name, and the
    resolver never asks again. That is right for an item Blizzard genuinely
    has nothing for, and wrong for one refused under load, which until now
    looked exactly the same.

    Clearing checked_at is what puts an item back in the queue. The old
    values are saved first, under a label, so the whole thing can be undone
    from inside the database rather than by restoring a release backup and
    losing every price recorded since.
    """
    label = label or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    now = int(time.time())
    rows = [r["item_id"] for r in conn.execute(
        "SELECT item_id FROM items "
        "WHERE (name IS NULL OR name = '') AND checked_at IS NOT NULL "
        "ORDER BY item_id")]
    if limit:
        rows = rows[:limit]
    if not rows:
        return label, 0
    marks = ",".join("?" * len(rows))
    conn.execute(
        f"INSERT OR REPLACE INTO items_backup(label, saved_at, item_id, "
        f"  name, checked_at) "
        f"SELECT ?, ?, item_id, name, checked_at FROM items "
        f"WHERE item_id IN ({marks})", (label, now, *rows))
    conn.execute(f"UPDATE items SET checked_at = NULL "
                 f"WHERE item_id IN ({marks})", rows)
    conn.commit()
    return label, len(rows)


def revert_recheck(conn, label):
    """Put back exactly what a recheck cleared."""
    saved = conn.execute(
        "SELECT COUNT(*) n FROM items_backup WHERE label = ?",
        (label,)).fetchone()["n"]
    if not saved:
        return 0
    conn.execute(
        "UPDATE items SET "
        "  name = (SELECT b.name FROM items_backup b "
        "          WHERE b.label = ? AND b.item_id = items.item_id), "
        "  checked_at = (SELECT b.checked_at FROM items_backup b "
        "                WHERE b.label = ? AND b.item_id = items.item_id) "
        "WHERE item_id IN (SELECT item_id FROM items_backup WHERE label = ?)",
        (label, label, label))
    conn.commit()
    return saved


def cmd_recheck(args):
    conn = open_db(args.db)
    if args.list:
        rows = list(conn.execute(
            "SELECT label, saved_at, COUNT(*) n FROM items_backup "
            "GROUP BY label ORDER BY saved_at DESC"))
        if not rows:
            print("no rechecks saved")
            return
        for r in rows:
            print(f"  {r['label']}  {iso(r['saved_at'])} UTC  "
                  f"{r['n']:,} item(s)")
        return
    if args.revert:
        n = revert_recheck(conn, args.revert)
        print(f"restored {n:,} item(s) from {args.revert}" if n
              else f"no recheck labelled {args.revert}")
        return
    label, n = recheck_names(conn, args.label, args.limit)
    print(f"{n:,} nameless item(s) back in the queue, saved as {label}")
    print(f"undo with:  forever_ah.py recheck --revert {label}")


def cmd_names(args):
    """Resolve item names from the static API for items we have prices for.

    Forever's item data does not cover every item that appears on the auction
    house, so some lookups 404. Those are recorded with a NULL name so we do
    not ask again on the next run.
    """
    conn = open_db(args.db)
    token = get_token(*credentials())
    ns = f"static-forever-{args.region}"

    # Resolve in the order you would actually search: the recipe book and the
    # watchlist first, then by how much of the item is listed. Item-id order
    # would spend the budget on whatever happens to sort low, which on a house
    # this size means thousands of vendor greys before a single herb.
    snap = latest_snapshot(conn)
    scope = ("AND p.item_id IN (SELECT item_id FROM watch) " if args.watched else "")
    # Rows written before vendor prices were stored have a name but no
    # checked_at, so they come back round once to collect the rest of the
    # static record. A 404 still writes checked_at, so misses are asked once.
    missing = [r["item_id"] for r in conn.execute(
        "SELECT p.item_id FROM prices p "
        "LEFT JOIN items i ON i.item_id = p.item_id "
        "WHERE (i.item_id IS NULL OR i.checked_at IS NULL) "
        "AND p.snapshot_id = ? " + scope +
        "ORDER BY CASE "
        "  WHEN p.item_id IN (SELECT item_id FROM watch) THEN 0 "
        "  WHEN p.item_id IN (SELECT product_id FROM recipes) THEN 1 "
        "  WHEN p.item_id IN (SELECT item_id FROM recipe_reagents) THEN 1 "
        "  ELSE 2 END, p.quantity DESC",
        (snap["id"] if snap else -1,))]

    if not missing:
        print("nothing to resolve")
        return

    if args.limit:
        missing = missing[:args.limit]

    remaining = conn.execute(
        "SELECT COUNT(*) n FROM (SELECT DISTINCT p.item_id FROM prices p "
        "LEFT JOIN items i ON i.item_id = p.item_id "
        "WHERE i.item_id IS NULL OR i.checked_at IS NULL)"
    ).fetchone()["n"]
    print(f"resolving {len(missing):,} of {remaining:,} unresolved item(s), "
          f"most-listed first...")

    # One request per item, so these are run concurrently. Sequentially at a
    # few hundred milliseconds each, a thousand lookups would take longer than
    # the gap between pulls. Blizzard's limit is far above what this uses;
    # the worker count is the throttle.
    from concurrent.futures import ThreadPoolExecutor

    now = int(time.time())

    def lookup(item_id):
        try:
            payload, _ = api_get(f"/data/wow/item/{item_id}", token, args.region, ns)
            name = payload.get("name")
            if isinstance(name, dict):
                name = name.get("en_GB") or next(iter(name.values()), None)
            return (item_id, name, payload.get("purchase_price"),
                    payload.get("sell_price"), payload.get("max_count"), "ok")
        except TransientError:
            # The connection failed, so the server said nothing about this
            # item. Writing a checked_at here would retire it permanently on
            # the strength of a dropped socket, so it is left for next run.
            return item_id, None, None, None, None, "transient"
        except ApiError:
            # Forever's item data does not cover everything on the auction
            # house. A miss is stored with a checked_at and a NULL name so it
            # is not retried every run.
            return item_id, None, None, None, None, "absent"
        except Exception as exc:                            # noqa: BLE001
            # One malformed payload must not abandon the whole batch: before
            # this, a single broken response aborted the run and wrote none
            # of the 1,500 lookups that had already succeeded.
            print(f"  item {item_id}: {exc!r}")
            return item_id, None, None, None, None, "transient"

    ok = gaps = dropped = 0
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for n, (item_id, name, buy, sell, stack, outcome) in enumerate(
                pool.map(lookup, missing), 1):
            if outcome == "transient":
                dropped += 1
            else:
                results.append((item_id, name, buy, sell, stack, now))
                if outcome == "ok":
                    ok += 1
                else:
                    gaps += 1
            if n % 250 == 0:
                print(f"  {n:,}/{len(missing):,}")

    # A miss must not wipe a name an earlier run already found, so the name is
    # only overwritten when this lookup actually returned one.
    conn.executemany(
        "INSERT INTO items(item_id, name, purchase_price, sell_price, stack, "
        "checked_at) VALUES(?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(item_id) DO UPDATE SET "
        "  name = COALESCE(excluded.name, items.name), "
        "  purchase_price = COALESCE(excluded.purchase_price, items.purchase_price), "
        "  sell_price = COALESCE(excluded.sell_price, items.sell_price), "
        "  stack = COALESCE(excluded.stack, items.stack), "
        "  checked_at = excluded.checked_at",
        results)
    conn.commit()
    print(f"resolved {ok:,}, not in Forever's item data {gaps:,}"
          + (f", {dropped:,} left for next run (connection)" if dropped else ""))


def cmd_icons(args):
    """Fetch the icon for every item a view actually draws.

    Blizzard serves item art from a second endpoint, so this is one request
    per item on top of the name lookup. It is therefore scoped to what gets
    rendered — the user's lists, positions, and whatever the profession plans
    and recipe books name — rather than the several thousand items on the
    board. Icons do not change, so an item is asked about once and then never
    again, and a miss is retired with a timestamp exactly as a missing name is.
    """
    from concurrent.futures import ThreadPoolExecutor

    conn = open_db(args.db)
    token = get_token(*credentials())
    ns = f"static-forever-{args.region}"

    wanted = shown_item_ids(conn)
    if not wanted:
        print("nothing drawn yet, so no icons to fetch")
        return
    marks = ",".join("?" * len(wanted))
    missing = [r["item_id"] for r in conn.execute(
        f"SELECT item_id FROM items WHERE item_id IN ({marks}) "
        "AND icon_checked_at IS NULL", wanted)]
    # An id that has never had its name resolved has no items row yet, so it
    # would be missed by the query above.
    have = {r["item_id"] for r in conn.execute(
        f"SELECT item_id FROM items WHERE item_id IN ({marks})", wanted)}
    missing += [i for i in wanted if i not in have]

    if not missing:
        print(f"all {len(wanted):,} drawn items already have an icon")
        return
    if args.limit:
        missing = missing[:args.limit]
    print(f"fetching {len(missing):,} icon(s) of {len(wanted):,} drawn item(s)...")

    now = int(time.time())

    def lookup(item_id):
        try:
            payload, _ = api_get(f"/data/wow/media/item/{item_id}",
                                 token, args.region, ns)
            icon = None
            for asset in payload.get("assets", []):
                if asset.get("key") == "icon":
                    icon = asset.get("value")
                    break
            return item_id, icon, "ok" if icon else "absent"
        except TransientError:
            # The socket dropped, so the server said nothing about this item.
            # Leave it for the next run rather than retiring it.
            return item_id, None, "transient"
        except ApiError:
            return item_id, None, "absent"
        except Exception as exc:                            # noqa: BLE001
            print(f"  item {item_id}: {exc!r}")
            return item_id, None, "transient"

    ok = gaps = dropped = 0
    rows = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for item_id, icon, outcome in pool.map(lookup, missing):
            if outcome == "transient":
                dropped += 1
                continue
            rows.append((item_id, icon, now))
            ok += outcome == "ok"
            gaps += outcome == "absent"

    conn.executemany(
        "INSERT INTO items(item_id, icon, icon_checked_at) VALUES(?, ?, ?) "
        "ON CONFLICT(item_id) DO UPDATE SET "
        "  icon = COALESCE(excluded.icon, items.icon), "
        "  icon_checked_at = excluded.icon_checked_at", rows)
    conn.commit()
    print(f"icons {ok:,}, none published {gaps:,}"
          + (f", {dropped:,} left for next run (connection)" if dropped else ""))


def item_quality(raw):
    """An item's quality out of the stored tooltip, or None if not fetched.

    Only the drawn items carry a tooltip, so most items have no quality and
    simply keep the ordinary text colour.
    """
    tip = tooltip_payload(raw)
    return tip.get("quality") if tip else None


def item_kind(raw):
    """What an item is — "Trade Goods · Herb" — or None if not fetched yet.

    Blizzard's own class and subclass, which is what makes a scanner
    possible: a cooking reagent is not something a name can be matched
    against, but it is something the item itself declares.
    """
    tip = tooltip_payload(raw)
    return tip.get("kind") if tip else None


def item_slot(raw):
    """Where an item equips — CHEST, MAIN_HAND — or None.

    NON_EQUIP for everything that is not worn or wielded, which is how a
    recipe or a bag is told apart from gear carrying the same quality and
    item level.
    """
    tip = tooltip_payload(raw)
    return tip.get("slot") if tip else None


def tooltip_payload(raw, ilvl=None):
    """The few tooltip lines worth drawing, out of Blizzard's preview_item.

    The raw block is kept in the database; this is what the site is given.
    Anything absent is simply left out, so an item with no use effect — a
    herb, an ore — carries only its quality and kind.

    Item level comes in separately because Blizzard puts it beside
    preview_item rather than inside it.
    """
    if not raw:
        return None
    try:
        pv = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(pv, dict):
        return None

    out = {}
    quality = pv.get("quality") or {}
    if quality.get("type"):
        out["quality"] = quality["type"]
    kind = [(pv.get("item_class") or {}).get("name"),
            (pv.get("item_subclass") or {}).get("name")]
    kind = [k for k in kind if k]
    if kind:
        # Blizzard marks the subclass hidden on consumables, because the game
        # tooltip does not print it. This is not the game tooltip: "Consumable
        # \u00b7 Flasks" is the line that says what the thing is, and it is the
        # same split the Consumables tab groups by.
        out["kind"] = " \u00b7 ".join(kind)
    if isinstance(ilvl, int):
        out["ilvl"] = ilvl
    inv = pv.get("inventory_type") or {}
    slot = inv.get("type")
    if slot:
        # The enum, which is what the disenchant gate matches on. Keep it
        # exactly as Blizzard spells it; nothing here is for reading.
        out["slot"] = slot
    # And the same thing as the game writes it: ROBE is worn on the Chest,
    # TWOHWEAPON reads Two-Hand. Blizzard supplies both and we were storing
    # only the enum. NON_EQUIP draws no line at all, the way a stack of cloth
    # has no slot line in game.
    if inv.get("name") and slot != "NON_EQUIP":
        out["slot_label"] = inv["name"]
    armor = ((pv.get("armor") or {}).get("display") or {}).get("display_string")
    if armor:
        out["armor"] = armor
    durability = (pv.get("durability") or {}).get("display_string")
    if durability:
        out["durability"] = durability
    binding = (pv.get("binding") or {}).get("name")
    if binding:
        out["binding"] = binding
    level = ((pv.get("requirements") or {}).get("level") or {})
    if level.get("display_string"):
        out["requires"] = level["display_string"]
    uses = [sp.get("description") for sp in (pv.get("spells") or [])
            if isinstance(sp, dict) and sp.get("description")]
    if uses:
        out["uses"] = uses
    stats = [(st.get("display") or {}).get("display_string")
             for st in (pv.get("stats") or []) if isinstance(st, dict)]
    stats = [st for st in stats if st]
    if stats:
        out["stats"] = stats
    if pv.get("crafting_reagent"):
        out["reagent"] = pv["crafting_reagent"]
    return out or None


def cmd_tooltips(args):
    """Fetch the in-game tooltip for every item a view actually draws.

    Blizzard returns this as preview_item on the ordinary item endpoint, so
    it is the same request the name lookup makes. Names are resolved once for
    the whole board, though, and the great majority of those items are never
    opened, so this asks again only for what gets drawn and keeps the raw
    block. The values are the server's live ones — a hotfix that retunes a
    flask shows up here without anything being edited by hand.

    Unlike an icon, a tooltip can change, so a stored one is refreshed once a
    fortnight rather than retired for good.
    """
    from concurrent.futures import ThreadPoolExecutor

    conn = open_db(args.db)
    token = get_token(*credentials())
    ns = f"static-forever-{args.region}"

    if getattr(args, "all", False):
        # Everything on the board, not only what a view draws. A scanner
        # filters by category, so an item with no tooltip is invisible to it
        # however it is priced — the gap is the whole book, not a stray row.
        # Paired with --limit this fills in over a few runs instead of asking
        # for eight thousand items at once.
        snap = latest_snapshot(conn)
        wanted = [r["item_id"] for r in conn.execute(
            "SELECT DISTINCT item_id FROM prices WHERE snapshot_id = ?",
            (snap["id"],))] if snap else []
    else:
        wanted = shown_item_ids(conn)
    if not wanted:
        print("nothing drawn yet, so no tooltips to fetch")
        return
    # --force drops the age check, so items that already carry a current
    # tooltip are fetched again. Wanted when the stored shape has changed
    # and the refresh window would otherwise take a fortnight to come round.
    stale = int(time.time()) - (0 if getattr(args, "force", False)
                                else TOOLTIP_MAX_AGE)
    marks = ",".join("?" * len(wanted))
    missing = [r["item_id"] for r in conn.execute(
        f"SELECT item_id FROM items WHERE item_id IN ({marks}) "
        "AND (preview_checked_at IS NULL OR preview_checked_at < ?)",
        (*wanted, stale))]
    # An id that has never had its name resolved has no items row yet, so the
    # query above cannot see it.
    have = {r["item_id"] for r in conn.execute(
        f"SELECT item_id FROM items WHERE item_id IN ({marks})", wanted)}
    missing += [i for i in wanted if i not in have]

    if not missing:
        print(f"all {len(wanted):,} drawn items have a current tooltip")
        return
    if args.limit:
        missing = missing[:args.limit]
    print(f"fetching {len(missing):,} tooltip(s) of {len(wanted):,} "
          f"drawn item(s)...")

    now = int(time.time())

    def lookup(item_id):
        try:
            payload, _ = api_get(f"/data/wow/item/{item_id}",
                                 token, args.region, ns)
            pv = payload.get("preview_item")
            raw = json.dumps(pv, separators=(",", ":")) if pv else None
            lvl = payload.get("level")
            lvl = lvl if isinstance(lvl, int) else None
            return item_id, raw, lvl, "ok" if raw else "absent"
        except TransientError:
            # The socket dropped, so the server said nothing about this item.
            return item_id, None, None, "transient"
        except ApiError:
            return item_id, None, None, "absent"
        except Exception as exc:                            # noqa: BLE001
            print(f"  item {item_id}: {exc!r}")
            return item_id, None, None, "transient"

    ok = gaps = dropped = levels = 0
    rows = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for item_id, raw, lvl, outcome in pool.map(lookup, missing):
            if outcome == "transient":
                dropped += 1
                continue
            rows.append((item_id, raw, lvl, now))
            ok += outcome == "ok"
            gaps += outcome == "absent"
            levels += lvl is not None

    conn.executemany(
        "INSERT INTO items(item_id, preview, ilvl, preview_checked_at) "
        "VALUES(?, ?, ?, ?) "
        "ON CONFLICT(item_id) DO UPDATE SET "
        "  preview = COALESCE(excluded.preview, items.preview), "
        "  ilvl = COALESCE(excluded.ilvl, items.ilvl), "
        "  preview_checked_at = excluded.preview_checked_at", rows)
    conn.commit()
    print(f"tooltips {ok:,}, none published {gaps:,}, item levels {levels:,}"
          + (f", {dropped:,} left for next run (connection)" if dropped else ""))


#-------------------------------------------------------------------------------
# queries the tracker runs
#-------------------------------------------------------------------------------


def latest_snapshot(conn, house_id=None):
    """Newest snapshot, optionally for one house.

    Everything derived from a snapshot is scoped to its house. A database that
    has seen more than one house — while hunting for the right id, say — would
    otherwise compare today's price in one market against yesterday's in
    another and report the difference as a price move.
    """
    # id breaks the tie: taken_at has one-second resolution, so two
    # snapshots stored in the same second are otherwise ordered arbitrarily
    # and "latest" can return the older one.
    if house_id is None:
        return conn.execute(
            "SELECT * FROM snapshots ORDER BY taken_at DESC, id DESC "
            "LIMIT 1").fetchone()
    return conn.execute(
        "SELECT * FROM snapshots WHERE house_id = ? "
        "ORDER BY taken_at DESC, id DESC LIMIT 1", (house_id,)).fetchone()


def price_at(conn, item_id, before_ts, house_id=None):
    """The most recent reading at or before a timestamp, within one house.

    Carries both the low and the market price; the change figures read the
    market one.
    """
    sql = ("SELECT p.min_unit_price, p.market_price FROM prices p "
           "JOIN snapshots s ON s.id = p.snapshot_id "
           "WHERE p.item_id = ? AND s.taken_at <= ?")
    params = [item_id, before_ts]
    if house_id is not None:
        sql += " AND s.house_id = ?"
        params.append(house_id)
    return conn.execute(sql + " ORDER BY s.taken_at DESC LIMIT 1",
                        params).fetchone()


def published_at(last_modified):
    """When Blizzard published the house, as an epoch.

    The pull time only says when we asked. For "how stale is this price",
    the Last-Modified header is the honest number: our polling adds up to a
    quarter of an hour on top of it.
    """
    if not last_modified:
        return None
    try:
        return int(parsedate_to_datetime(last_modified).timestamp())
    except (TypeError, ValueError):
        return None


def depth_payload(rows):
    """Depth for the site: [price, qty, cumulative, is_tail].

    More rows than there are levels means the last one is the fold — every
    unit at that price and above, not a block sitting at one price. Without
    the flag it reads as a wall, which is the opposite of what it means.
    """
    tail = len(rows) > DEPTH_LEVELS
    return [[r["unit_price"], r["quantity"], r["cum_quantity"],
             1 if (tail and n == len(rows) - 1) else 0]
            for n, r in enumerate(rows)]


def user_lists(user):
    """The watchlists, as a list of {name, items}.

    The file used to hold a single flat "watch" array. That shape is still
    accepted and becomes one list called Main, so an older user.json keeps
    working and nothing has to be migrated by hand.
    """
    lists = user.get("lists")
    if isinstance(lists, list) and lists:
        out = []
        for n, entry in enumerate(lists):
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or f"List {n + 1}")
            items = [int(i) for i in entry.get("items", [])]
            out.append({"name": name, "items": items})
        if out:
            return out
    return [{"name": "Main", "items": [int(i) for i in user.get("watch", [])]}]


def watched_ids(user):
    """Every id on any list. What history has to be kept for."""
    seen = []
    for entry in user_lists(user):
        for i in entry["items"]:
            if i not in seen:
                seen.append(i)
    return seen


USER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "user.json")


def load_user(path=USER_PATH):
    """The shared watchlist and positions, which live in a repo file rather
    than the database so they survive a cache miss and can be edited by hand.
    """
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def owned_ids(user):
    """The ids marked as held, cleaned up.

    Hand-edited and round-tripped through the browser, so anything that is
    not a positive integer is dropped rather than published as-is: a bad id
    would show up later as an unresolved name on the board.
    """
    out = []
    for raw in (user or {}).get("owned", []) or []:
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return sorted(out)


def shown_item_ids(conn, user=None):
    """Items whose icon is worth fetching: anything a view actually draws.

    That is every id on a user list or in positions, plus whatever the
    profession plans and recipe books name — those are stored by name, so
    they are resolved against the item table the same way the exporter does
    it. Icons for the other several thousand items on the board are never
    drawn, so they are never requested.
    """
    user = user if user is not None else load_user()
    want = set(watched_ids(user))
    for p in (user or {}).get("positions", []):
        if isinstance(p, dict) and p.get("i"):
            want.add(p["i"])
    # An owned item need not be on a list, and its row still draws an icon.
    want.update(owned_ids(user))

    names = set()
    for plan in load_professions():
        for step in plan.get("steps", []):
            names.add(step["recipe"].lower())
            for r in step.get("reagents", []):
                names.add(r[0].lower())
    for book in load_recipe_books():
        for rec in book.get("recipes", []):
            names.add(rec["name"].lower())
            for r in rec.get("reagents", []):
                names.add(r[0].lower())

    if names:
        rows = conn.execute(
            "SELECT item_id, name FROM items WHERE name IS NOT NULL")
        for row in rows:
            if row["name"].lower() in names:
                want.add(row["item_id"])
    return sorted(want)


PROFESSION_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "professions")


def load_professions(directory=PROFESSION_DIR):
    """Every profession plan on disk, newest-named first."""
    out = []
    if not os.path.isdir(directory):
        return out
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(directory, name), encoding="utf-8") as fh:
            out.append(json.load(fh))
    return out


def price_profession(plan, by_name, static_by_id):
    """Cost each step of a levelling plan against the current market.

    Reagents are named rather than numbered in the plan file, so a wrong item
    id cannot get in that way; a name that does not resolve is reported as
    unpriced instead of being quietly treated as free. A vial is cheaper from
    a vendor than from the auction house, so where Blizzard lists a catalogue
    price the cheaper of the two is used and the step says which.

    Buy at market, sell at the lowest buyout, as the recipe book does.
    Levelling clears a whole step's worth of a reagent, which walks up the
    book well past the one cheap lot at the bottom, so market is what the
    materials really cost. The crafts come back off by undercutting whoever
    is cheapest, so the lowest buyout is what they really fetch.
    """
    def price(name, qty, stocked):
        """Cost one reagent.

        purchase_price is Blizzard's catalogue figure and says nothing about
        whether anyone sells the item: nearly every item has one. So it is
        only consulted for reagents the plan declares a vendor stocks, which
        here is the vials. Everything else is bought from the auction house
        like the herb it is.
        """
        row = by_name.get(name.lower())
        ah = row["market"] if row else None
        static = static_by_id.get(row["item_id"]) if row else None
        vendor = ((static["purchase_price"] or 0) if static else 0) if stocked else 0
        if vendor and ah:
            unit, via = (vendor, "vendor") if vendor < ah else (ah, "ah")
        elif vendor:
            unit, via = vendor, "vendor"
        elif ah:
            unit, via = ah, "ah"
        else:
            return {"name": name, "qty": qty, "unit": None,
                    "cost": None, "via": None,
                    "id": row["item_id"] if row else None}
        return {"name": name, "qty": qty, "unit": unit, "cost": unit * qty,
                "via": via, "id": row["item_id"] if row else None}

    steps, total_cost, total_back, unpriced = [], 0, 0, []
    for step in plan.get("steps", []):
        crafts = step["crafts"]
        reagents = [price(r[0], r[1] * crafts,
                          len(r) > 2 and r[2] == "vendor")
                    for r in step["reagents"]]
        missing = [r["name"] for r in reagents if r["cost"] is None]
        unpriced.extend(missing)
        cost = None if missing else sum(r["cost"] for r in reagents)

        # What the crafts are worth if sold. The plan can mark a step's output
        # as something to keep, in which case it returns nothing.
        out_row = by_name.get(step["recipe"].lower())
        keep = bool(step.get("keep"))
        back = None
        if keep:
            back = 0
        elif out_row and out_row["min"]:
            back = out_row["min"] * crafts
        # Nothing listed is not the same as worth nothing. The step's net
        # counts it as nothing because there is no price to count, which
        # makes that net a ceiling; the step says so rather than leaving the
        # reader to assume the craft is unsellable.
        unsold = not keep and back is None
        if cost is not None:
            total_cost += cost
        if back:
            total_back += back

        steps.append({
            "from": step["from"], "to": step["to"], "recipe": step["recipe"],
            "crafts": crafts, "learned": step.get("learned"),
            "keep": step.get("keep"), "note": step.get("note"),
            "confidence": step.get("confidence", "sourced"),
            "reagents": reagents, "cost": cost,
            "output_id": out_row["item_id"] if out_row else None,
            "output_unit": out_row["min"] if out_row else None,
            "output_listed": out_row["quantity"] if out_row else None,
            "back": back,
            "net": None if cost is None else cost - (back or 0),
            "unsold": unsold,
        })

    return {
        "profession": plan.get("profession", "Unknown"),
        "source": plan.get("source"),
        "steps": steps,
        "total_cost": total_cost,
        "total_back": total_back,
        "total_net": total_cost - total_back,
        # How many steps make something with no listing to price it against.
        # While this is above zero the net total is an upper bound.
        "unsold_steps": sum(1 for st in steps if st["unsold"]),
        "unpriced": sorted(set(unpriced)),
    }


RECIPE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "recipes")

DISENCHANT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "disenchant.json")

# Items the house lists that Blizzard's own endpoint will not describe. See
# the head of the file for where they came from and why there are not more.
WOWHEAD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "wowhead_items.txt")

# Wowhead numbers its qualities, classes, subclasses and slots where Blizzard
# names them. Only what the board actually carries is mapped; anything else
# falls through as None, which reads the same as an item we know nothing
# about rather than inventing a label for it.
WH_QUALITY = {0: "POOR", 1: "COMMON", 2: "UNCOMMON", 3: "RARE",
              4: "EPIC", 5: "LEGENDARY", 6: "ARTIFACT"}

WH_CLASS = {0: "Consumable", 1: "Container", 2: "Weapon", 3: "Gem",
            4: "Armor", 5: "Reagent", 6: "Projectile", 7: "Trade Goods",
            9: "Recipe", 11: "Quiver", 12: "Quest", 13: "Key",
            15: "Miscellaneous"}

WH_SUBCLASS = {
    2: {0: "One-Handed Axes", 1: "Two-Handed Axes", 2: "Bows", 3: "Guns",
        4: "One-Handed Maces", 5: "Two-Handed Maces", 6: "Polearms",
        7: "One-Handed Swords", 8: "Two-Handed Swords", 10: "Staves",
        13: "Fist Weapons", 14: "Miscellaneous", 15: "Daggers",
        16: "Thrown", 18: "Crossbows", 19: "Wands", 20: "Fishing Pole"},
    4: {0: "Miscellaneous", 1: "Cloth", 2: "Leather", 3: "Mail",
        4: "Plate", 5: "Cosmetic", 6: "Shields", 7: "Librams",
        8: "Idols", 9: "Totems"},
}

# Blizzard's inventory_type strings, which is what the disenchant gate reads.
WH_SLOT = {0: "NON_EQUIP", 1: "HEAD", 2: "NECK", 3: "SHOULDER", 4: "BODY",
           5: "CHEST", 6: "WAIST", 7: "LEGS", 8: "FEET", 9: "WRIST",
           10: "HAND", 11: "FINGER", 12: "TRINKET", 13: "WEAPON",
           14: "SHIELD", 15: "RANGED", 16: "CLOAK", 17: "TWOHWEAPON",
           18: "BAG", 19: "TABARD", 20: "ROBE", 21: "WEAPONMAINHAND",
           22: "WEAPONOFFHAND", 23: "HOLDABLE", 24: "AMMO", 25: "THROWN",
           26: "RANGEDRIGHT", 28: "RELIC"}


def load_wowhead_items(path=WOWHEAD_FILE):
    """Names and shapes for items Blizzard will not describe.

    A fallback, never an override: an item Blizzard does describe is read
    from Blizzard, because that is the server actually being tracked. This
    only fills a hole, and the rows say so when asked.
    """
    out = {}
    if not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("|")
            if len(parts) != 8:
                continue
            try:
                item_id = int(parts[0])
            except ValueError:
                continue
            num = lambda s: int(s) if s.strip().isdigit() else None
            cls = num(parts[4])
            sub = num(parts[5])
            kind = WH_CLASS.get(cls)
            if kind and sub is not None:
                name = WH_SUBCLASS.get(cls, {}).get(sub)
                if name:
                    kind = f"{kind} \u00b7 {name}"
            out[item_id] = {
                "name": parts[1] or None,
                "ilvl": num(parts[2]),
                "quality": WH_QUALITY.get(num(parts[3])),
                "kind": kind,
                "slot": WH_SLOT.get(num(parts[7])),
                "icon_name": parts[6] or None,
            }
    return out


def load_recipe_books(directory=RECIPE_DIR):
    books = []
    if not os.path.isdir(directory):
        return books
    for name in sorted(os.listdir(directory)):
        if name.endswith(".json"):
            with open(os.path.join(directory, name), encoding="utf-8") as fh:
                books.append(json.load(fh))
    return books


def reagent_unit(name, by_name, static_by_id, stocked):
    """What one of this reagent costs, and where from.

    A vendor's price is only consulted for a reagent the plan declares a
    vendor stocks, and then only wins if it beats the house: a thread is
    usually cheaper from the vendor, but not always, and the cheaper of the
    two is what anyone sensible would actually pay.
    """
    row = by_name.get(name.lower())
    ah = row["market"] if row else None
    static = static_by_id.get(row["item_id"]) if row else None
    vendor = ((static["purchase_price"] or 0) if static else 0) if stocked else 0
    if vendor and ah:
        return ((vendor, "vendor") if vendor < ah else (ah, "ah")) + (row,)
    if vendor:
        return vendor, "vendor", row
    if ah:
        return ah, "ah", row
    return None, None, row


def price_recipe_book(book, by_name, static_by_id):
    """Cost and sale price for each recipe, at this house, right now.

    Revenue is net of the auction house's cut, because the gross figure
    flatters every craft by the same 5% and nobody ever receives it.

    Buy at market, sell at the lowest buyout. Reagents are bought in batches
    that clear several lots, so the market price is what they really cost;
    the craft is sold by undercutting whoever is cheapest, so the lowest
    buyout is what it really fetches. Quoting both at market would flatter
    every margin. The known distortion is a bait listing far under the book,
    which drags the sale figure down and understates the trade.
    """
    cut = book.get("ah_cut", 0.05)
    out = []
    for r in book.get("recipes", []):
        reagents, missing, cost = [], [], 0
        for entry in r["reagents"]:
            name, qty = entry[0], entry[1]
            stocked = len(entry) > 2 and entry[2] == "vendor"
            unit, via, row = reagent_unit(name, by_name, static_by_id, stocked)
            if unit is None:
                missing.append(name)
            reagents.append({"name": name, "qty": qty, "unit": unit,
                             "cost": None if unit is None else unit * qty,
                             "via": via,
                             "id": row["item_id"] if row else None})
            if unit is not None:
                cost += unit * qty

        # A recipe is looked up by what it makes, which is not always what it
        # is called: "Transmute: Arcanite" is a spell, "Arcanite Bar" is the
        # thing with a price. Books that predate "makes" fall back to the
        # recipe's name, which is right wherever the two agree.
        made = by_name.get((r.get("makes") or r["name"]).lower())
        gross = made["min"] if made else None
        net = None if gross is None else int(round(gross * (1 - cut)))
        profit = None if (net is None or missing) else net - cost
        out.append({
            "name": r["name"], "skill": r.get("skill"),
            "learned": r.get("learned"), "note": r.get("note"),
            "confidence": r.get("confidence", "sourced"),
            "reagents": reagents,
            "cost": None if missing else cost,
            "unpriced": sorted(set(missing)),
            "id": made["item_id"] if made else None,
            "sells": gross, "net": net, "profit": profit,
            "margin": None if not profit or not cost else
                      round(100 * profit / cost, 1),
            "listed": made["quantity"] if made else None,
            "listings": made["listings"] if made else None,
        })
    # Most profitable first; anything unpriced sinks to the bottom.
    out.sort(key=lambda r: (r["profit"] is None, -(r["profit"] or 0)))
    return {"profession": book.get("profession", "Unknown"),
            "source": book.get("source"), "ah_cut": cut, "recipes": out}


def _floor_price(entry):
    """The material's price, taking the guarded figure where there is one.

    de_material_prices hands back either a judged entry, whose "price" has
    already survived the guard, or a plain row carrying "min". The floor has
    to read the same number the rows read, or the panel and the table under
    it would disagree about what a shard is worth.
    """
    if entry is None:
        return None
    return entry["price"] if "price" in entry else entry.get("min")


def disenchant_floors(de_table, priced, cut=0.05):
    """What a blue, or a low epic, is worth to an enchanter at the very least.

    Every blue from item level 21 up disenchants into exactly one shard: no
    roll, no split between dust and essence, the same shard every time. That
    makes a floor you can read straight off the shard's own price, and it is
    the one part of this table that needs no expectation at all.

    Epics from 40 to 55 are the weaker version: certain of the material but
    not the count, two to four of it, so the floor is two.

    Each line carries the shard's price and the price net of the auction
    house's cut, which is what you would actually clear reselling it. Buy the
    item under that and the trade cannot lose, whatever the item itself is
    worth to a wearer.
    """
    if not de_table:
        return []
    out = []
    for b in de_table.get("blue", []):
        if b.get("like_green") or not isinstance(b.get("shard"), dict):
            continue
        sid = b["shard"]["id"]
        price = _floor_price(priced.get(sid))
        out.append({
            "quality": "RARE", "lo": b["lo"], "hi": b["hi"],
            "id": sid, "name": b["shard"].get("name"),
            "count": 1, "price": price,
            "line": None if price is None else price * (1 - cut),
        })
    for b in de_table.get("epic", []):
        if b.get("chance") != 1.0 or not isinstance(b.get("main"), dict):
            continue
        m = b["main"]
        price = _floor_price(priced.get(m["id"]))
        lo = m.get("min") or 1
        out.append({
            "quality": "EPIC", "lo": b["lo"], "hi": b["hi"],
            "id": m["id"], "name": m.get("name"),
            "count": lo, "price": price,
            "line": None if price is None else price * lo * (1 - cut),
        })
    return out


def load_disenchant_table(path=DISENCHANT_FILE):
    """The shared disenchant table, or None if the file is not there."""
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def de_id_set(spec):
    """The toolkit's comma list of ids and ranges, as a set."""
    out = set()
    for a, b in re.findall(r"(\d+)-?(\d*),", spec or ""):
        lo = int(a)
        for i in range(lo, (int(b) if b else lo) + 1):
            out.add(i)
    return out


def de_tier(bands, ilvl):
    for b in bands:
        if b["lo"] <= ilvl <= b["hi"]:
            return b
    return None


def can_disenchant(table, quality, item_class, subclass, ilvl, slot, item_id,
                   blocked=None):
    """Whether the game disenchants such an item at all.

    Follows the client's own rule rather than guessing from the name: green
    to purple armour and weapons of an item level there is a band for, never
    a fishing pole, a cosmetic, a shirt or a tabard, and never one of the
    two and a half thousand items the client simply refuses.

    The refusals are not a detail. Wands sit in that list, and so do relics,
    and both carry a quality and an item level that would otherwise read as
    a perfectly good disenchant.
    """
    if not table or ilvl is None or quality is None:
        return False
    if item_class not in ("Armor", "Weapon"):
        return False
    if quality not in ("UNCOMMON", "RARE", "EPIC"):
        return False
    floor = (table["epic"][0]["lo"] if quality == "EPIC"
             else table.get("min_ilvl", 5))
    if ilvl < floor:
        return False
    if subclass in (table.get("exclude_subclass", {}).get(item_class) or ()):
        return False
    if slot is None or slot in (table.get("exclude_slot") or ()):
        return False
    if item_id is not None and blocked is not None and item_id in blocked:
        return False
    return True


def _green_yields(band, item_class):
    """Dust, essence and maybe a shard, as the class takes them.

    Armour is mostly dust and a weapon of the same level mostly essence,
    and in two bands they are not even the same essence.
    """
    sh = band["weapon_shares"] if item_class == "Weapon" else band["armor_shares"]
    ess = band["essence"]
    if item_class == "Weapon" and band.get("weapon_essence"):
        we = band["weapon_essence"]
        ess = {"id": we["id"], "name": we.get("name"),
               "min": ess["min"], "max": ess["max"]}
    out = [
        {"id": band["dust"]["id"], "name": band["dust"].get("name"),
         "p": sh[0], "qty": (band["dust"]["min"] + band["dust"]["max"]) / 2},
        {"id": ess["id"], "name": ess.get("name"),
         "p": sh[1], "qty": (ess["min"] + ess["max"]) / 2},
    ]
    need = 2
    if band.get("shard") and sh[2] > 0:
        out.append({"id": band["shard"]["id"], "name": band["shard"].get("name"),
                    "p": sh[2], "qty": 1})
    return out, need


def disenchant_yields(table, quality, item_class, ilvl, item_id=None,
                      nature=None):
    """What one disenchant gives on average, or None if it gives nothing.

    Each entry is the chance of that outcome and the units it brings when
    it comes up. `need` is how many of them must have a price before the
    total means anything: a green's shard is rare enough that an unpriced
    one can be counted as nothing, but an unpriced dust cannot.
    """
    if not table:
        return None, 0
    if quality == "UNCOMMON":
        band = de_tier(table["green"], ilvl)
        if not band:
            return None, 0
        out, need = _green_yields(band, item_class)
    elif quality == "RARE":
        band = de_tier(table["blue"], ilvl)
        if not band:
            return None, 0
        if band.get("like_green"):
            green = de_tier(table["green"], ilvl)
            if not green:
                return None, 0
            out, need = _green_yields(green, item_class)
        else:
            out = [{"id": band["shard"]["id"], "name": band["shard"].get("name"),
                    "p": 1.0, "qty": 1}]
            need = 1
    else:
        band = de_tier(table["epic"], ilvl)
        if not band:
            return None, 0
        chance = band.get("chance", 1.0)
        out = [{"id": band["main"]["id"], "name": band["main"].get("name"),
                "p": chance,
                "qty": (band["main"]["min"] + band["main"]["max"]) / 2}]
        need = 1
        if band.get("alt"):
            a = band["alt"]
            out.append({"id": a["id"], "name": a.get("name"),
                        "p": round(1 - chance, 6),
                        "qty": (a["min"] + a["max"]) / 2})
    nat = table.get("nature") or {}
    if item_id is not None and nature and item_id in nature:
        out.append({"id": nat.get("id"), "name": nat.get("name"),
                    "p": nat.get("chance", 1.0), "qty": 1})
    return out, need


# How a material's latest lowest buyout is judged before an expected value
# is built on it. Nothing here writes: the stored price stands as it was
# recorded, and only what the Disenchanting view reads is affected.
#
# The house empties and refills an item's book from time to time. Caught
# mid-refill, the cheap lots are simply not there yet, and the lowest buyout
# reads several times its real level — Illusion Dust at 98s against a
# standing 23s. Multiplied by the units a disenchant returns, that turns a
# losing row into an apparent fortune, which is the dangerous direction.
#
# One signal is not enough to act on. A price far off its median is often a
# real move, and a thin book is often a quiet hour. Both at once is the
# refill: the cheap end gone and the price jumping because of it. Only then
# is the reading set aside for the median of the window, and the row says so.
DE_WINDOW = 24
DE_PRICE_RATIO = 2.0
DE_LOT_SHARE = 0.4
DE_MIN_READINGS = 6


def _median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2


def de_material_prices(conn, item_ids, snap, window=DE_WINDOW):
    """A price per material worth building an expected value on.

    For each one: its latest lowest buyout, the median of the window behind
    it, and which of the two to use. Returns {item_id: {...}} carrying both
    figures and why, so the view can show that it set a reading aside rather
    than quietly swapping it.
    """
    out = {}
    if not item_ids:
        return out
    marks = ",".join("?" * len(item_ids))
    # snap is a sqlite3.Row, which has keys() but no get().
    house = snap["house_id"] if "house_id" in snap.keys() else None
    hist = {}
    for r in conn.execute(
            f"SELECT p.item_id, p.min_unit_price AS mn, p.listings AS lots, "
            f"       s.taken_at "
            f"FROM prices p JOIN snapshots s ON s.id = p.snapshot_id "
            f"WHERE p.item_id IN ({marks}) AND s.taken_at <= ? "
            + ("AND s.house_id = ? " if house else "") +
            "ORDER BY s.taken_at DESC",
            (*item_ids, snap["taken_at"], *((house,) if house else ()))):
        rows = hist.setdefault(r["item_id"], [])
        if len(rows) < window:
            rows.append((r["mn"], r["lots"]))

    for item_id in item_ids:
        rows = hist.get(item_id) or []
        if not rows:
            continue
        latest, lots = rows[0]
        med = _median([m for m, _ in rows])
        med_lots = _median([l for _, l in rows])
        suspect = False
        if (len(rows) >= DE_MIN_READINGS and latest is not None
                and med and med_lots):
            off = latest / med >= DE_PRICE_RATIO or latest / med <= 1 / DE_PRICE_RATIO
            thin = lots is not None and lots < med_lots * DE_LOT_SHARE
            suspect = bool(off and thin)
        price = int(round(med)) if (suspect and med) else latest
        out[item_id] = {"price": price, "latest": latest,
                        "median": None if med is None else int(round(med)),
                        "lots": lots,
                        "median_lots": None if med_lots is None else int(med_lots),
                        "readings": len(rows), "suspect": suspect}
    return out


def disenchant_ev(yields, need, by_id, cut=0.05):
    """What one disenchant is worth here, right now.

    Expected value, not a promise: a single green returns one of these
    outcomes and only an average over many lands on this figure.

    Materials are valued at the lowest buyout, because selling them means
    undercutting whoever is cheapest, and net of the auction cut, because
    that is what arrives. An unpriced material past `need` counts as
    nothing; an unpriced one inside it makes the whole row unpriceable,
    which is said rather than quietly read low.
    """
    if not yields:
        return None
    out, gross, missing, set_aside = [], 0.0, [], []
    for i, y in enumerate(yields):
        entry = by_id.get(y["id"])
        # Either a judged price from de_material_prices, or a plain row.
        if entry is None:
            unit, suspect, latest = None, False, None
        elif "price" in entry:
            unit, suspect = entry["price"], entry.get("suspect", False)
            latest = entry.get("latest")
        else:
            unit, suspect, latest = entry.get("min"), False, None
        value = None if unit is None else y["p"] * y["qty"] * unit
        if unit is None:
            if i < need:
                missing.append(y.get("name") or f"item {y['id']}")
        else:
            gross += value
        if suspect:
            set_aside.append(y.get("name") or f"item {y['id']}")
        out.append({"name": y.get("name") or f"item {y['id']}", "id": y["id"],
                    "p": y["p"], "qty": y["qty"], "unit": unit,
                    "value": None if value is None else int(round(value)),
                    **({"suspect": True, "latest": latest} if suspect else {})})
    return {"yields": out, "gross": int(round(gross)),
            "net": int(round(gross * (1 - cut))),
            "unpriced": sorted(set(missing)),
            "set_aside": sorted(set(set_aside))}


def disenchant_rows(table, rows, by_id, cut=0.05):
    """Every listed item worth disenchanting, widest spread first.

    The cost is the lowest buyout, because buying a green means taking the
    cheapest lot rather than clearing several, which is what makes this
    different from buying reagents in bulk.
    """
    if not table:
        return []
    blocked = de_id_set(table.get("blocked"))
    nature = de_id_set((table.get("nature") or {}).get("ids"))
    out = []
    for r in rows:
        kind = (r.get("kind") or "").split(" \u00b7 ")
        cls, sub = kind[0], (kind[1] if len(kind) > 1 else None)
        if not can_disenchant(table, r.get("quality"), cls, sub, r.get("ilvl"),
                              r.get("slot"), r["item_id"], blocked):
            continue
        ys, need = disenchant_yields(table, r["quality"], cls, r["ilvl"],
                                     r["item_id"], nature)
        ev = disenchant_ev(ys, need, by_id, cut)
        if ev is None:
            continue
        ask = r.get("min")
        profit = None if (ask is None or ev["unpriced"]) else ev["net"] - ask
        band = de_tier(table["green" if r["quality"] == "UNCOMMON"
                             else "blue" if r["quality"] == "RARE"
                             else "epic"], r["ilvl"])
        out.append({
            "id": r["item_id"], "name": r["name"], "icon": r.get("icon"),
            "quality": r["quality"], "class": cls, "ilvl": r["ilvl"],
            "band": f"{band['lo']}-{min(band['hi'], 65)}" if band else None,
            "yields": ev["yields"], "gross": ev["gross"], "net": ev["net"],
            "unpriced": ev["unpriced"], "set_aside": ev["set_aside"],
            "ask": ask, "profit": profit,
            "margin": None if (profit is None or not ask) else
                      round(100 * profit / ask, 1),
            "listed": r.get("quantity"), "listings": r.get("listings"),
        })
    out.sort(key=lambda r: (r["profit"] is None, -(r["profit"] or 0)))
    return out


def margin_history(conn, book, by_name, static_by_id, days, house_id=None):
    """What each recipe would have cost and fetched, hour by hour.

    Derived from prices already stored rather than recorded as it happened,
    so it reaches back to the first snapshot and costs no new rows. The
    trade is that the recipe is not versioned: today's reagent list and
    today's auction cut are applied across the whole history, so correcting
    a quantity rewrites the past too. That is the honest reading of it —
    the series says what this recipe would have cost at each hour, not what
    some earlier draft of the file claimed.

    Priced the way the live table prices, or the chart would disagree with
    the row above it: reagents at market, because a batch clears several
    lots; the craft at the lowest buyout, because that is what undercutting
    fetches; a vendor-stocked reagent at the cheaper of catalogue and
    market. Revenue is net of the cut, since nobody ever receives the gross.

    A point needs every reagent and the craft priced in the same snapshot.
    Anything short is dropped rather than carried forward from the hour
    before, so a hole in the chart is a hole in the book and not a guess.
    """
    cut = book.get("ah_cut", 0.05)

    # Resolve the book once. A recipe naming a reagent that has never been
    # listed cannot be costed at any hour, so it is left out entirely rather
    # than drawn as an unbroken run of gaps.
    plans, ids = [], set()
    for r in book.get("recipes", []):
        # By what it makes, as the live table does, so the chart under a
        # transmute is the transmute's own history and not an empty file.
        made = by_name.get((r.get("makes") or r["name"]).lower())
        if not made:
            continue
        parts, ok = [], True
        for entry in r["reagents"]:
            row = by_name.get(entry[0].lower())
            if not row:
                ok = False
                break
            stocked = len(entry) > 2 and entry[2] == "vendor"
            st = static_by_id.get(row["item_id"])
            vendor = ((st["purchase_price"] or 0) if st else 0) if stocked else 0
            parts.append((row["item_id"], entry[1], vendor))
            ids.add(row["item_id"])
        if not ok:
            continue
        ids.add(made["item_id"])
        plans.append((made["item_id"], r["name"], parts))
    if not plans:
        return {}

    # One pass over the window for every item any recipe touches, rather
    # than a query per reagent per recipe. Reagents and crafts overlap
    # between recipes, so this reads each item's history once.
    since = int(time.time()) - days * 86400
    sql = ("SELECT s.id sid, s.taken_at, p.item_id, p.market_price, "
           "p.min_unit_price, p.gone FROM prices p "
           "JOIN snapshots s ON s.id = p.snapshot_id "
           "WHERE s.taken_at >= ? AND p.item_id IN (%s)"
           % ",".join("?" * len(ids)))
    params = [since] + sorted(ids)
    if house_id is not None:
        sql += " AND s.house_id = ?"
        params.append(house_id)

    market, lowest, churn, taken = {}, {}, {}, {}
    for r in conn.execute(sql, params):
        taken[r["sid"]] = r["taken_at"]
        market[(r["sid"], r["item_id"])] = r["market_price"]
        lowest[(r["sid"], r["item_id"])] = r["min_unit_price"]
        churn[(r["sid"], r["item_id"])] = r["gone"]

    order = sorted(taken, key=lambda s: taken[s])
    out = {}
    for item_id, name, parts in plans:
        points = []
        for sid in order:
            cost, ok = 0, True
            for reagent, qty, vendor in parts:
                ah = market.get((sid, reagent))
                unit = min(vendor, ah) if (vendor and ah) else (vendor or ah)
                if not unit:
                    ok = False
                    break
                cost += unit * qty
            gross = lowest.get((sid, item_id))
            if not ok or not gross:
                continue
            # Margin is left to the reader: it is cost and net divided, and
            # storing it would be a third number to keep in step with them.
            points.append([taken[sid], int(round(cost)),
                           int(round(gross * (1 - cut))),
                           churn.get((sid, item_id))])
        if points:
            out[item_id] = {"id": item_id, "name": name, "cut": cut,
                            "points": points}
    return out


def vendor_floor(row):
    """Is this listed below what a vendor pays for it?

    Selling to a vendor costs nothing and takes no buyer, so a buyout under
    sell_price is riskless profit of the difference. It happens when someone
    mis-stacks a price or dumps a grey, and it is gone within minutes, so this
    is a flag to glance at rather than a strategy.
    """
    sell = row.get("vendor_sell")
    buyout = row.get("min")
    return bool(sell and buyout and buyout < sell)


def item_rows(conn, snap, item_ids=None, fallback=None):
    """Current line per item, with 24h and 7d change against lowest buyout.

    Where Blizzard describes an item, Blizzard is used. Where it will not —
    some three thousand of the items on this house, mostly epic world drops
    and set pieces — the fallback fills the name, item level, quality, kind
    and slot so the row is something other than a number. Each such row is
    marked, because it comes from a different source than the rest.
    """
    fallback = load_wowhead_items() if fallback is None else fallback
    sql = ("SELECT p.*, i.name, i.purchase_price, i.sell_price, i.stack, "
           "i.icon, i.preview, i.ilvl "
           "FROM prices p "
           "LEFT JOIN items i ON i.item_id = p.item_id "
           "WHERE p.snapshot_id = ?")
    params = [snap["id"]]

    if item_ids is not None:
        if not item_ids:
            return []
        sql += " AND p.item_id IN (%s)" % ",".join("?" * len(item_ids))
        params.extend(item_ids)

    out = []
    for r in conn.execute(sql, params):
        house = snap["house_id"]
        d1 = price_at(conn, r["item_id"], snap["taken_at"] - 86400, house)
        d7 = price_at(conn, r["item_id"], snap["taken_at"] - 7 * 86400, house)
        # Blizzard first; the fallback only where Blizzard said nothing.
        alt = fallback.get(r["item_id"]) if not r["name"] else None
        out.append({
            "item_id": r["item_id"],
            "name": r["name"] or (alt or {}).get("name")
                    or f"Item {r['item_id']}",
            "icon": r["icon"],
            "quality": item_quality(r["preview"]) or (alt or {}).get("quality"),
            "kind": item_kind(r["preview"]) or (alt or {}).get("kind"),
            "slot": item_slot(r["preview"]) or (alt or {}).get("slot"),
            "ilvl": r["ilvl"] if r["ilvl"] is not None
                    else (alt or {}).get("ilvl"),
            **({"from_wowhead": True} if alt and alt.get("name") else {}),
            "min": r["min_unit_price"],
            "market": r["market_price"],
            "median": r["median_price"],
            "quantity": r["quantity"],
            "listings": r["listings"],
            "bid_only": r["bid_only"],
            "vendor_buy": r["purchase_price"],
            "vendor_sell": r["sell_price"],
            "stack": r["stack"],
            "time_left": {
                "short": r["tl_short"], "medium": r["tl_medium"],
                "long": r["tl_long"], "very_long": r["tl_very_long"],
            },
            # Market against market: the going rate now against the going
            # rate a day or a week ago. Like for like, so what moves is the
            # item rather than whoever happens to be cheapest at each end.
            # A lowest buyout is one seller, and reading it against an old
            # market mixed one seller's undercutting into a figure meant to
            # describe the item.
            "change_24h": pct(r["market_price"], d1["market_price"] if d1 else None),
            "change_7d": pct(r["market_price"], d7["market_price"] if d7 else None),
        })
    return out


def craft_margins(conn, snap):
    """Cost to make each known recipe against what the product sells for.

    The replacement-cost test, automated. A negative margin means the product
    is trading below the cost of its own reagents: either the crafters are
    levelling and dumping output, or you are looking at a reagent that has run
    ahead of the thing it makes.
    """
    prices = {r["item_id"]: r["min_unit_price"]
              for r in conn.execute(
                  "SELECT item_id, min_unit_price FROM prices WHERE snapshot_id = ?",
                  (snap["id"],))}
    names = {r["item_id"]: r["name"]
             for r in conn.execute("SELECT item_id, name FROM items")}
    # Blizzard's own catalogue price, which supersedes the figures seeded into
    # SEED_RECIPES from memory. It is the base price: reputation discounts
    # make the real cost lower, so a margin built on it is conservative.
    vendor_asks = {r["item_id"]: r["purchase_price"] for r in conn.execute(
        "SELECT item_id, purchase_price FROM items "
        "WHERE purchase_price IS NOT NULL AND purchase_price > 0")}

    out = []
    for rec in conn.execute("SELECT * FROM recipes ORDER BY name"):
        reagents, cost, missing = [], 0, []

        for rg in conn.execute(
                "SELECT * FROM recipe_reagents WHERE recipe_id = ?", (rec["id"],)):
            if rg["vendor_price"] is not None:
                # A vendor reagent has no auction price. Prefer Blizzard's
                # figure; the seeded one is only a stand-in until the item's
                # static record has been fetched.
                ask = vendor_asks.get(rg["item_id"])
                unit = ask if ask is not None else rg["vendor_price"]
                source = "vendor" if ask is not None else "vendor, unverified"
            else:
                unit, source = prices.get(rg["item_id"]), "auction"

            if unit is None:
                missing.append(names.get(rg["item_id"]) or f"Item {rg['item_id']}")
                line = None
            else:
                line = unit * rg["quantity"]
                cost += line

            reagents.append({
                "item_id": rg["item_id"],
                "name": names.get(rg["item_id"]) or f"Item {rg['item_id']}",
                "quantity": rg["quantity"],
                "unit": unit,
                "line": line,
                "source": source,
            })

        product = prices.get(rec["product_id"])
        revenue = product * rec["product_qty"] if product is not None else None

        # Margin is only meaningful when every reagent and the product priced.
        margin = None if (revenue is None or missing) else revenue - cost
        out.append({
            "recipe_id": rec["id"],
            "name": rec["name"],
            "profession": rec["profession"],
            "skill": rec["skill"],
            "product_id": rec["product_id"],
            "product_qty": rec["product_qty"],
            "product_name": names.get(rec["product_id"]) or rec["name"],
            "product_price": product,
            "revenue": revenue,
            "cost": cost if not missing else None,
            "margin": margin,
            "margin_pct": (margin / cost * 100.0) if margin is not None and cost else None,
            "missing": missing,
            "reagents": reagents,
        })

    return out


def movers(conn, snap, window, min_quantity, limit):
    """Biggest movers over a window, filtered to items with real volume.

    The volume filter is the point: a thin item swings double digits on one
    listing and tells you nothing.
    """
    rows = []
    for r in conn.execute(
            "SELECT p.*, i.name, i.icon FROM prices p LEFT JOIN items i "
            "ON i.item_id = p.item_id WHERE p.snapshot_id = ? AND p.quantity >= ?",
            (snap["id"], min_quantity)):
        then = price_at(conn, r["item_id"], snap["taken_at"] - window,
                        snap["house_id"])
        if not then or not then["min_unit_price"]:
            continue
        change = pct(r["min_unit_price"], then["min_unit_price"])
        if change is None:
            continue
        rows.append({
            "item_id": r["item_id"],
            "name": r["name"] or f"Item {r['item_id']}",
            "icon": r["icon"],
            "min": r["min_unit_price"],
            "market": r["market_price"],
            "was": then["min_unit_price"],
            "quantity": r["quantity"],
            "listings": r["listings"],
            "change": change,
        })

    rows.sort(key=lambda x: x["change"])
    return {"fallers": rows[:limit], "risers": list(reversed(rows[-limit:]))}


def history(conn, item_id, days, house_id=None):
    since = int(time.time()) - days * 86400
    sql = ("SELECT s.taken_at, p.min_unit_price, p.market_price, "
           "p.median_price, p.quantity, p.gone FROM prices p "
           "JOIN snapshots s ON s.id = p.snapshot_id "
           # A reading with no low is not a price point. The only ones are
           # the hours a since-removed filter wrote over, where the order
           # book that would prove the real low has already been pruned, so
           # the figure cannot be recovered and is not worth inventing. The
           # row stays: its market price and quantity were never touched.
           "WHERE p.item_id = ? AND s.taken_at >= ? "
           "AND p.min_unit_price IS NOT NULL")
    params = [item_id, since]
    if house_id is not None:
        sql += " AND s.house_id = ?"
        params.append(house_id)
    return [{
        "t": r["taken_at"], "min": r["min_unit_price"],
        "market": r["market_price"], "median": r["median_price"],
        "quantity": r["quantity"], "gone": r["gone"],
    } for r in conn.execute(sql + " ORDER BY s.taken_at", params)]


def repair_min_from_depth(conn):
    """Put back the lowest buyout the house actually reported.

    For a while the stored low was filtered: lone lots under a gold were
    skipped so a stray cheap one would not spike the chart. It judged a lot
    by its own asking price, so for about a thousand cheap things that sell
    one at a time it threw away every real lot and kept whatever single
    cleared the floor — a twenty-silver oil came out at eighty gold. The
    filter is gone, but the hours it wrote are in the table.

    They do not have to be guessed at. The order book is kept beside the
    prices for the last twelve snapshots, and its cheapest level is the raw
    lowest buyout by construction, so the true figure can be read straight
    back off it. Only rows that disagree are touched, which makes this safe
    to run again: once every low matches its book, it does nothing.

    Where the book has already been pruned the low cannot be read back at
    all. Those are recognisable all the same — a low above the market price
    is arithmetic that cannot happen — and they are cleared rather than
    guessed at, which drops the point from the history and leaves the
    market price and quantity beside it, neither of which was touched.

    Returns (fixed, cleared, checked, snapshots).
    """
    rows = list(conn.execute(
        "SELECT p.snapshot_id, p.item_id, p.min_unit_price AS stored, "
        "       MIN(d.unit_price) AS actual "
        "FROM prices p JOIN depth d "
        "  ON d.snapshot_id = p.snapshot_id AND d.item_id = p.item_id "
        "GROUP BY p.snapshot_id, p.item_id "
        "HAVING p.min_unit_price IS NOT actual"))
    conn.executemany(
        "UPDATE prices SET min_unit_price = ? "
        "WHERE snapshot_id = ? AND item_id = ?",
        [(r["actual"], r["snapshot_id"], r["item_id"]) for r in rows])
    conn.commit()
    # Whatever the order book can no longer vouch for. With the filter gone
    # the low is the cheapest listing, and the market price averages a slice
    # of the book that the cheapest listing belongs to, so a low above it is
    # arithmetic that cannot happen — it is damage, and only from those same
    # hours. Where the book is gone the true figure cannot be read back, so
    # the low is cleared rather than guessed at and the point drops out of
    # the history. The market price and the quantity beside it were never
    # touched and stay.
    cleared = conn.execute(
        "UPDATE prices SET min_unit_price = NULL "
        "WHERE min_unit_price > market_price").rowcount
    conn.commit()

    checked = conn.execute(
        "SELECT COUNT(*) n FROM (SELECT 1 FROM prices p JOIN depth d "
        "ON d.snapshot_id = p.snapshot_id AND d.item_id = p.item_id "
        "GROUP BY p.snapshot_id, p.item_id)").fetchone()["n"]
    snaps = conn.execute(
        "SELECT COUNT(DISTINCT snapshot_id) n FROM depth").fetchone()["n"]
    return len(rows), cleared, checked, snaps


def cmd_repair(args):
    conn = open_db(args.db)
    fixed, cleared, checked, snaps = repair_min_from_depth(conn)
    print(f"checked {checked:,} readings across {snaps} snapshots still "
          f"holding their order book")
    print(f"put back {fixed:,} lowest buyouts that did not match it")
    print(f"cleared {cleared:,} that no book can vouch for any more")
    if not fixed and not cleared:
        print("nothing to repair: every low is one the book agrees with")
    conn.close()


def depth_rows(conn, snap, item_id):
    return [{
        "level": r["level"],
        "unit_price": r["unit_price"],
        "quantity": r["quantity"],
        "cum_quantity": r["cum_quantity"],
    } for r in conn.execute(
        "SELECT * FROM depth WHERE snapshot_id = ? AND item_id = ? ORDER BY level",
        (snap["id"], item_id))]


#-------------------------------------------------------------------------------
# recipes
#-------------------------------------------------------------------------------

# Seeded from the recipes worth watching on a fresh realm. Vendor-priced
# reagents carry their copper cost, because they have no auction price and
# never go on sale — they are a hard floor under the craft.
#
# The copper figures below are stand-ins written from memory, which for a
# Forever-only item like 248823 was a guess. They are superseded by Blizzard's
# own purchase_price as soon as the item's static record is fetched, and a
# margin still resting on one of them is labelled "vendor (unverified)".
SEED_RECIPES = [
    ("Major Mana Potion", 13444, 1, "Alchemy", 295,
     [(13463, 3, None), (13467, 2, None), (8766, 1, 300)]),
    ("Greater Fire Protection Potion", 13457, 1, "Alchemy", 290,
     [(13463, 1, None), (8838, 1, None), (8766, 1, 300)]),
    ("Potion of Beast Slaying", 250955, 1, "Alchemy", 280,
     [(8846, 2, None), (13466, 2, None), (248823, 1, 30000)]),
    ("Flask of Distilled Wisdom", 13511, 1, "Alchemy", 300,
     [(13463, 30, None), (13467, 10, None), (13468, 1, None), (8766, 1, 300)]),
    ("Flask of Chromatic Resistance", 13513, 1, "Alchemy", 300,
     [(13467, 30, None), (13465, 10, None), (13468, 1, None), (8766, 1, 300)]),
    ("Flask of Natural Swiftness", 274276, 1, "Alchemy", 300,
     [(248825, 18, None), (13467, 6, None), (248822, 1, None), (248823, 1, 30000)]),
    ("Flask of Natural Precision", 274275, 1, "Alchemy", 300,
     [(248825, 12, None), (13463, 9, None), (248822, 1, None), (248823, 1, 30000)]),
    ("Flask of Natural Accuracy", 274273, 1, "Alchemy", 300,
     [(248824, 12, None), (13464, 9, None), (248822, 1, None), (248823, 1, 30000)]),
    ("Flask of Natural Aggression", 274274, 1, "Alchemy", 300,
     [(248824, 18, None), (13465, 6, None), (248822, 1, None), (248823, 1, 30000)]),
]

SEED_NAMES = {
    8766: "Crystal Vial", 8838: "Sungrass", 8846: "Gromsblood",
    13444: "Major Mana Potion", 13457: "Greater Fire Protection Potion",
    13463: "Dreamfoil", 13464: "Golden Sansam", 13465: "Mountain Silversage",
    13466: "Plaguebloom", 13467: "Icecap", 13468: "Black Lotus",
    13511: "Flask of Distilled Wisdom", 13513: "Flask of Chromatic Resistance",
    248822: "Death Lotus", 248823: "Imbued Vial", 248824: "Demonsage",
    248825: "Marefoil", 250955: "Potion of Beast Slaying",
    274273: "Flask of Natural Accuracy", 274274: "Flask of Natural Aggression",
    274275: "Flask of Natural Precision", 274276: "Flask of Natural Swiftness",
}


def add_recipe(conn, name, product_id, product_qty, profession, skill, reagents):
    cur = conn.execute(
        "INSERT INTO recipes(name, product_id, product_qty, profession, skill) "
        "VALUES(?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
        "product_id = excluded.product_id, product_qty = excluded.product_qty, "
        "profession = excluded.profession, skill = excluded.skill",
        (name, product_id, product_qty, profession, skill))

    rid = cur.lastrowid
    if not rid:
        rid = conn.execute(
            "SELECT id FROM recipes WHERE name = ?", (name,)).fetchone()["id"]

    conn.execute("DELETE FROM recipe_reagents WHERE recipe_id = ?", (rid,))
    conn.executemany(
        "INSERT INTO recipe_reagents(recipe_id, item_id, quantity, vendor_price) "
        "VALUES(?, ?, ?, ?)", [(rid, i, q, v) for i, q, v in reagents])
    return rid


def cmd_recipes(args):
    conn = open_db(args.db)

    if args.seed:
        for name, pid, qty, prof, skill, reagents in SEED_RECIPES:
            add_recipe(conn, name, pid, qty, prof, skill, reagents)
        conn.executemany(
            "INSERT INTO items(item_id, name) VALUES(?, ?) "
            "ON CONFLICT(item_id) DO UPDATE SET name = COALESCE(items.name, excluded.name)",
            list(SEED_NAMES.items()))
        conn.commit()
        print(f"seeded {len(SEED_RECIPES)} recipes")
        print("seeded vendor costs are stand-ins until each item's static "
              "record is fetched; Blizzard's figure wins once it arrives")
        return

    if args.vendor:
        item_id, copper = int(args.vendor[0]), parse_money(args.vendor[1])
        n = conn.execute(
            "UPDATE recipe_reagents SET vendor_price = ? WHERE item_id = ? "
            "AND vendor_price IS NOT NULL", (copper, item_id)).rowcount
        conn.commit()
        print(f"set vendor price {money(copper)} on {n} reagent row(s)")
        return

    rows = conn.execute(
        "SELECT r.name, r.profession, r.skill, COUNT(*) n FROM recipes r "
        "JOIN recipe_reagents g ON g.recipe_id = r.id GROUP BY r.id "
        "ORDER BY r.name").fetchall()
    if not rows:
        print("no recipes. Load the starting set with: recipes --seed")
    for r in rows:
        print(f"{r['name']:<36} {r['profession'] or '':<12} "
              f"{r['skill'] or '':>4}  {r['n']} reagents")


def cmd_margins(args):
    conn = open_db(args.db)
    snap = latest_snapshot(conn)
    if not snap:
        sys.exit("no snapshots yet — run `pull` first")

    rows = craft_margins(conn, snap)
    if not rows:
        sys.exit("no recipes. Load the starting set with: recipes --seed")

    priced = [r for r in rows if r["margin"] is not None]
    priced.sort(key=lambda r: r["margin"])

    print(f"{iso(snap['taken_at'])} UTC\n")
    print(f"{'recipe':<34} {'cost':>12} {'sells':>12} {'margin':>12} {'%':>8}")
    print("-" * 84)
    for r in priced:
        print(f"{r['name']:<34} {money(r['cost']):>12} {money(r['revenue']):>12} "
              f"{money(r['margin']):>12} {r['margin_pct']:>7.0f}%")

    unpriced = [r for r in rows if r["margin"] is None]
    if unpriced:
        print("\nnot priceable yet:")
        for r in unpriced:
            why = ", ".join(r["missing"]) if r["missing"] else "product not listed"
            print(f"  {r['name']:<34} {why}")


#-------------------------------------------------------------------------------
# local web tracker
#-------------------------------------------------------------------------------

def build_api(db_path):
    """Return a dict of route -> handler. Each handler gets its own
    connection, since the server is threaded and sqlite connections are not
    safe to share across threads."""

    def with_db(fn):
        def wrapped(query):
            conn = open_db(db_path)
            try:
                return fn(conn, query)
            finally:
                conn.close()
        return wrapped

    @with_db
    def summary(conn, q):
        snap = latest_snapshot(conn)
        if not snap:
            return {"ready": False,
                    "hint": "No snapshots yet. Run: forever_ah.py pull --house <id>"}

        watched = [r["item_id"] for r in conn.execute("SELECT item_id FROM watch")]
        return {
            "ready": True,
            "snapshot": {
                "taken_at": snap["taken_at"],
                "house_id": snap["house_id"],
                "region": snap["region"],
                "item_count": snap["item_count"],
            },
            "snapshots": conn.execute(
                "SELECT COUNT(*) n FROM snapshots").fetchone()["n"],
            "items": item_rows(conn, snap, watched),
        }

    @with_db
    def item(conn, q):
        item_id = int(q.get("id", [0])[0])
        snap = latest_snapshot(conn)
        if not snap:
            return {"error": "no snapshots"}
        rows = item_rows(conn, snap, [item_id])
        return {
            "item": rows[0] if rows else None,
            "history": history(conn, item_id, int(q.get("days", [30])[0]),
                               snap["house_id"]),
            "depth": depth_rows(conn, snap, item_id),
            "watched": bool(conn.execute(
                "SELECT 1 FROM watch WHERE item_id = ?", (item_id,)).fetchone()),
        }

    @with_db
    def movers_route(conn, q):
        snap = latest_snapshot(conn)
        if not snap:
            return {"fallers": [], "risers": []}
        return movers(conn, snap,
                      window=int(q.get("window", [86400])[0]),
                      min_quantity=int(q.get("min_qty", [50])[0]),
                      limit=int(q.get("limit", [20])[0]))

    @with_db
    def margins_route(conn, q):
        snap = latest_snapshot(conn)
        if not snap:
            return {"rows": []}
        return {"rows": craft_margins(conn, snap)}

    @with_db
    def search(conn, q):
        term = (q.get("q", [""])[0] or "").strip()
        if len(term) < 2:
            return {"results": []}
        snap = latest_snapshot(conn)
        rows = conn.execute(
            "SELECT i.item_id, i.name FROM items i WHERE i.name LIKE ? "
            "ORDER BY LENGTH(i.name) LIMIT 25", (f"%{term}%",)).fetchall()
        listed = set()
        if snap:
            listed = {r["item_id"] for r in conn.execute(
                "SELECT item_id FROM prices WHERE snapshot_id = ?", (snap["id"],))}
        return {"results": [{"item_id": r["item_id"], "name": r["name"],
                             "listed": r["item_id"] in listed} for r in rows]}

    @with_db
    def watch_route(conn, q):
        item_id = int(q.get("id", [0])[0])
        if q.get("action", ["add"])[0] == "remove":
            conn.execute("DELETE FROM watch WHERE item_id = ?", (item_id,))
        else:
            conn.execute("INSERT OR IGNORE INTO watch(item_id) VALUES(?)", (item_id,))
        conn.commit()
        return {"ok": True}

    return {
        "/api/summary": summary,
        "/api/item": item,
        "/api/movers": movers_route,
        "/api/margins": margins_route,
        "/api/search": search,
        "/api/watch": watch_route,
    }


def cmd_serve(args):
    import http.server
    import json as _json
    import threading

    here = os.path.dirname(os.path.abspath(__file__))
    page = os.path.join(here, "dashboard.html")
    routes = build_api(args.db)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            if args.verbose:
                super().log_message(fmt, *a)

        def _send(self, body, ctype, status=200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)

            if parsed.path in routes:
                try:
                    payload = routes[parsed.path](query)
                    body = _json.dumps(payload).encode()
                    self._send(body, "application/json")
                except Exception as exc:
                    body = _json.dumps({"error": str(exc)}).encode()
                    self._send(body, "application/json", 500)
                return

            if parsed.path in ("/", "/index.html"):
                if not os.path.exists(page):
                    self._send(b"dashboard.html is missing next to forever_ah.py",
                               "text/plain", 500)
                    return
                with open(page, "rb") as fh:
                    self._send(fh.read(), "text/html; charset=utf-8")
                return

            self._send(b"not found", "text/plain", 404)

    if args.auto_pull:
        def loop():
            while True:
                time.sleep(args.auto_pull * 60)
                try:
                    pull_args = argparse.Namespace(
                        db=args.db, region=args.region, ruleset=args.ruleset,
                        house=args.auto_pull_house, force=False, keep_days=0,
                        levels=12, auction_ids=False, keep_id_snapshots=3)
                    cmd_pull(pull_args)
                except Exception as exc:
                    print(f"auto-pull failed: {exc}", file=sys.stderr)

        threading.Thread(target=loop, daemon=True).start()
        print(f"auto-pull every {args.auto_pull} min for house {args.auto_pull_house}")

    server = http.server.ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"tracker on http://{args.host}:{args.port}  (ctrl-c to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


#-------------------------------------------------------------------------------
# static export, for GitHub Pages
#-------------------------------------------------------------------------------

# Per-item history files are written for the recipe book, the watchlist and
# the biggest markets. Writing one for every item would mean thousands of
# files rewritten every pull.
#
# Ranked by value listed — quantity times lowest buyout — not by unit count.
# Counting units tracks whatever stacks highest: cheap food and ore beat
# Righteous Orb, which carries several thousand gold on the board but sits in
# stacks of one. Value is what a trader is actually looking at.
# Items outside the scanner's set that also get hourly history, ranked by
# value listed. Zero: everything on the board carries a daily series anyway,
# so this would only buy hourly detail on things nobody has asked to track,
# and it is the whole of the export's growth.
HISTORY_ITEM_CAP = 0

# How much of an untracked item's history stays hour by hour. A week covers
# reading an item you have just come across; beyond that a daily close is
# what anyone looks at anyway, and it is what keeps the export flat.
UNTRACKED_FULL_DAYS = 7

# Hourly detail for the last week, one point a day before that. Nobody reads
# an hour-by-hour price from three months ago, and keeping the full
# resolution makes each file ten times larger for no gain.
# Every point we keep, rather than a close per day beyond the first week.
# Downsampling stays in place and tested, because the export grows linearly
# with this and will want it back: see the note in export_site.
FULL_RESOLUTION_DAYS = 120


def downsample(points, full_days=FULL_RESOLUTION_DAYS, now=None):
    """Keep every point inside the recent window, one a day before it.

    The kept point for an older day is that day's last, so the series reads
    as a consistent end-of-day close rather than a sample at a drifting hour.

    Prices are levels and a close represents them. Vanished listings are a
    flow: the last hour of a day is not that day's churn, so it is summed
    across the day instead. Keeping the close there would quietly turn a
    daily total into whatever happened between 23:00 and midnight.
    """
    if not points:
        return points
    now = now if now is not None else int(time.time())
    cutoff = now - full_days * 86400

    by_day, totals, recent = {}, {}, []
    for p in points:
        if p["t"] >= cutoff:
            recent.append(p)
        else:
            day = p["t"] // 86400
            by_day[day] = p                      # later points win the day
            if p.get("gone") is not None:
                totals[day] = totals.get(day, 0) + p["gone"]

    kept = []
    for day, p in sorted(by_day.items()):
        if day in totals:
            p = {**p, "gone": totals[day]}
        kept.append(p)
    return kept + recent


def export_site(conn, out_dir, history_days=120):
    """Write the JSON a static dashboard reads. Returns a count summary.

    Layout:
        meta.json          snapshot time, house, totals
        latest.json        every item's current line — powers table and search
        margins.json       craft cost against sale price
        items/<id>.json    history and depth, fetched only when opened
    """
    snap = latest_snapshot(conn)
    if not snap:
        raise RuntimeError("no snapshots to export")

    items_dir = os.path.join(out_dir, "items")
    os.makedirs(items_dir, exist_ok=True)

    def write(path, payload):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp, path)

    rows = item_rows(conn, snap)
    rows.sort(key=lambda r: -((r["quantity"] or 0) * (r["min"] or 0)))

    # One pass to collect the categories present, so each row can carry an
    # index instead of repeating "Trade Goods · Herb" a thousand times.
    kinds = sorted({r["kind"] for r in rows if r["kind"]})
    kind_ix = {k: i for i, k in enumerate(kinds)}

    # Short keys: this file is fetched on every page load and committed hourly,
    # so its size is both bandwidth and repo growth.
    write(os.path.join(out_dir, "latest.json"), {
        "kinds": kinds,
        "items": [{
            "i": r["item_id"], "n": r["name"], "m": r["min"], "k": r["market"],
            "d": r["median"], "q": r["quantity"], "l": r["listings"],
            "c1": None if r["change_24h"] is None else round(r["change_24h"], 1),
            "c7": None if r["change_7d"] is None else round(r["change_7d"], 1),
            # Listed at or under what a vendor pays for it. Only sent when
            # true, because it is rare and this file loads on every visit.
            **({"vf": 1} if vendor_floor(r) else {}),
            # Art, for the handful of items a view actually draws. Sent only
            # where there is one, so the file does not carry a URL per item
            # for the several thousand nobody looks at.
            **({"ic": r["icon"]} if r["icon"] else {}),
            # Quality, so a name can carry its rarity colour. Same story as
            # the art: only where we have it.
            **({"ql": r["quality"]} if r["quality"] else {}),
            # What the item is, for the scanner to filter on. Sent as an
            # index into the categories list beside this one rather than the
            # words: there are a few dozen of them across thousands of rows,
            # and the strings would be most of the file.
            **({"kd": kind_ix[r["kind"]]} if r["kind"] else {}),
            # Marked because the name, level and kind on this row came from
            # Wowhead rather than Blizzard, who publishes nothing for it.
            **({"wh": 1} if r.get("from_wowhead") else {}),
        } for r in rows],
    })

    margins = craft_margins(conn, snap)
    write(os.path.join(out_dir, "margins.json"), {"rows": margins})

    # The shared watchlist and positions live in a repo file, not in the
    # database. Reading only the DB's watch table meant anything watched from
    # the site fell outside the tracked set and never got a history file.
    user = load_user()

    # One scanner decides what a view draws, and the same answer serves the
    # icons, the tooltips and the resolution a history is kept at. This used
    # to build its own set from the seeded recipe table, which is a different
    # and older list than the recipe books the site actually prices against,
    # so the rule meant to protect a book's reagents was protecting something
    # else.
    keep = set(shown_item_ids(conn, user))
    keep |= {r["item_id"] for r in conn.execute("SELECT item_id FROM watch")}
    if HISTORY_ITEM_CAP:
        keep |= {r["item_id"] for r in rows[:HISTORY_ITEM_CAP]}

    static = {r["item_id"]: r for r in conn.execute(
        "SELECT item_id, purchase_price, sell_price, stack, preview, ilvl "
        "FROM items")}

    # Profession plans price against the current book. Names are matched
    # case-insensitively; a duplicate name keeps the most-listed row, since
    # that is the one a shopper would actually be buying.
    by_name = {}
    for r in rows:
        if not r["name"]:
            continue
        key = r["name"].lower()
        if key not in by_name or r["quantity"] > by_name[key]["quantity"]:
            by_name[key] = r
    # Disenchant yields name their materials by id, which is steadier than
    # a name: the table comes from the client, not from this board.
    by_id = {r["item_id"]: r for r in rows}
    professions = [price_profession(p, by_name, static)
                   for p in load_professions()]
    write(os.path.join(out_dir, "professions.json"), professions)

    # What the board is worth to an enchanter. Derived from prices already
    # here plus the shared table, so it costs no extra fetching.
    de_table = load_disenchant_table()
    de_rows, de_prices = [], {}
    if de_table:
        # Judge each material's latest reading before anything is built on
        # it. Read-only: what is stored stays exactly as it was recorded.
        mats = sorted({y["id"] for q, c in (("UNCOMMON", "Armor"),
                                            ("UNCOMMON", "Weapon"),
                                            ("RARE", "Armor"), ("EPIC", "Armor"))
                       for lv in range(de_table.get("min_ilvl", 5), 66)
                       for y in (disenchant_yields(de_table, q, c, lv)[0] or ())})
        judged = de_material_prices(conn, mats, snap)
        de_prices = {str(k): v for k, v in judged.items() if v.get("suspect")}
        priced = {k: (judged.get(k) or {"min": v["min"]})
                  for k, v in by_id.items()}
        priced.update({k: v for k, v in judged.items()})
        de_rows = disenchant_rows(de_table, rows, priced)
    write(os.path.join(out_dir, "disenchant.json"), {
        "source": (de_table or {}).get("source"),
        "salvager": (de_table or {}).get("salvager"),
        "guard": {"window": DE_WINDOW, "ratio": DE_PRICE_RATIO,
                  "lot_share": DE_LOT_SHARE, "set_aside": de_prices},
        "floors": disenchant_floors(de_table, priced if de_table else {}),
        "rows": de_rows,
    })
    books = load_recipe_books()
    write(os.path.join(out_dir, "recipebook.json"),
          [price_recipe_book(b, by_name, static) for b in books])

    # A file per craft rather than one file for the book: the chart is only
    # read when a margin is clicked, and the whole book's history would be
    # fetched on every visit to the Professions tab to draw nothing.
    margin_dir = os.path.join(out_dir, "margins")
    os.makedirs(margin_dir, exist_ok=True)
    margin_files, margin_points = set(), 0
    for b in books:
        for craft, series in margin_history(
                conn, b, by_name, static, history_days,
                snap["house_id"]).items():
            write(os.path.join(margin_dir, f"{craft}.json"), series)
            margin_files.add(f"{craft}.json")
            margin_points += len(series["points"])
    for name in os.listdir(margin_dir):
        if name.endswith(".json") and name not in margin_files:
            os.remove(os.path.join(margin_dir, name))

    # Everything on the board gets a file, so nothing ever answers a click
    # with an empty chart. The scanner's items keep every point. The rest
    # keep the last week hour by hour and a close a day before that: 281
    # points at full retention, which never grows again, and the recent week
    # is the part anyone reads on an item they have just found.
    written = daily = 0
    wanted_files = set()
    for item_id in sorted({r["item_id"] for r in rows} | keep):
        full = item_id in keep
        hist = history(conn, item_id, history_days, snap["house_id"])
        if not full:
            hist = downsample(hist, full_days=UNTRACKED_FULL_DAYS)
        if not hist:
            continue
        wanted_files.add(f"{item_id}.json")
        if not full:
            daily += 1
        s = static.get(item_id)
        write(os.path.join(items_dir, f"{item_id}.json"), {
            "id": item_id,
            # Blizzard's own vendor figures. Buy is what a vendor charges if
            # one stocks it at all; sell is what any vendor pays you.
            "vendor_buy": s["purchase_price"] if s else None,
            "vendor_sell": s["sell_price"] if s else None,
            "stack": s["stack"] if s else None,
            **({"tooltip": tip} if s and (tip := tooltip_payload(
                   s["preview"], s["ilvl"]))
               else {}),
            # Fifth slot is listings that vanished in the hour before this
            # point: null until the ids have been collected for two snapshots
            # running, and 0 is a real reading, not a gap.
            "history": [[h["t"], h["min"], h["market"], h["quantity"],
                         h["gone"]] for h in hist],
            # Said plainly rather than guessed from the spacing. Not
            # "daily": the recent week is hour by hour here too, and only
            # what is older has been collapsed.
            **({} if full else {"coarse": True}),
            "depth": depth_payload(depth_rows(conn, snap, item_id)),
        })
        written += 1

    # A file nobody writes any more is a file that serves yesterday's prices
    # for ever. Anything left behind by an item leaving the board, or by the
    # scanner's set shrinking, goes now.
    stale = 0
    for name in os.listdir(items_dir):
        if name.endswith(".json") and name not in wanted_files:
            os.remove(os.path.join(items_dir, name))
            stale += 1

    # The watchlist and positions are published from a file in the repo so
    # every device reads the same list. Browser storage alone meant each
    # device kept its own, which is useless across four of them.
    if user:
        write(os.path.join(out_dir, "user.json"), {
            "lists": user_lists(user),
            # The flat list stays in the payload: it is what the health
            # check and any older cached page read.
            "watch": watched_ids(user),
            "positions": [{k: v for k, v in p.items() if k in ("i", "q", "c")}
                          for p in user.get("positions", [])],
            # Items held, as a bare set of ids. Deliberately not derived from
            # positions: positions carry quantity and cost and are on their
            # way out, and a badge that disappeared with them would be a
            # surprise. Ids only, so it costs nothing to keep.
            "owned": owned_ids(user),
            # No revision stamp: it was the file's mtime, which on a fresh
            # checkout is the checkout time, so it advanced on every pull and
            # the site read that as "Claude folded your edits in". The site
            # compares content now.
        })

    write(os.path.join(out_dir, "meta.json"), {
        "taken_at": snap["taken_at"],
        "published_at": published_at(snap["last_modified"]),
        "house_id": snap["house_id"],
        "region": snap["region"],
        "item_count": snap["item_count"],
        "snapshots": conn.execute(
            "SELECT COUNT(*) n FROM snapshots").fetchone()["n"],
        "tracked": written,
        "generated_at": int(time.time()),
    })

    priced = sum(1 for r in rows if r["vendor_sell"] is not None)
    # Which crafts still rest on a figure written from memory rather than on
    # Blizzard's. Printed because the site is the only other place it shows.
    unverified = sorted({g["name"] for m in margins for g in m["reagents"]
                         if g["source"] == "vendor, unverified"})
    vendor_lines = sorted({(g["name"], g["unit"], g["source"])
                           for m in margins for g in m["reagents"]
                           if g["source"].startswith("vendor")})
    return {"items": len(rows), "tracked": written, "daily": daily,
            "stale_removed": stale, "recipes": len(margins),
            "margin_series": len(margin_files), "margin_points": margin_points,
            "vendor_priced": priced, "unverified": unverified,
            "vendor_reagents": vendor_lines,
            "vendor_floor": sum(1 for r in rows if vendor_floor(r))}


def cmd_export(args):
    conn = open_db(args.db)
    try:
        summary = export_site(conn, args.out, args.history_days)
    except RuntimeError as exc:
        sys.exit(str(exc))
    print(f"exported {summary['items']:,} items, {summary['tracked']:,} with "
          f"history ({summary['daily']:,} of them thinned past a week), "
          f"{summary['recipes']} recipes -> {args.out}")
    if summary["stale_removed"]:
        print(f"removed {summary['stale_removed']:,} item file(s) no longer "
              f"wanted")
    # Full resolution means the per-item files grow with every pull rather
    # than levelling off, so the size is worth watching rather than
    # discovering when a publish fails.
    total = sum(os.path.getsize(os.path.join(root, f))
                for root, _, files in os.walk(args.out) for f in files)
    biggest = max((os.path.getsize(os.path.join(args.out, "items", f))
                   for f in os.listdir(os.path.join(args.out, "items"))),
                  default=0) if os.path.isdir(
                      os.path.join(args.out, "items")) else 0
    print(f"site {total / 1e6:.1f} MB, largest item file "
          f"{biggest / 1e3:.0f} KB")
    print(f"vendor prices on {summary['vendor_priced']:,} items, "
          f"{summary['vendor_floor']:,} listed under the vendor floor")
    for name, unit, source in summary["vendor_reagents"]:
        print(f"  vendor reagent  {name}  {money(unit)}  [{source}]")


def health_report(conn, site_dir):
    """Check the database and the exported site. Returns (lines, problems).

    Run inside the workflow because nothing outside it can reach either the
    cache or the published files. Everything a silent failure would show up
    in first: corruption, a stalled pull, a watched item with no chart.
    """
    lines, problems = [], []

    bad = conn.execute("PRAGMA quick_check").fetchone()[0]
    lines.append(f"integrity          {bad}")
    if bad != "ok":
        problems.append(f"database integrity: {bad}")

    snaps = conn.execute(
        "SELECT COUNT(*) n, MIN(taken_at) lo, MAX(taken_at) hi FROM snapshots"
    ).fetchone()
    if not snaps["n"]:
        problems.append("no snapshots stored")
        return lines, problems

    span_h = (snaps["hi"] - snaps["lo"]) / 3600
    age_m = (time.time() - snaps["hi"]) / 60
    lines.append(f"snapshots          {snaps['n']:,} over {span_h:.1f}h, "
                 f"newest {age_m:.0f} min old")
    if age_m > 150:
        problems.append(f"newest snapshot is {age_m:.0f} minutes old")

    # The biggest gap tells you whether the hourly promise is being kept,
    # which a count alone hides.
    times = [r["taken_at"] for r in conn.execute(
        "SELECT taken_at FROM snapshots ORDER BY taken_at")]
    gaps = [(b - a) / 3600 for a, b in zip(times, times[1:])]
    if gaps:
        lines.append(f"longest gap        {max(gaps):.1f}h "
                     f"(median {sorted(gaps)[len(gaps) // 2]:.2f}h)")

    # Blizzard stamps each response with the moment the house was published.
    # Our polling minute is arbitrary; this is the market's own clock, and it
    # says how often to poll and when.
    stamps = [r["last_modified"] for r in conn.execute(
        "SELECT last_modified FROM snapshots "
        "WHERE last_modified IS NOT NULL ORDER BY taken_at DESC LIMIT 48")]
    if stamps:
        lines.append(f"last published     {stamps[0]}")
        mins = []
        for raw in stamps:
            try:
                mins.append(datetime.strptime(
                    raw, "%a, %d %b %Y %H:%M:%S %Z").minute)
            except ValueError:
                pass
        if mins:
            # A tally rather than a list: over a day the question is whether
            # one minute dominates, not what the sequence was.
            tally = {}
            for m in mins:
                tally[m] = tally.get(m, 0) + 1
            lines.append("publish minute     " + ", ".join(
                f":{m:02d} x{n}" for m, n in
                sorted(tally.items(), key=lambda kv: (-kv[1], kv[0])))
                + f"  (of {len(mins)})")

    for table in ("prices", "depth", "auction_ids", "items"):
        n = conn.execute(f"SELECT COUNT(*) n FROM {table}").fetchone()["n"]
        lines.append(f"{table:<18} {n:,} rows")

    named = conn.execute(
        "SELECT COUNT(*) n FROM items WHERE name IS NOT NULL").fetchone()["n"]
    vendor = conn.execute("SELECT COUNT(*) n FROM items "
                          "WHERE sell_price IS NOT NULL").fetchone()["n"]
    todo = conn.execute("SELECT COUNT(*) n FROM items "
                        "WHERE checked_at IS NULL").fetchone()["n"]
    lines.append(f"names              {named:,} resolved, {vendor:,} with "
                 f"vendor prices, {todo:,} awaiting lookup")

    # The exported site is what he actually reads, so check the files rather
    # than trusting that export returned without raising.
    if not os.path.isdir(site_dir):
        problems.append(f"no site directory at {site_dir}")
        return lines, problems

    def load(name):
        path = os.path.join(site_dir, name)
        if not os.path.exists(path):
            problems.append(f"missing {name}")
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError) as exc:
            problems.append(f"{name} is unreadable: {exc}")
            return None

    meta, latest, user = load("meta.json"), load("latest.json"), load("user.json")
    if latest is not None:
        n = len(latest.get("items", []))
        lines.append(f"latest.json        {n:,} items")
        if n < 1000:
            problems.append(f"latest.json holds only {n} items")
    if meta is not None and latest is not None:
        ids = {i["i"] for i in latest["items"]}
        watched = [int(i) for i in (user or {}).get("watch", [])]
        held = [int(p["i"]) for p in (user or {}).get("positions", [])
                if p.get("i")]
        thin = []
        for iid in sorted(set(watched) | set(held)):
            path = os.path.join(site_dir, "items", f"{iid}.json")
            if not os.path.exists(path):
                thin.append(f"{iid} (no file)")
                continue
            with open(path, encoding="utf-8") as fh:
                pts = len(json.load(fh).get("history", []))
            if pts < 2:
                thin.append(f"{iid} ({pts} point)")
        lines.append(f"watched and held   {len(set(watched) | set(held))} items, "
                     f"{len(set(watched) | set(held)) - len(thin)} charted")
        # Named here so a wrong id in user.json shows up as an unresolved
        # number rather than quietly tracking something nobody meant.
        named_rows = {r["item_id"]: r["name"] for r in conn.execute(
            "SELECT item_id, name FROM items")}
        snap = latest_snapshot(conn)
        tracked = sorted(set(watched) | set(held))
        now_rows = {r["item_id"]: r for r in item_rows(conn, snap, tracked)}
        for iid in tracked:
            tag = "held" if iid in held else "    "
            name = named_rows.get(iid) or "(unresolved)"
            r = now_rows.get(iid)
            if not r:
                lines.append(f"  {tag} {iid:<8} {name}")
                continue
            d1 = "" if r["change_24h"] is None else f"{r['change_24h']:+.0f}%"
            lines.append(
                f"  {tag} {iid:<8} {name:<30} min {money(r['min']):>11}"
                f"  mkt {money(r['market']):>11}  qty {r['quantity']:>6,}"
                f"  24h {d1:>7}")

        # For anything held, the ladder decides whether a quoted price is a
        # market or one optimistic listing nobody is going to take.
        for iid in sorted(held):
            rung = depth_rows(conn, snap, iid)[:5]
            if rung:
                lines.append(f"  depth {iid:<8} " + "  ".join(
                    f"{money(d['unit_price'])} x{d['quantity']}"
                    for d in rung))
        if thin:
            problems.append("no usable history for " + ", ".join(thin))
        gone = [i for i in watched if i not in ids]
        if gone:
            problems.append("watched but not listed right now: "
                            + ", ".join(map(str, gone)))

    n_items = len(os.listdir(os.path.join(site_dir, "items"))) \
        if os.path.isdir(os.path.join(site_dir, "items")) else 0
    lines.append(f"item files         {n_items:,}")
    return lines, problems


def cmd_check(args):
    conn = open_db(args.db)
    lines, problems = health_report(conn, args.site)
    for line in lines:
        print(line)
    if problems:
        print(f"\n{len(problems)} PROBLEM(S):")
        for p in problems:
            print("  -", p)
    else:
        print("\nno problems found")


def cmd_status(args):
    conn = open_db(args.db)
    snaps = conn.execute(
        "SELECT COUNT(*) n, MIN(taken_at) lo, MAX(taken_at) hi FROM snapshots"
    ).fetchone()
    prices = conn.execute("SELECT COUNT(*) n FROM prices").fetchone()["n"]
    watched = conn.execute("SELECT COUNT(*) n FROM watch").fetchone()["n"]

    print(f"database     {args.db}")
    size = os.path.getsize(args.db) if os.path.exists(args.db) else 0
    print(f"size         {size / 1e6:.1f} MB")
    print(f"snapshots    {snaps['n']:,}")
    if snaps["n"]:
        print(f"oldest       {iso(snaps['lo'])} UTC")
        print(f"newest       {iso(snaps['hi'])} UTC")
    print(f"price rows   {prices:,}")
    print(f"watchlist    {watched}")


# ------------------------------------------------------------------------------
# cli
# ------------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Auction house price history for WoW: Forever.")
    ap.add_argument("--db", default=DEFAULT_DB, help=f"default {DEFAULT_DB}")
    ap.add_argument("--region", default=DEFAULT_REGION, choices=["us", "eu", "kr", "tw"])
    ap.add_argument("--ruleset", type=int, default=DEFAULT_RULESET,
                    help="1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP "
                         "(houses are identical across rulesets)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("houses", help="list rulesets and auction house ids")
    p.set_defaults(func=cmd_houses)

    p = sub.add_parser("pull", help="fetch a house and store a snapshot")
    p.add_argument("--house", type=int, required=True)
    p.add_argument("--force", action="store_true",
                   help="store even if unchanged since the last pull")
    # Zero means never: deleting a snapshot cannot be undone, and at 4.4 MB a
    # day the raw history is cheap for a long time yet. The database moves to
    # storage of its own before anything is thrown away.
    p.add_argument("--keep-days", type=int, default=0,
                   help="delete snapshots older than this (0 = keep everything)")
    p.add_argument("--levels", type=int, default=12,
                   help="depth price levels to store per item (default 12)")
    p.add_argument("--auction-ids", action="store_true",
                   help="also store auction ids (experimental; see README)")
    p.add_argument("--keep-id-snapshots", type=int, default=12,
                   help="snapshots of auction ids to retain (default 12, "
                        "about half a day at hourly pulls)")
    p.add_argument("--keep-depth-snapshots", type=int, default=12,
                   help="snapshots of order book to retain (default 12; only "
                        "the newest is ever read, the rest are a half-day of "
                        "raw backup)")
    p.set_defaults(func=cmd_pull)

    p = sub.add_parser("depth", help="order book for one item")
    p.add_argument("item", type=int)
    p.add_argument("--under", help="also report units at or under this price")
    p.set_defaults(func=cmd_depth)

    p = sub.add_parser("report", help="watchlist with 24h and 7d change")
    p.add_argument("--item", type=int, nargs="*", help="ad-hoc item ids")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("watch", help="manage the watchlist")
    p.add_argument("--add", type=int, nargs="+")
    p.add_argument("--remove", type=int, nargs="+")
    p.add_argument("--name", nargs="+", metavar=("ITEM_ID", "NAME"))
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("icons", help="fetch item art for everything drawn")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--workers", type=int, default=8)
    p.set_defaults(func=cmd_icons)

    p = sub.add_parser("tooltips", help="fetch in-game tooltips for "
                                        "everything drawn")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--all", action="store_true",
                   help="every item on the board, not only what is drawn")
    p.add_argument("--force", action="store_true",
                   help="refetch even items whose tooltip is still current")
    p.set_defaults(func=cmd_tooltips)

    p = sub.add_parser("history", help="every snapshot for one item")
    p.add_argument("item", type=int)
    p.add_argument("--csv", action="store_true")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("names", help="resolve item names from the static API")
    p.add_argument("--watched", action="store_true",
                   help="only items on the watchlist")
    p.add_argument("--limit", type=int, default=0, help="stop after N lookups")
    p.add_argument("--workers", type=int, default=8,
                   help="concurrent lookups (default 8)")
    p.set_defaults(func=cmd_names)

    p = sub.add_parser("serve", help="run the local web tracker")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8800)
    p.add_argument("--auto-pull", type=int, default=0, metavar="MINUTES",
                   help="also pull on this interval (needs --auto-pull-house)")
    p.add_argument("--auto-pull-house", type=int, default=0)
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("recipes", help="manage the recipe book")
    p.add_argument("--seed", action="store_true", help="load the starting set")
    p.add_argument("--vendor", nargs=2, metavar=("ITEM_ID", "PRICE"),
                   help="correct a vendor reagent price, e.g. --vendor 248823 3g")
    p.set_defaults(func=cmd_recipes)

    p = sub.add_parser("margins", help="craft cost against sale price")
    p.set_defaults(func=cmd_margins)

    p = sub.add_parser("export", help="write static JSON for GitHub Pages")
    p.add_argument("--out", default="../docs/data",
                   help="output directory (default ../docs/data)")
    p.add_argument("--history-days", type=int, default=120)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("check", help="health of the database and the site")
    p.add_argument("--site", default="../docs/data",
                   help="exported site data (default ../docs/data)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("status", help="database summary")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("repair",
                       help="put back lowest buyouts that disagree with the "
                            "stored order book")
    p.set_defaults(func=cmd_repair)

    p = sub.add_parser("recheck",
                       help="ask again for items whose lookup once failed")
    p.add_argument("--label", help="name this recheck (default: a timestamp)")
    p.add_argument("--limit", type=int, help="only this many items")
    p.add_argument("--revert", metavar="LABEL",
                   help="put back what that recheck cleared")
    p.add_argument("--list", action="store_true",
                   help="show the rechecks saved in this database")
    p.set_defaults(func=cmd_recheck)

    args = ap.parse_args(argv)
    try:
        args.func(args)
    except ApiError as exc:
        sys.exit(f"api error: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
