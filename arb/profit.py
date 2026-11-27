"""Net payout / profit math. Config-driven; VAT is isolated in vat_wedge()."""
from __future__ import annotations

import math
from typing import Optional

from .config import AliasConfig, ProfitConfig, VatConfig
from .models import MarketData, ProfitBreakdown


def vat_wedge(sale_price: float, retail_price: float, vat: VatConfig) -> float:
    """Net VAT cost of one flip, as an amount subtracted from the payout.
    Negative means a net reclaim. Returns 0.0 while vat.enabled is false.

    This is the ONLY place VAT math lives. Enabling it later (once the KMKR
    registration is confirmed) must not require touching anything else.
    """
    if not vat.enabled:
        return 0.0
    wedge = 0.0
    r = vat.rate
    if vat.output_vat_on_sale:
        # VAT owed to the state out of the gross sale price (price is VAT-inclusive)
        wedge += sale_price * r / (1 + r)
    if vat.input_vat_reclaimable:
        # VAT embedded in the retail purchase price, reclaimable as input VAT
        wedge -= retail_price * r / (1 + r)
    return wedge


def breakdown(scenario: str, sale_price: float, retail_price: float,
              profit_cfg: ProfitConfig, vat_cfg: VatConfig) -> ProfitBreakdown:
    # StockX enforces a minimum seller fee (EUR 5.00 in the EU), which bites on
    # anything selling below roughly EUR 56 at the Level 1 rate.
    tx = max(sale_price * profit_cfg.transaction_fee_pct,
             profit_cfg.min_transaction_fee_eur)
    proc = sale_price * profit_cfg.processing_fee_pct
    ship = profit_cfg.shipping_to_stockx_eur
    vat = vat_wedge(sale_price, retail_price, vat_cfg)
    payout = sale_price - tx - proc - ship - vat
    profit = payout - retail_price
    capital = retail_price + ship          # cash tied up per cycle
    return ProfitBreakdown(
        scenario=scenario, sale_price=sale_price, transaction_fee=tx,
        processing_fee=proc, shipping=ship, vat_wedge=vat, payout=payout,
        profit=profit,
        margin_pct=profit / retail_price if retail_price else 0.0,
        roic=profit / capital if capital else 0.0,
    )


def scenarios(retail_price: float, market: MarketData, profit_cfg: ProfitConfig,
              vat_cfg: VatConfig) -> tuple[Optional[ProfitBreakdown], Optional[ProfitBreakdown]]:
    """(sell_now, list_ask) — each None when the market side it needs is absent."""
    sell_now = None
    if market.highest_bid is not None and math.isfinite(market.highest_bid) and market.highest_bid > 0:
        sell_now = breakdown("sell_now", market.highest_bid, retail_price,
                             profit_cfg, vat_cfg)
    list_ask = None
    if market.lowest_ask is not None and math.isfinite(market.lowest_ask) and market.lowest_ask > 0:
        ask_price = max(market.lowest_ask - profit_cfg.undercut_eur, 0.0)
        list_ask = breakdown("list_ask", ask_price, retail_price, profit_cfg, vat_cfg)
    return sell_now, list_ask


def alias_fee_eur(alias: AliasConfig, usd_to_eur: Optional[float] = None) -> float:
    """Convert the regional USD fee with the SAME net rate as the offer."""
    if alias.seller_fee_eur is not None:
        return alias.seller_fee_eur
    if alias.seller_fee_usd == 0:
        return 0.0
    if usd_to_eur is None or not math.isfinite(usd_to_eur) or usd_to_eur <= 0:
        raise ValueError("USD->EUR rate required for the Alias seller fee")
    return alias.seller_fee_usd * usd_to_eur


def alias_payout(sale_price: float, alias: "AliasConfig",
                 usd_to_eur: Optional[float] = None) -> float:
    """What Alias (GOAT) would pay you for a sale at this price."""
    return (sale_price * (1 - alias.commission_pct - alias.cashout_pct)
            - alias_fee_eur(alias, usd_to_eur) - alias.shipping_eur)


