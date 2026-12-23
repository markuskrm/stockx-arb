"""Settings: secrets from .env (pydantic-settings), tunables from config.yaml."""
from __future__ import annotations

from pathlib import Path
import os

import yaml
from typing import Literal, Optional

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """Local by default; Railway mounts durable state at ARB_DATA_DIR."""
    return Path(os.environ.get("ARB_DATA_DIR", str(PROJECT_ROOT)))


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ARB_ENV_FILE", PROJECT_ROOT / ".env"), env_file_encoding="utf-8", extra="ignore"
    )

    stockx_api_key: str = ""
    stockx_client_id: str = ""
    stockx_client_secret: str = ""
    stockx_refresh_token: str = ""
    discord_webhook_url: str = ""
    discord_ghost_webhook_url: str = Field(default="", repr=False)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    packet_api_key: str = Field(default="", repr=False, exclude=True)

    def model_post_init(self, __context):
        if os.environ.get("ARB_PACKET_AUTHORITY") or os.environ.get("RAILWAY_SERVICE_ID"):
            # Even an explicit file or constructor override cannot reactivate
            # a retired key on the production scanner.
            from .packet_credentials import service_key
            self.packet_api_key = service_key()

    @property
    def packet_configured(self) -> bool:
        return bool(self.packet_api_key) and not self.packet_api_key.startswith("PASTE_")

    @property
    def stockx_configured(self) -> bool:
        values = (self.stockx_api_key, self.stockx_client_id,
                  self.stockx_client_secret, self.stockx_refresh_token)
        return all(v and not v.startswith("PASTE_") for v in values)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def discord_configured(self) -> bool:
        return self.discord_webhook_url.startswith("https://discord.com/api/webhooks/")

    def ghost_destination(self):
        """Only a separate Discord webhook may receive pickup and planning alerts."""
        import re
        url = self.discord_ghost_webhook_url.strip()
        pattern = r"https://discord\.com/api/webhooks/(\d+)/[A-Za-z0-9._-]+"
        match = re.fullmatch(pattern, url)
        main = re.match(pattern, self.discord_webhook_url.strip())
        if not match or (main and match[1] == main[1]):
            return None
        return self.model_copy(update={"discord_webhook_url": url})


class ProfitConfig(BaseModel):
    transaction_fee_pct: float = 0.09
    processing_fee_pct: float = 0.03
    min_transaction_fee_eur: float = 5.00
    shipping_to_stockx_eur: float = 7.00
    undercut_eur: float = 0.00


class AliasConfig(BaseModel):
    """Alias (GOAT's seller app) as a second sale venue.

    Fees for the Alias EU Sell Now bid (see GoatConfig). Estonia seller fee,
    commission and cashout verified 2026-11-20 against alias.org/fees.
    """

    enabled: bool = True
    commission_pct: float = 0.095   # seller rating >= 90 (everyone starts at 90)
    cashout_pct: float = 0.029      # ACH / PayPal withdrawal
    seller_fee_usd: float = Field(default=12.0, ge=0)  # Estonia, prepaid label
    seller_fee_eur: Optional[float] = Field(default=None, ge=0)  # explicit legacy override
    shipping_eur: float = Field(default=0.0, ge=0)  # extra costs only; label included


