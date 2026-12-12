"""Prices collector (`run.bat prices`): Alpaca market data. This tool never places orders
and never talks to Alpaca's trading API; it only reads data.alpaca.markets.

Which tickers: every U.S.-listed ticker with at least one stored award from the Department
of War list, or from USAspending with an amount of `prices.usaspending_min_amount` or more,
plus the benchmarks. TSX/TSXV-only companies get no prices (a later IBKR collector).

What is collected, in this order, so the most useful data lands first:
1. Downloads requested through the MCP server (`--jobs-only` does only these).
2. Daily bars (raw and split-adjusted) and corporate actions: small.
3. 1-minute bars with extended hours, raw prices, newest months first for every ticker.
4. Tick quotes (every bid/ask change, 04:00 to 20:00 Eastern) for war.gov events, newest
   first: the event day, the next trading day, and the ticker's comparison days.
5. The same for USAspending events, largest amount first.
6. Tick trades (every trade print) for the event day and the next trading day
   (`prices.collect_trades`, on by default; `prices.trades_roles` chooses the days).

Comparison days: per ticker and year, `control_days_per_event` normal trading days (each
with its next trading day) at least `control_min_distance_days` trading days away from all
of the ticker's events, picked with a fixed seed so reruns pick the same days. All events of
that ticker and year share them; a day is never downloaded twice.

Disk cap: everything under <data_dir>/prices counts against `prices.max_disk_gb`. When the
next quote day would cross it, quotes stop (bars continue, they are tiny), and the reason is
saved for the reports.

Compact storage (see exports/README.md for an example query):
- prices: int64 in units of 1/10,000 dollar (exact for sub-penny quotes)
- timestamps `t`: int64 nanoseconds since 1970 UTC
- quote sizes int32; exchange codes, conditions, tape and ticker dictionary-encoded
- Parquet with zstd; one file per ticker and month (bars) or day (quotes) under `_runs`,
  merged by `run.bat compact` into <TICKER>/<YYYY>.parquet.
Quote columns: t, bp, bsz, ap, asz, bx, ax, conditions, tape (bsz/asz are Alpaca's bs/as;
`as` is a reserved word in SQL).

Alpaca notes (free paper-account keys): feed=sip works for history when the window ends
more than 15 minutes ago; the rate limit is read from the response headers by the fetcher.
The corporate-actions address and the `asof` handling follow Alpaca's documentation but
have not been run against the live API yet (run.bat diagnose alpaca checks them).
"""

from __future__ import annotations

import json
import os
import random
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from . import storage
from .config import Config
from .fetch import Fetcher, HostBlocked
from .state import Deadline, load_state, save_state

ET = ZoneInfo("America/New_York")
BASE = "https://data.alpaca.markets/v2/stocks/"
CORPORATE_ACTIONS = ("https://data.alpaca.markets/v1/corporate-actions",
                     "https://data.alpaca.markets/v1beta1/corporate-actions")
SCALE = 10_000                       # stored price = dollars x 10,000
US_EXCHANGES = ("NYSE", "Nasdaq", "NYSE American", "CBOE")
NOT_ON_ALPACA = ("TSX", "TSXV")      # Canadian-only listings: no prices from this collector
DEFAULT_QUOTE_DAY_BYTES = 20e6       # used for the disk-cap check before any day is measured


class AlpacaError(Exception):
    def __init__(self, status: int, text: str = ""):
        super().__init__(f"HTTP {status or 'no answer'} {text[:200]}")
        self.status = status


# Encoding ---------------------------------------------------------------------------------
def alpaca_symbol(ticker: str) -> str:
    """MOG-A (SEC style) -> MOG.A (Alpaca style)."""
    return ticker.replace("-", ".")


def to_ns(stamps: list[str]) -> np.ndarray:
    """RFC 3339 timestamps (nanosecond precision) -> int64 nanoseconds UTC."""
    if not stamps:
        return np.array([], dtype="int64")
    return pd.to_datetime(pd.Series(stamps), utc=True, format="ISO8601").astype("datetime64[ns, UTC]").astype("int64").to_numpy()


def px(values: list) -> np.ndarray:
    return np.rint(np.array([v or 0 for v in values], dtype="float64") * SCALE).astype("int64")


