"""Sephora, Ulta, Home Depot, Costco, Lowe's and Chewy readers, on samples shaped like each
store's pages (layouts from field-tested notes; Lowe's and Chewy use the generic readers)."""

import json
import re

from retail_scrapper.collectors import RETAILERS, sitemaps, specialty
from retail_scrapper.config import load_config
from retail_scrapper.fetch import Fetcher, Page

SEPHORA_BRAND = ('<script id="linkStore" type="text/json">' + json.dumps({"page": {"nthBrand": {
    "totalProducts": 2, "pageSize": 60, "products": [
        {"productId": "P480284", "brandName": "The Ordinary", "displayName": "Niacinamide 10% + Zinc 1%",
         "rating": "4.3", "reviews": "8123", "targetUrl": "/product/niacinamide-P480284?skuId=1",
         "currentSku": {"listPrice": "$6.00"}},
        {"productId": "P1", "sponsored": True, "targetUrl": "/product/x-P1"},
    ]}}}) + "</script>")

SEPHORA_PRODUCT = ('<script id="linkStore" type="text/json">' + json.dumps({"page": {"product": {
    "productId": "P480284",
    "productDetails": {"displayName": "Niacinamide 10% + Zinc 1%", "rating": 4.31, "reviews": "8130",
                       "lovesCount": 512000, "brand": {"displayName": "The Ordinary"}},
    "currentSku": {"brandName": "The Ordinary", "listPrice": "$6.00", "isOutOfStock": False},
    "regularChildSkus": [{"isOutOfStock": False}, {"isOutOfStock": True}],
}}}) + "</script>")

BV = {"Results": [
    {"Id": "r1", "Rating": 2, "ReviewText": "Broke me out", "Title": "no", "SubmissionTime": "2026-10-30T01:00:00Z"},
    {"Id": "r2", "Rating": 5, "ReviewText": "Great", "Title": "yes", "SubmissionTime": "2023-01-01T01:00:00Z"},
]}

ULTA_BRAND = ("<script>window.__APOLLO_STATE__ = " + json.dumps({"ROOT": {"x": {
    "moduleName": "ProductListingResults", "resultCount": 1, "pageSize": 64, "page": 1, "items": [
        {"productId": "pimprod2057355", "skuId": "2651970", "brandName": "Estée Lauder",
         "productName": "Double Wear Foundation", "listPrice": "$52.00", "salePrice": None,
         "rating": 4.2, "reviewCount": 10236,
         "action": {"url": "https://www.ulta.com/p/double-wear-pimprod2057355?sku=2651970"}}]}}}) + "\n</script>")

HD_SEARCH = {"data": {"searchModel": {"products": [
    {"itemId": "320326875", "identifiers": {"productLabel": "20V MAX Drill", "brandName": "DEWALT",
                                            "canonicalUrl": "/p/drill/320326875", "upc": "885911"},
     "pricing": {"value": 99.0, "original": 129.0},
     "reviews": {"ratingsReviews": {"averageRating": "4.7", "totalReviews": "2510"}}}]}}}

COSTCO_SEARCH = {"searchResult": {"totalSize": 1, "results": [
    {"id": "4000376434", "product": {"title": "Ninja Crispi", "brands": ["Ninja"],
                                     "rating": {"averageRating": 4.66, "ratingCount": 2706},
                                     "uri": "https://www.costco.com/p/-/ninja-crispi/4000376434"}}]},
    "inventoryResponse": [{"productId": "4000376434", "deliveryPrice": {"minPrice": 129.99},
                           "deliveryAvailability": "IN_STOCK"}]}


def _store(cls):
    cfg = load_config()
    return cls(Fetcher(cfg), cfg)


def test_sephora_listing_product_and_loves():
    rows = specialty.parse_sephora_listing(SEPHORA_BRAND, "https://www.sephora.com")
    assert len(rows) == 1                                           # sponsored tile dropped
    r = rows[0]
    assert (r["product_id"], r["brand"], r["price"], r["rating"], r["review_count"]) == \
        ("P480284", "The Ordinary", 6.0, 4.3, 8123)
    assert r["url"] == "https://www.sephora.com/product/niacinamide-P480284"
    p = specialty.parse_sephora_product(SEPHORA_PRODUCT)
    assert (p["loves"], p["review_count"], p["in_stock"], p["brand"]) == (512000, 8130, True, "The Ordinary")


