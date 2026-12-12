"""Things that keep a later backtest honest: exact publication times, no double counting of
revised records, no look-ahead in share counts, and events that are real awards."""

from gov_contracts_scrapper import prices, state, storage
from gov_contracts_scrapper.collectors import dow
from gov_contracts_scrapper.fetch import Fetcher

from conftest import FakeSession
from test_sec_prices import NOW, RUN, Alpaca, seed


def test_war_gov_posting_time_is_stored_in_utc():
    assert dow.published_utc("2026-11-13T17:02:16") == "2026-11-13T22:02:16Z"      # winter: Eastern is UTC-5
    assert dow.published_utc("2026-07-01T17:00:00") == "2026-07-01T21:00:00Z"      # summer: UTC-4
    assert dow.published_utc(None) is None and dow.published_utc("Nov. 13, 2026") is None
    assert "published_utc" in storage.SCHEMAS["us_dow_awards"] and "published_utc" in storage.SCHEMAS["us_dow_lists"]


def test_revised_records_are_not_counted_twice(cfg):
    base = {"source": "usaspending", "award_id": "CONT_AWD_X", "modification_number": "P00001", "action_date": "2026-03-02",
            "action_type": "C", "awarding_agency": "Department of Defense", "award_category": "contracts"}
    storage.append(cfg, "us_usaspending", [
        {**base, "source_record_id": "usa:1", "first_seen_utc": "2026-06-05T23:00:00Z", "obligation": 1_000_000},
        {**base, "source_record_id": "usa:2", "first_seen_utc": "2026-06-20T23:00:00Z", "obligation": 1_200_000},     # revised
        {**base, "source_record_id": "usa:3", "first_seen_utc": "2026-03-04T23:00:00Z", "obligation": 5, "award_id": "ASST_Y",
         "awarding_agency": "Department of Energy", "award_category": "grants"},
        {**base, "source_record_id": "usa:4", "first_seen_utc": "2026-11-15T23:00:00Z", "obligation": 7, "award_id": "CONT_AWD_Z",
         "action_date": "2020-01-10"}], RUN)
    con = storage.connect(cfg)
    assert con.execute("SELECT sum(obligation) FROM us_usaspending").fetchone()[0] == 2_200_012          # raw: double counted
    assert con.execute("SELECT sum(obligation) FROM us_usaspending_latest").fetchone()[0] == 1_200_012
    est = dict(con.execute("SELECT source_record_id, public_date_estimate FROM us_usaspending_latest").fetchall())
    assert est["usa:2"] == "2026-05-31"       # DoD contract: action date + 90 days (seen later than that)
    assert est["usa:3"] == "2026-03-04"       # seen live two days after the action: that is when it was public
    assert est["usa:4"] == "2020-04-09"       # backfilled in 2026: NOT the backfill day, the 2020 estimate
    storage.append(cfg, "ca_canadabuys_awards", [
        {"source_record_id": "a", "reference_number": "cb-1", "amendment_number": "000", "first_seen_utc": "2026-11-13T00:00:00Z", "value_cad": 10},
        {"source_record_id": "b", "reference_number": "cb-1", "amendment_number": "000", "first_seen_utc": "2026-11-14T00:00:00Z", "value_cad": 12},
        {"source_record_id": "c", "reference_number": "cb-1", "amendment_number": "001", "first_seen_utc": "2026-11-14T00:00:00Z", "value_cad": 15}], RUN)
    assert storage.connect(cfg).execute("SELECT amendment_number, value_cad FROM ca_canadabuys_awards_latest ORDER BY 1").fetchall() == [
        ("000", 12.0), ("001", 15.0)]


def test_share_counts_say_when_they_became_known(cfg):
    row = {"cik": 1, "ticker": "KTOS", "period_end": "2026-06-30", "val": 150e6, "form": "10-Q"}
    storage.append(cfg, "sec_shares", [{**row, "accn": "a", "filed": "2026-08-05"}, {**row, "accn": "b", "filed": "2026-11-04"},
                                       {**row, "accn": "c", "filed": "2026-08-07", "val": 4e6}], RUN)
    assert storage.connect(cfg).execute("SELECT period_end, shares, known_from FROM sec_shares_by_date").fetchall() == [
        ("2026-06-30", 154e6, "2026-08-07")]          # usable from the filing day, not from June 30


