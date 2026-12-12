import json

import pytest
import requests

from gov_contracts_scrapper import storage
from gov_contracts_scrapper.fetch import FIREFOX_UA, Fetcher, HostBlocked, MissingContact, redact

from conftest import FakeResp, FakeSession

WAR = "https://www.war.gov/News/Contracts/?Page=1"
DENIED = b"<HTML><H1>Access Denied</H1>Reference #18.abc https://errors.edgesuite.net/18.abc</HTML>"


def make(cfg, fake_time, responses):
    s = FakeSession(responses)
    f = Fetcher(cfg, run_ts="2026-11-13T22:05:00Z", session=s, sleep=fake_time.sleep,
                clock=fake_time.clock, wall=fake_time.clock)
    return f, s


def test_requests_to_one_host_are_spaced_by_its_delay(cfg, fake_time):
    f, s = make(cfg, fake_time, [])
    for _ in range(4):
        assert f.get(WAR, "dow").ok
    assert fake_time.sleeps == pytest.approx([1.2, 1.2, 1.2])       # war.gov: 1.2 s apart
    assert s.calls[0]["headers"]["User-Agent"] == FIREFOX_UA


def test_hosts_are_paced_independently(cfg, fake_time):
    f, _ = make(cfg, fake_time, [])
    f.get(WAR, "dow")
    f.get("https://api.usaspending.gov/api/v2/x/", "usaspending")    # other host: no wait
    assert fake_time.sleeps == []
    f.get("https://api.usaspending.gov/api/v2/x/", "usaspending")
    assert fake_time.sleeps == pytest.approx([1.0])                  # default policy


def test_first_403_stops_the_host_for_the_run_and_is_remembered(cfg, fake_time):
    f, s = make(cfg, fake_time, [FakeResp(), FakeResp(403, DENIED), FakeResp()])
    assert f.get(WAR, "dow").ok
    with pytest.raises(HostBlocked):
        f.get(WAR, "dow")
    with pytest.raises(HostBlocked):                                 # no further request is sent
        f.get("https://www.war.gov/News/Contracts/Contract/Article/1/", "dow")
    assert len(s.calls) == 2
    saved = json.loads((cfg.cache / "blocks.json").read_text())
    assert saved["www.war.gov"]["status"] == 403

    # A new run inside the cooldown does not touch the site either...
    f2, s2 = make(cfg, fake_time, [])
    with pytest.raises(HostBlocked) as e:
        f2.get(WAR, "dow")
    assert "cooling down" in str(e.value) and s2.calls == []
    # ...and after the cooldown it resumes.
    fake_time.now += 91 * 60
    f3, s3 = make(cfg, fake_time, [])
    assert f3.get(WAR, "dow").ok and len(s3.calls) == 1


def test_403_on_other_hosts_is_returned_not_fatal(cfg, fake_time):
    f, s = make(cfg, fake_time, [FakeResp(403, b"bad key"), FakeResp()])
    r = f.get("https://api.sam.gov/opportunities/v2/search", "sam")
    assert r.status == 403 and not r.ok
    assert f.get("https://api.sam.gov/opportunities/v2/search", "sam").ok


def test_429_waits_for_retry_after_then_succeeds(cfg, fake_time):
    f, s = make(cfg, fake_time, [FakeResp(429, b"slow down", {"Retry-After": "30"}), FakeResp(200, b"{}")])
    r = f.get("https://api.usaspending.gov/api/v2/x/", "usaspending")
    assert r.ok and len(s.calls) == 2
    assert fake_time.sleeps == pytest.approx([30])


def test_server_errors_and_timeouts_retry_with_growing_waits_then_give_up(cfg, fake_time):
    f, s = make(cfg, fake_time, [FakeResp(503, b"x"), requests.Timeout(), FakeResp(500, b"x")])
    r = f.get("https://api.usaspending.gov/api/v2/x/", "usaspending")
    assert r.status == 500 and len(s.calls) == 3                     # max_retries: 2
    assert fake_time.sleeps == pytest.approx([4.0, 6.0])


