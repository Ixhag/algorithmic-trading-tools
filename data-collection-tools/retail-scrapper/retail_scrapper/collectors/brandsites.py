"""Brands' own web stores that aren't on Shopify (nike.com, lululemon.com, crocs.com, ...),
listed in reference/brand_sites.csv.

How a site is read:
  1. Product pages are found in the site's sitemaps: the `sitemap` column if given, otherwise
     the Sitemap lines in robots.txt, otherwise /sitemap.xml. When a sitemap index has
     product sitemaps (a name with "product" or "pdp"), only those are read. Page addresses
     must match `product_pattern` (a regular expression; a broad default is used if empty).
     The list is cached in data/cache/brandsite_<host>.json for 7 days.
  2. Each product page's schema.org JSON-LD gives price, sale price, stock, star rating and
     review count. For a ProductGroup (one page, many sizes/colours) every variant is read:
     lowest price, highest price, and `oos_share`, the share of variants that are sold out.
  3. Reviews: when the review count grew since the last read, the page is opened in the
     browser and the reviews its review service loads (Bazaarvoice, PowerReviews, Yotpo,
     Okendo, ...) are kept, with "load more" clicks.

Big sites have tens of thousands of product pages, so each run reads at most
`brand_sites.pages_per_run` pages per site (config.yaml), oldest-read first (never-read
first). Over several runs every page is covered; review counts that grew are caught on the
next pass.

Sites protected by bot-defense services may refuse the plain request and the browser too;
such a site shows up as blocked in the fetch log and its brand is still collected at the
other stores.
"""

from __future__ import annotations

import csv
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.parse import urlparse

from ..config import CACHE, REFERENCE
from ..parsing import json_ld, to_float
from . import sitemaps
from .base import Retailer, is_seller_brand
from .generic import ld_product_row
from .specialty import MORE, captured_reviews, feed_pages

SITES_FILE = REFERENCE / "brand_sites.csv"
SEEN_FILE = CACHE / "brandsite_seen.json"
REFUSED_FILE = CACHE / "brandsite_refused.json"
REFUSE_AFTER = 5          # product pages refused in a row before a site is set aside
REFUSED_DAYS = 7          # ... for this long; then it is tried again
REFRESH_DAYS = 7
MAX_SITEMAP_FILES = 300
REVIEW_FEEDS = ("bazaarvoice", "powerreviews", "yotpo", "okendo", "stamped", "turnto", "reviews",
                "ratings", "ugc", "feedback")

# Product-page addresses on most commerce platforms (Salesforce Commerce Cloud, Magento,
# SAP Commerce, Next.js stores, ...): /p/..., /product/..., /products/..., /pd/..., Nike's
# /t/<name>/<style code>, lululemon's /_/prod123, and pages ending in an item number.
DEFAULT_PATTERN = (r"(/p/|/pd/|/product/|/products/|/t/[^/]+/[A-Za-z0-9-]{6,}$|/_/prod\d+|"
                   r"[-/][A-Za-z0-9]*\d{5,}[A-Za-z0-9]*\.html$|/\d{6,}/?$)")
_PRODUCT_SITEMAP = re.compile(r"product|pdp|/p-|sitemap_p", re.IGNORECASE)


def load_sites() -> list[dict]:
    """Rows of reference/brand_sites.csv."""
    if not SITES_FILE.exists():
        return []
    with SITES_FILE.open(encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("url") or "").strip() and (r.get("brand") or "").strip()]
    for r in rows:
        r["url"] = r["url"].strip().rstrip("/")
        if not r["url"].startswith("http"):
            r["url"] = "https://" + r["url"]
        r["host"] = urlparse(r["url"]).netloc
        pat = (r.get("product_pattern") or "").strip()
        r["pattern"] = re.compile(pat or DEFAULT_PATTERN)
        r["currency"] = (r.get("currency") or "").strip() or "USD"
    return rows


# Sitemap files that never list product pages: skipped when an index names them.
_SKIP_SITEMAP = re.compile(r"image|video|blog|article|stor(e|y)-?locat|stores|help|faq|content|"
                           r"categor|collection|page|landing|brand|editorial|recipe|news",
                           re.IGNORECASE)
