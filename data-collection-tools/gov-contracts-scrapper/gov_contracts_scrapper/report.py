"""`run.bat report`: reports\\us\\latest.md and reports\\canada\\latest.md.

Facts about what was collected. No analysis, no signals, no trading advice.
Each run also copies the report to reports\\<country>\\monthly\\<YYYY-MM>.md, so the last
report of every month is kept.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from . import datadir, storage
from .config import Config
from .pacing import Pacer
from .state import load_state, save_state

MAX_NEW_ROWS = 300
SHUTDOWNS = [("2025-10-01", "2025-11-12")]        # no contract lists were posted (build prompt 3.1)


# Calendar helpers for the coverage gaps ----------------------------------------------
def _nth(year, month, weekday, n):
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last(year, month, weekday):
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def us_federal_holidays(year: int) -> dict[str, str]:
    """Observed U.S. federal holidays of a year: ISO date -> name."""
    days = {date(year, 1, 1): "New Year's Day", _nth(year, 1, 0, 3): "Martin Luther King Jr. Day",
            _nth(year, 2, 0, 3): "Washington's Birthday", _last(year, 5, 0): "Memorial Day",
            date(year, 7, 4): "Independence Day", _nth(year, 9, 0, 1): "Labor Day",
            _nth(year, 10, 0, 2): "Columbus Day", date(year, 11, 11): "Veterans Day",
            _nth(year, 11, 3, 4): "Thanksgiving", date(year, 12, 25): "Christmas Day"}
    if year >= 2021:
        days[date(year, 6, 19)] = "Juneteenth"
    out = {}
    for d, name in days.items():
        if d.weekday() == 5:
            d -= timedelta(days=1)                    # Saturday holiday is observed on Friday
        elif d.weekday() == 6:
            d += timedelta(days=1)                    # Sunday holiday is observed on Monday
        out[d.isoformat()] = name
    return out


def dow_gaps(list_dates: list[str]) -> dict:
    """Weekdays without a contract list between the first and last collected list, labelled."""
    have = set(list_dates)
    if not have:
        return {"holiday": [], "shutdown": [], "missing": []}
    a, b = date.fromisoformat(min(have)), date.fromisoformat(max(have))
    holidays = {}
    for y in range(a.year, b.year + 1):
        holidays.update(us_federal_holidays(y))
    out = {"holiday": [], "shutdown": [], "missing": []}
    d = a
    while d <= b:
        iso = d.isoformat()
        if d.weekday() < 5 and iso not in have:
            if any(s <= iso <= e for s, e in SHUTDOWNS):
                out["shutdown"].append(iso)
            elif iso in holidays:
                out["holiday"].append(iso)
            else:
                out["missing"].append(iso)
        d += timedelta(days=1)
    return out


# Formatting ---------------------------------------------------------------------------------
def money(v, cur="$") -> str:
    return "" if v is None or v != v else f"{cur}{v:,.0f}"


def cell(v, width=110) -> str:
    s = "" if v is None or v != v else str(v)
    s = " ".join(s.replace("|", "/").split())
    return s if len(s) <= width else s[:width - 1] + "…"


def table(headers: list[str], rows: list[list], align: str = "") -> list[str]:
    if not rows:
        return ["None."]
    marks = [("---:" if i < len(align) and align[i] == "r" else "---") for i in range(len(headers))]
    return ["| " + " | ".join(headers) + " |", "|" + "|".join(marks) + "|"] + [
        "| " + " | ".join(cell(c) for c in r) + " |" for r in rows]


# Shared sections ----------------------------------------------------------------------------
def _days_ago(stamp) -> float | None:
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - then).total_seconds() / 86400


def stale_warnings(con, cfg: Config, runs: dict, commands: dict[str, float]) -> list[str]:
    """Warnings for the top of a report when collection has quietly stopped: a pipeline with
    no successful run for longer than its limit (days), or one that failed last time.
    Only pipelines that ran at least once are checked, so a fresh install stays quiet."""
    out = []
    for cmd, limit in commands.items():
        if cmd not in runs:
            continue
        last_ok, last_run, note, _, ok = runs[cmd]
        age = _days_ago(last_ok)
        if age is None:
            out.append(f"`{cmd}` has never finished successfully. Last attempt {last_run}: {cell(note, 200)}")
        elif age > limit:
            out.append(f"`{cmd}` last succeeded {age:.0f} days ago ({last_ok}). Is the scheduled task still running? "
                       f"See logs\\ and run.bat diagnose.")
        elif ok is False:
            out.append(f"`{cmd}` failed on its last run ({last_run}): {cell(note, 200)}")
    return out


def last_runs(con, cfg) -> dict[str, tuple]:
    if not storage.has_table(cfg, "run_log"):
        return {}
    rows = con.execute("SELECT command, max(finished_utc) FILTER (ok), max(finished_utc), "
                       "arg_max(note, finished_utc), arg_max(records_added, finished_utc), arg_max(ok, finished_utc) "
                       "FROM run_log GROUP BY 1").fetchall()
    return {r[0]: r[1:] for r in rows}


def health_section(con, cfg: Config, sources_like: str) -> list[str]:
    lines = ["## Data health", ""]
    if storage.has_table(cfg, "fetch_log"):
        since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = con.execute(
            f"SELECT source, status, count(*), max(run_ts), any_value(note) FROM fetch_log WHERE NOT ok AND run_ts >= ? "
            f"AND ({sources_like}) GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 25", [since]).fetchall()
        lines += ["Failed requests in the last 7 days:", ""] + table(
            ["Source", "HTTP status", "Count", "Last", "Note"], [list(r) for r in rows], "  r") + [""]
    try:
        blocks = json.loads((cfg.cache / "blocks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        blocks = {}
    if blocks:
        lines += ["Blocks (HTTP 403) recorded:", ""] + table(
            ["Site", "Blocked at (UTC)", "Left alone until (UTC)"],
            [[h, b.get("blocked_utc"), b.get("until_utc")] for h, b in sorted(blocks.items())]) + [""]
    pacing = Pacer(cfg).summary()
    if pacing:
        lines += ["Request pacing learned so far:", ""] + [f"- {p}" for p in pacing] + [""]
    return lines


def disk_section(cfg: Config) -> list[str]:
    st = datadir.check(cfg, create=False)
    rows = []
    for t in sorted(storage.SCHEMAS):
        size = storage.disk_usage(cfg.raw / t)
        if size:
            rows.append([t, f"{size / 1e6:,.1f} MB"])
    rows.append(["raw download cache", f"{storage.disk_usage(cfg.raw_cache) / 1e6:,.1f} MB"])
    rows.append(["prices (all)", f"{storage.disk_usage(cfg.prices) / 1e9:,.2f} GB"])
    lines = ["## Disk", "", f"Data folder: `{st.path}`" + (f" ({st.filesystem})" if st.filesystem else "")
             + (f", {st.free_gb:,.0f} GB free" if st.free_gb is not None else ""), ""]
    lines += [f"**WARNING: {w}**" for w in st.warnings] + ([""] if st.warnings else [])
    return lines + table(["What", "Size on disk"], rows, " r") + [""]


# United States --------------------------------------------------------------------------------
US_AWARDS_SQL = """
SELECT a.published_date AS published, a.first_seen_utc AS first_seen, 'dow' AS source, a.awardee AS company, m.ticker,
       a.agency, CASE WHEN a.is_correction THEN 'correction' WHEN a.note_type = 'update' THEN 'update'
                      WHEN a.is_modification THEN 'modification' WHEN a.is_idiq THEN 'IDIQ (ceiling)' ELSE 'contract' END
           || CASE WHEN a.n_awardees > 1 THEN ' shared by ' || a.n_awardees ELSE '' END AS award_type,
       a.amount_headline AS headline, a.amount_obligated AS obligated, a.effective_amount AS effective,
       substr(a.raw_paragraph, 1, 160) AS description, a.url, a.list_date AS award_day, a.source_record_id AS record_id
