"""Walmart (walmart.com).

Walmart pages are built with Next.js, so listings, product details and reviews all sit in
a <script id="__NEXT_DATA__"> JSON blob, which plain HTTP returns without a browser.

Walmart's robots.txt disallows its search pages (/search), so products are found from its
brand pages (/c/brand/<slug>), which Walmart lists in sitemap_brndshp_brand.xml. Product
pages (/ip/...) and review pages (/reviews/product/...) are allowed.

Walmart's bot protection is the strictest of the stores: the adaptive wait backs off by
itself when it pushes back, and the browser is the fallback when a plain request is refused.
"""

from __future__ import annotations

import threading
import re

from ..parsing import first, norm_date, script_json, to_float, walk
from . import sitemaps
from .base import Retailer, is_seller_brand

BRAND_SITEMAPS = ["https://www.walmart.com/sitemap_brndshp_brand.xml"]
BRAND_PAGE = re.compile(r"walmart\.com/c/brand/([a-z0-9-]+)", re.IGNORECASE)


_PAGES_LOCK = threading.Lock()

class Walmart(Retailer):
    name = "walmart"
    currency = "USD"
    base = "https://www.walmart.com"
    _pages: dict | None = None

    def brand_urls(self, brand: str) -> list[str]:
        """Walmart brand pages for a brand, from the sitemap; the guessed /c/brand/<slug> otherwise."""
        with _PAGES_LOCK:                 # lanes share one download of the brand-page list
            if Walmart._pages is None:
                Walmart._pages = sitemaps.load_pages(
                    self.name, lambda u: self.f.get_text(u, self.name, run_ts=self.run_ts),
                    BRAND_SITEMAPS, BRAND_PAGE, log=lambda *a: None)
        found = sitemaps.match(Walmart._pages, brand)
        return found or [f"{self.base}/c/brand/{sitemaps.slugify(brand)}"]

    @staticmethod
    def page_url(url: str, n: int) -> str:
        return url if n == 1 else f"{url}?page={n}"

    def listing_page(self, url: str) -> list[dict]:
        res = self.get(url)
        if res.blocked:
            return []
        return parse_search(res.text, self.base)

    def search(self, brand: str, page: int = 1) -> list[dict]:
        if is_seller_brand(brand):
            return []   # Amazon seller IDs mean nothing at Walmart
        return self.listing_page(self.page_url(self.brand_urls(brand)[0], page))

    def search_all(self, brand: str) -> list[dict]:
        if is_seller_brand(brand):
            return []
        return self.search_pages(brand, self.brand_urls(brand), self.page_url)

    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        url = listing["url"]
        page = self.get(url)
        if page.blocked:
            return None, []
        prod = parse_product(page.text)
        prod.update({"product_id": listing["product_id"], "url": url, "currency": self.currency})
        reviews: list[dict] = []
        for n in range(1, (self.review_page_cap() if self.want_reviews else 0) + 1):
            rpage = self.get(f"{self.base}/reviews/product/{listing['product_id']}?sort=submission-desc&page={n}")
            if rpage.blocked:
                break
            batch = [r for r in parse_reviews(rpage.text) if r["review_id"] not in {x["review_id"] for x in reviews}]
            reviews += batch
            if not self.keep_paging(batch, len(reviews)):
                break
        if not reviews and self.want_reviews:
            reviews = parse_reviews(page.text)    # the first reviews are on the product page itself
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return prod, reviews


def parse_search(html: str, base: str = "https://www.walmart.com") -> list[dict]:
    data = script_json(html, "__NEXT_DATA__")
    out, seen = [], set()
    for d in walk(data):
        item_id = d.get("usItemId")
        if not item_id or item_id in seen or not d.get("name"):
            continue
        seen.add(item_id)
        path = d.get("canonicalUrl") or f"/ip/{item_id}"
        price_info = d.get("priceInfo") or {}
        avail = str(first(d, "availabilityStatusV2.value", "availabilityStatus", default="") or "").upper()
        count = first(d, "numberOfReviews", "numberOfRatings")
        out.append({
            "product_id": str(item_id),
            "url": path if path.startswith("http") else base + path.split("?")[0],
            "title": d.get("name"),
            "brand": d.get("brand"),
            "price": to_float(first(price_info, "currentPrice.price", "linePrice", "itemPrice",
                                    "currentPrice.priceString") or d.get("price")),
            "list_price": to_float(first(price_info, "wasPrice.price", "wasPrice", "listPrice.price")),
            "rating": to_float(first(d, "averageRating", "rating.averageRating")),
            "review_count": int(count) if count is not None else None,
            "in_stock": None if not avail else avail == "IN_STOCK",
            "bought_recently": None,
        })
    return out


def _product_node(data) -> dict | None:
    """The main product object: has usItemId plus a name and price/review info."""
    best = None
    for d in walk(data):
        if d.get("usItemId") and d.get("name") and ("priceInfo" in d or "averageRating" in d):
            if best is None or len(d) > len(best):
                best = d
    return best


def parse_product(html: str) -> dict:
    data = script_json(html, "__NEXT_DATA__")
    p = _product_node(data) or {}
    price_info = p.get("priceInfo") or {}
    avail = str(first(p, "availabilityStatus", default="") or "").upper()
    return {
        "title": p.get("name"),
        "brand": p.get("brand"),
        "upc": first(p, "upc", "gtin13"),
        "price": to_float(first(price_info, "currentPrice.price", "currentPrice.priceString")),
        "list_price": to_float(first(price_info, "wasPrice.price", "listPrice.price")),
        "in_stock": None if not avail else avail == "IN_STOCK",
        "rating": to_float(p.get("averageRating")),
        "review_count": int(p["numberOfReviews"]) if p.get("numberOfReviews") is not None else None,
        "rank": None,
        "rank_category": None,
        "bought_recently": None,
    }


def parse_reviews(html: str) -> list[dict]:
    data = script_json(html, "__NEXT_DATA__")
    out, seen = [], set()
    for d in walk(data):
        rid = d.get("reviewId")
        if not rid or rid in seen or ("reviewText" not in d and "reviewTitle" not in d):
            continue
        seen.add(rid)
        badges = " ".join(str(b.get("id", b)) for b in (d.get("badges") or []) if b).lower()
        synd = d.get("syndicationSource")
        out.append({
            "review_id": str(rid),
            "review_date": norm_date(d.get("reviewSubmissionTime")),
            "rating": to_float(d.get("rating")),
            "title": d.get("reviewTitle"),
            "body": d.get("reviewText"),
            "verified": "verified" in badges,
            "incentivized": "incentivized" in badges or "sampling" in badges,
            "syndicated_from": (synd.get("name") if isinstance(synd, dict) else synd) or None,
            "helpful_votes": d.get("positiveFeedback"),
        })
    return out
