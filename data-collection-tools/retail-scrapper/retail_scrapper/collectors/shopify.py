"""Brands' own Shopify stores (allbirds.com, rhodeskin.com, ...), listed in
reference/shopify_stores.csv.

Every store on Shopify's standard storefront publishes its public catalog as JSON:
  /products.json?limit=250&page=N   every product with every variant's price, sale price
                                    (compare_at_price) and availability; no browser needed
Pages end with an empty list; Shopify caps page * limit at 25,000 products.

Shopify has no built-in reviews, so star ratings and reviews come from each product page:
  - the schema.org JSON-LD most review apps add (rating, review count, a few reviews), read
    with plain HTTP; when the count hasn't grown since the last read, that's all it reads;
  - when it has, the page is opened in the browser and the reviews its review app loads
    (Yotpo, Okendo, Stamped, Judge.me, Loox, Junip, ...) are kept, with "load more" clicks.

A store that isn't on Shopify's standard storefront (headless stores answer /products.json
with 403/404) is noted in the fetch log and skipped for 30 days; such a brand's products are
still collected at the other stores.
"""

from __future__ import annotations

import csv
import json
import threading
from datetime import datetime, timedelta
from urllib.parse import urlparse

from ..config import CACHE, REFERENCE
from ..parsing import to_float
from . import sitemaps
from .base import Retailer, is_seller_brand
from .generic import ld_product_row
from .specialty import MORE, captured_reviews, feed_pages

STORES_FILE = REFERENCE / "shopify_stores.csv"
STATUS_FILE = CACHE / "shopify_status.json"
RECHECK_DAYS = 30
MAX_PAGES = 100                       # 100 x 250 = Shopify's 25,000-product cap
REVIEW_APPS = ("yotpo", "okendo", "stamped", "judge.me", "judgeme", "loox", "junip", "reviews.io",
               "trustpilot", "bazaarvoice", "powerreviews", "reviews")


def load_stores() -> list[dict]:
    """Rows of reference/shopify_stores.csv: ticker, brand, url, notes."""
    if not STORES_FILE.exists():
        return []
    with STORES_FILE.open(encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("url") or "").strip() and (r.get("brand") or "").strip()]
    for r in rows:
        r["url"] = r["url"].strip().rstrip("/")
        if not r["url"].startswith("http"):
            r["url"] = "https://" + r["url"]
    return rows


def parse_products(data, store_url: str) -> list[dict]:
    """One listing row per product from a /products.json page."""
    host = urlparse(store_url).netloc
    out = []
    for p in (data or {}).get("products") or []:
        if not p.get("id") or not p.get("handle"):
            continue
        variants = p.get("variants") or []
        prices = [to_float(v.get("price")) for v in variants if to_float(v.get("price")) is not None]
        compare = [to_float(v.get("compare_at_price")) for v in variants
                   if to_float(v.get("compare_at_price")) is not None]
        avail = [v.get("available") for v in variants if v.get("available") is not None]
        out.append({
            "product_id": f"{host}:{p['id']}",
            "url": f"{store_url}/products/{p['handle']}",
            "title": p.get("title"),
            "brand": p.get("vendor"),
            "price": min(prices) if prices else None,
            "list_price": max(compare) if compare else None,
            "rating": None,
            "review_count": None,          # not in the catalog: read from the product page
            "in_stock": any(avail) if avail else None,
            "oos_share": round(sum(1 for a in avail if not a) / len(avail), 4) if len(avail) > 1 else None,
            "bought_recently": None,
        })
    return out


