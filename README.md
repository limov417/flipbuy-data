# flipbuy-data

Hourly statistics of the World of Warcraft: Forever auction house (EU, PvP, Alliance),
for the FlipBuy and Offline Auction House addons.

- `collector.py` downloads the auction snapshot Blizzard publishes about once an hour,
  works out what was bought since the previous one, and writes `Data.lua` for the addon.
- `.github/workflows/collect.yml` runs it every 15 minutes.
- The results are on the [`data` branch](../../tree/data): `Data.lua` is the file the
  Offline Auction House addon loads; the rest is what the collector keeps between runs.

- Every raw snapshot of the last 14 days is a file of the
  [`snapshots` release](../../releases/tag/snapshots).

The Battle.net API secret is stored as the repository secret `BNET_CLIENT_SECRET`.
