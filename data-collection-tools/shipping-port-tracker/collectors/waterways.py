"""
Water levels that limit shipping (free, no key):
  Panama Canal - Gatun Lake level (daily since 1965) and the canal authority's projection.
                 Low levels mean draft limits and fewer daily transits (idea from the
                 open-source freight-radar project, MIT licence).
  US rivers    - USGS daily river stage at key Mississippi/Ohio gauges: low water forces
                 lighter grain/coal barges and raises barge rates.
Usage: python collectors/waterways.py              (both)
       python collectors/waterways.py panama | rivers
"""
import sys, os, io
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, get, path, log

GATUN_HIST = "https://evtms-rpts.pancanal.com/eng/h2o/Download_Gatun_Lake_Water_Level_History.csv"
GATUN_PROJ = "https://evtms-rpts.pancanal.com/eng/h2o/Gatun_Water_Level_Projection.csv"
GAUGES = {"07010000": "Mississippi at St. Louis", "07022000": "Mississippi at Thebes",
          "07374000": "Mississippi at Baton Rouge", "05420500": "Mississippi at Clinton IA",
          "03612600": "Ohio at Olmsted"}


def panama(s):
    h = pd.read_csv(io.StringIO(get(GATUN_HIST, s).text)); h.to_csv(path("panama_gatun_level.csv"), index=False)
    log(f"Gatun Lake history: {len(h)} days, last {h.iloc[-1].tolist()}")
    try:
        p = pd.read_csv(io.StringIO(get(GATUN_PROJ, s).text)); p.to_csv(path("panama_gatun_projection.csv"), index=False)
        log(f"Gatun projection: {len(p)} rows")
    except Exception as e:
        log(f"  projection failed: {e}")


def rivers(s, start="2019-01-01"):
    rows = []
    for site, name in GAUGES.items():
        j = get("https://waterservices.usgs.gov/nwis/dv/", s, params={"sites": site, "parameterCd": "00065",
                "startDT": start, "format": "json"}).json()
        for ts in j["value"]["timeSeries"]:
            for v in ts["values"][0]["value"]:
                rows.append({"site": site, "name": name, "date": v["dateTime"][:10], "stage_ft": v["value"]})
        log(f"USGS {name}: {sum(r['site']==site for r in rows)} days")
    pd.DataFrame(rows).to_csv(path("usgs_river_stage.csv"), index=False)


def main():
    s = session(); what = sys.argv[1:] or ["panama", "rivers"]
    if "panama" in what: panama(s)
    if "rivers" in what: rivers(s)


if __name__ == "__main__":
    main()
