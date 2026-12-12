"""Average bid/ask spread per minute for one ticker and day, from the tick quotes.
Args: {"ticker": "KTOS", "day": "2026-09-10"}. Prices are stored in 1/10,000 dollar; the output is in cents."""

import sys

from _data import args, connect, out_dir

a = args()
ticker, day = str(a.get("ticker", "")).upper(), str(a.get("day", ""))
if not ticker or len(day) != 10:
    sys.exit('Pass args like {"ticker": "KTOS", "day": "2026-09-10"}.')
con = connect()
if "price_quotes" not in {r[0] for r in con.execute("SELECT view_name FROM duckdb_views()").fetchall()}:
    sys.exit("No tick quotes are stored yet.")
df = con.execute("""
    SELECT strftime(date_trunc('minute', make_timestamptz(t // 1000) AT TIME ZONE 'America/New_York'), '%H:%M') AS minute_et,
           round(avg(ap - bp) / 100.0, 3) AS avg_spread_cents, round(median(ap - bp) / 100.0, 3) AS median_spread_cents,
           count(*) AS quote_updates
    FROM price_quotes
    WHERE ticker = ? AND ap > 0 AND bp > 0 AND ap >= bp
      AND t >= epoch_ns(CAST(? || ' 04:00:00' AS TIMESTAMP) AT TIME ZONE 'America/New_York')
      AND t <  epoch_ns(CAST(? || ' 20:00:00' AS TIMESTAMP) AT TIME ZONE 'America/New_York')
    GROUP BY 1 ORDER BY 1""", [ticker, day, day]).df()
if df.empty:
    sys.exit(f"No quotes stored for {ticker} on {day}. See price_coverage.")
path = out_dir() / f"spread_{ticker}_{day}.csv"
df.to_csv(path, index=False)
print(f"{len(df)} minutes written to {path}")
print(df.iloc[:: max(1, len(df) // 40)].to_string(index=False))
