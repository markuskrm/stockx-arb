# Prompt: more profitable listings for stockx-arb

Paste everything below the line into a new session in this repository.

---

Get stockx-arb to deliver more real, buyable, profitable alerts. Work through the tasks in the order given under "How to work", measure before and after each one, and tell me plainly when a change did not produce more alerts.

## Where things are

- Production is Railway project `stockx-arb`, service `scanner-dashboard`. A push to `deploy/railway-20261127` deploys it, and the Docker build runs the full test suite first. Start from the tip of that branch (`20f82e6d` on 2026-12-23), not from `main`.
- Use the `railway` CLI with explicit project, environment and service flags. The Railway connector is signed in to a different account.
- The live config is `/data/config.yaml` on the volume, not the repository's `config.yaml`. The database is `/data/state.db`. Open it with `?mode=ro` for analysis.
- Several other worktrees hold unmerged work. Leave them alone.

## Rules

1. Nothing runs on my computer: no scanner, no tests, no requests to shops. Git and read-only Railway calls are fine. Tests run in the Railway build.
2. If a shop refuses us, we stop. No other IP address, proxy, disguised client, CAPTCHA solving or scraping vendor. This covers Sportland, SNS, Weekend, Reede and any new shop.
3. Do not contact Sportland or anyone else. Do not buy anything, including API credits.
4. Discord gets genuine opportunities and price or stock risk alerts only. No tests, logs or status messages. Do not use Aikido.
5. Do not loosen the alert gates to raise the count. Keep `require_live_bid`, `alert_min_confidence: 0.9`, and the current price and size confirmation. `min_profit_eur` is already 0. Nine Ballzy matches below 0.9 were sampled and all nine were the wrong product.
6. Do not delete rows. The live verification checks that history is preserved.
7. Commit in small steps. Show me the diff and ask before any push that deploys, and before any edit to `/data/config.yaml`.

## What was measured on 2026-12-23, about 13:30 UTC

Re-measure these first. Treat them as leads, not as current facts.

| Finding | Evidence |
|---|---|
| GOAT is blind | Packet answers 426 `out_of_credits`. The last successful price was at 01:59 UTC. Of the 16 opportunities last alerted since 23 Nov, 9 were profitable only on GOAT. |
| Many credits go to empty books | About 2,100 to 2,600 credits a day from 20 to 22 Dec. 7,412 of 9,343 cached GOAT books have no bids. |
| Dead listings use half the bid checks | 2,715 of 7,175 Ballzy and Teamsport listings failed their last page check, nearly all because the page is gone, but are still marked in stock. They took 2,545 of 4,911 bid checks in the last hour. 46 of them show a cached profit. |
| Dead pages count as Ballzy failing | Five 404s in a row make the fetcher drop ballzy.eu for that session. This happened 52 times in under three hours. |
| Live Ballzy stock is checked too slowly | 949 of 3,204 live listings were confirmed in the last six hours. The target is 60 minutes. |
| Only two shops are priced live | Ballzy and Teamsport. Sportland is blocked. It gave 6 of the 16 recent alerts. |
| The current catalog is thin | 529 live listings have a cached StockX bid on a stocked size. None is profitable. At the 97th percentile the loss is still 48% of the price. |
| StockX budget is half unused | About 11,000 of 23,500 requests used in 24 hours. |

The last three rows matter most. Fixing the bugs frees capacity, but more alerts will mainly come from GOAT coverage, more shops and faster reaction to price drops.

## Tasks

### 1. Add a funnel report

Add one read-only command and a dashboard panel. Per shop, show: listed, page alive, stock confirmed within 60 minutes, matched at 0.9 or better, bid on a stocked size (StockX and GOAT separately), within €10 of profit, profitable, alerted. Give a reason for every profitable listing that was not alerted. Match sizes with the scanner's own `_match_retail_size`, not a new matcher. Record the baseline before changing anything else.

### 2. Retire dead listings

- In `arb/retailers/base.py`, a 404 or 410 on a product page is an answer about that page. It must not count towards the five-failure limit. Keep 401, 403, 429, 5xx and timeouts as they are.
- After two 404/410 or "returned search results" outcomes at least 24 hours apart, with no catalog sighting in the last 48 hours, move the listing to a retired state. Its stock is unknown, not sold out.
- Retired listings leave the stock and bid queues, including the fairness turn in `due_bids`. A new catalog sighting brings them back at once.
- Done when retired listings take under 2% of bid checks and no host is dropped because of 404s.

### 3. Spend GOAT credits where alerts come from

