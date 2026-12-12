"""Universe building (SEC + TMX + SEDAR file), screening and time-budgeted collection."""

import io
from datetime import datetime, timedelta
import json
import time

import pandas as pd
import pytest

from retail_scrapper import collectors, storage, universe
from retail_scrapper.collectors.base import Retailer
from retail_scrapper.config import load_config


def _tmx_xlsx() -> bytes:
    # Shaped like TMX's workbook: title rows above the header, one sheet per exchange.
    tsx = pd.DataFrame([
        ["TSX & TSXV Listed Companies", None, None, None],
        [None, None, None, None],
        ["Exchange", "Name", "Root Ticker", "Sector"],
        ["TSX", "Spin Master Corp.", "TOY", "Consumer Products & Services"],
        ["TSX", "Barrick Mining Corporation", "ABX", "Mining"],
        ["TSX", "Canada Goose Holdings Inc.", "GOOS", "Consumer Products & Services"],
        ["TSX", "Royal Bank of Canada", "RY", "Financial Services"],
    ])
    tsxv = pd.DataFrame([
        ["Exchange", "Name", "Root Ticker", "Sector"],
        ["TSXV", "Tiny Snacks Ltd.", "SNAK", "Consumer Products & Services"],
        ["TSXV", "Gold Hopefuls Inc.", "GLD", "Mining"],
    ])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xw:
        tsx.to_excel(xw, sheet_name="TSX Issuers", header=False, index=False)
        tsxv.to_excel(xw, sheet_name="TSXV Issuers", header=False, index=False)
    return buf.getvalue()


def test_parse_tmx_listing():
    df = universe.parse_tmx_listing(_tmx_xlsx()).set_index("ticker")
    assert {"TOY.TO", "ABX.TO", "GOOS.TO", "RY.TO", "SNAK.V", "GLD.V"} == set(df.index)
    assert df.loc["SNAK.V", "exchange"] == "TSXV"
    assert "Consumer" in df.loc["TOY.TO", "sector"]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    for mod in (universe, collectors):
        monkeypatch.setattr(mod, "CACHE", tmp_path)
    monkeypatch.setattr(storage, "RAW", tmp_path / "raw")
    return tmp_path


def test_build_universe_all_mode(cache, monkeypatch):
    cfg = load_config()
    cfg.universe_mode = "all"
    (cache / "tmx_listed.xlsx").write_bytes(_tmx_xlsx())
    sec = pd.DataFrame({"ticker": ["CRSR", "JPM", "GOOS", "NEWCO"], "exchange": ["Nasdaq", "NYSE", "NYSE", "Nasdaq"],
                        "company": ["Corsair Gaming, Inc.", "JPMorgan Chase & Co", "Canada Goose Holdings Inc.",
                                    "Newco Foods Inc"], "country": "US",
                        "brands": ["Corsair Gaming", "JPMorgan Chase & Co", "Canada Goose", "Newco Foods"],
                        "active": "yes"})
    sec = sec[sec["ticker"] != "JPM"]  # what the SIC filter does to a bank
    monkeypatch.setattr(universe, "sec_companies", lambda cfg, log=print: sec)
    monkeypatch.setattr(universe, "fetch_wikidata_brands", lambda cfg, log=print: pd.DataFrame(
        columns=["ticker", "exchange", "company", "brand"]))
    uni = universe.build_universe(cfg, log=lambda *a: None)
    tickers = set(uni["ticker"])
    assert {"TOY.TO", "SNAK.V", "NEWCO", "CRSR", "GOOS"} <= tickers
    assert not {"ABX.TO", "RY.TO", "GLD.V", "JPM", "GOOS.TO"} & tickers   # non-product sectors, dual listing
    # Watchlist rows keep their real brands and skip screening; found companies are screened.
    assert set(uni.loc[uni["ticker"] == "CRSR", "brand"]) == {"Corsair", "Elgato", "SCUF"}
    assert (uni.loc[uni["ticker"] == "CRSR", "screen"] == "no").all()
    assert (uni.loc[uni["ticker"] == "NEWCO", "screen"] == "yes").all()


class FakeStore(Retailer):
    name = "amazon"
    catalog = {"Newco Foods": [{"product_id": "N1", "title": "Newco Foods Granola", "brand": "Newco Foods"}],
               "Corsair": [{"product_id": "C1", "title": "Corsair K70 Keyboard", "brand": "Corsair"}]}
    searches: list = []

    def search(self, brand, page=1):
        FakeStore.searches.append(brand)
        self.f.log.append({"retailer": self.name, "url": brand, "ok": True, "status": 200, "method": "http"})
        return [dict(x, url="u") for x in self.catalog.get(brand, [])] if page == 1 else []

    def product(self, listing):
        return ({"product_id": listing["product_id"], "title": listing["title"], "brand": listing["brand"],
                 "price": 10.0, "rating": 4.5, "review_count": 100},
                [{"review_id": "r1", "review_date": "2026-10-01", "rating": 5, "title": "Good", "body": "Great"}])


