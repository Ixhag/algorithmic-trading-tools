# Algorithmic Trading Tools

A toolkit for market research, analysis and trading. Each tool lives in its own folder.

| Folder | What it is |
|---|---|
| [`mcp-servers/`](mcp-servers/) | Local MCP servers that give AI assistants market data, SEC filings, options analysis, brokerage access, web research and your collected data |
| [`data-collection-tools/`](data-collection-tools/) | Collectors that build research datasets (retail reviews and ratings, government contracts, shipping and ports, public X posts, Solana tokens) |
| [`data/`](data/) | Everything the collectors gather, one folder per tool: raw data, chart (price) data and reports. Your AI assistant reads it through the `local-data` MCP server |

<details open>
<summary><h2>MCP server stack</h2></summary>

| Server | Folder | Source | What the AI uses it for |
|---|---|---|---|
| **sec-edgar-mcp** | `mcp-servers/sec-edgar-mcp` | [stefanoamorelli/sec-edgar-mcp](https://github.com/stefanoamorelli/sec-edgar-mcp) (linked) | Company financials, 10-K/10-Q/8-K filings, insider trades |
| **tradingview-mcp-analytics** | `mcp-servers/tradingview-mcp` | [atilaahmettaner/tradingview-mcp](https://github.com/atilaahmettaner/tradingview-mcp) (linked) | Prices, technicals, screeners, backtests, options chains, market news |
| **mcp-optionsflow** | `mcp-servers/mcp-optionsflow` | [twolven/mcp-optionsflow](https://github.com/twolven/mcp-optionsflow) (linked) | Options strategy analysis (credit spreads, cash-secured puts, covered calls) |
| **ibkr-canada-execution** | `mcp-servers/ibkr-mcp-server` | [arjundivecha/ibkr-mcp-server](https://github.com/arjundivecha/ibkr-mcp-server) (linked) | Interactive Brokers account, portfolio, margin, short availability |
| **unified-research-engine** | `mcp-servers/unified-research-mcp` | This repo | Web research: SearXNG meta-search plus a headless-browser page reader. No Docker, no API keys |
| **local-data** | `mcp-servers/local-data-mcp` | This repo | Read-only access to everything in `data/`: overview, reports, text search, table previews and SQL over every dataset, plus the government-contracts tools (`gov_*`) when that collector is installed. See its [README](mcp-servers/local-data-mcp/README.md) |
| **alpaca-mcp-server** | `mcp-servers/alpaca-mcp-server` | [alpacahq/alpaca-mcp-server](https://github.com/alpacahq/alpaca-mcp-server) (linked) | Stock and crypto bars, quotes, trades, news and corporate actions. The example config is data-only, without trading tools |
| **playwright-firefox** / **playwright-firefox-headless** | `mcp-servers/playwright-mcp` | [microsoft/playwright-mcp](https://github.com/microsoft/playwright-mcp) (linked) | Browser automation in Firefox, visible or headless. Needs [Node.js](https://nodejs.org/) |

"Linked" folders are [git submodules](https://git-scm.com/book/en/v2/Git-Tools-Submodules): they point to the original project at a pinned version instead of copying it. All configuration lives in the MCP config, so none of their code is modified.

### Installation

Requires [git](https://git-scm.com/), [uv](https://docs.astral.sh/uv/) and the Claude desktop app.

1. Clone the repo into any folder you like. `--recurse-submodules` also downloads the linked servers:
   ```
   git clone --recurse-submodules https://github.com/Ixhag/algorithmic-trading-tools.git
   ```
2. Open [`mcp-servers/claude_desktop_config.example.json`](mcp-servers/claude_desktop_config.example.json) and replace every `<PATH-TO-REPO>` with the full path of the folder you cloned into. On macOS or Linux, also change the `\\` separators to `/`.
3. Fill in your own values:
   - `MARKETAUX_API_TOKEN` (optional): a token from [marketaux.com](https://www.marketaux.com/), for TradingView market news
   - `SEC_EDGAR_USER_AGENT`: your name and email, which the SEC requires for API access
   - The IBKR settings, explained at the top of the file
   - `ALPACA_API_KEY` / `ALPACA_SECRET_KEY`: paper-account keys from [alpaca.markets](https://alpaca.markets/)
   - For Playwright, a folder for each browser profile (`<PATH-FOR-A-BROWSER-PROFILE>`), outside the repo
4. Merge the `mcpServers` section into Claude's config file, keeping any settings already in it:
   - Windows: `%APPDATA%\Claude\claude_desktop_config.json`
   - macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
5. Fully quit and reopen Claude. On first start, each server installs its own packages, which takes a few minutes.

For IBKR, Trader Workstation (TWS) or IB Gateway must be running with the API turned on.

</details>

<details open>
<summary><h2>Data collection tools</h2></summary>

Collectors that build research datasets from free, public sources. Each runs on your own computer, needs no paid service, and keeps what it collects in the shared [`data`](data/) folder, one folder per tool (`data/<tool name>/`, see Data below). Your AI assistant reads and queries all of it through the `local-data` MCP server.

| Tool | What it collects |
|---|---|
| `retail-scraper` | Product ratings, reviews, prices, stock and bestseller ranks of listed companies at Amazon, Walmart, Target, Best Buy and other stores, plus monthly signal reports |
| `gov-contracts-scraper` | U.S. and Canadian government contracts and grants awarded to listed companies, with SEC filings and minute-level price data around each award |
| `shipping-port-tracker` | Port calls, cargo volumes, ship congestion, freight rates, rail and river data, plus backtests against shipping stocks |
| `x-tracker` | Public X posts, engagement, accounts and mentions of any topic, with prices around them |
| `solana-tracker` | Solana token launches, prices, holders and public mentions over time, plus backtests |

### Keys and personal details

Each tool reads its keys (all free) and your SEC contact details from a `.env` file in its own folder. `.env` files, collected data, logs, Python environments and browser profiles are excluded by `.gitignore`.

</details>

<details open>
<summary><h2>Data</h2></summary>

Every tool in `data-collection-tools` keeps what it collects in `data/`: one folder per tool, each with the same kinds of subfolders.

```
data\
  retail-scraper\               retail review/rating collector
    raw\                        collected snapshots (Parquet): products, ratings, reviews, stock
    cache\                      company lists, screening results, product lists, progress
    debug\                      pages that failed, for troubleshooting
    chart-data\                 stock prices: daily\, bars_1min\, corporate_actions.parquet
    reports\
      latest.md                 newest report (monthly or on-demand)
      monthly\                  retail_report_<YYYY-MM>.md + metrics_<YYYY-MM>.csv
      on-demand\                retail_report_<date>.md + metrics_<date>.csv   (run.bat report)
      signals\                  signal_panel.csv                               (run.bat signals)
      edge\                     edge_<date>.md + edge_quarters.csv             (run.bat edge)

  gov-contracts-scraper\        U.S. and Canadian government contracts and grants
    raw\                        collected tables: awards, companies, SEC filings and financials
    cache\                      raw downloads and progress
    chart-data\                 Alpaca minute bars, daily bars and every-quote days
    exports\                    CSV + Parquet exports for analysis (run.bat export)
    reports\
      us\
        latest.md               U.S. report, rewritten every scheduled run
        monthly\                <YYYY-MM>.md, one per month
        live\                   dow_<date>.md: the same-day Department of War list (live mode)
        unmatched\              unmatched_recipients.md
      canada\
        latest.md               Canadian report
        monthly\                <YYYY-MM>.md
        unmatched\              unmatched_recipients.md

  shipping-port-tracker\        port, shipping and freight signals (all CSV)
    raw\                        collected series, one file per source; snapshots\, expanded\
    chart-data\                 stock prices: prices_daily.csv, prices_expanded.csv
    cache\                      AISdb database and its input
    reports\
      backtests\               idea1_*, idea2_*, panel_*, sector_* results (.txt and .csv)

  x-tracker\                    public X posts, engagement and mentions
    raw\                        collected tables (Parquet), one folder per table
    reports\                    result tables (Parquet), one folder per table
    tracker.duckdb              working database

  solana-tracker\               Solana token launches, prices and holders
    raw\                        collected tables (Parquet), one folder per table
    reports\                    analysis and backtest results
```

</details>

## License

[MIT](LICENSE)
