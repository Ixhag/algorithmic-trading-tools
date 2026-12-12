"""
Sector test, weekly: port-group activity -> shipping stocks (29 stocks, 3 sectors)
==================================================================================
  Container : 17 main container hubs (Shanghai, Yangshan, Ningbo, Shenzhen, Yantian, Qingdao,
              Busan, Singapore, Kaohsiung, Xiamen, Tanjung Pelepas, Port Klang, Hong Kong,
              LA-Long Beach, Rotterdam, Antwerp, Hamburg) -> container lines and shipowners
              in the US, Denmark, Germany, Hong Kong, Taiwan and Korea.
  Dry bulk  : 11 iron-ore and coal export ports (Port Hedland, Dampier, Port Walcott, Tubarao,
              Itaqui, Newcastle, Hay Point, Gladstone, Richards Bay, Saldanha, Sept-Iles)
              -> dry-bulk shipowners.
  Tankers   : 12 crude export terminals (Ras Tanura, Juaymah, Yanbu x2, Basrah x2, Mina al
              Ahmadi, Fujairah, Kharg, Primorsk, Novorossiysk, Corpus Christi) -> tanker owners.
Signals (fixed in advance): S1 4-week export tonnage YoY; S2 change in S1 over 4 weeks;
  S3 tonnes per ship call YoY (fuller ships). One full week of publication lag.
Each stock's return is measured against its home index (US-listed vs SPY).
Trade: long the sector basket when signal > 0, short when < 0; 0.125% each way on changes.
"""
import sys, os
import numpy as np, pandas as pd
from scipy import stats
sys.path.insert(0, os.path.dirname(__file__))
from common import describe, outlier_block, newey_west_t, DATA, CHART, RESULTS

X = os.path.join(DATA, "expanded")
ONE_WAY = 0.00125
SECTORS = {
 "Container": ("pw_daily_container_hubs.csv", "export_container", "portcalls_container",
   {"ZIM": "SPY", "MATX": "SPY", "DAC": "SPY", "GSL": "SPY", "CMRE": "SPY", "ESEA": "SPY",
    "MAERSK-B.CO": "^OMXC25", "HLAG.DE": "^GDAXI", "1919.HK": "^HSI", "2603.TW": "^TWII",
    "2609.TW": "^TWII", "2615.TW": "^TWII", "011200.KS": "^KS11"}),
 "Dry bulk": ("pw_daily_drybulk_export_ports.csv", "export_dry_bulk", "portcalls_dry_bulk",
   {"SBLK": "SPY", "GNK": "SPY", "SB": "SPY", "DSX": "SPY", "SHIP": "SPY"}),
 "Tankers": ("pw_daily_crude_export_ports.csv", "export_tanker", "portcalls_tanker",
   {"FRO": "SPY", "DHT": "SPY", "INSW": "SPY", "TNK": "SPY", "STNG": "SPY", "ASC": "SPY",
    "TRMD": "SPY", "NAT": "SPY", "TK": "SPY", "OSG": "SPY"}),
}
px = pd.read_csv(os.path.join(CHART, "prices_expanded.csv"), parse_dates=["date"]).pivot(index="date", columns="symbol", values="adjclose").sort_index()
wret = px.resample("W-FRI").last().pct_change(fill_method=None)

def signals(file, vol, calls):
    d = pd.read_csv(os.path.join(X, file), parse_dates=["date"]).set_index("date")
    wk = d.resample("W-FRI").sum(); wk = wk[wk.index <= d.index.max()]
    r4 = wk.rolling(4).sum(); s = pd.DataFrame(index=wk.index)
    s["S1_volume"] = r4[vol] / r4[vol].shift(52) - 1
    s["S2_accel"] = s.S1_volume - s.S1_volume.shift(4)
    lf = r4[vol] / r4[calls]; s["S3_loadfactor"] = lf / lf.shift(52) - 1
    return s.replace([np.inf, -np.inf], np.nan).dropna()

def basket(stocks):
    ex = pd.DataFrame({s: wret[s] - wret[b] for s, b in stocks.items() if s in wret})
    return ex.mean(axis=1, skipna=True), ex

