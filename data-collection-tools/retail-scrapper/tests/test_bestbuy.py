"""Best Buy US (official API) and Best Buy Canada parsing, paging and key handling."""

import time

from retail_scrapper.collectors import bestbuy
from retail_scrapper.config import load_config
from retail_scrapper.fetch import Fetcher, redact

PRODUCTS_P1 = {"currentPage": 1, "totalPages": 2, "products": [
    {"sku": 6501, "name": "Logitech MX Master 3S", "manufacturer": "Logitech", "upc": "097855176887",
     "salePrice": 89.99, "regularPrice": 99.99, "customerReviewAverage": 4.7, "customerReviewCount": 2310,
     "onlineAvailability": True, "url": "https://api.bestbuy.com/click/-/6501/pdp"},
    {"sku": 6502, "name": "Logitech G502 X", "manufacturer": "Logitech", "salePrice": 79.99,
     "regularPrice": 79.99, "customerReviewAverage": 4.5, "customerReviewCount": 0, "onlineAvailability": False}]}
PRODUCTS_P2 = {"currentPage": 2, "totalPages": 2, "products": [
    {"sku": 6503, "name": "Logitech C920", "manufacturer": "Logitech", "salePrice": 59.99}]}
REVIEWS = {1: {"totalPages": 3, "reviews": [
               {"id": 1, "sku": 6501, "rating": 2, "title": "Wheel broke", "comment": "Stopped working",
                "submissionTime": "2026-10-28T09:00:00"},
               {"id": 2, "sku": 6501, "rating": 5, "title": "Great", "comment": "Love it",
                "submissionTime": "2026-10-20T09:00:00"}]},
           2: {"totalPages": 3, "reviews": [
               {"id": 3, "sku": 6501, "rating": 4, "title": "Good", "comment": "Fine",
                "submissionTime": "2026-10-01T09:00:00"}]},
           3: {"totalPages": 3, "reviews": [
               {"id": 4, "sku": 6501, "rating": 1, "title": "Old", "comment": "Old review",
                "submissionTime": "2026-08-01T09:00:00"}]}}


class FakeFetcher:
    def __init__(self):
        self.log, self.urls = [], []

    def get_json(self, url, retailer, **kw):
        self.urls.append(url)
        if "/products(" in url:
            return {1: PRODUCTS_P1, 2: PRODUCTS_P2}.get(int(url.split("&page=")[1].split("&")[0]))
        if "/reviews(" in url:
            return REVIEWS.get(int(url.split("&page=")[1].split("&")[0]))
        return None


def _store(key="abc123"):
    cfg = load_config()
    cfg.bestbuy_api_key = key
    return bestbuy.BestBuyUS(FakeFetcher(), cfg)


def test_products_across_pages():
    s = _store()
    rows = s.search_all("Logitech G")
    assert [r["product_id"] for r in rows] == ["6501", "6502", "6503"]
    first = rows[0]
    assert (first["price"], first["list_price"], first["rating"], first["review_count"], first["in_stock"]) == \
        (89.99, 99.99, 4.7, 2310, True)
    assert "manufacturer=Logitech*" in s.f.urls[0]


def test_reviews_paged_until_cutoff():
    s = _store()
    s.cutoff = "2026-10-15"
    prod, revs = s.product(bestbuy.parse_products(PRODUCTS_P1)[0])
    assert [r["review_id"] for r in revs] == ["1", "2", "3"] and len(s.f.urls) == 2   # page 2 crosses it
    s = _store()
    s.cutoff = "2026-09-15"
    prod, revs = s.product(bestbuy.parse_products(PRODUCTS_P1)[0])
    # Reads page by page until a page reaches past the cutoff (page 3), then stops.
    assert [r["review_id"] for r in revs] == ["1", "2", "3", "4"]
    assert sum("/reviews(" in u for u in s.f.urls) == 3
    assert revs[0]["review_date"] == "2026-10-28" and revs[0]["body"] == "Stopped working"
    assert prod["upc"] == "097855176887" and prod["price"] == 89.99


def test_missing_key_skips_cleanly():
    s = _store(key="")
    assert s.search("Logitech") == []
    assert s.f.urls == [] and "BESTBUY_API_KEY" in s.f.log[0]["note"]


def test_api_key_never_logged():
    assert redact("https://api.bestbuy.com/v1/products(x)?apiKey=SECRET&format=json") == \
        "https://api.bestbuy.com/v1/products(x)?apiKey=***&format=json"


def test_canada_search_feed():
    data = {"products": [{"sku": "17101234", "name": "Logitech MX Keys", "brandName": "Logitech",
                          "productUrl": "/en-ca/product/logitech-mx-keys/17101234", "salePrice": 129.99,
                          "regularPrice": 149.99, "customerRating": 4.6, "customerRatingCount": 512}]}
    row = bestbuy.parse_ca_search(data)[0]
    assert row["url"] == "https://www.bestbuy.ca/en-ca/product/logitech-mx-keys/17101234"
    assert (row["price"], row["list_price"], row["rating"], row["review_count"]) == (129.99, 149.99, 4.6, 512)


def test_store_delays_are_per_store(monkeypatch):
    cfg = load_config()
    cfg.delay_seconds, cfg.store_delays = 0.3, {"fast": 0.0}
    f = Fetcher(cfg)
    t = time.time()
    for _ in range(4):
        f._wait("fast.example", "fast")
    fast = time.time() - t
    t = time.time()
    for _ in range(3):
        f._wait("slow.example", "slow")
    slow = time.time() - t
    assert fast < 0.1 and slow >= 0.3 * 0.8 * 2 - 0.02
