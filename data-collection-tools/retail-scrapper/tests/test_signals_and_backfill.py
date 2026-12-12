"""Monthly signal panel, revenue/return checks, Wayback backfill, batching and compaction."""

import numpy as np
import pandas as pd
import pytest

from retail_scrapper import market, signals, storage, wayback
from retail_scrapper.collectors import covered as real_covered, needs_detail, review_cutoff
from retail_scrapper.collectors.amazon import bought_number, star_shares
from retail_scrapper.config import load_config as _load_config


def load_config():
    """The user's config, minus tuning that would add rows these tests don't expect."""
    cfg = _load_config()
    cfg.retailer_tickers = {}
    return cfg


@pytest.fixture
def tmp_raw(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "RAW", tmp_path / "raw")
    monkeypatch.setattr(wayback, "DONE_FILE", tmp_path / "wayback_done.json")
    return tmp_path


def _snap(ticker, pid, ts, count, price=20.0, bought=None, retailer="amazon", **kw):
    return {"run_ts": ts, "retailer": retailer, "ticker": ticker, "brand": ticker, "product_id": pid,
            "url": f"https://www.amazon.com/dp/{pid}", "price": price, "list_price": 25.0, "in_stock": True,
            "rating": 4.5, "review_count": count, "bought_recently": bought, **kw}


def test_rating_growth_is_spread_over_months_and_matched_year_over_year(tmp_raw):
    cfg = load_config()
    rows = []
    # GROW adds 100 ratings a month in 2025 and 200 a month in 2026; FLAT adds 100 throughout.
    for t, later in (("GROW", 200), ("FLAT", 100)):
        count = 1000
        for i, m in enumerate(pd.period_range("2025-01", "2026-10", freq="M")):
            rows.append(_snap(t, "P1", f"{m}-01T00:00:00Z", count, bought=f"{(later if m.year == 2026 else 100) * 10}+ bought in past month"))
            count += later if m.year == 2026 else 100
    storage.append("products", rows, "2026-10-01T00:00:00Z")
    panel = signals.build_panel(cfg, as_of="2026-10-15").set_index(["ticker", "month"])
    assert panel.loc[("GROW", "2025-06"), "new_ratings"] == pytest.approx(100, rel=0.02)
    assert panel.loc[("GROW", "2026-06"), "new_ratings"] == pytest.approx(200, rel=0.02)
    assert panel.loc[("GROW", "2026-06"), "new_ratings_yoy"] == pytest.approx(1.0, abs=0.05)
    assert panel.loc[("FLAT", "2026-06"), "new_ratings_yoy"] == pytest.approx(0.0, abs=0.05)
    assert panel.loc[("GROW", "2026-06"), "bought_units"] == 2000
    assert panel.loc[("GROW", "2026-06"), "bought_yoy"] == pytest.approx(1.0)
    assert bool(panel.loc[("GROW", "2026-10"), "partial"])


def test_variation_merges_and_purges_do_not_count_as_sales(tmp_raw):
    cfg = load_config()
    rows = [_snap("AAA", "P1", "2026-01-01T00:00:00Z", 2000), _snap("AAA", "P1", "2026-02-01T00:00:00Z", 9000),   # merge
            _snap("AAA", "P1", "2026-03-01T00:00:00Z", 8900),                                                  # purge
            _snap("AAA", "P1", "2026-04-01T00:00:00Z", 9000)]
    storage.append("products", rows, "2026-04-01T00:00:00Z")
    panel = signals.build_panel(cfg, as_of="2026-04-02").set_index("month")
    assert "2026-01" not in panel.index or pd.isna(panel.loc["2026-01"].get("new_ratings"))
    assert panel.loc["2026-02", "new_ratings"] == pytest.approx(0, abs=1)
    assert panel.loc["2026-03", "new_ratings"] == pytest.approx(100, rel=0.05)


def test_star_of_added_ratings_from_histogram(tmp_raw):
    cfg = load_config()
    # 1,000 ratings all 5-star, then 1,000 more all 1-star: the cumulative average halves,
    # the average of what was ADDED is 1.0.
    a = _snap("AAA", "P1", "2026-01-01T00:00:00Z", 1000, pct_5=100, pct_4=0, pct_3=0, pct_2=0, pct_1=0)
    b = _snap("AAA", "P1", "2026-02-01T00:00:00Z", 2000, pct_5=50, pct_4=0, pct_3=0, pct_2=0, pct_1=50)
    storage.append("products", [a, b], "2026-02-01T00:00:00Z")
    panel = signals.build_panel(cfg, as_of="2026-02-02").set_index("month")
    assert panel.loc["2026-01", "new_rating_avg"] == pytest.approx(1.0)
    assert star_shares('<a aria-label="81 percent of reviews have 5 stars"></a>') == {}      # needs all five


