# Shipping & Port Data Toolkit

Free-data collectors for port and shipping signals, plus the two backtests (Warrior Met Coal vs
Port of Mobile, and Asian container ports vs container-shipping stocks).

## One-time setup (Windows)

1. Install **Python 3.12** from https://www.python.org/downloads/ (3.12, not 3.13: the AISdb add-on
   has no Windows build for 3.13 yet) - on the first installer
   screen tick **"Add python.exe to PATH"**.
2. Open **Command Prompt** in this folder (in File Explorer, click the address bar, type `cmd`, press Enter).
3. Install the libraries and the headless browser some collectors need:
   ```
   pip install -r requirements.txt
   pip install -r requirements-optional.txt
   python -m playwright install firefox
   ```
4. Copy **`.env.example`** to **`.env`** in this folder (`copy .env.example .env`), open `.env` with Notepad
   and paste your free API keys after the `=` signs. Each line says where to get that key. Every
   collector reads `.env` automatically, so there is nothing else to set. Keep the file private: git
   ignores it, so it is never uploaded.

## The collectors (all free)

| Command | Source | What you get | How often to run |
|---|---|---|---|
| `python collectors\portwatch.py ports --preset mobile asia6` | IMF PortWatch | Daily ship calls + import/export tonnage by ship type, per port, since 2019 | Weekly (Wed) |
| `python collectors\portwatch.py chokepoints` | IMF PortWatch | Daily transits through 28 chokepoints (Suez, Hormuz, Panama...) | Weekly |
| `python collectors\portwatch.py find "Houston"` | IMF PortWatch | Look up any port's id, then `ports <id>` | As needed |
| `python collectors\gscpi.py` | NY Fed | Global Supply Chain Pressure Index, monthly since 1997 | Monthly |
| `python collectors\drewry_wci.py` | Drewry | World Container Index composite + main routes ($/40ft) | Weekly (Thu/Fri) - no free history, so this builds it |
| `python collectors\sea_intelligence.py` | Sea-Intelligence | Global schedule reliability headline % | Monthly |
| `python collectors\la_lb_ports.py --from 2015` | Port of LA + Long Beach | Monthly TEU: loaded/empty imports and exports | Monthly |
| `python collectors\la_signal.py` | Port of LA Signal | Ships at berth, avg days at berth (congestion), import TEU booked 3 weeks ahead | **Daily** - builds history |
| `python collectors\aisstream_live.py` | aisstream.io | Ships in / stopped in your areas every 15 min (Mobile terminal, Mobile Bay anchorage, LA/LB anchorage) | Leave running |
| `python collectors\marinecadastre.py 2024-01-01 2024-01-31 --area mobile` | NOAA MarineCadastre | Historical US AIS positions inside an area (big downloads; published months late) | For backtests |
| `python collectors\prices.py HCC ZIM MATX --start 2019-01-01` | Yahoo Finance (unofficial) | Daily prices incl. dividend-adjusted close | Weekly |
| `python collectors\socrata_feeds.py` | US BTS + USDA | **Container ships awaiting berths / anchored off US ports (weekly, by port, since 2019)**, loaded import/export TEU by port, grain barge tonnage and rates, idle container fleet, port-by-commodity ag trade | Weekly |
| `python collectors\stb_rail.py` | US Surface Transportation Board | Weekly railroad backlogs by railroad: cars not moved 48h, terminal dwell, cars online, trains held, coal unit-train loadings planned vs actual, grain car orders past due | Weekly (first run: full history) |
| `python collectors\census_ports.py exports 2701` | US Census (free key) | Official monthly exports/imports **by US port and HS code** (coal 2701, iron ore 2601, LNG 271111, grain 1005/1201, cars 8703 ...) | Monthly |
| `python collectors\waterways.py` | Panama Canal Authority + USGS | Gatun Lake level (limits Panama transits) and Mississippi/Ohio river stage (limits barges) | Weekly |
| `python collectors\regional_ports.py` | Singapore MPA, Pilbara Ports, Shanghai Shipping Exchange | Singapore monthly TEU, Port Hedland/Dampier monthly iron-ore exports, SCFI composite | Weekly |
| `python collectors\fred_series.py` | FRED (St. Louis Fed) | Unfilled orders (backlog), inventories/sales, Cass freight, rail carloads, freight PPIs, iron ore/coal/LNG prices | Monthly |
| `python run_weekly.py` | All weekly ones above | One command for the weekly batch | Weekly |

### Add-ons from open-source projects (install with `pip install -r requirements-optional.txt`)

