"""Checks that the data folder is really there before anything is written.

The data folder can be on an external drive. If that drive is unplugged, or another drive
got its letter, the tool must do nothing at all. The check:

1. the folder exists,
2. it holds the marker file `.gov-contracts-data` (written on first use),
3. if `storage.volume_serial` is set, the drive's serial number matches.

The default folder (`data` inside the project) is created with its marker automatically.
An external folder is only accepted after `run.bat init-data` wrote the marker there once,
so a wrong drive that happens to have the same letter is never written to.
"""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Config

MARKER = ".gov-contracts-data"


class DataDirUnavailable(Exception):
    """The data folder is missing or is not the expected one. Nothing may be written."""


@dataclass
class DataDirStatus:
    ok: bool
    path: str
    message: str
    filesystem: str = ""
    volume_serial: str = ""
    free_gb: float | None = None
    warnings: tuple = ()


def volume_info(path: Path) -> tuple[str, str]:
    """(filesystem name, volume serial as 8 hex digits) of the drive holding `path`.

    Windows only; returns ("", "") elsewhere or on any failure.
    """
    if not sys.platform.startswith("win"):
        return "", ""
    try:
        import ctypes

        anchor = Path(path).resolve().anchor or str(path)
        fs_name = ctypes.create_unicode_buffer(64)
        serial = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(anchor), None, 0, ctypes.byref(serial), None, None, fs_name, 64)
        if not ok:
            return "", ""
        return fs_name.value, f"{serial.value:08X}"
    except Exception:
        return "", ""


def _norm_serial(s) -> str:
    return str(s or "").replace("-", "").replace(" ", "").upper()


def _fs_warnings(filesystem: str) -> tuple:
    fs = filesystem.upper()
    if fs == "FAT32":
        return ("The data drive is FAT32: files over 4 GB cannot be written. Reformat as NTFS.",)
    if fs == "EXFAT":
        return ("The data drive is exFAT (no journaling): an unplugged drive can lose recent "
                "files. NTFS is recommended.",)
    return ()


def _write_marker(folder: Path) -> None:
    from .storage import atomic_write_text

    _, serial = volume_info(folder)
    atomic_write_text(folder / MARKER, json.dumps({
        "tool": "gov-contracts-scrapper",
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "volume_serial": serial,
    }, indent=2))


def check(cfg: Config, create: bool = True) -> DataDirStatus:
    """Status of the data folder. `create` lets the default in-project folder be made."""
    path = cfg.data_dir
    if not path.exists():
        if cfg.data_dir_is_default and create:
            path.mkdir(parents=True, exist_ok=True)
            _write_marker(path)
        else:
            return DataDirStatus(False, str(path),
                                 f"Data folder {path} is not there (drive unplugged?). Nothing was "
                                 f"written. If this is a new location, run:  run.bat init-data")
    if not (path / MARKER).exists():
        if cfg.data_dir_is_default and create:
            _write_marker(path)
        else:
            return DataDirStatus(False, str(path),
                                 f"Data folder {path} exists but has no {MARKER} marker file, so it "
                                 f"may be a different drive. Nothing was written. If this is the "
                                 f"right place, run:  run.bat init-data")
    filesystem, serial = volume_info(path)
    want = _norm_serial(cfg.get("storage.volume_serial"))
    if want and serial and want != serial:
        return DataDirStatus(False, str(path),
                             f"Drive serial is {serial} but config.yaml expects {want}: a different "
                             f"drive has this letter. Nothing was written.",
                             filesystem, serial)
    try:
        free_gb = shutil.disk_usage(path).free / 1e9
    except OSError:
        free_gb = None
    return DataDirStatus(True, str(path), "Data folder connected.", filesystem, serial,
                         free_gb, _fs_warnings(filesystem))


def require(cfg: Config) -> DataDirStatus:
    """Like check(), but raises DataDirUnavailable when the folder cannot be used."""
    status = check(cfg)
    if not status.ok:
        raise DataDirUnavailable(status.message)
    for sub in (cfg.raw, cfg.cache, cfg.raw_cache, cfg.debug, cfg.prices, cfg.exports):
        sub.mkdir(parents=True, exist_ok=True)
    return status


def init(cfg: Config) -> DataDirStatus:
    """Accept the configured data folder as the right one: create it and write the marker.

    Refuses a folder that already holds other files without a marker, so pointing the
    setting at the wrong place by mistake does not mix data into it.
    """
    path = cfg.data_dir
    if path.exists() and not (path / MARKER).exists():
        others = [p.name for p in path.iterdir()]
        if others:
            return DataDirStatus(False, str(path),
                                 f"{path} already contains other files ({', '.join(others[:5])}"
                                 f"{', ...' if len(others) > 5 else ''}). Choose an empty folder.")
    path.mkdir(parents=True, exist_ok=True)
    if not (path / MARKER).exists():
        _write_marker(path)
    return check(cfg, create=False)
