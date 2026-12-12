"""Generic tools over the whole data folder: discovery, reading, search, SQL and the privacy rules.
Builds a small data folder shaped like the real one (several tools, raw tables, chart data, reports)."""

import json

import pandas as pd
import pytest

import datafs as d


@pytest.fixture
def ds(tmp_path):
    root = tmp_path / "data"
    r = root / "retail-scrapper"
    (r / "raw" / "reviews").mkdir(parents=True)
    pd.DataFrame({"ticker": ["NKE", "NKE", "CROX"], "stars": [4, 2, 5]}).to_parquet(r / "raw" / "reviews" / "run1.parquet")
    pd.DataFrame({"ticker": ["CROX"], "stars": [3], "store": ["amazon"]}).to_parquet(r / "raw" / "reviews" / "run2.parquet")
    for t in ("NKE", "CROX"):
        (r / "chart-data" / "daily" / t).mkdir(parents=True)
        pd.DataFrame({"ticker": [t], "close": [100.0]}).to_parquet(r / "chart-data" / "daily" / t / "2026.parquet")
    pd.DataFrame({"ticker": ["NKE"], "ratio": [2.0]}).to_parquet(r / "chart-data" / "corporate_actions.parquet")
    (r / "reports" / "monthly").mkdir(parents=True)
    (r / "reports" / "latest.md").write_text("# Retail report\n\nNike review tone fell.\n" + "line\n" * 50)
    (r / "reports" / "monthly" / "metrics_2026-10.csv").write_text("ticker,score\nNKE,1.5\nCROX,2.0\n")
    (r / "reports" / "monthly" / "metrics_2026-11.csv").write_text("ticker,score\nNKE,0.5\n")
    (r / "cache").mkdir()
    (r / "cache" / "amazon_session.json").write_text('{"cookie": "SECRET-SESSION"}')
    (r / "cache" / "brandpages.json").write_text('[{"brand": "Nike", "pages": 3}]')
    (r / "profiles" / "firefox").mkdir(parents=True)
    (r / "profiles" / "firefox" / "cookies.sqlite").write_text("SECRET")
    (r / "profiles" / "firefox" / "prefs.js").write_text("SECRET-PREFS")
    g = root / "gov-contracts-scrapper"
    (g / "raw" / "us_dow_awards").mkdir(parents=True)
    pd.DataFrame({"awardee": ["Kratos"], "amount": [5e8]}).to_parquet(g / "raw" / "us_dow_awards" / "a.parquet")
    (g / "raw" / "us_dow_awards" / ".env").write_text("ALPACA_SECRET_KEY=TOPSECRET")
    (root / "README.md").write_text("Layout of the data folder")
    (tmp_path / "outside.csv").write_text("a\n1\n")
    s = d.Settings(root=root, log_dir=tmp_path / "logs")
    d._plan_cache.clear()
    return s


def test_views_are_found_for_every_dataset(ds):
    views = {v.qualified: v for v in d.plan_views(ds)}
    assert set(views) == {"retail_scrapper.raw_reviews", "retail_scrapper.chart_data_daily",
                          "retail_scrapper.chart_data_corporate_actions", "gov_contracts_scrapper.raw_us_dow_awards"}
    assert views["retail_scrapper.chart_data_daily"].files == 2                  # ticker folders = one table
    assert views["gov_contracts_scrapper.raw_us_dow_awards"].explicit == ["gov-contracts-scrapper/raw/us_dow_awards/a.parquet"]


def test_overview_hides_private_files(ds):
    r = d.call(ds, "data_overview")
    text = json.dumps([r["datasets"], r["sql_views"]])
    assert "retail-scrapper" in r["datasets"] and "gov-contracts-scrapper" in r["datasets"]
    assert "amazon_session" not in text and "profiles" not in text and ".env" not in text
    assert len(r["sql_views"]) == 4


