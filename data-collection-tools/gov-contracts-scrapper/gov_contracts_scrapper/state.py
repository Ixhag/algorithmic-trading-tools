"""Resumable state: JSON cursors/queues under <data_dir>/cache/state/, and time boxes.

Long jobs save where they are after every chunk, so a run that is stopped (time box,
block, power cut) continues from the same place next time.
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager

from .config import Config
from .storage import atomic_write_text


def _path(cfg: Config, name: str):
    return cfg.cache / "state" / f"{name}.json"


def load_state(cfg: Config, name: str, default=None):
    path = _path(cfg, name)
    if not path.exists():
        return {} if default is None else default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def save_state(cfg: Config, name: str, value) -> None:
    atomic_write_text(_path(cfg, name), json.dumps(value, indent=1, sort_keys=True))


class Busy(Exception):
    """Another run of the same pipeline is still going."""


def _process_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if sys.platform.startswith("win"):
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)       # query limited information
        if not handle:
            return False
        code = ctypes.c_ulong(0)
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259                                               # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@contextmanager
def lock(cfg: Config, name: str, stale_hours: float = 14):
    """Makes sure one pipeline is not run twice at the same time (for example the daily task
    and the overnight price task both downloading prices and overwriting each other's
    progress file). A lock left behind by a crashed run is ignored once its process is gone
    or it is older than `stale_hours`."""
    path = cfg.cache / "locks" / f"{name}.lock"
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        age = (time.time() - float(info.get("time", 0))) / 3600
        if age < stale_hours and _process_alive(info.get("pid")) and info.get("pid") != os.getpid():
            raise Busy(f"already running since {info.get('started', '?')} (process {info.get('pid')})")
    except (OSError, ValueError):
        pass
    atomic_write_text(path, json.dumps({"pid": os.getpid(), "time": time.time(),
                                        "started": time.strftime("%Y-%m-%d %H:%M:%S")}))
    try:
        yield
    finally:
        try:
            path.unlink()
        except OSError:
            pass


class Deadline:
    """Time box for one source in one run (`max_minutes` in config.yaml; 0 = no limit)."""

    def __init__(self, max_minutes: float = 0, clock=time.monotonic):
        self._clock = clock
        self._end = clock() + max_minutes * 60 if max_minutes and max_minutes > 0 else None

    def expired(self) -> bool:
        return self._end is not None and self._clock() >= self._end

    def remaining(self) -> float | None:
        """Seconds left, or None when there is no limit."""
        return None if self._end is None else max(0.0, self._end - self._clock())
