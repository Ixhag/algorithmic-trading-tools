"""Which brands each listed company owns, from Wikidata (the free database behind Wikipedia).

Searching stores by company name misses most products: Estée Lauder sells as Clinique and
MAC, Procter & Gamble as Olay and Pantene. Wikidata records brand ownership, so one query
per exchange maps every listed company to its brands:

  company --"brand" (P1716)--> brand
  brand --"owned by" (P127) / "parent organization" (P749)--> company

Companies are matched by ticker on NYSE, Nasdaq, NYSE American, TSX and TSX Venture.
Results are cached for `universe.refresh_days`.

Wikidata is maintained by volunteers, so it has gaps and occasional stale entries (a brand
sold last year may still show its old owner). The watchlist therefore keeps its own
hand-checked brands; Wikidata brands are used for automatically found companies, and any
extra brands it knows for watchlist companies are listed in data/cache/brand_suggestions.csv
for you to review. Wrong brands can be blocked in reference/brand_exclusions.csv.
"""

from __future__ import annotations

import re
import time

import pandas as pd
import requests

from .config import CACHE, REFERENCE, Config

SPARQL_URL = "https://query.wikidata.org/sparql"
# Exchange label in Wikidata -> (our exchange name, ticker suffix)
EXCHANGES = {
    "New York Stock Exchange": ("NYSE", ""),
    "Nasdaq": ("NASDAQ", ""),
    "NYSE American": ("NYSE American", ""),
    "Toronto Stock Exchange": ("TSX", ".TO"),
    "TSX Venture Exchange": ("TSXV", ".V"),
}

QUERY = """
SELECT DISTINCT ?ticker ?companyLabel ?brandLabel WHERE {
  ?exchange rdfs:label "%s"@en .
  ?company p:P414 ?listing .
  ?listing ps:P414 ?exchange ; pq:P249 ?ticker .
  FILTER NOT EXISTS { ?listing pq:P582 ?ended . }
  { ?company wdt:P1716 ?brand } UNION { ?brand wdt:P127 ?company } UNION { ?brand wdt:P749 ?company }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" . }
}
"""

# Labels that name a corporate entity rather than something on a shelf
_NOT_A_BRAND = re.compile(r"\b(store|stores|foundation|bank|capital|holdings?|ventures|services|"
                          r"logistics|realty|properties|insurance|airlines?|pipeline)\b", re.IGNORECASE)
_ENTITY_SUFFIX = re.compile(r"[,.]?\s+(inc|incorporated|llc|ltd|limited|corp|corporation|co|company|"
                            r"gmbh|s\.?a\.?|plc|laboratories|labs|natural resources)\.?$", re.IGNORECASE)


def clean_brand(label: str) -> str | None:
    """'Clinique Laboratories, LLC' -> 'Clinique'; 'Aramis (fragrance)' -> 'Aramis'."""
    if not label or re.fullmatch(r"Q\d+", label):      # unlabeled Wikidata item
        return None
    name = re.sub(r"\s*\(.*?\)\s*", " ", label).strip()
    prev = None
    while prev != name:
        prev = name
        name = _ENTITY_SUFFIX.sub("", name).strip(" ,.")
    if len(name) < 2 or _NOT_A_BRAND.search(name):
        return None
    return name


def parse_sparql(data: dict, exchange_label: str) -> pd.DataFrame:
    exch, suffix = EXCHANGES[exchange_label]
    rows = []
    for b in (data or {}).get("results", {}).get("bindings", []):
        ticker = b.get("ticker", {}).get("value", "").strip().upper()
        brand = clean_brand(b.get("brandLabel", {}).get("value", ""))
        if not ticker or not brand:
            continue
        ticker = ticker.split(":")[-1]                     # "TSX:TOY" -> "TOY"
        rows.append({"ticker": ticker + suffix, "exchange": exch,
                     "company": b.get("companyLabel", {}).get("value", ""), "brand": brand})
    return pd.DataFrame(rows, columns=["ticker", "exchange", "company", "brand"]).drop_duplicates(["ticker", "brand"])


def fetch_wikidata_brands(cfg: Config, log=print) -> pd.DataFrame:
    """Brand list for every listed company, cached in data/cache/wikidata_brands.csv."""
    path = CACHE / "wikidata_brands.csv"
    from .universe import _fresh   # local import: universe imports this module

    if _fresh(path, cfg.refresh_days):
        return pd.read_csv(path, dtype=str).fillna("")
    parts = []
    for label in EXCHANGES:
        try:
            r = requests.get(SPARQL_URL, params={"query": QUERY % label, "format": "json"}, timeout=90,
                             headers={"User-Agent": "retail-scrapper/0.1 (personal research tool)",
                                      "Accept": "application/sparql-results+json"})
            r.raise_for_status()
            part = parse_sparql(r.json(), label)
            parts.append(part)
            log(f"Wikidata: {part['ticker'].nunique()} {label} companies with {len(part)} brands")
        except (requests.RequestException, ValueError) as e:
            log(f"Wikidata query for {label} failed ({e}); using the previous brand list if there is one.")
            if path.exists():
                return pd.read_csv(path, dtype=str).fillna("")
            return pd.DataFrame(columns=["ticker", "exchange", "company", "brand"])
        time.sleep(2)   # be gentle with the free public endpoint
    out = pd.concat(parts, ignore_index=True)
    out.to_csv(path, index=False)
    return out


def load_exclusions() -> set[tuple[str, str]]:
    """(ticker, brand) pairs to never use, from reference/brand_exclusions.csv."""
    path = REFERENCE / "brand_exclusions.csv"
    if not path.exists():
        return set()
    df = pd.read_csv(path, dtype=str).fillna("")
    return {(t.strip().upper(), b.strip().lower()) for t, b in zip(df["ticker"], df["brand"]) if t and b}
