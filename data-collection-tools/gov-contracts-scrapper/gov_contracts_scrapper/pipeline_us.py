"""`run.bat us`: incremental update of every U.S. source, each inside its own time box.

Sources: dow (Department of War daily list), usaspending, sam (optional, needs a key).
One source failing or being blocked never stops the others.
"""

from __future__ import annotations

from .config import Config
from .fetch import Fetcher


def _sources(cfg: Config) -> dict:
    from .collectors import dow, sam, usaspending

    return {name: mod.collect for name, mod in (("dow", dow), ("usaspending", usaspending), ("sam", sam))
            if cfg.get(f"{name}.enabled", True)}


def run(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    wanted = [s.strip() for s in (getattr(args, "sources", None) or "").split(",") if s.strip()]
    sources = _sources(cfg)
    unknown = [s for s in wanted if s not in sources]
    if unknown:
        log(f"Not available: {', '.join(unknown)}. Options: {', '.join(sources)}")
    from . import matching

    matcher = matching.Matcher(cfg, log)
    if not matcher.rules:
        log("No usable patterns in reference\\contractor_map.csv: awards cannot be matched to companies, "
            "so only raw data is cached. Fix the file, then: run.bat rematch")
    fetcher = Fetcher(cfg, run_ts=run_ts, log=log)
    added, notes = 0, []
    try:
        for name, collect in sources.items():
            if wanted and name not in wanted:
                continue
            log(f"{name}:")
            try:
                result = collect(cfg, fetcher, run_ts, log=log, max_minutes=getattr(args, "max_minutes", None),
                                 matcher=matcher if matcher.rules else None)
                added += int(result.get("records_added", 0) or 0)
                notes.append(f"{name}: {result.get('note', '')}")
            except Exception as e:  # noqa: BLE001 - one source must not stop the others
                log(f"  ERROR in {name}: {type(e).__name__}: {e}")
                notes.append(f"{name}: ERROR {type(e).__name__}: {e}")
    finally:
        fetcher.close()
        matcher.save_unmatched(run_ts)
        matching.write_unmatched_reports(cfg, log)
    return {"records_added": added, "note": " | ".join(notes)}
