"""SAM.gov award notices (optional: only runs when SAM_API_KEY is set in .env).

  GET https://api.sam.gov/opportunities/v2/search
      ?api_key=...&ptype=a&postedFrom=MM/dd/yyyy&postedTo=MM/dd/yyyy&limit=1000&offset=0

ptype=a is "Award Notice". A free personal key allows only a handful of requests a day, so
this collector spends at most `sam.requests_per_day` requests per calendar day: first the
days since its last run, then older months back to backfill.start_date as the allowance
permits. A date range may not be longer than one year.

Fills the gap between the Department of War list and USAspending for defence contracts.
Field names follow GSA's documentation of the Get Opportunities API and have NOT been run
against the live API yet (no key was available while building): if `run.bat diagnose sam`
shows different field names, adjust `to_row` below.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from .. import rawcache, storage
from ..config import Config
from ..fetch import Fetcher, HostBlocked
from ..state import Deadline, load_state, save_state

SOURCE = "sam"
URL = "https://api.sam.gov/opportunities/v2/search"
PAGE = 1000


def to_row(o: dict, seen_utc: str) -> dict:
    award = o.get("award") or {}
    awardee = award.get("awardee") or {}
    return {
        "source": SOURCE, "source_record_id": f"sam:{o.get('noticeId')}", "first_seen_utc": seen_utc,
        "published_date": o.get("postedDate"), "notice_id": o.get("noticeId"), "notice_type": o.get("type"),
        "title": o.get("title"), "solicitation_number": o.get("solicitationNumber"),
        "award_number": award.get("number"), "award_date": award.get("date"), "award_amount": award.get("amount"),
        "awardee_name": awardee.get("name"), "awardee_uei": awardee.get("ueiSAM"),
        "agency": (o.get("fullParentPathName") or "").split(".")[0] or o.get("department"),
        "sub_agency": o.get("fullParentPathName") or o.get("subTier"), "naics": o.get("naicsCode"),
        "psc": o.get("classificationCode"), "url": o.get("uiLink"),
    }


class SamCollector:
    def __init__(self, cfg: Config, fetcher: Fetcher, run_ts: str, log=print, matcher=None, today: date | None = None):
        self.cfg, self.f, self.run_ts, self.log, self.matcher = cfg, fetcher, run_ts, log, matcher
        self.today = today or date.today()
        self.state = load_state(cfg, SOURCE)
        if self.state.get("budget_day") != self.today.isoformat():
            self.state.update({"budget_day": self.today.isoformat(), "used_today": 0})
        self.have = storage.existing_ids(cfg, "us_sam")
        self.rows, self.matches, self.added = [], [], 0

    def allowance(self) -> int:
        return int(self.cfg.get("sam.requests_per_day", 8)) - int(self.state.get("used_today", 0))

    def keep(self, items: list[dict]) -> None:
        if self.matcher is None:
            return
        rows = [r for r in (to_row(o, storage.now_utc()) for o in items)
                if r["awardee_name"] and r["source_record_id"] not in self.have]
        for row, match in self.matcher.match_rows(SOURCE, rows, name_field="awardee_name", date_field="award_date",
                                                  amount_field="award_amount"):
            self.have.add(row["source_record_id"])
            self.rows.append(row)
            self.matches.append({"source": SOURCE, "record_id": row["source_record_id"], **match})
            self.added += 1

    def window(self, start: date, end: date) -> bool:
        """All award notices posted in a window. False when the allowance ran out or a request failed."""
        offset = 0
        while True:
            if self.allowance() <= 0:
                return False
            self.state["used_today"] = int(self.state.get("used_today", 0)) + 1
            resp = self.f.get(URL, SOURCE, params={
                "api_key": self.cfg.secret("SAM_API_KEY"), "ptype": "a", "limit": PAGE, "offset": offset,
                "postedFrom": start.strftime("%m/%d/%Y"), "postedTo": end.strftime("%m/%d/%Y")})
            if not resp.ok:
                self.log(f"  SAM.gov {start} to {end}: HTTP {resp.status or 'no answer'} {resp.text[:160]}")
                if resp.status == 429:
                    self.state["used_today"] = 10**6           # the day's allowance is used up
                return False
            data = resp.json()
            items = data.get("opportunitiesData") or []
            if items:
                rawcache.put(self.cfg, SOURCE, f"{start:%Y}/{start:%Y%m%d}_{end:%Y%m%d}_{offset:06d}.json", json.dumps(items))
                self.keep(items)
            offset += PAGE
            if offset >= int(data.get("totalRecords") or 0) or not items:
                return True

    def run(self, deadline: Deadline) -> dict:
        first = date.fromisoformat(str(self.cfg.get("backfill.start_date", "2019-01-01")))
        try:
            # 1. Recent: from the last day covered (with 2 days of overlap) to today.
            last = date.fromisoformat(self.state["covered_to"]) if self.state.get("covered_to") else self.today - timedelta(days=7)
            if self.window(max(first, last - timedelta(days=2)), self.today):
                self.state["covered_to"] = self.today.isoformat()
                self.state.setdefault("covered_from", (last - timedelta(days=2)).isoformat())
            # 2. Backfill: one month at a time, backwards.
            while self.allowance() > 0 and not deadline.expired():
                lo = date.fromisoformat(self.state.get("covered_from", self.today.isoformat()))
                if lo <= first:
                    self.state["backfill_done"] = True
                    break
                start = max(first, lo - timedelta(days=30))
                if not self.window(start, lo):
                    break
                self.state["covered_from"] = start.isoformat()
        except HostBlocked as e:
            self.log(f"  stopped for this run: {e}")
        finally:
            storage.append(self.cfg, "us_sam", self.rows, self.run_ts)
            storage.append(self.cfg, "matches", self.matches, self.run_ts)
            save_state(self.cfg, SOURCE, self.state)
        note = (f"{self.added} new award notices; covered {self.state.get('covered_from', '?')} to "
                f"{self.state.get('covered_to', '?')}; {max(0, self.allowance())} requests left today")
        self.log("  " + note)
        return {"records_added": self.added, "note": note}


def collect(cfg: Config, fetcher: Fetcher, run_ts: str, log=print, max_minutes: float | None = None, matcher=None) -> dict:
    if not cfg.secret("SAM_API_KEY"):
        log("  no SAM_API_KEY in .env: SAM.gov is skipped (it is optional)")
        return {"records_added": 0, "note": "no key (optional source)"}
    minutes = max_minutes if max_minutes is not None else float(cfg.get("sam.max_minutes", 10))
    return SamCollector(cfg, fetcher, run_ts, log, matcher).run(Deadline(minutes))


def rematch(cfg: Config, matcher, run_ts: str, log=print) -> int:
    col = SamCollector(cfg, None, run_ts, log, matcher)
    for key in rawcache.keys(cfg, SOURCE):
        text = rawcache.get_text(cfg, SOURCE, key)
        try:
            col.keep(json.loads(text) if text else [])
        except ValueError:
            continue
    storage.append(cfg, "us_sam", col.rows, run_ts)
    storage.append(cfg, "matches", col.matches, run_ts)
    return col.added
