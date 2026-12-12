"""Stock price store for backtesting: Alpaca (US) and Yahoo (Canada/OTC) into chart-data/."""

from datetime import datetime, timezone

import pandas as pd
import pytest

from retail_scrapper import prices
from retail_scrapper.config import load_config


@pytest.fixture
def store(tmp_path, monkeypatch):
    return price_store(tmp_path, monkeypatch)


def price_store(tmp_path, monkeypatch):
    """Point the price store and the watchlist at a temporary folder (shared with other tests)."""
    monkeypatch.setattr(prices, "PRICES", tmp_path / "prices")
    monkeypatch.setattr(prices, "DAILY", tmp_path / "prices" / "daily")
    monkeypatch.setattr(prices, "CA_FILE", tmp_path / "prices" / "corporate_actions.parquet")
    monkeypatch.setattr(prices, "STATE_FILE", tmp_path / "prices" / "state.json")
    monkeypatch.setattr(prices, "MINUTE", tmp_path / "prices" / "bars_1min")
    ref = tmp_path / "reference"
    ref.mkdir()
    (ref / "watchlist.csv").write_text(
        "ticker,exchange,company,country,brands,active,notes\n"
        "HBB,NYSE,Hamilton Beach,US,Hamilton Beach,yes,\n"
        "OLPX,NASDAQ,Olaplex,US,Olaplex,no,taken private\n"
        "DII.B.TO,TSX,Dorel,CA,Cannondale,yes,\n"
        "MLKMF,OTC,Mitsubishi,JP,x,yes,\n")
    monkeypatch.setattr(prices, "REFERENCE", ref)
    return tmp_path


def cfg(keys=True, **kw):
    import copy

    c = copy.copy(load_config())
    c.alpaca_key, c.alpaca_secret = ("k", "s") if keys else ("", "")
    c.price_benchmarks, c.retailer_tickers = ["SPY"], {"target": "TGT"}
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def bar(day, c, v=100):
    # Alpaca stamps daily bars at midnight Eastern: 05:00Z in winter, 04:00Z in summer.
    hour = "04" if "-07-" in day else "05"
    return {"t": f"{day}T{hour}:00:00Z", "o": c, "h": c, "l": c, "c": c, "v": v, "n": 5, "vw": c}


class FakeAlpaca:
    """Stands in for prices.Alpaca: answers from a table, records each request."""

    def __init__(self, data, actions=()):
        self.data, self.actions, self.requests = data, list(actions), []

    def bars(self, syms, start, end, adjustment):
        self.requests.append((tuple(syms), start, adjustment))
        return {s: [b for b in self.data.get(s, {}).get(adjustment, []) if b["t"][:10] >= start[:10]]
                for s in syms if s in self.data}

    def corporate_actions(self, syms, start, end):
        return [a for a in self.actions if a["ticker"] in syms]


def test_routing_includes_inactive_benchmarks_and_retailers(store):
    s = {x.ticker: x for x in prices.symbols(cfg())}
    assert set(s) == {"HBB", "OLPX", "DII.B.TO", "MLKMF", "SPY", "TGT"}
    assert s["OLPX"].source == "alpaca" and s["OLPX"].active is False          # no survivorship bias
    assert s["DII.B.TO"].source == "yahoo" and s["DII.B.TO"].currency == "CAD"
    assert s["MLKMF"].source == "yahoo" and s["SPY"].source == "alpaca"
    assert {x.source for x in prices.symbols(cfg(keys=False))} == {"yahoo"}   # no keys: all Yahoo
    assert prices.yahoo_symbol("DII.B.TO") == "DII-B.TO" and prices.alpaca_symbol("BRK-B") == "BRK.B"


def test_alpaca_pages_and_rate_limit():
    class Resp:
        def __init__(self, code, body, headers=None):
            self.status_code, self._b, self.headers, self.text = code, body, headers or {}, ""

        def json(self):
            return self._b

    answers = [Resp(429, {}, {"X-RateLimit-Reset": "0"}),
               Resp(200, {"bars": {"A": [bar("2026-01-02", 1)]}, "next_page_token": "p2"}),
               Resp(200, {"bars": {"A": [bar("2026-01-05", 2)], "B": [bar("2026-01-05", 3)]},
                          "next_page_token": None})]
    seen = []

    class Session:
        headers = {}

        def get(self, url, params, timeout):
            seen.append(dict(params))
            return answers.pop(0)

    waits = []
    a = prices.Alpaca("k", "s", session=Session(), sleep=waits.append)
    out = a.bars(["A", "B"], "2026-01-01", "2026-01-06", "raw")
    assert len(out["A"]) == 2 and len(out["B"]) == 1 and waits            # waited after the 429
    assert seen[-1]["page_token"] == "p2" and seen[0]["feed"] == "sip" and seen[0]["timeframe"] == "1Day"