class GoatConfig(BaseModel):
    """Live GOAT offers (= bids you can sell into on Alias) via Packet (pckt.sh).

    Only active when PACKET_API_KEY is set. One /v1/alias/prices call returns
    provider-reported prices for every size and costs 1 credit; the
    USD->EUR rate costs 0.5 and is cached. Plans: Developer 50 000 credits a
    month (~1 600/day, 4 req/s), Business 150 000 (~4 900/day, 10 req/s).
    Only validated EU/new/good-box highest_offer_cents with fresh response
    metadata qualify. Region 2 includes Estonia (Packet support, 2026-11-20).
    GOAT buyer-facing bids are not a required Alias seller price comparator.
    Every failure here degrades to StockX-only pricing.
    """

    enabled: bool = False  # explicit opt-in; checked-in deployment config enables it
    # Business policy, not a geolocation default. Reject another/unknown region
    # at verification; never assume Packet's edge location establishes it.
    country_code: Literal["EE"] = Field(default="EE", frozen=True)
    offer_currency: Literal["USD"] = Field(default="USD", frozen=True)
    # api.pckt.sh routes to the nearest edge (UK for Estonia). Packet also
    # runs va.edge.api.pckt.sh (Ashburn) and kr.edge.api.pckt.sh (Seoul).
    base_url: str = "https://api.pckt.sh"
    daily_credit_budget: Optional[float] = Field(default=None, ge=0)  # None = no local credit cap
    discovery_budget_fraction: float = Field(default=0.8, gt=0, lt=1)
    # Only applies when an explicit local credit budget is configured.
    min_request_interval_s: float = 1.05  # Free plan is 1 req/s; paid go faster
    # Legacy configuration retained for compatibility; never gates GOAT coverage.
    check_within_eur: float = 60.0
    refresh_minutes_hot: int = 30      # profitable stocked size; confirmation is fresher
    refresh_minutes_warm: int = 360    # near profitability
    refresh_minutes_cold: int = 1440   # far from profitability; still checked repeatedly
    refresh_minutes_nobid: int = 1440  # no live offer; never remove from monitoring
    confirmation_max_age_seconds: int = Field(default=60, ge=0, le=120)
    negative_cache_days: int = 7       # StockX product with no GOAT match
    # Alias prices are USD. Converted at a live rate (cached this long), less
    # what your bank / PayPal takes converting the USD payout to EUR.
    fx_refresh_minutes: int = 360
    fx_spread_pct: float = 0.02
    # Backstop: an offer above this multiple of the product's StockX
    # reference price (MSRP / ask / bid, whichever is highest) is treated as
    # a data error and dropped.
    max_offer_vs_reference: float = 4.0


class VatConfig(BaseModel):
    enabled: bool = False
    rate: float = 0.24
    input_vat_reclaimable: bool = False
    output_vat_on_sale: bool = False


class FilterConfig(BaseModel):
    min_profit_eur: float = 25.0
    require_live_bid: bool = True   # gate profit on the sell-now (highest bid)
                                    # payout; ask-only spreads never alert
    max_retail_price_eur: Optional[float] = Field(default=None, gt=0)
    alert_min_confidence: float = 0.90
    # Price-sanity backstop against scraper parse errors. StockX reports the
    # manufacturer's retail price for ~96% of products; a retail listing below
    # this fraction of it is treated as a parse error (or a scam) and routed to
    # the review queue, never priced or alerted. Every genuine alert so far sat
    # at 37-87% of MSRP; the 21 false Kobe alerts of 2026-09-11 sat at 6%.
    # 0 disables the check.
    min_price_vs_stockx_retail_pct: float = 0.10
    min_bids: int = 1
    min_sales_72h: int = 0
    strict_liquidity: bool = False


class AlertConfig(BaseModel):
    max_per_scan: int = 10
    re_alert_profit_delta_eur: float = 10.0


