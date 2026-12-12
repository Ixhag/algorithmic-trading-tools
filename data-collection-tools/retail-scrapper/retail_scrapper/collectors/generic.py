"""Collectors for Target, Canadian Tire and Shoppers Drug Mart.

Canadian Tire and Shoppers render search results with JavaScript, so search pages go to the
headless browser. Product pages carry schema.org JSON-LD (name, UPC/GTIN, price, stock,
rating, review count, sometimes a few reviews); they are tried with plain HTTP first (fast,
no browser) and opened in the browser only when the data isn't in the plain page.
Fuller review lists come from Bazaarvoice (passkey read from the product page).

Target's robots.txt disallows its search pages and the services behind its pages
(redsky.target.com, r2d2.target.com), so this collector never requests those itself:
  - products are listed from Target's brand pages (/b/<brand>/-/N-<id>, listed in its
    brand sitemap), opened in the browser; the product grid the page loads for itself is read;
  - product details (UPC, rating, rating count) come from the product page's own HTML;
  - reviews are the ones the product page shows, plus "load more" clicks like a reader.
These pages change without notice. If results come back empty, run
`run.bat diagnose <retailer>` and share the saved page from data/debug/.
"""

from __future__ import annotations

import threading
import re
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlsplit, urlunsplit

import html as htmllib

from ..parsing import (first, ld_brand, ld_offer, ld_product, ld_reviews, norm_date, script_json,
                       soup, to_float, walk)
from . import sitemaps
from .base import Retailer, is_seller_brand


def generic_reviews(obj) -> list[dict]:
    """Review rows from any JSON review feed (Bazaarvoice, PowerReviews, Target r2d2, and the
    Shopify review apps: Yotpo, Okendo, Stamped, Judge.me, Loox, Junip, ...)."""
    out, seen = [], set()
    for d in walk(obj):
        if isinstance(d.get("details"), dict) and isinstance(d.get("metrics"), dict) and d.get("review_id"):
            # PowerReviews (Ulta, ...): text in details, stars in metrics, date in ms since 1970
            det, met = d["details"], d["metrics"]
            rid = str(d["review_id"])
            if rid in seen or met.get("rating") is None:
                continue
            seen.add(rid)
            bl = " ".join(map(str, (d.get("badges") or {}).keys() if isinstance(d.get("badges"), dict)
                              else d.get("badges") or [])).lower()
            out.append({
                "review_id": rid,
                "review_date": norm_date(det.get("created_date")),
                "rating": to_float(met.get("rating")),
                "title": det.get("headline"),
                "body": det.get("comments"),
                "verified": "verified" in bl,
                "incentivized": "incentivized" in bl or "sampling" in bl,
                "syndicated_from": (d.get("syndication") or {}).get("source") if isinstance(d.get("syndication"), dict) else None,
                "helpful_votes": met.get("helpful_votes"),
            })
            continue
        rating = first(d, "Rating", "rating", "rating.value", "overallRating", "score", "reviewRating", "stars")
        text = first(d, "ReviewText", "reviewText", "text", "body", "Text", "comment", "content", "reviewMessage")
        if rating is None or text is None or isinstance(text, (dict, list)):
            continue
        if isinstance(rating, dict):                   # e.g. Target's {"value": 4}
            rating = first(rating, "value", "rating", "score")
        if isinstance(rating, (dict, list)) or to_float(rating) is None or not 0 < to_float(rating) <= 5:
            continue                                   # not a star rating (e.g. a relevance score)
        rid = str(first(d, "Id", "id", "reviewId", "review_id", default="") or "")
        key = rid or (str(text)[:80], str(rating))
        if key in seen:
            continue
        seen.add(key)
        badges = " ".join(map(str, d.get("BadgesOrder") or d.get("badges") or [])).lower()
        synd = first(d, "SyndicationSource.Name", "syndicationSource.name", "syndication_source")
        out.append({
            "review_id": rid or None,
            "review_date": norm_date(first(d, "SubmissionTime", "submissionTime", "submitted_at", "submittedAt",
                                           "date", "reviewDate", "created_at", "createdAt", "dateCreated",
                                           "published_at")),
            "rating": to_float(rating),
            "title": first(d, "Title", "title", "headline", "reviewTitle"),
            "body": str(text),
            "verified": "verified" in badges or bool(first(d, "is_verified", "isVerified", "verified_buyer",
                                                            "verifiedBuyer", default=False)),
            "incentivized": "incentivized" in badges or bool(first(d, "is_incentivized", "IncentivizedReview", default=False)),
            "syndicated_from": synd if d.get("IsSyndicated", True) else None,
            "helpful_votes": first(d, "TotalPositiveFeedbackCount", "helpfulVotes", "helpful_votes"),
        })
    return out