- I decide on topping up Packet. Give me the balance, the daily burn before and after, and how many days a top-up would last.
- Back off empty books: 24 hours, then 72 hours, then 7 days. A price drop, restock or new listing resets this.
- Spend nothing on retired or unbuyable listings. Reserve credits for confirming a profitable quote before any discovery or sourcing-board work.
- Show the balance and the projected run-out date on the dashboard. Do not send it to Discord.
- Goal: under 1,000 credits a day without checking books that have had bids less often.
- When credits return, check Ballzy `JS3831` (Samba OG, €59, US 11.5) first. A 17-hour-old GOAT quote put it at about +€8.

### 4. Check the promising listings faster

- Set stock and bid frequency by distance from profit on a stocked size. Within €15: every 5 to 10 minutes. More than 40% below break-even: daily.
- A price drop, restock or new listing jumps the queue on both venues.
- Use the freed Ballzy requests for stock checks. Do not raise the request rate.
- Goal: every live listing within €15 of profit has stock confirmed within 60 minutes.

### 5. Sportland without contacting them

The site has answered 403 to this scanner since 18 Dec, after our request rate tripled. It still did on 23 Dec, with 14 refusals in a row, including after the move to static outbound addresses. No code change on our side can lift that block, so do not spend time on getting around it.

**a. Give the block a chance to lapse.** Make one attempt every 24 hours for the whole Sportland group, from either the scraper or the hosted browser, never both. If it succeeds, resume Estonia only, at no more than 100 requests an hour, and stay there for three days before any increase. Keep regional sites, outlets and reverse lookups off. Stop again on the first refusal.

**b. Recover leads from Kust.** The scanner already reads Sportland's prices from kust.ee, within its robots.txt and 10-second crawl delay. On 23 Dec that gave 12,724 products. 6,990 were linked to a known Sportland product, and 524 of those matched on StockX. Turn these into leads:

- Require a Kust price under 8 hours old, status in stock, a unique title match and a stored style code matched at 0.9 or better.
- Refresh bids with the unused StockX budget and compute profit per size at the Kust price.
- Show the style code, price, profitable sizes, maximum price to pay per size and the product link.
- Label each one "Sportland lead, size not checked". Never store it as confirmed stock or mix it with purchase alerts.
- Put leads on the dashboard. Add a Discord option that is off by default and ask me whether to turn it on.
- Improve the title linking for footwear, but drop anything ambiguous.

**c. Let me confirm a size myself.** Add a small dashboard form where I enter the style code, size and price I saw in the shop or in my own browser. It returns live profit on both venues.

Only show sizes the shop has listed for that product, and say when each was last seen in stock. Test this on `IM0634-105` (Nike KD18, €132.99). It has a €314 StockX bid on US 15 (EU 49.5), but Sportland only ever listed EU 41 to 48.5 and every one of those sizes loses money. It must not appear as a lead.

### 6. Add shops

The live queue only accepts shops listed in `STORES` in `arb/regions.py`. SNS, Overkill, Rademar and Weekend are not in it, so enabling them in the config alone does nothing.

- Overkill and Rademar were still being read on 23 Dec, for sourcing only. Add them to the live queue with full delivery cost. Cached bids showed no profit there that day, so judge them on two weeks of data.
- SNS gave 13 of the 71 recorded opportunities, averaging €35, but its scans were returning almost nothing by mid-November and were marked blocked. Its last pause has expired. Check the recorded responses. Bring it back only if it serves us normally at its 10-second crawl delay.
- Leave Weekend and Reede off.
- Propose up to five new shops that deliver to Estonia, stock limited Nike, Jordan, New Balance, Asics or adidas pairs, and run real sales. For each, check robots.txt, terms, bot protection, per-size stock and style codes or barcodes. Rank them by how many sampled products have a bid close to the sale price. Show me the list before building an adapter.

### 7. Check the missing matches

428 live Ballzy listings from Nike, Jordan, New Balance and adidas Originals have no StockX match. Sample 40. Separate products StockX does not sell from codes we format wrongly, and fix only the second kind, with a test for each pattern.

## How to work

- Do tasks 1 and 2 first and deploy them together. Then 3 and 4, then 5, then 6 and 7.
- Add regression tests for every behaviour change, including: a 404 never drops a host, a retired listing returns when seen again, a Kust lead can never become a confirmed purchase alert, and the Sportland group makes at most one attempt per 24 hours while refused.
- After each deploy, wait for a full cycle and rerun the funnel report.

## Report back

One table with the funnel before and after, per shop. Then: alerts delivered, what each task contributed, what did not help, and the decisions you need from me. If the alert count did not rise, say so and name the limiting step.
