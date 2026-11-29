"""Operator-owned trading profiles and internal soft claims; no money movement.

This is an admin backend, not a customer-authentication or billing API.
Claims coordinate our users; they do not reserve retailer stock or market bids.
"""
import hashlib
import json
import math
import time
import uuid
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, AwareDatetime, Field

from .config import ProfitConfig, AliasConfig, VatConfig
from .regions import STORES


class OperatorProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')
    operator_id: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')
    country: Literal['EE','LV','LT','FI']
    active: bool = False
    fees_verified_at: AwareDatetime | None = None
    market_data_commercial_permission: bool = False
    confirmed_alias_region_id: Literal['2'] | None = None
    stockx_fees: ProfitConfig | None = None
    alias_fees: AliasConfig | None = None
    fx_spread_pct: float | None = Field(default=None, ge=0, lt=1)
    acquisition_extra_eur: float | None = Field(default=None, ge=0)
    min_profit_eur: float = Field(default=15.0, ge=0)
    vat: VatConfig = Field(default_factory=lambda: VatConfig(rate=0.0))


def operator_pricing_config(base, profile):
    """Prepare country/account-specific screening; never inherit the owner's fees."""
    if not (profile.active and profile.fees_verified_at and profile.market_data_commercial_permission
            and profile.stockx_fees and profile.acquisition_extra_eur is not None):
        raise ValueError('Operator needs verified seller fees, EU seller-region confirmation and commercial data permission')
    if profile.alias_fees and profile.alias_fees.enabled and profile.confirmed_alias_region_id != '2':
        raise ValueError('Alias requires the operator account EU seller-region confirmation')
    if profile.alias_fees and profile.alias_fees.enabled and (profile.fx_spread_pct is None or
            not math.isclose(profile.fx_spread_pct,base.goat.fx_spread_pct,abs_tol=1e-12)):
        raise ValueError('Operator FX policy must match the shared EUR quote conversion; a different policy needs separate conversion support')
    if profile.fees_verified_at > datetime.now(timezone.utc):
        raise ValueError('Seller fee verification cannot be in the future')
    for fees in (profile.stockx_fees, profile.alias_fees):
        if fees is None: continue
        for name, value in fees.model_dump().items():
            if value is None or isinstance(value, bool): continue
            if not math.isfinite(value) or value < 0 or (name.endswith('_pct') and value >= 1):
                raise ValueError('Invalid operator fee profile')
    if (not math.isfinite(profile.vat.rate) or not 0 <= profile.vat.rate < 1
            or (profile.vat.enabled and profile.vat.rate == 0)):
        raise ValueError('Invalid operator VAT profile')
    cfg=base.model_copy(deep=True)
    cfg.execution_country=profile.country
    cfg.operator_profile_verified=True
    cfg.operator_profile_id=profile.operator_id
    cfg.profit=profile.stockx_fees.model_copy(deep=True)
    cfg.alias=profile.alias_fees.model_copy(deep=True) if profile.alias_fees else AliasConfig(enabled=False)
    if not cfg.alias.enabled: cfg.goat.enabled=False
    cfg.vat=profile.vat.model_copy(deep=True)
    cfg.filters.min_profit_eur=profile.min_profit_eur
    cfg.retailers={n:r.model_copy(update={'mode':'live'}) for n,r in cfg.retailers.items()
                   if r.enabled and n in STORES and STORES[n].country==profile.country}
    if not cfg.retailers: raise ValueError('No enabled retailer in the operator country')
    for retailer in cfg.retailers.values():
        retailer.extra_cost_eur+=profile.acquisition_extra_eur
    # Delivery must be wired to a separately authenticated operator destination.
    # A pricing preview must never reuse the owner's private Discord webhook.
    cfg.notifications.method='console'
    return cfg


SCHEMA='''
CREATE TABLE IF NOT EXISTS operator_profiles(operator_id TEXT PRIMARY KEY,country TEXT NOT NULL,profile_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operator_claim_resources(resource TEXT PRIMARY KEY,operator_id TEXT NOT NULL,token TEXT NOT NULL,expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS operator_claims(token TEXT PRIMARY KEY,operator_id TEXT NOT NULL,country TEXT NOT NULL,retailer TEXT NOT NULL,sku TEXT NOT NULL,size TEXT NOT NULL,created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS operator_outcomes(token TEXT PRIMARY KEY,operator_id TEXT NOT NULL,paid REAL NOT NULL,payout REAL NOT NULL,extra REAL NOT NULL,verified INTEGER NOT NULL DEFAULT 0,recorded_at REAL NOT NULL);
'''


class ClaimConflict(ValueError): pass