def test_sephora_reads_reviews_the_page_loads(monkeypatch):
    calls = []

    def fake_get(self, url, retailer, **kw):
        calls.append((url, kw.get("capture"), kw.get("more_clicks")))
        return Page(url, 200, SEPHORA_PRODUCT, "browser", False,
                    captured=[("https://api.bazaarvoice.com/data/reviews.json", BV)])

    monkeypatch.setattr(Fetcher, "get", fake_get)
    s = _store(specialty.Sephora)
    s.cutoff, s.want_reviews, s.expected_new = "2025-11-01", True, 7
    row, reviews = s.product({"product_id": "P480284", "url": "https://www.sephora.com/product/x-P480284"})
    assert row["loves"] == 512000 and [r["review_id"] for r in reviews] == ["r1"]   # old review dropped
    assert "bazaarvoice" in calls[0][1] and calls[0][2] == 0                        # no clicking: feed read directly
    ca = _store(specialty.SephoraCA)
    assert ca.directory_urls == ["https://www.sephora.com/ca/en/brands-list"] and ca.currency == "CAD"
    assert ca.directory_pattern.search('href="/ca/en/brand/the-ordinary"').group(1) == "the-ordinary"


def test_sephora_brand_directory_from_brands_page():
    page = '<a href="/brand/the-ordinary">The Ordinary</a> <a href="/brand/rhode">rhode</a>'
    s = _store(specialty.Sephora)
    pages = sitemaps.collect_pages({"u": page}.get, ["u"], s.directory_pattern, log=lambda *a: None,
                                   base="https://www.sephora.com")
    assert sitemaps.match(pages, "rhode") == ["https://www.sephora.com/brand/rhode"]
    assert s.page_url("https://www.sephora.com/brand/rhode", 2) == "https://www.sephora.com/brand/rhode?currentPage=2"


def test_ulta_listing_without_browser():
    rows = specialty.parse_ulta_listing(ULTA_BRAND)
    assert [(r["product_id"], r["brand"], r["price"], r["review_count"]) for r in rows] == \
        [("pimprod2057355", "Estée Lauder", 52.0, 10236)]
    assert specialty.Ulta.listing_browser is False


def test_homedepot_listing_and_paging():
    rows = specialty.parse_homedepot_listing([HD_SEARCH])
    r = rows[0]
    assert (r["product_id"], r["brand"], r["price"], r["list_price"], r["rating"], r["review_count"]) == \
        ("320326875", "DEWALT", 99.0, 129.0, 4.7, 2510)
    assert r["url"] == "https://www.homedepot.com/p/drill/320326875"
    hd = _store(specialty.HomeDepot)
    assert hd.page_url("https://www.homedepot.com/b/DEWALT/N-5yc1vZ1z0ws6v", 3).endswith("?Nao=48")
    assert hd.directory_pattern.search("https://www.homedepot.com/b/DEWALT/N-5yc1vZ1z0ws6v").group(1) == "DEWALT"
    assert load_config().delay_for("homedepot") > load_config().delay_seconds   # starts slower than the rest


def test_costco_search_capture():
    rows = specialty.parse_costco_search([COSTCO_SEARCH])
    assert (rows[0]["brand"], rows[0]["price"], rows[0]["rating"], rows[0]["review_count"], rows[0]["in_stock"]) == \
        ("Ninja", 129.99, 4.66, 2706, True)
    c = _store(specialty.Costco)
    assert c.brand_urls("Ninja") == ["https://www.costco.com/s?keyword=Ninja"]
    assert c.page_url(c.brand_urls("Ninja")[0], 2).endswith("&currentPage=2")


def test_generic_walk_for_lowes_and_chewy():
    lowes = {"products": [{"omniItemId": "1000123", "name": "DEWALT 20V Drill", "brand": "DEWALT",
                           "rating": 4.6, "reviewCount": 900, "pdpUrl": "/pd/dewalt-drill/1000123"}]}
    rows = specialty.walk_listing(lowes, "https://www.lowes.com", ("omniItemId",), "/pd/")
    assert rows[0]["url"] == "https://www.lowes.com/pd/dewalt-drill/1000123" and rows[0]["review_count"] == 900
    links = specialty._links('<a href="/freshpet-vital/dp/154321">x</a>', "https://www.chewy.com",
                             __import__("re").compile(r"/[^\"'?#]+/dp/(\d+)"))
    assert links[0]["product_id"] == "154321"


