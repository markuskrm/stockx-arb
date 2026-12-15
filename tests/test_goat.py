"""GOAT indicative quotes via Packet (pckt.sh).

Exact SKU/size matching, FX and sane arithmetic are necessary but do not
prove an executable seller-account offer. Packet quotes never qualify an
alert, and GOAT trouble must leave StockX pricing exactly as it was.

Response bodies below are Packet's own documented examples (pckt.sh/docs,
2026-10-26), trimmed to the fields the code reads.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, GoatConfig
from arb.db import Database
from arb.goat.client import (PacketBudgetExhausted, PacketClient, PacketError,
                             PacketUnavailable)
from arb.goat.market import (FX_KV_KEY, GoatMarket, drop_implausible,
                             match_goat_hits, parse_alias_prices, parse_fx,
                             quote_for_variant, size_key, packet_snapshot_key)
from arb.models import GoatSizeQuote, StockXVariant
from arb.notify import format_opportunity
from arb.profit import alias_breakdown, alias_payout
from arb.scanner import _evaluate_product, _gate_profit
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider

# /v1/alias/prices example
ALIAS_PRICES = {"availability": [{
    "variant": {"id": "bluetile-x-nike-sb-dunk-black-marina-white-iq1323-001",
                "size": 3.5, "product_condition": "PRODUCT_CONDITION_NEW",
                "packaging_condition": "PACKAGING_CONDITION_GOOD_CONDITION"},
    "lowest_price_cents": "13900", "last_sold_price_cents": "15500",
    "last_sold_at": "2026-05-22T21:49:40.611466Z",
    "highest_offer_cents": "15500"}]}

# /v1/yahoo/fx?from=USD&to=EUR example: note the symbol is EURUSD=X
FX_EURUSD = {"chart": {"result": [{"meta": {
    "symbol": "EURUSD=X", "currency": "USD", "regularMarketPrice": 1.1526}}]}}


def _row(size, offer_cents, product="PRODUCT_CONDITION_NEW",
         box="PACKAGING_CONDITION_GOOD_CONDITION"):
    return {"variant": {"size": size, "product_condition": product,
                        "packaging_condition": box},
            "lowest_price_cents": "99900", "highest_offer_cents": offer_cents}


# --- product matching ---------------------------------------------------------

class TestMatchGoatHits:
    def test_space_separated_sku_matches_hyphenated_code(self):
        hits = [{"product_template_id": 1722782, "sku": "IQ1323 001",
                 "slug": "bluetile-x-nike-sb-dunk-black-marina-white-iq1323-001",
                 "nickname": "Black Marina White"}]
        product, n = match_goat_hits("IQ1323-001", hits)
        assert n == 1
        assert product.product_id == "1722782"
        assert product.slug.endswith("iq1323-001")
        assert product.url.startswith("https://www.goat.com/sneakers/")

    def test_similar_code_is_not_a_match(self):
        hits = [{"id": 1, "sku": "IQ1323 002", "slug": "x"}]
        assert match_goat_hits("IQ1323-001", hits) == (None, 0)

    def test_two_templates_for_one_code_is_ambiguous(self):
        hits = [{"id": 1, "sku": "IQ1323 001", "slug": "a"},
                {"id": 2, "sku": "IQ1323-001", "slug": "b"}]
        assert match_goat_hits("IQ1323-001", hits) == (None, 2)

    def test_per_size_hits_of_one_template_are_one_match(self):
        hits = [{"id": 1, "sku": "IQ1323 001", "slug": "a", "size": 7},
                {"id": 1, "sku": "IQ1323 001", "slug": "a", "size": 8}]
        product, n = match_goat_hits("IQ1323-001", hits)
        assert product is not None and n == 1

    def test_hit_without_slug_cannot_be_priced(self):
        assert match_goat_hits("IQ1323-001", [{"id": 1, "sku": "IQ1323 001"}]) \
            == (None, 0)


# --- parsing ------------------------------------------------------------------

class TestParseAliasPrices:
    def test_documented_example(self):
        [q] = parse_alias_prices(ALIAS_PRICES, usd_to_eur=0.9, fx_spread_pct=0.0)
        assert q.size == "3.5"
        assert q.offer_usd == 155.0                 # "15500" cents
        assert q.highest_offer == pytest.approx(139.5)

    def test_fx_spread_is_taken_off(self):
        [q] = parse_alias_prices(ALIAS_PRICES, usd_to_eur=1.0, fx_spread_pct=0.02)
        assert q.highest_offer == pytest.approx(151.9)

    def test_whole_sizes_read_without_a_trailing_zero(self):
        raw = {"availability": [_row(10.0, "20000")]}
        assert parse_alias_prices(raw, 1.0, 0.0)[0].size == "10"

    def test_lowest_ask_and_last_sale_are_never_the_offer(self):
        raw = {"availability": [_row(10, None)]}       # asks only, no offer
        assert parse_alias_prices(raw, 1.0, 0.0) == []

    def test_used_defect_and_no_box_rows_are_skipped(self):
        raw = {"availability": [
            _row(10, "30000", product="PRODUCT_CONDITION_USED"),
            _row(10, "25000", product="PRODUCT_CONDITION_NEW_WITH_DEFECTS"),
            _row(10, "24000", box="PACKAGING_CONDITION_NO_ORIGINAL_BOX"),
            _row(10, "15000")]}
        assert [(q.size, q.offer_usd) for q in parse_alias_prices(raw, 1.0, 0.0)] \
            == [("10", 150.0)]

    def test_zero_or_garbage_offers_are_ignored(self):
        raw = {"availability": [_row(10, "0"), _row(11, "n/a"), _row(12, True)]}
        assert parse_alias_prices(raw, 1.0, 0.0) == []

    def test_unexpected_bodies_parse_to_nothing(self):
        assert parse_alias_prices(None, 1.0, 0.0) == []
        assert parse_alias_prices({"availability": "x"}, 1.0, 0.0) == []
        assert parse_alias_prices({"availability": [None, 3]}, 1.0, 0.0) == []


class TestParseFx:
    def test_direction_comes_from_the_symbol_not_the_request(self):
        # asked USD->EUR, answered as EURUSD=X (USD per EUR): must invert
        assert parse_fx(FX_EURUSD, "USD", "EUR") == pytest.approx(1 / 1.1526)

    def test_direct_quote(self):
        raw = {"chart": {"result": [{"meta": {"symbol": "USDEUR=X",
                                              "regularMarketPrice": 0.87}}]}}
        assert parse_fx(raw, "USD", "EUR") == pytest.approx(0.87)

    def test_unrelated_pair_or_nonsense_is_refused(self):
        gbp = {"chart": {"result": [{"meta": {"symbol": "GBPUSD=X",
                                              "regularMarketPrice": 1.3}}]}}
        bad = {"chart": {"result": [{"meta": {"symbol": "EURUSD=X",
                                              "regularMarketPrice": 0.0}}]}}
        assert parse_fx(gbp, "USD", "EUR") is None
        assert parse_fx(bad, "USD", "EUR") is None
        assert parse_fx({}, "USD", "EUR") is None


# --- size matching ------------------------------------------------------------

def _v(size, system="US"):
    return StockXVariant(product_id="p", variant_id=f"v{size}", size=size,
                         size_system=system)


def _q(size, offer=100.0):
    return GoatSizeQuote(size=size, highest_offer=offer, usd_to_eur=1.0)


class TestSizeMatching:
    def test_equivalent_spellings_of_one_us_size(self):
        assert size_key("10") == size_key("US 10") == size_key("10M") \
            == size_key("10.0")

    def test_gender_and_youth_tags_must_agree(self):
        assert size_key("7W") == size_key("W 7")
        assert size_key("7W") != size_key("7")
        assert size_key("5Y") != size_key("5")

    def test_half_sizes_are_distinct(self):
        assert size_key("10") != size_key("10.5")

    def test_letter_sizes(self):
        assert size_key("L") == size_key("Large")
        assert size_key("L") != size_key("XL")

    def test_quote_for_variant_exact(self):
        quotes = [_q("10", 150), _q("10.5", 140)]
        assert quote_for_variant(_v("10"), quotes).highest_offer == 150

    def test_women_variant_does_not_take_a_plain_size_offer(self):
        assert quote_for_variant(_v("7W"), [_q("7")]) is None

    def test_two_labels_for_one_size_are_ambiguous(self):
        assert quote_for_variant(_v("10"), [_q("10"), _q("10M")]) is None

    def test_non_us_variant_is_never_compared(self):
        assert quote_for_variant(_v("44", system="EU"), [_q("44")]) is None


def _vw(size_w, size_m, variant_value=None):
    """A StockX variant of a WOMEN's product, with its typed size chart."""
    return StockXVariant(product_id="p", variant_id=f"w{size_w}",
                         size=variant_value or f"{size_w}W",
                         conversions={"us w": size_w, "us m": size_m})


