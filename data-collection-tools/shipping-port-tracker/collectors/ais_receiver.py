"""
Your own AIS antenna -> the same congestion and wait-time outputs as aisstream_live.py.
Decodes raw AIS radio messages (NMEA !AIVDM sentences) with pyais (github.com/M0r13n/pyais, MIT).

A cheap setup: an RTL-SDR USB stick + marine VHF antenna + the free AIS-catcher program, or the
sdr-enthusiasts "docker-shipfeeder" container (github.com/sdr-enthusiasts/docker-shipfeeder), set to
send NMEA over UDP to this computer. A receiver on the coast near a port sees every ship there,
with no API limits, and shipfeeder can also share your data with MarineTraffic/VesselFinder etc.

Install once:  pip install pyais
Usage:
  python collectors/ais_receiver.py udp --port 10110          # listen to your receiver (Ctrl+C to stop)
  python collectors/ais_receiver.py file my_recording.nmea    # decode a saved NMEA log
Output: raw/rx_positions_YYYY-MM-DD.csv, raw/rx_area_states.csv, raw/rx_waits.csv
"""
import sys, os, time, socket, argparse
sys.path.insert(0, os.path.dirname(__file__))
from helpers import log
from aisstream_live import Tracker, FLUSH_S

POSITION_TYPES = {1, 2, 3, 18, 19}
STATIC_TYPES = {5, 24}


def handle(msg, tr, now):
    d = msg.asdict(); t = d.get("msg_type")
    if t in STATIC_TYPES:
        tr.static(d.get("mmsi"), d.get("ship_type")); return
    if t in POSITION_TYPES:
        lat, lon = d.get("lat"), d.get("lon")
        if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180: return
        tr.position(d.get("mmsi"), lat, lon, d.get("speed"), int(d["status"]) if d.get("status") is not None else None,
                    (d.get("shipname") or "").strip(), now)


def from_lines(lines, tr, live=False):
    from pyais.stream import IterMessages
    from pyais.messages import NMEAMessage
    t_flush = time.time() + FLUSH_S; n = 0
    buf = []
    for line in lines:
        line = line.strip()
        if not line.startswith(("!AIVDM", "!AIVDO")): continue
        try:
            nm = NMEAMessage(line.encode())
            if nm.is_single:
                msg = nm.decode()
            else:   # multi-part: collect fragments
                buf.append(nm)
                if len(buf) < nm.frag_cnt: continue
                msg = NMEAMessage.assemble_from_iterable(buf).decode(); buf = []
            handle(msg, tr, time.time()); n += 1
        except Exception:
            buf = []; continue
        if time.time() >= t_flush: tr.flush(); log(f"area states written ({n} messages)"); t_flush = time.time() + FLUSH_S
    tr.flush(); log(f"done: {n} messages decoded")


def udp_lines(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("0.0.0.0", port))
    log(f"listening for NMEA on UDP port {port}")
    while True:
        data, _ = s.recvfrom(65535)
        for l in data.decode(errors="ignore").splitlines(): yield l


def main():
    ap = argparse.ArgumentParser(); sub = ap.add_subparsers(dest="mode", required=True)
    u = sub.add_parser("udp"); u.add_argument("--port", type=int, default=10110)
    f = sub.add_parser("file"); f.add_argument("nmea_file")
    a = ap.parse_args(); tr = Tracker(prefix="rx")
    try:
        if a.mode == "udp": from_lines(udp_lines(a.port), tr, live=True)
        else: from_lines(open(a.nmea_file, encoding="utf-8", errors="ignore"), tr)
    except KeyboardInterrupt:
        tr.flush(); log("stopped")


if __name__ == "__main__":
    main()
