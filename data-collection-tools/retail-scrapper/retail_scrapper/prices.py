"""Stock prices for backtesting (`run.bat prices`): a permanent daily price history for every
watchlist company, the benchmarks and the retailers' own tickers. Read-only market data: this
tool never places orders and never calls a trading API.

Adapted from the gov-contracts-scrapper's price collector: daily bars, corporate actions and
1-minute bars with the same settings (its tick quotes around contract awards are not part of
this tool).

Sources
- US listings (NYSE, Nasdaq, NYSE American, NYSE Arca, Cboe): Alpaca market data, free keys in
  .env (ALPACA_API_KEY / ALPACA_SECRET_KEY). GET /v2/stocks/bars with many symbols per request,
  timeframe 1Day, feed sip, downloaded three times: adjustment=raw, =split and =all
  (splits + cash dividends + spin-offs). GET /v1/corporate-actions for splits, dividends,
  mergers, name changes and delistings. Both checked against Alpaca's API reference.
- TSX, TSX Venture and OTC listings (free Alpaca keys don't include OTC), and everything when
  no keys are set: Yahoo Finance via yfinance. Yahoo's "Close" is already split-adjusted, so
  the raw price is worked back out from Yahoo's split history.

Survivorship: inactive watchlist companies are included (Olaplex until its take-private,
Allbirds/Smartbird, ...). Alpaca follows renames (VSCO history comes back under VSXY) and
keeps delisted symbols' history.

Storage: chart-data/daily/<TICKER>.parquet, one file per ticker (zstd), columns:
  date            trading day (YYYY-MM-DD, US Eastern for Alpaca)
  open high low close volume   raw, as traded that day
  trades vwap     trade count and volume-weighted price (Alpaca only)
  close_split volume_split     adjusted for splits only
  close_adj       adjusted for splits, dividends and spin-offs: total-return series
  source currency
plus chart-data/corporate_actions.parquet (one row per action, full record as JSON) and
chart-data/state.json (last full download per ticker, failures).

Keeping adjusted prices consistent: adjusted history changes whenever a split or dividend is
applied, so a ticker's whole history is downloaded again when a split, dividend or spin-off
with a newer ex-date appears, or at least every `prices.full_refresh_days`. In between, only
the last few days are downloaded (with a 10-day overlap that picks up late corrections).

1-minute bars (US listings, Alpaca): every trading day from `prices.bars_start`, 04:00 to 20:00
Eastern, raw prices, columns t (int64 ns UTC), o h l c vw (int64, dollars x 10,000), v, n, ticker.
The current month is topped up first, then every ticker gets one month at a time going
backwards (newest first), time-boxed by `prices.max_minutes` (`--overnight`: overnight_max_minutes)
and resumed next run. Renamed or delisted symbols are retried with `asof`. Each request writes
bars_1min/_runs/<TICKER>/<label>_<run>.parquet; at the end of every run these are merged into
bars_1min/<TICKER>/<YEAR>.parquet (by the bars' own year, one row per minute, newest download
wins). Everything under chart-data counts against `prices.max_disk_gb`; minute bars stop when
the next chunk would cross it, and the report says so.

DuckDB views (storage.connect): price_daily, price_returns (daily total return from
close_adj), corporate_actions, price_bars_1min (dollars and Eastern time, converted).
"""

from __future__ import annotations

import csv
import json
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import requests

from .config import CHART_DATA, REFERENCE, Config

ET = ZoneInfo("America/New_York")
PRICES = CHART_DATA
DAILY = PRICES / "daily"
CA_FILE = PRICES / "corporate_actions.parquet"
STATE_FILE = PRICES / "state.json"
MINUTE = PRICES / "bars_1min"
SCALE = 10_000                 # stored minute-bar price = dollars x 10,000
BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
SYMBOL_BARS_URL = "https://data.alpaca.markets/v2/stocks/{}/bars"
CA_URL = "https://data.alpaca.markets/v1/corporate-actions"
ALPACA_EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "NYSE AMERICAN", "NYSEAMERICAN", "ARCA", "NYSE ARCA",
                    "NYSEARCA", "BATS", "CBOE", "CBOE BZX"}
BATCH = 50                     # symbols per Alpaca request
OVERLAP_DAYS = 10              # incremental downloads re-read this many days
ADJUSTING = {"forward_splits", "reverse_splits", "unit_splits", "cash_dividends", "stock_dividends",
             "spin_offs"}       # actions that change adjusted history
COLUMNS = ["date", "ticker", "open", "high", "low", "close", "volume", "trades", "vwap",
           "close_split", "volume_split", "close_adj", "source", "currency"]


class AlpacaError(Exception):
    def __init__(self, status: int, text: str = ""):
        super().__init__(f"HTTP {status or 'no answer'} {text[:200]}")
        self.status = status


@dataclass
class Symbol:
    ticker: str          # as in the watchlist (DII.B.TO, VSXY, ...)
    exchange: str
    source: str          # "alpaca" or "yahoo"
    currency: str
    role: str            # company / benchmark / retailer
    active: bool = True


