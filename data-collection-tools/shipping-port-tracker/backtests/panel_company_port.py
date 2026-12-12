"""
Panel test: does a company's own port activity predict its stock? (45 company-port pairs)
=========================================================================================
Use cases
  A. Port operators - listed companies whose revenue comes mainly from one port
     (Shanghai, Ningbo, Qingdao, Tianjin, Yantian, Hamburg, Tauranga, Piraeus, Mundra, ...).
     Signal uses total cargo tonnage (imports + exports) at that port.
  B. Single-terminal commodity exporters - coal, iron ore and LNG producers that ship through
     one or two ports (Mobile, Hampton Roads, Baltimore, Port Hedland, Newcastle, Sept-Iles,
     Richards Bay, Sabine Pass, ...). Signal uses the port's dry-bulk or tanker export tonnage.
Signal  : last 3 months of tonnage vs the same 3 months a year earlier (log change).
Timing  : month m's data is treated as known on the 10th of month m+1 (PortWatch publishes
          weekly with a few days' lag). Trades are placed at the close on/after that date.
Returns : stock minus its home-market index (or sector ETF), next 1 month and next 3 months.
Tests   : (1) time-series rule: long the stock if its port is growing, short if shrinking,
          all pairs equal-weighted each month; (2) cross-sectional: each month long the third
          of companies with the strongest port growth, short the weakest third;
          (3) Fama-MacBeth slope of next-month return on the signal; (4) permutation test:
          re-run (2) with companies randomly matched to the wrong ports, 2,000 times.
Costs   : 0.25% round trip whenever a position changes direction (rule 1) / each month (rule 2).
"""
import sys, os
import numpy as np, pandas as pd
from scipy import stats
sys.path.insert(0, os.path.dirname(__file__))
from common import describe, outlier_block, newey_west_t, DATA, CHART, RESULTS, rng

