"""robots.txt rules for every store, checked before each request.

Each site publishes robots.txt to say which pages automated tools may read and how long
to wait between requests ("Crawl-delay"). The fetcher asks this module before every
request: a disallowed URL is never fetched (it is logged as "robots.txt disallows"), and
a site's Crawl-delay becomes the lowest wait the adaptive pacing may use for it.

Rules are read with Protego (Scrapy's robots.txt parser), which understands the * and $
wildcards Amazon, Walmart and Target use; Python's built-in parser does not.

Following RFC 9309:
  - robots.txt found      -> its rules apply (the "*" group; this tool has no named group)
  - 4xx (no robots.txt)   -> everything is allowed
  - unreachable / 5xx     -> the last saved copy is used; with no saved copy the site is
                             treated as allowed for now and checked again next request
Copies are saved in data/cache/robots/ and re-read once a day.

Official keyed APIs (Best Buy's developer API) are governed by their API terms instead,
so they are not checked here.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from protego import Protego

from .config import CACHE

AGENT = "retail-scrapper"           # matches no named group, so the "*" rules apply
REFRESH_SECONDS = 24 * 3600
RETRY_SECONDS = 15 * 60             # how soon to retry an unreachable robots.txt
EXEMPT_HOSTS = {"api.bestbuy.com"}  # official API with its own terms and rate limits

_TAGS = re.compile(r"<[^>]+>")


def _clean(text: str) -> str | None:
    """robots.txt body, or None if what came back isn't one (a block page, an HTML error)."""
    if "<" in text[:2000] and re.search(r"<(html|body|pre)\b", text[:5000], re.IGNORECASE):
        # A browser shows plain text inside <pre>; anything else is a web page, not robots.txt.
        m = re.search(r"<pre[^>]*>(.*?)</pre>", text, re.IGNORECASE | re.DOTALL)
        if not m:
            return None
        text = _TAGS.sub("", m.group(1))
        text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    low = text.lower()
    if "user-agent" not in low and "disallow" not in low and "sitemap" not in low:
        return None if text.strip() else ""
    return text


class Robots:
    """Thread-safe robots.txt cache. `download(url) -> (status, text)` does the actual fetch."""

    def __init__(self, download, folder: Path | None = None, log=None):
        self._download = download
        self._folder = folder or (CACHE / "robots")
        self._lock = threading.Lock()
        self._rules: dict[str, tuple[Protego | None, float]] = {}   # host -> (rules or None=allow all, expires)
        self._log = log or (lambda msg: None)

    def _path(self, host: str) -> Path:
        return self._folder / (re.sub(r"[^a-z0-9.-]", "_", host.lower()) + ".txt")

    def _load(self, scheme: str, host: str) -> tuple[Protego | None, float]:
        path = self._path(host)
        if path.exists() and time.time() - path.stat().st_mtime < REFRESH_SECONDS:
            return Protego.parse(path.read_text(encoding="utf-8", errors="ignore")), path.stat().st_mtime + REFRESH_SECONDS
        status, text = self._download(f"{scheme}://{host}/robots.txt")
        body = _clean(text or "") if status == 200 else None
        if status == 200 and body is not None:
            self._folder.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
            return Protego.parse(body), time.time() + REFRESH_SECONDS
        if 400 <= status < 500:
            return None, time.time() + REFRESH_SECONDS          # no robots.txt: no restrictions
        if path.exists():                                         # unreachable: use the last copy
            self._log(f"robots.txt for {host} unreachable (status {status}); using the saved copy")
            return Protego.parse(path.read_text(encoding="utf-8", errors="ignore")), time.time() + RETRY_SECONDS
        self._log(f"robots.txt for {host} unreachable (status {status}) and never saved; "
                  "allowing for now and retrying in 15 minutes")
        return None, time.time() + RETRY_SECONDS

    def rules(self, url: str) -> Protego | None:
        u = urlparse(url)
        host = u.netloc.lower()
        if host in EXEMPT_HOSTS:
            return None
        with self._lock:
            cached = self._rules.get(host)
            if cached and cached[1] > time.time():
                return cached[0]
            loaded = self._load(u.scheme or "https", host)
            self._rules[host] = loaded
            return loaded[0]

    def allowed(self, url: str) -> bool:
        r = self.rules(url)
        return True if r is None else r.can_fetch(url, AGENT)

    def crawl_delay(self, url: str) -> float:
        r = self.rules(url)
        d = r.crawl_delay(AGENT) if r is not None else None
        return float(d) if d else 0.0

    def sitemaps(self, url: str) -> list[str]:
        r = self.rules(url)
        return list(r.sitemaps) if r is not None else []
