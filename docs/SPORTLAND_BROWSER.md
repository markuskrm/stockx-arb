# Sportland Estonia browser checks

The Windows companion opens an isolated, sandboxed Chrome session. It reads the public robots policy before visiting product pages, identifies the scanner, and stops on a refusal. A shared deadline covers the scanner and browser. A browser reservation expires if the PC goes offline. The normal HTTP workers then resume their own checks subject to that deadline.

Each batch covers up to four known shoe listings, with at least 15 seconds between page checks and a 90-second pause after a successful batch. Priority goes to pending confirmations, past alerts and matching marketplace products. The browser does not perform new catalog discovery. It does not open a user's browser profile, use proxies, solve challenges, log into a store, or interact with the basket.

The browser compares the selected size in **Vaata saadavust** to the grid, checks the current EUR price in both places, and requires explicit pickup availability at a named store. Missing pages or sizes do not prove a sellout. The scanner accepts only the assigned URL and SKU within a single short-lived batch, rejects observations after four minutes, and runs its existing StockX and GOAT checks. Browser observations alone cannot authorize an alert. Store names in the alert prioritize branches on the pickup list.

## Installation

Use the scanner release with the matching worker. On a PC with Chrome, the npm Railway CLI and existing Railway SSH access, install the pinned project and browser requirements into a Python 3.12 virtual environment. From the project root run the following in PowerShell with the scanner's project, environment and service IDs.

    .\deploy\install-sportland-worker.ps1 -Project $project -EnvironmentId $environmentId -Service $service -PythonWindowless $pythonw

The task runs under the current user at sign-in and starts immediately. Keep the PC awake, the user signed in, and this worktree and virtual environment in place. No Discord webhook or market credentials are needed on the PC. The companion uses the user's Railway CLI connection, with no public ingestion endpoint.

## Operations

Check %LOCALAPPDATA%\stockx-arb\sportland\worker.log for browser checks and scanner receipts. Railway pricing logs report actual verified sizes, market status and delivered alerts. A partial catalog status is expected while only browser pickup checks are running. No technical messages go to Discord.

To pause and resume the worker, use the following commands in PowerShell.

    Stop-ScheduledTask -TaskName 'StockX Arb - Sportland pickup'
    Start-ScheduledTask -TaskName 'StockX Arb - Sportland pickup'

To retire the task, stop it and run Unregister-ScheduledTask with the same task name. The scanner releases the reservation automatically. An active retailer refusal remains in force.