def yahoo_symbol(ticker: str) -> str:
    """Watchlist ticker -> Yahoo symbol (DII.B.TO -> DII-B.TO, BRK.B -> BRK-B)."""
    t = str(ticker).strip().upper()
    for suf in (".TO", ".V", ".CN", ".NE"):
        if t.endswith(suf):
            return t[: -len(suf)].replace(".", "-") + suf
    return t.replace(".", "-")


def alpaca_symbol(ticker: str) -> str:
    """BRK-B / BRK.B -> BRK.B (Alpaca writes share classes with a dot)."""
    return str(ticker).strip().upper().replace("-", ".")


def _currency(ticker: str, exchange: str) -> str:
    return "CAD" if ticker.upper().endswith((".TO", ".V")) or exchange.upper() in ("TSX", "TSXV") else "USD"


def symbols(cfg: Config, only: list[str] | None = None) -> list[Symbol]:
    """Every price series to keep: watchlist companies (inactive too), benchmarks, retailers."""
    keys = bool(cfg.alpaca_key and cfg.alpaca_secret)
    out: dict[str, Symbol] = {}

    def add(ticker: str, exchange: str, role: str, active: bool = True) -> None:
        t = ticker.strip().upper()
        if not t or t in out:
            return
        ex = exchange.strip().upper()
        if not ex:   # benchmarks / retailers: US-listed unless they carry a Canadian suffix
            ex = "TSX" if t.endswith(".TO") else "TSXV" if t.endswith(".V") else "NYSE"
        src = "alpaca" if keys and ex in ALPACA_EXCHANGES else "yahoo"
        out[t] = Symbol(t, ex, src, _currency(t, ex), role, active)

    path = REFERENCE / "watchlist.csv"
    if path.exists():
        with path.open(encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                add(r.get("ticker") or "", r.get("exchange") or "", "company",
                    (r.get("active") or "yes").strip().lower() != "no")
    for b in cfg.price_benchmarks:
        add(b, "", "benchmark")
    for t in cfg.retailer_tickers.values():
        add(t, "", "retailer")
    picked = list(out.values())
    if only:
        want = {t.strip().upper() for t in only}
        picked = [s for s in picked if s.ticker in want]
    return picked


# -- Alpaca --------------------------------------------------------------------------------
class Alpaca:
    """Market-data requests with Alpaca's published rate limit (X-RateLimit-* headers)."""

    def __init__(self, key: str, secret: str, session: requests.Session | None = None, sleep=time.sleep,
                 per_minute: int = 180):
        self.s = session or requests.Session()
        self.gap = 60.0 / max(1, per_minute)
        self._last = 0.0
        self.s.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                               "User-Agent": "retail-scrapper prices"})
        self.sleep = sleep
        self.calls = 0

    def get(self, url: str, params: dict) -> dict:
        for attempt in range(5):
            wait = self._last + self.gap - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self.s.get(url, params=params, timeout=60)
            except requests.RequestException as e:
                if attempt == 4:
                    raise AlpacaError(0, repr(e)) from e
                self.sleep(2 ** attempt)
                continue
            self.calls += 1
            remaining = r.headers.get("X-RateLimit-Remaining")
            reset = r.headers.get("X-RateLimit-Reset")
            if r.status_code == 429 or (remaining is not None and remaining.isdigit() and int(remaining) <= 1):
                wait = max(1.0, float(reset) - time.time()) if reset and reset.isdigit() else 60.0
                self.sleep(min(wait, 120.0))
                if r.status_code == 429:
                    continue
            if r.status_code >= 500 and attempt < 4:
                self.sleep(2 ** attempt)
                continue
            if r.status_code != 200:
                raise AlpacaError(r.status_code, r.text)
            return r.json()
        raise AlpacaError(429, "rate limited")

    def bars(self, syms: list[str], start: str, end: str, adjustment: str) -> dict[str, list[dict]]:
        """Daily bars for many symbols: {symbol: [bar, ...]}, following next_page_token."""
        params = {"symbols": ",".join(syms), "timeframe": "1Day", "start": start, "end": end,
                  "adjustment": adjustment, "feed": "sip", "limit": 10000, "sort": "asc"}
        out: dict[str, list[dict]] = {}
        while True:
            data = self.get(BARS_URL, params)
            for sym, items in (data.get("bars") or {}).items():
                out.setdefault(sym, []).extend(items or [])
            token = data.get("next_page_token")
            if not token:
                return out
            params["page_token"] = token

    def minute_bars(self, sym: str, start: str, end: str, asof: str | None = None) -> list[dict]:
        """1-minute bars (raw prices, extended hours) for one symbol, all pages."""
        params = {"timeframe": "1Min", "start": start, "end": end, "limit": 10000, "adjustment": "raw",
                  "feed": "sip", "sort": "asc"}
        if asof:
            params["asof"] = asof
        out: list[dict] = []
        while True:
            data = self.get(SYMBOL_BARS_URL.format(sym), params)
            items = data.get("bars") or []
            if isinstance(items, dict):                 # multi-symbol shape {SYM: [...]}
                items = [x for v in items.values() for x in v or []]
            out += items
            token = data.get("next_page_token")
            if not token:
                return out
            params["page_token"] = token

    def corporate_actions(self, syms: list[str], start: str, end: str) -> list[dict]:
        """Every corporate action as one row (type, symbol, dates, full record as JSON)."""
        params = {"symbols": ",".join(syms), "start": start, "end": end, "limit": 1000}
        rows = []
        while True:
            data = self.get(CA_URL, params)
            for kind, items in (data.get("corporate_actions") or {}).items():
                for it in items or []:
                    rows.append(ca_row(kind, it, "alpaca"))
            token = data.get("next_page_token")
            if not token:
                return rows
            params["page_token"] = token


