"""Regression coverage for EU Alias responses with an unsized, bidless row."""
import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from arb.db import Database
from arb.goat.client import AliasPrices, PacketResponseError, validate_alias_prices
from arb.goat.market import parse_alias_sell_now
from arb.goat.operations import usage_summary
from test_packet_contract import SLUG, VALID
from test_packet_unknown_cooldown import make_client


def make_book():
    variant = dict(VALID["availability"][0]["variant"])
    del variant["size"]
    rows = [{"variant": variant}]
    for n in range(1, 41):
        rows.append({"variant": dict(variant, size=n / 2)})
    rows[17]["highest_offer_cents"] = "7400"
    return {"availability": rows}


@pytest.mark.parametrize("wrapped", [False, True])
def test_placeholder_keeps_all_exact_sizes_and_only_real_offers(wrapped):
    book = make_book()
    original = copy.deepcopy(book)
    body = {"response": book} if wrapped else book
    rows = validate_alias_prices(body, SLUG)["availability"]
    assert rows == original["availability"][1:] and book == original
    now = datetime.now(timezone.utc)
    [q] = parse_alias_sell_now(AliasPrices(book, SLUG, now, now), .9, 0)
    assert (q.size, q.offer_usd, q.execution_verified) == ("8.5", 74, True)


@pytest.mark.parametrize("problem", ["only", "wrong_region", "wrong_product", "wrong_condition",
                                    "unsized_bid", "null_size", "duplicate", "bad_bid"])
def test_placeholder_never_weakens_market_or_size_checks(problem):
    body = make_book()
    rows = body["availability"]
    if problem == "only":
        del rows[1:]
    elif problem == "wrong_region":
        rows[0]["variant"]["region_id"] = "1"
    elif problem == "wrong_product":
        rows[0]["variant"]["id"] = "wrong"
    elif problem == "wrong_condition":
        rows[0]["variant"]["product_condition"] = "PRODUCT_CONDITION_USED"
    elif problem == "unsized_bid":
        rows[0]["highest_offer_cents"] = "50000"
    elif problem == "null_size":
        rows[0]["variant"]["size"] = None
    elif problem == "duplicate":
        rows.append(rows[17])
    else:
        rows[17]["highest_offer_cents"] = "broken"
    with pytest.raises(PacketResponseError):
        validate_alias_prices(body, SLUG)


def test_legacy_recheck_is_once_per_market_and_preserves_empty_body_delay():
    async def run():
        db, calls = Database(":memory:"), []
        client = await make_client(db, calls, make_book())
        try:
            future = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
            for slug, reason in [(SLUG, "invalid_market"), ("blank", "missing_availability"),
                                 ("mismatch", "invalid_market")]:
                db.kv_set(client._unknown_price_key(slug), json.dumps(dict(reason=reason, retry_at=future)))
            assert len((await client.alias_prices(SLUG))["availability"]) == 40
            assert not db.kv_get(client._unknown_price_key(SLUG))
            for slug in ("blank", "mismatch", "mismatch"):
                with pytest.raises(PacketResponseError):
                    await client.alias_prices(slug)
            assert calls == [SLUG, "mismatch"]
        finally:
            await client.close()
            db.close()
    asyncio.run(run())


def test_packet_billing_separates_empty_body_from_no_bid_and_malformed_rows():
    async def run():
        db, calls = Database(":memory:"), []
        body = {}
        client = await make_client(db, calls, body)
        try:
            for slug, data in [("blank", {}), ("missing", {"other": 1}),
                               ("empty", {"availability": []}), ("wrong", make_book())]:
                body.clear()
                body.update(data)
                with pytest.raises(PacketResponseError):
                    await client.alias_prices(slug)
            body.clear()
            body.update(make_book())
            del body["availability"][17]["highest_offer_cents"]
            raw = await client.alias_prices(SLUG)
            assert len(raw["availability"]) == 40
            assert parse_alias_sell_now(raw, .9, 0) == []
            report = usage_summary(db.conn)
            assert report["credits_24h"] == 5 and report["unusable_credits"] == 4
            assert report["by_worker"][0]["products"] == 1
            assert report["by_endpoint_and_purpose"][0]["successful"] == 1
            assert {r["outcome"] for r in report["price_responses"]} == {
                "empty_body", "missing_availability", "empty_availability", "scope_mismatch", "validated"}
        finally:
            await client.close()
            db.close()
    asyncio.run(run())
