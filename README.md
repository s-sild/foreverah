# foreverah

Auction house tooling for World of Warcraft: Forever. Two pieces that answer
different questions, meant to be run together.

| | [`tracker/`](tracker/) | [`addon/EconWatch/`](addon/EconWatch/) |
|---|---|---|
| Runs | On your machine, no game client | Inside WoW |
| Source | Blizzard Game Data API | The auction house window |
| Covers | Every item in the house, hourly | Your watchlist, when you're at an auctioneer |
| Gives you | History, depth, craft margins | Live prices on item tooltips |

The tracker is the unattended record — it keeps running whether or not you're
logged in, so your price history has no gaps. The addon is the live read: it's
fresher than anything hourly, but only while you're standing at the auctioneer.
Neither replaces the other.

## Hosted tracker (no terminal)

GitHub Actions pulls hourly and GitHub Pages serves the dashboard, so the
tracker runs whether or not any machine of yours is on. One-time setup, all
through the web interface:

1. **Add credentials.** Register a client at
   <https://develop.battle.net/access/clients>, then
   Settings → Secrets and variables → Actions → *New repository secret*, twice:
   `BNET_CLIENT_ID` and `BNET_CLIENT_SECRET`.
2. **Find your house.** Actions → *List auction houses* → Run workflow. The id
   appears in the run summary.
3. **Set the house.** Same settings page, *Variables* tab → `HOUSE_ID`. Add
   `REGION` too if you are not on EU.
4. **Turn on Pages.** Settings → Pages → Source: *Deploy from a branch*,
   branch `main`, folder `/docs`.
5. **Run it once.** Actions → *Pull auction house* → Run workflow, rather than
   waiting for the hour.

The site then lives at `https://<you>.github.io/foreverah/`. Your watchlist
and positions come from `tracker/user.json`, so every device shows the same
thing without logging in. Edits made in a browser are held on that device and
shown as pending until they are folded back into that file — a static page
cannot write to the repo on its own. History is
collected for the whole tradeable universe regardless of what you watch, so
adding an item shows its past straight away instead of starting from zero.

Scheduled runs are best-effort: GitHub fires them 5–20 minutes late and skips
them under heavy load. Fine for hourly price history; if you need punctual
pulls, run it on a machine of your own as below.

## tracker (local)

Python 3.8+, standard library only, no `pip install`.

```sh
cd tracker
export BNET_CLIENT_ID=... BNET_CLIENT_SECRET=...
python3 forever_ah.py houses                  # find your faction's house id
python3 forever_ah.py pull --house 113        # first snapshot
python3 forever_ah.py names                   # resolve item names
python3 forever_ah.py recipes --seed          # load the recipe book
python3 forever_ah.py serve --auto-pull 60 --auto-pull-house 113
```

Then open <http://127.0.0.1:8800>. It binds to localhost only.

Credentials come from <https://develop.battle.net/access/clients> — free and
instant. **They are environment variables. Never commit them.**

Full documentation: [tracker/README.md](tracker/README.md)

## addon/EconWatch

Copy the `EconWatch` folder into:

```
World of Warcraft/_forever_/Interface/AddOns/
```

Then `/ec` in game. Full documentation:
[addon/EconWatch/README.md](addon/EconWatch/README.md)

## What goes where

Your data lives outside this repo, so pulling updates never touches it:

- Tracker price history → `~/.forever_ah.sqlite3`
- Addon watchlist and history → WoW's own `SavedVariables`

## Tests

```sh
cd tracker && python3 test_forever_ah.py
```

No network and no game client required — the WoW API is stubbed and the
Blizzard payloads are synthetic.

## Caveats worth knowing

- Blizzard's Forever auction endpoints are **undocumented**. They work and
  have been stable since early November, but they are not a contract.
- Item auctions refresh hourly server-side, so the tracker is never fresher
  than that. For a decision in the next sixty seconds, use the addon.
- Forever's static item data has gaps — a large share of auction house item
  IDs return 404 from the item endpoint, so expect unnamed rows in the long
  tail. Name them by hand with `watch --name` where it matters.
- Vendor reagent prices in the recipe book are seeded from published values,
  **not** read from the game. Verify the ones you rely on; a wrong vial price
  moves every margin that depends on it.
