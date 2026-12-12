"""robots.txt rules, adaptive pacing, store sitemaps, Target page data and shelf-first runs."""

import json
import threading
import time

import pandas as pd

from retail_scrapper import collectors
from retail_scrapper.collectors import generic, sitemaps
from retail_scrapper.collectors.base import Retailer
from retail_scrapper.config import load_config
from retail_scrapper.fetch import Fetcher, Page
from retail_scrapper.robots import Robots, _clean

WALMART_ROBOTS = """User-agent: *
Disallow: /api/
Allow: /reviews/product/
Disallow: /search
Disallow: */api/wpa
"""
TARGET_ROBOTS = "User-agent: *\nDisallow: /s?\nDisallow: /*/Ntk\n"
CT_ROBOTS = "User-agent: *\nCrawl-delay: 10\nDisallow: /en/shopping-cart.html\n"


def _robots(tmp_path, table):
    return Robots(lambda url: table.get(url, (404, "")), folder=tmp_path)


def test_robots_rules_and_wildcards(tmp_path):
    r = _robots(tmp_path, {"https://www.walmart.com/robots.txt": (200, WALMART_ROBOTS),
                           "https://www.target.com/robots.txt": (200, TARGET_ROBOTS),
                           "https://www.canadiantire.ca/robots.txt": (200, CT_ROBOTS)})
    assert not r.allowed("https://www.walmart.com/search?q=corsair")
    assert r.allowed("https://www.walmart.com/c/brand/corsair?page=2")
    assert r.allowed("https://www.walmart.com/reviews/product/123?page=2")
    assert not r.allowed("https://www.walmart.com/x/api/wpa")                 # * wildcard
    assert not r.allowed("https://www.target.com/s?searchTerm=ninja")
    assert r.allowed("https://www.target.com/b/ninja/-/N-abc?Nao=24")
    assert r.allowed("https://www.amazon.com/s?k=corsair")                    # 404: no rules
    assert r.crawl_delay("https://www.canadiantire.ca/en/pdp/x.html") == 10
    assert r.allowed("https://api.bestbuy.com/v1/products")                   # official API, exempt


def test_robots_block_page_is_not_rules(tmp_path):
    assert _clean("<html><body>Robot or human?</body></html>") is None
    assert "Disallow" in _clean("<html><body><pre>User-agent: *\nDisallow: /s?</pre></body></html>")
    # unreachable and never saved: allowed for now; a saved copy is used when unreachable later
    r = _robots(tmp_path, {"https://a.example/robots.txt": (503, "")})
    assert r.allowed("https://a.example/anything")
    (tmp_path / "b.example.txt").write_text("User-agent: *\nDisallow: /private\n")
    import os
    os.utime(tmp_path / "b.example.txt", (0, 0))                             # stale copy
    r = _robots(tmp_path, {"https://b.example/robots.txt": (503, "")})
    assert not r.allowed("https://b.example/private/x")


def test_fetcher_never_requests_disallowed_pages(monkeypatch):
    cfg = load_config()
    cfg.delay_seconds = 0
    cfg.respect_robots = True          # off by default; this checks the behaviour when it's on
    calls = []
    monkeypatch.setattr(Fetcher, "_robots_download", lambda self, url: (200, TARGET_ROBOTS))
    monkeypatch.setattr(Fetcher, "_http", lambda self, url, headers=None: calls.append(url) or Page(url, 200, "x" * 70000, "http", False))
    f = Fetcher(cfg)
    page = f.get("https://www.target.com/s?searchTerm=ninja", "target")
    assert page.method == "robots" and page.blocked and calls == []
    assert f.log[-1]["note"].startswith("robots.txt disallows")
    assert not f.get("https://www.target.com/p/-/A-1", "target").blocked and len(calls) == 1


