"""Polite page fetcher: plain HTTP first, a real headless browser when that gets blocked.

- Checks robots.txt before every request (see robots.py). Disallowed pages are never
  fetched (`respect_robots`). The site's Crawl-delay is honored as a hard floor only when
  `respect_crawl_delay` is on; by default it is OFF so the adaptive logic probes each
  site's real limit.
- Adaptive wait between requests to the same site (like Scrapy's AutoThrottle): it starts
  at the store's delay, shortens by 7% after each clean response down to
  `min_delay_seconds`, and doubles after a block, 429/503 or timeout (up to
  `max_delay_seconds`, and never less than a Retry-After the site sends).
- Learned floor: after any block the delay that was active becomes a soft floor
  (90% of it) per site, so future speedups cannot drop back below the rate that just
  failed. Each site settles at its natural rate instead of oscillating up to the
  breaking point every cycle. This is now the primary rate-safety mechanism in place of
  robots.txt Crawl-delay.
- Three blocks in a row pause that site for 10 minutes. The wait is per site, so stores
  run in parallel.
- Detects bot walls (403/429/503 or captcha text) and retries once in a real browser.
- Browser engine: Camoufox (patched Firefox with anti-detection hardening) by default;
  falls back to Playwright's bundled Firefox/Chromium (collection.browser) if Camoufox
  fails to launch. One browser serves every worker: each in-flight page gets its own tab
  (at most `browser_tabs`), and the tab is closed as soon as the page is read.
- The browser keeps a dedicated profile, data/profiles/scrapping (config: browser_profile),
  so cookies carry over between runs, which makes sites much less likely to challenge you.
- Every fetch is logged so the report can show which retailers are working.
"""

from __future__ import annotations

import asyncio
import random
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import requests

from .config import DEBUG, Config, profile_dir
from .robots import Robots

FIREFOX_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"
CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

HEADERS = {
    "User-Agent": FIREFOX_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Resource types to abort via Playwright's route handler. "media" (video) is always
# safe to skip for scraping. Images are HANDLED differently when `cfg.block_images` is on:
# instead of aborting (which WAFs can detect as "bot skipped images"), we fulfill the
# request with a tiny transparent GIF so the server sees a real HTTP request go out and
# the browser's resource counters match a normal visitor. Fonts are aborted when
# block_images is on; sites rarely count them.
BLOCKED_RESOURCES_ALWAYS = {"media"}

# 43-byte transparent 1x1 GIF — the smallest valid image we can serve as a fake.
_TINY_GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00"
             b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
             b"\x00\x02\x02D\x01\x00;")

BLOCK_MARKERS = (
    "captcha", "robot check", "are you a human", "px-captcha", "access denied",
    "verify you are human", "unusual traffic", "request blocked", "press & hold",
)


@dataclass
class Page:
    url: str
    status: int
    text: str
    method: str  # "http", "browser" or "robots" (not fetched: robots.txt disallows it)
    blocked: bool
    captured: list = field(default_factory=list)   # (url, json) the page itself loaded, when asked for
    retry_after: float = 0.0


_SECRET_PARAM = re.compile(r"(apiKey=)[^&\s]+", re.IGNORECASE)


def redact(text: str) -> str:
    """Hide API keys before a URL goes into logs or saved files."""
    return _SECRET_PARAM.sub(r"\1***", text)


def looks_blocked(status: int, text: str) -> bool:
    if status in (403, 429, 503):
        return True
    head = text[:20000].lower()
    # A real product page is long; a short page mentioning a captcha is a wall.
    return len(text) < 60000 and any(m in head for m in BLOCK_MARKERS)


