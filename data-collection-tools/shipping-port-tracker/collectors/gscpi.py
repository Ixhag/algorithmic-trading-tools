"""
NY Fed Global Supply Chain Pressure Index (free, monthly, history from 1997).
Usage: python collectors/gscpi.py
"""
import sys, os, io
import pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
from helpers import get, path, log

URL = "https://www.newyorkfed.org/medialibrary/research/interactives/gscpi/downloads/gscpi_data.xlsx"


def main():
    log("NY Fed GSCPI")
    raw = get(URL).content
    open(path("gscpi_raw.xlsx"), "wb").write(raw)
    xl = pd.ExcelFile(io.BytesIO(raw))
    # The workbook layout changes occasionally: find the sheet/columns holding a date + GSCPI value.
    for sh in xl.sheet_names:
        df = xl.parse(sh, header=None)
        for hdr in range(min(10, len(df))):
            cols = [str(c).strip().lower() for c in df.iloc[hdr]]
            if any("gscpi" in c for c in cols) and any("date" in c for c in cols):
                d = xl.parse(sh, header=hdr)
                dc = [c for c in d.columns if "date" in str(c).lower()][0]
                vc = [c for c in d.columns if "gscpi" in str(c).lower()][0]
                out = d[[dc, vc]].dropna(); out.columns = ["date", "gscpi"]
                out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
                out.to_csv(path("gscpi.csv"), index=False)
                log(f"  saved {path('gscpi.csv')} ({len(out)} months, latest {out.date.iloc[-1]} = {out.gscpi.iloc[-1]:.2f})")
                return
    log("  could not find the GSCPI columns; raw workbook saved as raw/gscpi_raw.xlsx")


if __name__ == "__main__":
    main()
