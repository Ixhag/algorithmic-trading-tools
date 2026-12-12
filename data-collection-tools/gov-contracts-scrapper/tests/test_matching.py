"""Universe, contractor map, matching, unmatched report and rematch."""

import io
import json
import shutil
from pathlib import Path

import pandas as pd
import pytest

from gov_contracts_scrapper import matching, pipeline_us, rawcache, state, storage, universe
from gov_contracts_scrapper.collectors import dow, dow_parse
from gov_contracts_scrapper.fetch import Fetcher

from conftest import FakeResp, FakeSession

ROOT = Path(__file__).parent.parent
A2026 = (Path(__file__).parent / "fixtures" / "dow" / "article_4648154_2026.html").read_bytes().decode()
SEC = json.dumps({"fields": ["cik", "name", "ticker", "exchange"], "data": [
    [1069258, "KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", "KTOS", "Nasdaq"],
    [1133421, "NORTHROP GRUMMAN CORP /DE/", "NOC", "NYSE"],
    [1047122, "RTX Corp", "RTX", "NYSE"],
    [99999, "Some OTC Shell Inc", "SHLL", "OTC"],
    [1368622, "AeroVironment Inc", "AVAV", "Nasdaq"]]})


def write_map(cfg, lines):
    cfg.reference.mkdir(parents=True, exist_ok=True)
    (cfg.reference / "contractor_map.csv").write_text(
        "country,pattern,ticker,exchange,company,active_from,active_to,notes\n" + "\n".join(lines) + "\n", encoding="utf-8")


def tmx_workbook():
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xl:
        pd.DataFrame([["TSX issuers as of October 2026", None, None], ["Exchange", "Name", "Root Ticker"],
                      ["TSX", "Calian Group Ltd.", "CGY"], ["TSX", "MDA Space Ltd.", "MDA"]]).to_excel(
            xl, sheet_name="TSX Issuers", header=False, index=False)
        pd.DataFrame([["Exchange", "Name", "Root Ticker"], ["TSXV", "Kraken Robotics Inc.", "PNG"]]).to_excel(
            xl, sheet_name="TSXV Issuers", header=False, index=False)
    return buf.getvalue()


def test_clean_company_name():
    assert universe.clean_company_name("KRATOS DEFENSE & SECURITY SOLUTIONS, INC.") == "Kratos Defense & Security Solutions"
    assert universe.clean_company_name("NORTHROP GRUMMAN CORP /DE/") == "Northrop Grumman"
    assert universe.clean_company_name("Calian Group Ltd.") == "Calian"


def test_universe_refresh_builds_one_list_and_keeps_old_copy_on_failure(cfg):
    s = FakeSession([FakeResp(200, SEC + " " * 1000), FakeResp(200, tmx_workbook())])
    f = Fetcher(cfg, session=s, sleep=lambda x: None)
    uni = universe.refresh(cfg, f, log=lambda m: None, force=True)
    assert s.calls[0]["headers"]["User-Agent"] == "Test Person test@example.com"      # SEC contact
    assert set(uni["ticker"]) == {"KTOS", "NOC", "RTX", "AVAV", "CGY", "MDA", "PNG"}   # OTC shell dropped
    assert dict(zip(uni["ticker"], uni["exchange"]))["PNG"] == "TSXV"
    assert len(universe.load(cfg)) == 7
    # Both downloads fail next time: the previous lists are still used.
    f2 = Fetcher(cfg, session=FakeSession([FakeResp(404, "x"), FakeResp(404, "x")]), sleep=lambda x: None)
    assert len(universe.refresh(cfg, f2, log=lambda m: None, force=True)) == 7
    # Not due yet: nothing is requested at all.
    s3 = FakeSession()
    universe.refresh(cfg, Fetcher(cfg, session=s3, sleep=lambda x: None), log=lambda m: None)
    assert s3.calls == []


