"""Signed-in Amazon review paging: uses the session when active, marks it expired when Amazon asks to sign in."""

from types import SimpleNamespace

import pytest

from retail_scrapper.collectors import amazon
from retail_scrapper.config import load_config

MEMBER_HEADER = '<span id="nav-link-accountList-nav-line-1">Hello, Test User</span>'
GUEST_HEADER = '<span id="nav-link-accountList-nav-line-1">Hello, sign in</span>'


def review(i, date):
    return (f'<div data-hook="review" id="R{i}"><i data-hook="review-star-rating"><span>1.0 out of 5 stars</span></i>'
            f'<a data-hook="review-title"><span>Broke {i}</span></a>'
            f'<span data-hook="review-date">Reviewed in the United States on {date}</span>'
            f'<span data-hook="review-body">Stopped working.</span></div>')


class FakeFetcher:
    def __init__(self, pages):
        self.pages, self.log, self.urls = pages, [], []

    def get(self, url, retailer, **kw):
        self.urls.append(url)
        if "/product-reviews/" in url:
            n = int(url.rsplit("pageNumber=", 1)[1])
            html = self.pages.get(n, MEMBER_HEADER)
        else:
            html = MEMBER_HEADER + '<span id="productTitle">Thing</span>' + review(0, "October 1, 2026")
        return SimpleNamespace(text=html, blocked=False, status=200)


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(amazon, "SESSION_FILE", tmp_path / "amazon_session.json")


def test_header_detection():
    assert amazon.is_signed_in(MEMBER_HEADER)
    assert not amazon.is_signed_in(GUEST_HEADER)
    assert amazon.is_signin_page(GUEST_HEADER)
    assert not amazon.is_signin_page(MEMBER_HEADER + review(1, "October 1, 2026"))


def test_guest_mode_uses_product_page_only(session):
    f = FakeFetcher({})
    a = amazon.Amazon(f, load_config())
    prod, revs = a.product({"product_id": "B0X"})
    assert len(revs) == 1 and not any("/product-reviews/" in u for u in f.urls)


def test_signed_in_pages_until_cutoff(session):
    amazon.set_session_status("www.amazon.com", "active")
    pages = {1: MEMBER_HEADER + review(1, "October 30, 2026") + review(2, "October 28, 2026"),
             2: MEMBER_HEADER + review(3, "October 20, 2026") + review(4, "October 10, 2026"),
             3: MEMBER_HEADER + review(5, "October 5, 2026")}
    f = FakeFetcher(pages)
    a = amazon.Amazon(f, load_config())
    a.cutoff = "2026-10-15"
    prod, revs = a.product({"product_id": "B0X"})
    assert [r["review_id"] for r in revs] == ["R1", "R2", "R3", "R4"]   # stopped after page 2
    assert sum("/product-reviews/" in u for u in f.urls) == 2


def test_expired_session_is_flagged(session):
    amazon.set_session_status("www.amazon.com", "active")
    f = FakeFetcher({1: GUEST_HEADER + '<form name="signIn"></form>'})
    a = amazon.Amazon(f, load_config())
    prod, revs = a.product({"product_id": "B0X"})
    assert len(revs) == 1                                      # fell back to the product page's reviews
    assert amazon.session_status("www.amazon.com") == "expired"
    assert f.log[-1]["note"] == "amazon sign-in expired"


def test_profile_dir_is_dedicated(tmp_path, monkeypatch):
    from retail_scrapper import config

    monkeypatch.setattr(config, "PROFILES", tmp_path / "profiles")
    cfg = load_config()
    path = config.profile_dir(cfg)
    # Camoufox (default) uses "scrapping"; each Playwright browser has its own profile, so
    # two different Firefox builds never open the same one.
    assert path == tmp_path / "profiles" / "scrapping" and path.is_dir()
    assert config.profile_dir(cfg, "firefox").name == "scrapping-firefox"
    cfg.engine = "chromium"
    assert config.profile_dir(cfg).name == "scrapping-chromium"


def test_review_paging_stops_when_pages_repeat(monkeypatch):
    from retail_scrapper.collectors import amazon
    from retail_scrapper.config import load_config
    from retail_scrapper.fetch import Fetcher, Page

    rev = ('<div data-hook="review" id="R1"><span data-hook="review-date">Reviewed in the United States on '
           'October 25, 2026</span><i data-hook="review-star-rating"><span>5.0 out of 5 stars</span></i>'
           '<span data-hook="review-body">Great</span></div>')
    calls = []
    monkeypatch.setattr(Fetcher, "get", lambda self, url, retailer, **kw: calls.append(url) or Page(url, 200, rev * 3, "browser", False))
    monkeypatch.setattr(amazon, "is_signin_page", lambda html: False)
    cfg = load_config()
    a = amazon.Amazon(Fetcher(cfg), cfg)
    a.cutoff = "2025-01-01"
    out, seen = [], set()
    assert a._read_filter("B0TEST", None, out, seen) is True
    assert len(calls) == 2                       # page 2 repeated page 1: stopped, not 10 pages x 6 lists


def test_deliver_to_outside_us_is_detected():
    from retail_scrapper.collectors import amazon
    from retail_scrapper.config import load_config
    from retail_scrapper.fetch import Fetcher

    cfg = load_config()
    a = amazon.Amazon(Fetcher(cfg), cfg)
    assert a.needs_us_address('<span id="glow-ingress-line2"> Canada </span>')
    assert not a.needs_us_address('<span id="glow-ingress-line2"> New York 10001 </span>')
    assert not amazon.AmazonCA(Fetcher(cfg), cfg).needs_us_address('<span id="glow-ingress-line2"> Canada </span>')
