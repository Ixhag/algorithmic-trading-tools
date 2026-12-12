"""`run.bat export`: tidy CSV + Parquet files per country in <data_dir>/exports/, plus the
data dictionary exports/README.md (every column, units, currency, meaning)."""

from __future__ import annotations

from . import storage
from .config import Config
from .report import ca_awards_sql, us_awards_sql

README = """# Exports: data dictionary

Written by `run.bat export`. One tidy file per country, as CSV and Parquet. Only awards to
publicly listed companies are in the data.

## us_awards.csv / us_awards.parquet (amounts in USD)

| Column | Meaning |
|---|---|
| published | When the source says it was published. war.gov: posting time, Eastern, e.g. 2026-11-13T17:02:16. Empty for USAspending (the source gives none). |
| first_seen | When this tool first saw the record (UTC, to the second). |
| source | dow = Department of War daily list (same day, $7.5M and up); usaspending = USAspending.gov transaction (DoD contracts appear after 90 days); sam = SAM.gov award notice. |
| company | Awardee / recipient name as the source wrote it. |
| ticker | Matched ticker from reference\\\\contractor_map.csv. |
| agency | war.gov: the heading the award sits under (ARMY, NAVY ...). USAspending: awarding agency. |
| award_type | contract, modification, IDIQ (ceiling), correction, update; "shared by N" for multi-award lists. USAspending: contracts / idvs / grants and the modification number. |
| headline | war.gov: the first dollar amount of the paragraph. For an IDIQ this is a ceiling (a maximum), not money committed. |
| obligated | war.gov: amount obligated at the time of award (0 = "no funds obligated"; empty = not stated). USAspending: the transaction's obligation (can be negative: a de-obligation). |
| effective | headline divided by the number of awardees sharing it (or the awardee's own amount where the list gives one). |
| description | Start of the award paragraph / transaction description. |
| url | Link to the source record. |
| award_day | war.gov: the list's date. USAspending: action date. SAM: award date. |
| record_id | The record's id in the data tables (us_dow_awards.source_record_id, ...). |
| first_public_source, first_public_date | From the cross-source link by contract number: which source showed this contract first, and when. |

## canada_awards.csv / canada_awards.parquet (amounts in CAD)

| Column | Meaning |
|---|---|
| published | CanadaBuys publication date. Empty for proactive publication (quarterly files carry no date). |
| first_seen | When this tool first saw the row, or saw it changed (UTC). |
| source | ca_canadabuys_awards, ca_contract_history, ca_proactive_contracts, ca_grants. |
| company | Vendor / recipient legal name. |
| ticker | Matched ticker (TSX/TSXV tickers as TMX prints them; U.S. tickers for cross-listed and U.S. parents). |
| department | Contracting department (English). |
| award_type | contract, amendment, or grant/contribution with the agreement type. |
| value_cad | Total contract / agreement value in CAD. |
| description, award_day, reference, record_id | Title or description; award or agreement start date; the source's reference number; id in the data tables. |

## Price data (not exported: query it in place)

Under `chart-data\\\\`, readable through the DuckDB views `price_bars_1min`, `price_bars_daily`,
`price_quotes`, `price_trades`, `price_corporate_actions`.

- **Prices are int64 in units of 1/10,000 dollar.** Divide by 10000.0 for dollars.
- **`t` is int64 nanoseconds since 1970-01-01 UTC.**
- Bars: t, o, h, l, c, v (volume), n (trade count), vw (volume-weighted price). Raw, unadjusted prices.
  Daily bars also have ao, ah, al, ac, av: split-adjusted.
- Quotes: t, bp (bid price), bsz (bid size, round lots as Alpaca reports), ap, asz, bx / ax (exchange codes),
  conditions, tape. Every bid/ask change, 04:00 to 20:00 Eastern.
- `price_event_days`: ticker, day, role (event, event_next, control, control_next, requested), event_id, status.

Example: the bid/ask spread in cents, minute by minute, for one ticker and day, in Eastern time:

```sql
SELECT date_trunc('minute', make_timestamptz(t // 1000) AT TIME ZONE 'America/New_York') AS minute_et,
       avg(ap - bp) / 100.0 AS avg_spread_cents, count(*) AS quote_updates
FROM price_quotes
WHERE ticker = 'KTOS'
  AND t >= epoch_ns(TIMESTAMPTZ '2026-09-10 04:00:00-04') AND t < epoch_ns(TIMESTAMPTZ '2026-09-10 20:00:00-04')
  AND ap > 0 AND bp > 0
GROUP BY 1 ORDER BY 1;
```

Trades (`price_trades`, event day and next trading day): t, p (price), s (size), x (exchange),
conditions, tape.

## us_award_events.csv / .parquet: one row per award, ready for an event study

Same as the view `award_events`. Columns: event_id, source, ticker, exchange, company,
amount (war.gov: effective amount; USAspending: obligation), obligated, headline, is_idiq,
is_modification, n_awardees, contract_number, agency, **public_time_utc** (earliest moment
the award could have been known), time_is_exact (true for war.gov posting times and rows
this tool saw live), first_seen_utc, **first_tradable_utc** (first moment the stock trades
after that, extended hours 04:00 to 20:00 Eastern included), **first_regular_utc** (same for
the 09:30 to 16:00 session), reaction_day and results_8k_nearby (an earnings 8-K, item 2.02,
filed within 3 days: usually left out of an event study). Corrections and "update"
paragraphs are not events. The trading-time columns are empty until prices have been collected.

## Using the data in a backtest without looking into the future

| Use this | Not this | Why |
|---|---|---|
| `award_events.public_time_utc` / `first_tradable_utc` | building event times by hand | One table with the right time for every source and the first moment each event could be traded. |
| `us_dow_awards.published_utc` | `list_date` alone | The list is posted about 5 p.m. Eastern, after the close. `published_utc` is war.gov's own posting time in UTC, directly comparable with price timestamps `t`. For lists collected live, `first_seen_utc` shows how soon this tool saw it. |
| `us_usaspending_latest.public_date_estimate` | `action_date` | USAspending gives no publication date and Department of Defense contracts are withheld for 90 days. The estimate is the earlier of the day this tool first saw the row and action date + 90 days (DoD contracts) or + 7 days (others). It is an estimate. |
| `sec_shares_by_date.known_from` | `period_end` | A share count for June 30 is filed in August. It may only be used from the filing day. |
| `sec_filings.acceptance_datetime` | `filing_date` | Exact time the filing became public. |
| `*_latest` views | raw tables, for totals | Storage is append-only: a revised record is stored next to the old one, so summing a raw table counts it twice. |
| `effective_amount`, `amount_obligated` | `amount_headline` | A headline can be an IDIQ ceiling shared by several companies. |
| `contractor_map.csv` `active_from` / `active_to` | today's ticker | Awards are mapped to the ticker that was listed at the time. |
| raw bars + `price_splits` | daily `a*` columns for intraday work | Minute bars and quotes are raw. Daily split-adjusted columns are rebuilt in full every day. |

Corrections (`is_correction`) and "update" paragraphs are stored but are not price events.
Delisted tickers may have no prices: the report lists them, and leaving them out biases
results towards survivors.

Share counts: use the view `sec_shares_by_date` (one number per company and date). Summing
`sec_shares.val` directly double-counts, because the same date is reported in several filings.
"""