def ca_row(kind: str, it: dict, source: str) -> dict:
    sym = (it.get("symbol") or it.get("source_symbol") or it.get("acquiree_symbol") or it.get("old_symbol")
           or it.get("new_symbol") or "")
    return {"id": str(it.get("id") or f"{source}:{kind}:{sym}:{it.get('ex_date') or it.get('process_date')}"),
            "ticker": str(sym).upper(), "action_type": kind,
            "ex_date": it.get("ex_date") or it.get("effective_date"), "process_date": it.get("process_date"),
            "record": json.dumps(it, sort_keys=True, default=str), "source": source}


def _et_date(stamp: str) -> str:
    """Alpaca daily bar time (e.g. 2026-11-13T05:00:00Z, midnight Eastern) -> 2026-11-13."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(ET).date().isoformat()


def alpaca_frame(ticker: str, raw: list[dict], split: list[dict], adj: list[dict]) -> pd.DataFrame:
    """One ticker's three downloads (raw, split, all) -> one frame in the stored columns."""
    if not raw:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.DataFrame({
        "date": [_et_date(b["t"]) for b in raw],
        "open": [b.get("o") for b in raw], "high": [b.get("h") for b in raw],
        "low": [b.get("l") for b in raw], "close": [b.get("c") for b in raw],
        "volume": [b.get("v") for b in raw], "trades": [b.get("n") for b in raw],
        "vwap": [b.get("vw") for b in raw]})
    sp = {_et_date(b["t"]): (b.get("c"), b.get("v")) for b in split}
    al = {_et_date(b["t"]): b.get("c") for b in adj}
    df["close_split"] = [sp.get(d, (c, None))[0] for d, c in zip(df["date"], df["close"], strict=True)]
    df["volume_split"] = [sp.get(d, (None, v))[1] for d, v in zip(df["date"], df["volume"], strict=True)]
    df["close_adj"] = [al.get(d, cs) for d, cs in zip(df["date"], df["close_split"], strict=True)]
    df["ticker"], df["source"], df["currency"] = ticker, "alpaca", "USD"
    return df[COLUMNS].drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)


# -- Yahoo ---------------------------------------------------------------------------------
def yahoo_frame(ticker: str, hist: pd.DataFrame, currency: str) -> tuple[pd.DataFrame, list[dict]]:
    """A yfinance history (auto_adjust=False, actions=True) -> stored columns + action rows.

    Yahoo's Open/High/Low/Close/Volume are split-adjusted and Adj Close also includes
    dividends. Raw prices are rebuilt by undoing the splits that happened after each day."""
    if hist is None or hist.empty:
        return pd.DataFrame(columns=COLUMNS), []
    h = hist.copy()
    h.index = pd.to_datetime(h.index)
    if getattr(h.index, "tz", None) is not None:
        h.index = h.index.tz_localize(None)
    h = h.sort_index()
    splits = h["Stock Splits"] if "Stock Splits" in h else pd.Series(0.0, index=h.index)
    ratio = splits.where(splits > 0, 1.0).astype(float)
    # factor on day d = product of split ratios with ex-date after d
    later = ratio[::-1].cumprod()[::-1].shift(-1).fillna(1.0)
    df = pd.DataFrame({
        "date": h.index.strftime("%Y-%m-%d"),
        "open": (h["Open"] * later).values, "high": (h["High"] * later).values,
        "low": (h["Low"] * later).values, "close": (h["Close"] * later).values,
        "volume": (h["Volume"] / later).round().values, "trades": None, "vwap": None,
        "close_split": h["Close"].values, "volume_split": h["Volume"].values,
        "close_adj": (h["Adj Close"] if "Adj Close" in h else h["Close"]).values})
    df["ticker"], df["source"], df["currency"] = ticker, "yahoo", currency
    df = df.dropna(subset=["close"])
    actions = []
    for d, r in splits[splits > 0].items():
        actions.append(ca_row("forward_splits" if r >= 1 else "reverse_splits",
                              {"symbol": ticker, "ex_date": d.strftime("%Y-%m-%d"), "ratio": float(r)}, "yahoo"))
    if "Dividends" in h:
        for d, v in h["Dividends"][h["Dividends"] > 0].items():
            actions.append(ca_row("cash_dividends", {"symbol": ticker, "ex_date": d.strftime("%Y-%m-%d"),
                                                     "rate": float(v), "currency": currency}, "yahoo"))
    return df[COLUMNS].reset_index(drop=True), actions


