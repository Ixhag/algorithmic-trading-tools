"""The console status (winget style): window cleared, one line redrawn in place, everything else
to a log file; off when output already goes to a file. Whole-run estimate and per-company part."""

import io
import json
import sys

from retail_scrapper import progress
from retail_scrapper.progress import Status, fmt_secs


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


def test_off_when_output_is_a_file(tmp_path):
    out = io.StringIO()
    with Status(stream=out, log_dir=tmp_path) as st:
        st.update("amazon", "pages", 5, 10)
        print("hello")
    assert "\r" not in out.getvalue() and st.enabled is False and not list(tmp_path.iterdir())


def test_one_line_on_screen_details_in_log(tmp_path):
    out = FakeTTY()
    st = Status(stream=out, log_dir=tmp_path, clear=False, speeds_file=tmp_path / "speeds.json")
    saved = (sys.stdout, sys.stderr)
    with st:
        st.plan(["SN"], {"SN": "SharkNinja"}, 1)
        st.update("amazon", "pages", 0, 10)
        print("  amazon: error on product X: Timeout")
        print("[shelf] SN Ninja ...")
    assert (sys.stdout, sys.stderr) == saved
    screen = out.getvalue()
    assert "\r" in screen and "▒" in screen
    assert "Ninja ..." not in screen and screen.count("\n") == 1            # only the one line
    log = st.log_path.read_text()
    assert "error on product X" in log and "[shelf] SN Ninja" in log and st.problems == 1


def test_whole_run_estimate_and_company_part(monkeypatch, tmp_path):
    clock = [1000.0]
    monkeypatch.setattr(progress.time, "time", lambda: clock[0])
    st = Status(stream=FakeTTY(), enabled=True, speeds_file=tmp_path / "speeds.json")
    st.start = clock[0]
    st.page_secs = {"walmart": 2.0}
    st.plan(["SN", "HBB"], {"SN": "SharkNinja", "HBB": "Hamilton Beach"}, 2)
    assert "estimating" in st.line() and "Companies 0/2 listed" in st.line()

    # Listing: in 100 s walmart has listed 2 of 4 companies and queued 50 product pages.
    st.update("walmart", "shelf", 0, 4)
    st.update("target", "shelf", 0, 4)
    clock[0] += 100
    st.update("walmart", "shelf", 2, 4)
    st.company_listed("SN", "walmart", 50)
    st.store_listed["walmart"] = 2
    # left: 2 more companies at 50 s + (50 / 2 * 4 = 100 pages expected) at 2 s = 100 + 200 s
    assert st.store_left("walmart") == 300
    frac, left = st.estimate()
    assert left == 300 and abs(frac - 100 / 400) < 1e-9                    # 25% of the whole run
    line = st.line(width=200)
    assert "25%" in line and "~0:05:00 left" in line and line.count("█") == 8
    assert "SN SharkNinja: stores 1/2" in line

    # Product pages: SN queued at both stores; 3 of 5 read -> the company part shows it.
    st.company_listed("SN", "target", 0)
    st.pages_planned("walmart", {"SN": 5}, ["SN", "HBB"])
    st.pages_planned("target", {}, ["SN", "HBB"])
    for _ in range(3):
        st.page_done("SN")
    assert "SN SharkNinja: stores 2/2, pages 3/5" in st.line(width=200)
    st.page_done("SN")
    st.page_done("SN")
    st.company_listed("HBB", "walmart", 0)
    st.company_listed("HBB", "target", 0)
    assert "Companies 2/2 done" in st.line(width=200)        # SN read; HBB had no pages to read

    st.finish("walmart")
    st.finish("target")
    assert st.estimate() == (1.0, 0.0) and "done" in st.line()


def test_page_speeds_remembered_for_next_run(monkeypatch, tmp_path):
    clock = [0.0]
    monkeypatch.setattr(progress.time, "time", lambda: clock[0])
    f = tmp_path / "speeds.json"
    st = Status(stream=FakeTTY(), enabled=True, clear=False, speeds_file=f)
    with st:
        st.update("walmart", "pages", 0, 100)
        clock[0] += 60
        st.update("walmart", "pages", 30, 100)       # 2 s per page
    assert json.loads(f.read_text())["walmart"] == 2.0
    assert Status(stream=FakeTTY(), speeds_file=f).page_secs["walmart"] == 2.0
    assert fmt_secs(3725) == "1:02:05"
