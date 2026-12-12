"""Collector for the Department of War daily contract list (awards of $7.5M and up).

What a run does, in this order, inside its time box (`dow.max_minutes`):
1. Reads listing page 1 (and further pages while they still show unknown lists) to find
   new lists.
2. Fetches every list not fetched yet, newest first.
3. Backfill: walks the listing pages further back (about 10 lists per page) until
   `backfill.start_date`, fetching those lists too. The page it reached is saved, so the
   next run continues from there.
4. Internet Archive fallback for lists war.gov would not serve.

Every fetched article is kept (title + award list, compressed) under
<data_dir>/cache/raw/dow/<year>/<article id>.html.gz, and one row per list goes to the
us_dow_lists table. Award rows go to us_dow_awards ONLY for awardees matched to a public
company; `run.bat rematch` re-reads the cached articles when contractor_map.csv changes.

war.gov is behind Akamai. All pacing and the stop-on-403 rule live in the Fetcher (see
config.yaml > fetch.hosts > war.gov); when it raises HostBlocked this collector saves its
place and stops, and the next run resumes.
"""

from __future__ import annotations

from .. import rawcache, storage
from ..config import Config
from ..fetch import Fetcher, HostBlocked
from ..state import Deadline, load_state, save_state
from . import dow_parse

SOURCE = "dow"
LISTING = "https://www.war.gov/News/Contracts/?Page={n}"
CDX = "https://web.archive.org/cdx/search/cdx"
FLUSH_EVERY = 25          # articles between writes of rows + saved state
MAX_TRIES = 3             # war.gov attempts per article before the Internet Archive is asked
MAX_NEW_PAGES = 30        # safety stop when catching up on new lists after a long break


def get_matcher(cfg: Config):
    """The recipient -> public company matcher, or None when contractor_map.csv has no usable pattern."""
    from ..matching import Matcher

    m = Matcher(cfg)
    return m if m.rules else None


