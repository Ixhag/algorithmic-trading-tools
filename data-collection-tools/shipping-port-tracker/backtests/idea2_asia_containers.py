"""
Idea 2: Asian container-port activity (IMF PortWatch) -> container shipping stocks, weekly
==========================================================================================
Ports  : Shanghai, Ningbo, Singapore, Busan, Kaohsiung, Xiamen (PortWatch port ids 1188, 824,
         1201, 1065, 541, 1404). Free PortWatch data has ship calls and estimated tonnage, not
         waiting times, so "congestion" is proxied by activity and by tonnes-per-call.
Signals (fixed in advance, not optimized):
  S1 "volume"     : 4-week container export tonnage vs the same 4 weeks a year earlier.
  S2 "accel"      : S1 now minus S1 four weeks ago (is growth speeding up or slowing?).
  S3 "load factor": 4-week tonnes per container ship call, YoY (fuller ships = tighter market).
Timing : weeks end Friday. PortWatch publishes Tuesdays with data a few days old, so a signal
         built from data through Friday t is traded at the close of Friday t+1 and held to
         Friday t+2 (one full week of lag - conservative, no look-ahead).
Trade  : long the stock basket when the signal > 0, short when < 0, hedged vs SPY.
         Also a long-or-flat version. Costs 0.125% each way on every change in position.
Stocks : liners selling at market rates (ZIM, MATX) and long-charter shipowners (DAC, GSL).
"""
import sys, os
import numpy as np, pandas as pd
from scipy import stats
sys.path.insert(0, os.path.dirname(__file__))
from common import describe, outlier_block, load_prices, DATA, CHART, RESULTS, portwatch_daily, newey_west_t

D = DATA
ONE_WAY = 0.00125
px = load_prices(os.path.join(CHART, "prices_daily.csv"))
wpx = px.resample("W-FRI").last()
wret = wpx.pct_change()
excess = wret.sub(wret["SPY"], axis=0)

pw = portwatch_daily(['port1188','port824','port1201','port1065','port541','port1404'], ['portcalls_container','export_container','import_container'], "portwatch_asia6_container_daily.csv").set_index("date")
wk = pw.resample("W-FRI").sum()
wk = wk[wk.index <= pw.index.max()]           # drop the partial last week
r4 = wk.rolling(4).sum()
sig = pd.DataFrame(index=wk.index)
sig["S1_volume"] = r4.export_container / r4.export_container.shift(52) - 1
sig["S2_accel"] = sig.S1_volume - sig.S1_volume.shift(4)
lf = r4.export_container / r4.portcalls_container
sig["S3_loadfactor"] = lf / lf.shift(52) - 1
sig = sig.dropna()

BASKETS = {"Liners (ZIM, MATX)": ["ZIM", "MATX"], "ZIM": ["ZIM"], "MATX": ["MATX"],
           "Charter owners (DAC, GSL)": ["DAC", "GSL"]}

def run(signal, names, long_flat=False):
    # position decided at close of Friday t+1 using signal from week t; earns week t+2
    pos = np.sign(signal).shift(1)
    if long_flat: pos = pos.clip(lower=0)
    basket = excess[names].mean(axis=1, skipna=True)
    fwd = basket.shift(-1)                      # return of the following week
    df = pd.DataFrame({"pos": pos, "fwd": fwd}).dropna()
    df = df[df.index >= "2020-01-01"]
    turn = df.pos.diff().abs().fillna(df.pos.abs())
    df["net"] = df.pos * df.fwd - turn * ONE_WAY
    return df

L = []; P = L.append
P("IDEA 2 - ASIAN CONTAINER-PORT ACTIVITY -> CONTAINER SHIPPING STOCKS (weekly, vs SPY)")
P(f"Signal weeks {sig.index.min().date()} to {sig.index.max().date()}. One-week publication lag applied.\n")
P("A) Predictive check: rank correlation of each signal with the basket's excess return two weeks later")
for s in sig.columns:
    for bn, names in BASKETS.items():
        b = excess[names].mean(axis=1).shift(-2)
        d = pd.concat([sig[s], b], axis=1, sort=True).dropna(); d = d[d.index >= "2020-01-01"]
        rho, p = stats.spearmanr(d.iloc[:, 0], d.iloc[:, 1])
        P(f"  {s:14s} vs {bn:26s} rho {rho:+.3f}  p {p:.3f}  n={len(d)}")
