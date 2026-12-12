"""Shared statistics for the shipping-data backtests."""
import math, os
import numpy as np
import pandas as pd
from scipy import stats

rng = np.random.default_rng(7)


def yuen_t(x, g_frac=0.10):
    """One-sample Yuen trimmed-mean t-test (H0: trimmed mean = 0)."""
    x = np.sort(np.asarray(x, float)); n = len(x); g = int(math.floor(g_frac * n))
    tm = x[g:n - g].mean()
    w = x.copy(); w[:g] = x[g]; w[n - g:] = x[n - g - 1]
    se = w.std(ddof=1) / ((1 - 2 * g / n) * math.sqrt(n))
    t = tm / se; df = n - 2 * g - 1
    return tm, t, df, 2 * stats.t.sf(abs(t), df), g


def winsorize(x, p):
    lo, hi = np.quantile(x, [p, 1 - p]); return np.clip(x, lo, hi)


def newey_west_t(x, lags=None):
    """t-stat of the mean with Newey-West (HAC) standard errors, for autocorrelated returns."""
    x = np.asarray(x, float); n = len(x); m = x.mean(); e = x - m
    if lags is None: lags = int(math.floor(4 * (n / 100) ** (2 / 9)))
    s = (e @ e) / n
    for L in range(1, lags + 1):
        w = 1 - L / (lags + 1); s += 2 * w * (e[L:] @ e[:-L]) / n
    return m / math.sqrt(s / n), lags


def block_bootstrap_ci(x, block=4, n_boot=10000):
    x = np.asarray(x, float); n = len(x); nb = int(math.ceil(n / block)); out = []
    for _ in range(n_boot):
        starts = rng.integers(0, n - block + 1, nb)
        out.append(np.concatenate([x[s:s + block] for s in starts])[:n].mean())
    return np.percentile(out, [2.5, 97.5])


def describe(x, label, periods_per_year=None, hac=False):
    x = np.asarray(x, float); n = len(x)
    wins, losses = x[x > 0], x[x <= 0]
    t, p = stats.ttest_1samp(x, 0)
    wil = stats.wilcoxon(x).pvalue if n >= 6 else float("nan")
    sign_p = stats.binomtest(int((x > 0).sum()), n, 0.5).pvalue
    pf = wins.sum() / abs(losses.sum()) if losses.sum() != 0 else float("inf")
    L = [f"--- {label} (n={n}) ---",
         f"  Mean {x.mean()*100:+7.2f}%   Median {np.median(x)*100:+7.2f}%   Std {x.std(ddof=1)*100:6.2f}%",
         f"  Lowest {x.min()*100:+7.2f}%   Highest {x.max()*100:+7.2f}%   5th/95th pct {np.percentile(x,5)*100:+.2f}% / {np.percentile(x,95)*100:+.2f}%",
         f"  Skew {stats.skew(x):+.2f}   Excess kurtosis {stats.kurtosis(x):+.2f}",
         f"  Hit rate {(x>0).mean()*100:.1f}%   Profit factor {pf:.2f}   Avg win {wins.mean()*100 if len(wins) else 0:+.2f}%   Avg loss {losses.mean()*100 if len(losses) else 0:+.2f}%",
         f"  t-stat {t:+.2f} (p {p:.4f})   Wilcoxon p {wil:.4f}   Sign-test p {sign_p:.4f}"]
    if hac:
        tnw, lags = newey_west_t(x); lo, hi = block_bootstrap_ci(x)
        L.append(f"  Newey-West t {tnw:+.2f} (lags {lags})   Block-bootstrap 95% CI for mean [{lo*100:+.2f}%, {hi*100:+.2f}%]")
    else:
        bs = [rng.choice(x, n).mean() for _ in range(10000)]
        L.append(f"  Bootstrap 95% CI for mean [{np.percentile(bs,2.5)*100:+.2f}%, {np.percentile(bs,97.5)*100:+.2f}%]")
    if periods_per_year:
        sr = x.mean() / x.std(ddof=1) * math.sqrt(periods_per_year)
        eq = np.cumprod(1 + x); dd = (eq / np.maximum.accumulate(eq) - 1).min()
        yrs = n / periods_per_year; cagr = eq[-1] ** (1 / yrs) - 1
        L.append(f"  Annualized Sharpe {sr:+.2f}   CAGR {cagr*100:+.2f}%   Max drawdown {dd*100:.2f}%   Total {(eq[-1]-1)*100:+.1f}%")
    return "\n".join(L)


def outlier_block(x, label):
    tm, t, df, p, g = yuen_t(x, 0.10)
    kept = np.sort(np.asarray(x))[g:len(x) - g]
    out = [describe(kept, f"{label} - trimmed 10% each tail (drop {g}+{g})"),
           f"  Yuen trimmed-mean t {t:+.2f} (df {df}, p {p:.4f})  <- use this, not the plain t above",
           describe(winsorize(np.asarray(x), 0.05), f"{label} - winsorized 5%/95%"),
           describe(winsorize(np.asarray(x), 0.10), f"{label} - winsorized 10%/90%")]
    return "\n".join(out)


def load_prices(path):
    p = pd.read_csv(path, parse_dates=["date"])
    return p.pivot(index="date", columns="symbol", values="adjclose").sort_index()


# Folders come from collectors/helpers.py: <repo>\data\shipping-port-tracker\ (or DATA_DIR in .env).
import sys  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "collectors"))
from helpers import DATA, CHART, RESULTS  # noqa: E402,F401


def portwatch_daily(port_ids, fields, bundled):
    """Daily sums across ports. Uses fresh collector files (raw/portwatch_<id>.csv) when all exist,
    otherwise the bundled snapshot file shipped with the toolkit."""
    files = [os.path.join(DATA, f"portwatch_{p}.csv") for p in port_ids]
    if all(os.path.exists(f) for f in files):
        df = pd.concat([pd.read_csv(f, usecols=["date"] + fields) for f in files])
        return df.groupby("date", as_index=False)[fields].sum().assign(date=lambda d: pd.to_datetime(d.date)).sort_values("date")
    return pd.read_csv(os.path.join(DATA, bundled), parse_dates=["date"])
