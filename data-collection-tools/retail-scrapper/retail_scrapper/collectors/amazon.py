"""Amazon (amazon.com and amazon.ca).

Without signing in, Amazon shows a product's rating, rating count, price, Best Sellers
Rank, the "X bought in past month" badge and a handful of reviews (the "top reviews"
plus some recent ones).

The full review list, sorted newest first, needs a signed-in session. This tool never
stores or types a password: run `run.bat amazon-login`, sign in yourself in the Firefox
window that opens, and close it. The session cookies stay in the scraper's browser
profile, and review pages are then read through that profile until Amazon ends the
session (usually weeks or months); the report says when to sign in again.
For history before late 2023, use the free Amazon Reviews 2023 academic dataset.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import quote_plus

from ..config import CACHE
from ..parsing import norm_date, parse_count, soup, to_float
from .base import SELLER_PREFIX, Retailer, is_seller_brand

STAR_FILTERS = ["one_star", "two_star", "three_star", "four_star", "five_star"]
AMAZON_REVIEW_PAGE_LIMIT = 10   # Amazon serves at most 10 review pages (100 reviews) per sort/filter


class Amazon(Retailer):
    name = "amazon"
    domain = "www.amazon.com"
    currency = "USD"

    def search(self, brand: str, page: int = 1) -> list[dict]:
        if is_seller_brand(brand):   # everything one Amazon seller sells (e.g. Hour Loop)
            url = f"https://{self.domain}/s?me={quote_plus(brand[len(SELLER_PREFIX):])}&page={page}"
        else:
            url = f"https://{self.domain}/s?k={quote_plus(brand)}&page={page}"
        res = self.get(url, wait_for='div[data-component-type="s-search-result"]')
        if res.blocked:
            return []
        return parse_search(res.text, self.domain)

    # amazon.com shows no price to a visitor whose "Deliver to" is outside the US. Plain requests
    # from Canada get "Deliver to: Canada", so once that's seen, product pages are read through
    # the browser profile, whose delivery address you set once (see `amazon-login`).
    _via_browser: dict = {}
    _warned: set = set()
    _fixed_list: dict = {}       # per site: products whose review list repeated instead of paging

    def product(self, listing: dict) -> tuple[dict | None, list[dict]]:
        url = f"https://{self.domain}/dp/{listing['product_id']}"
        if Amazon._via_browser.get(self.domain):
            page = self.get(url, prefer_browser="lite")
        else:
            page = self.get(url, wait_for="#productTitle")
            if not page.blocked and self.needs_us_address(page.text):
                Amazon._via_browser[self.domain] = True
                page = self.get(url, prefer_browser="lite")
        if page.blocked:
            return None, []
        if self.needs_us_address(page.text) and self.domain not in Amazon._warned:
            Amazon._warned.add(self.domain)
            print(f"  {self.domain}: 'Deliver to' is outside the US, so Amazon shows no prices. Run "
                  f"`run.bat amazon-login`, click 'Deliver to' at the top and enter a US ZIP code once.")
        prod = parse_product(page.text)
        prod.update({"product_id": listing["product_id"], "url": url, "currency": self.currency})
        reviews = parse_reviews(page.text)
        if not self.want_reviews:                # periodic detail refresh only (UPC, rank)
            return prod, []
        if session_status(self.domain, self._profile()) == "active":
            # Keep the reviews the product page itself showed too: its "top reviews" differ
            # from the newest-first list, and Amazon now serves only a handful per list.
            seen = set()
            merged = []
            page_reviews = [rv for rv in reviews
                            if not (self.cutoff and rv.get("review_date") and rv["review_date"] < self.cutoff)]
            for rv in self.signed_in_reviews(listing["product_id"]) + page_reviews:
                if rv["review_id"] not in seen:
                    seen.add(rv["review_id"])
                    merged.append(rv)
            reviews = merged
        if self.cfg.max_reviews_per_product:
            reviews = reviews[: self.cfg.max_reviews_per_product]
        return prod, reviews

    def needs_us_address(self, html: str) -> bool:
        """amazon.com page delivering outside the US (no buy box, no price)."""
        if self.domain != "www.amazon.com":
            return False
        m = re.search(r'id="glow-ingress-line2"[^>]*>\s*([^<]+?)\s*<', html or "")
        return bool(m) and not re.search(r"\b\d{5}\b", m.group(1))

    def _profile(self) -> str | None:
        """Browser profile in use: Amazon sign-ins live in one profile, so status is per profile."""
        browser = getattr(self.f, "browser", None)
        return browser.profile_name() if hasattr(browser, "profile_name") else None

    def signed_in_reviews(self, asin: str) -> list[dict]:
        """Every review since the cutoff, read through the signed-in browser profile.

        Amazon only serves 10 pages per sort, so when the newest-first list runs out
        before reaching the cutoff, each star rating is read separately (10 pages each),
        which reaches about five times further back.
        """
        out: list[dict] = []
        seen: set = set()
        self._repeating = False
        # Once page 2 has repeated page 1 on three products, Amazon isn't paging the list this
        # run: stop asking for page 2 (one wasted page load per product).
        fixed = Amazon._fixed_list.get(self.domain, 0) >= 3
        reached_cutoff = self._read_filter(asin, None, out, seen, max_pages=1 if fixed else None)
        if fixed:
            self._repeating, reached_cutoff = True, True if reached_cutoff is False else reached_cutoff
        elif self._repeating:
            Amazon._fixed_list[self.domain] = Amazon._fixed_list.get(self.domain, 0) + 1
        more_expected = self.expected_new is None or self.expected_new > len(out)
        if reached_cutoff is False or (self._repeating and more_expected):
            # Page limit reached, or the list doesn't page at all (Amazon now shows a fixed set
            # of reviews per list): each star filter shows a different set.
            for star in STAR_FILTERS:
                if self._read_filter(asin, star, out, seen, max_pages=1 if self._repeating else None) is None:
                    break                      # session ended
        return out

    def _read_filter(self, asin: str, star: str | None, out: list, seen: set,
                     max_pages: int | None = None) -> bool | None:
        """Read one newest-first list. True = reached the cutoff or the end, False = page limit, None = signed out."""
        flt = f"&filterByStar={star}" if star else ""
        limit = min(AMAZON_REVIEW_PAGE_LIMIT, self.review_page_cap(), max_pages or AMAZON_REVIEW_PAGE_LIMIT)
        for n in range(1, limit + 1):
            url = (f"https://{self.domain}/product-reviews/{asin}/"
                   f"?sortBy=recent&reviewerType=all_reviews{flt}&pageNumber={n}")
            page = self.get(url, prefer_browser="lite")      # the reviews are in the page's HTML
            if page.blocked:
                return True
            if is_signin_page(page.text):
                set_session_status(self.domain, "expired", self._profile())
                self.f.log.append({"run_ts": self.run_ts, "retailer": self.name, "url": url, "status": 0,
                                   "method": "browser", "ok": False, "note": "amazon sign-in expired"})
                return None
            page_reviews = parse_reviews(page.text)
            batch = [r for r in page_reviews if r["review_id"] not in seen]
            seen.update(r["review_id"] for r in batch)
            out += batch
            if page_reviews and not batch:
                self._repeating = True
                # The page shows only reviews already read: Amazon isn't serving the paged list
                # (it shows the same "top reviews" on every page). Further pages would repeat them.
                self.f.log.append({"run_ts": self.run_ts, "retailer": self.name, "url": url, "status": 200,
                                   "method": "browser", "ok": True,
                                   "note": "review pages repeat the same reviews; stopped paging"})
                return True
            if not self.keep_paging(page_reviews, len(out)):
                return True
        return False


class AmazonCA(Amazon):
    name = "amazon_ca"
    domain = "www.amazon.ca"
    currency = "CAD"


SESSION_FILE = CACHE / "amazon_session.json"


def _session_key(domain: str, profile: str | None) -> str:
    return f"{domain} [{profile}]" if profile else domain


def session_status(domain: str, profile: str | None = None) -> str | None:
    """'active', 'expired' or None (never signed in) for an Amazon site in one browser profile.
    Each profile (Camoufox's, the Playwright fallback's) keeps its own sign-in."""
    if not SESSION_FILE.exists():
        return None
    return json.loads(SESSION_FILE.read_text()).get(_session_key(domain, profile), {}).get("status")


def set_session_status(domain: str, status: str, profile: str | None = None) -> None:
    data = json.loads(SESSION_FILE.read_text()) if SESSION_FILE.exists() else {}
    data[_session_key(domain, profile)] = {"status": status, "ts": datetime.now().isoformat(timespec="seconds")}
    SESSION_FILE.write_text(json.dumps(data, indent=1))


def is_signin_page(html: str) -> bool:
    """True when Amazon sent us to its sign-in form (or a guest page) instead of reviews."""
    low = html.lower()
    if 'data-hook="review"' in low:
        return False
    return 'name="signin"' in low or 'id="ap_email"' in low or not is_signed_in(html)


def is_signed_in(html: str) -> bool:
    """Amazon's header says 'Hello, sign in' to guests and 'Hello, <name>' to members."""
    s = soup(html)
    el = s.select_one("#nav-link-accountList-nav-line-1, #nav-link-accountList span")
    text = el.get_text(" ", strip=True).lower() if el else ""
    return bool(text) and "sign in" not in text