class TestGenderAwareSizes:
    """Live 2026-10-27, wmns-dunk-low-black-white-dd1503-101: Alias labels the
    women's Dunk in plain women's sizes ("9" = women's 9 = men's 7.5)."""

    def test_women_hit_carries_its_gender(self):
        hit = {"product_template_id": 1, "sku": "DD1503 101", "single_gender": "women",
               "gender": ["women"], "slug": "wmns-dunk-low-black-white-dd1503-101"}
        product, _ = match_goat_hits("DD1503-101", [hit])
        assert product.gender == "women"

    def test_women_product_matches_on_stockx_us_w_conversion(self):
        quotes = [_q("9", 75.0), _q("7.5", 60.0)]
        q = quote_for_variant(_vw("9", "7.5"), quotes, gender="women")
        assert q.size == "9" and q.highest_offer == 75.0

    def test_women_product_never_matches_on_the_mens_number(self):
        # women's 9 is men's 7.5: Alias "7.5" on a women's product is women's 7.5
        q = quote_for_variant(_vw("9", "7.5"), [_q("7.5", 60.0)], gender="women")
        assert q is None

    def test_tagged_us_w_value_still_reads(self):
        assert quote_for_variant(_vw("W 9", "7.5"), [_q("9")], gender="women") is not None

    def test_women_product_without_a_us_w_conversion_has_no_goat_price(self):
        v = StockXVariant(product_id="p", variant_id="x", size="9W", conversions={})
        assert quote_for_variant(v, [_q("9")], gender="women") is None

    def test_mens_product_matches_plain_sizes(self):
        assert quote_for_variant(_v("10"), [_q("10")], gender="men") is not None

    def test_youth_products_are_not_compared(self):
        assert quote_for_variant(_v("5Y"), [_q("5")], gender="youth") is None
        assert quote_for_variant(_v("5"), [_q("5")], gender="youth") is None


