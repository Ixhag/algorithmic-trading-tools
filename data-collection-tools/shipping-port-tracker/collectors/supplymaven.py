"""
SupplyMaven supply-chain risk feed (hosted service at supplymaven.com/api/mcp; free tier works
without a key, add SUPPLYMAVEN_API_KEY in .env for more). This is our own small client for their
public MCP endpoint - their server code is proprietary and is not copied here; use is governed by
https://supplymaven.com/terms.

Free tools logged each run:
  supply_chain_risk_assessment     Global Disruption Index (0-100), rounded and 24h delayed on free tier
  commodity_price_monitor          5 key commodities on free tier
  supply_chain_disruption_alerts   critical port closures, strikes, sanctions, weather
With a Pro key you can add port_congestion_monitor, get_chokepoint_traffic, get_labor_actions ...
to TOOLS below.
Usage: python collectors/supplymaven.py            (run daily)
Output: raw/supplymaven_gdi.csv (date, GDI) and raw/supplymaven_raw/<date>.txt (full text)
"""
import sys, os, re, json, datetime as dt
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import session, path, upsert_csv, log, stamp

URL = "https://supplymaven.com/api/mcp"
TOOLS = ["supply_chain_risk_assessment", "commodity_price_monitor", "supply_chain_disruption_alerts"]


def rpc(s, method, params, rid, headers):
    r = s.post(URL, json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, headers=headers, timeout=90)
    r.raise_for_status()
    body = r.text
    if "text/event-stream" in r.headers.get("content-type", ""):     # streamable HTTP answers as SSE
        body = "\n".join(l[5:].strip() for l in body.splitlines() if l.startswith("data:"))
    return json.loads(body.splitlines()[-1]), r.headers.get("mcp-session-id")


def main():
    s = session()
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    key = os.environ.get("SUPPLYMAVEN_API_KEY")
    if key: h["Authorization"] = f"Bearer {key}"
    _, sid = rpc(s, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                   "clientInfo": {"name": "shipping-toolkit", "version": "1.0"}}, 1, h)
    if sid: h["Mcp-Session-Id"] = sid
    today = dt.date.today().isoformat(); texts = {}
    for i, t in enumerate(TOOLS, start=2):
        try:
            j, _ = rpc(s, "tools/call", {"name": t, "arguments": {}}, i, h)
            texts[t] = "\n".join(c.get("text", "") for c in j.get("result", {}).get("content", []))
            log(f"SupplyMaven {t}: {texts[t][:80]!r}")
        except Exception as e:
            log(f"SupplyMaven {t} failed: {e}")
    rd = path("supplymaven_raw"); os.makedirs(rd, exist_ok=True)
    open(os.path.join(rd, f"{today}.txt"), "w", encoding="utf-8").write("\n\n".join(f"### {k}\n{v}" for k, v in texts.items()))
    m = re.search(r"Global Disruption Index:\s*~?([\d.]+)", texts.get("supply_chain_risk_assessment", ""))
    if m:
        p, n = upsert_csv(pd.DataFrame([{"date": today, "gdi": m.group(1), "collected_utc": stamp()}]), "supplymaven_gdi.csv", ["date"])
        log(f"GDI {m.group(1)} -> {p} ({n} days)")


if __name__ == "__main__":
    main()