class StockXConfig(BaseModel):
    currency: str = "EUR"
    daily_request_budget: int = 20000
    min_request_interval_s: float = 1.05
    market_refresh_minutes: int = 60
    market_calls_per_scan: int = 150
    max_new_resolutions_per_scan: int = 300
    gtin_lookups_per_scan: int = 400   # barcode -> exact variant lookups
    # Tiered bid re-checking. One market-data call covers a whole product, so
    # the budget decides how often each SKU can be re-examined. Products that
    # nearly cleared the profit floor are watched closely; hopeless ones are
    # revisited rarely, which is what makes watching everything affordable.
    refresh_minutes_hot: int = 45      # already profitable, or within a whisker
    refresh_minutes_warm: int = 240    # within near_miss_eur of the floor
    refresh_minutes_cold: int = 1440   # nowhere near — once a day is plenty
    # Assessed, and NO variant had a live bid. Under require_live_bid these
    # cannot alert until a bid appears, so they are the least valuable call per
    # unit of budget — but not worthless (the one completed trade went from no
    # bid to EUR 176 inside a day). None = same cadence as cold.
    refresh_minutes_nobid: Optional[int] = None
    near_miss_eur: float = 30.0
    negative_cache_days: int = 3
    # Watch-refresh loop: re-prices hot/warm SKUs on their tier TTL regardless
    # of when their retailer next rescans. Without it a tier TTL shorter than
    # the retailer's scan_interval_minutes never actually applies.
    watch_refresh_interval_minutes: int = 10
    watch_batch: int = 200             # SKUs per round, hot first
    # The loop yields to retailer scans (which are what DISCOVER new stock):
    # it pauses once the rolling 24h usage passes this fraction of the daily
    # budget, so retailers keep the remainder and the hard stop stays theirs.
    watch_budget_ceiling_pct: float = 0.85


class NotificationsConfig(BaseModel):
    method: str = "discord"        # discord | telegram | console


class RetailerConfig(BaseModel):
    enabled: bool = True
    mode: Literal['live', 'inventory_only'] = 'live'
    catalog_api: bool = False
    scan_interval_minutes: int = 30
    request_delay_seconds: float = 2.5
    # Landed-cost realism: anything that isn't a plain "order it, it arrives"
    # purchase costs extra money and time. extra_cost_eur is added to the buy
    # price before profit is computed, and buy_note is shown on every alert.
    extra_cost_eur: float = 0.0
    # Standing discount you personally get at this retailer (loyalty/club/
    # registered-customer pricing). 0.10 = 10% off the listed price, applied
    # before profit is judged, so real edges are not missed.
    discount_pct: float = 0.0
    # Extra checkout discount that applies ONLY to already-marked-down items
    # (a running promo rather than standing pricing). Requires the scraper to
    # report on_sale; if it doesn't, this is simply never applied. Set back to
    # 0.0 when the promo ends — it is deliberately separate from discount_pct
    # so a temporary offer never silently inflates full-price stock.
    sale_discount_pct: float = 0.0
    buy_note: str = ""
    # A sibling storefront that is always preferable to buy from (same catalog
    # and price, but no reshipping). Alerts from this retailer will point at
    # the sibling when it also has the shoe — without being suppressed, since
    # the sibling often lacks the exact size.
    prefer_retailer: str = ""
    categories: list[str] = Field(default_factory=list)
    max_pages: int = 50
    # sitemap-driven retailers: how many backlog products to (re)visit per scan
    # (fresh/sale listings are always visited on top of this)
    sitemap_slice_per_scan: int = 120
    sitemap_refresh_hours: float = Field(default=24, gt=0)
    # slug substrings worth scanning (empty = everything); used by big-catalog
    # retailers to skip swim caps and yoga mats
    slug_filters: list[str] = Field(default_factory=list)
    graphql_batch_size: int = 40


class RetentionConfig(BaseModel):
    market_history_days: int = Field(default=90, ge=1)
    scan_log_days: int = Field(default=90, ge=1)


class InventoryConfig(BaseModel):
    enabled: bool = False
    style_watch: list[str] = Field(default_factory=list, max_length=250)
    stock_batch: int = Field(default=12, ge=1, le=100)
    market_batch: int = Field(default=100, ge=1, le=2000)
    stock_refresh_minutes: int = Field(default=60, ge=1)
    cold_stock_refresh_minutes: int = Field(default=360, ge=1)
    # Nothing to sell to: no match on either venue, a removed page, or every
    # size far below break-even. Catalog changes still wake these at once.
    unmatched_refresh_minutes: int = Field(default=1440, ge=1)
    idle_stock_refresh_minutes: int = Field(default=1440, ge=1)
    # A stocked size this close to the profit floor is watched closely.
    near_profit_eur: float = Field(default=15, ge=0)
    near_refresh_minutes: int = Field(default=10, ge=1)
    # Kust-priced Sportland products whose size nobody has checked. The
    # dashboard always shows them. Discord only when the owner turns this on.
    sportland_leads_discord: bool = False
    bid_refresh_minutes: int = Field(default=30, ge=1)
    hot_bid_minutes: int = Field(default=5, ge=1)
    retry_minutes: int = Field(default=15, ge=1)
    idle_seconds: int = Field(default=5, ge=1)


