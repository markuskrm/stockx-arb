# Finding more pairs

## One-off discounts and Packet usage

Run `python -m arb sweep --retailer sportland --discount-pct 15` against the scanner database for a hypothetical 15% reduction. The example changes no standing prices and sends no alerts. It uses verified web stock, the displayed price for each size, single-pair delivery and saved StockX and Alias bids. Each result needs live confirmation. Run with `--refresh` only to fill missing or expired Packet books for that retailer, up to `sourcing.market_products` products per invocation. Cached empty books retain their normal expiry. Use the same database as production to share its credits, caches and limits.

The scanner rotates through eligible products and shares one Packet book across sizes and stores. An EU-only listing can collect bids while waiting for an exact size conversion. An unchanged delivered Alias opportunity moves from five to ten minutes after two matching rechecks and to fifteen after four. A stock change wakes the listing. Restocks and price cuts take priority over routine refreshes. Every fifth selection goes to the oldest due assessment. Additional sourcing candidates still need current bid checks.

Below the normal 150-credit reserve, live inventory can use up to five background credits in five minutes, including at most two searches, leaving eight credits for final checks. The rolling daily limits still apply. The dashboard measures first delivered profitable Alias product-size combinations per 1,000 completed scanner credits over 24 hours. Historical counts start from surviving alert records. Realized profit is the sum of logged Alias and GOAT payouts less actual purchase costs for sales in that window.

Missing availability remains unknown. When the same product keeps failing and has no valid response in the previous week, routine retries move from six to twelve to twenty-four hours. Stock changes and confirmations retain the original retry window. A successful response clears the delay.

## Sourcing board

The sourcing board answers one question for each exact size. How much can you afford to pay after fees, shipping, FX and any configured VAT? It starts with cached StockX and Alias demand, including sizes with no visible stock. The target profit is the larger of €10 and the scanner floor in the supplied configuration. Adjust `sourcing.min_profit_eur` for planning. It never lowers the live alert floor.

## Run and inspect

The full inventory scheduler (`python -m arb scan`) runs the board when both `inventory.enabled` and `sourcing.enabled` are true. Single-shop scans, dry runs and one-shot scans do not launch the research worker. Only the default Estonian profile publishes sourcing alerts. The standalone sourcing command never sends alerts.

With `sourcing.reverse_enabled`, `sourcing.discord` and Discord notifications enabled, the worker sends one editable card per SKU for additional profitable pairs. The sourcing board retains conditional discounts, ask-only scenarios, bulk estimates and unconfirmed offers for review. The separate pickup stocklist, stock losses and price risks continue on the ghost webhook. Technical messages stay in logs.

## What triggers a reverse search

