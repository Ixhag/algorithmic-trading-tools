"""Command line entry point.

  python -m retail_scrapper universe            build the company/brand list
  python -m retail_scrapper collect [options]   scrape products and reviews
  python -m retail_scrapper report              process data and write the markdown report
  python -m retail_scrapper all [options]       universe + collect + report
  python -m retail_scrapper scheduled           what the daily scheduled task runs: universe +
                                                collect, plus the monthly report on the last day
                                                of the month (or the next run, if that day was missed)
  python -m retail_scrapper diagnose RETAILER [BRAND]   test one store and save its pages
  python -m retail_scrapper amazon-login [ca]   sign in to Amazon by hand once, for full review lists
  python -m retail_scrapper signals             monthly signal table per company (reports/signals/signal_panel.csv)
  python -m retail_scrapper edge                signals vs reported revenue and forward stock returns
  python -m retail_scrapper backfill [options]  past rating counts and prices from the Wayback Machine
  python -m retail_scrapper compact             merge each month's many small data files into one
  python -m retail_scrapper health              how the last collection went, store by store
  python -m retail_scrapper prices [--tickers X,Y] [--full] [--check] [--max-minutes N]
                                 [--overnight] [--no-minute]
                                                daily prices and 1-minute bars for backtesting
                                                (chart-data/); also run by `all` and `scheduled`

Options for collect/all:
  --retailers amazon,walmart     only these stores
  --tickers CRSR,HBB             only these companies
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from .config import CACHE, load_config
from .storage import now_utc


def _universe(cfg):
    from .universe import build_universe

    return build_universe(cfg)


def _load_universe(cfg):
    path = CACHE / "universe.csv"
    return pd.read_csv(path, dtype=str) if path.exists() else _universe(cfg)


def cmd_collect(cfg, args):
    from .collectors import collect

    uni = _load_universe(cfg)
    retailers = args.retailers.split(",") if args.retailers else None
    tickers = args.tickers.split(",") if args.tickers else None
    run_ts = now_utc()
    print(f"Run {run_ts}: {uni['ticker'].nunique()} companies, retailers: {retailers or cfg.retailers}")
    from .storage import disk_use, tidy
    try:
        tidy()                     # old logs, blocked-page copies and diagnose folders
    except OSError as e:
        print(f"(tidy skipped: {e!r})")
    totals = collect(uni, cfg, run_ts, retailers, tickers)
    print(f"\nDone: {totals['companies']} companies, {totals['products']} product snapshots, "
          f"{totals['reviews']} reviews saved to data/raw/")
    # Merge older small data files (about 8x smaller on disk, faster reports). Files from the
    # last 2 days are left alone, so this never touches a run that is still writing.
    from .storage import SCHEMAS, compact, has_table
    try:
        removed = sum(compact(t, log=lambda *a: None) for t in SCHEMAS if has_table(t))
        if removed:
            print(f"Merged {removed} older data files.")
        print(f"Collected data on disk: {disk_use()} (data/raw)")
    except Exception as e:  # noqa: BLE001 - tidying must never fail a collection
        print(f"(data file merge skipped: {e!r})")


def _add_price_section(path, cfg) -> None:
    """Append what the stock price store holds (and any gaps) to a written report."""
    from .prices import coverage_text

    try:
        text = coverage_text(cfg)
    except Exception as e:  # noqa: BLE001 - the report itself is already written
        print(f"  (price data section skipped: {e!r})")
        return
    if text:
        import shutil

        from .config import REPORTS

        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
        if Path(path).resolve() != (REPORTS / "latest.md").resolve():
            shutil.copyfile(path, REPORTS / "latest.md")


def _add_signal_section(path, cfg, uni) -> None:
    """Append the monthly signal table to a written report (and refresh reports/signals/signal_panel.csv)."""
    import shutil

    from .config import REPORTS
    from .signals import build_panel, panel_markdown

    try:
        panel = build_panel(cfg)
    except Exception as e:  # noqa: BLE001 - the report itself is already written
        print(f"  (monthly signal table skipped: {e!r})")
        return
    if panel.empty:
        return
    (REPORTS / "signals").mkdir(parents=True, exist_ok=True)
    panel.to_csv(REPORTS / "signals" / "signal_panel.csv", index=False)
    names = uni.drop_duplicates("ticker").set_index("ticker")["company"].to_dict()
    text = ("\n\n## Monthly signals by company\n\n"
            "New ratings = ratings added in the month (change in rating counts); Reviews written = reviews dated "
            "in the month at stores with complete review lists; Amazon bought = sum of Amazon's 'bought in past "
            "month' badges. YoY columns compare the same products with the same month a year earlier and stay "
            "empty until a year of history exists (`run.bat backfill` adds past months). Only products listed "
            "today are followed, so compare companies within a category. Full table: reports/signals/signal_panel.csv.\n\n"
            + panel_markdown(panel, names))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)
    shutil.copyfile(path, REPORTS / "latest.md")


def cmd_report(cfg, args):
    from .config import REPORTS
    from .processing import process
    from .report import write_report

    res = process(cfg)
    uni = _load_universe(cfg)
    path = write_report(res, uni, cfg)
    _add_signal_section(path, cfg, uni)
    _add_price_section(path, cfg)
    print(f"Report written: {path}\nAlso copied to {REPORTS / 'latest.md'} - hand that file to Claude for analysis.")


def cmd_signals(cfg, args):
    from .config import REPORTS
    from .signals import build_panel

    panel = build_panel(cfg)
    if panel.empty:
        sys.exit("No collected data yet. Run `run.bat collect` first.")
    (REPORTS / "signals").mkdir(parents=True, exist_ok=True)
    panel.to_csv(REPORTS / "signals" / "signal_panel.csv", index=False)
    print(f"{panel['ticker'].nunique()} companies, {panel['month'].nunique()} months -> {REPORTS / 'signals' / 'signal_panel.csv'}")


def cmd_edge(cfg, args):
    from .config import REPORTS
    from .market import write_edge

    path = write_edge(cfg, _load_universe(cfg))
    print(f"Signal check written: {path}\nTables behind it: {REPORTS / 'signals' / 'signal_panel.csv'}, {REPORTS / 'edge' / 'edge_quarters.csv'}")


def cmd_backfill(cfg, args):
    from .wayback import backfill

    totals = backfill(cfg, months=args.months, top=args.top,
                      tickers=args.tickers.split(",") if args.tickers else None,
                      retailers=args.retailers.split(",") if args.retailers else None,
                      max_hours=args.max_hours)
    print(f"\nDone: {totals['products']} products looked up, {totals['snapshots']} past snapshots saved "
          f"({totals['skipped']} archived copies had no rating count).")


def cmd_prices(cfg, args, quiet_errors: bool = False):
    """Daily stock prices for every tracked company, the benchmarks and the retailers."""
    from . import prices

    if getattr(args, "check", False):
        prices.check(cfg)
        return
    tickers = args.tickers.split(",") if getattr(args, "tickers", None) else None
    minutes = getattr(args, "max_minutes", None)
    if minutes is None:
        minutes = cfg.price_overnight_max_minutes if getattr(args, "overnight", False) else cfg.price_max_minutes
    try:
        c = prices.update(cfg, tickers=tickers, full=getattr(args, "full", False), minutes=minutes,
                          minute_bars=False if getattr(args, "no_minute", False) else None)
    except prices.Busy as e:
        print(f"Prices: {e}.")
        return
    except Exception as e:  # noqa: BLE001 - inside `all`/`scheduled` a price outage must not stop the report
        if not quiet_errors:
            raise
        print(f"Price update failed ({e!r}); the report uses the prices already stored.")
        return
    print(f"Prices: {c['tickers']} tickers up to date ({c['full']} downloaded in full, {c['rows']:,} rows), "
          f"{c['actions']} new corporate actions, {c['failed']} without prices -> chart-data/")
    if c.get("minute_note"):
        print(c["minute_note"])
    from .storage import prices_disk_use
    print(f"Price data on disk: {prices_disk_use()} (cap {cfg.price_max_disk_gb:,.0f} GB)")


def cmd_compact(cfg, args):
    from .storage import SCHEMAS, compact, has_table

    from .prices import compact_minute

    removed = sum(compact(t) for t in SCHEMAS if has_table(t)) + compact_minute(cfg.price_zstd_level_bars)
    print(f"Done: {removed} small files merged.")


def should_collect(today, last_run: str | None, every_days: int, report_due: bool) -> bool:
    """Collect when the interval has passed, or before a month-end report if data is over a day old."""
    if not last_run:
        return True
    age = (today - date.fromisoformat(last_run[:10])).days
    return age >= every_days or (report_due and age >= 1)


def health_text(cfg) -> str:
    """`run.bat health`: whether the last collection went well, store by store, and what is
    still queued, without opening the logs."""
    import json

    from .config import CACHE
    from .storage import connect, disk_use, has_table, prices_disk_use

    out = []
    con = connect()
    if not has_table("fetch_log"):
        return "No collection has finished yet (nothing in data/raw/fetch_log). Run:  run.bat collect\n"
    last = con.execute("SELECT max(run_ts) FROM fetch_log WHERE run_ts <> ''").fetchone()[0]
    out.append(f"Last collection run: {last}\n")
    fl = con.execute("""
        SELECT retailer,
               count(*) AS pages,
               sum(CASE WHEN ok THEN 1 ELSE 0 END) AS ok,
               sum(CASE WHEN NOT ok AND method = 'robots' THEN 1 ELSE 0 END) AS robots,
               sum(CASE WHEN NOT ok AND method <> 'robots' THEN 1 ELSE 0 END) AS refused
        FROM fetch_log
        WHERE run_ts = ? AND method <> 'pace' AND coalesce(retailer, '') <> ''
        GROUP BY 1 ORDER BY 1""", [last]).df()
    snaps = pd.DataFrame(columns=["retailer", "products", "companies"])
    if has_table("products"):
        snaps = con.execute("""
            SELECT retailer, count(DISTINCT product_id) AS products, count(DISTINCT ticker) AS companies
            FROM products WHERE run_ts = ? AND coalesce(source, '') <> 'wayback' GROUP BY 1""", [last]).df()
    queued = {}
    for f in CACHE.glob("pending_*.json"):
        try:
            queued[f.stem[len("pending_"):]] = len(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    t = fl.merge(snaps, on="retailer", how="outer").fillna(0)
    for r in sorted(set(queued) - set(t["retailer"])):
        t.loc[len(t)] = {"retailer": r}
    t = t.fillna(0)
    out.append(f"{'Store':14} {'Pages':>7} {'OK':>6} {'Refused':>8} {'Products':>9} {'Companies':>10} {'Queued':>7}  Note")
    for r in t.sort_values("retailer").itertuples():
        pages, ok = int(r.pages), int(r.ok)
        share = ok / pages if pages else 1.0
        note = ""
        if pages and share < 0.5:
            note = "most pages refused: run.bat diagnose " + r.retailer + ' "<brand>"'
        elif pages and share < 0.9:
            note = "some pages refused"
        if int(r.robots):
            note += (", " if note else "") + f"{int(r.robots)} skipped for robots.txt"
        out.append(f"{r.retailer:14} {pages:7,} {share:6.0%} {int(r.refused):8,} {int(r.products):9,} "
                   f"{int(r.companies):10,} {queued.get(r.retailer, 0):7,}  {note}")
    refused = CACHE / "brandsite_refused.json"
    if refused.exists():
        try:
            hosts = json.loads(refused.read_text(encoding="utf-8"))
            if hosts:
                out.append(f"\nBrand sites set aside after refusing pages: {len(hosts)} "
                           f"({', '.join(sorted(hosts)[:10])}{' ...' if len(hosts) > 10 else ''})")
        except (OSError, ValueError):
            pass
    out.append(f"\nCollected data on disk: {disk_use()} (data/raw); stock prices: {prices_disk_use()}")
    from .prices import coverage_text

    prices = coverage_text(cfg).replace("## Stock price data", "Stock prices:").strip()
    out.append(prices if prices else "Stock prices: none stored yet (run.bat prices).")
    return "\n".join(out) + "\n"


def cmd_health(cfg, args):
    print(health_text(cfg), end="")


def cmd_scheduled(cfg, args):
    """What the daily scheduled task runs. Most days it checks and exits within seconds."""
    from .processing import process
    from .report import monthly_report_due, write_report
    from .config import REPORTS
    from .storage import connect, has_table

    today = date.today()
    existing = {p.stem.replace("retail_report_", "") for p in (REPORTS / "monthly").glob("retail_report_*.md")}
    last_run, months = None, set()
    if has_table("fetch_log"):
        con = connect()
        last_run = con.execute("SELECT max(run_ts) FROM fetch_log").fetchone()[0]
        months = set(con.execute("SELECT DISTINCT substr(run_ts, 1, 7) FROM fetch_log").df().iloc[:, 0])
    month = monthly_report_due(today, existing, months)
    if should_collect(today, last_run, cfg.collect_every_days, month is not None):
        _universe(cfg)
        cmd_collect(cfg, args)
        months.add(today.strftime("%Y-%m"))
        month = monthly_report_due(today, existing, months)
    else:
        print(f"Last collection {last_run[:10]}; next one is due after {cfg.collect_every_days} days.")
    # Prices after the page collection, so a long 1-minute backfill never delays the scraping.
    cmd_prices(cfg, argparse.Namespace(tickers=None, full=False, check=False, max_minutes=None), quiet_errors=True)
    if month:
        path = write_report(process(cfg), _load_universe(cfg), cfg, month=month)
        _add_signal_section(path, cfg, _load_universe(cfg))
        _add_price_section(path, cfg)
        print(f"Monthly report written: {path} (also {REPORTS / 'latest.md'})")
    else:
        print("No monthly report due today. For one now:  run.bat report")


def cmd_amazon_login(cfg, args):
    """Open a visible browser with the scraper's own profile so you can sign in to Amazon yourself.

    No username or password is stored by this tool: Amazon's session cookies are kept in
    the scraper's dedicated browser profile (data/profiles/scrapping), exactly as in a normal browser.
    Uses the same engine the scraper runs with (Camoufox by default, or Playwright's bundled
    Firefox/Chromium as the fallback).
    """
    from .collectors.amazon import set_session_status
    from .config import profile_dir, profile_name

    domain = "www.amazon.ca" if args.site == "ca" else "www.amazon.com"
    # The Playwright browser: the engine itself, or the fallback when the engine is Camoufox.
    pw_browser = cfg.engine if cfg.engine in ("firefox", "chromium") else cfg.browser
    used = cfg.engine if cfg.engine == "camoufox" else pw_browser
    engine_name = "Camoufox" if used == "camoufox" else f"Playwright {pw_browser}"
    print(f"Opening the scraper's own {engine_name} (profile '{profile_name(cfg, used)}', "
          f"separate from your Firefox) at {domain}.")
    print("Sign in there (use a separate Amazon account, not your main one).")
    print("Tick 'Keep me signed in' if offered.")
    if domain == "www.amazon.com":
        print("Then click 'Deliver to' at the top left and enter a US ZIP code (e.g. 10001): amazon.com")
        print("shows no prices to a Canadian delivery address.")
    print("Close the browser window when you're done.\n")

    if used == "camoufox":
        try:
            signed = _amazon_login_camoufox(cfg, profile_dir(cfg, "camoufox"), domain)
        except Exception as e:  # noqa: BLE001 - fall back to Playwright
            print(f"Camoufox failed to launch for sign-in ({e}); falling back to Playwright {pw_browser} "
                  f"(its own profile, '{profile_name(cfg, pw_browser)}').")
            used = pw_browser
            signed = _amazon_login_playwright(pw_browser, profile_dir(cfg, pw_browser), domain)
    else:
        signed = _amazon_login_playwright(pw_browser, profile_dir(cfg, pw_browser), domain)

    if signed:
        # Each profile keeps its own sign-in, so the status is recorded per profile.
        set_session_status(domain, "active", profile_name(cfg, used))
        print(f"Saved. Collections will read Amazon reviews and prices through this profile on {domain}.")
    else:
        print("Didn't detect a signed-in session; Amazon reviews stay limited to what guests see.")


def _amazon_login_camoufox(cfg, profile, domain: str) -> bool:
    """Open Camoufox (patched Firefox) visibly for a one-time hand sign-in.

    Camoufox's fingerprint database can reject a filter set that has no match
    ("yielded no possible values for 'os'"). Try progressively looser filters so
    a sparse database still boots instead of silently falling back to vanilla
    Playwright and writing cookies to the wrong profile. Mirrors the async
    retry in fetch.py._start_camoufox.
    """
    import platform
    from camoufox.sync_api import Camoufox

    from .collectors.amazon import is_signed_in

    host_os = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(platform.system(), "windows")
    base = dict(
        headless=False,
        humanize=cfg.humanize,
        persistent_context=True,
        user_data_dir=str(profile),
    )
    attempts = [
        {**base, "os": host_os, "locale": "en-CA", "geoip": True},
        {**base, "os": host_os, "locale": "en-US", "geoip": True},
        {**base, "os": host_os, "locale": "en-US"},
        {**base, "os": host_os},
        {**base},
    ]
    last_err: Exception | None = None
    for i, kwargs in enumerate(attempts):
        try:
            ctx_mgr = Camoufox(**kwargs)
            if i > 0:
                print(f"Camoufox opened with simplified filters (attempt {i + 1}/{len(attempts)}).")
            signed = False
            with ctx_mgr as ctx:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(f"https://{domain}/gp/sign-in.html")
                while True:
                    try:
                        if not ctx.pages:
                            break
                        if not signed and is_signed_in(ctx.pages[0].content()):
                            signed = True
                            print("Signed in. You can close the browser window now.")
                        ctx.pages[0].wait_for_timeout(2000)
                    except Exception:  # noqa: BLE001 - the window was closed
                        break
            return signed
        except Exception as e:  # noqa: BLE001 - try the next looser config
            last_err = e
            continue
    raise last_err or RuntimeError("Camoufox launch failed with no diagnostic")


def _amazon_login_playwright(browser: str, profile, domain: str) -> bool:
    """Open Playwright's bundled Firefox/Chromium visibly for a one-time hand sign-in."""
    from playwright.sync_api import sync_playwright

    from .collectors.amazon import is_signed_in

    signed = False
    with sync_playwright() as pw:
        ctx = getattr(pw, browser).launch_persistent_context(str(profile), headless=False, locale="en-US")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(f"https://{domain}/gp/sign-in.html")
        while True:
            try:
                if not ctx.pages:
                    break
                if not signed and is_signed_in(ctx.pages[0].content()):
                    signed = True
                    print("Signed in. You can close the browser window now.")
                ctx.pages[0].wait_for_timeout(2000)
            except Exception:  # noqa: BLE001 - the window was closed
                break
        try:
            ctx.close()
        except Exception:  # noqa: BLE001
            pass
    return signed


