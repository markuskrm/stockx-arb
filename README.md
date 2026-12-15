# stockx-arb — StockX retail-arbitrage scanner

The current deployment follows Sportland Estonia, Ballzy, Teamsport and Reede.
`inventory.enabled` separates streamed catalog discovery, persistent size/stock
refreshes and recurring StockX/GOAT bid checks. `/inventory` shows each shop's
listings, sizes, overlapping product codes and actual stock/bid check times.
Existing inventory seeds a resumable first bid pass; new-product discovery
continues during that pass. Products with no previous bids remain in the
recurring queue, even when their retailer listing has not changed.

Catalog prices and stock hints do not erase confirmed size mappings. Failed
requests remain unknown; partial catalog crawls never imply sellouts. Every
purchase alert still requires current retailer confirmation and a fresh,
validated profitable sell-now bid. Poll intervals are targets; provider pacing
and catalog size determine the actual ages displayed in the stock list.

Scans European sneaker retailers for shoes whose retail price, after StockX
fees and shipping, nets a profit above your threshold — then sends a Discord
alert (Telegram also supported) with a direct BUY link so you can act in
seconds.

**The bot only finds and notifies. It never buys, lists, or transacts.**
Execution is manual, by you.

## Ghost simulation

Open [Ghost simulation](/ghost) on the dashboard for the rolling 14-day pickup
experiment, fee-adjusted paper asks, exact-size demand, timed stock checks and
listing risk. The StockX account integration is read-only. [Guide](docs/GHOST.md)

## Reverse sourcing

Open **Sourcing board** at `/sourcing` on the dashboard for the maximum landed
cost by SKU and size, competing StockX and Alias bids, branch checks, imported
lots, promotion scenarios and sales totals. The supplied configuration uses a
€10 planning floor. The regular scanner keeps its own alert threshold.

Run `python -m arb sourcing --csv targets.csv` to analyse the cache offline.
The full inventory loop publishes the board and watches exact sizes from live
alerts. Each extra pair needs separate stock and its own remaining bid. One
editable card per SKU in `#ghost-inventory` shows qualifying extras. The original
sell-now opportunity stays in `#monitor`. The previous one-time Sportland
discount is excluded.
[Setup, evidence and research](docs/SOURCING.md) · [Example inputs](docs/sourcing.example.json)

## Status

All phases live (2026-07-27). Alerting is **sell-now gated**: profit is judged
on the payout from the live highest bid (`filters.require_live_bid`) — spreads
that only work if a listing eventually sells never alert.

| Retailer | Status | How |
|---|---|---|
| Ballzy (.eu, serves EE/LV/LT/FI/SE) | live | RSC grid + product pages; US sizes from variant SKUs |
| Reede (reede.ee) | live | sale/category pages + sitemap rotation; US sizes + brand/gender from jsonConfig |
| Teamsport (teamsport.ee) | live | category grid crawl; style codes in URLs; US sizes from jsonConfig |
| Rademar (rademar.ee) | live | open JSON API; style code + EU sizes + per-size EANs; quantities check at alert time |
| Sportland (.ee/.lt) | live | sitemap + storefront GraphQL; variant join provides verified per-size stock, conservative unknown fallback (.lv intentionally disabled) |
| Weekend.ee | disabled | plain request works standalone but shared scans receive a Cloudflare challenge; disabled rather than evaded |
| SportsDirect (.ee) | skipped | drops non-browser connections (Frasers bot wall) |
| Sneakersnstuff | live | Shopify JSON-LD: per-size US sizes, prices, stock, **GTINs**; 10s crawl-delay honored |
| Footshop (.eu) | live | microdata (style code/price/stock); size-level stock client-side only → labeled product-level alerts |
| Stadium.fi | skipped | homepage answers but catalog paths 403 non-browser clients |
| END. / BSTN | candidates | Akamai-fronted; answered politely, fragile |
| Zalando / AboutYou | skipped | partner-API/affiliate only |

## Setup

```bash
cd stockx-arb
pip install -r requirements.txt        # on this machine add:
                                       # --trusted-host pypi.org --trusted-host files.pythonhosted.org
cp .env.example .env                   # fill in StockX creds + Discord webhook
```

Alert channel is `notifications.method` in `config.yaml`: `discord` (default,
needs `DISCORD_WEBHOOK_URL`), `telegram` (needs bot token + chat id), or
`console`. `--dry-run` always prints to console regardless.

Tunables (fees, thresholds, retailer intervals) live in `config.yaml`;
secrets live in `.env`. Nothing is hard-coded.

For the tested dependency versions use `pip install -r requirements.lock`
(verified with Python 3.12). `requirements.txt` keeps the supported minimums.

### First-time StockX auth

1. On developer.stockx.com → **Applications** → *Create an App*. Any name;
   set the **Callback URI** to exactly `http://localhost:8123/callback`.
2. Copy the app's **Client ID** and **Client Secret** plus your **API key**
   into `.env`.
