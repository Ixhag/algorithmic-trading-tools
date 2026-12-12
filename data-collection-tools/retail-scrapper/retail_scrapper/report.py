"""Writes the markdown report meant to be handed to Claude or another AI for analysis.

Output:
  reports/on-demand/retail_report_<date>.md   an on-demand report (monthly ones: reports/monthly/)
  reports/latest.md                           copy of the newest report
  reports/on-demand/metrics_<date>.csv        the full period-by-company table behind it
"""

from __future__ import annotations

import math
import shutil
from datetime import date, timedelta

import pandas as pd

from .config import REPORTS, Config
from .processing import Results, complaint_themes


def _f(v, fmt="{:.2f}", na="–"):
    if v is None or (isinstance(v, float) and math.isnan(v)) or pd.isna(v):
        return na
    return fmt.format(v)


def _pct(v):
    return _f(v, "{:.0%}")


def _spct(v):
    return _f(v, "{:+.1%}")


def _table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "_No data yet._\n"
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def _snip(text, n=220) -> str:
    t = " ".join(str(text or "").split())
    return (t[: n - 1] + "…") if len(t) > n else t


def build_report(res: Results, universe: pd.DataFrame, cfg: Config) -> str:
    today = date.today().isoformat()
    m = res.metrics
    names = universe.drop_duplicates("ticker").set_index("ticker")["company"].to_dict()
    L: list[str] = []
    L.append(f"# Retail signal report — {today}\n")
    L.append(
        "## How to read this\n\n"
        "Built from public product pages and reviews at "
        f"{', '.join(cfg.retailers)}. Reviews are de-duplicated across stores, "
        "incentivized reviews are dropped, and each review gets a tone score from -1 (very negative) "
        "to +1 (very positive) using VADER, a rule-based sentiment model.\n\n"
        f"- **Period**: {cfg.period}. The newest period is usually incomplete (marked *partial*).\n"
        f"- **Abnormal tone** = this period's average tone minus the average of the previous "
        f"{cfg.baseline_periods} periods. Reviews always skew positive, so the *change* is the signal. "
        "Research on Amazon reviews (Jin 2023) found drops in tone predicted weaker sales and earnings "
        "surprises; rises predicted little.\n"
        "- **Abnormal rating / negative share** work the same way for star ratings and the share of 1–2 star reviews.\n"
        f"- Periods with fewer than {cfg.min_reviews} reviews are marked *thin*; treat them as noise.\n"
        "- **Shelf metrics** compare each product's latest snapshot with its own previous one: price changes, "
        "discounting, stock availability, Amazon Best Sellers Rank (lower = selling more), and new ratings "
        "(growth in rating counts, a rough proxy for units sold).\n"
        "- This is one input among several, not a trading signal on its own.\n"
    )

    # Coverage ---------------------------------------------------------------
    L.append("## Data coverage\n")
    s = res.stats
    L.append(
        f"Reviews: {s.get('raw_rows', 0):,} rows collected → {s.get('unique_per_store', 0):,} unique per store → "
        f"{s.get('syndicated_duplicates_removed', 0):,} cross-store duplicates removed → "
        f"{s.get('incentivized_removed', 0):,} incentivized removed → **{s.get('final_reviews', 0):,} used**.\n"
    )
    if not res.fetch.empty:
        rows = [[r.retailer, int(r.pages), int(r.ok), _pct(r.ok / r.pages if r.pages else None)]
                for r in res.fetch.itertuples()]
        L.append("Last run's page fetches (low success means that store was blocking or its page layout changed):\n")
        L.append(_table(["Retailer", "Pages", "OK", "Success"], rows))

    from .collectors.amazon import SESSION_FILE  # local import: report doesn't otherwise need collectors

    if SESSION_FILE.exists():
        import json

        for domain, info in json.loads(SESSION_FILE.read_text()).items():
            if info.get("status") == "expired":
                L.append(f"\n**Amazon sign-in on {domain} expired ({info.get('ts', '')[:10]}).** Amazon reviews fell "
                         "back to the few that guests see. Run `run.bat amazon-login"
                         + (" ca" if domain.endswith(".ca") else "") + "` to sign in again.\n")
            elif info.get("status") == "active":
                L.append(f"\nAmazon ({domain}): signed in; full newest-first review lists collected.\n")

    if m.empty:
        L.append("\n_No reviews with dates yet. Run `run.bat collect` a few times first._\n")
        return "\n".join(L)

    current = m["period"].max()
    complete = m[m["period"] < current]
    latest_complete = complete["period"].max() if not complete.empty else None

    # Alerts -----------------------------------------------------------------
    L.append(f"\n## Alerts — latest complete period ({latest_complete or 'n/a'})\n")
    if latest_complete:
        a = m[(m["period"] == latest_complete) & ~m["thin"] & (m["abn_tone"] <= cfg.tone_alert)]
        a = a.sort_values("abn_tone")
        rows = [[r.ticker, names.get(r.ticker, ""), int(r.reviews), _f(r.abn_tone, "{:+.3f}"),
                 _f(r.abn_rating, "{:+.2f}"), _spct(r.abn_pct_negative)] for r in a.itertuples()]
        L.append(f"Companies whose abnormal tone fell to {cfg.tone_alert:+.2f} or lower, with enough reviews to trust:\n")
        L.append(_table(["Ticker", "Company", "Reviews", "Abn. tone", "Abn. rating", "Abn. % negative"], rows))

    # Summary ----------------------------------------------------------------
    L.append("\n## All companies\n")
    rows = []
    for t in sorted(m["ticker"].unique()):
        sub = m[m["ticker"] == t].set_index("period")
        lc = sub.loc[latest_complete] if latest_complete in sub.index else None
        cur = sub.loc[current] if current in sub.index else None
        rows.append([
            t, names.get(t, ""),
            int(lc.reviews) if lc is not None else 0,
            _f(lc.avg_rating) if lc is not None else "–",
            _f(lc.avg_tone, "{:.3f}") if lc is not None else "–",
            _f(lc.abn_tone, "{:+.3f}") if lc is not None else "–",
            ("thin" if lc is not None and lc.thin else "ok") if lc is not None else "none",
            int(cur.reviews) if cur is not None else 0,
            _f(cur.abn_tone, "{:+.3f}") if cur is not None else "–",
        ])
    L.append(f"Latest complete period = {latest_complete}; current (partial) period = {current}.\n")
    L.append(_table(["Ticker", "Company", "Reviews", "Avg rating", "Avg tone", "Abn. tone", "Data",
                     "Reviews (partial)", "Abn. tone (partial)"], rows))

    # Shelf ------------------------------------------------------------------
    L.append("\n## Shelf: price, stock and sales rank (latest run vs previous)\n")
    sh = res.shelf
    if sh.empty or sh["previous_run"].isna().all():
        L.append("_Needs at least two collection runs._\n")
    else:
        L.append(f"Latest run {sh['latest_run'].iloc[0]}; each product is compared with its own previous "
                 f"snapshot (most recent of those: {sh['previous_run'].iloc[0]}). 'Per day' divides new ratings "
                 "by the days between a product's two snapshots, so daily and weekly gaps compare.\n")
        rows = [[r.ticker, int(r.products), int(r.retailers), _spct(r.avg_price_chg), _pct(r.pct_on_discount),
                 _pct(r.pct_in_stock), _f(r.new_ratings, "{:,.0f}"), _f(r.ratings_per_day, "{:,.1f}"),
                 _f(r.median_amazon_rank, "{:,.0f}"),
                 _spct(r.median_rank_chg)] for r in sh.sort_values("ticker").itertuples()]
        L.append(_table(["Ticker", "Products", "Stores", "Avg price chg", "On discount", "In stock",
                         "New ratings", "Per day", "Median Amazon rank", "Rank chg (+ = worse)"], rows))

    # Detail -----------------------------------------------------------------
    L.append("\n## Company detail\n")
    rev = res.reviews
    for t in sorted(m["ticker"].unique()):
        sub = m[m["ticker"] == t].sort_values("period").tail(6)
        L.append(f"### {t} — {names.get(t, '')}\n")
        rows = [[r.period + (" (partial)" if r.period == current else ""), int(r.reviews), int(r.retailers),
                 _f(r.avg_rating), _f(r.avg_tone, "{:.3f}"), _f(r.abn_tone, "{:+.3f}"), _pct(r.pct_negative),
                 "thin" if r.thin else ""] for r in sub.itertuples()]
        L.append(_table(["Period", "Reviews", "Stores", "Avg rating", "Avg tone", "Abn. tone", "% 1–2 star", ""], rows))
        periods = sorted(sub["period"].unique(), reverse=True)
        themes = complaint_themes(rev, t, periods, cfg)
        if themes:
            L.append(f"Complaint themes in 1–2 star reviews ({periods[0]} vs {periods[1] if len(periods) > 1 else '–'}): "
                     + "; ".join(f"{th} {c} vs {p}" for th, c, p in themes) + "\n")
        neg = rev[(rev["ticker"] == t) & (rev["rating"] <= 2)].sort_values("review_date", ascending=False).head(3)
        if not neg.empty:
            L.append("Recent negative reviews:\n")
            for r in neg.itertuples():
                L.append(f"- {r.review_date} · {r.retailer} · {int(r.rating)}★ · {_snip(r.title, 80)} — {_snip(r.body)}")
            L.append("")
    return "\n".join(L)