class BrowserService:
    """One headless browser shared by all worker threads.

    Playwright/Camoufox objects must stay on one thread, so the browser runs on its own
    thread with an asyncio loop; workers hand it URLs and wait for the HTML. Several pages
    can load at once (one tab each), so parallel stores don't queue behind each other.

    Engine selection: Camoufox (patched Firefox) when `engine=camoufox`; falls back to
    Playwright with `cfg.browser` (firefox or chromium) if Camoufox fails to launch.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._pw = self._ctx = self._sem = None
        self._cam = None                           # Camoufox context manager (when engine=camoufox)
        self._profile_engine: str | None = None    # engine whose profile folder is in use
        self._failed: str | None = None   # set once if the browser can't start, so we don't retry per page
        # Hosts promoted to "load real images" mode because faking them with a tiny GIF
        # got us blocked. Future requests to these hosts download images for real.
        self._full_images_hosts: set[str] = set()
        self._full_images_lock = threading.Lock()

    @property
    def playwright_browser(self) -> str:
        """Playwright browser to launch: the engine itself when engine is firefox/chromium,
        otherwise the fallback set in `browser`."""
        return self.cfg.engine if self.cfg.engine in ("firefox", "chromium") else self.cfg.browser

    def profile_name(self) -> str:
        """Name of the browser profile currently in use (or that WOULD be used if the
        browser hasn't started yet). Amazon reads this to key its per-profile sign-in
        session file. After a fallback (Camoufox -> Playwright), returns the fallback's
        profile so cookies written by the signed-in Firefox stay findable."""
        from .config import profile_name as _profile_name
        return _profile_name(self.cfg, self._profile_engine or self.cfg.engine)

    def _ensure(self) -> None:
        with self._start_lock:
            if self._failed:
                raise RuntimeError(self._failed)
            if self._loop is not None:
                return
            ready, errors = threading.Event(), []

            def run():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(self._start())
                    self._loop = loop
                except Exception as e:  # noqa: BLE001 - reported to the caller below
                    errors.append(e)
                    try:
                        if self._cam is not None:
                            loop.run_until_complete(self._cam.__aexit__(None, None, None))
                        if self._pw is not None:
                            loop.run_until_complete(self._pw.stop())
                    except Exception:  # noqa: BLE001 - cleanup is best effort
                        pass
                    loop.close()
                ready.set()
                if not errors:
                    loop.run_forever()

            self._thread = threading.Thread(target=run, name="browser", daemon=True)
            self._thread.start()
            ready.wait(180)
            if errors or self._loop is None:
                self._failed = (f"Could not start the browser ({errors[0] if errors else 'timeout'}). "
                                "Run setup.bat to install it.")
                raise RuntimeError(self._failed)

    async def _start(self) -> None:
        """Launch the configured engine, falling back to Playwright if Camoufox fails."""
        if self.cfg.engine == "camoufox":
            try:
                await self._start_camoufox()
                print("Browser engine: Camoufox (patched Firefox with anti-detection hardening).")
            except Exception as e:  # noqa: BLE001 - fall back cleanly
                print(f"Camoufox failed to launch ({e}); falling back to Playwright {self.cfg.browser}.")
                if self._cam is not None:
                    try:
                        await self._cam.__aexit__(None, None, None)
                    except Exception:  # noqa: BLE001
                        pass
                    self._cam = None
                self._ctx = None
                await self._start_playwright()
        else:
            await self._start_playwright()
            print(f"Browser engine: Playwright {self.playwright_browser}.")

        async def block_heavy(route):
            rt = route.request.resource_type
            if rt in BLOCKED_RESOURCES_ALWAYS:                 # video etc.: never needed
                await route.abort()
                return
            if self.cfg.block_images and rt in {"image", "font"}:
                host = urlparse(route.request.url).netloc
                with self._full_images_lock:
                    needs_real = host in self._full_images_hosts
                if needs_real:
                    await route.continue_()                   # this host blocks when we fake; load for real
                    return
                if rt == "image":
                    # Fake with a tiny GIF: server sees a 200 image request, browser's
                    # resource count matches a real visitor, bandwidth stays tiny.
                    await route.fulfill(status=200, content_type="image/gif", body=_TINY_GIF)
                else:                                          # font
                    await route.abort()
                return
            await route.continue_()

        await self._ctx.route("**/*", block_heavy)
        self._sem = asyncio.Semaphore(max(1, self.cfg.browser_tabs))

    def mark_full_images(self, host: str) -> bool:
        """Promote a host to full-image mode: future image requests to this host load for
        real. Returns True if this host was newly promoted (first time), False if it was
        already in full-image mode. Callers use the return value to decide whether to
        retry the current fetch."""
        with self._full_images_lock:
            if host in self._full_images_hosts:
                return False
            self._full_images_hosts.add(host)
            return True

    async def _start_camoufox(self) -> None:
        """Launch Camoufox (patched Firefox with anti-detection hardening).

        Camoufox's fingerprint database is constrained; a filter set that no fingerprint
        matches raises "yielded no possible values for 'os'" (or locale, etc.). Try
        progressively looser filters so a sparse database still boots instead of forcing
        a fallback to vanilla Playwright. Order: user-matched (host OS + en-CA + geoip)
        -> en-US fallback -> OS only -> no filters at all.
        """
        import platform
        from camoufox.async_api import AsyncCamoufox   # imported lazily

        host_os = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(platform.system(), "windows")
        base = dict(
            headless=self.cfg.headless,
            humanize=self.cfg.humanize,
            persistent_context=True,
            user_data_dir=str(profile_dir(self.cfg, "camoufox")),
            # Deliberately NOT passing block_images=True: Camoufox itself warns it's a
            # major-WAF detection signal (bots skip images, humans don't). We let images
            # load; the Playwright route handler still blocks "media" (video) for bandwidth.
            block_webrtc=True,
        )
        attempts = [
            {**base, "os": host_os, "locale": "en-CA", "geoip": True},
            {**base, "os": host_os, "locale": "en-US", "geoip": True},
            {**base, "os": host_os, "locale": "en-US"},
            {**base, "os": host_os},
            {**base},                                      # minimal: Camoufox picks everything
        ]
        last_err: Exception | None = None
        for i, kwargs in enumerate(attempts):
            try:
                self._cam = AsyncCamoufox(**kwargs)
                self._ctx = await self._cam.__aenter__()
                self._profile_engine = "camoufox"
                if i > 0:
                    print(f"Camoufox launched with simplified filters (attempt {i + 1}/{len(attempts)}).")
                return
            except Exception as e:  # noqa: BLE001 - try the next looser config
                last_err = e
                if self._cam is not None:
                    try:
                        await self._cam.__aexit__(None, None, None)
                    except Exception:  # noqa: BLE001
                        pass
                    self._cam = None
                self._ctx = None
                continue
        hint = ("All Camoufox launch attempts failed. If this persists, re-run "
                "`.venv\\Scripts\\python.exe -m camoufox fetch` to refresh its fingerprint "
                "database and binary.")
        print(hint)
        raise last_err or RuntimeError("Camoufox launch failed with no diagnostic")

    async def _start_playwright(self) -> None:
        """Launch Playwright with the configured browser (firefox or chromium)."""
        from playwright.async_api import async_playwright  # imported lazily

        browser = self.playwright_browser
        self._pw = await async_playwright().start()
        engine = getattr(self._pw, browser)  # pw.firefox or pw.chromium
        opts = {"headless": self.cfg.headless, "locale": "en-US", "viewport": {"width": 1366, "height": 900}}
        if browser == "firefox":
            # Keep Firefox's memory use down: no disk cache, a capped number of content processes.
            opts["firefox_user_prefs"] = {"browser.cache.disk.enable": False,
                                          "dom.ipc.processCount": 2,
                                          "media.autoplay.default": 5}
        # Its own profile folder: never the one Camoufox's (different) Firefox build uses.
        self._ctx = await engine.launch_persistent_context(str(profile_dir(self.cfg, browser)), **opts)
        self._profile_engine = browser

    async def _fetch_lite(self, url: str) -> Page:
        """Only the page's own HTML, the way the server sent it: the browser requests the page
        (its network stack and cookies) but loads nothing else (no scripts, styles, images or
        ads) and returns as soon as the HTML has arrived. Used for stores whose data is in that
        HTML (Walmart's __NEXT_DATA__, JSON-LD, ...): about 1 s instead of 5-6 s a page."""
        async with self._sem:
            page = await self._ctx.new_page()
            try:
                async def only_document(route):
                    if route.request.resource_type == "document":
                        await route.continue_()
                    else:
                        await route.abort()

                await page.route("**/*", only_document)
                resp = await page.goto(url, wait_until="commit", timeout=20000)
                html = await resp.text() if resp else ""
                status = resp.status if resp else 0
                return Page(url, status, html, "lite", looks_blocked(status, html))
            except Exception as e:  # noqa: BLE001 - a failed lite read falls back to a full one
                return Page(url, 0, f"ERROR {e}", "lite", True)
            finally:
                await page.close()

    def get_lite(self, url: str) -> Page:
        try:
            self._ensure()
            fut = asyncio.run_coroutine_threadsafe(self._fetch_lite(url), self._loop)
            return fut.result(timeout=60)
        except Exception as e:  # noqa: BLE001
            return Page(url, 0, f"ERROR {e}", "lite", True)

    async def _fetch(self, url: str, wait_for: str | None, capture: tuple = (),
                     more: str | None = None, more_clicks: int = 0) -> Page:
        async with self._sem:
            page = await self._ctx.new_page()
            grabbed: list = []
            pending: list = []

            async def grab(resp):
                try:
                    if resp.status == 200 and any(c in resp.url for c in capture):
                        grabbed.append((resp.url, await resp.json()))
                except Exception:  # noqa: BLE001 - not JSON, or the page navigated away
                    pass

            if capture:
                # Read the data the page requests for itself while it loads; no extra requests.
                page.on("response", lambda resp: pending.append(asyncio.ensure_future(grab(resp))))
            try:
                # Aggressive timeouts: product/review pages that need more time will still
                # work (they fall into the except branches which don't fail the fetch), but
                # pages that would've succeeded quickly no longer sit on 10-15s dead-waits.
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                if wait_for:
                    try:
                        await page.wait_for_selector(wait_for, timeout=5000)
                    except Exception:  # noqa: BLE001 - the page may still hold usable data
                        pass
                # Scroll so lazy-loaded results and reviews render.
                for _ in range(2 if capture else 1):
                    await page.mouse.wheel(0, 4000)
                    await page.wait_for_timeout(300)
                # "Load more" buttons (e.g. more reviews): click like a reader would.
                for _ in range(more_clicks if more else 0):
                    button = page.get_by_role("button", name=re.compile(more, re.IGNORECASE)).first
                    try:
                        if not await button.is_visible(timeout=1500):
                            break
                        before = len(grabbed)
                        await button.click(timeout=3000)
                        await page.wait_for_timeout(800)
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        if len(grabbed) == before:
                            break
                    except Exception:  # noqa: BLE001 - no more button
                        break
                if pending:
                    await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 5)
                html = await page.content()
                status = resp.status if resp else 0
                return Page(url, status, html, "browser", looks_blocked(status, html), captured=grabbed)
            finally:
                await page.close()

    def get(self, url: str, wait_for: str | None = None, capture: tuple = (),
            more: str | None = None, more_clicks: int = 0) -> Page:
        try:
            self._ensure()
            fut = asyncio.run_coroutine_threadsafe(self._fetch(url, wait_for, capture, more, more_clicks), self._loop)
            return fut.result(timeout=120 + 10 * more_clicks)
        except Exception as e:  # noqa: BLE001 - any browser failure is just a failed fetch
            return Page(url, 0, f"ERROR {e}", "browser", True)

    async def _stop(self) -> None:
        try:
            if self._ctx is not None:
                await self._ctx.close()
        finally:
            if self._cam is not None:
                try:
                    await self._cam.__aexit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:  # noqa: BLE001
                    pass

    def close(self) -> None:
        if self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._stop(), self._loop).result(timeout=60)
        except Exception:  # noqa: BLE001 - closing is best effort
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=10)
        self._loop = None


