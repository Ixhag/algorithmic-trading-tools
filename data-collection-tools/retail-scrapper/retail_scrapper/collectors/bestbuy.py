"""Best Buy US (official API) and Best Buy Canada (the JSON feeds its website uses).

Best Buy US: Best Buy runs a free developer API (developer.bestbuy.com) with product and
review data, so nothing is scraped. Put the key in .env as BESTBUY_API_KEY. Without a key
this store is skipped and the report's coverage table shows zero pages for it.
  Products API: price, sale price, rating, review count, online availability and UPC for
                every product of a manufacturer, 100 per page.
  Reviews API:  every review for a SKU, newest first, 100 per page.

Best Buy Canada has no public API. Its website loads search results and reviews from JSON
feeds on bestbuy.ca; those are read first, with the rendered page (and its schema.org data)
as the fallback. Those feeds aren't documented and can change: check them with
`run.bat diagnose bestbuy_ca Logitech`.
"""

from __future__ import annotations

import re
from urllib.parse import quote, quote_plus, urljoin

from ..parsing import first, norm_date, to_float, walk
from .base import Retailer, is_seller_brand
from .generic import _JsonLdRetailer, generic_reviews

API = "https://api.bestbuy.com/v1"
PRODUCT_FIELDS = ("sku,name,manufacturer,upc,salePrice,regularPrice,customerReviewAverage,"
                  "customerReviewCount,onlineAvailability,url")
REVIEW_FIELDS = "id,sku,rating,title,comment,submissionTime"


class BestBuyUS(Retailer):
    name = "bestbuy"
    currency = "USD"

    def _key(self) -> str | None:
        return self.cfg.bestbuy_api_key or None

    def search(self, brand: str, page: int = 1) -> list[dict]:
        if is_seller_brand(brand) or not self._key():
            if not self._key() and page == 1:
                self.f.log.append({"run_ts": self.run_ts, "retailer": self.name, "url": "(no API key)",
                                   "status": 0, "method": "api", "ok": False,
                                   "note": "set BESTBUY_API_KEY in .env (free at developer.bestbuy.com)"})
            return []
        # Match manufacturers starting with the brand's first word, then keep exact brand
        # matches (e.g. "Hamilton*" -> "Hamilton Beach"); the API has no fuzzy brand filter.
        stem = re.split(r"[\s.]+", brand.strip())[0] or brand
        url = (f"{API}/products(manufacturer={quote(stem)}*)?apiKey={self._key()}&format=json"
               f"&pageSize=100&page={page}&show={PRODUCT_FIELDS}")
        data = self.get_json(url)
        if not data or page > int(data.get("totalPages") or 0):
            return []
        return parse_products(data)

    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        row = {k: listing.get(k) for k in ("title", "brand", "upc", "price", "list_price",
                                           "rating", "review_count", "in_stock")}
        row.update({"product_id": listing["product_id"], "url": listing.get("url"), "currency": self.currency,
                    "rank": None, "rank_category": None, "bought_recently": None})
        reviews: list[dict] = []
        for n in range(1, (self.review_page_cap() if self.want_reviews else 0) + 1):
            url = (f"{API}/reviews(sku={listing['product_id']})?apiKey={self._key()}&format=json"
                   f"&pageSize=100&page={n}&sort=submissionTime.dsc&show={REVIEW_FIELDS}")
            data = self.get_json(url)
            if not data:
                break
            batch = parse_reviews(data)
            reviews += batch
            if n >= int(data.get("totalPages") or 0) or not self.keep_paging(batch, len(reviews)):
                break
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return row, reviews


def parse_products(data: dict) -> list[dict]:
    out = []
    for p in data.get("products") or []:
        if p.get("sku") is None:
            continue
        out.append({
            "product_id": str(p["sku"]),
            "url": p.get("url"),
            "title": p.get("name"),
            "brand": p.get("manufacturer"),
            "upc": p.get("upc"),
            "price": to_float(p.get("salePrice")),
            "list_price": to_float(p.get("regularPrice")),
            "rating": to_float(p.get("customerReviewAverage")),
            "review_count": int(p.get("customerReviewCount") or 0),
            "in_stock": p.get("onlineAvailability"),
            "bought_recently": None,
        })
    return out


def parse_reviews(data: dict) -> list[dict]:
    out = []
    for r in data.get("reviews") or []:   # reviewer names are deliberately not stored
        out.append({
            "review_id": str(r.get("id")),
            "review_date": norm_date(r.get("submissionTime")),
            "rating": to_float(r.get("rating")),
            "title": r.get("title"),
            "body": r.get("comment"),
            "verified": None,
            "incentivized": None,
            "syndicated_from": None,
            "helpful_votes": None,
        })
    return out


class BestBuyCA(_JsonLdRetailer):
    name = "bestbuy_ca"
    currency = "CAD"
    base = "https://www.bestbuy.ca"
    search_path = "/en-ca/search?search={q}&page={page}"
    link_pattern = re.compile(r"/en-ca/product/[^\"'?]*?/(\d{6,10})")
    search_wait = 'a[href*="/en-ca/product/"]'

    def search(self, brand: str, page: int = 1) -> list[dict]:
        if is_seller_brand(brand):
            return []
        data = self.get_json(f"{self.base}/api/v2/json/search?query={quote_plus(brand)}"
                             f"&page={page}&pageSize=48&lang=en-CA&sortBy=relevance&sortDir=desc")
        if data:
            return parse_ca_search(data, self.base)
        return super().search(brand, page)   # fall back to the rendered search page

    def more_reviews(self, html: str, product_id: str, sku) -> list[dict]:
        out: list[dict] = []
        for n in range(1, self.review_page_cap() + 1):
            data = self.get_json(f"{self.base}/api/v2/json/reviews/{product_id}?source=all&lang=en-CA"
                                 f"&pageSize=50&page={n}&sortBy=date&sortDir=desc")
            batch = generic_reviews(data) if data else []
            out += batch
            if not self.keep_paging(batch, len(out)):
                break
        return out


def parse_ca_search(data, base: str = "https://www.bestbuy.ca") -> list[dict]:
    out, seen = [], set()
    for d in walk(data):
        sku = d.get("sku")
        if sku is None or not d.get("name") or str(sku) in seen:
            continue
        seen.add(str(sku))
        path = first(d, "productUrl", "url") or f"/en-ca/product/{sku}"
        count = first(d, "customerRatingCount", "ratingCount", "reviewCount")
        out.append({
            "product_id": str(sku),
            "url": urljoin(base, path),
            "title": d.get("name"),
            "brand": first(d, "brandName", "brand", "manufacturer"),
            "price": to_float(first(d, "salePrice", "priceWithoutEhf", "regularPrice")),
            "list_price": to_float(d.get("regularPrice")),
            "rating": to_float(first(d, "customerRating", "rating")),
            "review_count": int(count) if count is not None else None,
            "in_stock": None,
            "bought_recently": None,
        })
    return out
