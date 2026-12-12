"""`run.bat canada`: the Canadian sources (separate from the U.S. pipeline and reports)."""

from __future__ import annotations

from . import matching
from .collectors import canada
from .config import Config
from .fetch import Fetcher


def run(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    if not cfg.get("canada.enabled", True):
        log("canada.enabled is false in config.yaml.")
        return {"records_added": 0, "note": "disabled"}
    matcher = matching.Matcher(cfg, log)
    if not matcher.rules:
        log("No usable patterns in reference\\contractor_map.csv: nothing can be matched.")
        return {"records_added": 0, "note": "no patterns"}
    only = [s.strip() for s in (getattr(args, "sources", None) or "").split(",") if s.strip()] or None
    fetcher = Fetcher(cfg, run_ts=run_ts, log=log)
    try:
        return canada.collect(cfg, fetcher, run_ts, log=log, max_minutes=getattr(args, "max_minutes", None),
                              matcher=matcher, only=only)
    finally:
        fetcher.close()
        matcher.save_unmatched(run_ts)
        matching.write_unmatched_reports(cfg, log)