def test_live_body_offer_above_lowest_ask_is_kept():
    # Live 2026-10-27, IQ1323-001 US 8.5: offer $138 above a $126 lowest ask.
    # A market quirk on Alias, not a misread — the offer is what a seller
    # can accept, so it must be priced as reported.
    raw = {"availability": [{
        "highest_offer_cents": "13800", "last_sold_at": "2026-10-21T02:56:31Z",
        "last_sold_price_cents": "16500", "lowest_price_cents": "12600",
        "variant": {"id": "bluetile-x-nike-sb-dunk-black-marina-white-iq1323-001",
                    "packaging_condition": "PACKAGING_CONDITION_GOOD_CONDITION",
                    "product_condition": "PRODUCT_CONDITION_NEW", "size": 8.5}}]}
    [q] = parse_alias_prices(raw, usd_to_eur=0.8967, fx_spread_pct=0.02)
    assert (q.size, q.offer_usd) == ("8.5", 138.0)
    assert q.highest_offer == pytest.approx(138 * 0.8967 * 0.98, abs=0.01)


class TestDropImplausible:
    def test_offer_far_above_reference_is_dropped(self):
        quotes = [_q("9", 160.0), _q("10", 16000.0)]
        kept = drop_implausible(quotes, 180.0, 4.0, "x")
        assert [q.size for q in kept] == ["9"]

    def test_no_reference_trusts_nothing(self):
        assert drop_implausible([_q("9", 160.0)], 0.0, 4.0, "x") == []


def test_alias_breakdown_matches_alias_payout():
    cfg = AppConfig()
    b = alias_breakdown(200.0, 110.0, cfg.alias, cfg.vat, 0.9)
    assert b.scenario == "goat_sell_now"
    assert b.payout == pytest.approx(alias_payout(200.0, cfg.alias, 0.9))
    assert b.profit == pytest.approx(b.payout - 110.0)


