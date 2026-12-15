"""A single live, product-only Discord card per SKU on the dedicated ghost webhook."""
import asyncio
from collections import Counter
import hashlib
import json
import logging
import re
from urllib.parse import urlsplit

import httpx

from .ghost_stocklist import link, plain
from .notify import _retry_after_seconds

log = logging.getLogger(__name__)
CARD = "reverse:discord:v1:"


def payload(sku, name, plans):
    fields = []
    total = 0
    count = 0
    used = 0
    for label, units in sorted(plans.items()):
        lines = []
        # Identical levels at one shop occupy one line, even for multiple pairs.
        for unit, qty in Counter(units).items():
            o, q = unit.offer, unit.bid
            title = plain(o.source.replace("_", " "))[:48]
            url = o.url if o.url and len(o.url) <= 260 else None
            note = " · " + plain(o.note)[:75] if o.note else ""
            sign = "$" if q.currency == "USD" else "€"
            lines.append(f"**{qty}×** {link(title, url)}{note} · €{o.cost:.2f} landed"
                         f" → {q.venue} {sign}{q.price:g} · **+€{unit.profit:.2f} each**"
                         f" · max €{unit.ceiling:.2f}")
        if not lines:
            continue
        chunks = []
        for line in lines:
            if chunks and len(chunks[-1]) + len(line) < 1000:
                chunks[-1] += "\n" + line
            else:
                chunks.append(line)
        size = sum(len(chunk) + len(label) for chunk in chunks)
        if used + size > 5400 or len(fields) + len(chunks) > 25:
            # Never truncate a lot or claim a total for a size that cannot be shown.
            continue
        used += size
        fields.extend(dict(name=plain(label), value=chunk) for chunk in chunks)
        total += sum(u.profit for u in units)
        count += len(units)
    if not fields:
        return None
    noun = "pair" if count == 1 else "pairs"
    embed = dict(title=f"{count} additional {noun} · +€{total:.2f} estimated net",
                 description=f"**{plain(name)[:120]}** · {plain(sku)}", fields=fields,
                 color=0x187852, footer=dict(text="Original sale excluded · Confirm bids before checkout"))
    return dict(embeds=[embed], allowed_mentions={"parse": []})


async def sync(cfg, db, notifier, code, body):
    """Only edit or retire a card this worker created on this exact webhook."""
    if (not notifier or not cfg.sourcing.discord or cfg.notifications.method != "discord"
            or cfg.execution_country != "EE" or cfg.operator_profile_id or cfg.alerts.max_per_scan <= 0):
        return True
    key = CARD + code
    webhook = notifier.webhook_url
    identity = urlsplit(webhook).path.split("/")[-2]
    saved = json.loads(db.kv_get(key) or "{}")
    mid = saved.get("id", "") if saved.get("webhook") == identity else ""
    if not re.fullmatch(r"[0-9]{15,22}", mid):
        mid = ""
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if mid and body and saved.get("digest") == digest:
        return True
    if not mid and not body:
        return True
    for _ in range(3):
        try:
            path = f"{webhook}/messages/{mid}"
            if not body:
                r = await notifier._http.delete(path)
            elif mid:
                r = await notifier._http.patch(path, json=body)
            else:
                r = await notifier._http.post(webhook, params={"wait": "true"}, json=body)
            if r.status_code == 429:
                await asyncio.sleep(_retry_after_seconds(r))
                continue
            missing = mid and r.status_code == 404 and r.json().get("code") == 10008
            if not body and (r.status_code == 204 or missing):
                db.kv_set(key, "{}")
                return True
            if missing and body:
                mid = ""
                continue
            if r.status_code != 200 or not body:
                log.warning("Reverse delivery HTTP %d", r.status_code)
                return False
            msg = r.json()
            ack = str(msg.get("id", ""))
            if (str(msg.get("webhook_id")) != identity or not re.fullmatch(r"[0-9]{15,22}", ack)
                    or (mid and ack != mid)):
                return False
            db.kv_set(key, json.dumps(dict(id=ack, webhook=identity, digest=digest)))
            return True
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
            log.warning("Reverse delivery deferred (%s)", type(exc).__name__)
            return False
    return False