def test_screening_and_rotation(cache, monkeypatch):
    cfg = load_config()
    cfg.delay_seconds = 0
    monkeypatch.setitem(collectors.RETAILERS, "amazon", FakeStore)
    uni = pd.DataFrame([
        {"ticker": "CRSR", "brand": "Corsair", "company": "Corsair", "screen": "no"},
        {"ticker": "NEWCO", "brand": "Newco Foods", "company": "Newco", "screen": "yes"},
        {"ticker": "EMPTY", "brand": "Empty Shell", "company": "Empty", "screen": "yes"},
    ])
    totals = collectors.collect(uni, cfg, "2026-11-01T00:00:00Z", retailers=["amazon"], log=lambda *a: None)
    screened = json.loads((cache / "screen.json").read_text())
    assert screened["NEWCO|Newco Foods"]["found"] == 1 and screened["EMPTY|Empty Shell"]["found"] == 0
    assert totals["companies"] == 2 and totals["products"] == 2   # EMPTY dropped by screening

    # Second run: screening is cached, and a zero time budget stops before any company.
    FakeStore.searches.clear()
    cfg.max_hours = 1e-9
    totals = collectors.collect(uni, cfg, "2026-11-02T00:00:00Z", retailers=["amazon"], log=lambda *a: None)
    assert "Empty Shell" not in FakeStore.searches
    assert totals["companies"] == 0 and totals["skipped_for_time"] == 2


def test_monthly_report_due():
    from datetime import date, datetime, timedelta

    from retail_scrapper.report import monthly_report_due

    assert monthly_report_due(date(2026, 11, 30), set(), {"2026-11"}) == "2026-11"      # last day
    assert monthly_report_due(date(2026, 11, 30), {"2026-11"}, {"2026-11"}) is None    # already written
    assert monthly_report_due(date(2026, 11, 15), set(), {"2026-11"}) is None          # mid-month
    assert monthly_report_due(date(2026, 12, 2), set(), {"2026-11", "2026-12"}) == "2026-11"  # missed month end
    assert monthly_report_due(date(2026, 12, 2), set(), {"2026-12"}) is None           # no data last month
    assert monthly_report_due(date(2028, 2, 29), set(), set()) == "2028-02"            # leap year


def test_should_collect():
    from datetime import date

    from retail_scrapper.cli import should_collect

    assert should_collect(date(2026, 11, 8), None, 7, False)                       # never collected
    assert not should_collect(date(2026, 11, 5), "2026-11-01T02:17:00Z", 7, False)  # weekly, too soon
    assert should_collect(date(2026, 11, 8), "2026-11-01T02:17:00Z", 7, False)      # a week later
    assert should_collect(date(2026, 11, 30), "2026-11-29T02:17:00Z", 7, True)      # fresh data before report
    assert not should_collect(date(2026, 11, 30), "2026-11-30T02:17:00Z", 7, True)  # already fresh today


def test_watchlist_collected_before_screened_companies(cache, monkeypatch):
    cfg = load_config()
    cfg.delay_seconds = 0
    monkeypatch.setitem(collectors.RETAILERS, "amazon", FakeStore)
    (cache / "screen.json").write_text(json.dumps({"NEWCO|Newco Foods": {"ts": "2026-11-01T00:00:00", "found": 1}}))
    # NEWCO was collected long ago, CRSR yesterday: CRSR must still come first.
    (cache / "last_collected.json").write_text(json.dumps({"NEWCO": "2020-01-01T00:00:00", "CRSR": "2026-10-31T00:00:00"}))
    uni = pd.DataFrame([
        {"ticker": "NEWCO", "brand": "Newco Foods", "company": "Newco", "screen": "yes"},
        {"ticker": "CRSR", "brand": "Corsair", "company": "Corsair", "screen": "no"},
    ])
    seen = []
    collectors.collect(uni, cfg, "2026-11-02T00:00:00Z", retailers=["amazon"], log=seen.append)
    lines = [line for line in seen if line.strip().startswith("[")]
    assert "CRSR" in lines[0] and "NEWCO" in lines[1]


class PacedStore(Retailer):
    """Every search/product call is a real paced fetch through the shared Fetcher."""
    name = "paced"
    host = "a.example"
    times: dict = {}

    def search(self, brand, page=1):
        self.get(f"https://{self.host}/s?{brand}&page={page}")
        if page > 1:
            return []
        return [{"product_id": f"{self.host}-{i}", "title": brand, "brand": brand, "url": "u"} for i in range(3)]

    def product(self, listing):
        self.get(f"https://{self.host}/p/{listing['product_id']}")
        PacedStore.times.setdefault(self.host, []).append(time.time())
        return ({"product_id": listing["product_id"], "title": listing["title"], "brand": listing["brand"]}, [])


def _paced(name, host):
    return type(name, (PacedStore,), {"name": name, "host": host})


