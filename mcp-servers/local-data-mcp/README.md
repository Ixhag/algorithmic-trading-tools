# local-data-mcp

Local MCP server that gives AI assistants read access to a data folder (`<PATH-TO-REPO>\data` by default).
New folders, tables and reports show up on their own.

A project that keeps its data here can add tools of its own. They appear only when that project is installed.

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
| `query_sql` | One read-only DuckDB query. Every Parquet table is a view, e.g. `my_dataset.raw_prices`; any other table file is `{{relative/path}}`, globs allowed. 60 s, 2,000 rows, about 200 KB. |
| `export_query` | Writes a query result to `data\claude-exports\<name>.parquet` or `.csv`. |

### How tables become SQL views

The server scans the data folder (at most every 20 seconds) and makes one view per Parquet table:

- a folder of Parquet files is one table (one file per run, like `raw\prices\`),
- a folder whose subfolders look like partitions (`key=value`, dates, tickers, or more than 25
  of them) is one table over all of them, like `chart-data\daily\<TICKER>\`,
- a single Parquet file next to table folders is its own table, like `chart-data\corporate_actions.parquet`.

The view's schema is the dataset folder and its name is the rest of the path:
`<data>\my-dataset\chart-data\daily\` is `my_dataset.chart_data_daily`.
CSV and JSON files are not scanned in advance; query them with `{{path}}`:

```sql
SELECT ticker, avg(score) FROM {{my-dataset/reports/metrics_*.csv}} GROUP BY 1
```

## Settings: config.json

| Setting | Default | Meaning |
|---|---|---|
| `data_dir` | `../../data` | The data folder. Relative paths are relative to this folder. `LOCAL_DATA_DIR` in the environment wins. |
| `exclude`, `exclude_dirs` | (empty) | More file-name and folder-name patterns to hide, added to the built-in list below. |
| `limits` | 2,000 rows, 60 s, 200 KB, 25 MB | Rows and time per query, output size per call, largest file `search_files` reads. |

If a tool moves its data to another drive (`DATA_DIR` in its `.env`), point `data_dir` at a
folder that holds all of them, or set `LOCAL_DATA_DIR` in the Claude config.

## Privacy and safety

- **Read-only.** The only writes are exports and download requests. It never places orders and never deletes or changes collected data.
- **Nothing outside the data folder** can be read, by path (`..\`, absolute paths) or by SQL.
- **Private files are hidden from every tool**: `.env` files, keys and certificates, anything named
  like a secret, token, credential, password, cookie or saved session (for example
  `my-dataset\cache\session.json`), and browser profile, `.git`, `.venv` and
  `node_modules` folders. Add your own patterns in `config.json`.
- **SQL passes two layers**: a text check (one read-only statement, no file functions, no
  COPY / ATTACH / INSTALL / SET ...) and a DuckDB connection that may read only the files of the
  tables that query uses and cannot change its own settings.
- Every call is logged in `logs\calls.log`.

## Tests

```
uv run --group dev pytest
```

No network needed. Tests that need an optional project are skipped without it.
