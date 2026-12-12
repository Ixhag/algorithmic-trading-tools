"""SAM.gov collector and the optional add-ons (trades, 8-K text, Exhibit 21, Yahoo, zstd benchmark)."""

import json
from datetime import date

import pytest

from gov_contracts_scrapper import diagnose, matching, prices, rawcache, sec, sec_extras, state, storage
from gov_contracts_scrapper.collectors import sam
from gov_contracts_scrapper.fetch import Fetcher

from conftest import FakeResp, FakeSession
from test_matching import write_map
from test_sec_prices import NOW, RUN, Alpaca, seed


def notice(i, name, amount, posted="2026-11-12"):
    return {"noticeId": f"n{i}", "title": f"Award {i}", "solicitationNumber": f"W911-{i}", "postedDate": posted, "type": "Award Notice",
            "naicsCode": "336411", "classificationCode": "1550", "fullParentPathName": "DEPT OF DEFENSE.DEPT OF THE ARMY",
            "uiLink": f"https://sam.gov/opp/n{i}/view",
            "award": {"date": "2026-11-10", "number": f"W911QY-26-C-00{i}", "amount": str(amount),
                      "awardee": {"name": name, "ueiSAM": "UEI" + str(i)}}}


class Sam(FakeSession):
    def request(self, method, url, params=None, **kw):
        self.calls.append(dict(params))
        recent = [notice(1, "KRATOS UNMANNED AERIAL SYSTEMS, INC.", 12500000), notice(2, "PRIVATE CO LLC", 5e6),
                  {"noticeId": "n3", "title": "no awardee yet"}]
        items = recent if params["postedTo"] == date(2026, 11, 13).strftime("%m/%d/%Y") else []
        return FakeResp(200, json.dumps({"totalRecords": len(items), "opportunitiesData": items}))


def test_sam_is_optional_budgeted_and_matched(cfg):
    write_map(cfg, [r"US,\bKratos\b,KTOS,Nasdaq,,,,"])
    cfg.settings["backfill"] = {"start_date": "2026-06-01"}
    cfg.settings["sam"] = {"requests_per_day": 3}
    m = matching.Matcher(cfg, log=lambda x: None)
    f = Fetcher(cfg, session=Sam(), sleep=lambda s: None)
    assert sam.collect(cfg, f, RUN, log=lambda x: None, matcher=m)["note"].startswith("no key")       # no key: skipped
    cfg.env["SAM_API_KEY"] = "SAMSECRET"
    s = Sam()
    f = Fetcher(cfg, session=s, sleep=lambda x: None)
    col = sam.SamCollector(cfg, f, RUN, lambda x: None, m, today=date(2026, 11, 13))
    r = col.run(state.Deadline(0))
    assert len(s.calls) == 3 and r["records_added"] == 1 and "0 requests left today" in r["note"]      # never over the allowance
    assert s.calls[0]["ptype"] == "a" and s.calls[0]["postedFrom"] == "11/04/2026" and s.calls[0]["postedTo"] == "11/13/2026"
    got = storage.connect(cfg).execute("SELECT awardee_name, award_number, award_amount, agency, published_date FROM us_sam").fetchall()
    assert got == [("KRATOS UNMANNED AERIAL SYSTEMS, INC.", "W911QY-26-C-001", 12500000.0, "DEPT OF DEFENSE", "2026-11-12")]
    f.flush_log()
    assert "SAMSECRET" not in str(storage.connect(cfg).execute("SELECT url FROM fetch_log").fetchall())
    # Same day again: the allowance is spent, nothing is requested.
    col2 = sam.SamCollector(cfg, f, RUN, lambda x: None, m, today=date(2026, 11, 13))
    col2.run(state.Deadline(0))
    assert len(s.calls) == 3
    # Next day: it continues backwards from where it stopped.
    col3 = sam.SamCollector(cfg, f, RUN, lambda x: None, m, today=date(2026, 11, 14))
    col3.run(state.Deadline(0))
    assert len(s.calls) == 6
    assert state.load_state(cfg, "sam")["covered_from"] < "2026-10-01"
    # The private company is approved later: rematch reads the cached pages.
    write_map(cfg, [r"US,\bKratos\b,KTOS,Nasdaq,,,,", r"US,^Private Co,PRIV,,,,,"])
    assert sam.rematch(cfg, matching.Matcher(cfg, log=lambda x: None), RUN) == 1