def test_unreachable_host_is_skipped_for_the_rest_of_the_run_only(cfg, fake_time):
    url = "https://api.usaspending.gov/api/v2/x/"
    f, s = make(cfg, fake_time, [requests.ConnectionError()] * 6 + [FakeResp()])
    assert f.get(url, "usaspending").status == 0         # no answer, even after 2 retries
    with pytest.raises(HostBlocked) as e:
        f.get(url, "usaspending")                       # second request with no answer: given up
    assert "got no answer" in str(e.value) and len(s.calls) == 6
    with pytest.raises(HostBlocked):
        f.get(url, "usaspending")                       # no more traffic this run
    assert len(s.calls) == 6 and f.get("https://www.sec.gov/x", "sec").ok        # other hosts are unaffected
    assert not (cfg.cache / "blocks.json").exists()     # not remembered: the next run tries again

    # Server errors get more chances, and any real answer in between resets the count.
    cfg.settings["fetch"]["default"]["max_retries"] = 0
    f2, s2 = make(cfg, fake_time, ([FakeResp(500, "x")] * 4 + [FakeResp(404, "x")]) * 2 + [FakeResp(503, "x")] * 5)
    for _ in range(10):
        f2.get(url, "usaspending")
    for _ in range(4):
        assert f2.get(url, "usaspending").status == 503
    with pytest.raises(HostBlocked) as e:
        f2.get(url, "usaspending")                      # the fifth server error in a row
    assert "server error" in str(e.value)


def test_404_is_returned_without_retry(cfg, fake_time):
    f, s = make(cfg, fake_time, [FakeResp(404, b"gone")])
    assert f.get(WAR, "dow").status == 404 and len(s.calls) == 1


def test_rate_limit_headers_delay_the_next_request(cfg, fake_time):
    reset = fake_time.now + 20
    f, s = make(cfg, fake_time, [
        FakeResp(200, b"{}", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(reset))}),
        FakeResp(200, b"{}")])
    url = "https://data.alpaca.markets/v2/stocks/SPY/bars"
    f.get(url, "alpaca")
    f.get(url, "alpaca")
    assert fake_time.sleeps == pytest.approx([20.5])


def test_sec_requests_carry_the_contact_user_agent(cfg, fake_time):
    f, s = make(cfg, fake_time, [])
    f.get("https://data.sec.gov/submissions/CIK0001069258.json", "sec")
    assert s.calls[0]["headers"]["User-Agent"] == "Test Person test@example.com"
    cfg.env.clear()
    with pytest.raises(MissingContact):
        f.get("https://www.sec.gov/files/company_tickers.json", "sec")


def test_get_json_and_post_json(cfg, fake_time):
    f, s = make(cfg, fake_time, [FakeResp(200, b'{"a": 1}'), FakeResp(200, b"<html>"), FakeResp(200, b'{"results": []}')])
    assert f.get_json("https://api.usaspending.gov/a", "usaspending") == {"a": 1}
    assert f.get_json("https://api.usaspending.gov/b", "usaspending") is None
    r = f.post_json("https://api.usaspending.gov/c", "usaspending", {"filters": {}})
    assert r.json() == {"results": []}
    assert s.calls[2]["method"] == "POST" and s.calls[2]["json"] == {"filters": {}}


def test_fetch_log_is_written_without_api_keys(cfg, fake_time):
    f, s = make(cfg, fake_time, [FakeResp(), FakeResp(403, DENIED)])
    f.get("https://api.sam.gov/opportunities/v2/search", "sam", params={"api_key": "SAMSECRET", "ptype": "a"},
          headers={"APCA-API-SECRET-KEY": "SECRET456"})
    with pytest.raises(HostBlocked):
        f.get(WAR, "dow")
    f.close()
    rows = storage.connect(cfg).execute(
        "SELECT source, url, status, ok, note FROM fetch_log ORDER BY source DESC").fetchall()
    assert rows[0][:4] == ("sam", "https://api.sam.gov/opportunities/v2/search?api_key=***&ptype=a", 200, True)
    assert rows[1][0] == "dow" and rows[1][2] == 403 and rows[1][4] == "blocked"
    assert "SAMSECRET" not in str(rows) and "SECRET456" not in str(rows)


def test_redact():
    assert redact("https://x/?api_key=abc123&ptype=a") == "https://x/?api_key=***&ptype=a"
    assert redact("https://x/?apiKey=abc") == "https://x/?apiKey=***"


def test_diagnose_saves_what_came_back(cfg, fake_time):
    f, _ = make(cfg, fake_time, [FakeResp(200, b"<html>list</html>", {"Content-Type": "text/html"}),
                                 FakeResp(200, b"{}", {"Content-Type": "application/json"})])
    f.save_dir = cfg.debug / "diagnose_test"
    f.get(WAR, "dow")
    f.get("https://api.usaspending.gov/a", "usaspending", params={"api_key": "K"})
    names = sorted(p.name for p in f.save_dir.iterdir())
    assert names == ["001_http_200.html", "002_http_200.json", "index.txt"]
    assert "api_key=K" not in (f.save_dir / "index.txt").read_text()
