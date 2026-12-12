"""`run.bat diagnose <source>`: make one or two small requests to a source, save exactly
what came back under <data_dir>/debug/, and say whether it looks right.

This is the first thing to run when a source stops working, and the output is what to
paste into a coding session when asking for a fix.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .config import Config
from .fetch import Fetcher, HostBlocked, Response

DOW_LISTING = "https://www.war.gov/News/Contracts/?Page=1"
DOW_ITEM = re.compile(r'article-id="(\d+)"[\s\S]{0,400}?article-title="(Contracts [Ff]or [^"]*)"')


def _dow(cfg, f, log):
    r = f.get(DOW_LISTING, "dow")
    items = DOW_ITEM.findall(r.text) if r.ok else []
    yield r, f"{len(items)} contract lists found on listing page 1 (expected 10)" + (
        f"; newest: {items[0][1]} (article {items[0][0]})" if items else "")
    if items:
        r2 = f.get(f"https://www.war.gov/News/Contracts/Contract/Article/{items[0][0]}/", "dow")
        paras = len(re.findall(r"\$[\d,]{7,}", r2.text)) if r2.ok else 0
        yield r2, f"newest article: {paras} dollar amounts of $1M+ found"


def _wayback(cfg, f, log):
    r = f.get("https://web.archive.org/cdx/search/cdx", "wayback", params={
        "url": "war.gov/News/Contracts/Contract/Article/*", "output": "json",
        "fl": "original,timestamp,statuscode", "filter": "statuscode:200",
        "collapse": "urlkey", "limit": 5})
    good = r.ok and r.text.lstrip().startswith("[")
    yield r, "CDX answered with JSON" if good else "CDX did not return JSON (busy or blocked)"


def _usaspending(cfg, f, log):
    r = f.get("https://api.usaspending.gov/api/v2/references/toptier_agencies/", "usaspending")
    n = 0
    if r.ok:
        try:
            n = len(r.json().get("results", []))
        except ValueError:
            pass
    yield r, f"{n} top-tier agencies listed"


def _sec(cfg, f, log):
    r = f.get("https://www.sec.gov/files/company_tickers_exchange.json", "sec")
    n = 0
    if r.ok:
        try:
            n = len(r.json().get("data", []))
        except ValueError:
            pass
    yield r, f"{n:,} tickers in SEC's company list"


def _canadabuys(cfg, f, log):
    r = f.get("https://open.canada.ca/data/api/action/package_show", "canadabuys",
              params={"id": "a1acb126-9ce8-40a9-b889-5da2b1dd20cb"})
    names = []
    if r.ok:
        try:
            names = [x.get("name") or x.get("name_translated", {}).get("en", "")
                     for x in r.json()["result"]["resources"]]
        except (ValueError, KeyError, TypeError):
            pass
    yield r, f"{len(names)} files in the CanadaBuys award notices dataset"
    for n in names[:12]:
        log(f"      - {n}")


def _alpaca(cfg, f, log):
    key, secret = cfg.secret("ALPACA_API_KEY"), cfg.secret("ALPACA_SECRET_KEY")
    if not key or not secret:
        log("  ALPACA_API_KEY / ALPACA_SECRET_KEY are not set in .env (notepad .env).")
        return
    day = date.today() - timedelta(days=10)
    r = f.get("https://data.alpaca.markets/v2/stocks/SPY/bars", "alpaca", params={
        "timeframe": "1Day", "start": f"{day}T00:00:00Z", "end": f"{day + timedelta(days=5)}T00:00:00Z",
        "limit": 10, "adjustment": "raw", "feed": "sip"},
        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
    n = 0
    if r.ok:
        try:
            n = len(r.json().get("bars") or [])
        except ValueError:
            pass
    limits = {k: v for k, v in r.headers.items() if k.lower().startswith("x-ratelimit")}
    yield r, f"{n} daily SPY bars returned; rate-limit headers: {limits or 'none'}"


def _sam(cfg, f, log):
    key = cfg.secret("SAM_API_KEY")
    if not key:
        log("  SAM_API_KEY is not set in .env, so the SAM.gov collector is off.")
        return
    to = date.today()
    r = f.get("https://api.sam.gov/opportunities/v2/search", "sam", params={
        "api_key": key, "ptype": "a", "limit": 1,
        "postedFrom": (to - timedelta(days=3)).strftime("%m/%d/%Y"), "postedTo": to.strftime("%m/%d/%Y")})
    total = None
    if r.ok:
        try:
            total = r.json().get("totalRecords")
        except ValueError:
            pass
    yield r, f"award notices posted in the last 3 days: {total}"


def zstd_benchmark(cfg: Config, log=print) -> int:
    """Rewrites one stored quote file at several zstd levels and prints size and time, to
    choose prices.zstd_level_quotes. No network. Nothing in the data is changed."""
    import time

    import pyarrow.parquet as pq

    files = sorted((cfg.prices / "quotes").rglob("*.parquet"), key=lambda p: p.stat().st_size)
    if not files:
        log("  No quote files yet. Run  run.bat prices  first.")
        return 1
    src = files[-1]                                    # the largest file is the most telling
    table = pq.read_table(src)
    out = cfg.cache / "tmp" / "zstd_benchmark.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    log(f"  {src.name}: {table.num_rows:,} rows, {src.stat().st_size / 1e6:,.2f} MB on disk now")
    log("  level   size MB   bytes/row   write s   read s")
    for level in (3, 6, 9, 12, 15, 19):
        t0 = time.time()
        pq.write_table(table, out, compression="zstd", compression_level=level)
        t1 = time.time()
        pq.read_table(out)
        t2 = time.time()
        size = out.stat().st_size
        log(f"  {level:5d} {size / 1e6:9.2f} {size / max(1, table.num_rows):11.2f} {t1 - t0:9.2f} {t2 - t1:8.2f}")
    out.unlink(missing_ok=True)
    log("  Set prices.zstd_level_quotes in config.yaml to the level you prefer; run.bat compact applies it "
        "to merged files.")
    return 0


SOURCES = {"dow": _dow, "wayback": _wayback, "usaspending": _usaspending, "sec": _sec,
           "canadabuys": _canadabuys, "alpaca": _alpaca, "sam": _sam}


def diagnose(cfg: Config, source: str, log=print) -> int:
    if source == "zstd":
        return zstd_benchmark(cfg, log)
    f = Fetcher(cfg, log=log)
    f.save_dir = cfg.debug / f"diagnose_{source}_{datetime.now():%Y%m%d_%H%M%S}"
    ok = True
    n = 0
    try:
        for resp, finding in SOURCES[source](cfg, f, log):
            n += 1
            _show(resp, finding, log)
            ok = ok and resp.ok
    except HostBlocked as e:
        ok = False
        log(f"  {e}")
        log("  Wait for the cooldown to end before trying again; repeated tries make blocks longer.")
    finally:
        f.close()
    if n:
        log(f"Everything this check received was saved in {f.save_dir}")
    log("RESULT: " + ("looks fine" if ok and n else "PROBLEM (see above)"))
    return 0 if ok and n else 1


def _show(resp: Response, finding: str, log) -> None:
    from .fetch import redact

    log(f"  HTTP {resp.status or 'no answer'}  {len(resp.content):,} bytes  {redact(resp.url)[:110]}")
    log(f"    -> {finding}")
    if not resp.ok:
        log(f"    first 200 characters: {resp.text[:200]!r}")