def test_trades_on_event_days_and_catch_up_when_switched_on_later(cfg):
    seed(cfg)
    cfg.settings["prices"] = {"benchmarks": ["SPY"], "bars_start": "2026-09-01", "daily_start": "2026-06-01",
                              "control_days_per_event": 1, "collect_trades": False}

    class WithTrades(Alpaca):
        def request(self, method, url, params=None, json=None, headers=None, timeout=None):
            if url.endswith("/trades"):
                self.calls.append({"url": url, "params": dict(params), "key": headers.get("APCA-API-KEY-ID")})
                day = params["start"][:10]
                return FakeResp(200, __import__("json").dumps({"trades": [
                    {"t": f"{day}T13:30:00.000000005Z", "p": 20.015, "s": 100, "x": "V", "c": ["@", "F"], "z": "C"}],
                    "next_page_token": None}))
            return super().request(method, url, params=params, json=json, headers=headers, timeout=timeout)

    def run():
        api = WithTrades()
        col = prices.PriceCollector(cfg, Fetcher(cfg, session=api, sleep=lambda s: None), RUN, log=lambda m: None, now=lambda: NOW)
        col.run(state.Deadline(0))
        return [c["params"]["start"][:10] for c in api.calls if c["url"].endswith("/trades")]

    assert run() == []                                               # switched off: quotes only
    cfg.settings["prices"]["collect_trades"] = True
    assert run() == ["2026-09-10", "2026-09-11"]                     # switched on later: the stored event days catch up
    assert run() == []                                               # and are never fetched twice
    assert storage.connect(cfg).execute("SELECT ticker, p, s, x, conditions FROM price_trades ORDER BY t").fetchall() == [
        ("KTOS", 200150, 100, "V", "@F")] * 2
    cfg.settings["prices"]["trades_roles"] = ["event", "event_next", "control", "control_next"]
    assert len(run()) == 2                                           # comparison days only when asked for


EX21 = """<html><body><p>Exhibit 21</p><p>SUBSIDIARIES OF THE REGISTRANT</p><table>
<tr><td>Name of Subsidiary</td><td>Jurisdiction</td></tr>
<tr><td>Kratos Unmanned Aerial Systems, Inc.</td><td>Delaware</td></tr>
<tr><td>Kratos Space &amp; Missile Defense Systems, Inc. Delaware</td></tr>
<tr><td>Gichner Systems Group GmbH</td><td>Germany</td></tr><tr><td>Delaware</td></tr></table></body></html>"""


def test_exhibit21_names_and_suggestions(cfg):
    names = sec_extras.parse_exhibit21(EX21)
    assert names[:3] == ["Kratos Unmanned Aerial Systems, Inc.", "Kratos Space & Missile Defense Systems, Inc.",
                         "Gichner Systems Group GmbH"] and "Name of Subsidiary" not in names
    import pandas as pd
    from gov_contracts_scrapper import universe
    uni = pd.DataFrame([["KTOS", "Nasdaq", "Kratos Defense", "US", 1, "Kratos Defense"]], columns=universe.COLUMNS)
    hints = matching.suggest(["GICHNER SYSTEMS GROUP GMBH"], uni, 88, [("KTOS", "Gichner Systems Group GmbH")])
    assert hints["GICHNER SYSTEMS GROUP GMBH"][0] == "KTOS" and "subsidiary of KTOS" in hints["GICHNER SYSTEMS GROUP GMBH"][1]


