# gov-contracts-scrapper

Collects every U.S. and Canadian government contract and grant award that goes to a
publicly listed company, plus the company and price data needed to study them later.

**This tool only collects data.** It does not analyse, score, signal or trade, and it never
talks to a broker's trading API.

## Start in three steps

1. Double-click `setup.bat` (needs Python 3.10 or newer). It installs everything, including
   the two browsers the tool uses for war.gov.
2. Open `.env` (`notepad .env`) and fill in your name and email for SEC, and your Alpaca
   **paper-account** keys. Optionally set `DATA_DIR` and `REPORTS_DIR`.
3. Run `schedule.bat` and `schedule.bat live`. From then on it runs by itself.

Check it works first: `run.bat status`, then `run.bat diagnose dow`.

## What it collects

| Source | What | Timing |
|---|---|---|
| Department of War daily list (war.gov) | Contracts of $7.5M and up, one row per awardee | Posted about 5 p.m. Eastern on business days; seen within 2 minutes by the live watcher |
| USAspending.gov | Contract, IDV and grant transactions (each modification is its own row) | Civilian: a few business days. Defence contracts: withheld 90 days by the source |
| SAM.gov (optional, needs a free key) | Award notices | Days |
| CanadaBuys award notices and contract history | Federal contracts | Award notices refreshed every morning |
| Canada proactive publication | Contracts over $10,000; grants and contributions | Quarterly, 4 to 5 months late |
| SEC EDGAR | Share counts, filing index with exact acceptance times, 8-K item numbers | Daily |
| Alpaca market data | 1-minute bars, daily bars, tick quotes around award days and comparison days | Daily |

Only awards to companies in `reference\contractor_map.csv` are stored. Everything
downloaded is also kept compressed, so adding a company later needs no new downloads.

## Commands

| Command | What it does |
|---|---|
| `run.bat us` | Update all U.S. sources and continue their backfill (time-boxed, resumable) |
| `run.bat canada` | Update all Canadian sources |
| `run.bat live` | Watch war.gov for today's list (16:55 to 18:30 Eastern, one request every 90 to 120 s) |
| `run.bat universe` | Refresh the lists of listed companies (SEC, TMX) |
| `run.bat rematch` | Re-run matching on the cached raw data after you edit `contractor_map.csv` |
| `run.bat sec` | SEC share counts and filing index for matched companies |
| `run.bat prices` | Download the next chunk of prices (`--jobs-only`: only downloads requested through Claude) |
| `run.bat compact` | Merge many small files into few |
| `run.bat report` | Write `us\latest.md` and `canada\latest.md` in the shared reports folder (`<repo>\data\gov-contracts-scrapper\reports`) |
| `run.bat export` | Write CSV + Parquet exports and their data dictionary |
| `run.bat diagnose <source>` | Test one source and save what it returned (dow, wayback, usaspending, sec, canadabuys, alpaca, sam, zstd) |
| `run.bat status` | Is the data folder connected, disk space, learned request pacing |
| `run.bat init-data` | Accept the configured data folder (needed once for an external drive) |
| `run.bat verify` | Check the stored data: unreadable files, records stored twice, missing cached files, contractor_map dates, late listings and split jumps in prices. Removes only leftover temporary files. |
| `run.bat sql "SELECT ..."` | Look at the data yourself with a read-only query, e.g. `run.bat sql "SELECT ticker, count(*) FROM award_events GROUP BY 1 ORDER BY 2 DESC"` |

## Running by itself

