"""History backfill from the Internet Archive's Wayback Machine.

  run.bat backfill [--months 24] [--top 10] [--tickers HBB,SN] [--retailers amazon] [--max-hours 8]

The collector only knows a product's rating count from the day it first saw it. The Wayback
Machine holds dated copies of many product pages, and each copy shows what the page showed
that day: rating, rating count, price and, on Amazon, the "N+ bought in past month" badge and
sales rank. This reads one archived copy per month for each brand's most-reviewed products and
stores them as ordinary product snapshots dated when the copy was made (source = "wayback"),
so the monthly signal panel gets a past to compare against.

How it behaves:
  - It talks only to web.archive.org (its public CDX index and archived pages), with plain
    requests, one at a time, a pause between them, and it backs off when asked to.
  - One index request per product lists the months that have a copy; products with none cost
    nothing more. Coverage is best for popular Amazon products and thin for most others.
  - Resumable: data/cache/wayback_done.json records what has been read.
  - Archived copies that are bot-check pages or have no rating count are skipped.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import requests

from .config import CACHE, Config
from .storage import append, connect, has_table

CDX = "https://web.archive.org/cdx/search/cdx"
UA = "retail-scrapper history backfill (personal research; one request at a time)"
DONE_FILE = CACHE / "wayback_done.json"
PAUSE = 1.5                 # seconds between requests to the archive
MIN_LENGTH = 15000          # archived copies smaller than this (compressed bytes) are bot-check pages


def _parser(retailer: str):
    """Function that turns an archived product page of this store into a product row."""
    from .collectors import amazon, walmart
    from .collectors.generic import ld_product_row, parse_target_product
    from .collectors.specialty import parse_sephora_product

    def json_ld(html: str) -> dict:
        row = ld_product_row(html)
        row.pop("_sku", None)
        row.pop("_ld_reviews", None)
        return row

    def sephora(html: str) -> dict:
        row = parse_sephora_product(html)
        return row if row.get("title") else json_ld(html)

    return {"amazon": amazon.parse_product, "amazon_ca": amazon.parse_product, "walmart": walmart.parse_product,
            "target": parse_target_product, "sephora": sephora, "sephora_ca": sephora}.get(retailer, json_ld)


def top_products(con, top: int, tickers: list[str] | None, retailers: list[str] | None) -> list[dict]:
    """Each brand's most-reviewed products at each store, from their latest live snapshot."""
    where = ["url IS NOT NULL", "review_count IS NOT NULL", "coalesce(source, '') <> 'wayback'"]
    args: list = []
    if tickers:
        where.append("upper(ticker) IN (" + ",".join("?" for _ in tickers) + ")")
        args += [t.upper() for t in tickers]
    if retailers:
        where.append("retailer IN (" + ",".join("?" for _ in retailers) + ")")
        args += retailers
    df = con.execute(f"""
        WITH latest AS (
            SELECT ticker, brand, retailer, product_id, url, review_count,
                   row_number() OVER (PARTITION BY retailer, product_id ORDER BY run_ts DESC) AS rn
            FROM products WHERE {' AND '.join(where)}),
        ranked AS (
            SELECT *, row_number() OVER (PARTITION BY ticker, brand, retailer ORDER BY review_count DESC) AS pos
            FROM latest WHERE rn = 1)
        SELECT ticker, brand, retailer, product_id, url, review_count FROM ranked WHERE pos <= ?
        ORDER BY review_count DESC
    """, args + [top]).df()
    return df.to_dict("records")


