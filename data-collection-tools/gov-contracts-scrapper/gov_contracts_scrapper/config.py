"""Loads config.yaml and .env, and defines the folder layout.

Code, config.yaml, reference CSVs and logs stay in the project folder.
Everything that is collected (raw, cache, chart-data, exports) lives under the
data folder, which may be on an external drive (see datadir.py). Reports go to the reports
folder. Both can be set in .env (DATA_DIR, REPORTS_DIR) or in config.yaml
(storage.data_dir, storage.reports_dir); .env wins.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

# Names of the secrets read from .env. Their values are never logged or returned.
SECRET_KEYS = ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "SAM_API_KEY")


def load_env(path: Path) -> dict[str, str]:
    """Read KEY=value lines from .env. Real environment variables win over the file."""
    values: dict[str, str] = {}
    # Analysis scripts started by the MCP server must not see the keys in .env.
    if path.exists() and not os.environ.get("GOV_CONTRACTS_NO_ENV_FILE"):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip().strip('"').strip("'")
    for key in ("SEC_CONTACT_NAME", "SEC_CONTACT_EMAIL", "DATA_DIR", "REPORTS_DIR", *SECRET_KEYS):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


@dataclass
class Config:
    root: Path
    data_dir: Path
    settings: dict
    env: dict = field(default_factory=dict, repr=False)   # repr=False: keys never printed
    reports_dir: Path | None = None                       # None = "reports" inside the project

    # Settings ----------------------------------------------------------------
    def get(self, dotted: str, default=None):
        """A setting from config.yaml by dotted path, e.g. cfg.get("dow.delay_seconds", 1.2)."""
        node = self.settings
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return default if node is None else node

    def secret(self, name: str) -> str:
        return self.env.get(name, "")

    @property
    def sec_user_agent(self) -> str:
        """SEC asks for "Name email" on every request."""
        name = self.env.get("SEC_CONTACT_NAME", "").strip()
        email = self.env.get("SEC_CONTACT_EMAIL", "").strip()
        if name in ("", "Your Name") or email in ("", "you@yourdomain.com"):
            return ""
        return f"{name} {email}"

    # Folders under data_dir (may be an external drive) -----------------------
    @property
    def raw(self) -> Path:          # Parquet tables, one folder per table, one file per run
        return self.data_dir / "raw"

    @property
    def cache(self) -> Path:        # cursors, queues, downloaded lists
        return self.data_dir / "cache"

    @property
    def raw_cache(self) -> Path:    # compressed raw pages/files per source, for `rematch`
        return self.cache / "raw"

    @property
    def debug(self) -> Path:        # pages saved by `diagnose`
        return self.data_dir / "debug"

    @property
    def prices(self) -> Path:       # Alpaca bars and quotes (counted against prices.max_disk_gb)
        return self.data_dir / "chart-data"

    @property
    def exports(self) -> Path:
        return self.data_dir / "exports"

    # Folders that stay in the project ----------------------------------------
    @property
    def reference(self) -> Path:
        return self.root / "reference"

    @property
    def reports(self) -> Path:
        return self.reports_dir or self.root / "reports"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def shared_data_dir(self) -> Path:
        """<repo>\\data\\gov-contracts-scrapper: the shared data folder, two levels up from this project."""
        return self.root.parent.parent / "data" / self.root.name

    @property
    def data_dir_is_default(self) -> bool:
        """True when the data folder is inside the project or is the shared data folder on the
        same computer (both are created automatically; an external drive needs init-data)."""
        here = self.data_dir.resolve()
        if here == self.shared_data_dir.resolve():
            return True
        try:
            here.relative_to(self.root.resolve())
            return True
        except ValueError:
            return False


def load_config(path: Path | None = None, root: Path | None = None) -> Config:
    root = Path(root) if root else ROOT
    path = Path(path) if path else root / "config.yaml"
    settings = {}
    if path.exists():
        settings = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    env = load_env(root / ".env")
    storage = settings.get("storage") or {}

    def folder(env_key: str, setting: str, default: str) -> Path:
        """A folder from .env (wins), else config.yaml, else the default inside the project."""
        p = Path(str(env.get(env_key) or storage.get(setting) or default)).expanduser()
        return p if p.is_absolute() else Path(os.path.normpath(root / p))   # no "..\.." in messages

    return Config(root=root, data_dir=folder("DATA_DIR", "data_dir", "data"), settings=settings,
                  env=env, reports_dir=folder("REPORTS_DIR", "reports_dir", "reports"))