def cmd_diagnose(cfg, args):
    """Fetch one search and one product page from a store, save them and show what was extracted.

    Prints every fetch (search page, product page, review pages) as it completes, so
    long-running stores (Walmart's sitemap, Amazon's signed-in review paging) show
    activity instead of a silent cursor.
    """
    import threading
    import time as _time
    from .collectors import RETAILERS
    from .fetch import Fetcher
    from .parsing import brand_matches

    if args.retailer not in RETAILERS:
        sys.exit(f"Unknown retailer. Options: {', '.join(RETAILERS)}")
    from datetime import datetime as _dt

    from .config import DEBUG

    f = Fetcher(cfg)
    f.save_dir = DEBUG / f"diagnose_{args.retailer}_{_dt.now():%Y%m%d_%H%M%S}"
    r = RETAILERS[args.retailer](f, cfg, now_utc())

    # Background watcher: tail the fetcher's log list and print each new entry as it lands.
    # The fetcher appends to f.log on every HTTP/browser/robots fetch, so this gives the
    # user a live stream of what the collector is doing without touching the collectors.
    stop_watch = threading.Event()

    def _watch_log() -> None:
        shown = 0
        start = _time.time()
        while not stop_watch.is_set():
            while shown < len(f.log):
                e = f.log[shown]
                shown += 1
                dt = f"{int(_time.time() - start):>4d}s"
                print(f"  [{dt}] fetch {e['method']:7} {e['status']} ok={e['ok']}  "
                      f"{e['url'][:90]}" + (f"  ({e['note']})" if e.get('note') else ""),
                      flush=True)
            _time.sleep(0.3)

    watcher = threading.Thread(target=_watch_log, name="diagnose-watch", daemon=True)
    watcher.start()
    try:
        print(f"Searching {args.retailer} for '{args.brand}'...", flush=True)
        listings = r.search(args.brand)
        matched = [x for x in listings if brand_matches(args.brand, x.get("brand"), x.get("title"))]
        print(f"  -> {len(listings)} listings found on the first page, {len(matched)} match the brand", flush=True)
        if getattr(args, "all", False):
            every = [x for x in r.search_all(args.brand) if brand_matches(args.brand, x.get("brand"), x.get("title"))]
            print(f"  -> {len(every)} products for the brand across all listing pages", flush=True)
        for x in matched[:5]:
            print(f"     {x['product_id']}" + (f": {str(x['title'])[:70]}" if x.get('title') else ""), flush=True)
        if matched:
            print(f"\nFetching first product page: {matched[0]['product_id']}", flush=True)
            prod, revs = r.product(matched[0])
            print("\nFirst product page:", flush=True)
            for k, v in (prod or {}).items():
                print(f"  {k:16} {str(v)[:80]}", flush=True)
            print(f"  reviews parsed: {len(revs)}", flush=True)
            for rv in revs[:3]:
                print(f"   - {rv.get('review_date')} {rv.get('rating')}* {str(rv.get('title'))[:50]}", flush=True)
        # Let the watcher drain any trailing log entries before shutdown.
        _time.sleep(1.0)
        print(f"\nEvery page and data feed from this check was saved in {f.save_dir}", flush=True)
    finally:
        stop_watch.set()
        watcher.join(timeout=2.0)
        f.close()