YAHOO_PAUSE = 0.4         # seconds between Yahoo requests
YAHOO_RETRY_WAIT = 30.0   # before the second try of the tickers that failed


def yahoo_history(symbols_: list[Symbol], start: str, sleep=time.sleep, ticker_cls=None) -> dict[str, pd.DataFrame]:
    """Each symbol's history from Yahoo, one request at a time. Yahoo answers bursts of
    requests with "Too Many Requests" (yfinance then raises or returns nothing), so the
    tickers that fail are asked again once, after a pause."""
    if ticker_cls is None:
        try:
            import yfinance as yf
        except ImportError:
            raise SystemExit("Yahoo prices need yfinance. Run setup.bat again "
                             "(or: .venv\\Scripts\\pip install yfinance).") from None
        ticker_cls = yf.Ticker

    def one(s: Symbol) -> pd.DataFrame:
        try:
            h = ticker_cls(yahoo_symbol(s.ticker)).history(start=start, auto_adjust=False, actions=True)
            return h if h is not None else pd.DataFrame()
        except Exception:  # noqa: BLE001 - one bad symbol must not stop the rest
            return pd.DataFrame()

    out = {}
    for i, s in enumerate(symbols_):
        if i:
            sleep(YAHOO_PAUSE)
        out[s.ticker] = one(s)
    # Delisted companies fail every day; only active ones are worth a second try.
    failed = [s for s in symbols_ if out[s.ticker].empty and s.active]
    if failed:
        sleep(YAHOO_RETRY_WAIT)
        for s in failed:
            sleep(YAHOO_PAUSE)
            out[s.ticker] = one(s)
    return out


# -- storage -------------------------------------------------------------------------------
def path_for(ticker: str) -> Path:
    return DAILY / f"{ticker.upper().replace('/', '_')}.parquet"


def read_ticker(ticker: str) -> pd.DataFrame:
    p = path_for(ticker)
    return pd.read_parquet(p) if p.exists() else pd.DataFrame(columns=COLUMNS)


def write_ticker(ticker: str, df: pd.DataFrame) -> None:
    DAILY.mkdir(parents=True, exist_ok=True)
    p = path_for(ticker)
    tmp = p.with_name(p.name + ".tmp")
    df[COLUMNS].to_parquet(tmp, index=False, compression="zstd")
    tmp.replace(p)


def merge_actions(rows: list[dict]) -> int:
    """Add corporate actions to the store (one row per action id). Returns rows added."""
    if not rows:
        return 0
    PRICES.mkdir(parents=True, exist_ok=True)
    new = pd.DataFrame(rows)
    old = pd.read_parquet(CA_FILE) if CA_FILE.exists() else pd.DataFrame(columns=new.columns)
    both = pd.concat([old, new], ignore_index=True).drop_duplicates("id", keep="last")
    tmp = CA_FILE.with_name(CA_FILE.name + ".tmp")
    both.to_parquet(tmp, index=False, compression="zstd")
    tmp.replace(CA_FILE)
    return len(both) - len(old)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    except ValueError:
        return {}


def save_state(state: dict) -> None:
    PRICES.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True))


# -- 1-minute bars -------------------------------------------------------------------------
def to_ns(stamps: list[str]) -> np.ndarray:
    """RFC 3339 timestamps -> int64 nanoseconds UTC."""
    if not stamps:
        return np.array([], dtype="int64")
    return (pd.to_datetime(pd.Series(stamps), utc=True, format="ISO8601")
            .astype("datetime64[ns, UTC]").astype("int64").to_numpy())


def px(values: list) -> np.ndarray:
    return np.rint(np.array([v or 0 for v in values], dtype="float64") * SCALE).astype("int64")


def bars_table(ticker: str, items: list[dict]) -> pa.Table:
    return pa.table({
        "ticker": pa.array([ticker] * len(items), type=pa.string()).dictionary_encode(),
        "t": to_ns([b["t"] for b in items]),
        "o": px([b.get("o") for b in items]), "h": px([b.get("h") for b in items]),
        "l": px([b.get("l") for b in items]), "c": px([b.get("c") for b in items]),
        "v": np.array([b.get("v") or 0 for b in items], dtype="int64"),
        "n": np.array([b.get("n") or 0 for b in items], dtype="int32"),
        "vw": px([b.get("vw") for b in items])})