def test_adaptive_wait_speeds_up_backs_off_and_respects_crawl_delay(monkeypatch):
    cfg = load_config()
    cfg.delay_seconds, cfg.min_delay_seconds, cfg.store_delays = 6, 3, {}
    f = Fetcher(cfg)
    h = "shop.example"
    assert f.current_delay(h, "shop") == 6
    for _ in range(30):
        f._feedback(h, "shop", True)
    assert f.current_delay(h, "shop") == 3                       # sped up to the minimum, no further
    f._feedback(h, "shop", False)
    assert f.current_delay(h, "shop") == 6                       # a block doubles it
    f._feedback(h, "shop", False, retry_after=40)
    assert f.current_delay(h, "shop") == 40                      # Retry-After respected
    f._feedback(h, "shop", False)
    assert f._next_slot[h] > time.time() + 500                    # three blocks in a row: 10-minute pause
    monkeypatch.setattr(Fetcher, "_robots_download", lambda self, url: (200, CT_ROBOTS))
    cfg.respect_crawl_delay = True     # off by default; this checks the behaviour when it's on
    g = Fetcher(cfg)
    for _ in range(30):
        g._feedback("www.canadiantire.ca", "canadian_tire", True, url="https://www.canadiantire.ca/")
    assert g.current_delay("www.canadiantire.ca", "canadian_tire") == 10   # robots Crawl-delay is the floor


def test_sitemap_brand_pages(tmp_path):
    files = {
        "idx.xml": "<sitemapindex><sitemap><loc>https://s.example/b1.xml.gz</loc></sitemap></sitemapindex>",
        "https://s.example/b1.xml.gz": "<urlset><url><loc>https://www.walmart.com/c/brand/e-l-f</loc></url>"
                                       "<url><loc>https://www.walmart.com/c/brand/e-l-f-cosmetics-face</loc></url>"
                                       "<url><loc>https://www.walmart.com/c/brand/elfin-toys</loc></url>"
                                       "<url><loc>https://www.walmart.com/c/brand/corsair</loc></url></urlset>",
    }
    from retail_scrapper.collectors.walmart import BRAND_PAGE
    pages = sitemaps.collect_pages(files.get, ["idx.xml"], BRAND_PAGE, log=lambda *a: None)
    assert sitemaps.match(pages, "e.l.f.") == ["https://www.walmart.com/c/brand/e-l-f",
                                               "https://www.walmart.com/c/brand/e-l-f-cosmetics-face"]
    assert sitemaps.match(pages, "Corsair") == ["https://www.walmart.com/c/brand/corsair"]
    assert sitemaps.match(pages, "Nonexistent") == []


PLP = {"data": {"search": {"products": [
    {"tcin": "111", "is_sponsored_sku": True, "item": {}},
    {"tcin": "222", "item": {"product_description": {"title": "Ninja Blender &#38; Cups"},
                             "primary_brand": {"name": "Ninja"},
                             "enrichment": {"buy_url": "https://www.target.com/p/x/-/A-222"}},
     "price": {"current_retail": 99.99, "reg_retail": 129.99},
     "ratings_and_reviews": {"statistics": {"rating": {"average": 4.4, "count": 812}}}},
]}}}

PDP_HTML = ('<script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"dehydratedState": {
    "queries": [{"queryKey": ["@web/fetch-cdui-layout-v1"], "state": {"data": {"data": {"data_source_modules": [
        {"module_type": "ProductDetailWebDatasourceCore", "module_data": {"data": {"product": {
            "tcin": "222", "item": {"product_description": {"title": "Ninja Blender"}, "primary_brand": {"name": "Ninja"},
                                    "primary_barcode": "622356"},
            "ratings_and_reviews": {"statistics": {"rating": {"average": 4.4, "count": 815}, "review_count": 300}}}}}}
    ]}}}}]}}}) + "</script>")

R2D2 = {"reviews": {"results": [
    {"id": "r1", "rating": {"value": 1}, "text": "Broke after a week", "title": "bad", "submitted_at": "2026-10-28T10:00:00Z"},
    {"id": "r2", "rating": {"value": 5}, "text": "Great", "title": "good", "submitted_at": "2024-01-01T10:00:00Z"},
]}}


