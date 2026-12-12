"""Append-only Parquet storage, queried with DuckDB (same pattern as retail-scrapper).

Each table is a folder under <data_dir>/raw/<table>/ holding one Parquet file per run.
Nothing is overwritten, so every run's rows stay available. Files are written to a
temporary name and renamed, so an unplugged drive never leaves a half-written file.

Price tables (bars, quotes) are not here: they use a compact layout under
<data_dir>/chart-data/ (see prices.py).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pandas as pd

from .config import Config

# Every award row carries these, because when an award became public matters:
#   source            which collector wrote it
#   source_record_id  the source's own unique id for the row
#   first_seen_utc    when this tool first saw it (to the second)
#   published_date    when the source says it was published
_AWARD_HEAD = ["run_ts", "source", "source_record_id", "first_seen_utc", "published_date"]

_CA_CONTRACT = _AWARD_HEAD + [
    "reference_number", "procurement_number", "solicitation_number", "contract_number",
    "amendment_number", "award_date", "award_status", "vendor_name", "vendor_country",
    "vendor_standardized_name", "department_en", "department_fr", "title_en", "title_fr",
    "description_en", "description_fr",
    # value_cad: total contract value. notice_amount_cad: amount of this notice/amendment
    # (CanadaBuys). original_value_cad / amendment_value_cad: proactive publication.
    "value_cad", "notice_amount_cad", "original_value_cad", "amendment_value_cad", "currency",
    "gsin", "unspsc", "commodity_type", "instrument_type", "reporting_period", "row_hash",
    "file_name", "url",
]

# Columns each table is expected to carry. Missing columns are filled with None.
SCHEMAS: dict[str, list[str]] = {
    # Department of War daily contract lists (one row per list / per awardee per paragraph)
    "us_dow_lists": [
        "run_ts", "source", "list_date", "article_id", "url", "title", "published_date", "published_utc",
        "fetched_utc", "first_seen_utc", "n_paragraphs", "n_awards",
    ],
    "us_dow_awards": _AWARD_HEAD + [
        "published_utc", "list_date", "article_id", "url", "para_index", "awardee_index", "agency", "awardee",
        "awardee_location", "small_business", "contract_number", "contract_numbers",
        "amount_headline", "amount_obligated", "n_awardees", "effective_amount",
        "is_modification", "is_idiq", "is_multiple_award", "is_correction", "note_type",
        "corrects_record_id", "competition", "contracting_activity", "work_locations",
        "completion_date", "funding", "raw_paragraph",
    ],
    # USAspending.gov transaction rows (contracts, IDVs, grants, cooperative agreements)
    "us_usaspending": _AWARD_HEAD + [
        "action_date", "last_modified_date", "award_id", "piid_fain", "parent_piid",
        "award_type", "award_category", "action_type", "award_issued_date", "modification_number",
        "recipient_name",
        "recipient_uei", "parent_recipient_name", "parent_recipient_uei", "awarding_agency",
        "awarding_sub_agency", "funding_agency", "naics", "psc", "cfda", "obligation",
        "total_value", "potential_total_value", "pop_state", "pop_country", "description", "url",
    ],
    # USAspending award-level details (one row per award, fetched for larger awards)
    "us_usaspending_awards": [
        "run_ts", "award_id", "piid_fain", "fetched_utc", "date_signed", "last_modified_date", "total_obligation",
        "base_exercised_options", "potential_total_value", "recipient_name", "recipient_uei",
        "parent_recipient_name", "parent_recipient_uei", "description",
    ],
    # SAM.gov award notices
    "us_sam": _AWARD_HEAD + [
        "notice_id", "notice_type", "title", "solicitation_number", "award_number",
        "award_date", "award_amount", "awardee_name", "awardee_uei", "agency", "sub_agency",
        "naics", "psc", "url",
    ],
    # Canada (amounts in CAD; English and French kept as given)
    "ca_canadabuys_awards": _CA_CONTRACT,
    "ca_contract_history": _CA_CONTRACT,
    "ca_proactive_contracts": _CA_CONTRACT,
    "ca_grants": _AWARD_HEAD + [
        "reference_number", "amendment_number", "amendment_date", "agreement_type", "recipient_legal_name",
        "recipient_operating_name", "recipient_business_number", "recipient_country",
        "recipient_province", "department_en", "department_fr", "program_en", "program_fr",
        "title_en", "title_fr", "description_en", "description_fr", "value_cad",
        "agreement_start_date", "agreement_end_date", "naics", "row_hash", "file_name", "url",
    ],
    # Recipient -> public company
    "matches": [
        "run_ts", "source", "record_id", "ticker", "exchange", "country", "pattern",
        "matched_name", "matched_field",
    ],
    "unmatched_summary": ["run_ts", "source", "name", "count", "total_amount", "last_seen"],
    # SEC EDGAR
    "sec_universe": ["run_ts", "cik", "ticker", "name", "exchange", "source"],
    "sec_shares": [
        "run_ts", "cik", "ticker", "period_end", "val", "form", "filed", "accn", "fy", "fp",
        "frame", "source",
    ],
    "sec_filings": [
        "run_ts", "cik", "ticker", "accession", "form", "filing_date", "report_date",
        "acceptance_datetime", "items", "primary_document", "primary_doc_description",
        "size", "url",
    ],
    # Which days need tick quotes (see build prompt 7.2)
    "price_event_days": ["run_ts", "ticker", "day", "role", "event_id", "status"],
    # Housekeeping
    "fetch_log": ["run_ts", "source", "url", "status", "method", "ok", "note", "elapsed_ms", "bytes"],
    "run_log": [
        "run_ts", "command", "source", "started_utc", "finished_utc", "ok", "records_added", "note",
    ],
}

# Column types by name. Everything else is stored as text, so files from different runs
# always share a schema even when a column was empty in one of them.
FLOATS = {
    "amount_headline", "amount_obligated", "effective_amount", "obligation", "total_value",
    "potential_total_value", "award_amount", "value_cad", "original_value_cad",
    "amendment_value_cad", "notice_amount_cad", "total_amount", "val",
    "total_obligation", "base_exercised_options", "potential_total_value",
}
INTS = {
    "n_paragraphs", "n_awards", "para_index", "awardee_index", "n_awardees", "count", "cik",
    "status", "elapsed_ms", "bytes", "size", "records_added", "fy",
}
BOOLS = {
    "small_business", "is_modification", "is_idiq", "is_multiple_award", "is_correction", "ok",
}


# Price data lives under <data_dir>/prices in a compact layout (see prices.py). Prices are
# int64 in units of 1/10,000 dollar, timestamps int64 nanoseconds UTC.
PRICE_VIEWS = {"price_bars_1min": "bars_1min", "price_bars_daily": "bars_daily",
               "price_quotes": "quotes", "price_trades": "trades",
               "price_corporate_actions": "corporate_actions"}


# Columns that are text in one table although the name is numeric elsewhere.
TEXT_OVERRIDES = {"price_event_days": {"status"}}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _missing(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v))


# Crash-safe file writes -------------------------------------------------------
def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write to a temp file in the same folder, then rename over the target."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


# Tables -----------------------------------------------------------------------
def typed_frame(table: str, rows: list[dict], run_ts: str) -> pd.DataFrame:
    """Rows as a DataFrame with the table's columns in order and stable column types."""
    cols = SCHEMAS[table]
    df = pd.DataFrame(rows)
    for col in cols:
        if col not in df.columns:
            df[col] = None
    df = df[cols].copy()
    df["run_ts"] = df["run_ts"].map(lambda v: run_ts if _missing(v) or v == "" else str(v))
    text_here = TEXT_OVERRIDES.get(table, set())
    for col in cols:
        if col in text_here:
            df[col] = df[col].map(lambda v: None if _missing(v) else str(v)).astype("string")
        elif col in FLOATS:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
        elif col in INTS:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")
        elif col in BOOLS:
            df[col] = df[col].map(lambda v: None if _missing(v) else bool(v)).astype("boolean")
        else:
            df[col] = df[col].map(lambda v: None if _missing(v) else str(v)).astype("string")
    return df


