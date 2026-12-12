"""Department of War list: parser, collector and live watcher, on real saved pages
(tests/fixtures/dow, captured from war.gov on 2026-11-15)."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gov_contracts_scrapper import live, rawcache, state, storage
from gov_contracts_scrapper.collectors import dow, dow_parse
from gov_contracts_scrapper.fetch import Fetcher

from conftest import FakeResp, FakeSession

FIX = Path(__file__).parent / "fixtures" / "dow"
ET = ZoneInfo("America/New_York")


def fx(name):
    return (FIX / name).read_bytes().decode("utf-8")


LISTING, A2026 = fx("listing.html"), fx("article_4648154_2026.html")
A2024, A2020 = fx("article_3776517_2024_excerpt.html"), fx("article_2373904_2020_excerpt.html")


@pytest.fixture
def awards():
    return dow_parse.parse_article(A2026, "4648154")["awards"]


def one(awards, name):
    return next(r for r in awards if r["awardee"].startswith(name))


# Parser ---------------------------------------------------------------------------
@pytest.mark.parametrize("title,expected", [
    ("Contracts For May. 15, 2024", "2024-05-15"), ("Contracts for Sept. 8, 2026", "2026-09-08"),
    ("Contracts for June 3, 2026", "2026-06-03"), ("Contracts For Sep. 23, 2020", "2020-09-23"),
    ("Contracts for March 1, 2023", "2023-03-01"), ("Contracts For Jul 4 2022", "2022-07-04"),
    ("Contracts for February 30, 2023", None), ("Press briefing", None),
])
def test_title_dates(title, expected):
    assert dow_parse.parse_title_date(title) == expected


def test_listing():
    items = dow_parse.parse_listing(LISTING)
    assert [i["article_id"] for i in items] == ["4648154", "4647086", "4645969", "3776517", "2373904", "2358917"]
    assert items[0] == {"article_id": "4648154", "title": "Contracts for Nov. 13, 2026", "list_date": "2026-11-13",
                        "url": "https://www.war.gov/News/Contracts/Contract/Article/4648154/contracts-for-nov-13-2026/",
                        "published_date": "2026-11-13T17:02:16"}
    assert items[4]["list_date"] == "2020-10-06" and items[4]["published_date"] == "2020-10-06T17:03:58"
    assert dow_parse.parse_listing("<html>Access Denied</html>") == []


def test_article_totals_and_headings(awards):
    parsed = dow_parse.parse_article(A2026, "4648154")
    assert parsed["title"] == "Contracts for Nov. 13, 2026" and parsed["list_date"] == "2026-11-13"
    assert parsed["n_paragraphs"] == 11 and len(awards) == 25
    assert {r["agency"] for r in awards} == {"DEFENSE LOGISTICS AGENCY", "AIR FORCE", "NAVY", "ARMY",
                                             "DEFENSE HEALTH AGENCY"}
    assert one(awards, "Raytheon")["agency"] == "NAVY" and one(awards, "Noblis")["agency"] == "ARMY"
    assert len({r["source_record_id"] for r in awards}) == 25
    assert awards[0]["source_record_id"] == "dow:4648154:1:0"


def test_multi_award_shared_ceiling(awards):
    lc = [r for r in awards if r["para_index"] == 1]
    assert len(lc) == 12 and all(r["n_awardees"] == 12 and r["is_multiple_award"] and r["is_idiq"] for r in lc)
    assert lc[0]["awardee"] == "LC Industries Inc." and lc[0]["awardee_location"] == "Durham, North Carolina"
    assert lc[0]["contract_number"] == "SPE8EN-27-D-0001" and lc[11]["contract_number"] == "SPE8EN-27-D-0012"
    assert lc[2]["awardee"] == "Alabama Institute for Deaf & Blind"
    assert lc[5]["awardee"] == "The Lighthouse for the Blind Inc." and lc[5]["awardee_location"] == "Seattle Washington"
    assert lc[0]["amount_headline"] == 985_000_000 and lc[0]["effective_amount"] == pytest.approx(985e6 / 12)
    assert not lc[0]["small_business"]            # "**" is "Mandatory source" in this list, not small business
    assert not lc[0]["is_modification"]           # "no option periods" does not make it a modification
    assert "SPE8EN-25-R-0004" not in lc[0]["contract_numbers"]      # that is the solicitation


def test_will_compete_for_each_order(awards):
    kci = [r for r in awards if r["para_index"] == 11]
    assert [r["awardee"] for r in kci] == ["KCI Technologies - Pennoni Associates JV", "Prime AE Group Inc.",
                                           "Marine Solutions Inc."]
    assert kci[1]["contract_number"] == "W912EE-27-D-A002"
    assert kci[0]["effective_amount"] == 12_000_000 and kci[0]["amount_obligated"] is None
    assert kci[0]["work_locations"] == "determined with each order"
    assert kci[0]["competition"] == "Three bids were solicited with three received."


def test_modification_with_several_funding_lines(awards):
    ng = one(awards, "Northrop")
    assert ng["awardee_location"] == "Linthicum Heights, Maryland" and ng["is_modification"] and not ng["is_idiq"]
    assert ng["amount_headline"] == 79_608_480
    assert ng["amount_obligated"] == 19_688_883 + 2_843_160 + 35_937_544 + 11_372_640 + 9_766_253
    assert ng["contract_number"] == "FA8615-17-C-6047" and ng["completion_date"] == "Dec. 31, 2027"
    assert ng["contracting_activity"] == "Air Force Life Cycle Management Center, Wright-Patterson Air Force Base, Ohio"
    assert ng["funding"].startswith("Fiscal 2027 procurement funds") and ng["raw_paragraph"].startswith("Northrop")


def test_single_awards(awards):
    ray = one(awards, "Raytheon")
    assert ray["contract_number"] == "N0001925C0104"
    assert ray["work_locations"] == ("McKinney, Texas (65.7%); Forest, Mississippi (20.4%); "
                                     "El Segundo, California (13.4%); Andover, Massachusetts (0.5%)")
    assert ray["completion_date"] == "May 2029" and "not competitively procured" in ray["competition"]
    shamrock = one(awards, "United Food")
    assert shamrock["awardee"] == "United Food Service Inc., doing business as Shamrock Foods Co."
    assert shamrock["awardee_location"] == "Aurora, Colorado" and shamrock["contract_number"] == "SPE300-27-D-3003"
    assert shamrock["completion_date"] == "Oct. 16, 2027" and shamrock["work_locations"] == "Colorado and Wyoming"
    noblis = one(awards, "Noblis")
    assert noblis["amount_headline"] == 11_400_461 == noblis["amount_obligated"]
    assert noblis["contracting_activity"].startswith("U.S. Army Corps of Engineers' Humphreys")
    kraus = one(awards, "Kraus")
    assert kraus["contract_numbers"] == "W58RGZ-26-G-0011;W58RGZ-27-F-A060"
    ins = one(awards, "Insignia")
    assert ins["small_business"] and ins["is_modification"] and ins["contract_number"] == "HT001126CE001"
    assert ins["amount_obligated"] == 0           # "No funds were obligated at the time of option exercise"


def test_correction_paragraph(awards):
    c = one(awards, "Georgia Tech")
    assert c["is_correction"] and c["note_type"] == "correction"
    assert c["awardee"] == "Georgia Tech Applied Research Corp." and c["awardee_location"] == "Atlanta, Georgia"
    assert c["contract_number"] == "FA8730-23-F-0045" and c["amount_headline"] == 14_893_202
    assert sum(r["is_correction"] for r in awards) == 1


def test_correction_links_to_the_award_in_the_same_article():
    page = ('<div class="body"><p>Acme Corp., Dayton, Ohio, was awarded a $50,000,000 firm-fixed-price contract for '
            'widgets and many other things that make this paragraph long enough to count (FA8615-26-C-0001).</p>'
            '<p>CORRECTION: The contract announced on Nov. 2, 2026, for Acme Corp., Dayton, Ohio, for a $50,000,000 '
            'contract (FA861526C0001) was announced with the wrong amount.</p></div>')
    rows = dow_parse.parse_article(page, "9")["awards"]
    assert rows[1]["corrects_record_id"] == rows[0]["source_record_id"] == "dow:9:0:0"


def test_2024_layout_amount_per_awardee():
    rows = dow_parse.parse_article(A2024, "3776517")["awards"]
    assert [(r["awardee"], r["contract_number"], r["effective_amount"]) for r in rows] == [
        ("Foster Fuels", "SPE605-24-D-4002", 442_052_621), ("La Casa Del Comionero", "SPE605-24-D-4003", 52_060_709)]
    assert rows[0]["amount_headline"] == 442_052_621 + 52_060_709 and rows[0]["n_awardees"] == 2
    assert all(r["small_business"] and r["is_multiple_award"] and not r["is_modification"] for r in rows)
    assert rows[0]["completion_date"] == "May 31, 2029"
    assert rows[0]["contracting_activity"] == "Defense Logistics Agency Energy, Fort Belvoir, Virginia"


def test_2020_layout_and_update_paragraph():
    parsed = dow_parse.parse_article(A2020, "2373904")
    maersk, celina = parsed["awards"]
    assert parsed["list_date"] == "2020-10-06" and parsed["n_paragraphs"] == 1
    assert maersk["agency"] == "U.S. TRANSPORTATION COMMAND" and maersk["awardee"] == "Maersk Line Ltd."
    assert maersk["amount_headline"] == 173_052_625 and maersk["contract_number"] == "HTC711-19-D-W026"
    assert maersk["is_modification"] and "\xa0" not in maersk["raw_paragraph"]
    assert celina["note_type"] == "update" and celina["awardee"] == "Celina Tent" and celina["small_business"]
    assert celina["amount_headline"] is None and celina["agency"] == "DEFENSE LOGISTICS AGENCY"


def test_non_award_paragraphs_are_ignored():
    assert dow_parse.parse_paragraph("*Small business") == []
    assert dow_parse.parse_paragraph("Short note about $7.5 million thresholds.") == []
    assert dow_parse.parse_article("<html><body>Access Denied</body></html>", "1")["awards"] == []
    assert dow_parse.normalise_contract("w912ee-27-d-a001") == "W912EE27DA001"
    assert dow_parse.amounts("a $1.2 billion ceiling and $7.5 million") == [1.2e9, 7.5e6]


def test_compact_page_keeps_everything_the_parser_needs():
    small = dow_parse.compact_page(A2026)
    assert len(small) < len(A2026)
    assert dow_parse.parse_article(small, "4648154") == dow_parse.parse_article(A2026, "4648154")


# Collector ------------------------------------------------------------------------
class FakeMatcher:
    """Stands in for the stage-3 matcher: Northrop and Raytheon are 'public'."""

    def match_rows(self, source, rows, name_field, date_field):
        for r in rows:
            for pattern, ticker in (("Northrop Grumman", "NOC"), ("Raytheon", "RTX")):
                if pattern in r[name_field]:
                    yield r, {"ticker": ticker, "exchange": "NYSE", "country": "US", "pattern": pattern,
                              "matched_name": r[name_field], "matched_field": name_field}


def site(listing_pages, extra=None):
    """A fake war.gov: listing pages by number, articles by id."""
    articles = {"4648154": A2026, "3776517": A2024, "2373904": A2020, **(extra or {})}

    class Site(FakeSession):
        def request(self, method, url, params=None, json=None, headers=None, timeout=None):
            self.calls.append({"url": url})
            if "?Page=" in url:
                return FakeResp(200, listing_pages.get(int(url.split("=")[1]), "<html></html>"))
            aid = url.split("/Article/")[1].split("/")[0]
            page = articles.get(aid)
            return FakeResp(200, page) if page else FakeResp(404, "not found")

    return Site()


def only(ids):
    """The listing fixture cut down to some article ids."""
    parts = LISTING.split("<listing-titles-only")
    return parts[0] + "".join("<listing-titles-only" + p for p in parts[1:] if any(f'"{i}"' in p for i in ids))


def collector(cfg, session, matcher=None):
    f = Fetcher(cfg, run_ts="2026-11-13T22:05:00Z", session=session, sleep=lambda s: None)
    return dow.DowCollector(cfg, f, "2026-11-13T22:05:00Z", log=lambda m: None, matcher=matcher), f


def test_run_stores_lists_caches_articles_and_backfills(cfg):
    cfg.settings["backfill"] = {"start_date": "2020-10-01"}
    s = site({1: only(["4648154"]), 2: only(["3776517"]), 3: only(["2373904", "2358917"])})
    col, f = collector(cfg, s)
    result = col.run(state.Deadline(0))
    f.close()
    assert result["lists_added"] == 3 and result["records_added"] == 0
    assert "no usable contractor_map.csv" in result["note"] and "listing backfill complete" in result["note"]
    rows = storage.connect(cfg).execute(
        "SELECT article_id, list_date, source, published_date, n_paragraphs, n_awards FROM us_dow_lists "
        "ORDER BY list_date").fetchall()
    assert rows == [("2373904", "2020-10-06", "war.gov", "2020-10-06T17:03:58", 1, 2),
                    ("3776517", "2024-05-15", "war.gov", "2024-05-15T17:00:00", 1, 2),
                    ("4648154", "2026-11-13", "war.gov", "2026-11-13T17:02:16", 11, 25)]
    assert rawcache.keys(cfg, "dow") == ["2020/2373904.html", "2024/3776517.html", "2026/4648154.html"]
    assert not storage.has_table(cfg, "us_dow_awards")          # no private-company rows are ever stored
    st = state.load_state(cfg, "dow")
    assert st["lists"]["2358917"]["status"] == "skipped"         # Sep 2020 is before the start date
    assert st["backfill_page"] == 3 and st["backfill_done"]      # page 4 was empty

    # The next run only looks at page 1 and fetches nothing twice.
    col2, f2 = collector(cfg, s)
    n_before = len(s.calls)
    result2 = col2.run(state.Deadline(0))
    assert result2["lists_added"] == 0
    assert [c["url"].split("?")[1] for c in s.calls[n_before:]] == ["Page=1"]


def test_only_matched_public_company_awards_are_stored(cfg):
    col, f = collector(cfg, site({1: only(["4648154"])}), FakeMatcher())
    result = col.run(state.Deadline(0))
    f.close()
    assert result["records_added"] == 3
    con = storage.connect(cfg)
    got = con.execute("SELECT a.awardee, m.ticker, a.amount_headline, a.first_seen_utc, a.published_date, a.agency "
                      "FROM us_dow_awards a JOIN matches m ON m.record_id = a.source_record_id "
                      "ORDER BY a.amount_headline DESC").fetchall()
    assert [(g[0], g[1], g[2]) for g in got] == [("Northrop Grumman Systems Corp.", "NOC", 79608480.0),
                                                 ("Raytheon Co.", "RTX", 42121481.0),
                                                 ("Northrop Grumman Systems Corp.", "NOC", 19978104.0)]
    assert got[0][3].endswith("Z") and got[0][4] == "2026-11-13T17:02:16" and got[0][5] == "AIR FORCE"
    assert con.execute("SELECT DISTINCT published_utc FROM us_dow_awards").fetchall() == [("2026-11-13T22:02:16Z",)]


def test_time_box_stops_cleanly_and_resumes(cfg):
    s = site({1: only(["4648154", "3776517", "2373904"])})
    col, f = collector(cfg, s)
    t = [0.0]
    deadline = state.Deadline(1, clock=lambda: t[0])
    real = col.fetch_article
    col.fetch_article = lambda item: (real(item), t.__setitem__(0, 61))[0]     # time runs out after one article
    col.run(deadline)
    assert col.added_lists == 1
    assert [i["status"] for i in state.load_state(cfg, "dow")["lists"].values()].count("pending") == 2
    col2, _ = collector(cfg, s)
    col2.run(state.Deadline(0))
    assert col2.added_lists == 2


def test_unreadable_listing_does_not_end_the_backfill(cfg):
    s = FakeSession([FakeResp(500, "x")] * 20)
    col, f = collector(cfg, s)
    col.run(state.Deadline(0))
    st = state.load_state(cfg, "dow")
    assert not st["backfill_done"] and st["backfill_page"] == 1


def test_a_403_stops_the_run_and_keeps_what_was_done(cfg):
    class Blocking(FakeSession):
        def request(self, method, url, **kw):
            self.calls.append({"url": url})
            if "?Page=" in url:
                return FakeResp(200, only(["4648154", "3776517"]))
            return FakeResp(200, A2026) if "4648154" in url else FakeResp(403, "Access Denied")

    s = Blocking()
    col, f = collector(cfg, s)
    result = col.run(state.Deadline(0))
    assert col.blocked and "BLOCKED" in result["note"] and col.added_lists == 1
    assert len(s.calls) == 3                                     # nothing more after the 403
    st = state.load_state(cfg, "dow")["lists"]
    assert st["4648154"]["status"] == "done" and st["3776517"]["status"] == "pending"


def test_article_that_keeps_failing_is_recovered_from_the_internet_archive(cfg):
    class Archive(FakeSession):
        def request(self, method, url, params=None, **kw):
            self.calls.append({"url": url, "params": params})
            if "?Page=" in url:
                return FakeResp(200, only(["2373904"]) if url.endswith("=1") else "")
            if "cdx" in url:
                if "defense.gov" in params["url"]:
                    return FakeResp(200, '[["original","timestamp","statuscode"],'
                                         '["https://www.defense.gov/News/Contracts/Contract/Article/2373904/","20201007010203","200"]]')
                return FakeResp(200, "<html>503 busy</html>")       # an HTML error instead of JSON
            if "web.archive.org/web/" in url:
                return FakeResp(200, A2020)
            return FakeResp(404, "gone")

    s = Archive()
    for _ in range(dow.MAX_TRIES):
        col, f = collector(cfg, s)
        col.run(state.Deadline(0))
    assert state.load_state(cfg, "dow")["lists"]["2373904"]["status"] == "done"
    assert storage.connect(cfg).execute("SELECT source, list_date FROM us_dow_lists").fetchall() == [
        ("wayback", "2020-10-06")]
    assert any("20201007010203id_/" in c["url"] for c in s.calls)


# Live watcher -----------------------------------------------------------------------
class Clock:
    def __init__(self, start):
        self.t = start
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        from datetime import timedelta
        self.sleeps.append(s)
        self.t += timedelta(seconds=s)


def run_live(cfg, session, start, matcher=None, monkeypatch=None):
    clock = Clock(start)
    f = Fetcher(cfg, session=session, sleep=lambda s: None)
    if monkeypatch:
        monkeypatch.setattr(dow, "get_matcher", lambda cfg: matcher)
    out = []
    result = live.run(cfg, None, log=out.append, run_ts="2026-11-13T21:55:00Z", sleep=clock.sleep,
                      now=clock.now, fetcher=f)
    return result, clock, out


def test_live_waits_polls_and_writes_the_report(cfg, monkeypatch):
    old = only(["4647086"])                       # yesterday's list is on top until the new one is posted

    class Live(FakeSession):
        def request(self, method, url, **kw):
            self.calls.append({"url": url})
            if "?Page=" in url:
                n = sum("?Page=" in c["url"] for c in self.calls)
                return FakeResp(200, old if n < 4 else only(["4648154", "4647086"]))
            return FakeResp(200, A2026)

    s = Live()
    # Seed: the daily run already knows yesterday's list.
    state.save_state(cfg, "dow", {"lists": {"4647086": {"article_id": "4647086", "status": "done",
                                                        "list_date": "2026-11-12"}}})
    result, clock, out = run_live(cfg, s, datetime(2026, 11, 13, 16, 40, tzinfo=ET), FakeMatcher(), monkeypatch)
    assert clock.sleeps[0] == 15 * 60                                  # waited until 16:55
    assert all(90 <= w <= 120 for w in clock.sleeps[1:]) and len(clock.sleeps) == 4
    assert sum("?Page=" in c["url"] for c in s.calls) == 4 and len(s.calls) == 5   # one request per poll
    assert result["records_added"] == 3 and "list stored at" in result["note"]
    report = (cfg.reports / "us" / "live" / "dow_2026-11-13.md").read_text()
    assert "Awards to public companies (3)" in report and "Posted by war.gov: 2026-11-13T17:02:16" in report
    lines = [ln for ln in report.splitlines() if ln.startswith("| Northrop") or ln.startswith("| Raytheon")]
    assert lines[0].startswith("| Northrop Grumman Systems Corp. | NOC | Air Force | $79,608,480")
    assert "| RTX |" in lines[1] and "modification" in lines[1]
    assert storage.connect(cfg).execute("SELECT count(*) FROM us_dow_awards").fetchone()[0] == 3


def test_live_without_matcher_lists_everything_and_says_so(cfg, monkeypatch):
    s = site({1: only(["4648154"])})
    result, clock, out = run_live(cfg, s, datetime(2026, 11, 13, 17, 5, tzinfo=ET), None, monkeypatch)
    report = (cfg.reports / "us" / "live" / "dow_2026-11-13.md").read_text()
    assert "All awards (25)" in report and "no usable contractor_map.csv" in report
    assert "shared by 12" in report and "CORRECTION" in report and "IDIQ ceiling" in report


def test_live_does_nothing_on_weekends_or_after_hours(cfg):
    s = FakeSession()
    r1, _, _ = run_live(cfg, s, datetime(2026, 11, 14, 17, 0, tzinfo=ET))
    r2, _, _ = run_live(cfg, s, datetime(2026, 11, 13, 19, 0, tzinfo=ET))
    assert r1["note"] == "weekend" and r2["note"] == "after hours" and s.calls == []


def test_live_gives_up_at_the_end_time_and_stops_on_a_block(cfg):
    s = site({1: only(["4647086"])})
    state.save_state(cfg, "dow", {"lists": {"4647086": {"article_id": "4647086", "status": "done"}}})
    result, clock, _ = run_live(cfg, s, datetime(2026, 11, 13, 18, 20, tzinfo=ET))
    assert result["note"] == "today's list did not appear" and 1 <= len(s.calls) <= 7

    blocked = FakeSession([FakeResp(403, "Access Denied")])
    result, clock, out = run_live(cfg, blocked, datetime(2026, 11, 13, 17, 0, tzinfo=ET))
    assert result["note"].startswith("stopped") and len(blocked.calls) == 1 and clock.sleeps == []