def test_reviews_by_date_only_inside_each_products_window(tmp_raw):
    cfg = load_config()
    cfg.store_history_days = {"ulta": 700}
    revs = []
    for m in pd.period_range("2024-09", "2026-09", freq="M"):
        n = 20 if m.year < 2026 else 40
        for i in range(n):
            revs.append({"retailer": "ulta", "ticker": "AAA", "brand": "A", "product_id": "U1", "review_id": f"{m}-{i}",
                         "review_date": f"{m}-{1 + i % 27:02d}", "rating": 5, "title": "Good", "body": f"Love it {m} {i}"})
            revs.append({"retailer": "amazon", "ticker": "AAA", "brand": "A", "product_id": "B1", "review_id": f"a{m}-{i}",
                         "review_date": f"{m}-{1 + i % 27:02d}", "rating": 1, "title": "Bad", "body": f"Broke {m} {i}"})
    storage.append("reviews", revs, "2026-10-01T00:00:00Z")
    panel = signals.build_panel(cfg, as_of="2026-10-02").set_index("month")
    assert panel.loc["2026-06", "reviews_dated"] == 40                 # Amazon's sample isn't a count
    assert panel.loc["2026-06", "reviews_yoy"] == pytest.approx(1.0)
    assert pd.isna(panel.loc["2024-09"].get("reviews_dated"))         # before the 700-day window: incomplete
    assert panel.loc["2026-06", "review_rating"] == pytest.approx(3.0)


def test_quarterly_revenue_derives_fourth_quarter():
    def e(start, end, val, filed):
        return {"start": start, "end": end, "val": val, "filed": filed}
    usd = [e("2024-01-01", "2024-03-31", 100, "2024-05-01"), e("2024-04-01", "2024-06-30", 110, "2024-08-01"),
           e("2024-07-01", "2024-09-30", 120, "2024-11-01"), e("2024-01-01", "2024-12-31", 460, "2025-02-20"),
           e("2025-01-01", "2025-03-31", 150, "2025-05-01"), e("2025-01-01", "2025-06-30", 300, "2025-08-01")]
    q = market.quarterly_revenue({"facts": {"us-gaap": {"Revenues": {"units": {"USD": usd}}}}}).set_index("end")
    assert q.loc["2024-12-31", "revenue"] == 130
    assert q.loc["2025-03-31", "yoy"] == pytest.approx(0.5)
    assert "2025-06-30" not in q.index                                # a half-year figure isn't a quarter


def test_signal_fit_finds_a_planted_relationship():
    rnd = np.random.default_rng(0)
    rows, fwd, rev = [], [], []
    for t in [f"T{i}" for i in range(12)]:
        for m in pd.period_range("2025-01", "2026-06", freq="M"):
            s = rnd.normal()
            rows.append({"ticker": t, "month": str(m), "new_ratings_yoy": s, "partial": False})
            fwd.append({"ticker": t, "month": str(m), "fwd_1m": 0.05 * s + rnd.normal(0, 0.02), "fwd_3m": rnd.normal()})
        for end in ("2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30"):
            rev.append({"ticker": t, "end": end, "revenue": 1.0, "filed": end, "yoy": None})
    panel, fwd, rev = pd.DataFrame(rows), pd.DataFrame(fwd), pd.DataFrame(rev)
    fit = market.return_fit(panel, fwd).set_index(["signal", "horizon"])
    assert fit.loc[("new_ratings_yoy", "1m"), "mean_ic"] > 0.6
    assert abs(fit.loc[("new_ratings_yoy", "3m"), "mean_ic"]) < 0.3
    q = market.quarter_signals(panel, rev)
    q["revenue_yoy"] = q["new_ratings_yoy"] * 0.1                      # revenue follows the signal
    assert market.revenue_fit(q).set_index("signal").loc["new_ratings_yoy", "pooled"] > 0.99
    assert market.yahoo_symbol("DII.B.TO") == "DII-B.TO" and market.yahoo_symbol("TOY.TO") == "TOY.TO"


def test_forward_returns_are_in_excess_of_the_benchmark():
    days = pd.bdate_range("2026-01-01", "2026-04-30").strftime("%Y-%m-%d")
    px = pd.concat([pd.DataFrame({"date": days, "ticker": "AAA", "close": np.linspace(100, 140, len(days))}),
                    pd.DataFrame({"date": days, "ticker": "SPY", "close": 100.0})])
    f = market.forward_returns(px, "SPY").set_index(["ticker", "month"])
    assert f.loc[("AAA", "2026-01"), "fwd_1m"] > 0.05 and "SPY" not in f.index.get_level_values(0)


class FakeArchive(wayback.Archive):
    def __init__(self, pages):
        super().__init__(session=None, pause=0, sleep=lambda s: None)
        self.pages, self.fetched = pages, []

    def months(self, url, since):
        return [(ts, url) for ts in sorted(self.pages)]

    def page(self, ts, original):
        self.fetched.append(ts)
        return self.pages[ts]


