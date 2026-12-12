"""Matches award recipients to public companies with reference/contractor_map.csv.

contractor_map.csv columns:
  country      US or CA: which rule list the pattern belongs to. U.S. sources use the US
               rules; Canadian sources try the CA rules first, then the US rules (many
               Canadian awards go to U.S. companies and their Canadian subsidiaries).
  pattern      a regular expression matched (case-insensitive) against the awardee /
               vendor / recipient name, and the parent recipient name where a source has one
  ticker, exchange, company
  active_from, active_to   YYYY-MM-DD (or YYYY-MM); awards dated outside the window are not
               mapped (listings, acquisitions)
  notes

Only matched awards are stored. Unmatched names are counted, and the biggest ones are
written to reports\\us\\unmatched\\unmatched_recipients.md / reports\\canada\\unmatched\\unmatched_recipients.md with the closest public
company as a SUGGESTION. Nothing is ever added to the map automatically: add a line to
contractor_map.csv, then `run.bat rematch` re-reads the cached raw data.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass

from . import storage, universe
from .config import Config

MAP_COLUMNS = ["country", "pattern", "ticker", "exchange", "company", "active_from", "active_to", "notes"]
CANADA_SOURCES_PREFIX = "ca_"


@dataclass
class Rule:
    country: str
    pattern: str
    regex: re.Pattern
    ticker: str
    exchange: str
    company: str
    active_from: str
    active_to: str

    def active_on(self, day: str | None) -> bool:
        day = (day or "")[:10]
        if not day:
            return True
        if self.active_from and day < self.active_from:
            return False
        # "2022-09" as active_to covers the whole month.
        return not (self.active_to and day[:len(self.active_to)] > self.active_to)


def load_rules(cfg: Config) -> tuple[list[Rule], list[str]]:
    """(rules, problems found in the file)."""
    path = cfg.reference / "contractor_map.csv"
    rules, problems = [], []
    if not path.exists():
        return rules, [f"{path} does not exist"]
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for n, row in enumerate(csv.DictReader(fh), start=2):
            row = {k: (v or "").strip() for k, v in row.items() if k}
            if not row.get("pattern") or row["pattern"].startswith("#") or row.get("country", "").startswith("#"):
                continue
            if not row.get("ticker"):
                problems.append(f"line {n}: no ticker for pattern {row['pattern']!r}")
                continue
            try:
                regex = re.compile(row["pattern"], re.IGNORECASE)
            except re.error as e:
                problems.append(f"line {n}: bad pattern {row['pattern']!r} ({e})")
                continue
            rules.append(Rule((row.get("country") or "US").upper(), row["pattern"], regex, row["ticker"].upper(),
                              row.get("exchange", ""), row.get("company", ""), row.get("active_from", ""),
                              row.get("active_to", "")))
    return rules, problems


def country_of(source: str) -> str:
    return "CA" if source.startswith(CANADA_SOURCES_PREFIX) else "US"


class Matcher:
    def __init__(self, cfg: Config, log=print):
        self.cfg = cfg
        self.rules, self.problems = load_rules(cfg)
        for p in self.problems:
            log(f"  contractor_map.csv: {p}")
        uni = universe.load(cfg)
        self._exchange = dict(zip(uni["ticker"], uni["exchange"])) if len(uni) else {}
        self._by_country = {"US": [r for r in self.rules if r.country == "US"],
                            "CA": [r for r in self.rules if r.country == "CA"]}
        self._by_country["CA"] = self._by_country["CA"] + self._by_country["US"]
        self._cache: dict[tuple, Rule | None] = {}
        self.unmatched: dict[tuple[str, str], dict] = {}     # (source, name) -> count, total, last_seen

    def match_name(self, name: str | None, day: str | None = None, country: str = "US") -> Rule | None:
        if not name:
            return None
        key = (name, (day or "")[:10], country)
        if key not in self._cache:
            self._cache[key] = next((r for r in self._by_country.get(country, [])
                                     if r.regex.search(name) and r.active_on(day)), None)
        return self._cache[key]

    def match_rows(self, source: str, rows: list[dict], name_field: str, date_field: str,
                   parent_field: str | None = None, amount_field: str = "effective_amount"):
        """Yields (row, match) for rows whose recipient is a public company; counts the rest."""
        country = country_of(source)
        for row in rows:
            rule, field = None, name_field
            for f in (name_field, parent_field):
                if f and row.get(f):
                    rule = self.match_name(str(row[f]), row.get(date_field), country)
                    if rule:
                        field = f
                        break
            if rule is None:
                self._count_unmatched(source, row, name_field, date_field, amount_field)
                continue
            yield row, {"ticker": rule.ticker, "exchange": rule.exchange or self._exchange.get(rule.ticker, ""),
                        "country": rule.country, "pattern": rule.pattern, "matched_name": str(row[field]),
                        "matched_field": field}

    def _count_unmatched(self, source, row, name_field, date_field, amount_field) -> None:
        name = str(row.get(name_field) or "").strip()
        if not name:
            return
        rec = self.unmatched.setdefault((source, name), {"count": 0, "total_amount": 0.0, "last_seen": ""})
        rec["count"] += 1
        amount = row.get(amount_field)
        if isinstance(amount, (int, float)) and amount == amount:
            rec["total_amount"] += float(amount)
        rec["last_seen"] = max(rec["last_seen"], str(row.get(date_field) or "")[:10])

    # Unmatched summary + suggestions ---------------------------------------------------
    def save_unmatched(self, run_ts: str) -> None:
        """Append this run's unmatched counts to the unmatched_summary table."""
        storage.append(self.cfg, "unmatched_summary", [
            {"source": s, "name": n, **rec} for (s, n), rec in self.unmatched.items()], run_ts)
        self.unmatched = {}


