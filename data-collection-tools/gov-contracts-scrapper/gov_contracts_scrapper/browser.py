"""Browser engine, taken from retail-scrapper's BrowserService.

Camoufox (patched Firefox with anti-detection hardening) is the default browser. If it
fails to launch, Playwright's own Firefox (or Chromium: `fetch.browser_fallback`) is used
instead. If neither can start, the Fetcher falls back to plain requests and says so.

Used for hosts whose policy in config.yaml says `engine: camoufox` (war.gov by default).
JSON APIs (USAspending, SEC, Alpaca, SAM) always use plain requests: a browser adds
nothing there and cannot send their headers.

The browser runs on its own thread with an asyncio loop (Playwright objects must stay on
one thread); callers hand it a URL and wait for the HTML. It keeps its own profile under
<data_dir>/profiles/, so cookies carry over between runs. Nothing outside that folder is
touched, and the Firefox installed on this computer is never used.

Pages are read "lite" first: the browser requests the page itself (its network stack and
cookies) but loads no scripts, styles or images and returns the HTML exactly as the server
sent it. war.gov pages are server-rendered, so that is all that is needed, and it is one
request per page instead of dozens. If a lite read fails, the page is loaded in full once.
"""

from __future__ import annotations

import asyncio
import platform
import threading

from .config import Config


class BrowserUnavailable(Exception):
    """Neither Camoufox nor Playwright could start."""