def test_eastern_dates_and_three_adjustments():
    raw = [bar("2026-07-01", 100.0), bar("2026-07-02", 50.0, 200)]
    split = [bar("2026-07-01", 50.0, 200), bar("2026-07-02", 50.0, 200)]
    adj = [bar("2026-07-01", 49.0), bar("2026-07-02", 49.5)]
    df = prices.alpaca_frame("X", raw, split, adj)
    assert list(df["date"]) == ["2026-07-01", "2026-07-02"]                 # 04:00Z is still that day in ET
    assert list(df["close"]) == [100.0, 50.0] and list(df["close_split"]) == [50.0, 50.0]
    assert list(df["volume_split"]) == [200, 200] and list(df["close_adj"]) == [49.0, 49.5]


def test_full_then_incremental_then_split_triggers_full(store):
    data = {s: {adj: [bar("2026-01-02", 10), bar("2026-01-05", 11)] for adj in ("raw", "split", "all")}
            for s in ("HBB", "OLPX", "SPY", "TGT")}
    fake = FakeAlpaca(data)
    yahoo_calls = []

    def yahoo(syms, start):
        yahoo_calls.append([s.ticker for s in syms])
        idx = pd.to_datetime(["2026-01-02", "2026-01-05"])
        return {s.ticker: pd.DataFrame({"Open": [5, 5], "High": [5, 5], "Low": [5, 5], "Close": [5.0, 5.5],
                                        "Adj Close": [4.9, 5.5], "Volume": [10, 10], "Dividends": [0, 0.1],
                                        "Stock Splits": [0, 0]}, index=idx) for s in syms}

    t1 = datetime(2026, 1, 6, 22, tzinfo=timezone.utc)
    c = prices.update(cfg(), alpaca=fake, now=t1, yahoo=yahoo, log=lambda *_: None, minute_bars=False)
    assert c["tickers"] == 6 and c["full"] == 6 and c["failed"] == 0
    assert sorted(yahoo_calls[0]) == ["DII.B.TO", "MLKMF"]
    assert all(r[1] == "2016-01-04" for r in fake.requests)
    assert prices.read_ticker("DII.B.TO")["currency"].iloc[0] == "CAD"

    # Next day: only a short top-up (10-day overlap), merged onto the stored history.
    for adj in ("raw", "split", "all"):
        data["HBB"][adj].append(bar("2026-01-06", 12))
    fake.requests.clear()
    prices.update(cfg(), alpaca=fake, now=datetime(2026, 1, 7, 22, tzinfo=timezone.utc), yahoo=yahoo,
                  log=lambda *_: None, minute_bars=False)
    assert all(r[1] == "2025-12-26" for r in fake.requests)
    assert list(prices.read_ticker("HBB")["date"]) == ["2026-01-02", "2026-01-05", "2026-01-06"]

    # A split with a new ex-date: HBB alone is downloaded in full again.
    fake.actions = [prices.ca_row("forward_splits", {"id": "s1", "symbol": "HBB", "ex_date": "2026-01-08",
                                                     "process_date": "2026-01-08"}, "alpaca")]
    fake.requests.clear()
    prices.update(cfg(), alpaca=fake, now=datetime(2026, 1, 8, 22, tzinfo=timezone.utc), yahoo=yahoo,
                  log=lambda *_: None, minute_bars=False)
    full = {s for syms, start, _ in fake.requests if start == "2016-01-04" for s in syms}
    assert full == {"HBB"}
    assert len(pd.read_parquet(prices.CA_FILE).query("id == 's1'")) == 1