def published_utc(published: str | None) -> str | None:
    """war.gov's posting time (Eastern, no zone, e.g. 2026-11-13T17:02:16) as UTC, so it can
    be compared directly with price timestamps. None when the time is missing or malformed."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    try:
        local = datetime.fromisoformat(str(published)).replace(tzinfo=ZoneInfo("America/New_York"))
    except (TypeError, ValueError):
        return None
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cache_key(item: dict) -> str:
    year = (item.get("list_date") or item.get("published_date") or "unknown")[:4]
    return f"{year}/{item['article_id']}.html"


class DowCollector:
    def __init__(self, cfg: Config, fetcher: Fetcher, run_ts: str, log=print, matcher=None):
        self.cfg, self.f, self.run_ts, self.log = cfg, fetcher, run_ts, log
        self.matcher = matcher
        self.state = load_state(cfg, SOURCE)
        self.state.setdefault("lists", {})            # article_id -> item + status
        self.state.setdefault("backfill_page", 1)
        self.state.setdefault("backfill_done", False)
        self._lists_rows: list[dict] = []
        self._award_rows: list[dict] = []
        self._match_rows: list[dict] = []
        self._since_flush = 0
        self.added_lists = 0
        self.added_awards = 0
        self.new_awards: list[dict] = []              # (row + match) stored this run, for reports
        self.blocked = False

    # State + storage -----------------------------------------------------------------
    @property
    def lists(self) -> dict:
        return self.state["lists"]

    def flush(self) -> None:
        """Write buffered rows, then the state. Rows first: a crash in between only means
        an article is fetched again, never that a stored list is missing."""
        storage.append(self.cfg, "us_dow_lists", self._lists_rows, self.run_ts)
        storage.append(self.cfg, "us_dow_awards", self._award_rows, self.run_ts)
        storage.append(self.cfg, "matches", self._match_rows, self.run_ts)
        self._lists_rows, self._award_rows, self._match_rows = [], [], []
        self._since_flush = 0
        save_state(self.cfg, SOURCE, self.state)

    # Listing ----------------------------------------------------------------------------
    def read_listing(self, page: int) -> tuple[list[dict] | None, int]:
        """(lists on a listing page, how many of them were not known yet).

        The list is None when the page could not be read, which is different from a page
        that was read and is empty (the end of the listing)."""
        resp = self.f.get(LISTING.format(n=page), SOURCE)
        if not resp.ok:
            self.log(f"  listing page {page}: HTTP {resp.status or 'no answer'}")
            return None, 0
        items = dow_parse.parse_listing(resp.text)
        new = 0
        for it in items:
            if it["article_id"] not in self.lists:
                new += 1
                self.lists[it["article_id"]] = {**it, "status": "pending", "tries": 0,
                                                "first_seen_utc": storage.now_utc()}
        return items, new

    def refresh_newest(self) -> int:
        """Find lists posted since the last run. Returns how many are new."""
        first_run = not self.lists
        total = 0
        for page in range(1, MAX_NEW_PAGES + 1):
            items, new = self.read_listing(page)
            total += new
            if first_run or not items or new < len(items):
                break                     # reached lists that are already known
        return total

    def backfill_listing(self, deadline: Deadline) -> None:
        """Walk older listing pages until backfill.start_date, fetching as it goes."""
        start = str(self.cfg.get("backfill.start_date", "2019-01-01"))
        while not self.state["backfill_done"] and not deadline.expired():
            page = int(self.state["backfill_page"]) + 1
            items, _ = self.read_listing(page)
            if items is None:
                return                    # could not read the page: try again next run
            dates = [it["list_date"] for it in items if it["list_date"]]
            # Lists older than the start date are not wanted.
            for it in items:
                if it["list_date"] and it["list_date"] < start and self.lists[it["article_id"]]["status"] == "pending":
                    self.lists[it["article_id"]]["status"] = "skipped"
            if not items or (dates and max(dates) < start):
                self.state["backfill_done"] = True
                self.log(f"  backfill: reached {start} at listing page {page}; listing is complete")
            else:
                self.state["backfill_page"] = page
            self.fetch_pending(deadline)
            self.flush()

    # Articles -----------------------------------------------------------------------------
    def pending(self) -> list[dict]:
        todo = [it for it in self.lists.values() if it.get("status") == "pending"]
        return sorted(todo, key=lambda it: it.get("list_date") or "", reverse=True)

    def fetch_pending(self, deadline: Deadline) -> None:
        for item in self.pending():
            if deadline.expired():
                return
            self.fetch_article(item)
            if self._since_flush >= FLUSH_EVERY:
                self.flush()

    def fetch_article(self, item: dict) -> bool:
        resp = self.f.get(item["url"], SOURCE)
        page = resp.text if resp.ok else ""
        if not resp.ok or not dow_parse.paragraphs(page):
            item["tries"] = int(item.get("tries", 0)) + 1
            if item["tries"] >= MAX_TRIES:
                item["status"] = "failed"
            self.log(f"  {item.get('title')}: HTTP {resp.status or 'no answer'} (try {item['tries']})")
            return False
        self.process(item, page, "war.gov")
        return True

    def process(self, item: dict, page: str, via: str) -> list[dict]:
        """Cache, parse and store one article. Returns the award rows that were stored."""
        fetched = storage.now_utc()
        if not item.get("list_date"):
            item["list_date"] = dow_parse.parse_title_date(dow_parse.article_title(page))
        rawcache.put(self.cfg, SOURCE, cache_key(item), dow_parse.compact_page(page))
        parsed = dow_parse.parse_article(page, item["article_id"], item.get("list_date"), item.get("url"))
        self._lists_rows.append({
            "source": via, "list_date": item.get("list_date"), "article_id": item["article_id"],
            "url": item.get("url"), "title": item.get("title") or parsed["title"],
            "published_date": item.get("published_date"),
            "published_utc": published_utc(item.get("published_date")), "fetched_utc": fetched,
            "first_seen_utc": item.get("first_seen_utc") or fetched,
            "n_paragraphs": parsed["n_paragraphs"], "n_awards": len(parsed["awards"]),
        })
        item.update({"status": "done", "via": via, "n_paragraphs": parsed["n_paragraphs"]})
        self.added_lists += 1
        self._since_flush += 1
        return self.store_awards(item, parsed["awards"])

    def store_awards(self, item: dict, awards: list[dict]) -> list[dict]:
        """Keep the awards whose awardee matches a public company (none until stage 3)."""
        if self.matcher is None or not awards:
            return []
        stored = []
        for row, match in self.matcher.match_rows(SOURCE, awards, name_field="awardee",
                                                  date_field="list_date"):
            row = {**row, "first_seen_utc": item.get("first_seen_utc"),
                   "published_date": item.get("published_date") or item.get("list_date"),
                   "published_utc": published_utc(item.get("published_date"))}
            self._award_rows.append(row)
            self._match_rows.append({"source": SOURCE, "record_id": row["source_record_id"], **match})
            stored.append({**row, **match})
        self.added_awards += len(stored)
        self.new_awards += stored
        return stored

    # Internet Archive fallback ---------------------------------------------------------
    def wayback_fallback(self, deadline: Deadline) -> None:
        """Only for lists war.gov would not serve. Slow on purpose (see fetch.hosts)."""
        if not self.cfg.get("dow.wayback_fallback", True):
            return
        for item in [it for it in self.lists.values() if it.get("status") == "failed"]:
            if deadline.expired():
                return
            for site in ("war.gov", "defense.gov"):
                resp = self.f.get(CDX, "wayback", params={
                    "url": f"{site}/News/Contracts/Contract/Article/{item['article_id']}*",
                    "output": "json", "fl": "original,timestamp,statuscode",
                    "filter": "statuscode:200", "collapse": "urlkey", "limit": 3})
                # Busy servers answer with an HTML error page instead of JSON.
                if not resp.ok or not resp.text.lstrip().startswith("["):
                    continue
                captures = resp.json()[1:]
                if not captures:
                    continue
                original, timestamp = captures[-1][0], captures[-1][1]
                snap = self.f.get(f"https://web.archive.org/web/{timestamp}id_/{original}", "wayback")
                if snap.ok and dow_parse.paragraphs(snap.text):
                    self.process(item, snap.text, "wayback")
                    self.log(f"  {item.get('title')}: recovered from the Internet Archive ({timestamp[:8]})")
                    break
            else:
                item["status"] = "missing"       # not on war.gov, not archived

    # One run -----------------------------------------------------------------------------
    def run(self, deadline: Deadline) -> dict:
        try:
            new = self.refresh_newest()
            self.log(f"  {new} new list(s) on war.gov; {len(self.pending())} waiting to be fetched")
            self.fetch_pending(deadline)
            self.flush()
            self.backfill_listing(deadline)
        except HostBlocked as e:
            self.blocked = True
            self.log(f"  war.gov traffic stopped for this run: {e}")
        finally:
            self.flush()
        if not self.blocked:
            try:
                self.wayback_fallback(deadline)
            except HostBlocked as e:
                self.log(f"  Internet Archive stopped for this run: {e}")
            finally:
                self.flush()
        counts: dict[str, int] = {}
        for it in self.lists.values():
            counts[it.get("status", "?")] = counts.get(it.get("status", "?"), 0) + 1
        note = (f"lists fetched this run: {self.added_lists}; totals: "
                + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
                + ("; listing backfill complete" if self.state["backfill_done"]
                   else f"; backfill at listing page {self.state['backfill_page']}")
                + ("; BLOCKED by war.gov" if self.blocked else "")
                + ("" if self.matcher else "; no usable contractor_map.csv, so no award rows stored (run.bat rematch later)"))
        self.log("  " + note)
        return {"records_added": self.added_awards, "lists_added": self.added_lists, "note": note}


def collect(cfg: Config, fetcher: Fetcher, run_ts: str, log=print, max_minutes: float | None = None,
            matcher=None) -> dict:
    minutes = max_minutes if max_minutes is not None else float(cfg.get("dow.max_minutes", 40))
    return DowCollector(cfg, fetcher, run_ts, log, matcher or get_matcher(cfg)).run(Deadline(minutes))


def rematch(cfg: Config, matcher, run_ts: str, log=print) -> int:
    """Re-read every cached article and store awards that match now and are not stored yet."""
    have = storage.existing_ids(cfg, "us_dow_awards")
    lists = load_state(cfg, SOURCE).get("lists", {})
    awards, matches = [], []
    for key in rawcache.keys(cfg, SOURCE):
        aid = key.rsplit("/", 1)[-1].split(".")[0]
        page = rawcache.get_text(cfg, SOURCE, key)
        if not page:
            continue
        item = lists.get(aid, {})
        parsed = dow_parse.parse_article(page, aid, item.get("list_date"), item.get("url"))
        for row, match in matcher.match_rows(SOURCE, parsed["awards"], name_field="awardee", date_field="list_date"):
            if row["source_record_id"] in have:
                continue
            awards.append({**row, "first_seen_utc": item.get("first_seen_utc"),
                           "published_date": item.get("published_date") or parsed["list_date"],
                           "published_utc": published_utc(item.get("published_date"))})
            matches.append({"source": SOURCE, "record_id": row["source_record_id"], **match})
    storage.append(cfg, "us_dow_awards", awards, run_ts)
    storage.append(cfg, "matches", matches, run_ts)
    return len(awards)