class Shopify(Retailer):
    """All the Shopify brand stores as one 'store'; each site is paced separately."""
    name = "shopify"
    currency = "USD"
    multi_host = True        # product pages of different stores are read side by side
    _lock = threading.Lock()
    _status_all: dict | None = None

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.stores = load_stores()
        self._currency = {urlparse(r["url"]).netloc: (r.get("currency") or "USD").strip() or "USD"
                          for r in self.stores}
        with Shopify._lock:                  # one status record shared by every lane of the run
            if Shopify._status_all is None:
                Shopify._status_all = json.loads(STATUS_FILE.read_text()) if STATUS_FILE.exists() else {}
        self._status = Shopify._status_all

    # -- which stores sell this brand -----------------------------------------
    def stores_for(self, brand: str) -> list[dict]:
        if is_seller_brand(brand):
            return []
        key = sitemaps.norm(brand)
        return [s for s in self.stores if sitemaps.norm(s["brand"]) == key and self._usable(s["url"])]

    def _usable(self, url: str) -> bool:
        st = self._status.get(url)
        if not st or st.get("shopify", True):
            return True
        return datetime.fromisoformat(st["ts"]) < datetime.now() - timedelta(days=RECHECK_DAYS)

    def _mark(self, url: str, shopify: bool, note: str = "") -> None:
        with Shopify._lock:
            self._status[url] = {"shopify": shopify, "ts": datetime.now().isoformat(timespec="seconds"), "note": note}
            STATUS_FILE.write_text(json.dumps(self._status, indent=1))
        if not shopify:
            self.f.log.append({"run_ts": self.run_ts, "retailer": self.name, "url": url, "status": 0,
                               "method": "json", "ok": False,
                               "note": f"not a standard Shopify store ({note}); skipped for {RECHECK_DAYS} days"})

    # -- catalog -------------------------------------------------------------
    def _catalog_page(self, store_url: str, n: int) -> list[dict] | None:
        data = self.get_json(f"{store_url}/products.json?limit=250&page={n}")
        if not isinstance(data, dict) or "products" not in data:
            return None
        return parse_products(data, store_url)

    def search(self, brand: str, page: int = 1) -> list[dict]:
        out = []
        for s in self.stores_for(brand):
            rows = self._catalog_page(s["url"], page)
            if rows is None:
                if page == 1:
                    self._mark(s["url"], False, "/products.json unavailable")
                continue
            if page == 1:
                self._mark(s["url"], True)
            out += rows
        return out

    def search_all(self, brand: str) -> list[dict]:
        out, seen = [], set()
        for s in self.stores_for(brand):
            for n in range(1, MAX_PAGES + 1):
                rows = self._catalog_page(s["url"], n)
                if rows is None:
                    if n == 1:
                        self._mark(s["url"], False, "/products.json unavailable")
                    break
                if n == 1:
                    self._mark(s["url"], True)
                new = [r for r in rows if r["product_id"] not in seen]
                if not new:
                    break
                seen.update(r["product_id"] for r in new)
                out += new
        return out

    # -- product pages -------------------------------------------------------
    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        url = listing["url"]
        first = None
        if self.want_reviews and self.known_count is None:
            # Never read before: open it in the browser right away (one request, not two).
            first = self.get(url, capture=REVIEW_APPS, more=MORE, more_clicks=self.cfg.target_review_clicks)
            if first.blocked:
                first = None
        page = first or self.get(url)
        if page.blocked:
            return None, []
        row = ld_product_row(page.text)
        ld_revs = row.pop("_ld_reviews", []) or []
        row.pop("_sku", None)
        row.update({"product_id": listing["product_id"], "url": url})
        row["currency"] = row.get("currency") or self._currency.get(urlparse(url).netloc, self.currency)
        for k in ("price", "list_price", "in_stock"):        # the catalog's figures are exact
            if listing.get(k) is not None:
                row[k] = listing[k]
        count = row.get("review_count")
        if not self.want_reviews or (self.known_count is not None and count is not None
                                     and count <= self.known_count):
            return row, []                                    # no new ratings: no browser needed
        new = (count - self.known_count) if (count is not None and self.known_count is not None) else None
        clicks = self.cfg.target_review_clicks if new is None else min(self.cfg.target_review_clicks,
                                                                       max(1, -(-new // 5)))
        bpage = first or self.get(url, capture=REVIEW_APPS, more=MORE, more_clicks=clicks)
        extra = [{"Rating": r.get("rating"), "ReviewText": r.get("body"), "Title": r.get("title"),
                  "SubmissionTime": r.get("review_date"), "Id": r.get("review_id")} for r in ld_revs]
        src = bpage if not bpage.blocked else page
        reviews = captured_reviews(src, self.cutoff, extra + feed_pages(self, src, self.cutoff))
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return row, reviews