def test_yahoo_raw_prices_rebuilt_from_splits():
    idx = pd.to_datetime(["2026-03-02", "2026-03-03", "2026-03-04"])
    # A 2-for-1 split on 03-03: Yahoo shows 03-02 already halved (50), traded at 100.
    hist = pd.DataFrame({"Open": [50.0, 51, 52], "High": [50.0, 51, 52], "Low": [50.0, 51, 52],
                         "Close": [50.0, 51, 52], "Adj Close": [49.0, 50.5, 52], "Volume": [200, 100, 100],
                         "Dividends": [0, 0, 0.25], "Stock Splits": [0, 2.0, 0]}, index=idx)
    df, acts = prices.yahoo_frame("ATZ.TO", hist, "CAD")
    assert list(df["close"]) == [100.0, 51.0, 52.0] and list(df["volume"]) == [100, 100, 100]
    assert list(df["close_split"]) == [50.0, 51.0, 52.0] and list(df["close_adj"]) == [49.0, 50.5, 52.0]
    kinds = sorted(a["action_type"] for a in acts)
    assert kinds == ["cash_dividends", "forward_splits"]


def test_missing_from_alpaca_falls_back_to_yahoo_and_views(store, monkeypatch):
    fake = FakeAlpaca({"SPY": {a: [bar("2026-01-02", 10), bar("2026-01-05", 11)] for a in ("raw", "split", "all")}})
    got = []

    def yahoo(syms, start):
        got.extend(s.ticker for s in syms)
        return {}

    msgs = []
    c = prices.update(cfg(), alpaca=fake, now=datetime(2026, 1, 6, 22, tzinfo=timezone.utc), yahoo=yahoo,
                      log=msgs.append, minute_bars=False)
    assert {"HBB", "OLPX", "TGT"} <= set(got)          # Alpaca had nothing -> tried on Yahoo
    assert c["tickers"] == 1 and c["failed"] == 5 and any("no prices for 5" in m for m in msgs)

    from retail_scrapper import storage
    monkeypatch.setattr(storage, "has_table", lambda t: False)
    con = storage.connect()
    r = con.execute("SELECT ticker, round(ret, 4) FROM price_returns WHERE ret IS NOT NULL").fetchall()
    assert r == [("SPY", 0.1)]
    closes = prices.adjusted_closes(["spy"], "2026-01-01")
    assert list(closes["ticker"]) == ["spy", "spy"] and list(closes["close"]) == [10, 11]


