# Ghost inventory

Open **Ghost simulation** from the authenticated dashboard at `/ghost`. The worker refreshes the report on its existing five-minute schedule. The last timestamp matters. A delayed or interrupted check is not evidence that a pair has sold out.

## What runs

The Railway ghost worker reads the local marketplace cache and checks pickup stock. Its existing enabled marker, Sheet controls, 13-branch shortlist and stocklist routing remain in effect. The paper portfolio uses a wider set of Estonian observations independently of that shortlist. Only the existing pickup and risk workflow can notify. Paper events never write to the sales ledger or Discord. The worker does not purchase, reserve, list, modify or cancel anything on a marketplace.

- Sportland and its outlet supply named branches with counts. Both views of a size compete for one paper ask.
- Ballzy reports size presence at the physical branches in the Estonia parser. The quantity is unknown.
- Rademar checks at most five shortlisted products per cycle. It joins SKU and variation IDs with the physical store directory. An incomplete list of zero quantities cannot establish a sellout.
- Teamsport and Reede use recently verified, unchanged online sizes in the retailer's own size system. These stay under **All candidates** until there is an exact branch confirmation. A paused or stale catalog may have no matches.
- The [StockX listings API](https://developer.stockx.com/portal/api-reference) is read using the scanner's existing quota and authentication. Active and matched variants block paper entries. An incomplete account read pauses StockX paper asks by default. The account itself does not identify a source branch. Check it against **My listings**. Alias account controls come from **My listings**. Alias prices and dated sales use the existing regional cache.

## Read the results

**Paper asks** holds one competing suggestion per exact variant. The engine starts with a competitive ask capped by same-size demand. For fewer than three known sales it can improve the lowest ask by one unit of the listing currency if that price still clears both the bid and the cost floor. A higher cost, lost stock, stale evidence, or weak score can pause an ask automatically. **Listing risk** displays manual follow-up actions on actual asks. No live changes occur.

The supplied `ghost` settings simulate €7 collection and packing plus €3 risk per pair, require positive contribution and at least 45 points, and allow up to 180 minutes of quote age. Price floors use current seller settings, VAT, shipping and USD conversion. The original Sheet and product stocklist show the separate estimates before these local costs. The production volume configuration may override defaults. `stockx_read` defaults to true. A default visit reads at most 20 pages and times out after 30 seconds.

Branch evidence expires after five minutes. Scoring uses freshness, price, quantity, backup branches, repeated availability and price stability. It does not imply possession, permission to list, reliable packaging, opening hours or a pickup guarantee.

**Matches** follows dated exact-size trades and new bids crossing a previously simulated price. With a fresh quote, improving the best ask models zero orders ahead. Matching the ask leaves the queue unknown unless explicitly supplied. Unknown queue hits are **Possible only**. A delayed sale can only count during a continuously observed ask, with a maximum interval of 12 minutes. Repeated polls never create new sales from the same timestamp. A latest-sale feed can miss intervening trades, so counts are lower bounds. StockX top prices alone provide no sales velocity.

The rolling 14-day report checks the original branch and margin at observation and after 30, 60 and 180 minutes. A check must occur on or after the target, within 12 minutes. A profitable backup, missing observation, missed deadline, price failure or stock loss does not contribute to the original branch total. Each column describes the same simulated sales at a different delay. Do not add them. These estimates do not establish realized profit or a buyer commitment.

## Optional observations

Place `evidence.json` in the worker's private `ghost-inventory` data directory to add verified observations. Use exact pair IDs and quote IDs from the dashboard. Use an ISO timestamp with timezone. This example uses illustrative, expired values.

```json
{
  "markets": {
    "StockX:variant-id": {
      "at": "2026-01-01T10:00:00Z", "currency": "EUR", "ask": 145, "ahead": 2,
      "sales": [{"at": "2026-01-01T09:30:00Z", "price": 148}]
    }
  },
  "pickups": {
    "teamsport:variant-id": {
      "at": "2026-01-01T10:00:00Z", "sku": "ABC-123", "size": "9",
      "system": "US", "branch": "Confirmed store", "price": 90, "quantity": 1
    }
  }
}
```

Queue and branch evidence expire after five minutes. Trades expire at 72 hours. Alias market IDs use `Alias:product-id:US-size` and USD. A single observed trade per timestamp is counted. Invalid optional files are ignored and logged locally. The private state is in `watch-state.json` and the read-only dashboard consumes `board.json` via `/api/ghost`.
