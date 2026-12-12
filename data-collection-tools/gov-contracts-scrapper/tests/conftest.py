"""Shared test setup. Tests never touch the network and never write outside pytest's
temporary folder."""

import pytest

from gov_contracts_scrapper import datadir
from gov_contracts_scrapper.config import Config


@pytest.fixture
def cfg(tmp_path):
    """A config whose project folder and data folder are both in a temporary folder."""
    c = Config(root=tmp_path, data_dir=tmp_path / "data", settings={
        "fetch": {
            "block_cooldown_minutes": 90,
            "default": {"delay_seconds": 1.0, "jitter_seconds": 0.0, "max_retries": 2},
            "hosts": {
                "war.gov": {"delay_seconds": 1.2, "jitter_seconds": 0.0, "max_retries": 1,
                            "stop_on_403": True, "user_agent": "browser"},
                "sec.gov": {"delay_seconds": 0.2, "user_agent": "sec"},
            },
        },
    }, env={"SEC_CONTACT_NAME": "Test Person", "SEC_CONTACT_EMAIL": "test@example.com",
            "ALPACA_API_KEY": "KEY123", "ALPACA_SECRET_KEY": "SECRET456"})
    datadir.require(c)
    return c


class FakeResp:
    def __init__(self, status=200, body=b"ok", headers=None, url="https://example.com/"):
        self.status_code = status
        self.content = body if isinstance(body, bytes) else body.encode()
        self.headers = headers or {}
        self.url = url


class FakeSession:
    """Stands in for requests.Session: returns queued responses and records the calls."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": params, "json": json,
                           "headers": headers})
        r = self.responses.pop(0) if self.responses else FakeResp()
        if isinstance(r, Exception):
            raise r
        r.url = url
        return r

    def close(self):
        pass


class FakeTime:
    """A clock that only moves when something sleeps, so pacing can be measured exactly."""

    def __init__(self, start=1_800_000_000.0):
        self.now = start
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


@pytest.fixture
def fake_time():
    return FakeTime()
