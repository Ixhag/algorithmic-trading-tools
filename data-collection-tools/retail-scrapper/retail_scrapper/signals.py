"""Monthly signal panel: one row per company per month, built from everything collected.

The report's shelf table compares two snapshots; this module builds the time series you need
to compare against revenue and stock prices. Columns (all per ticker and calendar month):

  Sales proxies
    new_ratings        ratings added that month, from the change in each product's rating count
                       between snapshots (including Wayback Machine backfill), spread over the
                       months each pair of snapshots spans
    new_ratings_yoy    same products, this month vs the same month a year earlier
    reviews_dated      reviews written that month, by review date, at stores whose review lists
                       are complete (Bazaarvoice, PowerReviews, Target, Shopify apps; not Amazon
                       or Home Depot, which show only a sample)
    reviews_yoy        same products, vs the same month a year earlier
    bought_units       sum of Amazon's "N+ bought in past month" badges (a floor on units)
    bought_yoy         same products, vs a year earlier

  Quality
    review_rating      average star of the reviews written that month
    neg_share          share of them with 1-2 stars
    tone, abn_tone     VADER tone, and tone minus its trailing 12-month average
    new_rating_avg     average star of the ratings ADDED that month, from Amazon's star histogram

  Shelf
    price_chg_mom      median price change of the same products vs the previous month
    discount_share     share of products selling below list price
    in_stock_share, oos_share, median_rank

Known biases, stated in the output too:
  - Survivorship: only products listed today are tracked, so a company that replaces its range
    often (apparel) looks like it grew. Compare companies within a category, not across.
  - Rating counts are cumulative and occasionally jump (Amazon merges product variations) or
    fall (purges): jumps that more than double a product within 45 days are dropped, falls count
    as zero.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .config import Config
from .storage import connect, has_table

MAX_GAP_DAYS = 200          # two snapshots further apart than this say too little about a month
MIN_COVER = 0.6             # share of a month a product's snapshots must span to count in it
PRODUCT_COLS = ["price", "list_price", "in_stock", "rating", "review_count", "rank", "bought_recently",
                "oos_share", "loves", "pct_5", "pct_4", "pct_3", "pct_2", "pct_1"]


def _bought(text) -> float:
    from .collectors.amazon import bought_number

    n = bought_number(text)
    return float(n) if n is not None else np.nan


def monthly_snapshots(con) -> pd.DataFrame:
    """Each product's first snapshot in every month, plus its very latest one."""
    have = {r[0] for r in con.execute("DESCRIBE products").fetchall()}
    sel = ", ".join(c if c in have else f"NULL AS {c}" for c in PRODUCT_COLS)
    df = con.execute(f"""
        WITH s AS (
            SELECT ticker, retailer, product_id,
                   strptime(substr(run_ts, 1, 19), '%Y-%m-%dT%H:%M:%S') AS ts, {sel}
            FROM products WHERE review_count IS NOT NULL OR price IS NOT NULL),
        r AS (
            SELECT *,
                   row_number() OVER (PARTITION BY ticker, retailer, product_id, date_trunc('month', ts)
                                      ORDER BY ts) AS first_in_month,
                   row_number() OVER (PARTITION BY ticker, retailer, product_id ORDER BY ts DESC) AS from_end
            FROM s)
        SELECT * EXCLUDE (first_in_month, from_end) FROM r
        WHERE first_in_month = 1 OR from_end = 1
        ORDER BY ticker, retailer, product_id, ts
    """).df()
    for c in ("price", "list_price", "rating", "review_count", "rank", "oos_share",
              "pct_5", "pct_4", "pct_3", "pct_2", "pct_1"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _intervals(snaps: pd.DataFrame) -> pd.DataFrame:
    """Consecutive snapshot pairs of one product, with the ratings added between them."""
    key = ["ticker", "retailer", "product_id"]
    s = snaps[snaps["review_count"].notna()].sort_values(key + ["ts"])
    g = s.groupby(key, sort=False)
    iv = s.assign(ts0=g["ts"].shift(1), c0=g["review_count"].shift(1))
    for i in range(1, 6):
        iv[f"p0_{i}"] = g[f"pct_{i}"].shift(1)
    iv = iv[iv["ts0"].notna()].rename(columns={"ts": "ts1", "review_count": "c1"})
    iv["days"] = (iv["ts1"] - iv["ts0"]).dt.total_seconds() / 86400
    iv = iv[(iv["days"] >= 0.5) & (iv["days"] <= MAX_GAP_DAYS)]
    iv["delta"] = (iv["c1"] - iv["c0"]).clip(lower=0)
    merged = (iv["delta"] > 1000) & (iv["delta"] > iv["c0"]) & (iv["days"] <= 45)
    iv = iv[~merged].copy()
    # Average star of the added ratings, where the histogram is precise enough to tell: its
    # shares are whole percents, so the added ratings must be a fair part of the total.
    num = den = 0
    for i in range(1, 6):
        d = (iv["c1"] * iv[f"pct_{i}"] - iv["c0"] * iv[f"p0_{i}"]).clip(lower=0) / 100
        num, den = num + i * d, den + d
    ok = (iv["delta"] >= 50) & (iv["delta"] >= 0.08 * iv["c1"]) & (den > 0)
    iv["new_avg"] = (num / den).where(ok)
    return iv[key + ["ts0", "ts1", "days", "delta", "new_avg"]]


def _spread(iv: pd.DataFrame, today: pd.Timestamp) -> pd.DataFrame:
    """Spread each interval's added ratings over the months it spans (product x month)."""
    if iv.empty:
        return pd.DataFrame(columns=["ticker", "retailer", "product_id", "month", "new_ratings", "cover", "star_w", "star_sum"])
    parts = []
    rate = iv["delta"] / iv["days"]
    for m in pd.period_range(iv["ts0"].min(), iv["ts1"].max(), freq="M"):
        lo, hi = m.start_time, m.end_time + pd.Timedelta(nanoseconds=1)
        overlap = (np.minimum(iv["ts1"], hi) - np.maximum(iv["ts0"], lo)).dt.total_seconds() / 86400
        hit = overlap > 0
        if not hit.any():
            continue
        span = (min(hi, today) - lo).total_seconds() / 86400      # the current month is only part gone
        part = iv.loc[hit, ["ticker", "retailer", "product_id"]].copy()
        part["month"] = str(m)
        part["new_ratings"] = (rate * overlap)[hit]
        part["cover"] = (overlap / max(span, 1.0))[hit]
        w = (rate * overlap).where(iv["new_avg"].notna(), 0.0)[hit]
        part["star_w"] = w
        part["star_sum"] = (w * iv["new_avg"].fillna(0))[hit]
        parts.append(part)
    pm = pd.concat(parts, ignore_index=True)
    pm = pm.groupby(["ticker", "retailer", "product_id", "month"], as_index=False).sum(numeric_only=True)
    return pm[pm["cover"] >= MIN_COVER]


def _prev_year(month: pd.Series) -> pd.Series:
    return (pd.PeriodIndex(month, freq="M") - 12).astype(str)


def _matched_yoy(pm: pd.DataFrame, value: str, min_base: float = 20) -> pd.DataFrame:
    """Per ticker and month: the same products' total now vs twelve months earlier."""
    key = ["ticker", "retailer", "product_id"]
    cur = pm[key + ["month", value]]
    old = cur.rename(columns={"month": "month_old", value: "old"})
    j = cur.assign(month_old=_prev_year(cur["month"])).merge(old, on=key + ["month_old"])
    g = j.groupby(["ticker", "month"]).agg(cur=(value, "sum"), old=("old", "sum"), matched=("product_id", "size")).reset_index()
    g["yoy"] = (g["cur"] / g["old"] - 1).where(g["old"] >= min_base)
    return g[["ticker", "month", "yoy", "matched"]]


def rating_panel(snaps: pd.DataFrame, today: pd.Timestamp) -> pd.DataFrame:
    pm = _spread(_intervals(snaps), today)
    if pm.empty:
        return pd.DataFrame(columns=["ticker", "month"])
    g = pm.groupby(["ticker", "month"]).agg(new_ratings=("new_ratings", "sum"), rating_products=("product_id", "size"),
                                            sw=("star_w", "sum"), ss=("star_sum", "sum")).reset_index()
    g["new_rating_avg"] = (g["ss"] / g["sw"]).where(g["sw"] > 0)
    y = _matched_yoy(pm, "new_ratings").rename(columns={"yoy": "new_ratings_yoy", "matched": "rating_matched"})
    return g.drop(columns=["sw", "ss"]).merge(y, on=["ticker", "month"], how="left")


def shelf_panel(snaps: pd.DataFrame) -> pd.DataFrame:
    """Price, discount, stock and Amazon 'bought' figures from each product's first snapshot of the month."""
    s = snaps.assign(month=snaps["ts"].dt.strftime("%Y-%m")).sort_values("ts")
    s = s.drop_duplicates(["ticker", "retailer", "product_id", "month"], keep="first").copy()
    s["bought"] = s["bought_recently"].map(_bought)
    s["on_discount"] = (s["list_price"] > s["price"]).where(s["list_price"].notna() & s["price"].notna()).astype(float)
    s["stock"] = s["in_stock"].map(lambda v: np.nan if v is None or pd.isna(v) else float(bool(v)))
    key = ["ticker", "retailer", "product_id"]
    prev = s[key + ["month", "price"]].rename(columns={"price": "price_prev", "month": "month_prev"})
    s["month_prev"] = (pd.PeriodIndex(s["month"], freq="M") - 1).astype(str)
    s = s.merge(prev, on=key + ["month_prev"], how="left")
    s["price_chg"] = (s["price"] / s["price_prev"] - 1).where(s["price_prev"] > 0)
    g = s.groupby(["ticker", "month"]).agg(
        products=("product_id", "size"), stores=("retailer", "nunique"),
        price_chg_mom=("price_chg", "median"), discount_share=("on_discount", "mean"),
        in_stock_share=("stock", "mean"), oos_share=("oos_share", "mean"), median_rank=("rank", "median"),
        bought_units=("bought", "sum"), bought_products=("bought", "count")).reset_index()
    g["bought_units"] = g["bought_units"].where(g["bought_products"] > 0)
    amz = s[s["retailer"].isin(["amazon", "amazon_ca"])].assign(bought=lambda d: d["bought"].fillna(0.0))
    if not amz.empty:
        y = _matched_yoy(amz, "bought", min_base=200).rename(columns={"yoy": "bought_yoy", "matched": "bought_matched"})
        g = g.merge(y, on=["ticker", "month"], how="left")
    return g


def review_panel(reviews: pd.DataFrame, first_read: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """Reviews by the month they were written. `reviews` is cleaned (deduplicated, scored);
    `first_read` gives each product's first collection date, which fixes how far back its
    review list is complete (that date minus the store's history depth)."""
    if reviews.empty:
        return pd.DataFrame(columns=["ticker", "month"])
    r = reviews[reviews["review_date"].notna()].copy()
    r["month"] = r["review_date"].str[:7]
    r["rating"] = pd.to_numeric(r["rating"], errors="coerce")
    q = r.groupby(["ticker", "month"]).agg(review_rating=("rating", "mean"), tone=("tone", "mean"),
                                           neg_share=("rating", lambda s: float((s <= 2).mean())),
                                           review_sample=("rating", "size")).reset_index().sort_values(["ticker", "month"])
    for col, out in (("tone", "abn_tone"), ("review_rating", "abn_rating")):
        base = q.groupby("ticker")[col].transform(lambda s: s.shift(1).rolling(12, min_periods=3).mean())
        q[out] = q[col] - base
    # Velocity: only stores with complete review lists, only months inside each product's window.
    key = ["ticker", "retailer", "product_id"]
    v = r[~r["retailer"].isin(cfg.velocity_exclude)]
    if v.empty:
        return q
    v = v.merge(first_read, on=key, how="left")
    depth = v["retailer"].map(cfg.history_days_for)
    v["valid_from"] = (pd.to_datetime(v["first_read"]) - pd.to_timedelta(depth, unit="D")).dt.strftime("%Y-%m-%d")
    v = v[(v["month"] + "-01") >= v["valid_from"]]
    pm = v.groupby(key + ["month"]).size().rename("n").reset_index()
    g = pm.groupby(["ticker", "month"]).agg(reviews_dated=("n", "sum")).reset_index()
    # Matched year-over-year: every product whose window covers the earlier month, counting
    # months without reviews as zero (so newly launched products add to growth, as they should).
    prods = v.drop_duplicates(key)[key + ["valid_from"]]
    months = sorted(pm["month"].unique())
    rows = []
    lookup = pm.set_index(key + ["month"])["n"]
    for m in months:
        old = str(pd.Period(m, freq="M") - 12)
        ok = prods[prods["valid_from"] <= old + "-01"]
        if ok.empty:
            continue
        idx_c = pd.MultiIndex.from_frame(ok[key].assign(month=m))
        idx_o = pd.MultiIndex.from_frame(ok[key].assign(month=old))
        t = ok[["ticker"]].assign(cur=lookup.reindex(idx_c).fillna(0).values, old=lookup.reindex(idx_o).fillna(0).values)
        s = t.groupby("ticker").sum()
        s["month"] = m
        rows.append(s.reset_index())
    if rows:
        y = pd.concat(rows, ignore_index=True)
        y["reviews_yoy"] = (y["cur"] / y["old"] - 1).where(y["old"] >= 20)
        g = g.merge(y[["ticker", "month", "reviews_yoy"]], on=["ticker", "month"], how="left")
    return q.merge(g, on=["ticker", "month"], how="outer")


def _with_retailers(df: pd.DataFrame, cfg: Config, unique: list[str]) -> pd.DataFrame:
    """Add each store's rows again under the retailer's own ticker (report.retailer_tickers):
    everything collected at Ulta also counts for ULTA, and so on. It is a sample of the store
    (the watchlist's brands there), not the whole store, and costs no extra collection."""
    m = cfg.retailer_tickers
    if not m or df.empty:
        return df
    extra = df[df["retailer"].isin(list(m))].copy()
    if extra.empty:
        return df
    extra["ticker"] = extra["retailer"].map(m)
    return pd.concat([df, extra.drop_duplicates(unique)], ignore_index=True)


def build_panel(cfg: Config, as_of: str | None = None) -> pd.DataFrame:
    """The full ticker x month table."""
    from .processing import clean_reviews

    con = connect()
    today = pd.Timestamp(as_of) if as_of else pd.Timestamp.today()
    parts = []
    if has_table("products"):
        snaps = monthly_snapshots(con)
        snaps = _with_retailers(snaps[snaps["ts"] <= today], cfg, ["retailer", "product_id", "ts"])
        if not snaps.empty:
            parts += [rating_panel(snaps, today), shelf_panel(snaps)]
    if has_table("reviews"):
        raw = con.execute("""SELECT run_ts, retailer, ticker, brand, product_id, review_id, review_date, rating,
                                    title, body, incentivized, syndicated_from FROM reviews
                             WHERE review_date <= ?""", [today.strftime("%Y-%m-%d")]).df()
        first = con.execute("""SELECT ticker, retailer, product_id, substr(min(run_ts), 1, 10) AS first_read
                               FROM reviews GROUP BY 1, 2, 3""").df()
        if not raw.empty:
            raw["rating"] = pd.to_numeric(raw["rating"], errors="coerce")
            rev, _ = clean_reviews(raw)
            rev["rid"] = rev["review_id"].fillna(rev["body"].astype(str).str[:80])
            rev = _with_retailers(rev, cfg, ["retailer", "product_id", "rid"])
            first = _with_retailers(first, cfg, ["retailer", "product_id"])
            parts.append(review_panel(rev, first, cfg))
    parts = [p for p in parts if not p.empty]
    if not parts:
        return pd.DataFrame()
    panel = parts[0]
    for p in parts[1:]:
        panel = panel.merge(p, on=["ticker", "month"], how="outer")
    panel["partial"] = panel["month"] == today.strftime("%Y-%m")
    return panel.sort_values(["ticker", "month"]).reset_index(drop=True)


SIGNALS = ["new_ratings_yoy", "reviews_yoy", "bought_yoy", "abn_tone", "abn_rating", "new_rating_avg",
           "price_chg_mom", "discount_share"]


def panel_markdown(panel: pd.DataFrame, names: dict, months: int = 6) -> str:
    """A compact table of the latest months per company, for the AI-facing report."""
    if panel.empty:
        return "_No data yet._\n"

    def f(v, fmt):
        return "–" if v is None or pd.isna(v) else fmt.format(v)

    cols = [("new_ratings", "{:,.0f}", "New ratings"), ("new_ratings_yoy", "{:+.0%}", "YoY"),
            ("reviews_dated", "{:,.0f}", "Reviews written"), ("reviews_yoy", "{:+.0%}", "YoY"),
            ("bought_units", "{:,.0f}", "Amazon bought"), ("bought_yoy", "{:+.0%}", "YoY"),
            ("review_rating", "{:.2f}", "Review stars"), ("abn_tone", "{:+.3f}", "Abn. tone"),
            ("price_chg_mom", "{:+.1%}", "Price MoM"), ("discount_share", "{:.0%}", "On discount")]
    cols = [c for c in cols if c[0] in panel.columns]
    out = []
    for t, sub in panel.groupby("ticker"):
        sub = sub.tail(months)
        out.append(f"### {t} — {names.get(t, '')}\n")
        out.append("| Month | " + " | ".join(h for _, _, h in cols) + " |")
        out.append("|---|" + "|".join("---" for _ in cols) + "|")
        for r in sub.itertuples():
            label = r.month + (" (partial)" if getattr(r, "partial", False) else "")
            out.append(f"| {label} | " + " | ".join(f(getattr(r, c), fmt) for c, fmt, _ in cols) + " |")
        out.append("")
    return "\n".join(out)
