"""Collectors for specialty and category retailers: Sephora (US and Canada), Ulta Beauty,
Home Depot, Lowe's, Chewy and Costco.

Each one finds a brand's products from the store's own brand (or search) pages, reads every
listing page for price, rating and review count, and reads new reviews from the product page.
Reviews are the ones each product page loads for itself (its review service's responses,
captured in the browser), plus "load more" clicks about as many times as there are new
ratings. robots.txt is checked before every request when `respect_robots` is on.

What is field-tested and what isn't (check each with `run.bat diagnose <store> <brand>`):
  sephora, sephora_ca  brand pages and product pages carry a "linkStore" JSON blob (60
                       products per listing page); product pages add a "loves" count.
                       Akamai refuses plain HTTP, so the browser is used throughout.
  ulta                 brand pages are server-rendered (__APOLLO_STATE__, 64 per page): plain
                       HTTP, no browser. Reviews come from PowerReviews, loaded by the page.
  homedepot            no search (robots.txt disallows it): brand pages from Home Depot's
                       sitemaps; the product grid is the page's own searchModel response.
                       Home Depot rate-limits hard (about 30 pages per 25 minutes), so it
                       starts at a long wait (store_delays: homedepot).
  costco               Costco's search is allowed; the grid is the page's own search API
                       response (browser). Product pages work with plain HTTP. Costco.com
                       carries only part of the warehouse range.
  lowes, chewy         NOT field-tested: both refused automated checks during development.
                       They use the generic readers (JSON-LD, embedded JSON, links) and need
                       a diagnose run before relying on them.
"""

from __future__ import annotations

import html as htmllib
import json
import re
import threading
from urllib.parse import quote_plus

from ..parsing import first, script_json, to_float, walk
from . import sitemaps
from .base import Retailer, is_seller_brand
from .generic import (_listing_is_enough, feed_pages, generic_reviews, ld_product_row,  # noqa: F401
                      learn_feed, reviews_from_feed)

MORE = r"(show|load|see)\s*(\d+\s*)?more(\s+reviews?)?"
REVIEW_FEEDS = ("bazaarvoice", "powerreviews", "reviews", "ugc")
REVIEWS_PER_CLICK = 8