def write_table(table: pa.Table, path: Path, level: int) -> int:
    """Crash-safe Parquet write (temp file, then rename). Returns the file size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=level)
    tmp.replace(path)
    return path.stat().st_size


def rfc3339(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def month_window(y: int, m: int, first: date) -> tuple[datetime, datetime]:
    """A calendar month in UTC, from 00:00 Eastern on the 1st (or `first`) to the next 1st."""
    a = max(date(y, m, 1), first)
    b = date(y + (m == 12), m % 12 + 1, 1)
    return (datetime(a.year, a.month, a.day, tzinfo=ET).astimezone(timezone.utc),
            datetime(b.year, b.month, b.day, tzinfo=ET).astimezone(timezone.utc))


def folder_bytes(folder: Path) -> int:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file()) if folder.exists() else 0


class MinuteBars:
    """Top-up, then month-by-month backfill, time-boxed and under the disk cap."""

    def __init__(self, cfg: Config, client: Alpaca, state: dict, now: datetime, deadline: float, log=print):
        self.cfg, self.client, self.log, self.now = cfg, client, log, now
        self.state, self.deadline = state, deadline
        self.state.setdefault("bars", {})
        self.used = folder_bytes(PRICES)
        self.cap = cfg.price_max_disk_gb * 1e9
        self.stamp = now.strftime("%Y%m%dT%H%M%S")
        self.chunks = self.rows = 0
        self.stopped = ""

    def latest_allowed(self) -> datetime:
        return self.now - timedelta(minutes=16)          # free keys: SIP history ends 15 min ago

    def _can_go(self) -> bool:
        if time.monotonic() > self.deadline:
            self.stopped = self.stopped or "time box reached"
            return False
        typical = self.state.get("minute_bytes", 0) / max(1, self.state.get("minute_chunks", 0)) or 2e6
        if self.used + typical > self.cap:
            self.state["cap_message"] = (
                f"PRICE DATA CAP REACHED: {self.used / 1e9:,.1f} GB used of prices.max_disk_gb = "
                f"{self.cap / 1e9:,.0f} GB. 1-minute bar downloads are paused; raise the cap in config.yaml.")
            self.stopped = "disk cap"
            return False
        self.state["cap_message"] = ""
        return True

    def fetch(self, ticker: str, start: datetime, end: datetime, label: str) -> int:
        """One window into one per-run file. Rows written, or -1 on an error."""
        end = min(end, self.latest_allowed())
        if end <= start:
            return 0
        sym = alpaca_symbol(ticker)
        try:
            try:
                items = self.client.minute_bars(sym, rfc3339(start), rfc3339(end))
            except AlpacaError as e:
                if e.status not in (400, 404, 422):
                    raise
                # renamed or delisted symbol: ask under the name it had then
                items = self.client.minute_bars(sym, rfc3339(start), rfc3339(end), asof=end.date().isoformat())
        except AlpacaError as e:
            self.state.setdefault("minute_failures", {})[f"{ticker}|{label}"] = f"{self.now:%Y-%m-%d} {e}"
            self.log(f"  {ticker} 1-minute bars {label}: {e}")
            return -1
        if items:
            size = write_table(bars_table(ticker, items), MINUTE / "_runs" / ticker / f"{label}_{self.stamp}.parquet",
                               self.cfg.price_zstd_level_bars)
            self.used += size
            self.state["minute_bytes"] = self.state.get("minute_bytes", 0) + size
            self.state["minute_rows"] = self.state.get("minute_rows", 0) + len(items)
        self.state["minute_chunks"] = self.state.get("minute_chunks", 0) + 1
        self.chunks += 1
        self.rows += len(items)
        return len(items)

    def run(self, tickers: list[str]) -> None:
        now_et = self.now.astimezone(ET)
        first = date.fromisoformat(self.cfg.price_bars_start)
        this_month = f"{now_et.year}{now_et.month:02d}"
        # 1. Top-up: from where each ticker stopped up to now.
        for t in tickers:
            if not self._can_go():
                return
            rec = self.state["bars"].setdefault(t, {"months": [], "hi": ""})
            start = (datetime.fromisoformat(rec["hi"]) if rec["hi"]
                     else month_window(now_et.year, now_et.month, first)[0])
            end = self.latest_allowed()
            if (end - start).total_seconds() < 3600:
                continue
            if self.fetch(t, start, end, this_month) >= 0:
                rec["hi"] = end.isoformat()
                # Top-ups run back to back from here, so every month between `lo` and `hi` is
                # complete: when a new month starts, last month needn't be downloaded again.
                rec.setdefault("lo", start.isoformat())
        save_state(self.state)
        # 2. Backfill: month by month backwards; every ticker gets a month before the next older one.
        y, m = now_et.year, now_et.month
        while True:
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
            if date(y, m, 1) < first.replace(day=1):
                return
            label = f"{y}{m:02d}"
            a, b = month_window(y, m, first)
            for t in tickers:
                rec = self.state["bars"].setdefault(t, {"months": [], "hi": ""})
                if label in rec["months"]:
                    continue
                if rec.get("lo") and rec.get("hi") and datetime.fromisoformat(rec["lo"]) <= a \
                        and b <= datetime.fromisoformat(rec["hi"]):
                    rec["months"].append(label)          # already downloaded by the daily top-ups
                    continue
                if not self._can_go():
                    return
                if self.fetch(t, a, b, label) >= 0:
                    rec["months"].append(label)
                    self.state.get("minute_failures", {}).pop(f"{t}|{label}", None)
            save_state(self.state)

    def months_wanted(self) -> int:
        first = date.fromisoformat(self.cfg.price_bars_start)
        now_et = self.now.astimezone(ET)
        return (now_et.year - first.year) * 12 + now_et.month - first.month   # months before this one


def compact_minute(level: int = 9, log=print) -> int:
    """Merge bars_1min/_runs into bars_1min/<TICKER>/<YEAR>.parquet. Returns files merged."""
    runs = MINUTE / "_runs"
    merged = 0
    if not runs.exists():
        return 0
    for tdir in sorted(p for p in runs.iterdir() if p.is_dir()):
        files = sorted(tdir.glob("*.parquet"), key=lambda f: f.stem.rsplit("_", 1)[-1])   # oldest run first
        if not files:
            continue
        new = pd.concat([pq.read_table(f).to_pandas() for f in files], ignore_index=True)
        new["ticker"] = new["ticker"].astype(str)
        new["_year"] = pd.to_datetime(new["t"], unit="ns", utc=True).dt.tz_convert(ET).dt.year
        for year, part in new.groupby("_year"):
            out = MINUTE / tdir.name / f"{year}.parquet"
            old = pq.read_table(out).to_pandas() if out.exists() else part.iloc[:0]
            if len(old):
                old["ticker"] = old["ticker"].astype(str)
            both = (pd.concat([old, part.drop(columns="_year")], ignore_index=True)
                    .drop_duplicates("t", keep="last").sort_values("t"))
            both = both.drop(columns=[c for c in ("_year",) if c in both])
            table = pa.Table.from_pandas(both.reset_index(drop=True), preserve_index=False)
            table = table.set_column(0, "ticker", pc.dictionary_encode(table.column("ticker")))
            write_table(table, out, level)
        for f in files:
            f.unlink()
        merged += len(files)
        try:
            tdir.rmdir()
        except OSError:
            pass
    return merged


def minute(ticker: str, start: str | None = None, end: str | None = None) -> pd.DataFrame:
    """A ticker's 1-minute bars in dollars, with Eastern time: ts_et, o h l c vw, v, n."""
    files = sorted((MINUTE / ticker.upper()).glob("*.parquet"))
    # One file per year: only open the years asked for (a ticker holds ~8 years, ~2M rows).
    files = [f for f in files if not f.stem.isdigit()
             or ((not start or int(f.stem) >= int(start[:4])) and (not end or int(f.stem) <= int(end[:4])))]
    if not files:
        return pd.DataFrame(columns=["ts_et", "o", "h", "l", "c", "v", "n", "vw"])
    df = pd.concat([pq.read_table(f).to_pandas() for f in files], ignore_index=True)
    # Filter on the stored integer time first (cheap), then convert what is left.
    if start:
        df = df[df["t"] >= pd.Timestamp(start, tz=ET).value]
    if end:
        df = df[df["t"] < (pd.Timestamp(end, tz=ET) + pd.Timedelta(days=1)).value]
    df = df.copy()
    df["ts_et"] = pd.to_datetime(df["t"], unit="ns", utc=True).dt.tz_convert(ET)
    for c in ("o", "h", "l", "c", "vw"):
        df[c] = df[c] / SCALE
    return df[["ts_et", "o", "h", "l", "c", "v", "n", "vw"]].reset_index(drop=True)


