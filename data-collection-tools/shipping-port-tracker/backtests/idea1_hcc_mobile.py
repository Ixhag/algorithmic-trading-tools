"""
Idea 1: Warrior Met Coal (HCC) vs Port of Mobile dry-bulk exports (IMF PortWatch)
=================================================================================
Warrior exports through one terminal (McDuffie, Port of Mobile) per its 10-K.
Signal  : Mobile dry-bulk export tonnage for the quarter vs the same quarter a year earlier.
Timing  : PortWatch publishes weekly (Tuesdays) with a few days' lag, so the full quarter is
          only treated as known 10 calendar days after quarter end. Entry = first close on/after
          quarter end + 10 days. Exit = close of the trading day after Warrior's earnings release
          (all releases are after the 4pm close, dates from SEC 8-K filings).
Trade   : long HCC if exports rose YoY, short if they fell, hedged with an equal-dollar
          opposite position in the benchmark (XME metals & mining ETF; IWM as a check).
Costs   : 0.25% round trip.
"""
import sys, os
import numpy as np, pandas as pd
from scipy import stats
sys.path.insert(0, os.path.dirname(__file__))
from common import describe, outlier_block, load_prices, DATA, CHART, RESULTS, portwatch_daily

D = DATA
COST = 0.0025
EARNINGS = {  # quarter -> results release date (after close)
 "2020Q1":"2020-04-29","2020Q2":"2020-08-05","2020Q3":"2020-10-28","2020Q4":"2021-02-24",
 "2021Q1":"2021-05-05","2021Q2":"2021-08-04","2021Q3":"2021-11-02","2021Q4":"2022-02-22",
 "2022Q1":"2022-05-05","2022Q2":"2022-08-03","2022Q3":"2022-11-02","2022Q4":"2023-02-15",
 "2023Q1":"2023-05-03","2023Q2":"2023-08-02","2023Q3":"2023-11-01","2023Q4":"2024-02-14",
 "2024Q1":"2024-05-01","2024Q2":"2024-08-01","2024Q3":"2024-10-30","2024Q4":"2025-02-13",
 "2025Q1":"2025-04-30","2025Q2":"2025-08-06","2025Q3":"2025-11-05","2025Q4":"2026-02-12",
 "2026Q1":"2026-04-30","2026Q2":"2026-08-05","2026Q3":"2026-11-04"}

px = load_prices(os.path.join(CHART, "prices_daily.csv"))
pw = portwatch_daily(['port754'], ['portcalls_dry_bulk','export_dry_bulk'], "portwatch_mobile_daily.csv")
pw["q"] = pw.date.dt.to_period("Q")
qx = pw.groupby("q").agg(exp=("export_dry_bulk", "sum"), calls=("portcalls_dry_bulk", "sum"))
qx["yoy"] = qx.exp / qx.exp.shift(4) - 1
qx["calls_yoy"] = qx.calls / qx.calls.shift(4) - 1

def close_on_or_after(sym, d):
    s = px[sym].dropna(); i = s.index.searchsorted(pd.Timestamp(d)); return s.index[i], s.iloc[i]

def next_close_after(sym, d):
    s = px[sym].dropna(); i = s.index.searchsorted(pd.Timestamp(d), side="right"); return s.index[i], s.iloc[i]

def close_on(sym, d):
    s = px[sym].dropna(); i = s.index.searchsorted(pd.Timestamp(d), side="right") - 1; return s.iloc[i]

