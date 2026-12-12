"""Canadian federal contracts and grants (separate pipeline: `run.bat canada`).

All four sources are bulk CSV files. File addresses and column names were checked against
the live sites on 2026-11-15:

canadabuys_awards (table ca_canadabuys_awards), dataset a1acb126-9ce8-40a9-b889-5da2b1dd20cb
  canadabuys.canada.ca/opendata/pub/<FY>-awardNotice-avisAttribution.csv   current fiscal
  year, refreshed every morning; awardNoticeComplete-avisAttributionComplet.csv (2022-08-08
  onward) and 2012-2022-awardNoticeHistorical-avisAttributionHistorique.csv (270 MB).
contract_history (ca_contract_history), dataset 4fe645a1-ffcd-40c1-9385-2c771be956a4
  <FY>-contractHistory-contratsOctroyes.csv, one per fiscal year (PSPC contracts).
proactive_contracts (ca_proactive_contracts), dataset d8f85d91-7dec-4fd1-8055-483b77225d8b
  contracts.csv, every department's contracts over $10,000, about 650 MB, quarterly data.
grants (ca_grants), dataset 432527ab-7aac-45b5-81d6-7597107a7013
  grants.csv, grants and contributions, about 2.5 GB.

How a file is handled:
1. Downloaded only when the site's copy is newer (If-Modified-Since) and the source's
   refresh interval has passed, then converted to Parquet (every value kept as text) in
   <data_dir>/cache/raw/<table>/.
2. Read with DuckDB. The distinct vendor/recipient names are matched against
   reference/contractor_map.csv (CA patterns first, then US patterns).
3. Rows of matched names dated on/after backfill.start_date that are new OR changed since
   they were last stored (compared by a hash of the whole row) are appended with
   first_seen_utc. Nothing else is stored; the biggest unmatched names are counted.

CanadaBuys columns are looked up by name ("supplierLegalName-...-eng"), not position, so
both the layout before and after the March-April 2026 restructuring are read.
Amounts are in CAD unless the currency column says otherwise.
"""

from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, timezone

import duckdb

from .. import storage
from ..config import Config
from ..fetch import Fetcher, HostBlocked
from ..state import Deadline, load_state, save_state

CB = "https://canadabuys.canada.ca/opendata/pub/"
OPEN = "https://open.canada.ca/data/dataset/"
PROACTIVE_URL = OPEN + ("d8f85d91-7dec-4fd1-8055-483b77225d8b/resource/"
                        "fac950c0-00d5-4ec1-a4d3-9cbebf98a305/download/contracts.csv")
GRANTS_URL = OPEN + ("432527ab-7aac-45b5-81d6-7597107a7013/resource/"
                     "1d15a62f-5656-49ad-8c88-f40ce689d831/download/grants.csv")
MAX_UNMATCHED = 3000       # biggest unmatched names kept per file for the suggestions report


def fiscal_year(day: date) -> str:
    """Canadian federal fiscal year (April to March): 2026-11-15 -> '2026-2027'."""
    y = day.year if day.month >= 4 else day.year - 1
    return f"{y}-{y + 1}"


def fiscal_years(start: date, end: date) -> list[str]:
    a, b = int(fiscal_year(start)[:4]), int(fiscal_year(end)[:4])
    return [f"{y}-{y + 1}" for y in range(a, b + 1)]


# Column maps: schema column -> the start of the CSV column name (CanadaBuys), with the
# language suffix where a column exists in both languages.
_CB_COMMON = {
    "title_en": ("title-", "-eng"), "title_fr": ("title-", "-fra"),
    "reference_number": ("referenceNumber-", ""), "amendment_number": ("amendmentNumber-", ""),
    "procurement_number": ("procurementNumber-", ""), "solicitation_number": ("solicitationNumber-", ""),
    "contract_number": ("contractNumber-", ""), "published_date": ("publicationDate-", ""),
    "award_date": ("contractAwardDate-", ""), "notice_amount_cad": ("contractAmount-", ""),
    "value_cad": ("totalContractValue-", ""), "currency": ("contractCurrency-", ""),
    "instrument_type": ("instrumentType-", "-eng"), "gsin": ("gsin-", ""), "unspsc": ("unspsc", ""),
    "commodity_type": ("procurementCategory-", ""), "vendor_name": ("supplierLegalName-", "-eng"),
    "vendor_standardized_name": ("supplierStandardizedName-", "-eng"),
    "vendor_country": ("supplierAddressCountry-", "-eng"),
    "department_en": ("contractingEntityName-", "-eng"), "department_fr": ("contractingEntityName-", "-fra"),
}
_CB_STATUS = (("awardStatus-", "-eng"), ("contractStatus-", "-eng"))
_CB_DESCRIPTION = ("awardDescription-", "contractDescription-", "description")