X = os.path.join(DATA, "expanded")
COST = 0.0025
TOTAL = "total"
# ticker: (group, sub-group, [ports], cargo field, benchmark)
PAIRS = {
 "600018.SS": ("Port operator", "China", ["port1188", "port2027"], TOTAL, "000001.SS"),
 "601018.SS": ("Port operator", "China", ["port824"], TOTAL, "000001.SS"),
 "601298.SS": ("Port operator", "China", ["port1069"], TOTAL, "000001.SS"),
 "600717.SS": ("Port operator", "China", ["port1297"], TOTAL, "000001.SS"),
 "000088.SZ": ("Port operator", "China", ["port1414"], TOTAL, "399001.SZ"),
 "601880.SS": ("Port operator", "China", ["port273", "port1415"], TOTAL, "000001.SS"),
 "601000.SS": ("Port operator", "China", ["port1266"], TOTAL, "000001.SS"),
 "601228.SS": ("Port operator", "China", ["port425", "port2401"], TOTAL, "000001.SS"),
 "601326.SS": ("Port operator", "China", ["port1072"], TOTAL, "000001.SS"),
 "600017.SS": ("Port operator", "China", ["port1105"], TOTAL, "000001.SS"),
 "002040.SZ": ("Port operator", "China", ["port2020"], TOTAL, "399001.SZ"),
 "000905.SZ": ("Port operator", "China", ["port1404"], TOTAL, "399001.SZ"),
 "HHFA.DE":   ("Port operator", "Other", ["port446"], TOTAL, "^GDAXI"),
 "POT.NZ":    ("Port operator", "Other", ["port1278"], TOTAL, "^NZ50"),
 "SPN.NZ":    ("Port operator", "Other", ["port153"], TOTAL, "^NZ50"),
 "NPH.NZ":    ("Port operator", "Other", ["port794"], TOTAL, "^NZ50"),
 "GPPL.NS":   ("Port operator", "Other", ["port907"], TOTAL, "^NSEI"),
 "ADANIPORTS.NS": ("Port operator", "Other", ["port777"], TOTAL, "^NSEI"),
 "PPA.AT":    ("Port operator", "Other", ["port908"], TOTAL, "GD.AT"),
 "NS8U.SI":   ("Port operator", "Other", ["port474", "port1414"], TOTAL, "^STI"),
 "WTE.TO":    ("Port operator", "Other", ["port1350"], "export_dry_bulk", "^GSPTSE"),
 "HCC":       ("Exporter", "Coal", ["port754"], "export_dry_bulk", "XME"),
 "AMR":       ("Exporter", "Coal", ["port826", "port818"], "export_dry_bulk", "XME"),
 "CNR":       ("Exporter", "Coal", ["port103"], "export_dry_bulk", "XME"),
 "WHC.AX":    ("Exporter", "Coal", ["port816"], "export_dry_bulk", "^AXJO"),
 "YAL.AX":    ("Exporter", "Coal", ["port816"], "export_dry_bulk", "^AXJO"),
 "NHC.AX":    ("Exporter", "Coal", ["port174"], "export_dry_bulk", "^AXJO"),
 "CRN.AX":    ("Exporter", "Coal", ["port398"], "export_dry_bulk", "^AXJO"),
 "SMR.AX":    ("Exporter", "Coal", ["port458"], "export_dry_bulk", "^AXJO"),
 "EXX.JO":    ("Exporter", "Coal", ["port1099"], "export_dry_bulk", "EZA"),
 "TGA.JO":    ("Exporter", "Coal", ["port1099"], "export_dry_bulk", "EZA"),
 "FMG.AX":    ("Exporter", "Iron ore", ["port955"], "export_dry_bulk", "^AXJO"),
 "MIN.AX":    ("Exporter", "Iron ore", ["port955"], "export_dry_bulk", "^AXJO"),
 "BHP.AX":    ("Exporter", "Iron ore", ["port955"], "export_dry_bulk", "^AXJO"),
 "RIO.AX":    ("Exporter", "Iron ore", ["port276", "port981"], "export_dry_bulk", "^AXJO"),
 "VALE":      ("Exporter", "Iron ore", ["port1328", "port506"], "export_dry_bulk", "EWZ"),
 "KIO.JO":    ("Exporter", "Iron ore", ["port1133"], "export_dry_bulk", "EZA"),
 "LIF.TO":    ("Exporter", "Iron ore", ["port1181"], "export_dry_bulk", "^GSPTSE"),
 "CIA.TO":    ("Exporter", "Iron ore", ["port1181"], "export_dry_bulk", "^GSPTSE"),
 "RAIL3.SA":  ("Exporter", "Grain/rail", ["port1160"], "export_dry_bulk", "^BVSP"),
 "CQP":       ("Exporter", "LNG", ["port2388"], "export_tanker", "XLE"),
 "LNG":       ("Exporter", "LNG", ["port2388"], "export_tanker", "XLE"),
 "VG":        ("Exporter", "LNG", ["port2480", "port2329"], "export_tanker", "XLE"),
}

# ---------- load ----------
px = pd.read_csv(os.path.join(CHART, "prices_expanded.csv"), parse_dates=["date"]).pivot(index="date", columns="symbol", values="adjclose").sort_index()
pw = pd.read_csv(os.path.join(X, "pw_monthly_by_port.csv"))
pw["total"] = pw["import"] + pw["export"]
pw["month"] = pd.PeriodIndex(pd.to_datetime(dict(year=pw.year, month=pw.month, day=1)), freq="M")
last_full = pw.month.max() - 1                       # latest month is partial
pw = pw[pw.month <= last_full]

def port_series(ports, field):
    s = pw[pw.portid.isin(ports)].groupby("month")[field].sum()
    return s.reindex(pd.period_range(s.index.min(), s.index.max(), freq="M"))

def price_on_or_after(sym, d):
    s = px[sym].dropna(); i = s.index.searchsorted(d)
    return (s.index[i], s.iloc[i]) if i < len(s) else (None, np.nan)

def price_on_or_before(sym, d):
    s = px[sym].dropna(); i = s.index.searchsorted(d, side="right") - 1
    return s.iloc[i] if i >= 0 else np.nan

