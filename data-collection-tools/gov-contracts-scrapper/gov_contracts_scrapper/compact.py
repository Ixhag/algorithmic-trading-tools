"""`run.bat compact`: merges many small files into few (also run weekly by the daily task).

- Award / SEC / log tables (<data_dir>/raw/<table>/): per-run files older than two days are
  merged into one file per month (same method as retail-scrapper).
- Prices: the per-run files under chart-data/bars_1min/_runs/<TICKER>/ and
  chart-data/quotes/_runs/<TICKER>/ are merged into <TICKER>/<YYYY>.parquet, sorted by time and
  with exact duplicate rows removed.

Always crash-safe: the merged file is written under a temporary name and row-counted before
it replaces anything, and the small files are deleted only after that. An unplugged drive
leaves either the old files or the new file, never half of each.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import duckdb

from . import storage
from .config import Config


def _list(files: list[Path]) -> str:
    return "[" + ",".join("'" + f.as_posix() + "'" for f in files) + "]"


def compact_table(cfg: Config, table: str, keep_days: float = 2, log=print) -> int:
    """Merge a raw table's per-run files into one per month. Returns files removed."""
    folder = cfg.raw / table
    cutoff = time.time() - keep_days * 86400
    by_month: dict[str, list[Path]] = {}
    for f in folder.glob("*.parquet"):
        if f.name.startswith("m_") or f.stat().st_mtime > cutoff:
            continue
        by_month.setdefault(f.name[:6], []).append(f)
    removed, con = 0, duckdb.connect()
    for month, files in sorted(by_month.items()):
        if len(files) < 2:
            continue
        n = len(list(folder.glob(f"m_{month}_*.parquet")))
        out = folder / f"m_{month}_{n:03d}.parquet"
        tmp = out.with_name(out.name + ".tmp")
        src = f"read_parquet({_list(files)}, union_by_name=true)"
        before = con.execute(f"SELECT count(*) FROM {src}").fetchone()[0]
        con.execute(f"COPY (SELECT * FROM {src}) TO '{tmp.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        after = con.execute(f"SELECT count(*) FROM read_parquet('{tmp.as_posix()}')").fetchone()[0]
        if after != before:
            tmp.unlink(missing_ok=True)
            log(f"  {table} {month}: row count mismatch ({before} vs {after}); left as is")
            continue
        os.replace(tmp, out)
        for f in files:
            f.unlink()
        removed += len(files)
        log(f"  {table} {month}: {len(files)} files -> 1 ({after:,} rows)")
    return removed


def compact_prices(cfg: Config, kind: str, level: int, log=print) -> int:
    """Merge chart-data/<kind>/_runs/<TICKER>/* into chart-data/<kind>/<TICKER>/<YYYY>.parquet."""
    base = cfg.prices / kind
    runs = base / "_runs"
    if not runs.exists():
        return 0
    removed, con = 0, duckdb.connect()
    # A year of quotes can be larger than memory: let DuckDB spill to the data drive.
    spill = cfg.cache / "tmp"
    spill.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET temp_directory = '{spill.as_posix()}'")
    con.execute("SET preserve_insertion_order = false")
    for tdir in sorted(p for p in runs.iterdir() if p.is_dir()):
        by_year: dict[str, list[Path]] = {}
        for f in tdir.glob("*.parquet"):
            by_year.setdefault(f.name[:4], []).append(f)       # file names start with the year
        for year, files in sorted(by_year.items()):
            if not year.isdigit():
                continue                                        # downloads requested by hand stay as they are
            out = base / tdir.name / f"{year}.parquet"
            sources = files + ([out] if out.exists() else [])
            src = f"read_parquet({_list(sources)}, union_by_name=true)"
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.name + ".tmp")
            try:
                expected = con.execute(f"SELECT count(*) FROM (SELECT DISTINCT * FROM {src})").fetchone()[0]
                con.execute(f"COPY (SELECT DISTINCT * FROM {src} ORDER BY t) TO '{tmp.as_posix()}' "
                            f"(FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL {int(level)})")
                written = con.execute(f"SELECT count(*) FROM read_parquet('{tmp.as_posix()}')").fetchone()[0]
            except duckdb.Error as e:
                tmp.unlink(missing_ok=True)
                log(f"  {kind} {tdir.name} {year}: could not merge ({e}); left as is")
                continue
            if written != expected:
                tmp.unlink(missing_ok=True)
                log(f"  {kind} {tdir.name} {year}: row count mismatch; left as is")
                continue
            os.replace(tmp, out)                                # the new file is in place first...
            for f in files:
                f.unlink()                                      # ...then the small ones go
            removed += len(files)
        if not any(tdir.iterdir()):
            tdir.rmdir()
    if removed:
        log(f"  {kind}: {removed} per-run files merged into per-ticker yearly files")
    return removed


def run(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    removed = 0
    for table in storage.SCHEMAS:
        if storage.has_table(cfg, table):
            removed += compact_table(cfg, table, log=log)
    removed += compact_prices(cfg, "bars_1min", int(cfg.get("prices.zstd_level_bars", 9)), log)
    removed += compact_prices(cfg, "quotes", int(cfg.get("prices.zstd_level_quotes", 12)), log)
    removed += compact_prices(cfg, "trades", int(cfg.get("prices.zstd_level_quotes", 12)), log)
    note = f"{removed} small files merged"
    log("  " + note)
    return {"records_added": 0, "note": note}
