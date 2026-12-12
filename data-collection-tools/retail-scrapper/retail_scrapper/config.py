"""Loads config.yaml and defines the project's folder layout."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import os

import yaml

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Read KEY=value lines from .env (personal details live here, never in config.yaml).

    Real environment variables win over the file, so a value can also be set in Windows.
    """
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip().strip('"').strip("'")
    for key in list(values):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


# -- folders ---------------------------------------------------------------------------------
# DATA_DIR and REPORTS_DIR in .env can move the data and the reports elsewhere, e.g. a USB
# drive (REPORTS_DIR=E:\retail-reports). If that drive isn't plugged in:
# - reports are written to the shared reports folder and a warning says so;
# - collected data is never written anywhere else: commands stop (data_dir_problem()).
FOLDER_NOTES: list[str] = []


def _folder(env: dict, key: str, default: Path) -> tuple[Path, bool]:
    """(folder, usable). A relative path is taken from the project folder."""
    raw = env.get(key, "").strip()
    if not raw:
        return default, True
    p = Path(os.path.expandvars(raw)).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    drive = Path(p.anchor) if p.anchor else None
    return p, bool(drive is None or drive.exists())


_ENV = load_env()
# Default: the shared data folder for all data-collection tools,
# <repo>\data\retail-scrapper (two levels up from this project, wherever the repo is):
#   raw\ cache\ debug\   collected snapshots, downloads, failed pages
#   chart-data\          stock prices: daily bars, 1-minute bars, corporate actions
#   reports\             every report (latest.md, monthly\, on-demand\, signals\, edge\)
SHARED_DATA = ROOT.parent.parent / "data" / "retail-scrapper"
DATA, DATA_OK = _folder(_ENV, "DATA_DIR", SHARED_DATA)
RAW = DATA / "raw"            # Parquet files written by collectors, one folder per table
CACHE = DATA / "cache"        # SEC/TMX downloads, product lists, screening results
DEBUG = DATA / "debug"        # Saved HTML from failed or diagnosed pages
CHART_DATA = DATA / "chart-data"    # stock prices: daily\, bars_1min\, corporate actions
PROFILES = ROOT / "data" / "profiles"   # the scraper's own browser profile(s), always in the project
REFERENCE = ROOT / "reference"
# Default: the reports folder inside the shared data folder, <repo>\data\retail-scrapper\reports
SHARED_REPORTS = SHARED_DATA / "reports"
REPORTS, _reports_ok = _folder(_ENV, "REPORTS_DIR", SHARED_REPORTS)
if not _reports_ok:
    FOLDER_NOTES.append(f"REPORTS_DIR ({REPORTS}) is not available (drive not plugged in?): "
                        f"reports go to {SHARED_REPORTS} this time.")
    REPORTS = SHARED_REPORTS
LOGS = ROOT / "logs"

for _p in ([RAW, CACHE, DEBUG] if DATA_OK else []) + [REPORTS, LOGS, PROFILES]:
    try:
        _p.mkdir(parents=True, exist_ok=True)
    except OSError as _e:   # e.g. a read-only or full USB drive
        FOLDER_NOTES.append(f"cannot create {_p}: {_e}")


def data_dir_problem() -> str:
    """A message when DATA_DIR points at a drive that isn't there; empty when all is well."""
    if DATA_OK:
        return ""
    return (f"DATA_DIR in .env is {DATA}, but that drive isn't available (USB drive unplugged, or it "
            "got another letter). Nothing was collected or written. Plug the drive in, or empty "
            "DATA_DIR in .env to use the shared data folder.")