rows = []
for qs, ed in EARNINGS.items():
    q = pd.Period(qs, "Q")
    if q not in qx.index or np.isnan(qx.loc[q, "yoy"]): continue
    sig = qx.loc[q, "yoy"]; d = 1 if sig > 0 else -1
    entry_day = q.end_time.normalize() + pd.Timedelta(days=10)
    e_dt, h0 = close_on_or_after("HCC", entry_day)
    x_dt, h1 = next_close_after("HCC", ed)
    r = {"quarter": qs, "export_tonnes": int(qx.loc[q, "exp"]), "exports_yoy": sig,
         "calls_yoy": qx.loc[q, "calls_yoy"], "direction": "LONG" if d > 0 else "SHORT",
         "entry": e_dt.date(), "exit": x_dt.date(), "hcc_ret": h1 / h0 - 1}
    for b in ("XME", "IWM"):
        r[f"{b}_ret"] = close_on(b, x_dt) / close_on(b, e_dt) - 1
        r[f"net_vs_{b}"] = d * (r["hcc_ret"] - r[f"{b}_ret"]) - COST
    # earnings-day reaction only (close of release day -> close next day), vs XME
    pre = close_on("HCC", ed); rx = h1 / pre - 1 - (close_on("XME", x_dt) / close_on("XME", ed) - 1)
    r["earn_reaction_vs_XME"] = rx
    r["pre_earn_drift_vs_XME"] = (pre / h0 - 1) - (close_on("XME", ed) / close_on("XME", e_dt) - 1)
    rows.append(r)

T = pd.DataFrame(rows)
T.to_csv(os.path.join(RESULTS, "idea1_trades.csv"), index=False, float_format="%.5f")
L = []; P = L.append
P("IDEA 1 - WARRIOR MET COAL vs PORT OF MOBILE EXPORTS (quarterly, 2020Q1-2026Q3)")
P(f"{len(T)} quarters. Long when Mobile dry-bulk exports up YoY ({(T.exports_yoy>0).sum()} quarters), short when down ({(T.exports_yoy<=0).sum()}).\n")
P("A) Does the port signal line up with what the stock does? (Spearman rank correlation)")
for col, lab in [("earn_reaction_vs_XME", "earnings-day reaction"), ("pre_earn_drift_vs_XME", "drift from entry to release"),
                 ("hcc_ret", "HCC raw return entry->exit")]:
    rho, p = stats.spearmanr(T.exports_yoy, T[col]); P(f"  exports YoY vs {lab:30s} rho {rho:+.2f}  p {p:.3f}")
rho, p = stats.spearmanr(T.calls_yoy, T.earn_reaction_vs_XME); P(f"  port-call count YoY vs earnings-day reaction    rho {rho:+.2f}  p {p:.3f}")
P("\nB) Strategy returns (entry ~10 days after quarter end -> day after earnings)")
P(describe(T.net_vs_XME.values, "Net vs XME (main)", periods_per_year=4))
P(describe(T.net_vs_IWM.values, "Net vs IWM (check)", periods_per_year=4))
P("\nC) Outlier-adjusted (net vs XME)")
P(outlier_block(T.net_vs_XME.values, "Net vs XME"))
P("\nD) Long-side vs short-side")
for dd in ("LONG", "SHORT"):
    v = T[T.direction == dd].net_vs_XME.values
    if len(v) > 2: P(f"  {dd:5s} n={len(v):2d} mean {v.mean()*100:+.2f}%  hit {(v>0).mean()*100:.0f}%")
P("\nE) Stability: first half vs second half of the sample")
h = len(T) // 2
for lab, part in [("first half", T.iloc[:h]), ("second half", T.iloc[h:])]:
    v = part.net_vs_XME.values; P(f"  {lab:11s} ({part.quarter.iloc[0]}-{part.quarter.iloc[-1]}) n={len(v)} mean {v.mean()*100:+.2f}%  hit {(v>0).mean()*100:.0f}%")
P("\nF) Baseline: always long HCC vs XME over the same windows (is the signal adding anything?)")
base = (T.hcc_ret - T.XME_ret - 0.0025).values
P(f"  always-long mean {base.mean()*100:+.2f}%  hit {(base>0).mean()*100:.0f}%   vs signal mean {T.net_vs_XME.mean()*100:+.2f}%")
rep = "\n".join(L); open(os.path.join(RESULTS, "idea1_results.txt"), "w").write(rep); print(rep)
print("\n", T[["quarter", "exports_yoy", "direction", "entry", "exit", "earn_reaction_vs_XME", "net_vs_XME"]].round(3).to_string(index=False))
