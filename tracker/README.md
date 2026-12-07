# forever_ah

Auction house price and quantity history for WoW: Forever, pulled from
Blizzard's own Game Data API. Runs on a schedule with no game client and no
character logged in.

This is what you actually wanted when you asked about scraping wow.gg. wow.gg
is itself built on this data; going to the source gives you the whole house
instead of a handful of watchlist rows, and it's within terms.

Python 3.8+, standard library only. No `pip install`.

## Setup

**1. Get API credentials.** Register a client at
<https://develop.battle.net/access/clients>. It's free, instant, and tied to
your normal Battle.net account. Redirect URL can be anything —
`http://localhost` is fine, the client-credentials flow never uses it.

**2. Export them.**

```sh
export BNET_CLIENT_ID=xxxxxxxx
export BNET_CLIENT_SECRET=xxxxxxxx
```

**3. Find your auction house.**

```sh
python3 forever_ah.py houses
```

This lists the rulesets (1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP) and the
fifteen houses — five each of Alliance, Horde and Blackwater, with IDs in the
110–125 range. You want the Alliance house.

Houses 112, 115 and 118 come back with no `auctions` field at all — they're
empty. If `pull` reports no auctions, you picked one of those; try another.

Every ruleset currently returns the same houses with identical auctions, so the
`--ruleset` value doesn't actually change what you get. It's there in case
Blizzard ever splits them.

**4. Take your first snapshot.**

```sh
python3 forever_ah.py pull --house 113
```

**5. Put names on the item IDs.**

```sh
python3 forever_ah.py names
```

One request per item, so the first full run takes a few minutes. Results are
cached, so later runs only resolve items that are new to the house. Use
`--watched` to resolve only your watchlist and skip the wait.

Forever's item data has real gaps. In one measured EU Alliance house, 652 of
1,515 distinct item IDs — 43% — returned 404 from the static item endpoint, so
expect a lot of unnamed rows. They're recorded as blank so they aren't retried
every run. Your watchlist items will almost certainly resolve; it's the long
tail that doesn't. Use `watch --name <id> <name>` for any you care about that
come back empty.

## Running it on a schedule

The item-auctions endpoint refreshes hourly, so hourly is the natural cadence.
The script sends `If-Modified-Since` and stores nothing when the data hasn't
changed, so running more often than hourly wastes nothing but a request.

**Linux / macOS cron** — `crontab -e`:

```cron
7 * * * * BNET_CLIENT_ID=xxx BNET_CLIENT_SECRET=yyy /usr/bin/python3 /path/to/forever_ah.py pull --house 113 >> /var/log/forever_ah.log 2>&1
```

Minute 7 rather than 0 so you're not racing everyone else's hourly job.

**Windows Task Scheduler:**

```
Program:   python
Arguments: C:\path\to\forever_ah.py pull --house 113
Trigger:   Daily, repeat every 1 hour indefinitely
```

Set `BNET_CLIENT_ID` and `BNET_CLIENT_SECRET` as system environment variables
so the task inherits them.

Run it anywhere that stays on. A home server or always-on box is ideal; a
laptop that sleeps will leave gaps in the history, which is exactly what you're
trying to avoid.

## Commands

| Command | What it does |
| --- | --- |
| `houses` | list rulesets and auction house IDs |
| `pull --house <id>` | fetch the house and append a snapshot |
| `pull --house <id> --force` | store even if unchanged since last pull |
| `pull --house <id> --keep-days 90` | prune snapshots older than 90 days |
| `pull --house <id> --levels 6` | store 6 depth price points instead of 12 |
| `pull --house <id> --auction-ids` | also capture auction ids (experimental) |
| `depth <id>` | order book ladder for one item |
| `depth <id> --under 45s` | plus how many units sit at or under that price |
| `names` | resolve item names (`--watched`, `--limit`, `--delay`) |
| `watch --add <id> ...` | add items to the watchlist |
| `watch --remove <id> ...` | remove items |
| `watch --name <id> <name>` | label an item by hand |
| `watch` | show the watchlist |
| `report` | watchlist with min buyout, 24h and 7d change, qty |
| `report --item <id> ...` | same, for ad-hoc items |
| `history <id>` | every stored snapshot for one item |
| `history <id> --csv` | the same as CSV, for a spreadsheet |
| `status` | database size, snapshot count, date range |
| `serve` | run the local web tracker (`--port`, `--auto-pull`) |
| `recipes --seed` | load the starting recipe book |
| `recipes --vendor <id> <price>` | correct a vendor reagent price |
| `margins` | craft cost against sale price, in the terminal |

