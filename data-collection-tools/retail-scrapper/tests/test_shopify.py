"""Shopify brand stores: catalog from /products.json, non-Shopify stores skipped, product
pages read without the browser unless there are new ratings, review-app formats parsed."""

import json

import pytest

from retail_scrapper.collectors import shopify
from retail_scrapper.collectors.generic import generic_reviews
from retail_scrapper.config import load_config
from retail_scrapper.fetch import Fetcher, Page

CATALOG = {"products": [
    {"id": 101, "handle": "wool-runner", "title": "Wool Runner", "vendor": "Allbirds",
     "variants": [{"price": "98.00", "compare_at_price": "110.00", "available": False},
                  {"price": "88.00", "compare_at_price": None, "available": True}]},
    {"id": 102, "handle": "socks", "title": "Socks", "vendor": "Allbirds", "variants": [{"price": "18.00"}]},
]}

PRODUCT_HTML = ('<script type="application/ld+json">' + json.dumps({
    "@context": "https://schema.org", "@type": "Product", "name": "Wool Runner", "brand": {"name": "Allbirds"},
    "offers": {"price": "98.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"},
    "aggregateRating": {"ratingValue": "4.6", "reviewCount": "120"}}) + "</script>")

YOTPO = {"response": {"reviews": [
    {"id": 9, "score": 2, "title": "Pilled fast", "content": "Holes after a month", "created_at": "2026-10-28T10:00:00.000Z",
     "verified_buyer": True},
    {"id": 8, "score": 5, "title": "Love", "content": "Comfy", "created_at": "2022-01-01T10:00:00.000Z"}]}}


@pytest.fixture
def stores(tmp_path, monkeypatch):
    f = tmp_path / "shopify_stores.csv"
    f.write_text("ticker,brand,url,currency,notes\nBIRD,Allbirds,https://www.allbirds.com,USD,\n"
                 "FIGS,FIGS,https://www.wearfigs.com,USD,\n")
    monkeypatch.setattr(shopify, "STORES_FILE", f)
    monkeypatch.setattr(shopify, "STATUS_FILE", tmp_path / "shopify_status.json")
    return tmp_path


def test_catalog_pages_and_rows(stores, monkeypatch):
    calls = []

    def fake_json(self, url, retailer, **kw):
        calls.append(url)
        return CATALOG if "page=1" in url else {"products": []}

    monkeypatch.setattr(Fetcher, "get_json", fake_json)
    cfg = load_config()
    s = shopify.Shopify(Fetcher(cfg), cfg)
    rows = s.search_all("Allbirds")
    assert calls == ["https://www.allbirds.com/products.json?limit=250&page=1",
                     "https://www.allbirds.com/products.json?limit=250&page=2"]
    r = rows[0]
    assert (r["product_id"], r["price"], r["list_price"], r["in_stock"], r["review_count"]) == \
        ("www.allbirds.com:101", 88.0, 110.0, True, None)
    assert r["url"] == "https://www.allbirds.com/products/wool-runner"
    assert r["oos_share"] == 0.5                                     # 1 of 2 variants sold out
    assert s.search_all("Logitech") == [] and len(calls) == 2      # brands without a store cost nothing


def test_headless_store_is_skipped_for_30_days(stores, monkeypatch):
    calls = []
    monkeypatch.setattr(Fetcher, "get_json", lambda self, url, retailer, **kw: calls.append(url) or None)
    cfg = load_config()
    f = Fetcher(cfg)
    s = shopify.Shopify(f, cfg)
    assert s.search_all("FIGS") == [] and len(calls) == 1
    assert "not a standard Shopify store" in f.log[-1]["note"]
    again = shopify.Shopify(f, cfg)
    assert again.search_all("FIGS") == [] and len(calls) == 1       # remembered: no new request


def test_product_page_without_browser_when_no_new_ratings(stores, monkeypatch):
    seen = []

    def fake_get(self, url, retailer, **kw):
        seen.append(kw.get("capture"))
        return Page(url, 200, PRODUCT_HTML, "browser" if kw.get("capture") else "http", False,
                    captured=[("https://api-cdn.yotpo.com/v1/widget/x/products/101/reviews.json", YOTPO)])

    monkeypatch.setattr(Fetcher, "get", fake_get)
    cfg = load_config()
    s = shopify.Shopify(Fetcher(cfg), cfg)
    listing = {"product_id": "www.allbirds.com:101", "url": "https://www.allbirds.com/products/wool-runner",
               "price": 88.0, "list_price": 110.0, "in_stock": True}
    s.want_reviews, s.known_count, s.cutoff = True, 120, "2025-11-01"
    row, reviews = s.product(listing)
    assert (row["rating"], row["review_count"], row["price"], reviews) == (4.6, 120, 88.0, [])
    assert seen == [None]                                           # plain HTTP only
    s.known_count = 117                                             # 3 new ratings since last time
    row, reviews = s.product(listing)
    assert seen[-1] == shopify.REVIEW_APPS
    assert [(r["review_id"], r["rating"], r["verified"]) for r in reviews] == [("9", 2.0, True)]   # old one dropped


def test_review_app_formats():
    okendo = {"reviews": [{"reviewId": "o1", "rating": 4, "body": "Nice", "dateCreated": "2026-10-01T00:00:00Z"}]}
    stamped = {"data": [{"id": 5, "reviewRating": 1, "reviewMessage": "Broke", "reviewTitle": "Bad",
                         "reviewDate": "2026-09-30"}]}
    not_reviews = {"results": [{"id": 1, "score": 37.2, "content": "search hit"}]}   # relevance score, not stars
    assert [r["review_id"] for r in generic_reviews(okendo)] == ["o1"]
    assert [(r["rating"], r["title"]) for r in generic_reviews(stamped)] == [(1.0, "Bad")]
    assert generic_reviews(not_reviews) == []


def test_store_list_matches_watchlist():
    import csv
    from retail_scrapper.config import REFERENCE
    wl = {r["ticker"]: {b.lower() for b in r["brands"].split("|")}
          for r in csv.DictReader((REFERENCE / "watchlist.csv").open(encoding="utf-8"))}
    for r in csv.DictReader((REFERENCE / "shopify_stores.csv").open(encoding="utf-8")):
        assert r["brand"].lower() in wl[r["ticker"]], r
    assert "shopify" in load_config().retailers
