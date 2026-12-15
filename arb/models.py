"""Core data models. Everything downstream of the scrapers speaks these types."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RetailSize(BaseModel):
    """One size row on a retailer product page."""

    label: str                      # exactly as the retailer shows it, e.g. "42.5"
    system: str = "EU"              # EU / US / UK / letter (apparel)
    us_size: Optional[str] = None   # US size when derivable WITHOUT guessing
                                    # (e.g. Ballzy encodes it in the variant SKU)
    ean: Optional[str] = None       # GTIN/EAN when the retailer exposes it —
                                    # enables exact StockX variant match by barcode
    in_stock: Optional[bool] = True # True/False = retailer-verified; None =
                                    # UNKNOWN (retailer hides per-size stock,
                                    # e.g. Sportland). Never fabricate True.
    price: Optional[float] = None   # this size's own offer, when supplied
    currency: Optional[str] = None


class Product(BaseModel):
    """Normalized retail product record produced by a RetailerScraper."""

    retailer: str
    country_code: Literal['EE', 'LV', 'LT', 'FI'] = 'EE'
    name: str
    brand: Optional[str] = None
    style_code: Optional[str] = None    # normalized manufacturer code, e.g. HQ2010-005
    # The retailer's OWN product id, when it differs from the manufacturer code
    # and is needed to look the product up again (weekend.ee prefixes its SKUs:
    # 'NIDM0113-100' for style code 'DM0113-100'). Used by enrich().
    retailer_sku: Optional[str] = None
    # What kind of thing this is: "sneakers", "apparel", "collectibles",
    # "electronics". Set by the scraper, shown on sizeless alerts so the human
    # knows what condition StockX will authenticate against (sealed box vs shoe).
    category: Optional[str] = None
    # Product-level barcode, for SIZELESS items where there is no RetailSize row
    # to carry one. Used to cross-check the code match: a GTIN that names a
    # different StockX product means the match is wrong, and a wrong barcode
    # resolves to a plausible OTHER real product rather than to nothing.
    ean: Optional[str] = None
    colorway: Optional[str] = None
    url: str
    price: float                        # current buy-now price
    currency: str = "EUR"
    sizes: list[RetailSize] = Field(default_factory=list)
    in_stock: bool = True
    pickup_available: Optional[bool] = None
    price_verified: bool = False        # True once the product page (not just the
                                        # category grid) confirmed price/stock
    size_stock_unverified: bool = False # retailer exposes size labels but not
                                        # per-size stock (e.g. Sportland): alert
                                        # at product level, clearly labeled
    stock_note: Optional[str] = None    # freeform availability note for alerts
    # Largest single-location count per size when the retailer reports it.
    # Never inferred from in_stock or aggregated over potentially shared stock.
    units_by_size: dict[str, int] = Field(default_factory=dict)
    buy_note: Optional[str] = None      # e.g. "via LT reshipper" — shown on alerts
    extra_cost_eur: float = 0.0         # reshipping/forwarding cost per unit
    discount_pct: float = 0.0           # your standing discount at this shop
    sale_discount_pct: float = 0.0      # extra % off, SALE ITEMS ONLY
    on_sale: bool = False               # is this item actually marked down?
    list_price: Optional[float] = None  # pre-markdown price, when known

    @property
    def landed_cost(self) -> float:
        """What this actually costs you delivered.

        Listed price, less any standing discount you get at this shop, less any
        extra checkout discount that applies ONLY to marked-down items, plus
        any forwarding cost. Single source of truth — every profit calculation
        goes through here, so a promo can never be applied to full-price stock.
        """
        price = self.price * (1 - self.discount_pct)
        if self.on_sale and self.sale_discount_pct:
            price *= (1 - self.sale_discount_pct)
        return price + self.extra_cost_eur
    scraped_at: datetime = Field(default_factory=utcnow)

    def for_size(self, size: RetailSize) -> "Product":
        """Use this size's offer without losing discounts or delivery costs."""
        return self.model_copy(update={
            "price": size.price if size.price is not None else self.price,
            "currency": size.currency or self.currency,
        })


class StockXProduct(BaseModel):
    product_id: str
    style_id: Optional[str] = None
    title: Optional[str] = None
    brand: Optional[str] = None
    url_key: Optional[str] = None
    gender: Optional[str] = None
    retail_price: Optional[float] = None
    product_type: Optional[str] = None

    @property
    def url(self) -> str:
        return f"https://stockx.com/{self.url_key}" if self.url_key else \
            f"https://stockx.com/search?s={self.style_id or self.product_id}"


