"""Polite fetcher with per-host rate limits and block handling.

Every host has a policy in config.yaml (`fetch.hosts`, matched by host-name ending;
anything else uses `fetch.default`):

- `delay_seconds` + `jitter_seconds`: wait between two requests to the same host. One
  request at a time per host unless a collector deliberately runs several workers, and
  even then they share the same pacing clock.
- `adaptive: true`: the wait shrinks after clean responses and grows after refusals until
  the site's ceiling is found, then stays just under it (see pacing.py; the method and
  numbers are retail-scrapper's). What is learned is kept between runs.
- 429 / 5xx / timeouts: retried with a growing wait (never shorter than a Retry-After the
  site sends), up to `max_retries` times.
- `stop_on_403: true` (war.gov, web.archive.org): the FIRST 403 or "Access Denied" page
  stops all traffic to that host for the rest of the run and for
  `fetch.block_cooldown_minutes` afterwards (saved in <data_dir>/cache/blocks.json), so
  the next run resumes instead of hammering a site that has blocked this computer.
  The collector sees HostBlocked and stops its work for that source.
- Rate-limit headers (X-RateLimit-Remaining / X-RateLimit-Reset, used by Alpaca): when the
  allowance is used up, the next request waits until the reset time.
- `engine: camoufox`: the page is read by the browser (browser.py: Camoufox first, then
  Playwright's Firefox if Camoufox cannot launch). If no browser can start at all, plain
  requests are used for the rest of the run and the log says so. `engine: requests` is
  for JSON APIs and file downloads.

- A host that gives no answer to `fetch.max_no_answer` requests in a row (after their
  retries), or a server error to `fetch.max_consecutive_failures`, is skipped for the rest
  of the run, like a block but not remembered.

Every fetch is logged to the fetch_log table (API keys are never written to it).
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse

import requests

from . import __version__, storage
from .config import Config
from .pacing import Pacer

FIREFOX_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"
BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Text of a block page (Akamai's "Access Denied" carries an errors.edgesuite.net reference).
BLOCK_MARKERS = ("errors.edgesuite.net", "access denied", "request blocked", "unusual traffic")

_SECRET_PARAM = re.compile(r"((?:api[_-]?key|apikey|token|secret)=)[^&\s]+", re.IGNORECASE)

DEFAULT_POLICY = {
    "delay_seconds": 1.0,
    "jitter_seconds": 0.2,
    "max_retries": 3,
    "timeout_seconds": 60,
    "stop_on_403": False,
    "user_agent": "tool",        # tool | browser | sec
    "engine": "requests",        # requests | camoufox (browser.py: Camoufox, then Playwright)
    "adaptive": False,           # find the host's rate ceiling (pacing.py)
    "min_delay_seconds": 0.25,   # adaptive: never wait less than this
    "max_delay_seconds": 120.0,
    "speedup": 0.93,             # adaptive: wait x this after each clean response
    "probe_blackout": None,      # ["HH:MM", "HH:MM"] ET weekdays: no faster than delay_seconds
}


def redact(text: str) -> str:
    """Hide API keys in anything that gets logged or saved."""
    return _SECRET_PARAM.sub(r"\1***", text)


class MissingContact(Exception):
    """SEC_CONTACT_NAME / SEC_CONTACT_EMAIL are not set in .env. An ordinary error (not a
    program exit), so one pipeline needing SEC never stops the rest of a scheduled run."""


class HostBlocked(Exception):
    """The host refused this computer (403) and is off limits for this run."""

    def __init__(self, host: str, detail: str = ""):
        super().__init__(f"{host} is blocked: {detail}" if detail else f"{host} is blocked")
        self.host = host
        self.detail = detail


@dataclass
class Response:
    url: str
    status: int                 # 0 = no answer (timeout, connection error)
    content: bytes = b""
    headers: dict = field(default_factory=dict)
    method: str = "http"        # "http" or "browser"
    note: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.content.decode("utf-8-sig", errors="replace"))


def looks_blocked(status: int, text: str) -> bool:
    if status == 403:
        return True
    if status in (200, 404):
        return False
    head = text[:3000].lower()
    return any(m in head for m in BLOCK_MARKERS)


def _retry_after(headers: dict) -> float:
    try:
        return max(0.0, float(headers.get("Retry-After", 0)))
    except (TypeError, ValueError):
        return 0.0


class Fetcher:
    def __init__(self, cfg: Config, run_ts: str | None = None, log=None, session=None,
                 sleep=time.sleep, clock=time.monotonic, wall=time.time):
        self.cfg = cfg
        self.run_ts = run_ts or storage.now_utc()
        self.print = log or (lambda *a, **k: None)
        self.log: list[dict] = []           # fetch_log rows not yet written
        self._session = session
        self._sleep = sleep
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._next_ok: dict[str, float] = {}      # host -> earliest clock time of next request
        self._blocked: dict[str, str] = {}        # host -> reason, for this run
        self._failures: dict[str, int] = {}       # host -> requests in a row answered with a server error
        self._no_answer: dict[str, int] = {}      # host -> requests in a row with no answer at all
        self._browser = None
        self._browser_failed = False              # no browser could start: plain requests instead
        self.pacer = Pacer(cfg, wall=wall)
        self.save_dir = None                      # set by `diagnose` to keep every response

    # Policies -------------------------------------------------------------------
    def policy(self, host: str) -> dict:
        pol = dict(DEFAULT_POLICY)
        pol.update(self.cfg.get("fetch.default", {}) or {})
        hosts = self.cfg.get("fetch.hosts", {}) or {}
        best = ""
        for suffix in hosts:
            s = str(suffix).lower()
            if (host == s or host.endswith("." + s)) and len(s) > len(best):
                best = s
        if best:
            pol.update(hosts[best] or {})
        return pol

    def _user_agent(self, kind: str) -> str:
        if kind == "browser":
            return FIREFOX_UA
        contact = self.cfg.sec_user_agent
        if kind == "sec":
            if not contact:
                raise MissingContact("SEC requests need SEC_CONTACT_NAME and SEC_CONTACT_EMAIL in .env "
                                     "(notepad .env).")
            return contact
        return f"gov-contracts-scrapper/{__version__}" + (f" ({contact})" if contact else "")

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            self._session = requests.Session()
        return self._session

    # Blocks ----------------------------------------------------------------------
    def _blocks_path(self):
        return self.cfg.cache / "blocks.json"

    def _load_blocks(self) -> dict:
        try:
            return json.loads(self._blocks_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def blocked_reason(self, host: str) -> str | None:
        """Why a host is off limits right now (this run's block or a saved cooldown)."""
        if host in self._blocked:
            return self._blocked[host]
        rec = self._load_blocks().get(host)
        if rec:
            try:
                until = datetime.fromisoformat(rec["until_utc"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                return None
            if datetime.fromtimestamp(self._wall(), timezone.utc) < until:
                return f"blocked at {rec.get('blocked_utc')}, cooling down until {rec['until_utc']}"
        return None

    def _mark_blocked(self, host: str, status: int, url: str) -> None:
        now = datetime.fromtimestamp(self._wall(), timezone.utc)
        minutes = float(self.cfg.get("fetch.block_cooldown_minutes", 90))
        until = now + timedelta(minutes=minutes)
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        self._blocked[host] = f"HTTP {status} at {now.strftime(fmt)}"
        blocks = self._load_blocks()
        blocks[host] = {"blocked_utc": now.strftime(fmt), "until_utc": until.strftime(fmt),
                        "status": status, "url": redact(url)}
        try:
            storage.atomic_write_text(self._blocks_path(), json.dumps(blocks, indent=1))
        except OSError:
            pass
        self.print(f"  BLOCKED by {host} (HTTP {status}). No more requests to it this run; "
                   f"next attempt after {until.strftime(fmt)}.")

    def _note_result(self, host: str, status: int) -> None:
        """Circuit breaker, so an unreachable site cannot eat the whole time box. After its
        retries, a request that got NO answer at all (no internet, site down, timeout) counts
        towards `fetch.max_no_answer` (2); one answered with a server error (5xx) counts towards
        `fetch.max_consecutive_failures` (5). Reaching either leaves the host alone for the rest
        of the run (not remembered: the next run tries again). Any other answer resets both."""
        if status and status < 500:
            self._failures[host] = self._no_answer[host] = 0
            return
        counter, setting, default = ((self._no_answer, "fetch.max_no_answer", 2) if status == 0
                                     else (self._failures, "fetch.max_consecutive_failures", 5))
        counter[host] = counter.get(host, 0) + 1
        limit = int(self.cfg.get(setting, default))
        if limit > 0 and counter[host] >= limit:
            what = "got no answer" if status == 0 else "got a server error"
            self._blocked[host] = f"unreachable ({counter[host]} requests in a row {what}); skipped until the next run"
            self.print(f"  {host}: {self._blocked[host]}")
            raise HostBlocked(host, self._blocked[host])

    # Pacing ------------------------------------------------------------------------
    def _host_lock(self, host: str) -> threading.Lock:
        with self._lock:
            return self._host_locks.setdefault(host, threading.Lock())

    def _wait_turn(self, host: str) -> None:
        wait = self._next_ok.get(host, 0.0) - self._clock()
        if wait > 0:
            self._sleep(wait)

    def _set_next(self, host: str, pol: dict, extra: float = 0.0) -> None:
        pause = self.pacer.delay(host, pol) + random.uniform(0, float(pol["jitter_seconds"]))
        self._next_ok[host] = max(self._next_ok.get(host, 0.0), self._clock() + max(pause, extra))

    def _rate_headers_wait(self, headers: dict) -> float:
        """Seconds to wait when the site's rate-limit headers say the allowance is used up."""
        try:
            if int(headers.get("X-RateLimit-Remaining", "1")) > 0:
                return 0.0
            reset = float(headers.get("X-RateLimit-Reset", 0))
        except (TypeError, ValueError):
            return 0.0
        return min(max(0.0, reset - self._wall()) + 0.5, 120.0) if reset else 0.0

    # Requests -----------------------------------------------------------------------
    def _send(self, method: str, url: str, pol: dict, headers: dict, params, json_body) -> Response:
        if pol["engine"] == "camoufox" and method == "GET" and not self._browser_failed:
            resp = self._browser_get(url + ("?" + urlencode(params) if params else ""))
            if resp is not None:
                return resp
        try:
            r = self.session.request(method, url, params=params, json=json_body, headers=headers,
                                     timeout=float(pol["timeout_seconds"]))
            return Response(r.url, r.status_code, r.content, dict(r.headers), "http")
        except requests.RequestException as e:
            return Response(url, 0, b"", {}, "http", note=type(e).__name__)

    def _browser_get(self, url: str) -> Response | None:
        """The page through the browser, or None when no browser can be started."""
        from .browser import BrowserService, BrowserUnavailable   # lazy: only this engine needs it

        if self._browser is None:
            self._browser = BrowserService(self.cfg, log=self.print)
        try:
            status, html = self._browser.get(url)
        except BrowserUnavailable as e:
            self._browser_failed = True
            self.print(f"  {e} Using plain requests for the rest of this run.")
            return None
        return Response(url, status, html.encode("utf-8"), {}, "browser")

    def request(self, url: str, source: str, *, method: str = "GET", params: dict | None = None,
                headers: dict | None = None, json_body=None) -> Response:
        """One request, paced and retried by the host's policy.

        Returns the Response (check `.ok` / `.status`; a 404 is returned, not raised).
        Raises HostBlocked when the host is off limits or answers 403 with stop_on_403.
        """
        host = (urlparse(url).hostname or "").lower()
        pol = self.policy(host)
        reason = self.blocked_reason(host)
        if reason:
            raise HostBlocked(host, reason)
        hdrs = {"User-Agent": self._user_agent(str(pol["user_agent"]))}
        if pol["user_agent"] == "browser":
            hdrs.update(BROWSER_HEADERS)
        hdrs.update(headers or {})
        shown = redact(url + ("?" + urlencode(params) if params else ""))
        retries = int(pol["max_retries"])
        with self._host_lock(host):
            if host in self._blocked:                    # another worker hit the block meanwhile
                raise HostBlocked(host, self._blocked[host])
            resp = Response(url, 0)
            for attempt in range(retries + 1):
                self._wait_turn(host)
                t0 = self._clock()
                resp = self._send(method, url, pol, hdrs, params, json_body)
                elapsed = int((self._clock() - t0) * 1000)
                blocked = looks_blocked(resp.status, resp.text if resp.status not in (200, 0) else "")
                refused = blocked or resp.status in (429, 503)
                if refused or resp.ok or resp.status == 404:
                    self.pacer.feedback(host, pol, not refused, _retry_after(resp.headers))
                self._set_next(host, pol, self._rate_headers_wait(resp.headers))
                self._record(source, shown, resp, elapsed,
                             "blocked" if blocked else (resp.note or ""))
                if blocked and pol["stop_on_403"]:
                    self._mark_blocked(host, resp.status, url)
                    raise HostBlocked(host, self._blocked[host])
                retryable = resp.status == 0 or resp.status == 429 or resp.status >= 500
                if not retryable or attempt == retries:
                    self._note_result(host, resp.status)
                    return resp
                backoff = min(float(pol["delay_seconds"]) * 2 ** (attempt + 1) + 2, 300.0)
                backoff = max(backoff, self.pacer.delay(host, pol) if pol["adaptive"] else 0.0)
                wait = max(backoff, _retry_after(resp.headers))
                self.print(f"  {host}: HTTP {resp.status or 'no answer'}; waiting {wait:.0f}s "
                           f"(retry {attempt + 1}/{retries})")
                self._next_ok[host] = self._clock() + wait
            return resp

    def get(self, url: str, source: str, **kw) -> Response:
        return self.request(url, source, method="GET", **kw)

    def download(self, url: str, source: str, dest, if_modified_since: str | None = None,
                 compress: bool = True) -> Response:
        """Stream a large file to `dest` (gzip-compressed by default) without holding it in
        memory. Written to a temp file and renamed, so a broken download never replaces a
        good copy. With `if_modified_since` (the Last-Modified value of the copy on disk) an
        unchanged file answers 304 and nothing is downloaded. The Response has no content;
        check `.status` (200 = new file saved, 304 = unchanged) and `.headers`.
        """
        import gzip
        import os
        from pathlib import Path

        host = (urlparse(url).hostname or "").lower()
        pol = self.policy(host)
        reason = self.blocked_reason(host)
        if reason:
            raise HostBlocked(host, reason)
        hdrs = {"User-Agent": self._user_agent(str(pol["user_agent"]))}
        if if_modified_since:
            hdrs["If-Modified-Since"] = if_modified_since
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        with self._host_lock(host):
            self._wait_turn(host)
            t0, size, note = self._clock(), 0, ""
            try:
                with self.session.get(url, headers=hdrs, stream=True,
                                      timeout=float(pol["timeout_seconds"])) as r:
                    status, headers = r.status_code, dict(r.headers)
                    if status == 200:
                        opener = gzip.open(tmp, "wb", compresslevel=5) if compress else open(tmp, "wb")
                        with opener as fh:
                            for chunk in r.iter_content(chunk_size=1 << 20):
                                fh.write(chunk)
                                size += len(chunk)
                        os.replace(tmp, dest)
            except (requests.RequestException, OSError) as e:
                status, headers, note = 0, {}, type(e).__name__
                try:
                    tmp.unlink()
                except OSError:
                    pass
            self._set_next(host, pol)
            resp = Response(url, status, b"", headers, "http", note=note)
            row = {"run_ts": self.run_ts, "source": source, "url": redact(url), "status": status,
                   "method": "download", "ok": status in (200, 304), "note": note,
                   "elapsed_ms": int((self._clock() - t0) * 1000), "bytes": size}
            with self._lock:
                self.log.append(row)
            if looks_blocked(status, "") and pol["stop_on_403"]:
                self._mark_blocked(host, status, url)
                raise HostBlocked(host, self._blocked[host])
            self._note_result(host, status)
            return resp

    def post_json(self, url: str, source: str, body, **kw) -> Response:
        return self.request(url, source, method="POST", json_body=body, **kw)

    def get_json(self, url: str, source: str, **kw):
        """Parsed JSON of a GET, or None when the request failed or the body is not JSON."""
        resp = self.get(url, source, **kw)
        if not resp.ok:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    # Log ----------------------------------------------------------------------------
    def _record(self, source: str, shown_url: str, resp: Response, elapsed_ms: int, note: str) -> None:
        row = {"run_ts": self.run_ts, "source": source, "url": shown_url, "status": resp.status,
               "method": resp.method, "ok": resp.ok, "note": note, "elapsed_ms": elapsed_ms,
               "bytes": len(resp.content)}
        with self._lock:
            self.log.append(row)
            n = len(self.log)
        if self.save_dir is not None:
            self._save_debug(n, resp)

    def _save_debug(self, n: int, resp: Response) -> None:
        ctype = str(resp.headers.get("Content-Type", "")).lower()
        ext = "json" if "json" in ctype else "csv" if "csv" in ctype else "html"
        self.save_dir.mkdir(parents=True, exist_ok=True)
        (self.save_dir / f"{n:03d}_{resp.method}_{resp.status}.{ext}").write_bytes(resp.content)
        with open(self.save_dir / "index.txt", "a", encoding="utf-8") as fh:
            fh.write(f"{n:03d} {resp.status} {redact(resp.url)}\n")

    def flush_log(self) -> None:
        """Write the fetch log rows collected so far to the fetch_log table."""
        with self._lock:
            rows, self.log = self.log, []
        storage.append(self.cfg, "fetch_log", rows, self.run_ts)

    def close(self) -> None:
        try:
            self.pacer.save()
            self.flush_log()
        finally:
            if self._browser is not None:
                self._browser.close()
            if self._session is not None:
                self._session.close()