def test_rules_dates_countries_and_bad_lines(cfg):
    write_map(cfg, [r"US,\bKratos\b,KTOS,,,,,", r"US,\bManTech\b,MANT,,,,2022-09,", r"US,\bLeonardo DRS,DRS,,,2022-11,,",
                    r"US,\bKBR\b|\bKellogg Brown,KBR,NYSE,,,,", r"CA,\bCalian\b,CGY,TSX,,,,", r"US,(unclosed,BAD,,,,,",
                    r"US,\bNoTicker,,,,,,", r"#US,\bCommented,XX,,,,,"])
    m = matching.Matcher(cfg, log=lambda x: None)
    assert len(m.rules) == 5 and len(m.problems) == 2
    assert m.match_name("Kratos Unmanned Aerial Systems Inc.", "2024-01-05").ticker == "KTOS"
    assert m.match_name("KRATOS DEFENSE", None).ticker == "KTOS"                    # case-insensitive
    assert m.match_name("Kellogg Brown & Root Services", "2020-01-01").exchange == "NYSE"
    assert m.match_name("Skbrx Inc.", "2020-01-01") is None                         # word-bound
    assert m.match_name("ManTech Advanced Systems", "2022-09-13").ticker == "MANT"  # whole month counts
    assert m.match_name("ManTech Advanced Systems", "2022-10-01") is None           # acquired
    assert m.match_name("Leonardo DRS Inc.", "2021-06-01") is None                  # not listed yet
    assert m.match_name("Leonardo DRS Inc.", "2023-06-01").ticker == "DRS"
    assert m.match_name("Calian Ltd.", "2024-01-01", "US") is None                  # CA rules: Canadian sources only
    assert m.match_name("Calian Ltd.", "2024-01-01", "CA").ticker == "CGY"
    assert m.match_name("Kratos Canada", "2024-01-01", "CA").ticker == "KTOS"       # US rules also apply in Canada
    assert matching.country_of("ca_grants") == "CA" and matching.country_of("usaspending") == "US"


def test_seed_map_in_the_project_is_valid():
    """The shipped reference/contractor_map.csv: every pattern compiles, known names map."""
    class C:
        reference = ROOT / "reference"
    rules, problems = matching.load_rules(C)
    assert problems == [] and len(rules) > 180
    def tick(name, day="2024-06-03", country="US"):
        hit = next((r for r in rules if (r.country == country or (country == "CA" and r.country == "US"))
                    and r.regex.search(name) and r.active_on(day)), None)
        return hit.ticker if hit else None
    assert tick("Kratos Defense & Security Solutions Inc.") == "KTOS"
    assert tick("Huntington Ingalls Inc.") == "HII" and tick("BWX Technologies Inc.") == "BWXT"
    assert tick("CACI Inc. - Federal") == "CACI" and tick("Science Applications International Corp.") == "SAIC"
    # Large primes are deliberately NOT mapped: their awards are not collected.
    assert tick("Northrop Grumman Systems Corp.") is None and tick("Raytheon Co.", "2024-05-01") is None
    assert tick("Lockheed Martin Corp.") is None and tick("Boeing Co.") is None and tick("Microsoft Corp.") is None
    assert tick("L3 Technologies Inc.", "2020-03-01") is None and tick("Huntington-Ingalls Industries Inc.") == "HII"
    assert tick("Booze Allen Hamilton Inc.") == "BAH" and tick("Collins Elbit Vision Systems LLC") is None
    assert tick("Calumet County Highway Department") is None and tick("Smoogle LLC") is None
    assert tick("Aerojet Rocketdyne Inc.", "2023-01-10") == "AJRD" and tick("Aerojet Rocketdyne Inc.", "2024-01-10") is None
    assert tick("Vectrus Systems Corp.", "2021-03-01") == "VEC" and tick("Vectrus Systems LLC", "2023-03-01") == "VVX"
    assert tick("Lockheed Martin Canada Inc.", country="CA") == "LMT" and tick("Calian Ltd.", country="CA") == "CGY"
    assert tick("Héroux-Devtek Inc.", "2024-01-01", "CA") == "HRX"


def setup_run(cfg):
    write_map(cfg, [r"US,\bRaytheon\b,RTX,,,,,", r"US,\bNoblis\b,NBLS,,,,,"])
    (cfg.cache / "universe").mkdir(parents=True, exist_ok=True)
    universe.parse_sec_tickers(SEC).assign(clean_name=lambda d: d["company"].map(universe.clean_company_name))[
        universe.COLUMNS].to_csv(cfg.cache / "universe" / "universe.csv", index=False)


