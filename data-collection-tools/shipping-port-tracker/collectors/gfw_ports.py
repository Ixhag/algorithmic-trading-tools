"""
Global Fishing Watch API (free token in .env as GFW_API_TOKEN) via the official open-source
client gfw-api-python-client (Apache-2.0, github.com/GlobalFishingWatch/gfw-api-python-client).

Two HISTORICAL congestion measures for any area, going back years - the history that the live
aisstream collector cannot give you:
  presence     daily AIS vessel-hours of cargo ships and tankers inside each area box
               (areas come from aisstream_live.py: Mobile, LA/LB, Hampton Roads - add your own).
               Use an anchorage-only box to measure waiting.
  port_visits  cargo-ship port-visit events in each area with start/end times, giving the
               length of every port call.
GFW asks for small requests, so the script works one month at a time.

Install once:  pip install gfw-api-python-client
Usage:  python collectors/gfw_ports.py presence --start 2023-01-01 --end 2023-12-31
        python collectors/gfw_ports.py port_visits --start 2024-01-01 --area mobile
Output: raw/gfw_presence_<area>.csv, raw/gfw_port_visits_<area>.csv
"""
import sys, os, asyncio, argparse, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import upsert_csv, log, path
from aisstream_live import AREAS


def box_geojson(box):
    (s, w), (n, e) = box
    return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


def months(start, end):
    d = dt.date.fromisoformat(start).replace(day=1); end = dt.date.fromisoformat(end)
    while d <= end:
        nxt = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        yield max(d, dt.date.fromisoformat(start)), min(nxt - dt.timedelta(days=1), end); d = nxt


def to_df(result):
    try: return result.df()
    except Exception: return pd.DataFrame([i.model_dump() if hasattr(i, "model_dump") else dict(i) for i in result.data()])


async def presence(client, area, start, end):
    frames = []
    for a, b in months(start, end):
        r = await client.fourwings.create_ais_presence_report(
            spatial_resolution="LOW", temporal_resolution="DAILY", group_by="VESSEL_ID",
            filters=["vessel_type in ('cargo','tanker')"], start_date=a.isoformat(), end_date=b.isoformat(),
            spatial_aggregation=True, geojson=box_geojson(AREAS[area]["box"]))
        df = to_df(r); log(f"  {area} {a:%Y-%m}: {len(df)} rows"); frames.append(df)
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if df.empty: return
    df.to_csv(path(f"gfw_presence_{area}_raw.csv"), index=False)
    if {"date", "hours"} <= set(df.columns):        # one row per day: vessel-hours and distinct ships
        idc = "vessel_id" if "vessel_id" in df.columns else None
        daily = df.groupby("date").agg(vessel_hours=("hours", "sum"),
                                       ships=(idc, "nunique") if idc else ("hours", "size")).reset_index()
        daily.insert(0, "area", area)
        p, n = upsert_csv(daily, f"gfw_presence_{area}.csv", ["area", "date"]); log(f"saved {p} ({n} days)")


async def port_visits(client, area, start, end):
    frames = []
    for a, b in months(start, end):
        r = await client.events.get_all_events(
            datasets=["public-global-port-visits-events:latest"], vessel_types=["CARGO"],
            start_date=a.isoformat(), end_date=b.isoformat(), geometry=box_geojson(AREAS[area]["box"]))
        df = to_df(r); log(f"  {area} {a:%Y-%m}: {len(df)} port visits"); frames.append(df)
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if df.empty: return
    for c in ("start", "end"):
        if c in df.columns: df[c] = pd.to_datetime(df[c], errors="coerce", utc=True)
    if {"start", "end"} <= set(df.columns): df["hours_in_port"] = (df["end"] - df["start"]).dt.total_seconds() / 3600
    df.insert(0, "area", area)
    key = "id" if "id" in df.columns else df.columns[1]
    keep = [c for c in df.columns if df[c].map(lambda v: not isinstance(v, (dict, list))).all()]
    p, n = upsert_csv(df[keep], f"gfw_port_visits_{area}.csv", ["area", key]); log(f"saved {p} ({n} visits)")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("what", choices=["presence", "port_visits"])
    ap.add_argument("--start", default=(dt.date.today() - dt.timedelta(days=90)).isoformat())
    ap.add_argument("--end", default=(dt.date.today() - dt.timedelta(days=4)).isoformat())
    ap.add_argument("--area", nargs="*", default=list(AREAS)); a = ap.parse_args()
    token = os.environ.get("GFW_API_TOKEN")
    if not token: sys.exit("Put GFW_API_TOKEN in the .env file (free: https://globalfishingwatch.org/our-apis/tokens)")
    import gfwapiclient as gfw
    client = gfw.Client(access_token=token)
    fn = presence if a.what == "presence" else port_visits
    for area in a.area:
        log(f"GFW {a.what} {area} {a.start} to {a.end}")
        try: asyncio.run(fn(client, area, a.start, a.end))
        except Exception as e: log(f"  failed: {e}")


if __name__ == "__main__":
    main()
