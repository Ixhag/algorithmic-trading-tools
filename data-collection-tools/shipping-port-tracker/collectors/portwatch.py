"""
IMF PortWatch collector (free, no key).
  Daily port calls + estimated import/export tonnage by ship type for ~2,065 ports, and daily
  transits for 28 chokepoints. Updated weekly (Tuesdays ~9 AM ET), history from 2019.

Usage:
  python collectors/portwatch.py find "Mobile"                 # look up port ids by name
  python collectors/portwatch.py ports port754 port1188         # daily data for those ports
  python collectors/portwatch.py ports --preset asia6 mobile    # presets defined below
  python collectors/portwatch.py chokepoints                    # all 28 chokepoints
  python collectors/portwatch.py ports port754 --since 2026-01-01   # incremental update

Note: PortWatch revises history when it improves its method (see its Data & Methodology page),
so a backtest on today's file uses revised numbers. Keep dated copies if you want a true
as-published record (the script saves a dated snapshot in raw/snapshots/).
"""
import sys, os, json, argparse, shutil, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, get, upsert_csv, path, log

BASE = "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services"
PORTS_URL = f"{BASE}/Daily_Ports_Data/FeatureServer/0/query"
CHOKE_URL = f"{BASE}/Daily_Chokepoints_Data/FeatureServer/0/query"
PRESETS = {
    "mobile": ["port754"],                                                     # Port of Mobile, AL
    "asia6": ["port1188", "port824", "port1201", "port1065", "port541", "port1404"],  # Shanghai, Ningbo, Singapore, Busan, Kaohsiung, Xiamen
}


def query_all(url, where, out_fields="*", page=2000):
    s = session(); rows, off = [], 0
    while True:
        params = {"where": where, "outFields": out_fields, "returnGeometry": "false", "f": "json",
                  "orderByFields": "ObjectId", "resultOffset": off, "resultRecordCount": page}
        j = get(url, s, params=params).json()
        if "error" in j: raise RuntimeError(json.dumps(j["error"]))
        feats = [f["attributes"] for f in j.get("features", [])]
        rows += feats; off += len(feats)
        log(f"  fetched {off} rows")
        if not feats or (not j.get("exceededTransferLimit") and len(feats) < page): break
    df = pd.DataFrame(rows)
    if {"year", "month", "day"} <= set(df.columns):
        df["date"] = pd.to_datetime(df[["year", "month", "day"]]).dt.strftime("%Y-%m-%d")
    elif "date" in df.columns and pd.api.types.is_numeric_dtype(df["date"]):
        df["date"] = pd.to_datetime(df["date"], unit="ms").dt.strftime("%Y-%m-%d")
    return df.drop(columns=[c for c in ("ObjectId",) if c in df.columns])


def date_clause(since):
    if not since: return ""
    d = dt.date.fromisoformat(since)
    return f" AND (year > {d.year} OR (year = {d.year} AND (month > {d.month} OR (month = {d.month} AND day >= {d.day}))))"


def snapshot(p):
    sd = os.path.join(os.path.dirname(p), "snapshots"); os.makedirs(sd, exist_ok=True)
    shutil.copy(p, os.path.join(sd, f"{dt.date.today()}_{os.path.basename(p)}"))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find"); f.add_argument("name")
    p = sub.add_parser("ports"); p.add_argument("ids", nargs="*"); p.add_argument("--preset", nargs="*", default=[])
    p.add_argument("--since")
    c = sub.add_parser("chokepoints"); c.add_argument("--since")
    a = ap.parse_args()
    if a.cmd == "find":
        df = query_all(PORTS_URL, f"portname LIKE '%{a.name}%'", "portid,portname,country")
        print(df.drop_duplicates().to_string(index=False)); return
    if a.cmd == "ports":
        ids = list(a.ids) + [i for pr in a.preset for i in PRESETS[pr]]
        if not ids: sys.exit("give port ids or --preset")
        for pid in ids:
            log(f"PortWatch port {pid}")
            df = query_all(PORTS_URL, f"portid='{pid}'" + date_clause(a.since))
            out, n = upsert_csv(df, f"portwatch_{pid}.csv", ["date"]); snapshot(out)
            log(f"  saved {out} ({n} rows)")
    if a.cmd == "chokepoints":
        log("PortWatch chokepoints")
        df = query_all(CHOKE_URL, "1=1" + date_clause(a.since))
        out, n = upsert_csv(df, "portwatch_chokepoints.csv", ["date", "portid"]); snapshot(out)
        log(f"  saved {out} ({n} rows)")


if __name__ == "__main__":
    main()
