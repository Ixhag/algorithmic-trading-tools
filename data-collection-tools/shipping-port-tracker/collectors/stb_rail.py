"""
STB EP 724 weekly railroad service data (free, no key) from the Surface Transportation Board's
open-data portal. Class I railroads report every week, by railroad:
  terminal dwell, cars online, train speed, loaded/empty cars not moved in 48 hours,
  trains held, coal unit-train loadings (planned vs actual), grain car orders past due ...
Useful as a backlog/congestion signal for coal and grain exporters and for rail-served ports.
Usage:
  python collectors/stb_rail.py                       # default measures since 2019
  python collectors/stb_rail.py --since 2025-01-01 --measures average_terminal_dwell_time average_cars_on_line
"""
import sys, os, io, argparse
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, get, path, log, upsert_csv

URL = "https://opendata.stb.gov/api/explore/v2.1/catalog/datasets/ep724-public-data/exports/csv"
DEFAULT = ["average_terminal_dwell_time", "average_cars_on_line", "average_train_speed",
           "average_count_loaded_cars_not_moved_48hrs", "average_count_empty_cars_not_moved_48hrs",
           "average_trains_holding_total", "coal_unit_train_carloadings_actual", "coal_unit_train_carloadings_planned",
           "grain_car_orders_11_plus_days_past", "grain_car_orders_1_10_days_past", "grain_car_orders_placed"]
COLS = ["railroad_mark", "measure_name_analytics", "sub_measure", "fact_value_analytics",
        "report_period_start_date", "report_period_end_date"]


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--since", default="2019-01-01")
    ap.add_argument("--measures", nargs="*", default=DEFAULT); a = ap.parse_args()
    s = session(); frames = []
    for m in a.measures:
        log(f"STB {m}")
        where = f'measure_name_analytics="{m}" AND report_period_start_date>=date\'{a.since}\''
        r = get(URL, s, params={"where": where, "select": ",".join(COLS), "delimiter": ","}, timeout=300)
        df = pd.read_csv(io.StringIO(r.text)); frames.append(df); log(f"  {len(df)} rows")
    out = pd.concat(frames, ignore_index=True)
    p, n = upsert_csv(out, "stb_rail_weekly.csv", ["railroad_mark", "measure_name_analytics", "sub_measure", "report_period_start_date"])
    log(f"saved {p} ({n} rows)")


if __name__ == "__main__":
    main()
