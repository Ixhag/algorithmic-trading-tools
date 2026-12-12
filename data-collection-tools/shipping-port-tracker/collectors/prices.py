"""
Daily stock prices (free, Yahoo Finance chart endpoint - unofficial, can rate-limit).
adjclose includes dividends and splits, which matters for high-dividend shipping stocks.
Usage: python collectors/prices.py HCC IWM XME SPY ZIM MATX DAC GSL --start 2019-01-01
"""
import sys, os, argparse, datetime as dt, time
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import chart_path, session, get, log

URL = "https://query2.finance.yahoo.com/v8/finance/chart/{s}"


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("symbols", nargs="+"); ap.add_argument("--start", default="2019-01-01")
    a = ap.parse_args(); s = session(); frames = []
    p1 = int(dt.datetime.fromisoformat(a.start).timestamp()); p2 = int(time.time()) + 86400
    for sym in a.symbols:
        log(f"prices {sym}")
        j = get(URL.format(s=sym), s, params={"period1": p1, "period2": p2, "interval": "1d", "events": "div,split"}).json()
        r = j["chart"]["result"][0]; q = r["indicators"]["quote"][0]
        df = pd.DataFrame({"symbol": sym, "date": pd.to_datetime(r["timestamp"], unit="s") + pd.Timedelta(seconds=r["meta"]["gmtoffset"]),
                           "close": q["close"], "adjclose": r["indicators"]["adjclose"][0]["adjclose"], "volume": q["volume"]}).dropna()
        df["date"] = df.date.dt.strftime("%Y-%m-%d"); frames.append(df); time.sleep(1)
    out = pd.concat(frames); out.to_csv(chart_path("prices_daily.csv"), index=False, float_format="%.4f")
    log(f"saved {chart_path('prices_daily.csv')} ({len(out)} rows)")


if __name__ == "__main__":
    main()