FEED_PAGE_LIMIT = 50      # safety stop: 50 requests per product per feed (5,000 Bazaarvoice reviews)


def _with_params(url: str, **changes) -> str:
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in changes]
    q += [(k, str(v)) for k, v in changes.items()]
    return urlunsplit(parts._replace(query=urlencode(q)))


def _oldest(reviews: list[dict]) -> str | None:
    dates = [r["review_date"] for r in reviews if r.get("review_date")]
    return min(dates) if dates else None


def feed_pages(r, page, cutoff: str | None) -> list:
    """More reviews straight from the review feed the page itself used, 100 at a time
    (Bazaarvoice) or 25 at a time (PowerReviews), newest first, back to `cutoff`. The page only
    asks for 6-10 per "load more" click, so this replaces the clicking. Returns the raw feed
    pages, for captured_reviews() to read."""
    for url, _ in page.captured or []:
        low = url.lower()
        if "bazaarvoice.com" in low and "reviews" in low and "passkey" in low:
            size, kind = 100, "bv"
        elif "powerreviews.com" in low and "/reviews" in low:
            size, kind = 25, "pr"
        elif "r2d2.target.com" in low and "reviews" in low and "reviewedid=" in low:
            size, kind = 50, "r2d2"          # Target's own feed: 8 per page on the site
        else:
            continue
        out = []
        for n in range(FEED_PAGE_LIMIT):
            if kind == "bv":
                nxt = _with_params(url, Limit=size, Offset=n * size, Sort="SubmissionTime:desc")
            elif kind == "pr":
                nxt = _with_params(url, **{"paging.from": n * size, "paging.size": size, "sort": "Newest"})
            else:
                nxt = _with_params(url, page=n, size=size, sortBy="most_recent")
            data = r.get_json(nxt)
            if not data:
                break
            batch = generic_reviews(data)
            out.append(data)
            old = _oldest(batch)
            if kind == "r2d2":
                info = data.get("reviews") or {}
                size = int(info.get("size") or size)       # the feed may serve fewer per page than asked
                if info.get("last_page") or not info.get("results") or (cutoff and old and old < cutoff):
                    break
                continue
            total = data.get("TotalResults") if kind == "bv" else (data.get("paging") or {}).get("total_results")
            if len(batch) < size or (cutoff and old and old < cutoff) or (total and (n + 1) * size >= int(total)):
                break
        return out
    return []


# The review feed a store's product pages call, remembered per store with the product it was
# seen for: (url, product id). Other products' reviews are then read from the same feed with
# their own id, so a product whose listing already gave price, rating and count needs no page
# load at all: a few small JSON requests instead of a 5-6 second browser page.
_FEED_TEMPLATE: dict[str, tuple[str, str]] = {}
_FEED_FAILS: dict[str, int] = {}
FEED_GIVE_UP = 5          # misses in a row before a store goes back to product pages for the run


def _is_review_feed(url: str) -> bool:
    low = url.lower()
    return (("bazaarvoice.com" in low and "reviews" in low and "passkey" in low)
            or ("powerreviews.com" in low and "/reviews" in low)
            or ("r2d2.target.com" in low and "reviews" in low and "reviewedid=" in low))


def learn_feed(r, page, product_id: str) -> None:
    """Remember the review feed this product page used, if the product's id is in its address."""
    pid = str(product_id)
    if len(pid) < 5:
        return
    for url, _ in page.captured or []:
        if _is_review_feed(url) and pid in url:
            _FEED_TEMPLATE[r.name] = (url, pid)
            return