def alias_breakdown(sale_price: float, retail_price: float,
                    alias: "AliasConfig", vat_cfg: VatConfig,
                    usd_to_eur: Optional[float] = None) -> ProfitBreakdown:
    """Selling into a live GOAT offer through Alias, itemised like breakdown().

    Same payout as alias_payout() (plus the VAT wedge, a no-op while VAT is
    disabled): commission and the flat seller fee land in transaction_fee,
    the cash-out fee in processing_fee."""
    tx = sale_price * alias.commission_pct + alias_fee_eur(alias, usd_to_eur)
    proc = sale_price * alias.cashout_pct
    ship = alias.shipping_eur
    vat = vat_wedge(sale_price, retail_price, vat_cfg)
    payout = sale_price - tx - proc - ship - vat
    profit = payout - retail_price
    capital = retail_price + ship
    return ProfitBreakdown(
        scenario="goat_sell_now", sale_price=sale_price, transaction_fee=tx,
        processing_fee=proc, shipping=ship, vat_wedge=vat, payout=payout,
        profit=profit,
        margin_pct=profit / retail_price if retail_price else 0.0,
        roic=profit / capital if capital else 0.0,
    )


def alias_breakeven_price(target_payout: float, alias: "AliasConfig",
                          usd_to_eur: Optional[float] = None) -> Optional[float]:
    """The Alias sale price needed to match a given payout (normally the
    StockX one). Lets an alert say 'Alias must pay >= X to be worth it',
    which is checkable by hand in the app in seconds — the best we can do
    without an Alias API."""
    keep = 1 - alias.commission_pct - alias.cashout_pct
    if keep <= 0:
        return None
    try:
        fee = alias_fee_eur(alias, usd_to_eur)
    except ValueError:
        return None
    return (target_payout + fee + alias.shipping_eur) / keep


def goat_breakdown(quote, retail_price: float, alias: AliasConfig,
                   vat: VatConfig) -> Optional[ProfitBreakdown]:
    """Only fresh, validated Alias EU Sell Now bids can qualify a purchase."""
    if not quote.matches_market or not quote.execution_verified:
        return None
    return goat_estimate(quote, retail_price, alias, vat)


def goat_estimate(quote, retail_price: float, alias: AliasConfig,
                  vat: VatConfig) -> Optional[ProfitBreakdown]:
    """Hypothetical arithmetic for diagnostics only; never an alert qualifier."""
    if quote.currency != "EUR" or not quote.highest_offer or not math.isfinite(quote.highest_offer):
        return None
    rate = quote.usd_to_eur
    if rate is None and quote.offer_usd and quote.offer_usd > 0:
        rate = quote.highest_offer / quote.offer_usd
    try:
        return alias_breakdown(quote.highest_offer, retail_price, alias, vat, rate)
    except ValueError:
        return None


def est_days_to_clear(market: MarketData) -> Optional[float]:
    """Rough queue/velocity estimate for the list_ask scenario. None if the
    provider gives no sales velocity (the official StockX API does not)."""
    if not market.sales_72h:
        return None
    per_day = market.sales_72h / 3.0
    queue = market.num_asks if market.num_asks is not None else 1
    return round(max(queue, 1) / per_day, 1)


def opportunity_score(gated_profit: float, sell_now_viable: bool,
                      market: MarketData, other_bid: bool = False) -> float:
    """Rank: profit weighted by liquidity. A live bid you can sell straight into
    doubles the score — the whole point is not losing the sale window.

    Callers must pass the GATED profit — the same figure the min-profit filter
    judges (under require_live_bid, the sell-now/bid profit). Ranking on
    best_profit let the untakeable list-ask number dominate (all early scores
    were exactly 2 x list_ask.profit), so the size-unverified collapse picked
    the size with the juiciest ask instead of the best live bid (audit 0.2).

    other_bid: a live bid exists on another venue (a GOAT offer), so a
    missing StockX bid is not evidence of missing demand."""
    factor = 2.0 if sell_now_viable else 1.0
    if market.sales_72h:
        factor *= 1.0 + min(market.sales_72h, 10) / 10.0
    if market.highest_bid is None and not other_bid:
        factor *= 0.5      # no bid at all: weakest evidence of demand
    return round(gated_profit * factor, 2)