class StockXVariant(BaseModel):
    product_id: str
    variant_id: str
    size: Optional[str] = None          # variantValue, usually the US size
    size_system: str = "US"
    conversions: dict[str, str] = Field(default_factory=dict)  # e.g. {"eu": "42.5"}


class MarketData(BaseModel):
    """Market snapshot for one variant. Every field the official API can't
    provide stays None — consumers must treat None as 'unknown', never 0."""

    variant_id: str
    currency: str = "EUR"
    lowest_ask: Optional[float] = None
    highest_bid: Optional[float] = None
    num_asks: Optional[int] = None
    num_bids: Optional[int] = None
    sales_72h: Optional[int] = None
    sales_30d: Optional[int] = None
    last_sale: Optional[float] = None
    fetched_at: datetime = Field(default_factory=utcnow)


class GoatProduct(BaseModel):
    """A GOAT product template (Alias shares GOAT's templates and slugs)."""

    product_id: str                     # GOAT template id, e.g. "1722782"
    slug: Optional[str] = None
    sku: Optional[str] = None           # GOAT writes codes with a space: "CT8012 104"
    name: Optional[str] = None
    # Alias's `single_gender`: its plain size labels are US sizes in THIS
    # gender's system ("9" on a women's product is women's 9 = men's 7.5)
    gender: Optional[str] = None

    category: Optional[str] = None
    # Provider-declared size ID -> display label. Never an inferred size table.
    size_map: dict[str, str] = Field(default_factory=dict)

    @property
    def url(self) -> str:
        if self.category in {'bags', 'accessories'}:
            from urllib.parse import quote
            return 'https://www.goat.com/search?query=' + quote(self.sku or self.slug or self.product_id)
        section = 'apparel' if self.category in {'clothing', 'apparel'} else 'sneakers'
        return (f"https://www.goat.com/{section}/{self.slug}" if self.slug
                else f"https://www.goat.com/search?query={self.sku or self.product_id}")


class GoatSizeQuote(BaseModel):
    """A validated Alias EU Sell Now bid, or legacy indicative market data."""

    size: str                           # as GOAT labels it, normally US
    highest_offer: Optional[float] = None   # EUR, after FX and its spread
    offer_usd: Optional[float] = None       # what the provider reports
    usd_to_eur: Optional[float] = None      # net rate, INCLUDING the FX spread
    currency: str = "EUR"
    fetched_at: datetime = Field(default_factory=utcnow)
    source: Literal["packet_alias_prices", "legacy_unknown", "packet_alias_eu_sell_now_v1"] = "legacy_unknown"
    # Only the validated seller-region-2 contract can establish EE eligibility.
    # A USD price or the location of an API edge cannot establish it.
    country_code: Optional[str] = None
    offer_currency: str = "USD"
    product_slug: Optional[str] = None
    alias_region_id: Optional[str] = None
    product_condition: Optional[str] = None
    packaging_condition: Optional[str] = None
    price_field: Optional[str] = None
    response_date: Optional[datetime] = None

    @property
    def matches_market(self) -> bool:
        return self.country_code == "EE" and self.offer_currency == "USD"

    @property
    def validated_sell_now_source(self) -> bool:
        """Legacy prices and serialized flags cannot acquire the new contract."""
        values = (self.offer_usd, self.highest_offer, self.usd_to_eur)
        return (self.source == "packet_alias_eu_sell_now_v1" and self.matches_market
                and self.alias_region_id == "2" and bool(self.product_slug)
                and self.product_condition == "PRODUCT_CONDITION_NEW"
                and self.packaging_condition == "PACKAGING_CONDITION_GOOD_CONDITION"
                and self.price_field == "highest_offer_cents" and self.currency == "EUR"
                and all(v is not None and math.isfinite(v) and v > 0 for v in values)
                and .2 < self.usd_to_eur < 5
                and abs(self.highest_offer - round(self.offer_usd * self.usd_to_eur, 2)) <= .005)

    @property
    def execution_verified(self) -> bool:
        """Fresh provider Sell Now eligibility; not a reservation or completed sale."""
        if not self.validated_sell_now_source or self.response_date is None:
            return False
        now = utcnow()
        try:
            return all(-timedelta(seconds=60) <= now - at <= timedelta(minutes=5)
                       for at in (self.fetched_at, self.response_date))
        except TypeError:  # naive/malformed historical timestamps stay ineligible
            return False


