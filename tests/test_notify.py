"""Notifier delivery-semantics regressions (audit 9.1 — THE critical one):
a failed send must return False so the caller never records the alert as
sent; a False-return alert survives to the next scan. Also covers chunking
and the audit-0.1 unverified-size wording."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from arb.models import (
    MarketData,
    Opportunity,
    Product,
    ProfitBreakdown,
    RetailSize,
    StockXProduct,
    StockXVariant,
)
from arb.notify import (
    DISCORD_MSG_LIMIT,
    ConsoleNotifier,
    DiscordNotifier,
    _chunk,
    format_opportunity,
)


def _discord_with_transport(handler) -> DiscordNotifier:
    """Build a DiscordNotifier without touching Secrets/.env, with a mocked
    HTTP transport."""
    n = object.__new__(DiscordNotifier)
    n.webhook_url = "https://discord.test/webhook"
    n._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return n


class TestDeliverySemantics:
    def test_204_returns_true(self):
        n = _discord_with_transport(lambda req: httpx.Response(204))
        assert asyncio.run(n.send("hello")) is True

    def test_500_returns_false(self):
        # pre-fix behavior: logged and returned success-shaped, so
        # record_alert fired and the alert was suppressed forever
        n = _discord_with_transport(lambda req: httpx.Response(500))
        assert asyncio.run(n.send("hello")) is False

    def test_404_deleted_webhook_returns_false(self):
        n = _discord_with_transport(lambda req: httpx.Response(404))
        assert asyncio.run(n.send("hello")) is False

    def test_network_error_returns_false(self):
        def boom(req):
            raise httpx.ConnectError("nope")
        n = _discord_with_transport(boom)
        assert asyncio.run(n.send("hello")) is False

    def test_429_retries_then_succeeds(self):
        calls = []

        def handler(req):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(429, json={"retry_after": 0.01})
            return httpx.Response(204)

        n = _discord_with_transport(handler)
        assert asyncio.run(n.send("hello")) is True
        assert len(calls) == 2

    def test_console_always_true(self, capsys):
        assert asyncio.run(ConsoleNotifier().send("hi")) is True


class TestChunking:
    def test_short_text_single_chunk(self):
        assert _chunk("hello", DISCORD_MSG_LIMIT) == ["hello"]

    def test_long_text_splits_under_limit(self):
        text = "\n".join(f"line {i} " + "x" * 80 for i in range(60))
        chunks = _chunk(text, DISCORD_MSG_LIMIT)
        assert len(chunks) > 1
        assert all(len(c) <= DISCORD_MSG_LIMIT for c in chunks)


def _opp(size_stock_unverified: bool) -> Opportunity:
    retail = Product(retailer="testshop", name="Test Shoe", url="https://x/y",
                     price=100.0, style_code="HQ2010-005",
                     size_stock_unverified=size_stock_unverified,
                     sizes=[RetailSize(label="42",
                                       in_stock=None if size_stock_unverified
                                       else True)])
    sn = ProfitBreakdown(scenario="sell_now", sale_price=150.0,
                         transaction_fee=15.0, processing_fee=4.5,
                         shipping=7.0, vat_wedge=0.0, payout=123.5,
                         profit=23.5, margin_pct=0.235, roic=0.22)
    return Opportunity(
        retail=retail, size_label="42", us_size="8.5",
        stockx=StockXProduct(product_id="p1", title="Test Shoe"),
        variant=StockXVariant(product_id="p1", variant_id="v1", size="8.5"),
        market=MarketData(variant_id="v1", highest_bid=150.0,
                          lowest_ask=170.0),
        sell_now=sn, match_confidence=1.0,
    )


class TestUnverifiedSizeWording:
    def test_unverified_alert_never_asserts_the_size_exists(self):
        # audit 0.1: 5 of 7 real alerts named a size with ~9% chance of
        # existing, while claiming it in stock
        text = format_opportunity(_opp(True), "new")
        assert "laoseis kinnitamata" in text
        assert "kontrolli seda suurust" in text

    def test_verified_alert_states_the_size_plainly(self):
        text = format_opportunity(_opp(False), "new")
        assert "Suurus: EU 42" in text
        assert "kinnitamata" not in text


@pytest.mark.parametrize("stockx_profit,goat_profit,best", [
    (23.5, None, None), (-10, 30, None), (23.5, -10, None),
    (23.5, 30, "GOAT"), (40, 30, "StockX"), (30, 30, "StockX / GOAT")])
def test_compact_message_links_only_profitable_eligible_exits(stockx_profit, goat_profit, best):
    # This is a presentation-only view of already eligible venue results.
    # Actual Packet/legacy ineligibility is tested in execution-safety tests.
    base = _opp(False)
    stockx = base.sell_now.model_copy(update={"profit": stockx_profit})
    goat = (base.sell_now.model_copy(update={"profit": goat_profit})
            if goat_profit is not None else None)
    class View:
        sell_now = stockx
        goat_sell_now = goat
        def __getattr__(self, name):
            return getattr(base, name)
    view = View()
    view.goat = SimpleNamespace(quote=SimpleNamespace(matches_market=True, offer_usd=200),
                               product=SimpleNamespace(url="https://www.goat.com/sneakers/test"))
    text = format_opportunity(view, "new")
    assert ("Müü StockX:" in text) is (stockx_profit > 0)
    assert ("Müü GOAT:" in text) is (goat_profit is not None and goat_profit > 0)
    assert ("$200.00" in text) is (goat_profit is not None and goat_profit > 0)
    if best:
        assert f"Suurim kasum: {best}" in text
    else:
        assert "Suurim kasum:" not in text
    assert "Ostuhind: €100.00" in text
    assert "Osta: https://x/y" in text
    assert not any(label in text for label in ("Liquidity", "Confidence", "score", "List @ ask", "Alias: needs"))
