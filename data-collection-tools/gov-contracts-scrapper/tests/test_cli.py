import pytest

from gov_contracts_scrapper import cli, datadir, diagnose, storage
from gov_contracts_scrapper.config import Config
from gov_contracts_scrapper.fetch import Fetcher

from conftest import FakeResp, FakeSession

LISTING = ('<listing-with-preview article-id="4012345" x="1" article-title="Contracts For Nov. 13, 2026">'
           '<listing-with-preview article-id="4012001" article-title="Contracts for Nov. 12, 2026">')


def test_every_documented_command_is_registered():
    p = cli.build_parser()
    for argv in (["us"], ["canada"], ["live"], ["universe"], ["rematch"], ["sec"], ["prices"],
                 ["prices", "--jobs-only"], ["compact"], ["report"], ["export"], ["diagnose", "dow"],
                 ["scheduled"], ["status"], ["init-data"]):
        assert p.parse_args(argv).cmd == argv[0]


def test_missing_data_folder_stops_before_anything_runs(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    project.mkdir()
    cfg = Config(root=project, data_dir=tmp_path / "unplugged" / "data", settings={})
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    monkeypatch.setattr(cli, "run_step", lambda *a: pytest.fail("must not run"))
    with pytest.raises(SystemExit) as e:
        cli.main(["us"])
    assert e.value.code == cli.EXIT_NO_DATA_DIR
    assert "STOPPED" in capsys.readouterr().out
    assert not (tmp_path / "unplugged").exists()


def test_run_step_records_success_and_failure(cfg):
    def good(cfg, args, log, run_ts):
        return {"records_added": 7, "note": "fine"}

    def bad(cfg, args, log, run_ts):
        raise RuntimeError("boom")

    cli.COMMANDS.update({"_good": good, "_bad": bad})
    try:
        assert cli.run_step(cfg, "_good", None) is True
        assert cli.run_step(cfg, "_bad", None) is False
    finally:
        cli.COMMANDS.pop("_good"), cli.COMMANDS.pop("_bad")
    rows = storage.connect(cfg).execute(
        "SELECT command, ok, records_added, note FROM run_log ORDER BY command").fetchall()
    assert rows == [("_bad", False, 0, "RuntimeError: boom"), ("_good", True, 7, "fine")]


def test_diagnose_dow_reports_lists_and_saves_pages(cfg, monkeypatch):
    article = b"<p>Kratos, San Diego, California, was awarded a $12,500,000 contract</p>"
    session = FakeSession([FakeResp(200, LISTING), FakeResp(200, article)])
    real_init = Fetcher.__init__
    monkeypatch.setattr(Fetcher, "__init__", lambda self, cfg, **kw: real_init(
        self, cfg, session=session, sleep=lambda s: None, **kw))
    out = []
    assert diagnose.diagnose(cfg, "dow", log=out.append) == 0
    text = "\n".join(out)
    assert "2 contract lists found" in text and "Contracts For Nov. 13, 2026 (article 4012345)" in text
    assert session.calls[1]["url"].endswith("/Article/4012345/")
    assert "looks fine" in text
    assert len(list(cfg.debug.glob("diagnose_dow_*/*.html"))) == 2


def test_diagnose_reports_a_block(cfg, monkeypatch):
    session = FakeSession([FakeResp(403, b"Access Denied errors.edgesuite.net")])
    real_init = Fetcher.__init__
    monkeypatch.setattr(Fetcher, "__init__", lambda self, cfg, **kw: real_init(
        self, cfg, session=session, sleep=lambda s: None, **kw))
    out = []
    assert diagnose.diagnose(cfg, "dow", log=out.append) == 1
    assert "blocked" in "\n".join(out) and "PROBLEM" in out[-1]


def test_scheduled_run_survives_missing_settings_and_writes_reports(tmp_path, monkeypatch, capsys):
    """A PC with an empty .env and no network: every step fails soft and the reports are still written."""
    for k in ("SEC_CONTACT_NAME", "SEC_CONTACT_EMAIL", "ALPACA_API_KEY", "ALPACA_SECRET_KEY", "SAM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    cfg = Config(root=tmp_path, data_dir=tmp_path / "data", settings={
        "dow": {"enabled": False}, "usaspending": {"enabled": False}, "canada": {"enabled": False},
        "fetch": {"default": {"delay_seconds": 0, "jitter_seconds": 0, "max_retries": 0}}})
    datadir.require(cfg)
    real = Fetcher.__init__
    monkeypatch.setattr(Fetcher, "__init__", lambda self, cfg, **kw: real(
        self, cfg, session=FakeSession([FakeResp(500, "x")] * 50), sleep=lambda s: None, **kw))
    args = cli.build_parser().parse_args(["scheduled"])
    code = cli.cmd_scheduled(cfg, args)
    out = capsys.readouterr().out
    assert code == 0 and "Finished." in out and "=== report ===" in out
    assert "SEC needs SEC_CONTACT_NAME" in out and "Prices skipped" in out
    assert (cfg.reports / "us" / "latest.md").exists() and (cfg.reports / "canada" / "latest.md").exists()
    cmds = [r[0] for r in storage.connect(cfg).execute("SELECT command FROM run_log ORDER BY started_utc, command").fetchall()]
    assert set(cmds) == {"universe", "us", "canada", "sec", "prices", "compact", "report"}


