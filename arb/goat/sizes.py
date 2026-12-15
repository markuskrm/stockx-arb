"""Exact apparel sizes from Alias product metadata, not numeric-size guesses."""
import json
import math
import re
import asyncio
from datetime import datetime, timedelta, timezone

from ..matching import _letter, style_ids_match
from ..product_codes import code_for


def label_key(label, numeric=False):
    text = str(label or '').strip().upper()
    letter = _letter(text) or ('OS' if re.sub(r'[\s_-]', '', text) in
                              {'ONESIZE', '1SIZE', 'OS', 'OSFA', 'OSFM'} else None)
    if letter:
        return letter
    if numeric and re.fullmatch(r'\d{1,3}(?:[.,]\d{1,2})?(?:[-/]\d{1,3}(?:[.,]\d{1,2})?)?', text):
        return text.replace(',', '.')  # Literal garment labels; no shoe conversion.
    return None


def declared_sizes(raw, gp, retail):
    product = raw.get('product') if isinstance(raw, dict) else None
    if (not isinstance(product, dict) or product.get('id') != gp.slug or
            not style_ids_match(code_for(retail), product.get('sku'), product.get('name')) or
            product.get('product_category') not in {'clothing', 'apparel', 'accessories', 'bags'}):
        raise ValueError('Alias size metadata identity/category mismatch')
    rows = product.get('size_options')
    if not isinstance(rows, list) or not rows:
        raise ValueError('Alias has no declared apparel size options')
    mapping = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid Alias size option')
        value, label = row.get('value'), label_key(row.get('name'), numeric=True)
        if label is None:
            continue  # Unsupported labels stay unmatched.
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                not math.isfinite(value) or value <= 0):
            raise ValueError('Invalid Alias size identifier')
        key = f'{value:g}'
        if key in mapping or label in mapping.values():
            raise ValueError('Ambiguous Alias size mapping')
        mapping[key] = label
    if not mapping:
        raise ValueError('No supported explicit apparel size mapping')
    if any(s.in_stock is True and s.label.strip().upper() == 'MISC'
           for s in getattr(retail, 'sizes', [])):
        if product['product_category'] not in {'bags', 'accessories'} or len(mapping) != 1 or set(mapping.values()) != {'OS'}:
            raise ValueError('Unspecified retailer size is not a proven one-size accessory')
    return {'category': product['product_category'], 'size_map': mapping}


async def prepare_sizes(market, gp, retail):
    if not any(s.in_stock is True and (label_key(s.label, numeric=s.system.upper() == 'LETTER')
               or s.label.strip().upper() == 'MISC') for s in retail.sizes):
        return gp
    key = 'alias:size-options:' + str(gp.slug)
    now = datetime.now(timezone.utc)
    def cached_result():
        raw = market.db.kv_get(key)
        if not raw:
            return False, None
        try:
            cached = json.loads(raw)
            if (style_ids_match(code_for(retail), cached.get('sku')) and cached.get('slug') == gp.slug and
                    now < datetime.fromisoformat(cached['expires_at'])):
                if cached.get('error'):
                    market.last_error = cached['error']
                    return True, None
                parsed = declared_sizes(cached['response'], gp, retail)
                return True, gp.model_copy(update=parsed)
        except (ValueError, TypeError, KeyError):
            pass
        return False, None
    found, result = cached_result()
    if found:
        return result
    endpoint_pause = market.db.kv_get('alias:size-metadata:pause-until')
    if endpoint_pause:
        try:
            if now < datetime.fromisoformat(endpoint_pause):
                market.last_error = 'Alias size metadata endpoint unavailable; offers UNKNOWN'
                return None
        except (ValueError, TypeError):
            pass
    owner = None
    for _ in range(50):
        owner = market.operations.acquire(key)
        if owner:
            break
        await asyncio.sleep(.2)
        found, result = cached_result()
        if found:
            return result
    if owner is None:
        market.last_error = 'Alias size metadata is being checked; UNKNOWN'
        return None
    try:
        found, result = cached_result()
        if found:
            return result
        try:
            response = await market.client.alias_product(gp.slug)
            parsed = declared_sizes(response, gp, retail)
        except Exception as error:
            from .client import PacketError, PacketBudgetExhausted
            if isinstance(error, PacketBudgetExhausted):
                market._handle(error, 'size metadata')
                return None  # Global/provider failures do not quarantine each SKU.
            market.last_error = 'Alias apparel size metadata UNKNOWN: ' + str(error)[:180]
            if isinstance(error, PacketError) and error.status in {401, 403}:
                market.db.kv_set('alias:size-metadata:pause-until', (now+timedelta(minutes=15)).isoformat())
                return None  # Metadata authorization must not disable live pricing.
            minutes = 15 if isinstance(error, PacketError) and error.status not in {404, 422} else 360
            market.db.kv_set(key, json.dumps({'sku': code_for(retail), 'slug': gp.slug,
                'error': market.last_error, 'expires_at': (now+timedelta(minutes=minutes)).isoformat()}))
            return None
        market.db.kv_set(key, json.dumps({'sku': code_for(retail), 'slug': gp.slug,
            'response': response, 'expires_at': (now+timedelta(days=7)).isoformat()}))
        return gp.model_copy(update=parsed)
    finally:
        market.operations.release(key, owner)
