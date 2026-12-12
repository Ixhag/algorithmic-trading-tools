"""Adaptive pacing: finding a site's ceiling and staying under it (retail-scrapper's method)."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from gov_contracts_scrapper import browser
from gov_contracts_scrapper.config import load_config
from gov_contracts_scrapper.fetch import Fetcher, HostBlocked
from gov_contracts_scrapper.pacing import Pacer, in_blackout

from conftest import FakeResp, FakeSession

WAR = "https://www.war.gov/News/Contracts/?Page=1"
API = "https://api.usaspending.gov/api/v2/x/"
ET = ZoneInfo("America/New_York")
SATURDAY = datetime(2026, 11, 14, 10, 0, tzinfo=ET).timestamp()       # no blackout on weekends
FRIDAY_5PM = datetime(2026, 11, 13, 17, 0, tzinfo=ET).timestamp()


@pytest.fixture
def acfg(cfg):
    hosts = cfg.settings["fetch"]["hosts"]
    hosts["war.gov"].update({"adaptive": True, "min_delay_seconds": 0.15, "speedup": 0.5,
                             "probe_blackout": ["14:30", "18:45"]})
    hosts["api.usaspending.gov"] = {"delay_seconds": 1.0, "jitter_seconds": 0.0, "adaptive": True,
                                    "min_delay_seconds": 0.2, "speedup": 0.5, "max_retries": 2}
    return cfg


def make(cfg, fake_time, responses):
    s = FakeSession(responses)
    return Fetcher(cfg, session=s, sleep=fake_time.sleep, clock=fake_time.clock, wall=fake_time.clock), s


def test_wait_shrinks_after_clean_responses_down_to_the_minimum(acfg, fake_time):
    fake_time.now = SATURDAY
    f, _ = make(acfg, fake_time, [])
    for _ in range(6):
        f.get(WAR, "dow")
    assert fake_time.sleeps == pytest.approx([0.6, 0.3, 0.15, 0.15, 0.15])


def test_block_sets_a_permanent_floor_that_the_next_run_respects(acfg, fake_time):
    fake_time.now = SATURDAY
    f, _ = make(acfg, fake_time, [FakeResp(), FakeResp(), FakeResp(403, b"Access Denied")])
    f.get(WAR, "dow")                      # wait becomes 0.6
    f.get(WAR, "dow")                      # wait becomes 0.3
    with pytest.raises(HostBlocked):
        f.get(WAR, "dow")                  # refused while waiting 0.3 s
    saved = json.loads((acfg.cache / "pacing.json").read_text())["www.war.gov"]
    assert saved["blocked_at_delay"] == pytest.approx(0.3)
    assert saved["floor"] == pytest.approx(0.345)            # 115% of the wait that failed

    fake_time.now += 2 * 3600 + 86400 * 7                      # a later Saturday, cooldown over
    f2, _ = make(acfg, fake_time, [])
    fake_time.sleeps.clear()
    for _ in range(150):                                       # far more than the decay threshold
        f2.get(WAR, "dow")
    assert min(fake_time.sleeps) == pytest.approx(0.345)       # never faster than the floor again
    assert "limit found: refused at 0.30 s" in Pacer(acfg, wall=fake_time.clock).summary()[0] or \
        "limit found" in f2.pacer.summary()[0]


def test_429_backs_off_and_floor_on_ordinary_hosts_wears_off(acfg, fake_time):
    f, _ = make(acfg, fake_time, [FakeResp(), FakeResp(429, b"slow"), FakeResp()])
    f.get(API, "usaspending")              # wait 0.5
    assert f.get(API, "usaspending").ok    # 429 at 0.5 -> floor 0.575, wait 1.0, retried
    rec = f.pacer.hosts["api.usaspending.gov"]
    assert rec["floor"] == pytest.approx(0.575) and rec["blocked_at_delay"] == pytest.approx(0.5)
    for _ in range(600):
        f.get(API, "usaspending")
    assert "floor" not in f.pacer.hosts["api.usaspending.gov"]           # worn off: probed again
    assert f.pacer.delay("api.usaspending.gov", f.policy("api.usaspending.gov")) == pytest.approx(0.2)


def test_no_probing_in_the_hours_before_the_5pm_list(acfg, fake_time):
    fake_time.now = FRIDAY_5PM
    f, _ = make(acfg, fake_time, [])
    for _ in range(5):
        f.get(WAR, "dow")
    assert fake_time.sleeps == pytest.approx([1.2] * 4)        # stays at delay_seconds
    assert in_blackout(["14:30", "18:45"], FRIDAY_5PM) and not in_blackout(["14:30", "18:45"], SATURDAY)
    assert not in_blackout(None, FRIDAY_5PM)


def test_hosts_without_adaptive_never_change(cfg, fake_time):
    f, _ = make(cfg, fake_time, [])
    for _ in range(5):
        f.get(WAR, "dow")
    assert fake_time.sleeps == pytest.approx([1.2] * 4) and f.pacer.hosts == {}


def test_browser_engine_is_used_and_falls_back_to_requests_when_no_browser_starts(cfg, fake_time, monkeypatch):
    cfg.settings["fetch"]["hosts"]["war.gov"]["engine"] = "camoufox"
    pages = []

    class FakeBrowser:
        def __init__(self, cfg, log=print):
            pass

        def get(self, url):
            pages.append(url)
            return 200, "<html>from browser</html>"

        def close(self):
            pass

    monkeypatch.setattr(browser, "BrowserService", FakeBrowser)
    f, s = make(cfg, fake_time, [])
    r = f.get(WAR, "dow")
    assert r.method == "browser" and "from browser" in r.text and s.calls == [] and pages == [WAR]
    f.close()

    class NoBrowser(FakeBrowser):
        def get(self, url):
            raise browser.BrowserUnavailable("Could not start a browser.")

    monkeypatch.setattr(browser, "BrowserService", NoBrowser)
    out = []
    f2, s2 = make(cfg, fake_time, [])
    f2.print = out.append
    assert f2.get(WAR, "dow").method == "http" and len(s2.calls) == 1
    f2.get(WAR, "dow")
    assert len(s2.calls) == 2 and sum("plain requests" in line for line in out) == 1


def test_camoufox_is_the_default_browser_with_playwright_fallback(cfg):
    b = browser.BrowserService(cfg)
    assert b.engine == "camoufox" and b.fallback == "firefox"


def test_data_and_reports_folders_from_env(tmp_path, monkeypatch):
    monkeypatch.delenv("DATA_DIR", raising=False)
    monkeypatch.delenv("REPORTS_DIR", raising=False)
    (tmp_path / "config.yaml").write_text("storage:\n  data_dir: fromyaml\n")
    cfg = load_config(root=tmp_path)
    assert cfg.data_dir == tmp_path / "fromyaml" and cfg.reports == tmp_path / "reports"
    ext = tmp_path / "ext"
    (tmp_path / ".env").write_text(f"DATA_DIR={ext / 'data'}\nREPORTS_DIR={ext / 'reports'}\n")
    cfg = load_config(root=tmp_path)
    assert cfg.data_dir == ext / "data" and cfg.reports == ext / "reports"
    (tmp_path / ".env").write_text("DATA_DIR=\nREPORTS_DIR=\n")
    assert load_config(root=tmp_path).data_dir == tmp_path / "fromyaml"