@pytest.mark.parametrize("parallel", [True, False])
def test_stores_run_in_parallel_with_per_store_pacing(cache, monkeypatch, parallel):
    from retail_scrapper.fetch import Fetcher, Page

    monkeypatch.setattr(Fetcher, "_http", lambda self, url, headers=None: Page(url, 200, "ok" * 40000, "http", False))
    for i, host in enumerate(["a.example", "b.example", "c.example"]):
        monkeypatch.setitem(collectors.RETAILERS, f"s{i}", _paced(f"s{i}", host))
    cfg = load_config()
    cfg.delay_seconds = 0.25          # each store: 5 requests -> >= ~1 s of politeness gaps
    cfg.parallel_stores = parallel
    PacedStore.times = {}
    uni = pd.DataFrame([{"ticker": "AAA", "brand": "Acme", "company": "Acme", "screen": "no"}])
    t0 = time.time()
    totals = collectors.collect(uni, cfg, "2026-11-01T00:00:00Z", retailers=["s0", "s1", "s2"], log=lambda *a: None)
    elapsed = time.time() - t0
    assert totals["products"] == 9 and totals["companies"] == 1
    for ts in PacedStore.times.values():                       # pacing within each store is kept
        assert all(b - a >= 0.25 * 0.8 - 0.01 for a, b in zip(ts, ts[1:]))
    if parallel:
        assert elapsed < 2.0                                    # ~one store's worth of waiting
    else:
        assert elapsed > 2.0                                    # three stores' worth, one after another


class CatalogStore(Retailer):
    """A brand with 30 products over 2 search pages; review counts can be bumped between runs."""
    name = "amazon"
    counts: dict = {}
    detail_calls: list = []
    cutoffs: dict = {}

    def search(self, brand, page=1):
        ids = sorted(self.counts)[(page - 1) * 20: page * 20]
        return [{"product_id": i, "title": f"{brand} item {i}", "brand": brand, "url": "u",
                 "price": 10.0, "rating": 4.0, "review_count": self.counts[i]} for i in ids]

    def product(self, listing):
        CatalogStore.detail_calls.append(listing["product_id"])
        CatalogStore.cutoffs[listing["product_id"]] = self.cutoff
        pid = listing["product_id"]
        return ({"product_id": pid, "title": listing["title"], "brand": listing["brand"], "price": 10.0,
                 "review_count": self.counts[pid], "upc": "000"},
                [{"review_id": f"{pid}-{self.counts[pid]}", "review_date": "2026-10-30", "rating": 2,
                  "title": "meh", "body": "meh"}])


def test_every_product_covered_and_only_changed_ones_reread(cache, monkeypatch):
    cfg = load_config()
    cfg.delay_seconds = 0
    cfg.detail_min_new = {}      # any new rating triggers a re-read (batching is tested in test_signals_and_backfill)
    monkeypatch.setitem(collectors.RETAILERS, "amazon", CatalogStore)
    CatalogStore.counts = {f"P{i:02d}": 10 for i in range(30)}
    uni = pd.DataFrame([{"ticker": "CRSR", "brand": "Corsair", "company": "Corsair", "screen": "no"}])
    run = lambda ts: collectors.collect(uni, cfg, ts, retailers=["amazon"], log=lambda *a: None)

    CatalogStore.detail_calls = []
    t1 = run("2026-11-01T00:00:00Z")
    assert t1["products"] == 30 and len(CatalogStore.detail_calls) == 30     # all 30, across both search pages
    first_cutoff = CatalogStore.cutoffs["P00"]
    assert first_cutoff <= (pd.Timestamp.today() - pd.Timedelta(days=cfg.history_days - 1)).strftime("%Y-%m-%d")

    CatalogStore.detail_calls = []
    t2 = run("2026-11-08T00:00:00Z")
    assert t2["products"] == 30 and CatalogStore.detail_calls == []         # nothing new: search pages only

    CatalogStore.counts["P07"] = 12                                          # two new reviews on one product
    CatalogStore.detail_calls = []
    t3 = run("2026-11-15T00:00:00Z")
    assert t3["products"] == 30 and CatalogStore.detail_calls == ["P07"]
    assert CatalogStore.cutoffs["P07"] > first_cutoff                        # continues from the last read
    assert t3["reviews"] == 1


def test_interrupted_backfill_resumes(cache, monkeypatch):
    cfg = load_config()
    cfg.delay_seconds = 0
    monkeypatch.setitem(collectors.RETAILERS, "amazon", CatalogStore)
    CatalogStore.counts = {f"P{i:02d}": 5 for i in range(30)}
    uni = pd.DataFrame([{"ticker": "CRSR", "brand": "Corsair", "company": "Corsair", "screen": "no"}])
    recent = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")   # relative: never goes stale
    states = {f"P{i:02d}": {"review_count": 5, "detail_ts": recent,
                            "reviews_ts": recent} for i in range(12)}   # 12 done before a stop
    (cache / "products_amazon.json").write_text(json.dumps(states))
    CatalogStore.detail_calls = []
    collectors.collect(uni, cfg, "2026-11-02T00:00:00Z", retailers=["amazon"], log=lambda *a: None)
    # picks up where it stopped (two lanes read side by side, so compare as a set)
    assert sorted(CatalogStore.detail_calls) == [f"P{i:02d}" for i in range(12, 30)]
