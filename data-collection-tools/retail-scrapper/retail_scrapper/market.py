"""Checks the signals against what they are meant to predict: reported revenue and stock returns.

  run.bat edge      writes reports/edge_<date>.md, reports/signal_panel.csv and
                    reports/edge_quarters.csv

Two questions, kept apart on purpose:
  1. Do the signals track SALES? Each signal, averaged over a company's fiscal quarter, against
     that quarter's reported revenue growth (SEC XBRL data, free; US filers only).
  2. Do they lead the STOCK? Each month's signal against the return over the following one and
     three months, in excess of a benchmark. Signals are taken as known at month end and
     returns start after it, so nothing looks ahead.

Prices come from Yahoo Finance through the yfinance package (free, no key). Both downloads are
cached in data/cache/.
"""

from __future__ import annotations

import json
import time
from datetime import date

import numpy as np
import pandas as pd

from .config import CACHE, REPORTS, Config
from .prices import yahoo_symbol  # noqa: F401 - one spelling rule, used below and re-exported
from .signals import SIGNALS, build_panel, panel_markdown

REV_TAGS = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet"]
MIN_NAMES = 8        # companies needed in a month before a cross-section is ranked


# ---- prices -------------------------------------------------------------------
def load_prices(tickers: list[str], start: str, max_age_hours: float = 20, log=print) -> pd.DataFrame:
    """Daily adjusted closes: columns date, ticker, close. Cached for `max_age_hours`."""
    path, miss_path = CACHE / "prices.parquet", CACHE / "prices_missing.json"
    want = sorted(set(tickers))
    # The permanent price store (`run.bat prices`) comes first; Yahoo only fills what it lacks.
    from . import prices as store
    stored = store.adjusted_closes(want, start)
    have = set(stored["ticker"])
    if have:
        want = [t for t in want if t not in have]
        if not want:
            return stored.reset_index(drop=True)
        log(f"  prices: {len(have)} tickers from the price store, {len(want)} from Yahoo")
        return pd.concat([stored, _yahoo_closes(want, start, path, miss_path, max_age_hours, log)],
                         ignore_index=True)
    return _yahoo_closes(want, start, path, miss_path, max_age_hours, log)


def _yahoo_closes(want, start, path, miss_path, max_age_hours, log) -> pd.DataFrame:
    if path.exists() and time.time() - path.stat().st_mtime < max_age_hours * 3600:
        df = pd.read_parquet(path)
        known_missing = set(json.loads(miss_path.read_text())) if miss_path.exists() else set()
        if set(want) <= set(df["ticker"]) | known_missing and df["date"].min()[:7] <= start[:7]:
            return df
    try:
        import yfinance as yf
    except ImportError:
        raise SystemExit("The price download needs yfinance. Run setup.bat again "
                         "(or: .venv\\Scripts\\pip install yfinance).") from None
    rows, missing = [], []
    for i in range(0, len(want), 40):
        chunk = want[i:i + 40]
        symbols = {yahoo_symbol(t): t for t in chunk}
        data = yf.download(list(symbols), start=start, interval="1d", auto_adjust=True, progress=False,
                           group_by="ticker", threads=True)
        for sym, t in symbols.items():
            try:
                close = data[sym]["Close"].dropna()
            except (KeyError, TypeError):
                close = pd.Series(dtype=float)
            if close.empty:
                missing.append(t)
                continue
            rows.append(pd.DataFrame({"date": close.index.strftime("%Y-%m-%d"), "ticker": t, "close": close.values}))
    if missing:
        log(f"  no price history for: {', '.join(missing)}")
    df = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["date", "ticker", "close"])
    if not df.empty:
        df.to_parquet(path, index=False)
        miss_path.write_text(json.dumps(missing))
    return df


def forward_returns(prices: pd.DataFrame, benchmark: str) -> pd.DataFrame:
    """Per ticker and month: return over the next 1 and 3 months, minus the benchmark's."""
    if prices.empty:
        return pd.DataFrame(columns=["ticker", "month", "fwd_1m", "fwd_3m"])
    p = prices.assign(month=prices["date"].str[:7]).sort_values("date")
    m = p.groupby(["ticker", "month"])["close"].last().unstack("ticker").sort_index()
    out = []
    for h in (1, 3):
        r = m.shift(-h) / m - 1
        if benchmark in r.columns:
            r = r.sub(r[benchmark], axis=0)
        out.append(r.stack().rename(f"fwd_{h}m"))
    res = pd.concat(out, axis=1).reset_index()
    return res[res["ticker"] != benchmark]