def test_target_listing_and_product_page():
    rows = generic.parse_target_listing(PLP)
    assert len(rows) == 1 and rows[0]["product_id"] == "222"
    assert (rows[0]["title"], rows[0]["price"], rows[0]["list_price"], rows[0]["review_count"]) == \
        ("Ninja Blender & Cups", 99.99, 129.99, 812)
    p = generic.parse_target_product(PDP_HTML)
    assert (p["brand"], p["upc"], p["review_count"], p["price"]) == ("Ninja", "622356", 815, None)


def test_target_reads_only_what_its_pages_load(monkeypatch):
    cfg = load_config()
    seen = []

    def fake_get(self, url, retailer, **kw):
        seen.append((url, kw.get("capture"), kw.get("more_clicks")))
        if "/b/" in url:
            return Page(url, 200, "", "browser", False, captured=[("https://redsky.target.com/x/plp_search_v2?..", PLP)])
        return Page(url, 200, PDP_HTML, "browser", False, captured=[("https://r2d2.target.com/ggc/v2/summary", R2D2)])

    monkeypatch.setattr(Fetcher, "get", fake_get)
    generic.Target._pages = {"ninja": ["https://www.target.com/b/ninja/-/N-q643le"]}
    t = generic.Target(Fetcher(cfg), cfg)
    items = t.search_all("Ninja")
    assert [i["product_id"] for i in items] == ["222"]
    assert seen[0] == ("https://www.target.com/b/ninja/-/N-q643le", ("plp_search_v2",), None)
    assert seen[1][0].endswith("?Nao=24")
    assert all("redsky" not in u and "r2d2" not in u and "/s?" not in u for u, *_ in seen)
    t.cutoff, t.want_reviews, t.expected_new = "2025-11-01", True, 3
    row, reviews = t.product(items[0])
    assert row["upc"] == "622356" and [r["review_id"] for r in reviews] == ["r1"]   # older than cutoff dropped
    assert seen[-1][2] == 0                                       # no clicking: the review feed is read directly
    generic.Target._pages = None


class ShelfStore(Retailer):
    """40 products; every product page call is recorded and slow enough to hit a time budget."""
    name = "amazon"
    pages: list = []

    def search(self, brand, page=1):
        ids = [f"{brand[:1]}{i:02d}" for i in range(40)][(page - 1) * 20: page * 20]
        return [{"product_id": i, "title": f"{brand} {i}", "brand": brand, "url": "u",
                 "price": 5.0, "rating": 4.0, "review_count": 3} for i in ids]

    def product(self, listing):
        ShelfStore.pages.append(listing["product_id"])
        time.sleep(0.05)
        return ({"product_id": listing["product_id"], "title": listing["title"], "brand": listing["brand"],
                 "review_count": 3}, [{"review_id": listing["product_id"], "review_date": "2026-10-30",
                                       "rating": 4, "title": "ok", "body": "ok"}])


def test_shelf_first_covers_every_product_before_reading_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "CACHE", tmp_path)
    monkeypatch.setattr(collectors, "append", lambda table, rows, ts: written.setdefault(table, []).extend(rows))
    monkeypatch.setitem(collectors.RETAILERS, "amazon", ShelfStore)
    cfg = load_config()
    cfg.delay_seconds, cfg.max_hours = 0, 1.0 / 3600            # one-second budget: pages can't all finish
    cfg.store_lanes = 2                                         # the budget below is sized for two lanes
    uni = pd.DataFrame([{"ticker": "AAA", "brand": "Acme", "company": "Acme", "screen": "no"},
                        {"ticker": "BBB", "brand": "Bolt", "company": "Bolt", "screen": "no"}])
    written: dict = {}
    ShelfStore.pages = []
    collectors.collect(uni, cfg, "2026-11-01T00:00:00Z", retailers=["amazon"], log=lambda *a: None)
    prods = written["products"]
    assert len({p["product_id"] for p in prods}) == 80 == len(prods)    # every product, exactly once
    assert 0 < len(ShelfStore.pages) < 80                              # pages cut off by the budget
    pending = json.loads((tmp_path / "pending_amazon.json").read_text())
    assert len(pending) == 80 - len(ShelfStore.pages)                  # the rest queued for next run
    cfg.max_hours = 0
    first = list(ShelfStore.pages)
    ShelfStore.pages, written = [], {}
    collectors.collect(uni, cfg, "2026-11-08T00:00:00Z", retailers=["amazon"], log=lambda *a: None)
    assert sorted(ShelfStore.pages) == sorted(pending)                 # next run finishes the queue
    assert not set(first) & set(ShelfStore.pages)
    assert not json.loads((tmp_path / "pending_amazon.json").read_text())