def test_gate_takes_the_better_venue():
    cfg = AppConfig()
    stockx = alias_breakdown(100.0, 110.0, cfg.alias, cfg.vat, 1.0).model_copy(
        update={"scenario": "sell_now", "profit": -20.0})
    goat = alias_breakdown(200.0, 110.0, cfg.alias, cfg.vat, 1.0)
    assert _gate_profit(stockx, None, cfg, goat) == pytest.approx(goat.profit)
    assert _gate_profit(None, None, cfg, goat) == pytest.approx(goat.profit)
    assert _gate_profit(stockx, None, cfg, None) == -20.0


# --- pipeline -----------------------------------------------------------------

CAMPUS = 1     # fixtures.retail_products()[1]: KJ1033, retail 110, StockX bid 95
RATE = 1 / 1.1526


def _usd_cents_for_eur(eur: float) -> str:
    """The Alias offer (USD cents) that converts to `eur` with the default
    2% conversion spread."""
    return str(round(eur / (RATE * 0.98) * 100))


class FakePacket:
    """Stands in for PacketClient; counts calls, optionally fails."""

    def __init__(self, offer_eur=160.0, size=8.5, fail=None, fx=FX_EURUSD):
        self.prices = {"availability": [_row(size, _usd_cents_for_eur(offer_eur))]}
        self.fail = fail
        self.fx = fx
        self.searches = 0
        self.price_calls = 0
        self.fx_calls = 0

    async def alias_search(self, query, limit=20):
        self.searches += 1
        if self.fail:
            raise self.fail
        return [{"product_template_id": 777, "sku": "KJ1033",
                 "slug": "campus-st-grey-kj1033", "name": "adidas Campus ST 'Grey'"}]

    async def alias_prices(self, slug):
        self.price_calls += 1
        if self.fail:
            raise self.fail
        return self.prices

    async def fx_rate(self, base, quote):
        self.fx_calls += 1
        if self.fail:
            raise self.fail
        return self.fx

    async def close(self):
        pass


@pytest.fixture
def pipe():
    db = Database(":memory:")
    fixtures.seed_catalog(db)
    cfg = AppConfig()
    cfg.filters.min_profit_eur = 0.0
    cfg.goat.enabled = True  # deliberately exercise diagnostic quotes
    resolver = CatalogResolver(None, db, 3)
    provider = FixtureProvider(fixtures.market_data())
    yield cfg, db, resolver, provider
    db.close()


def _run(pipe, goat, product=None):
    cfg, db, resolver, provider = pipe
    product = product or fixtures.retail_products()[CAMPUS]
    return asyncio.run(_evaluate_product(
        product, cfg, db, resolver, provider, None, allow_market_call=True,
        goat=goat))


def test_packet_quote_cannot_alert_where_stockx_alone_loses(pipe):
    cfg, db, _, _ = pipe
    opps, _ = _run(pipe, GoatMarket(FakePacket(), db, cfg.goat))
    assert opps == []
    [q] = db.get_goat_snapshot(packet_snapshot_key('777'), 10)
    assert q.highest_offer == pytest.approx(160, abs=.01)
    assert q.source == 'packet_alias_prices' and not q.execution_verified
    # An indicative quote cannot make a losing StockX item a hot purchase.
    assert db.get_watch(fixtures.FIX_PRODUCT_ID_2)['best_profit'] < 0


def test_without_goat_the_pipeline_is_unchanged(pipe):
    assert _run(pipe, None) == ([], True)


def test_far_from_stockx_floor_still_checks_goat(pipe):
    cfg, db, _, _ = pipe
    cfg.goat.check_within_eur = 10.0        # StockX is ~36 EUR short
    fake = FakePacket()
    assert _run(pipe, GoatMarket(fake, db, cfg.goat))[0] == []
    assert fake.searches == fake.price_calls == fake.fx_calls == 1


@pytest.mark.parametrize("error", [
    PacketUnavailable(401, "bad key", "/x"),
    PacketBudgetExhausted("budget"),
])
def test_goat_failure_degrades_to_stockx_only(pipe, error):
    cfg, db, _, _ = pipe
    goat = GoatMarket(FakePacket(fail=error), db, cfg.goat)
    assert _run(pipe, goat)[0] == []
    if isinstance(error, PacketUnavailable):
        assert not goat.active                   # stop asking for this run
    # a transient failure is not cached as "GOAT has no such product"
    assert db.get_goat_product(fixtures.FIX_PRODUCT_ID_2, 7) is None