class Archive:
    """Paced access to web.archive.org."""

    def __init__(self, session=None, pause: float = PAUSE, sleep=time.sleep):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA})
        self.pause, self.sleep = pause, sleep
        self.fails = 0

    def _get(self, url: str, params: dict | None = None):
        self.sleep(self.pause)
        try:
            r = self.s.get(url, params=params, timeout=60)
        except requests.RequestException:
            self.fails += 1
            return None
        if r.status_code in (429, 503):                 # asked to slow down: wait, then carry on
            self.fails += 1
            wait = r.headers.get("Retry-After", "")
            self.sleep(min(float(wait) if wait.isdigit() else 60.0, 300.0))
            return None
        if r.status_code != 200:
            return None
        self.fails = 0
        return r

    def months(self, url: str, since: str) -> list[tuple[str, str]]:
        """(timestamp, original url) of one good archived copy per month since YYYYMM."""
        bare = url.split("://", 1)[-1].split("?")[0].rstrip("/")
        r = self._get(CDX, {"url": bare, "output": "json", "from": since, "filter": "statuscode:200",
                            "collapse": "timestamp:8", "fl": "timestamp,original,length"})
        if r is None:
            return []
        try:
            rows = r.json()[1:]
        except ValueError:
            return []
        best: dict[str, tuple[str, str]] = {}
        for ts, original, length in rows:
            if str(length).isdigit() and int(length) < MIN_LENGTH:
                continue
            best.setdefault(ts[:6], (ts, original))      # the month's first full-size copy
        return [best[m] for m in sorted(best)]

    def page(self, ts: str, original: str) -> str | None:
        """The archived page as the site sent it (id_ = no Wayback toolbar or link rewriting)."""
        r = self._get(f"https://web.archive.org/web/{ts}id_/{original}")
        return r.text if r is not None else None


def backfill(cfg: Config, months: int | None = None, top: int | None = None, tickers: list[str] | None = None,
             retailers: list[str] | None = None, max_hours: float = 0, archive: Archive | None = None,
             log=print) -> dict:
    if not has_table("products"):
        raise SystemExit("Nothing collected yet: run `run.bat collect` first, so the backfill knows which products to look up.")
    months = months or cfg.backfill_months
    top = top or cfg.backfill_top_products
    retailers = retailers or ["amazon"]
    archive = archive or Archive()
    done = json.loads(DONE_FILE.read_text(encoding="utf-8")) if DONE_FILE.exists() else {}
    products = top_products(connect(), top, tickers, retailers)
    since = (datetime.now() - timedelta(days=31 * months)).strftime("%Y%m")
    deadline = time.time() + max_hours * 3600 if max_hours else None
    totals = {"products": 0, "snapshots": 0, "skipped": 0}
    rows: list[dict] = []
    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def save() -> None:
        if rows:
            # One file per backfill batch; each row keeps its own (historical) timestamp.
            append("products", list(rows), run_ts)
            rows.clear()
        DONE_FILE.write_text(json.dumps(done, separators=(",", ":")), encoding="utf-8")

    log(f"Backfill: {len(products)} products at {', '.join(retailers)}, back to {since[:4]}-{since[4:]}")
    for n, p in enumerate(products, 1):
        if deadline and time.time() > deadline:
            log("  time budget used; run the command again to continue")
            break
        if archive.fails >= 5:
            log("  the archive refused 5 requests in a row; stopping. Run the command again later.")
            break
        key = f"{p['retailer']}|{p['product_id']}"
        state = done.setdefault(key, {"listed": None, "read": []})
        if state["listed"] == since and not state.get("left"):
            continue                                     # fully read on an earlier run
        copies = archive.months(p["url"], since)
        if archive.fails:
            continue                                     # index unavailable: try again next run
        parse = _parser(p["retailer"])
        left = 0
        for ts, original in copies:
            if ts in state["read"]:
                continue
            if (deadline and time.time() > deadline) or archive.fails >= 5:
                left += 1
                continue
            html = archive.page(ts, original)
            if html is None:
                left += 1
                continue
            state["read"].append(ts)
            row = {k: v for k, v in parse(html).items() if v is not None}
            if row.get("review_count") is None:
                totals["skipped"] += 1
                continue
            rows.append({**row, "run_ts": f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}T{ts[8:10]}:{ts[10:12]}:{ts[12:14]}Z",
                         "retailer": p["retailer"], "ticker": p["ticker"], "brand": p["brand"],
                         "product_id": p["product_id"], "url": p["url"], "source": "wayback"})
            totals["snapshots"] += 1
        state["listed"], state["left"] = since, left
        totals["products"] += 1
        if n % 10 == 0:
            save()
            log(f"  {n}/{len(products)} products, {totals['snapshots']} past snapshots saved")
    save()
    return totals