def reviews_from_feed(r, product_id: str) -> list[dict] | None:
    """A product's reviews since the cutoff straight from the store's review feed, or None when
    that isn't possible (no feed seen yet, or the answer isn't clearly about this product: the
    caller then opens the product page as before)."""
    import json as _json
    from types import SimpleNamespace

    tpl = _FEED_TEMPLATE.get(r.name)
    pid = str(product_id)
    if not tpl or len(pid) < 5 or _FEED_FAILS.get(r.name, 0) >= FEED_GIVE_UP:
        return None
    url, seen_for = tpl
    pages = feed_pages(r, SimpleNamespace(captured=[(url.replace(seen_for, pid), None)]), r.cutoff)
    text = _json.dumps(pages)
    # Only trust an answer that names this product and not the one the feed was learned from.
    if not pages or pid not in text or (seen_for != pid and seen_for in text):
        _FEED_FAILS[r.name] = _FEED_FAILS.get(r.name, 0) + 1
        return None
    _FEED_FAILS[r.name] = 0
    out, seen = [], set()
    for data in pages:
        for rv in generic_reviews(data):
            key = rv["review_id"] or (str(rv["body"])[:80], rv["rating"])
            if key in seen or (r.cutoff and rv["review_date"] and rv["review_date"] < r.cutoff):
                continue
            seen.add(key)
            out.append(rv)
    return out


def _listing_is_enough(listing: dict) -> bool:
    return listing.get("price") is not None and listing.get("review_count") is not None


def ld_product_row(html: str) -> dict:
    p = ld_product(html) or {}
    offer = ld_offer(p)
    agg = p.get("aggregateRating") or {}
    avail = str(offer.get("availability") or "").lower()
    was = None                                   # the "was" price shown struck through (Home Depot, ...)
    raw = p.get("offers")
    for o in (raw if isinstance(raw, list) else [raw]):
        spec = (o or {}).get("priceSpecification") if isinstance(o, dict) else None
        for sp in (spec if isinstance(spec, list) else [spec]):
            if isinstance(sp, dict) and "strikethrough" in str(sp.get("priceType", "")).lower():
                was = to_float(sp.get("price"))
    return {
        "title": p.get("name"),
        "brand": ld_brand(p),
        "upc": first(p, "gtin12", "gtin13", "gtin", "gtin14", "upc"),
        "price": to_float(offer.get("price")),
        "list_price": was,
        "currency": offer.get("priceCurrency"),
        "in_stock": None if not avail else ("instock" in avail or "limitedavailability" in avail),
        "rating": to_float(agg.get("ratingValue")),
        "review_count": int(to_float(first(agg, "reviewCount", "ratingCount")) or 0) if agg else None,
        "rank": None,
        "rank_category": None,
        "bought_recently": None,
        "_sku": first(p, "sku", "productID", "mpn"),
        "_ld_reviews": ld_reviews(p),
    }


def find_bazaarvoice_passkey(html: str) -> str | None:
    m = re.search(r'passkey["\']?\s*[:=]\s*["\']([A-Za-z0-9]{20,})["\']', html, re.IGNORECASE)
    return m.group(1) if m else None


_PAGES_LOCK = threading.Lock()

class _JsonLdRetailer(Retailer):
    base = ""
    search_path = ""                     # with {q} and {page} (or {offset})
    page_size = 24                       # results per search page, for offset-style paging
    first_page = 1                       # some sites count pages from 0
    link_pattern: re.Pattern = re.compile(r"$^")
    search_wait: str | None = None

    def search(self, brand: str, page: int = 1) -> list[dict]:
        if is_seller_brand(brand):
            return []   # Amazon seller IDs mean nothing at other stores
        url = self.base + self.search_path.format(q=quote_plus(brand), page=page - 1 + self.first_page,
                                                  offset=(page - 1) * self.page_size)
        res = self.get(url, prefer_browser=True, wait_for=self.search_wait)
        if res.blocked:
            return []
        return self.parse_search(res.text)

    def parse_search(self, html: str) -> list[dict]:
        out, seen = [], set()
        for a in soup(html).find_all("a", href=True):
            m = self.link_pattern.search(a["href"])
            if not m:
                continue
            pid = m.group(1)
            if pid in seen:
                continue
            seen.add(pid)
            title = a.get("aria-label") or a.get_text(" ", strip=True) or None
            out.append({"product_id": pid, "url": urljoin(self.base, a["href"].split("?")[0]),
                        "title": title, "brand": None})
        return out

    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        # Plain HTTP first: the JSON-LD and review passkey are usually in the server's HTML.
        page = self.get(listing["url"])
        row = ld_product_row(page.text) if not page.blocked else {}
        if (not row.get("title") or (self.want_reviews and not find_bazaarvoice_passkey(page.text))) \
                and page.method == "http" and self.cfg.browser_fallback:
            page = self.get(listing["url"], prefer_browser=True)      # data is filled in by JavaScript
            row = ld_product_row(page.text) if not page.blocked else {}
        if page.blocked or not row:
            return None, []
        ld_revs = row.pop("_ld_reviews")
        sku = row.pop("_sku")
        row.update({"product_id": listing["product_id"], "url": listing["url"]})
        row["currency"] = row.get("currency") or self.currency
        if not self.want_reviews:
            return row, []
        reviews = self.more_reviews(page.text, listing["product_id"], sku) or ld_revs
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return row, reviews

    def more_reviews(self, html: str, product_id: str, sku) -> list[dict]:
        return []

    def bazaarvoice(self, html: str, bv_id: str) -> list[dict]:
        key = find_bazaarvoice_passkey(html)
        if not key or not bv_id:
            return []
        out: list[dict] = []
        for n in range(self.review_page_cap()):
            url = ("https://api.bazaarvoice.com/data/reviews.json?apiversion=5.4"
                   f"&passkey={key}&Filter=ProductId:{quote_plus(str(bv_id))}"
                   f"&Sort=SubmissionTime:desc&Limit=100&Offset={n * 100}")
            batch = generic_reviews((self.get_json(url) or {}).get("Results", []))
            out += batch
            if not self.keep_paging(batch, len(out)):
                break
        return out