@dataclass
class Config:
    # (see config.yaml for what each setting does)
    sec_user_agent: str
    universe_mode: str
    skip_non_product_industries: bool
    refresh_days: int
    screen_retailer: str
    screen_recheck_days: int
    screen_max_per_run: int
    retailers: list[str]
    max_products_per_brand: int
    max_reviews_per_product: int
    delay_seconds: float
    store_delays: dict
    bestbuy_api_key: str
    browser_fallback: bool
    engine: str                 # 'camoufox' (default), 'firefox' or 'chromium'
    humanize: bool              # Camoufox humanize cursor movement
    lite_pages: bool            # browser reads that only need the HTML skip scripts/images/styles
    block_images: bool          # Abort image/font requests at the route level (5-10x faster, may trip Akamai)
    browser: str                # fallback engine when engine=camoufox fails; also the engine when engine is 'firefox'/'chromium'
    browser_profile: str
    browser_tabs: int
    parallel_stores: bool
    headless: bool
    max_review_pages: int
    max_search_pages: int
    history_days: int
    detail_refresh_days: int
    collect_every_days: int
    max_hours: float
    period: str
    baseline_periods: int
    min_reviews: int
    tone_alert: float

    adaptive_delay: bool = True
    min_delay_seconds: float = 0.5
    max_delay_seconds: float = 90.0
    store_min_delays: dict = field(default_factory=dict)
    respect_robots: bool = False           # obey Disallow (never fetch disallowed URLs)
    respect_crawl_delay: bool = False      # honor robots.txt Crawl-delay as a hard floor
    shelf_first: bool = True
    target_review_clicks: int = 40
    store_lanes: int = 2                   # product pages of one store read with overlap
    site_workers: int = 8                  # brand sites / Shopify stores read side by side
    brand_site_pages_per_run: int = 1500   # product pages read per brand-owned site per run (0 = all)
    store_history_days: dict = field(default_factory=dict)   # first-read review history per store
    detail_min_new: dict = field(default_factory=dict)       # new ratings needed before a product page is re-read
    detail_max_wait_days: int = 7          # ...but never wait longer than this once any new rating shows
    velocity_exclude: list = field(default_factory=lambda: ["amazon", "amazon_ca", "homedepot"])
    backfill_months: int = 24              # Wayback Machine backfill: how far back
    backfill_top_products: int = 10        # ...for this many most-reviewed products per brand and store
    benchmark: str = "SPY"                 # forward returns are measured against this
    detail_coverage: float = 1.0           # product pages only for products holding this share of a brand's ratings
    detail_min_products: int = 5           # ...but at least this many per brand and store
    reviews_via_feed: bool = True          # read reviews from the store's review feed without opening the product page
    retailer_tickers: dict = field(default_factory=dict)   # store -> the retailer's own ticker
    # Stock prices (run.bat prices): chart-data, see prices.py
    alpaca_key: str = ""                   # ALPACA_API_KEY in .env (free market-data key)
    alpaca_secret: str = ""                # ALPACA_SECRET_KEY in .env
    price_start: str = "2016-01-04"        # first day of daily price history
    price_benchmarks: list = field(default_factory=lambda: ["SPY", "IWM", "XRT", "XLP", "XLY", "XIC.TO"])
    price_full_refresh_days: int = 30      # re-download a ticker's whole history at least this often
    price_minute_bars: bool = True          # 1-minute bars with extended hours (Alpaca, US listings)
    price_bars_start: str = "2019-01-02"
    price_max_minutes: float = 60           # time box for minute bars inside `all` / `scheduled`
    price_overnight_max_minutes: float = 360  # `run.bat prices --overnight` (schedule.bat prices)
    price_max_disk_gb: float = 200          # everything under chart-data stays below this
    price_requests_per_minute: int = 180
    price_zstd_level_bars: int = 9

    def history_days_for(self, retailer: str) -> int:
        """How far back the first read of a product's reviews goes at one store."""
        return int(self.store_history_days.get(retailer, self.history_days))

    def detail_min_new_for(self, retailer: str) -> int:
        return max(1, int(self.detail_min_new.get(retailer, 1)))

    def delay_for(self, retailer: str) -> float:
        """Starting seconds between requests to one store: its own setting, or the default."""
        return self.store_delays.get(retailer, self.delay_seconds)

    def min_delay_for(self, retailer: str) -> float:
        """Shortest wait the adaptive pacing may reach for one store (before learned floor)."""
        return self.store_min_delays.get(retailer, self.min_delay_seconds)


