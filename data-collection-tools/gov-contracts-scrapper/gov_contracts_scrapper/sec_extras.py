"""Optional SEC add-ons, each behind a flag in config.yaml (all off by default).

sec.download_8k_text       text of 8-Ks filed from one day before to five days after a
                           stored Department of War award of that company, kept compressed
                           under <data_dir>/cache/raw/sec_8k/<TICKER>/<accession>.txt.gz
sec.subsidiaries           Exhibit 21 (list of subsidiaries) of the latest 10-K, written to
                           reference/subsidiaries.csv; used only as suggestions for unmatched
                           recipients
sec.yahoo_shares_fallback  share counts from Yahoo Finance for companies SEC has none for

NOT yet run against the live sites: the Exhibit 21 file is found by its name inside the
filing folder (names vary between companies, so some will be missed), and Yahoo's endpoint
is unofficial. Everything here fails soft: a miss is logged and skipped.
"""

from __future__ import annotations

import csv
import html as htmllib
import re
import time

from . import rawcache, storage
from .config import Config
from .fetch import Fetcher
from .state import Deadline

FOLDER_INDEX = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json"
FOLDER_FILE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{name}"
YAHOO = "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{sym}"
_EX21 = re.compile(r"ex[-_ ]?21|exhibit[-_ ]?21|subsidiar", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_NOT_A_NAME = re.compile(r"^(name|subsidiar|jurisdiction|state|country|exhibit|list of|percent|ownership|page|\(?\d+\)?$)",
                         re.IGNORECASE)


def html_to_text(page: str) -> str:
    page = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", page, flags=re.IGNORECASE)
    page = re.sub(r"</(p|div|tr|td|th|li|h\d)>|<br\s*/?>", "\n", page, flags=re.IGNORECASE)
    text = htmllib.unescape(_TAG.sub(" ", page)).replace("\xa0", " ")
    return "\n".join(ln for ln in (re.sub(r"[ \t]+", " ", x).strip() for x in text.splitlines()) if ln)


def download_8k_text(cfg: Config, f: Fetcher, deadline: Deadline, log=print) -> int:
    if not (storage.has_table(cfg, "sec_filings") and storage.has_table(cfg, "us_dow_awards")):
        return 0
    rows = storage.connect(cfg).execute(
        "SELECT DISTINCT s.ticker, s.accession, s.url FROM sec_filings s JOIN matches m ON m.ticker = s.ticker AND "
        "m.source = 'dow' JOIN us_dow_awards a ON a.source_record_id = m.record_id WHERE s.form LIKE '8-K%' AND "
        "s.url IS NOT NULL AND CAST(s.filing_date AS DATE) BETWEEN CAST(a.list_date AS DATE) - 1 AND "
        "CAST(a.list_date AS DATE) + 5 ORDER BY s.accession DESC").fetchall()
    n = 0
    for ticker, accession, url in rows:
        key = f"{ticker}/{accession}.txt"
        if rawcache.exists(cfg, "sec_8k", key):
            continue
        if deadline.expired():
            break
        resp = f.get(url, "sec")
        if resp.ok:
            rawcache.put(cfg, "sec_8k", key, html_to_text(resp.text))
            n += 1
    if n:
        log(f"  {n} 8-K texts saved")
    return n


def parse_exhibit21(page: str) -> list[str]:
    """Subsidiary names from an Exhibit 21 page. Only lines that end like a company name
    (Inc, LLC, Ltd, Corp, GmbH ...) are kept, so jurisdictions and headings are dropped;
    subsidiaries without such an ending are missed."""
    names, seen = [], set()
    for line in html_to_text(page).splitlines():
        name = re.split(r"\s{2,}|\t|\.{3,}", line)[0].strip(" *•-–")
        # "Kratos Space & Missile Defense Systems, Inc. Delaware" -> cut a trailing place name after the suffix
        m = re.match(r"(.+?\b(?:Inc|LLC|L\.L\.C|Ltd|Limited|Corp|Corporation|Company|GmbH|S\.A|B\.V|Pty|LP|L\.P|PLC|ULC|AG|AB|SAS|Srl|KK)\.?,?)(\s|$)",
                     name, re.IGNORECASE)
        if not m:
            continue        # no company ending (Inc, LLC, GmbH ...): a place name or a heading, not a company
        name = m.group(1).strip(" ,")
        if 4 <= len(name) <= 120 and re.search(r"[A-Za-z]{3}", name) and not _NOT_A_NAME.match(name) \
                and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def subsidiaries(cfg: Config, f: Fetcher, ciks: dict[str, int], deadline: Deadline, log=print) -> int:
    if not storage.has_table(cfg, "sec_filings"):
        return 0
    path = cfg.reference / "subsidiaries.csv"
    have: dict[tuple, list] = {}
    if path.exists():
        with open(path, encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                have.setdefault((r["ticker"], r["accession"]), []).append(r)
    latest = storage.connect(cfg).execute(
        "SELECT ticker, arg_max(accession, filing_date) FROM sec_filings WHERE form IN ('10-K', '10-K405', '20-F', '40-F') "
        "GROUP BY 1").fetchall()
    done = {t for t, _ in have}
    added = 0
    for ticker, accession in latest:
        if (ticker, accession) in have or ticker not in ciks:
            continue
        if deadline.expired():
            break
        acc = accession.replace("-", "")
        index = f.get_json(FOLDER_INDEX.format(cik=ciks[ticker], acc=acc), "sec")
        items = ((index or {}).get("directory") or {}).get("item") or []
        name = next((i.get("name") for i in items if _EX21.search(i.get("name") or "")
                     and str(i.get("name")).lower().endswith((".htm", ".html", ".txt"))), None)
        if not name:
            have[(ticker, accession)] = []           # remembered as "looked, nothing found"
            continue
        resp = f.get(FOLDER_FILE.format(cik=ciks[ticker], acc=acc, name=name), "sec")
        subs = parse_exhibit21(resp.text) if resp.ok else []
        # A newer 10-K replaces the company's older list.
        for key in [k for k in have if k[0] == ticker]:
            del have[key]
        have[(ticker, accession)] = [{"ticker": ticker, "subsidiary": s, "accession": accession} for s in subs]
        added += len(subs)
        done.add(ticker)
    rows = [r for group in have.values() for r in group]
    if rows:
        path.parent.mkdir(parents=True, exist_ok=True)
        import io
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=["ticker", "subsidiary", "accession"], lineterminator="\r\n")
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: (r["ticker"], r["subsidiary"])))
        storage.atomic_write_text(path, buf.getvalue())
    if added:
        log(f"  {added} subsidiary names read from Exhibit 21 (reference\\subsidiaries.csv)")
    return added


