"""Fresh, independent sell-now checks for reports and owned positions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .models import ProfitBreakdown, StockXProduct, StockXVariant
from .profit import goat_breakdown, scenarios


async def check_goat_only(product, size, paid, cfg, goat) -> "SellNowCheck":
    from .goat.market import quote_for_retail_size
    result = SellNowCheck()
    result.goat_status = 'unavailable'
    if goat is None or not cfg.goat.enabled or not cfg.alias.enabled or not goat.active:
        return result
    from types import SimpleNamespace
    context = SimpleNamespace(style_code=product.sku, sizes=[size.model_copy(update={'in_stock': True})])
    product = await goat.prepare_product(product, context)
    if product is None:
        return result
    quotes, live = await goat.quotes(product, 0)
    if not live or quotes is None:
        return result
    q = quote_for_retail_size(size, quotes, product)
    result.goat = goat_breakdown(q, paid, cfg.alias, cfg.vat) if q else None
    result.goat_status = 'available' if result.goat else 'no_offer'
    return result


@dataclass
class SellNowCheck:
    stockx: Optional[ProfitBreakdown] = None
    goat: Optional[ProfitBreakdown] = None
    stockx_status: str = "unavailable"
    goat_status: str = "disabled"

    @property
    def best(self):
        choices = [(name, result) for name, result in
                   (("StockX", self.stockx), ("GOAT", self.goat)) if result is not None]
        return max(choices, key=lambda row: row[1].profit) if choices else None

    def state(self) -> dict:
        return {name: {"status": getattr(self, name + "_status"),
                       "price": result.sale_price if result else None,
                       "profit": result.profit if result else None,
                       "payout": result.payout if result else None}
                for name, result in (("stockx", self.stockx), ("goat", self.goat))}

    def describe(self) -> str:
        lines = []
        for name, result, status in (("StockX", self.stockx, self.stockx_status),
                                     ("GOAT", self.goat, self.goat_status)):
            if result:
                lines.append(f"{name}: offer €{result.sale_price:.2f} → payout "
                             f"€{result.payout:.2f} → profit €{result.profit:+.2f}")
            else:
                label = {"disabled": "not configured / disabled", "unavailable":
                         "could not be checked", "no_offer": "no matching live offer",
                         "unverified": "provider data only; no account-confirmed Sell Now offer"}[status]
                if name == 'GOAT' and status == 'no_offer':
                    label = 'no matching Alias EU Sell Now bid'
                lines.append(f"{name}: {label}")
        if self.best:
            name, result = self.best
            lines.append(f"Best checked venue: {name} (€{result.profit:+.2f})")
        elif self.stockx_status == self.goat_status == "no_offer":
            lines.append("No confirmed sell-now offer found.")
        if "unavailable" in (self.stockx_status, self.goat_status):
            lines.append("A failed check does not mean its offer has disappeared.")
        return "\n".join(lines)


async def check_sell_now(sx: StockXProduct, variant: StockXVariant, paid: float,
                         cfg, provider, goat=None, markets=None,
                         apply_liquidity: bool = False) -> SellNowCheck:
    """Never reuse the alert's GOAT quote. One venue failing cannot hide the other."""
    from .scanner import _goat_offers, _liquidity_ok
    result = SellNowCheck()
    data = {}
    try:
        if isinstance(markets, Exception):
            raise markets
        data = markets if markets is not None else await provider.get_market_data(sx.product_id)
        md = data.get(variant.variant_id)
        if md is not None and md.currency == "EUR":
            result.stockx, _ = scenarios(paid, md, cfg.profit, cfg.vat)
            result.stockx_status = "available" if result.stockx else "no_offer"
            if apply_liquidity and not _liquidity_ok(md, cfg):
                result.stockx = None
                result.stockx_status = "unavailable"
    except Exception:
        # Preserve UNKNOWN, rather than manufacturing a disappeared bid.
        pass
    if goat is not None and cfg.goat.enabled and cfg.alias.enabled:
        result.goat_status = "unavailable"
        if not goat.active:
            return result
        gp, quotes, live = await _goat_offers(goat, sx, [variant], data,
                                            [sx.style_id] if sx.style_id else [], -1, cfg)
        if goat.last_error or not goat.active:
            return result
        if gp is None:
            result.goat_status = "no_offer"  # exact catalog lookup found no counterpart
        elif live:
            quote = quotes.get(variant.variant_id)
            if quote is not None and not quote.execution_verified:
                result.goat_status = "unverified"
                return result
            result.goat = goat_breakdown(quote, paid, cfg.alias, cfg.vat) if quote else None
            result.goat_status = "available" if result.goat else "no_offer"
    return result


def watch_changed(previous: dict, current: dict, move: float) -> bool:
    for name in ("stockx", "goat"):
        old, new = previous.get(name, {}), current[name]
        if old.get("status") != new["status"]:
            return True
        before, after = old.get("profit"), new["profit"]
        if before is not None and after is not None:
            if abs(after - before) >= move or (before >= 0) != (after >= 0):
                return True
    def best(state):
        choices = [(key, row["profit"]) for key, row in state.items()
                   if row.get("profit") is not None]
        return max(choices, key=lambda row: row[1])[0] if choices else None
    return best(previous) != best(current)
