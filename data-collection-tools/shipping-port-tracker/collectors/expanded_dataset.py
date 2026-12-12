"""
Rebuild the data used by backtests/panel_company_port.py and backtests/sector_weekly.py:
  raw/expanded/pw_monthly_by_port.csv          monthly PortWatch totals for 49 ports
  raw/expanded/pw_daily_<group>.csv            daily totals for 3 sector port groups
  chart-data/prices_expanded.csv              daily adjusted prices for ~90 tickers + indices
Usage: python collectors/expanded_dataset.py            (takes ~5-10 minutes)
"""
import sys, os, json, time, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, get, DATA, CHART, log

OUT = os.path.join(DATA, "expanded"); os.makedirs(OUT, exist_ok=True)
URL = "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/Daily_Ports_Data/FeatureServer/0/query"
F = ["portcalls", "import", "export", "portcalls_container", "import_container", "export_container",
     "portcalls_dry_bulk", "import_dry_bulk", "export_dry_bulk", "portcalls_tanker", "import_tanker", "export_tanker"]
GROUPS = {
 "container_hubs": ["port1188", "port2027", "port824", "port1189", "port1414", "port1069", "port1065", "port1201", "port541",
                    "port1404", "port1269", "port960", "port474", "port664", "port1114", "port57", "port446"],
 "drybulk_export_ports": ["port955", "port276", "port981", "port1328", "port506", "port816", "port458", "port398", "port1099", "port1133", "port1181"],
 "crude_export_ports": ["port1091", "port526", "port570", "port1408", "port20", "port2479", "port743", "port362", "port2164", "port1020", "port833", "port264"],
}
PAIR_PORTS = ["port1188", "port2027", "port824", "port1069", "port1297", "port1414", "port273", "port1415", "port1266", "port644",
 "port425", "port2401", "port1072", "port1105", "port2020", "port1404", "port446", "port1278", "port153", "port794", "port960",
 "port907", "port777", "port908", "port592", "port474", "port1350", "port694", "port754", "port826", "port818", "port103",
 "port2388", "port264", "port2480", "port2329", "port1181", "port955", "port276", "port981", "port816", "port174", "port398",
 "port458", "port1328", "port506", "port1133", "port1099", "port1160"]
TICKERS = ["600018.SS", "601018.SS", "601298.SS", "600717.SS", "000088.SZ", "601880.SS", "601000.SS", "601228.SS", "601326.SS",
 "600017.SS", "002040.SZ", "000905.SZ", "HHFA.DE", "POT.NZ", "SPN.NZ", "NPH.NZ", "GPPL.NS", "ADANIPORTS.NS", "PPA.AT", "NS8U.SI",
 "WTE.TO", "HCC", "AMR", "CNR", "CQP", "LNG", "VG", "LIF.TO", "CIA.TO", "FMG.AX", "MIN.AX", "BHP.AX", "RIO.AX", "WHC.AX", "YAL.AX",
 "NHC.AX", "CRN.AX", "SMR.AX", "VALE", "KIO.JO", "EXX.JO", "TGA.JO", "RAIL3.SA", "ZIM", "MATX", "DAC", "GSL", "CMRE", "ESEA",
 "MAERSK-B.CO", "HLAG.DE", "1919.HK", "2603.TW", "2609.TW", "2615.TW", "011200.KS", "SBLK", "GNK", "SB", "DSX", "SHIP", "FRO",
 "DHT", "INSW", "TNK", "STNG", "ASC", "TRMD", "NAT", "TK", "OSG", "000001.SS", "399001.SZ", "^GDAXI", "^NZ50", "^NSEI", "^STI",
 "^HSI", "^GSPTSE", "^AXJO", "^BVSP", "EZA", "EWZ", "XME", "XLE", "SPY", "IWM", "^KS11", "^TWII", "^OMXC25", "GD.AT"]


def stats_query(s, ids, group_by):
    stats = json.dumps([{"statisticType": "sum", "onStatisticField": f, "outStatisticFieldName": f} for f in F])
    where = "portid IN (" + ",".join(f"'{i}'" for i in ids) + ")"
    rows, off = [], 0
    while True:   # POST: the query is too long for a URL
        r = s.post(URL, data={"where": where, "groupByFieldsForStatistics": group_by, "outStatistics": stats,
                              "orderByFields": group_by, "resultOffset": off, "resultRecordCount": 2000,
                              "returnGeometry": "false", "f": "json"}, timeout=180)
        j = r.json()
        if "error" in j: raise RuntimeError(j["error"])
        feats = [f["attributes"] for f in j["features"]]; rows += feats; off += len(feats)
        if not feats or (not j.get("exceededTransferLimit") and len(feats) < 2000): break
    return pd.DataFrame(rows)


def main():
    s = session()
    log("PortWatch monthly by port")
    m = stats_query(s, PAIR_PORTS, "portid,year,month")
    m[["portid", "year", "month"] + F].to_csv(os.path.join(OUT, "pw_monthly_by_port.csv"), index=False)
    for g, ids in GROUPS.items():
        log(f"PortWatch daily {g}")
        d = stats_query(s, ids, "year,month,day")
        d.insert(0, "date", pd.to_datetime(d[["year", "month", "day"]]).dt.strftime("%Y-%m-%d"))
        d[["date"] + F].to_csv(os.path.join(OUT, f"pw_daily_{g}.csv"), index=False)
    log("prices"); frames = []
    p1, p2 = int(dt.datetime(2019, 1, 1).timestamp()), int(time.time()) + 86400
    for t in TICKERS:
        try:
            j = get(f"https://query2.finance.yahoo.com/v8/finance/chart/{t}", s,
                    params={"period1": p1, "period2": p2, "interval": "1d", "events": "div,split"}).json()
            r = j["chart"]["result"][0]; q = r["indicators"]["quote"][0]
            ac = r["indicators"].get("adjclose", [{"adjclose": q["close"]}])[0]["adjclose"]
            df = pd.DataFrame({"symbol": t, "date": pd.to_datetime(r["timestamp"], unit="s") + pd.Timedelta(seconds=r["meta"]["gmtoffset"]),
                               "close": q["close"], "adjclose": ac}).dropna()
            df["date"] = df.date.dt.strftime("%Y-%m-%d"); frames.append(df)
        except Exception as e:
            log(f"  {t} failed: {e}")
        time.sleep(0.4)
    pd.concat(frames).to_csv(os.path.join(CHART, "prices_expanded.csv"), index=False, float_format="%.4f")
    log(f"done -> {OUT}")


if __name__ == "__main__":
    main()