def test_price_events_are_real_awards_and_do_not_depend_on_the_exchange_column(cfg):
    award = {"source": "dow", "list_date": "2026-09-10", "effective_amount": 5e7}
    storage.append(cfg, "us_dow_awards", [
        {**award, "source_record_id": "d1", "awardee": "Kratos"},
        {**award, "source_record_id": "d2", "awardee": "Old Co", "list_date": "2026-09-11"},
        {**award, "source_record_id": "d3", "awardee": "Kratos", "list_date": "2026-09-14", "is_correction": True, "note_type": "correction"},
        {**award, "source_record_id": "d4", "awardee": "Celina", "list_date": "2026-09-15", "note_type": "update"},
        {**award, "source_record_id": "d5", "awardee": "Calian", "list_date": "2026-09-16"}], RUN)
    storage.append(cfg, "matches", [
        {"source": "dow", "record_id": "d1", "ticker": "KTOS", "exchange": "Nasdaq"},
        {"source": "dow", "record_id": "d2", "ticker": "MANT", "exchange": ""},        # delisted, or matched before `universe` ran
        {"source": "dow", "record_id": "d3", "ticker": "KTOS", "exchange": "Nasdaq"},
        {"source": "dow", "record_id": "d4", "ticker": "CELT", "exchange": "NYSE"},
        {"source": "dow", "record_id": "d5", "ticker": "CGY", "exchange": "TSX"}], RUN)
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "bars_start": "2026-09-01"}
    col = prices.PriceCollector(cfg, Fetcher(cfg, session=FakeSession(), sleep=lambda s: None), RUN, log=lambda m: None, now=lambda: NOW)
    assert [(e["ticker"], e["day"]) for e in col.events()] == [("MANT", "2026-09-11"), ("KTOS", "2026-09-10")]


def test_split_adjusted_history_is_rebuilt_in_full(cfg):
    """After a split every older adjusted price changes, so the whole daily history is fetched again."""
    import pyarrow.parquet as pq
    seed(cfg)
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "daily_start": "2026-06-01"}
    api = Alpaca()
    col = prices.PriceCollector(cfg, Fetcher(cfg, session=api, sleep=lambda s: None), RUN, log=lambda m: None, now=lambda: NOW)
    col.update_daily("KTOS", force=True)
    n = len(pq.read_table(cfg.prices / "bars_daily" / "KTOS.parquet"))
    col.update_daily("KTOS", force=True)
    starts = {c["params"]["start"] for c in api.calls}
    assert starts == {"2026-06-01T00:00:00Z"} and len(pq.read_table(cfg.prices / "bars_daily" / "KTOS.parquet")) == n


def test_splits_view(cfg):
    seed(cfg)
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "bars_start": "2026-09-01", "daily_start": "2026-06-01", "control_days_per_event": 1}
    prices.PriceCollector(cfg, Fetcher(cfg, session=Alpaca(), sleep=lambda s: None), RUN, log=lambda m: None, now=lambda: NOW).run(
        state.Deadline(0))
    assert ("KTOS", "2020-06-01", "forward_splits", 2.0) in storage.connect(cfg).execute("SELECT * FROM price_splits").fetchall()


def test_usaspending_price_events_sit_on_the_estimated_public_day(cfg):
    storage.append(cfg, "us_usaspending", [
        {"source": "usaspending", "source_record_id": "u1", "award_id": "CONT_AWD_A", "modification_number": "0", "action_type": "A",
         "action_date": "2026-03-02", "first_seen_utc": "2026-11-15T23:00:00Z", "obligation": 5e7,
         "awarding_agency": "Department of Defense", "award_category": "contracts"}], RUN)
    storage.append(cfg, "matches", [{"source": "usaspending", "record_id": "u1", "ticker": "KTOS", "exchange": "Nasdaq"}], RUN)
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "bars_start": "2019-01-02"}
    col = prices.PriceCollector(cfg, Fetcher(cfg, session=FakeSession(), sleep=lambda s: None), RUN, log=lambda m: None, now=lambda: NOW)
    assert [(e["ticker"], e["day"]) for e in col.events()] == [("KTOS", "2026-05-31")]     # action date + 90, not 2026-03-02


def test_each_month_of_minute_bars_is_downloaded_once(cfg):
    from datetime import datetime, timedelta, timezone
    seed(cfg)
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "bars_start": "2026-10-01", "daily_start": "2026-06-01",
                              "control_days_per_event": 1, "collect_trades": False}
    oct_end, nov_day = datetime(2026, 10, 30, 23, 0, tzinfo=timezone.utc), datetime(2026, 11, 3, 23, 0, tzinfo=timezone.utc)
    windows = []
    for now in (oct_end - timedelta(days=1), oct_end, nov_day):          # three evenings, across the month end
        api = Alpaca()
        col = prices.PriceCollector(cfg, Fetcher(cfg, session=api, sleep=lambda s: None), RUN, log=lambda m: None, now=lambda n=now: n)
        col.update_minute_bars(["KTOS"], state.Deadline(0))
        windows += [(c["params"]["start"], c["params"]["end"]) for c in api.calls if c["params"].get("timeframe") == "1Min"]
    starts = sorted(w[0] for w in windows)
    assert starts[0] == "2026-10-01T04:00:00Z"                              # October, from the top-up
    assert not any(s == "2026-10-01T04:00:00Z" for s in starts[1:])         # ...and never again from the backfill
    assert state.load_state(cfg, "prices")["bars"]["KTOS"]["months"] == ["202610"]
    for (a1, b1), (a2, b2) in zip(sorted(windows), sorted(windows)[1:]):
        assert b1 <= a2 or a1 == a2 == b1, (a1, b1, a2, b2)                 # no window overlaps another