def _dict(values: list) -> pa.Array:
    return pa.array(values, type=pa.string()).dictionary_encode()


def bars_table(ticker: str, items: list[dict]) -> pa.Table:
    return pa.table({
        "ticker": _dict([ticker] * len(items)), "t": to_ns([b["t"] for b in items]),
        "o": px([b.get("o") for b in items]), "h": px([b.get("h") for b in items]),
        "l": px([b.get("l") for b in items]), "c": px([b.get("c") for b in items]),
        "v": np.array([b.get("v") or 0 for b in items], dtype="int64"),
        "n": np.array([b.get("n") or 0 for b in items], dtype="int32"),
        "vw": px([b.get("vw") for b in items]),
    })


def quotes_table(ticker: str, items: list[dict]) -> pa.Table:
    return pa.table({
        "ticker": _dict([ticker] * len(items)), "t": to_ns([q["t"] for q in items]),
        "bp": px([q.get("bp") for q in items]),
        "bsz": np.array([q.get("bs") or 0 for q in items], dtype="int32"),
        "ap": px([q.get("ap") for q in items]),
        "asz": np.array([q.get("as") or 0 for q in items], dtype="int32"),
        "bx": _dict([q.get("bx") or "" for q in items]), "ax": _dict([q.get("ax") or "" for q in items]),
        "conditions": _dict(["".join(q.get("c") or []) for q in items]),
        "tape": _dict([q.get("z") or "" for q in items]),
    })


def trades_table(ticker: str, items: list[dict]) -> pa.Table:
    return pa.table({
        "ticker": _dict([ticker] * len(items)), "t": to_ns([x["t"] for x in items]),
        "p": px([x.get("p") for x in items]),
        "s": np.array([min(int(x.get("s") or 0), 2**31 - 1) for x in items], dtype="int32"),
        "x": _dict([x.get("x") or "" for x in items]),
        "conditions": _dict(["".join(x.get("c") or []) for x in items]),
        "tape": _dict([x.get("z") or "" for x in items]),
    })