def test_unreachable_packet_pauses_goat_instead_of_retrying_per_product(pipe):
    # 2026-10-26: the UK edge dropped every connection; each lookup sat
    # through ~100 s of retries, which would stall every near-miss product
    cfg, db, _, _ = pipe
    fake = FakePacket(fail=PacketError(0, "network: connect timeout", "/x"))
    goat = GoatMarket(fake, db, cfg.goat)
    assert _run(pipe, goat)[0] == []
    assert _run(pipe, goat)[0] == []
    assert fake.searches == 1                    # second product: no call
    assert not goat.active and goat.disabled_reason is None
    goat._paused_until = 0.0                     # pause over: tries again
    assert goat.active


def test_stockx_profitable_product_still_alerts_when_goat_errors(pipe):
    cfg, db, _, _ = pipe
    goat = GoatMarket(FakePacket(fail=RuntimeError("boom")), db, cfg.goat)
    opps, _ = _run(pipe, goat, fixtures.retail_products()[0])   # AJ1, +EUR 40
    assert len(opps) == 1 and opps[0].goat is None


def test_no_fx_rate_means_no_goat_price(pipe, monkeypatch):
    async def offline():
        raise ValueError("no ECB rate")
    monkeypatch.setattr("arb.goat.ecb.fetch_daily", offline)
    cfg, db, _, _ = pipe
    fake = FakePacket(fx={"chart": {"result": []}})
    assert _run(pipe, GoatMarket(fake, db, cfg.goat))[0] == []
    assert fake.price_calls == 0          # nothing fetched it couldn't price


def test_fx_rate_is_cached(pipe):
    cfg, db, _, _ = pipe
    fake = FakePacket(offer_eur=120.0)    # below the floor: no forced re-check
    goat = GoatMarket(fake, db, cfg.goat)
    _run(pipe, goat)
    db.conn.execute("DELETE FROM goat_snapshots")
    db.conn.commit()
    _run(pipe, goat)
    assert fake.price_calls == 2 and fake.fx_calls == 1
    assert db.kv_get(FX_KV_KEY).startswith(str(RATE)[:6])


