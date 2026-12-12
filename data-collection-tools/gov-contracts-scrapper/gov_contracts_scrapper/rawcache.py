"""Compressed cache of raw downloaded pages and files, per source.

Only awards to public companies are stored in the tables, so the raw downloads are kept
under <data_dir>/cache/raw/<source>/ and `run.bat rematch` can pick up awards to companies
added to contractor_map.csv later without downloading anything again.
"""

from __future__ import annotations

import gzip
import re
from pathlib import Path

from .config import Config
from .storage import atomic_write_bytes

_UNSAFE = re.compile(r"[^A-Za-z0-9._\-/]+")


def _path(cfg: Config, source: str, key: str) -> Path:
    key = _UNSAFE.sub("_", str(key).replace("\\", "/")).strip("/")
    parts = [p for p in key.split("/") if p not in ("", ".", "..")]
    if not parts:
        raise ValueError("empty cache key")
    return cfg.raw_cache.joinpath(source, *parts[:-1], parts[-1] + ".gz")


def put(cfg: Config, source: str, key: str, data: bytes | str) -> Path:
    """Store one raw download. `key` may contain folders, e.g. "2024/3741245.html"."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    path = _path(cfg, source, key)
    atomic_write_bytes(path, gzip.compress(data, compresslevel=6))
    return path


def exists(cfg: Config, source: str, key: str) -> bool:
    return _path(cfg, source, key).exists()


def get(cfg: Config, source: str, key: str) -> bytes | None:
    path = _path(cfg, source, key)
    if not path.exists():
        return None
    try:
        return gzip.decompress(path.read_bytes())
    except (OSError, EOFError):
        return None      # damaged file: treat as not cached, it will be downloaded again


def get_text(cfg: Config, source: str, key: str) -> str | None:
    data = get(cfg, source, key)
    return None if data is None else data.decode("utf-8", errors="replace")


def keys(cfg: Config, source: str) -> list[str]:
    """Every key cached for a source, sorted."""
    base = cfg.raw_cache / source
    if not base.exists():
        return []
    return sorted(p.relative_to(base).as_posix()[:-3] for p in base.rglob("*.gz"))