class MultiSiteStore(Retailer):
    """Four separate websites with 5 products each; each page takes 0.1 s."""
    name = "brandsites"
    multi_host = True
    threads: set = set()
    pages: list = []

    def search(self, brand, page=1):
        return []

    def search_all(self, brand):
        return [{"product_id": f"{h}:{i}", "url": f"https://site{h}.example.com/p/{i}", "brand": brand,
                 "title": f"{brand} {i}", "review_count": None} for h in range(4) for i in range(5)]

    def product(self, listing):
        MultiSiteStore.threads.add(threading.get_ident())
        MultiSiteStore.pages.append((listing["product_id"], self.known_count))
        time.sleep(0.1)
        return {"product_id": listing["product_id"], "brand": listing["brand"], "review_count": 2}, []


def test_multi_site_store_reads_sites_side_by_side(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "CACHE", tmp_path)
    monkeypatch.setattr(collectors, "append", lambda table, rows, ts: written.setdefault(table, []).extend(rows))
    monkeypatch.setitem(collectors.RETAILERS, "brandsites", MultiSiteStore)
    cfg = load_config()
    cfg.delay_seconds, cfg.max_hours, cfg.site_workers = 0, 0, 4
    uni = pd.DataFrame([{"ticker": "AAA", "brand": "Acme", "company": "Acme", "screen": "no"}])
    written: dict = {}
    start = time.time()
    collectors.collect(uni, cfg, "2026-11-01T00:00:00Z", retailers=["brandsites"], log=lambda *a: None)
    took = time.time() - start
    assert len(MultiSiteStore.pages) == 20 and len(written["products"]) == 20
    assert len(MultiSiteStore.threads) == 4 and took < 1.5             # 4 sites at once: ~0.5 s, not 2 s
    states = json.loads((tmp_path / "products_brandsites.json").read_text())
    assert len(states) == 20 and all(s["review_count"] == 2 for s in states.values())


class SlowListStore(Retailer):
    """One website whose listing pages take 0.15 s per brand."""
    name = "walmart"
    listed: list = []

    def search(self, brand, page=1):
        return []

    def search_all(self, brand):
        time.sleep(0.15)
        SlowListStore.listed.append(brand)
        return [{"product_id": f"{brand}-1", "url": f"https://x.example.com/{brand}", "brand": brand,
                 "title": f"{brand} thing", "price": 5.0, "review_count": 3}]

    def product(self, listing):
        return {"product_id": listing["product_id"], "brand": listing["brand"], "review_count": 3}, []


def test_listing_pages_of_several_companies_overlap(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "CACHE", tmp_path)
    written: dict = {}
    monkeypatch.setattr(collectors, "append", lambda table, rows, ts: written.setdefault(table, []).extend(rows))
    monkeypatch.setitem(collectors.RETAILERS, "walmart", SlowListStore)
    SlowListStore.listed = []
    cfg = load_config()
    cfg.delay_seconds, cfg.max_hours, cfg.store_lanes = 0, 0, 3
    names = [f"Brand{i}" for i in range(9)]
    uni = pd.DataFrame([{"ticker": f"T{i}", "brand": b, "company": b, "screen": "no"} for i, b in enumerate(names)])
    start = time.time()
    totals = collectors.collect(uni, cfg, "2026-11-16T00:00:00Z", retailers=["walmart"], log=lambda *a: None)
    took = time.time() - start
    assert sorted(SlowListStore.listed) == names and totals["companies"] == 9
    assert took < 9 * 0.15 * 0.75                       # 9 x 0.15 s one after another would be 1.35 s