def test_unverified_cached_quote_cannot_force_fresh_fetch_or_alert(pipe):
    cfg, db, _, _ = pipe
    fake = FakePacket(offer_eur=90.0)
    goat = GoatMarket(fake, db, cfg.goat)
    # a profitable snapshot from 20 minutes ago, inside the hot TTL ...
    db.put_goat_product(fixtures.FIX_PRODUCT_ID_2, match_goat_hits(
        "KJ1033", [{"id": 777, "sku": "KJ1033", "slug": "campus"}])[0])
    db.put_goat_snapshot("777", [_q("8.5", 160.0)], {})
    db.conn.execute("UPDATE goat_snapshots SET fetched_at=?", (
        (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(),))
    db.conn.commit()
    # The cached quote is not executable regardless of the next response.
    assert _run(pipe, goat)[0] == []
    assert fake.price_calls == 1  # legacy/global snapshot must be bypassed


def test_offer_with_no_exact_size_counterpart_is_ignored(pipe):
    cfg, db, _, _ = pipe
    fake = FakePacket(size="8.5W")
    assert _run(pipe, GoatMarket(fake, db, cfg.goat))[0] == []


def test_goat_resolution_and_offers_are_cached(pipe):
    cfg, db, _, _ = pipe
    fake = FakePacket(offer_eur=120.0)    # below the floor: nothing forces a re-check
    goat = GoatMarket(fake, db, cfg.goat)
    _run(pipe, goat)
    _run(pipe, goat)
    assert fake.searches == 1             # second evaluation: cache hit
    assert fake.price_calls == 1          # and the snapshot is within its TTL


def test_indicative_profit_never_forces_repeated_live_checks(pipe):
    cfg, db, _, _ = pipe
    fake = FakePacket()                   # 160 offer: clears the floor
    goat = GoatMarket(fake, db, cfg.goat)
    _run(pipe, goat)
    _run(pipe, goat)
    assert fake.price_calls == 1          # cache may serve diagnostics; never alerts


# --- client -------------------------------------------------------------------

class _NoWait:
    async def wait_turn(self):
        pass


def _client(db, handler, budget=100.0):
    c = PacketClient("pk_test", db, GoatConfig(daily_credit_budget=budget))
    c._http = httpx.AsyncClient(base_url="https://api.pckt.sh",
                                transport=httpx.MockTransport(handler))
    c._throttle = _NoWait()
    return c


def test_client_sends_bearer_key_filters_condition_and_bills_credits():
    db = Database(":memory:")

    def handler(request):
        assert request.headers["Authorization"] == "Bearer pk_test"
        assert request.url.path == "/v1/alias/prices"
        assert request.url.params["product_condition"] == "ALIAS_PRODUCT_CONDITION_NEW"
        assert request.url.params["region"] == "ALIAS_REGION_EU"
        assert request.url.params["packaging_condition"] == \
            "ALIAS_PACKAGING_CONDITION_GOOD_CONDITION"
        from email.utils import format_datetime
        return httpx.Response(200, json={"response": scoped},
                              headers={'date': format_datetime(datetime.now(timezone.utc), usegmt=True)})

    import copy
    scoped = copy.deepcopy(ALIAS_PRICES)
    scoped['availability'][0]['variant']['region_id'] = '2'
    slug = scoped['availability'][0]['variant']['id']
    body = asyncio.run(_client(db, handler).alias_prices(slug))
    assert body == scoped                      # "response" unwrapped
    assert db.goat_api_credits_last_24h() == 1.0


def test_client_uses_the_configured_edge():
    db = Database(":memory:")
    c = PacketClient("pk", db, GoatConfig(base_url="https://va.edge.api.pckt.sh"))
    assert str(c._http.base_url) == "https://va.edge.api.pckt.sh"


def test_fx_costs_half_a_credit():
    db = Database(":memory:")
    c = _client(db, lambda r: httpx.Response(200, json=FX_EURUSD))
    asyncio.run(c.fx_rate("USD", "EUR"))
    assert db.goat_api_credits_last_24h() == 0.5


def test_client_refuses_before_calling_when_over_budget():
    db = Database(":memory:")
    calls = []
    c = _client(db, lambda r: calls.append(r) or httpx.Response(200, json={}),
                budget=0.5)
    with pytest.raises(PacketBudgetExhausted):
        asyncio.run(c.alias_prices("slug"))          # costs 1 > 0.5
    assert calls == []


def test_out_of_credits_is_not_retried():
    db = Database(":memory:")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(426, json={"message": "Out of credits"})

    with pytest.raises(PacketBudgetExhausted):
        asyncio.run(_client(db, handler).alias_prices("slug"))
    assert len(calls) == 1


def test_retried_failure_is_refunded_and_only_the_success_billed(monkeypatch):
    db = Database(":memory:")
    replies = iter([httpx.Response(503, json={}), httpx.Response(200, json={})])

    async def no_sleep(_):
        pass
    monkeypatch.setattr("arb.goat.client.asyncio.sleep", no_sleep)
    asyncio.run(_client(db, lambda r: next(replies)).get("/v1/test"))
    assert db.goat_api_credits_last_24h() == 1.0


def test_budget_reservation_is_atomic_across_connections(tmp_path):
    # the A7 rule for StockX, applied to Packet: separate processes share one
    # budget, so a check-then-record race must not let both through
    path = tmp_path / "state.db"
    a, b = Database(path), Database(path)
    assert a.reserve_goat_api_request(1.0, 2.0) is not None
    assert b.reserve_goat_api_request(1.0, 2.0) is not None
    assert a.reserve_goat_api_request(1.0, 2.0) is None
    assert b.reserve_goat_api_request(0.5, 2.0) is None
    a.close(), b.close()


def test_bad_key_means_unavailable_and_is_not_billed():
    db = Database(":memory:")
    c = _client(db, lambda r: httpx.Response(401, json={"message": "invalid key"}))
    with pytest.raises(PacketUnavailable):
        asyncio.run(c.alias_prices("slug"))
    assert db.goat_api_credits_last_24h() == 0