def _clicks(r: Retailer) -> int:
    """'Load more' clicks for this product: about one per REVIEWS_PER_CLICK new ratings."""
    cap = r.cfg.target_review_clicks
    if r.expected_new is None:
        return cap
    return min(cap, max(1, -(-r.expected_new // REVIEWS_PER_CLICK)))


def captured_reviews(page, cutoff: str | None, extra: list | None = None) -> list[dict]:
    """Reviews from the JSON the page loaded for itself (and any `extra`), deduplicated,
    newer than `cutoff`."""
    out, seen = [], set()
    sources = [data for _, data in (page.captured or [])] + list(extra or [])
    for data in sources:
        for rv in generic_reviews(data):
            key = rv["review_id"] or (str(rv["body"])[:80], rv["rating"])
            if key in seen or (cutoff and rv["review_date"] and rv["review_date"] < cutoff):
                continue
            seen.add(key)
            out.append(rv)
    return out


def walk_listing(data, base: str, id_keys: tuple, url_hint: str) -> list[dict]:
    """Generic product-tile reader for embedded JSON: dicts with an id, a name and a rating or
    price. Used where a store's exact layout isn't confirmed."""
    out, seen = [], set()
    for d in walk(data):
        pid = first(d, *id_keys)
        name = first(d, "name", "displayName", "productName", "title", "description")
        if pid is None or not isinstance(name, str) or str(pid) in seen:
            continue
        rating = to_float(first(d, "averageRating", "rating", "avgRating", "ratingAverage",
                                "aggregateRating.ratingValue", "rating.averageRating"))
        count = first(d, "totalReviews", "reviewCount", "numberOfReviews", "ratingCount", "reviews",
                      "aggregateRating.reviewCount", "rating.ratingCount")
        price = to_float(first(d, "price", "salePrice", "currentPrice", "price.value", "pricing.value",
                               "finalPrice", "offers.price"))
        url = first(d, "url", "pdpUrl", "productUrl", "canonicalUrl", "href", "uri")
        if rating is None and price is None and not (isinstance(url, str) and url_hint in url):
            continue
        seen.add(str(pid))
        out.append({
            "product_id": str(pid),
            "url": (url if str(url).startswith("http") else base + str(url)) if url else None,
            "title": htmllib.unescape(name),
            "brand": first(d, "brand", "brandName", "brand.name", "manufacturer"),
            "price": price,
            "list_price": to_float(first(d, "listPrice", "wasPrice", "originalPrice", "pricing.original")),
            "rating": rating,
            "review_count": int(to_float(count)) if isinstance(count, (int, float, str)) and to_float(count) is not None else None,
            "in_stock": None,
            "bought_recently": None,
        })
    for row in out:
        if isinstance(row["brand"], dict):
            row["brand"] = row["brand"].get("name")
    return out


_DIRS_LOCK = threading.Lock()

class _BrandPageStore(Retailer):
    """Shared plumbing: a brand directory (sitemap or brands page), paged brand listings,
    and product pages with captured reviews."""
    base = ""
    directory_urls: list[str] = []
    directory_pattern: re.Pattern = re.compile(r"$^")
    page_param = "page"            # ?page=N
    page_offset = 0                # >0: ?<param>=<(N-1)*page_offset> instead of N
    listing_browser = False        # listing pages need the browser
    listing_capture: tuple = ()    # JSON responses to keep from listing pages
    product_browser_for_reviews = True
    reviews_from_feed = False         # True: reviews come from a feed read 100 at a time, no clicking
    _dirs: dict = {}

    # -- brand pages --------------------------------------------------------
    def brand_urls(self, brand: str) -> list[str]:
        cls = type(self)
        with _DIRS_LOCK:                  # lanes share one download of the brand directory
            if cls.name not in _BrandPageStore._dirs:
                _BrandPageStore._dirs[cls.name] = sitemaps.load_pages(
                    cls.name, lambda u: self.f.get_text(u, self.name, run_ts=self.run_ts),
                    self.directory_urls, self.directory_pattern, log=lambda *a: None, base=self.base)
        return sitemaps.match(_BrandPageStore._dirs[cls.name], brand)

    def page_url(self, url: str, n: int) -> str:
        if n == 1:
            return url
        value = (n - 1) * self.page_offset if self.page_offset else n
        return f"{url}{'&' if '?' in url else '?'}{self.page_param}={value}"

    def search(self, brand: str, page: int = 1) -> list[dict]:
        urls = [] if is_seller_brand(brand) else self.brand_urls(brand)
        return self.listing_page(self.page_url(urls[0], page)) if urls else []

    def search_all(self, brand: str) -> list[dict]:
        urls = [] if is_seller_brand(brand) else self.brand_urls(brand)
        return self.search_pages(brand, urls, self.page_url) if urls else []

    def listing_page(self, url: str) -> list[dict]:
        res = self.get(url, prefer_browser=self.listing_browser, capture=self.listing_capture)
        if res.blocked:
            return []
        return self.parse_listing(res)

    def parse_listing(self, page) -> list[dict]:
        raise NotImplementedError

    # -- product pages ------------------------------------------------------
    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        url = listing.get("url")
        if not url:
            return None, []
        if self.want_reviews and self.cfg.reviews_via_feed and _listing_is_enough(listing):
            got = reviews_from_feed(self, listing["product_id"])
            if got is not None:
                if self.cfg.max_reviews_per_product:
                    got = got[: self.cfg.max_reviews_per_product]
                return {"product_id": listing["product_id"], "url": url, "_feed_only": True}, got
        if self.want_reviews and self.product_browser_for_reviews:
            # Stores whose reviews come from a feed that can be read 100 at a time
            # (feed_pages) don't need the "load more" clicking.
            clicks = 0 if self.reviews_from_feed else _clicks(self)
            page = self.get(url, capture=REVIEW_FEEDS, more=MORE, more_clicks=clicks)
        else:
            page = self.get(url)
        if page.blocked:
            return None, []
        if self.want_reviews:
            learn_feed(self, page, listing["product_id"])
        row = self.parse_product(page.text)
        row.update({"product_id": listing["product_id"], "url": url})
        row["currency"] = row.get("currency") or self.currency
        if not self.want_reviews:
            return row, []
        extra = (row.pop("_reviews", None) or []) + feed_pages(self, page, self.cutoff)
        reviews = captured_reviews(page, self.cutoff, extra)
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return row, reviews

    def parse_product(self, html: str) -> dict:
        row = ld_product_row(html)
        row["_reviews"] = [{"Rating": r.get("rating"), "ReviewText": r.get("body"), "Title": r.get("title"),
                            "SubmissionTime": r.get("review_date"), "Id": r.get("review_id")}
                           for r in row.pop("_ld_reviews", []) or []]
        row.pop("_sku", None)
        return row


# ---- Sephora ----------------------------------------------------------------
def _sephora_store(html: str) -> dict:
    return script_json(html, "linkStore") or {}


def parse_sephora_listing(html: str, base: str) -> list[dict]:
    pg = _sephora_store(html).get("page") or {}
    listing = pg.get("nthBrand") or pg.get("nthCategory") or {}
    out = []
    for p in listing.get("products") or []:
        if not p.get("productId") or p.get("sponsored"):
            continue
        sku = p.get("currentSku") or {}
        out.append({
            "product_id": p["productId"],
            "url": base + p["targetUrl"].split("?")[0] if p.get("targetUrl") else None,
            "title": p.get("displayName"),
            "brand": p.get("brandName"),
            "price": to_float(sku.get("salePrice") or sku.get("listPrice")),
            "list_price": to_float(sku.get("listPrice")),
            "rating": to_float(p.get("rating")),
            "review_count": int(p["reviews"]) if str(p.get("reviews") or "").isdigit() else 0,
            "in_stock": None,
            "bought_recently": None,
        })
    return out


def parse_sephora_product(html: str) -> dict:
    prod = (_sephora_store(html).get("page") or {}).get("product") or {}
    details = prod.get("productDetails") or {}
    cur = prod.get("currentSku") or {}
    skus = prod.get("regularChildSkus") or [cur]
    oos = [s.get("isOutOfStock") for s in skus if s.get("isOutOfStock") is not None]
    return {
        "title": details.get("displayName"),
        "brand": cur.get("brandName") or (details.get("brand") or {}).get("displayName"),
        "upc": None,
        "price": to_float(cur.get("salePrice") or cur.get("listPrice")),
        "list_price": to_float(cur.get("listPrice")),
        "in_stock": (not all(oos)) if oos else None,
        "rating": to_float(details.get("rating")),
        "review_count": int(details["reviews"]) if str(details.get("reviews") or "").isdigit() else None,
        "loves": details.get("lovesCount"),
        "rank": None, "rank_category": None, "bought_recently": None,
    }


class Sephora(_BrandPageStore):
    name = "sephora"
    currency = "USD"
    base = "https://www.sephora.com"
    prefix = ""                       # "/ca/en" for Canada
    page_param = "currentPage"
    listing_browser = True            # Akamai refuses plain HTTP on Sephora
    reviews_from_feed = True          # Bazaarvoice: read 100 at a time instead of 6 per click

    @property
    def directory_urls(self) -> list[str]:
        return [f"{self.base}{self.prefix}/brands-list"]

    @property
    def directory_pattern(self) -> re.Pattern:
        return re.compile(r"(?:https://www\.sephora\.com)?" + re.escape(self.prefix) +
                          r"/brand/([a-z0-9-]+)(?=[\"'?#/])", re.IGNORECASE)

    def parse_listing(self, page) -> list[dict]:
        return parse_sephora_listing(page.text, self.base)

    def parse_product(self, html: str) -> dict:
        row = parse_sephora_product(html)
        if not row.get("title"):           # fall back to the JSON-LD the page also carries
            row = super().parse_product(html)
        return row

    def get(self, url: str, **kw):
        kw.setdefault("prefer_browser", True)
        return super().get(url, **kw)


class SephoraCA(Sephora):
    name = "sephora_ca"
    currency = "CAD"
    prefix = "/ca/en"


# ---- Ulta -------------------------------------------------------------------
_APOLLO = re.compile(r"window\.__APOLLO_STATE__\s*=\s*(\{.*?\})\s*;?\s*(?:\n|</script>)", re.DOTALL)


def _apollo(html: str) -> dict:
    m = _APOLLO.search(html or "")
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except ValueError:
        return {}


def parse_ulta_listing(html: str) -> list[dict]:
    out, seen = [], set()
    for d in walk(_apollo(html)):
        if d.get("moduleName") != "ProductListingResults":
            continue
        for it in d.get("items") or []:
            pid = it.get("productId")
            url = (it.get("action") or {}).get("url")
            if not pid or pid in seen or it.get("sponsored"):
                continue
            seen.add(pid)
            count = it.get("reviewCount")
            out.append({
                "product_id": pid,
                "url": url,
                "title": it.get("productName"),
                "brand": it.get("brandName"),
                "price": to_float(it.get("salePrice") or it.get("listPrice")),
                "list_price": to_float(it.get("listPrice")),
                "rating": to_float(it.get("rating")),
                "review_count": int(to_float(count)) if count is not None and to_float(count) is not None else 0,
                "in_stock": None,
                "bought_recently": None,
            })
    return out


class Ulta(_BrandPageStore):
    name = "ulta"
    currency = "USD"
    base = "https://www.ulta.com"
    directory_urls = ["https://www.ulta.com/sitemap/brand.xml"]
    directory_pattern = re.compile(r"ulta\.com/brand/([a-z0-9-]+)/?$", re.IGNORECASE)

    def parse_listing(self, page) -> list[dict]:
        return parse_ulta_listing(page.text)


# ---- Home Depot ---------------------------------------------------------------
HD_LISTING = "opname=searchModel"


def parse_homedepot_listing(data_list: list, html: str = "") -> list[dict]:
    """Products from the page's own searchModel GraphQL responses (or the server-rendered cache)."""
    out, seen = [], set()
    sources = list(data_list)
    if html:
        sources.append(_apollo(html))
    for data in sources:
        for d in walk(data):
            item = d.get("itemId")
            ident = d.get("identifiers") or {}
            if not item or str(item) in seen or not isinstance(ident, dict) or not ident.get("productLabel"):
                continue
            seen.add(str(item))
            pricing = d.get("pricing") or {}
            rr = (d.get("reviews") or {}).get("ratingsReviews") or {}
            url = ident.get("canonicalUrl")
            out.append({
                "product_id": str(item),
                "url": ("https://www.homedepot.com" + url) if url and url.startswith("/") else url,
                "title": ident.get("productLabel"),
                "brand": ident.get("brandName"),
                "upc": ident.get("upc"),
                "price": to_float(pricing.get("value")),
                "list_price": to_float(pricing.get("original")),
                "rating": to_float(rr.get("averageRating")),
                "review_count": int(to_float(rr.get("totalReviews")) or 0),
                "in_stock": None,
                "bought_recently": None,
            })
    return out


class HomeDepot(_BrandPageStore):
    name = "homedepot"
    currency = "USD"
    base = "https://www.homedepot.com"
    directory_urls = ["https://www.homedepot.com/sitemap/B/PLPs.xml"]
    # Brand pages are one-segment listing pages, e.g. /b/DEWALT/N-5yc1vZ1z0ws6v
    directory_pattern = re.compile(r"homedepot\.com/b/([A-Za-z0-9-]+)/N-[0-9A-Za-z]+/?$")
    page_param = "Nao"
    page_offset = 24
    listing_browser = True
    listing_capture = (HD_LISTING,)

    def parse_listing(self, page) -> list[dict]:
        return parse_homedepot_listing([d for _, d in page.captured], page.text)

    def get(self, url: str, **kw):
        kw.setdefault("prefer_browser", True)   # plain HTTP gets Home Depot's 403 "Error Page"
        return super().get(url, **kw)


# ---- Costco -------------------------------------------------------------------
COSTCO_SEARCH = "/catalog/search/api/v1/search"


def parse_costco_search(data_list: list) -> list[dict]:
    out, seen = [], set()
    for data in data_list:
        sr = (data or {}).get("searchResult") or {}
        inventory = {i.get("productId"): i for i in (data or {}).get("inventoryResponse") or [] if isinstance(i, dict)}
        for res in sr.get("results") or []:
            p = res.get("product") or {}
            pid = res.get("id")
            if not pid or pid in seen:
                continue
            seen.add(pid)
            rating = p.get("rating") or {}
            inv = inventory.get(pid) or {}
            price = (inv.get("deliveryPrice") or {}).get("minPrice")
            out.append({
                "product_id": str(pid),
                "url": p.get("uri"),
                "title": p.get("title"),
                "brand": (p.get("brands") or [None])[0],
                "price": to_float(price),
                "list_price": None,
                "rating": to_float(rating.get("averageRating")),
                "review_count": int(rating.get("ratingCount") or 0),
                "in_stock": (inv.get("deliveryAvailability") == "IN_STOCK") if inv.get("deliveryAvailability") else None,
                "bought_recently": None,
            })
    return out


class Costco(_BrandPageStore):
    name = "costco"
    currency = "USD"
    base = "https://www.costco.com"
    listing_browser = True
    listing_capture = (COSTCO_SEARCH,)

    def brand_urls(self, brand: str) -> list[str]:
        # Costco has no brand pages; its search is allowed (without pageSize/sortBy).
        return [f"{self.base}/s?keyword={quote_plus(brand)}"]

    def page_url(self, url: str, n: int) -> str:
        return url if n == 1 else f"{url}&currentPage={n}"

    def parse_listing(self, page) -> list[dict]:
        return parse_costco_search([d for _, d in page.captured])


# ---- Lowe's and Chewy (not field-tested) ---------------------------------------
class Lowes(_BrandPageStore):
    name = "lowes"
    currency = "USD"
    base = "https://www.lowes.com"
    directory_urls = ["https://www.lowes.com/sitemap/navigation0.xml", "https://www.lowes.com/sitemap.xml"]
    directory_pattern = re.compile(r"lowes\.com/(?:b|l/shop|brand)/([a-z0-9-]+)/?$", re.IGNORECASE)
    page_param = "offset"
    page_offset = 24
    listing_browser = True

    def parse_listing(self, page) -> list[dict]:
        data = [script_json(page.text, "__PRELOADED_STATE__"), *[d for _, d in page.captured]]
        m = re.search(r"window\.__PRELOADED_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", page.text, re.DOTALL)
        if m:
            try:
                data.append(json.loads(m.group(1)))
            except ValueError:
                pass
        rows = walk_listing(data, self.base, ("omniItemId", "itemNumber", "productId"), "/pd/")
        return rows or _links(page.text, self.base, re.compile(r"/pd/[^\"'?#]*?/(\d{6,12})"))

    def get(self, url: str, **kw):
        kw.setdefault("prefer_browser", True)
        return super().get(url, **kw)


class Chewy(_BrandPageStore):
    name = "chewy"
    currency = "USD"
    base = "https://www.chewy.com"
    directory_urls = ["https://www.chewy.com/sitemap.xml"]
    directory_pattern = re.compile(r"chewy\.com/brands/([a-z0-9-]+?)-\d+/?$", re.IGNORECASE)
    listing_browser = True

    def parse_listing(self, page) -> list[dict]:
        data = [script_json(page.text, "__NEXT_DATA__"), *[d for _, d in page.captured]]
        rows = walk_listing(data, self.base, ("partNumber", "catalogEntryId", "productId", "id"), "/dp/")
        return rows or _links(page.text, self.base, re.compile(r"/[^\"'?#]+/dp/(\d+)"))

    def get(self, url: str, **kw):
        kw.setdefault("prefer_browser", True)
        return super().get(url, **kw)


def _links(html: str, base: str, pattern: re.Pattern) -> list[dict]:
    """Last resort: product links on the page (ids and URLs only; details come from the product page)."""
    out, seen = [], set()
    for m in pattern.finditer(html or ""):
        pid = m.group(1)
        if pid in seen:
            continue
        seen.add(pid)
        path = m.group(0)
        out.append({"product_id": pid, "url": path if path.startswith("http") else base + path,
                    "title": None, "brand": None})
    return out