1. A delivered, exact-size sell-now opportunity starts a durable watch. On restart, the worker resumes outstanding watches and checks recent live deliveries. Their stored prices only identify the opportunity. Current seller quotes determine the maximum landed cost after fees, FX, VAT and the configured profit floor.
2. The worker checks exact SKU matches across the inventory index, product sitemaps and public shop lookups. Ballzy and Teamsport use published product sitemaps. Sportland and its Baltic outlets support direct product lookups. Approved Ballzy, Sportland and Estonian outlet branches get a separate pickup check.
3. KICKZ has a direct SKU search. Overkill, SNS, Rademar, Sportpoint and Beamhill use indexed links with fresh detail checks. Public [Merkandi](https://merkandi.com/products?q=B75806), [Soov](https://soov.ee/keyword-nike/listings.html), [Tori](https://www.tori.fi/recommerce/forsale/search?q=adidas+samba), [Huuto](https://www.huuto.net/haku?q=nike), [okidoki](https://www.okidoki.ee/buy/all/?query=B75806) and [Yaga](https://www.yaga.ee/search/B75806) searches supply review leads. The worker reads up to three candidate pages per market. A client-rendered or blocked page remains unknown. Private accounts and seller messages are outside this search.
4. A purchase requires exact SKU and size evidence, current stock, an eligible delivery or pickup route and a positive landed price. Retail costs use the current size price and standing policy. The previous one-off discount and unverified checkout codes are excluded. Supplier offers need dated, confirmed all-in costs, quantity, minimum and new condition with a good box.
5. Each independent StockX or Alias top bid covers one pair unless fresh price levels corroborate additional buyers. The worker reserves the best exits for existing live pairs and deducts their stock. It chooses between overlapping web and branch inventory, counts distinct approved branches once, respects lot minimums and maximizes additional volume before net profit. The default is at least €10 net on **each** extra pair.
6. The card groups exact sizes, sources, quantities, landed costs, remaining bids, ceilings and estimated profit. Only a confirmed Discord response records a successful delivery. Changed plans update the same card. An empty plan retires only that worker's own card. The worker never posts a blank card or a diagnostic.
7. Watches normally recheck five minutes after the last pass. Provider errors and quota deferrals keep a watch open without relying on stale prices. Confirmed disappearance closes it. A new qualifying live check can reopen it. The **Reverse sourcing** section of the board shows the last check per SKU from the previous day, including unavailable sources. A zero is a count of confirmed matches in the scanned catalog, with no claim about unindexed products.

For example, one confirmed Ballzy Air Max Plus DM0032-109 in EU 45 / US 11 and one Alias bid leave zero additional sales. A second shop under the ceiling alone cannot trigger an alert. If an independent second bid also covers the new shop's landed cost and profit floor, the card shows only the extra pair.

### Delivery evidence for Estonia

| Shop | Per-pair allowance |
| --- | --- |
| [KICKZ](https://www.kickz.com/en/help-center/shipping/countries-and-delivery-fees) | €7.95 DHL |
| [Overkill](https://www.overkillshop.com/pages/shipping) | €13 DHL |
| [Ballzy](https://ballzy.eu/et/product/firth-sweater-i035388-1cxx-m-cnf) | €1.99, free above €50 |
| [Sportland](https://sportland.ee/kkk/fast-delivery) | €2.99, free from €79 |
| [Teamsport](https://www.teamsport.ee/ee/shipping-and-delivery/) | €2.95, free above €100 |
| [Rademar](https://www.rademar.ee/tarne) | €2.90 SmartPosti |
| [Reede](https://reede.ee/kohaletoimetamine) when enabled | €4, free above €50 |
| [Weekend](https://www.weekend.ee/kohaletoimetamine) | Free above €49, lower prices require review |

Regional allowances are described below. A higher configured per-pair delivery charge takes precedence. Confirm delivery timing, checkout totals and the bid before committing. The engine does not place orders or accept bids.

Open **Sourcing board** from the dashboard, or go to `/sourcing`. The JSON endpoint is `/api/sourcing` behind the same access control. The worker replaces a single snapshot beside the database, e.g. `state.sourcing.json`. A stale snapshot is historical. Check each observation time, price, packaging, bid and exact size before acting.

| Command | Effect |
| --- | --- |
| `python -m arb sourcing` | Read the local database without contacting providers. A database with no recent quotes yields no targets. |
| `python -m arb sourcing --publish` | Write a cache-only snapshot for the local dashboard. This replaces any previous pickup snapshot. |
| `python -m arb sourcing --pickup --csv targets.csv --output targets.json` | Check the next physical-store batch, export all rows and keep the dashboard snapshot unchanged. |
| `python -m arb sourcing --inputs sourcing.local.json --discover 4 --refresh --pickup --publish` | Sample the two extra stores, check a bounded market batch and check physical stock. Uses configured credentials and provider quotas. |

Use the same database as the scanner for normal operation. `ARB_DB_PATH` selects the database and `ARB_CONFIG_PATH` selects the configuration. An older Railway volume configuration without a `sourcing` block inherits only that block from the deployed config. An explicit volume block takes precedence.

## Read the board

Only the live scanner posts confirmed sell-now alerts to #monitor. A profitable web bid at an actively priced store stays on the sourcing board. New evidence can bring its next live check forward, subject to normal verification, limits and retry deadlines. The scanner owns restock and profit-change alerts. Cached bids never generate a second sourcing message for that offer.

The separate `DISCORD_GHOST_WEBHOOK_URL` receives pickup inventory, stock changes, price risk and grouped additional pairs. If that webhook is missing or matches the main webhook, the worker keeps its results on the board and never redirects them into #monitor.

The **Store map** tab shows all EU sizes observed at each approved branch on a rolling 24-hour basis. It rotates through catalog products and separately prioritizes existing listings and previously available sizes. Blank quantities mean the store only reports whether it has that size. The check time is the oldest size observation in the row. The displayed price is a web reference, so confirm the pickup price and condition.

**Opportunities** selects up to three profitable size recommendations per store. Recent sales lead the ranking, then bid proximity, sale recency, sale price and depth, with profit breaking ties. A size seen at several stores can be recommended only once per store. Both venues require two units at one store. Unknown observations cannot trigger a delist. Enter actual listings manually in **My listings**. The scanner never places a marketplace listing.

- **Bid matches** show the best qualifying source plan for the size. Each venue contributes one top bid at most unless fresh, corroborated depth is supplied. Unknown stock count limits planning to one pair total. Only one source plan per size contributes to estimated profit. An alternate source may refer to the same physical pair.
- **Discount scenarios** need separate verification. **Ask only** requires a competitive price anchored to a same-size bid or sale. Ask prices are alternatives and never add to bid totals. The timing estimate uses three days times the queue ahead plus planned units, divided by observed 72-hour sales. Missing demand or queue data leaves timing unknown.
- **Over ceiling** shows stock that has yet to meet the floor or lot minimum. **Find stock** means that the board has a target but lacks verified web stock or a priced supply signal. Missing responses remain unknown. A branch count may coexist with a web sellout. It does not guarantee pickup, price, box condition or reservation.
- The headline is a snapshot of potential profit. It can include conditional shelf availability and operator-supplied lots. The JSON `fresh_web` subset requires both web stock and winning quotes within five minutes of the snapshot. Only completed sales entered with `arb sold` contribute to the Tallinn daily realised total. Do not sum successive snapshots.
- Filter by sport, women's styles, extended sizes (EU 36 and below or 46 and above), last size or clearance. Category tags are search hints from titles and size evidence. A discontinued style requires explicit identification. A filter selects matching sizes and shows their alternatives.
- The **Bulk scenario** uses up to 12 distinct recent StockX variants at local shops. It tests one combined parcel and shows the possible savings against the configured per-pair label. Check that the actual orders are eligible, fit the same shipment and can meet the earliest deadline. It never credits savings to individual purchases or the headline estimate.

The Discord **Stocklist** groups recommendations by SKU and shows each size, venue, ask, estimated profit, purchase price and store. It edits one persistent webhook message and links to the full Store map. Confirmed delists and price risks remain separate warnings. The message ID lives beside the pickup board, without the webhook secret.

## Add evidence

The optional `sourcing.local.json` sits beside the database and is reread every pass. The [example](sourcing.example.json) uses synthetic identifiers and expired times. Omit unused lists. Never store passwords, API keys or personal coupon codes in this file. Names and links can appear on the board and in exports.

- `watch` contains exact manufacturer codes to resolve on both markets even before a shop stocks them. `discontinued` adds a tag and watches those codes too. The scanner joins exact SKU and size across its monitored catalogs. A chart supplies a search label only. An Alias-only size requires a retailer-published US size. No general EU conversion is guessed.
- `promotions` accepts coupon, corporate, loyalty, clearance, gift_card and cashback scenarios. Set a timezone-aware start and end, eligible retailer, web/branch/both, sale/full/all and a fractional rate. Optional `skus`, `exclude`, `minimum_eur` and `cap_eur` narrow the offer. Each rule is evaluated separately for one unit. Stacking with the retailer's standing discount requires `stack_with_policy`. Delivery stays outside the discount. Cashback is conditional. No one-off Sportland sweep is carried forward.
- `lots` accepts wholesale, deadstock, outlet, local, vinted and retailer offers from the operator. Supply a unique lot ID, exact SKU, size system (EU, US, USM or USW), size, all-in cost per pair including buyer fees, shipping and taxes, quantity, minimum, observation time, expiry and `new_good_box`. An HTTP(S) link is optional. Verify authenticity, condition and resale terms. The worker does not contact sellers or access private accounts.
- `depth` uses the exact key shown under market evidence. Only a recent EE book in the venue's currency with the same best price as the independent quote can add units. Both observations must be within five minutes. Aggregate repeated prices into one level. A count of all bids is insufficient. Supply `sales_72h` and `asks_ahead` only with actual same-size evidence.

## Coverage and research, 15 December 2026

The worker rotates through [Estonian](https://outlet.sportland.ee/kkk/), [Latvian](https://outlet.sportland.lv/) and [Lithuanian](https://outlet.sportland.lt/) Sportland Outlets, [Sportpoint](https://www.sportpoint.lt/en/delivery), [Beyond](https://en.beyondstore.fi/category/8/sneakers) and [Beamhill](https://beamhill.fi/pages/shipping). Beyond needs an exact barcode resolution. Beyond and the Latvian and Lithuanian outlets are local leads only. The estimates for delivery to Estonia allow €10 at Beamhill, €5 below €99 at Sportpoint and €2.99 below €79 at the Estonian outlet. Confirm delivery and packaging before ordering.

The public review list checks three specific Merkandi lots, up to three further [wholesale listings](https://merkandi.com/wholesale/sneaker) and two public Yaga seller pages approximately every six hours. It rejects sold, expired and used listings. The item prices lack verified landed costs. Yaga item IDs are not manufacturer codes. Review leads are excluded from totals and purchase alerts. A verified offer can enter the lot workflow above. Private messages, supplier-only accounts and checkout are outside the automated feed.

For profitable multi-pair offers the worker can request up to two books per pass using [StockX BID levels](https://pckt.sh/docs/v1/stockx/asks) for Estonia and [Alias offers](https://pckt.sh/docs/v1/alias/offers) for EU new shoes with good packaging. The worker checks exact identity, time, order, quantity and agreement with independent top bids. A single observed top bid cannot be extrapolated to multiple pairs. The price levels shown in the size details are a snapshot. Recheck before buying.

The four pickup shops retain the existing sell-now workflow. Rademar and Overkill are additional sourcing catalogs. Rademar uses product and quantity data, keeping the largest count at one location. Overkill prioritizes sale-page handles that contain a known code, then verifies manufacturer code and size on up to four pages, waiting at least 15 seconds between requests. A broad sitemap test encountered HTTP 429. The research worker avoids that crawl and obeys shared host cooldowns. [Overkill's shipping table](https://www.overkillshop.com/policies/shipping-policy) lists €13 DHL and 2–5 working days to Estonia. Never count delivery as immediate possession.

The configured five-minute pause follows each market and pickup pass. Four additional SKU checks and twelve pickup products are budgeted per pass. The best pickup candidates share capacity with a rotating queue. The scheduler uses existing StockX and Packet pacing, budgets and pilot controls. The 6-hour market window is for planning. Web checks use the inventory stock window. Physical observations must be within five minutes when checked.

- [StockX market API](https://developer.stockx.com/portal/api-reference) supplies top prices. [Selling on StockX](https://stockx.com/help/en-US/articles/How-do-I-sell-on-StockX) distinguishes immediate acceptance from an ask. [Box guidelines](https://stockx.com/help/articles/What-are-the-condition-guidelines-for-sneaker-boxes-accepted-by-StockX) govern packaging.
- [StockX seller fees](https://stockx.com/help/en-US/articles/What-are-StockXs-fees-for-sellers) depend on seller level. [Single-label estimates](https://stockx.com/help/articles/how-much-does-shipping-cost-for-sellers) list €11 for Estonia. The scanner keeps the €10 implied by a recorded payout. Check actual labels against payouts. [Bulk terms](https://stockx.com/help/articles/What-is-bulk-shipping) list €11 per eligible combined shipment.
- [Alias fees](https://www.alias.org/fees) and [seller policy](https://www.alias.org/selling) govern commission, cash-out and fulfillment. The board requires matching region 2, new condition, good packaging, exact slug, size and the validated seller bid. It prices the USD fee at the quote's net FX rate.
- [Sportland pickup](https://sportland.ee/kkk/fast-delivery) depends on availability. [Sportland ID](https://sportland.ee/e-poe-uldsatted) and [Rademar's terms](https://www.rademar.ee/tingimused) describe full-price member discounts. Neither is assumed. The [Sportland FAQ](https://sportland.ee/kkk) rules out online gift card payment. [Nike's account guidance](https://www.nike.com/help/a/new-account/app) excludes marketplace-only applications, so direct brand wholesale access is not assumed.
