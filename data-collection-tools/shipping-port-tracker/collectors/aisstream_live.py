"""
aisstream.io live ship tracking -> port congestion and WAITING TIMES (free API key from aisstream.io).

For each area you define, every cargo ship and tanker is put in one of three states:
  underway  - moving faster than 0.5 knots
  at_berth  - stopped and reporting "moored", or inside one of the area's berth boxes
  anchored  - stopped anywhere else in the area (waiting)
This state logic follows the open-source HarborWatch project (github.com/GiuseppeSaluto/HarborWatch,
MIT licence), simplified to need no database: berth boxes replace its coastline-distance test.

Every 15 minutes it writes, per area: ships anchored, at berth and underway (cargo + tanker only).
Whenever a ship that was anchored moves in and berths (within 12 h) it logs a completed WAIT in hours -
the queue time that ports and shipping companies care about.

Setup:  put AISSTREAM_API_KEY=your_key in the toolkit's .env file
Usage:  python collectors/aisstream_live.py                 # run until Ctrl+C (best: leave it running)
        python collectors/aisstream_live.py --minutes 60
Output: raw/ais_area_states.csv   time, area, anchored, at_berth, underway
        raw/ais_waits.csv         completed waits: area, ship, time at anchor (hours), when it berthed
        raw/ais_positions_YYYY-MM-DD.csv  raw positions (can be large; delete old days if needed)
"""
import sys, os, json, asyncio, argparse, time, csv, datetime as dt
sys.path.insert(0, os.path.dirname(__file__))
from helpers import path, log

# Each area: outer box [[south, west], [north, east]] and optional berth boxes inside it.
AREAS = {
    "mobile": {"box": [[30.10, -88.20], [30.72, -87.90]],
               "berths": [[[30.64, -88.06], [30.71, -88.02]]]},          # McDuffie / Mobile river terminals
    "la_lb":  {"box": [[33.55, -118.35], [33.78, -118.05]],
               "berths": [[[33.70, -118.29], [33.77, -118.17]]]},        # LA / Long Beach inner harbour
    "hampton_roads": {"box": [[36.85, -76.45], [37.05, -75.95]],
               "berths": [[[36.90, -76.36], [36.99, -76.28]]]},          # Norfolk / Newport News terminals
}
SPEED_KN = 0.5
MOORED, AT_ANCHOR = 5, 1          # AIS navigational status codes
FLUSH_S = 900
STALE_S = 3 * 3600


def inside(lat, lon, box):
    (s, w), (n, e) = box; return s <= lat <= n and w <= lon <= e


def category(t):
    if t and 70 <= t <= 79: return "cargo"
    if t and 80 <= t <= 89: return "tanker"
    return "other" if t else "unknown"


def state(area, lat, lon, sog, nav):
    if sog >= SPEED_KN: return "underway"
    if nav == MOORED or any(inside(lat, lon, b) for b in AREAS[area].get("berths", [])): return "at_berth"
    return "anchored"


def append(name, header, row):
    p = path(name); new = not os.path.exists(p)
    with open(p, "a", newline="") as f:
        w = csv.writer(f)
        if new: w.writerow(header)
        w.writerow(row)