def parse_search(html: str, domain: str = "www.amazon.com") -> list[dict]:
    out = []
    for div in soup(html).select('div[data-component-type="s-search-result"][data-asin]'):
        asin = div.get("data-asin")
        if not asin:
            continue
        if div.select_one(".puis-sponsored-label-text, .s-sponsored-label-text"):
            continue  # skip ads; they are often other brands
        h2 = div.select_one("h2")
        title = h2.get_text(" ", strip=True) if h2 else None
        brand_el = div.select_one("h2 + div span.a-size-base-plus, .s-line-clamp-1 span.a-size-base-plus")
        price = div.select_one(".a-price:not(.a-text-price) .a-offscreen")
        list_price = div.select_one(".a-price.a-text-price .a-offscreen")
        stars = div.select_one("i[class*='a-icon-star'] .a-icon-alt, span.a-icon-alt")
        count = (div.select_one("a[href*='customerReviews'] span.s-underline-text")
                 or div.select_one("span[aria-label$='ratings']")
                 or div.select_one("a[href*='customerReviews'] span"))
        count_text = (count.get("aria-label") or count.get_text(" ", strip=True)) if count else None
        bought = next((sp.get_text(" ", strip=True) for sp in div.select("span")
                       if "bought in past month" in sp.get_text(" ", strip=True).lower()
                       and len(sp.get_text(strip=True)) < 60), None)
        text = div.get_text(" ", strip=True).lower()
        out.append({
            "product_id": asin,
            "url": f"https://{domain}/dp/{asin}",
            "title": title,
            "brand": brand_el.get_text(strip=True) if brand_el else None,
            "price": to_float(price.get_text() if price else None),
            "list_price": to_float(list_price.get_text() if list_price else None),
            "rating": to_float(stars.get_text() if stars else None),
            "review_count": parse_count(count_text.strip("()")) if count_text else (0 if stars is None else None),
            "in_stock": False if "currently unavailable" in text else None,
            "bought_recently": bought,
        })
    return out