FROM us_dow_awards a JOIN matches m ON m.record_id = a.source_record_id AND m.source = 'dow'
"""
USA_AWARDS_SQL = """
SELECT CAST(NULL AS VARCHAR), u.first_seen_utc, 'usaspending', u.recipient_name, m.ticker, u.awarding_agency,
       coalesce(u.award_category, '') || CASE WHEN u.modification_number NOT IN ('0', '') THEN ' mod ' || u.modification_number ELSE '' END,
       CAST(NULL AS DOUBLE), u.obligation, u.obligation, substr(u.description, 1, 160), u.url, u.action_date, u.source_record_id
FROM us_usaspending u JOIN matches m ON m.record_id = u.source_record_id AND m.source = 'usaspending'
"""
SAM_AWARDS_SQL = """
SELECT s.published_date, s.first_seen_utc, 'sam', s.awardee_name, m.ticker, s.agency, 'award notice',
       s.award_amount, CAST(NULL AS DOUBLE), s.award_amount, substr(s.title, 1, 160), s.url, s.award_date, s.source_record_id
FROM us_sam s JOIN matches m ON m.record_id = s.source_record_id AND m.source = 'sam'
"""


def us_awards_sql(cfg: Config) -> str | None:
    parts = [sql for t, sql in (("us_dow_awards", US_AWARDS_SQL), ("us_usaspending", USA_AWARDS_SQL),
                                ("us_sam", SAM_AWARDS_SQL)) if storage.has_table(cfg, t) and storage.has_table(cfg, "matches")]
    cols = ("published, first_seen, source, company, ticker, agency, award_type, headline, obligated, effective, "
            "description, url, award_day, record_id")
    return f"SELECT * FROM ({' UNION ALL '.join(parts)}) AS t({cols})" if parts else None


def award_rows(rows) -> list[list]:
    return [[r[0] or "", r[1], r[2], r[3], r[4], r[5], r[6], money(r[7]), money(r[8]), money(r[9]), r[10],
             f"[link]({r[11]})" if r[11] else ""] for r in rows]


AWARD_HEAD = ["Published", "First seen (UTC)", "Source", "Company", "Ticker", "Agency", "Type", "Headline",
              "Obligated", "Effective", "Description", "Record"]


def us_report(cfg: Config, since: str) -> str:
    con = storage.connect(cfg)
    runs = last_runs(con, cfg)
    prices_state = load_state(cfg, "prices")
    lines = ["# U.S. government awards to public companies: collection report", "",
             f"Written {storage.now_utc()} (UTC). Facts about collected data only.", ""]
    if prices_state.get("cap_message"):
        lines += [f"> **{prices_state['cap_message']}**", ""]
    st = datadir.check(cfg, create=False)
    if not st.ok:
        lines += [f"> **{st.message}**", ""]
    warnings = stale_warnings(con, cfg, runs, {"us": 2, "sec": 4, "prices": 3, "universe": 45})
    if storage.has_table(cfg, "us_dow_lists"):
        newest = con.execute("SELECT max(list_date) FROM us_dow_lists").fetchone()[0]
        gap = (date.today() - date.fromisoformat(newest)).days if newest else None
        # Five calendar days covers any long weekend; anything longer is unusual.
        if gap is not None and gap > 5 and not any(s <= date.today().isoformat() <= e for s, e in SHUTDOWNS):
            warnings.append(f"The newest Department of War list stored is from {newest} ({gap} days ago). "
                            f"war.gov may be blocking this computer, or its page layout changed: run.bat diagnose dow")
    lines += [f"> **WARNING: {w}**" for w in warnings] + ([""] if warnings else [])

    # Coverage
    lines += ["## Coverage", ""]
    cov = []
    us_run = runs.get("us", (None, None, "", 0, None))
    if storage.has_table(cfg, "us_dow_lists"):
        n, lo, hi = con.execute("SELECT count(DISTINCT article_id), min(list_date), max(list_date) FROM us_dow_lists").fetchone()
        dates = [r[0] for r in con.execute("SELECT DISTINCT list_date FROM us_dow_lists WHERE list_date IS NOT NULL").fetchall()]
        gaps = dow_gaps(dates)
        dstate = load_state(cfg, "dow")
        start = str(cfg.get("backfill.start_date", "2019-01-01"))
        pct = 100.0 if dstate.get("backfill_done") else min(99.0, 100 * (date.today() - date.fromisoformat(lo)).days /
                                                           max(1, (date.today() - date.fromisoformat(start)).days)) if lo else 0
        cov.append(["Department of War daily list", f"{lo} to {hi}", n, us_run[0] or "never",
                    f"weekdays without a list: {len(gaps['holiday'])} federal holidays, {len(gaps['shutdown'])} shutdown "
                    f"(2025-10-01 to 2025-11-12), {len(gaps['missing'])} missing", f"{pct:.0f}%"])
        missing = gaps["missing"]
    else:
        missing = []
    if storage.has_table(cfg, "us_usaspending"):
        n, lo, hi = con.execute("SELECT count(*), min(action_date), max(action_date) FROM us_usaspending").fetchone()
        ustate = load_state(cfg, "usaspending")
        cov.append(["USAspending transactions", f"{lo} to {hi} (action date)", n, us_run[0] or "never",
                    "DoD contract data is withheld by the source for 90 days",
                    f"{sum(1 for u in ustate.get('done_units', []) if u.endswith('|all'))} company searches done"])
    if storage.has_table(cfg, "us_sam"):
        n, lo, hi = con.execute("SELECT count(*), min(published_date), max(published_date) FROM us_sam").fetchone()
        cov.append(["SAM.gov award notices", f"{str(lo)[:10]} to {str(hi)[:10]}", n, us_run[0] or "never", "", ""])
    lines += table(["Source", "Collected range", "Records", "Last successful update (UTC)", "Gaps", "Backfill"], cov, "  r") + [""]
    if us_run[2]:
        lines += [f"Last `us` run: {cell(us_run[2], 600)}", ""]
    if missing:
        lines += [f"Weekdays with no list that are not a holiday or the shutdown ({len(missing)}): "
                  + ", ".join(missing[:60]) + (" ..." if len(missing) > 60 else ""), ""]

    sql = us_awards_sql(cfg)
    # New awards
    lines += [f"## New awards since the last report ({since or 'first report'})", ""]
    if sql:
        rows = con.execute(f"SELECT * FROM ({sql}) WHERE first_seen > ? ORDER BY first_seen DESC, effective DESC NULLS LAST "
                           f"LIMIT {MAX_NEW_ROWS + 1}", [since or ""]).fetchall()
        if len(rows) > MAX_NEW_ROWS:
            lines += [f"More than {MAX_NEW_ROWS} new rows (a backfill ran); showing the {MAX_NEW_ROWS} most recent. "
                      f"The full set is in the exports and the data tables.", ""]
        lines += table(AWARD_HEAD, award_rows(rows[:MAX_NEW_ROWS]), "       rrr") + [""]
        # Largest in 30 days
        cutoff = (date.today() - timedelta(days=30)).isoformat()
        rows = con.execute(f"SELECT * FROM ({sql}) WHERE award_day >= ? ORDER BY obligated DESC NULLS LAST, "
                           f"headline DESC NULLS LAST LIMIT 25", [cutoff]).fetchall()
        lines += ["## Largest awards in the last 30 days", "",
                  "Sorted by obligated amount, then headline amount. An IDIQ ceiling is a maximum, not money committed; "
                  "it can exceed a company's whole market value.", ""] + table(AWARD_HEAD, award_rows(rows), "       rrr") + [""]
    else:
        lines += ["No matched awards are stored yet.", ""]

    lines += health_section(con, cfg, "source NOT LIKE 'ca_%'")
    if storage.has_table(cfg, "us_dow_lists"):
        bad = con.execute("SELECT list_date, url FROM us_dow_lists WHERE n_paragraphs = 0 ORDER BY 1 DESC LIMIT 20").fetchall()
        if bad:
            lines += ["Lists where no award paragraph was recognised (possible parsing failure):", ""] + [
                f"- {d}: {u}" for d, u in bad] + [""]

    # SEC
    lines += ["## SEC EDGAR", ""]
    if storage.has_table(cfg, "sec_filings"):
        n_c, n_f, last = con.execute("SELECT count(DISTINCT ticker), count(*), max(filing_date) FROM sec_filings").fetchone()
        lines += [f"- Companies with a filing index: {n_c}; filings indexed: {n_f:,}; newest filing date: {last}"]
    if storage.has_table(cfg, "sec_shares"):
        n_c, oldest = con.execute("SELECT count(*), min(d) FROM (SELECT ticker, max(period_end) AS d FROM sec_shares GROUP BY 1)").fetchone()
        lines += [f"- Companies with share counts: {n_c}; oldest \"latest share-count date\" among them: {oldest}"]
    sec_state = load_state(cfg, "sec")
    none = sorted(t for t, r in sec_state.get("companies", {}).items() if r.get("no_share_data"))
    if none:
        lines += [f"- No XBRL share count at SEC for: {', '.join(none[:40])}"]
    if sec_state.get("missing_cik"):
        lines += [f"- No CIK known (add to reference\\cik_overrides.csv): {', '.join(sec_state['missing_cik'][:40])}"]
    if len(lines) and lines[-1] == "":
        lines += ["Nothing collected yet."]
    lines += [""]

    # Prices
    lines += ["## Prices (Alpaca)", ""]
    summ = prices_state.get("summary")
    if summ:
        qd = prices_state.get("quote_days", {})
        counts = {k: sum(1 for v in qd.values() if v == k) for k in ("done", "empty", "failed")}
        months = sum(len(r.get("months", [])) for r in prices_state.get("bars", {}).values())
        lines += [f"- Tickers covered: {summ.get('tickers')}; award events with a U.S. ticker: {summ.get('events')}",
                  f"- 1-minute bars: {months} ticker-months finished (plus the current month, kept up to date)",
                  f"- Tick-quote days: {counts['done']} done, {summ.get('quote_days_left')} queued, "
                  f"{counts['empty']} with no quotes, {counts['failed']} failed",
                  f"- Tick-trade days: {sum(1 for v in prices_state.get('trade_days', {}).values() if v == 'done')} done",
                  f"- Disk: {summ.get('disk_gb')} GB used of the {summ.get('cap_gb'):.0f} GB cap",
                  f"- Bytes per quote row on disk: {summ.get('bytes_per_quote_row')}",
                  f"- Last price run (UTC): {summ.get('updated_utc')}"]
        fails = prices_state.get("failures", {})
        if fails:
            lines += ["", f"Failed or delisted tickers ({len(fails)} items; these are survivorship gaps):", ""] + [
                f"- {k}: {cell(v, 160)}" for k, v in sorted(fails.items())[:60]]
    else:
        lines += ["Nothing collected yet."]
    lines += [""] + disk_section(cfg)
    return "\n".join(lines) + "\n"


# Canada ------------------------------------------------------------------------------------------
CA_TABLES = {"ca_canadabuys_awards": "CanadaBuys award notices", "ca_contract_history": "CanadaBuys contract history",
             "ca_proactive_contracts": "Proactive publication: contracts over $10,000",
             "ca_grants": "Proactive publication: grants and contributions"}


def ca_awards_sql(cfg: Config) -> str | None:
    parts = []
    for t in CA_TABLES:
        if not (storage.has_table(cfg, t) and storage.has_table(cfg, "matches")):
            continue
        if t == "ca_grants":
            parts.append(
                "SELECT CAST(NULL AS VARCHAR) AS published, c.first_seen_utc AS first_seen, 'ca_grants' AS source, "
                "c.recipient_legal_name AS company, m.ticker, c.department_en AS department, "
                "'grant/contribution ' || coalesce(c.agreement_type, '') AS award_type, c.value_cad AS value_cad, "
                "coalesce(c.title_en, c.description_en) AS description, c.agreement_start_date AS award_day, "
                "c.reference_number AS reference, c.source_record_id AS record_id "
                "FROM ca_grants c JOIN matches m ON m.record_id = c.source_record_id AND m.source = 'ca_grants'")
        else:
            parts.append(
                f"SELECT substr(c.published_date, 1, 10), c.first_seen_utc, '{t}', c.vendor_name, m.ticker, c.department_en, "
                f"CASE WHEN coalesce(c.amendment_number, '0') NOT IN ('0', '00', '000', '') OR c.instrument_type = 'A' "
                f"THEN 'amendment' ELSE 'contract' END, c.value_cad, coalesce(c.title_en, c.description_en), c.award_date, "
                f"c.reference_number, c.source_record_id FROM {t} c JOIN matches m ON m.record_id = c.source_record_id "
                f"AND m.source = '{t}'")
    cols = ("published, first_seen, source, company, ticker, department, award_type, value_cad, description, "
            "award_day, reference, record_id")
    return f"SELECT * FROM ({' UNION ALL '.join(parts)}) AS t({cols})" if parts else None


CA_HEAD = ["Published", "First seen (UTC)", "Source", "Company", "Ticker", "Department", "Type", "Value (CAD)",
           "Description", "Award date", "Reference"]


def ca_rows(rows) -> list[list]:
    return [[r[0] or "", r[1], r[2].replace("ca_", ""), r[3], r[4], r[5], r[6], money(r[7]), r[8], str(r[9] or "")[:10], r[10]]
            for r in rows]


def canada_report(cfg: Config, since: str) -> str:
    con = storage.connect(cfg)
    runs = last_runs(con, cfg)
    run = runs.get("canada", (None, None, "", 0, None))
    files = load_state(cfg, "canada").get("files", {})
    lines = ["# Canadian federal awards to public companies: collection report", "",
             f"Written {storage.now_utc()} (UTC). Facts about collected data only. Amounts are in CAD.", ""]
    st = datadir.check(cfg, create=False)
    if not st.ok:
        lines += [f"> **{st.message}**", ""]
    warnings = stale_warnings(con, cfg, runs, {"canada": 3})
    lines += [f"> **WARNING: {w}**" for w in warnings] + ([""] if warnings else [])
    lines += ["## Coverage", ""]
    cov = []
    date_col = {"ca_grants": "agreement_start_date"}
    for t, label in CA_TABLES.items():
        newest_file = max((f.get("last_modified") or "" for k, f in files.items()
                           if k.startswith({"ca_canadabuys_awards": "canadabuys_awards", "ca_contract_history": "contract_history",
                                            "ca_proactive_contracts": "proactive_contracts", "ca_grants": "grants"}[t])), default="")
        if storage.has_table(cfg, t):
            n, lo, hi = con.execute(f"SELECT count(*), min(substr({date_col.get(t, 'award_date')}, 1, 10)), "
                                    f"max(substr({date_col.get(t, 'award_date')}, 1, 10)) FROM {t}").fetchone()
            cov.append([label, f"{lo} to {hi}", n, run[0] or "never", newest_file])
        else:
            cov.append([label, "nothing stored yet", 0, run[0] or "never", newest_file])
    lines += table(["Source", "Award dates collected", "Records", "Last successful update (UTC)", "Source file dated"], cov, "  r") + [""]
    lines += ["Proactive publication is quarterly (a contract can appear 4 to 5 months after award) and carries no "
              "publication date; CanadaBuys files are refreshed by the source every morning.", ""]
    if run[2]:
        lines += [f"Last `canada` run: {cell(run[2], 600)}", ""]
    sql = ca_awards_sql(cfg)
    lines += [f"## New awards since the last report ({since or 'first report'})", ""]
    if sql:
        rows = con.execute(f"SELECT * FROM ({sql}) WHERE first_seen > ? ORDER BY first_seen DESC, value_cad DESC NULLS LAST "
                           f"LIMIT {MAX_NEW_ROWS + 1}", [since or ""]).fetchall()
        if len(rows) > MAX_NEW_ROWS:
            lines += [f"More than {MAX_NEW_ROWS} new rows (a backfill ran); showing the {MAX_NEW_ROWS} most recent.", ""]
        lines += table(CA_HEAD, ca_rows(rows[:MAX_NEW_ROWS]), "       r") + [""]
        cutoff = (date.today() - timedelta(days=30)).isoformat()
        rows = con.execute(f"SELECT * FROM ({sql}) WHERE substr(award_day, 1, 10) >= ? ORDER BY value_cad DESC NULLS LAST LIMIT 25",
                           [cutoff]).fetchall()
        lines += ["## Largest awards in the last 30 days", ""] + table(CA_HEAD, ca_rows(rows), "       r") + [""]
    else:
        lines += ["No matched awards are stored yet.", ""]
    lines += health_section(con, cfg, "source LIKE 'ca_%'")
    lines += ["TSX/TSXV-only companies have no price data yet (a later IBKR collector). Unmatched vendors with suggested "
              "tickers: `canada\\unmatched\\unmatched_recipients.md`.", ""]
    return "\n".join(lines) + "\n"


def run(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    st = load_state(cfg, "report")
    month = date.today().strftime("%Y-%m")
    paths = []
    for country, build in (("us", us_report), ("canada", canada_report)):
        text = build(cfg, st.get(f"{country}_last_utc", ""))
        for path in (cfg.reports / country / "latest.md", cfg.reports / country / "monthly" / f"{month}.md"):
            storage.atomic_write_text(path, text)
        paths.append(str(cfg.reports / country / "latest.md"))
        st[f"{country}_last_utc"] = run_ts or storage.now_utc()
    save_state(cfg, "report", st)
    log("  reports written: " + ", ".join(paths))
    return {"records_added": 0, "note": "reports written"}