def test_award_events_know_when_each_award_was_public_and_first_tradable(cfg):
    storage.append(cfg, "us_dow_awards", [
        {"source_record_id": "d1", "awardee": "Kratos", "list_date": "2026-09-10", "published_utc": "2026-09-10T21:02:16Z",
         "effective_amount": 5e7, "amount_headline": 1e8, "n_awardees": 2, "is_idiq": True},
        {"source_record_id": "d2", "awardee": "Kratos", "list_date": "2026-09-11", "published_utc": "2026-09-12T01:00:00Z",
         "effective_amount": 1e7},                                                       # Friday 21:00 ET: after the extended session
        {"source_record_id": "d3", "awardee": "Kratos", "list_date": "2026-09-14", "is_correction": True, "note_type": "correction"}], RUN)
    storage.append(cfg, "us_usaspending", [
        {"source_record_id": "u1", "award_id": "A", "modification_number": "0", "action_type": "A", "action_date": "2026-06-01",
         "first_seen_utc": "2026-11-15T23:00:00Z", "obligation": 3e7, "awarding_agency": "Department of Defense",
         "award_category": "contracts", "recipient_name": "KRATOS"}], RUN)
    storage.append(cfg, "matches", [{"source": "dow", "record_id": r, "ticker": "KTOS", "exchange": "Nasdaq"} for r in ("d1", "d2", "d3")]
                   + [{"source": "usaspending", "record_id": "u1", "ticker": "KTOS", "exchange": "Nasdaq"}], RUN)
    con = storage.connect(cfg)
    rows = con.execute("SELECT event_id, time_is_exact, first_tradable_utc FROM award_events ORDER BY 1").fetchall()
    assert [r[0] for r in rows] == ["d1", "d2", "u1"] and rows[0][1] is True and rows[2][1] is False   # no correction event
    assert rows[0][2] is None                                                    # no trading calendar before prices exist

    cfg.settings["prices"] = {"benchmarks": ["SPY"], "daily_start": "2026-06-01"}
    col = prices.PriceCollector(cfg, Fetcher(cfg, session=Alpaca(), sleep=lambda s: None), RUN, log=lambda m: None, now=lambda: NOW)
    col.update_daily("SPY", force=True)
    got = {r[0]: r[1:] for r in storage.connect(cfg).execute(
        "SELECT event_id, strftime(public_time_utc AT TIME ZONE 'UTC', '%Y-%m-%d %H:%M'), "
        "strftime(first_tradable_utc AT TIME ZONE 'UTC', '%Y-%m-%d %H:%M'), "
        "strftime(first_regular_utc AT TIME ZONE 'UTC', '%Y-%m-%d %H:%M'), CAST(reaction_day AS VARCHAR) FROM award_events").fetchall()}
    # Thursday 17:02 ET: tradable at once in after-hours, regular session Friday 09:30 ET.
    assert got["d1"] == ("2026-09-10 21:02", "2026-09-10 21:02", "2026-09-11 13:30", "2026-09-11")
    # Friday 21:00 ET: nothing until Monday 04:00 ET pre-market.
    assert got["d2"] == ("2026-09-12 01:00", "2026-09-14 08:00", "2026-09-14 13:30", "2026-09-14")
    # DoD contract from USAspending, backfilled later: public about 90 days after the action.
    assert got["u1"][0] == "2026-08-31 00:00" and got["u1"][3] == "2026-08-31"
    assert storage.connect(cfg).execute("SELECT count(results_8k_nearby) FROM award_events").fetchone()[0] == 0   # unknown yet
    # Earnings 8-K on Sept 8: the Sept 10 award and the Friday Sept 11 evening award (Eastern dates) are within 3 days;
    # the USAspending award is near an 8-K too, but that one is not an earnings release (item 1.01).
    storage.append(cfg, "sec_filings", [
        {"ticker": "KTOS", "accession": "x1", "form": "8-K", "items": "2.02,9.01", "filing_date": "2026-09-08"},
        {"ticker": "KTOS", "accession": "x2", "form": "8-K", "items": "1.01", "filing_date": "2026-08-31"}], RUN)
    flags = dict(storage.connect(cfg).execute("SELECT event_id, results_8k_nearby FROM award_events").fetchall())
    assert flags == {"d1": True, "d2": True, "u1": False}
