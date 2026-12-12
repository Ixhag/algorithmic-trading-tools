"""Turns raw snapshots into per-company signals.

Steps:
  1. Reviews: keep one copy of each review (the same review is re-collected every run,
     and syndicated reviews appear at several stores), drop incentivized ones, score tone.
  2. Periods: assign each review to a quarter (or month) by its review date.
  3. Review metrics per company per period, including "abnormal tone": this period's
     average tone minus the average of the previous N periods. Reviews always run
     positive, so the change carries the signal, not the level.
  4. Shelf metrics from product snapshots: price changes, discounting, stock-outs,
     Amazon sales rank, and growth in rating counts (a rough proxy for units sold).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np
import pandas as pd
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

from .config import Config
from .storage import connect, has_table

COMPLAINT_TERMS = {
    "broke / stopped working": r"\b(broke|broken|stopped working|died|dead|quit working|fell apart)\b",
    "defective / DOA": r"\b(defective|doa|dead on arrival|faulty|malfunction)\b",
    "poor quality / cheap": r"\b(cheap(ly)?|flimsy|poor quality|low quality|quality (has )?(gone down|declined)|not the same)\b",
    "returned / refund": r"\b(return(ed|ing)?|refund)\b",
    "battery": r"\bbatter(y|ies)\b",
    "size / fit": r"\b(too (small|big|large|tight|loose)|runs (small|large|big)|doesn'?t fit)\b",
    "smell / taste": r"\b(smell|odor|taste|tastes)\b",
    "leak / spill": r"\b(leak(s|ed|ing)?|spill(s|ed)?)\b",
    "price / value": r"\b(overpriced|not worth|too expensive|price (went|has gone) up)\b",
    "shipping / packaging": r"\b(shipping|arrived damaged|packaging|box was)\b",
    "counterfeit / fake": r"\b(fake|counterfeit|knock-?off|not genuine)\b",
    "customer service": r"\b(customer service|warranty|support)\b",
}

_analyzer = None


def tone(text: str | None) -> float | None:
    """VADER compound score, -1 (very negative) to +1 (very positive)."""
    global _analyzer
    if not text or not str(text).strip():
        return None
    if _analyzer is None:
        _analyzer = SentimentIntensityAnalyzer()
    return _analyzer.polarity_scores(str(text)[:2000])["compound"]


def _tones(texts: pd.Series) -> pd.Series:
    """Tone for many reviews, remembering scores between reports (data/cache/tone_cache.parquet):
    scoring is the slow part of a report and old reviews never change."""
    import hashlib
    import os

    from .config import CACHE

    if texts.empty:
        return texts.map(tone)
    path = CACHE / "tone_cache.parquet"
    use_cache = "PYTEST_CURRENT_TEST" not in os.environ
    keys = texts.map(lambda t: hashlib.md5(str(t)[:2000].encode("utf-8", "ignore")).hexdigest())
    known: dict = {}
    if use_cache and path.exists():
        try:
            c = pd.read_parquet(path)
            known = dict(zip(c["key"], c["tone"]))
        except Exception:  # noqa: BLE001 - a damaged cache is just rebuilt
            known = {}
    todo = pd.DataFrame({"key": keys, "text": texts})
    todo = todo[~todo["key"].isin(known.keys())].drop_duplicates("key")
    if not todo.empty:
        known.update(zip(todo["key"], todo["text"].map(tone)))
        if use_cache:
            pd.DataFrame({"key": list(known.keys()), "tone": list(known.values())}).to_parquet(path, index=False)
    return keys.map(known)


def period_of(dates: pd.Series, period: str) -> pd.Series:
    d = pd.to_datetime(dates, errors="coerce")
    if period == "month":
        return d.dt.strftime("%Y-%m")
    return d.dt.year.astype("Int64").astype(str) + "Q" + d.dt.quarter.astype("Int64").astype(str)


def _norm_text(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()[:200]


def clean_reviews(raw: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """De-duplicate reviews and score them. Returns (reviews, counts for the report)."""
    stats = {"raw_rows": len(raw)}
    if raw.empty:
        return raw.assign(tone=None, period=None), stats
    df = raw.copy()
    df["norm"] = df["body"].map(_norm_text)
    df["key"] = df["review_id"].fillna("") + "|" + df["norm"].str[:80]
    # Same review collected on several runs: keep the latest snapshot.
    df = df.sort_values("run_ts").drop_duplicates(["retailer", "product_id", "key"], keep="last")
    stats["unique_per_store"] = len(df)
    # Syndicated copies across stores share text, rating and date: keep the original-store copy.
    df["synd_rank"] = df["syndicated_from"].notna().astype(int)
    has_text = df["norm"].str.len() > 20
    dup_mask = has_text & df.sort_values("synd_rank").duplicated(["ticker", "norm", "rating", "review_date"], keep="first").reindex(df.index)
    stats["syndicated_duplicates_removed"] = int(dup_mask.sum())
    df = df[~dup_mask]
    inc = df["incentivized"].fillna(False).astype(bool)
    stats["incentivized_removed"] = int(inc.sum())
    df = df[~inc]
    df = df[df["review_date"].notna()]
    df["tone"] = _tones(df["title"].fillna("") + ". " + df["body"].fillna(""))
    stats["final_reviews"] = len(df)
    return df.drop(columns=["norm", "key", "synd_rank"]), stats


def review_metrics(rev: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    if rev.empty:
        return pd.DataFrame()
    rev = rev.assign(period=period_of(rev["review_date"], cfg.period))
    rev = rev[rev["period"].notna() & ~rev["period"].str.contains("NA", na=True)]
    g = rev.groupby(["ticker", "period"])
    m = g.agg(
        reviews=("tone", "size"),
        avg_rating=("rating", "mean"),
        avg_tone=("tone", "mean"),
        pct_negative=("rating", lambda s: float((s <= 2).mean()) if len(s) else np.nan),
        retailers=("retailer", "nunique"),
    ).reset_index().sort_values(["ticker", "period"])
    n = cfg.baseline_periods
    for col in ("avg_tone", "avg_rating", "pct_negative"):
        base = m.groupby("ticker")[col].transform(lambda s: s.shift(1).rolling(n, min_periods=2).mean())
        m[f"abn_{col.replace('avg_', '')}"] = m[col] - base
    m["baseline_periods_used"] = m.groupby("ticker").cumcount().clip(upper=n)
    m["thin"] = m["reviews"] < cfg.min_reviews
    return m


def complaint_themes(rev: pd.DataFrame, ticker: str, periods: list[str], cfg: Config) -> list[tuple[str, int, int]]:
    """(theme, negative reviews mentioning it in the latest period, in the prior period)."""
    sub = rev[(rev["ticker"] == ticker) & (rev["rating"] <= 2)].copy()
    if sub.empty:
        return []
    sub["period"] = period_of(sub["review_date"], cfg.period)
    text = (sub["title"].fillna("") + " " + sub["body"].fillna("")).str.lower()
    cur, prev = (periods + [None, None])[:2]
    out = []
    for theme, pat in COMPLAINT_TERMS.items():
        hit = text.str.contains(re.sub(r"\((?!\?)", "(?:", pat), regex=True)
        c = int((hit & (sub["period"] == cur)).sum())
        p = int((hit & (sub["period"] == prev)).sum()) if prev else 0
        if c or p:
            out.append((theme, c, p))
    return sorted(out, key=lambda x: -x[1])[:6]


def shelf_metrics(con, max_age_days: int = 10) -> pd.DataFrame:
    """Each product's latest snapshot vs its own previous one, per company.

    (This used to compare the latest RUN with the run before it. A run limited with --tickers
    or --retailers, or a product whose page wasn't reached, then dropped out of the table, and
    daily and weekly gaps were mixed without saying so. Now every product is compared with its
    own previous snapshot, new ratings are also given per day, and snapshots backfilled from
    the Wayback Machine are left out.) Products not seen in the last `max_age_days` days of
    data are treated as delisted and skipped."""
    if not has_table("products"):
        return pd.DataFrame()
    cols = {r[0] for r in con.execute("DESCRIBE products").fetchall()}
    live = "coalesce(source, '') <> 'wayback'" if "source" in cols else "true"
    latest = con.execute(f"SELECT max(run_ts) FROM products WHERE {live}").fetchone()[0]
    if latest is None:
        return pd.DataFrame()
    floor = (pd.Timestamp(latest[:10]) - pd.Timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    j = con.execute(f"""
        WITH s AS (
            SELECT ticker, retailer, product_id, run_ts, price, list_price, in_stock, rating,
                   review_count, rank,
                   row_number() OVER (PARTITION BY ticker, retailer, product_id ORDER BY run_ts DESC) AS rn
            FROM products WHERE {live})
        SELECT a.ticker, a.retailer, a.product_id, a.run_ts, a.price, a.list_price, a.in_stock,
               a.rating, a.review_count, a.rank, b.run_ts AS run_ts_prev, b.price AS price_prev,
               b.review_count AS review_count_prev, b.rank AS rank_prev
        FROM s a LEFT JOIN s b ON b.rn = 2 AND a.ticker = b.ticker AND a.retailer = b.retailer
                               AND a.product_id = b.product_id
        WHERE a.rn = 1 AND a.run_ts >= ?
    """, [floor]).df()
    if j.empty:
        return pd.DataFrame()
    j["price_chg"] = (j["price"] / j["price_prev"] - 1).where(j["price_prev"] > 0)
    j["on_discount"] = (j["list_price"] > j["price"]).where(j["list_price"].notna() & j["price"].notna())
    # A falling count is a purge of old reviews, not negative sales.
    j["new_ratings"] = (j["review_count"] - j["review_count_prev"]).clip(lower=0).where(j["review_count_prev"].notna())
    days = (pd.to_datetime(j["run_ts"].str[:19]) - pd.to_datetime(j["run_ts_prev"].str[:19])).dt.total_seconds() / 86400
    j["per_day"] = (j["new_ratings"] / days).where(days > 0.2)
    j["rank_chg"] = (j["rank"] / j["rank_prev"] - 1).where(j["rank_prev"] > 0)
    g = j.groupby("ticker")
    out = g.agg(
        products=("product_id", "nunique"),
        retailers=("retailer", "nunique"),
        avg_price_chg=("price_chg", "mean"),
        pct_on_discount=("on_discount", lambda s: s.dropna().astype(float).mean() if s.notna().any() else np.nan),
        pct_in_stock=("in_stock", lambda s: s.dropna().astype(float).mean() if s.notna().any() else np.nan),
        new_ratings=("new_ratings", "sum"),
        ratings_per_day=("per_day", "sum"),
        median_amazon_rank=("rank", "median"),
        median_rank_chg=("rank_chg", "median"),
    ).reset_index()
    out["latest_run"] = latest
    prev = j["run_ts_prev"].dropna()
    out["previous_run"] = prev.max() if len(prev) else None
    return out


@dataclass
class Results:
    reviews: pd.DataFrame
    metrics: pd.DataFrame
    shelf: pd.DataFrame
    stats: dict
    fetch: pd.DataFrame


def process(cfg: Config, as_of: str | None = None) -> Results:
    con = connect()
    # Only load the reviews the report needs (the baseline plus the current periods), and only
    # the columns used, so memory stays flat as years of history pile up on disk.
    days = (cfg.baseline_periods + 3) * (31 if cfg.period == "month" else 92)
    since = (pd.Timestamp(as_of or pd.Timestamp.today()) - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    raw = con.execute(
        """SELECT run_ts, retailer, ticker, brand, product_id, review_id, review_date, rating,
                  title, body, incentivized, syndicated_from
           FROM reviews WHERE review_date >= ?""", [since]
    ).df() if has_table("reviews") else pd.DataFrame()
    if not raw.empty:
        raw["rating"] = pd.to_numeric(raw["rating"], errors="coerce")
    reviews, stats = clean_reviews(raw)
    metrics = review_metrics(reviews, cfg)
    shelf = shelf_metrics(con)
    fetch = pd.DataFrame()
    if has_table("fetch_log"):
        fetch = con.execute("""
            SELECT retailer, count(*) AS pages, sum(CASE WHEN ok THEN 1 ELSE 0 END) AS ok,
                   max(run_ts) AS run_ts
            FROM fetch_log WHERE run_ts = (SELECT max(run_ts) FROM fetch_log)
              AND method NOT IN ('robots', 'pace')   -- skipped on purpose, not failures
            GROUP BY retailer ORDER BY retailer
        """).df()
    return Results(reviews, metrics, shelf, stats, fetch)