def test_the_same_pipeline_never_runs_twice_at_once(cfg, capsys):
    import json, os
    from gov_contracts_scrapper import state
    ran = []
    cli.COMMANDS["_p"] = lambda cfg, args, log, run_ts: ran.append(1) or {}
    cli.LOCKS["_p"] = ["prices"]
    lock_file = cfg.cache / "locks" / "prices.lock"
    try:
        # Another live process holds the lock (the parent process of this test stands in for it).
        lock_file.parent.mkdir(parents=True)
        lock_file.write_text(json.dumps({"pid": os.getppid(), "time": __import__("time").time(), "started": "2026-11-16 00:30:00"}))
        assert cli.run_step(cfg, "_p", None) is True and ran == []
        assert "skipped" in capsys.readouterr().out and lock_file.exists()        # the other run's lock is left alone
        # A lock left by a crashed run (process gone) does not block anything.
        lock_file.write_text(json.dumps({"pid": 2**22 + 12345, "time": __import__("time").time(), "started": "x"}))
        assert cli.run_step(cfg, "_p", None) is True and ran == [1] and not lock_file.exists()
        # Too old to be believed.
        lock_file.write_text(json.dumps({"pid": os.getppid(), "time": 0, "started": "x"}))
        assert cli.run_step(cfg, "_p", None) is True and ran == [1, 1]
        with state.lock(cfg, "prices"):                                           # and a failing run still releases it
            assert lock_file.exists()
        assert not lock_file.exists()
    finally:
        cli.COMMANDS.pop("_p"), cli.LOCKS.pop("_p")
    notes = [r[0] for r in storage.connect(cfg).execute("SELECT note FROM run_log ORDER BY note").fetchall()]
    assert any(n.startswith("skipped: already running since 2026-11-16 00:30:00") for n in notes)


def test_sql_command(cfg, capsys):
    storage.append(cfg, "us_dow_awards", [{"source_record_id": f"d{i}", "awardee": "Kratos", "effective_amount": i} for i in range(5)],
                   "2026-11-13T22:05:00Z")
    args = cli.build_parser().parse_args(["sql", "SELECT awardee, sum(effective_amount) AS total FROM us_dow_awards GROUP BY 1"])
    assert cli.cmd_sql(cfg, args) == 0 and "Kratos   10.0" in capsys.readouterr().out
    args = cli.build_parser().parse_args(["sql", "SELECT * FROM us_dow_awards", "--rows", "2"])
    assert cli.cmd_sql(cfg, args) == 0 and "5 rows in total; showing 2" in capsys.readouterr().out
    args = cli.build_parser().parse_args(["sql", f"COPY (SELECT 1) TO '{(cfg.root / 'x.csv').as_posix()}'"])
    assert cli.cmd_sql(cfg, args) == 1 and not (cfg.root / "x.csv").exists()      # read-only, inside the data folder


