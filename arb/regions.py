"""Phase-one local sourcing territories; service promises are not stock facts."""
from dataclasses import dataclass


@dataclass(frozen=True)
class StoreRegion:
    country: str
    host: str
    label: str
    stock_pool: str
    fulfilment: str
    evidence_url: str = ''


STORES = {
    'outlet_ee': StoreRegion('EE', 'outlet.sportland.ee', 'Sportland Outlet Estonia', 'outlet-ee', 'delivery'),
    'outlet_lv': StoreRegion('LV', 'outlet.sportland.lv', 'Sportland Outlet Latvia', 'outlet-lv', 'unverified'),
    'outlet_lt': StoreRegion('LT', 'outlet.sportland.lt', 'Sportland Outlet Lithuania', 'outlet-lt', 'unverified'),
    'sportpoint_lt': StoreRegion('LT', 'www.sportpoint.lt', 'Sportpoint Lithuania', 'sportpoint-lt', 'delivery', 'https://www.sportpoint.lt/en/delivery'),
    'beyond_fi': StoreRegion('FI', 'en.beyondstore.fi', 'Beyond Finland', 'beyond-fi', 'unverified'),
    'sportland': StoreRegion('EE', 'sportland.ee', 'Sportland Estonia', 'sportland-ee', 'pickup_service'),
    'ballzy': StoreRegion('EE', 'ballzy.eu', 'Ballzy Estonia', 'ballzy-online', 'delivery'),
    'teamsport': StoreRegion('EE', 'www.teamsport.ee', 'Teamsport Estonia', 'teamsport-ee', 'pickup_service'),
    'reede': StoreRegion('EE', 'reede.ee', 'Reede Estonia', 'reede-ee', 'pickup_service'),
    'rademar': StoreRegion('EE', 'api.rademar.ee', 'Rademar Estonia', 'rademar-ee', 'delivery'),
    # Ships from Berlin. The country is the buyer's: orders arrive in Estonia.
    'overkill': StoreRegion('EE', 'www.overkillshop.com', 'Overkill Berlin (ships to Estonia)', 'overkill-online', 'delivery'),
    'sportland_lv': StoreRegion('LV', 'sportland.lv', 'Sportland Latvia', 'sportland-lv', 'pickup_service', 'https://sportland.lv/faq'),
    'sportland_lt': StoreRegion('LT', 'sportland.lt', 'Sportland Lithuania', 'sportland-lt', 'pickup_service', 'https://sportland.lt/sportland-pick-up'),
    'sportland_fi': StoreRegion('FI', 'sportland.fi', 'Sportland Finland', 'sportland-fi', 'delivery', 'https://sportland.fi/faq'),
    'ballzy_lv': StoreRegion('LV', 'ballzy.eu', 'Ballzy Latvia', 'ballzy-online', 'delivery', 'https://ballzy.eu/lv/shopping-help'),
    'ballzy_lt': StoreRegion('LT', 'ballzy.eu', 'Ballzy Lithuania', 'ballzy-online', 'delivery', 'https://ballzy.eu/lt/delivery'),
    'ballzy_fi': StoreRegion('FI', 'ballzy.eu', 'Ballzy Finland', 'ballzy-online', 'unverified', 'https://ballzy.eu/fi/shops'),
    'beamhill_fi': StoreRegion('FI', 'beamhill.fi', 'Beamhill Finland', 'beamhill-online', 'ship_to_store', 'https://beamhill.fi/pages/shipping'),
}
COUNTRIES = {'EE': 'Estonia', 'LV': 'Latvia', 'LT': 'Lithuania', 'FI': 'Finland'}
# Reference fees, not a substitute for an operator's actual verified account.
ALIAS_REFERENCE_SELLER_FEE_USD = {'EE': 12.0, 'LV': 12.0, 'LT': 12.0, 'FI': 10.0}


def country_for(retailer):
    region = STORES.get(retailer)
    return region.country if region else 'EE'  # historical private sources


def can_price(product, cfg):
    rc = cfg.retailers.get(product.retailer)
    return (country_for(product.retailer) == cfg.execution_country
            and getattr(product, 'country_code', 'EE') == cfg.execution_country
            and (cfg.execution_country == 'EE' or cfg.operator_profile_verified)
            and not (rc and rc.mode == 'inventory_only'))


def pricing_retailers(cfg, names):
    if cfg.execution_country != 'EE' and not cfg.operator_profile_verified:
        return []
    return [n for n in names if cfg.retailers[n].mode=='live'
            and country_for(n)==cfg.execution_country]


def live_bid_retailers(cfg):
    """Same ownership for the inventory price queue and sourcing alert filter."""
    return set(pricing_retailers(cfg, [name for name, rc in cfg.retailers.items()
                                       if rc.enabled and name in STORES]))