P("")
summary = []
for s in sig.columns:
    for bn, names in BASKETS.items():
        for lf in (False, True):
            df = run(sig[s], names, lf)
            x = df.net.values; tnw, _ = newey_west_t(x)
            sr = x.mean() / x.std(ddof=1) * np.sqrt(52)
            # timing skill = strategy return minus what the same average exposure to the basket would earn
            timing = df.net - df.pos.mean() * df.fwd; tt, _ = newey_west_t(timing.values)
            summary.append((s, bn, "long/flat" if lf else "long/short", len(x), x.mean(), df.fwd.mean(), df.pos.mean(),
                            timing.mean(), (x > 0).mean(), sr, tnw, tt))
S = pd.DataFrame(summary, columns=["signal", "basket", "mode", "weeks", "mean_wk", "buyhold_wk", "avg_pos", "timing_wk",
                                   "hit", "sharpe", "nw_t", "timing_t"])
P("B) All 24 combinations (net of costs) - read with multiple-testing in mind")
P("   mean_wk/buyhold_wk/timing_wk in % per week; timing = return beyond simply holding the basket at the average exposure")
P(S.assign(mean_wk=lambda d: (d.mean_wk * 100).round(3), buyhold_wk=lambda d: (d.buyhold_wk * 100).round(3),
           avg_pos=lambda d: d.avg_pos.round(2), timing_wk=lambda d: (d.timing_wk * 100).round(3),
           hit=lambda d: (d.hit * 100).round(1), sharpe=lambda d: d.sharpe.round(2), nw_t=lambda d: d.nw_t.round(2),
           timing_t=lambda d: d.timing_t.round(2)).to_string(index=False))
P(f"\n  With 24 tests, a Bonferroni-adjusted 5% threshold needs |t| > {stats.norm.ppf(1-0.05/48):.2f}.")

P("\nC) Main pre-specified test: S1 volume signal, liners basket, long/short")
main = run(sig.S1_volume, BASKETS["Liners (ZIM, MATX)"])
P(describe(main.net.values, "S1 / liners / long-short, weekly net", periods_per_year=52, hac=True))
P(outlier_block(main.net.values, "S1 / liners weekly net"))
P("\n  Stability by year (mean weekly net, hit rate):")
for y, g in main.groupby(main.index.year):
    P(f"    {y}: {g.net.mean()*100:+.3f}%/wk  hit {(g.net>0).mean()*100:.0f}%  weeks {len(g)}")
h = len(main) // 2
for lab, part in [("first half", main.iloc[:h]), ("second half", main.iloc[h:])]:
    tnw, _ = newey_west_t(part.net.values)
    P(f"  {lab}: {part.index[0].date()} to {part.index[-1].date()}  mean {part.net.mean()*100:+.3f}%/wk  NW t {tnw:+.2f}")
P(f"\n  Buy-and-hold liners vs SPY over same weeks: mean {main.fwd.mean()*100:+.3f}%/wk")
best = S.loc[S.timing_t.abs().idxmax()]
P(f"\nD) Strongest timing result: {best.signal} / {best.basket} / {best['mode']}  timing t {best.timing_t:+.2f} "
  f"(in-sample pick out of 24: a lead to re-test on new data, not a result)")
rep = "\n".join(L); open(os.path.join(RESULTS, "idea2_results.txt"), "w").write(rep); print(rep)
main.to_csv(os.path.join(RESULTS, "idea2_main_weekly.csv"), float_format="%.5f")
sig.to_csv(os.path.join(RESULTS, "idea2_signals_weekly.csv"), float_format="%.5f")