def _detail_value(s, label: str) -> str | None:
    """Value from the product details tables/bullets, e.g. 'Best Sellers Rank', 'UPC'."""
    for row in s.select("#productDetails_detailBullets_sections1 tr, #productDetails_techSpec_section_1 tr"):
        th = row.find("th")
        if th and label.lower() in th.get_text(" ", strip=True).lower():
            td = row.find("td")
            return td.get_text(" ", strip=True) if td else None
    for li in s.select("#detailBullets_feature_div li, #detailBulletsWrapper_feature_div li"):
        text = li.get_text(" ", strip=True)
        if text.lower().startswith(label.lower()):
            return text.split(":", 1)[-1].strip()
    return None


_HISTOGRAM = re.compile(r"(\d{1,3}) percent of reviews have (\d) stars?")


def star_shares(html: str) -> dict:
    """Share of ratings at each star level (pct_5 ... pct_1, 0-100) from the histogram on the
    product page. With the rating count, two snapshots give the average star of the ratings
    added in between, which moves long before the cumulative average does."""
    out = {}
    for pct, star in _HISTOGRAM.findall(html or ""):
        out.setdefault(f"pct_{star}", int(pct))
    return out if len(out) == 5 else {}


def bought_number(text) -> int | None:
    """'2K+ bought in past month' -> 2000 (Amazon's own floor on last month's units)."""
    m = re.search(r"([\d.,]+)\s*([KkMm]?)\+?\s*bought", str(text or ""))
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return int(n * {"k": 1_000, "m": 1_000_000}.get(m.group(2).lower(), 1))


