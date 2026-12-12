"""`run.bat verify`: checks the stored data and says plainly what is wrong.

Worth running after the drive was unplugged, after a crash, or before trusting the data
for a study. It only removes one kind of thing by itself: temporary files left behind by
an interrupted write (older than an hour). Everything else is reported, never changed.

Checks:
- leftover temporary files
- Parquet files that cannot be opened (tables and prices)
- the same record stored twice in an award table
- matches that point to no stored award, and stored awards with no match
- Department of War lists marked as fetched whose cached article is missing
- quote days marked as done whose file is missing
- contractor_map.csv: rows that cannot be used, dates that are not YYYY-MM or YYYY-MM-DD,
  and windows that end before they start
- daily prices that start well after 2018 for a ticker with no active_from date (the company
  listed later, so earlier awards under that name may belong to a private firm or to an older
  company that used the same ticker)
- one-day moves in the split-adjusted daily close bigger than -60% / +150%: usually a split that
  is missing from the adjustment, sometimes a real crash; check before using those days
"""

from __future__ import annotations

import re
import time

import pandas as pd

import duckdb
import pyarrow.parquet as pq

from . import matching, rawcache, storage
from .config import Config
from .state import load_state

AWARD_TABLES = ("us_dow_awards", "us_usaspending", "us_sam", "ca_canadabuys_awards", "ca_contract_history",
                "ca_proactive_contracts", "ca_grants")


def _unreadable(files) -> list[str]:
    bad = []
    for f in files:
        try:
            pq.read_metadata(f)
        except Exception:                      # noqa: BLE001 - any failure to open counts
            bad.append(str(f))
    return bad


def run(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    problems: list[str] = []

    stale = [p for p in cfg.data_dir.rglob("*.tmp") if time.time() - p.stat().st_mtime > 3600]
    for p in stale:
        p.unlink(missing_ok=True)
    log(f"  temporary files left by interrupted writes: {len(stale)} removed")

    raw_files = list(cfg.raw.rglob("*.parquet"))
    price_files = list(cfg.prices.rglob("*.parquet"))
    bad = _unreadable(raw_files) + _unreadable(price_files)
    log(f"  Parquet files checked: {len(raw_files):,} table files, {len(price_files):,} price files; {len(bad)} unreadable")
    for f in bad[:20]:
        problems.append(f"unreadable file: {f}")
    if bad:
        log("  An unreadable file is usually a write cut off by an unplugged drive. Move it out of the data "
            "folder; the next run downloads that piece again (run.bat rematch for award tables).")
        return _finish(problems, log)            # the checks below would fail on a broken file

    con = duckdb.connect()
    ids = []
    for t in AWARD_TABLES:
        if not storage.has_table(cfg, t):
            continue
        src = f"read_parquet('{storage.table_glob(cfg, t)}', union_by_name=true)"
        n, distinct = con.execute(f"SELECT count(*), count(DISTINCT source_record_id) FROM {src}").fetchone()
        log(f"  {t}: {n:,} rows")
        if n != distinct:
            problems.append(f"{t}: {n - distinct:,} rows share a record id with another row (stored twice)")
        ids.append(f"SELECT source_record_id AS id, '{t}' AS t FROM {src}")
    if ids and storage.has_table(cfg, "matches"):
        m = f"read_parquet('{storage.table_glob(cfg, 'matches')}', union_by_name=true)"
        awards = " UNION ALL ".join(ids)
        orphans = con.execute(f"SELECT count(*) FROM {m} WHERE record_id NOT IN (SELECT id FROM ({awards}))").fetchone()[0]
        unmatched = con.execute(f"SELECT count(*) FROM ({awards}) WHERE id NOT IN (SELECT record_id FROM {m})").fetchone()[0]
        double = con.execute(f"SELECT count(*) FROM (SELECT record_id FROM {m} GROUP BY source, record_id HAVING count(*) > 1)").fetchone()[0]
        for n, text in ((orphans, "matches point to no stored award"), (unmatched, "stored awards have no match row"),
                        (double, "records have more than one match row (joins would double count them)")):
            if n:
                problems.append(f"{n:,} {text}")

    lists = load_state(cfg, "dow").get("lists", {})
    cached = {k.rsplit("/", 1)[-1].split(".")[0] for k in rawcache.keys(cfg, "dow")}
    missing = [a for a, item in lists.items() if item.get("status") == "done" and a not in cached]
    if missing:
        problems.append(f"{len(missing)} Department of War lists are marked fetched but their cached article is missing "
                        f"(for example article {missing[0]}); rematch cannot re-read them")

    lost = []
    for key, status in load_state(cfg, "prices").get("quote_days", {}).items():
        if status != "done":
            continue
        ticker, day = key.split("|")
        if not (cfg.prices / "quotes" / "_runs" / ticker / f"{day}.parquet").exists() \
                and not (cfg.prices / "quotes" / ticker / f"{day[:4]}.parquet").exists():
            lost.append(key)
    if lost:
        problems.append(f"{len(lost)} quote days are marked done but have no file (for example {lost[0]})")
    problems += check_map(cfg, log)
    problems += check_daily_prices(cfg, log)
    return _finish(problems, log)


DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")
BIG_DROP, BIG_RISE = 0.40, 2.50          # close / previous close outside this range is flagged


def check_map(cfg: Config, log=print) -> list[str]:
    rules, problems = matching.load_rules(cfg)
    problems = [f"contractor_map.csv {p}" for p in problems]
    for r in rules:
        for name, value in (("active_from", r.active_from), ("active_to", r.active_to)):
            if value and not DATE.match(value):
                problems.append(f"contractor_map.csv {r.ticker}: {name} {value!r} is not YYYY-MM or YYYY-MM-DD")
        if r.active_from and r.active_to and r.active_from[:len(r.active_to)] > r.active_to:
            problems.append(f"contractor_map.csv {r.ticker}: active_from {r.active_from} is after active_to {r.active_to}")
    log(f"  contractor_map.csv: {len(rules)} rows checked")
    return problems


def check_daily_prices(cfg: Config, log=print) -> list[str]:
    folder = cfg.prices / "bars_daily"
    files = sorted(folder.glob("*.parquet")) if folder.exists() else []
    if not files:
        return []
    rules, _ = matching.load_rules(cfg)
    has_from = {r.ticker for r in rules if r.active_from}
    mapped = {r.ticker for r in rules}
    start = pd.Timestamp(str(cfg.get("prices.daily_start", "2018-01-01")), tz="UTC")
    problems, jumps = [], 0
    for f in files:
        ticker = f.stem
        df = pq.read_table(f, columns=["t", "ac"] if "ac" in pq.read_schema(f).names else ["t", "c"]).to_pandas()
        if df.empty:
            continue
        df.columns = ["t", "close"]
        df = df.sort_values("t")
        first = pd.Timestamp(df["t"].iloc[0])
        first = first.tz_localize("UTC") if first.tzinfo is None else first
        if ticker in mapped and ticker not in has_from and first - start > pd.Timedelta(days=45):
            problems.append(f"{ticker}: prices start {first.date()} but contractor_map.csv has no active_from; "
                            "awards before that date are matched to it (set active_from to the listing date)")
        ratio = df["close"] / df["close"].shift(1)
        bad = df[(ratio < BIG_DROP) | (ratio > BIG_RISE)]
        for _, row in bad.head(3).iterrows():
            jumps += 1
            problems.append(f"{ticker}: split-adjusted close moved {ratio[row.name] - 1:+.0%} on "
                            f"{pd.Timestamp(row['t']).date()} (missing split adjustment, or a real move: check)")
    log(f"  daily price files checked for late listings and one-day jumps: {len(files):,}; {jumps} jumps")
    return problems


def _finish(problems: list[str], log) -> dict:
    for p in problems:
        log(f"  PROBLEM: {p}")
    log("  RESULT: " + ("no problems found" if not problems else f"{len(problems)} problem(s), listed above"))
    return {"records_added": 0, "note": "; ".join(problems)[:1000] or "no problems found", "failed": bool(problems)}