def _amazon_page(count, price, bought):
    return (f'<span id="productTitle">Thing</span><span id="acrCustomerReviewText">{count:,} ratings</span>'
            f'<div id="corePrice_feature_div"><span class="a-price"><span class="a-offscreen">${price}</span></span></div>'
            f'<span id="social-proofing-faceout-title-tk_bought">{bought}+ bought in past month</span>')


def test_backfill_saves_dated_snapshots_and_resumes(tmp_raw):
    cfg = load_config()
    storage.append("products", [_snap("AAA", "B0X", "2026-11-01T00:00:00Z", 5000)], "2026-11-01T00:00:00Z")
    arch = FakeArchive({"20250105120000": _amazon_page(1000, 19.99, "1K"), "20250707120000": _amazon_page(3000, 17.99, "2K"),
                        "20250301120000": "<html>robot check</html>"})
    totals = wayback.backfill(cfg, months=24, top=5, archive=arch, log=lambda *a: None)
    assert totals == {"products": 1, "snapshots": 2, "skipped": 1}
    got = storage.connect().execute("SELECT run_ts, review_count, price, bought_recently, source FROM products "
                                    "WHERE source = 'wayback' ORDER BY run_ts").df()
    assert list(got["run_ts"]) == ["2025-01-05T12:00:00Z", "2025-07-07T12:00:00Z"]
    assert list(got["review_count"]) == [1000, 3000] and got["price"].iloc[1] == 17.99
    again = FakeArchive(arch.pages)
    assert wayback.backfill(cfg, months=24, top=5, archive=again, log=lambda *a: None)["snapshots"] == 0 and not again.fetched
    # The backfilled past feeds the monthly panel but never the "latest vs previous" shelf table.
    panel = signals.build_panel(cfg, as_of="2026-11-02").set_index("month")
    assert panel.loc["2025-03", "new_ratings"] == pytest.approx(2000 * 31 / 183, rel=0.03)
    from retail_scrapper.processing import shelf_metrics
    assert shelf_metrics(storage.connect())["previous_run"].iloc[0] is None


def test_shelf_table_survives_a_partial_run(tmp_raw):
    from retail_scrapper.processing import shelf_metrics
    storage.append("products", [_snap("AAA", "P1", "2026-10-20T00:00:00Z", 100), _snap("BBB", "P2", "2026-10-20T00:00:00Z", 100)],
                   "2026-10-20T00:00:00Z")
    storage.append("products", [_snap("AAA", "P1", "2026-10-27T00:00:00Z", 170), _snap("BBB", "P2", "2026-10-27T00:00:00Z", 135)],
                   "2026-10-27T00:00:00Z")
    storage.append("products", [_snap("AAA", "P1", "2026-10-28T00:00:00Z", 180)], "2026-10-28T00:00:00Z")   # --tickers AAA
    sh = shelf_metrics(storage.connect()).set_index("ticker")
    assert sh.loc["AAA", "new_ratings"] == 10 and sh.loc["AAA", "ratings_per_day"] == pytest.approx(10)
    assert sh.loc["BBB", "new_ratings"] == 35 and sh.loc["BBB", "ratings_per_day"] == pytest.approx(5)