class Tracker:
    """Keeps each ship's state per area, writes positions, completed waits and area-state counts.
    Shared by aisstream_live.py (internet feed), ais_receiver.py (your own antenna, via pyais)
    and aisdb_history.py (historical AIS)."""

    def __init__(self, write_positions=True, prefix="ais", stale_s=STALE_S):
        self.ships, self.types, self.write_positions, self.prefix = {}, {}, write_positions, prefix
        self.stale_s = stale_s      # a ship not heard from for this long is no longer counted

    def static(self, mmsi, ship_type):
        if mmsi is not None and ship_type: self.types[mmsi] = int(ship_type)

    def position(self, mmsi, lat, lon, sog, nav, name="", now=None, time_utc=""):
        if mmsi is None or lat is None or lon is None: return None
        now = now if now is not None else time.time()
        area = next((a for a, c in AREAS.items() if inside(lat, lon, c["box"])), None)
        if area is None: return None
        sog = sog or 0; st = state(area, lat, lon, sog, nav)
        if self.write_positions:
            day = dt.datetime.fromtimestamp(now, dt.timezone.utc).date().isoformat()
            append(f"{self.prefix}_positions_{day}.csv", ["time_utc", "area", "mmsi", "name", "lat", "lon", "sog", "nav_status", "state"],
                   [time_utc, area, mmsi, name, lat, lon, sog, nav, st])
        prev = self.ships.get(mmsi)
        if prev and prev["state"] == "anchored" and st != "anchored":
            prev["anchor_spell"] = (prev["since"], now)          # remember the time spent at anchor
        if st == "at_berth" and prev and prev.get("anchor_spell") and prev["area"] == area:
            a0, a1 = prev["anchor_spell"]
            if now - a1 < 12 * 3600:                             # berthed within 12 h of leaving anchorage
                hrs = (a1 - a0) / 3600
                append(f"{self.prefix}_waits.csv", ["area", "mmsi", "name", "type", "anchored_from_utc", "left_anchor_utc", "berthed_at_utc", "wait_hours"],
                       [area, mmsi, name, category(self.types.get(mmsi)),
                        *(dt.datetime.fromtimestamp(x, dt.timezone.utc).isoformat(timespec="minutes") for x in (a0, a1, now)), round(hrs, 1)])
                log(f"wait completed: {name or mmsi} waited {hrs:.1f} h at {area}")
            prev["anchor_spell"] = None
        if not prev or prev["state"] != st or prev["area"] != area:
            spell = prev.get("anchor_spell") if prev else None
            self.ships[mmsi] = {"area": area, "state": st, "since": now, "last": now, "name": name, "anchor_spell": spell}
        else:
            prev["last"] = now
        return st

    def flush(self, now=None):
        now = now if now is not None else time.time()
        stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for area in AREAS:
            live = [v for k, v in self.ships.items() if v["area"] == area and now - v["last"] < self.stale_s
                    and category(self.types.get(k)) in ("cargo", "tanker", "unknown")]
            c = {s: sum(v["state"] == s for v in live) for s in ("anchored", "at_berth", "underway")}
            append(f"{self.prefix}_area_states.csv", ["time_utc", "area", "anchored", "at_berth", "underway"],
                   [stamp, area, c["anchored"], c["at_berth"], c["underway"]])

async def run(minutes):
    import websockets
    key = os.environ.get("AISSTREAM_API_KEY")
    if not key: sys.exit("Put AISSTREAM_API_KEY in the .env file first (free key at aisstream.io)")
    sub = {"APIKey": key, "BoundingBoxes": [a["box"] for a in AREAS.values()],
           "FilterMessageTypes": ["PositionReport", "ShipStaticData"]}
    tr = Tracker()
    t_end = time.time() + minutes * 60 if minutes else None; t_flush = time.time() + FLUSH_S
    while True:
        try:
            async with websockets.connect("wss://stream.aisstream.io/v0/stream", ping_interval=30) as ws:
                await ws.send(json.dumps(sub)); log("connected to aisstream")
                async for raw in ws:
                    msg = json.loads(raw); md = msg.get("MetaData", {}); mmsi = md.get("MMSI")
                    if msg.get("MessageType") == "ShipStaticData":
                        tr.static(mmsi, msg["Message"]["ShipStaticData"].get("Type")); continue
                    pr = msg.get("Message", {}).get("PositionReport")
                    if not pr: continue
                    now = time.time()
                    tr.position(mmsi, md.get("latitude"), md.get("longitude"), pr.get("Sog"), pr.get("NavigationalStatus"),
                                (md.get("ShipName") or "").strip(), now, md.get("time_utc", ""))
                    if now >= t_flush: tr.flush(now); log("area states written"); t_flush = now + FLUSH_S
                    if t_end and now >= t_end: tr.flush(now); return
        except Exception as e:   # reconnect on drops
            if t_end and time.time() >= t_end: return
            log(f"connection lost ({e}); reconnecting in 15 s"); await asyncio.sleep(15)



if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--minutes", type=float, default=0)
    try: asyncio.run(run(ap.parse_args().minutes))
    except KeyboardInterrupt: log("stopped")
