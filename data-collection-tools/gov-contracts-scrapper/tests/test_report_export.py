"""Reports, exports, cross-source links, gap labels and the live notification."""

from datetime import date, timedelta

from gov_contracts_scrapper import export, live, report, state, storage

RUN = "2026-11-13T22:41:00Z"


def seed(cfg):
    dow = dict(source="dow", agency="AIR FORCE", url="https://www.war.gov/x/", published_date="2026-11-13T17:02:16",
               list_date=date.today().isoformat(), first_seen_utc="2026-11-13T22:05:40Z", n_awardees=1, awardee_index=0)
    storage.append(cfg, "us_dow_awards", [
        {**dow, "source_record_id": "dow:1:5:0", "awardee": "Kratos Unmanned Aerial Systems Inc.", "contract_number": "FA8615-26-C-0001",
         "amount_headline": 5e8, "amount_obligated": 2e7, "effective_amount": 5e8, "is_idiq": True, "raw_paragraph": "Kratos | was awarded"},
        {**dow, "source_record_id": "dow:1:6:0", "awardee": "AeroVironment Inc.", "contract_number": "W58RGZ-26-C-0002",
         "amount_headline": 3e7, "amount_obligated": 3e7, "effective_amount": 3e7, "is_modification": True, "raw_paragraph": "AV mod"},
        {**dow, "source_record_id": "dow:2:3:0", "list_date": (date.today() + timedelta(days=1)).isoformat(), "awardee": "Kratos Unmanned Aerial Systems Inc.",
         "contract_number": "FA861526C0001", "is_correction": True, "note_type": "correction", "raw_paragraph": "CORRECTION: ..."}], RUN)
    storage.append(cfg, "us_usaspending", [
        {"source": "usaspending", "source_record_id": "usa:1", "first_seen_utc": "2027-02-14T23:00:00Z", "action_date": date.today().isoformat(),
         "piid_fain": "FA861526C0001", "recipient_name": "KRATOS UNMANNED AERIAL SYSTEMS, INC.", "awarding_agency": "Department of Defense",
         "award_category": "contracts", "modification_number": "0", "obligation": 2e7, "description": "TARGET DRONES",
         "url": "https://www.usaspending.gov/award/X"}], RUN)
    storage.append(cfg, "ca_canadabuys_awards", [
        {"source": "ca_canadabuys_awards", "source_record_id": "ca:1", "first_seen_utc": "2026-11-13T22:10:00Z", "published_date": "2026-11-12",
         "reference_number": "cb-1", "amendment_number": "000", "award_date": date.today().isoformat(), "vendor_name": "Calian Ltd.",
         "department_en": "National Defence", "title_en": "Training services", "value_cad": 1250000.0}], RUN)
    storage.append(cfg, "matches", [
        {"source": "dow", "record_id": "dow:1:5:0", "ticker": "KTOS", "exchange": "Nasdaq"},
        {"source": "dow", "record_id": "dow:1:6:0", "ticker": "AVAV", "exchange": "Nasdaq"},
        {"source": "dow", "record_id": "dow:2:3:0", "ticker": "KTOS", "exchange": "Nasdaq"},
        {"source": "usaspending", "record_id": "usa:1", "ticker": "KTOS", "exchange": "Nasdaq"},
        {"source": "ca_canadabuys_awards", "record_id": "ca:1", "ticker": "CGY", "exchange": "TSX"}], RUN)
    storage.append(cfg, "us_dow_lists", [
        {"source": "war.gov", "list_date": d, "article_id": str(i), "url": "u", "n_paragraphs": 12 if i else 0, "n_awards": 20}
        for i, d in enumerate(["2025-09-30", "2025-11-13", "2025-11-14", "2025-11-18", "2025-11-26", "2025-11-28"])], RUN)
    storage.append(cfg, "fetch_log", [{"run_ts": storage.now_utc(), "source": "dow", "url": "u", "status": 403, "ok": False, "note": "blocked"},
                                      {"run_ts": storage.now_utc(), "source": "ca_grants", "url": "u", "status": 500, "ok": False}], RUN)
    storage.append(cfg, "run_log", [{"command": "us", "finished_utc": RUN, "ok": True, "records_added": 2, "note": "dow: lists fetched this run: 1"}], RUN)
    state.save_state(cfg, "prices", {"cap_message": "PRICE DATA CAP REACHED: 200.0 GB used", "quote_days": {"KTOS|2026-09-10": "done", "X|1": "failed"},
                                     "bars": {"KTOS": {"months": ["202610", "202609"]}}, "failures": {"OLD|daily bars": "HTTP 422"},
                                     "summary": {"tickers": 6, "events": 3, "quote_days_left": 4, "disk_gb": 200.0, "cap_gb": 200.0,
                                                 "bytes_per_quote_row": 6.4, "updated_utc": RUN}})