def load_config(path: Path | None = None) -> Config:
    path = path or ROOT / "config.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    env = load_env()
    name = env.get("SEC_CONTACT_NAME", "")
    email = env.get("SEC_CONTACT_EMAIL", "")
    sched = raw.get("schedule", {})
    u = raw.get("universe", {})
    s = raw.get("screening", {})
    c = raw.get("collection", {})
    r = raw.get("report", {})
    engine = str(c.get("engine", "camoufox")).lower()
    if engine not in ("camoufox", "firefox", "chromium"):
        raise SystemExit("collection.engine must be 'camoufox', 'firefox' or 'chromium'")
    browser = str(c.get("browser", "firefox")).lower()
    if browser not in ("firefox", "chromium"):
        raise SystemExit("collection.browser (fallback engine) must be 'firefox' or 'chromium'")
    return Config(
        sec_user_agent=f"{name} {email}".strip() if (name or email) else raw.get("sec_user_agent", ""),
        universe_mode=u.get("mode", "watchlist"),
        skip_non_product_industries=bool(u.get("skip_non_product_industries", True)),
        refresh_days=int(u.get("refresh_days", 30)),
        screen_retailer=s.get("retailer", "amazon"),
        screen_recheck_days=int(s.get("recheck_days", 90)),
        screen_max_per_run=int(s.get("max_per_run", 400)),
        retailers=list(c.get("retailers", ["amazon", "walmart", "target", "canadian_tire", "shoppers"])),
        max_products_per_brand=int(c.get("max_products_per_brand", 0)),
        max_reviews_per_product=int(c.get("max_reviews_per_product", 0)),
        delay_seconds=float(c.get("delay_seconds", 6)),
        store_delays={str(k): float(v) for k, v in (c.get("store_delays") or {}).items()},
        bestbuy_api_key=env.get("BESTBUY_API_KEY", "") or os.environ.get("BESTBUY_API_KEY", ""),
        browser_fallback=bool(c.get("browser_fallback", True)),
        engine=engine,
        humanize=bool(c.get("humanize", True)),
        block_images=bool(c.get("block_images", True)),
        lite_pages=bool(c.get("lite_pages", True)),
        browser=browser,
        browser_profile=str(c.get("browser_profile", "scrapping")).strip() or "scrapping",
        browser_tabs=int(c.get("browser_tabs", 5)),
        parallel_stores=bool(c.get("parallel_stores", True)),
        headless=bool(c.get("headless", True)),
        max_review_pages=int(c.get("max_review_pages", 0)),
        max_search_pages=int(c.get("max_search_pages", 0)),
        history_days=int(c.get("history_days", 365)),
        detail_refresh_days=int(c.get("detail_refresh_days", 28)),
        collect_every_days=int(sched.get("collect_every_days", 7)),
        max_hours=float(c.get("max_hours", 6)),
        period=r.get("period", "quarter"),
        baseline_periods=int(r.get("baseline_periods", 4)),
        min_reviews=int(r.get("min_reviews", 30)),
        tone_alert=float(r.get("tone_alert", -0.05)),
        adaptive_delay=bool(c.get("adaptive_delay", True)),
        min_delay_seconds=float(c.get("min_delay_seconds", 0.5)),
        max_delay_seconds=float(c.get("max_delay_seconds", 90)),
        store_min_delays={str(k): float(v) for k, v in (c.get("store_min_delays") or {}).items()},
        respect_robots=bool(c.get("respect_robots", False)),
        respect_crawl_delay=bool(c.get("respect_crawl_delay", False)),
        shelf_first=bool(c.get("shelf_first", True)),
        target_review_clicks=int(c.get("target_review_clicks", 40)),
        site_workers=int(c.get("site_workers", 8)),
        store_lanes=int(c.get("store_lanes", 2)),
        brand_site_pages_per_run=int(c.get("brand_site_pages_per_run", 1500)),
        store_history_days={str(k): int(v) for k, v in (c.get("store_history_days") or {}).items()},
        detail_min_new={str(k): int(v) for k, v in (c.get("detail_min_new") or {}).items()},
        detail_max_wait_days=int(c.get("detail_max_wait_days", 7)),
        velocity_exclude=list(r.get("velocity_exclude", ["amazon", "amazon_ca", "homedepot"])),
        backfill_months=int((raw.get("backfill") or {}).get("months", 24)),
        backfill_top_products=int((raw.get("backfill") or {}).get("top_products", 10)),
        benchmark=str(r.get("benchmark", "SPY")),
        detail_coverage=float(c.get("detail_coverage", 1.0)),
        detail_min_products=int(c.get("detail_min_products", 5)),
        reviews_via_feed=bool(c.get("reviews_via_feed", True)),
        retailer_tickers={str(k): str(v) for k, v in (r.get("retailer_tickers") or {}).items()},
        alpaca_key=env.get("ALPACA_API_KEY", ""),
        alpaca_secret=env.get("ALPACA_SECRET_KEY", ""),
        price_start=str((raw.get("prices") or {}).get("start", "2016-01-04")),
        price_benchmarks=[str(b) for b in ((raw.get("prices") or {}).get("benchmarks")
                                           or ["SPY", "IWM", "XRT", "XLP", "XLY", "XIC.TO"])],
        price_full_refresh_days=int((raw.get("prices") or {}).get("full_refresh_days", 30)),
        price_minute_bars=bool((raw.get("prices") or {}).get("minute_bars", True)),
        price_bars_start=str((raw.get("prices") or {}).get("bars_start", "2019-01-02")),
        price_max_minutes=float((raw.get("prices") or {}).get("max_minutes", 60)),
        price_overnight_max_minutes=float((raw.get("prices") or {}).get("overnight_max_minutes", 360)),
        price_max_disk_gb=float((raw.get("prices") or {}).get("max_disk_gb", 200)),
        price_requests_per_minute=int((raw.get("prices") or {}).get("requests_per_minute", 180)),
        price_zstd_level_bars=int((raw.get("prices") or {}).get("zstd_level_bars", 9)),
    )


def profile_name(cfg: Config, engine: str | None = None) -> str:
    """Profile folder name for a browser engine: "scrapping" for Camoufox, and
    "scrapping-firefox" / "scrapping-chromium" for Playwright's browsers.

    Each engine gets its own profile because Camoufox and Playwright ship different
    Firefox builds: a profile last opened by a newer Firefox can be refused or damaged by
    an older one, which would also lose the Amazon sign-in kept in it.
    """
    engine = engine or cfg.engine
    return cfg.browser_profile if engine == "camoufox" else f"{cfg.browser_profile}-{engine}"


def profile_dir(cfg: Config, engine: str | None = None) -> Path:
    """Folder of the scraper's dedicated browser profile for an engine (default: the
    configured one), e.g. data/profiles/scrapping. None of them touch the Firefox installed
    on this computer.
    """
    path = PROFILES / profile_name(cfg, engine)
    path.mkdir(parents=True, exist_ok=True)
    return path