def test_all_new_stores_registered_and_enabled():
    cfg = load_config()
    for name in ("sephora", "sephora_ca", "ulta", "homedepot", "lowes", "chewy", "costco"):
        assert name in RETAILERS and name in cfg.retailers


def test_bazaarvoice_feed_read_100_at_a_time_back_to_cutoff(monkeypatch):
    feed = "https://api.bazaarvoice.com/data/reviews.json?Filter=ProductId%3AP1&Limit=6&Offset=0&passkey=abc&apiversion=5.4"
    asked = []

    def fake_json(self, url, retailer, **kw):
        asked.append(url)
        off = int(re.search(r"Offset=(\d+)", url).group(1))
        day = 28 - off // 100 * 10                                   # each 100 reviews ~10 days older
        return {"TotalResults": 1000, "Results": [
            {"Id": f"r{off + i}", "Rating": 4, "ReviewText": "ok", "SubmissionTime": f"2026-10-{max(day, 1):02d}T00:00:00Z"}
            for i in range(100)]}

    monkeypatch.setattr(Fetcher, "get_json", fake_json)
    s = _store(specialty.Sephora)
    page = Page("u", 200, "", "browser", False, captured=[(feed, {"Results": []})])
    pages = specialty.feed_pages(s, page, "2026-10-05")
    assert all("Limit=100" in u and "Sort=SubmissionTime%3Adesc" in u and "passkey=abc" in u for u in asked)
    assert len(asked) == 4                                           # Oct 28, 18, 8, then Oct 1: past the cutoff, stop
    reviews = specialty.captured_reviews(page, "2026-10-05", pages)
    assert len(reviews) == 300 and min(r["review_date"] for r in reviews) >= "2026-10-05"


def test_powerreviews_shape_is_read():
    from retail_scrapper.collectors.generic import generic_reviews
    data = {"results": [{"reviews": [{"review_id": 77, "details": {"headline": "Love it", "comments": "Great",
                                                                     "created_date": 1761955200000},
                                      "metrics": {"rating": 5, "helpful_votes": 3}, "badges": {"is_verified_buyer": True}}]}]}
    r = generic_reviews(data)[0]
    assert (r["review_id"], r["rating"], r["body"], r["review_date"], r["verified"]) == \
        ("77", 5.0, "Great", "2025-11-01", True)


def test_target_review_feed_paged_and_was_price(monkeypatch):
    from retail_scrapper.collectors.generic import feed_pages, ld_product_row
    url = "https://r2d2.target.com/ratings_reviews_api/v1/reviews-overview?key=k&page=0&reviewedId=1&size=8&sortBy=most_recent"
    asked = []

    def fake_json(self, u, retailer, **kw):
        asked.append(u)
        n = int(re.search(r"[?&]page=(\d+)", u).group(1))
        return {"reviews": {"page": n, "size": 50, "last_page": n == 2, "results": [
            {"id": f"{n}-{i}", "Rating": 5, "text": "ok", "submitted_at": "2026-10-30T00:00:00Z"} for i in range(50)]}}

    monkeypatch.setattr(Fetcher, "get_json", fake_json)
    s = _store(specialty.Sephora)
    pages = feed_pages(s, Page("u", 200, "", "browser", False, captured=[(url, {})]), "2026-01-01")
    assert len(asked) == 3 and all("size=50" in u for u in asked)
    assert [p["reviews"]["page"] for p in pages] == [0, 1, 2]    # every page, up to the last one
    ld = ('<script type="application/ld+json">' + json.dumps({"@type": "Product", "name": "Kit", "offers": {
        "price": 399, "priceCurrency": "USD", "priceSpecification": {"priceType": "https://schema.org/StrikethroughPrice",
                                                                     "price": 618}}}) + "</script>")
    row = ld_product_row(ld)
    assert (row["price"], row["list_price"]) == (399.0, 618.0)
