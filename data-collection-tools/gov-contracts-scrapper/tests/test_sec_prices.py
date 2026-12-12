"""SEC EDGAR and Alpaca prices collectors, and compaction. No network."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pyarrow.parquet as pq
import pytest

from gov_contracts_scrapper import compact, prices, sec, state, storage, universe
from gov_contracts_scrapper.fetch import Fetcher

from conftest import FakeResp, FakeSession

RUN = "2026-11-13T23:00:00Z"
NOW = datetime(2026, 11, 13, 23, 0, tzinfo=timezone.utc)          # Friday 18:00 ET
DAYS = [d.date().isoformat() for d in pd.bdate_range("2026-06-01", "2026-11-13")]


def seed(cfg, usa=False):
    """Two matched awards: Kratos on the war.gov list, and (optionally) a USAspending row."""
    storage.append(cfg, "us_dow_awards", [
        {"source": "dow", "source_record_id": "dow:1:1:0", "list_date": "2026-09-10", "awardee": "Kratos", "effective_amount": 5e7},
        {"source": "dow", "source_record_id": "dow:2:1:0", "list_date": "2026-09-12", "awardee": "Calian", "effective_amount": 9e7}], RUN)
    m = [{"source": "dow", "record_id": "dow:1:1:0", "ticker": "KTOS", "exchange": "Nasdaq", "country": "US"},
         {"source": "dow", "record_id": "dow:2:1:0", "ticker": "CGY", "exchange": "TSX", "country": "CA"}]
    if usa:
        storage.append(cfg, "us_usaspending", [
            {"source": "usaspending", "source_record_id": "usa:a", "action_date": "2026-08-03", "obligation": 2.5e7},
            {"source": "usaspending", "source_record_id": "usa:b", "action_date": "2026-08-04", "obligation": 9e6}], RUN)
        m += [{"source": "usaspending", "record_id": "usa:a", "ticker": "MOG-A", "exchange": "NYSE", "country": "US"},
              {"source": "usaspending", "record_id": "usa:b", "ticker": "MOG-A", "exchange": "NYSE", "country": "US"}]
    storage.append(cfg, "matches", m, RUN)
    (cfg.cache / "universe").mkdir(parents=True, exist_ok=True)
    pd.DataFrame([["KTOS", "Nasdaq", "Kratos", "US", 1069258, "Kratos"], ["MOG-A", "NYSE", "Moog", "US", 67887, "Moog"],
                  ["CGY", "TSX", "Calian", "CA", "", "Calian"]], columns=universe.COLUMNS).to_csv(
        cfg.cache / "universe" / "universe.csv", index=False)


# SEC ----------------------------------------------------------------------------------
SUBMISSIONS = {"cik": "1069258", "filings": {"recent": {
    "accessionNumber": ["0001069258-26-000050", "0001069258-26-000041", "0001069258-18-000009"],
    "filingDate": ["2026-11-05", "2026-09-11", "2018-03-01"], "reportDate": ["2026-11-05", "2026-09-10", "2017-12-31"],
    "acceptanceDateTime": ["2026-11-05T16:05:31.000Z", "2026-09-11T08:31:02.000Z", "2018-03-01T17:00:00.000Z"],
    "form": ["8-K", "8-K", "10-K"], "items": ["2.02,9.01", "1.01,7.01", ""],
    "primaryDocument": ["ktos-8k.htm", "ktos-20260910.htm", "k.htm"],
    "primaryDocDescription": ["8-K", "8-K", "10-K"], "size": [41234, 39000, 9]},
    "files": [{"name": "CIK0001069258-submissions-001.json", "filingFrom": "2019-01-01", "filingTo": "2021-12-31"},
              {"name": "CIK0001069258-submissions-002.json", "filingFrom": "2010-01-01", "filingTo": "2018-12-31"}]}}
OVERFLOW = {"accessionNumber": ["0001069258-20-000007"], "filingDate": ["2020-02-24"], "reportDate": ["2019-12-29"],
            "acceptanceDateTime": ["2020-02-24T16:31:00.000Z"], "form": ["10-K"], "items": [""],
            "primaryDocument": ["ktos-10k.htm"], "primaryDocDescription": ["10-K"], "size": [1]}
# The same end date is reported in two filings (duplicate), and one date has two share classes.
SHARES = {"units": {"shares": [
    {"end": "2026-07-31", "val": 150000000, "accn": "0001069258-26-000030", "fy": 2026, "fp": "Q2", "form": "10-Q", "filed": "2026-08-05"},
    {"end": "2026-07-31", "val": 150000000, "accn": "0001069258-26-000045", "fy": 2026, "fp": "Q3", "form": "10-Q", "filed": "2026-11-04"},
    {"end": "2026-10-30", "val": 151000000, "accn": "0001069258-26-000045", "fy": 2026, "fp": "Q3", "form": "10-Q", "filed": "2026-11-04", "frame": "CY2026Q3I"},
    {"end": "2026-10-30", "val": 4000000, "accn": "0001069258-26-000045", "fy": 2026, "fp": "Q3", "form": "10-Q", "filed": "2026-11-04"}]}}


class Edgar(FakeSession):
    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "ua": headers["User-Agent"]})
        if "companyconcept/CIK0001069258" in url:
            return FakeResp(200, __import__("json").dumps(SHARES))
        if url.endswith("CIK0001069258.json"):
            return FakeResp(200, __import__("json").dumps(SUBMISSIONS))
        if "submissions-001" in url:
            return FakeResp(200, __import__("json").dumps(OVERFLOW))
        return FakeResp(404, "{}")


def test_sec_filings_with_exact_times_and_share_counts_without_double_counting(cfg):
    seed(cfg, usa=True)
    cfg.reference.mkdir(exist_ok=True)
    (cfg.reference / "cik_overrides.csv").write_text("ticker,cik,active_from,active_to\nOLDCO,12345,,2022-09\n")
    assert sec.us_tickers(cfg) == ["KTOS", "MOG-A"]                 # the TSX-only company is left out
    assert sec.cik_map(cfg)["KTOS"] == 1069258 and sec.cik_map(cfg)["OLDCO"] == 12345
    s = Edgar()
    f = Fetcher(cfg, session=s, sleep=lambda x: None)
    out = []
    r = sec.run(cfg, None, log=out.append, run_ts=RUN, fetcher=f)
    assert all(c["ua"] == "Test Person test@example.com" for c in s.calls)
    assert not any("submissions-002" in c["url"] for c in s.calls)   # all before 2019: not needed
    con = storage.connect(cfg)
    got = con.execute("SELECT form, filing_date, acceptance_datetime, items, url FROM sec_filings ORDER BY filing_date DESC").fetchall()
    assert [g[0] for g in got] == ["8-K", "8-K", "10-K"]            # the 2018 10-K is before the start date
    assert got[1][1:4] == ("2026-09-11", "2026-09-11T08:31:02.000Z", "1.01,7.01")
    assert got[1][4] == "https://www.sec.gov/Archives/edgar/data/1069258/000106925826000041/ktos-20260910.htm"
    assert con.execute("SELECT count(*) FROM sec_shares").fetchone()[0] == 4          # every row kept
    assert con.execute("SELECT period_end, shares, n_classes FROM sec_shares_by_date ORDER BY 1").fetchall() == [
        ("2026-07-31", 150000000.0, 1), ("2026-10-30", 155000000.0, 2)]               # not 300M for July
    assert state.load_state(cfg, "sec")["companies"]["MOG-A"]["no_share_data"] is True
    # Same day again: nothing is duplicated; only the company whose index failed (404) is tried again.
    n = len(s.calls)
    assert sec.run(cfg, None, log=out.append, run_ts=RUN, fetcher=f)["records_added"] == 0
    assert [c["url"] for c in s.calls[n:]] == ["https://data.sec.gov/submissions/CIK0000067887.json"]


def test_sec_is_skipped_without_a_contact(cfg):
    cfg.env.clear()
    assert sec.run(cfg, None, log=lambda m: None)["note"] == "no SEC contact in .env"


# Alpaca -------------------------------------------------------------------------------
class Alpaca(FakeSession):
    """Fake data.alpaca.markets. Daily bars: one per business day. Minute bars: 2 per request.
    Quotes: 3 per day in two pages."""

    def __init__(self, unknown=()):
        super().__init__()
        self.unknown = set(unknown)

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        params = dict(params or {})
        self.calls.append({"url": url, "params": params, "key": headers.get("APCA-API-KEY-ID")})
        j = __import__("json").dumps
        sym = url.split("/stocks/")[1].split("/")[0] if "/stocks/" in url else ""
        if "corporate-actions" in url:
            if "/v1/" in url:
                return FakeResp(404, "not found")
            return FakeResp(200, j({"corporate_actions": {"forward_splits": [
                {"symbol": "KTOS", "ex_date": "2020-06-01", "process_date": "2020-06-01", "new_rate": 2, "old_rate": 1}]}}))
        if sym in self.unknown and "asof" not in params:
            return FakeResp(422, '{"message": "invalid symbol"}')
        if url.endswith("/bars") and params["timeframe"] == "1Day":
            mult = 0.5 if params["adjustment"] == "split" else 1.0
            bars = [{"t": f"{d}T05:00:00Z", "o": 10 * mult, "h": 11 * mult, "l": 9 * mult, "c": 10.5 * mult,
                     "v": 1000, "n": 10, "vw": 10.1234} for d in DAYS if d >= params["start"][:10]]
            return FakeResp(200, j({"bars": bars, "symbol": sym, "next_page_token": None}))
        if url.endswith("/bars"):
            t0 = params["start"]
            return FakeResp(200, j({"bars": [{"t": t0, "o": 20.01, "h": 20.5, "l": 19.99, "c": 20.25, "v": 300, "n": 4, "vw": 20.1},
                                             {"t": t0[:17] + "30Z" if t0.endswith("00Z") else t0, "o": 20.25, "h": 20.3,
                                              "l": 20.2, "c": 20.2999, "v": 2, "n": 1, "vw": 20.25}], "next_page_token": None}))
        if url.endswith("/quotes"):
            day = params["start"][:10]
            if "page_token" in params:
                return FakeResp(200, j({"quotes": [{"t": f"{day}T21:09:00.123456789Z", "bp": 21.5, "bs": 3, "ap": 21.6,
                                                    "as": 1, "bx": "P", "ax": "Q", "c": ["R"], "z": "C"}], "next_page_token": None}))
            return FakeResp(200, j({"quotes": [
                {"t": f"{day}T13:30:00.000000001Z", "bp": 20.0101, "bs": 2, "ap": 20.02, "as": 5, "bx": "V", "ax": "Q", "c": ["R"], "z": "C"},
                {"t": f"{day}T13:30:00.5Z", "bp": 20.01, "bs": 4, "ap": 20.0299, "as": 5, "bx": "V", "ax": "Q", "c": ["R"], "z": "C"}],
                "next_page_token": "abc"}))
        return FakeResp(404, "{}")


@pytest.fixture
def pcfg(cfg):
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "bars_start": "2026-09-01", "daily_start": "2026-06-01",
                              "control_days_per_event": 2, "control_min_distance_days": 7, "max_disk_gb": 200,
                              "usaspending_min_amount": 10_000_000}
    return cfg


def collector(cfg, api=None):
    api = api or Alpaca()
    f = Fetcher(cfg, session=api, sleep=lambda s: None)
    return prices.PriceCollector(cfg, f, RUN, log=lambda m: None, now=lambda: NOW), api


def test_encoding_units():
    t = prices.quotes_table("KTOS", [{"t": "2026-09-10T21:09:00.123456789Z", "bp": 21.5, "bs": 3, "ap": 21.6001, "as": 1,
                                      "bx": "P", "ax": "Q", "c": ["R", "L"], "z": "C"}]).to_pylist()[0]
    assert t["t"] == 1789074540123456789 and t["bp"] == 215000 and t["ap"] == 216001      # 1/10,000 dollar, ns UTC
    assert t["bsz"] == 3 and t["asz"] == 1 and t["conditions"] == "RL" and t["tape"] == "C"
    assert prices.alpaca_symbol("MOG-A") == "MOG.A"
    a, b = prices.et_window("2026-07-01")
    assert (a.hour, b.hour) == (8, 0)                    # summer: 04:00 ET = 08:00 UTC, 20:00 ET = 00:00 UTC
    a, b = prices.et_window("2026-12-01")
    assert (a.hour, b.hour) == (9, 1)                    # winter


def test_controls_are_deterministic_far_from_events_and_shared():
    ev = {"2026-09-10", "2026-10-01"}
    c1 = prices.pick_controls("KTOS", 2026, DAYS, ev, 5, 7, 20190101, "2026-11-13")
    assert c1 == prices.pick_controls("KTOS", 2026, DAYS, ev, 5, 7, 20190101, "2026-11-13") and len(c1) == 5
    idx = {d: i for i, d in enumerate(DAYS)}
    assert all(abs(idx[c] - idx[e]) >= 7 and abs(idx[c] + 1 - idx[e]) >= 7 for c in c1 for e in ev)
    assert c1 != prices.pick_controls("AVAV", 2026, DAYS, ev, 5, 7, 20190101, "2026-11-13")


def test_full_run_tickers_bars_quotes_and_resume(pcfg):
    seed(pcfg, usa=True)
    col, api = collector(pcfg)
    events = col.events()
    # The $25M USAspending award is before prices.bars_start and the $9M one is under the floor.
    assert [(e["ticker"], e["day"], e["source"]) for e in events] == [("KTOS", "2026-09-10", "dow")]
    assert col.tickers(events)[0] == "SPY" and "CGY" not in col.tickers(events)          # TSX-only: no prices
    assert "KTOS" in col.tickers(events)
    result = col.run(state.Deadline(0))
    assert all(c["key"] == "KEY123" for c in api.calls)
    assert all(c["url"].startswith("https://data.alpaca.markets/") for c in api.calls)   # never the trading API
    assert any("/stocks/MOG.A/" in c["url"] for c in api.calls) is False                  # its event is before bars_start
    # Daily bars: raw and split-adjusted side by side, in 1/10,000 dollar.
    d = pq.read_table(pcfg.prices / "bars_daily" / "KTOS.parquet").to_pandas()
    assert len(d) == len(DAYS) and d.iloc[0][["c", "ac", "vw"]].tolist() == [105000, 52500, 101234]
    # Minute bars: this month's top-up plus the months back to bars_start.
    runs = sorted(p.name[:6] for p in (pcfg.prices / "bars_1min" / "_runs" / "KTOS").glob("*.parquet"))
    assert runs == ["202609", "202610", "202611"]
    assert state.load_state(pcfg, "prices")["bars"]["KTOS"]["months"] == ["202610", "202609"]
    # Quotes: event day, next day, and 2 comparison days each with their next day.
    con = storage.connect(pcfg)
    roles = dict(con.execute("SELECT role, count(*) FROM price_event_days WHERE ticker = 'KTOS' AND status = 'done' GROUP BY 1").fetchall())
    assert roles == {"event": 1, "event_next": 1, "control": 2, "control_next": 2}
    q = con.execute("SELECT t, bp, ap, bsz, asz, bx, tape FROM price_quotes WHERE ticker = 'KTOS' AND t BETWEEN "
                    "epoch_ns(TIMESTAMP '2026-09-10 00:00:00') AND epoch_ns(TIMESTAMP '2026-09-11 00:00:00') ORDER BY t").fetchall()
    assert len(q) == 3 and q[0][1:] == (200101, 200200, 2, 5, "V", "C") and q[2][0] % 1_000_000_000 == 123456789
    assert con.execute("SELECT count(*) FROM price_corporate_actions WHERE action_type = 'forward_splits'").fetchone()[0] >= 1
    summary = state.load_state(pcfg, "prices")["summary"]
    assert summary["quote_days_left"] == 0 and summary["bytes_per_quote_row"] > 0 and "6 quote days" in result["note"]

    # A second run on the same evening downloads no quote day and no finished month again.
    col2, api2 = collector(pcfg)
    col2.run(state.Deadline(0))
    assert not any(c["url"].endswith("/quotes") for c in api2.calls)
    assert not any(c["params"].get("timeframe") == "1Min" for c in api2.calls)


def test_disk_cap_pauses_quotes_but_not_bars(pcfg):
    seed(pcfg)
    pcfg.settings["prices"]["max_disk_gb"] = 0.000001
    col, api = collector(pcfg)
    result = col.run(state.Deadline(0))
    assert "PRICE DATA CAP REACHED" in result["note"] and not any(c["url"].endswith("/quotes") for c in api.calls)
    assert (pcfg.prices / "bars_daily" / "KTOS.parquet").exists()
    assert "Raise the cap" in state.load_state(pcfg, "prices")["cap_message"]


def test_today_is_not_downloaded_before_the_extended_day_is_over(pcfg):
    seed(pcfg)
    col, api = collector(pcfg)
    assert col.fetch_quote_day("KTOS", "2026-11-13", "event", "x") == "later" and api.calls == []


def test_unknown_symbol_is_retried_as_of_the_date_and_failures_are_recorded(pcfg):
    seed(pcfg)
    col, api = collector(pcfg, Alpaca(unknown={"KTOS"}))
    a, b = prices.et_window("2026-09-10")
    assert col.fetch_bars("KTOS", a, b, "202609") == 2
    assert api.calls[-1]["params"]["asof"] == "2026-09-11"
    assert col.fetch_quote_day("KTOS", "2026-09-10", "event", "x") == "failed"
    assert "KTOS|quotes 2026-09-10" in col.state["failures"]


def test_requested_jobs_and_jobs_only(pcfg):
    seed(pcfg)
    state.save_state(pcfg, "price_jobs", {"jobs": [{"id": "j1", "ticker": "AVAV", "start": "2026-10-05", "end": "2026-10-06",
                                                     "kinds": ["bars_1min", "quotes", "daily"], "priority": "high",
                                                     "status": "queued", "created_utc": RUN}]})
    col, api = collector(pcfg)
    result = col.run(state.Deadline(0), jobs_only=True)
    job = state.load_state(pcfg, "price_jobs")["jobs"][0]
    assert job["status"] == "done" and "quotes 2026-10-05 done" in job["note"] and "quotes 2026-10-06 done" in job["note"]
    assert "1 requested jobs" in result["note"] and not any("/KTOS/" in c["url"] for c in api.calls)
    assert (pcfg.prices / "quotes" / "_runs" / "AVAV" / "2026-10-05.parquet").exists()


def test_compact_merges_run_files_and_removes_duplicates(pcfg):
    seed(pcfg)
    col, _ = collector(pcfg)
    col.run(state.Deadline(0))
    a, b = prices.et_window("2026-09-10")
    col.fetch_bars("KTOS", a, b, "202609")                           # the same bars again in a second file
    con = storage.connect(pcfg)
    before_q = con.execute("SELECT count(*) FROM price_quotes").fetchone()[0]
    before_b = con.execute("SELECT count(*) FROM (SELECT DISTINCT * FROM price_bars_1min)").fetchone()[0]
    compact.run(pcfg, None, log=lambda m: None, run_ts=RUN)
    assert not (pcfg.prices / "quotes" / "_runs" / "KTOS").exists()
    assert (pcfg.prices / "quotes" / "KTOS" / "2026.parquet").exists() and (pcfg.prices / "bars_1min" / "KTOS" / "2026.parquet").exists()
    con = storage.connect(pcfg)
    assert con.execute("SELECT count(*) FROM price_quotes").fetchone()[0] == before_q
    assert con.execute("SELECT count(*) FROM price_bars_1min").fetchone()[0] == before_b
    ts = [r[0] for r in con.execute("SELECT t FROM read_parquet(?)", [str(pcfg.prices / "quotes" / "KTOS" / "2026.parquet")]).fetchall()]
    assert ts == sorted(ts) and not list(pcfg.prices.rglob("*.tmp"))
    compact.run(pcfg, None, log=lambda m: None, run_ts=RUN)          # running it again is harmless
    assert storage.connect(pcfg).execute("SELECT count(*) FROM price_quotes").fetchone()[0] == before_q


def test_prices_skipped_without_keys(cfg):
    cfg.env.clear()
    assert prices.run(cfg, SimpleNamespace(max_minutes=None, overnight=False, jobs_only=False), log=lambda m: None)[
        "note"] == "no Alpaca keys in .env"


def test_quotes_skip_tickers_get_bars_but_no_ticks(pcfg):
    seed(pcfg)
    pcfg.settings["prices"]["quotes_skip_tickers"] = ["ktos"]
    col, api = collector(pcfg)
    events = col.events()
    assert events and col.quote_plan(events) == []
    col.run(state.Deadline(0))
    assert not any(c["url"].endswith("/quotes") or c["url"].endswith("/trades") for c in api.calls)
    assert (pcfg.prices / "bars_daily" / "KTOS.parquet").exists()
