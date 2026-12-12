"""Public-company universe: SEC's ticker list (U.S. exchanges) + TMX's issuer list (TSX, TSXV).

`run.bat universe` downloads both (again when older than schedule.universe_refresh_days),
writes <data_dir>/cache/universe/universe.csv, and keeps history in the sec_universe table
so delisted names stay known. The universe is used for two things only:
- filling in the exchange of a ticker in reference/contractor_map.csv,
- suggesting candidates for unmatched recipient names (never added automatically).
"""

from __future__ import annotations

import io
import json
import re
import time

import pandas as pd

from . import storage
from .config import Config
from .fetch import Fetcher, HostBlocked, MissingContact

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
TMX_LISTED_URL = "https://www.tsx.com/en/resource/571"   # "TSX & TSXV Listed Companies" (xlsx)
US_EXCHANGES = ("NYSE", "Nasdaq", "NYSE American", "CBOE")
COLUMNS = ["ticker", "exchange", "company", "country", "cik", "clean_name"]

_SUFFIXES = re.compile(
    r"[,.]?\s+(inc|incorporated|corp|corporation|co|company|ltd|limited|ltee|ltée|plc|holdings?|group|"
    r"international|intl|lp|llc|llp|sa|nv|ag|se|trust|fund|the)\.?$", re.IGNORECASE)


def clean_company_name(name: str) -> str:
    """'KRATOS DEFENSE & SECURITY SOLUTIONS, INC.' -> 'Kratos Defense & Security Solutions'."""
    name = re.sub(r"\s*/[A-Z]{2}/?$", "", str(name).strip())   # SEC state tags like '/DE/'
    name = re.sub(r"\s*\(.*?\)\s*$", "", name)
    prev = None
    while prev != name:
        prev = name
        name = _SUFFIXES.sub("", name).strip(" ,.")
    return name.title() if name.isupper() else name


def _folder(cfg: Config):
    return cfg.cache / "universe"


def _fresh(path, days: float) -> bool:
    return path.exists() and time.time() - path.stat().st_mtime < days * 86400


# SEC ----------------------------------------------------------------------------------
def parse_sec_tickers(text: str) -> pd.DataFrame:
    raw = json.loads(text)
    df = pd.DataFrame(raw["data"], columns=raw["fields"])
    df = df[df["exchange"].isin(US_EXCHANGES)].copy()
    return pd.DataFrame({"ticker": df["ticker"].astype(str).str.upper(), "exchange": df["exchange"],
                         "company": df["name"], "country": "US", "cik": df["cik"].astype("Int64")})


# TMX ----------------------------------------------------------------------------------
def _find_header_row(raw: pd.DataFrame) -> int | None:
    for i in range(min(len(raw), 30)):
        cells = [str(c).strip().lower() for c in raw.iloc[i].tolist()]
        if any("name" in c for c in cells) and any(("ticker" in c or "symbol" in c) for c in cells):
            return i
    return None


def _pick(cols: list[str], *needles: str) -> str | None:
    for n in needles:
        for c in cols:
            if n in c.lower():
                return c
    return None


def parse_tmx_listing(content: bytes) -> pd.DataFrame:
    """Every issuer in TMX's 'TSX & TSXV Listed Companies' workbook (any sheet layout).
    Same reader as retail-scrapper's universe.py; tickers are kept as TMX prints them."""
    rows = []
    sheets = pd.read_excel(io.BytesIO(content), sheet_name=None, header=None, dtype=str)
    for sheet_name, raw in sheets.items():
        h = _find_header_row(raw)
        if h is None:
            continue
        df = raw.iloc[h + 1:].copy()
        df.columns = [str(c).strip() for c in raw.iloc[h].tolist()]
        cols = list(df.columns)
        name_c, tick_c = _pick(cols, "company name", "issuer name", "name"), _pick(cols, "root ticker", "ticker", "symbol")
        exch_c = _pick(cols, "exchange")
        venture = "tsxv" in sheet_name.lower().replace(" ", "") or "venture" in sheet_name.lower()
        for _, r in df.iterrows():
            name, tick = r.get(name_c), r.get(tick_c)
            if not isinstance(name, str) or not isinstance(tick, str) or not name.strip() or not tick.strip():
                continue
            exch = str(r.get(exch_c) or "").upper() if exch_c else ""
            is_v = "V" in exch.replace("TSX", "").strip() or "VENTURE" in exch or (not exch and venture)
            rows.append({"ticker": tick.strip().upper(), "exchange": "TSXV" if is_v else "TSX",
                         "company": name.strip(), "country": "CA", "cik": None})
    out = pd.DataFrame(rows, columns=["ticker", "exchange", "company", "country", "cik"])
    return out.drop_duplicates(["ticker", "exchange"])


