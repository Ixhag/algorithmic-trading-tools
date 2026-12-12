"""
Port of Los Angeles + Port of Long Beach monthly container volumes (TEU), free.
Both sites block plain downloads, so this opens them in a headless browser (Playwright).
  POLA: one page per year, back to 2000.  POLB: current-year monthly table.
Usage:
  python collectors/la_lb_ports.py                 # current + previous year
  python collectors/la_lb_ports.py --from 2015     # POLA history from 2015
"""
import sys, os, re, argparse, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import upsert_csv, log, stamp

POLA = "https://www.portoflosangeles.org/Business/statistics/Container-Statistics/Historical-TEU-Statistics-{y}"
POLB = "https://polb.com/business/port-statistics/"
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]
num = lambda s: float(s.replace(",", "")) if re.fullmatch(r"-?[\d,]+(\.\d+)?", s.strip()) else None


def parse_pola(table_text, year):
    rows = []
    for m in MONTHS:
        mm = re.search(m + r"\s+([\d,.\s%\-]+?)(?=(?:" + "|".join(MONTHS) + r"|Total|$))", table_text)
        if not mm: continue
        v = [x for x in mm.group(1).split() if not x.endswith("%")]
        v = [num(x) for x in v if num(x) is not None]
        if len(v) >= 7:
            rows.append({"port": "LA", "month": f"{year}-{MONTHS.index(m)+1:02d}", "loaded_imports": v[0],
                         "empty_imports": v[1], "loaded_exports": v[3], "empty_exports": v[4], "total_teu": v[6]})
    return rows


def parse_polb(table_text, year):
    rows = []
    for m in MONTHS:
        mm = re.search(m + r"\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)", table_text)
        if mm:
            v = [num(x) for x in mm.groups()]
            rows.append({"port": "LB", "month": f"{year}-{MONTHS.index(m)+1:02d}", "loaded_imports": v[0],
                         "loaded_exports": v[1], "empty_imports": v[2], "empty_exports": v[3], "total_teu": v[4]})
    return rows


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--from", dest="start", type=int)
    a = ap.parse_args()
    from playwright.sync_api import sync_playwright
    this = dt.date.today().year
    years = range(a.start or this - 1, this + 1)
    rows = []
    with sync_playwright() as p:
        b = p.firefox.launch(headless=True); pg = b.new_page()
        for y in years:
            log(f"Port of LA {y}")
            try:
                pg.goto(POLA.format(y=y), wait_until="load", timeout=90000); pg.wait_for_timeout(3000)
                txt = " ".join(t.inner_text() for t in pg.query_selector_all("table"))
                r = parse_pola(re.sub(r"\s+", " ", txt), y); rows += r; log(f"  {len(r)} months")
            except Exception as e:
                log(f"  failed: {e}")
        log("Port of Long Beach (current year)")
        try:
            pg.goto(POLB, wait_until="load", timeout=90000); pg.wait_for_timeout(6000)
            for fr in pg.frames:
                if "stellar_custom_table" not in fr.url: continue
                for t in fr.query_selector_all("table"):
                    txt = re.sub(r"\s+", " ", t.inner_text())
                    if txt.startswith("Month"):
                        r = parse_polb(txt, this); rows += r; log(f"  {len(r)} months")
        except Exception as e:
            log(f"  failed: {e}")
        b.close()
    if rows:
        df = pd.DataFrame(rows); df["collected_utc"] = stamp()
        p_, n = upsert_csv(df, "la_lb_monthly_teu.csv", ["port", "month"]); log(f"saved {p_} ({n} rows)")


if __name__ == "__main__":
    main()