def run(sig, bk, long_flat=False):
    pos = np.sign(sig).shift(1)                     # one week of publication lag
    if long_flat: pos = pos.clip(lower=0)
    df = pd.DataFrame({"pos": pos, "fwd": bk.shift(-1)}).dropna()
    df = df[df.index >= "2020-01-01"]
    turn = df.pos.diff().abs().fillna(df.pos.abs())
    df["net"] = df.pos * df.fwd - turn * ONE_WAY
    df["timing"] = df.net - df.pos.mean() * df.fwd  # beyond average exposure
    return df

L = []; W = L.append
W("SECTOR TEST - PORT-GROUP ACTIVITY vs SHIPPING STOCKS (weekly, one-week lag, net of costs)\n")
allrows = []; mains = {}
for sec, (file, vol, calls, stocks) in SECTORS.items():
    sg = signals(file, vol, calls); bk, ex = basket(stocks)
    W(f"=== {sec}: {len([s for s in stocks if s in wret])} stocks, signal weeks {sg.index.min().date()} to {sg.index.max().date()}")
    for s in sg.columns:
        for lf in (False, True):
            df = run(sg[s], bk, lf)
            tn, _ = newey_west_t(df.net.values); tt, _ = newey_west_t(df.timing.values)
            allrows.append((sec, s, "long/flat" if lf else "long/short", len(df), df.net.mean(), df.fwd.mean(),
                            df.timing.mean(), (df.net > 0).mean(), df.net.mean() / df.net.std() * np.sqrt(52), tn, tt))
    # per-stock check of the main signal: does each stock's own next-week excess return line up with S1?
    hits = []
    for stk in ex.columns:
        d = pd.concat([np.sign(sg.S1_volume).shift(1), ex[stk].shift(-1)], axis=1, sort=True).dropna()
        d = d[d.index >= "2020-01-01"]
        if len(d) > 52: hits.append((stk, (d.iloc[:, 0] * d.iloc[:, 1]).mean(), newey_west_t((d.iloc[:, 0] * d.iloc[:, 1]).values)[0]))
    W("  S1 long/short per stock (gross mean %/wk, t): " + ", ".join(f"{a} {b*100:+.2f} ({c:+.1f})" for a, b, c in hits))
    mains[sec] = run(sg.S1_volume, bk)
S = pd.DataFrame(allrows, columns=["sector", "signal", "mode", "weeks", "mean_wk", "buyhold_wk", "timing_wk", "hit", "sharpe", "nw_t", "timing_t"])
W("\nALL 18 COMBINATIONS (mean/buy-hold/timing in % per week; timing = return beyond holding the basket at the same average exposure)")
W(S.assign(**{c: (S[c] * 100).round(3) for c in ["mean_wk", "buyhold_wk", "timing_wk"]},
           hit=(S.hit * 100).round(1), sharpe=S.sharpe.round(2), nw_t=S.nw_t.round(2), timing_t=S.timing_t.round(2)).to_string(index=False))
W(f"\n  18 tests: a Bonferroni-adjusted 5% bar needs |t| > {stats.norm.ppf(1-0.05/36):.2f}. "
  f"Timing t-stats above 2: {(S.timing_t.abs()>2).sum()}.")
W("\nMAIN PRE-SPECIFIED TEST PER SECTOR: S1 volume, long/short")
for sec, df in mains.items():
    W(describe(df.net.values, f"{sec} S1 long/short weekly net", periods_per_year=52, hac=True))
    W(outlier_block(df.net.values, f"{sec} S1 weekly net"))
    h = len(df) // 2
    W(f"  first half mean {df.net.iloc[:h].mean()*100:+.3f}%/wk  second half {df.net.iloc[h:].mean()*100:+.3f}%/wk\n")
# pooled across the three sectors
pool = pd.concat([m.net for m in mains.values()], axis=1).mean(axis=1).dropna()
W(describe(pool.values, "Equal-weight of the three sector strategies", periods_per_year=52, hac=True))
rep = "\n".join(L); open(os.path.join(RESULTS, "sector_results.txt"), "w").write(rep); print(rep)
S.to_csv(os.path.join(RESULTS, "sector_all_combinations.csv"), index=False, float_format="%.5f")
