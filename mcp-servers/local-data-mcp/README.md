# local-data-mcp

Local MCP server that gives Claude read access to **everything in the shared data folder**
(`<PATH-TO-REPO>\data`) for analysis: every dataset the collectors in `data-collection-tools`
write there, today `retail-scrapper` and `gov-contracts-scrapper`, and any new one later.
Nothing in the server is tied to one tool: new folders, tables and reports show up on their own.

Datasets that need more than files and SQL get their own tools: the `gov_*` tools for the
government-contracts data are added automatically when `data-collection-tools\gov-contracts-scrapper`
is on the computer.

## Connect it to Claude Desktop

Add this inside `"mcpServers"` in `claude_desktop_config.json` (it is also in
`..\claude_desktop_config.example.json`):

```json
"local-data": {
  "command": "uv",
  "args": ["run", "--directory", "<PATH-TO-REPO>\\mcp-servers\\local-data-mcp", "python", "main.py"]
}
```

Quit Claude Desktop completely (tray icon > Quit) and start it again. The first start installs
the packages, which takes a minute.

## Tools

| Tool | What it does |
|---|---|
| `data_overview` | Every dataset folder (files, size, file types, newest file, READMEs) and every table available in SQL. Start here. |
| `list_files` | Files and folders under a path, with a name filter, optionally recursive. |
| `read_file` | Reads a report, CSV, JSON, YAML, log or other text file, a page of lines at a time. |
| `search_files` | Finds text (or a regular expression) across the text files under a path. |
| `inspect_table` | Columns, types, row count and first rows of a Parquet, CSV, TSV, JSON, JSON-lines or Excel file, a folder of Parquet files, or a glob. |
| `query_sql` | One read-only DuckDB query. Every Parquet table is a view, e.g. `retail_scrapper.raw_reviews`; any other table file is `{{relative/path}}`, globs allowed. 60 s, 2,000 rows, about 200 KB. |
| `export_query` | Writes a query result to `data\claude-exports\<name>.parquet` or `.csv`. |
| `gov_*` (12 tools) | Government-contracts awards, companies, prices, ready-made event views, the price download queue and analysis scripts. |

### How tables become SQL views

The server scans the data folder (at most every 20 seconds) and makes one view per Parquet table:

- a folder of Parquet files is one table (one file per run, like `raw\reviews\`),
- a folder whose subfolders look like partitions (`key=value`, dates, tickers, or more than 25
  of them) is one table over all of them, like `chart-data\daily\<TICKER>\`,
- a single Parquet file next to table folders is its own table, like `chart-data\corporate_actions.parquet`.

The view's schema is the dataset folder and its name is the rest of the path:
`<data>\retail-scrapper\chart-data\daily\` is `retail_scrapper.chart_data_daily`.
CSV and JSON files are not scanned in advance; query them with `{{path}}`:

```sql
SELECT ticker, avg(score) FROM {{retail-scrapper/reports/monthly/metrics_*.csv}} GROUP BY 1
```

## Settings: config.json

| Setting | Default | Meaning |
|---|---|---|
| `data_dir` | `../../data` | The data folder. Relative paths are relative to this folder. `LOCAL_DATA_DIR` in the environment wins. |
| `gov_contracts_project` | `../../data-collection-tools/gov-contracts-scrapper` | Where the gov project is. `GOV_CONTRACTS_PROJECT` wins. If it is missing, the `gov_*` tools are left out. |
| `exclude`, `exclude_dirs` | (empty) | More file-name and folder-name patterns to hide, added to the built-in list below. |
| `limits` | 2,000 rows, 60 s, 200 KB, 25 MB | Rows and time per query, output size per call, largest file `search_files` reads. |

If a tool moves its data to another drive (`DATA_DIR` in its `.env`), point `data_dir` at a
folder that holds all of them, or set `LOCAL_DATA_DIR` in the Claude config.

## Privacy and safety

- **Read-only.** The only writes are `export_query` (into `data\claude-exports`) and the
  `gov_*` download queue and exports. It never places orders and never deletes or changes collected data.
- **Nothing outside the data folder** can be read, by path (`..\`, absolute paths) or by SQL.
- **Private files are hidden from every tool**: `.env` files, keys and certificates, anything named
  like a secret, token, credential, password, cookie or saved session (for example
  `retail-scrapper\cache\amazon_session.json`), and browser profile, `.git`, `.venv` and
  `node_modules` folders. Add your own patterns in `config.json`.
- **SQL passes two layers**: a text check (one read-only statement, no file functions, no
  COPY / ATTACH / INSTALL / SET ...) and a DuckDB connection that may read only the files of the
  tables that query uses and cannot change its own settings.
- Every call is logged in `logs\calls.log` here (the `gov_*` tools log in the gov project's
  `logs\mcp_server.log`).

## Tests

```
uv run --group dev pytest
```

No network needed. The `gov_*` tests use the gov project's own test helpers and are skipped
when that project is not on the computer.
