"""Estonia/USD is a policy; unknown provider geography must stay unknown."""
import pytest
from pydantic import ValidationError

from arb.config import GoatConfig, load_config
from arb.goat.market import parse_alias_prices
from arb.models import GoatSizeQuote


@pytest.mark.parametrize("field,value", [("country_code", "US"), ("country_code", ""),
                                        ("country_code", None), ("offer_currency", "EUR")])
def test_foreign_or_unknown_market_cannot_be_configured(field, value):
    with pytest.raises(ValidationError):
        GoatConfig(**{field: value})


def test_checked_in_config_requires_estonia_and_usd_and_enables_validated_alias_bids():
    cfg = load_config()
    assert cfg.goat.country_code == "EE"
    assert cfg.goat.offer_currency == "USD"
    assert cfg.goat.enabled


def test_packet_price_does_not_inherit_requested_region():
    [quote] = parse_alias_prices({"country_code": "EE", "availability": [{
        "variant": {"size": 12}, "highest_offer_cents": "67500",
        "country_code": "EE"}]}, .9, .02)
    assert quote.country_code is None
    assert not quote.matches_market and not quote.execution_verified


@pytest.mark.parametrize("country,currency,expected", [
    ("EE", "USD", True), ("US", "USD", False), (None, "USD", False),
    ("", "USD", False), ("EE", "EUR", False)])
def test_geography_and_currency_are_separate_from_offer_proof(country, currency, expected):
    quote = GoatSizeQuote(size="12", country_code=country, offer_currency=currency,
                          offer_usd=650, highest_offer=580)
    assert quote.matches_market is expected
    # Merely supplying market labels cannot make a legacy/provider offer live.
    assert not quote.execution_verified
