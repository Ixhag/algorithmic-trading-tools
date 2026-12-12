"""gov_* tools: the SQL guard (the security boundary), limits, and each tool.
Runs against small data folders built with the scrapper project's own test helpers."""

import json
import sys
from datetime import date

import pytest

import gov_tools as t
from gov_contracts_scrapper import state, storage

from test_report_export import seed
from test_sec_prices import seed as seed_universe


@pytest.mark.parametrize("sql", [
    "SELECT 1", "  select * from us_dow_awards limit 5;", "WITH x AS (SELECT 1 AS a) SELECT * FROM x",
    "DESCRIBE us_dow_awards", "SUMMARIZE matches", "SELECT 'please update; drop table' AS note -- copy that",
    "/* attach */ SELECT count(*) FROM matches WHERE ticker = 'LOAD'", 'SELECT "set" FROM (SELECT 1 AS "set")',
])
def test_guard_allows_read_only_statements(sql):
    assert t.check_sql(sql)


@pytest.mark.parametrize("sql", [
    "", "DROP TABLE matches", "SELECT 1; DELETE FROM matches", "SELECT 1; SELECT 2", "INSERT INTO matches VALUES (1)",
    "UPDATE matches SET ticker = 'X'", "CREATE TABLE x AS SELECT 1", "COPY matches TO 'out.csv'",
    "COPY (SELECT 1) TO 'C:/Users/me/x.csv'", "ATTACH 'other.db' AS o", "INSTALL httpfs", "LOAD httpfs",
    "PRAGMA database_list", "SET enable_external_access = true", "SELECT * FROM read_csv('C:/dev/.env')",
    "SELECT * FROM read_text('.env')", "SELECT * FROM READ_PARQUET('x.parquet')", "SELECT * FROM glob('C:/*')",
    "SELECT * FROM 'C:/dev/proj/.env'", "SELECT * FROM matches JOIN '../.env' ON true", "SELECT getenv('ALPACA_SECRET_KEY')",
    "WITH x AS (SELECT 1) DELETE FROM matches", "EXPORT DATABASE 'x'", "CALL pragma_version()",
    "select 1 /* hidden */ ; drop table matches", "EXPLAIN ANALYZE DELETE FROM matches",
])
def test_guard_refuses_writes_files_and_multiple_statements(sql):
    with pytest.raises(t.Refused):
        t.check_sql(sql)


def test_engine_lock_is_a_second_layer(cfg, tmp_path):
    """Even without the text guard, the connection cannot read outside the data folder or unlock itself."""
    seed(cfg)
    secret = cfg.root / ".env"
    secret.write_text("ALPACA_SECRET_KEY=TOPSECRET\n")
    con = t.locked_connection(cfg)
    assert con.execute("SELECT count(*) FROM us_dow_awards").fetchone()[0] == 3          # views still work
    for sql in (f"SELECT * FROM read_csv('{secret.as_posix()}')", f"SELECT * FROM read_text('{secret.as_posix()}')",
                "SET enable_external_access = true", f"COPY (SELECT 1) TO '{(cfg.root / 'x.csv').as_posix()}'"):
        with pytest.raises(Exception):
            con.execute(sql).fetchall()
    assert not (cfg.root / "x.csv").exists()


def test_query_sql_limits_and_errors(cfg):
    seed(cfg)
    r = t.call(cfg, "query_sql", sql="SELECT awardee, amount_headline FROM us_dow_awards ORDER BY 2 DESC NULLS LAST", max_rows=2)
    assert r["columns"] == ["awardee", "amount_headline"] and r["row_count"] == 2 and "Truncated to 2 rows" in r["note"]
    assert r["rows"][0] == ["Kratos Unmanned Aerial Systems Inc.", 500000000.0]
    assert "not allowed" in t.call(cfg, "query_sql", sql="SELECT * FROM read_csv('x')")["error"]
    assert "Query error" in t.call(cfg, "query_sql", sql="SELECT nope FROM us_dow_awards")["error"]
    cfg.settings["mcp"] = {"max_output_kb": 1, "query_timeout_seconds": 0.2}
    big = t.call(cfg, "query_sql", sql="SELECT repeat('x', 300) AS s FROM range(50)", max_rows=50)
    assert big["row_count"] < 50 and "stay under 1 KB" in big["note"]
    slow = t.call(cfg, "query_sql", sql="SELECT count(*) FROM range(100000000000) a, range(1000) b")
    assert "longer than" in slow["error"]
    log = [json.loads(ln) for ln in (cfg.logs / "mcp_server.log").read_text().splitlines()]
    assert [e["outcome"] for e in log] == ["ok", "refused", "refused", "ok", "refused"] and log[0]["tool"] == "query_sql"


