"""
US government open-data feeds (Socrata portals, free, no key):
  BTS  Supply Chain & Freight Indicators (weekly): container ships AWAITING BERTHS and ANCHORED off
       US ports, loaded import/export containers by port, rail dwell, cars online, truck speeds near
       LA/LB and NY/NJ, Shanghai-LA container rates, barge rates ... history from 2019.
  USDA AgTransport (weekly/monthly): grain barge tonnage through locks, barge rates, idle
       container fleet, and port-by-commodity profiles of US agricultural trade.
  (Railroad backlogs - cars not moved, grain car orders past due - are in stb_rail.py.)
Usage:
  python collectors/socrata_feeds.py                 # all presets
  python collectors/socrata_feeds.py bts_indicators usda_unfilled_grain_car_orders
  python collectors/socrata_feeds.py --list
Add any other dataset: find its id in the page URL on data.bts.gov / agtransport.usda.gov
(e.g. .../Weekly-Barge-Rates/27ck-4bei) and add a line to PRESETS.
"""
import sys, os, io, argparse
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, get, path, log

PRESETS = {  # name: (domain, dataset id, description)
 "bts_indicators":           ("data.bts.gov", "y5ut-ibwt", "BTS Supply Chain & Freight Indicators (incl. ships awaiting berths / anchored, by port)"),
 "usda_barge_grain_tons":    ("agtransport.usda.gov", "n4pw-9ygw", "Weekly downbound barge grain movements (tons) by lock and commodity"),
 "usda_barge_rates":         ("agtransport.usda.gov", "deqi-uken", "Weekly downbound grain barge rates by river location"),
 "usda_idle_container_fleet":("agtransport.usda.gov", "shh3-9ecm", "Idle container vessel fleet, % of fleet (monthly)"),
 "usda_port_profiles":       ("agtransport.usda.gov", "hpfj-zhfg", "US port x commodity monthly ag trade, tonnes and TEU (big: ~760k rows)"),
}


def fetch(domain, ds, page=50000):
    s = session(); frames, off = [], 0
    while True:
        r = get(f"https://{domain}/resource/{ds}.csv", s, params={"$limit": page, "$offset": off, "$order": ":id"})
        df = pd.read_csv(io.StringIO(r.text), low_memory=False)
        frames.append(df); off += len(df)
        if len(df) < page: break
    return pd.concat(frames, ignore_index=True)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("names", nargs="*"); ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        for k, (d, i, desc) in PRESETS.items(): print(f"{k:34s} {d}/{i}  {desc}")
        return
    for name in a.names or PRESETS:
        d, i, desc = PRESETS[name]; log(f"{name}: {desc}")
        try:
            df = fetch(d, i); out = path(f"{name}.csv"); df.to_csv(out, index=False)
            log(f"  {len(df)} rows -> {out}")
        except Exception as e:
            log(f"  failed: {e}")
    if not a.names or "bts_indicators" in a.names:
        p = path("bts_indicators.csv")
        if os.path.exists(p):   # handy extract: the two congestion series
            b = pd.read_csv(p, low_memory=False)
            c = b[b.indicator.str.contains("Awaiting Berths|Anchored off", case=False, na=False)]
            c.to_csv(path("bts_ships_waiting.csv"), index=False); log(f"  ships awaiting/anchored extract: {len(c)} rows")


if __name__ == "__main__":
    main()
