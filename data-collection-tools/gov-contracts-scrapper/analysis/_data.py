"""Helper for analysis scripts run through the MCP server (`run_analysis`).

    from _data import connect, args, out_dir
    con = connect()                 # read-only DuckDB over the collected data views
    con.execute("SELECT ...").df()

The connection can only read files inside the data folder and cannot change its settings.
Results that should be kept go to out_dir() (exports\\claude). API keys are not available
to scripts: the server removes them from the environment and .env is not read here.
This is a convenience boundary, not a security sandbox: only run scripts you have read.
"""

import json
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("GOV_CONTRACTS_ROOT") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(ROOT))

from gov_contracts_scrapper import datadir, storage  # noqa: E402
from gov_contracts_scrapper.config import load_config  # noqa: E402


def _config():
    cfg = load_config(root=ROOT)
    for key in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "SAM_API_KEY"):
        cfg.env.pop(key, None)                      # scripts never see keys
    return cfg


def connect():
    cfg = _config()
    status = datadir.check(cfg, create=False)
    if not status.ok:
        sys.exit(status.message)
    return storage.locked_connection(cfg)


def args() -> dict:
    """Arguments passed to run_analysis(script, args={...})."""
    try:
        return json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    except ValueError:
        return {}


def out_dir() -> Path:
    path = _config().exports / "claude"
    path.mkdir(parents=True, exist_ok=True)
    return path
