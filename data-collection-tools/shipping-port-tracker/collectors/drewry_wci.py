"""
Drewry World Container Index (free headline, published Thursdays).
Drewry does not offer free history, so run this weekly: each run appends that week's
composite and route rates to raw/drewry_wci.csv and builds your own history.
Usage: python collectors/drewry_wci.py
"""
import sys, os, re, html
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import get, upsert_csv, log, stamp

URL = "https://www.drewry.co.uk/supply-chain-advisors/supply-chain-expertise/world-container-index-assessed-by-drewry"


def text_of(page_html):
    t = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", page_html)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))


def parse(txt):
    rows = []
    m = re.search(r"assessment for \w+day, (\d{1,2} \w{3} \d{4})", txt)
    week = pd.to_datetime(m.group(1)).strftime("%Y-%m-%d") if m else None
    comp = re.search(r"World Container Index \(WCI\)[^$]{0,120}?(increased|decreased|rose|fell|remained[^$]{0,30}?)[^$]{0,20}?\$([\d,]+) per 40ft", txt)
    if comp:
        rows.append({"week": week, "route": "Composite", "usd_per_40ft": comp.group(2).replace(",", "")})
    for m in re.finditer(r"(?:from|rates from) ([A-Z][a-z]+(?: [A-Z][a-z]+)?) to ([A-Z][a-z]+(?: [A-Z][a-z]+)?)[^$]{0,80}?\$([\d,]+) per 40ft", txt):
        rows.append({"week": week, "route": f"{m.group(1)}-{m.group(2)}", "usd_per_40ft": m.group(3).replace(",", "")})
    m2 = re.finditer(r"([A-Z][a-z]+) to ([A-Z][a-z]+) rates [^$]{0,60}?\$([\d,]+) per 40ft", txt)
    for m in m2:
        rows.append({"week": week, "route": f"{m.group(1)}-{m.group(2)}", "usd_per_40ft": m.group(3).replace(",", "")})
    return pd.DataFrame(rows).drop_duplicates(["week", "route"])


def main():
    log("Drewry WCI")
    df = parse(text_of(get(URL).text))
    if df.empty or df.week.isna().all():
        log("  page layout changed - nothing parsed"); return
    df["collected_utc"] = stamp()
    p, n = upsert_csv(df, "drewry_wci.csv", ["week", "route"])
    log(f"  week {df.week.iloc[0]}: {len(df)} rates -> {p} ({n} rows total)")


if __name__ == "__main__":
    main()