TARGET_BRAND_SITEMAPS = ["https://www.target.com/sitemap_taxonomy-brand-index.xml.gz"]
TARGET_BRAND_PAGE = re.compile(r"target\.com/b/([a-z0-9-]+)/-/N-[0-9a-z]+", re.IGNORECASE)
TARGET_LISTING = "plp_search_v2"          # the product grid a Target listing page loads
TARGET_REVIEWS = "r2d2.target.com"        # the reviews a Target product page loads
MORE_REVIEWS = r"(load|show)\s*(\d+\s*)?more"


class Target(Retailer):
    name = "target"
    currency = "USD"
    base = "https://www.target.com"
    page_size = 24
    _pages: dict | None = None

    def brand_urls(self, brand: str) -> list[str]:
        with _PAGES_LOCK:                 # lanes share one download of the brand-page list
            if Target._pages is None:
                Target._pages = sitemaps.load_pages(
                    self.name, lambda u: self.f.get_text(u, self.name, run_ts=self.run_ts),
                    TARGET_BRAND_SITEMAPS, TARGET_BRAND_PAGE, log=lambda *a: None)
        return sitemaps.match(Target._pages, brand)

    def page_url(self, url: str, n: int) -> str:
        return url if n == 1 else f"{url}?Nao={(n - 1) * self.page_size}"

    def listing_page(self, url: str) -> list[dict]:
        res = self.get(url, capture=(TARGET_LISTING,))
        if res.blocked:
            return []
        out, seen = [], set()
        for _, data in res.captured:
            for row in parse_target_listing(data):
                if row["product_id"] not in seen:
                    seen.add(row["product_id"])
                    out.append(row)
        return out

    def search(self, brand: str, page: int = 1) -> list[dict]:
        urls = [] if is_seller_brand(brand) else self.brand_urls(brand)
        return self.listing_page(self.page_url(urls[0], page)) if urls else []

    def search_all(self, brand: str) -> list[dict]:
        urls = [] if is_seller_brand(brand) else self.brand_urls(brand)
        return self.search_pages(brand, urls, self.page_url) if urls else []

    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        url = f"{self.base}/p/-/A-{listing['product_id']}"
        if not self.want_reviews:
            page = self.get(url)                                   # details only: plain HTTP
            if page.blocked:
                return None, []
            row = parse_target_product(page.text)
            row.update({"product_id": listing["product_id"], "url": listing.get("url") or url})
            return row, []
        if self.cfg.reviews_via_feed and _listing_is_enough(listing):
            got = reviews_from_feed(self, listing["product_id"])
            if got is not None:
                return {"product_id": listing["product_id"], "url": listing.get("url") or url, "_feed_only": True}, got
        # Reviews: open the page in the browser and keep the review feed it loads (8 reviews);
        # the rest come straight from that feed, 50 at a time, newest first (feed_pages).
        page = self.get(url, capture=(TARGET_REVIEWS,), more=MORE_REVIEWS, more_clicks=0)
        if page.blocked:
            return None, []
        learn_feed(self, page, listing["product_id"])
        row = parse_target_product(page.text)
        row.update({"product_id": listing["product_id"], "url": listing.get("url") or url})
        reviews, seen = [], set()
        for data in [d for _, d in page.captured] + feed_pages(self, page, self.cutoff):
            for rv in generic_reviews(data):
                key = rv["review_id"] or (rv["body"][:80], rv["rating"])
                if key not in seen and not (self.cutoff and rv["review_date"] and rv["review_date"] < self.cutoff):
                    seen.add(key)
                    reviews.append(rv)
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return row, reviews