def test_small_rating_gains_wait_before_a_page_is_reread():
    from datetime import datetime, timedelta
    cfg = load_config()
    cfg.detail_min_new, cfg.detail_max_wait_days, cfg.store_history_days = {"amazon": 5}, 7, {"ulta": 1095}
    recent = (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
    old = (datetime.now() - timedelta(days=8)).isoformat(timespec="seconds")
    item = {"review_count": 102, "price": 9.99}
    assert not needs_detail(item, {"review_count": 100, "detail_ts": recent}, cfg, "amazon")
    assert needs_detail({**item, "review_count": 105}, {"review_count": 100, "detail_ts": recent}, cfg, "amazon")
    assert needs_detail(item, {"review_count": 100, "detail_ts": old}, cfg, "amazon")
    assert needs_detail(item, {"review_count": 100, "detail_ts": recent}, cfg, "walmart")     # default: any gain
    assert review_cutoff(None, cfg, "ulta") < review_cutoff(None, cfg, "walmart")
    assert bought_number("10K+ bought in past month") == 10000 and bought_number(None) is None


def test_compact_merges_small_files_without_losing_rows(tmp_raw):
    for i in range(5):
        storage.append("products", [_snap("AAA", f"P{i}", "2026-09-01T00:00:00Z", i)], "2026-09-01T00:00:00Z")
    storage.append("products", [_snap("AAA", "PX", "2026-10-01T00:00:00Z", 9)], "2026-10-01T00:00:00Z")
    assert storage.compact("products", keep_days=-1, log=lambda *a: None) == 5
    files = sorted(f.name for f in (storage.RAW / "products").glob("*.parquet"))
    assert len(files) == 2 and files[1].startswith("m_202609")
    assert storage.connect().execute("SELECT count(*) FROM products").fetchone()[0] == 6


# ---- speed: fewer product pages -------------------------------------------------
def test_pages_are_read_only_for_products_holding_most_ratings_biggest_first(tmp_path, monkeypatch):
    from retail_scrapper import collectors
    from retail_scrapper.collectors.base import Retailer

    monkeypatch.setattr(collectors, "CACHE", tmp_path)
    monkeypatch.setattr(storage, "RAW", tmp_path / "raw")
    monkeypatch.setattr(collectors, "covered", real_covered)

    class Skewed(Retailer):
        name = "walmart"
        counts = {"BIG1": 5000, "BIG2": 3000, "MID": 1500, **{f"T{i:02d}": 5 for i in range(20)}}
        read: list = []

        def search(self, brand, page=1):
            if page > 1:
                return []
            return [{"product_id": p, "title": f"{brand} {p}", "brand": brand, "url": "u", "price": 9.0,
                     "rating": 4.0, "review_count": c} for p, c in self.counts.items()]

        def product(self, listing):
            Skewed.read.append(listing["product_id"])
            return {"product_id": listing["product_id"], "review_count": self.counts[listing["product_id"]]}, []

    cfg = load_config()
    cfg.delay_seconds, cfg.store_lanes, cfg.detail_coverage, cfg.detail_min_products = 0, 1, 0.9, 1
    monkeypatch.setitem(collectors.RETAILERS, "walmart", Skewed)
    uni = pd.DataFrame([{"ticker": "AAA", "brand": "Acme", "company": "Acme", "screen": "no"}])
    totals = collectors.collect(uni, cfg, "2026-11-01T00:00:00Z", retailers=["walmart"], log=lambda *a: None)
    assert Skewed.read == ["BIG1", "BIG2", "MID"]          # 3 page reads instead of 23, most ratings first
    assert totals["products"] == 23                        # every product still has its shelf snapshot


def test_reviews_come_from_the_feed_without_opening_the_page():
    from types import SimpleNamespace
    from retail_scrapper.collectors import generic

    class Store:
        name, cutoff, asked = "ulta", "2026-01-01", []

        def get_json(self, url):
            Store.asked.append(url)
            pid = "pimprod2099999" if "pimprod2099999" in url else "pimprod2000001"
            return {"TotalResults": 2, "Results": [
                {"Id": f"{pid}-1", "ProductId": pid, "Rating": 5, "ReviewText": "Great", "SubmissionTime": "2026-10-01T00:00:00"},
                {"Id": f"{pid}-2", "ProductId": pid, "Rating": 1, "ReviewText": "Old", "SubmissionTime": "2025-01-01T00:00:00"}]}

    r = Store()
    assert generic.reviews_from_feed(r, "pimprod2099999") is None               # nothing learned yet
    feed = "https://api.bazaarvoice.com/data/reviews.json?passkey=abc&Filter=ProductId:pimprod2000001&Limit=8"
    generic.learn_feed(r, SimpleNamespace(captured=[(feed, {})]), "pimprod2000001")
    got = generic.reviews_from_feed(r, "pimprod2099999")
    assert [g["review_id"] for g in got] == ["pimprod2099999-1"]                # newer than the cutoff only
    assert "ProductId%3Apimprod2099999" in Store.asked[-1] and "Limit=100" in Store.asked[-1]
    # A feed that answers about some other product is not trusted: the caller opens the page.
    r.get_json = lambda url: {"Results": [{"Id": "x", "ProductId": "pimprod2000001", "Rating": 5, "ReviewText": "t"}]}
    assert generic.reviews_from_feed(r, "pimprod2077777") is None


def test_store_rows_also_count_for_the_retailers_own_ticker(tmp_raw):
    cfg = load_config()
    cfg.retailer_tickers = {"ulta": "ULTA"}
    rows = []
    for t in ("ELF", "COTY"):
        for i, m in enumerate(pd.period_range("2026-01", "2026-04", freq="M")):
            rows.append(_snap(t, f"{t}1", f"{m}-01T00:00:00Z", 1000 + 100 * i, retailer="ulta"))
    storage.append("products", rows, "2026-04-01T00:00:00Z")
    panel = signals.build_panel(cfg, as_of="2026-04-02").set_index(["ticker", "month"])
    assert panel.loc[("ELF", "2026-02"), "new_ratings"] == pytest.approx(100, rel=0.02)
    assert panel.loc[("ULTA", "2026-02"), "new_ratings"] == pytest.approx(200, rel=0.02)
