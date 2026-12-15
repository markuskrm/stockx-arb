"""Shared retail confirmation rules for scans, watch refreshes and reports."""
import math

from .config import AppConfig
from .matching import normalize_style_code
from .models import Product
from .product_codes import code_for


def apply_policy(product: Product, cfg: AppConfig) -> Product:
    """Apply current policy; historical alert discounts are not current facts."""
    rcfg = cfg.retailers.get(product.retailer)
    from .regions import country_for
    product.country_code = country_for(product.retailer)
    product.discount_pct = rcfg.discount_pct if rcfg else 0.0
    product.sale_discount_pct = rcfg.sale_discount_pct if rcfg else 0.0
    product.extra_cost_eur = rcfg.extra_cost_eur if rcfg else 0.0
    product.buy_note = (rcfg.buy_note or None) if rcfg else None
    return product


def same_identity(original: Product, confirmed: Product) -> bool:
    if original.country_code != confirmed.country_code:
        return False
    if original.retailer != confirmed.retailer:
        return False
    if original.ean and confirmed.ean and original.ean != confirmed.ean:
        return False
    if original.style_code and confirmed.style_code:
        same_raw = normalize_style_code(original.style_code) == normalize_style_code(confirmed.style_code)
        if not same_raw and (not original.retailer_sku or original.retailer_sku != confirmed.retailer_sku):
            return False
        if normalize_style_code(code_for(original)) != normalize_style_code(code_for(confirmed)):
            return False
    return True


def valid_price(product: Product, cfg: AppConfig, msrp: float | None = None) -> bool:
    if (product.currency != "EUR" or not math.isfinite(product.price)
            or product.price <= 0
            or (cfg.filters.max_retail_price_eur is not None
                and product.price > cfg.filters.max_retail_price_eur)
            or not math.isfinite(product.landed_cost) or product.landed_cost <= 0):
        return False
    floor = cfg.filters.min_price_vs_stockx_retail_pct
    return not (floor and msrp and product.landed_cost < floor * msrp)
