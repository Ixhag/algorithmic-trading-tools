"""Builds the list of companies and brands to track.

Sources:
  reference/watchlist.csv        hand-picked companies with real brand names (always included)
  reference/brand_overrides.csv  real brand names for any company found automatically
  SEC (EDGAR)                    every company listed on NYSE, Nasdaq, NYSE American and Cboe
  TMX                            every TSX and TSX Venture issuer (monthly list, free download)
  reference/sedar_companies.csv  anything your SEDAR+ scraper exports (flexible columns)

Modes (config.yaml -> universe.mode):
  watchlist  watchlist only
  consumer   + SEC companies in consumer-products industry codes + TSX/TSXV consumer sectors
  all        + every listed company, minus industries that cannot sell retail products
             (unless skip_non_product_industries is false)

Automatically found companies start with their cleaned company name as the brand and are
marked screen=yes: the collector checks one store first and only keeps the ones that
actually have products (see collectors.screen).

Output: data/cache/universe.csv with one row per (ticker, brand).
"""

from __future__ import annotations

import io
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

from .brands import fetch_wikidata_brands, load_exclusions
from .config import CACHE, REFERENCE, Config

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
TMX_LISTED_URL = "https://www.tsx.com/en/resource/571"   # "TSX & TSXV Listed Companies" (xlsx)

# SIC codes for companies whose products show up on retail shelves and sites.
CONSUMER_SIC_RANGES = [
    (2000, 2099),  # food and beverages
    (2300, 2399),  # apparel
    (2510, 2599),  # furniture
    (2670, 2679),  # converted paper (tissue, diapers)
    (2833, 2834),  # vitamins, OTC drugs
    (2840, 2844),  # soap, detergents, cosmetics
    (3021, 3021),  # rubber footwear
    (3140, 3149),  # footwear
    (3260, 3269),  # pottery, dinnerware
    (3420, 3429),  # cutlery, hand tools
    (3577, 3577),  # computer peripherals (keyboards, headsets)
    (3630, 3639),  # household appliances
    (3651, 3652),  # household audio and video
    (3911, 3915),  # jewelry
    (3940, 3949),  # toys, games, sporting goods
    (3990, 3999),  # misc. manufactured goods
    (5961, 5961),  # catalog and mail-order (online sellers)
]

# SIC codes that cannot have products on a retail site.
NON_PRODUCT_SIC_RANGES = [
    (1000, 1499),  # metal mining, coal, oil and gas extraction, quarrying
    (2911, 2911),  # petroleum refining
    (4000, 4799),  # railroads, trucking, shipping, airlines, pipelines
    (4900, 4999),  # electric, gas and water utilities
    (6000, 6799),  # banks, credit, brokers, insurance, real estate, REITs, funds, blank checks
]

# TMX sector names (matched case-insensitively as substrings)
TMX_NON_PRODUCT_SECTORS = ("mining", "oil & gas", "financial", "real estate", "utilities",
                           "etp", "cpc", "spac", "closed-end", "structured", "capital pool")
TMX_CONSUMER_SECTORS = ("consumer", "retail")

_SUFFIXES = re.compile(
    r"[,.]?\s+(inc|incorporated|corp|corporation|co|company|ltd|limited|ltee|ltée|plc|holdings?|group|"
    r"brands?|international|intl|lp|llc|sa|nv|ag|se|trust|fund)\.?$",
    re.IGNORECASE,
)


def clean_company_name(name: str) -> str:
    """'HAMILTON BEACH BRANDS HOLDING CO' -> 'Hamilton Beach'."""
    name = re.sub(r"\s*/[A-Z]{2}/?$", "", str(name).strip())  # SEC state tags like '/DE/'
    name = re.sub(r"\s*\(.*?\)\s*$", "", name)                  # '(The)' and similar
    prev = None
    while prev != name:
        prev = name
        name = _SUFFIXES.sub("", name).strip(" ,.")
    if name.isupper():
        name = name.title()
    return name


def _in(sic, ranges) -> bool:
    return sic is not None and any(lo <= sic <= hi for lo, hi in ranges)


def is_consumer_sic(sic: int | None) -> bool:
    return _in(sic, CONSUMER_SIC_RANGES)


def is_non_product_sic(sic: int | None) -> bool:
    return _in(sic, NON_PRODUCT_SIC_RANGES)