## The tracker

```sh
python3 forever_ah.py recipes --seed
python3 forever_ah.py serve
```

Then open <http://127.0.0.1:8800>. It binds to localhost only, so nothing is
exposed to your network.

To make it fully standalone — pulls itself, serves itself, no cron needed:

```sh
python3 forever_ah.py serve --auto-pull 60 --auto-pull-house 113
```

Three views:

**Watchlist** — min, market and median side by side with 24h and 7d change,
quantity and listing count. Click any column to sort, click a row to open it.

**Movers** — biggest 24h moves, filtered to items with 50+ units listed.
The filter is the point; thin items swing double digits on a single listing.

**Margins** — the replacement-cost test, run automatically against every
recipe in the book. It lists each craft's reagent cost against what the
product actually sells for, worst margin first. A negative number means the
product trades below the cost of making the next one, which usually means
levelling crafters are dumping output — that's where the mispricings live.

Item detail gives you a 30-day price chart (min and market), the full order
book ladder with cumulative quantity, and the time-left split so you can tell
a stale cheap listing from an active undercutter.

### Recipes

`recipes --seed` loads the consumables worth watching on a fresh realm: the
four Natural flasks, both Black Lotus flasks, Major Mana Potion, Greater Fire
Protection Potion and Potion of Beast Slaying.

Vendor-bought reagents carry a fixed copper price, because they have no
auction listing and never go on sale — they're a hard floor under the craft.
**Those seeded prices come from published values, not from the game.** Verify
the ones that matter and correct them:

```sh
python3 forever_ah.py recipes --vendor 248823 3g    # Imbued Vial
```

A wrong vial price moves every margin that depends on it, and the vials are
the largest fixed cost in several of these recipes.

Global flags: `--db <path>` (default `~/.forever_ah.sqlite3`), `--region`
(`eu` default), `--ruleset`.

## What the API gives, and what gets stored

The API returns the **whole order book** — every individual listing, not a
summary. Per auction:

| Field | Item auctions | Commodities |
| --- | --- | --- |
| `id` | auction id | auction id |
| `item` | `{id, context, bonus_lists, modifiers}` | item |
| price | `buyout` (whole lot; absent on bid-only), optional `bid` | `unit_price` |
| `quantity` | units in the lot | units |
| `time_left` | `SHORT` / `MEDIUM` / `LONG` / `VERY_LONG` | same |

Storing all of it raw would be 50–68k rows an hour, so the script reduces it —
but it keeps the distribution, which is the part that actually matters.

### prices — one row per item per snapshot

- `min_unit_price` — cheapest per-unit buyout
- `market_price` — quantity-weighted average of the cheapest 15% of units
- `median_price` — price of the median unit, weighted by quantity
- `quantity`, `listings`, `bid_only`
- `tl_short`, `tl_medium`, `tl_long`, `tl_very_long` — listings per time bucket

The three prices answer different questions. `min` is what you pay for one
right now, and it's noisy: a single baited copper listing drags it to the
floor. `market` is what the item is worth, weighting a 400-stack by the volume
it represents rather than counting it the same as a single-item listing.
`median` is the middle of the book. When `min` sits far below `market`, someone
is undercutting thin; when `median` sits far below `market`, the whole book has
moved and the cheap tail isn't an anomaly.

### depth — the order book, cheapest 12 price points per item

`unit_price`, `quantity` at that price, and `cum_quantity` running total.

This is the table worth having. "2,974 Dreamfoil listed" tells you almost
nothing. The depth ladder tells you 400 sit at 42s, then a wall of 1,200 at
45s, then the rest at 60s — so you know how much you can take before you move
the price, and where the wall is. For deciding whether to buy out a consumable
ahead of a raid, that *is* the question.

```sh
python3 forever_ah.py depth 13463 --under 45s
```

Prints the ladder with a bar chart and, with `--under`, how many units you
could sweep at or below a price. Everything past level 12 folds into a final
row, so the cumulative total always reconciles with `quantity`.

### time_left

Same price means opposite things depending on urgency. A cheap listing with
`SHORT` left is a stale leftover about to expire and relist higher; a cheap
listing with `VERY_LONG` is someone actively undercutting who will keep doing
it. If `tl_short` dominates the cheap end, the price is about to go up on its
own.

### Notes on the reduction