rows = []
for tk, (grp, sub, ports, field, bench) in PAIRS.items():
    if tk not in px or bench not in px: continue
    s = port_series(ports, field)
    r3 = s.rolling(3).sum()
    sig3 = np.log(r3 / r3.shift(12)).replace([np.inf, -np.inf], np.nan)
    sig1 = np.log(s / s.shift(12)).replace([np.inf, -np.inf], np.nan)
    for m in sig3.dropna().index:
        t0 = (m + 1).to_timestamp() + pd.Timedelta(days=9)           # 10th of next month
        d0, p0 = price_on_or_after(tk, t0)
        if d0 is None or np.isnan(p0): continue
        out = {"ticker": tk, "group": grp, "sub": sub, "month": str(m), "trade_date": d0.date(),
               "sig3": sig3[m], "sig1": sig1.get(m, np.nan)}
        b0 = price_on_or_before(bench, d0)
        for h in (1, 3):
            d1, p1 = price_on_or_after(tk, (m + 1 + h).to_timestamp() + pd.Timedelta(days=9))
            if d1 is None or d1 <= d0: out[f"fwd{h}"] = np.nan; continue
            out[f"fwd{h}"] = (p1 / p0 - 1) - (price_on_or_before(bench, d1) / b0 - 1)
        rows.append(out)
P_ = pd.DataFrame(rows).dropna(subset=["fwd1"])
P_.to_csv(os.path.join(RESULTS, "panel_observations.csv"), index=False, float_format="%.5f")

# ---------- tests ----------
L = []; W = L.append
W("PANEL TEST - COMPANIES vs THEIR OWN PORT (IMF PortWatch, monthly)")
W(f"{P_.ticker.nunique()} companies, {len(P_)} company-months, {P_.month.min()} to {P_.month.max()}")
W(f"  Port operators: {P_[P_.group=='Port operator'].ticker.nunique()}   Exporters: {P_[P_.group=='Exporter'].ticker.nunique()}\n")

def ts_rule(df, sig="sig3", h="fwd1"):
    """Long if port growing, short if shrinking; equal-weight across pairs each month."""
    d = df.dropna(subset=[sig, h]).sort_values(["ticker", "month"]).copy()
    d["pos"] = np.sign(d[sig])
    d["flip"] = d.groupby("ticker").pos.diff().abs().fillna(1).gt(0)
    d["net"] = d.pos * d[h] - d.flip * COST
    return d.groupby("month").net.mean()

def xs_rule(df, sig="sig3", h="fwd1", shuffle=False):
    d = df.dropna(subset=[sig, h]).copy()
    if shuffle:   # break the company-port link, keep each month's signal distribution
        d[sig] = d.groupby("month")[sig].transform(lambda x: rng.permutation(x.values))
    out = {}
    for m, g in d.groupby("month"):
        if len(g) < 9: continue
        q = g[sig].rank(pct=True)
        out[m] = g.loc[q > 2/3, h].mean() - g.loc[q <= 1/3, h].mean() - 2 * COST
    return pd.Series(out)

def fama_macbeth(df, sig="sig3", h="fwd1"):
    sl = {}
    for m, g in df.dropna(subset=[sig, h]).groupby("month"):
        if len(g) < 9: continue
        z = (g[sig] - g[sig].mean()) / g[sig].std(ddof=0)
        sl[m] = np.polyfit(z, g[h], 1)[0]
    sl = pd.Series(sl); t, lags = newey_west_t(sl.values)
    return sl.mean(), t, len(sl)

W("1) TIME-SERIES RULE (long if own port is growing YoY, short if shrinking), monthly, all pairs")
ts = ts_rule(P_)
W(describe(ts.values, "All pairs, 1-month hold", periods_per_year=12, hac=True))
W(outlier_block(ts.values, "All pairs monthly"))
d_ = P_.dropna(subset=["sig3", "fwd1"]).copy(); d_["pos"] = np.sign(d_.sig3)
for grp, g in [("All", d_)] + list(d_.groupby("group")):
    bh = g.groupby("month").fwd1.mean(); ex = g.pos.mean()
    tim = (g.assign(x=g.pos * g.fwd1).groupby("month").x.mean()) - ex * bh
    tt, _ = newey_west_t(tim.values)
    W(f"  Exposure check [{grp}]: long {(g.pos>0).mean()*100:.0f}% of the time; simply holding these stocks vs their index earned "
      f"{bh.mean()*100:+.2f}%/mo; return from timing beyond that average exposure {tim.mean()*100:+.2f}%/mo (NW t {tt:+.2f}, gross)")