def load_subsidiaries(cfg: Config) -> list[tuple[str, str]]:
    """(ticker, subsidiary name) pairs from reference/subsidiaries.csv (written by `run.bat sec`
    when sec.subsidiaries is on). Used only for suggestions."""
    path = cfg.reference / "subsidiaries.csv"
    if not path.exists():
        return []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return [(r["ticker"], r["subsidiary"]) for r in csv.DictReader(fh) if r.get("subsidiary")]


def suggest(names: list[str], uni, min_score: float, subsidiaries=None) -> dict[str, tuple[str, str, float]]:
    """name -> (ticker, company, score) for names that resemble a listed company."""
    from rapidfuzz import fuzz, process

    if not len(uni) or not names:
        return {}
    if subsidiaries:
        import pandas as pd

        extra = pd.DataFrame([{"ticker": t, "company": f"{s} (subsidiary of {t}, per its Exhibit 21)",
                               "clean_name": universe.clean_company_name(s)} for t, s in subsidiaries])
        uni = pd.concat([uni[["ticker", "company", "clean_name"]], extra], ignore_index=True)
    choices = [c.lower() for c in uni["clean_name"]]
    out = {}
    for name in names:
        cleaned = universe.clean_company_name(name).lower()
        if len(cleaned) < 4:
            continue
        hit = process.extractOne(cleaned, choices, scorer=fuzz.WRatio, score_cutoff=min_score)
        if hit:
            row = uni.iloc[hit[2]]
            out[name] = (row["ticker"], row["company"], round(hit[1], 1))
    return out


def write_unmatched_reports(cfg: Config, log=print) -> list[str]:
    """reports\\us\\unmatched\\unmatched_recipients.md and reports\\canada\\unmatched\\unmatched_recipients.md from everything counted so far."""
    if not storage.has_table(cfg, "unmatched_summary"):
        return []
    con = storage.connect(cfg)
    uni = universe.load(cfg)
    limit = int(cfg.get("matching.suggestions_per_report", 150))
    min_score = float(cfg.get("matching.min_fuzzy_score", 88))
    rules, _ = load_rules(cfg)
    paths = []
    for country, label, where in (("US", "us", "source NOT LIKE 'ca_%'"), ("CA", "canada", "source LIKE 'ca_%'")):
        rows = con.execute(
            f"SELECT name, sum(count) AS n, sum(total_amount) AS total, max(last_seen) AS last, "
            f"string_agg(DISTINCT source, ', ') AS sources FROM unmatched_summary WHERE {where} "
            f"GROUP BY name ORDER BY total DESC NULLS LAST, n DESC LIMIT {limit * 4}").fetchall()
        # Names approved since they were counted no longer belong in the report.
        active = [r for r in rules if r.country == country or country == "CA"]
        rows = [r for r in rows if not any(rule.regex.search(r[0]) for rule in active)][:limit * 2]
        hints = suggest([r[0] for r in rows], uni if country == "CA" else uni[uni["country"] == "US"], min_score,
                        load_subsidiaries(cfg))
        rows.sort(key=lambda r: (r[0] not in hints, -(r[2] or 0)))
        cur = "CAD" if country == "CA" else "USD"
        lines = [f"# Unmatched recipients: {'Canada' if country == 'CA' else 'United States'}", "",
                 "Recipients in the collected data that no pattern in `reference\\contractor_map.csv` matches, "
                 "largest first. The candidate column is a spelling-based SUGGESTION, often wrong (a private "
                 "company with a similar name). Nothing is added automatically: to approve one, add a line to "
                 "contractor_map.csv, then run `run.bat rematch`.", "",
                 f"| Recipient | Awards | Total ({cur}) | Last seen | Candidate | Ticker | Score | Source |",
                 "|---|---:|---:|---|---|---|---:|---|"]
        for name, n, total, last, sources in rows[:limit]:
            t, comp, score = hints.get(name, ("", "", ""))
            lines.append(f"| {name.replace('|', '/')} | {n} | {total or 0:,.0f} | {last or ''} | {comp} | {t} | {score} | {sources} |")
        if not rows:
            lines.append("| (none) | | | | | | | |")
        path = cfg.reports / label / "unmatched" / "unmatched_recipients.md"
        storage.atomic_write_text(path, "\n".join(lines) + "\n")
        paths.append(str(path))
    log(f"  unmatched-recipient reports written: {', '.join(paths)}")
    return paths


# rematch ---------------------------------------------------------------------------------
def _rematchers() -> dict:
    """source -> function(cfg, matcher, run_ts, log) -> rows added, for every collector that keeps a raw cache."""
    from .collectors import canada, dow, sam, usaspending

    return {"dow": dow.rematch, "usaspending": usaspending.rematch, "sam": sam.rematch, "canada": canada.rematch}


def run_rematch(cfg: Config, args, log=print, run_ts: str = "") -> dict:
    """Re-run matching on the cached raw data (no downloads). Awards that match now and are
    not stored yet are added; rows already stored are left as they are."""
    matcher = Matcher(cfg, log)
    if not matcher.rules:
        log("  reference\\contractor_map.csv has no usable patterns.")
        return {"records_added": 0, "note": "no patterns"}
    added, notes = 0, []
    for name, fn in _rematchers().items():
        n = fn(cfg, matcher, run_ts, log)
        added += n
        notes.append(f"{name}: +{n}")
        log(f"  {name}: {n} award rows added")
    # A full re-read counts every unmatched name again, so the old counts are replaced.
    folder = cfg.raw / "unmatched_summary"
    if folder.exists():
        for f in folder.glob("*.parquet"):
            f.unlink()
    matcher.save_unmatched(run_ts)
    write_unmatched_reports(cfg, log)
    return {"records_added": added, "note": "; ".join(notes)}