class BrowserService:
    def __init__(self, cfg: Config, log=print):
        self.cfg = cfg
        self.print = log
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._pw = self._ctx = self._cam = self._sem = None
        self.active_engine: str | None = None      # set after start, reflects any fallback
        self._failed: str | None = None            # set once, so a missing browser is not retried per page

    # Settings ------------------------------------------------------------------
    @property
    def engine(self) -> str:
        return str(self.cfg.get("fetch.browser", "camoufox")).lower()

    @property
    def fallback(self) -> str:
        fb = str(self.cfg.get("fetch.browser_fallback", "firefox")).lower()
        return fb if fb in ("firefox", "chromium") else "firefox"

    @property
    def headless(self) -> bool:
        return bool(self.cfg.get("fetch.headless", True))

    def _profile(self, engine: str) -> str:
        """Each engine gets its own profile: Camoufox and Playwright ship different Firefox
        builds, and a profile opened by a newer one can be refused by an older one."""
        name = str(self.cfg.get("fetch.browser_profile", "scrapping"))
        path = self.cfg.data_dir / "profiles" / (name if engine == "camoufox" else f"{name}-{engine}")
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    # Start / stop ----------------------------------------------------------------
    def _ensure(self) -> None:
        with self._start_lock:
            if self._failed:
                raise BrowserUnavailable(self._failed)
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
                        loop.run_until_complete(self._stop())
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
                reason = str(errors[0]).strip().splitlines()[0][:200] if errors else "timeout"
                self._failed = (f"Could not start a browser ({reason}). "
                                "Run setup.bat to install Camoufox and Firefox.")
                raise BrowserUnavailable(self._failed)

    async def _start(self) -> None:
        """Launch Camoufox, falling back to Playwright if it fails."""
        if self.engine == "camoufox":
            try:
                await self._start_camoufox()
                self.active_engine = "camoufox"
                self.print("Browser engine: Camoufox (patched Firefox with anti-detection hardening).")
            except Exception as e:  # noqa: BLE001 - fall back cleanly
                first_line = (str(e).strip().splitlines() or [""])[0][:200]
                self.print(f"Camoufox failed to launch ({first_line}); falling back to Playwright {self.fallback}.")
                await self._close_camoufox()
                await self._start_playwright(self.fallback)
                self.active_engine = f"playwright-{self.fallback}"
        else:
            browser = self.engine if self.engine in ("firefox", "chromium") else self.fallback
            await self._start_playwright(browser)
            self.active_engine = f"playwright-{browser}"
            self.print(f"Browser engine: Playwright {browser}.")
        self._sem = asyncio.Semaphore(max(1, int(self.cfg.get("fetch.browser_tabs", 2))))

    async def _close_camoufox(self) -> None:
        if self._cam is not None:
            try:
                await self._cam.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        self._cam = None
        self._ctx = None

    async def _start_camoufox(self) -> None:
        """Camoufox's fingerprint database is constrained; a filter set that no fingerprint
        matches raises an error. Try progressively looser filters so a sparse database still
        boots instead of forcing a fallback to plain Playwright."""
        from camoufox.async_api import AsyncCamoufox   # imported lazily

        host_os = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(platform.system(), "windows")
        base = dict(headless=self.headless, humanize=bool(self.cfg.get("fetch.humanize", True)),
                    persistent_context=True, user_data_dir=self._profile("camoufox"), block_webrtc=True)
        attempts = [
            {**base, "os": host_os, "locale": "en-CA", "geoip": True},
            {**base, "os": host_os, "locale": "en-US", "geoip": True},
            {**base, "os": host_os, "locale": "en-US"},
            {**base, "os": host_os},
            {**base},
        ]
        last_err: Exception | None = None
        for i, kwargs in enumerate(attempts):
            try:
                self._cam = AsyncCamoufox(**kwargs)
                self._ctx = await self._cam.__aenter__()
                if i > 0:
                    self.print(f"Camoufox launched with simplified filters (attempt {i + 1}/{len(attempts)}).")
                return
            except Exception as e:  # noqa: BLE001 - try the next looser config
                last_err = e
                await self._close_camoufox()
        self.print("All Camoufox launch attempts failed. If this persists, re-run "
                   "`.venv\\Scripts\\python.exe -m camoufox fetch`.")
        raise last_err or RuntimeError("Camoufox launch failed")

    async def _start_playwright(self, browser: str) -> None:
        from playwright.async_api import async_playwright  # imported lazily

        self._pw = await async_playwright().start()
        engine = getattr(self._pw, browser)
        opts = {"headless": self.headless, "locale": "en-US", "viewport": {"width": 1366, "height": 900}}
        if browser == "firefox":
            opts["firefox_user_prefs"] = {"browser.cache.disk.enable": False, "dom.ipc.processCount": 2,
                                          "media.autoplay.default": 5}
        self._ctx = await engine.launch_persistent_context(self._profile(browser), **opts)

    async def _stop(self) -> None:
        try:
            if self._ctx is not None and self._cam is None:
                await self._ctx.close()
        finally:
            await self._close_camoufox()
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._pw = None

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

    # Pages -----------------------------------------------------------------------
    async def _fetch_lite(self, url: str) -> tuple[int, str]:
        async with self._sem:
            page = await self._ctx.new_page()
            try:
                async def only_document(route):
                    if route.request.resource_type == "document":
                        await route.continue_()
                    else:
                        await route.abort()

                await page.route("**/*", only_document)
                resp = await page.goto(url, wait_until="commit", timeout=30000)
                return (resp.status, await resp.text()) if resp else (0, "")
            finally:
                await page.close()

    async def _fetch_full(self, url: str) -> tuple[int, str]:
        async with self._sem:
            page = await self._ctx.new_page()
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                return (resp.status if resp else 0), await page.content()
            finally:
                await page.close()

    def get(self, url: str) -> tuple[int, str]:
        """(HTTP status, HTML). Status 0 when the page did not load.

        Raises BrowserUnavailable when no browser can be started at all.
        """
        self._ensure()
        for fetch in (self._fetch_lite, self._fetch_full):
            try:
                status, html = asyncio.run_coroutine_threadsafe(fetch(url), self._loop).result(timeout=120)
            except Exception:  # noqa: BLE001 - any browser failure is just a failed fetch
                status, html = 0, ""
            if status:
                return status, html
        return 0, ""
