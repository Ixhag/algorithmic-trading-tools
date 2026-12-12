"""Retailer collectors and the loop that runs them over the company universe.

Run order:
  1. Screening: companies found automatically (SEC/TMX/SEDAR lists) are searched on one
     store. Only those with matching products move on; the rest are skipped for
     screening.recheck_days. Results are saved, so screening resumes across runs.
  2. Collection, shelf first (collection.shelf_first), at every store in parallel:
       a. listing pages for every watchlist brand: price, rating, review count and stock
          for every product (the sales signal), written right away;
       b. product pages and new reviews for the products that need them, from a saved
          queue (data/cache/pending_<store>.json), watchlist first, oldest-queued first;
       c. the same two steps for automatically found companies, with the time left.
     Whatever the time budget doesn't reach stays queued and goes first next run.
"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.parse import urlparse

import pandas as pd

from ..config import CACHE, LOGS, Config
from ..fetch import Fetcher
from ..parsing import brand_matches
from ..progress import Status
from ..storage import append
from .amazon import Amazon, AmazonCA
from .base import Retailer, is_seller_brand
from .bestbuy import BestBuyCA, BestBuyUS
from .brandsites import BrandSites
from .generic import CanadianTire, Shoppers, Target
from .shopify import Shopify
from .specialty import Chewy, Costco, HomeDepot, Lowes, Sephora, SephoraCA, Ulta
from .walmart import Walmart

RETAILERS: dict[str, type[Retailer]] = {
    "amazon": Amazon,
    "amazon_ca": AmazonCA,
    "walmart": Walmart,
    "target": Target,
    "canadian_tire": CanadianTire,
    "shoppers": Shoppers,
    "bestbuy": BestBuyUS,
    "bestbuy_ca": BestBuyCA,
    "sephora": Sephora,
    "sephora_ca": SephoraCA,
    "ulta": Ulta,
    "homedepot": HomeDepot,
    "lowes": Lowes,
    "chewy": Chewy,
    "costco": Costco,
    "shopify": Shopify,
    "brandsites": BrandSites,
}


SAVE_EVERY = 60   # seconds between progress-file writes while reading product pages


def _load(name: str) -> dict:
    path = CACHE / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


_save_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def _save(name: str, data: dict) -> None:
    """Write a cache file. A shallow copy is taken first (atomic under the GIL), so other
    threads may keep adding entries while it is written. Compact JSON: the product-state
    files reach tens of MB on big stores and are rewritten often."""
    snapshot = dict(data)
    with _save_locks[name]:
        tmp = CACHE / (name + f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")
        tmp.replace(CACHE / name)


_listings_saved: dict[str, float] = {}


def _save_listings(rname: str, data: dict, force: bool = False) -> None:
    """The listings cache holds every product of every brand at a store (tens of MB on big
    stores). It used to be rewritten in full after every brand, 500+ times a run; now at most
    once every SAVE_EVERY seconds, and when a store finishes."""
    name = f"listings_{rname}.json"
    if force or time.time() - _listings_saved.get(name, 0.0) >= SAVE_EVERY:
        _save(name, data)
        _listings_saved[name] = time.time()


def _older_than(ts: str, days: int) -> bool:
    return datetime.fromisoformat(ts) < datetime.now() - timedelta(days=days)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def matches(brand: str, listing: dict) -> bool:
    return is_seller_brand(brand) or brand_matches(brand, listing.get("brand"), listing.get("title"))


def find_products(r: Retailer, brand: str, cfg: Config, all_pages: bool = False) -> list[dict]:
    """Listings that belong to the brand: the first search page (screening) or every page."""
    results = r.search_all(brand) if all_pages else r.search(brand)
    found = [x for x in results if matches(brand, x)]
    return found[: cfg.max_products_per_brand] if cfg.max_products_per_brand else found


def screen(universe: pd.DataFrame, fetcher: Fetcher, cfg: Config, run_ts: str, log=print) -> pd.DataFrame:
    """Keep watchlist rows plus automatically found brands that have products on the screening store."""
    if "screen" not in universe.columns:
        universe = universe.assign(screen="no")
    fixed = universe[universe["screen"] != "yes"]
    cand = universe[universe["screen"] == "yes"]
    if cand.empty:
        return fixed
    results = _load("screen.json")
    listings_name = f"listings_{cfg.screen_retailer}.json"
    listings = _load(listings_name)
    todo = [r for r in cand.itertuples()
            if f"{r.ticker}|{r.brand}" not in results or _older_than(results[f"{r.ticker}|{r.brand}"]["ts"], cfg.screen_recheck_days)]
    if cfg.screen_max_per_run:
        todo = todo[: cfg.screen_max_per_run]
    if todo:
        r = RETAILERS[cfg.screen_retailer](fetcher, cfg, run_ts)
        log(f"\n== screening {len(todo)} companies on {cfg.screen_retailer} "
            f"({len(cand) - len(todo)} already screened or waiting for next run) ==")
        for i, row in enumerate(todo, 1):
            key = f"{row.ticker}|{row.brand}"
            items = find_products(r, row.brand, cfg)
            blocked = bool(fetcher.log) and not fetcher.log[-1]["ok"]
            if blocked and not items:
                continue  # don't record a blocked search as "no products"; retry next run
            results[key] = {"ts": _now(), "found": len(items)}
            if items:
                listings[key] = {"ts": _now(), "items": items}
            if i % 25 == 0 or i == len(todo):
                _save("screen.json", results)
                _save(listings_name, listings)
                kept = sum(1 for k in results if results[k]["found"])
                log(f"  screened {i}/{len(todo)} this run; {kept} companies with products so far")
        _save("screen.json", results)
        _save(listings_name, listings)
    keep = cand[[results.get(f"{t}|{b}", {}).get("found", 0) > 0 for t, b in zip(cand["ticker"], cand["brand"])]]
    log(f"Active: {fixed['ticker'].nunique()} watchlist + {keep['ticker'].nunique()} screened companies")
    return pd.concat([fixed, keep], ignore_index=True)


# "loves" is Sephora's per-product favourites count, a popularity signal like Amazon's "bought".
# "oos_share" is the share of a product's sizes/colours that are sold out (brand-owned stores).
SHELF_FIELDS = ("title", "brand", "price", "list_price", "rating", "review_count", "in_stock", "bought_recently",
                "loves", "oos_share")


def needs_detail(item: dict, state: dict | None, cfg: Config, retailer: str = "") -> bool:
    """Visit the product page (and read its new reviews) only when something new may be there.

    `detail_min_new` (per store) batches the re-reads: a product whose rating count grew by
    fewer than that many waits, up to `detail_max_wait_days`, so a popular Amazon product that
    gains a rating or two every day costs one page read a week instead of seven a day. Nothing
    is lost: the listing page still records its price, rating and count every run, and the
    next read picks up every review since the last one."""
    if state is None or state.get("review_count") is None:
        return True                                   # never fully collected
    if item.get("review_count") is None or item.get("price") is None:
        return True                                   # the search page didn't show enough
    grew = item["review_count"] - state["review_count"]
    if grew > 0:
        if grew >= cfg.detail_min_new_for(retailer):
            return True                               # enough new reviews since last time
        if _older_than(state["detail_ts"], cfg.detail_max_wait_days):
            return True                               # a few new ones, and they've waited long enough
    return _older_than(state["detail_ts"], cfg.detail_refresh_days)   # periodic full refresh (UPC, rank)


def covered(items: list[dict], cfg: Config) -> set | None:
    """Products whose pages are worth reading: the most-reviewed ones that together hold
    `detail_coverage` of the brand's ratings at this store (None = all of them).

    Rating counts are very uneven: a few products hold most of a brand's ratings and a long
    tail holds a handful each, yet every one costs the same page reads. The tail still gets
    its price, rating, count and stock from the listing pages every run; it just isn't opened
    for review text and details."""
    if cfg.detail_coverage >= 1:
        return None
    ranked = sorted((x for x in items if (x.get("review_count") or 0) > 0),
                    key=lambda x: -x["review_count"])
    total = sum(x["review_count"] for x in ranked)
    keep, run = set(), 0
    for x in ranked:
        if len(keep) >= cfg.detail_min_products and run >= cfg.detail_coverage * total:
            break
        keep.add(x["product_id"])
        run += x["review_count"]
    return keep


def expected_new(item: dict, state: dict | None) -> int:
    """New ratings a product page read would bring: the whole count if never read."""
    count = item.get("review_count") or 0
    known = (state or {}).get("review_count")
    return max(0, count - known) if known is not None else count


def review_cutoff(state: dict | None, cfg: Config, retailer: str = "") -> str:
    """Read reviews back to a few days before this product was last read, or the store's
    history depth (`store_history_days`, else `history_days`) the first time."""
    if state and state.get("reviews_ts"):
        return (datetime.fromisoformat(state["reviews_ts"]) - timedelta(days=3)).strftime("%Y-%m-%d")
    return (datetime.now() - timedelta(days=cfg.history_days_for(retailer))).strftime("%Y-%m-%d")


def _prep(r: Retailer, item: dict, st: dict | None, cfg: Config) -> None:
    """Tell the collector what this product read is for."""
    r.cutoff = review_cutoff(st, cfg, getattr(r, "name", ""))
    known = (st or {}).get("review_count")
    count = item.get("review_count")
    r.want_reviews = known is None or count is None or count > known
    r.expected_new = (count - known) if (known is not None and count is not None and count > known) else None
    r.known_count = known


def read_detail(r: Retailer, u: dict, item: dict, base: dict, shelf: dict, states: dict, cfg: Config):
    """Read one product page (and its new reviews). Returns (row, reviews), or None if the page
    failed, or "not_brand" if the page shows another brand."""
    pid = item["product_id"]
    _prep(r, item, states.get(pid), cfg)
    prod, revs = r.product(item)
    if prod is None:
        return None
    if prod.get("brand") and not is_seller_brand(u["brand"]) and not brand_matches(u["brand"], prod["brand"], None):
        return "not_brand"
    # Reviews came straight from the store's review feed, without opening the product page:
    # the row is the listing's, and the page itself (UPC, Sephora loves, ...) stays due.
    feed_only = bool(prod.pop("_feed_only", False))
    row = {**shelf, **base, **{k: v for k, v in prod.items() if v is not None}, "source": "feed" if feed_only else "page"}
    old = states.get(pid) or {}
    count = row.get("review_count") if row.get("review_count") is not None else item.get("review_count")
    states[pid] = {"review_count": count if r.want_reviews or old.get("review_count") is None else old["review_count"],
                   "detail_ts": old.get("detail_ts", "2000-01-01T00:00:00") if feed_only else _now(),
                   "reviews_ts": _now() if r.want_reviews else old.get("reviews_ts", _now())}
    return row, [{**base, "product_id": pid, **rv} for rv in revs]


def shelf_job(rname: str, r: Retailer, u, listings: dict, cfg: Config, run_ts: str, states: dict):
    """All listing pages for one brand at one store. Returns (shelf rows, products that need
    their page read), each with the shelf row kept aside to fall back on."""
    key = f"{u['ticker']}|{u['brand']}"
    items = find_products(r, u["brand"], cfg, all_pages=True)
    if items:
        listings[rname][key] = {"ts": _now(), "items": items}
        _save_listings(rname, listings[rname])
    base = {"run_ts": run_ts, "retailer": rname, "ticker": u["ticker"], "brand": u["brand"]}
    rows, todo = [], []
    keep = covered(items, cfg)
    for item in items:
        pid = item["product_id"]
        st = states.get(pid)
        if st and st.get("not_brand"):
            continue
        shelf = {**base, **{k: item.get(k) for k in SHELF_FIELDS}, "product_id": pid,
                 "url": item.get("url"), "source": "search"}
        # Outside the coverage set a page is still read when the listing lacks the basics.
        in_scope = (keep is None or pid in keep or item.get("review_count") is None
                    or item.get("price") is None)
        if in_scope and needs_detail(item, st, cfg, rname):
            todo.append({"ticker": u["ticker"], "brand": u["brand"], "item": item, "shelf": shelf,
                         "queued": _now()})
        else:
            rows.append(shelf)
    return rows, todo


def store_job(rname: str, r: Retailer, u, listings: dict, cfg: Config, run_ts: str, states: dict | None = None):
    """Generator for one brand at one store. Yields ("product", (row, reviews)) per product.

    Every product the store lists for the brand is covered each run:
      - search pages (all of them) give price, rating and review count for every product;
      - the product page and its reviews are read only for products with new reviews,
        products never read before, or once every `detail_refresh_days`.
    """
    key = f"{u['ticker']}|{u['brand']}"
    states = states if states is not None else {}
    items = find_products(r, u["brand"], cfg, all_pages=True)
    yield "search", None
    if items:
        listings[rname][key] = {"ts": _now(), "items": items}
        _save(f"listings_{rname}.json", listings[rname])
    base = {"run_ts": run_ts, "retailer": rname, "ticker": u["ticker"], "brand": u["brand"]}
    detailed = 0
    for n, item in enumerate(items, 1):
        pid = item["product_id"]
        shelf = {k: item.get(k) for k in SHELF_FIELDS}
        st = states.get(pid)
        if not needs_detail(item, st, cfg, rname):
            yield "product", ({**base, **shelf, "product_id": pid, "url": item.get("url"), "source": "search"}, [])
            continue
        res = read_detail(r, u, item, base, shelf, states, cfg)
        if res is None:
            if item.get("price") is not None:   # page failed: keep the search-page snapshot
                yield "product", ({**base, **shelf, "product_id": pid, "url": item.get("url"), "source": "search"}, [])
            continue
        if res == "not_brand":   # search results sometimes include other brands
            continue
        row, revs = res
        detailed += 1
        yield "product", (row, revs)
        if detailed % 20 == 0:
            yield "state", None
    yield "state", None
    yield "done", (f"{u['ticker']:8} {str(u['brand'])[:26]:26} {rname:13} {len(items):5} products, "
                   f"{detailed} with new reviews or due for a full refresh")


def collect(universe: pd.DataFrame, cfg: Config, run_ts: str, retailers: list[str] | None = None,
            tickers: list[str] | None = None, log=print) -> dict:
    """Collect products and reviews for active companies, oldest-collected first.

    Stops starting new companies once collection.max_hours is used up; the next run
    continues with the companies that were collected longest ago, so over several runs
    everything is covered.
    """
    retailers = [r for r in (retailers or cfg.retailers) if r in RETAILERS]
    fetcher = Fetcher(cfg)
    totals = {"products": 0, "reviews": 0, "companies": 0, "skipped_for_time": 0}
    deadline = time.time() + cfg.max_hours * 3600 if cfg.max_hours else None
    log_written = [0]            # fetch-log entries already on disk
    status = Status(deadline=deadline, log_dir=LOGS,                # one-line console status; details to logs/
                    speeds_file=CACHE / "run_speeds.json").__enter__()
    try:
        if tickers:
            universe = universe[universe["ticker"].str.upper().isin([t.upper() for t in tickers])]
        else:
            universe = screen(universe, fetcher, cfg, run_ts, log)
        stores = {name: RETAILERS[name](fetcher, cfg, run_ts) for name in retailers}
        listings = {name: _load(f"listings_{name}.json") for name in retailers}
        last = _load("last_collected.json")
        # Watchlist companies always go first, so they are refreshed every
        # run; automatically found companies follow, oldest-collected first, and share
        # whatever time is left in the budget.
        if "priority" in universe.columns:
            priority = set(universe.loc[universe["priority"] == "yes", "ticker"])
        elif "screen" in universe.columns:
            priority = set(universe.loc[universe["screen"] != "yes", "ticker"])
        else:
            priority = set(universe["ticker"])
        order = sorted(universe["ticker"].unique(), key=lambda t: (t not in priority, last.get(t, "")))
        mode = "at the same time" if cfg.parallel_stores and len(stores) > 1 else "one after another"
        log(f"\n== collecting {len(order)} companies from {', '.join(retailers)} ({mode}) ==")
        lock = threading.Lock()
        buf = {"products": [], "reviews": []}
        log_written[0] = 0
        stores_done = {t: 0 for t in order}
        completed: list[str] = []
        status.companies(0, len(order))

        def flush(force: bool = False) -> None:
            """Write collected rows to disk (caller holds the lock)."""
            n_log = len(fetcher.log)
            if n_log - log_written[0] >= 2000:
                # The fetch log used to be written only when the run ended, so a multi-day
                # first pass that was interrupted lost all of it (and the scheduler, which
                # reads the last run from it, thought no run had happened).
                append("fetch_log", fetcher.log[log_written[0]:n_log], run_ts)
                log_written[0] = n_log
            if (force and buf["products"]) or len(buf["products"]) >= 500:
                append("products", buf["products"], run_ts)
                append("reviews", buf["reviews"], run_ts)
                totals["products"] += len(buf["products"])
                totals["reviews"] += len(buf["reviews"])
                buf["products"], buf["reviews"] = [], []
                _save("last_collected.json", last)

        def worker(rname: str, r: Retailer) -> None:
            """Works through every company at one store, paced only by that store's delay."""
            state_file = f"products_{rname}.json"
            states = _load(state_file)        # per product: review count and when it was last read
            for ci, ticker in enumerate(order, 1):
                status.update(rname, "companies", ci - 1, len(order))
                if deadline and time.time() > deadline:
                    log(f"  {rname}: time budget ({cfg.max_hours}h) used; stopping at company {ci}/{len(order)}")
                    break
                try:
                    for u in brand_rows.get(ticker, []):
                        for kind, payload in store_job(rname, r, u, listings, cfg, run_ts, states):
                            if kind == "product":
                                with lock:
                                    buf["products"].append(payload[0])
                                    buf["reviews"].extend(payload[1])
                                    flush()
                            elif kind == "state":
                                # Save rows first, then the progress marker, so an interrupted run
                                # never marks reviews as collected that weren't written.
                                with lock:
                                    flush(force=True)
                                _save(state_file, states)
                            elif kind == "done":
                                log(f"  [{ci}/{len(order)}] {payload}")
                            if deadline and time.time() > deadline:
                                break
                        if deadline and time.time() > deadline:
                            break
                except Exception as e:  # noqa: BLE001 - one bad page must not stop the store
                    log(f"  {rname}: error on {ticker}: {e!r}")
                if deadline and time.time() > deadline:
                    with lock:
                        flush(force=True)
                    _save(state_file, states)
                    log(f"  {rname}: time budget ({cfg.max_hours}h) used during {ticker}; it resumes there next run")
                    break
                with lock:
                    stores_done[ticker] += 1
                    if stores_done[ticker] == len(stores):   # every store has finished this company
                        status.companies(len(completed) + 1, len(order))
                        last[ticker] = _now()
                        completed.append(ticker)
            with lock:
                flush(force=True)
            _save(state_file, states)
            status.finish(rname)

        groups = [[t for t in order if t in priority], [t for t in order if t not in priority]]
        brand_rows = {t: [u for _, u in g.iterrows()] for t, g in universe.groupby("ticker")}
        names = {}
        for t, rows_t in brand_rows.items():
            first_row = rows_t[0] if rows_t else {}
            names[t] = str(first_row.get("company") or first_row.get("brand") or "")[:40]
        status.plan(order, names, len(stores))

        def emit(rows: list[dict], reviews: list[dict] | tuple = ()) -> None:
            with lock:
                buf["products"].extend(rows)
                buf["reviews"].extend(reviews)
                flush()

        def shelf_worker(rname: str, r: Retailer) -> None:
            """Shelf first: every brand's listing pages, then the queued product pages."""
            state_file, pend_file = f"products_{rname}.json", f"pending_{rname}.json"
            states = _load(state_file)    # per product: review count and when it was last read
            pending = _load(pend_file)    # product pages still to read, carried across runs
            held: dict[str, dict] = {}    # this run's shelf row for queued products, written if not read
            plock = threading.Lock()      # progress counter and saves, when sites are read side by side

            def out_of_time() -> bool:
                return bool(deadline) and time.time() > deadline

            last_save = [time.time()]

            def save() -> None:
                with lock:
                    flush(force=True)     # rows first, then progress, so nothing is marked done unwritten
                _save(state_file, states)
                _save(pend_file, pending)
                _save_listings(rname, listings[rname], force=True)
                last_save[0] = time.time()

            def save_if_due() -> None:
                # Progress files can be tens of MB, so they're written every SAVE_EVERY seconds
                # rather than every few pages; an interrupted run re-reads at most that much.
                if time.time() - last_save[0] >= SAVE_EVERY:
                    save()

            if getattr(r, "prefetch", None):
                r.prefetch(cfg.site_workers)      # e.g. every brand site's sitemaps, in parallel

            stopped = False
            multi = getattr(r, "multi_host", False)
            n_lanes = cfg.site_workers if multi else cfg.store_lanes
            for gi, group in enumerate(groups):
                shelf = "shelf" if gi == 0 else "shelf, found cos."
                listed = [0]

                def list_company(ticker: str, rr: Retailer) -> bool:
                    """a. One company's listing pages at this store. True = out of time."""
                    if out_of_time():
                        return True
                    queued_here = 0
                    try:
                        for u in brand_rows.get(ticker, []):
                            rows, todo = shelf_job(rname, rr, u, listings, cfg, run_ts, states)
                            queued_here += len(todo)
                            emit(rows)
                            for job in todo:
                                pid = job["item"]["product_id"]
                                prev = pending.get(pid, {})
                                job["queued"] = prev.get("queued", job["queued"])
                                job["fails"] = prev.get("fails", 0)
                                pending[pid] = job
                                held[pid] = job["shelf"]
                            log(f"  [shelf] {ticker:8} {str(u['brand'])[:26]:26} {rname:13} "
                                f"{len(rows) + len(todo):5} products, {len(todo)} queued for page and reviews")
                    except Exception as e:  # noqa: BLE001 - one bad page must not stop the store
                        log(f"  {rname}: error on {ticker}: {e!r}")
                    with lock:
                        stores_done[ticker] += 1
                        if stores_done[ticker] == len(stores):   # every store has this company's shelf
                            last[ticker] = _now()
                            completed.append(ticker)
                            status.companies(len(completed), len(order))
                    status.company_listed(ticker, rname, queued_here)
                    with plock:
                        listed[0] += 1
                        status.update(rname, shelf, listed[0], len(group))
                        save_if_due()
                    return False

                status.update(rname, shelf, 0, len(group))
                if n_lanes > 1 and len(group) > 2:
                    # Listing pages of several companies side by side. A single website stays
                    # within its own pacing (shared by every lane), so this overlaps one page's
                    # download with the next one's wait rather than asking any faster. The first
                    # company goes alone, so the brand-page list is downloaded only once.
                    stopped = list_company(group[0], r)
                    lane = threading.local()

                    def in_lane(ticker: str) -> bool:
                        if not hasattr(lane, "r"):
                            lane.r = type(r)(fetcher, cfg, run_ts)
                        return list_company(ticker, lane.r)

                    if not stopped:
                        with ThreadPoolExecutor(max_workers=min(n_lanes, len(group) - 1),
                                                thread_name_prefix=f"{rname}-list") as pool:
                            stopped = any(list(pool.map(in_lane, group[1:])))
                else:
                    for ticker in group:
                        if list_company(ticker, r):
                            stopped = True
                            break
                save()
                if stopped:
                    break
                # b. product pages, most new ratings first (a product never read counts all of
                # its ratings), so whatever time a run has goes to the pages that carry the most
                # reviews; each day in the queue adds a little so nothing waits forever.
                in_group = set(group)
                now = datetime.now()

                def weight(pid: str) -> float:
                    j = pending[pid]
                    waited = (now - datetime.fromisoformat(j["queued"])).total_seconds() / 86400
                    return -(expected_new(j["item"], states.get(pid)) + 10 * waited)

                queue = sorted((pid for pid, j in pending.items() if j["ticker"] in in_group), key=weight)
                if queue:
                    log(f"  {rname}: reading {len(queue)} product pages")
                pages = "pages" if gi == 0 else "pages, found cos."
                status.update(rname, pages, 0, len(queue))
                per_company: dict[str, int] = {}
                for pid in queue:
                    per_company[pending[pid]["ticker"]] = per_company.get(pending[pid]["ticker"], 0) + 1
                status.pages_planned(rname, per_company, group)
                done = [0]

                def read_one(pid: str, rr: Retailer) -> None:
                    job = pending[pid]
                    u = {"ticker": job["ticker"], "brand": job["brand"]}
                    base = {"run_ts": run_ts, "retailer": rname, "ticker": job["ticker"], "brand": job["brand"]}
                    try:
                        res = read_detail(rr, u, job["item"], base, job["shelf"], states, cfg)
                    except Exception as e:  # noqa: BLE001
                        log(f"  {rname}: error on product {pid}: {e!r}")
                        res = None
                    if res is None:
                        job["fails"] = job.get("fails", 0) + 1
                        if job["fails"] >= 3:          # give up until its listing changes again
                            pending.pop(pid, None)
                    else:
                        pending.pop(pid, None)
                        held.pop(pid, None)
                        if res == "not_brand":          # listing showed another brand's product
                            states[pid] = {"not_brand": True}
                        else:
                            emit([res[0]], res[1])
                    status.page_done(u["ticker"])
                    with plock:
                        done[0] += 1
                        n = done[0]
                        status.update(rname, pages, n, len(queue))
                        if n % 200 == 0:
                            log(f"  {rname}: {n}/{len(queue)} product pages read")
                        save_if_due()

                def run_queue(pids: list[str], rr: Retailer) -> bool:
                    for pid in pids:
                        if out_of_time():
                            return True
                        read_one(pid, rr)
                    return False

                if getattr(r, "multi_host", False) and cfg.site_workers > 1 and queue:
                    # A store made of many separate websites (brand sites, Shopify stores): each
                    # site is paced on its own, so the sites are read side by side, each by its
                    # own collector (a collector holds per-product settings while it reads).
                    by_host: dict[str, list[str]] = defaultdict(list)
                    for pid in queue:
                        by_host[urlparse(pending[pid]["item"].get("url") or "").netloc].append(pid)
                    lanes = sorted(by_host.values(), key=len, reverse=True)
                    with ThreadPoolExecutor(max_workers=min(cfg.site_workers, len(lanes)),
                                            thread_name_prefix=rname) as pool:
                        results = list(pool.map(lambda pids: run_queue(pids, type(r)(fetcher, cfg, run_ts)), lanes))
                    stopped = stopped or any(results)
                elif cfg.store_lanes > 1 and len(queue) > 1:
                    # One website: requests stay spaced by the site's own wait (the pacing is per
                    # site, shared by every lane), but one page can download while the next waits
                    # its turn, instead of the wait and the download adding up page after page.
                    n_lanes = min(cfg.store_lanes, len(queue))
                    lanes = [queue[i::n_lanes] for i in range(n_lanes)]
                    with ThreadPoolExecutor(max_workers=n_lanes, thread_name_prefix=rname) as pool:
                        results = list(pool.map(lambda pids: run_queue(pids, type(r)(fetcher, cfg, run_ts)), lanes))
                    stopped = stopped or any(results)
                else:
                    stopped = run_queue(queue, r) or stopped
                save()
                if stopped:
                    break
            if stopped:
                log(f"  {rname}: time budget ({cfg.max_hours}h) used; the rest continues next run")
            emit(list(held.values()))    # products not read this run keep this run's shelf snapshot
            save()
            status.finish(rname)
            if pending:
                log(f"  {rname}: {len(pending)} product pages queued for the next run")

        run_store = shelf_worker if cfg.shelf_first else worker
        if cfg.parallel_stores and len(stores) > 1:
            threads = [threading.Thread(target=run_store, args=(n, r), name=n) for n, r in stores.items()]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        else:
            for n, r in stores.items():
                run_store(n, r)
        with lock:
            flush(force=True)
        totals["companies"] = len(completed)
        totals["skipped_for_time"] = len(order) - len(completed)
        if totals["skipped_for_time"]:
            log(f"{totals['skipped_for_time']} companies not finished at every store; they go first next run.")
        for rname in retailers:
            ok = sum(1 for e in fetcher.log if e["retailer"] == rname and e["ok"])
            n = sum(1 for e in fetcher.log if e["retailer"] == rname)
            log(f"  {rname}: {ok}/{n} pages fetched OK")
    finally:
        status.__exit__(None, None, None)
        append("fetch_log", fetcher.log[log_written[0]:], run_ts)
        fetcher.close()
    return totals
