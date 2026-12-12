"""
Historical port congestion and WAITING TIMES from stored AIS, using AISdb
(github.com/MAPS-Lab/AISdb, AGPL-3.0 - installed as a library, not copied; if you ever
redistribute this toolkit publicly, the AGPL terms apply to the combined work).

Pipeline
  1. build : load AIS you already collected into an AISdb SQLite database
             - NOAA MarineCadastre files from collectors/marinecadastre.py (US waters, back to 2009)
             - live positions from aisstream_live.py / ais_receiver.py
  2. waits : rebuild each ship's track with AISdb (splitting tracks at 24-hour gaps), replay it through
             the same anchored / at-berth / underway logic as the live collector, and write
             historical ships-at-anchor counts and completed waits.
This turns years of MarineCadastre history into the congestion series the backtests need.

Install once (needs Python 3.11 or 3.12 - AISdb has no Windows build for 3.13 yet):
  pip install aisdb
Usage:
  python collectors/marinecadastre.py 2023-01-01 2023-12-31 --area mobile     # get raw history first
  python collectors/aisdb_history.py build
  python collectors/aisdb_history.py waits --start 2023-01-01 --end 2023-12-31
Output: cache/aisdb.sqlite, raw/hist_area_states.csv, raw/hist_waits.csv
"""
import sys, os, csv, glob, argparse, datetime as dt
sys.path.insert(0, os.path.dirname(__file__))
from helpers import path, log, DATA, CACHE
from aisstream_live import AREAS, Tracker

DB = os.path.join(CACHE, "aisdb.sqlite")
INBOX = os.path.join(CACHE, "aisdb_input")
FLUSH_EVERY = 6 * 3600


def header():
    import aisdb
    f = os.path.join(os.path.dirname(aisdb.__file__), "tests", "testdata", "test_data_20210701.csv")
    return open(f).readline().strip().split(",")      # AISdb's own CSV column layout


def write_rows(out, H, rows):
    with open(out, "w", newline="") as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL); w.writerow(H)
        for r in rows:
            d = dict.fromkeys(H, ""); d.update(r); w.writerow([d[h] for h in H])


def convert_marinecadastre(H):
    import pandas as pd
    files = glob.glob(path("marinecadastre_*.csv")); files = [f for f in files if not f.endswith("_daily.csv")]
    for f in files:
        df = pd.read_csv(f, low_memory=False)
        t = pd.to_datetime(df.BaseDateTime)
        df["Time"] = t.dt.strftime("%Y%m%d_%H%M%S"); df["ym"] = t.dt.strftime("%Y%m")
        for ym, g in df.groupby("ym"):
            rows = [{"MMSI": int(r.MMSI), "Message_ID": 1, "Time": r.Time, "Millisecond": 0, "Longitude": r.LON, "Latitude": r.LAT,
                     "SOG": r.SOG, "COG": r.COG, "Heading": r.Heading if r.Heading == r.Heading else 511,
                     "Navigational_status": int(r.Status) if "Status" in g and r.Status == r.Status else 15} for r in g.itertuples()]
            st = g.drop_duplicates("MMSI")
            rows += [{"MMSI": int(r.MMSI), "Message_ID": 5, "Time": r.Time, "Millisecond": 0,
                      "Vessel_Name": r.VesselName if isinstance(r.VesselName, str) else "",
                      "Ship_Type": int(r.VesselType) if r.VesselType == r.VesselType else ""} for r in st.itertuples()]
            out = os.path.join(INBOX, f"mc_{os.path.basename(f)[:-4]}_{ym}.csv"); write_rows(out, H, rows)
            log(f"  converted {len(g)} MarineCadastre reports -> {os.path.basename(out)}")


def convert_live(H):
    import pandas as pd
    for f in sorted(glob.glob(path("*_positions_*.csv"))):
        df = pd.read_csv(f)
        t = pd.to_datetime(df.time_utc.astype(str).str[:19], errors="coerce", utc=True)
        df = df[t.notna()]; t = t[t.notna()]
        rows = [{"MMSI": int(r.mmsi), "Message_ID": 1, "Time": ts.strftime("%Y%m%d_%H%M%S"), "Millisecond": 0,
                 "Longitude": r.lon, "Latitude": r.lat, "SOG": r.sog, "COG": 0, "Heading": 511,
                 "Navigational_status": int(r.nav_status) if r.nav_status == r.nav_status else 15}
                for r, ts in zip(df.itertuples(), t)]
        if rows:
            out = os.path.join(INBOX, "live_" + os.path.basename(f)); write_rows(out, H, rows); log(f"  converted {len(rows)} live reports")


def build():
    import aisdb
    os.makedirs(INBOX, exist_ok=True); H = header()
    convert_marinecadastre(H); convert_live(H)
    files = sorted(glob.glob(os.path.join(INBOX, "*.csv")))
    if not files: sys.exit("No AIS files found - run marinecadastre.py or aisstream_live.py first")
    with aisdb.SQLiteDBConn(DB) as c:
        aisdb.decode_msgs(files, dbconn=c, source="TOOLKIT", verbose=False, skip_checksum=True)
    for f in files: os.remove(f)
    log(f"AISdb database ready: {DB}")


def waits(start, end):
    import aisdb
    tr = Tracker(write_positions=False, prefix="hist", stale_s=12 * 3600); pts = []
    for area, cfg in AREAS.items():
        (s, w), (n, e) = cfg["box"]
        with aisdb.SQLiteDBConn(DB) as c:
            q = aisdb.DBQuery(dbconn=c, callback=aisdb.sqlfcn_callbacks.in_bbox_time_validmmsi,
                              start=start, end=end, xmin=w, xmax=e, ymin=s, ymax=n)
            tracks = aisdb.split_timedelta(aisdb.TrackGen(q.gen_qry(), decimate=False), dt.timedelta(hours=24))
            for t in tracks:
                for lon, lat, ts, sog in zip(t["lon"], t["lat"], t["time"], t["sog"]):
                    pts.append((int(ts), int(t["mmsi"]), float(lat), float(lon), float(sog)))
        log(f"  {area}: {len(pts)} positions so far")
    pts.sort(); nxt = None
    for ts, mmsi, lat, lon, sog in pts:
        if nxt is None: nxt = ts + FLUSH_EVERY
        while ts >= nxt: tr.flush(nxt); nxt += FLUSH_EVERY
        tr.position(mmsi, lat, lon, sog, None, "", now=ts)
    if nxt: tr.flush(nxt)
    log(f"wrote {path('hist_area_states.csv')} and {path('hist_waits.csv')}")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("what", choices=["build", "waits"])
    ap.add_argument("--start", default="2019-01-01"); ap.add_argument("--end", default=dt.date.today().isoformat())
    a = ap.parse_args()
    try:
        import aisdb  # noqa
    except ImportError:
        sys.exit("AISdb is not installed: pip install aisdb   (needs Python 3.11 or 3.12)")
    if a.what == "build": build()
    else: waits(dt.datetime.fromisoformat(a.start), dt.datetime.fromisoformat(a.end))


if __name__ == "__main__":
    main()
