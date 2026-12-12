"""Brand pages from a store's published sitemaps (the page lists robots.txt points to).

Walmart and Target block their search pages in robots.txt but publish every brand page in
sitemaps, so collectors find a brand's page here instead of searching:
  Walmart  https://www.walmart.com/sitemap_brndshp_brand.xml          -> /c/brand/<slug>
  Target   https://www.target.com/sitemap_taxonomy-brand-index.xml.gz -> /b/<slug>/-/N-<id>
The list is cached in data/cache/brandpages_<store>.json and refreshed every 30 days.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from ..config import CACHE

REFRESH_DAYS = 30
MAX_SITEMAP_FILES = 400        # safety stop for very large sitemap indexes
MAX_PAGES_PER_BRAND = 6        # a brand can have several brand pages (e.g. e.l.f. face / eyes)

_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.IGNORECASE)


def norm(s: str) -> str:
    """'e.l.f.' -> 'elf', 'Hamilton-Beach' -> 'hamiltonbeach'."""
    return re.sub(r"[^a-z0-9]+", "", str(s).lower().replace("&amp;", "&").replace("&", "and"))


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower().replace("&", "and")).strip("-")


def locs(xml: str) -> list[str]:
    return [u.replace("&amp;", "&") for u in _LOC.findall(xml or "")]


def collect_pages(fetch_text, index_urls: list[str], pattern: re.Pattern, log=print,
                  base: str = "") -> dict[str, list[str]]:
    """{normalized slug: [brand page urls]} from sitemap files (following sitemap indexes) or from
    a plain web page that links to every brand (e.g. Sephora's brands list). For web pages the
    pattern is matched anywhere in the HTML and relative links are completed with `base`."""
    out: dict[str, list[str]] = {}
    queue, seen, files = list(index_urls), set(), 0
    while queue and files < MAX_SITEMAP_FILES:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        text = fetch_text(url)
        files += 1
        if not text:
            continue
        is_index = "<sitemapindex" in text[:5000].lower()
        found = locs(text)
        if not found:                                 # a web page, not a sitemap: read its links
            for m in pattern.finditer(text):
                url = m.group(0) if m.group(0).startswith("http") else base + m.group(0)
                key = norm(m.group(1))
                if url not in out.setdefault(key, []):
                    out[key].append(url)
            continue
        for loc in found:
            if is_index or re.search(r"sitemap[^/]*\.xml(\.gz)?$", loc, re.IGNORECASE):
                queue.append(loc)                     # another sitemap file
                continue
            m = pattern.search(loc)
            if m:
                key = norm(m.group(1))
                if loc not in out.setdefault(key, []):
                    out[key].append(loc.split("?")[0])
    log(f"  sitemaps: read {files} files, {sum(map(len, out.values()))} brand pages")
    return out


def load_pages(store: str, fetch_text, index_urls: list[str], pattern: re.Pattern, log=print,
               base: str = "") -> dict[str, list[str]]:
    path = CACHE / f"brandpages_{store}.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if datetime.fromisoformat(data["ts"]) > datetime.now() - timedelta(days=REFRESH_DAYS) and data["pages"]:
            return data["pages"]
    pages = collect_pages(fetch_text, index_urls, pattern, log, base)
    if pages:   # don't cache a failed download
        path.write_text(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "pages": pages}),
                        encoding="utf-8")
    return pages


def match(pages: dict[str, list[str]], brand: str, slug_sep: str = "-") -> list[str]:
    """Brand pages for a brand: the exact slug first, then sub-pages of it ('e-l-f-cosmetics-face')."""
    key = norm(brand)
    exact = list(pages.get(key, []))
    prefix = slugify(brand) + slug_sep
    subs = sorted({u for k, us in pages.items() if k != key and k.startswith(key) for u in us
                   if prefix in u.lower()}, key=len)
    return (exact + [u for u in subs if u not in exact])[:MAX_PAGES_PER_BRAND]