def main(argv=None):
    p = argparse.ArgumentParser(prog="retail_scrapper")
    p.add_argument("--config", type=Path, default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("universe")
    for name in ("collect", "all"):
        sp = sub.add_parser(name)
        sp.add_argument("--retailers")
        sp.add_argument("--tickers")
    sub.add_parser("report")
    sc = sub.add_parser("scheduled")
    sc.set_defaults(retailers=None, tickers=None)
    al = sub.add_parser("amazon-login")
    al.add_argument("site", nargs="?", default="com", choices=["com", "ca"])
    d = sub.add_parser("diagnose")
    d.add_argument("retailer")
    d.add_argument("brand", nargs="?", default="Logitech")
    d.add_argument("--all", action="store_true", help="also count the brand's products on every listing page")
    sub.add_parser("signals")
    sub.add_parser("edge")
    sub.add_parser("compact")
    sub.add_parser("health", help="how the last collection went, store by store")
    pr = sub.add_parser("prices", help="download/update daily stock prices for backtesting")
    pr.add_argument("--tickers", help="only these (comma list)")
    pr.add_argument("--full", action="store_true", help="download every ticker's whole history again")
    pr.add_argument("--check", action="store_true", help="test the Alpaca keys and exit")
    pr.add_argument("--max-minutes", type=float, default=None, dest="max_minutes",
                    help="time box for 1-minute bars (default prices.max_minutes)")
    pr.add_argument("--overnight", action="store_true", help="use prices.overnight_max_minutes")
    pr.add_argument("--no-minute", action="store_true", dest="no_minute", help="daily prices only")
    bf = sub.add_parser("backfill")
    bf.add_argument("--months", type=int, default=None, help="how far back (default: backfill.months in config.yaml)")
    bf.add_argument("--top", type=int, default=None, help="most-reviewed products per brand and store")
    bf.add_argument("--tickers")
    bf.add_argument("--retailers", help="default: amazon")
    bf.add_argument("--max-hours", type=float, default=0, dest="max_hours")
    args = p.parse_args(argv)
    from .config import FOLDER_NOTES, data_dir_problem

    if data_dir_problem():
        sys.exit(data_dir_problem())
    for note in FOLDER_NOTES:
        print("WARNING: " + note)
    cfg = load_config(args.config)

    if args.cmd == "universe":
        _universe(cfg)
    elif args.cmd == "collect":
        cmd_collect(cfg, args)
    elif args.cmd == "report":
        cmd_report(cfg, args)
    elif args.cmd == "all":
        _universe(cfg)
        cmd_collect(cfg, args)
        cmd_prices(cfg, argparse.Namespace(tickers=None, full=False, check=False, max_minutes=None), quiet_errors=True)
        cmd_report(cfg, args)
    elif args.cmd == "scheduled":
        cmd_scheduled(cfg, args)
    elif args.cmd == "prices":
        cmd_prices(cfg, args)
    elif args.cmd == "health":
        cmd_health(cfg, args)
    elif args.cmd == "diagnose":
        cmd_diagnose(cfg, args)
    elif args.cmd == "amazon-login":
        cmd_amazon_login(cfg, args)
    elif args.cmd == "signals":
        cmd_signals(cfg, args)
    elif args.cmd == "edge":
        cmd_edge(cfg, args)
    elif args.cmd == "backfill":
        cmd_backfill(cfg, args)
    elif args.cmd == "compact":
        cmd_compact(cfg, args)


if __name__ == "__main__":
    main()