class Fetcher:
    """Thread-safe: parallel store workers share one Fetcher."""

    BACKOFF = 2.0          # multiply the wait by this after a block
    SPEEDUP = 0.80         # multiply the wait by this after a clean response (faster probe-down)
    PAUSE_AFTER = 3        # blocks in a row before pausing a site
    PAUSE_SECONDS = 600
    # After a block, the delay that was active times this becomes a soft floor. Above 1 means
    # waiting slightly longer than the rate that got blocked: blocked at 2.0 s -> floor 2.3 s.
    LEARNED_FLOOR_FRAC = 1.15
    # The learned floor wears off after this many clean responses in a row, 1% per further
    # clean response, so a store that was only briefly unhappy gets probed again later.
    FLOOR_DECAY_AFTER = 100
    FLOOR_DECAY = 0.99
    # A store whose plain requests hit a bot wall this many times while the browser loads the
    # same pages fine goes straight to the browser (one request and one wait per page instead
    # of two); plain HTTP is retried every HTTP_RETRY_EVERY pages in case it works again.
    BROWSER_ONLY_AFTER = 3
    HTTP_RETRY_EVERY = 100
    # Lite browser reads (HTML only): a site where they fail this many times while a full
    # page load works gets full loads for the rest of the run.
    LITE_OFF_AFTER = 3

    def __init__(self, cfg: Config, log=None):
        self.cfg = cfg
        self._local = threading.local()
        self._pace_lock = threading.Lock()
        self._next_slot: dict[str, float] = {}
        self._delay: dict[str, float] = {}         # current adaptive wait per site
        self._strikes: dict[str, int] = {}         # blocks in a row per site
        self._learned_floor: dict[str, float] = {} # 1.15 * delay at the start of the last bad stretch
        self._clean: dict[str, int] = {}           # clean responses in a row per site
        self._http_walls: dict[str, int] = {}      # plain requests walled while the browser worked
        self._browser_uses: dict[str, int] = {}    # pages sent straight to the browser per site
        self._lite_fails: dict[str, int] = {}      # lite reads that failed where a full load worked
        self.browser = BrowserService(cfg)
        self.log: list[dict] = []   # list.append is atomic, so workers can log concurrently
        self.save_dir: Path | None = None   # diagnose: keep every page and data feed here
        self._debug_saved: dict[str, int] = {}   # blocked pages saved per store this run
        self._saved_n = 0
        self.robots = Robots(self._robots_download, log=log or print)

    @property
    def session(self) -> requests.Session:
        """One HTTP session per worker thread."""
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            # Plain requests claim to be the same browser the fallback uses, so a site sees one
            # consistent visitor. Camoufox and the Firefox fallback both speak Firefox UA.
            engine_family = self.cfg.browser if self.cfg.engine == "camoufox" else self.cfg.engine
            ua = FIREFOX_UA if engine_family == "firefox" else CHROME_UA
            s.headers.update({**HEADERS, "User-Agent": ua})
            self._local.session = s
        return s

    # ---- pacing -------------------------------------------------------------
    def floor_for(self, host: str, retailer: str, url: str = "") -> float:
        """Shortest wait for a site: the configured minimum (never above the store's own
        starting delay), the learned floor (115% of the delay that caused the last block,
        if any), and optionally the robots.txt Crawl-delay (only when `respect_crawl_delay`
        is on)."""
        floor = self._base_floor(host, retailer, url)
        with self._pace_lock:
            learned = self._learned_floor.get(host, 0.0)
        return max(floor, learned)

    def _base_floor(self, host: str, retailer: str, url: str = "") -> float:
        """Configured minimum (never above the store's starting delay), plus Crawl-delay if on."""
        start = self.cfg.delay_for(retailer)
        floor = min(self.cfg.min_delay_for(retailer), start) if self.cfg.adaptive_delay else start
        if self.cfg.respect_crawl_delay:
            floor = max(floor, self.robots.crawl_delay(url or f"https://{host}/"))
        return floor

    def current_delay(self, host: str, retailer: str, url: str = "") -> float:
        with self._pace_lock:
            d = self._delay.get(host)
        if d is None:
            d = max(self.cfg.delay_for(retailer), self.floor_for(host, retailer, url))
            with self._pace_lock:
                self._delay.setdefault(host, d)
        return d

    def _wait(self, host: str, retailer: str = "", url: str = "") -> None:
        """Reserve the next polite time slot for this site, then sleep until it arrives."""
        gap = self.current_delay(host, retailer, url) * random.uniform(0.8, 1.4)
        with self._pace_lock:
            now = time.time()
            slot = max(now, self._next_slot.get(host, 0.0))
            self._next_slot[host] = slot + gap
        if slot > now:
            time.sleep(slot - now)

    def _feedback(self, host: str, retailer: str, ok: bool, retry_after: float = 0.0, url: str = "") -> None:
        """Adjust the site's wait after a page's FINAL result (AutoThrottle-style).

        Learned floor: on the first block after a clean response, 115% of the delay that
        was active becomes a soft floor, so later speedups settle just slower than the rate
        that failed. Further blocks in the same bad stretch don't raise it, and after
        FLOOR_DECAY_AFTER clean responses in a row it wears off by 1% per response, so one
        bad stretch can't slow a store for the rest of a long run."""
        if not self.cfg.adaptive_delay:
            return
        base = self._base_floor(host, retailer, url)
        d = self.current_delay(host, retailer, url)
        with self._pace_lock:
            learned = self._learned_floor.get(host, 0.0)
            if ok:
                self._strikes[host] = 0
                streak = self._clean[host] = self._clean.get(host, 0) + 1
                if learned and streak > self.FLOOR_DECAY_AFTER:
                    learned *= self.FLOOR_DECAY
                    if learned <= base:
                        self._learned_floor.pop(host, None)
                        learned = 0.0
                    else:
                        self._learned_floor[host] = learned
                self._delay[host] = max(base, learned, d * self.SPEEDUP)
                return
            if self._clean.get(host, 1) > 0:      # first block since a clean response
                learned = max(learned, d * self.LEARNED_FLOOR_FRAC)
                self._learned_floor[host] = learned
            self._clean[host] = 0
            self._strikes[host] = self._strikes.get(host, 0) + 1
            self._delay[host] = min(self.cfg.max_delay_seconds, max(d * self.BACKOFF, retry_after, base, learned))
            if self._strikes[host] >= self.PAUSE_AFTER:
                self._strikes[host] = 0
                self._next_slot[host] = max(self._next_slot.get(host, 0.0), time.time() + self.PAUSE_SECONDS)
                self.log.append({"run_ts": "", "retailer": retailer, "url": host, "status": 0, "method": "pace",
                                 "ok": True, "note": f"{self.PAUSE_AFTER} blocks in a row: pausing {host} "
                                                     f"for {self.PAUSE_SECONDS // 60} minutes"})

    def _browser_first(self, host: str) -> bool:
        """True when plain requests to this site keep hitting a bot wall the browser gets past."""
        with self._pace_lock:
            if self._http_walls.get(host, 0) < self.BROWSER_ONLY_AFTER:
                return False
            n = self._browser_uses[host] = self._browser_uses.get(host, 0) + 1
            return n % self.HTTP_RETRY_EVERY != 0      # every 100th page, try plain HTTP again

    # ---- robots.txt ---------------------------------------------------------
    def _robots_download(self, url: str) -> tuple[int, str]:
        host = urlparse(url).netloc
        # Paced like any other request to the site, but without a robots lookup (that's us).
        with self._pace_lock:
            now = time.time()
            slot = max(now, self._next_slot.get(host, 0.0))
            self._next_slot[host] = slot + self.cfg.delay_seconds
        if slot > now:
            time.sleep(slot - now)
        page = self._http(url)
        if page.status == 200 and not page.blocked:
            return 200, page.text
        if page.blocked and page.status in (200, 403, 429, 503) and self.cfg.browser_fallback:
            b = self._browser_get(url)
            if b.status == 200 and not b.blocked:
                return 200, b.text
        return page.status, page.text

    def _disallowed(self, url: str, retailer: str, run_ts: str) -> bool:
        if not self.cfg.respect_robots or self.robots.allowed(url):
            return False
        self.log.append({"run_ts": run_ts, "retailer": retailer, "url": redact(url), "status": 0,
                         "method": "robots", "ok": False, "note": "robots.txt disallows this page; not fetched"})
        return True

    # ---- plain HTTP ---------------------------------------------------------
    def _http(self, url: str, headers: dict | None = None) -> Page:
        try:
            r = self.session.get(url, timeout=30, headers=headers)
            ra = r.headers.get("Retry-After", "")
            return Page(url, r.status_code, r.text, "http", looks_blocked(r.status_code, r.text),
                        retry_after=float(ra) if ra.isdigit() else 0.0)
        except requests.RequestException as e:
            return Page(url, 0, f"ERROR {e}", "http", True)

    def _browser_get(self, url: str, wait_for: str | None = None, **kw) -> Page:
        return self.browser.get(url, wait_for, **kw)

    def _lite_ok(self, host: str) -> bool:
        with self._pace_lock:
            return self.cfg.lite_pages and self._lite_fails.get(host, 0) < self.LITE_OFF_AFTER

    def _browser_page(self, url: str, host: str, wait_for: str | None, lite: bool, **bkw) -> Page:
        """A browser read: lite (HTML only) when the caller needs nothing more and the site
        allows it, otherwise a full page load. A lite read that fails is redone in full
        straight away (no extra wait: the lite read loaded no more than one plain request)."""
        if lite and self._lite_ok(host):
            page = self.browser.get_lite(url)
            if not page.blocked or page.status == 404:
                return page
            full = self._browser_get(url, wait_for, **bkw)
            if not full.blocked:
                with self._pace_lock:
                    n = self._lite_fails[host] = self._lite_fails.get(host, 0) + 1
                if n == self.LITE_OFF_AFTER:
                    self.log.append({"run_ts": "", "retailer": "", "url": host, "status": 0, "method": "pace",
                                     "ok": True, "note": f"{host}: HTML-only reads refused; full page loads from now on"})
            return full
        return self._browser_get(url, wait_for, **bkw)

    # ---- public -------------------------------------------------------------
    def get(self, url: str, retailer: str, *, prefer_browser: bool = False,
            wait_for: str | None = None, headers: dict | None = None, run_ts: str = "",
            capture: tuple = (), more: str | None = None, more_clicks: int = 0) -> Page:
        """A page. `capture` (browser only): substrings of the URLs of JSON responses the
        page loads for itself to keep; `more`/`more_clicks`: a button to click for more."""
        if self._disallowed(url, retailer, run_ts):
            return Page(url, 0, "", "robots", True)
        host = urlparse(url).netloc
        self._wait(host, retailer, url)
        bkw = {"capture": capture, "more": more, "more_clicks": more_clicks}
        # The browser stands in for a plain request (same HTML wanted): HTML only is enough.
        # prefer_browser="lite": use the browser's session (sign-in, chosen delivery address)
        # but only its HTML.
        lite = prefer_browser == "lite" or not (prefer_browser or capture or more or wait_for)
        if (prefer_browser or capture or self._browser_first(host)) and self.cfg.browser_fallback:
            page = self._browser_page(url, host, wait_for, lite, **bkw)
        else:
            page = self._http(url, headers)
            if not page.blocked:
                with self._pace_lock:
                    self._http_walls[host] = 0        # plain requests work (again)
            elif page.status != 404 and self.cfg.browser_fallback:
                # A bot wall on a plain request isn't a rate signal by itself: what counts is
                # whether the browser gets the page. Only that final result adjusts the wait.
                # (Counting the wall as a block doubled the wait on every page of a walled
                # store such as Walmart: 12 s, 18 s, 31 s, 47 s between pages.)
                self._wait(host, retailer, url)
                walled = page
                page = self._browser_page(url, host, wait_for, lite, **bkw)
                if not page.blocked:
                    with self._pace_lock:
                        self._http_walls[host] = self._http_walls.get(host, 0) + 1
                elif not page.retry_after:
                    page.retry_after = walled.retry_after
        # Adaptive image handling: if the browser fetch got blocked AND we were faking
        # images for this host, promote the host to full-image mode and retry once.
        # Only applies to browser fetches (HTTP never loads images), only when the user
        # has image blocking enabled, and only ONCE per host (further blocks fall through
        # to the normal strike/backoff path so we don't loop forever).
        if (page.method == "browser" and page.blocked and page.status != 404
                and self.cfg.block_images and self.cfg.browser_fallback):
            if self.browser.mark_full_images(host):
                self.log.append({"run_ts": run_ts, "retailer": retailer, "url": redact(url),
                                 "status": page.status, "method": "pace", "ok": True,
                                 "note": f"{host}: faked-image fetch blocked; retrying with real images"})
                self._feedback(host, retailer, False, page.retry_after, url)
                self._wait(host, retailer, url)
                page = self._browser_get(url, wait_for, **bkw)
        self._feedback(host, retailer, not page.blocked or page.status == 404, page.retry_after, url)
        note = "blocked" if page.blocked else ""
        if page.blocked and page.status != 404:
            self.save_debug(page, retailer)
        self.log.append({"run_ts": run_ts, "retailer": retailer, "url": redact(url), "status": page.status,
                         "method": page.method, "ok": not page.blocked, "note": note})
        self._save_all(url, page.method, page.status, page.text, page.captured)
        return page

    def get_json(self, url: str, retailer: str, *, headers: dict | None = None, run_ts: str = ""):
        if self._disallowed(url, retailer, run_ts):
            return None
        host = urlparse(url).netloc
        self._wait(host, retailer, url)
        try:
            r = self.session.get(url, timeout=30, headers={"Accept": "application/json", **(headers or {})})
            ok = r.status_code == 200
            ra = r.headers.get("Retry-After", "")
            self._feedback(host, retailer, ok or r.status_code == 404, float(ra) if ra.isdigit() else 0.0, url)
            self.log.append({"run_ts": run_ts, "retailer": retailer, "url": redact(url), "status": r.status_code,
                             "method": "json", "ok": ok, "note": "" if ok else "json fetch failed"})
            data = r.json() if ok else None
            self._save_all(url, "json", r.status_code, None if ok else r.text[:200000], data=data)
            return data
        except (requests.RequestException, ValueError) as e:
            self._feedback(host, retailer, False, 0.0, url)
            self.log.append({"run_ts": run_ts, "retailer": retailer, "url": redact(url), "status": 0,
                             "method": "json", "ok": False, "note": redact(str(e))[:200]})
            return None

    def get_text(self, url: str, retailer: str, *, run_ts: str = "") -> str | None:
        """A text file such as a sitemap (.xml or .xml.gz), paced and robots-checked.
        Falls back to the browser if the plain request is blocked."""
        if self._disallowed(url, retailer, run_ts):
            return None
        host = urlparse(url).netloc
        self._wait(host, retailer, url)
        text, status = None, 0
        try:
            r = self.session.get(url, timeout=60)
            status = r.status_code
            body = r.content
            if body[:2] == b"\x1f\x8b":
                import gzip
                body = gzip.decompress(body)
            text = body.decode("utf-8", errors="ignore")
            if status != 200 or looks_blocked(status, text):
                text = None
        except (requests.RequestException, OSError) as e:
            self.log.append({"run_ts": run_ts, "retailer": retailer, "url": redact(url), "status": 0,
                             "method": "http", "ok": False, "note": redact(str(e))[:200]})
        if text is None and status != 404 and self.cfg.browser_fallback and not url.endswith(".gz"):
            self._wait(host, retailer, url)
            b = self._browser_get(url)
            status = b.status
            text = None if b.blocked else b.text
        self._feedback(host, retailer, text is not None or status == 404, 0.0, url)
        self.log.append({"run_ts": run_ts, "retailer": retailer, "url": redact(url), "status": status,
                         "method": "http", "ok": text is not None, "note": "" if text else "file fetch failed"})
        return text

    def _save_all(self, url: str, method: str, status: int, text: str | None = None,
                  captured: list | None = None, data=None) -> None:
        """Diagnose mode: every page's HTML and every JSON feed, numbered in fetch order."""
        if self.save_dir is None:
            return
        import json as _json
        with self._pace_lock:
            self._saved_n += 1
            n = self._saved_n
        self.save_dir.mkdir(parents=True, exist_ok=True)
        head = f"{n:03d}_{method}_{status}"
        index = self.save_dir / "index.txt"
        with index.open("a", encoding="utf-8") as fh:
            fh.write(f"{head}  {redact(url)}\n")
        if text is not None:
            (self.save_dir / f"{head}.html").write_text(f"<!-- {redact(url)} -->\n{text}", encoding="utf-8",
                                                       errors="ignore")
        for i, (curl, cdata) in enumerate(captured or [], 1):
            (self.save_dir / f"{head}_feed{i}.json").write_text(
                _json.dumps({"url": redact(curl), "data": cdata}, indent=1)[:5_000_000], encoding="utf-8")
            with index.open("a", encoding="utf-8") as fh:
                fh.write(f"{head}_feed{i}  {redact(curl)}\n")
        if data is not None:
            (self.save_dir / f"{head}.json").write_text(_json.dumps(data, indent=1)[:5_000_000], encoding="utf-8")

    DEBUG_PER_STORE = 20      # blocked pages kept per store per run: enough to see what went wrong

    def save_debug(self, page: Page, retailer: str) -> Path | None:
        """Keep a blocked page for inspection; at most DEBUG_PER_STORE per store per run (a
        store that blocks thousands of pages in a long run would otherwise fill the disk)."""
        with self._pace_lock:
            n = self._debug_saved[retailer] = self._debug_saved.get(retailer, 0) + 1
        if n > self.DEBUG_PER_STORE:
            return None
        name = f"{retailer}_{int(time.time() * 1000)}_{abs(hash(page.url)) % 10**6}.html"
        path = DEBUG / name
        path.write_text(f"<!-- {redact(page.url)} status={page.status} method={page.method} -->\n{page.text}",
                        encoding="utf-8", errors="ignore")
        return path

    def close(self) -> None:
        self.browser.close()