3. Run `python -m arb auth` — it opens the StockX login in your browser,
   catches the redirect locally, and writes `STOCKX_REFRESH_TOKEN` into
   `.env`.

Troubleshooting `auth`:

- *"port 8123 is already in use"* — an earlier `auth` run is still waiting for
  a login. Close that window, or use `--manual`.
- *Browser doesn't open, or the redirect can't reach localhost* — run
  `python -m arb auth --manual` and paste the URL the browser landed on.
  `--manual` needs a real interactive terminal (it prompts for the paste).
- *Different port* — `--port 8124` works, but the app's Callback URI on
  developer.stockx.com must match it exactly.

### GOAT / Alias Sell Now through Packet

GOAT pricing uses Alias's seller market through Packet, alongside StockX.
Packet support confirmed on 20 November 2026 that an Estonia seller address maps
onto **Alias region 2**, and that `highest_offer_cents` is the **Sell Now** price.
Their example matches Alias US 4.5 at USD 11; Sell Fast USD 188 and Global Lowest
USD 336 are different fields and must never be used as bids. GOAT's buyer-facing
Make Offer page is a different market view and is not an Alias price verifier.

Enable `goat.enabled` and `alias.enabled`, with `PACKET_API_KEY` in `.env`.
The checked-in deployment configuration enables both; the model default remains
an explicit opt-in. Every request uses `region=ALIAS_REGION_EU`,
`product_condition=ALIAS_PRODUCT_CONDITION_NEW` and
`packaging_condition=ALIAS_PACKAGING_CONDITION_GOOD_CONDITION`.
Every row must match the requested slug, region ID 2 and condition. Packet can
include a placeholder with neither a size field nor a bid. The scanner ignores
that row only when the book also contains valid, uniquely sized rows. A bid
without a size, a duplicate size, an empty object, a scope mismatch or a stale
response leaves the market unknown and preserves the previous snapshot.

Only the new `packet_alias_eu_sell_now_v1` provenance can qualify an alert.
Global, legacy and earlier EU diagnostic snapshots cannot acquire eligibility
through a config switch or a serialized boolean. The Sell Now cache uses its own
versioned key. A cached validated price may trigger a refresh, but a profitable
candidate is fetched again before an alert. Quotes and HTTP response dates must
be within five minutes, including a final eligibility check before delivery.
This dates our retrieval, not the underlying bid: Packet may cache upstream data
for 5–30 minutes. A bid can change or be filled before the seller accepts it.

One product-prices request covers all sizes and costs one Packet credit.
Search costs one; USD/EUR FX costs 0.5 and is shared/cached. Daily credit limits,
request pacing and credit/outage cooldowns apply across scanner and manual tools.
Packet failures leave StockX running. With cached catalog/size identities, an
unavailable StockX market request can also leave Alias pricing available.

Exact SKU and gender-aware US size matching is required. GOAT prices remain USD;
net profits are EUR after FX spread, the Estonia USD 12 seller fee, commission,
cashout and landed purchase cost. Fee assumptions are configurable and should
match the seller's rating/payout choice. Sell Now accepts an existing bid; payout
still follows the normal shipping, authentication and cashout process.

The scanner, `report`, `watch`, ranking and dashboard use the same eligibility
gate. Alerts retain only profitable selling venues, both links when both qualify,
and the better net-profit venue. Old alerts remain stored but their unverified
or expired GOAT profit is never revived as a live purchase opportunity.

`python -m arb goat DZ5485-612 --compare` diagnoses Alias EU bids, FX and StockX
bids without sending alerts; it also works while automatic GOAT is disabled.
`python -m arb goat-public 1715592` remains an independent, read-only GOAT
buyer-page diagnostic. Its VPS 403 response does not block Alias pricing.
Neither command places bids, listings, purchases or sales.

Log an actual GOAT sale with `sold --venue goat`; `--bid` is the EUR sale price,
with `--usd-to-eur` for the net conversion rate. Actual payouts can be recorded
without a predicted bid when the rate is unknown.

## Running

```bash
python -m arb selftest                       # offline pipeline check, no creds needed
python -m arb scan --backfill --dry-run      # FIRST RUN: resolve + price the whole
                                             # catalog now (~1h, resumable)
python -m arb scan --once --dry-run          # one pass, alerts to console
python -m arb scan --once                    # one pass, alerts to Discord
python -m arb scan                           # continuous loop (per-retailer intervals)
python -m arb resolve DZ5485-612 --market    # debug one style code against StockX
python -m arb goat DZ5485-612 --compare      # explicit EU diagnostic; works while GOAT is paused
python -m arb status                         # DB, budget, recent scans
python -m arb report                         # re-check recorded opportunities live
python -m arb review --limit 25              # inspect conservative review rows
python -m arb review --resolve 123            # close one manually checked row
```

`--provider fixture` runs the real retailer scrape against canned StockX data
(no credentials, no API quota) — useful for testing scraper changes.
Fixture runs use a separate `state-fixture.db` so they never pollute real state.