def write_report(res: Results, universe: pd.DataFrame, cfg: Config, month: str | None = None) -> str:
    """Write a report. With `month` (YYYY-MM) it is the monthly report in reports/monthly/;
    otherwise an on-demand report in reports/on-demand/ named by today's date."""
    stamp = month or date.today().isoformat()
    folder = REPORTS / "monthly" if month else REPORTS / "on-demand"
    folder.mkdir(parents=True, exist_ok=True)
    md = build_report(res, universe, cfg)
    if month:
        md = md.replace("# Retail signal report — ", f"# Monthly retail signal report — {month} (generated ", 1)
        md = md.replace("\n", ")\n", 1)
    path = folder / f"retail_report_{stamp}.md"
    path.write_text(md, encoding="utf-8")
    shutil.copyfile(path, REPORTS / "latest.md")
    if not res.metrics.empty:
        res.metrics.to_csv(folder / f"metrics_{stamp}.csv", index=False)
    return str(path)


def monthly_report_due(today: date, existing: set[str], months_with_data: set[str]) -> str | None:
    """Which month's report to write now, if any.

    On the last day of a month: that month's report. On any other day: last month's report
    if it was never written (the computer was off at month end) and data was collected then.
    """
    tomorrow = today + timedelta(days=1)
    if tomorrow.month != today.month:
        key = today.strftime("%Y-%m")
        return None if key in existing else key
    prev = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    if prev not in existing and prev in months_with_data:
        return prev
    return None