| Command | Built on | What you get |
|---|---|---|
| `python collectors\gfw_ports.py presence --start 2023-01-01` | Global Fishing Watch API client (Apache-2.0) | **Historical** daily vessel-hours of cargo ships and tankers in each area (years back) - congestion history for backtests. Needs `GFW_API_TOKEN` |
| `python collectors\gfw_ports.py port_visits --start 2024-01-01` | same | Every cargo-ship port visit in each area with its length in hours |
| `python collectors\aisdb_history.py build` then `... waits --start 2023-01-01` | AISdb (AGPL-3.0) | Loads MarineCadastre history and your live AIS into a database, rebuilds ship tracks, and writes historical ships-at-anchor counts and completed waits |
| `python collectors\ais_receiver.py udp --port 10110` | pyais (MIT) | Your own AIS antenna (RTL-SDR + AIS-catcher, or sdr-enthusiasts docker-shipfeeder) -> same congestion/wait outputs, no API limits |
| `python collectors\supplymaven.py` | SupplyMaven hosted service | Daily Global Disruption Index, key commodity prices and critical disruption alerts (free tier, no key) |

All AIS collectors share one tracker (in `aisstream_live.py`): ships are classed as anchored,
at berth or underway using the method from HarborWatch (MIT), and each anchorage-to-berth move is
logged as a wait. Edit the `AREAS` list there to add ports; every AIS collector picks them up.

Keys go in `.env` (see setup step 4): `AISSTREAM_API_KEY`, `CENSUS_API_KEY`, `FRED_API_KEY` (only if the
no-key FRED download is blocked), `GFW_API_TOKEN`, `SUPPLYMAVEN_API_KEY` (optional).

See `SOURCES.md` for the full list of data sources and the GitHub projects reviewed.

Everything is saved as CSV files you can open in Excel, in the shared data folder next to the
other data-collection tools (`<repo>\data\shipping-port-tracker\`):

```
data\shipping-port-tracker\
  raw\                collected series, one CSV per source (portwatch_*.csv, gscpi.csv, ...)
    snapshots\        dated copies of each PortWatch download
    expanded\         PortWatch port panel for the panel and sector backtests
    la_signal_raw\, supplymaven_raw\   full page texts, in case a site changes its layout
  chart-data\         stock prices: prices_daily.csv, prices_expanded.csv
  cache\              AISdb database and its input files
  reports\backtests\  backtest results
```

PortWatch revises past numbers, so the snapshots give you an honest record of what was known on
each date. To keep the data elsewhere (another drive, say), set `DATA_DIR` in `.env`, e.g.
`DATA_DIR=E:\shipping-data`.

Not included: US customs bill-of-lading data (paid), full Sea-Intelligence/Xeneta reports (paid),
and Drewry history (paid).

## Scheduling (Windows Task Scheduler)

Start menu -> Task Scheduler -> Create Basic Task:
- **Weekly**, Wednesday 10:00 -> Action "Start a program" -> Program `python`, Arguments `run_weekly.py`,
  Start in: this folder's full path.
- **Daily**, 09:00 -> `python` with arguments `collectors\la_signal.py`, and a second daily task for `collectors\supplymaven.py`.
- aisstream: Trigger "At log on" -> `python` with arguments `collectors\aisstream_live.py`.

## Backtests

```
python backtests\idea1_hcc_mobile.py          # Warrior Met Coal vs Port of Mobile
python backtests\idea2_asia_containers.py     # 6 Asian ports vs ZIM/MATX/DAC/GSL
python backtests\panel_company_port.py        # 43 companies vs their own port (monthly)
python backtests\sector_weekly.py             # container / dry bulk / tanker sectors (weekly)
```
The last two read `raw\expanded\` and `chart-data\prices_expanded.csv`; refresh them with
`python collectors\expanded_dataset.py`. The first two use fresh collector files when present
(`raw\portwatch_port754.csv` etc.), otherwise the combined files `raw\portwatch_mobile_daily.csv`
and `raw\portwatch_asia6_container_daily.csv`. Prices come from `chart-data\prices_daily.csv`
(`python collectors\prices.py ...`). Results go to `reports\backtests\`.

A fresh copy of this repository has no data: run the collectors (or `python run_weekly.py`) and
`python collectors\expanded_dataset.py` first.

## Notes on data quality
- PortWatch counts ships and **estimates** tonnage from ship tracking; it does not see cargo
  manifests. Port-wide figures also include other companies' cargo.
- PortWatch publishes Tuesdays with data a few days old. The backtests wait a full week before
  trading on any number, to avoid using data before it was public.
- Web-page collectors (Drewry, Sea-Intelligence, LA/LB, Signal) read the page text; if a site
  redesigns, the script says "layout changed" and saves the raw page so it can be fixed.
