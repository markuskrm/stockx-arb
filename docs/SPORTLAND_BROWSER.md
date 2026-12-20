# Sportland Estonia browser checks

The Railway runtime starts the pickup scheduler alongside the live inventory scanner after migration and the normal enablement checks. The PC may be switched off. No local browser, extension, Windows task or SSH session is required.

The image includes Playwright and Firefox. An offline rendering check runs during build and at startup. Each batch runs as the dedicated unprivileged arb-browser account with an empty temporary home, an explicit environment containing no API credentials and no inherited database connection. The scanner passes the assigned public URLs and product codes through stdin. The browser returns pickup evidence through stdout. No import port or public endpoint is exposed.

The browser identifies the scanner, reads the public robots policy and stops on a refusal. A shared deadline covers the scanner and browser. A reservation prevents concurrent catalog and HTTP product checks during browser work. If the browser worker stops, the reservation expires and the regular HTTP workers regain their turns subject to that deadline.

Each browser batch covers up to four listings, with at least 15 seconds between page checks and a 90-second pause after a successful batch. The browser rotates through the published Estonian sitemap, new arrivals, promotions and footwear pages. New URLs and apparent price reductions are queue hints. Only an exact product and size confirmation can trigger an alert. The worker uses no proxies or stored user profile, never signs in or solves challenges, and does not interact with the basket.

## Request rate and refusals

On 18 December 2026 at 15:17 UTC every Sportland hostname the scanner used (sportland.ee, .lv, .lt, .fi and the three outlet shops) began answering 403 from Cloudflare, robots.txt included. Other clients were still served. The Railway DNS log shows why this scanner was singled out: it opened 210 to 280 connections an hour to sportland.ee until 15 December, and about 740 an hour across seven hostnames from 16 December, when regional sourcing, reverse lookups and outlet checks went live. Each hostname was paced on its own, so the platform behind them received seven request streams. The scanner also downloaded the full sitemap, over 10 MB, every 15 minutes.

All Sportland hostnames now share one request turn and one quiet period, under the sportland.ee key. Paced clients leave at least 10 seconds between requests to the group, at most 360 an hour in total. The sitemap is read at most every six hours, whatever the volume configuration says. A 401 or 403 from any hostname pauses all of them, and each further refusal waits longer before the next single check: 1, 2, 4, then 6 hours. The count is in the scanner database under sportland:refusal_streak and returns to zero on the first successful response.

The refusal is Sportland's decision. Do not route around it with another address, network, client identity or third-party collector. Access returns when Sportland lifts it or agrees a rate.

The browser yields to active bulk scans. Regular stock batches can spend up to one quarter of their existing slots on pending sweep items. Scheduled oldest-first batches keep their full capacity. A refused batch leaves the queue intact.

Run `python -m arb.sportland_catalog` on the scanner to queue a catch-up pass over saved shoes, recent price reductions and untracked links from the last recorded sitemap. Routine rechecks continue alongside that pass. The sportland_sweep table records URLs and attempts, including inconclusive checks.

Each selected size in **Vaata saadavust** must match the grid and the current EUR price in both places. The picker must show explicit availability at a named store. Missing observations do not prove a sellout. The scanner verifies the assigned URL and SKU, rejects observations after four minutes, and runs its existing StockX and GOAT checks. Browser observations alone cannot authorize an alert. Store names in the alert prioritize branches on the pickup list.

## Operations

Search Railway logs for “Sportland hosted Firefox” to check startup, “Sportland browser receipt” for accepted observations and “Sportland browser” for market results and delivered alerts. A partial catalog status is expected while only pickup checks are running. Technical messages stay in logs. The last job, browser observation, pricing result and refusal are in the scanner database under the sportland:browser and sportland:last_refusal keys.

Setting ARB_HOSTED_PICKUP to 0 in Railway disables this scheduler on the next deployment. An active retailer refusal remains in force.

## Independent catalog observations

The hosted inventory process reads Kust's public Sportland shop and its linked categories. The authenticated dashboard at /sportland lists advertised prices, product-level availability and discounts. The companion JSON view is at /api/sportland. The reader uses no search, sort, price filter, API or outbound redirect routes. It respects provider robots policies, pacing and backoff. Set ARB_SPORTLAND_KUST=0 to stop this source on the next deployment.

The shop page is checked every 15 minutes. Category sweeps start every four hours when the previous pass is finished. A saved cursor survives restarts. Kust can group products, omit listings or lag behind the shop. Read times describe when the scanner saw each listing. They do not establish when the merchant last updated a price. The dashboard hides observations after eight hours. "New" shows featured arrivals for 48 hours and every newly discovered listing for 48 hours after the initial complete pass. During each shop refresh the worker also samples an individual offer for a matching merchant, EUR price and explicit price update label. The sample does not indicate the freshness of other products.

The sportland_kust table is separate from retail_products and inventory_sizes. A unique full-title match can prioritize a URL in sportland_sweep for verification. A Kust observation cannot establish an exact color, size or branch, refresh inventory, change a stock-loss state, spend market credits or trigger a Discord alert. Direct checks and the normal marketplace and notification rules still apply. The logs show aggregate progress under Sportland Kust report.

## Shared branch checks

The hosted Estonia scanner can also price a size already verified by a scheduled Sportland pickup query from Sourcing or Ghost. Both jobs use the existing request policy and cooldown for sportland.ee. This adds no retailer requests. It cannot provide fresh results while Sportland refuses every check.

Only an exact listing and retail SKU, a unique EU size, an in-stock parent and variant with its own final EUR amount, and a positive enabled quantity at an approved branch qualify. Shelf observations, outlet pages, redirects and ambiguous responses do not qualify. A sale-only adjustment requires a higher regular price shared by every size being evaluated. The main price worker claims each positive result once, checks that it is still current before delivery, and applies the usual market, profit and duplicate checks. Evidence expires after four minutes. It cannot refresh the entire listing, mark another size sold out or carry a previous sale price forward. Delivery failures remain eligible for a fresh confirmation. Railway logs the branch count and delivery result.
