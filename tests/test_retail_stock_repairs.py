import asyncio
import copy
import json
from unittest.mock import AsyncMock

from arb import fixtures
from arb.config import RetailerConfig
from arb.retailers.sportland import SportlandScraper
from arb.retailers.ballzy import BallzyScraper


def item():
    return {'sku': 'KJ1033', 'url_key': 'valid-item', 'stock_status': 'IN_STOCK',
        '__typename': 'ConfigurableProduct',
        'price_range': {'minimum_price': {'final_price': {'value': 50, 'currency': 'EUR'}}},
        'configurable_options': [{'attribute_code': 'clothing_size', 'values': [
            {'label': 'M', 'value_index': 6193}, {'label': 'L', 'value_index': 6194}]}],
        'variants': [{'product': {'sku': 'child-m', 'clothing_size': '6193', 'stock_status': 'IN_STOCK'}},
                     {'product': {'sku': 'child-l', 'clothing_size': '6194', 'stock_status': 'OUT_OF_STOCK'}}]}


def test_sportland_clothing_uses_its_own_attribute_and_letter_system():
    sizes, unknown = SportlandScraper._sizes_with_stock(item())
    assert not unknown
    assert {(s.label, s.system, s.in_stock) for s in sizes} == {('M', 'letter', True), ('L', 'letter', False)}


def test_sportland_equal_option_ids_from_different_attributes_never_cross_join():
    raw = item(); raw['configurable_options'].append({'attribute_code': 'footwear_size',
        'values': [{'label': '42', 'value_index': 6193}]})
    sizes, unknown = SportlandScraper._sizes_with_stock(raw)
    assert not unknown and {s.label for s in sizes if s.in_stock} == {'M'}
    raw['variants'][0]['product']['footwear_size'] = '6193'
    sizes, unknown = SportlandScraper._sizes_with_stock(raw)
    assert unknown and not any(s.in_stock is True for s in sizes)


def test_sportland_attribute_map_and_missing_stock_are_not_guesses():
    raw = item(); raw['variants'][0]['product'].pop('clothing_size')
    raw['variants'][0]['attributes'] = [{'code': 'clothing_size', 'value_index': 6193}]
    sizes, unknown = SportlandScraper._sizes_with_stock(raw)
    assert not unknown and next(s for s in sizes if s.label == 'M').in_stock is True
    raw['variants'][0]['product'].pop('stock_status'); raw['variants'].append(None)
    sizes, unknown = SportlandScraper._sizes_with_stock(raw)
    assert unknown and next(s for s in sizes if s.label == 'M').in_stock is None


def test_sportland_explicit_one_size_and_simple_product_stock():
    raw = item(); raw['configurable_options'] = [{'attribute_code': 'accessories_size',
        'values': [{'label': '1SIZE', 'value_index': 6010}]}]
    sizes, unknown = SportlandScraper._sizes_with_stock(raw)
    assert not unknown and sizes[0].label == '1SIZE' and sizes[0].in_stock is True
    async def run():
        scraper = SportlandScraper(RetailerConfig())
        try:
            raw = item(); raw.update(__typename='SimpleProduct', variants=[], configurable_options=[])
            result = scraper._enrich_item(fixtures.retail_products()[1], raw)
            assert result.in_stock and result.price_verified and not result.size_stock_unverified
        finally: await scraper.close()
    asyncio.run(run())


def test_sportland_bad_slug_duplicate_or_null_item_does_not_discard_good_product():
    async def run():
        scraper = SportlandScraper(RetailerConfig())
        p = fixtures.retail_products()[1].model_copy(update={'url': 'https://sportland.ee/product/valid-item'})
        bad = p.model_copy(update={'url': 'https://sportland.ee/product/invalid?slug'})
        dup = p.model_copy(update={'url': 'https://sportland.ee/product/duplicate-item'})
        duplicate = item(); duplicate['url_key'] = 'duplicate-item'
        scraper._graphql = AsyncMock(return_value={'products': {'items': [None, item(), duplicate, duplicate]}})
        try:
            rows = await scraper.enrich_many([p, bad, dup])
            assert rows[0][1].price_verified
            assert rows[1][1] is None and rows[2][1] is None
            assert 'invalid?slug' not in scraper._graphql.await_args.args[0]
        finally: await scraper.close()
    asyncio.run(run())


def test_ballzy_only_reads_the_requested_sku_and_preserves_unknown_stock():
    own = {'attributes': [{'code': 'size', 'label': '42'}],
           'product': {'sku': 'KJ1033_8.5_CNF', 'stock_status': 'IN_STOCK'}}
    other = copy.deepcopy(own); other['product']['sku'] = 'OTHER_8.5_CNF'
    flight = json.dumps({'variants': [other]}, separators=(',', ':')) + json.dumps({'variants': [own]}, separators=(',', ':'))
    sizes = BallzyScraper._parse_variant_sizes(flight, 'KJ1033')
    assert len(sizes) == 1 and sizes[0].us_size == '8.5' and sizes[0].in_stock
    own['product'].pop('stock_status')
    sizes = BallzyScraper._parse_variant_sizes(json.dumps({'variants': [own]}, separators=(',', ':')), 'KJ1033')
    assert sizes[0].in_stock is None
    ld = '<script type="application/ld+json">'+json.dumps({'@type':'Product','sku':'OTHER_8.5_CNF',
        'offers':[{'price':1,'priceCurrency':'EUR'}]})+'</script>'
    assert BallzyScraper._parse_jsonld_offer(ld, 'KJ1033')[0] is None


def test_missing_ballzy_page_is_explicit_unknown_not_a_sellout():
    async def run():
        scraper = BallzyScraper(RetailerConfig());p = fixtures.retail_products()[1]
        scraper.fetcher.get = AsyncMock(return_value=None);scraper.fetcher.last_status[p.url] = 404
        try:
            assert await scraper.enrich(p) is None
            assert '404' in scraper.detail_errors[p.url] and p.in_stock
        finally: await scraper.close()
    asyncio.run(run())