# Another country or language than the US English store (en-gb, /fr/, _de, -ca, ...).
_US = re.compile(r"(en[-_]?us|[/_.-]us[/_.-]|united-?states)", re.IGNORECASE)
_FOREIGN = re.compile(r"[/_.-]([a-z]{2})[-_]([a-z]{2})[/_.-]|[/_.-](fr|de|es|it|nl|jp|ja|ko|zh|pt|"
                      r"gb|uk|au|ca|mx|br|eu|cn|tw|hk|kr|se|dk|no|fi|pl|be|at|ch|ie|nz|sg|in)[/_.-]",
                      re.IGNORECASE)


def _pick_children(children: list[str]) -> list[str]:
    """Which sitemaps of an index to read: product sitemaps first; for a store with one
    sitemap per country, only the US English ones (or those with no country in the name)."""
    pool = [u for u in children if _PRODUCT_SITEMAP.search(u)] or \
        [u for u in children if not _SKIP_SITEMAP.search(u.rsplit("/", 1)[-1])] or children
    us = [u for u in pool if _US.search(u)]
    if us:
        return us
    plain = [u for u in pool if not _FOREIGN.search(u)]
    return plain or pool


def product_urls(fetch_text, start: list[str], pattern: re.Pattern, host: str, log=print,
                 limit: int = 0) -> list[str]:
    """Product page addresses from sitemap files, following sitemap indexes (only into the
    product sitemaps, and only the US ones, when the index names them). `limit` stops early
    once that many are found (for a quick check)."""
    out, seen_urls = [], set()
    queue, seen, files = list(start), set(), 0
    while queue and files < MAX_SITEMAP_FILES:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        text = fetch_text(url)
        files += 1
        if not text:
            log(f"  {host}: sitemap {files}: no answer from {url}")
            continue
        found = sitemaps.locs(text)
        if "<sitemapindex" in text[:5000].lower():
            picked = _pick_children(found)
            queue += picked
            log(f"  {host}: sitemap index {url.rsplit('/', 1)[-1]}: reading {len(picked)} of {len(found)} sitemaps")
            continue
        before = len(out)
        for loc in found:
            u = loc.split("#")[0]
            if urlparse(u).netloc not in (host, "") or u in seen_urls:
                continue
            if pattern.search(u.split("?")[0]):
                seen_urls.add(u)
                out.append(u)
        log(f"  {host}: sitemap {files} ({len(queue)} to go): +{len(out) - before} product pages, {len(out)} so far")
        if limit and len(out) >= limit:
            break
    log(f"  {host}: read {files} sitemap files, {len(out)} product pages")
    return out


def _offers(node: dict) -> list[dict]:
    o = node.get("offers")
    if isinstance(o, dict) and o.get("@type") == "AggregateOffer":
        o = o.get("offers") or [o]
    if isinstance(o, dict):
        o = [o]
    return [x for x in (o or []) if isinstance(x, dict)]


def variant_figures(html: str) -> dict:
    """Lowest and highest price and the sold-out share across every variant/offer on the page."""
    def types(d):
        t = d.get("@type")
        return t if isinstance(t, list) else [t]
    nodes = [d for d in json_ld(html) if {"Product", "ProductGroup"} & set(types(d))]
    node = next((d for d in nodes if "ProductGroup" in types(d)), nodes[0] if nodes else None)
    if not node:
        return {}
    variants = node.get("hasVariant") or []
    variants = variants if isinstance(variants, list) else [variants]
    offers = [o for v in variants if isinstance(v, dict) for o in _offers(v)] or _offers(node)
    prices = [p for p in (to_float(o.get("price") or o.get("lowPrice")) for o in offers) if p]
    highs = [p for p in (to_float(o.get("highPrice")) for o in offers) if p]
    avail = [str(o.get("availability") or "").lower() for o in offers if o.get("availability")]
    out = {}
    if prices:
        out["price"] = min(prices)
        top = max(prices + highs)
        out["list_price"] = top if top > out["price"] else None
    if avail:
        sold_out = sum(1 for a in avail if "instock" not in a and "limitedavailability" not in a
                       and "preorder" not in a and "backorder" not in a)
        out["in_stock"] = sold_out < len(avail)
        if len(avail) > 1:
            out["oos_share"] = round(sold_out / len(avail), 4)
    return out


