"""The console during collection, winget style: the window is cleared and one line redraws in
place. Everything else that would have scrolled past (per-company lines, warnings, errors)
goes to a log file, logs/collect_<time>.log, named on screen when the run ends.

  2:13:00 / ~1:58:00 left  \\ ████████████████▒▒▒▒▒▒▒▒▒▒▒▒▒▒  53%  │  Companies 61/131 done  │  SN SharkNinja: stores 10/10, pages 212/388  │  2 errors

- The bar and percentage estimate the WHOLE run: time so far / (time so far + estimated time
  left). The estimate per store counts the listing pages still to read, the product pages
  already queued, and the product pages the remaining companies will probably add (from how
  many each company has added so far), each at that store's own measured speed. Stores run
  side by side, so the run ends when the slowest one does. Product-page speeds are kept in
  data/cache/run_speeds.json so the next run starts with a sensible estimate.
- "Companies": while listing pages are being read, companies listed at every store; after
  that, companies finished everywhere (their queued product pages done too). The part after
  it is the company being worked on right now: at how many stores its listing pages are
  read, and how many of its product pages are done.
- Only in a live console window. When output already goes to a file (the scheduled task),
  it is off and everything is written to that file as before.
- Redrawn four times a second by a small background thread (the spinner and clock keep
  moving while a page loads); updating it from the collector only records numbers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

_PROBLEM = re.compile(r"error|exception|traceback|failed", re.IGNORECASE)
SPINNER = "-\\|/"
BAR = 30
DEFAULT_PAGE_SECS = 3.0      # first-ever run, before any product page has been timed


def fmt_secs(s: float) -> str:
    s = int(max(0, s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")   # also turns on \r redraws in old Windows consoles


class Status:
    INTERVAL = 0.25     # seconds between redraws

    def __init__(self, stream=None, enabled: bool | None = None, deadline: float | None = None,
                 log_dir: Path | None = None, clear: bool = True, speeds_file: Path | None = None):
        self.out = stream or sys.stdout
        try:
            tty = self.out.isatty()
        except Exception:  # noqa: BLE001
            tty = False
        self.enabled = tty if enabled is None else enabled
        self.deadline = deadline
        self.clear = clear
        self.lock = threading.RLock()
        self.start = time.time()
        # per store: [phase, done, total, phase start]; phase is "shelf..." / "pages..." / "done"
        self.tasks: dict[str, list] = {}
        self.store_queued: dict[str, int] = {}          # product pages queued by listing so far
        self.store_listed: dict[str, int] = {}          # companies listed so far
        # per company
        self.order: list[str] = []
        self.names: dict[str, str] = {}
        self.n_stores = 0
        self.listed: dict[str, int] = {}                # stores that have read its listing pages
        self.planned: dict[str, int] = {}               # its product pages in the stores' queues
        self.planned_by: dict[str, set] = {}            # stores whose queue includes it
        self.read: dict[str, int] = {}                  # of those, read (or given up on)
        self.current: str | None = None                 # company touched last
        self.cos = (0, 0)
        self.problems = 0
        self.speeds_file = speeds_file
        self.page_secs = self._load_speeds()            # store -> seconds per product page
        self.shown = 0
        self.spin = 0
        self.log_path: Path | None = None
        self._log = None
        self._saved = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if self.enabled and log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=True)
            self.log_path = log_dir / f"collect_{datetime.now():%Y-%m-%d_%H%M}.log"

    # -- use as `with Status(...) as st:` ---------------------------------------
    def __enter__(self) -> "Status":
        if self.enabled:
            if self.clear:
                _clear_screen()
            if self.log_path:
                self._log = self.log_path.open("a", encoding="utf-8")
            self._saved = (sys.stdout, sys.stderr)
            sys.stdout = self
            if self._log:
                sys.stderr = self             # warnings and thread errors go to the log too
            self._thread = threading.Thread(target=self._ticker, name="status", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        if not self.enabled:
            return
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._save_speeds()
        with self.lock:
            self._draw()                      # leave the final line on screen
            self.out.write("\n")
            sys.stdout, sys.stderr = self._saved
            if self._log:
                self._log.close()
                self._log = None
                print(f"Full log: {self.log_path}" + (f"  ({self.problems} errors or failures in it)"
                                                      if self.problems else ""))

    def _ticker(self) -> None:
        while not self._stop.wait(self.INTERVAL):
            with self.lock:
                self._draw()

    # -- what the collector reports (each call only records numbers) ---------------
    def plan(self, order: list[str], names: dict[str, str], n_stores: int) -> None:
        """The companies of this run, in order, with display names, and how many stores."""
        with self.lock:
            self.order, self.names, self.n_stores = list(order), dict(names), n_stores
            self.cos = (0, len(order))

    def update(self, store: str, phase: str, done: int, total: int) -> None:
        """A store's phase progress: listing pages (companies) or product pages."""
        if not self.enabled:
            return
        with self.lock:
            t = self.tasks.get(store)
            if t is None or t[0] != phase:
                if t is not None and t[0].startswith("pages") and t[1] >= 5:
                    self._learn(store, t)
                self.tasks[store] = [phase, done, total, time.time()]
            else:
                t[1], t[2] = done, total

    def company_listed(self, ticker: str, store: str, queued: int) -> None:
        """A store has read this company's listing pages and queued `queued` product pages."""
        if not self.enabled:
            return
        with self.lock:
            self.listed[ticker] = self.listed.get(ticker, 0) + 1
            self.store_queued[store] = self.store_queued.get(store, 0) + queued
            self.store_listed[store] = self.store_listed.get(store, 0) + 1
            self.current = ticker
            self._recount()

    def pages_planned(self, store: str, per_company: dict[str, int], companies: list[str]) -> None:
        """A store's product-page queue for a group of companies, per company (it includes
        pages left from earlier runs; a company with none has nothing to wait for)."""
        if not self.enabled:
            return
        with self.lock:
            for t, n in per_company.items():
                self.planned[t] = self.planned.get(t, 0) + n
            for t in companies:
                self.planned_by.setdefault(t, set()).add(store)
            self._recount()

    def page_done(self, ticker: str) -> None:
        """One of this company's product pages was read (or given up on for this run)."""
        if not self.enabled:
            return
        with self.lock:
            self.read[ticker] = self.read.get(ticker, 0) + 1
            self.current = ticker
            self._recount()

    def companies(self, done: int, total: int) -> None:
        """One-pass mode (no shelf-first): companies finished at every store."""
        if self.enabled:
            with self.lock:
                self.cos = (done, total)

    def finish(self, store: str) -> None:
        self.update(store, "done", 0, 0)

    def _company_done(self, t: str) -> bool:
        return (self.n_stores > 0 and self.listed.get(t, 0) >= self.n_stores
                and len(self.planned_by.get(t, ())) >= self.n_stores
                and self.read.get(t, 0) >= self.planned.get(t, 0))

    def _recount(self) -> None:
        if self.order:
            self.cos = (sum(1 for t in self.order if self._company_done(t)), len(self.order))

    # -- the estimate --------------------------------------------------------------
    def _load_speeds(self) -> dict:
        try:
            return json.loads(self.speeds_file.read_text()) if self.speeds_file and self.speeds_file.exists() else {}
        except (OSError, ValueError):
            return {}

    def _learn(self, store: str, t: list) -> None:
        took = (time.time() - t[3]) / max(1, t[1])
        old = self.page_secs.get(store)
        self.page_secs[store] = round(took if old is None else 0.5 * old + 0.5 * took, 3)

    def _save_speeds(self) -> None:
        with self.lock:
            for store, t in self.tasks.items():
                if t[0].startswith("pages") and t[1] >= 5:
                    self._learn(store, t)
        if self.speeds_file:
            try:
                self.speeds_file.write_text(json.dumps(self.page_secs, indent=1))
            except OSError:
                pass

    def store_left(self, store: str) -> float | None:
        """Seconds this store still needs, or None if it's too early to tell."""
        phase, done, total, t0 = self.tasks[store]
        now = time.time()
        if phase == "done":
            return 0.0
        if phase.startswith("pages"):
            if done >= 5 and now - t0 >= 10:
                per = (now - t0) / done
            else:
                per = self.page_secs.get(store, DEFAULT_PAGE_SECS)
            return (total - done) * per
        # listing pages: what's left of them, plus the product pages they'll lead to
        if done < 2 or now - t0 < 10:
            return None
        per_company = (now - t0) / done
        listed = max(1, self.store_listed.get(store, done))
        pages_expected = self.store_queued.get(store, 0) / listed * total
        per_page = self.page_secs.get(store, DEFAULT_PAGE_SECS)
        return (total - done) * per_company + pages_expected * per_page

    def estimate(self) -> tuple[float, float | None]:
        """(share of the whole run done, seconds left) — share = elapsed / (elapsed + left)."""
        elapsed = time.time() - self.start
        if not self.tasks:
            return 0.0, None
        lefts = [self.store_left(s) for s in self.tasks]
        if all(x == 0.0 for x in lefts):
            return 1.0, 0.0
        known = [x for x in lefts if x is not None]
        if not known:
            return 0.0, None
        left = max(known)
        return min(0.99, elapsed / (elapsed + left)) if elapsed + left > 0 else 0.0, left

    # -- the line -----------------------------------------------------------------
    def line(self, width: int = 10_000) -> str:
        elapsed = time.time() - self.start
        frac, left = self.estimate()
        filled = int(round(BAR * frac))
        bar = "█" * filled + "▒" * (BAR - filled)
        spin = " " if frac >= 1 else SPINNER[self.spin % len(SPINNER)]
        when = "done" if frac >= 1 else (f"~{fmt_secs(left)} left" if left is not None else "estimating...")
        out = f"{fmt_secs(elapsed)} / {when}  {spin} {bar} {frac:4.0%}"
        parts = []
        if self.order and self.n_stores:
            # While stores are still reading listing pages, count companies listed everywhere;
            # after that, companies whose product pages are done too (those finish late, since
            # pages are read most-reviewed first across all companies).
            listed_all = sum(1 for t in self.order if self.listed.get(t, 0) >= self.n_stores)
            if listed_all < len(self.order):
                parts.append(f"Companies {listed_all}/{len(self.order)} listed")
            else:
                parts.append(f"Companies {self.cos[0]}/{len(self.order)} done")
        elif self.cos[1]:
            parts.append(f"Companies {self.cos[0]}/{self.cos[1]}")
        t = self.current
        if t:
            name = self.names.get(t, "")
            what = f"stores {self.listed.get(t, 0)}/{self.n_stores}" if self.n_stores else ""
            if t in self.planned:
                what += f", pages {self.read.get(t, 0):,}/{self.planned[t]:,}"
            label = f"{t} {name}".strip()
            room = width - len(out) - 5 - len(what) - 2 - (12 if self.problems else 0)
            if room > 8 and len(label) > room:
                label = label[: room - 1] + "…"
            parts.append(f"{label}: {what}" if what else label)
        if self.problems:
            parts.append(f"{self.problems} errors")
        if self.deadline:
            parts.append(f"budget {fmt_secs(self.deadline - time.time())}")
        for piece in parts:
            if len(out) + 5 + len(piece) <= width:
                out += "  │  " + piece
        return out

    # -- drawing ----------------------------------------------------------------
    def _draw(self) -> None:
        width = max(20, shutil.get_terminal_size((120, 20)).columns - 1)
        self.spin += 1
        text = self.line(width)
        if len(text) > width:                  # one line only, or \r can't redraw it
            text = text[: width - 1] + "…"
        self.out.write("\r" + text.ljust(self.shown))
        self.out.flush()
        self.shown = len(text)

    # -- stdout stand-in: everything printed goes to the log file ------------------
    def write(self, s: str) -> int:
        with self.lock:
            if _PROBLEM.search(s):
                self.problems += 1
            if self._log:
                self._log.write(s)
                self._log.flush()
                return len(s)
            if self.shown:                    # no log file: print above the status line
                self.out.write("\r" + " " * self.shown + "\r")
                self.shown = 0
            n = self.out.write(s)
            if s.endswith("\n"):
                self._draw()
            return n

    def flush(self) -> None:
        if self._log:
            self._log.flush()
        self.out.flush()

    def __getattr__(self, name):              # encoding, isatty, fileno, ...
        if name == "out":
            raise AttributeError(name)
        return getattr(self.out, name)
