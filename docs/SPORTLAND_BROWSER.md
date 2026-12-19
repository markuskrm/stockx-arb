# Sportland Estonia browser checks

The Railway runtime starts the pickup scheduler alongside the live inventory scanner after migration and the normal enablement checks. The PC may be switched off. No local browser, extension, Windows task or SSH session is required.

The image includes Playwright and Firefox. An offline rendering check runs during build and at startup. Each batch runs as the dedicated unprivileged arb-browser account with an empty temporary home, an explicit environment containing no API credentials and no inherited database connection. The scanner passes the assigned public URLs and product codes through stdin. The browser returns pickup evidence through stdout. No import port or public endpoint is exposed.

The browser identifies the scanner, reads the public robots policy and stops on a refusal. A shared deadline covers the scanner and browser. A reservation prevents concurrent catalog and HTTP product checks during browser work. If the browser worker stops, the reservation expires and the regular HTTP workers regain their turns subject to that deadline.

Each batch covers up to four known shoe listings, with at least 15 seconds between page checks and a 90-second pause after a successful batch. Priority goes to pending confirmations, past alerts and matching marketplace products. The browser does not discover new catalog listings. It uses no proxies or stored user profile, never signs in or solves challenges, and does not interact with the basket.

Each selected size in **Vaata saadavust** must match the grid and the current EUR price in both places. The picker must show explicit availability at a named store. Missing observations do not prove a sellout. The scanner verifies the assigned URL and SKU, rejects observations after four minutes, and runs its existing StockX and GOAT checks. Browser observations alone cannot authorize an alert. Store names in the alert prioritize branches on the pickup list.

## Operations

Search Railway logs for “Sportland hosted Firefox” to check startup, “Sportland browser receipt” for accepted observations and “Sportland browser” for market results and delivered alerts. A partial catalog status is expected while only pickup checks are running. Technical messages stay in logs. The last job, browser observation, pricing result and refusal are in the scanner database under the sportland:browser and sportland:last_refusal keys.

Setting ARB_HOSTED_PICKUP to 0 in Railway disables this scheduler on the next deployment. An active retailer refusal remains in force.
