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

## tracker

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