# ---- reported revenue (SEC) -----------------------------------------------------
def quarterly_revenue(facts: dict) -> pd.DataFrame:
    """Quarterly revenue from an SEC companyfacts file: columns end, revenue, filed, yoy.

    Companies report the fourth quarter only inside the annual figure, so it is derived as the
    year minus the three quarters inside it."""
    q: dict[str, tuple[float, str]] = {}
    fy: dict[str, tuple[float, str, str]] = {}
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    for tag in REV_TAGS:
        for e in ((gaap.get(tag) or {}).get("units") or {}).get("USD") or []:
            if not e.get("start") or not e.get("end") or e.get("val") is None:
                continue
            days = (pd.Timestamp(e["end"]) - pd.Timestamp(e["start"])).days
            filed = e.get("filed") or ""
            if 80 <= days <= 100:
                # the first filing of a period is when the market learned it; keep that date
                if e["end"] not in q or filed < q[e["end"]][1]:
                    q[e["end"]] = (float(e["val"]), filed)
            elif 350 <= days <= 380 and (e["end"] not in fy or filed < fy[e["end"]][1]):
                fy[e["end"]] = (float(e["val"]), filed, e["start"])
    for end, (val, filed, start) in fy.items():
        if end in q:
            continue
        inside = [v for k, (v, _) in q.items() if start < k < end]
        if len(inside) == 3:
            q[end] = (val - sum(inside), filed)
    if not q:
        return pd.DataFrame(columns=["end", "revenue", "filed", "yoy"])
    df = pd.DataFrame([{"end": k, "revenue": v, "filed": f} for k, (v, f) in q.items()]).sort_values("end")
    ends = pd.to_datetime(df["end"])
    yoy = []
    for e, rev in zip(ends, df["revenue"]):
        gap = (e - ends).dt.days
        prior = df.loc[(gap >= 350) & (gap <= 380), "revenue"]
        yoy.append(rev / prior.iloc[-1] - 1 if len(prior) and prior.iloc[-1] > 0 else np.nan)
    df["yoy"] = yoy
    return df.reset_index(drop=True)


def load_revenue(tickers: list[str], cfg: Config, log=print) -> pd.DataFrame:
    """Quarterly revenue growth for the US filers among `tickers` (cached 7 days per company)."""
    from .universe import _fresh, _sec_get, load_sec_tickers

    try:
        sec = load_sec_tickers(cfg)
    except SystemExit as e:
        log(f"  revenue check skipped: {e}")
        return pd.DataFrame(columns=["ticker", "end", "revenue", "filed", "yoy"])
    cik = {str(t).upper(): int(c) for t, c in zip(sec["ticker"], sec["cik"])}
    folder = CACHE / "sec_facts"
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for t in sorted(set(tickers)):
        c = cik.get(t.upper())
        if c is None:
            continue
        path = folder / f"{c}.json"
        if not _fresh(path, 7):
            try:
                resp = _sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{c:010d}.json", cfg.sec_user_agent)
                path.write_text(resp.text, encoding="utf-8")
                time.sleep(0.15)                       # SEC asks for at most 10 requests a second
            except Exception as e:  # noqa: BLE001 - one company's file missing isn't fatal
                log(f"  {t}: no SEC revenue data ({e})")
                continue
        q = quarterly_revenue(json.loads(path.read_text(encoding="utf-8")))
        if not q.empty:
            out.append(q.assign(ticker=t))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame(columns=["ticker", "end", "revenue", "filed", "yoy"])