def universe_only(cfg):
    import pandas as pd
    from gov_contracts_scrapper import universe
    (cfg.cache / "universe").mkdir(parents=True, exist_ok=True)
    pd.DataFrame([["KTOS", "Nasdaq", "Kratos", "US", 1069258, "Kratos"], ["CGY", "TSX", "Calian", "CA", "", "Calian"]],
                 columns=universe.COLUMNS).to_csv(cfg.cache / "universe" / "universe.csv", index=False)


def test_describe_list_detail_company_status(cfg):
    seed(cfg)
    universe_only(cfg)
    d = t.call(cfg, "describe_data")
    assert d["connected"] and d["tables"]["us_dow_awards"]["rows"] == 3 and "contracts_linked" in d["tables"]
    assert "list_date" in d["tables"]["us_dow_awards"]["coverage"] and d["prices_cap_gb"] == 200
    a = t.call(cfg, "list_awards", ticker="ktos", country="US", min_amount=1)
    assert a["row_count"] == 2 and {r[a["columns"].index("source")] for r in a["rows"]} == {"dow", "usaspending"}
    ca = t.call(cfg, "list_awards", country="CA")
    assert ca["rows"][0][ca["columns"].index("currency")] == "CAD" and ca["rows"][0][ca["columns"].index("ticker")] == "CGY"
    assert t.call(cfg, "list_awards", start="2999-01-01")["row_count"] == 0
    det = t.call(cfg, "award_detail", award_id="dow:1:5:0")
    assert det["table"] == "us_dow_awards" and det["record"]["raw_paragraph"] == "Kratos | was awarded"
    assert det["match"]["ticker"] == "KTOS" and det["linked_records"][0]["source"] == "usaspending"
    assert "No award with id" in t.call(cfg, "award_detail", award_id="nope")["error"]
    c = t.call(cfg, "company", ticker="KTOS")
    assert c["listing"]["exchange"] == "Nasdaq" and {x["source"] for x in c["awards"]} == {"dow", "usaspending"}
    s = t.call(cfg, "collection_status")
    assert s["last_runs"]["us"]["last_success_utc"] == "2026-11-13T22:41:00Z" and s["price_cap_message"].startswith("PRICE DATA CAP")
    assert s["data_folder"]["connected"] is True


def test_export_slice(cfg):
    seed(cfg)
    r = t.call(cfg, "export_slice", sql="SELECT awardee, effective_amount FROM us_dow_awards", filename="dow_slice-1")
    assert r["rows"] == 3 and r["file"].endswith("dow_slice-1.parquet")
    assert storage.connect(cfg).execute("SELECT count(*) FROM read_parquet(?)", [r["file"]]).fetchone()[0] == 3
    for bad in ("../../evil", "a/b", "x.parquet", ""):
        assert "filename" in t.call(cfg, "export_slice", sql="SELECT 1", filename=bad)["error"]
    assert "are allowed" in t.call(cfg, "export_slice", sql="COPY (SELECT 1) TO 'x'", filename="ok")["error"]
    assert sorted(p.name for p in (cfg.exports / "claude").iterdir()) == ["dow_slice-1.parquet"]


def test_request_download_validation_and_queue(cfg):
    seed_universe(cfg)
    today = date.today().isoformat()
    ok = t.call(cfg, "request_download", ticker="ktos", start="2026-10-05", end="2026-10-09", kinds=["quotes", "bars_1min"])
    assert ok["status"] == "queued" and ok["weekdays"] == 5
    job = state.load_state(cfg, "price_jobs")["jobs"][0]
    assert job["ticker"] == "KTOS" and job["priority"] == "high" and job["kinds"] == ["quotes", "bars_1min"]
    assert t.call(cfg, "download_status", job_id=ok["job_id"])["queued"] == 1
    assert "not a U.S.-listed ticker" in t.call(cfg, "request_download", ticker="CGY", start=today, end=today)["error"]
    assert "not a U.S.-listed ticker" in t.call(cfg, "request_download", ticker="../x", start=today, end=today)["error"]
    assert "At most 31 days" in t.call(cfg, "request_download", ticker="KTOS", start="2026-01-01", end="2026-03-01")["error"]
    assert "Unknown kind" in t.call(cfg, "request_download", ticker="KTOS", start=today, end=today, kinds=["orders"])["error"]
    assert "dates like" in t.call(cfg, "request_download", ticker="KTOS", start="yesterday", end=today)["error"]
    assert "after today" in t.call(cfg, "request_download", ticker="KTOS", start=today, end="2999-01-01", kinds=["daily"])["error"]
    cfg.settings["prices"] = {"max_disk_gb": 0.000001}
    assert "cross the price data cap" in t.call(cfg, "request_download", ticker="KTOS", start="2026-10-05", end="2026-10-09")["error"]
    assert len(state.load_state(cfg, "price_jobs")["jobs"]) == 1          # refused requests queue nothing