def _fresh(path: Path, days: int) -> bool:
    return path.exists() and datetime.fromtimestamp(path.stat().st_mtime) > datetime.now() - timedelta(days=days)


# ---- SEC --------------------------------------------------------------------
def _sec_get(url: str, user_agent: str) -> requests.Response:
    if not user_agent or "@" not in user_agent or "Your Name" in user_agent:
        raise SystemExit(
            "Set SEC_CONTACT_NAME and SEC_CONTACT_EMAIL in the .env file first. "
            "SEC blocks requests that don't identify themselves."
        )
    resp = requests.get(url, headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"}, timeout=30)
    if resp.status_code == 403:
        raise SystemExit(
            "SEC refused the request (403). SEC wants a real contact email in .env "
            "(SEC_CONTACT_EMAIL); placeholder addresses such as @example.com can be rejected."
        )
    resp.raise_for_status()
    return resp


def load_sec_tickers(cfg: Config) -> pd.DataFrame:
    path = CACHE / "sec_tickers.json"
    if not _fresh(path, cfg.refresh_days):
        path.write_text(_sec_get(SEC_TICKERS_URL, cfg.sec_user_agent).text, encoding="utf-8")
    raw = json.loads(path.read_text(encoding="utf-8"))
    df = pd.DataFrame(raw["data"], columns=raw["fields"])
    df = df[df["exchange"].isin(["NYSE", "Nasdaq", "NYSE American", "CBOE"])]
    # One row per company: keep the shortest ticker (the common shares, usually)
    df = df.assign(_len=df["ticker"].str.len()).sort_values("_len").drop_duplicates("cik")
    return df.drop(columns="_len")


def load_sic_codes(ciks: list[int], cfg: Config, log=print) -> dict[int, int | None]:
    """Industry code per company. Cached; only new companies are fetched (SEC allows 10 req/s)."""
    path = CACHE / "sic_codes.json"
    cache: dict[str, int | None] = json.loads(path.read_text()) if path.exists() else {}
    todo = [c for c in ciks if str(c) not in cache]
    if todo:
        log(f"Looking up industry codes for {len(todo)} SEC companies (one time, ~{len(todo) * 0.15 / 60:.0f} min)...")
    for i, cik in enumerate(todo, 1):
        try:
            data = _sec_get(SEC_SUBMISSIONS_URL.format(cik=cik), cfg.sec_user_agent).json()
            cache[str(cik)] = int(data["sic"]) if data.get("sic") else None
        except (requests.RequestException, ValueError):
            cache[str(cik)] = None
        if i % 250 == 0:
            path.write_text(json.dumps(cache))
            log(f"  {i}/{len(todo)}")
        time.sleep(0.12)
    path.write_text(json.dumps(cache))
    return {int(k): v for k, v in cache.items()}


def sec_companies(cfg: Config, log=print) -> pd.DataFrame:
    sec = load_sec_tickers(cfg)
    sics = load_sic_codes(sec["cik"].astype(int).tolist(), cfg, log=log)
    sec["sic"] = sec["cik"].astype(int).map(sics.get)
    if cfg.universe_mode == "consumer":
        sec = sec[sec["sic"].map(is_consumer_sic)]
    elif cfg.skip_non_product_industries:
        sec = sec[~sec["sic"].map(is_non_product_sic)]
    out = pd.DataFrame({
        "ticker": sec["ticker"], "exchange": sec["exchange"], "company": sec["name"],
        "country": "US", "brands": sec["name"].map(clean_company_name), "active": "yes",
    })
    log(f"SEC: {len(out)} companies kept")
    return out


# ---- TMX (TSX / TSXV) --------------------------------------------------------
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
    """Every issuer in TMX's 'TSX & TSXV Listed Companies' workbook (any sheet layout)."""
    rows = []
    sheets = pd.read_excel(io.BytesIO(content), sheet_name=None, header=None, dtype=str)
    for sheet_name, raw in sheets.items():
        h = _find_header_row(raw)
        if h is None:
            continue
        df = raw.iloc[h + 1:].copy()
        df.columns = [str(c).strip() for c in raw.iloc[h].tolist()]
        cols = list(df.columns)
        name_c = _pick(cols, "company name", "issuer name", "name")
        tick_c = _pick(cols, "root ticker", "ticker", "symbol")
        sect_c = _pick(cols, "sub-sector", "sub sector", "sector", "industry")
        exch_c = _pick(cols, "exchange")
        venture = "v" in sheet_name.lower() and "tsxv" in sheet_name.lower().replace(" ", "")
        for _, r in df.iterrows():
            name, tick = r.get(name_c), r.get(tick_c)
            if not isinstance(name, str) or not isinstance(tick, str) or not name.strip() or not tick.strip():
                continue
            exch = str(r.get(exch_c) or "").upper() if exch_c else ""
            is_v = "V" in exch.replace("TSX", "").strip() or "VENTURE" in exch or (not exch and venture)
            sector = str(r.get(sect_c) or "") if sect_c else ""
            if sect_c and "sector" in sect_c.lower() and "sub" in sect_c.lower():
                main = _pick(cols, "sector")
                if main and main != sect_c:
                    sector = f"{r.get(main) or ''} / {sector}"
            rows.append({"ticker": tick.strip().upper() + (".V" if is_v else ".TO"),
                         "exchange": "TSXV" if is_v else "TSX",
                         "company": name.strip(), "sector": sector})
    return pd.DataFrame(rows).drop_duplicates("ticker") if rows else pd.DataFrame(
        columns=["ticker", "exchange", "company", "sector"])


def tmx_companies(cfg: Config, log=print) -> pd.DataFrame:
    path = CACHE / "tmx_listed.xlsx"
    if not _fresh(path, cfg.refresh_days):
        try:
            r = requests.get(TMX_LISTED_URL, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            path.write_bytes(r.content)
        except requests.RequestException as e:
            if not path.exists():
                log(f"TMX list download failed ({e}); skipping TSX/TSXV. Download it by hand from "
                    "tsx.com > Listings > Current Market Statistics > 'TSX & TSXV Listed Companies' "
                    f"and save it as {path}")
                return pd.DataFrame()
    try:
        tmx = parse_tmx_listing(path.read_bytes())
    except Exception as e:  # noqa: BLE001 - a layout change shouldn't stop the whole run
        log(f"Could not read the TMX list ({e}); skipping TSX/TSXV.")
        return pd.DataFrame()
    sect = tmx["sector"].str.lower()
    if cfg.universe_mode == "consumer":
        tmx = tmx[sect.map(lambda s: any(k in s for k in TMX_CONSUMER_SECTORS))]
    elif cfg.skip_non_product_industries:
        tmx = tmx[~sect.map(lambda s: any(k in s for k in TMX_NON_PRODUCT_SECTORS))]
    out = pd.DataFrame({
        "ticker": tmx["ticker"], "exchange": tmx["exchange"], "company": tmx["company"],
        "country": "CA", "brands": tmx["company"].map(clean_company_name), "active": "yes",
    })
    log(f"TMX (TSX + TSXV): {len(out)} companies kept")
    return out


# ---- reference files ---------------------------------------------------------
def _read_ref(name: str) -> pd.DataFrame:
    path = REFERENCE / name
    cols = ["ticker", "exchange", "company", "country", "brands", "active", "notes"]
    if not path.exists():
        return pd.DataFrame(columns=cols)
    df = pd.read_csv(path, dtype=str).fillna("")
    # Accept other column names from scrapers: name/issuer -> company, symbol -> ticker
    ren = {}
    for c in df.columns:
        lc = c.strip().lower()
        if lc in ("name", "issuer", "issuer name", "issuer_name", "company name", "company_name"):
            ren[c] = "company"
        elif lc in ("symbol", "ticker symbol", "trading symbol"):
            ren[c] = "ticker"
        elif lc in ("brand", "brand names"):
            ren[c] = "brands"
    df = df.rename(columns=ren)
    for c in cols:
        if c not in df.columns:
            df[c] = ""
    df["brands"] = df.apply(lambda r: r["brands"] or clean_company_name(r["company"]), axis=1)
    df["active"] = df["active"].replace("", "yes")
    return df[df["ticker"].str.strip() != ""]


def _explode_brands(df: pd.DataFrame, source: str) -> pd.DataFrame:
    cols = ["ticker", "exchange", "company", "country", "brand", "source"]
    rows = []
    for _, r in df.iterrows():
        if str(r.get("active", "yes")).strip().lower() in {"no", "n", "false", "0"}:
            continue
        for brand in str(r["brands"]).split("|"):
            brand = brand.strip()
            if len(brand) >= 2:
                rows.append({"ticker": str(r["ticker"]).strip(), "exchange": r.get("exchange", ""),
                             "company": r["company"], "country": r.get("country", ""),
                             "brand": brand, "source": source})
    return pd.DataFrame(rows, columns=cols)


PRIORITY = {"watchlist": 0, "override": 1, "sedar": 2, "tmx": 3, "sec": 4}


def add_wikidata_brands(uni: pd.DataFrame, wiki: pd.DataFrame, log=print) -> pd.DataFrame:
    """Give automatically found companies their real brands; suggest extras for curated ones."""
    if wiki.empty:
        return uni
    wiki = wiki.assign(ticker=wiki["ticker"].str.upper())
    curated = set(uni.loc[uni["source"].isin(["watchlist", "override"]), "ticker"].str.upper())
    auto = uni[~uni["source"].isin(["watchlist", "override"])].drop_duplicates("ticker").copy()
    auto["_t"] = auto["ticker"].str.upper()
    extra = auto.drop(columns="brand").merge(wiki[["ticker", "brand"]].rename(columns={"ticker": "_t"}), on="_t")
    extra = extra[uni.columns]
    # Curated companies keep their hand-checked brands; Wikidata's extras go to a review file.
    have = {(t.upper(), b.lower()) for t, b in zip(uni["ticker"], uni["brand"])}
    sugg = wiki[wiki["ticker"].isin(curated)]
    sugg = sugg[[(t, b.lower()) not in have for t, b in zip(sugg["ticker"], sugg["brand"])]]
    sugg.to_csv(CACHE / "brand_suggestions.csv", index=False)
    if not sugg.empty:
        log(f"Wikidata lists {len(sugg)} more brands for watchlist companies; review them in "
            "data/cache/brand_suggestions.csv and add any that belong to reference/watchlist.csv")
    log(f"Wikidata added {len(extra)} brands to {extra['ticker'].nunique()} automatically found companies")
    return pd.concat([uni, extra], ignore_index=True)


def build_universe(cfg: Config, log=print) -> pd.DataFrame:
    parts = [_explode_brands(_read_ref("watchlist.csv"), "watchlist")]
    if cfg.universe_mode in ("consumer", "all"):
        parts.append(_explode_brands(_read_ref("brand_overrides.csv"), "override"))
        parts.append(_explode_brands(_read_ref("sedar_companies.csv"), "sedar"))
        parts.append(_explode_brands(_read_ref("canada_companies.csv"), "sedar"))  # older file name
        parts.append(_explode_brands(tmx_companies(cfg, log), "tmx"))
        parts.append(_explode_brands(sec_companies(cfg, log), "sec"))

    uni = pd.concat([p for p in parts if not p.empty], ignore_index=True)
    uni["prio"] = uni["source"].map(PRIORITY)
    # Each ticker comes from its highest-priority source only.
    best = uni.groupby("ticker")["prio"].transform("min")
    uni = uni[uni["prio"] == best]
    # Dual-listed companies (e.g. on NYSE and TSX) appear twice: keep one listing per company name.
    uni["key"] = uni["company"].map(lambda n: clean_company_name(n).lower())
    first_ticker = uni.sort_values("prio").groupby("key")["ticker"].transform("first")
    uni = uni[uni["ticker"] == first_ticker]
    uni["screen"] = uni["source"].isin(["sec", "tmx", "sedar"]).map({True: "yes", False: "no"})
    # Watchlist companies are collected first in every run; everyone else shares the remaining time.
    uni["priority"] = (uni["source"] == "watchlist").map({True: "yes", False: "no"})
    uni = uni.drop(columns=["prio", "key"])
    if cfg.universe_mode in ("consumer", "all"):
        uni = add_wikidata_brands(uni, fetch_wikidata_brands(cfg, log), log)
    excluded = load_exclusions()
    if excluded:
        uni = uni[[(t.upper(), b.lower()) not in excluded for t, b in zip(uni["ticker"], uni["brand"])]]
    uni = uni.drop_duplicates(["ticker", "brand"]).reset_index(drop=True)
    uni.to_csv(CACHE / "universe.csv", index=False)
    n_screen = uni.loc[uni["screen"] == "yes", "ticker"].nunique()
    log(f"Universe: {uni['ticker'].nunique()} companies, {len(uni)} brands "
        f"({n_screen} to be screened for products) -> data/cache/universe.csv")
    return uni