def yahoo_shares(cfg: Config, f: Fetcher, tickers: list[str], ciks: dict[str, int], run_ts: str, log=print) -> int:
    rows = []
    for t in tickers:
        data = f.get_json(YAHOO.format(sym=t.replace(".", "-")), "yahoo", params={
            "type": "quarterlyOrdinarySharesNumber,annualOrdinarySharesNumber", "period1": 1514764800,
            "period2": int(time.time())})
        for series in ((data or {}).get("timeseries") or {}).get("result") or []:
            for key, items in series.items():
                if not key.endswith("OrdinarySharesNumber"):
                    continue
                for it in items or []:
                    val = ((it or {}).get("reportedValue") or {}).get("raw")
                    if val:
                        rows.append({"cik": ciks.get(t), "ticker": t, "period_end": it.get("asOfDate"), "val": val,
                                     "form": key, "accn": f"yahoo:{t}:{it.get('asOfDate')}", "source": "yahoo"})
    have = set()
    if storage.has_table(cfg, "sec_shares"):
        have = {r[0] for r in storage.connect(cfg).execute("SELECT accn FROM sec_shares WHERE source = 'yahoo'").fetchall()}
    rows = list({r["accn"]: r for r in rows if r["accn"] not in have}.values())
    storage.append(cfg, "sec_shares", rows, run_ts)
    if rows:
        log(f"  {len(rows)} share counts from Yahoo Finance for companies without SEC data")
    return len(rows)


def run_all(cfg: Config, f: Fetcher, ciks: dict[str, int], no_share_data: list[str], deadline: Deadline,
            run_ts: str, log=print) -> dict:
    out = {}
    for flag, fn in (("sec.download_8k_text", lambda: download_8k_text(cfg, f, deadline, log)),
                     ("sec.subsidiaries", lambda: subsidiaries(cfg, f, ciks, deadline, log)),
                     ("sec.yahoo_shares_fallback", lambda: yahoo_shares(cfg, f, no_share_data, ciks, run_ts, log))):
        if cfg.get(flag, False) and not deadline.expired():
            try:
                out[flag] = fn()
            except Exception as e:                # noqa: BLE001 - add-ons must never break the main SEC run
                log(f"  {flag}: {type(e).__name__}: {e}")
    return out