class Site(FakeSession):
    def request(self, method, url, **kw):
        self.calls.append({"url": url})
        if "Page=1" in url:
            return FakeResp(200, 'article-id="4648154" article-title="Contracts for Nov. 13, 2026" '
                                 'article-url="https://www.war.gov/News/Contracts/Contract/Article/4648154/x/" '
                                 'publish-date-jss="2026-11-13T17:02:16"')
        return FakeResp(200, A2026 if "4648154" in url else "")


def test_us_pipeline_matches_stores_and_reports_unmatched(cfg, monkeypatch):
    setup_run(cfg)
    s = Site()
    real = Fetcher.__init__
    monkeypatch.setattr(Fetcher, "__init__", lambda self, cfg, **kw: real(self, cfg, session=s, sleep=lambda x: None, **kw))
    out = []
    args = type("A", (), {"sources": "dow", "max_minutes": None})()
    result = pipeline_us.run(cfg, args, log=out.append, run_ts="2026-11-13T22:41:00Z")
    assert result["records_added"] == 2
    con = storage.connect(cfg)
    assert con.execute("SELECT a.awardee, m.ticker, m.exchange, m.pattern FROM us_dow_awards a JOIN matches m "
                       "ON m.record_id = a.source_record_id ORDER BY 1").fetchall() == [
        ("Noblis Inc.", "NBLS", "", r"\bNoblis\b"), ("Raytheon Co.", "RTX", "NYSE", r"\bRaytheon\b")]
    # Everything else was only counted, never stored.
    assert con.execute("SELECT count(*) FROM us_dow_awards").fetchone()[0] == 2
    un = dict(con.execute("SELECT name, total_amount FROM unmatched_summary").fetchall())
    assert un["Northrop Grumman Systems Corp."] == 79_608_480 + 19_978_104 and "Raytheon Co." not in un
    report = (cfg.reports / "us" / "unmatched" / "unmatched_recipients.md").read_text()
    row = next(ln for ln in report.splitlines() if ln.startswith("| Northrop Grumman Systems Corp."))
    assert "| NOC |" in row and "| 2 | 99,586,584 | 2026-11-13 |" in row       # suggested, not added
    assert "run.bat rematch" in report and (cfg.reports / "canada" / "unmatched" / "unmatched_recipients.md").exists()


def test_rematch_adds_newly_approved_companies_without_downloading(cfg, monkeypatch):
    setup_run(cfg)
    s = Site()
    real = Fetcher.__init__
    monkeypatch.setattr(Fetcher, "__init__", lambda self, cfg, **kw: real(self, cfg, session=s, sleep=lambda x: None, **kw))
    args = type("A", (), {"sources": "dow", "max_minutes": None})()
    pipeline_us.run(cfg, args, log=lambda m: None, run_ts="2026-11-13T22:41:00Z")
    n_requests = len(s.calls)
    write_map(cfg, [r"US,\bRaytheon\b,RTX,,,,,", r"US,\bNoblis\b,NBLS,,,,,", r"US,\bNorthrop Grumman,NOC,,,,,"])
    result = matching.run_rematch(cfg, None, log=lambda m: None, run_ts="2026-11-14T10:00:00Z")
    assert result["records_added"] == 2 and len(s.calls) == n_requests            # no network
    con = storage.connect(cfg)
    assert con.execute("SELECT count(*), count(DISTINCT source_record_id) FROM us_dow_awards").fetchone() == (4, 4)
    got = con.execute("SELECT first_seen_utc, published_date FROM us_dow_awards WHERE awardee LIKE 'Northrop%'").fetchall()
    assert got[0][0].endswith("Z") and got[0][1] == "2026-11-13T17:02:16"       # times kept from the first sighting
    assert "Northrop" not in (cfg.reports / "us" / "unmatched" / "unmatched_recipients.md").read_text()
    # Running it again changes nothing.
    assert matching.run_rematch(cfg, None, log=lambda m: None, run_ts="2026-11-14T11:00:00Z")["records_added"] == 0
