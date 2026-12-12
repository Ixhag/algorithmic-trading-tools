"""`run.bat live`: watches for the day's Department of War contract list.

Business days, 16:55 to 18:30 Eastern (`dow.live_start` / `dow.live_end`). Every 90 to 120
seconds it makes ONE request for listing page 1, never a burst. When a list that is not
known yet appears it is fetched once, stored with first_seen_utc to the second, and
reports\\us\\live\\dow_<date>.md is written. The watcher ends when today's list has been
stored, at the end time, or as soon as war.gov refuses a request.
"""

from __future__ import annotations

import random
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import storage
from .collectors import dow
from .config import Config
from .fetch import Fetcher, HostBlocked

ET = ZoneInfo("America/New_York")


def _at(day: datetime, hhmm: str) -> datetime:
    h, m = str(hhmm).split(":")
    return day.replace(hour=int(h), minute=int(m), second=0, microsecond=0)


def _money(v) -> str:
    return "" if v is None or v != v else f"${v:,.0f}"


def flags(r: dict) -> str:
    out = []
    if r.get("is_correction"):
        out.append("CORRECTION")
    if r.get("note_type") == "update":
        out.append("UPDATE")
    if r.get("is_modification"):
        out.append("modification")
    if r.get("is_idiq"):
        out.append("IDIQ ceiling")
    if r.get("is_multiple_award"):
        out.append(f"shared by {r.get('n_awardees')}" if (r.get("n_awardees") or 1) > 1 else "multiple-award")
    if r.get("small_business"):
        out.append("small business")
    return ", ".join(out)


def write_report(cfg: Config, item: dict, awards: list[dict], n_paragraphs: int, matched: bool) -> str:
    """reports/us/live/dow_<date>.md: facts only, largest effective amount first."""
    rows = sorted(awards, key=lambda r: -(r.get("effective_amount") or 0))
    lines = [
        f"# Department of War contracts: {item.get('list_date')}",
        "",
        f"- Source: [{item.get('title')}]({item.get('url')})",
        f"- Posted by war.gov: {item.get('published_date') or 'unknown'} (Eastern)",
        f"- First seen by this tool: {item.get('first_seen_utc')} (UTC)",
        f"- Award paragraphs in the list: {n_paragraphs}",
        "",
    ]
    if matched:
        lines.append(f"## Awards to public companies ({len(rows)})")
    else:
        lines.append(f"## All awards ({len(rows)}): no usable contractor_map.csv, so nothing is filtered")
    lines.append("")
    if rows:
        lines += ["| Company | Ticker | Agency | Effective amount | Headline amount | Obligated | Flags | Contract |",
                  "|---|---|---|---:|---:|---:|---|---|"]
        for r in rows:
            lines.append(f"| {r.get('awardee', '')} | {r.get('ticker', '')} | {r.get('agency', '').title()} | "
                         f"{_money(r.get('effective_amount'))} | {_money(r.get('amount_headline'))} | "
                         f"{_money(r.get('amount_obligated'))} | {flags(r)} | {r.get('contract_number') or ''} |")
        lines += ["", "Effective amount = headline amount divided by the number of awardees sharing it. "
                      "An IDIQ ceiling is a maximum, not money committed; the obligated column is what was "
                      "funded at award."]
    else:
        lines.append("None in this list.")
    folder = cfg.reports / "us" / "live"
    path = folder / f"dow_{item.get('list_date') or 'unknown'}.md"
    storage.atomic_write_text(path, "\n".join(lines) + "\n")
    return str(path)


def toast(title: str, message: str) -> bool:
    """A Windows notification (balloon tip). Does nothing on other systems or on any error."""
    import subprocess
    import sys

    if not sys.platform.startswith("win"):
        return False
    safe = lambda s: str(s).replace("'", "''").replace("\n", " ")[:240]          # noqa: E731
    script = ("Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; "
              "$n = New-Object System.Windows.Forms.NotifyIcon; $n.Icon = [System.Drawing.SystemIcons]::Information; "
              f"$n.Visible = $true; $n.ShowBalloonTip(15000, '{safe(title)}', '{safe(message)}', 'Info'); "
              "Start-Sleep -Seconds 16; $n.Dispose()")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script])
        return True
    except OSError:
        return False


def notify_large_awards(cfg: Config, awards: list[dict], notify=toast) -> int:
    """Optional notification for matched awards at or above dow.toast_min_amount (0 = off)."""
    floor = float(cfg.get("dow.toast_min_amount", 0) or 0)
    big = sorted((a for a in awards if a.get("ticker") and (a.get("effective_amount") or 0) >= floor),
                 key=lambda a: -(a.get("effective_amount") or 0)) if floor > 0 else []
    if big:
        notify("Department of War award" + ("s" if len(big) > 1 else ""),
               "; ".join(f"{a['ticker']} {_money(a.get('effective_amount'))}" for a in big[:6]))
    return len(big)


def run(cfg: Config, args, log=print, run_ts: str = "", sleep=time.sleep, now=None, fetcher=None) -> dict:
    now = now or (lambda: datetime.now(ET))
    t = now()
    if t.weekday() >= 5:
        log("Weekend: no contract list is posted. Nothing to do.")
        return {"note": "weekend"}
    start, end = _at(t, cfg.get("dow.live_start", "16:55")), _at(t, cfg.get("dow.live_end", "18:30"))
    if t > end:
        log(f"It is after {end:%H:%M} ET. Nothing to do.")
        return {"note": "after hours"}
    if t < start:
        log(f"Waiting until {start:%H:%M} ET.")
        sleep((start - t).total_seconds())
    lo, hi = (list(cfg.get("dow.live_poll_seconds", [90, 120])) + [120])[:2]
    today = now().date().isoformat()
    own_fetcher = fetcher is None
    fetcher = fetcher or Fetcher(cfg, run_ts=run_ts, log=log)
    col = dow.DowCollector(cfg, fetcher, run_ts, log, dow.get_matcher(cfg))
    found, note = False, "today's list did not appear"
    try:
        while now() <= end and not found:
            _, new = col.read_listing(1)
            if new:
                for item in col.pending():
                    if (item.get("list_date") or "") < today and len(col.lists) > new:
                        continue              # older lists are the daily run's job, not the watcher's
                    before = len(col.new_awards)
                    if not col.fetch_article(item):
                        continue
                    stored = col.new_awards[before:]          # this list's awards only
                    all_awards = stored
                    if col.matcher is None:
                        from . import rawcache
                        from .collectors import dow_parse

                        page = rawcache.get_text(cfg, dow.SOURCE, dow.cache_key(item)) or ""
                        all_awards = dow_parse.parse_article(page, item["article_id"], item.get("list_date"),
                                                             item.get("url"))["awards"]
                    path = write_report(cfg, item, all_awards, item.get("n_paragraphs", 0), col.matcher is not None)
                    notify_large_awards(cfg, stored)
                    log(f"New list: {item.get('title')} (first seen {item.get('first_seen_utc')}). Report: {path}")
                    if item.get("list_date") == today:
                        found, note = True, f"list stored at {item.get('first_seen_utc')}"
                col.flush()
            if not found:
                wait = random.uniform(float(lo), float(hi))
                if (end - now()).total_seconds() < wait:
                    break
                sleep(wait)
    except HostBlocked as e:
        note = f"stopped: {e}"
        log(f"war.gov refused a request; the watcher stops for today. {e}")
    finally:
        col.flush()
        if own_fetcher:
            fetcher.close()
    log(f"Live watcher finished: {note}.")
    return {"records_added": col.added_awards, "note": note}