W("\n2) CROSS-SECTIONAL RULE (long strongest-port third, short weakest third), monthly")
xs = xs_rule(P_)
W(describe(xs.values, "Top third minus bottom third, 1-month hold", periods_per_year=12, hac=True))
W(outlier_block(xs.values, "Long-short monthly"))
perm = np.array([xs_rule(P_, shuffle=True).mean() for _ in range(2000)])
W(f"  Permutation test (companies matched to random ports, 2,000 runs): real mean {xs.mean()*100:+.2f}%/month, "
  f"random mean {perm.mean()*100:+.2f}%, share of random runs beating the real one = {(perm >= xs.mean()).mean():.3f}")

W("\n3) FAMA-MACBETH: next-month return per 1 standard deviation of port growth")
for sig in ("sig3", "sig1"):
    for h in ("fwd1", "fwd3"):
        b, t, n = fama_macbeth(P_, sig, h)
        W(f"  signal {'3-month' if sig=='sig3' else '1-month'} YoY, horizon {h[-1]} month(s): slope {b*100:+.3f}% per SD, Newey-West t {t:+.2f}, months {n}")

W("\n4) BY USE CASE (time-series rule, 1-month hold, net)")
for (grp, sub), g in P_.groupby(["group", "sub"]):
    s = ts_rule(g); tt, _ = newey_west_t(s.values) if len(s) > 10 else (np.nan, 0)
    W(f"  {grp:13s} {sub:10s} companies {g.ticker.nunique():2d}  months {len(s):3d}  mean {s.mean()*100:+.2f}%/mo  hit {(s>0).mean()*100:4.0f}%  NW t {tt:+.2f}")
for grp, g in P_.groupby("group"):
    s = ts_rule(g); tt, _ = newey_west_t(s.values)
    W(f"  {grp:24s} all       companies {g.ticker.nunique():2d}  months {len(s):3d}  mean {s.mean()*100:+.2f}%/mo  NW t {tt:+.2f}")

W("\n5) PER COMPANY (time-series rule, 1-month hold, net) - sorted by t-stat")
pc = []
for tk, g in P_.groupby("ticker"):
    s = ts_rule(g)
    if len(s) < 12: continue
    tt, _ = newey_west_t(s.values); pc.append((tk, PAIRS[tk][1], len(s), s.mean(), (s > 0).mean(), tt))
pc = pd.DataFrame(pc, columns=["ticker", "sub", "months", "mean", "hit", "nw_t"]).sort_values("nw_t", ascending=False)
for r in pc.itertuples():
    W(f"  {r.ticker:14s} {r.sub:10s} months {r.months:3d}  mean {r.mean*100:+6.2f}%/mo  hit {r.hit*100:4.0f}%  t {r.nw_t:+.2f}")
W(f"  Companies with t > 2: {(pc.nw_t>2).sum()} of {len(pc)}; t < -2: {(pc.nw_t<-2).sum()} "
  f"(by chance alone expect about {len(pc)*0.025:.1f} on each side)")

W("\n6) ROBUSTNESS (time-series rule)")
for lab, d in [("3-month hold", None), ("1-month YoY signal", "sig1"), ("excluding 2020", "ex2020"),
               ("first half", "h1"), ("second half", "h2")]:
    if lab == "3-month hold": s = ts_rule(P_, h="fwd3") / 3   # per-month equivalent
    elif d == "sig1": s = ts_rule(P_, sig="sig1")
    elif d == "ex2020": s = ts_rule(P_[~P_.month.str.startswith("2020")])
    else:
        ms = sorted(P_.month.unique()); cut = ms[len(ms)//2]
        s = ts_rule(P_[P_.month < cut]) if d == "h1" else ts_rule(P_[P_.month >= cut])
    tt, _ = newey_west_t(s.values)
    W(f"  {lab:20s} mean {s.mean()*100:+.2f}%/mo  NW t {tt:+.2f}  months {len(s)}")

rep = "\n".join(L); open(os.path.join(RESULTS, "panel_results.txt"), "w").write(rep); print(rep)
pd.DataFrame({"ts_rule": ts, "xs_rule": xs}).to_csv(os.path.join(RESULTS, "panel_monthly_returns.csv"), float_format="%.5f")
