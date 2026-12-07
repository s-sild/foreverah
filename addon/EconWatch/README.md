# EconWatch

An in-game price watchlist for WoW Forever. Records the lowest buyout and
listed quantity for items you care about, keeps the history in SavedVariables,
and shows you what moved.

## Install

1. Extract the `EconWatch` folder into
   `World of Warcraft/_forever_/Interface/AddOns/`
   so you end up with `.../AddOns/EconWatch/EconWatch.toc`
2. Restart the client, or `/reload` if it was already running.

### If it shows as out of date

The `## Interface:` number in the .toc is a guess. Two ways to fix it:

- Tick **Load out of date AddOns** on the character-select AddOns screen, or
- Run `/run print((select(4, GetBuildInfo())))` in game and put that number
  on the first line of `EconWatch.toc`.

## Use

| Command | What it does |
| --- | --- |
| `/ec` | open or close the window |
| `/ec add <link or id>` | watch an item — shift-click it into chat |
| `/ec remove <link or id>` | stop watching |
| `/ec list` | watchlist with last price and 24h change, in chat |
| `/ec scan` | query every watched item (auction house must be open) |
| `/ec set <item> <price>` | record a price by hand, e.g. `1g33s` |
| `/ec alert <item> below\|above <price>` | chat + sound when it crosses |
| `/ec alert <item> clear` | drop that item's alerts |
| `/ec autoscan` | scan on opening the AH, then repeat while it stays open |
| `/ec interval <minutes>` | how often the repeat fires, 0 to turn it off (default 30) |
| `/ec clear <item>` | wipe that item's history |
| `/ec tooltip` | toggle prices on item tooltips |
| `/ec sound` | toggle the alert sound |
| `/ec status` | capture method, auto-scan state, history size |

## History

Every scan stores a snapshot per item: timestamp, lowest buyout, and the
quantity listed at that price. Both are kept, so the 24h and 7d columns are
computed from your own record rather than estimated.

Retention is 30 days or 1200 snapshots per item, whichever comes first. At a
30-minute interval that is well past the 7d window the UI uses. Identical
readings inside 10 minutes collapse into one entry instead of duplicating.

Data lives in `EconWatchDB` in your SavedVariables, which WoW writes to disk
on logout or `/reload` — not continuously. A client crash loses that session's
scans.

## The two hard limits

Both come from the addon sandbox, not from this addon:

1. **Scanning needs the auction house window open.** The API refuses to answer
   otherwise, so the repeat ticker starts on `AUCTION_HOUSE_SHOW` and stops on
   `AUCTION_HOUSE_CLOSED`. Parking at an auctioneer logs the market; walking
   away ends it.
2. **Nothing runs while you are logged out.** Addons are Lua inside the game
   client. No client, no scan. For out-of-game price history you need an
   external source that scrapes the AH, not an addon.

Prices accept `1g33s`, `42s88c`, `250s` or a bare number for copper.

In the window: click a column header to sort, mouse-wheel to scroll,
shift-click a row to link the item, right-click a row to stop watching it.

## How the capture works

Two auction house APIs exist across WoW clients and the sources disagree about
which one Forever ships, so the addon detects what is actually present at login
and reports it under `/ec status`:

- **modern** — `C_AuctionHouse`, per-item search queries, throttled to stay
  under the 100-per-minute search limit
- **classic** — `QueryAuctionItems`, page queries gated by `CanSendAuctionQuery`
- **none** — neither is exposed. Everything else still works; record prices
  with `/ec set`.

Scanning walks the watchlist one item at a time with a short gap between
queries, so a 20-item list takes roughly ten seconds. Closing the auction house
stops it.

## Notes

- Data is stored per realm and faction, so an Alliance and a Horde character
  keep separate histories.
- Identical back-to-back readings inside ten minutes are collapsed rather than
  appended, so the history stays readable.
- History is capped at 400 points per item; the oldest are dropped first.
- Alerts fire once per crossing, not on every scan. The price has to move back
  across the threshold before that alert can fire again.
- Addons cannot reach the internet, so everything here comes from your own
  scans. There is no shared or region-wide price data.