def _target_price(p: dict) -> dict:
    return p.get("price") or (p.get("parent") or {}).get("price") or {}


def _target_rating(p: dict) -> dict:
    rr = p.get("ratings_and_reviews") or (p.get("parent") or {}).get("ratings_and_reviews") or {}
    return rr.get("statistics") or {}


def parse_target_listing(data) -> list[dict]:
    """Rows from the plp_search_v2 response a Target listing page loads (sponsored slots skipped)."""
    products = first(data or {}, "data.search.products", default=None)
    if products is None:
        products = [d for d in walk(data) if d.get("tcin") and "item" in d]
    out = []
    for p in products or []:
        if p.get("is_sponsored_sku") or not p.get("tcin"):
            continue
        item = p.get("item") or {}
        price = _target_price(p)
        stats = _target_rating(p)
        rating = stats.get("rating") or {}
        count = rating.get("count")
        out.append({
            "product_id": str(p["tcin"]),
            "url": (item.get("enrichment") or {}).get("buy_url"),
            "title": htmllib.unescape((item.get("product_description") or {}).get("title") or "") or None,
            "brand": (item.get("primary_brand") or {}).get("name"),
            "price": to_float(price.get("current_retail") or price.get("formatted_current_price")),
            "list_price": to_float(price.get("reg_retail")),
            "rating": to_float(rating.get("average")),
            "review_count": int(count) if count is not None else 0,
            "in_stock": None,
            "bought_recently": None,
        })
    return out


def _first_match(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text or "")
    return m.group(1) if m else None


def parse_target_product(html: str) -> dict:
    """Product details from a Target product page's __NEXT_DATA__ (no price: Target loads it later)."""
    data = script_json(html, "__NEXT_DATA__") or {}
    core = None
    for d in walk(data):
        if d.get("module_type") == "ProductDetailWebDatasourceCore":
            core = first(d, "module_data.data.product", default=None)
            break
    if core is None:
        core = next((d for d in walk(data) if d.get("tcin") and "ratings_and_reviews" in d and "item" in d), {})
    item = core.get("item") or {}
    rating = (_target_rating(core).get("rating") or {})
    count = rating.get("count")
    return {
        "title": htmllib.unescape((item.get("product_description") or {}).get("title") or "") or None,
        "brand": (item.get("primary_brand") or {}).get("name"),
        "upc": item.get("primary_barcode") or _first_match(r'"primary_barcode":"(\d{8,14})"', html),
        "price": None, "list_price": None, "in_stock": None, "currency": "USD",
        "rating": to_float(rating.get("average")),
        # Star ratings, the same count the listing shows, so new-rating checks compare like with like.
        "review_count": int(count) if count is not None else None,
        "rank": None, "rank_category": None, "bought_recently": None,
    }


class CanadianTire(_JsonLdRetailer):
    name = "canadian_tire"
    currency = "CAD"
    base = "https://www.canadiantire.ca"
    search_path = "/en/search-results.html?q={q}&page={page}"
    link_pattern = re.compile(r"/en/pdp/[^\"']*?-(\d{7}p?)\.html", re.IGNORECASE)
    search_wait = 'a[href*="/en/pdp/"]'

    def more_reviews(self, html: str, product_id: str, sku) -> list[dict]:
        return self.bazaarvoice(html, product_id.upper()) or self.bazaarvoice(html, sku)


class Shoppers(_JsonLdRetailer):
    name = "shoppers"
    currency = "CAD"
    base = "https://www.shoppersdrugmart.ca"
    search_path = "/search?text={q}&page={page}"
    first_page = 0
    link_pattern = re.compile(r"/[^\"'?]+/p/([A-Za-z0-9_]+)")
    search_wait = 'a[href*="/p/"]'

    def more_reviews(self, html: str, product_id: str, sku) -> list[dict]:
        return self.bazaarvoice(html, product_id) or self.bazaarvoice(html, sku)