# Build ----------------------------------------------------------------------------------
def refresh(cfg: Config, fetcher: Fetcher, log=print, force: bool = False) -> pd.DataFrame:
    """Download the lists when due and rebuild universe.csv. A failed download keeps the
    previous file, so matching never loses its universe."""
    folder = _folder(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    days = float(cfg.get("schedule.universe_refresh_days", 30))
    sec_path, tmx_path = folder / "sec_tickers.json", folder / "tmx_listed.xlsx"
    for name, path, url in (("SEC", sec_path, SEC_TICKERS_URL), ("TMX", tmx_path, TMX_LISTED_URL)):
        if not force and _fresh(path, days):
            continue
        try:
            resp = fetcher.get(url, "universe")
        except (HostBlocked, MissingContact) as e:
            log(f"  {name} list: {e}")
            continue
        if resp.ok and len(resp.content) > 1000:
            storage.atomic_write_bytes(path, resp.content)
            log(f"  {name} company list downloaded ({len(resp.content):,} bytes)")
        else:
            log(f"  {name} company list: HTTP {resp.status or 'no answer'}; keeping the previous copy"
                + ("" if name == "SEC" else ". It can also be saved by hand from tsx.com > Listings > "
                   f"Current Market Statistics as {tmx_path}"))
    parts = []
    if sec_path.exists():
        try:
            parts.append(parse_sec_tickers(sec_path.read_text(encoding="utf-8")))
        except Exception as e:  # noqa: BLE001 - a layout change must not stop the run
            log(f"  could not read the SEC list ({e})")
    if tmx_path.exists():
        try:
            parts.append(parse_tmx_listing(tmx_path.read_bytes()))
        except Exception as e:  # noqa: BLE001
            log(f"  could not read the TMX list ({e})")
    if not parts:
        return load(cfg)
    uni = pd.concat(parts, ignore_index=True)
    uni["clean_name"] = uni["company"].map(clean_company_name)
    uni = uni[COLUMNS]
    storage.atomic_write_text(folder / "universe.csv", uni.to_csv(index=False))
    return uni


def load(cfg: Config) -> pd.DataFrame:
    path = _folder(cfg) / "universe.csv"
    if not path.exists():
        return pd.DataFrame(columns=COLUMNS)
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def run(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    from .matching import load_rules

    force = getattr(args, "cmd", "") == "universe"
    before = (_folder(cfg) / "sec_tickers.json").stat().st_mtime if (_folder(cfg) / "sec_tickers.json").exists() else 0
    fetcher = Fetcher(cfg, run_ts=run_ts, log=log)
    try:
        uni = refresh(cfg, fetcher, log, force)
    finally:
        fetcher.close()
    sec_path = _folder(cfg) / "sec_tickers.json"
    if sec_path.exists() and sec_path.stat().st_mtime != before:      # new download: keep history
        us = uni[uni["country"] == "US"]
        storage.append(cfg, "sec_universe", [
            {"cik": r.cik, "ticker": r.ticker, "name": r.company, "exchange": r.exchange, "source": "sec"}
            for r in us.itertuples()], run_ts)
    rules, problems = load_rules(cfg)
    known = set(uni["ticker"])
    missing = sorted({r.ticker for r in rules if not r.active_to and r.ticker not in known}) if len(uni) else []
    for p in problems:
        log(f"  contractor_map.csv: {p}")
    if missing:
        log(f"  contractor_map.csv tickers not in the current lists (delisted, renamed or a typo?): "
            f"{', '.join(missing[:40])}" + (" ..." if len(missing) > 40 else ""))
    note = (f"{(uni['country'] == 'US').sum():,} U.S. and {(uni['country'] == 'CA').sum():,} Canadian listings; "
            f"{len(rules)} patterns in contractor_map.csv")
    log("  " + note)
    return {"records_added": 0, "note": note}
