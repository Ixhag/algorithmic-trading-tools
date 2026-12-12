"""SEC EDGAR collector (`run.bat sec`): share counts and the filing index of every matched
U.S.-listed company. Index only; filing documents are not downloaded.

Every request carries "<SEC_CONTACT_NAME> <SEC_CONTACT_EMAIL>" as User-Agent and the
fetcher keeps to 5 requests a second (SEC allows 10).

Share counts: data.sec.gov/api/xbrl/companyconcept/CIK##########/dei/
EntityCommonStockSharesOutstanding.json. Every (end, val, form, filed, accn) row is stored,
nothing is pre-selected. The same `end` date appears in several filings, so summing all
values for a date double-counts: use the view `sec_shares_by_date`, which drops duplicate
(date, value) pairs first and then adds the distinct values (right for multi-class companies).

Filing index: data.sec.gov/submissions/CIK##########.json plus its `filings.files` overflow
pages: accession number, form, filing date, acceptanceDateTime (exact), 8-K item numbers
(1.01 material agreement, 2.02 results, 7.01 / 8.01 press releases), primary document URL.

Companies missing from SEC's current ticker list (delisted) are found through
reference/cik_overrides.csv: ticker,cik,active_from,active_to.

Optional add-ons (off by default, see sec_extras.py): sec.download_8k_text,
sec.subsidiaries (Exhibit 21) and sec.yahoo_shares_fallback.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone

from . import storage, universe
from .config import Config
from .fetch import Fetcher, HostBlocked
from .state import Deadline, load_state, save_state

SHARES_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/dei/EntityCommonStockSharesOutstanding.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
OVERFLOW_URL = "https://data.sec.gov/submissions/{name}"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
US_EXCHANGES = ("NYSE", "Nasdaq", "NYSE American", "CBOE")


def us_tickers(cfg: Config) -> list[str]:
    """Tickers of matched companies listed on a U.S. exchange (TSX-only names are left out)."""
    if not storage.has_table(cfg, "matches"):
        return []
    rows = storage.connect(cfg).execute(
        "SELECT ticker, max(exchange) FROM matches GROUP BY 1 ORDER BY 1").fetchall()
    uni = universe.load(cfg)
    listed = set(uni[uni["country"] == "US"]["ticker"]) if len(uni) else set()
    return [t for t, ex in rows if ex in US_EXCHANGES or t in listed or (not ex and "." not in t)]


def cik_map(cfg: Config) -> dict[str, int]:
    """ticker -> CIK from the universe, then reference/cik_overrides.csv (wins)."""
    out = {}
    uni = universe.load(cfg)
    for t, c in zip(uni["ticker"], uni["cik"]):
        if str(c).strip() not in ("", "nan", "<NA>"):
            out[t] = int(float(c))
    path = cfg.reference / "cik_overrides.csv"
    if path.exists():
        with open(path, encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                if (row.get("ticker") or "").strip() and (row.get("cik") or "").strip().isdigit():
                    out[row["ticker"].strip().upper()] = int(row["cik"])
    return out


def share_rows(data: dict, cik: int, ticker: str) -> list[dict]:
    rows = []
    for unit, items in (data.get("units") or {}).items():
        for it in items:
            rows.append({"cik": cik, "ticker": ticker, "period_end": it.get("end"), "val": it.get("val"),
                         "form": it.get("form"), "filed": it.get("filed"), "accn": it.get("accn"),
                         "fy": it.get("fy"), "fp": it.get("fp"), "frame": it.get("frame"), "source": "sec"})
    return rows


def filing_rows(block: dict, cik: int, ticker: str, start: str) -> list[dict]:
    """Rows from one `filings.recent`-shaped block (parallel arrays)."""
    rows = []
    n = len(block.get("accessionNumber") or [])
    def col(name, i):
        vals = block.get(name) or []
        return vals[i] if i < len(vals) else None
    for i in range(n):
        filed = col("filingDate", i) or ""
        if filed < start:
            continue
        acc, doc = col("accessionNumber", i), col("primaryDocument", i)
        rows.append({
            "cik": cik, "ticker": ticker, "accession": acc, "form": col("form", i), "filing_date": filed,
            "report_date": col("reportDate", i), "acceptance_datetime": col("acceptanceDateTime", i),
            "items": col("items", i), "primary_document": doc,
            "primary_doc_description": col("primaryDocDescription", i), "size": col("size", i),
            "url": ARCHIVE_URL.format(cik=cik, acc=str(acc).replace("-", ""), doc=doc) if acc and doc else None,
        })
    return rows


def _days_since(stamp: str | None) -> float:
    if not stamp:
        return 1e9
    then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - then).total_seconds() / 86400


def run(cfg: Config, args, log=print, run_ts: str = "", fetcher: Fetcher | None = None) -> dict:
    if not cfg.get("sec.enabled", True):
        return {"records_added": 0, "note": "disabled"}
    if not cfg.sec_user_agent:
        log("SEC needs SEC_CONTACT_NAME and SEC_CONTACT_EMAIL in .env (notepad .env). Skipped.")
        return {"records_added": 0, "note": "no SEC contact in .env"}
    tickers, ciks = us_tickers(cfg), cik_map(cfg)
    missing = [t for t in tickers if t not in ciks]
    st = load_state(cfg, "sec")
    st.setdefault("companies", {})
    start = str(cfg.get("backfill.start_date", "2019-01-01"))
    deadline = Deadline(float(cfg.get("sec.max_minutes", 20)))
    have_filings = storage.existing_ids(cfg, "sec_filings", "accession")
    have_shares = set()
    if storage.has_table(cfg, "sec_shares"):
        have_shares = {tuple(r) for r in storage.connect(cfg).execute(
            "SELECT cik, accn, period_end, val FROM sec_shares").fetchall()}
    own = fetcher is None
    f = fetcher or Fetcher(cfg, run_ts=run_ts, log=log)
    shares, filings, n_companies, added = [], [], 0, 0
    try:
        # Longest-unchecked companies first, so a short run still rotates through everyone.
        order = sorted((t for t in tickers if t in ciks),
                       key=lambda t: st["companies"].get(t, {}).get("filings_utc") or "")
        for ticker in order:
            if deadline.expired():
                break
            cik, rec = ciks[ticker], st["companies"].setdefault(ticker, {})
            if _days_since(rec.get("filings_utc")) >= float(cfg.get("sec.filings_refresh_days", 1)):
                data = f.get_json(SUBMISSIONS_URL.format(cik=cik), "sec")
                if data is not None:
                    blocks = [(data.get("filings") or {}).get("recent") or {}]
                    # Overflow pages hold older filings; fetch them once (first visit only).
                    if not rec.get("overflow_done"):
                        for extra in (data.get("filings") or {}).get("files") or []:
                            if (extra.get("filingTo") or "9999") < start:
                                continue
                            more = f.get_json(OVERFLOW_URL.format(name=extra["name"]), "sec")
                            if more:
                                blocks.append(more)
                        rec["overflow_done"] = True
                    for b in blocks:
                        for row in filing_rows(b, cik, ticker, start):
                            if row["accession"] not in have_filings:
                                have_filings.add(row["accession"])
                                filings.append(row)
                                added += 1
                    rec["filings_utc"] = storage.now_utc()
                    n_companies += 1
            if _days_since(rec.get("shares_utc")) >= float(cfg.get("sec.shares_refresh_days", 7)):
                resp = f.get(SHARES_URL.format(cik=cik), "sec")
                if resp.ok:
                    for row in share_rows(resp.json(), cik, ticker):
                        key = (cik, row["accn"], row["period_end"], float(row["val"]) if row["val"] is not None else None)
                        if key not in have_shares:
                            have_shares.add(key)
                            shares.append(row)
                            added += 1
                    rec["shares_utc"] = storage.now_utc()
                elif resp.status == 404:
                    rec["shares_utc"] = storage.now_utc()
                    rec["no_share_data"] = True          # no XBRL cover-page share count (listed in the report)
            if len(filings) + len(shares) > 20000:
                storage.append(cfg, "sec_filings", filings, run_ts)
                storage.append(cfg, "sec_shares", shares, run_ts)
                filings, shares = [], []
                save_state(cfg, "sec", st)
        storage.append(cfg, "sec_filings", filings, run_ts)
        storage.append(cfg, "sec_shares", shares, run_ts)
        filings, shares = [], []
        from . import sec_extras

        none = sorted(t for t, r in st["companies"].items() if r.get("no_share_data"))
        sec_extras.run_all(cfg, f, ciks, none, deadline, run_ts, log)
    except HostBlocked as e:
        log(f"  stopped for this run: {e}")
    finally:
        storage.append(cfg, "sec_filings", filings, run_ts)
        storage.append(cfg, "sec_shares", shares, run_ts)
        st["missing_cik"] = missing
        save_state(cfg, "sec", st)
        if own:
            f.close()
    note = (f"{n_companies} of {len(tickers)} companies refreshed"
            + (f"; no CIK for {len(missing)} ({', '.join(missing[:15])}{' ...' if len(missing) > 15 else ''}): "
               f"add them to reference\\cik_overrides.csv" if missing else ""))
    log("  " + note)
    return {"records_added": added, "note": note}
