"""The gov_* tools of the local-data MCP server: the government-contracts dataset, as plain functions
(main.py wires them up, and only when gov-contracts-scrapper is found).

The data, its layout and the collectors belong to the gov-contracts-scrapper project
(data-collection-tools\\gov-contracts-scrapper); this file imports that package and adds
nothing to it.

Rules that hold for every tool:
- Read-only data access plus a download queue. Nothing here places orders, deletes data,
  or reads or returns .env contents or API keys.
- Results are small: rows are capped and a note says when something was cut.
- Before every call the data folder is checked; if the drive is missing, the call says so
  and does nothing.
- Every call is written to logs/mcp_server.log.

SQL from the outside goes through two layers: `check_sql` (one SELECT / WITH / DESCRIBE /
SUMMARIZE statement, no file functions, no COPY/ATTACH/INSTALL...) and a DuckDB connection
that is locked so it can only read files inside the data folder and cannot change its
own settings.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import date

from gov_contracts_scrapper import datadir, storage, universe
from gov_contracts_scrapper.config import SECRET_KEYS, Config
from gov_contracts_scrapper.state import load_state, save_state

ALLOWED_START = ("select", "with", "describe", "summarize")
FORBIDDEN = ("copy", "attach", "detach", "install", "load", "pragma", "set", "reset", "create", "insert", "update",
             "delete", "drop", "alter", "export", "import", "call", "vacuum", "checkpoint", "truncate", "merge", "use",
             "read_csv", "read_csv_auto", "read_parquet", "parquet_scan", "read_json", "read_json_auto", "read_ndjson",
             "read_text", "read_blob", "glob", "sniff_csv", "getenv", "read_xlsx", "iceberg_scan", "delta_scan",
             "sqlite_scan", "postgres_scan", "mysql_scan", "duckdb_secrets", "which_secret")
_FORBIDDEN_RE = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(FORBIDDEN) + r")(?![A-Za-z0-9_])", re.IGNORECASE)
MAX_QUOTE_DAYS_PER_REQUEST = 31
KINDS = ("bars_1min", "quotes", "daily")


class Refused(Exception):
    """The request is not allowed or not valid. The message is shown to the caller."""


def check_sql(sql: str) -> str:
    """The statement, cleaned, if it is a single read-only query. Raises Refused otherwise."""
    if not isinstance(sql, str) or not sql.strip():
        raise Refused("Empty SQL.")
    text = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    text = re.sub(r"--[^\n]*", " ", text).strip().rstrip(";").strip()
    bare = re.sub(r"'(?:[^']|'')*'", "'§'", text)              # string contents cannot trigger the checks
    bare = re.sub(r'"(?:[^"]|"")*"', '"§"', bare)
    if ";" in bare:
        raise Refused("Only one statement per call.")
    first = re.match(r"[A-Za-z]+", bare)
    if not first or first.group(0).lower() not in ALLOWED_START:
        raise Refused("Only SELECT, WITH, DESCRIBE and SUMMARIZE statements are allowed.")
    hit = _FORBIDDEN_RE.search(bare)
    if hit:
        raise Refused(f"'{hit.group(1)}' is not allowed here: this connection is read-only and limited to the "
                      f"collected data views.")
    if re.search(r"(?:from|join)\s*'§'", bare, re.IGNORECASE):
        raise Refused("Reading a file by its path is not allowed; use the data views (see describe_data).")
    return text


locked_connection = storage.locked_connection      # read-only inside the data folder, settings frozen


def _json_safe(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if v != v else v
    return str(v)


def run_query(cfg: Config, sql: str, max_rows: int = 500, checked: bool = False) -> dict:
    """Rows of a guarded query, capped by rows, by time and by output size."""
    text = sql if checked else check_sql(sql)
    cap = max(1, min(int(max_rows), int(cfg.get("mcp.max_rows", 2000))))
    timeout = float(cfg.get("mcp.query_timeout_seconds", 60))
    max_bytes = int(float(cfg.get("mcp.max_output_kb", 200)) * 1024)
    con = locked_connection(cfg)
    timer = threading.Timer(timeout, con.interrupt)
    timer.start()
    try:
        cur = con.execute(text)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(cap + 1)
    except Exception as e:                                   # noqa: BLE001 - reported to the caller
        if "interrupt" in str(e).lower():
            raise Refused(f"The query ran longer than {timeout:.0f} seconds and was stopped. Aggregate or filter more.")
        raise Refused(f"Query error: {str(e)[:600]}")
    finally:
        timer.cancel()
        con.close()
    notes = []
    if len(rows) > cap:
        rows = rows[:cap]
        notes.append(f"Truncated to {cap} rows; add LIMIT, filters or aggregation, or use export_slice.")
    out = [[_json_safe(v) for v in r] for r in rows]
    size = len(json.dumps(out))
    while size > max_bytes and len(out) > 1:
        out = out[:max(1, len(out) * max_bytes // size - 1)]
        size = len(json.dumps(out))
        notes = [f"Truncated to {len(out)} rows to stay under {max_bytes // 1024} KB; select fewer columns or "
                 f"use export_slice."]
    return {"columns": cols, "rows": out, "row_count": len(out), "note": " ".join(notes)}


# Tools ----------------------------------------------------------------------------------------
UNITS = {"price_quotes": "bp/ap: int64 in 1/10,000 dollar; bsz/asz: sizes; t: int64 nanoseconds UTC",
         "price_trades": "p: int64 in 1/10,000 dollar; s: size; t: int64 nanoseconds UTC",
         "price_bars_1min": "o/h/l/c/vw: int64 in 1/10,000 dollar (raw, unadjusted); t: int64 nanoseconds UTC",
         "price_bars_daily": "o/h/l/c/vw raw and ao/ah/al/ac split-adjusted: int64 in 1/10,000 dollar; t: ns UTC",
         "us_dow_awards": "amounts in USD; amount_headline can be an IDIQ ceiling",
         "us_usaspending": "obligation in USD (negative = de-obligation); revised rows are kept, so total with us_usaspending_latest",
         "us_usaspending_latest": "newest version of each transaction + public_date_estimate (earliest day it could have been known)",
         "sec_shares_by_date": "one share count per date; usable from known_from (first filing day), not from period_end",
         "price_splits": "ratio = new shares per old share; use to adjust raw minute bars",
         "award_events": "one row per U.S. award: public_time_utc (earliest it could be known), first_tradable_utc, "
                         "first_regular_utc, reaction_day, results_8k_nearby (earnings 8-K within 3 days). Use this for event studies.",
         "ca_canadabuys_awards": "amounts in CAD", "ca_contract_history": "amounts in CAD",
         "ca_proactive_contracts": "amounts in CAD", "ca_grants": "amounts in CAD",
         "sec_shares": "raw rows; use sec_shares_by_date for one share count per date"}
DATE_COLUMNS = ("list_date", "action_date", "award_date", "agreement_start_date", "filing_date", "period_end",
                "published_date", "day", "run_ts")


def describe_data(cfg: Config) -> dict:
    con = locked_connection(cfg)
    tables = {}
    for (name,) in con.execute("SELECT view_name FROM duckdb_views() WHERE NOT internal ORDER BY 1").fetchall():
        cols = [r[0] for r in con.execute(f'DESCRIBE "{name}"').fetchall()]
        info = {"columns": cols, "units": UNITS.get(name, "")}
        try:
            info["rows"] = con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            dcol = next((c for c in DATE_COLUMNS if c in cols), None)
            if dcol:
                lo, hi = con.execute(f'SELECT min("{dcol}"), max("{dcol}") FROM "{name}"').fetchone()
                info["coverage"] = f"{dcol}: {lo} to {hi}"
            elif "t" in cols:
                lo, hi = con.execute(f'SELECT min(t), max(t) FROM "{name}"').fetchone()
                if lo is not None:
                    info["coverage"] = f"t: {time.strftime('%Y-%m-%d', time.gmtime(lo / 1e9))} to {time.strftime('%Y-%m-%d', time.gmtime(hi / 1e9))}"
        except Exception as e:                               # noqa: BLE001 - one broken file must not hide the rest
            info["error"] = str(e)[:200]
        tables[name] = info
    st = datadir.check(cfg, create=False)
    return {"data_folder": st.path, "connected": st.ok, "free_gb": st.free_gb,
            "prices_disk_gb": round(storage.disk_usage(cfg.prices) / 1e9, 3),
            "prices_cap_gb": float(cfg.get("prices.max_disk_gb", 200)), "tables": tables,
            "note": "Prices are int64 in 1/10,000 dollar; timestamps t are int64 nanoseconds UTC. "
                    "exports/README.md has an example query. For event studies start from award_events (public and first tradable time per award). "
                    "For anything time-ordered use: us_dow_awards.published_utc "
                    "(exact posting time), us_usaspending_latest.public_date_estimate, sec_shares_by_date.known_from, "
                    "sec_filings.acceptance_datetime. Total amounts from the *_latest views, not the raw tables."}


def _awards_sql(cfg: Config) -> str | None:
    from gov_contracts_scrapper.report import ca_awards_sql, us_awards_sql

    us, ca = us_awards_sql(cfg), ca_awards_sql(cfg)
    parts = []
    if us:
        parts.append("SELECT record_id, 'US' AS country, source, published, first_seen, award_day, company, ticker, "
                     f"agency, award_type, coalesce(obligated, headline) AS amount, 'USD' AS currency, url FROM ({us})")
    if ca:
        parts.append("SELECT record_id, 'CA', source, published, first_seen, substr(award_day, 1, 10), company, ticker, "
                     f"department, award_type, value_cad, 'CAD', CAST(NULL AS VARCHAR) FROM ({ca})")
    return " UNION ALL ".join(parts) if parts else None


def list_awards(cfg: Config, ticker=None, country=None, source=None, start=None, end=None, min_amount=None,
                limit: int = 100) -> dict:
    sql = _awards_sql(cfg)
    if not sql:
        return {"columns": [], "rows": [], "row_count": 0, "note": "No matched awards are stored yet."}
    where, params = [], []
    for col, val in (("ticker", ticker and str(ticker).upper()), ("country", country and str(country).upper()[:2]),
                     ("source", source)):
        if val:
            where.append(f"{col} = ?")
            params.append(val)
    if start:
        where.append("award_day >= ?")
        params.append(str(start))
    if end:
        where.append("award_day <= ?")
        params.append(str(end))
    if min_amount is not None:
        where.append("amount >= ?")
        params.append(float(min_amount))
    cap = max(1, min(int(limit), 500))
    con = locked_connection(cfg)
    cur = con.execute(f"SELECT * FROM ({sql})" + (" WHERE " + " AND ".join(where) if where else "")
                      + f" ORDER BY award_day DESC, amount DESC NULLS LAST LIMIT {cap + 1}", params)
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    note = f"Truncated to {cap} rows; narrow the filters or raise limit (max 500)." if len(rows) > cap else ""
    return {"columns": cols, "rows": [[_json_safe(v) for v in r] for r in rows[:cap]], "row_count": min(len(rows), cap),
            "note": note}


AWARD_TABLES = ("us_dow_awards", "us_usaspending", "us_sam", "ca_canadabuys_awards", "ca_contract_history",
                "ca_proactive_contracts", "ca_grants")


def award_detail(cfg: Config, award_id: str) -> dict:
    con = locked_connection(cfg)
    for t in AWARD_TABLES:
        if not storage.has_table(cfg, t):
            continue
        cur = con.execute(f"SELECT * FROM {t} WHERE source_record_id = ? LIMIT 1", [str(award_id)])
        row = cur.fetchone()
        if row is None:
            continue
        rec = {d[0]: _json_safe(v) for d, v in zip(cur.description, row)}
        out = {"table": t, "record": rec, "match": None, "linked_records": []}
        if storage.has_table(cfg, "matches"):
            m = con.execute("SELECT ticker, exchange, pattern, matched_name FROM matches WHERE record_id = ? LIMIT 1",
                            [str(award_id)]).fetchone()
            out["match"] = dict(zip(("ticker", "exchange", "pattern", "matched_name"), m)) if m else None
        if con.execute("SELECT count(*) FROM duckdb_views() WHERE view_name = 'contract_records'").fetchone()[0]:
            out["linked_records"] = [dict(zip(("source", "record_id", "public_date"), r)) for r in con.execute(
                "SELECT source, record_id, public_date FROM contract_records WHERE contract_key IN (SELECT contract_key "
                "FROM contract_records WHERE record_id = ? AND contract_key <> '') AND record_id <> ? ORDER BY public_date "
                "LIMIT 50", [str(award_id), str(award_id)]).fetchall()]
        return out
    raise Refused(f"No award with id {award_id!r}. Ids come from list_awards (record_id).")


def price_coverage(cfg: Config, ticker: str) -> dict:
    t = str(ticker).upper()
    st = load_state(cfg, "prices")
    con = locked_connection(cfg)
    views = {r[0] for r in con.execute("SELECT view_name FROM duckdb_views()").fetchall()}
    out = {"ticker": t, "minute_bars": None, "daily_bars": None, "quote_days": {}, "failures": []}
    for view, key in (("price_bars_1min", "minute_bars"), ("price_bars_daily", "daily_bars")):
        if view in views:
            lo, hi, n = con.execute(f"SELECT min(t), max(t), count(*) FROM {view} WHERE ticker = ?", [t]).fetchone()
            if n:
                out[key] = {"first": time.strftime("%Y-%m-%d", time.gmtime(lo / 1e9)),
                            "last": time.strftime("%Y-%m-%d", time.gmtime(hi / 1e9)), "rows": n}
    rec = st.get("bars", {}).get(t)
    if rec and out["minute_bars"]:
        out["minute_bars"]["months_finished"] = sorted(rec.get("months", []))
    if storage.has_table(cfg, "price_event_days"):
        for role, status, days in con.execute(
                "SELECT role, status, list(DISTINCT day ORDER BY day) FROM price_event_days WHERE ticker = ? GROUP BY 1, 2",
                [t]).fetchall():
            out["quote_days"][f"{role}/{status}"] = days[:400]
    out["trade_days"] = sorted(k.split("|")[1] for k, v in st.get("trade_days", {}).items()
                               if k.startswith(t + "|") and v == "done")[:400]
    out["failures"] = [f"{k}: {v}" for k, v in st.get("failures", {}).items() if k.startswith(t + "|")][:20]
    return out


def company(cfg: Config, ticker: str, start: str | None = None, end: str | None = None) -> dict:
    t = str(ticker).upper()
    con = locked_connection(cfg)
    uni = universe.load(cfg)
    hit = uni[uni["ticker"] == t]
    out = {"ticker": t, "listing": hit.iloc[0].to_dict() if len(hit) else None, "shares": [], "filings": [],
           "awards": {}, "prices": price_coverage(cfg, t)}
    if storage.has_table(cfg, "sec_shares"):
        out["shares"] = [dict(zip(("period_end", "shares", "n_classes"), r)) for r in con.execute(
            "SELECT period_end, shares, n_classes FROM sec_shares_by_date WHERE ticker = ? ORDER BY period_end DESC LIMIT 12",
            [t]).fetchall()]
    if storage.has_table(cfg, "sec_filings"):
        a, b = start or "0000", end or "9999"
        out["filings"] = [dict(zip(("form", "filing_date", "acceptance_datetime", "items", "url"), r)) for r in con.execute(
            "SELECT form, filing_date, acceptance_datetime, items, url FROM sec_filings WHERE ticker = ? AND filing_date "
            "BETWEEN ? AND ? ORDER BY acceptance_datetime DESC LIMIT 60", [t, a, b]).fetchall()]
    sql = _awards_sql(cfg)
    if sql:
        out["awards"] = [dict(zip(("source", "n", "total", "currency", "first", "last"), r)) for r in con.execute(
            f"SELECT source, count(*), sum(amount), any_value(currency), min(award_day), max(award_day) FROM ({sql}) "
            f"WHERE ticker = ? GROUP BY 1 ORDER BY 1", [t]).fetchall()]
    return json.loads(json.dumps(out, default=str))


def export_slice(cfg: Config, sql: str, filename: str) -> dict:
    """Write a guarded query's whole result to exports/claude/<filename>.parquet."""
    text = check_sql(sql)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,80}", str(filename)):
        raise Refused("filename: letters, digits, '-' and '_' only (no folders, no extension).")
    folder = cfg.exports / "claude"
    folder.mkdir(parents=True, exist_ok=True)
    path, tmp = folder / f"{filename}.parquet", folder / f"{filename}.parquet.tmp"
    con = storage.connect(cfg)                    # this statement is written here, not by the caller
    try:
        con.execute(f"COPY ({text}) TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        n = con.execute(f"SELECT count(*) FROM read_parquet('{tmp.as_posix()}')").fetchone()[0]
    except Exception as e:                        # noqa: BLE001
        tmp.unlink(missing_ok=True)
        raise Refused(f"Query error: {str(e)[:600]}")
    os.replace(tmp, path)
    return {"file": str(path), "rows": n, "bytes": path.stat().st_size}


def request_download(cfg: Config, ticker: str, start: str, end: str, kinds=None, priority: str = "high") -> dict:
    """Queue a price download. Nothing is downloaded here: `run.bat prices` (or the scheduled
    task, or `run.bat prices --jobs-only` right away) processes the queue."""
    t = str(ticker).upper().strip()
    kinds = list(kinds or KINDS)
    bad = [k for k in kinds if k not in KINDS]
    if bad:
        raise Refused(f"Unknown kind(s) {bad}. Options: {list(KINDS)}.")
    try:
        a, b = date.fromisoformat(str(start)), date.fromisoformat(str(end))
    except ValueError:
        raise Refused("start and end must be dates like 2026-09-10.")
    if b < a or b > date.today():
        raise Refused("The range must not end before it starts or after today.")
    if "quotes" in kinds and (b - a).days + 1 > MAX_QUOTE_DAYS_PER_REQUEST:
        raise Refused(f"At most {MAX_QUOTE_DAYS_PER_REQUEST} days of tick quotes per request.")
    uni = universe.load(cfg)
    known = set(uni[uni["country"] == "US"]["ticker"]) | {str(x) for x in cfg.get("prices.benchmarks", [])}
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", t) or (len(uni) and t not in known):
        raise Refused(f"{t} is not a U.S.-listed ticker this tool knows (run.bat universe refreshes the list).")
    used, cap = storage.disk_usage(cfg.prices), float(cfg.get("prices.max_disk_gb", 200)) * 1e9
    st = load_state(cfg, "prices")
    per_day = (st.get("quote_bytes", 0) / max(1, sum(1 for v in st.get("quote_days", {}).values() if v == "done"))) or 20e6
    days = sum(1 for i in range((b - a).days + 1) if (a.toordinal() + i) % 7 not in (6, 0))    # weekdays
    estimate = (per_day * days if "quotes" in kinds else 0) + (60e3 * days if "bars_1min" in kinds else 0)
    if used + estimate > cap:
        raise Refused(f"This would cross the price data cap ({used / 1e9:,.1f} GB used of {cap / 1e9:,.0f} GB). "
                      f"Only the owner can raise prices.max_disk_gb in config.yaml.")
    jobs = load_state(cfg, "price_jobs", default={"jobs": []})
    job = {"id": uuid.uuid4().hex[:10], "ticker": t, "start": a.isoformat(), "end": b.isoformat(), "kinds": kinds,
           "priority": "high" if priority == "high" else "normal", "status": "queued", "created_utc": storage.now_utc()}
    jobs["jobs"].append(job)
    save_state(cfg, "price_jobs", jobs)
    return {"job_id": job["id"], "status": "queued", "weekdays": days, "estimated_mb": round(estimate / 1e6, 1),
            "note": "Queued. It is downloaded by the next `run.bat prices` / scheduled run, or right away with "
                    "`run.bat prices --jobs-only`."}


def download_status(cfg: Config, job_id: str | None = None) -> dict:
    jobs = load_state(cfg, "price_jobs", default={"jobs": []})["jobs"]
    if job_id:
        jobs = [j for j in jobs if j.get("id") == job_id]
        if not jobs:
            raise Refused(f"No job {job_id!r}.")
    return {"jobs": jobs[-50:], "queued": sum(1 for j in jobs if j.get("status") == "queued")}


def collection_status(cfg: Config) -> dict:
    from gov_contracts_scrapper.pacing import Pacer
    from gov_contracts_scrapper.report import last_runs

    con = locked_connection(cfg)
    runs = {k: {"last_success_utc": v[0], "last_run_utc": v[1], "note": str(v[2] or "")[:400], "ok": v[4]}
            for k, v in last_runs(con, cfg).items()}
    try:
        blocks = json.loads((cfg.cache / "blocks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        blocks = {}
    dow, usa, prices = load_state(cfg, "dow"), load_state(cfg, "usaspending"), load_state(cfg, "prices")
    st = datadir.check(cfg, create=False)
    return {"data_folder": {"path": st.path, "connected": st.ok, "message": st.message, "warnings": list(st.warnings)},
            "last_runs": runs, "blocks": blocks, "pacing": Pacer(cfg).summary(),
            "backfill": {"dow_listing_complete": bool(dow.get("backfill_done")), "dow_listing_page": dow.get("backfill_page"),
                         "dow_lists_pending": sum(1 for i in dow.get("lists", {}).values() if i.get("status") == "pending"),
                         "usaspending_units_done": len(usa.get("done_units", [])), "prices": prices.get("summary")},
            "price_cap_message": prices.get("cap_message", "")}


# Analysis scripts ----------------------------------------------------------------------------------
def list_analysis_scripts(cfg: Config) -> dict:
    folder = cfg.root / "analysis"
    out = []
    for p in sorted(folder.glob("*.py")) if folder.exists() else []:
        if p.name.startswith("_"):
            continue
        doc = ""
        m = re.search(r'^\s*(?:"""|\'\'\')(.*?)(?:"""|\'\'\')', p.read_text(encoding="utf-8", errors="replace"), re.DOTALL)
        if m:
            doc = " ".join(m.group(1).split())[:300]
        out.append({"script": p.name, "description": doc})
    return {"scripts": out, "note": "Scripts are added by the owner in the analysis folder; this server cannot create or edit them."}


def run_analysis(cfg: Config, script: str, args: dict | None = None) -> dict:
    """Run a script that already exists in the project's analysis folder (file name only)."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-]*\.py", str(script)):
        raise Refused("script: a file name like example_event_summary.py (no folders, no code).")
    folder = (cfg.root / "analysis").resolve()
    path = (folder / script).resolve()
    if path.parent != folder or not path.is_file():
        raise Refused(f"{script} is not in the analysis folder. See list_analysis_scripts.")
    env = {k: v for k, v in os.environ.items()
           if k not in SECRET_KEYS and not re.search(r"KEY|SECRET|TOKEN|PASSWORD", k, re.IGNORECASE)}
    env.update({"GOV_CONTRACTS_ROOT": str(cfg.root), "GOV_CONTRACTS_NO_ENV_FILE": "1", "PYTHONIOENCODING": "utf-8"})
    timeout = float(cfg.get("mcp.analysis_timeout_minutes", 10)) * 60
    max_bytes = int(float(cfg.get("mcp.max_output_kb", 200)) * 1024)
    (cfg.exports / "claude").mkdir(parents=True, exist_ok=True)
    try:
        p = subprocess.run([sys.executable, str(path), json.dumps(args or {})], cwd=str(cfg.root), env=env,
                           capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise Refused(f"{script} ran longer than {timeout / 60:.0f} minutes and was stopped.")
    out = p.stdout or ""
    note = ""
    if len(out.encode("utf-8")) > max_bytes:
        out = out.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
        note = f"Output cut at {max_bytes // 1024} KB; have the script write a file to exports/claude instead."
    return {"script": script, "exit_code": p.returncode, "output": out, "errors": (p.stderr or "")[-4000:], "note": note}


# Call wrapper: data-folder check + log ---------------------------------------------------------------
TOOLS = {"describe_data": describe_data, "query_sql": run_query, "list_awards": list_awards, "award_detail": award_detail,
         "company": company, "price_coverage": price_coverage, "export_slice": export_slice,
         "request_download": request_download, "download_status": download_status,
         "collection_status": collection_status, "list_analysis_scripts": list_analysis_scripts,
         "run_analysis": run_analysis}


def call(cfg: Config, tool: str, **kwargs) -> dict:
    """Run one tool: checks the data folder first, logs the call, turns errors into a message."""
    t0 = time.time()
    status = datadir.check(cfg, create=False)
    try:
        if not status.ok:
            result = {"error": status.message, "data_folder_connected": False}
        else:
            result = TOOLS[tool](cfg, **kwargs)
        outcome = "error" if "error" in result else "ok"
    except Refused as e:
        result, outcome = {"error": str(e)}, "refused"
    except Exception as e:                                   # noqa: BLE001 - the server must keep running
        result, outcome = {"error": f"{type(e).__name__}: {str(e)[:500]}"}, "failed"
    try:
        cfg.logs.mkdir(parents=True, exist_ok=True)
        with open(cfg.logs / "mcp_server.log", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"utc": storage.now_utc(), "tool": tool, "args": {k: str(v)[:300] for k, v in kwargs.items()},
                                 "outcome": outcome, "ms": int((time.time() - t0) * 1000)}) + "\n")
    except OSError:
        pass
    return result