Item auctions price the whole lot, so per-unit is `buyout / quantity`.
Bid-only auctions have no buyout — a bid isn't a price you can pay — so they
count in `listings` and `bid_only` but stay out of all three prices and out of
depth.

## Experimental: auction ids

`pull --auction-ids` also stores each auction's id. The point is to diff
consecutive snapshots: an id that disappears while its `time_left` was *not*
near expiry probably **sold**, which would give you real sales velocity rather
than TSM-style estimates. That is the single most valuable number in AH
trading and nobody hands it to you.

The catch: whether Blizzard keeps an auction's id stable across snapshots is
undocumented and I haven't verified it. If ids are regenerated each snapshot
the whole inference is worthless. The flag exists to find out — capture a few
days, then check whether ids persist:

```sql
SELECT COUNT(*) FROM auction_ids a
JOIN auction_ids b ON b.auction_id = a.auction_id
WHERE a.snapshot_id = 10 AND b.snapshot_id = 11;
```

A high overlap means ids persist and sales inference is on. Near zero means
they don't, and you should drop the flag. Ids are bulky, so only the last 3
snapshots are retained by default (`--keep-id-snapshots`).

## Querying it directly

It's a SQLite file — point anything at it. Price series for one item:

```sql
SELECT datetime(s.taken_at, 'unixepoch') AS when_utc,
       p.min_unit_price / 10000.0 AS min_gold,
       p.market_price   / 10000.0 AS market_gold,
       p.quantity
FROM prices p
JOIN snapshots s ON s.id = p.snapshot_id
WHERE p.item_id = 13463
ORDER BY s.taken_at;
```

Biggest movers over the last day:

```sql
WITH newest AS (SELECT id, taken_at FROM snapshots ORDER BY taken_at DESC LIMIT 1),
     old AS (SELECT p.item_id, p.min_unit_price
             FROM prices p JOIN snapshots s ON s.id = p.snapshot_id
             WHERE s.taken_at <= (SELECT taken_at - 86400 FROM newest)
             GROUP BY p.item_id
             HAVING s.taken_at = MAX(s.taken_at))
SELECT i.name, n.quantity,
       n.min_unit_price / 10000.0 AS now_gold,
       ROUND((n.min_unit_price - o.min_unit_price) * 100.0 / o.min_unit_price, 1) AS pct
FROM prices n
JOIN newest ON newest.id = n.snapshot_id
JOIN old o ON o.item_id = n.item_id
LEFT JOIN items i ON i.item_id = n.item_id
WHERE o.min_unit_price > 0 AND n.quantity > 50
ORDER BY pct ASC
LIMIT 25;
```

That second one is the query worth having: things that dropped hard while still
having real volume listed. Thin-volume items move percentage-wise on noise.

## Size

The busiest houses hold 50,000–68,000 auctions in a response of about 9 MB,
fetched gzipped. Those reduce to roughly 1,500 distinct items, so one snapshot
is about 1,500 price rows plus up to 18,000 depth rows. Call it half a million
rows a day, a few GB a year with depth included. `--keep-days 90` caps it;
`--levels 6` halves the depth cost if you only care about the cheap end.

## Caveats

- **Undocumented.** Blizzard started publishing Forever auction houses around
  6 November without documenting them. The endpoints work and are stable so
  far, but they're not a contract. If `houses` suddenly errors, the shape
  changed.
- **Hourly, not live.** Item auctions refresh hourly server-side. For
  decisions in the next sixty seconds, the in-game addon scan is fresher.
- **`/data/wow/auctions/commodities` is gone.** The old region-wide commodities
  endpoint 404s; commodities now live under each house, which is how this
  script fetches them.
- **No realm index.** `realm index`, `connected-realm index` and `token` all
  404 under `dynamic-forever-*`. Rulesets replaced realms.
- **Blizzard's terms restrict redistribution.** Fine for your own use and your
  guild. Publishing a public price site from it is a different conversation.

## Offline

The dashboard pulls Chart.js from a CDN. With no internet the price chart is
replaced by a note and everything else — tables, depth, margins — still works,
since all of it is served from your own SQLite file.

## This and the addon

They answer different questions, and running both is the point.

`forever_ah` is the unattended record: every item in the house, hourly, whether
or not you're online. That's your history and your research base.

EconWatch is the live read: whatever is in front of you at the moment you're
standing at the auctioneer, with tooltip prices while you shop. Fresher than
anything hourly, but only while you're there.