def test_missing_data_folder_is_reported_and_nothing_runs(tmp_path):
    from gov_contracts_scrapper.config import Config
    project = tmp_path / "project"
    project.mkdir()
    cfg = Config(root=project, data_dir=tmp_path / "unplugged", settings={})
    r = t.call(cfg, "describe_data")
    assert r["data_folder_connected"] is False and "not there" in r["error"] and not (tmp_path / "unplugged").exists()


def test_analysis_scripts_run_without_keys_and_only_from_the_folder(cfg, monkeypatch):
    seed(cfg)
    monkeypatch.setenv("ALPACA_SECRET_KEY", "TOPSECRET")
    monkeypatch.setenv("SOME_API_TOKEN", "ALSOSECRET")
    folder = cfg.root / "analysis"
    folder.mkdir()
    (cfg.root / ".env").write_text("ALPACA_SECRET_KEY=TOPSECRET\nSAM_API_KEY=TOPSECRET\n")
    (folder / "show.py").write_text('"""Shows what a script can see."""\nimport os, sys, json\n'
                                    'print(json.loads(sys.argv[1])["n"] * 2, os.environ.get("ALPACA_SECRET_KEY"), '
                                    'os.environ.get("SOME_API_TOKEN"), os.path.basename(os.getcwd()) == os.path.basename(os.environ["GOV_CONTRACTS_ROOT"]))\n')
    (folder / "_private.py").write_text("print('helper')\n")
    (folder / "loud.py").write_text("print('x' * 500000)\n")
    (folder / "slow.py").write_text("import time\ntime.sleep(30)\n")
    (cfg.root / "outside.py").write_text("print('outside')\n")
    listing = t.call(cfg, "list_analysis_scripts")["scripts"]
    assert [s["script"] for s in listing] == ["loud.py", "show.py", "slow.py"] and listing[1]["description"] == "Shows what a script can see."
    r = t.call(cfg, "run_analysis", script="show.py", args={"n": 21})
    assert r["exit_code"] == 0 and r["output"].split() == ["42", "None", "None", "True"]
    for bad in ("../outside.py", "sub/x.py", "missing.py", "show", "print('hi')", "C:\\Windows\\x.py"):
        assert "error" in t.call(cfg, "run_analysis", script=bad)
    cfg.settings["mcp"] = {"max_output_kb": 5, "analysis_timeout_minutes": 0.02}
    loud = t.call(cfg, "run_analysis", script="loud.py")
    assert len(loud["output"]) <= 5 * 1024 and "Output cut" in loud["note"]
    assert "was stopped" in t.call(cfg, "run_analysis", script="slow.py")["error"]


def test_shipped_example_scripts_run(cfg, monkeypatch):
    """The two example scripts in the project's analysis folder, against a small data folder."""
    import shutil
    from pathlib import Path

    from test_sec_prices import NOW, Alpaca
    from gov_contracts_scrapper import prices
    from gov_contracts_scrapper.fetch import Fetcher

    seed_universe(cfg)
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "bars_start": "2026-09-01", "daily_start": "2026-06-01",
                              "control_days_per_event": 1}
    prices.PriceCollector(cfg, Fetcher(cfg, session=Alpaca(), sleep=lambda s: None), "2026-11-13T23:00:00Z",
                          log=lambda m: None, now=lambda: NOW).run(state.Deadline(0))
    from conftest import PROJECT
    shutil.copytree(PROJECT / "analysis", cfg.root / "analysis")
    shutil.copytree(PROJECT / "gov_contracts_scrapper", cfg.root / "gov_contracts_scrapper",
                    ignore=shutil.ignore_patterns("__pycache__"))
    r = t.call(cfg, "run_analysis", script="example_event_summary.py", args={"top": 5})
    assert r["exit_code"] == 0 and "KTOS" in r["output"], r
    r = t.call(cfg, "run_analysis", script="example_spread_by_minute.py", args={"ticker": "KTOS", "day": "2026-09-10"})
    assert r["exit_code"] == 0 and "09:30" in r["output"] and "17:09" in r["output"], r
    assert (cfg.exports / "claude" / "spread_KTOS_2026-09-10.csv").exists()
    assert t.call(cfg, "price_coverage", ticker="KTOS")["quote_days"]["event/done"] == ["2026-09-10"]
