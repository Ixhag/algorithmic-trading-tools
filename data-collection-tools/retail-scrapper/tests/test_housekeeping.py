"""Old logs, blocked-page copies and diagnose folders are cleaned up; collected data never is."""

import os
import time

from retail_scrapper import config, fetch, storage
from retail_scrapper.config import load_config
from retail_scrapper.fetch import Fetcher, Page


def test_tidy_keeps_recent_files_and_never_touches_data(tmp_path, monkeypatch):
    logs, debug, raw = tmp_path / "logs", tmp_path / "debug", tmp_path / "raw"
    for d in (logs, debug, raw / "products"):
        d.mkdir(parents=True)
    monkeypatch.setattr(config, "LOGS", logs)
    monkeypatch.setattr(config, "DEBUG", debug)
    monkeypatch.setattr(storage, "RAW", raw)
    old = time.time() - 30 * 86400
    for i in range(35):
        f = logs / f"collect_2026-10-{i:02d}.log"
        f.write_text("x")
        os.utime(f, (old + i, old + i))
    (debug / "walmart_old.html").write_text("x")
    os.utime(debug / "walmart_old.html", (old, old))
    (debug / "walmart_new.html").write_text("x")
    for i in range(12):
        d = debug / f"diagnose_target_{i:02d}"
        d.mkdir()
        (d / "001.html").write_text("x")
        os.utime(d, (old + i, old + i))
    (raw / "products" / "old.parquet").write_bytes(b"x" * 2048)
    os.utime(raw / "products" / "old.parquet", (old, old))

    storage.tidy(log=lambda *a: None)
    assert len(list(logs.glob("*.log"))) == 30 and (logs / "collect_2026-10-34.log").exists()
    assert not (debug / "walmart_old.html").exists() and (debug / "walmart_new.html").exists()
    kept = sorted(d.name for d in debug.glob("diagnose_*"))
    assert len(kept) == 10 and kept[0] == "diagnose_target_02"
    assert (raw / "products" / "old.parquet").exists()
    assert storage.disk_use() == "2.0 KB"


def test_blocked_page_copies_capped_per_store(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "DEBUG", tmp_path)
    f = Fetcher(load_config())
    page = Page("https://www.walmart.com/ip/1", 403, "Access Denied", "browser", True)
    for _ in range(Fetcher.DEBUG_PER_STORE + 15):
        f.save_debug(page, "walmart")
    f.save_debug(page, "target")
    names = [p.name for p in tmp_path.iterdir()]
    assert sum(n.startswith("walmart") for n in names) <= Fetcher.DEBUG_PER_STORE
    assert any(n.startswith("target") for n in names)
