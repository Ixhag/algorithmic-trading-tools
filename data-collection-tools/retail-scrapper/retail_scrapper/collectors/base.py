"""Common interface every retailer collector implements."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..config import Config
from ..fetch import Fetcher

# Safety stops so a site that keeps returning pages can't loop forever.
MAX_SEARCH_PAGES_HARD = 100
MAX_REVIEW_PAGES_HARD = 2000

SELLER_PREFIX = "amazon-seller:"   # a "brand" that means "everything this Amazon seller sells"


def is_seller_brand(brand: str) -> bool:
    return str(brand).lower().startswith(SELLER_PREFIX)


class Retailer(ABC):
    name: str = ""
    currency: str = "USD"

    def __init__(self, fetcher: Fetcher, cfg: Config, run_ts: str = ""):
        self.f = fetcher
        self.cfg = cfg
        self.run_ts = run_ts
        # Reviews older than this date (YYYY-MM-DD) were already collected, so review
        # paging stops once it reaches them. Set per product by the collection loop.
        self.cutoff: str | None = None
        # Whether this product read should include reviews (False = only a periodic refresh
        # of details like UPC), and roughly how many new ratings the listing showed.
        self.want_reviews: bool = True
        self.expected_new: int | None = None
        # Review count saved from the last read (None if never read), for stores whose listings
        # don't show review counts (Shopify brand stores) and must check the product page.
        self.known_count: int | None = None

    @abstractmethod
    def search(self, brand: str, page: int = 1) -> list[dict]:
        """One page of search results for a brand. Each listing has product_id, url,
        title, brand (if shown) and, where the store shows them, price, list_price,
        rating, review_count, in_stock and bought_recently."""

    @abstractmethod
    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        """Fetch one product page plus its new reviews. Returns (product row, reviews)."""

    # Helpers -----------------------------------------------------------------
    def search_all(self, brand: str) -> list[dict]:
        """Every page of search results, until a page adds nothing new."""
        cap = self.cfg.max_search_pages or MAX_SEARCH_PAGES_HARD
        out: list[dict] = []
        seen: set[str] = set()
        for page in range(1, min(cap, MAX_SEARCH_PAGES_HARD) + 1):
            batch = [x for x in self.search(brand, page) if x["product_id"] not in seen]
            if not batch:
                break
            seen.update(x["product_id"] for x in batch)
            out += batch
        return out

    def search_pages(self, brand: str, urls: list[str], page_url) -> list[dict]:
        """Every page of several listing pages (e.g. a brand's brand pages), until each adds
        nothing new. `page_url(url, n)` builds page n of a listing."""
        cap = min(self.cfg.max_search_pages or MAX_SEARCH_PAGES_HARD, MAX_SEARCH_PAGES_HARD)
        out: list[dict] = []
        seen: set[str] = set()
        for url in urls:
            for n in range(1, cap + 1):
                batch = [x for x in self.listing_page(page_url(url, n)) if x["product_id"] not in seen]
                if not batch:
                    break
                seen.update(x["product_id"] for x in batch)
                out += batch
        return out

    def listing_page(self, url: str) -> list[dict]:
        """Products on one listing page (stores that use search_pages implement this)."""
        raise NotImplementedError

    def review_page_cap(self) -> int:
        return min(self.cfg.max_review_pages or MAX_REVIEW_PAGES_HARD, MAX_REVIEW_PAGES_HARD)

    def keep_paging(self, page_reviews: list[dict], total: int) -> bool:
        """Whether to fetch another page of reviews after this one."""
        if not page_reviews:
            return False
        if self.cfg.max_reviews_per_product and total >= self.cfg.max_reviews_per_product:
            return False
        if self.cutoff:
            dates = [r["review_date"] for r in page_reviews if r.get("review_date")]
            if dates and min(dates) < self.cutoff:
                return False
        return True

    def get(self, url: str, **kw):
        return self.f.get(url, self.name, run_ts=self.run_ts, **kw)

    def get_json(self, url: str, **kw):
        return self.f.get_json(url, self.name, run_ts=self.run_ts, **kw)
