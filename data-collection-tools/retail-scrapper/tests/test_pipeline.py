"""End-to-end check: synthetic snapshots -> storage -> processing -> markdown report."""

import random

import pandas as pd
import pytest

from retail_scrapper import storage
from retail_scrapper.config import load_config
from retail_scrapper.processing import process
from retail_scrapper.report import build_report


@pytest.fixture
def tmp_raw(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "RAW", tmp_path)
    return tmp_path


def _reviews(ticker, quarter_dates, good_until, n=40, seed=0):
    rnd = random.Random(seed)
    rows = []
    for qi, (start, _) in enumerate(quarter_dates):
        for i in range(n):
            bad = qi > good_until and rnd.random() < 0.45
            rating = rnd.choice([1, 2]) if bad else rnd.choice([4, 5, 5])
            body = ("It broke after a week and the quality is cheap, returned it." if bad
                    else "Works great, love it, excellent quality.")
            rows.append({"retailer": rnd.choice(["amazon", "walmart"]), "ticker": ticker, "brand": ticker,
                         "product_id": f"P{i % 5}", "review_id": f"{ticker}-{qi}-{i}",
                         "review_date": (pd.Timestamp(start) + pd.Timedelta(days=i % 80)).strftime("%Y-%m-%d"),
                         "rating": rating, "title": "Bad" if bad else "Good", "body": body + f" #{i}"})
    return rows


def test_pipeline_flags_deteriorating_company(tmp_raw):
    cfg = load_config()
    quarters = [(f"2025-{m:02d}-01", None) for m in (1, 4, 7, 10)] + [("2026-01-01", None), ("2026-04-01", None),
                                                                        ("2026-07-01", None), ("2026-10-01", None)]
    rows = _reviews("AAA", quarters, good_until=5, seed=1) + _reviews("BBB", quarters, good_until=99, seed=2)
    # A syndicated copy of one review at another store, and one incentivized review
    recent = [r for r in rows if r["review_date"] >= "2026-07-01"]
    dup = dict(recent[0], retailer="target", review_id="X1", syndicated_from="brand.com")
    inc = dict(recent[1], review_id="INC", incentivized=True, body="free sample, amazing")
    storage.append("reviews", rows + [dup, inc], "2026-10-20T00:00:00Z")
    storage.append("reviews", rows[:50], "2026-10-27T00:00:00Z")  # re-collected next week
    prods = [{"retailer": "amazon", "ticker": t, "brand": t, "product_id": "P1", "price": p, "list_price": 50,
              "in_stock": True, "rating": 4.5, "review_count": rc, "rank": rk}
             for t, p, rc, rk in [("AAA", 40, 1000, 500), ("BBB", 50, 2000, 100)]]
    storage.append("products", prods, "2026-10-20T00:00:00Z")
    prods2 = [dict(p, price=p["price"] * 0.9, review_count=p["review_count"] + 50, rank=p["rank"] * 2) for p in prods]
    storage.append("products", prods2, "2026-10-27T00:00:00Z")
    storage.append("fetch_log", [{"retailer": "amazon", "url": "u", "status": 200, "method": "http", "ok": True}],
                   "2026-10-27T00:00:00Z")

    res = process(cfg, as_of="2026-11-01")
    assert res.stats["syndicated_duplicates_removed"] == 1
    assert res.stats["incentivized_removed"] == 1
    m = res.metrics.set_index(["ticker", "period"])
    assert m.loc[("AAA", "2026Q3"), "abn_tone"] < -0.2
    assert abs(m.loc[("BBB", "2026Q3"), "abn_tone"]) < 0.1
    sh = res.shelf.set_index("ticker")
    assert sh.loc["AAA", "avg_price_chg"] == pytest.approx(-0.10)
    assert sh.loc["AAA", "new_ratings"] == 50

    uni = pd.DataFrame({"ticker": ["AAA", "BBB"], "company": ["Alpha Co", "Beta Co"]})
    md = build_report(res, uni, cfg)
    alerts = md.split("## Alerts")[1].split("## All companies")[0]
    assert "AAA" in alerts and "BBB" not in alerts
    assert "2026Q4 (partial)" in md
    assert "broke / stopped working" in md
