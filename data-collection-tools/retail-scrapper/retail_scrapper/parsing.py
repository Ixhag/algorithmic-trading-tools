"""Shared helpers for pulling structured data out of retailer pages.

Most retailers embed machine-readable product data in the page for search engines
(schema.org JSON-LD) or for their own front-end (__NEXT_DATA__ and similar). Reading
those is far more stable than scraping visible HTML, so collectors try them first.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Iterator

from bs4 import BeautifulSoup
from rapidfuzz import fuzz


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def json_ld(html: str) -> list[dict]:
    """All JSON-LD objects in a page, with @graph containers flattened."""
    out: list[dict] = []
    for tag in soup(html).find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if "@graph" in item and isinstance(item["@graph"], list):
                    stack.extend(item["@graph"])
                out.append(item)
            elif isinstance(item, list):
                stack.extend(item)
    return out


def ld_product(html: str) -> dict | None:
    for item in json_ld(html):
        t = item.get("@type")
        types = t if isinstance(t, list) else [t]
        if "Product" in types or "ProductGroup" in types:
            return item
    return None


def script_json(html: str, script_id: str) -> Any:
    """JSON inside <script id="..."> (e.g. __NEXT_DATA__)."""
    tag = soup(html).find("script", id=script_id)
    if not tag:
        return None
    try:
        return json.loads(tag.string or tag.get_text())
    except (json.JSONDecodeError, TypeError):
        return None


def walk(obj: Any) -> Iterator[dict]:
    """Every dict nested anywhere inside obj."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def first(d: dict | None, *keys: str, default=None):
    """First present, non-empty value among keys (supports dotted paths)."""
    if not d:
        return default
    for key in keys:
        cur: Any = d
        for part in key.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur not in (None, "", []):
            return cur
    return default


def to_float(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"-?\d[\d,]*\.?\d*", str(v))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def parse_count(text) -> int | None:
    """'12,345 ratings' -> 12345; '1K+ bought' -> 1000; '2.5K' -> 2500."""
    if text is None:
        return None
    s = str(text).replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KkMm])?", s)
    if not m:
        return None
    n = float(m.group(1))
    mult = {"k": 1_000, "m": 1_000_000}.get((m.group(2) or "").lower(), 1)
    return int(n * mult)


def norm_date(text) -> str | None:
    """Best-effort ISO date (YYYY-MM-DD) from the many formats retailers use."""
    if text is None:
        return None
    s = str(text).strip()
    m = re.search(r"\d{4}-\d{2}-\d{2}", s)
    if m:
        return m.group(0)
    if re.fullmatch(r"\d{12,13}", s):  # epoch milliseconds
        return datetime.fromtimestamp(int(s) / (1000 if len(s) == 13 else 1), timezone.utc).strftime("%Y-%m-%d")
    m = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4})", s)
    if m:
        for fmt in ("%B %d, %Y", "%b %d, %Y"):
            try:
                return datetime.strptime(m.group(1), fmt).strftime("%Y-%m-%d")
            except ValueError:
                pass
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return None


def brand_matches(brand: str, product_brand: str | None, title: str | None) -> bool:
    """True when a listing really belongs to the brand (not a 'compatible with X' knock-off)."""
    b = brand.lower().strip()
    if product_brand:
        pb = str(product_brand).lower().strip()
        if pb == b or fuzz.ratio(pb, b) >= 90 or pb.startswith(b + " ") or b.startswith(pb + " "):
            return True
        return False
    if title:
        t = str(title).lower().strip()
        if re.match(rf"^{re.escape(b)}\b", t):
            return True
        # 'for Logitech' / 'compatible with Logitech' are accessories by someone else
        if re.search(rf"\b(for|with|fits|compatible)\s+{re.escape(b)}\b", t):
            return False
        return re.search(rf"\b{re.escape(b)}\b", t[:60]) is not None
    return False


def ld_offer(product: dict) -> dict:
    offers = product.get("offers")
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    if isinstance(offers, dict) and offers.get("@type") == "AggregateOffer":
        return {"price": offers.get("lowPrice"), "priceCurrency": offers.get("priceCurrency"),
                "availability": offers.get("availability")}
    return offers or {}


def ld_brand(product: dict) -> str | None:
    b = product.get("brand")
    if isinstance(b, dict):
        return b.get("name")
    if isinstance(b, list) and b:
        return b[0].get("name") if isinstance(b[0], dict) else str(b[0])
    return b


def ld_reviews(product: dict) -> list[dict]:
    revs = product.get("review") or []
    if isinstance(revs, dict):
        revs = [revs]
    out = []
    for r in revs:
        rating = r.get("reviewRating", {})
        out.append({
            "review_id": r.get("@id") or r.get("identifier"),
            "review_date": norm_date(r.get("datePublished")),
            "rating": to_float(rating.get("ratingValue") if isinstance(rating, dict) else rating),
            "title": r.get("name") or r.get("headline"),
            "body": r.get("reviewBody") or r.get("description"),
        })
    return out
