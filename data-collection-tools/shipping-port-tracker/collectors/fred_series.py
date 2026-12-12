"""
FRED (St. Louis Fed) freight, backlog and commodity series.
Tries the free no-key CSV download first; if FRED blocks it, set a free API key
(https://fredaccount.stlouisfed.org/apikeys) with  setx FRED_API_KEY yourkey
Usage: python collectors/fred_series.py            (default list below)
       python collectors/fred_series.py AMTMUO PCU483111483111
"""
import sys, os, io, time
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, path, log

SERIES = {
 "AMTMUO": "Manufacturers' unfilled orders, all industries (backlog)",
 "AMDMUO": "Unfilled orders, durable goods",
 "ISRATIO": "Total business inventories-to-sales ratio",
 "RAILFRTCARLOADSD11": "Rail freight carloads",
 "RAILFRTINTERMODAL": "Rail intermodal traffic",
 "FRGSHPUSM649NCIS": "Cass Freight Index: shipments",
 "FRGEXPUSM649NCIS": "Cass Freight Index: expenditures",
 "TSIFRGHT": "Freight Transportation Services Index",
 "PCU483111483111": "PPI deep-sea freight transportation",
 "PCU484121484121": "PPI long-distance truckload",
 "PCU482111482111": "PPI line-haul railroads",
 "PIORECRUSDM": "Iron ore price", "PCOALAUUSDM": "Australian coal price",
 "PNGASJPUSDM": "LNG Asia price", "DCOILBRENTEU": "Brent crude", "PWHEAMTUSDM": "Wheat price",
}


def fetch(sid, s, key):
    if key:
        r = s.get("https://api.stlouisfed.org/fred/series/observations",
                  params={"series_id": sid, "api_key": key, "file_type": "json"}, timeout=60)
        r.raise_for_status()
        return pd.DataFrame(r.json()["observations"])[["date", "value"]]
    r = s.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": sid}, timeout=60)
    r.raise_for_status(); df = pd.read_csv(io.StringIO(r.text)); df.columns = ["date", "value"]; return df


def main():
    ids = sys.argv[1:] or list(SERIES); s = session(); key = os.environ.get("FRED_API_KEY"); out = []
    for sid in ids:
        try:
            df = fetch(sid, s, key); df["series"] = sid; out.append(df); log(f"FRED {sid}: {len(df)} obs, last {df.date.iloc[-1]}")
        except Exception as e:
            log(f"FRED {sid} failed ({e}). If every series fails, set FRED_API_KEY (free).")
        time.sleep(0.5)
    if out:
        pd.concat(out).to_csv(path("fred_series.csv"), index=False); log(f"saved {path('fred_series.csv')}")


if __name__ == "__main__":
    main()