def write_table(table: pa.Table, path: Path, level: int) -> int:
    """Crash-safe Parquet write (temp file, then rename). Returns the file size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=level)
    os.replace(tmp, path)
    return path.stat().st_size


def et_window(day: str, start: str = "04:00", end: str = "20:00") -> tuple[datetime, datetime]:
    """The extended trading day in UTC (17:00 ET is 21:00 UTC in summer, 22:00 in winter)."""
    d = date.fromisoformat(day)
    def at(hhmm):
        h, m = hhmm.split(":")
        return datetime(d.year, d.month, d.day, int(h), int(m), tzinfo=ET).astimezone(timezone.utc)
    return at(start), at(end)


def rfc3339(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Comparison days -------------------------------------------------------------------------
def pick_controls(ticker: str, year: int, calendar: list[str], event_days: set[str], n: int,
                  min_distance: int, seed: int, last_day: str) -> list[str]:
    """`n` normal trading days of `year` for a ticker: at least `min_distance` trading days
    from every event day (and so is the following day). Deterministic for a given seed."""
    index = {d: i for i, d in enumerate(calendar)}
    events = sorted(index[d] for d in event_days if d in index)
    def far(i: int) -> bool:
        return all(abs(i - e) >= min_distance and abs(i + 1 - e) >= min_distance for e in events)
    ok = [d for d in calendar if d[:4] == str(year) and d < last_day and index[d] + 1 < len(calendar) and far(index[d])]
    rng = random.Random(seed ^ zlib.crc32(f"{ticker}|{year}".encode()))
    return sorted(rng.sample(ok, min(n, len(ok))))


class PriceCollector:
    def __init__(self, cfg: Config, fetcher: Fetcher, run_ts: str, log=print, now=None):
        self.cfg, self.f, self.run_ts, self.log = cfg, fetcher, run_ts, log
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.headers = {"APCA-API-KEY-ID": cfg.secret("ALPACA_API_KEY"),
                        "APCA-API-SECRET-KEY": cfg.secret("ALPACA_SECRET_KEY")}
        self.state = load_state(cfg, "prices")
        for key, default in (("bars", {}), ("daily", {}), ("quote_days", {}), ("trade_days", {}), ("failures", {}),
                             ("quote_rows", 0), ("quote_bytes", 0), ("cap_message", "")):
            self.state.setdefault(key, default)
        self.controls = load_state(cfg, "price_controls")
        self.used = storage.disk_usage(cfg.prices)
        self.cap = float(cfg.get("prices.max_disk_gb", 200)) * 1e9
        self.event_rows: list[dict] = []          # price_event_days rows written this run
        self.counts = {"bar_chunks": 0, "quote_days": 0, "trade_days": 0, "daily": 0, "jobs": 0}
        self._calendar: list[str] | None = None

    # Alpaca -------------------------------------------------------------------------------
    def pages(self, url: str, params: dict, key: str):
        """Yields one list of items per page, following next_page_token."""
        params = dict(params)
        while True:
            resp = self.f.get(url, "alpaca", params=params, headers=self.headers)
            if not resp.ok:
                raise AlpacaError(resp.status, resp.text)
            data = resp.json()
            items = data.get(key) or []
            if isinstance(items, dict):                       # multi-symbol shape: {SYM: [...]}
                items = [x for v in items.values() for x in v]
            yield items
            token = data.get("next_page_token")
            if not token:
                return
            params["page_token"] = token

    def _fail(self, ticker: str, what: str, err: Exception) -> None:
        self.state["failures"][f"{ticker}|{what}"] = f"{storage.now_utc()} {err}"
        self.log(f"  {ticker} {what}: {err}")

    def latest_allowed(self) -> datetime:
        """Free keys serve SIP history only when the window ends more than 15 minutes ago."""
        return self.now() - timedelta(minutes=16)

    # Tickers and events -------------------------------------------------------------------
    def events(self) -> list[dict]:
        """One row per (ticker, day): war.gov events newest first, then USAspending largest first."""
        con = storage.connect(self.cfg)
        out, seen = [], set()
        # Every matched ticker except Canadian-only listings. Not "exchange is a U.S. one":
        # delisted companies and matches stored before the company lists were downloaded have
        # an empty exchange and must still get prices.
        ex = ", ".join(f"'{e}'" for e in NOT_ON_ALPACA)
        if storage.has_table(self.cfg, "us_dow_awards"):
            rows = con.execute(
                f"SELECT m.ticker, a.list_date, max(a.effective_amount), min(a.source_record_id) FROM us_dow_awards a "
                f"JOIN matches m ON m.record_id = a.source_record_id AND m.source = 'dow' "
                f"WHERE coalesce(m.exchange, '') NOT IN ({ex}) AND a.list_date IS NOT NULL "
                # A correction or an "update" paragraph is not a new award: no event of its own.
                f"AND NOT coalesce(a.is_correction, false) AND coalesce(a.note_type, 'award') = 'award' "
                f"GROUP BY 1, 2 ORDER BY 2 DESC, 3 DESC").fetchall()
            out += [{"ticker": t, "day": d, "amount": a, "event_id": i, "source": "dow"} for t, d, a, i in rows]
        if storage.has_table(self.cfg, "us_usaspending"):
            floor = float(self.cfg.get("prices.usaspending_min_amount", 10_000_000))
            # The event day is the day the award could first be known (public_date_estimate),
            # not the action date: Department of Defense contracts are published about 90 days
            # after the action, so prices around the action date show no reaction to anything.
            rows = con.execute(
                f"SELECT m.ticker, u.public_date_estimate, max(u.obligation), min(u.source_record_id) "
                f"FROM us_usaspending_latest u "
                f"JOIN matches m ON m.record_id = u.source_record_id AND m.source = 'usaspending' "
                f"WHERE coalesce(m.exchange, '') NOT IN ({ex}) AND u.obligation >= {floor} "
                f"AND u.public_date_estimate IS NOT NULL GROUP BY 1, 2 ORDER BY 3 DESC").fetchall()
            out += [{"ticker": t, "day": d[:10], "amount": a, "event_id": i, "source": "usaspending"} for t, d, a, i in rows]
        start = str(self.cfg.get("prices.bars_start", "2019-01-02"))
        unique = []
        for e in out:
            if (e["ticker"], e["day"]) not in seen and e["day"] >= start:
                seen.add((e["ticker"], e["day"]))
                unique.append(e)
        return unique

    def tickers(self, events: list[dict] | None = None) -> list[str]:
        events = self.events() if events is None else events
        bench = [str(b) for b in self.cfg.get("prices.benchmarks", ["IWM", "SPY", "QQQ", "ITA", "XAR"])]
        return bench + sorted({e["ticker"] for e in events} - set(bench))

    # Daily bars + calendar -----------------------------------------------------------------
    def daily_path(self, ticker: str) -> Path:
        return self.cfg.prices / "bars_daily" / f"{ticker}.parquet"

    def update_daily(self, ticker: str, force: bool = False) -> bool:
        today = self.now().astimezone(ET).date().isoformat()
        if not force and self.state["daily"].get(ticker) == today:
            return False
        path = self.daily_path(ticker)
        # The whole history is fetched again every day (two small requests per ticker). A new
        # split changes EVERY earlier split-adjusted price, so topping up only recent days
        # would leave the older adjusted columns silently wrong.
        start = str(self.cfg.get("prices.daily_start", "2018-01-01"))
        end = rfc3339(self.latest_allowed())
        frames = {}
        try:
            for adj in ("raw", "split"):
                items = []
                for page in self.pages(f"{BASE}{alpaca_symbol(ticker)}/bars", {
                        "timeframe": "1Day", "start": f"{start}T00:00:00Z", "end": end, "limit": 10000,
                        "adjustment": adj, "feed": "sip"}, "bars"):
                    items += page
                frames[adj] = bars_table(ticker, items).to_pandas()
        except AlpacaError as e:
            self._fail(ticker, "daily bars", e)
            return False
        df = frames["raw"]
        adj = frames["split"].set_index("t")
        for col in ("o", "h", "l", "c", "v"):
            df["a" + col] = df["t"].map(adj[col]) if len(adj) else df[col]     # split-adjusted
        if len(df):
            df["ticker"] = ticker
            table = pa.Table.from_pandas(df.sort_values("t"), preserve_index=False)
            table = table.set_column(table.schema.get_field_index("ticker"), "ticker", _dict([ticker] * len(df)))
            self.used += write_table(table, path, int(self.cfg.get("prices.zstd_level_bars", 9)))
        self.state["daily"][ticker] = today
        self.counts["daily"] += 1
        return True

    def calendar(self) -> list[str]:
        """Trading days (ISO dates) = the days the first benchmark has a daily bar."""
        if self._calendar is None:
            benchmarks = [str(b) for b in (self.cfg.get("prices.benchmarks") or ["SPY"])]
            bench = "SPY" if "SPY" in benchmarks else benchmarks[0]
            path = self.daily_path(bench)
            if not path.exists():
                self.update_daily(bench, force=True)
            days = []
            if path.exists():
                t = pq.read_table(path, columns=["t"]).column("t").to_pandas()
                days = sorted({d.date().isoformat() for d in pd.to_datetime(t, unit="ns", utc=True).dt.tz_convert(ET)})
            self._calendar = days
        return self._calendar

    def next_trading_day(self, day: str) -> str | None:
        import bisect

        cal = self.calendar()
        i = bisect.bisect_right(cal, day)
        return cal[i] if i < len(cal) else None

    # Corporate actions ---------------------------------------------------------------------
    def update_corporate_actions(self, tickers: list[str]) -> None:
        last = self.state.get("corporate_actions_utc")
        if last and (self.now() - datetime.fromisoformat(last.replace("Z", "+00:00"))).days < 7:
            return
        start = str(self.cfg.get("prices.daily_start", "2018-01-01"))
        rows = []
        for i in range(0, len(tickers), 25):
            chunk = tickers[i:i + 25]
            params = {"symbols": ",".join(alpaca_symbol(t) for t in chunk), "start": start,
                      "end": self.now().date().isoformat(), "limit": 1000}
            rows += self._corporate_action_rows(params)
        if rows:
            table = pa.Table.from_pylist(rows)
            stamp = self.run_ts.replace(":", "").replace("-", "")
            self.used += write_table(table, self.cfg.prices / "corporate_actions" / f"{stamp}.parquet", 9)
        self.state["corporate_actions_utc"] = storage.now_utc()

    def _corporate_action_rows(self, params: dict) -> list[dict]:
        """Every action as one generic row: type, symbol, dates and the full record as JSON
        (the fields differ per action type)."""
        rows = []
        for url in CORPORATE_ACTIONS:
            p = dict(params)
            try:
                while True:
                    resp = self.f.get(url, "alpaca", params=p, headers=self.headers)
                    if not resp.ok:
                        raise AlpacaError(resp.status, resp.text)
                    data = resp.json()
                    for kind, items in (data.get("corporate_actions") or {}).items():
                        for it in items or []:
                            rows.append({
                                "ticker": str(it.get("symbol") or it.get("old_symbol") or it.get("target_symbol") or "").replace(".", "-"),
                                "action_type": kind, "ex_date": it.get("ex_date"), "process_date": it.get("process_date"),
                                "record": json.dumps(it, sort_keys=True), "run_ts": self.run_ts})
                    if not data.get("next_page_token"):
                        return rows
                    p["page_token"] = data["next_page_token"]
            except AlpacaError as e:
                if e.status == 404:
                    continue
                self._fail(str(params.get("symbols", ""))[:30], "corporate actions", e)
                return rows
        return rows

    # Minute bars ---------------------------------------------------------------------------
    def fetch_bars(self, ticker: str, start: datetime, end: datetime, label: str, asof: str | None = None) -> int:
        """1-minute bars for a UTC window into one per-run file. Returns rows written, -1 on error."""
        end = min(end, self.latest_allowed())
        if end <= start:
            return 0
        params = {"timeframe": "1Min", "start": rfc3339(start), "end": rfc3339(end), "limit": 10000,
                  "adjustment": "raw", "feed": "sip"}
        if asof:
            params["asof"] = asof
        items = []
        try:
            for page in self.pages(f"{BASE}{alpaca_symbol(ticker)}/bars", params, "bars"):
                items += page
        except AlpacaError as e:
            if e.status in (400, 404, 422) and not asof:      # renamed or delisted symbol: ask as of that date
                return self.fetch_bars(ticker, start, end, label, asof=end.date().isoformat())
            self._fail(ticker, f"1-minute bars {label}", e)
            return -1
        if items:
            stamp = self.run_ts.replace(":", "").replace("-", "")
            path = self.cfg.prices / "bars_1min" / "_runs" / ticker / f"{label}_{stamp}.parquet"
            self.used += write_table(bars_table(ticker, items), path, int(self.cfg.get("prices.zstd_level_bars", 9)))
        self.counts["bar_chunks"] += 1
        return len(items)

    def update_minute_bars(self, tickers: list[str], deadline: Deadline) -> None:
        now_et = self.now().astimezone(ET)
        first = date.fromisoformat(str(self.cfg.get("prices.bars_start", "2019-01-02")))
        this_month = now_et.strftime("%Y-%m")
        month_start = datetime(now_et.year, now_et.month, 1, tzinfo=ET).astimezone(timezone.utc)
        label_now = this_month.replace("-", "")
        # 1. Top-up: from where each ticker stopped to now.
        for t in tickers:
            if deadline.expired():
                return
            rec = self.state["bars"].setdefault(t, {"months": [], "hi": ""})
            hi = datetime.fromisoformat(rec["hi"]) if rec["hi"] else None
            if hi and hi < month_start:
                # A new month began. The top-up already holds the old month up to `hi`: fetch
                # only the rest of it and mark it finished, so the backfill does not download
                # the whole month a second time (which also showed every bar twice until the
                # weekly compaction).
                old = rec.get("topup_month")
                if old and rec.get("topup_full") and old not in rec["months"]:
                    if self.fetch_bars(t, hi, month_start, old) >= 0:
                        rec["months"].append(old)
                hi = None
            if hi is None:
                start, rec["topup_full"] = month_start, True
            else:
                start = hi
            rec["topup_month"] = label_now
            end = self.latest_allowed()
            if (end - start).total_seconds() < 3600:
                continue
            if self.fetch_bars(t, start, end, label_now) >= 0:
                rec["hi"] = end.isoformat()
        save_state(self.cfg, "prices", self.state)          # an interrupted run must not repeat the top-up
        # 2. Backfill: month by month backwards, every ticker gets a month before the next older one.
        y, m = now_et.year, now_et.month
        while True:
            m -= 1
            if m == 0:
                y, m = y - 1, 12
            if date(y, m, 28) < first.replace(day=1):
                return
            label = f"{y}{m:02d}"
            a = datetime(y, m, 1, tzinfo=ET)
            b = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=ET)
            for t in tickers:
                rec = self.state["bars"].setdefault(t, {"months": [], "hi": ""})
                if label in rec["months"]:
                    continue
                if deadline.expired():
                    return
                if self.fetch_bars(t, max(a, datetime(first.year, first.month, first.day, tzinfo=ET)).astimezone(timezone.utc),
                                   b.astimezone(timezone.utc), label) >= 0:
                    rec["months"].append(label)
            save_state(self.cfg, "prices", self.state)

    # Quotes ----------------------------------------------------------------------------------
    def quote_path(self, ticker: str, day: str) -> Path:
        return self.cfg.prices / "quotes" / "_runs" / ticker / f"{day}.parquet"

    def cap_would_be_crossed(self) -> bool:
        done = max(1, sum(1 for v in self.state["quote_days"].values() if v == "done"))
        typical = self.state["quote_bytes"] / done if self.state["quote_bytes"] else DEFAULT_QUOTE_DAY_BYTES
        if self.used + typical <= self.cap:
            self.state["cap_message"] = ""
            return False
        self.state["cap_message"] = (
            f"PRICE DATA CAP REACHED: {self.used / 1e9:,.1f} GB used of prices.max_disk_gb = {self.cap / 1e9:,.0f} GB. "
            f"Tick-quote downloads are paused; bars continue. Raise the cap in config.yaml to resume.")
        return True

    def fetch_quote_day(self, ticker: str, day: str, role: str, event_id: str) -> str:
        """Every quote of one extended trading day -> one file. Returns done/empty/failed/later."""
        start, end = et_window(day)
        if end > self.latest_allowed():
            return "later"                                      # the day is not over yet
        path, tmp = self.quote_path(ticker, day), None
        params = {"start": rfc3339(start), "end": rfc3339(end), "limit": 10000, "feed": "sip", "sort": "asc"}
        writer, rows, status = None, 0, "empty"
        level = int(self.cfg.get("prices.zstd_level_quotes", 12))
        try:
            for page in self.pages(f"{BASE}{alpaca_symbol(ticker)}/quotes", params, "quotes"):
                if not page:
                    continue
                table = quotes_table(ticker, page)
                if writer is None:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_name(path.name + ".tmp")
                    writer = pq.ParquetWriter(tmp, table.schema, compression="zstd", compression_level=level)
                writer.write_table(table.cast(writer.schema))
                rows += len(page)
            if writer is not None:
                writer.close()
                os.replace(tmp, path)
                size = path.stat().st_size
                self.used += size
                self.state["quote_rows"] += rows
                self.state["quote_bytes"] += size
                status = "done"
        except (AlpacaError, pa.ArrowException, OSError) as e:
            if writer is not None:
                writer.close()
            if tmp is not None and Path(tmp).exists():
                Path(tmp).unlink()
            self._fail(ticker, f"quotes {day}", e)
            status = "failed"
        self.state["quote_days"][f"{ticker}|{day}"] = status
        self.event_rows.append({"ticker": ticker, "day": day, "role": role, "event_id": event_id, "status": status})
        if status == "done" and role == "requested" and self.cfg.get("prices.collect_trades", True):
            self.fetch_trade_day(ticker, day)
        self.counts["quote_days"] += status == "done"
        return status

    def fetch_trade_day(self, ticker: str, day: str) -> int:
        """Every trade of an event day (only when prices.collect_trades is true). Rows written."""
        start, end = et_window(day)
        key = f"{ticker}|{day}"
        path = self.cfg.prices / "trades" / "_runs" / ticker / f"{day}.parquet"
        if path.exists() or self.state["trade_days"].get(key) in ("done", "empty") or end > self.latest_allowed():
            return 0
        items = []
        try:
            for page in self.pages(f"{BASE}{alpaca_symbol(ticker)}/trades", {
                    "start": rfc3339(start), "end": rfc3339(end), "limit": 10000, "feed": "sip", "sort": "asc"}, "trades"):
                items += page
        except AlpacaError as e:
            self._fail(ticker, f"trades {day}", e)
            self.state["trade_days"][key] = "failed"
            return 0
        if items:
            self.used += write_table(trades_table(ticker, items), path, int(self.cfg.get("prices.zstd_level_quotes", 12)))
        self.state["trade_days"][key] = "done" if items else "empty"
        self.counts["trade_days"] += bool(items)
        return len(items)

    def update_trades(self, events: list[dict], deadline: Deadline) -> None:
        """Every trade print on the days named by prices.trades_roles (default: the event day
        and the next trading day), for days whose quotes are already stored. Also catches up
        on days collected before prices.collect_trades was switched on."""
        if not self.cfg.get("prices.collect_trades", True):
            return
        roles = set(self.cfg.get("prices.trades_roles", ["event", "event_next"]))
        cal = self.calendar()
        todo, seen = [], set()
        for e in events:
            day = e["day"] if e["day"] in cal else self.next_trading_day(e["day"])
            days = [(day, "event"), (self.next_trading_day(day) if day else None, "event_next")]
            if roles & {"control", "control_next"}:
                for c in self.controls.get(f"{e['ticker']}|{e['day'][:4]}", []):
                    days += [(c, "control"), (self.next_trading_day(c), "control_next")]
            for d, role in days:
                if d and role in roles and (e["ticker"], d) not in seen \
                        and self.state["quote_days"].get(f"{e['ticker']}|{d}") == "done":
                    seen.add((e["ticker"], d))
                    todo.append((e["ticker"], d))
        for ticker, day in todo:
            if deadline.expired() or self.cap_would_be_crossed():
                return
            self.fetch_trade_day(ticker, day)

    def quote_plan(self, events: list[dict]) -> list[tuple[str, str, str, str]]:
        """(ticker, day, role, event_id) in download order, without days already handled."""
        cal = self.calendar()
        if not cal:
            return []
        n = int(self.cfg.get("prices.control_days_per_event", 5))
        dist = int(self.cfg.get("prices.control_min_distance_days", 7))
        seed = int(self.cfg.get("prices.control_seed", 20190101))
        today = self.now().astimezone(ET).date().isoformat()
        by_ticker: dict[str, set[str]] = {}
        for e in events:
            by_ticker.setdefault(e["ticker"], set()).add(e["day"])
        plan, planned = [], set()
        # Very large, very liquid companies win awards almost every day; every quote of every
        # one of those days would fill the disk cap with little to learn (an award is tiny next
        # to their size). They still get daily and minute bars.
        skip = {str(t).upper() for t in self.cfg.get("prices.quotes_skip_tickers", []) or []}
        def add(ticker, day, role, event_id):
            if ticker.upper() in skip:
                return
            if day and (ticker, day) not in planned and self.state["quote_days"].get(f"{ticker}|{day}") not in ("done", "empty"):
                planned.add((ticker, day))
                plan.append((ticker, day, role, event_id))
        for e in events:
            t, day = e["ticker"], e["day"]
            # An award listed on a weekend or holiday counts from the next trading day.
            event_day = day if day in cal else self.next_trading_day(day)
            add(t, event_day, "event", e["event_id"])
            add(t, self.next_trading_day(event_day) if event_day else None, "event_next", e["event_id"])
            key = f"{t}|{day[:4]}"
            if key not in self.controls:
                self.controls[key] = pick_controls(t, int(day[:4]), cal, by_ticker[t], n, dist, seed, today)
            for c in self.controls[key]:
                add(t, c, "control", e["event_id"])
                add(t, self.next_trading_day(c), "control_next", e["event_id"])
        return plan

    def update_quotes(self, events: list[dict], deadline: Deadline) -> int:
        plan = self.quote_plan(events)
        save_state(self.cfg, "price_controls", self.controls)
        left = len(plan)
        for ticker, day, role, event_id in plan:
            if deadline.expired():
                break
            if self.cap_would_be_crossed():
                self.log("  " + self.state["cap_message"])
                break
            self.fetch_quote_day(ticker, day, role, event_id)
            left -= 1
            if self.counts["quote_days"] % 20 == 0:
                save_state(self.cfg, "prices", self.state)
        return left

    # Download jobs requested through the MCP server --------------------------------------------
    def process_jobs(self, deadline: Deadline) -> None:
        jobs = load_state(self.cfg, "price_jobs", default={"jobs": []})
        order = sorted((j for j in jobs["jobs"] if j.get("status") == "queued"),
                       key=lambda j: (j.get("priority") != "high", j.get("created_utc", "")))
        for job in order:
            if deadline.expired():
                break
            t, kinds, notes = job["ticker"], job.get("kinds") or [], []
            a, b = date.fromisoformat(job["start"]), date.fromisoformat(job["end"])
            if "daily" in kinds:
                notes.append("daily " + ("ok" if self.update_daily(t, force=True) else "failed"))
            if "bars_1min" in kinds:
                # Named by start month like every other bar file, so `run.bat compact` merges it and
                # removes rows that the regular collection also has.
                n = self.fetch_bars(t, et_window(a.isoformat())[0], et_window(b.isoformat())[1], f"{a:%Y%m}_job{job['id']}")
                notes.append(f"bars_1min {n} rows")
            if "quotes" in kinds:
                for d in (x for x in self.calendar() if a.isoformat() <= x <= b.isoformat()):
                    if self.cap_would_be_crossed():
                        notes.append("disk cap reached")
                        break
                    if self.state["quote_days"].get(f"{t}|{d}") != "done":
                        notes.append(f"quotes {d} {self.fetch_quote_day(t, d, 'requested', job['id'])}")
            job.update({"status": "done", "finished_utc": storage.now_utc(), "note": "; ".join(notes)[:500]})
            self.counts["jobs"] += 1
            save_state(self.cfg, "price_jobs", jobs)

    # One run ---------------------------------------------------------------------------------
    def run(self, deadline: Deadline, jobs_only: bool = False) -> dict:
        left = None
        try:
            self.process_jobs(deadline)
            if not jobs_only:
                events = self.events()
                tickers = self.tickers(events)
                for t in tickers:
                    if deadline.expired():
                        break
                    self.update_daily(t)
                self.update_corporate_actions(tickers)
                self.update_minute_bars(tickers, deadline)
                left = self.update_quotes(events, deadline)
                self.update_trades(events, deadline)
                self.state["summary"] = {
                    "updated_utc": storage.now_utc(), "tickers": len(tickers), "events": len(events),
                    "quote_days_left": left, "disk_gb": round(self.used / 1e9, 3), "cap_gb": self.cap / 1e9,
                    "bytes_per_quote_row": round(self.state["quote_bytes"] / self.state["quote_rows"], 2)
                    if self.state["quote_rows"] else None}
        except HostBlocked as e:
            self.log(f"  stopped for this run: {e}")
        finally:
            storage.append(self.cfg, "price_event_days", self.event_rows, self.run_ts)
            save_state(self.cfg, "prices", self.state)
        note = (f"daily bars for {self.counts['daily']} tickers; {self.counts['bar_chunks']} minute-bar chunks; "
                f"{self.counts['quote_days']} quote days" + (f" ({left} still queued)" if left is not None else "")
                + f"; {self.counts['trade_days']} trade days"
                + f"; {self.counts['jobs']} requested jobs; {self.used / 1e9:,.2f} GB of {self.cap / 1e9:,.0f} GB used"
                + ("; " + self.state["cap_message"] if self.state["cap_message"] else ""))
        self.log("  " + note)
        return {"records_added": self.counts["quote_days"] + self.counts["bar_chunks"], "note": note}


def run(cfg: Config, args, log=print, run_ts: str = "", fetcher: Fetcher | None = None) -> dict:
    if not cfg.get("prices.enabled", True):
        return {"records_added": 0, "note": "disabled"}
    if not cfg.secret("ALPACA_API_KEY") or not cfg.secret("ALPACA_SECRET_KEY"):
        log("ALPACA_API_KEY / ALPACA_SECRET_KEY are not set in .env (notepad .env). Prices skipped.")
        return {"records_added": 0, "note": "no Alpaca keys in .env"}
    minutes = getattr(args, "max_minutes", None)
    if minutes is None:
        minutes = float(cfg.get("prices.overnight_max_minutes" if getattr(args, "overnight", False)
                                else "prices.max_minutes", 60))
    own = fetcher is None
    f = fetcher or Fetcher(cfg, run_ts=run_ts, log=log)
    try:
        return PriceCollector(cfg, f, run_ts, log).run(Deadline(minutes), jobs_only=bool(getattr(args, "jobs_only", False)))
    finally:
        if own:
            f.close()