def test_sec_addons_8k_text_subsidiaries_and_yahoo(cfg):
    seed(cfg)
    storage.append(cfg, "sec_filings", [
        {"cik": 1069258, "ticker": "KTOS", "accession": "0001069258-26-000041", "form": "8-K", "filing_date": "2026-09-11",
         "url": "https://www.sec.gov/Archives/edgar/data/1069258/000106925826000041/k8.htm"},
        {"cik": 1069258, "ticker": "KTOS", "accession": "0001069258-26-000002", "form": "8-K", "filing_date": "2026-03-01",
         "url": "https://www.sec.gov/Archives/edgar/data/1069258/000106925826000002/old.htm"},
        {"cik": 1069258, "ticker": "KTOS", "accession": "0001069258-26-000010", "form": "10-K", "filing_date": "2026-02-20",
         "url": "https://www.sec.gov/x"}], RUN)
    cfg.settings["sec"] = {"download_8k_text": True, "subsidiaries": True, "yahoo_shares_fallback": True}

    class Site(FakeSession):
        def request(self, method, url, params=None, **kw):
            self.calls.append(url)
            if url.endswith("k8.htm"):
                return FakeResp(200, "<html><style>x{}</style><p>Item 1.01 Entry into a Material Definitive Agreement</p><p>$50 million</p></html>")
            if url.endswith("index.json"):
                return FakeResp(200, json.dumps({"directory": {"item": [{"name": "ktos-10k.htm"}, {"name": "ktos-ex211.htm"}]}}))
            if url.endswith("ktos-ex211.htm"):
                return FakeResp(200, EX21)
            if "yahoo" in url:
                return FakeResp(200, json.dumps({"timeseries": {"result": [{"meta": {}, "quarterlyOrdinarySharesNumber": [
                    {"asOfDate": "2026-06-30", "reportedValue": {"raw": 36500000}}]}]}}))
            return FakeResp(404, "")

    s = Site()
    out = sec_extras.run_all(cfg, Fetcher(cfg, session=s, sleep=lambda x: None), {"KTOS": 1069258}, ["MOG-A"], state.Deadline(0), RUN,
                             log=lambda m: None)
    assert out == {"sec.download_8k_text": 1, "sec.subsidiaries": 3, "sec.yahoo_shares_fallback": 1}
    text = rawcache.get_text(cfg, "sec_8k", "KTOS/0001069258-26-000041.txt")
    assert text.splitlines() == ["Item 1.01 Entry into a Material Definitive Agreement", "$50 million"]
    assert not any(u.endswith("old.htm") for u in s.calls)                 # not near an award: not downloaded
    assert matching.load_subsidiaries(cfg)[0] == ("KTOS", "Gichner Systems Group GmbH")
    assert storage.connect(cfg).execute("SELECT ticker, period_end, val, source FROM sec_shares").fetchall() == [
        ("MOG-A", "2026-06-30", 36500000.0, "yahoo")]
    # All off by default: nothing is requested.
    cfg.settings["sec"] = {}
    s2 = Site()
    assert sec_extras.run_all(cfg, Fetcher(cfg, session=s2, sleep=lambda x: None), {}, [], state.Deadline(0), RUN) == {} and s2.calls == []


def test_zstd_benchmark_prints_levels_and_changes_nothing(cfg):
    out = []
    assert diagnose.diagnose(cfg, "zstd", log=out.append) == 1 and "No quote files yet" in out[0]
    table = prices.quotes_table("KTOS", [{"t": f"2026-09-10T13:30:{i % 60:02d}.{i:09d}Z", "bp": 20 + i / 1000, "bs": 1, "ap": 20.01 + i / 1000,
                                          "as": 2, "bx": "V", "ax": "Q", "c": ["R"], "z": "C"} for i in range(3000)])
    path = cfg.prices / "quotes" / "_runs" / "KTOS" / "2026-09-10.parquet"
    size = prices.write_table(table, path, 12)
    out.clear()
    assert diagnose.diagnose(cfg, "zstd", log=out.append) == 0
    assert sum(ln.strip().split()[0] in ("3", "6", "9", "12", "15", "19") for ln in out) == 6 and path.stat().st_size == size