def quarter_signals(panel: pd.DataFrame, revenue: pd.DataFrame) -> pd.DataFrame:
    """Each reported quarter with the signals averaged over its three months."""
    if panel.empty or revenue.empty:
        return pd.DataFrame()
    sig = [s for s in SIGNALS if s in panel.columns]
    by = {t: g.set_index("month") for t, g in panel.groupby("ticker")}
    rows = []
    for r in revenue.itertuples():
        if r.ticker not in by:
            continue
        end = pd.Timestamp(r.end)
        last = pd.Period(end, freq="M") if end.day >= 15 else pd.Period(end, freq="M") - 1
        months = [str(last - i) for i in range(3)]
        sub = by[r.ticker].reindex(months)[sig]
        vals = sub.mean().where(sub.notna().sum() >= 2)
        if vals.notna().any():
            rows.append({"ticker": r.ticker, "quarter_end": r.end, "filed": r.filed, "revenue_yoy": r.yoy, **vals.to_dict()})
    return pd.DataFrame(rows)


# ---- statistics -----------------------------------------------------------------
def _spearman(a: pd.Series, b: pd.Series) -> float:
    ok = a.notna() & b.notna()
    if ok.sum() < 5 or a[ok].nunique() < 3 or b[ok].nunique() < 3:
        return np.nan
    return float(a[ok].rank().corr(b[ok].rank()))


def revenue_fit(q: pd.DataFrame) -> pd.DataFrame:
    """Per signal: rank correlation with revenue growth, pooled and within company."""
    rows = []
    for s in [c for c in SIGNALS if c in q.columns]:
        d = q[["ticker", s, "revenue_yoy"]].dropna()
        if len(d) < 5:
            continue
        big = d.groupby("ticker").filter(lambda g: len(g) >= 4)
        within = np.nan
        if not big.empty:
            dm = big[[s, "revenue_yoy"]] - big.groupby("ticker")[[s, "revenue_yoy"]].transform("mean")
            within = _spearman(dm[s], dm["revenue_yoy"])
        rows.append({"signal": s, "quarters": len(d), "companies": d["ticker"].nunique(),
                     "pooled": _spearman(d[s], d["revenue_yoy"]), "within_company": within})
    return pd.DataFrame(rows)


def return_fit(panel: pd.DataFrame, fwd: pd.DataFrame) -> pd.DataFrame:
    """Per signal and horizon: average monthly rank correlation (IC) with forward excess return."""
    if panel.empty or fwd.empty:
        return pd.DataFrame()
    j = panel[~panel.get("partial", False)].merge(fwd, on=["ticker", "month"])
    rows = []
    for s in [c for c in SIGNALS if c in j.columns]:
        for h in ("fwd_1m", "fwd_3m"):
            ics, spreads = [], []
            for _, g in j[["month", s, h]].dropna().groupby("month"):
                if len(g) < MIN_NAMES:
                    continue
                ic = _spearman(g[s], g[h])
                if np.isnan(ic):
                    continue
                ics.append(ic)
                lo, hi = g[s].quantile([1 / 3, 2 / 3])
                spreads.append(g.loc[g[s] >= hi, h].mean() - g.loc[g[s] <= lo, h].mean())
            if not ics:
                continue
            n = len(ics)
            sd = float(np.std(ics, ddof=1)) if n > 1 else np.nan
            rows.append({"signal": s, "horizon": h[4:], "months": n, "mean_ic": float(np.mean(ics)),
                         "t_stat": float(np.mean(ics) / sd * np.sqrt(n)) if sd and sd > 0 else np.nan,
                         "top_minus_bottom": float(np.nanmean(spreads))})
    return pd.DataFrame(rows)


def _md(df: pd.DataFrame, fmt: dict) -> str:
    if df.empty:
        return "_Not enough data yet._\n"
    head = "| " + " | ".join(df.columns) + " |\n|" + "|".join("---" for _ in df.columns) + "|\n"
    body = ""
    for r in df.itertuples(index=False):
        cells = []
        for c, v in zip(df.columns, r):
            cells.append("–" if v is None or (isinstance(v, float) and np.isnan(v)) else fmt.get(c, "{}").format(v))
        body += "| " + " | ".join(cells) + " |\n"
    return head + body