class SourcingConfig(BaseModel):
    """Separate planning queue. None of its assumptions change live alert economics."""
    enabled: bool = False
    reverse_enabled: bool = True
    min_profit_eur: float = Field(default=10, gt=0, allow_inf_nan=False)
    refresh_minutes: int = Field(default=5, ge=1)
    market_age_minutes: int = Field(default=360, ge=1, le=1440)
    pickup_products: int = Field(default=12, ge=0, le=50)
    market_products: int = Field(default=4, ge=0, le=25)
    discovery_retailers: list[Literal["rademar", "overkill"]] = Field(default_factory=list)
    regional: bool = False
    depth_checks: int = Field(default=0, ge=0, le=6)
    discord: bool = False
    max_units: int = Field(default=10, ge=1, le=100)
    stockx_bulk_eur: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    inputs: str = "sourcing.local.json"


class GhostConfig(BaseModel):
    """Paper trading only. Never used by the buy-alert scanner."""
    collection_eur: float = Field(default=7, ge=0, allow_inf_nan=False)
    risk_eur: float = Field(default=3, ge=0, allow_inf_nan=False)
    min_net_eur: float = Field(default=0, ge=0, allow_inf_nan=False)
    min_score: int = Field(default=45, ge=0, le=100)
    market_minutes: int = Field(default=180, ge=1, le=360)
    rademar_products: int = Field(default=5, ge=0, le=15)
    stockx_read: bool = True


class AppConfig(BaseModel):
    db_path: str = "state.db"
    execution_country: Literal['EE', 'LV', 'LT', 'FI'] = 'EE'
    operator_profile_verified: bool = False
    operator_profile_id: Optional[str] = None
    profit: ProfitConfig = ProfitConfig()
    alias: AliasConfig = AliasConfig()
    goat: GoatConfig = GoatConfig()
    vat: VatConfig = VatConfig()
    filters: FilterConfig = FilterConfig()
    alerts: AlertConfig = AlertConfig()
    stockx: StockXConfig = StockXConfig()
    notifications: NotificationsConfig = NotificationsConfig()
    retention: RetentionConfig = RetentionConfig()
    inventory: InventoryConfig = InventoryConfig()
    sourcing: SourcingConfig = SourcingConfig()
    ghost: GhostConfig = GhostConfig()
    retailers: dict[str, RetailerConfig] = Field(default_factory=dict)

    @property
    def db_file(self) -> Path:
        p = Path(os.environ.get("ARB_DB_PATH", self.db_path))
        return p if p.is_absolute() else PROJECT_ROOT / p


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg_path = Path(path or os.environ.get("ARB_CONFIG_PATH", PROJECT_ROOT / "config.yaml"))
    if path is None and not cfg_path.exists():
        cfg_path = PROJECT_ROOT / "config.yaml"
    if cfg_path.exists():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    else:
        raw = {}
    # Railway keeps account settings on the volume. Inherit only the missing
    # sourcing section and watch list. An explicit empty list opts out.
    if path is None and os.environ.get("ARB_CONFIG_PATH"):
        defaults = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))
        raw.setdefault("sourcing", defaults["sourcing"])
        if raw.get("inventory", {}).get("enabled"):
            raw["inventory"].setdefault("style_watch", defaults["inventory"].get("style_watch", []))
    return AppConfig(**raw)
