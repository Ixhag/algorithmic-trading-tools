# Data sources and related open-source tools

## Built into this toolkit (free)

| Data | Level | Frequency / history | Collector |
|---|---|---|---|
| IMF PortWatch port calls + tonnage by ship type | Port (2,065 ports), chokepoints | Daily, weekly release, 2019- | `portwatch.py`, `expanded_dataset.py` |
| BTS: container ships **awaiting berths** and **anchored**, by US port | Port | Weekly, 2019- | `socrata_feeds.py` |
| BTS: loaded/empty import & export TEU by port, rail dwell, truck speeds near ports | Port / national | Weekly-monthly | `socrata_feeds.py` |
| STB EP 724: cars not moved 48h, terminal dwell, trains held, coal unit-train loadings planned vs actual, grain car orders past due | Railroad / terminal | Weekly, multi-year | `stb_rail.py` |
| USDA AgTransport: grain barge tonnage by lock, barge rates, idle container fleet, US port x commodity ag trade | Lock / port / commodity | Weekly-monthly | `socrata_feeds.py` |
| US Census port x HS trade (value and vessel weight) | US port x commodity | Monthly, 2013- (free key) | `census_ports.py` |
| Port of LA Signal: ships at berth, days at berth, booked imports 3 weeks ahead | Port | Daily snapshot | `la_signal.py` |
| Port of LA / Long Beach monthly TEU | Port | Monthly | `la_lb_ports.py` |
| Pilbara Ports: Port Hedland / Dampier throughput and iron-ore exports | Port (company-specific: BHP, FMG, MinRes, Rio) | Monthly | `regional_ports.py` |
| Singapore MPA container throughput | Port | Monthly, 1995- | `regional_ports.py` |
| Panama Canal Gatun Lake level + projection; USGS Mississippi/Ohio river stage | Waterway | Daily | `waterways.py` |
| Drewry WCI, SCFI composite, Sea-Intelligence reliability, NY Fed GSCPI, FRED freight/backlog series | Global / national | Weekly-monthly | `drewry_wci.py`, `regional_ports.py`, `sea_intelligence.py`, `gscpi.py`, `fred_series.py` |
| aisstream.io live positions -> ships anchored / at berth and completed wait times | Your chosen areas | Live (free key) | `aisstream_live.py` |
| NOAA MarineCadastre historical US AIS | US waters | Daily files, months of lag | `marinecadastre.py` |

## Worth using by hand (free, not automated)

| Source | What it gives | Why not automated |
|---|---|---|
| **ImportYeti** (importyeti.com) | US import bills of lading **by company**: suppliers, shipment counts, ports | Website meant for manual search - check its terms before automating anything |
| **ANTAQ Estatístico Aquaviário** (Brazil, gov.br/antaq) | Cargo by Brazilian terminal and operator (e.g. Vale's Tubarão / Ponta da Madeira), monthly, downloadable files | Large yearly zip files; layout changes often |
| **Chinese port operator monthly announcements** (SSE/SZSE filings of SIPG, Ningbo-Zhoushan, Qingdao...) | Company-reported monthly container and cargo throughput | Filings are PDFs in Chinese |
| **NQBP, Gladstone Ports, Port of Newcastle** (Queensland/NSW coal ports) | Monthly coal throughput by terminal (Hay Point, Dalrymple Bay, Abbot Point...) | Each site formats reports differently |
| **Panama Canal Authority transit dashboard** (pancanal.com) | Vessels waiting to transit, average waiting time | Dashboard only, no download |
| **UNCTADstat PortCalls** | Median time in port by country and ship type (semi-annual) | Slow-moving; download from the data viewer |
| **Company quarterly production reports** (BHP, Rio, Fortescue, Vale, Warrior, Alpha...) | Shipments/sales volumes to check port signals against | Each company's PDF differs |

## Paid (for reference)
Marine Exchange of Southern California daily reports, Kpler / Vortexa (cargo-level flows), MarineTraffic / Spire
(full AIS), Panjiva / ImportGenius (full bill-of-lading data), Xeneta and Freightos terminal (route-level rates),
Baltic Exchange indices.

## GitHub projects used

| Project | Licence | How it is used |
|---|---|---|
| [GiuseppeSaluto/HarborWatch](https://github.com/GiuseppeSaluto/HarborWatch) | MIT | Its anchored / at-berth / underway logic and ship-type grouping are re-implemented in the shared `Tracker` (`aisstream_live.py`) |
| [joshs444/freight-radar](https://github.com/joshs444/freight-radar) | MIT | Its source list led to the Panama Canal, USGS river and FRED feeds (`waterways.py`, `fred_series.py`) |
| [GlobalFishingWatch/gfw-api-python-client](https://github.com/GlobalFishingWatch/gfw-api-python-client) | Apache-2.0 | Installed library behind `gfw_ports.py` (historical AIS presence, cargo port visits) |
| [MAPS-Lab/AISdb](https://github.com/MAPS-Lab/AISdb) | AGPL-3.0 | Installed library behind `aisdb_history.py`. Fine for personal use; if you ever publish or share the toolkit, AGPL terms apply to it |
| [M0r13n/pyais](https://github.com/M0r13n/pyais) | MIT | Installed library behind `ais_receiver.py` (own antenna) |
| [sdr-enthusiasts/docker-shipfeeder](https://github.com/sdr-enthusiasts/docker-shipfeeder) | see repo | Recommended receiver software that feeds `ais_receiver.py` over UDP |
| [aisstream/example](https://github.com/aisstream/example) | - | Message-format reference for `aisstream_live.py` |
| SupplyMaven MCP | Proprietary | Not copied. `supplymaven.py` is our own client for their public hosted endpoint, used under their terms of service |

Libraries are installed with pip, not copied into this folder, so each keeps its own licence.