# -- update --------------------------------------------------------------------------------
def _needs_full(ticker: str, state: dict, actions: pd.DataFrame, today: date, cfg: Config, force: bool) -> bool:
    rec = state.get("tickers", {}).get(ticker, {})
    last_full = rec.get("full")
    if force or not last_full or not path_for(ticker).exists():
        return True
    if (today - date.fromisoformat(last_full)).days >= cfg.price_full_refresh_days:
        return True
    if not actions.empty:
        # Alpaca names share classes with a dot (BRK.B); the watchlist may write BRK-B.
        spelled = actions["ticker"].astype(str).str.upper().str.replace("-", ".", regex=False)
        mine = actions[(spelled == alpaca_symbol(ticker)) & actions["action_type"].isin(ADJUSTING)]
        if ((mine["ex_date"].fillna("") > last_full) & (mine["ex_date"].fillna("9") <= today.isoformat())).any():
            return True
    return False


class Busy(Exception):
    """Another price update is running (e.g. the overnight task while the daily task starts)."""


class _Lock:
    """chart-data/.lock while an update runs; a lock older than 8 hours is left by a crash."""

    def __init__(self):
        self.path = PRICES / ".lock"

    def __enter__(self):
        PRICES.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > 8 * 3600:
            self.path.unlink(missing_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise Busy("another price update is running; this one is skipped") from None
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def update(cfg: Config, *args, **kw) -> dict:
    """Bring the price store up to date (one update at a time). See _update."""
    with _Lock():
        return _update(cfg, *args, **kw)


def _update(cfg: Config, tickers: list[str] | None = None, full: bool = False, log=print,
           alpaca: Alpaca | None = None, now: datetime | None = None, yahoo=yahoo_history,
           minutes: float | None = None, minute_bars: bool | None = None) -> dict:
    """Bring the price store up to date. Returns counts for the summary line.

    `minutes` time-boxes the 1-minute bars (default prices.max_minutes); daily bars always finish."""
    now = now or datetime.now(timezone.utc)
    deadline = time.monotonic() + 60 * (cfg.price_max_minutes if minutes is None else minutes)
    today = now.astimezone(ET).date()
    end = (now - timedelta(minutes=16)).strftime("%Y-%m-%dT%H:%M:%SZ")   # free keys: >15 min old
    state = load_state()
    state.setdefault("tickers", {})
    state.setdefault("failures", {})
    syms = symbols(cfg, tickers)
    al = [s for s in syms if s.source == "alpaca"]
    ya = [s for s in syms if s.source == "yahoo"]
    counts = {"tickers": 0, "rows": 0, "full": 0, "actions": 0, "failed": 0,
              "minute_chunks": 0, "minute_rows": 0, "minute_note": ""}
    if not cfg.alpaca_key:
        log("  No Alpaca keys in .env: all prices from Yahoo Finance.")

    client = alpaca or (Alpaca(cfg.alpaca_key, cfg.alpaca_secret, per_minute=cfg.price_requests_per_minute)
                        if al else None)
    if al and client:
        # 1. Corporate actions first: a new split or dividend means a full download.
        ca_from = state.get("actions_until") or cfg.price_start
        ca_from = (date.fromisoformat(ca_from) - timedelta(days=30)).isoformat()
        rows = []
        for i in range(0, len(al), BATCH):
            chunk = [alpaca_symbol(s.ticker) for s in al[i:i + BATCH]]
            try:
                rows += client.corporate_actions(chunk, ca_from, today.isoformat())
            except AlpacaError as e:
                log(f"  corporate actions for {chunk[0]}...: {e}")
        counts["actions"] += merge_actions(rows)
        state["actions_until"] = today.isoformat()
        actions = pd.read_parquet(CA_FILE) if CA_FILE.exists() else pd.DataFrame(columns=["ticker", "action_type", "ex_date"])

        # 2. Bars: full downloads and short top-ups, in separate batches.
        full_list = [s for s in al if _needs_full(s.ticker, state, actions, today, cfg, full)]
        top_list = [s for s in al if s not in full_list]
        groups = [(full_list, cfg.price_start, True)]
        # Top-ups grouped by start date, so one delisted ticker doesn't drag the rest back years.
        by_start: dict[str, list[Symbol]] = {}
        for s in top_list:
            last = state["tickers"].get(s.ticker, {}).get("last") or read_ticker(s.ticker)["date"].max()
            last = last if isinstance(last, str) and last else cfg.price_start
            start = (date.fromisoformat(last) - timedelta(days=OVERLAP_DAYS)).isoformat()
            by_start.setdefault(start, []).append(s)
        groups += [(g, start, False) for start, g in sorted(by_start.items())]
        for group, start, is_full in groups:
            for i in range(0, len(group), BATCH):
                chunk = group[i:i + BATCH]
                names = {alpaca_symbol(s.ticker): s for s in chunk}
                try:
                    raw = client.bars(list(names), start, end, "raw")
                    split = client.bars(list(names), start, end, "split")
                    adj = client.bars(list(names), start, end, "all")
                except AlpacaError as e:
                    log(f"  bars for {', '.join(list(names)[:3])}...: {e}")
                    for s in chunk:
                        state["failures"][s.ticker] = f"{now:%Y-%m-%d} alpaca {e}"
                    counts["failed"] += len(chunk)
                    continue
                for sym, s in names.items():
                    new = alpaca_frame(s.ticker, raw.get(sym, []), split.get(sym, []), adj.get(sym, []))
                    if new.empty:
                        if is_full:
                            ya.append(Symbol(s.ticker, s.exchange, "yahoo", s.currency, s.role, s.active))
                        continue
                    if not is_full:
                        old = read_ticker(s.ticker)
                        new = pd.concat([old[old["date"] < new["date"].min()], new], ignore_index=True)
                    write_ticker(s.ticker, new)
                    rec = state["tickers"].setdefault(s.ticker, {})
                    rec.update(source="alpaca", last=new["date"].max(), rows=len(new))
                    if is_full:
                        rec["full"] = today.isoformat()
                        counts["full"] += 1
                    state["failures"].pop(s.ticker, None)
                    counts["tickers"] += 1
                    counts["rows"] += len(new)
                save_state(state)

    # 3. Yahoo: whole history every run (a few dozen tickers; Yahoo re-adjusts history itself).
    if ya:
        hist = yahoo(ya, cfg.price_start)
        actions_rows = []
        for s in ya:
            df, acts = yahoo_frame(s.ticker, hist.get(s.ticker), s.currency)
            if df.empty:
                state["failures"][s.ticker] = f"{now:%Y-%m-%d} yahoo: no data for {yahoo_symbol(s.ticker)}"
                counts["failed"] += 1
                continue
            write_ticker(s.ticker, df)
            state["tickers"][s.ticker] = {"source": "yahoo", "last": df["date"].max(), "rows": len(df),
                                          "full": today.isoformat()}
            state["failures"].pop(s.ticker, None)
            actions_rows += acts
            counts["tickers"] += 1
            counts["rows"] += len(df)
            counts["full"] += 1
        counts["actions"] += merge_actions(actions_rows)
    # 4. 1-minute bars (Alpaca tickers only), time-boxed, then merged into yearly files.
    want_minute = cfg.price_minute_bars if minute_bars is None else minute_bars
    if want_minute and al and client:
        mb = MinuteBars(cfg, client, state, now, deadline, log)
        try:
            mb.run([s.ticker for s in al])
        finally:
            save_state(state)
            compact_minute(cfg.price_zstd_level_bars, log)
        counts["minute_chunks"], counts["minute_rows"] = mb.chunks, mb.rows
        done = sum(len(r.get("months", [])) for r in state["bars"].values())
        total = mb.months_wanted() * len(al)
        counts["minute_note"] = (f"1-minute bars: {mb.chunks} downloads, {mb.rows:,} rows; "
                                 f"history {done:,}/{total:,} ticker-months"
                                 + (f" (stopped: {mb.stopped}, continues next run)" if mb.stopped else ""))
        state["minute_summary"] = {"months_done": done, "months_wanted": total, "updated": now.isoformat(),
                                   "disk_gb": round(folder_bytes(PRICES) / 1e9, 3)}
    save_state(state)
    if state["failures"]:
        log(f"  no prices for {len(state['failures'])}: {', '.join(sorted(state['failures'])[:15])}"
            + (" ..." if len(state["failures"]) > 15 else ""))
    return counts


# -- reading -------------------------------------------------------------------------------
def daily(tickers: list[str] | None = None, start: str | None = None) -> pd.DataFrame:
    """Stored daily prices (all columns), optionally for some tickers and from a date."""
    files = [path_for(t) for t in tickers] if tickers else sorted(DAILY.glob("*.parquet"))
    frames = [pd.read_parquet(f) for f in files if f.exists()]
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.concat(frames, ignore_index=True)
    return df[df["date"] >= start] if start else df


def adjusted_closes(tickers: list[str], start: str) -> pd.DataFrame:
    """date, ticker, close (total-return adjusted) for the backtests in market.py."""
    df = daily([t.upper() for t in tickers], start)
    out = df[["date", "ticker", "close_adj"]].rename(columns={"close_adj": "close"}).dropna()
    # The store is keyed by the watchlist spelling; hand back the caller's spelling.
    spelled = {t.upper(): t for t in tickers}
    out["ticker"] = out["ticker"].map(lambda t: spelled.get(t, t))
    return out


def check(cfg: Config, log=print) -> bool:
    """`run.bat prices --check`: are the keys accepted and does one request work?"""
    if not (cfg.alpaca_key and cfg.alpaca_secret):
        log("No ALPACA_API_KEY / ALPACA_SECRET_KEY in .env: prices will come from Yahoo Finance.")
        return False
    try:
        bars = Alpaca(cfg.alpaca_key, cfg.alpaca_secret).bars(["SPY"], (date.today() - timedelta(days=10)).isoformat(),
                                                               (datetime.now(timezone.utc) - timedelta(minutes=16))
                                                               .strftime("%Y-%m-%dT%H:%M:%SZ"), "raw")
    except AlpacaError as e:
        log(f"Alpaca refused the request: {e}")
        return False
    n = len(bars.get("SPY", []))
    log(f"Alpaca keys work: {n} daily SPY bars for the last 10 days.")
    return n > 0


def coverage_text(cfg: Config) -> str:
    """Markdown for the report: what the price store holds and what is missing."""
    state = load_state()
    if not state.get("tickers") and not state.get("minute_summary"):
        return ""
    recs = state.get("tickers") or {}
    by_src: dict[str, int] = {}
    for r in recs.values():
        by_src[r.get("source", "?")] = by_src.get(r.get("source", "?"), 0) + 1
    lines = ["", "", "## Stock price data", ""]
    if recs:
        lines.append(f"- Daily prices: {len(recs)} tickers ("
                     + ", ".join(f"{n} from {k}" for k, n in sorted(by_src.items())) + f"), from {cfg.price_start}, "
                     f"latest {max((r.get('last') or '') for r in recs.values())}.")
    fails = state.get("failures") or {}
    if fails:
        lines.append(f"- No daily prices for {len(fails)}: {', '.join(sorted(fails))}. "
                     "Gaps like these bias a backtest towards survivors; check the tickers in the watchlist.")
    ms = state.get("minute_summary")
    if ms:
        pct = ms["months_done"] / ms["months_wanted"] if ms["months_wanted"] else 1
        rows, size = state.get("minute_rows", 0), state.get("minute_bytes", 0)
        lines.append(f"- 1-minute bars (US listings, from {cfg.price_bars_start}): {ms['months_done']:,} of "
                     f"{ms['months_wanted']:,} ticker-months downloaded ({pct:.0%})"
                     + (f", about {size / rows:.1f} bytes per bar on disk" if rows else "") + ".")
        mf = state.get("minute_failures") or {}
        if mf:
            lines.append(f"- 1-minute bar downloads that failed and will be retried: {len(mf)} "
                         f"(e.g. {', '.join(sorted(mf)[:8])}).")
        lines.append(f"- Disk: {ms['disk_gb']:,.2f} GB under chart-data of the {cfg.price_max_disk_gb:,.0f} GB cap.")
    if state.get("cap_message"):
        lines.insert(4, f"**{state['cap_message']}**\n")
    return "\n".join(lines) + "\n"