def write_edge(cfg: Config, universe: pd.DataFrame, as_of: str | None = None, log=print) -> str:
    panel = build_panel(cfg, as_of)
    if panel.empty:
        raise SystemExit("No collected data yet. Run `run.bat collect` first.")
    (REPORTS / "signals").mkdir(parents=True, exist_ok=True)
    (REPORTS / "edge").mkdir(parents=True, exist_ok=True)
    panel.to_csv(REPORTS / "signals" / "signal_panel.csv", index=False)
    tickers = sorted(panel["ticker"].unique())
    start = (pd.Period(panel["month"].min(), freq="M") - 1).start_time.strftime("%Y-%m-%d")
    prices = load_prices(tickers + [cfg.benchmark], start, log=log)
    fwd = forward_returns(prices, cfg.benchmark)
    revenue = load_revenue(tickers, cfg, log)
    quarters = quarter_signals(panel, revenue)
    if not quarters.empty:
        quarters.to_csv(REPORTS / "edge" / "edge_quarters.csv", index=False)
    names = universe.drop_duplicates("ticker").set_index("ticker")["company"].to_dict() if "company" in universe else {}
    today = (as_of or date.today().isoformat())[:10]
    months = panel.loc[~panel["partial"], "month"].nunique()
    L = [f"# Signal check — {today}\n",
         f"{len(tickers)} companies, {months} complete months of signals "
         f"({panel['month'].min()} to {panel['month'].max()}). Files: `signals\\signal_panel.csv` (every company and "
         "month), `edge\\edge_quarters.csv` (signals next to reported revenue growth).\n",
         "## Read this first\n",
         "- A rank correlation near 0 means no relationship; above about 0.1 on returns is unusual and should "
         "be doubted before it is believed. With fewer than ~24 months and ~30 companies per month, anything "
         "here is a hint, not a finding.\n"
         "- Many signals are tried at once, so one of them will look good by chance. Trust a signal only if it "
         "also tracks revenue (first table) and the sign makes sense.\n"
         "- Survivorship: only products listed today are followed, which flatters companies that replace their "
         "range often. Compare within a category.\n"
         "- Backfilled history (review dates, Wayback Machine) was all public at the time, but the product list "
         "it is measured on was chosen today.\n",
         "## 1. Do the signals track reported revenue?\n",
         "Rank correlation between each signal (averaged over the fiscal quarter) and that quarter's revenue "
         "growth year over year. 'Within company' removes each company's own average, so it asks whether the "
         "signal moves when that company's growth moves.\n",
         _md(revenue_fit(quarters) if not quarters.empty else pd.DataFrame(),
             {"pooled": "{:+.2f}", "within_company": "{:+.2f}"}),
         "\n## 2. Do the signals lead the stock?\n",
         f"Average monthly rank correlation (IC) between the signal at month end and the return over the next "
         f"1 and 3 months in excess of {cfg.benchmark}; months with fewer than {MIN_NAMES} companies are skipped. "
         "Top minus bottom = average excess return of the top third less the bottom third. Three-month returns "
         "overlap, so their t-statistics are overstated.\n",
         _md(return_fit(panel, fwd), {"mean_ic": "{:+.3f}", "t_stat": "{:+.1f}", "top_minus_bottom": "{:+.2%}"})]
    if not quarters.empty:
        latest = quarters.sort_values("quarter_end").groupby("ticker").tail(1)
        pending = panel[~panel["partial"]].merge(latest[["ticker", "quarter_end"]], on="ticker", how="left")
        pending = pending[pending["month"] > pending["quarter_end"].fillna("0000-00").str[:7]]
        sig = [s for s in ("new_ratings_yoy", "reviews_yoy", "bought_yoy", "abn_tone") if s in pending.columns]
        if not pending.empty and sig:
            now = pending.groupby("ticker")[sig].mean().dropna(how="all").reset_index()
            for s in sig:
                now[s + "_pct"] = now[s].rank(pct=True)
            L += ["\n## 3. Months since each company's last reported quarter\n",
                  "Average signal over the months not yet covered by a filed quarter (the part the market has no "
                  "revenue number for). `_pct` is the company's rank among the others, 0 to 1.\n",
                  _md(now, {**{s: "{:+.2f}" for s in sig}, **{s + "_pct": "{:.2f}" for s in sig}})]
    L += ["\n## Latest months by company\n", panel_markdown(panel, names)]
    path = REPORTS / "edge" / f"edge_{today}.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return str(path)