def test_federal_holidays_and_gap_labels():
    h = report.us_federal_holidays(2026)
    assert h["2026-07-03"] == "Independence Day" and h["2026-11-26"] == "Thanksgiving" and h["2026-01-19"].startswith("Martin")
    assert "2020-06-19" not in report.us_federal_holidays(2020) and "2021-06-18" in report.us_federal_holidays(2021)
    gaps = report.dow_gaps(["2025-09-30", "2025-11-13", "2025-11-14", "2025-11-18", "2025-11-26", "2025-11-28"])
    assert gaps["shutdown"][0] == "2025-10-01" and gaps["shutdown"][-1] == "2025-11-12" and len(gaps["shutdown"]) == 31
    assert gaps["holiday"] == ["2025-11-27"]                      # Thanksgiving; the weekend is not a gap
    assert gaps["missing"] == ["2025-11-17", "2025-11-19", "2025-11-20", "2025-11-21", "2025-11-24", "2025-11-25"]


def test_reports(cfg):
    seed(cfg)
    report.run(cfg, None, log=lambda m: None, run_ts="2026-11-13T23:00:00Z")
    us = (cfg.reports / "us" / "latest.md").read_text(encoding="utf-8")
    assert us.splitlines()[4].startswith("> **PRICE DATA CAP REACHED")           # warning at the top
    assert "| Department of War daily list | 2025-09-30 to 2025-11-28 | 6 | 2026-11-13T22:41:00Z |" in us
    assert "1 federal holidays, 31 shutdown (2025-10-01 to 2025-11-12), 6 missing" in us
    row = next(ln for ln in us.splitlines() if ln.startswith("| 2026-11-13T17:02:16") and "KTOS" in ln)
    assert "| dow | Kratos Unmanned Aerial Systems Inc. | KTOS | AIR FORCE | IDIQ (ceiling) | $500,000,000 | $20,000,000 | $500,000,000 |" in row
    assert "Kratos / was awarded" in row and "[link](https://www.war.gov/x/)" in row    # pipes cannot break the table
    largest = us.split("## Largest awards in the last 30 days")[1].split("## Data health")[0]
    # By obligated amount ($30M first), then by headline among the two $20M rows.
    assert largest.index("AeroVironment") < largest.index("IDIQ (ceiling)") < largest.index("KRATOS UNMANNED")
    assert "| dow | 403 | 1 |" in us and "ca_grants" not in us.split("## Data health")[1].split("## SEC")[0]
    assert "no award paragraph was recognised" in us and "- 2025-09-30: u" in us
    assert "Tick-quote days: 1 done, 4 queued, 0 with no quotes, 1 failed" in us and "Bytes per quote row on disk: 6.4" in us
    assert "OLD|daily bars: HTTP 422" in us and "## Disk" in us
    ca = (cfg.reports / "canada" / "latest.md").read_text(encoding="utf-8")
    assert "| 2026-11-12 | 2026-11-13T22:10:00Z | canadabuys_awards | Calian Ltd. | CGY | National Defence | contract | $1,250,000 |" in ca
    assert "| ca_grants | 500 | 1 |" in ca and "dow" not in ca.split("## Data health")[1]
    month = date.today().strftime("%Y-%m")
    assert (cfg.reports / "us" / "monthly" / f"{month}.md").exists() and (cfg.reports / "canada" / "monthly" / f"{month}.md").exists()
    # The next report only lists what is new since this one.
    report.run(cfg, None, log=lambda m: None, run_ts="2026-11-14T23:00:00Z")
    us2 = (cfg.reports / "us" / "latest.md").read_text(encoding="utf-8")
    new = us2.split("## New awards since the last report")[1].split("## Largest")[0]
    assert "(2026-11-13T23:00:00Z)" in new and "usaspending" in new and "AeroVironment" not in new


def test_reports_with_no_data_at_all(cfg):
    report.run(cfg, None, log=lambda m: None, run_ts=RUN)
    assert "No matched awards are stored yet." in (cfg.reports / "us" / "latest.md").read_text(encoding="utf-8")
    assert "nothing stored yet" in (cfg.reports / "canada" / "latest.md").read_text(encoding="utf-8")


