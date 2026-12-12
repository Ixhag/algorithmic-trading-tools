"""Fixes from the Nov 17 review: file naming, minute-bar months, Yahoo retries, health."""

from datetime import datetime, timezone

import pandas as pd
import pytest

from retail_scrapper import prices, storage
from test_prices import MinuteFake, cfg, price_store


@pytest.fixture
def store(tmp_path, monkeypatch):
    return price_store(tmp_path, monkeypatch)


def test_files_written_after_compaction_never_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "RAW", tmp_path / "raw")
    run = "2026-11-01T00:00:00Z"
    for i in range(5):
        storage.append("fetch_log", [{"run_ts": run, "retailer": "x", "url": f"u{i}", "ok": True}], run)
    folder = tmp_path / "raw" / "fetch_log"
    for f in sorted(folder.glob("*.parquet"))[:3]:      # what `compact` does to a long run's older files
        f.unlink()
    storage.append("fetch_log", [{"run_ts": run, "retailer": "x", "url": "new", "ok": True}], run)
    assert storage.connect().execute("SELECT count(*) FROM fetch_log").fetchone()[0] == 3
    assert not list(folder.glob("*.tmp"))


def test_month_covered_by_daily_topups_is_not_downloaded_again(store):
    c = cfg(price_bars_start="2026-09-01", price_benchmarks=[], retailer_tickers={})
    fake = MinuteFake()
    prices.update(c, tickers=["HBB"], alpaca=fake, now=datetime(2026, 10, 2, 21, tzinfo=timezone.utc),
                  yahoo=lambda s, st: {}, log=lambda *_: None)
    for day in range(3, 32):                              # daily top-ups through October
        prices.update(c, tickers=["HBB"], alpaca=fake, now=datetime(2026, 10, day, 21, tzinfo=timezone.utc),
                      yahoo=lambda s, st: {}, log=lambda *_: None)
    fake.minute_requests.clear()
    prices.update(c, tickers=["HBB"], alpaca=fake, now=datetime(2026, 11, 2, 21, tzinfo=timezone.utc),
                  yahoo=lambda s, st: {}, log=lambda *_: None)
    assert [r[1][:7] for r in fake.minute_requests if r[0] == "HBB"] == ["2026-10"]   # the top-up only
    assert "202610" in prices.load_state()["bars"]["HBB"]["months"]


def test_minute_reads_only_the_years_and_days_asked_for(store):
    for year, day in ((2025, "2025-06-02"), (2026, "2026-06-01")):
        t = pd.Timestamp(f"{day} 09:30", tz=prices.ET).value
        df = pd.DataFrame({"ticker": ["HBB"] * 2, "t": [t, t + 86_400 * 10**9], "o": [10_000] * 2, "h": [10_000] * 2,
                           "l": [10_000] * 2, "c": [10_000] * 2, "v": [1, 1], "n": [1, 1], "vw": [10_000] * 2})
        (prices.MINUTE / "HBB").mkdir(parents=True, exist_ok=True)
        df.to_parquet(prices.MINUTE / "HBB" / f"{year}.parquet", index=False)
    got = prices.minute("HBB", "2026-06-01", "2026-06-01")
    assert len(got) == 1 and got["ts_et"].iloc[0].strftime("%Y-%m-%d %H:%M") == "2026-06-01 09:30"
    assert len(prices.minute("HBB")) == 4


def test_yahoo_tickers_that_fail_are_asked_again_once():
    calls = []

    class Flaky:
        def __init__(self, sym):
            self.sym = sym

        def history(self, **kw):
            calls.append(self.sym)
            if self.sym == "AAA" and calls.count("AAA") == 1:
                raise RuntimeError("Too Many Requests")
            if self.sym == "DEAD":
                return pd.DataFrame()
            return pd.DataFrame({"Close": [1.0]}, index=pd.to_datetime(["2026-01-02"]))

    syms = [prices.Symbol("AAA", "OTC", "yahoo", "USD", "company"), prices.Symbol("BBB", "OTC", "yahoo", "USD", "company"),
            prices.Symbol("DEAD", "OTC", "yahoo", "USD", "company", active=False)]
    waits = []
    got = prices.yahoo_history(syms, "2016-01-04", sleep=waits.append, ticker_cls=Flaky)
    assert not got["AAA"].empty and got["DEAD"].empty
    assert calls == ["AAA", "BBB", "DEAD", "AAA"]          # the inactive one isn't retried
    assert prices.YAHOO_RETRY_WAIT in waits


def test_split_found_under_alpacas_spelling_triggers_full_download(store, monkeypatch):
    monkeypatch.setattr(prices, "path_for", lambda t: store / "exists")
    (store / "exists").write_text("x")
    actions = pd.DataFrame([{"ticker": "BRK.B", "action_type": "forward_splits", "ex_date": "2026-11-10"}])
    state = {"tickers": {"BRK-B": {"full": "2026-11-01"}}}
    from datetime import date
    assert prices._needs_full("BRK-B", state, actions, date(2026, 11, 12), cfg(), False)


def test_health_summarises_the_last_run(tmp_path, monkeypatch):
    from retail_scrapper import cli, config, prices as pr

    monkeypatch.setattr(storage, "RAW", tmp_path / "raw")
    monkeypatch.setattr(config, "CACHE", tmp_path)
    monkeypatch.setattr(pr, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(pr, "PRICES", tmp_path / "prices")
    run = "2026-11-16T07:00:00Z"
    log = [{"run_ts": run, "retailer": "ulta", "url": f"u{i}", "status": 200, "method": "browser", "ok": True}
           for i in range(9)]
    log += [{"run_ts": run, "retailer": "ulta", "url": "x", "status": 403, "method": "browser", "ok": False},
            {"run_ts": run, "retailer": "walmart", "url": "w", "status": 403, "method": "http", "ok": False},
            {"run_ts": run, "retailer": "walmart", "url": "w2", "status": 0, "method": "pace", "ok": True}]
    storage.append("fetch_log", log, run)
    storage.append("products", [{"run_ts": run, "retailer": "ulta", "ticker": "ELF", "product_id": "p1"}], run)
    (tmp_path / "pending_ulta.json").write_text('{"p2": {}, "p3": {}}')
    text = cli.health_text(cfg())
    ulta = next(line for line in text.splitlines() if line.startswith("ulta"))
    walmart = next(line for line in text.splitlines() if line.startswith("walmart"))
    assert ulta.split()[1:7] == ["10", "90%", "1", "1", "1", "2"]
    assert "most pages refused" in walmart and walmart.split()[1] == "1"     # the pause entry isn't a page
    assert "none stored yet" in text
