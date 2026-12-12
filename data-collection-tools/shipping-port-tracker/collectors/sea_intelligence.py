"""
Sea-Intelligence global schedule reliability - free headline figure from their monthly press
release (the full report is paid). Scans the press room for reliability releases and pulls the
global on-time percentage. Headline-only and text-parsed: spot-check new rows.
Usage: python collectors/sea_intelligence.py
"""
import sys, os, re, html
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import get, session, upsert_csv, log, stamp

BASE = "https://www.sea-intelligence.com"
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"


def text_of(h):
    t = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", h)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))


def main():
    log("Sea-Intelligence schedule reliability")
    s = session(); idx = get(BASE + "/press-room", s).text
    links = sorted(set(re.findall(r'href="(/press-room/\d+-[^"]*reliability[^"]*)"', idx)))
    rows = []
    for l in links:
        t = text_of(get(BASE + l, s).text)
        m = re.search(rf"in ({MONTHS}) (\d{{4}})[^%]{{0,80}}?to (\d{{1,2}}\.\d)%", t)
        if m:
            mon = pd.to_datetime(f"1 {m.group(1)} {m.group(2)}").strftime("%Y-%m")
            rows.append({"month": mon, "global_reliability_pct": m.group(3), "source": BASE + l, "collected_utc": stamp()})
            log(f"  {mon}: {m.group(3)}%")
    if rows:
        p, n = upsert_csv(pd.DataFrame(rows), "sea_intelligence_reliability.csv", ["month"]); log(f"saved {p} ({n} months)")
    else:
        log("  no reliability figure found on current press-room page")


if __name__ == "__main__":
    main()