| Command | Task | When (this PC's local time) |
|---|---|---|
| `schedule.bat` | Daily collection: company lists, U.S., Canada, SEC, prices, weekly compact, reports | Every day 18:41 (`schedule.bat 19:15` for another time) |
| `schedule.bat live` | war.gov watcher | Weekdays 16:55, ends 18:30 |
| `schedule.bat prices` | Optional overnight price backfill | Every day 00:30 to about 06:30 |
| `schedule.bat remove` / `remove live` / `remove prices` | Delete a task | |

Missed runs start when the PC is back on. A task never starts twice at once, and two
commands that work on the same files never run together (for example the overnight price
task and the daily task): the second one says it is skipped and changes nothing. Logs are in
`logs\` (the 60 newest of each kind are kept). The first weeks are a backfill to 2019: each
run does a chunk and the next run continues.

## Where things are

| Folder | Contents |
|---|---|
| `config.yaml` | Every setting, with comments |
| `.env` | Your contact details, keys and optional folders (never committed to git) |
| `reference\contractor_map.csv` | Name pattern -> ticker. **You own this file.** |
| `<repo>\data\gov-contracts-scrapper\reports\` (shared reports folder; `reports_dir` in config.yaml or `REPORTS_DIR` in .env) | `us\latest.md`, `us\unmatched\unmatched_recipients.md`, `us\live\dow_<date>.md`, `us\monthly\`, and the same under `canada\` |
| `<repo>\data\gov-contracts-scrapper\` (shared data folder; `data_dir` in config.yaml or `DATA_DIR` in .env) | `raw\` tables, `cache\` raw downloads and progress, `chart-data\` (Alpaca minute bars, daily bars, quotes), `exports\`, `reports\` |
| `analysis\` | Your own scripts that Claude may run (see below) |

### Data on an external drive

Set `DATA_DIR=E:\gov-contracts-data` in `.env` (or `storage.data_dir` in `config.yaml`),
then run `run.bat init-data` once. It writes a marker file there and prints the drive's
serial number, which you can put in `config.yaml` (`storage.volume_serial`).

If the drive is unplugged, or a different drive got its letter, every command stops with a
clear message and writes nothing. Plug it back in and the next run continues. Files are
always written under a temporary name and renamed, so pulling the cable never leaves a
half-written file. Use NTFS: the tool warns about exFAT and FAT32.

To move the data: copy the whole data folder to the new place, change `DATA_DIR`, run
`run.bat status`.

## Matching companies

`reference\contractor_map.csv` columns: `country` (US or CA), `pattern` (a regular
expression, case-insensitive), `ticker`, `exchange`, `company`, `active_from`, `active_to`,
`notes`. U.S. sources use the US rows; Canadian sources try the CA rows first, then the US rows.

- `us\unmatched\unmatched_recipients.md` and `canada\unmatched\unmatched_recipients.md` (in the reports folder) list the biggest recipients no
  pattern matches, with the closest listed company as a **suggestion**. Nothing is ever
  added automatically.
- To approve one: add a line to the CSV, then `run.bat rematch`.
- `rematch` only adds rows. If a pattern was wrong, fix it and filter on the `matches`
  table; rows stored earlier are not deleted.
- Listing and delisting dates were checked against SEC EDGAR on 2026-12-04 (merger closing
  dates, Form 25 delisting filings); those rows say so in the notes column. Rows still marked
  "verify" were not confirmed.
- Rows are tried top to bottom and the first one whose pattern and date window fit wins.
  That is how renamed or merged companies work: e.g. `Raytheon` maps to RTN before
  2020-04-03 and RTX after; `L3 Technologies` to LLL before 2019-06-29 and LHX after.
- Large companies (Lockheed, RTX, Boeing, Northrop, General Dynamics, L3Harris, GE, Microsoft,
  ...) are deliberately **not** in the file, so their awards and prices are not collected. The
  data is about small and mid-size companies, where an award can matter to the stock.
- `run.bat verify` also checks this file (bad dates, windows that end before they start)
  and the daily prices (a ticker whose prices start after 2018 with no `active_from`, and
  one-day moves beyond -60%/+150% that usually mean a missing split adjustment).

## Being polite to the sources

Every site has its own pacing in `config.yaml > fetch.hosts`.

- **war.gov** blocks an address for an hour or more when hit too fast. The tool reads it
  through a browser (Camoufox, then Playwright Firefox, then plain requests), one page at a
  time. With `adaptive: true` it slowly speeds up until war.gov refuses once, then stays 15%
  slower than that for good (`run.bat status` shows what it learned). It never speeds up on
  weekdays 14:30 to 18:45 Eastern, so the live watcher is not put at risk. The first 403
  stops all war.gov traffic for the run and for 90 minutes after. Set `adaptive: false` to
  never probe.
- **SEC** and **Alpaca** publish their limits, so the tool stays under them and does not probe.

## Reports

`run.bat report` writes facts only: what was collected, what is new since the last report,
the largest awards of the last 30 days, failed requests, blocks, gaps (weekends, federal
holidays and the Oct 1 to Nov 12, 2025 shutdown are labelled, anything else is listed as
missing), SEC and price coverage, and disk use. Warnings at the top say when something
needs you: the price cap was reached, the data drive is missing, a pipeline has not
succeeded for days, or no new war.gov list has arrived for more than five days.

## Prices

- Tickers: every U.S.-listed company with a stored war.gov award, or a USAspending award of
  $10M or more, plus IWM, SPY, QQQ, ITA, XAR.
- Order: daily bars, 1-minute bars (newest month first), tick quotes for war.gov events
  (newest first), then for USAspending events (largest first).
- Each event gets its day, the next trading day, and comparison days (5 per ticker per
  year, at least 7 trading days from any event, chosen with a fixed seed).
- Tick trades (every trade print) are kept for the event day and the next trading day
  (`prices.collect_trades`, on; `prices.trades_roles` to add comparison days).
- **Units:** prices are whole numbers in 1/10,000 of a dollar; timestamps are nanoseconds
  UTC. `exports\README.md` in the data folder has the column list and an example query.
- Everything under `chart-data\` stays below `prices.max_disk_gb` (200 GB). When the cap is
  reached, quote downloads pause, bars continue, and the report says so. Only you can raise it.

## Asking Claude about the data (local MCP server)

The `local-data` MCP server (`<repo>\mcp-servers\local-data-mcp`) gives Claude this data
through its `gov_*` tools, next to the generic tools it has for every dataset. Its README has
the Claude Desktop entry and the tool list.

It lets Claude query the data on this PC and queue price downloads. It cannot place
orders, change or delete data, or read `.env`.

- `gov_request_download` only queues. The queue is processed by the next scheduled run, or
  right away with `run.bat prices --jobs-only`.
- **Analysis scripts:** put a `.py` file in `analysis\` here and Claude can run it by name
  (10-minute limit, output capped, no API keys). Claude cannot create or edit scripts.
  Start from `analysis\example_event_summary.py`. Only put scripts there that you have read.
- Every call is logged in `logs\mcp_server.log`.

## Backtesting safely with this data

Start from the view `award_events` (also exported as `us_award_events.csv` / `.parquet`):
one row per U.S. award with the moment it became public, whether that time is exact, and
the first moment the stock could be traded afterwards, in extended hours and in the
regular session. war.gov's list is posted about 5 p.m. Eastern, so it is tradable the same
evening after hours, and in the regular session the next morning.

`exports\README.md` in the data folder has a table of which column to use so a backtest never looks into
the future: the exact UTC posting time for war.gov awards, an estimated public date for
USAspending rows (Defense contracts are published about 90 days after the action date; price
data is collected around that day, not the action date), the filing day for share counts,
and `*_latest` views that do not count revised records twice.

## When something breaks

| Symptom | What to do |
|---|---|
| A source stopped giving data | `run.bat diagnose <source>`: it saves what came back in `debug\` in the data folder and says what looks wrong. Paste the output into a coding session. |
| "BLOCKED by www.war.gov" | Wait. The tool leaves the site alone for 90 minutes. Do not retry by hand; repeated tries make blocks longer. |
| "STOPPED: Data folder ... is not there" | Plug the drive in, or fix `DATA_DIR`. New location: `run.bat init-data`. |
| "the vendor column was not found" (Canada) | The file layout changed. Send the message and `run.bat diagnose canadabuys` output to a coding session. |
| Browser will not start | `setup.bat` again. The tool falls back to plain requests meanwhile and says so in the log. |
| SEC or prices skipped | The contact details or Alpaca keys are missing in `.env`. |
| Drive was unplugged, PC crashed, or results look odd | `run.bat verify` |
| "skipped: it is already running" | Another run of the same kind is still going (often the overnight price task). Wait for it. |
| A company is missing | See `data\gov-contracts-scrapper\reports\us\unmatched\unmatched_recipients.md`, add a pattern, `run.bat rematch`. |

Tests: `.venv\Scripts\python.exe -m pytest` (no network needed).

## Known limits

- USAspending's search returns no publication date; the first-seen time is the only timing
  for that source. Award totals and parent recipient are fetched only for awards with a
  transaction of $1M or more (`usaspending.enrich_min_amount`).
- A Department of War IDIQ amount is a ceiling, not money committed. Use the obligated and
  effective columns.
- TSX/TSXV-only companies have awards but no prices yet.
- Delisted tickers may have no price history; failures are listed in the report.
- Not yet checked against the live services: SEC EDGAR, Alpaca (corporate actions in
  particular), SAM.gov field names, the Exhibit 21 and Yahoo share-count lookups. war.gov,
  USAspending and the Canadian files were checked. Run `run.bat diagnose <source>` first.
- The `active_from` / `active_to` dates in `reference\contractor_map.csv` should be checked
  against each company's history before relying on them.
