r"""Small shared helpers: data folders, HTTP session, append-and-dedupe CSV writer.

Collected data lives in the shared data folder next to the other data-collection tools:
    <repo>\data\shipping-port-tracker\
        raw\          collected series (CSV), PortWatch snapshots\, raw page texts, expanded\
        chart-data\   stock prices: prices_daily.csv, prices_expanded.csv
        cache\        working files: the AISdb database and its input
        reports\backtests\   backtest results
Set DATA_DIR in .env (or Windows) to keep it somewhere else, e.g. E:\shipping-data.
"""
import os, time, datetime as dt
import pandas as pd
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_env(p=os.path.join(ROOT, ".env")):
    """Read KEY=value lines from the toolkit's .env file into the environment.
    Values already set in Windows (setx) win over the file. Blank values are ignored."""
    if not os.path.exists(p): return
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, v = line.split("=", 1); k, v = k.strip(), v.strip().strip('"').strip("'")
        if v and not os.environ.get(k): os.environ[k] = v


load_env()

DATA_ROOT = os.path.normpath(os.path.join(ROOT, os.environ.get("DATA_DIR") or
                                          os.path.join("..", "..", "data", "shipping-port-tracker")))
DATA = os.path.join(DATA_ROOT, "raw")                  # collected series
CHART = os.path.join(DATA_ROOT, "chart-data")          # stock prices
CACHE = os.path.join(DATA_ROOT, "cache")               # AISdb database and its input
RESULTS = os.path.join(DATA_ROOT, "reports", "backtests")
for _d in (DATA, CHART, CACHE, RESULTS):
    os.makedirs(_d, exist_ok=True)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/141.0 Safari/537.36"}


def session():
    s = requests.Session(); s.headers.update(UA); return s


def get(url, s=None, tries=3, **kw):
    s = s or session()
    for i in range(tries):
        try:
            r = s.get(url, timeout=kw.pop("timeout", 60), **kw)
            if r.status_code == 429:
                time.sleep(5 * (i + 1)); continue
            r.raise_for_status(); return r
        except requests.RequestException:
            if i == tries - 1: raise
            time.sleep(3 * (i + 1))


def path(name):
    """A file in raw (collected series)."""
    return os.path.join(DATA, name)


def chart_path(name):
    """A file in chart-data (stock prices)."""
    return os.path.join(CHART, name)


def upsert_csv(df, name, keys):
    """Append rows to raw/<name>, replacing any existing rows with the same key columns."""
    p = path(name)
    if os.path.exists(p):
        old = pd.read_csv(p, dtype=str)
        df = pd.concat([old, df.astype(str)], ignore_index=True)
    df = df.astype(str).drop_duplicates(subset=keys, keep="last").sort_values(keys)
    df.to_csv(p, index=False)
    return p, len(df)


def stamp():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)
