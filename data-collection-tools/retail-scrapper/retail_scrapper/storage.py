"""Append-only Parquet storage, queried with DuckDB.

Each table is a folder under data/raw/<table>/ holding one Parquet file per run.
Nothing is overwritten, so every run's snapshot stays available for history.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pandas as pd

from .config import RAW

# Columns each table is expected to carry. Missing columns are filled with None.
SCHEMAS: dict[str, list[str]] = {
    "products": [
        "run_ts", "retailer", "ticker", "brand", "product_id", "url", "title",
        "upc", "price", "list_price", "currency", "in_stock", "rating", "review_count",
        "rank", "rank_category", "bought_recently", "source", "loves", "oos_share",
        # share of ratings at each star level, 0-100 (Amazon's histogram): lets the report work
        # out the average star of the ratings ADDED between two snapshots
        "pct_5", "pct_4", "pct_3", "pct_2", "pct_1",
    ],
    "reviews": [
        "run_ts", "retailer", "ticker", "brand", "product_id", "review_id", "review_date",
        "rating", "title", "body", "verified", "incentivized", "syndicated_from", "helpful_votes",
    ],
    "fetch_log": ["run_ts", "retailer", "url", "status", "method", "ok", "note"],
}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append(table: str, rows: list[dict], run_ts: str) -> Path | None:
    """Write rows for one run as a new Parquet file. Returns the file path, or None if no rows."""
    if not rows:
        return None
    cols = SCHEMAS[table]
    df = pd.DataFrame(rows)
    for col in cols:
        if col not in df.columns:
            df[col] = None
    df = df[cols]
    df["run_ts"] = df["run_ts"].where(df["run_ts"].notna() & (df["run_ts"] != ""), run_ts)
    folder = RAW / table
    folder.mkdir(parents=True, exist_ok=True)
    stamp = run_ts.replace(":", "").replace("-", "")
    # Store everything as strings except clearly numeric columns, so files from
    # different runs always share a schema even when a column was empty.
    numeric = {"price", "list_price", "rating", "review_count", "rank", "helpful_votes", "status", "loves", "oos_share",
               "pct_5", "pct_4", "pct_3", "pct_2", "pct_1"}
    for col in df.columns:
        if col in numeric:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        elif col in {"in_stock", "verified", "incentivized", "ok"}:
            df[col] = df[col].map(lambda v: None if v is None or (isinstance(v, float) and pd.isna(v)) else bool(v))
        else:
            df[col] = df[col].map(lambda v: None if v is None or (isinstance(v, float) and pd.isna(v)) else str(v))
    with _append_lock:
        # Several collectors write in one run, so a counter keeps names unique. It continues
        # from the highest number present, not the number of files: `compact` removes a long
        # run's older files while it is still writing, and counting would then hand out a
        # number that is still in use and overwrite that file.
        nums = [int(p.stem.rsplit("_", 1)[1]) for p in folder.glob(f"{stamp}_*.parquet")
                if p.stem.rsplit("_", 1)[1].isdigit()]
        path = folder / f"{stamp}_{(max(nums) + 1 if nums else 0):03d}.parquet"
        # Written under another name first, so a report reading the folder meanwhile never
        # sees half a file.
        tmp = path.with_name(path.name + ".tmp")
        df.to_parquet(tmp, index=False)
        tmp.replace(path)
    return path


_append_lock = threading.Lock()


def has_table(table: str) -> bool:
    return any((RAW / table).glob("*.parquet"))


def connect() -> duckdb.DuckDBPyConnection:
    """DuckDB connection with a view per table that reads all of its Parquet files."""
    con = duckdb.connect()
    for table in SCHEMAS:
        if has_table(table):
            glob = (RAW / table / "*.parquet").as_posix()
            con.execute(
                f"CREATE VIEW {table} AS SELECT * FROM read_parquet('{glob}', union_by_name=true)"
            )
    from .prices import CA_FILE, DAILY   # stock prices (chart-data), see prices.py
    if any(DAILY.glob("*.parquet")):
        con.execute(f"CREATE VIEW price_daily AS SELECT * FROM read_parquet('{(DAILY / '*.parquet').as_posix()}', "
                    "union_by_name=true)")
        con.execute("CREATE VIEW price_returns AS SELECT date, ticker, close_adj, "
                    "close_adj / lag(close_adj) OVER (PARTITION BY ticker ORDER BY date) - 1 AS ret "
                    "FROM price_daily")
    from .prices import MINUTE, SCALE
    if any(MINUTE.glob("*/*.parquet")):
        con.execute(f"CREATE VIEW price_bars_1min AS SELECT CAST(ticker AS VARCHAR) AS ticker, t, "
                    f"timezone('America/New_York', to_timestamp(t / 1e9)) AS ts_et, "
                    f"o / {SCALE} AS o, h / {SCALE} AS h, l / {SCALE} AS l, c / {SCALE} AS c, v, n, "
                    f"vw / {SCALE} AS vw FROM read_parquet('{(MINUTE / '*' / '*.parquet').as_posix()}')")
    if CA_FILE.exists():
        con.execute(f"CREATE VIEW corporate_actions AS SELECT * FROM read_parquet('{CA_FILE.as_posix()}')")
    return con


def compact(table: str, keep_days: int = 2, log=print) -> int:
    """Merge a table's many small per-run files into one file per month.

    A long first pass writes a file every 500 products (thousands of files), and every report
    opens all of them. Files newer than `keep_days` are left alone (a run may still be
    writing). The merged file is written and row-counted before the originals are deleted.
    Returns the number of files removed."""
    import time

    folder = RAW / table
    cutoff = time.time() - keep_days * 86400
    by_month: dict[str, list[Path]] = {}
    for f in folder.glob("*.parquet"):
        if f.name.startswith("m_") or f.stat().st_mtime > cutoff:
            continue
        by_month.setdefault(f.name[:6], []).append(f)
    removed = 0
    con = duckdb.connect()
    for month, files in sorted(by_month.items()):
        if len(files) < 2:
            continue
        n = len(list(folder.glob(f"m_{month}_*.parquet")))
        out = folder / f"m_{month}_{n:03d}.parquet"
        tmp = out.with_suffix(".tmp")
        src = "[" + ",".join("'" + f.as_posix() + "'" for f in files) + "]"
        before = con.execute(f"SELECT count(*) FROM read_parquet({src}, union_by_name=true)").fetchone()[0]
        con.execute(f"COPY (SELECT * FROM read_parquet({src}, union_by_name=true)) "
                    f"TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        after = con.execute(f"SELECT count(*) FROM read_parquet('{tmp.as_posix()}')").fetchone()[0]
        if after != before:
            tmp.unlink(missing_ok=True)
            log(f"  {table} {month}: row count mismatch ({before} vs {after}); left as is")
            continue
        tmp.replace(out)
        for f in files:
            f.unlink()
        removed += len(files)
        log(f"  {table} {month}: {len(files)} files -> 1 ({after:,} rows)")
    return removed


def tidy(keep_logs: int = 30, debug_days: int = 14, diagnose_keep: int = 10, log=print) -> int:
    """Delete old run leftovers so they can't fill the disk: collection logs beyond the newest
    `keep_logs`, blocked-page copies older than `debug_days`, and all but the newest
    `diagnose_keep` diagnose folders. Collected data (data/raw) is never touched. Returns the
    number of files removed."""
    import shutil
    import time

    from .config import DEBUG, LOGS

    removed = 0
    logs = sorted(LOGS.glob("collect_*.log"), key=lambda f: f.stat().st_mtime, reverse=True)
    for f in logs[keep_logs:]:
        f.unlink(missing_ok=True)
        removed += 1
    cutoff = time.time() - debug_days * 86400
    for f in DEBUG.glob("*.html"):
        if f.stat().st_mtime < cutoff:
            f.unlink(missing_ok=True)
            removed += 1
    runs = sorted((d for d in DEBUG.glob("diagnose_*") if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)
    for d in runs[diagnose_keep:]:
        removed += sum(1 for _ in d.iterdir())
        shutil.rmtree(d, ignore_errors=True)
    if removed:
        log(f"Tidied {removed} old log/debug files.")
    return removed


def disk_use() -> str:
    """Size of the collected data (data/raw), e.g. '1.4 GB'. Stock prices: prices_disk_use()."""
    return _size(sum(f.stat().st_size for f in RAW.rglob("*.parquet")))


def prices_disk_use() -> str:
    from .prices import PRICES, folder_bytes

    return _size(folder_bytes(PRICES))


def _size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"