def product_id(url: str) -> str:
    p = urlparse(url)
    return f"{p.netloc}:{p.path.rstrip('/')}"


class BrandSites(Retailer):
    """All the brand-owned (non-Shopify) stores as one 'store'; each site is paced separately."""
    name = "brandsites"
    currency = "USD"
    multi_host = True        # product pages of different sites are read side by side

    _lock = threading.Lock()
    _streak: dict[str, int] = {}          # refused product pages in a row per site (all threads)
    _seen_all: dict | None = None         # url -> when last read, shared by all lanes

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.sites = load_sites()
        # One rotation record shared by every lane of the run (each lane has its own collector).
        with BrandSites._lock:
            if BrandSites._seen_all is None:
                BrandSites._seen_all = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
        self._seen = BrandSites._seen_all

    # -- sites that refuse automated reads ---------------------------------------
    @staticmethod
    def _refused() -> dict:
        return json.loads(REFUSED_FILE.read_text()) if REFUSED_FILE.exists() else {}

    def is_refused(self, host: str) -> bool:
        ts = self._refused().get(host)
        return bool(ts) and datetime.fromisoformat(ts) > datetime.now() - timedelta(days=REFUSED_DAYS)

    def _result(self, host: str, refused: bool) -> None:
        """Count refusals in a row; after REFUSE_AFTER the site is set aside for REFUSED_DAYS."""
        with BrandSites._lock:
            if not refused:
                BrandSites._streak[host] = 0
                return
            n = BrandSites._streak[host] = BrandSites._streak.get(host, 0) + 1
            if n == REFUSE_AFTER:
                data = self._refused()
                data[host] = datetime.now().isoformat(timespec="seconds")
                REFUSED_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")
                print(f"  {host}: refused {n} product pages in a row; skipped for {REFUSED_DAYS} days "
                      f"(its brand is still collected at the other stores)")

    def sites_for(self, brand: str) -> list[dict]:
        if is_seller_brand(brand):
            return []
        key = sitemaps.norm(brand)
        return [s for s in self.sites if sitemaps.norm(s["brand"]) == key]

    def _site(self, url: str) -> dict | None:
        host = urlparse(url).netloc
        return next((s for s in self.sites if s["host"] == host), None)

    # -- product lists -------------------------------------------------------
    def prefetch(self, workers: int) -> None:
        """Every site's product list, several sites at a time (each site paced on its own).
        Cached lists make this instant; it matters on the weekly refresh."""
        sites = [s for s in self.sites if s["host"]]
        if workers <= 1 or len(sites) <= 1:
            return
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="sitemaps") as pool:
            list(pool.map(self._safe_urls, sites))

    def _safe_urls(self, site: dict) -> list[str]:
        try:
            return self.all_urls(site)
        except Exception as e:  # noqa: BLE001 - one broken sitemap must not stop the others
            print(f"  {site['host']}: sitemap error {e!r}")
            return []

    def _cached(self, site: dict) -> list[str] | None:
        path = CACHE / f"brandsite_{site['host']}.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if datetime.fromisoformat(data["ts"]) > datetime.now() - timedelta(days=REFRESH_DAYS) and data["urls"]:
                return data["urls"]
        return None

    def _crawl(self, site: dict, limit: int = 0) -> list[str]:
        start = [u.strip() for u in (site.get("sitemap") or "").split("|") if u.strip()]
        if not start:
            start = self.f.robots.sitemaps(site["url"] + "/") or [site["url"] + "/sitemap.xml"]
        return product_urls(lambda u: self.f.get_text(u, self.name, run_ts=self.run_ts), start,
                            site["pattern"], site["host"], limit=limit)

    def all_urls(self, site: dict) -> list[str]:
        cached = self._cached(site)
        if cached:
            return cached
        path = CACHE / f"brandsite_{site['host']}.json"
        urls = self._crawl(site)
        if urls:                                   # don't cache a failed download
            path.write_text(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "urls": urls}),
                            encoding="utf-8")
        return urls

    def _listing(self, site: dict, url: str) -> dict:
        return {"product_id": product_id(url), "url": url, "title": None, "brand": site["brand"],
                "price": None, "list_price": None, "rating": None, "review_count": None,
                "in_stock": None, "bought_recently": None}

    def search(self, brand: str, page: int = 1) -> list[dict]:
        """A sample of the brand's product pages (used for screening and `diagnose`): the cached
        list if there is one, otherwise only as many sitemap files as it takes to find them."""
        out = []
        for s in self.sites_for(brand):
            urls = self._cached(s) or self._crawl(s, limit=page * 25)
            out += [self._listing(s, u) for u in urls[(page - 1) * 25: page * 25]]
        return out

    def search_all(self, brand: str) -> list[dict]:
        """This run's share of the brand's product pages: never-read first, then oldest-read."""
        cap = self.cfg.brand_site_pages_per_run
        out = []
        now = datetime.now().isoformat(timespec="seconds")
        for s in self.sites_for(brand):
            if self.is_refused(s["host"]):
                continue
            urls = self.all_urls(s)
            urls = sorted(urls, key=lambda u: self._seen.get(u, ""))
            for u in urls[:cap] if cap else urls:
                self._seen[u] = now
                out.append(self._listing(s, u))
        if out:
            with BrandSites._lock:
                SEEN_FILE.write_text(json.dumps(self._seen), encoding="utf-8")
        return out

    # -- product pages -------------------------------------------------------
    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        url = listing["url"]
        site = self._site(url) or {}
        host = urlparse(url).netloc
        if BrandSites._streak.get(host, 0) >= REFUSE_AFTER:
            return None, []                   # this site refuses automated reads: no more requests
        if self.want_reviews and self.known_count is None:
            # Never read before: its reviews are wanted whatever the count, so open it in the
            # browser right away instead of a plain read followed by a browser read.
            page = self.get(url, capture=REVIEW_FEEDS, more=MORE, more_clicks=self.cfg.target_review_clicks)
            browser = page
        else:
            page, browser = self.get(url), None
        # A refusal (403/429) isn't retried with another request: the site said no.
        self._result(host, page.blocked and page.status in (401, 403, 429))
        if page.blocked:
            return None, []
        return self._row(page, listing, site, browser_page=browser)

    def _row(self, page, listing: dict, site: dict, browser_page=None) -> tuple[dict | None, list[dict]]:
        url = listing["url"]
        row = ld_product_row(page.text)
        if not row.get("title") and row.get("review_count") is None and row.get("price") is None:
            return None, []                                   # no product data on the page
        ld_revs = row.pop("_ld_reviews", []) or []
        row.pop("_sku", None)
        row.update({k: v for k, v in variant_figures(page.text).items() if v is not None})
        # The site is the brand's own store: its products belong to the brand even when the
        # page names a sub-brand (Jordan on nike.com, Arc'teryx Veilance, ...).
        row.update({"product_id": listing["product_id"], "url": url, "brand": site.get("brand") or row.get("brand")})
        row["currency"] = row.get("currency") or site.get("currency") or self.currency
        count = row.get("review_count")
        if not self.want_reviews or (self.known_count is not None and count is not None
                                     and count <= self.known_count):
            return row, []
        if count == 0:
            return row, []
        new = (count - self.known_count) if (count is not None and self.known_count is not None) else None
        clicks = self.cfg.target_review_clicks if new is None else min(self.cfg.target_review_clicks,
                                                                       max(1, -(-new // 5)))
        bpage = browser_page or self.get(url, capture=REVIEW_FEEDS, more=MORE, more_clicks=clicks)
        extra = [{"Rating": r.get("rating"), "ReviewText": r.get("body"), "Title": r.get("title"),
                  "SubmissionTime": r.get("review_date"), "Id": r.get("review_id")} for r in ld_revs]
        src = bpage if not bpage.blocked else page
        reviews = captured_reviews(src, self.cutoff, extra + feed_pages(self, src, self.cutoff))
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return row, reviews