PROACTIVE_MAP = {
    "reference_number": "reference_number", "procurement_number": "procurement_id",
    "vendor_name": "vendor_name", "award_date": "contract_date", "description_en": "description_en",
    "description_fr": "description_fr", "value_cad": "contract_value", "original_value_cad": "original_value",
    "amendment_value_cad": "amendment_value", "commodity_type": "commodity_type", "gsin": "commodity_code",
    "vendor_country": "country_of_vendor", "instrument_type": "instrument_type",
    "reporting_period": "reporting_period", "solicitation_number": "standing_offer_number",
}
GRANTS_MAP = {
    "reference_number": "ref_number", "amendment_number": "amendment_number", "amendment_date": "amendment_date",
    "agreement_type": "agreement_type", "recipient_legal_name": "recipient_legal_name",
    "recipient_operating_name": "recipient_operating_name",
    "recipient_business_number": "recipient_business_number", "recipient_country": "recipient_country",
    "recipient_province": "recipient_province", "program_en": "prog_name_en", "program_fr": "prog_name_fr",
    "title_en": "agreement_title_en", "title_fr": "agreement_title_fr", "description_en": "description_en",
    "description_fr": "description_fr", "value_cad": "agreement_value",
    "agreement_start_date": "agreement_start_date", "agreement_end_date": "agreement_end_date",
    "naics": "naics_identifier",
}


def _find(cols: list[str], start: str, end: str = "") -> str | None:
    return next((c for c in cols if c.startswith(start) and c.endswith(end)), None)


def canadabuys_map(cols: list[str]) -> dict[str, str]:
    """schema column -> CSV column, for whichever CanadaBuys layout the file has."""
    out = {k: _find(cols, a, b) for k, (a, b) in _CB_COMMON.items()}
    out["award_status"] = next((c for a, b in _CB_STATUS if (c := _find(cols, a, b))), None)
    for suffix, key in (("-eng", "description_en"), ("-fra", "description_fr")):
        out[key] = next((c for p in _CB_DESCRIPTION if (c := _find(cols, p, suffix))), None)
    return {k: v for k, v in out.items() if v}


SOURCES = {
    "canadabuys_awards": {"table": "ca_canadabuys_awards", "name": "vendor_name",
                          "parent": None, "date": "award_date", "refresh_days": 0},
    "contract_history": {"table": "ca_contract_history", "name": "vendor_name",
                         "parent": "vendor_standardized_name", "date": "award_date", "refresh_days": 1},
    "proactive_contracts": {"table": "ca_proactive_contracts", "name": "vendor_name",
                            "parent": None, "date": "award_date", "refresh_days": 7},
    "grants": {"table": "ca_grants", "name": "recipient_legal_name",
               "parent": "recipient_operating_name", "date": "agreement_start_date", "refresh_days": 14},
}


def files_for(source: str, cfg: Config, today: date) -> list[tuple[str, str]]:
    """(file name, url) list for a source, newest first."""
    start = date.fromisoformat(str(cfg.get("backfill.start_date", "2019-01-01")))
    if source == "canadabuys_awards":
        names = [f"{fiscal_year(today)}-awardNotice-avisAttribution.csv",
                 "awardNoticeComplete-avisAttributionComplet.csv"]
        if start < date(2022, 8, 8):
            names.append("2012-2022-awardNoticeHistorical-avisAttributionHistorique.csv")
        return [(n, CB + n) for n in names]
    if source == "contract_history":
        return [(n, CB + n) for n in (f"{fy}-contractHistory-contratsOctroyes.csv"
                                      for fy in reversed(fiscal_years(start, today)))]
    if source == "proactive_contracts":
        return [("contracts.csv", PROACTIVE_URL)]
    return [("grants.csv", GRANTS_URL)]


