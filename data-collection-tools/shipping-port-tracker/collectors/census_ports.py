"""
US Census Bureau trade by PORT and commodity (HS code), monthly since 2013. Official customs
totals: value and shipping weight by sea, per US port - e.g. coal exports out of Mobile, Baltimore
and Norfolk, or LNG exports from Sabine Pass. More precise than ship-tracking estimates.
Needs a free key: https://api.census.gov/data/key_signup.html  then  setx CENSUS_API_KEY yourkey
Usage:
  python collectors/census_ports.py exports 2701 --start 2019-01        # coal exports by port
  python collectors/census_ports.py exports 271111 --level HS6          # LNG
  python collectors/census_ports.py imports 8703                        # cars imported, by port
  python collectors/census_ports.py exports 2601                        # iron ore
Output: raw/census_<flow>_<hs>.csv  (one row per port per month; VES_* = by vessel)
Releases come out about 5 weeks after month end.
"""
import sys, os, argparse, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, get, upsert_csv, log

BASE = "https://api.census.gov/data/timeseries/intltrade/{flow}/porths"


def months(start, end):
    d = pd.Period(start, "M")
    while d <= pd.Period(end, "M"): yield str(d); d += 1


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("flow", choices=["exports", "imports"]); ap.add_argument("hs")
    ap.add_argument("--level", default=None, help="HS2/HS4/HS6/HS10 (default from code length)")
    ap.add_argument("--start", default="2019-01"); ap.add_argument("--end", default=None)
    a = ap.parse_args()
    key = os.environ.get("CENSUS_API_KEY")
    if not key: sys.exit("Set CENSUS_API_KEY first (free: https://api.census.gov/data/key_signup.html)")
    comm = "E_COMMODITY" if a.flow == "exports" else "I_COMMODITY"
    level = a.level or f"HS{len(a.hs)}"
    cols = ["PORT", "PORT_NAME", "ALL_VAL_MO", "VES_VAL_MO", "VES_WGT_MO", "CNT_VAL_MO", "CNT_WGT_MO"]
    if a.flow == "imports": cols = ["PORT", "PORT_NAME", "GEN_VAL_MO", "VES_VAL_MO", "VES_WGT_MO", "CNT_VAL_MO", "CNT_WGT_MO"]
    end = a.end or (dt.date.today().replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    s = session(); rows = []
    for m in months(a.start, end):
        r = s.get(BASE.format(flow=a.flow), params={"get": ",".join(cols), "time": m, comm: a.hs, "COMM_LVL": level, "key": key}, timeout=120)
        if r.status_code == 204 or not r.text.strip(): log(f"  {m}: no data yet"); continue
        if r.status_code != 200: log(f"  {m}: HTTP {r.status_code} {r.text[:120]}"); continue
        j = r.json(); df = pd.DataFrame(j[1:], columns=j[0]); rows.append(df); log(f"  {m}: {len(df)} ports")
    if rows:
        out = pd.concat(rows).loc[:, lambda d: ~d.columns.duplicated()]
        p, n = upsert_csv(out, f"census_{a.flow}_{a.hs}.csv", ["time", "PORT"]); log(f"saved {p} ({n} rows)")


if __name__ == "__main__":
    main()
