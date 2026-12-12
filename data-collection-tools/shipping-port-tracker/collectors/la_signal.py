"""
Port of Los Angeles "The Signal" (Port Optimizer) daily snapshot, free.
Shows ships at berth, average time at berth (a direct congestion measure), and scheduled
import volumes for the next 3 weeks. No history is offered, so run this once a day
(Task Scheduler) and it builds the history in raw/la_signal_daily.csv.
The full page text is also saved in raw/la_signal_raw/ in case the layout changes.
Usage: python collectors/la_signal.py
"""
import sys, os, re, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import upsert_csv, log, stamp, path

URL = "https://signal.portoptimizer.com/"


def parse(t):
    g = lambda pat: (re.search(pat, t, re.I) or [None, None])[1]
    row = {"date": dt.date.today().isoformat(), "collected_utc": stamp(),
           "vessels_at_berth": g(r"VESSELS AT BERTH\s+Current\s+(\d+)"),
           "avg_days_at_berth_30d": g(r"AVERAGE TIME AT BERTH.*?([\d.]+)\s*DAYS"),
           "planned_vessels": g(r"TOTAL PLANNED VESSELS\s+([\d,]+)"),
           "planned_containers": g(r"TOTAL PLANNED CONTAINERS\s+([\d,]+)")}
    for i, m in enumerate(re.finditer(r"\(WK (\d+)\)\s+([\d,]+)\s+TEU\s+SCHEDULED VESSELS:\s*(\d+)", t)):
        if i > 2: break
        row[f"wk{i}_number"] = m.group(1); row[f"wk{i}_import_teu"] = m.group(2).replace(",", "")
        row[f"wk{i}_vessels"] = m.group(3)
    return {k: (v.replace(",", "") if isinstance(v, str) else v) for k, v in row.items()}


def main():
    from playwright.sync_api import sync_playwright
    log("LA Signal snapshot")
    with sync_playwright() as p:
        b = p.firefox.launch(headless=True); pg = b.new_page()
        pg.goto(URL, wait_until="load", timeout=90000); pg.wait_for_timeout(9000)
        t = re.sub(r"\s+", " ", pg.inner_text("body")); b.close()
    rd = path("la_signal_raw"); os.makedirs(rd, exist_ok=True)
    open(os.path.join(rd, f"{dt.date.today()}.txt"), "w", encoding="utf-8").write(t)
    row = parse(t)
    if row["vessels_at_berth"] is None: log("  layout changed - raw text saved, nothing parsed"); return
    p_, n = upsert_csv(pd.DataFrame([row]), "la_signal_daily.csv", ["date"])
    log(f"  at berth {row['vessels_at_berth']}, avg {row['avg_days_at_berth_30d']} days -> {p_} ({n} days)")


if __name__ == "__main__":
    main()