def test_links_across_sources_and_corrections(cfg):
    seed(cfg)
    con = storage.connect(cfg)
    assert con.execute("SELECT first_public_source, first_public_date, n_dow, n_usaspending, n_sources FROM contracts_linked "
                       "WHERE contract_key = 'FA861526C0001'").fetchall() == [("dow", date.today().isoformat(), 1, 1, 2)]
    assert con.execute("SELECT count(*) FROM us_dow_awards").fetchone()[0] == 3          # source rows are never merged away
    assert con.execute("SELECT correction_id, corrects_record_id FROM dow_corrections").fetchall() == [("dow:2:3:0", "dow:1:5:0")]


def test_export_files_and_dictionary(cfg):
    seed(cfg)
    r = export.run(cfg, None, log=lambda m: None, run_ts=RUN)
    assert "5 award rows" in r["note"]
    con = storage.connect(cfg)
    got = con.execute("SELECT source, ticker, first_public_source FROM read_parquet(?) ORDER BY source, record_id",
                      [str(cfg.exports / "us_awards.parquet")]).fetchall()
    assert ("usaspending", "KTOS", "dow") in got and len(got) == 4
    head = (cfg.exports / "us_awards.csv").read_text(encoding="utf-8").splitlines()[0]
    assert head.startswith("published,first_seen,source,company,ticker,agency,award_type,headline,obligated,effective")
    assert "Calian Ltd." in (cfg.exports / "canada_awards.csv").read_text(encoding="utf-8")
    readme = (cfg.exports / "README.md").read_text(encoding="utf-8")
    assert "1/10,000 dollar" in readme and "nanoseconds" in readme and "sec_shares_by_date" in readme
    assert not list(cfg.exports.glob("*.tmp"))


def test_notification_only_for_matched_awards_over_the_limit(cfg):
    sent = []
    awards = [{"ticker": "KTOS", "effective_amount": 5e8}, {"ticker": "AVAV", "effective_amount": 3e7}, {"effective_amount": 9e9}]
    assert live.notify_large_awards(cfg, awards, notify=lambda t, m: sent.append((t, m))) == 0 and sent == []   # off by default
    cfg.settings["dow"] = {"toast_min_amount": 100_000_000}
    assert live.notify_large_awards(cfg, awards, notify=lambda t, m: sent.append((t, m))) == 1
    assert sent == [("Department of War award", "KTOS $500,000,000")]


def test_reports_warn_when_collection_has_stopped(cfg):
    report.run(cfg, None, log=lambda m: None, run_ts=RUN)
    assert "WARNING" not in (cfg.reports / "us" / "latest.md").read_text(encoding="utf-8")       # fresh install: quiet
    storage.append(cfg, "run_log", [
        {"command": "us", "finished_utc": "2026-01-02T23:00:00Z", "ok": True, "note": "fine"},
        {"command": "sec", "finished_utc": "2026-01-01T23:00:00Z", "ok": False, "note": "ConnectionError"},
        {"command": "canada", "finished_utc": storage.now_utc(), "ok": False, "note": "HTTP 500"}], RUN)
    storage.append(cfg, "us_dow_lists", [{"source": "war.gov", "list_date": "2026-01-02", "article_id": "1"}], RUN)
    report.run(cfg, None, log=lambda m: None, run_ts=RUN)
    us = (cfg.reports / "us" / "latest.md").read_text(encoding="utf-8")
    top = us.split("## Coverage")[0]
    assert "`us` last succeeded" in top and "`sec` has never finished successfully" in top and "ConnectionError" in top
    assert "newest Department of War list stored is from 2026-01-02" in top
    ca = (cfg.reports / "canada" / "latest.md").read_text(encoding="utf-8")
    assert "`canada` has never finished successfully" in ca.split("## Coverage")[0] and "HTTP 500" in ca


def test_export_includes_the_event_table(cfg):
    seed(cfg)
    export.run(cfg, None, log=lambda m: None, run_ts=RUN)
    con = storage.connect(cfg)
    got = con.execute("SELECT source, count(*) FROM read_parquet(?) GROUP BY 1 ORDER BY 1",
                      [str(cfg.exports / "us_award_events.parquet")]).fetchall()
    assert got == [("dow", 2), ("usaspending", 1)]          # the correction is not an event
    assert "first_tradable_utc" in (cfg.exports / "us_award_events.csv").read_text(encoding="utf-8").splitlines()[0]
