"""Browser engine selection and the adaptive-pacing learned floor.

- Camoufox is the default engine; firefox/chromium remain as fallbacks (via Playwright).
- The adaptive wait probes faster rates after clean responses, then on a block records
  a soft "learned floor" at 115% of the delay that was active, so the wait settles just
  slower than the rate that failed.
"""

from __future__ import annotations

import yaml
import pytest

from retail_scrapper.config import load_config


def _write_config(tmp_path, **collection_overrides):
    """Write a minimal config.yaml for load_config to parse."""
    collection = {"engine": "camoufox", "humanize": True, "respect_robots": False}
    collection.update(collection_overrides)
    data = {
        "schedule": {"collect_every_days": 7},
        "universe": {"mode": "watchlist"},
        "screening": {"retailer": "amazon"},
        "collection": collection,
        "report": {"period": "quarter"},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_config_defaults_to_camoufox(tmp_path, monkeypatch):
    monkeypatch.setattr("retail_scrapper.config.ENV_FILE", tmp_path / ".env")
    cfg = load_config(_write_config(tmp_path))
    assert cfg.engine == "camoufox"
    assert cfg.humanize is True
    assert cfg.browser == "firefox"  # fallback stays firefox


def test_config_accepts_firefox_and_chromium(tmp_path, monkeypatch):
    monkeypatch.setattr("retail_scrapper.config.ENV_FILE", tmp_path / ".env")
    cfg_ff = load_config(_write_config(tmp_path, engine="firefox"))
    assert cfg_ff.engine == "firefox"
    cfg_ch = load_config(_write_config(tmp_path, engine="chromium"))
    assert cfg_ch.engine == "chromium"


def test_config_rejects_bad_engine(tmp_path, monkeypatch):
    monkeypatch.setattr("retail_scrapper.config.ENV_FILE", tmp_path / ".env")
    with pytest.raises(SystemExit, match="engine"):
        load_config(_write_config(tmp_path, engine="chrome"))


def test_min_delay_default_is_low(tmp_path, monkeypatch):
    """Floor is 0.5s so adaptive logic can probe each site's natural limit."""
    monkeypatch.setattr("retail_scrapper.config.ENV_FILE", tmp_path / ".env")
    cfg = load_config(_write_config(tmp_path))
    # Default from the schema when config.yaml omits it.
    assert cfg.min_delay_seconds == 0.5


def test_browser_service_tracks_configured_engine(tmp_path, monkeypatch):
    """BrowserService records the configured engine without launching anything."""
    monkeypatch.setattr("retail_scrapper.config.ENV_FILE", tmp_path / ".env")
    cfg = load_config(_write_config(tmp_path, engine="firefox"))
    from retail_scrapper.fetch import BrowserService

    svc = BrowserService(cfg)
    assert svc.cfg.engine == "firefox"
    assert svc._cam is None


def test_learned_floor_prevents_oscillation(tmp_path, monkeypatch):
    """After a block, the learned floor settles just above the delay that caused it, and
    future speedups cannot drop back under that floor."""
    monkeypatch.setattr("retail_scrapper.config.ENV_FILE", tmp_path / ".env")
    cfg = load_config(_write_config(tmp_path, delay_seconds=10, min_delay_seconds=0.1,
                                    respect_robots=False, store_delays={}, store_min_delays={}))
    from retail_scrapper.fetch import Fetcher

    f = Fetcher(cfg)
    try:
        host, retailer, url = "www.example.com", "amazon", "https://www.example.com/x"
        d0 = f.current_delay(host, retailer, url)
        assert d0 == 10.0

        # Many clean responses: the delay probes downward from 10 toward min.
        for _ in range(8):                       # 10 s * SPEEDUP**8 = ~1.7 s at 20% per response
            f._feedback(host, retailer, True, 0.0, url)
        d_fast = f.current_delay(host, retailer, url)
        assert d_fast < 2.0 and d_fast > cfg.min_delay_seconds

        # A block at that fast rate: the learned floor records 1.15 * that delay.
        f._feedback(host, retailer, False, 0.0, url)
        learned = f._learned_floor[host]
        assert learned == pytest.approx(d_fast * Fetcher.LEARNED_FLOOR_FRAC, rel=1e-6)
        assert learned > d_fast
        assert learned > cfg.min_delay_seconds  # well above the config minimum

        # Many more clean responses: delay shrinks back, but not below the learned floor.
        for _ in range(100):
            f._feedback(host, retailer, True, 0.0, url)
        d_after = f.current_delay(host, retailer, url)
        assert d_after >= learned - 1e-6
    finally:
        f.close()


def test_learned_floor_strengthens_on_repeated_blocks(tmp_path, monkeypatch):
    """Each new block at a higher delay raises the learned floor; it never falls."""
    monkeypatch.setattr("retail_scrapper.config.ENV_FILE", tmp_path / ".env")
    cfg = load_config(_write_config(tmp_path, delay_seconds=10, min_delay_seconds=0.1,
                                    respect_robots=False, store_delays={}, store_min_delays={}))
    from retail_scrapper.fetch import Fetcher

    f = Fetcher(cfg)
    try:
        host, retailer, url = "www.example.com", "amazon", "https://www.example.com/x"
        for _ in range(8):                       # 10 s * SPEEDUP**8 = ~1.7 s at 20% per response
            f._feedback(host, retailer, True, 0.0, url)
        f._feedback(host, retailer, False, 0.0, url)
        first_floor = f._learned_floor[host]
        # Block again (strikes do not pause since the previous one was the first).
        f._feedback(host, retailer, False, 0.0, url)
        # Current delay is now higher (doubled from the first block), so a block here
        # should push the learned floor UP, never down.
        second_floor = f._learned_floor[host]
        assert second_floor >= first_floor
    finally:
        f.close()