def parse_product(html: str) -> dict:
    s = soup(html)
    title = s.select_one("#productTitle")
    byline = s.select_one("#bylineInfo")
    brand = None
    if byline:
        brand = re.sub(r"^(Visit the|Brand:)\s*", "", byline.get_text(" ", strip=True))
        brand = re.sub(r"\s*Store$", "", brand)
    rating_el = s.select_one('#acrPopover') or s.select_one('[data-hook="rating-out-of-text"]')
    rating = None
    if rating_el:
        rating = to_float(rating_el.get("title") or rating_el.get_text(" ", strip=True))
    count_el = s.select_one("#acrCustomerReviewText")
    price_el = s.select_one(
        "#corePrice_feature_div .a-price .a-offscreen, #corePriceDisplay_desktop_feature_div .a-price .a-offscreen, "
        "#apex_desktop .a-price .a-offscreen"
    )
    list_el = s.select_one("#corePriceDisplay_desktop_feature_div .basisPrice .a-offscreen")
    avail = s.select_one("#availability")
    avail_text = avail.get_text(" ", strip=True).lower() if avail else ""
    bought = s.select_one("#social-proofing-faceout-title-tk_bought")
    rank_text = _detail_value(s, "Best Sellers Rank") or ""
    m = re.search(r"#([\d,]+)\s+in\s+([^(#]+)", rank_text)
    return {
        "title": title.get_text(" ", strip=True) if title else None,
        "brand": brand,
        "upc": _detail_value(s, "UPC"),
        "price": to_float(price_el.get_text() if price_el else None),
        "list_price": to_float(list_el.get_text() if list_el else None),
        "in_stock": None if not avail_text else not ("unavailable" in avail_text or "out of stock" in avail_text),
        "rating": rating,
        "review_count": parse_count(count_el.get_text() if count_el else None),
        "rank": int(m.group(1).replace(",", "")) if m else None,
        "rank_category": m.group(2).strip() if m else None,
        "bought_recently": bought.get_text(" ", strip=True) if bought else None,
        **star_shares(html),
    }


def parse_reviews(html: str) -> list[dict]:
    out = []
    for r in soup(html).select('[data-hook="review"]'):
        star = r.select_one('[data-hook="review-star-rating"], [data-hook="cmps-review-star-rating"]')
        title = r.select_one('[data-hook="review-title"]')
        title_text = None
        if title:
            spans = [sp.get_text(" ", strip=True) for sp in title.find_all("span") if sp.get_text(strip=True)]
            # The title link also contains the star text; the real title is the last span.
            title_text = spans[-1] if spans else title.get_text(" ", strip=True)
        date = r.select_one('[data-hook="review-date"]')
        body = r.select_one('[data-hook="review-body"]')
        helpful = r.select_one('[data-hook="helpful-vote-statement"]')
        helpful_text = helpful.get_text(" ", strip=True) if helpful else ""
        text = r.get_text(" ", strip=True).lower()
        out.append({
            "review_id": r.get("id"),
            "review_date": norm_date(date.get_text(" ", strip=True) if date else None),
            "rating": to_float(star.get_text(" ", strip=True) if star else None),
            "title": title_text,
            "body": body.get_text(" ", strip=True) if body else None,
            "verified": r.select_one('[data-hook="avp-badge"]') is not None,
            "incentivized": "vine customer review" in text or "free product" in text,
            "helpful_votes": 1 if helpful_text.lower().startswith("one person") else parse_count(helpful_text),
        })
    return out

