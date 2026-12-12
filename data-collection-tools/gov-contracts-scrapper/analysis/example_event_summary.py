"""Counts of stored Department of War awards per ticker: number of awards, total effective amount,
first and last list date. Optional args: {"min_awards": 3, "top": 30}. Facts only, no analysis."""

from _data import args, connect

a = args()
con = connect()
tables = {r[0] for r in con.execute("SELECT view_name FROM duckdb_views()").fetchall()}
if not {"us_dow_awards", "matches"} <= tables:
    print("No Department of War awards are stored yet.")
else:
    df = con.execute("""
        SELECT m.ticker, count(*) AS awards, round(sum(a.effective_amount) / 1e6, 1) AS total_effective_musd,
               count(*) FILTER (a.is_idiq) AS idiq_ceilings, count(*) FILTER (a.is_modification) AS modifications,
               min(a.list_date) AS first_list, max(a.list_date) AS last_list
        FROM us_dow_awards a JOIN matches m ON m.record_id = a.source_record_id AND m.source = 'dow'
        WHERE NOT coalesce(a.is_correction, false)
        GROUP BY 1 HAVING count(*) >= ? ORDER BY 3 DESC NULLS LAST LIMIT ?""",
                     [int(a.get("min_awards", 1)), int(a.get("top", 30))]).df()
    print(df.to_string(index=False))