def append(cfg: Config, table: str, rows: list[dict], run_ts: str) -> Path | None:
    """Write rows for one run as a new Parquet file. Returns the file path, or None if no rows."""
    if not rows:
        return None
    df = typed_frame(table, rows, run_ts)
    folder = cfg.raw / table
    folder.mkdir(parents=True, exist_ok=True)
    stamp = run_ts.replace(":", "").replace("-", "")
    # Several collectors may write in one run, so add a counter to keep names unique.
    n = len(list(folder.glob(f"{stamp}_*.parquet")))
    path = folder / f"{stamp}_{n:03d}.parquet"
    while path.exists():
        n += 1
        path = folder / f"{stamp}_{n:03d}.parquet"
    tmp = path.with_name(path.name + ".tmp")
    df.to_parquet(tmp, index=False, compression="zstd")
    os.replace(tmp, path)
    return path


def has_table(cfg: Config, table: str) -> bool:
    return any((cfg.raw / table).glob("*.parquet"))


def table_glob(cfg: Config, table: str) -> str:
    return (cfg.raw / table / "*.parquet").as_posix()


def connect(cfg: Config) -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB connection with a view per table that reads all of its Parquet files.

    The Parquet files themselves are never modified through this connection.
    """
    con = duckdb.connect()
    for table in SCHEMAS:
        if has_table(cfg, table):
            con.execute(f"CREATE VIEW {table} AS SELECT * FROM "
                        f"read_parquet('{table_glob(cfg, table)}', union_by_name=true)")
    if has_table(cfg, "sec_shares"):
        # Shares outstanding per company and date, without the double counting that comes
        # from the same date being reported in several filings (see sec.py).
        # known_from: the day the count was first filed. A backtest must only use a share
        # count on or after known_from, never from period_end (that would look into the future).
        con.execute("CREATE VIEW sec_shares_by_date AS SELECT cik, ticker, period_end, sum(val) AS shares, "
                    "count(*) AS n_classes, max(first_filed) AS known_from FROM (SELECT cik, ticker, period_end, val, "
                    "min(filed) AS first_filed FROM sec_shares GROUP BY cik, ticker, period_end, val) "
                    "GROUP BY cik, ticker, period_end")
    _latest_views(con, cfg)
    _link_views(con, cfg)
    for view, sub in PRICE_VIEWS.items():
        folder = cfg.prices / sub
        if folder.exists() and any(folder.rglob("*.parquet")):
            con.execute(f"CREATE VIEW {view} AS SELECT * FROM "
                        f"read_parquet('{(folder / '**' / '*.parquet').as_posix()}', union_by_name=true)")
    _event_views(con, cfg)
    return con


_KEY = "upper(regexp_replace({}, '[^A-Za-z0-9]', '', 'g'))"


def _latest_views(con, cfg: Config) -> None:
    """Views that make the data safe to total and to backtest on.

    Storage is append-only: when a source revises a record, the new version is stored next
    to the old one, so summing a raw table counts revised records twice. Each *_latest view
    keeps only the newest version of every record.

    us_usaspending_latest also has public_date_estimate. USAspending gives no publication
    date, and rows collected by the backfill were first seen years after they became
    public. The estimate is the earlier of (a) the day this tool first saw the row and
    (b) the action date plus the source's usual delay: 90 days for Department of Defense /
    War contracts (withheld by rule), 7 days for everything else. It is an estimate: use it,
    not action_date, as the earliest day a strategy could have known about the row.

    price_splits lists stock splits from the corporate actions, to adjust raw minute bars.
    """
    if has_table(cfg, "us_usaspending"):
        con.execute(
            "CREATE VIEW us_usaspending_latest AS SELECT * EXCLUDE (_rn), strftime(least("
            "try_cast(substr(first_seen_utc, 1, 10) AS DATE), try_cast(action_date AS DATE) + CASE WHEN "
            "award_category IN ('contracts', 'idvs') AND (awarding_agency ILIKE '%Department of Defense%' OR "
            "awarding_agency ILIKE '%Department of War%') THEN 90 ELSE 7 END), '%Y-%m-%d') AS public_date_estimate "
            "FROM (SELECT *, row_number() OVER (PARTITION BY award_id, modification_number, action_date, action_type "
            "ORDER BY first_seen_utc DESC) AS _rn FROM us_usaspending) WHERE _rn = 1")
    for table in ("ca_canadabuys_awards", "ca_contract_history", "ca_proactive_contracts", "ca_grants"):
        if has_table(cfg, table):
            con.execute(
                f"CREATE VIEW {table}_latest AS SELECT * EXCLUDE (_rn) FROM (SELECT *, row_number() OVER (PARTITION BY "
                f"reference_number, coalesce(amendment_number, '') ORDER BY first_seen_utc DESC) AS _rn FROM {table}) "
                f"WHERE _rn = 1")
    folder = cfg.prices / "corporate_actions"
    if folder.exists() and any(folder.rglob("*.parquet")):
        con.execute(
            f"CREATE VIEW price_splits AS SELECT DISTINCT ticker, ex_date, action_type, "
            f"try_cast(json_extract_string(record, '$.new_rate') AS DOUBLE) / "
            f"nullif(try_cast(json_extract_string(record, '$.old_rate') AS DOUBLE), 0) AS ratio "
            f"FROM read_parquet('{(folder / '**' / '*.parquet').as_posix()}', union_by_name=true) "
            f"WHERE action_type IN ('forward_splits', 'reverse_splits')")


def _link_views(con, cfg: Config) -> None:
    """Cross-source views. The same contract can appear first in the war.gov list (same
    day), later in SAM.gov and 90 days later in USAspending. Records are linked by contract
    number (dashes removed, upper case); the separate source rows are never merged away.

    contract_records   one row per source record: contract_key, source, record_id, public_date
    contracts_linked   one row per contract_key: first_public_source, first_public_date,
                       how many records each source has
    dow_corrections    CORRECTION paragraphs with the earlier award they correct
    """
    parts = []
    if has_table(cfg, "us_dow_awards"):
        parts.append(f"SELECT {_KEY.format('contract_number')} AS contract_key, 'dow' AS source, "
                     "source_record_id AS record_id, list_date AS public_date, first_seen_utc FROM us_dow_awards "
                     "WHERE contract_number IS NOT NULL AND NOT coalesce(is_correction, false)")
        con.execute(
            "CREATE VIEW dow_corrections AS SELECT c.source_record_id AS correction_id, c.list_date AS correction_date, "
            "c.awardee, c.contract_number, c.raw_paragraph AS correction_text, "
            "arg_max(a.source_record_id, a.list_date) AS corrects_record_id, max(a.list_date) AS corrected_list_date "
            f"FROM us_dow_awards c LEFT JOIN us_dow_awards a ON {_KEY.format('a.contract_number')} = "
            f"{_KEY.format('c.contract_number')} AND NOT coalesce(a.is_correction, false) AND a.list_date <= c.list_date "
            "AND a.awardee_index = c.awardee_index WHERE c.is_correction GROUP BY ALL")
    if has_table(cfg, "us_sam"):
        parts.append(f"SELECT {_KEY.format('award_number')}, 'sam', source_record_id, substr(published_date, 1, 10), "
                     "first_seen_utc FROM us_sam WHERE award_number IS NOT NULL")
    if has_table(cfg, "us_usaspending"):
        # USAspending gives no publication date: the day this tool first saw the row stands in.
        parts.append(f"SELECT {_KEY.format('piid_fain')}, 'usaspending', source_record_id, "
                     "substr(first_seen_utc, 1, 10), first_seen_utc FROM us_usaspending WHERE piid_fain IS NOT NULL")
    if not parts:
        return
    con.execute("CREATE VIEW contract_records(contract_key, source, record_id, public_date, first_seen_utc) AS "
                + " UNION ALL ".join(parts))
    con.execute(
        "CREATE VIEW contracts_linked AS SELECT contract_key, arg_min(source, public_date) AS first_public_source, "
        "min(public_date) AS first_public_date, count(*) FILTER (source = 'dow') AS n_dow, "
        "count(*) FILTER (source = 'sam') AS n_sam, count(*) FILTER (source = 'usaspending') AS n_usaspending, "
        "count(DISTINCT source) AS n_sources FROM contract_records WHERE contract_key <> '' GROUP BY contract_key")


def locked_connection(cfg: Config) -> duckdb.DuckDBPyConnection:
    """connect(), but able to read only inside the data folder and with its settings frozen.
    Used by the MCP server and by analysis scripts: a query cannot read other files on the
    computer (.env, documents) and cannot switch this protection off."""
    con = connect(cfg)
    con.execute(f"SET allowed_directories = ['{cfg.data_dir.resolve().as_posix()}']")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def _view_exists(con, name: str) -> bool:
    return bool(con.execute("SELECT count(*) FROM duckdb_views() WHERE view_name = ?", [name]).fetchone()[0])


def _event_views(con, cfg: Config) -> None:
    """award_events: one row per U.S. award to a listed company, ready for an event study.

    public_time_utc       the earliest moment the award could have been known.
                          dow: war.gov's posting time. usaspending: the earlier of the moment
                          this tool first saw the row and public_date_estimate at 20:00 Eastern.
                          sam: the earlier of first sight and the posting day at 20:00 Eastern.
    time_is_exact         true only for war.gov posting times (and rows seen live).
    first_tradable_utc    first moment after public_time_utc that the stock trades, extended
                          hours included (04:00 to 20:00 Eastern on trading days).
    first_regular_utc     the same for the regular session (09:30 to 16:00 Eastern).
    reaction_day          the trading day of first_regular_utc.
    results_8k_nearby     true when the company filed an 8-K with item 2.02 (results of
                          operations) within 3 days of the public time: the earnings move would
                          swamp the award's effect, so most event studies leave these out.
                          Empty until `run.bat sec` has run.

    Trading days come from the daily bars (the benchmark with the longest history), so the
    last three columns stay empty until `run.bat prices` has run. Corrections and "update"
    paragraphs are not events. Amounts: effective_amount for war.gov (headline divided among
    the awardees sharing it), the transaction obligation for USAspending.
    """
    parts = []
    et = "'America/New_York'"
    if has_table(cfg, "us_dow_awards") and has_table(cfg, "matches"):
        parts.append(
            "SELECT a.source_record_id AS event_id, 'dow' AS source, m.ticker, m.exchange, a.awardee AS company, "
            "a.effective_amount AS amount, a.amount_obligated AS obligated, a.amount_headline AS headline, "
            "coalesce(a.is_idiq, false) AS is_idiq, coalesce(a.is_modification, false) AS is_modification, a.n_awardees, "
            "a.contract_number, a.agency, "
            f"coalesce(try_cast(a.published_utc AS TIMESTAMPTZ), timezone({et}, CAST(a.list_date AS TIMESTAMP) + INTERVAL 17 HOUR)) "
            "AS public_time_utc, a.published_utc IS NOT NULL AS time_is_exact, try_cast(a.first_seen_utc AS TIMESTAMPTZ) AS first_seen_utc "
            "FROM us_dow_awards a JOIN matches m ON m.record_id = a.source_record_id AND m.source = 'dow' "
            "WHERE NOT coalesce(a.is_correction, false) AND coalesce(a.note_type, 'award') = 'award'")
    if _view_exists(con, "us_usaspending_latest") and has_table(cfg, "matches"):
        estimate = f"timezone({et}, CAST(u.public_date_estimate AS TIMESTAMP) + INTERVAL 20 HOUR)"
        seen = "try_cast(u.first_seen_utc AS TIMESTAMPTZ)"
        parts.append(
            "SELECT u.source_record_id, 'usaspending', m.ticker, m.exchange, u.recipient_name, u.obligation, u.obligation, "
            "CAST(NULL AS DOUBLE), u.award_category = 'idvs', coalesce(u.modification_number, '0') NOT IN ('0', ''), "
            "CAST(NULL AS BIGINT), u.piid_fain, u.awarding_agency, "
            f"least({seen}, {estimate}), {seen} < {estimate}, {seen} "
            "FROM us_usaspending_latest u JOIN matches m ON m.record_id = u.source_record_id AND m.source = 'usaspending' "
            "WHERE u.public_date_estimate IS NOT NULL")
    if has_table(cfg, "us_sam") and has_table(cfg, "matches"):
        posted = f"timezone({et}, CAST(try_cast(substr(s.published_date, 1, 10) AS DATE) AS TIMESTAMP) + INTERVAL 20 HOUR)"
        seen = "try_cast(s.first_seen_utc AS TIMESTAMPTZ)"
        parts.append(
            "SELECT s.source_record_id, 'sam', m.ticker, m.exchange, s.awardee_name, s.award_amount, CAST(NULL AS DOUBLE), "
            "s.award_amount, false, false, CAST(NULL AS BIGINT), s.award_number, s.agency, "
            f"least({seen}, {posted}), {seen} < {posted}, {seen} "
            "FROM us_sam s JOIN matches m ON m.record_id = s.source_record_id AND m.source = 'sam'")
    if not parts:
        return
    con.execute("CREATE VIEW award_events_base AS " + " UNION ALL ".join(parts))
    if not _view_exists(con, "price_bars_daily"):
        con.execute("CREATE VIEW award_events_timed AS SELECT *, CAST(NULL AS TIMESTAMPTZ) AS first_tradable_utc, "
                    "CAST(NULL AS TIMESTAMPTZ) AS first_regular_utc, CAST(NULL AS DATE) AS reaction_day FROM award_events_base")
        _earnings_flag(con, cfg)
        return
    con.execute(
        "CREATE VIEW trading_days AS SELECT DISTINCT CAST(timezone(" + et + ", make_timestamptz(t // 1000)) AS DATE) AS day "
        "FROM price_bars_daily WHERE ticker = (SELECT ticker FROM price_bars_daily GROUP BY 1 ORDER BY count(*) DESC LIMIT 1)")
    con.execute(
        "CREATE VIEW trading_sessions AS SELECT day, "
        f"timezone({et}, CAST(day AS TIMESTAMP) + INTERVAL 4 HOUR) AS ext_open, timezone({et}, CAST(day AS TIMESTAMP) + INTERVAL 20 HOUR) AS ext_close, "
        f"timezone({et}, CAST(day AS TIMESTAMP) + INTERVAL '9 hours 30 minutes') AS reg_open, "
        f"timezone({et}, CAST(day AS TIMESTAMP) + INTERVAL 16 HOUR) AS reg_close FROM trading_days")
    # The first session that has not ended yet at the public time; tradable from the later of
    # the public time and that session's open.
    con.execute(
        "CREATE VIEW award_events_timed AS SELECT e.*, greatest(e.public_time_utc, x.ext_open) AS first_tradable_utc, "
        "greatest(e.public_time_utc, r.reg_open) AS first_regular_utc, r.day AS reaction_day FROM award_events_base e "
        "ASOF LEFT JOIN trading_sessions x ON x.ext_close > e.public_time_utc "
        "ASOF LEFT JOIN trading_sessions r ON r.reg_close > e.public_time_utc")
    _earnings_flag(con, cfg)


def _earnings_flag(con, cfg: Config) -> None:
    if not has_table(cfg, "sec_filings"):
        con.execute("CREATE VIEW award_events AS SELECT *, CAST(NULL AS BOOLEAN) AS results_8k_nearby FROM award_events_timed")
        return
    con.execute(
        "CREATE VIEW award_events AS SELECT e.*, EXISTS (SELECT 1 FROM sec_filings f WHERE f.ticker = e.ticker "
        "AND f.form LIKE '8-K%' AND f.items LIKE '%2.02%' AND try_cast(f.filing_date AS DATE) BETWEEN "
        "CAST(timezone('America/New_York', e.public_time_utc) AS DATE) - 3 AND "
        "CAST(timezone('America/New_York', e.public_time_utc) AS DATE) + 3) AS results_8k_nearby "
        "FROM award_events_timed e")


def existing_ids(cfg: Config, table: str, column: str = "source_record_id",
                 where: str = "") -> set[str]:
    """Ids already stored in a table, for deduplication before appending."""
    if not has_table(cfg, table):
        return set()
    # Reads just this table; connect() would set up every view for a one-column lookup.
    sql = (f"SELECT DISTINCT {column} FROM read_parquet('{table_glob(cfg, table)}', union_by_name=true)"
           + (f" WHERE {where}" if where else ""))
    return {r[0] for r in duckdb.connect().execute(sql).fetchall() if r[0] is not None}


def disk_usage(folder: Path) -> int:
    """Bytes used by all files under a folder."""
    total = 0
    if folder.exists():
        for p in folder.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
    return total
