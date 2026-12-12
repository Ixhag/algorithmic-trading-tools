"""
Official port-authority figures for specific regions (free):
  singapore - MPA monthly container throughput (data.gov.sg API, since 1995). Add more MPA
              datasets (vessel arrivals, bunker sales, cargo tonnage) by putting their ids from
              data.gov.sg in SG_DATASETS.
  pilbara   - Pilbara Ports monthly shipping figures: Port Hedland and Dampier throughput and iron
              ore exports (BHP, Fortescue, Mineral Resources, Rio Tinto), out ~2 weeks after month end.
  scfi      - Shanghai Containerized Freight Index composite (weekly, Fridays; routes are paid).
Usage: python collectors/regional_ports.py                 # all
       python collectors/regional_ports.py pilbara --months 24
"""
import sys, os, re, argparse, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, get, upsert_csv, log, stamp

SG_DATASETS = {"d_da030f7028200d19ffcbe4a2d71af39c": "container_throughput_kteu"}
PILBARA = ("https://www.pilbaraports.com.au/about-pilbara-ports/news,-media-and-statistics/news/"
           "{y}/{pub}/{mon}-{y2}-shipping-figures")
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]


def singapore():
    s = session()
    for ds, name in SG_DATASETS.items():
        rows, off = [], 0
        while True:
            j = get("https://data.gov.sg/api/action/datastore_search", s, params={"resource_id": ds, "limit": 1000, "offset": off}).json()
            recs = j["result"]["records"]; rows += recs; off += len(recs)
            if len(recs) < 1000: break
        df = pd.DataFrame(rows).drop(columns=["_id"], errors="ignore")
        p, n = upsert_csv(df, f"singapore_{name}.csv", ["month"]); log(f"Singapore {name}: {n} months, last {df.iloc[-1].tolist()}")


def parse_pilbara(t, month):
    rows = []
    for port in ["Port Hedland", "Dampier", "Ashburton"]:
        m = re.search(rf"Port of {port}[^.]*?throughput of ([\d.]+) ?Mt(?:, of which ([\d.]+) ?Mt was iron ore exports)?", t)
        if m: rows.append({"month": month, "port": port, "throughput_mt": m.group(1), "iron_ore_exports_mt": m.group(2)})
    return rows


def pilbara(n_months):
    from playwright.sync_api import sync_playwright
    today = dt.date.today().replace(day=1); rows = []
    with sync_playwright() as p:
        b = p.firefox.launch(headless=True); pg = b.new_page()
        for k in range(1, n_months + 1):
            m = (pd.Period(today, "M") - k); pub = m + 1
            url = PILBARA.format(y=pub.year, pub=MONTHS[pub.month - 1], mon=MONTHS[m.month - 1], y2=m.year)
            try:
                r = pg.goto(url, wait_until="load", timeout=60000)
                if r is None or r.status >= 400: log(f"  {m}: page not found"); continue
                pg.wait_for_timeout(1500); got = parse_pilbara(re.sub(r"\s+", " ", pg.inner_text("body")), str(m))
                rows += got; log(f"  {m}: {len(got)} ports")
            except Exception as e:
                log(f"  {m}: {e}")
        b.close()
    if rows:
        p_, n = upsert_csv(pd.DataFrame(rows), "pilbara_ports_monthly.csv", ["month", "port"]); log(f"saved {p_} ({n} rows)")


def scfi():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.firefox.launch(headless=True); pg = b.new_page()
        pg.goto("https://en.sse.net.cn/indices/scfinew.jsp", wait_until="load", timeout=60000); pg.wait_for_timeout(4000)
        t = re.sub(r"\s+", " ", pg.inner_text("body")); b.close()
    m = re.search(r"Comprehensive Index ([\d.]+) ([\d.]+)", t)
    if not m: log("SCFI: layout changed"); return
    d = re.search(r"Current Index (\d{4}-\d{2}-\d{2})", t); pv = re.search(r"Previous Index (\d{4}-\d{2}-\d{2})", t)
    rows = [{"week": d.group(1) if d else dt.date.today().isoformat(), "scfi": m.group(2), "collected_utc": stamp()}]
    if pv: rows.append({"week": pv.group(1), "scfi": m.group(1), "collected_utc": stamp()})
    # Only the composite is free; route-level SCFI values need an SSE subscription.
    p_, n = upsert_csv(pd.DataFrame(rows), "scfi_weekly.csv", ["week"]); log(f"SCFI {rows[0]['week']}: {m.group(2)} -> {p_} ({n} weeks)")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("what", nargs="*"); ap.add_argument("--months", type=int, default=12)
    a = ap.parse_args(); what = a.what or ["singapore", "pilbara", "scfi"]
    for w in what:
        try: {"singapore": singapore, "pilbara": lambda: pilbara(a.months), "scfi": scfi}[w]()
        except Exception as e: log(f"{w} failed: {e}")


if __name__ == "__main__":
    main()
