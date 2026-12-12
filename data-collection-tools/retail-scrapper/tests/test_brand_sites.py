"""Brand-owned (non-Shopify) stores: product pages from sitemaps, per-run rotation, JSON-LD
ProductGroup variants (price range, sold-out share), reviews only when the count grew."""

import json

import pytest

from retail_scrapper.collectors import RETAILERS, SHELF_FIELDS, brandsites
from retail_scrapper.config import load_config
from retail_scrapper.fetch import Fetcher, Page
from retail_scrapper.storage import SCHEMAS

INDEX = ("<sitemapindex><sitemap><loc>https://www.hoka.com/sitemap_0-product.xml</loc></sitemap>"
         "<sitemap><loc>https://www.hoka.com/sitemap_0-content.xml</loc></sitemap></sitemapindex>")
PRODUCTS = ("<urlset>"
            "<url><loc>https://www.hoka.com/en/us/mens-road/clifton-10/1162030.html</loc></url>"
            "<url><loc>https://www.hoka.com/en/us/mens-road/bondi-9/1162011.html</loc></url>"
            "<url><loc>https://www.hoka.com/en/us/about-us.html</loc></url>"
            "<url><loc>https://other.example.com/p/x-1234567.html</loc></url></urlset>")

PAGE = ('<script type="application/ld+json">' + json.dumps({
    "@context": "https://schema.org", "@type": "ProductGroup", "name": "Clifton 10", "brand": {"name": "HOKA"},
    "aggregateRating": {"ratingValue": 4.4, "reviewCount": 1310},
    "hasVariant": [
        {"@type": "Product", "offers": {"price": "145.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}},
        {"@type": "Product", "offers": {"price": "115.95", "priceCurrency": "USD", "availability": "https://schema.org/OutOfStock"}},
        {"@type": "Product", "offers": {"price": "145.00", "priceCurrency": "USD", "availability": "https://schema.org/OutOfStock"}},
        {"@type": "Product", "offers": {"price": "145.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}}]})
    + "</script>")

BV = {"Results": [{"Id": "a", "Rating": 1, "ReviewText": "Sole split", "SubmissionTime": "2026-10-29T00:00:00Z"}]}


@pytest.fixture
def sites(tmp_path, monkeypatch):
    f = tmp_path / "brand_sites.csv"
    f.write_text("ticker,brand,url,sitemap,product_pattern,currency,notes\n"
                 "DECK,HOKA,https://www.hoka.com,https://www.hoka.com/sitemap_index.xml,,USD,\n")
    monkeypatch.setattr(brandsites, "SITES_FILE", f)
    monkeypatch.setattr(brandsites, "SEEN_FILE", tmp_path / "seen.json")
    monkeypatch.setattr(brandsites.BrandSites, "_seen_all", None)
    monkeypatch.setattr(brandsites, "CACHE", tmp_path)
    texts = {"https://www.hoka.com/sitemap_index.xml": INDEX, "https://www.hoka.com/sitemap_0-product.xml": PRODUCTS}
    read = []

    def fake_text(self, url, retailer, **kw):
        read.append(url)
        return texts.get(url)

    monkeypatch.setattr(Fetcher, "get_text", fake_text)
    return read


def _store(**cfg_kw):
    cfg = load_config()
    for k, v in cfg_kw.items():
        setattr(cfg, k, v)
    return brandsites.BrandSites(Fetcher(cfg), cfg)


def test_product_pages_from_product_sitemaps_only(sites):
    s = _store()
    rows = s.search_all("HOKA")
    assert [r["url"] for r in rows] == ["https://www.hoka.com/en/us/mens-road/clifton-10/1162030.html",
                                        "https://www.hoka.com/en/us/mens-road/bondi-9/1162011.html"]
    assert "https://www.hoka.com/sitemap_0-content.xml" not in sites          # not a product sitemap
    assert rows[0]["product_id"] == "www.hoka.com:/en/us/mens-road/clifton-10/1162030.html"
    assert rows[0]["brand"] == "HOKA" and rows[0]["review_count"] is None
    assert s.search_all("Nike") == []


def test_rotation_reads_oldest_first(sites):
    s = _store(brand_site_pages_per_run=1)
    first = s.search_all("HOKA")[0]["url"]
    second = _store(brand_site_pages_per_run=1).search_all("HOKA")[0]["url"]   # a later run
    assert first != second and len(sites) == 2                                 # list cached: sitemaps read once


def test_variants_price_range_and_sold_out_share():
    v = brandsites.variant_figures(PAGE)
    assert v == {"price": 115.95, "list_price": 145.0, "in_stock": True, "oos_share": 0.5}


def test_product_reads_reviews_only_when_count_grew(sites, monkeypatch):
    calls = []

    def fake_get(self, url, retailer, **kw):
        calls.append(kw.get("capture"))
        return Page(url, 200, PAGE, "browser" if kw.get("capture") else "http", False,
                    captured=[("https://api.bazaarvoice.com/data/reviews.json", BV)] if kw.get("capture") else [])

    monkeypatch.setattr(Fetcher, "get", fake_get)
    s = _store()
    item = s.search_all("HOKA")[0]
    s.cutoff, s.want_reviews, s.known_count = "2026-01-01", True, 1310
    row, revs = s.product(item)
    assert (row["review_count"], row["rating"], row["oos_share"], row["brand"]) == (1310, 4.4, 0.5, "HOKA")
    assert revs == [] and calls == [None]                                       # unchanged: one plain read
    s.known_count = 1300
    row, revs = s.product(item)
    assert [r["review_id"] for r in revs] == ["a"] and "bazaarvoice" in calls[-1]


def test_registered_and_columns():
    assert "brandsites" in RETAILERS and "brandsites" in load_config().retailers
    assert "oos_share" in SHELF_FIELDS and "oos_share" in SCHEMAS["products"]
    rows = brandsites.load_sites()
    assert len(rows) > 50 and all(r["pattern"] for r in rows)


def test_first_read_is_one_browser_request(sites, monkeypatch):
    calls = []

    def fake_get(self, url, retailer, **kw):
        calls.append(kw.get("capture"))
        return Page(url, 200, PAGE, "browser", False, captured=[("https://api.bazaarvoice.com/x", BV)])

    monkeypatch.setattr(Fetcher, "get", fake_get)
    s = _store()
    item = s.search_all("HOKA")[0]
    s.cutoff, s.want_reviews, s.known_count = "2026-01-01", True, None
    row, revs = s.product(item)
    assert len(calls) == 1 and calls[0] and row["review_count"] == 1310 and len(revs) == 1


def test_sitemap_choice_us_products_only_and_quick_sample():
    kids = ["https://x.com/sitemap_en-gb_product_1.xml", "https://x.com/sitemap_en-us_product_1.xml",
            "https://x.com/sitemap_en-us_product_2.xml", "https://x.com/sitemap_en-us_content.xml",
            "https://x.com/sitemap_image_1.xml"]
    assert brandsites._pick_children(kids) == kids[1:3]
    assert brandsites._pick_children(["https://x.com/sitemap-blog.xml", "https://x.com/sitemap-2.xml"]) == \
        ["https://x.com/sitemap-2.xml"]
    files = {"i": "<sitemapindex>" + "".join(f"<sitemap><loc>p{n}-product.xml</loc></sitemap>" for n in range(50))
             + "</sitemapindex>"}
    for n in range(50):
        files[f"p{n}-product.xml"] = "<urlset>" + "".join(
            f"<url><loc>https://x.com/p/item-{n}-{k}</loc></url>" for k in range(10)) + "</urlset>"
    read = []
    urls = brandsites.product_urls(lambda u: read.append(u) or files.get(u), ["i"],
                                   brandsites.load_sites()[0]["pattern"], "x.com", log=lambda *a: None, limit=25)
    assert len(read) == 4 and len(urls) >= 25          # index + 3 files, not all 50


def test_refusing_site_costs_one_request_per_page_then_is_set_aside(sites, monkeypatch, tmp_path):
    monkeypatch.setattr(brandsites, "REFUSED_FILE", tmp_path / "refused.json")
    monkeypatch.setattr(brandsites.BrandSites, "_streak", {})
    calls = []

    def fake_get(self, url, retailer, **kw):
        calls.append(url)
        return Page(url, 403, "Access Denied", "browser", True)

    monkeypatch.setattr(Fetcher, "get", fake_get)
    s = _store()
    item = s.search_all("HOKA")[0]
    s.cutoff, s.want_reviews, s.known_count = "2026-01-01", True, None
    for _ in range(7):
        assert s.product(item) == (None, [])
    assert len(calls) == brandsites.REFUSE_AFTER                 # one request each, then none
    assert s.is_refused("www.hoka.com") and _store().search_all("HOKA") == []