def test_verify_finds_real_problems_and_cleans_leftovers(cfg):
    import os, time
    from gov_contracts_scrapper import state, verify
    out = []
    cfg.reference.mkdir(parents=True, exist_ok=True)
    (cfg.reference / "contractor_map.csv").write_text("country,pattern,ticker,exchange,company,active_from,active_to,notes\n"
                                                      "US,\\bKratos\\b,KTOS,,,,,\n", encoding="utf-8")
    assert verify.run(cfg, None, log=out.append)["note"] == "no problems found"
    storage.append(cfg, "us_dow_awards", [{"source_record_id": "d1"}, {"source_record_id": "d1"}, {"source_record_id": "d2"}], "2026-11-13T22:05:00Z")
    storage.append(cfg, "matches", [{"source": "dow", "record_id": "d1", "ticker": "KTOS"}, {"source": "dow", "record_id": "gone", "ticker": "X"}],
                   "2026-11-13T22:05:00Z")
    state.save_state(cfg, "dow", {"lists": {"99": {"status": "done"}}})
    state.save_state(cfg, "prices", {"quote_days": {"KTOS|2026-09-10": "done"}})
    old = cfg.raw / "us_dow_awards" / "half.parquet.tmp"
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    r = verify.run(cfg, None, log=out.append)
    assert r["failed"] and not old.exists()
    for text in ("us_dow_awards: 1 rows share a record id", "1 matches point to no stored award", "1 stored awards have no match row",
                 "1 Department of War lists are marked fetched", "1 quote days are marked done but have no file"):
        assert text in r["note"], text
    (cfg.raw / "matches" / "broken.parquet").write_bytes(b"not parquet")
    r = verify.run(cfg, None, log=out.append)
    assert "unreadable file" in r["note"] and "broken.parquet" in r["note"]


def test_status_command(cfg, capsys):
    assert cli.cmd_status(cfg, None) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "prices cap" in out


def test_verify_checks_the_contractor_map_and_daily_prices(cfg):
    import numpy as np
    import pandas as pd
    from gov_contracts_scrapper import verify
    cfg.reference.mkdir(parents=True, exist_ok=True)
    (cfg.reference / "contractor_map.csv").write_text(
        "country,pattern,ticker,exchange,company,active_from,active_to,notes\n"
        "US,\\bKratos\\b,KTOS,,,,,\n"
        "US,\\bNewco\\b,NEWC,,,,,\n"
        "US,\\bOldco\\b,OLDC,,,2024-05,2023-01,\n"
        "US,\\bBadDate\\b,BADD,,,May 2021,,\n"
        "US,\\bNoTicker\\b,,,,,,\n", encoding="utf-8")
    folder = cfg.prices / "bars_daily"
    folder.mkdir(parents=True, exist_ok=True)
    days = pd.date_range("2018-01-02", periods=300, freq="B", tz="UTC")
    close = np.full(300, 10.0)
    close[200:] = 2.0                                     # an unadjusted 5:1 split
    pd.DataFrame({"t": days, "ac": close}).to_parquet(folder / "KTOS.parquet")
    pd.DataFrame({"t": pd.date_range("2022-06-01", periods=50, freq="B", tz="UTC"), "ac": np.full(50, 5.0)}) \
        .to_parquet(folder / "NEWC.parquet")
    r = verify.run(cfg, None, log=lambda *_: None)
    assert r["failed"]
    for text in ("OLDC: active_from 2024-05 is after active_to 2023-01", "BADD: active_from 'May 2021'",
                 "no ticker for pattern", "NEWC: prices start 2022-06-01", "KTOS: split-adjusted close moved -80%"):
        assert text in r["note"], text
    assert "KTOS: prices start" not in r["note"]