class MinuteFake(FakeAlpaca):
    """Two bars per requested window, at its first two minutes; VSCO only answers with asof."""

    def __init__(self):
        super().__init__({})
        self.minute_requests = []

    def minute_bars(self, sym, start, end, asof=None):
        self.minute_requests.append((sym, start[:10], end[:10], asof))
        if sym == "OLPX" and not asof:
            raise prices.AlpacaError(422, "invalid symbol")
        t0 = datetime.fromisoformat(start.replace("Z", "+00:00"))
        return [{"t": (t0 + pd.Timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "o": 10.1234, "h": 10.2,
                 "l": 10.0, "c": 10.15, "v": 100, "n": 3, "vw": 10.12} for i in range(2)]


def test_minute_bars_topup_backfill_compact_and_view(store, monkeypatch):
    c = cfg(price_bars_start="2026-09-01", price_benchmarks=[], retailer_tickers={})
    fake = MinuteFake()
    now = datetime(2026, 11, 16, 21, tzinfo=timezone.utc)
    got = prices.update(c, tickers=["HBB", "OLPX"], alpaca=fake, now=now, yahoo=lambda s, st: {},
                        log=lambda *_: None)
    # top-up of November, then October, then September, each ticker before the next month
    labels = [(r[0], r[1][:7], r[3] is not None) for r in fake.minute_requests]
    assert labels[:2] == [("HBB", "2026-11", False), ("OLPX", "2026-11", False)]
    assert ("OLPX", "2026-11", True) in labels                       # renamed/delisted: retried with asof
    assert [l[1] for l in labels if l[0] == "HBB"] == ["2026-11", "2026-10", "2026-09"]
    # October's window starts at midnight Eastern (04:00 UTC in summer time)
    assert any(r[0] == "HBB" and r[1] == "2026-10-01" for r in fake.minute_requests)
    st = prices.load_state()
    assert sorted(st["bars"]["HBB"]["months"]) == ["202609", "202610"] and st["minute_summary"]["months_done"] == 4
    assert got["minute_rows"] == 12 and "4/4 ticker-months" in got["minute_note"]

    # merged into one yearly file per ticker; run files gone; prices stored x 10,000
    assert not list((prices.MINUTE / "_runs").rglob("*.parquet"))
    raw = pd.read_parquet(prices.MINUTE / "HBB" / "2026.parquet")
    assert len(raw) == 6 and raw["o"].iloc[0] == 101234 and raw["t"].is_monotonic_increasing
    bars = prices.minute("HBB")
    assert bars["o"].iloc[0] == 10.1234 and str(bars["ts_et"].iloc[0].tz) == "America/New_York"

    # next run: nothing left to backfill, a top-up only from where it stopped; duplicates merged away
    fake.minute_requests.clear()
    later = now + pd.Timedelta(days=1)
    prices.update(c, tickers=["HBB", "OLPX"], alpaca=fake, now=later, yahoo=lambda s, st: {}, log=lambda *_: None)
    assert {r[1] for r in fake.minute_requests} == {"2026-11-16"}
    assert len(pd.read_parquet(prices.MINUTE / "HBB" / "2026.parquet")) == 8

    from retail_scrapper import storage
    monkeypatch.setattr(storage, "has_table", lambda t: False)
    row = storage.connect().execute("SELECT o, strftime(ts_et, '%H:%M') FROM price_bars_1min "
                                    "WHERE ticker = 'HBB' ORDER BY t LIMIT 1").fetchone()
    assert row == (10.1234, "00:00")
    assert "1-minute bars" in prices.coverage_text(c)


def test_minute_bars_time_box_and_disk_cap(store):
    c = cfg(price_bars_start="2026-01-01", price_benchmarks=[], retailer_tickers={}, price_max_disk_gb=0)
    fake = MinuteFake()
    got = prices.update(c, tickers=["HBB"], alpaca=fake, now=datetime(2026, 11, 16, 21, tzinfo=timezone.utc),
                        yahoo=lambda s, st: {}, log=lambda *_: None)
    assert not fake.minute_requests and "disk cap" in got["minute_note"]
    assert "CAP REACHED" in prices.coverage_text(c)
    c.price_max_disk_gb = 200
    got = prices.update(c, tickers=["HBB"], alpaca=fake, now=datetime(2026, 11, 16, 21, tzinfo=timezone.utc),
                        yahoo=lambda s, st: {}, log=lambda *_: None, minutes=0)
    assert not fake.minute_requests and "time box" in got["minute_note"]


def test_requests_are_spaced_to_the_rate_limit(monkeypatch):
    waits = []

    class Session:
        headers = {}

        def get(self, url, params, timeout):
            class R:
                status_code, headers, text = 200, {}, ""

                def json(self):
                    return {"bars": []}
            return R()

    a = prices.Alpaca("k", "s", session=Session(), sleep=waits.append, per_minute=120)
    a.get("u", {})
    a.get("u", {})
    assert waits and 0 < waits[0] <= 0.5


def test_one_update_at_a_time(store):
    prices.PRICES.mkdir(parents=True)
    (prices.PRICES / ".lock").write_text("123")
    with pytest.raises(prices.Busy):
        prices.update(cfg(), alpaca=FakeAlpaca({}), yahoo=lambda s, st: {}, log=lambda *_: None)
    (prices.PRICES / ".lock").unlink()
    prices.update(cfg(), tickers=["SPY"], alpaca=FakeAlpaca({}), yahoo=lambda s, st: {}, log=lambda *_: None,
                  minute_bars=False)
    assert not (prices.PRICES / ".lock").exists()


def test_report_and_data_folders_from_env(tmp_path):
    from retail_scrapper import config

    p, ok = config._folder({"REPORTS_DIR": str(tmp_path / "usb" / "reports")}, "REPORTS_DIR", tmp_path / "default")
    assert p == tmp_path / "usb" / "reports" and ok
    assert config._folder({}, "REPORTS_DIR", tmp_path / "default") == (tmp_path / "default", True)
    rel, _ = config._folder({"REPORTS_DIR": "my-reports"}, "REPORTS_DIR", tmp_path)
    assert rel == config.ROOT / "my-reports"
