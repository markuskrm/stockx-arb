"""One editable, product-only Discord stocklist for the pickup tracker."""
from collections import OrderedDict
import asyncio
import logging
import re
from urllib.parse import urlsplit

import httpx

from .ghost_inventory import load, save
from .ghost_sheets import SHEET_URL
from .notify import _retry_after_seconds

log = logging.getLogger(__name__)


def plain(value):
    return re.sub(r"[\n\r\t*_~|@<>#\[\]()\\\x60]", " ", str(value)).strip()


def link(label, url):
    if url and url.startswith("https://") and not re.search(r"[\s<>()\[\]]", url):
        return f"[{label}]({url})"
    return label


def label(store):
    return store.replace("Sportland Outlet ", "Outlet ").replace("Sportland ", "")


def stocklist(report):
    """Combine the same SKU, preserving the exact store, recommendation and price per size."""
    groups = OrderedDict()
    changes = {}
    for event in report.get("pending", []):
        _, _, sku, size, kind, _ = event["cells"]
        if kind in {"STOCK RETURNED", "RETAIL PRICE"}:
            changes[sku,size] = " · restocked" if kind == "STOCK RETURNED" else " · price changed"
    for row in report["rows"]:
        groups.setdefault(row[2], []).append(row)
    blocks = []
    for sku, rows in groups.items():
        first = rows[0]
        title = link(plain(first[1])[:66], first[17])
        block = [f"**{title}**  ·  {plain(sku)}"]
        for r in rows:
            stores = ", ".join(label(s) for s in r[4].split(", "))
            routes = []
            for venue, ask, profit, currency in (("StockX",r[7],r[8],"€"),("Alias",r[10],r[11],"$")):
                if r[22] in (venue,"BOTH") and ask and profit is not None:
                    routes.append(f"{venue} {currency}{ask:g} → **+€{profit:.2f}**")
            block.append(f"**EU {plain(r[3])}** · {' / '.join(routes)}")
            block.append(f"Buy €{r[5]:.2f} · {plain(stores)}" + changes.get((r[2],r[3]),""))
        blocks.append("\n".join(block))
    active = report.get("listed", [])
    if active:
        blocks.append("**Already listed · check before changing**\n" + "\n".join(
            f"{plain(a['sku'])} · EU {plain(a['size'])} · {plain(a['venue'])} · {plain(a['status'])}"
            for a in active))
    count = len(report["rows"])
    header = (f"**{len(groups)} {'model' if len(groups)==1 else 'models'} · "
              f"{count} {'size' if count==1 else 'sizes'} to list**" if count else "**No new sizes to list**")
    descriptions = [header]
    for block in blocks:
        if sum(len(s) for s in descriptions) + len(block) > 5400 or len(block) > 3800:
            descriptions[-1] += "\n\nSee the tracker for remaining sizes."
            break
        if len(descriptions[-1])+len(block)+2 > 3800:
            descriptions.append(block)
        else:
            descriptions[-1] += "\n\n" + block
    descriptions[-1] += (f"\n\n[Opportunities]({SHEET_URL}/edit#gid=0)  ·  "
                          f"[All store sizes]({SHEET_URL}/edit#gid=104)")
    embeds = [dict(description=s, color=0x116A61) for s in descriptions]
    embeds[0]["title"] = "Stocklist · pickup"
    embeds[-1].update(timestamp=report["at"],
        footer=dict(text="Ranked by demand · profit at ask, not guaranteed · verify pickup"))
    return dict(content="", embeds=embeds, allowed_mentions={"parse":[]})


async def sync_card(notifier, path, report):
    webhook = notifier.webhook_url
    identity = urlsplit(webhook).path.split("/")[-2]
    saved = load(path,{})
    mid = str(saved.get("id","")) if saved.get("webhook") == identity else ""
    if not re.fullmatch(r"[0-9]{15,22}",mid):
        mid = ""
    if not mid and not (report["rows"] or report.get("listed")):
        return True
    payload = stocklist(report)
    for _ in range(3):
        try:
            if mid:
                response = await notifier._http.patch(f"{webhook}/messages/{mid}",json=payload)
            else:
                response = await notifier._http.post(webhook,params={"wait":"true"},json=payload)
            if response.status_code == 429:
                await asyncio.sleep(_retry_after_seconds(response))
                continue
            if (mid and response.status_code == 404 and response.json().get("code") == 10008
                    and (report["rows"] or report.get("listed"))):
                mid = ""
                continue
            if response.status_code != 200:
                log.warning("Stocklist delivery returned HTTP %d",response.status_code)
                return False
            msg = response.json()
            if (str(msg.get("webhook_id")) != identity or not re.fullmatch(
                    r"[0-9]{15,22}",str(msg.get("id",""))) or (mid and str(msg["id"]) != mid)):
                return False
            save(path,dict(webhook=identity,id=str(msg["id"]),updated=report["at"]))
            return True
        except (httpx.HTTPError,ValueError,TypeError) as error:
            log.warning("Stocklist update unavailable (%s)",type(error).__name__)
            return False
    return False