def test_list_read_and_paging(ds):
    r = d.call(ds, "list_files", path="retail-scrapper")
    names = [e["path"] for e in r["entries"]]
    assert "retail-scrapper/reports/" in names and "retail-scrapper/profiles/" not in names
    r = d.call(ds, "list_files", path="retail-scrapper/cache", recursive=True)
    assert [e["path"] for e in r["entries"]] == ["retail-scrapper/cache/brandpages.json"]
    r = d.call(ds, "read_file", path="retail-scrapper\\reports\\latest.md", max_lines=3)
    assert r["content"].startswith("# Retail report") and r["next_start_line"] == 4 and r["total_lines"] == 53
    assert d.call(ds, "read_file", path="retail-scrapper/reports/latest.md", start_line=53)["next_start_line"] is None
    assert "binary" in d.call(ds, "read_file", path="retail-scrapper/raw/reviews/run1.parquet")["error"]


@pytest.mark.parametrize("path", ["../outside.csv", "retail-scrapper/cache/amazon_session.json",
                                  "retail-scrapper/profiles/firefox/prefs.js", "gov-contracts-scrapper/raw/us_dow_awards/.env",
                                  "/etc/passwd", "C:/Windows/win.ini"])
def test_no_reads_outside_or_of_private_files(ds, path):
    for tool in ("read_file", "list_files", "inspect_table"):
        r = d.call(ds, tool, path=path)
        assert "error" in r and "SECRET" not in json.dumps(r)


def test_search(ds):
    r = d.call(ds, "search_files", text="nike")
    paths = {m["path"] for m in r["matches"]}
    assert paths == {"retail-scrapper/reports/latest.md", "retail-scrapper/cache/brandpages.json"}
    assert not d.call(ds, "search_files", text="SECRET")["matches"]
    assert d.call(ds, "search_files", text="score", file_pattern="*.csv")["files_searched"] == 2


def test_inspect(ds):
    r = d.call(ds, "inspect_table", path="retail-scrapper/raw/reviews")
    assert r["rows"] == 4 and [c["name"] for c in r["columns"]] == ["ticker", "stars", "store"]
    assert "retail_scrapper.raw_reviews" in r["query_with"]
    r = d.call(ds, "inspect_table", path="retail-scrapper/reports/monthly/metrics_*.csv")
    assert r["rows"] == 3 and "{{retail-scrapper/reports/monthly/metrics_*.csv}}" in r["query_with"]
    r = d.call(ds, "inspect_table", path="retail-scrapper/cache/brandpages.json")
    assert r["preview"] == [["Nike", 3]]


