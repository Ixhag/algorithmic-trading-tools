"""local-data: a local MCP server that gives Claude read access to everything in the shared data folder.

    uv run --directory <this folder> python main.py        (stdio; started by Claude Desktop)

The data folder is <repo>\\data (two levels up from this folder) unless LOCAL_DATA_DIR (environment)
or "data_dir" in config.json says otherwise. Every dataset in it is reachable: reports, CSV and
JSON files, and every Parquet table as a SQL view, found automatically, so data from new
collectors shows up without changing this server. The generic tools are in datafs.py.

Some datasets also have their own tools, loaded only when the project that collects them is
found on this computer (the server runs without them):
- gov_* tools (gov_tools.py): awards, companies, prices and the download queue of
  data-collection-tools\\gov-contracts-scrapper, with its ready-made event views.

Read-only, except export_query (writes to <data folder>\\claude-exports) and gov_request_download /
gov_export_slice (queue file and exports folder of the gov project). It never places orders and
never returns .env contents, keys, cookies or saved sign-ins.
Works with version 1 (FastMCP) and version 2 (MCPServer) of the official Python MCP SDK.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import datafs  # noqa: E402

try:                                                    # SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:                                     # SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server

INSTRUCTIONS = (
    "Read-only access to the user's local research data folder (one subfolder per data-collection tool: "
    "retail-scrapper, gov-contracts-scrapper, ...). Start with data_overview, read the READMEs and reports with "
    "read_file, check a table's columns with inspect_table, then aggregate in SQL with query_sql so only results come "
    "back. All paths are relative to the data folder."
)
server = _Server("local-data", instructions=INSTRUCTIONS)


def _settings() -> datafs.Settings:
    # Re-read on every call, so an edited config.json or an unplugged drive is noticed without a restart.
    return datafs.load_settings()


# Generic tools: every dataset in the data folder ---------------------------------------------------------
@server.tool()
def data_overview() -> dict:
    """Start here. Every dataset folder in the data folder (files, size, file types, newest file, READMEs) and every
    Parquet table available as a SQL view (name, files, size, newest file)."""
    return datafs.call(_settings(), "data_overview")


@server.tool()
def list_files(path: str = "", pattern: str | None = None, recursive: bool = False, limit: int = 300) -> dict:
    """Files and folders under a path relative to the data folder ('' = the data folder itself).
    pattern: a file-name filter like '*.md' or 'metrics_*.csv'. recursive: include all subfolders. limit: max 2000."""
    return datafs.call(_settings(), "list_files", path=path, pattern=pattern, recursive=recursive, limit=limit)


@server.tool()
def read_file(path: str, start_line: int = 1, max_lines: int = 400) -> dict:
    """Read a text file (reports .md, .txt, .csv, .json, .yaml, .log, .html ...) by its path relative to the data
    folder, a page of lines at a time (about 200 KB at most). next_start_line says where the next page starts.
    For Parquet or Excel use inspect_table; to analyse a big CSV use query_sql."""
    return datafs.call(_settings(), "read_file", path=path, start_line=start_line, max_lines=max_lines)


@server.tool()
def search_files(text: str, path: str = "", file_pattern: str = "*", regex: bool = False,
                 case_sensitive: bool = False, max_results: int = 100) -> dict:
    """Find text in the text files under a path (reports, CSV, JSON, logs). Returns path, line number and the
    matching line. file_pattern narrows by file name, e.g. '*.md'. regex: treat text as a regular expression."""
    return datafs.call(_settings(), "search_files", text=text, path=path, file_pattern=file_pattern, regex=regex,
                       case_sensitive=case_sensitive, max_results=max_results)


@server.tool()
def inspect_table(path: str, rows: int = 10) -> dict:
    """Columns, types, row count and the first rows of a table: a Parquet / CSV / TSV / JSON / JSON-lines / Excel
    file, a folder of Parquet files, or a glob like 'retail-scrapper/reports/monthly/metrics_*.csv'. Also says how to
    query it with query_sql."""
    return datafs.call(_settings(), "inspect_table", path=path, rows=rows)


@server.tool()
def query_sql(sql: str, max_rows: int = 500) -> dict:
    """Run ONE read-only DuckDB query (SELECT / WITH / DESCRIBE / SUMMARIZE) and get the rows.
    Tables: every Parquet table has a view named <dataset>.<path>, e.g. retail_scrapper.raw_reviews (data_overview
    lists them; the bare name works when it is unique). Any other table file, folder or glob is read by writing its
    path in double braces: SELECT * FROM {{retail-scrapper/reports/signals/signal_panel.csv}} or
    {{gov-contracts-scrapper/exports/*.parquet}}. 60 s limit, at most 2,000 rows and about 200 KB:
    aggregate in SQL so only results come back; use export_query for big extracts."""
    return datafs.call(_settings(), "query_sql", sql=sql, max_rows=max_rows)


@server.tool()
def export_query(sql: str, filename: str, format: str = "parquet") -> dict:
    """Write the full result of a read-only query (same rules as query_sql) to
    <data folder>/claude-exports/<filename>.parquet or .csv, for results too big to return or to keep.
    filename: letters, digits, '-' and '_' only. format: parquet or csv."""
    return datafs.call(_settings(), "export_query", sql=sql, filename=filename, format=format)


# Dataset-specific tools, loaded when the project behind the dataset is on this computer --------------------
def _config() -> dict:
    try:
        return json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _project(env_key: str, setting: str, default: Path) -> Path:
    configured = os.environ.get(env_key) or _config().get(setting)
    if configured and os.sep == "/":
        configured = configured.replace("\\", "/")
    path = Path(configured) if configured else default
    return path if path.is_absolute() else (HERE / path).resolve()


def _register_gov() -> str:
    """Add the gov_* tools if gov-contracts-scrapper is found. Returns a status line for the log."""
    project = _project("GOV_CONTRACTS_PROJECT", "gov_contracts_project",
                       HERE.parent.parent / "data-collection-tools" / "gov-contracts-scrapper")
    if not (project / "gov_contracts_scrapper").is_dir():
        return f"gov_* tools off: gov-contracts-scrapper not found at {project}"
    sys.path.insert(0, str(project))
    try:
        import gov_tools
        from gov_contracts_scrapper.config import load_config
    except Exception as e:                                       # noqa: BLE001 - the generic tools still work
        return f"gov_* tools off: could not load gov-contracts-scrapper ({type(e).__name__}: {e})"

    def _call(tool: str, **kwargs) -> dict:
        # The gov project's settings and its data folder are re-read on every call.
        return gov_tools.call(load_config(root=project), tool, **kwargs)

    @server.tool()
    def gov_describe_data() -> dict:
        """Government-contracts dataset: its tables and ready-made views (award_events, us_usaspending_latest,
        sec_shares_by_date, contracts_linked ...), columns and units (prices int64 in 1/10,000 dollar, timestamps int64
        ns UTC), row counts, date coverage and disk use. Use this before gov_query_sql."""
        return _call("describe_data")

    @server.tool()
    def gov_query_sql(sql: str, max_rows: int = 500) -> dict:
        """ONE read-only DuckDB query over the government-contracts views listed by gov_describe_data (they include
        derived views such as award_events with public and first-tradable times, which query_sql does not have).
        60 s, at most 2,000 rows and about 200 KB."""
        return _call("query_sql", sql=sql, max_rows=max_rows)

    @server.tool()
    def gov_list_awards(ticker: str | None = None, country: str | None = None, source: str | None = None,
                        start: str | None = None, end: str | None = None, min_amount: float | None = None,
                        limit: int = 100) -> dict:
        """Government awards to public companies. country: US or CA. source: dow, usaspending, sam,
        ca_canadabuys_awards, ca_contract_history, ca_proactive_contracts, ca_grants. start/end: award dates."""
        return _call("list_awards", ticker=ticker, country=country, source=source, start=start, end=end,
                     min_amount=min_amount, limit=limit)

    @server.tool()
    def gov_award_detail(award_id: str) -> dict:
        """Every stored field of one government award (record_id from gov_list_awards), its matched ticker and the
        same contract's records in other sources."""
        return _call("award_detail", award_id=award_id)

    @server.tool()
    def gov_company(ticker: str, start: str | None = None, end: str | None = None) -> dict:
        """One company in the government-contracts dataset: listing, share counts, SEC filings (with acceptance
        times), award totals per source and price coverage."""
        return _call("company", ticker=ticker, start=start, end=end)

    @server.tool()
    def gov_price_coverage(ticker: str) -> dict:
        """Which days have minute bars, tick quotes and comparison days for a ticker, and any download failures."""
        return _call("price_coverage", ticker=ticker)

    @server.tool()
    def gov_export_slice(sql: str, filename: str) -> dict:
        """Write the full result of a gov_query_sql-style query to the gov dataset's exports/claude/<filename>.parquet.
        filename: letters, digits, '-' and '_' only."""
        return _call("export_slice", sql=sql, filename=filename)

    @server.tool()
    def gov_request_download(ticker: str, start: str, end: str, kinds: list[str] | None = None,
                             priority: str = "high") -> dict:
        """Queue a price download for the government-contracts dataset (kinds: bars_1min, quotes, daily; at most 31 days
        of quotes; respects the disk cap). Nothing downloads in this call: the scrapper's next `run.bat prices`, the
        scheduled task, or `run.bat prices --jobs-only` processes the queue."""
        return _call("request_download", ticker=ticker, start=start, end=end, kinds=kinds, priority=priority)

    @server.tool()
    def gov_download_status(job_id: str | None = None) -> dict:
        """State of the government-contracts price download queue, or of one job."""
        return _call("download_status", job_id=job_id)

    @server.tool()
    def gov_collection_status() -> dict:
        """Government-contracts collector health: last run of each pipeline, errors, blocks, request pacing and
        backfill progress."""
        return _call("collection_status")

    @server.tool()
    def gov_list_analysis_scripts() -> dict:
        """Python scripts the owner put in the gov-contracts-scrapper analysis folder."""
        return _call("list_analysis_scripts")

    @server.tool()
    def gov_run_analysis(script: str, args: dict | None = None) -> dict:
        """Run an existing script from the gov-contracts-scrapper analysis folder (file name only). 10-minute limit,
        read-only data access, no API keys, output capped at about 200 KB."""
        return _call("run_analysis", script=script, args=args)

    return f"gov_* tools on: {project}"


GOV_STATUS = _register_gov()


def main() -> None:
    print(f"local-data: data folder {datafs.load_settings().root}; {GOV_STATUS}", file=sys.stderr)
    server.run()


if __name__ == "__main__":
    main()