def _sql_str(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _q(col: str) -> str:
    return '"' + col.replace('"', '""') + '"'


def read_csv_sql(path) -> str:
    return (f"read_csv({_sql_str(path.as_posix())}, header=true, all_varchar=true, quote='\"', escape='\"', "
            f"ignore_errors=true, null_padding=true, strict_mode=false, parallel=false, max_line_size=20000000)")


def _split_org(title: str | None) -> tuple[str | None, str | None]:
    """'Accessibility Standards Canada | Normes d'accessibilité Canada' -> (en, fr)."""
    if not title:
        return None, None
    parts = [p.strip() for p in str(title).split(" | ")]
    return parts[0], (parts[1] if len(parts) > 1 else None)


class CanadaCollector:
    def __init__(self, cfg: Config, fetcher: Fetcher | None, run_ts: str, log=print, matcher=None):
        self.cfg, self.f, self.run_ts, self.log, self.matcher = cfg, fetcher, run_ts, log, matcher
        self.state = load_state(cfg, "canada")
        self.state.setdefault("files", {})        # "<source>/<file>" -> last_modified, checked_utc, rows
        self.added = 0
        self.notes: list[str] = []

    def path(self, source: str, name: str):
        """Where a download lands (gzip-compressed CSV, converted right after)."""
        return self.cfg.raw_cache / SOURCES[source]["table"] / (name + ".gz")

    def parquet_path(self, source: str, name: str):
        return self.cfg.raw_cache / SOURCES[source]["table"] / (name + ".parquet")

    def cached(self, source: str, name: str):
        """The file to read: a fresh download is first converted to Parquet (all values kept as
        text, exactly as in the CSV) and the CSV deleted. Reading the 2.5 GB grants file from
        compressed CSV took minutes and had to be done twice per refresh and per rematch;
        Parquet reads only the columns a query needs. None when nothing is cached."""
        gz, pq_path = self.path(source, name), self.parquet_path(source, name)
        if gz.exists():
            tmp = pq_path.with_name(pq_path.name + ".tmp")
            con = duckdb.connect()
            spill = self.cfg.cache / "tmp"
            spill.mkdir(parents=True, exist_ok=True)
            con.execute(f"SET temp_directory = {_sql_str(spill.as_posix())}")
            con.execute(f"COPY (SELECT * FROM {read_csv_sql(gz)}) TO {_sql_str(tmp.as_posix())} "
                        f"(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 200000)")
            os.replace(tmp, pq_path)
            gz.unlink()
        return pq_path if pq_path.exists() else None

    # Download --------------------------------------------------------------------------
    def fetch_file(self, source: str, name: str, url: str) -> bool:
        """Download when due and newer. True when a new copy was saved."""
        key = f"{source}/{name}"
        rec = self.state["files"].setdefault(key, {})
        path = self.path(source, name)
        every = float(self.cfg.get(f"canada.refresh_days.{source}", SOURCES[source]["refresh_days"]))
        have = path.exists() or self.parquet_path(source, name).exists()
        if have and rec.get("checked_utc"):
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(
                rec["checked_utc"].replace("Z", "+00:00"))).total_seconds() / 86400
            if age < every:
                return False
        resp = self.f.download(url, SOURCES[source]["table"], path,
                               if_modified_since=rec.get("last_modified") if have else None)
        if resp.status == 200:
            rec.update({"last_modified": resp.headers.get("Last-Modified"), "checked_utc": storage.now_utc()})
            size = path.stat().st_size
            self.cached(source, name)
            self.log(f"  {name}: downloaded ({size / 1e6:,.1f} MB compressed), stored as "
                     f"{self.parquet_path(source, name).stat().st_size / 1e6:,.1f} MB Parquet")
            return True
        if resp.status == 304:
            rec["checked_utc"] = storage.now_utc()
            return False
        self.log(f"  {name}: HTTP {resp.status or 'no answer'} {resp.note}")
        return False

    # One file -> rows --------------------------------------------------------------------
    def process_file(self, source: str, name: str) -> int:
        """Store the new or changed rows of matched vendors from one cached file."""
        if self.matcher is None:
            return 0
        path = self.cached(source, name)
        if path is None:
            return 0
        spec = SOURCES[source]
        table = spec["table"]
        con = duckdb.connect()
        src = f"read_parquet({_sql_str(path.as_posix())})"
        cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()]
        cmap = (canadabuys_map(cols) if source in ("canadabuys_awards", "contract_history")
                else {k: v for k, v in (PROACTIVE_MAP if source == "proactive_contracts" else GRANTS_MAP).items()
                      if v in cols})
        name_col, date_col = cmap.get(spec["name"]), cmap.get(spec["date"])
        parent_col = cmap.get(spec["parent"]) if spec["parent"] else None
        if not name_col:
            self.log(f"  {name}: the vendor column was not found. The file layout changed; columns: {cols[:8]}...")
            self.notes.append(f"{name}: LAYOUT CHANGED (no vendor column)")
            return 0
        start = str(self.cfg.get("backfill.start_date", "2019-01-01"))
        when = f"substr({_q(date_col)}, 1, 10) >= {_sql_str(start)}" if date_col else "true"
        value_col = cmap.get("value_cad")
        amount = f"try_cast({_q(value_col)} AS DOUBLE)" if value_col else "NULL"
        # 1. Which names in the file belong to a public company (any date)?
        name_cols = [c for c in (name_col, parent_col) if c]
        stats = con.execute(
            f"SELECT {', '.join(_q(c) for c in name_cols)}, count(*), sum({amount}), "
            f"max(substr({_q(date_col) if date_col else 'NULL'}, 1, 10)) FROM {src} WHERE {when} "
            f"GROUP BY {', '.join(str(i + 1) for i in range(len(name_cols)))}").fetchall()
        wanted, unmatched = set(), []
        for row in stats:
            names = [n for n in row[:len(name_cols)] if n]
            if any(self.matcher.match_name(n, None, "CA") for n in names):
                wanted.add(row[0])
            elif row[0]:
                unmatched.append((row[0], row[-3], row[-2] or 0.0, row[-1] or ""))
        for nm, n, total, last in sorted(unmatched, key=lambda u: -u[2])[:MAX_UNMATCHED]:
            rec = self.matcher.unmatched.setdefault((table, nm), {"count": 0, "total_amount": 0.0, "last_seen": ""})
            rec["count"] += n
            rec["total_amount"] += float(total)
            rec["last_seen"] = max(rec["last_seen"], last)
        if not wanted:
            return 0
        # 2. Pull only those rows.
        con.execute("CREATE TEMP TABLE wanted(name VARCHAR)")
        con.executemany("INSERT INTO wanted VALUES (?)", [(w,) for w in wanted if w is not None])
        df = con.execute(f"SELECT * FROM {src} WHERE {when} AND {_q(name_col)} IN (SELECT name FROM wanted)").df()
        have = storage.existing_ids(self.cfg, table, "row_hash")
        rows, seen_utc = [], storage.now_utc()
        for rec in df.to_dict("records"):
            raw = {k: (None if v is None or v != v else v) for k, v in rec.items()}
            row_hash = hashlib.sha1("\x1f".join("" if v is None else str(v) for v in raw.values()).encode()).hexdigest()[:24]
            if row_hash in have:
                continue
            have.add(row_hash)
            row = {k: raw.get(c) for k, c in cmap.items()}
            if "owner_org_title" in raw:
                row["department_en"], row["department_fr"] = _split_org(raw.get("owner_org_title"))
            row.update({"source": table, "row_hash": row_hash, "file_name": name, "first_seen_utc": seen_utc,
                        "source_record_id": f"{table}:{row.get('reference_number') or ''}:"
                                            f"{row.get('amendment_number') or '0'}:{row_hash[:10]}"})
            rows.append(row)
        stored, matches = [], []
        for row, match in self.matcher.match_rows(table, rows, name_field=spec["name"], date_field=spec["date"],
                                                  parent_field=spec["parent"], amount_field="value_cad"):
            stored.append(row)
            matches.append({"source": table, "record_id": row["source_record_id"], **match})
        storage.append(self.cfg, table, stored, self.run_ts)
        storage.append(self.cfg, "matches", matches, self.run_ts)
        self.state["files"].setdefault(f"{source}/{name}", {})["rows_stored"] = \
            self.state["files"][f"{source}/{name}"].get("rows_stored", 0) + len(stored)
        return len(stored)

    # One run -----------------------------------------------------------------------------
    def run(self, deadline: Deadline, only: list[str] | None = None) -> dict:
        today = date.today()
        wanted = [s for s in self.cfg.get("canada.sources", list(SOURCES)) if s in SOURCES and (not only or s in only)]
        for source in wanted:
            self.log(f"{source}:")
            n_source = 0
            try:
                for name, url in files_for(source, self.cfg, today):
                    if deadline.expired():
                        self.notes.append("time box reached")
                        break
                    if self.fetch_file(source, name, url):
                        n = self.process_file(source, name)
                        n_source += n
                        self.log(f"  {name}: {n} new or changed rows for public companies")
                    save_state(self.cfg, "canada", self.state)
            except HostBlocked as e:
                self.log(f"  stopped for this run: {e}")
            except duckdb.Error as e:
                self.log(f"  could not read the file: {e}")
                self.notes.append(f"{source}: read error")
            self.added += n_source
            self.notes.append(f"{source}: +{n_source}")
        save_state(self.cfg, "canada", self.state)
        return {"records_added": self.added, "note": "; ".join(self.notes)}


def collect(cfg: Config, fetcher: Fetcher, run_ts: str, log=print, max_minutes: float | None = None,
            matcher=None, only: list[str] | None = None) -> dict:
    minutes = max_minutes if max_minutes is not None else float(cfg.get("canada.max_minutes", 45))
    return CanadaCollector(cfg, fetcher, run_ts, log, matcher).run(Deadline(minutes), only)


def rematch(cfg: Config, matcher, run_ts: str, log=print) -> int:
    """Re-read every cached file against the current patterns (no downloads)."""
    col = CanadaCollector(cfg, None, run_ts, log, matcher)
    total = 0
    for source, spec in SOURCES.items():
        folder = cfg.raw_cache / spec["table"]
        names = sorted({p.name.rsplit(".", 1)[0] for p in folder.glob("*.csv.*")
                        if p.suffix in (".gz", ".parquet")}) if folder.exists() else []
        for name in names:
            try:
                total += col.process_file(source, name)
            except duckdb.Error as e:
                log(f"  {name}: could not read ({e})")
    save_state(cfg, "canada", col.state)
    return total