`--dry-run` previews alerts without recording them as delivered or changing
their restock state. It still refreshes catalog/market caches and consumes
official API quota when using the official provider. A later real scan can
deliver those opportunities normally.

`report` re-fetches the retail page and StockX bid, applies current retailer
discount/delivery settings and excludes unavailable or unconfirmed sizes.
`retention.market_history_days` and `retention.scan_log_days` retain diagnostic
history for 90 days by default; sales, alert records and current catalog data
are preserved. A scan interval is a pause after completion, so a slow crawl
makes the start-to-start interval longer.

Reede uses a deliberately small crawl: `max_pages: 30` caps **all** product
pages, including category discoveries. Up to 6 pages go to the sitemap backlog;
the other 24 rotate through fresh discoveries using a separate saved cursor.
The defaults wait at least 8 seconds between requests and 30 minutes after a
scan. Category and robots/sitemap discovery requests are additional; the cap
does not silently drop the tail of the fresh-stock list.

## How a scan works

1. **Scrape** the retailer's category grids → normalized `Product` records
   (name, brand, style code, price, available sizes).
2. **Resolve** each style code against the StockX catalog (`/catalog/search`,
   exact `styleId` match required). Resolutions are cached in SQLite forever;
   "not found" is cached for `negative_cache_days`.
3. **Market data** via the `MarketDataProvider` interface — one API call per
   product covers all variants. Snapshots are reused for
   `market_refresh_minutes`, so steady-state scans are cheap.
4. **Upside gate**: if no variant could clear `min_profit_eur` at the retail
   price, stop here (no product-page fetch, no per-size work).
5. **Confirm** on the retailer product page: authoritative price, per-size
   stock, and the retailer's own EU↔US size mapping.
6. **Match sizes** — the retailer's declared size system is respected: a US
   display label is compared only with StockX US, while an EU label is checked
   against StockX's EU conversion. Anything ambiguous goes to the
   `review_queue` table instead of alerting.
7. **Profit** both ways: `sell_now` (into the highest bid) and `list_ask`
   (at/under the lowest ask). Fees, shipping, and the (default-off) VAT wedge
   come from config.
8. **Filter + rank**: `min_profit_eur`, liquidity floors where the provider
   supplies them, score = profit × liquidity factor (live-bid opportunities
   are flagged ⚡ and ranked first).
9. **Alert + dedup**: each opportunity is keyed by retailer+variant+size.
   You are alerted once — again only on a material profit change
   (`re_alert_profit_delta_eur`) or a restock.

## StockX API notes

- Auth: OAuth2 refresh-token flow against `accounts.stockx.com`; access token
  cached in SQLite until expiry. `x-api-key` + Bearer on every call.
- Rate limits: 25 000 requests/24 h, 1 req/s (verified from the developer
  portal, July 2026). The client throttles to `min_request_interval_s`,
  keeps a self-imposed `daily_request_budget`, and backs off exponentially
  on 429/5xx.
- The official market-data endpoint returns **only** lowest ask + highest bid,
  as nullable strings; there are **no** bid/ask counts, sales velocity, or
  last-sale fields. Null fields are logged and the item is skipped — never a
  crash. GOAT indicative quotes come from Packet for diagnostics
  (`arb/goat/`), not as confirmed sell-now exits; the liquidity filters
  (`min_bids`, `min_sales_72h`) still only bite once a StockX provider
  supplies those fields.

## VAT

`vat.enabled: false` — proof-of-concept mode, no VAT math applied.
All VAT logic is isolated in `arb/profit.py::vat_wedge()`. Once the company +
KMKR registration is real, flip `enabled: true` and set
`input_vat_reclaimable` / `output_vat_on_sale` / `rate` to model the actual
position. Nothing else changes.

## Adding a retailer

1. Create `arb/retailers/<name>.py` with a class implementing
   `RetailerScraper` (see `ballzy.py`):
   - `scan()` — sweep category/listing pages into `Product` records. Grid-level
     prices are fine (`price_verified=False`).
   - `enrich(product)` — fetch one product page; return authoritative price,
     per-size stock, and `us_size` per size **only if the retailer's own data
     provides the mapping** (SKU suffix, size table…). Never guess.
2. Register it in `arb/retailers/__init__.py::_SCRAPERS`.
3. Add a block under `retailers:` in `config.yaml` (enable flag, interval,
   category URLs, request delay).

The polite fetcher (robots.txt compliance, crawl-delay, jitter, honest UA,
back-off) is inherited — don't work around it. Check the target's robots.txt
first; if catalog pages are disallowed, the retailer needs a different design
(or should be skipped), not a stealthier scraper.

## Design guardrails — keep these

- **Alert-only.** No auto-buy, no checkout automation, no listing automation.
- **No anti-detection.** Respect robots.txt and rate limits; honest UA; a 403
  is an answer, not an obstacle.
- **Never guess a size, never fuzzy-alert.** Anything below firm confidence
  goes to the review queue for human eyes.
- Hobby tool, not financial advice. Spreads carry real risk: price movement,
  authentication rejections, thin liquidity, fills that never come.
