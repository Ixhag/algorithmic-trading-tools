"""
NOAA MarineCadastre historical AIS for US waters (free, no account, released with a lag of
months - use it for backtests, not live signals). Each daily file is a large zip (hundreds of MB),
so this downloads one day at a time, keeps only ships inside your area, and deletes the zip.

Usage:
  python collectors/marinecadastre.py 2024-01-01 2024-01-31 --area mobile
  python collectors/marinecadastre.py 2024-03-01 2024-03-07 --box 33.55 -118.35 33.78 -118.05
Output: raw/marinecadastre_<area>.csv  (one row per ship position report inside the area)
        raw/marinecadastre_<area>_daily.csv  (ships seen and stopped ships per day)
"""
import sys, os, io, zipfile, argparse, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, path, log, upsert_csv

URL = "https://coast.noaa.gov/htdata/CMSP/AISDataHandler/{y}/AIS_{y}_{m:02d}_{d:02d}.zip"
AREAS = {"mobile": (30.10, -88.20, 30.72, -87.90), "la_lb": (33.55, -118.35, 33.78, -118.05)}


def one_day(day, box, s):
    u = URL.format(y=day.year, m=day.month, d=day.day)
    tmp = path(f"_tmp_{day}.zip")
    with s.get(u, stream=True, timeout=600) as r:
        if r.status_code == 404: log(f"  {day}: not published"); return None
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for ch in r.iter_content(1 << 20): f.write(ch)
    s_, w, n, e = box; keep = []
    with zipfile.ZipFile(tmp) as z:
        name = [x for x in z.namelist() if x.endswith(".csv")][0]
        for chunk in pd.read_csv(z.open(name), chunksize=500_000, low_memory=False):
            c = chunk[(chunk.LAT.between(s_, n)) & (chunk.LON.between(w, e))]
            if len(c): keep.append(c)
    os.remove(tmp)
    return pd.concat(keep) if keep else pd.DataFrame()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("start"); ap.add_argument("end")
    ap.add_argument("--area", default="mobile"); ap.add_argument("--box", nargs=4, type=float)
    a = ap.parse_args(); box = tuple(a.box) if a.box else AREAS[a.area]; tag = "custom" if a.box else a.area
    s = session(); d = dt.date.fromisoformat(a.start); end = dt.date.fromisoformat(a.end)
    while d <= end:
        log(f"MarineCadastre {d}")
        try:
            df = one_day(d, box, s)
            if df is not None and len(df):
                fp = path(f"marinecadastre_{tag}.csv"); df.to_csv(fp, mode="a", header=not os.path.exists(fp), index=False)
                daily = pd.DataFrame([{"date": d.isoformat(), "ships": df.MMSI.nunique(),
                                       "stopped_ships": df[df.SOG < 0.5].MMSI.nunique(), "reports": len(df)}])
                upsert_csv(daily, f"marinecadastre_{tag}_daily.csv", ["date"])
                log(f"  {df.MMSI.nunique()} ships, {len(df)} reports kept")
        except Exception as ex:
            log(f"  failed: {ex}")
        d += dt.timedelta(days=1)


if __name__ == "__main__":
    main()