class OperatorStore:
    def __init__(self, db):
        self.db=db
        db.conn.executescript(SCHEMA)

    def put(self, profile):
        with self.db.conn:
            self.db.conn.execute('INSERT OR REPLACE INTO operator_profiles VALUES(?,?,?)',
                (profile.operator_id,profile.country,profile.model_dump_json()))

    def profile(self, operator_id):
        row=self.db.conn.execute('SELECT profile_json FROM operator_profiles WHERE operator_id=?',(operator_id,)).fetchone()
        if row is None: raise ValueError('Unknown operator')
        return OperatorProfile.model_validate_json(row[0])

    def claim(self, operator_id, retailer, sku, size, *, venue, market_product_id, market_size, seconds=300):
        """Trusted backend call after a fresh candidate check; not a reservation."""
        profile=self.profile(operator_id); region=STORES.get(retailer)
        if not profile.active or region is None or region.country!=profile.country:
            raise ValueError('Operator cannot claim another country or inactive territory')
        if venue not in ('stockx','alias') or not 1<=seconds<=600 or not all((sku,size,market_product_id,market_size)):
            raise ValueError('Invalid claim')
        def key(parts): return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
        # Shared Ballzy warehouse cannot be claimed twice through locale URLs.
        # The same EU top bid also cannot be allocated to two different stores.
        resources=[key(['stock',region.stock_pool,sku.upper(),size.upper()]),
                   key(['demand','EU',venue,market_product_id,market_size])]
        conn=self.db.conn;conn.execute('BEGIN IMMEDIATE')
        try:
            at=time.time();active=conn.execute('SELECT operator_id,token FROM operator_claim_resources '
                'WHERE resource IN (?,?) AND expires_at>?',(*resources,at)).fetchall()
            if active:
                if len(active)==2 and all(r['operator_id']==operator_id for r in active) and len({r['token'] for r in active})==1:
                    conn.rollback();return active[0]['token']
                raise ClaimConflict('Stock or live-bid capacity already soft-claimed; recheck after release/expiry')
            token=uuid.uuid4().hex
            for resource in resources:
                conn.execute('INSERT OR REPLACE INTO operator_claim_resources VALUES(?,?,?,?)',(resource,operator_id,token,at+seconds))
            conn.execute('INSERT INTO operator_claims VALUES(?,?,?,?,?,?,?)',(token,operator_id,profile.country,retailer,sku,size,at))
            conn.commit();return token
        except BaseException: conn.rollback();raise

    def release(self, operator_id, token):
        with self.db.conn:
            self.db.conn.execute('DELETE FROM operator_claim_resources WHERE operator_id=? AND token=?',(operator_id,token))

    def record_outcome(self, operator_id, token, *, paid, payout, extra=0):
        """Self-reported settled amounts; never counted as verified performance."""
        if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) or x<0 for x in (paid,payout,extra)):
            raise ValueError('Invalid settled amounts')
        row=self.db.conn.execute('SELECT operator_id FROM operator_claims WHERE token=?',(token,)).fetchone()
        if row is None or row['operator_id']!=operator_id: raise ValueError('Claim does not belong to operator')
        with self.db.conn:
            self.db.conn.execute('INSERT INTO operator_outcomes VALUES(?,?,?,?,?,0,?)',(token,operator_id,paid,payout,extra,time.time()))

    def results(self, operator_id):
        self.profile(operator_id)
        return dict(self.db.conn.execute('SELECT count(*) trades,coalesce(sum(payout-paid-extra),0) reported_net_profit,'
            'coalesce(sum(verified),0) verified_trades FROM operator_outcomes WHERE operator_id=?',(operator_id,)).fetchone())


def main():
    import argparse
    from pathlib import Path
    from .config import load_config
    from .db import Database
    from .regions import ALIAS_REFERENCE_SELLER_FEE_USD
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='action',required=True)
    template=sub.add_parser('template');template.add_argument('--country',choices=['EE','LV','LT','FI'],required=True);template.add_argument('--id',required=True)
    register=sub.add_parser('register');register.add_argument('profile_file')
    sub.add_parser('status')
    args=parser.parse_args()
    if args.action=='template':
        p=OperatorProfile(operator_id=args.id,country=args.country,
            alias_fees=AliasConfig(seller_fee_usd=ALIAS_REFERENCE_SELLER_FEE_USD[args.country]))
        print(p.model_dump_json(indent=2));return
    db=Database(load_config().db_file)
    try:
        store=OperatorStore(db)
        if args.action=='register':store.put(OperatorProfile.model_validate_json(Path(args.profile_file).read_text()))
        print(json.dumps([{'operator_id':r['operator_id'],'country':r['country'],'active':store.profile(r['operator_id']).active,
            'results':store.results(r['operator_id'])} for r in db.conn.execute('SELECT operator_id,country FROM operator_profiles')],indent=2))
    finally:db.close()


if __name__=='__main__':main()
