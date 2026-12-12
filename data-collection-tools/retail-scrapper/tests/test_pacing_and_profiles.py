"""Fixes: pacing reacts only to a page's final result, the learned floor can't ratchet up
for good, stores whose plain requests are always walled go straight to the browser, and
Camoufox and the Playwright fallback each keep their own profile and Amazon sign-in."""

from retail_scrapper import config
from retail_scrapper.collectors import amazon
from retail_scrapper.config import load_config
from retail_scrapper.fetch import BrowserService, Fetcher, Page


def _cfg():
    cfg = load_config()
    cfg.delay_seconds, cfg.min_delay_seconds, cfg.store_delays, cfg.store_min_delays = 6, 0.5, {}, {}
    cfg.respect_robots = cfg.respect_crawl_delay = False
    return cfg


def test_bot_wall_then_browser_success_does_not_slow_the_store(monkeypatch):
    cfg = _cfg()
    walled = Page("u", 200, "captcha", "http", True)
    monkeypatch.setattr(Fetcher, "_http", lambda self, url, headers=None: walled)
    monkeypatch.setattr(Fetcher, "_browser_get", lambda self, url, wait_for=None, **kw: Page(url, 200, "x" * 70000, "browser", False))
    monkeypatch.setattr(Fetcher, "_wait", lambda self, host, retailer="", url="": None)
    f = Fetcher(cfg)
    for i in range(12):
        f.get(f"https://www.amazon.com/dp/{i}", "amazon")
    assert f.current_delay("www.amazon.com", "amazon") < 6          # sped up; before the fix: ~84 s
    assert "www.amazon.com" not in f._learned_floor


def test_walled_store_goes_straight_to_browser_and_retries_http_now_and_then(monkeypatch):
    cfg = _cfg()
    calls = []
    monkeypatch.setattr(Fetcher, "_http", lambda self, url, headers=None: calls.append("http") or Page(url, 200, "captcha", "http", True))
    monkeypatch.setattr(Fetcher, "_browser_get", lambda self, url, wait_for=None, **kw: calls.append("browser") or Page(url, 200, "x" * 70000, "browser", False))
    monkeypatch.setattr(Fetcher, "_wait", lambda self, host, retailer="", url="": None)
    f = Fetcher(cfg)
    for i in range(3):
        f.get(f"https://www.walmart.com/ip/{i}", "walmart")
    assert calls == ["http", "browser"] * 3
    calls.clear()
    for i in range(99):
        f.get(f"https://www.walmart.com/ip/x{i}", "walmart")
    assert calls == ["browser"] * 99                                 # one request per page now
    calls.clear()
    f.get("https://www.walmart.com/ip/probe", "walmart")             # 100th page: plain HTTP tried again
    assert calls == ["http", "browser"]


def test_learned_floor_set_once_per_bad_stretch_and_wears_off():
    cfg = _cfg()
    f = Fetcher(cfg)
    h = "www.amazon.com"
    for _ in range(3):                                               # still above the 0.5 s minimum
        f._feedback(h, "amazon", True)
    fast = f.current_delay(h, "amazon")
    assert fast > 2
    for _ in range(3):                                               # one bad stretch, 3 blocks
        f._feedback(h, "amazon", False)
    assert abs(f._learned_floor[h] - fast * Fetcher.LEARNED_FLOOR_FRAC) < 1e-9              # from the first block only
    f._next_slot.clear()
    f._feedback(h, "amazon", False)                                  # still the same stretch after the pause
    assert abs(f._learned_floor[h] - fast * Fetcher.LEARNED_FLOOR_FRAC) < 1e-9
    for _ in range(100):
        f._feedback(h, "amazon", True)
    assert abs(f.current_delay(h, "amazon") - fast * Fetcher.LEARNED_FLOOR_FRAC) < 1e-9     # settles just slower than the failing rate
    for _ in range(400):
        f._feedback(h, "amazon", True)
    assert h not in f._learned_floor                                 # wore off after a long clean stretch
    assert f.current_delay(h, "amazon") == 0.5


def test_floor_climbs_until_the_store_stops_blocking():
    """A store that blocks anything faster than 3 s: the floor climbs in 15% steps past it."""
    cfg = _cfg()
    f = Fetcher(cfg)
    h, blocks, waits = "www.walmart.com", 0, []
    for _ in range(3000):
        f._next_slot.clear()
        d = f.current_delay(h, "walmart")
        waits.append(d)
        ok = d >= 3.0
        blocks += not ok
        f._feedback(h, "walmart", ok)
    typical = sorted(waits[1000:])[1000]             # median wait once settled
    assert 3.0 <= typical < 3.0 * 1.15 * 1.05        # just above the store's limit (~3.4 s)
    assert blocks < 3000 * 0.015                     # ~1 per 115 pages: the wear-off re-testing it


def test_engine_chromium_launches_chromium_and_profiles_are_separate(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROFILES", tmp_path / "profiles")
    cfg = _cfg()
    assert BrowserService(cfg).playwright_browser == "firefox"       # camoufox engine: fallback browser
    cfg.engine = "chromium"
    assert BrowserService(cfg).playwright_browser == "chromium"      # before the fix: firefox
    cfg.engine = "camoufox"
    names = {config.profile_name(cfg, e) for e in ("camoufox", "firefox", "chromium")}
    assert names == {"scrapping", "scrapping-firefox", "scrapping-chromium"}


def test_amazon_sign_in_is_per_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(amazon, "SESSION_FILE", tmp_path / "amazon_session.json")
    amazon.set_session_status("www.amazon.com", "active", "scrapping")
    amazon.set_session_status("www.amazon.com", "expired", "scrapping-firefox")   # fallback not signed in
    assert amazon.session_status("www.amazon.com", "scrapping") == "active"       # Camoufox's stays active
    assert amazon.session_status("www.amazon.com", "scrapping-firefox") == "expired"


def test_html_only_reads_for_walled_store_and_full_load_when_refused(monkeypatch):
    cfg = _cfg()
    walled = Page("u", 200, "captcha", "http", True)
    calls = []
    monkeypatch.setattr(Fetcher, "_http", lambda self, url, headers=None: walled)
    monkeypatch.setattr(Fetcher, "_wait", lambda self, *a, **k: None)
    f = Fetcher(cfg)
    lite_ok = {"v": True}

    def lite(url):
        calls.append("lite")
        return Page(url, 200, "x" * 70000, "lite", False) if lite_ok["v"] else Page(url, 200, "captcha", "lite", True)

    def full(url, wait_for=None, **kw):
        calls.append("full")
        return Page(url, 200, "x" * 70000, "browser", False)

    monkeypatch.setattr(f.browser, "get_lite", lite)
    monkeypatch.setattr(Fetcher, "_browser_get", lambda self, url, wait_for=None, **kw: full(url, wait_for, **kw))
    for i in range(4):
        assert not f.get(f"https://www.walmart.com/ip/{i}", "walmart").blocked
    assert calls == ["lite"] * 4                                     # HTML only, no full page loads
    calls.clear()
    f.get("https://www.walmart.com/ip/c", "walmart", capture=("reviews",))
    assert calls == ["full"]                                         # captured data needs the full page
    calls.clear()
    lite_ok["v"] = False
    for i in range(5):
        f.get(f"https://www.walmart.com/ip/z{i}", "walmart")
    assert calls == ["lite", "full"] * 3 + ["full", "full"]          # refused 3 times: full loads only