def run(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    con = storage.connect(cfg)
    out = cfg.exports
    out.mkdir(parents=True, exist_ok=True)
    written, rows = [], 0
    linked = bool(con.execute("SELECT count(*) FROM duckdb_views() WHERE view_name = 'contracts_linked'").fetchone()[0])
    for name, sql in (("us_awards", us_awards_sql(cfg)), ("canada_awards", ca_awards_sql(cfg))):
        if not sql:
            continue
        if name == "us_awards" and linked:
            sql = (f"SELECT a.*, l.first_public_source, l.first_public_date FROM ({sql}) a "
                   f"LEFT JOIN contract_records r ON r.record_id = a.record_id "
                   f"LEFT JOIN contracts_linked l ON l.contract_key = r.contract_key")
        order = "award_day DESC, first_seen DESC"
        for ext, opts in (("csv", "(FORMAT CSV, HEADER)"), ("parquet", "(FORMAT PARQUET, COMPRESSION ZSTD)")):
            path = out / f"{name}.{ext}"
            tmp = path.with_name(path.name + ".tmp")
            con.execute(f"COPY (SELECT * FROM ({sql}) ORDER BY {order}) TO '{tmp.as_posix()}' {opts}")
            tmp.replace(path)
            written.append(path.name)
        rows += con.execute(f"SELECT count(*) FROM ({sql})").fetchone()[0]
    if con.execute("SELECT count(*) FROM duckdb_views() WHERE view_name = 'award_events'").fetchone()[0]:
        for ext, opts in (("csv", "(FORMAT CSV, HEADER)"), ("parquet", "(FORMAT PARQUET, COMPRESSION ZSTD)")):
            path = out / f"us_award_events.{ext}"
            tmp = path.with_name(path.name + ".tmp")
            con.execute(f"COPY (SELECT * FROM award_events ORDER BY public_time_utc DESC) TO '{tmp.as_posix()}' {opts}")
            tmp.replace(path)
            written.append(path.name)
    storage.atomic_write_text(out / "README.md", README)
    note = f"{rows:,} award rows exported to {out} ({', '.join(written) or 'no award data yet'}; README.md)"
    log("  " + note)
    return {"records_added": 0, "note": note}