def test_query_views_and_file_references(ds):
    r = d.call(ds, "query_sql", sql="SELECT ticker, avg(stars) AS s FROM retail_scrapper.raw_reviews GROUP BY 1 ORDER BY 1")
    assert r["rows"] == [["CROX", 4.0], ["NKE", 3.0]]
    r = d.call(ds, "query_sql", sql="SELECT count(*) FROM raw_us_dow_awards")                 # bare name, unique
    assert r["rows"] == [[1]]
    r = d.call(ds, "query_sql", sql="SELECT sum(score) FROM {{retail-scrapper/reports/monthly/metrics_*.csv}}")
    assert r["rows"] == [[4.0]]
    r = d.call(ds, "query_sql", sql="SELECT r.ticker, m.score FROM {{retail-scrapper/reports/monthly/metrics_2026-11.csv}} m "
                                    "JOIN retail_scrapper.chart_data_daily r USING (ticker)")
    assert r["rows"] == [["NKE", 0.5]]
    r = d.call(ds, "query_sql", sql="SELECT * FROM retail_scrapper.raw_reviews", max_rows=2)
    assert r["row_count"] == 2 and "Truncated" in r["note"]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM {{retail-scrapper/cache/amazon_session.json}}", "SELECT * FROM {{retail-scrapper/cache/*.json}}",
    "SELECT * FROM {{../outside.csv}}", "SELECT * FROM {{retail-scrapper/profiles/firefox/prefs.js}}",
    "SELECT * FROM read_json('retail-scrapper/cache/amazon_session.json')",
    "SELECT * FROM 'retail-scrapper/cache/amazon_session.json'",
    'SELECT * FROM "retail-scrapper/cache/amazon_session.json"', "SELECT * FROM query('SELECT 1')",
    "COPY (SELECT 1) TO 'x.csv'", "SELECT 1; SELECT 2", "SET enable_external_access = true", "ATTACH 'x.db'",
    "SELECT getenv('ALPACA_SECRET_KEY')", "SELECT * FROM glob('*')",
])
def test_sql_refusals(ds, sql):
    r = d.call(ds, "query_sql", sql=sql)
    assert "error" in r and "SECRET" not in json.dumps(r)


def test_engine_lock_limits_a_query_to_its_own_files(ds):
    """Even without the text guard, a connection can read only the files of the views it was opened for."""
    secret = (ds.root / "retail-scrapper" / "cache" / "amazon_session.json").resolve().as_posix()
    other = (ds.root / "retail-scrapper" / "reports" / "latest.md").resolve().as_posix()
    con = d.connect(ds, "SELECT * FROM retail_scrapper.raw_reviews")
    assert con.execute("SELECT count(*) FROM retail_scrapper.raw_reviews").fetchone()[0] == 4
    for sql in (f"SELECT * FROM read_json('{secret}')", f"SELECT * FROM read_text('{other}')",
                "SET enable_external_access = true", f"COPY (SELECT 1) TO '{ds.root.as_posix()}/x.csv'"):
        with pytest.raises(Exception):
            con.execute(sql).fetchall()
    con = d.connect(ds, "SELECT * FROM gov_contracts_scrapper.raw_us_dow_awards")           # .env next to the table
    env = (ds.root / "gov-contracts-scrapper" / "raw" / "us_dow_awards" / ".env").resolve().as_posix()
    with pytest.raises(Exception):
        con.execute(f"SELECT * FROM read_text('{env}')").fetchall()
    assert not (ds.root / "x.csv").exists()


def test_export_and_query_it_back(ds):
    r = d.call(ds, "export_query", sql="SELECT ticker, count(*) AS n FROM retail_scrapper.raw_reviews GROUP BY 1",
               filename="review_counts", format="csv")
    assert r["rows"] == 2 and r["file"] == "claude-exports/review_counts.csv"
    d._plan_cache.clear()
    assert d.call(ds, "query_sql", sql="SELECT sum(n) FROM {{claude-exports/review_counts.csv}}")["rows"] == [[4]]
    assert "error" in d.call(ds, "export_query", sql="SELECT 1", filename="../x")


def test_limits_timeout_and_log(ds):
    ds.max_output_kb, ds.query_timeout_seconds = 1, 0.2
    big = d.call(ds, "query_sql", sql="SELECT repeat('x', 300) AS s FROM range(50)", max_rows=50)
    assert big["row_count"] < 50 and "1 KB" in big["note"]
    assert "longer than" in d.call(ds, "query_sql", sql="SELECT count(*) FROM range(100000000000) a, range(1000) b")["error"]
    log = [json.loads(x) for x in (ds.log_dir / "calls.log").read_text().splitlines()]
    assert [e["outcome"] for e in log] == ["ok", "refused"]


def test_missing_data_folder_is_reported(tmp_path):
    s = d.Settings(root=tmp_path / "unplugged", log_dir=tmp_path / "logs")
    assert "not there" in d.call(s, "data_overview")["error"]


def test_settings_from_config(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(json.dumps({"data_dir": "../data", "exclude": ["*.bak"],
                                                      "limits": {"max_rows": 10}}))
    monkeypatch.delenv("LOCAL_DATA_DIR", raising=False)
    s = d.load_settings(tmp_path / "config.json")
    assert s.root == (tmp_path.parent / "data") and s.max_rows == 10 and "*.bak" in s.exclude and ".env" in s.exclude
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    assert d.load_settings(tmp_path / "config.json").root == tmp_path
