"""Notifiers: Discord webhook (default) or Telegram for real alerts,
console for --dry-run."""
from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Optional

import httpx

from .config import Secrets
from .models import Opportunity

log = logging.getLogger(__name__)

TELEGRAM_MSG_LIMIT = 4096
DISCORD_MSG_LIMIT = 2000


def size_text(o: "Opportunity") -> str:
    """Show the retailer's size system, with exact known conversions only."""
    system = (o.size_system or "EU").upper()
    if (o.goat and getattr(o.goat.product, 'category', None) in {'bags', 'accessories'}
            and len(o.goat.product.size_map) == 1 and set(o.goat.product.size_map.values()) == {'OS'}):
        return 'ONE SIZE'
    if system == 'LETTER':
        return o.size_label or ''
    if system == "US":
        eu = (o.variant.conversions or {}).get("eu") if o.variant else None
        if eu and not eu.upper().startswith("EU"):
            eu = f"EU {eu}"
        return f"US {o.size_label}" + (f" ({eu})" if eu else "")
    extra = f" / US {o.us_size}" if o.us_size and o.us_size != o.size_label else ""
    if system == "EU":
        return f"EU {o.size_label}" + (f" / US {o.us_size}" if o.us_size else "")
    return f"{system} {o.size_label}{extra}" if system != "LETTER" else f"{o.size_label}{extra}"


def format_opportunity(o: Opportunity, reason: str, cfg=None) -> str:
    """Only profitable live exits get a price/profit line and selling link.

    GOAT eligibility belongs to the model's verification gate; the formatter
    must never revive a provider estimate or a historical/list-ask scenario.
    GOAT's original offer stays in USD; comparable net profits stay in EUR.
    """
    header = o.title
    if reason != "new":
        header += f" [{reason}]"
    if o.sizeless:
        size = ('ONE SIZE' if o.goat and getattr(o.goat.product, 'category', None) in {'bags', 'accessories'}
                else "suuruseta · SEALED (avamata)")
    else:
        size = size_text(o)
        if o.retail.size_stock_unverified:
            size += " · laoseis kinnitamata; kontrolli seda suurust"
    lines = [header, f"Suurus: {size}",
             f"Tootekood: {o.retail.style_code or (o.stockx.style_id if o.stockx else None) or '—'}",
             f"Ostuhind: €{o.landed_cost:.2f}"]
    # Essential purchase constraints cannot be lost in a shorter alert.
    if not o.retail.price_verified:
        lines[-1] += " (kontrolli tootelehel)"
    for note in (o.retail.buy_note, o.retail.stock_note):
        if note:
            lines.append(note)
    venues = []
    if o.stockx is not None and o.sell_now is not None and o.sell_now.profit > 0:
        venues.append(("StockX", o.sell_now, f"€{o.sell_now.sale_price:.2f}", o.stockx.url))
    g = o.goat_sell_now
    if (g is not None and g.profit > 0 and o.goat is not None
            and o.goat.quote.matches_market and o.goat.quote.offer_usd is not None):
        venues.append(("GOAT", g, f"${o.goat.quote.offer_usd:.2f}", o.goat.product.url))
    for name, result, price, url in venues:
        lines.append(f"{name}: müügihind {price} · netokasum €{result.profit:+.2f}")
    if len(venues) > 1:
        best_profit = max(row[1].profit for row in venues)
        best = [row[0] for row in venues if row[1].profit == best_profit]
        lines.append("Suurim kasum: " + " / ".join(best))
    lines.append(f"Osta: {o.retail.url}")
    lines.extend(f"Müü {name}: {url}" for name, _, _, url in venues)
    return "\n".join(lines)


class Notifier(ABC):
    @abstractmethod
    async def send(self, text: str) -> bool:
        """Deliver the message. Returns True only if every chunk was
        delivered — a False return means the caller must NOT mark the
        alert as sent, so it survives to the next scan cycle."""

    async def close(self) -> None:
        pass


class ConsoleNotifier(Notifier):
    async def send(self, text: str) -> bool:
        print("\n" + "─" * 72)
        print(text)
        return True


def _retry_after_seconds(resp: httpx.Response) -> float:
    """429 backoff: prefer the JSON body's retry_after (Discord/Telegram both
    supply one), then the Retry-After header, then a conservative default."""
    try:
        body = resp.json()
        val = body.get("retry_after") or (
            body.get("parameters") or {}).get("retry_after")
        if val is not None:
            return min(float(val), 60.0)
    except Exception:
        pass
    header = resp.headers.get("retry-after")
    if header:
        try:
            return min(float(header), 60.0)
        except ValueError:
            pass
    return 5.0


class DiscordNotifier(Notifier):
    def __init__(self, secrets: Secrets):
        if not secrets.discord_configured:
            raise RuntimeError(
                "Discord not configured — set DISCORD_WEBHOOK_URL in .env, "
                "or run with --dry-run")
        self.webhook_url = secrets.discord_webhook_url
        self._http = httpx.AsyncClient(timeout=30)

    async def close(self) -> None:
        await self._http.aclose()

    async def send(self, text: str) -> bool:
        for chunk in _chunk(text, DISCORD_MSG_LIMIT):
            if not await self._post_chunk(chunk):
                return False
        return True

    async def _post_chunk(self, chunk: str, max_attempts: int = 3) -> bool:
        for attempt in range(max_attempts):
            try:
                resp = await self._http.post(self.webhook_url, json={
                    "content": chunk,
                    # never ping @everyone/@here even if the text contains it
                    "allowed_mentions": {"parse": []},
                })
            except httpx.HTTPError as e:
                log.error("Discord send failed (network): %s", e)
                return False
            if resp.status_code in (200, 204):
                return True
            if resp.status_code == 429 and attempt < max_attempts - 1:
                delay = _retry_after_seconds(resp)
                log.warning("Discord rate limited; retrying in %.1fs", delay)
                await asyncio.sleep(delay)
                continue
            log.error("Discord send failed: %s %s",
                      resp.status_code, resp.text[:300])
            return False
        return False


class TelegramNotifier(Notifier):
    def __init__(self, secrets: Secrets):
        if not secrets.telegram_configured:
            raise RuntimeError(
                "Telegram not configured — set TELEGRAM_BOT_TOKEN and "
                "TELEGRAM_CHAT_ID in .env, or run with --dry-run")
        self.chat_id = secrets.telegram_chat_id
        self._http = httpx.AsyncClient(
            base_url=f"https://api.telegram.org/bot{secrets.telegram_bot_token}",
            timeout=30)

    async def close(self) -> None:
        await self._http.aclose()

    async def send(self, text: str) -> bool:
        # plain text with explicit escaping; disable previews to keep it skimmable
        for chunk in _chunk(text, TELEGRAM_MSG_LIMIT):
            if not await self._post_chunk(chunk):
                return False
        return True

    async def _post_chunk(self, chunk: str, max_attempts: int = 3) -> bool:
        for attempt in range(max_attempts):
            try:
                resp = await self._http.post("/sendMessage", json={
                    "chat_id": self.chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                })
            except httpx.HTTPError as e:
                log.error("Telegram send failed (network): %s", e)
                return False
            if resp.status_code == 200:
                return True
            if resp.status_code == 429 and attempt < max_attempts - 1:
                delay = _retry_after_seconds(resp)
                log.warning("Telegram rate limited; retrying in %.1fs", delay)
                await asyncio.sleep(delay)
                continue
            log.error("Telegram send failed: %s %s",
                      resp.status_code, resp.text[:300])
            return False
        return False


def _chunk(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks
