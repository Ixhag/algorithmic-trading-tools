"""Command line entry point (all through run.bat).

  run.bat us            incremental update of all U.S. sources (+ backfill queue chunk)
  run.bat canada        incremental update of all Canadian sources (+ backfill chunk)
  run.bat live          Department of War same-day list watcher (16:55-18:30 ET)
  run.bat universe      refresh public-company lists (SEC, TMX) and the matching index
  run.bat rematch       re-run matching on cached raw data after contractor_map.csv changes
  run.bat sec           SEC EDGAR: universe, share counts, filing index for matched companies
  run.bat prices        Alpaca price/quote collection queue chunk (time-boxed, resumable)
  run.bat compact       merge per-run Parquet files into per-ticker/per-year files
  run.bat report        write reports\\us\\latest.md and reports\\canada\\latest.md
  run.bat export        write CSV + Parquet exports
  run.bat diagnose <source>   test one source and save what it returned
  run.bat scheduled     what the daily scheduled task calls
  run.bat status        is the data folder connected, how much space is free
  run.bat init-data     accept storage.data_dir (e.g. a new external drive) as the data folder
  run.bat verify        check the stored files: unreadable files, duplicates, leftovers
  run.bat sql "SELECT ..."   run a read-only query over the collected data

This tool only collects data. It does not analyse, signal or trade.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from . import (compact, datadir, export, live, matching, pipeline_canada, pipeline_us, prices, report, sec, storage,
               universe, verify)
from .config import Config, load_config

EXIT_NO_DATA_DIR = 3

COMMANDS = {
    "universe": universe.run, "us": pipeline_us.run, "canada": pipeline_canada.run, "sec": sec.run,
    "prices": prices.run, "rematch": matching.run_rematch, "compact": compact.run, "report": report.run,
    "export": export.run, "live": live.run, "verify": verify.run,
}
# Commands that work on the same files must not run at the same time.
LOCKS = {"us": ["awards_us"], "live": ["awards_us"], "canada": ["awards_canada"], "sec": ["sec"],
         "rematch": ["awards_us", "awards_canada"], "prices": ["prices"], "compact": ["prices"],
         "verify": ["prices"]}

# What the daily scheduled task runs, in order.
SCHEDULED_STEPS = ("universe", "us", "canada", "sec", "prices", "compact", "report")


def log(msg: str = "") -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}" if msg else "", flush=True)


def run_step(cfg: Config, name: str, args) -> bool:
    """Run one command, recording it in the run_log table. Returns False when it failed."""
    from contextlib import ExitStack

    from .state import Busy, lock

    run_ts = storage.now_utc()
    ok, note, added = True, "", 0
    try:
        with ExitStack() as held:
            for resource in LOCKS.get(name, []):
                held.enter_context(lock(cfg, resource))
            result = COMMANDS[name](cfg, args, log=log, run_ts=run_ts)
        if isinstance(result, dict):
            added = int(result.get("records_added", 0) or 0)
            note = str(result.get("note", ""))
            ok = not result.get("failed", False)
    except Busy as e:
        note = f"skipped: {e}"
        log(f"'{name}' skipped: it is {e}. Nothing was changed.")
    except KeyboardInterrupt:
        ok, note = False, "interrupted"
        raise
    except Exception as e:                      # one failing pipeline must not stop the others
        ok, note = False, f"{type(e).__name__}: {e}"
        log(f"ERROR in '{name}': {note}")
    finally:
        try:
            storage.append(cfg, "run_log", [{
                "command": name, "source": name, "started_utc": run_ts,
                "finished_utc": storage.now_utc(), "ok": ok, "records_added": added, "note": note,
            }], run_ts)
        except Exception:
            pass
    return ok


def cmd_status(cfg: Config, args) -> int:
    st = datadir.check(cfg)
    print(f"Data folder:  {st.path}")
    print(f"Status:       {'OK' if st.ok else 'NOT AVAILABLE'}: {st.message}")
    if st.filesystem:
        print(f"Filesystem:   {st.filesystem}   volume serial {st.volume_serial}")
    if st.free_gb is not None:
        print(f"Free space:   {st.free_gb:,.1f} GB")
    for w in st.warnings:
        print(f"WARNING:      {w}")
    if st.ok:
        for name, folder in (("tables", cfg.raw), ("raw cache", cfg.raw_cache), ("prices", cfg.prices)):
            print(f"  {name:10} {storage.disk_usage(folder) / 1e9:8.2f} GB")
        print(f"  prices cap {float(cfg.get('prices.max_disk_gb', 200)):8.0f} GB")
        from .pacing import Pacer

        print(f"Reports:      {cfg.reports}")
        learned = Pacer(cfg).summary()
        if learned:
            print("Request pacing learned so far:")
            for line in learned:
                print(f"  {line}")
    return 0 if st.ok else EXIT_NO_DATA_DIR


def cmd_init_data(cfg: Config, args) -> int:
    st = datadir.init(cfg)
    print(st.message if not st.ok else f"Data folder ready: {st.path}")
    if st.ok and st.volume_serial:
        print(f"To make sure only this drive is ever used, add to config.yaml:\n"
              f"  storage:\n    volume_serial: \"{st.volume_serial}\"")
    for w in st.warnings:
        print(f"WARNING: {w}")
    return 0 if st.ok else EXIT_NO_DATA_DIR


def cmd_diagnose(cfg: Config, args) -> int:
    from .diagnose import SOURCES, diagnose

    if args.source not in SOURCES and args.source != "zstd":
        print(f"Unknown source. Options: {', '.join(SOURCES)}, zstd (compression benchmark, no network)")
        return 1
    return diagnose(cfg, args.source, log=log)


def cmd_sql(cfg: Config, args) -> int:
    """`run.bat sql "SELECT ..."`: look at the collected data without Claude. Read-only."""
    import pandas as pd

    con = storage.locked_connection(cfg)
    try:
        df = con.execute(args.query).df()
    except Exception as e:                      # noqa: BLE001 - shown to the person typing the query
        print(f"Query error: {e}")
        return 1
    with pd.option_context("display.max_columns", None, "display.width", 250, "display.max_colwidth", 60):
        print(df.head(args.rows).to_string(index=False))
    if len(df) > args.rows:
        print(f"... {len(df):,} rows in total; showing {args.rows}. Use --rows N for more.")
    return 0


def cmd_scheduled(cfg: Config, args) -> int:
    """Daily task: every pipeline in order. `compact` runs once a week."""
    from .state import load_state, save_state

    failed = []
    for name in SCHEDULED_STEPS:
        if name == "compact":
            st = load_state(cfg, "scheduled")
            last = st.get("last_compact", "")
            every = int(cfg.get("schedule.compact_every_days", 7))
            if last and (datetime.now() - datetime.fromisoformat(last)).days < every:
                continue
        log(f"=== {name} ===")
        if not run_step(cfg, name, args):
            failed.append(name)
        elif name == "compact":
            save_state(cfg, "scheduled", {"last_compact": datetime.now().isoformat(timespec="seconds")})
    if failed:
        log(f"Finished with errors in: {', '.join(failed)}")
        return 1
    log("Finished.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gov_contracts_scrapper",
                                description="Collects government award data for public companies.")
    p.add_argument("--config", type=Path, default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("us", "canada"):
        sp = sub.add_parser(name)
        sp.add_argument("--sources", help="only these sources, comma-separated")
        sp.add_argument("--max-minutes", type=float, default=None, dest="max_minutes")
    sub.add_parser("live")
    sub.add_parser("universe")
    sub.add_parser("rematch")
    sub.add_parser("sec")
    pr = sub.add_parser("prices")
    pr.add_argument("--jobs-only", action="store_true", dest="jobs_only",
                    help="only process downloads requested through the MCP server")
    pr.add_argument("--overnight", action="store_true",
                    help="use prices.overnight_max_minutes (the overnight scheduled task)")
    pr.add_argument("--max-minutes", type=float, default=None, dest="max_minutes")
    sub.add_parser("compact")
    sub.add_parser("report")
    sub.add_parser("export")
    d = sub.add_parser("diagnose")
    d.add_argument("source")
    sc = sub.add_parser("scheduled")
    sc.set_defaults(sources=None, max_minutes=None, jobs_only=False, overnight=False)
    sub.add_parser("status")
    sub.add_parser("init-data")
    sub.add_parser("verify")
    q = sub.add_parser("sql")
    q.add_argument("query")
    q.add_argument("--rows", type=int, default=100)
    return p


def main(argv=None) -> None:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == "init-data":
        sys.exit(cmd_init_data(cfg, args))
    if args.cmd == "status":
        sys.exit(cmd_status(cfg, args))
    # Everything else writes data: do nothing at all if the data folder is not the right one.
    try:
        st = datadir.require(cfg)
    except datadir.DataDirUnavailable as e:
        log(f"STOPPED: {e}")
        sys.exit(EXIT_NO_DATA_DIR)
    for w in st.warnings:
        log(f"WARNING: {w}")
    if args.cmd == "diagnose":
        sys.exit(cmd_diagnose(cfg, args))
    if args.cmd == "scheduled":
        sys.exit(cmd_scheduled(cfg, args))
    if args.cmd == "sql":
        sys.exit(cmd_sql(cfg, args))
    sys.exit(0 if run_step(cfg, args.cmd, args) else 1)
