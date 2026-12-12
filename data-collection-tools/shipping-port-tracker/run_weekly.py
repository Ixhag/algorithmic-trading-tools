"""
Run every weekly collector in one go (schedule it for Wednesday mornings, after PortWatch's
Tuesday update and before Drewry's Thursday update is replaced).
Usage: python run_weekly.py
Daily-only collectors (la_signal.py) and the always-on aisstream collector are scheduled separately.
"""
import subprocess, sys, os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "collectors"))
import helpers  # noqa: E402  (loads the .env file so key checks below see your keys)

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS = [
    ["collectors/portwatch.py", "ports", "--preset", "mobile", "asia6"],
    ["collectors/portwatch.py", "chokepoints"],
    ["collectors/gscpi.py"],
    ["collectors/drewry_wci.py"],
    ["collectors/sea_intelligence.py"],
    ["collectors/la_lb_ports.py"],
    ["collectors/prices.py", "HCC", "IWM", "XME", "SPY", "ZIM", "MATX", "DAC", "GSL"],
    ["collectors/socrata_feeds.py", "bts_indicators", "usda_barge_grain_tons", "usda_barge_rates", "usda_idle_container_fleet"],
    ["collectors/stb_rail.py", "--since", (__import__("datetime").date.today() - __import__("datetime").timedelta(days=120)).isoformat()],
    ["collectors/waterways.py"],
    ["collectors/regional_ports.py", "--months", "3"],
    ["collectors/fred_series.py"],
]
JOBS += [["collectors/supplymaven.py"]]   # free tier, no key needed
if os.environ.get("GFW_API_TOKEN"):     # optional: last 90 days of AIS presence and cargo port visits
    JOBS += [["collectors/gfw_ports.py", "presence"], ["collectors/gfw_ports.py", "port_visits"]]
if os.environ.get("CENSUS_API_KEY"):   # optional: needs a free key
    JOBS += [["collectors/census_ports.py", "exports", "2701", "--start", "2019-01"],
             ["collectors/census_ports.py", "exports", "271111", "--start", "2019-01"]]
failed = []
for job in JOBS:
    print("\n=== " + " ".join(job))
    r = subprocess.run([sys.executable] + [os.path.join(HERE, job[0])] + job[1:], cwd=HERE)
    if r.returncode: failed.append(job[0])
print("\nDone." + (f" Failed: {', '.join(failed)}" if failed else " All collectors ran."))
