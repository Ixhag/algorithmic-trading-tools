"""Adaptive wait between requests: finds each site's ceiling and then stays just under it.

Same method as retail-scrapper's fetcher (like Scrapy's AutoThrottle), for hosts whose
policy in config.yaml says `adaptive: true`:

- The wait starts at the host's `delay_seconds`.
- After every clean response it shrinks (x `speedup`), down to `min_delay_seconds`.
- After a block (403 / "Access Denied"), a 429 or a 503 it doubles (up to
  `max_delay_seconds`, and never less than a Retry-After the site sends).
- Learned floor (the ceiling): on the first bad response after a clean one, 115% of the
  wait that was in use becomes a floor. Later speedups stop there, so the host settles
  just slower than the rate that failed instead of running into the limit again.

Unlike retail-scrapper, what is learned is saved (<data_dir>/cache/pacing.json) and used
by the next run, because a block from war.gov costs over an hour:

- For hosts with `stop_on_403: true` the floor is permanent. To probe again, delete the
  host's entry from pacing.json.
- For other hosts the floor wears off slowly (1% per clean response after 100 clean ones
  in a row), so a site that was only briefly unhappy is probed again later.

`probe_blackout: ["14:30", "18:45"]` (Eastern time, weekdays): inside this window the wait
never goes below `delay_seconds`, so a speed experiment can never get this computer
blocked just before the Department of War list is posted at about 5 p.m.

`run.bat status` prints what has been learned for every host.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone

from .config import Config
from .storage import atomic_write_text

BACKOFF = 2.0               # multiply the wait by this after a bad response
LEARNED_FLOOR_FRAC = 1.15   # blocked at 2.0 s -> floor 2.3 s
FLOOR_DECAY_AFTER = 100     # clean responses in a row before a (non-permanent) floor wears off
FLOOR_DECAY = 0.99
SAVE_EVERY = 25             # feedbacks between saves of the current wait

try:
    from zoneinfo import ZoneInfo

    _ET = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 - tzdata missing: the blackout window is then always on (safe)
    _ET = None


def in_blackout(window, wall: float) -> bool:
    """Whether `wall` (epoch seconds) is inside ["HH:MM", "HH:MM"] Eastern time on a weekday."""
    if not window or len(window) != 2:
        return False
    if _ET is None:
        return True
    now = datetime.fromtimestamp(wall, _ET)
    if now.weekday() >= 5:
        return False
    return str(window[0]) <= now.strftime("%H:%M") <= str(window[1])


class Pacer:
    def __init__(self, cfg: Config, wall=time.time):
        self.cfg = cfg
        self._wall = wall
        self._lock = threading.Lock()
        self._clean: dict[str, int] = {}
        self._since_save = 0
        self.hosts: dict[str, dict] = self._load()    # host -> {delay, floor, blocked_at_delay, floor_set_utc}

    def _path(self):
        return self.cfg.cache / "pacing.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self._path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self) -> None:
        with self._lock:
            text = json.dumps(self.hosts, indent=1, sort_keys=True)
            self._since_save = 0
        try:
            atomic_write_text(self._path(), text)
        except OSError:
            pass

    # ------------------------------------------------------------------------------
    @staticmethod
    def _base(pol: dict) -> float:
        """Shortest wait the settings allow (never above the starting delay)."""
        start = float(pol["delay_seconds"])
        return min(float(pol.get("min_delay_seconds", start)), start) if pol.get("adaptive") else start

    def delay(self, host: str, pol: dict) -> float:
        """Seconds to leave between two requests to this host right now."""
        start = float(pol["delay_seconds"])
        if not pol.get("adaptive"):
            return start
        with self._lock:
            rec = self.hosts.get(host, {})
            floor = float(rec.get("floor", 0) or 0)
            d = float(rec.get("delay", 0) or 0) or start
        d = max(d, floor, self._base(pol))
        if in_blackout(pol.get("probe_blackout"), self._wall()):
            d = max(d, start)
        return d

    def feedback(self, host: str, pol: dict, ok: bool, retry_after: float = 0.0) -> None:
        """Adjust the host's wait after a response. ok=False means block, 429 or 503."""
        if not pol.get("adaptive"):
            return
        base = self._base(pol)
        d = self.delay(host, pol)
        permanent = bool(pol.get("stop_on_403"))
        save_now = False
        with self._lock:
            rec = self.hosts.setdefault(host, {})
            floor = float(rec.get("floor", 0) or 0)
            if ok:
                streak = self._clean[host] = self._clean.get(host, 0) + 1
                if floor and not permanent and streak > FLOOR_DECAY_AFTER:
                    floor *= FLOOR_DECAY
                    if floor <= base:
                        floor = 0.0
                        rec.pop("floor", None)
                    else:
                        rec["floor"] = round(floor, 4)
                rec["delay"] = round(max(base, floor, d * float(pol.get("speedup", 0.93))), 4)
            else:
                if self._clean.get(host, 1) > 0:        # first bad response since a clean one
                    floor = max(floor, d * LEARNED_FLOOR_FRAC)
                    rec["floor"] = round(floor, 4)
                    rec["blocked_at_delay"] = round(d, 4)
                    rec["floor_set_utc"] = datetime.fromtimestamp(self._wall(), timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ")
                    save_now = True
                self._clean[host] = 0
                rec["delay"] = round(min(float(pol.get("max_delay_seconds", 120)),
                                         max(d * BACKOFF, retry_after, base, floor)), 4)
            self._since_save += 1
            if self._since_save >= SAVE_EVERY:
                save_now = True
        if save_now:
            self.save()

    def summary(self) -> list[str]:
        """One line per host for `run.bat status` and the reports."""
        lines = []
        for host, rec in sorted(self.hosts.items()):
            line = f"{host}: waiting {float(rec.get('delay', 0)):.2f} s between requests"
            if rec.get("floor"):
                line += (f"; limit found: refused at {float(rec.get('blocked_at_delay', 0)):.2f} s "
                         f"on {str(rec.get('floor_set_utc', ''))[:10]}, so never faster than "
                         f"{float(rec['floor']):.2f} s")
            else:
                line += "; no limit hit yet"
            lines.append(line)
        return lines
