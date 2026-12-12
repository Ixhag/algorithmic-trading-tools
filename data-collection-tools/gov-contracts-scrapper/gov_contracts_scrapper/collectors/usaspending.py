"""USAspending.gov collector: transaction rows for contracts, IDVs and grants (no key).

Endpoint, checked against the live API on 2026-11-15:
  POST https://api.usaspending.gov/api/v2/search/spending_by_transaction/
  filters: recipient_search_text (name / UEI text), award_type_codes (one group per
  request), time_period [{start_date, end_date, date_type}] where date_type is
  action_date (default) or last_modified_date. Results come 100 per page with
  page_metadata.hasNext. Each modification is its own dated row.

Public companies only, efficiently: one search per search term taken from each pattern in
reference/contractor_map.csv ("Mercury (Systems|Mission|Defense)" -> "Mercury"). The search
is fuzzy, so every returned row is then checked against the real pattern and only matches
are stored; the rest are counted as unmatched. Every response page is kept in the raw cache
for `run.bat rematch`.

Each run: (1) incremental: rows whose last_modified_date is since the previous run minus
`usaspending.overlap_days`; (2) backfill: term by term back to backfill.start_date in one
search per award type, cut into years and then months only where a search holds more than
10,000 rows; resumable, inside `usaspending.max_minutes`.

Timing: civilian contract data appears within a few business days; Department of War and
Army Corps of Engineers contract data is withheld for 90 days.

The transaction search has no publication date (published_date stays empty). Parent
recipient, total obligation, potential value and the award's last-modified date come from
one extra request per larger award and are stored in the us_usaspending_awards table.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta

from .. import rawcache, storage
from ..config import Config
from ..fetch import Fetcher, HostBlocked
from ..state import Deadline, load_state, save_state

SOURCE = "usaspending"
URL = "https://api.usaspending.gov/api/v2/search/spending_by_transaction/"
AWARD_URL = "https://api.usaspending.gov/api/v2/awards/{id}/"       # checked live 2026-11-16
AWARD_PAGE = "https://www.usaspending.gov/award/{id}"
GROUPS = {
    "contracts": ["A", "B", "C", "D"],
    "idvs": ["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"],
    "grants": ["02", "03", "04", "05"],
    "direct_payments": ["06", "10"],
    "loans": ["07", "08"],
}
FIELDS = ["Award ID", "Mod", "Recipient Name", "Recipient UEI", "Action Date", "Action Type",
          "Transaction Amount", "Awarding Agency", "Awarding Sub Agency", "Funding Agency", "Award Type",
          "Transaction Description", "Issued Date", "naics_code", "product_or_service_code",
          "pop_state_code", "pop_country_name", "cfda_number", "internal_id", "generated_internal_id"]
PAGE_SIZE = 100
MAX_PAGES = 100            # the search stops serving results past 10,000 rows per query


def search_terms(pattern: str) -> list[str]:
    """Plain search words for a contractor_map pattern: the literal start of each alternative."""
    out = []
    for alt in re.split(r"\|(?![^(]*\))", pattern):
        alt = alt.replace(r"\b", "").replace(r"\.", ".").replace(",?", "")
        alt = re.sub(r"\[([^\]])[^\]]*\]", r"\1", alt)          # [ée] -> é
        alt = re.sub(r" \?", " ", alt).lstrip("^")
        m = re.match(r"[^()\[\]\\^$*+?{}|]+", alt)
        term = (m.group(0) if m else "")
        if alt[len(term):len(term) + 1] in ("*", "+", "?", "{"):     # "Harris.*Canada": drop the "."
            term = term[:-1]
        term = term.strip(" ,-")
        if len(term) >= 3 and term.lower() not in (t.lower() for t in out):
            out.append(term)
    return out


def record_id(r: dict) -> str:
    key = "|".join(str(r.get(k, "")) for k in ("generated_internal_id", "Mod", "Action Date",
                                                "Transaction Amount", "Action Type"))
    return "usa:" + hashlib.sha1(key.encode()).hexdigest()[:20]


def to_row(r: dict, group: str, seen_utc: str) -> dict:
    gid = r.get("generated_internal_id") or ""
    return {
        "source": SOURCE, "source_record_id": record_id(r), "first_seen_utc": seen_utc,
        "published_date": None, "action_date": r.get("Action Date"), "last_modified_date": None,
        "award_id": gid, "piid_fain": r.get("Award ID"), "award_type": r.get("Award Type"),
        "award_category": group, "action_type": r.get("Action Type"), "award_issued_date": r.get("Issued Date"),
        "modification_number": r.get("Mod"), "recipient_name": r.get("Recipient Name"),
        "recipient_uei": r.get("Recipient UEI"), "awarding_agency": r.get("Awarding Agency"),
        "awarding_sub_agency": r.get("Awarding Sub Agency"), "funding_agency": r.get("Funding Agency"),
        "naics": r.get("naics_code"), "psc": r.get("product_or_service_code"), "cfda": r.get("cfda_number"),
        "obligation": r.get("Transaction Amount"), "pop_state": r.get("pop_state_code"),
        "pop_country": r.get("pop_country_name"), "description": r.get("Transaction Description"),
        "url": AWARD_PAGE.format(id=gid) if gid else None,
    }


def _slug(term: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", term.lower()).strip("_")


class UsaSpendingCollector:
    def __init__(self, cfg: Config, fetcher: Fetcher, run_ts: str, log=print, matcher=None):
        self.cfg, self.f, self.run_ts, self.log, self.matcher = cfg, fetcher, run_ts, log, matcher
        self.state = load_state(cfg, SOURCE)
        self.state.setdefault("done_units", [])          # backfill units finished: "term|group|2019"
        self.have = storage.existing_ids(cfg, "us_usaspending")
        self._rows, self._matches = [], []
        self.added = 0
        self.requests = 0
        self.enriched = 0
        self.errors_in_a_row = 0
        self._done: set[str] = set(self.state["done_units"])
        self._units_since_flush = 0

    def groups(self) -> list[str]:
        return [g for g in self.cfg.get("usaspending.award_groups", ["contracts", "idvs", "grants"]) if g in GROUPS]

    def terms(self) -> list[str]:
        seen, out = set(), []
        for rule in (self.matcher.rules if self.matcher else []):
            if rule.country != "US":
                continue
            for t in search_terms(rule.pattern):
                if t.lower() not in seen:
                    seen.add(t.lower())
                    out.append(t)
        return out

    def flush(self) -> None:
        storage.append(self.cfg, "us_usaspending", self._rows, self.run_ts)
        storage.append(self.cfg, "matches", self._matches, self.run_ts)
        self._rows, self._matches = [], []
        self._units_since_flush = 0
        save_state(self.cfg, SOURCE, self.state)

    def keep(self, results: list[dict], group: str) -> None:
        """Store the rows whose recipient matches a pattern; count the others."""
        rows = [to_row(r, group, storage.now_utc()) for r in results]
        rows = [r for r in rows if r["source_record_id"] not in self.have]
        for row, match in self.matcher.match_rows(SOURCE, rows, name_field="recipient_name",
                                                  date_field="action_date", amount_field="obligation"):
            self.have.add(row["source_record_id"])
            self._rows.append(row)
            self._matches.append({"source": SOURCE, "record_id": row["source_record_id"], **match})
            self.added += 1

    def query(self, term: str, group: str, start: str, end: str, date_type: str, label: str,
              deadline: Deadline) -> str:
        """All pages of one search. Returns "done", "time" (time box hit), "split" (more than
        10,000 rows: the caller must use a shorter period) or "error"."""
        for page in range(1, MAX_PAGES + 1):
            if deadline.expired():
                return "time"
            period = {"start_date": start, "end_date": end}
            if date_type != "action_date":
                period["date_type"] = date_type
            resp = self.f.post_json(URL, SOURCE, {
                "filters": {"recipient_search_text": [term], "award_type_codes": GROUPS[group],
                            "time_period": [period]},
                "fields": FIELDS, "page": page, "limit": PAGE_SIZE, "sort": "Action Date", "order": "desc"})
            self.requests += 1
            if not resp.ok:
                self.log(f"  {term} / {group} / {label}: HTTP {resp.status or 'no answer'} {resp.text[:160]}")
                self.errors_in_a_row += 1
                if self.errors_in_a_row >= 5:
                    # Every search is being refused (the API changed, or it is down): stop instead
                    # of asking a thousand more times. `run.bat diagnose usaspending` shows why.
                    raise HostBlocked("api.usaspending.gov", "5 searches in a row were refused; stopped for this run")
                return "error"
            self.errors_in_a_row = 0
            try:
                data = resp.json()
            except ValueError:
                return "error"
            results = data.get("results") or []
            if results:
                rawcache.put(self.cfg, SOURCE, f"{_slug(term)}/{group}/{label}_p{page:03d}.json",
                             json.dumps({"term": term, "group": group, "results": results}))
                self.keep(results, group)
            if not (data.get("page_metadata") or {}).get("hasNext"):
                return "done"
        return "split"

    def incremental(self, deadline: Deadline) -> bool:
        """Rows modified since the last run (minus the overlap), for every term. True if finished."""
        today = date.today()
        last = self.state.get("last_incremental")
        if not last:
            # First run: the backfill covers history; start the incremental window today.
            self.state["last_incremental"] = today.isoformat()
            return True
        start = (date.fromisoformat(last) - timedelta(days=int(self.cfg.get("usaspending.overlap_days", 7)))).isoformat()
        todo = self.state.get("incremental_todo") or [f"{t}|{g}" for t in self.terms() for g in self.groups()]
        failed = bool(self.state.get("incremental_failed"))
        while todo:
            term, group = todo[0].split("|")
            result = self.query(term, group, start, today.isoformat(), "last_modified_date",
                                f"inc_{today:%Y%m%d}", deadline)
            if result == "time":
                self.state.update({"incremental_todo": todo, "incremental_failed": failed})
                return False
            failed = failed or result != "done"
            todo.pop(0)
        self.state.update({"incremental_todo": [], "incremental_failed": False})
        if not failed:
            # Only move the window forward when every search worked; otherwise the next run
            # asks for the same days again, so a failed search never leaves a silent hole.
            self.state["last_incremental"] = today.isoformat()
        return True

    def _pieces(self, a: date, b: date, depth: int) -> list[tuple[date, date, str]]:
        """A period cut into years (depth 0) or months (depth 1), newest first."""
        out = []
        if depth == 0:
            for year in range(b.year, a.year - 1, -1):
                out.append((max(a, date(year, 1, 1)), min(b, date(year, 12, 31)), str(year)))
        else:
            for month in range(12, 0, -1):
                m0 = date(a.year, month, 1)
                m1 = date(a.year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
                if m1 >= a and m0 <= b:
                    out.append((max(a, m0), min(b, m1), f"{a.year}_{month:02d}"))
        return out

    def backfill_unit(self, term: str, group: str, a: date, b: date, label: str, depth: int, deadline: Deadline) -> str:
        """One search period. Asks for the whole period first; only when it holds more than
        10,000 rows is it cut into years, then months. Most companies need a single request per
        award type instead of one per year."""
        unit = f"{term}|{group}|{label}"
        if unit in self._done:
            return "done"
        if deadline.expired():
            return "time"
        result = self.query(term, group, a.isoformat(), b.isoformat(), "action_date", label, deadline)
        if result == "split":
            if depth == 2:
                self.log(f"  {term} / {group} / {label}: more than 10,000 rows in one month; rows past 10,000 were not collected")
            else:
                for a2, b2, label2 in self._pieces(a, b, depth):
                    sub = self.backfill_unit(term, group, a2, b2, label2, depth + 1, deadline)
                    if sub != "done":
                        return sub
            result = "done"
        if result == "done":
            self._done.add(unit)
            self.state["done_units"] = sorted(self._done)
            self._units_since_flush += 1
            # Rows and progress are saved together, every 25 finished searches or 2,000 rows:
            # fewer, larger files, and a crash only repeats the last few searches.
            if self._units_since_flush >= 25 or len(self._rows) >= 2000:
                self.flush()
        return result

    def backfill(self, deadline: Deadline) -> None:
        start = date.fromisoformat(str(self.cfg.get("backfill.start_date", "2019-01-01")))
        self._done = set(self.state["done_units"])
        for term in self.terms():
            for group in self.groups():
                if self.backfill_unit(term, group, start, date.today(), "all", 0, deadline) == "time":
                    return

    def enrich(self, deadline: Deadline) -> int:
        """Award-level details the transaction search does not return: parent recipient, total
        obligation, value with exercised options, potential value with all options, and the
        award's last-modified date. One request per award, only for awards with a stored
        transaction of `usaspending.enrich_min_amount` or more, largest first."""
        floor = float(self.cfg.get("usaspending.enrich_min_amount", 1_000_000))
        if floor < 0 or not storage.has_table(self.cfg, "us_usaspending"):
            return 0
        have = storage.existing_ids(self.cfg, "us_usaspending_awards", "award_id")
        todo = storage.connect(self.cfg).execute(
            "SELECT award_id, max(abs(obligation)) FROM us_usaspending WHERE award_id IS NOT NULL AND award_id <> '' "
            "GROUP BY 1 HAVING max(abs(obligation)) >= ? ORDER BY 2 DESC", [floor]).fetchall()
        rows = []
        try:
            for award_id, _ in todo:
                if award_id in have:
                    continue
                if deadline.expired():
                    break
                data = self.f.get_json(AWARD_URL.format(id=award_id), SOURCE)
                self.requests += 1
                if not data:
                    continue
                rec = data.get("recipient") or {}
                rows.append({
                    "award_id": award_id, "piid_fain": data.get("piid") or data.get("fain"),
                    "fetched_utc": storage.now_utc(), "date_signed": data.get("date_signed"),
                    "last_modified_date": (data.get("period_of_performance") or {}).get("last_modified_date"),
                    "total_obligation": data.get("total_obligation"),
                    "base_exercised_options": data.get("base_exercised_options"),
                    "potential_total_value": data.get("base_and_all_options"),
                    "recipient_name": rec.get("recipient_name"), "recipient_uei": rec.get("recipient_uei"),
                    "parent_recipient_name": rec.get("parent_recipient_name"),
                    "parent_recipient_uei": rec.get("parent_recipient_uei"), "description": data.get("description")})
        finally:
            storage.append(self.cfg, "us_usaspending_awards", rows, self.run_ts)
        return len(rows)

    def progress(self) -> str:
        total = len(self.terms()) * len(self.groups())
        done = sum(1 for u in self.state["done_units"] if u.endswith("|all"))
        return f"backfill {done}/{total} searches done" if total else "nothing to do"

    def run(self, deadline: Deadline) -> dict:
        if not self.matcher or not self.terms():
            self.log("  no U.S. patterns in contractor_map.csv: nothing to ask USAspending for")
            return {"records_added": 0, "note": "no patterns"}
        try:
            if self.incremental(deadline):
                self.flush()
                self.backfill(deadline)
                self.flush()
                self.enriched = self.enrich(deadline)
        except HostBlocked as e:
            self.log(f"  stopped for this run: {e}")
        finally:
            self.flush()
            self.save_ueis()
        note = (f"{self.added} new transaction rows; {self.enriched} award detail records; "
                f"{self.requests} requests; {self.progress()}")
        self.log("  " + note)
        return {"records_added": self.added, "note": note}

    def save_ueis(self) -> None:
        """reference/recipient_uei.csv: every UEI seen for each matched company."""
        if not storage.has_table(self.cfg, "us_usaspending"):
            return
        df = storage.connect(self.cfg).execute(
            "SELECT m.ticker, u.recipient_uei, min(u.recipient_name) AS recipient_name, count(*) AS n_rows "
            "FROM us_usaspending u JOIN matches m ON m.record_id = u.source_record_id AND m.source = 'usaspending' "
            "WHERE u.recipient_uei IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 4 DESC").df()
        if len(df):
            storage.atomic_write_text(self.cfg.reference / "recipient_uei.csv", df.to_csv(index=False))


def collect(cfg: Config, fetcher: Fetcher, run_ts: str, log=print, max_minutes: float | None = None,
            matcher=None) -> dict:
    minutes = max_minutes if max_minutes is not None else float(cfg.get("usaspending.max_minutes", 45))
    return UsaSpendingCollector(cfg, fetcher, run_ts, log, matcher).run(Deadline(minutes))


def rematch(cfg: Config, matcher, run_ts: str, log=print) -> int:
    """Re-check every cached response page against the current patterns."""
    col = UsaSpendingCollector(cfg, None, run_ts, log, matcher)
    for key in rawcache.keys(cfg, SOURCE):
        text = rawcache.get_text(cfg, SOURCE, key)
        if not text:
            continue
        try:
            page = json.loads(text)
        except ValueError:
            continue
        col.keep(page.get("results") or [], page.get("group") or "")
    storage.append(cfg, "us_usaspending", col._rows, run_ts)
    storage.append(cfg, "matches", col._matches, run_ts)
    return col.added