class ProfitBreakdown(BaseModel):
    scenario: Literal["sell_now", "list_ask", "goat_sell_now"]
    sale_price: float
    transaction_fee: float
    processing_fee: float
    shipping: float
    vat_wedge: float
    payout: float
    profit: float
    margin_pct: float                   # profit / retail_price
    roic: float                         # profit / total capital tied up per cycle


class GoatQuote(BaseModel):
    """GOAT's side of an opportunity: the offer for the same size, and what
    selling into it on Alias would net."""

    product: GoatProduct
    quote: GoatSizeQuote
    sell_now: Optional[ProfitBreakdown] = None   # None when there is no offer

    @model_validator(mode="after")
    def discard_unconfirmed_sale(self):
        # Also neutralise historical opportunities loaded from SQLite. Their
        # pre-fix calculated profit is evidence, not a confirmed sell-now exit.
        if (not self.quote.matches_market or not self.quote.execution_verified
                or self.quote.product_slug != self.product.slug):
            self.sell_now = None
        return self


class Opportunity(BaseModel):
    retail: Product
    # Both None for a SIZELESS product — Lego, cards, electronics and watches
    # return exactly one StockX variant with no size value at all. There is no
    # size to match, so claiming one would be inventing information.
    size_label: Optional[str] = None     # retailer size label this signal is for
    # Which sizing system size_label is written in — the RETAILER's, not
    # StockX's. teamsport and SNS publish US labels, Ballzy/Sportland EU ones.
    # Alerts used to print every label as "EU ..." (so a US 10 read "EU 10",
    # a size that does not exist). Default EU keeps old stored payloads valid.
    size_system: str = "EU"
    us_size: Optional[str] = None
    stockx: Optional[StockXProduct] = None
    variant: Optional[StockXVariant] = None
    market: Optional[MarketData] = None
    sell_now: Optional[ProfitBreakdown] = None   # None when there is no live bid
    list_ask: Optional[ProfitBreakdown] = None   # None when there is no live ask
    goat: Optional[GoatQuote] = None    # None when GOAT was not consulted or
                                        # carries no exact match for this size
    est_days_to_clear: Optional[float] = None
    match_confidence: float
    size_match_method: str = "size chart"   # "barcode" when a GTIN pinned it
    prefer_note: Optional[str] = None       # "buy from the sibling store instead"
    score: float = 0.0
    key_override: Optional[str] = None  # e.g. product-level dedup for
                                        # size-stock-unverified retailers

    @model_validator(mode='after')
    def consistent_venue_identity(self):
        if self.stockx is None:
            if (self.variant is not None or self.market is not None
                    or self.sell_now is not None or self.list_ask is not None
                    or self.goat is None or self.size_label is None):
                raise ValueError('GOAT-only opportunities require a GOAT identity and no StockX data')
        elif self.variant is None or self.market is None:
            raise ValueError('StockX identity requires its variant and market data')
        return self

    @property
    def key(self) -> str:
        """Dedup identity: same item, same size, same shop. A sizeless product
        keys on the variant alone — it has exactly one, so that is already
        unique, and interpolating None would make the key read "...|None"."""
        if self.key_override:
            return self.key_override
        if self.variant is None:
            return f"{self.retail.retailer}|goat:{self.goat.product.product_id}|{self.goat.quote.size}"
        base = f"{self.retail.retailer}|{self.variant.variant_id}"
        return f"{base}|{self.size_label}" if self.size_label else base

    @property
    def sizeless(self) -> bool:
        return self.size_label is None

    @property
    def title(self) -> str:
        return ((self.stockx.title if self.stockx else None)
                or (self.goat.product.name if self.goat else None) or self.retail.name)

    @property
    def landed_cost(self) -> float:
        """What the shoe actually costs you delivered, before StockX fees."""
        return self.retail.landed_cost

    @property
    def best_profit(self) -> float:
        candidates = [b.profit for b in (self.sell_now, self.list_ask,
                                         self.goat_sell_now) if b]
        return max(candidates) if candidates else 0.0

    @property
    def goat_sell_now(self) -> Optional[ProfitBreakdown]:
        return (self.goat.sell_now if self.goat and self.goat.quote.matches_market
                and self.goat.quote.execution_verified
                and self.goat.quote.product_slug == self.goat.product.slug
                else None)

    @property
    def goat_is_better(self) -> bool:
        """GOAT's sell-now beats StockX's (or StockX has no bid at all)."""
        g = self.goat_sell_now
        return g is not None and (self.sell_now is None
                                  or g.profit > self.sell_now.profit)
