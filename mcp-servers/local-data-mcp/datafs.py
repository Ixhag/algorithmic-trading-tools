"""Read-only access to everything in the shared data folder, as plain functions (main.py wires them up).

The data folder is <repo>\\data by default (two levels up from this folder): one subfolder per
data-collection tool (retail-scrapper, gov-contracts-scrapper, ...), each with raw tables,
caches, chart data and reports. New tools that write there are picked up automatically:
nothing in this file knows about any one tool.

What it gives Claude:
- an overview of every dataset folder (files, sizes, types, newest data, READMEs),
- file listing, text reading and text search (reports, CSVs, JSON, logs ...),
- a schema and preview of any table file (Parquet, CSV, TSV, JSON, JSON lines, Excel),
- read-only DuckDB SQL over every Parquet table (found automatically) and over any other
  table file by writing its path as {{relative/path}} (globs allowed),
- exports of query results to <data folder>\\claude-exports.

Rules that hold for every tool:
- Read-only, except export_query, which only writes inside <data folder>\\claude-exports.
- Nothing outside the data folder can be reached, by path or by SQL.
- Files that can hold secrets or sign-ins (.env, keys, tokens, cookies, browser profiles,
  saved sessions ...) are hidden from every tool; the list is in config.json ("exclude").
- Results are small: rows, bytes and time are capped and a note says when something was cut.
- Every call is logged in logs\\calls.log next to this file.

SQL passes two layers: `check_sql` (one SELECT / WITH / DESCRIBE / SUMMARIZE statement, no file
functions, no COPY / ATTACH / INSTALL ...) and a DuckDB connection that can only read inside
the data folder and cannot change its own settings.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent

DEFAULT_EXCLUDE = [
    ".env", ".env.*", "*.key", "*.pem", "*.pfx", "*.p12", "*.kdbx", "*secret*", "*token*", "*credential*",
    "*password*", "*passwd*", "*session*.json", "*cookie*", "id_rsa*", "*.sqlite-journal",
]
DEFAULT_EXCLUDE_DIRS = [".git", ".venv", "venv", "__pycache__", "node_modules", "profiles", "browser-profile",
                        "browser_profile", "user-data-dir", ".ssh"]

TABLE_EXT = {".parquet": "parquet", ".csv": "csv", ".tsv": "csv", ".json": "json", ".jsonl": "json",
             ".ndjson": "json", ".xlsx": "excel", ".xls": "excel"}
TEXT_EXT = {".md", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".yaml", ".yml", ".log", ".html",
            ".htm", ".xml", ".ini", ".cfg", ".toml", ".sql", ".py", ".rst", ""}
EXPORT_FOLDER = "claude-exports"


class Refused(Exception):
    """The request is not allowed or not valid. The message is shown to the caller."""


# Settings ------------------------------------------------------------------------------------------
@dataclass
class Settings:
    root: Path
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    exclude_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_DIRS))
    max_rows: int = 2000
    query_timeout_seconds: float = 60
    max_output_kb: float = 200
    max_search_file_mb: float = 25
    log_dir: Path = HERE / "logs"

    @property
    def max_bytes(self) -> int:
        return int(self.max_output_kb * 1024)


def load_settings(config_path: Path | None = None) -> Settings:
    """config.json next to this file; LOCAL_DATA_DIR in the environment wins for the folder."""
    path = config_path or HERE / "config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    folder = os.environ.get("LOCAL_DATA_DIR") or cfg.get("data_dir") or str(Path("..") / ".." / "data")
    if os.sep == "/":
        folder = folder.replace("\\", "/")                    # a Windows-style path in config.json, on macOS / Linux
    root = Path(folder).expanduser()
    root = root if root.is_absolute() else (path.parent / root)
    s = Settings(root=Path(os.path.normpath(root)))
    s.exclude = list(DEFAULT_EXCLUDE) + [str(x) for x in cfg.get("exclude", []) if str(x) not in DEFAULT_EXCLUDE]
    s.exclude_dirs = list(DEFAULT_EXCLUDE_DIRS) + [str(x) for x in cfg.get("exclude_dirs", [])
                                                   if str(x) not in DEFAULT_EXCLUDE_DIRS]
    limits = cfg.get("limits", {})
    for key in ("max_rows", "query_timeout_seconds", "max_output_kb", "max_search_file_mb"):
        if key in limits:
            setattr(s, key, type(getattr(s, key))(limits[key]))
    return s


# Paths ---------------------------------------------------------------------------------------------
def is_excluded(s: Settings, rel: str, is_dir: bool = False) -> bool:
    """True for files and folders that may hold secrets or sign-ins (checked on every path segment)."""
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    dirs = parts if is_dir else parts[:-1]
    for d in dirs:
        if any(fnmatch.fnmatch(d.lower(), x.lower()) for x in s.exclude_dirs):
            return True
    if not is_dir and parts:
        name = parts[-1].lower()
        if any(fnmatch.fnmatch(name, x.lower()) for x in s.exclude):
            return True
    return False


def rel_of(s: Settings, p: Path) -> str:
    return p.relative_to(s.root).as_posix() if p != s.root else ""


def resolve(s: Settings, path: str | None, must_exist: bool = True) -> Path:
    """A path inside the data folder, given relative to it (or absolute inside it). Refuses anything else."""
    raw = str(path or "").strip().strip('"').replace("\\", "/")
    root = s.root.resolve()
    p = Path(raw)
    target = (p if p.is_absolute() else root / raw.lstrip("/")).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise Refused(f"{path!r} is outside the data folder ({s.root}). Paths are relative to it, e.g. "
                      f"'retail-scrapper/reports/latest.md'.")
    if target != root and is_excluded(s, rel_of(s, target), is_dir=target.is_dir()):
        raise Refused(f"{path!r} is hidden: it may hold keys, sign-ins or other private settings.")
    if must_exist and not target.exists():
        raise Refused(f"{path!r} does not exist in the data folder. See list_files or data_overview.")
    return target


def walk(s: Settings, top: Path, recursive: bool = True):
    """(path, DirEntry) for every visible file under top, skipping hidden folders and files."""
    stack = [top]
    while stack:
        d = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError:
            continue
        for e in entries:
            p = Path(e.path)
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_excluded(s, rel_of(s, p), is_dir=is_dir):
                continue
            if is_dir:
                if recursive:
                    stack.append(p)
            elif e.is_file(follow_symlinks=False):
                yield p, e


def _fmt_time(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _json_safe(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if v != v else v
    return str(v)


# SQL views over the Parquet tables ---------------------------------------------------------------------
def _sql_name(text: str) -> str:
    out = re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_")
    return ("t_" + out) if (not out or out[0].isdigit()) else out


_PARTITION_RE = re.compile(r"^(.+=.*|\d{4}(-\d{2}){0,2}|\d{6,8}|[A-Z][A-Z0-9.\-]{0,9})$")


@dataclass
class View:
    schema: str
    name: str
    folder: str           # relative folder the files are in
    pattern: str          # relative glob of the files
    files: int
    bytes: int
    newest: float
    hive: bool = False
    explicit: list[str] | None = None   # exact files, when a glob would also catch a hidden file

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


class _Node:
    def __init__(self, path: Path):
        self.path, self.direct, self.children, self.hidden = path, [], {}, False

    def parquet_files(self):
        yield from self.direct
        for c in self.children.values():
            yield from c.parquet_files()

    @property
    def has_parquet(self) -> bool:
        return bool(self.direct) or any(c.has_parquet for c in self.children.values())


_plan_cache: dict = {}
_plan_lock = threading.Lock()


def plan_views(s: Settings, max_age: float = 20.0) -> list[View]:
    """One view per Parquet table found anywhere in the data folder (rescanned at most every 20 s).

    A folder of Parquet files is one table (one file per run, like raw/<table>/). A folder whose
    subfolders look like partitions (key=value, dates, tickers, or more than 25 of them) is one
    table over all of them. Single Parquet files next to table folders are tables of their own.
    The schema is the dataset folder (retail_scrapper, gov_contracts_scrapper ...)."""
    key = str(s.root)
    with _plan_lock:
        hit = _plan_cache.get(key)
        if hit and time.time() - hit[0] < max_age:
            return hit[1]
    nodes: dict[Path, _Node] = {s.root: _Node(s.root)}
    hidden: set[Path] = set()          # hidden files and folders: a view over a folder holding one lists its files
    for d, dirs, files in os.walk(s.root):
        dpath = Path(d)
        keep = []
        for name in dirs:
            p = dpath / name
            if is_excluded(s, rel_of(s, p), is_dir=True):
                hidden.add(p)
                continue
            keep.append(name)
            nodes[p] = _Node(p)
            nodes[dpath].children[name] = nodes[p]
        dirs[:] = keep
        for f in files:
            p = dpath / f
            if is_excluded(s, rel_of(s, p)):
                hidden.add(p)
            elif f.lower().endswith(".parquet"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                nodes[dpath].direct.append((p, st.st_size, st.st_mtime))
    views: list[View] = []
    used: set[str] = set()

    def add(parts: list[str], folder: Path, files: list, pattern: str, hive: bool = False):
        schema = _sql_name(parts[0]) if len(parts) > 1 else "main"
        name = _sql_name("_".join(parts[1:]) if len(parts) > 1 else parts[0]) if parts else "data"
        base, n = name, 2
        while f"{schema}.{name}" in used:
            name, n = f"{base}_{n}", n + 1
        used.add(f"{schema}.{name}")
        under = [p for p in hidden if folder in p.parents]
        explicit = sorted(rel_of(s, p) for p, _, _ in files) if under else None
        views.append(View(schema, name, rel_of(s, folder), pattern, len(files), sum(b for _, b, _ in files),
                          max(m for _, _, m in files), hive, explicit))

    def emit(node: _Node, parts: list[str]):
        kids = [c for c in node.children.values() if c.has_parquet]
        rel = rel_of(s, node.path)
        if not kids:
            if node.direct:
                add(parts or ["data"], node.path, node.direct, (rel + "/" if rel else "") + "*.parquet")
            return
        names = [c.path.name for c in kids]
        if all(_PARTITION_RE.match(n) for n in names) or len(kids) > 25:
            add(parts or ["data"], node.path, list(node.parquet_files()), (rel + "/" if rel else "") + "**/*.parquet",
                hive=any("=" in n for n in names))
            return
        for p, b, m in node.direct:
            add(parts + [p.stem], p.parent, [(p, b, m)], rel_of(s, p))
        for c in kids:
            emit(c, parts + [c.path.name])

    if s.root.is_dir():
        emit(nodes[s.root], [])
    with _plan_lock:
        _plan_cache[key] = (time.time(), views)
    return views


def _quote(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _reader(kind: str, files: list[Path] | None = None, glob: Path | None = None, hive: bool = False) -> str:
    src = _quote(glob) if glob is not None else "[" + ", ".join(_quote(p) for p in files) + "]"
    if kind == "parquet":
        return f"read_parquet({src}, union_by_name = true{', hive_partitioning = true' if hive else ''})"
    if kind == "csv":
        return f"read_csv({src}, union_by_name = true, sample_size = 20480)"
    if kind == "json":
        return f"read_json_auto({src}, union_by_name = true)"
    raise Refused("Excel files can't be queried with SQL; use inspect_table, or save the sheet as CSV.")


def _view_sql(s: Settings, v: View) -> str:
    if v.explicit:
        return _reader("parquet", files=[s.root / f for f in v.explicit], hive=v.hive)
    return _reader("parquet", glob=s.root.resolve() / v.pattern, hive=v.hive)


# SQL guard ---------------------------------------------------------------------------------------------
ALLOWED_START = ("select", "with", "describe", "summarize", "from")
FORBIDDEN = ("copy", "attach", "detach", "install", "load", "pragma", "set", "reset", "create", "insert", "update",
             "delete", "drop", "alter", "export", "import", "call", "vacuum", "checkpoint", "truncate", "merge", "use",
             "read_csv", "read_csv_auto", "read_parquet", "parquet_scan", "read_json", "read_json_auto", "read_ndjson",
             "read_ndjson_auto", "read_json_objects", "read_text", "read_blob", "glob", "sniff_csv", "getenv",
             "read_xlsx", "iceberg_scan", "delta_scan", "sqlite_scan", "postgres_scan", "mysql_scan", "duckdb_secrets",
             "which_secret", "parquet_metadata", "parquet_schema", "parquet_file_metadata", "parquet_kv_metadata",
             "current_setting", "duckdb_settings")
FORBIDDEN_FUNCS = ("query", "query_table")              # only as functions: "query" is a common column name
_FORBIDDEN_RE = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(FORBIDDEN) + r")(?![A-Za-z0-9_])"
                           r"|(?<![A-Za-z0-9_])(" + "|".join(FORBIDDEN_FUNCS) + r")\s*\(", re.IGNORECASE)
_REF_RE = re.compile(r"\{\{\s*(.+?)\s*\}\}")


def check_sql(sql: str) -> str:
    """The statement, cleaned, if it is a single read-only query. Raises Refused otherwise."""
    if not isinstance(sql, str) or not sql.strip():
        raise Refused("Empty SQL.")
    text = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    text = re.sub(r"--[^\n]*", " ", text).strip().rstrip(";").strip()
    bare = re.sub(r"'(?:[^']|'')*'", "'§'", text)              # string contents cannot trigger the checks
    bare = re.sub(r'"(?:[^"]|"")*"', '"§"', bare)
    if ";" in bare:
        raise Refused("Only one statement per call.")
    first = re.match(r"[A-Za-z]+", bare)
    if not first or first.group(0).lower() not in ALLOWED_START:
        raise Refused("Only SELECT, WITH, DESCRIBE and SUMMARIZE statements are allowed.")
    hit = _FORBIDDEN_RE.search(bare)
    if hit:
        raise Refused(f"'{hit.group(1) or hit.group(2)}' is not allowed here: this connection is read-only. To read a file, write "
                      f"its path as {{{{folder/file.csv}}}} (see the query_sql description).")
    for ident in re.findall(r'"((?:[^"]|"")*)"', text):     # "C:/x.csv" would be read as a file
        if re.search(r"[/\\:]|\.[A-Za-z0-9]{2,7}$", ident):
            raise Refused(f'"{ident}" looks like a file path; write files as {{{{relative/path}}}}.')
    if re.search(r"(?:from|join|describe|summarize)\s*'§'", bare, re.IGNORECASE):
        raise Refused("Reading a file by a quoted path is not allowed; write it as {{relative/path}} instead.")
    return text


def _expand_ref(s: Settings, ref: str) -> tuple[str, list[Path], bool]:
    """(kind, files, hive) for a {{path}} reference: one file, a folder of tables, or a glob."""
    ref = ref.strip().strip("'\"")
    if any(ch in ref for ch in "*?["):
        base = s.root.resolve()
        pattern = ref.replace("\\", "/").lstrip("/")
        if ".." in pattern.split("/"):
            raise Refused(f"{{{{{ref}}}}}: '..' is not allowed in a pattern.")
        matches = [p for p in base.glob(pattern) if p.is_file()]
    else:
        target = resolve(s, ref)
        if target.is_dir():
            matches = [p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in TABLE_EXT]
            kinds_here = {TABLE_EXT[p.suffix.lower()] for p in matches}
            if "parquet" in kinds_here:
                matches = [p for p in matches if p.suffix.lower() == ".parquet"]
        else:
            matches = [target]
    hidden = [p for p in matches if is_excluded(s, rel_of(s, p.resolve()))]
    if hidden:
        raise Refused(f"{{{{{ref}}}}} matches hidden files (keys, sessions or sign-ins); narrow the pattern.")
    if not matches:
        raise Refused(f"{{{{{ref}}}}} matches no files. Paths are relative to the data folder.")
    if len(matches) > 20000:
        raise Refused(f"{{{{{ref}}}}} matches {len(matches):,} files; narrow it (most tables already have a view).")
    kinds = {TABLE_EXT.get(p.suffix.lower()) for p in matches}
    if None in kinds:
        bad = next(p for p in matches if p.suffix.lower() not in TABLE_EXT)
        raise Refused(f"{rel_of(s, bad.resolve())} is not a table file (Parquet, CSV, TSV, JSON, JSON lines). "
                      f"Use read_file for text.")
    if len(kinds) > 1:
        raise Refused(f"{{{{{ref}}}}} mixes file types {sorted(kinds)}; reference one type at a time.")
    hive = any("=" in part for p in matches for part in p.parts)
    return kinds.pop(), sorted(matches), hive


def connect(s: Settings, sql: str = "", views: list[View] | None = None, refs: dict[str, str] | None = None,
            write_path: Path | None = None):
    """A DuckDB connection that can only read inside the data folder and cannot unlock itself.

    Only the views the statement names are created (binding every table on every call would be
    slow on a big data folder). refs maps {{path}} references to the view names to create."""
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET autoinstall_known_extensions = false")
        con.execute("SET autoload_known_extensions = false")
    except duckdb.Error:
        pass
    # The connection may read only the files and folders of the views this statement uses (never a
    # hidden file), and write only the export file it is given.
    chosen = [v for v in (views if views is not None else plan_views(s))
              if re.search(r"(?<![a-z0-9_])" + re.escape(v.name) + r"(?![a-z0-9_])", sql.lower())]
    expanded = {ref: _expand_ref(s, ref) for ref in (refs or {})}
    dirs = [s.root / v.folder for v in chosen if not v.explicit]
    paths = [s.root / f for v in chosen if v.explicit for f in v.explicit]
    paths += [p for _, files, _ in expanded.values() for p in files] + ([write_path] if write_path else [])
    if dirs:
        con.execute("SET allowed_directories = [" + ", ".join(_quote(d.resolve()) for d in dirs) + "]")
    if paths:
        con.execute("SET allowed_paths = [" + ", ".join(_quote(Path(p).resolve()) for p in paths) + "]")
    con.execute("SET enable_external_access = false")
    schemas = set()
    for v in chosen:
        if v.schema not in schemas and v.schema != "main":
            con.execute(f'CREATE SCHEMA IF NOT EXISTS "{v.schema}"')
            schemas.add(v.schema)
        try:
            con.execute(f'CREATE VIEW "{v.schema}"."{v.name}" AS SELECT * FROM {_view_sql(s, v)}')
        except duckdb.Error as e:
            raise Refused(f"Could not open {v.qualified} ({v.pattern}): {str(e)[:300]}")
    for ref, name in (refs or {}).items():
        kind, files, hive = expanded[ref]
        try:
            con.execute(f'CREATE VIEW "{name}" AS SELECT * FROM {_reader(kind, files=files, hive=hive)}')
        except duckdb.Error as e:
            raise Refused(f"Could not read {{{{{ref}}}}}: {str(e)[:300]}")
    if schemas:
        con.execute("SET search_path = '" + ",".join(["main"] + sorted(schemas)) + "'")
    con.execute("SET lock_configuration = true")
    return con


def _prepare(s: Settings, sql: str) -> tuple[str, dict[str, str]]:
    """Replace {{path}} references with view names, then guard the statement."""
    refs: dict[str, str] = {}

    def sub(m):
        key = m.group(1)
        if key not in refs:
            refs[key] = f"_file_{len(refs) + 1}"
        return refs[key]

    text = _REF_RE.sub(sub, sql or "")
    return check_sql(text), refs


# Tools -------------------------------------------------------------------------------------------------
def data_overview(s: Settings) -> dict:
    """Every dataset folder with its size, file types, newest file and README, plus every SQL view."""
    if not s.root.is_dir():
        raise Refused(f"The data folder {s.root} is not there (unplugged drive, or wrong data_dir in config.json).")
    folders: dict[str, dict] = {}
    for p, e in walk(s, s.root):
        rel = rel_of(s, p)
        top = rel.split("/")[0] if "/" in rel else "(top level)"
        st = e.stat()
        f = folders.setdefault(top, {"files": 0, "bytes": 0, "newest": 0.0, "types": {}, "readmes": [], "sub": {}})
        f["files"] += 1
        f["bytes"] += st.st_size
        f["newest"] = max(f["newest"], st.st_mtime)
        ext = p.suffix.lower() or "(none)"
        f["types"][ext] = f["types"].get(ext, 0) + 1
        if p.name.lower().startswith("readme"):
            f["readmes"].append(rel)
        parts = rel.split("/")
        if len(parts) > 2:
            sub = parts[1]
            f["sub"][sub] = f["sub"].get(sub, 0) + 1
    out = {}
    for name, f in sorted(folders.items()):
        out[name] = {"files": f["files"], "mb": round(f["bytes"] / 1e6, 2), "newest_file": _fmt_time(f["newest"]),
                     "file_types": dict(sorted(f["types"].items(), key=lambda kv: -kv[1])),
                     "subfolders": dict(sorted(f["sub"].items())), "readmes": f["readmes"][:10]}
    views = [{"view": v.qualified, "files": v.files, "mb": round(v.bytes / 1e6, 2), "source": v.pattern,
              "newest_file": _fmt_time(v.newest)} for v in plan_views(s)]
    return {"data_folder": str(s.root), "datasets": out, "sql_views": views,
            "note": "Paths in every tool are relative to the data folder. Start with the READMEs and reports "
                    "(read_file), see a table's columns with inspect_table, then query with query_sql: Parquet tables "
                    "by their view name, any CSV / JSON / Parquet file or glob as {{path}}. Hidden: keys, tokens, "
                    "cookies, sessions and browser profiles."}


def list_files(s: Settings, path: str = "", pattern: str | None = None, recursive: bool = False,
               limit: int = 300) -> dict:
    top = resolve(s, path)
    if top.is_file():
        st = top.stat()
        return {"folder": rel_of(s, top.parent), "entries": [{"path": rel_of(s, top), "type": "file",
                "kb": round(st.st_size / 1024, 1), "modified": _fmt_time(st.st_mtime)}], "truncated": False}
    cap = max(1, min(int(limit), 2000))
    entries, more = [], False
    if recursive:
        for p, e in walk(s, top):
            if pattern and not fnmatch.fnmatch(p.name.lower(), pattern.lower()):
                continue
            if len(entries) >= cap:
                more = True
                break
            st = e.stat()
            entries.append({"path": rel_of(s, p), "type": "file", "kb": round(st.st_size / 1024, 1),
                            "modified": _fmt_time(st.st_mtime)})
    else:
        for e in sorted(os.scandir(top), key=lambda e: (not e.is_dir(), e.name.lower())):
            p = Path(e.path)
            is_dir = e.is_dir(follow_symlinks=False)
            if is_excluded(s, rel_of(s, p), is_dir=is_dir):
                continue
            if pattern and not is_dir and not fnmatch.fnmatch(e.name.lower(), pattern.lower()):
                continue
            if len(entries) >= cap:
                more = True
                break
            if is_dir:
                n = sum(1 for _ in zip(range(10001), walk(s, p)))
                entries.append({"path": rel_of(s, p) + "/", "type": "folder",
                                "files_inside": n if n <= 10000 else "10,000+"})
            else:
                st = e.stat()
                entries.append({"path": rel_of(s, p), "type": "file", "kb": round(st.st_size / 1024, 1),
                                "modified": _fmt_time(st.st_mtime)})
    return {"folder": rel_of(s, top) or ".", "entries": entries, "truncated": more,
            "note": f"Cut at {cap} entries; narrow with path or pattern." if more else ""}


def read_file(s: Settings, path: str, start_line: int = 1, max_lines: int = 400) -> dict:
    p = resolve(s, path)
    if p.is_dir():
        raise Refused(f"{path!r} is a folder; use list_files.")
    ext = p.suffix.lower()
    if ext in (".parquet", ".xlsx", ".xls") or ext not in TEXT_EXT and _looks_binary(p):
        raise Refused(f"{path!r} is a binary file; use inspect_table (tables) or query_sql.")
    start = max(1, int(start_line))
    want = max(1, min(int(max_lines), 5000))
    lines, size, total, cut = [], 0, 0, False
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh, 1):
            total = i
            if i < start or len(lines) >= want or cut:
                continue
            if size + len(line.encode("utf-8")) > s.max_bytes:
                cut = True
                continue
            lines.append(line.rstrip("\n"))
            size += len(line.encode("utf-8"))
    end = start + len(lines) - 1
    nxt = end + 1 if end < total else None
    return {"path": rel_of(s, p), "lines": f"{start}-{end}" if lines else "none", "total_lines": total,
            "content": "\n".join(lines), "next_start_line": nxt,
            "note": (f"Stopped at {s.max_output_kb:.0f} KB. " if cut else "") +
                    (f"More follows: call again with start_line={nxt}." if nxt else "")}


def _looks_binary(p: Path) -> bool:
    try:
        with open(p, "rb") as fh:
            return b"\0" in fh.read(4096)
    except OSError:
        return True


def search_files(s: Settings, text: str, path: str = "", file_pattern: str = "*", regex: bool = False,
                 case_sensitive: bool = False, max_results: int = 100) -> dict:
    if not text:
        raise Refused("Give the text to search for.")
    try:
        rx = re.compile(text if regex else re.escape(text), 0 if case_sensitive else re.IGNORECASE)
    except re.error as e:
        raise Refused(f"Bad regular expression: {e}")
    top = resolve(s, path)
    cap = max(1, min(int(max_results), 1000))
    limit = s.max_search_file_mb * 1e6
    hits, files_searched, skipped, size = [], 0, 0, 0
    deadline = time.time() + s.query_timeout_seconds
    for p, e in walk(s, top) if top.is_dir() else [(top, None)]:
        if not fnmatch.fnmatch(p.name.lower(), (file_pattern or "*").lower()):
            continue
        if p.suffix.lower() not in TEXT_EXT or p.stat().st_size > limit:
            skipped += 1
            continue
        if time.time() > deadline:
            return {"matches": hits, "files_searched": files_searched,
                    "note": f"Stopped after {s.query_timeout_seconds:.0f} s; narrow path or file_pattern."}
        files_searched += 1
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                for i, line in enumerate(fh, 1):
                    if rx.search(line):
                        snippet = line.strip()
                        if len(snippet) > 300:
                            m = rx.search(snippet)
                            a = max(0, m.start() - 120)
                            snippet = ("..." if a else "") + snippet[a:a + 300] + "..."
                        hits.append({"path": rel_of(s, p), "line": i, "text": snippet})
                        size += len(snippet) + 60
                        if len(hits) >= cap or size > s.max_bytes:
                            return {"matches": hits, "files_searched": files_searched, "truncated": True,
                                    "note": "Cut; narrow the search or raise max_results (max 1000)."}
        except OSError:
            continue
    return {"matches": hits, "files_searched": files_searched, "truncated": False,
            "note": (f"{skipped} binary, non-text or files over {s.max_search_file_mb:.0f} MB were skipped "
                     f"(query tables with query_sql)." if skipped else "")}


def inspect_table(s: Settings, path: str, rows: int = 10) -> dict:
    """Columns, types, row count and the first rows of a table file, a folder of tables or a glob."""
    n = max(0, min(int(rows), 100))
    ref = str(path).strip()
    if not any(ch in ref for ch in "*?["):
        target = resolve(s, ref)
        if target.is_file() and target.suffix.lower() in (".xlsx", ".xls"):
            return _inspect_excel(s, target, n)
        rel = rel_of(s, target)
        if target.is_dir():
            view = next((v for v in plan_views(s) if v.folder == rel and v.pattern.endswith("*.parquet")), None)
        else:
            view = next((v for v in plan_views(s) if v.pattern == rel), None)
    else:
        view = None
    if view:
        con, name, how = connect(s, view.name, views=[view]), view.qualified, f"query_sql: SELECT ... FROM {view.qualified}"
    else:
        con = connect(s, refs={ref: "_file_1"})
        name, how = "_file_1", f"query_sql: SELECT ... FROM {{{{{ref}}}}}"
    try:
        cols = [(r[0], r[1]) for r in con.execute(f"DESCRIBE {name}").fetchall()]
        count = con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        cur = con.execute(f"SELECT * FROM {name} LIMIT {n}")
        preview = [[_json_safe(v) for v in r] for r in cur.fetchall()]
    except duckdb.Error as e:
        raise Refused(f"Could not read {path!r}: {str(e)[:400]}")
    finally:
        con.close()
    preview = _cap_rows(preview, s.max_bytes)
    return {"source": view.pattern if view else ref, "files": view.files if view else None,
            "columns": [{"name": c, "type": t} for c, t in cols], "rows": count,
            "preview_columns": [c for c, _ in cols], "preview": preview, "query_with": how}


def _inspect_excel(s: Settings, p: Path, n: int) -> dict:
    try:
        import pandas as pd
        sheets = pd.read_excel(p, sheet_name=None, nrows=max(n, 1))
    except Exception as e:                                       # noqa: BLE001 - shown to the caller
        raise Refused(f"Could not read {rel_of(s, p)}: {str(e)[:300]}")
    return {"source": rel_of(s, p), "sheets": {name: {"columns": [str(c) for c in df.columns],
            "preview": _cap_rows([[_json_safe(v) for v in r] for r in df.head(n).itertuples(index=False)],
                                 s.max_bytes // max(1, len(sheets)))} for name, df in sheets.items()},
            "note": "Excel can't be queried with SQL; save the sheet as CSV in the data folder to query it."}


def _cap_rows(rows: list, max_bytes: int) -> list:
    size = len(json.dumps(rows))
    while size > max_bytes and len(rows) > 1:
        rows = rows[:max(1, len(rows) * max_bytes // size - 1)]
        size = len(json.dumps(rows))
    return rows


def query_sql(s: Settings, sql: str, max_rows: int = 500) -> dict:
    text, refs = _prepare(s, sql)
    cap = max(1, min(int(max_rows), s.max_rows))
    con = connect(s, text, refs=refs)
    timer = threading.Timer(s.query_timeout_seconds, con.interrupt)
    timer.start()
    try:
        cur = con.execute(text)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(cap + 1)
    except duckdb.Error as e:
        if "interrupt" in str(e).lower():
            raise Refused(f"The query ran longer than {s.query_timeout_seconds:.0f} seconds and was stopped. "
                          f"Filter or aggregate more.")
        msg = str(e)[:600]
        if "does not exist" in msg and "Table" in msg:
            msg += " (Table names are listed by data_overview, e.g. retail_scrapper.raw_reviews; files as {{path}}.)"
        raise Refused(f"Query error: {msg}")
    finally:
        timer.cancel()
        con.close()
    notes = []
    if len(rows) > cap:
        rows = rows[:cap]
        notes.append(f"Truncated to {cap} rows; add LIMIT, filters or aggregation, or use export_query.")
    out = [[_json_safe(v) for v in r] for r in rows]
    capped = _cap_rows(out, s.max_bytes)
    if len(capped) < len(out):
        notes = [f"Truncated to {len(capped)} rows to stay under {s.max_output_kb:.0f} KB; select fewer columns "
                 f"or use export_query."]
    return {"columns": cols, "rows": capped, "row_count": len(capped), "note": " ".join(notes)}


def export_query(s: Settings, sql: str, filename: str, format: str = "parquet") -> dict:
    """Write a guarded query's whole result to <data folder>/claude-exports/<filename>.<parquet|csv>."""
    text, refs = _prepare(s, sql)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,80}", str(filename)):
        raise Refused("filename: letters, digits, '-' and '_' only (no folders, no extension).")
    fmt = str(format).lower()
    if fmt not in ("parquet", "csv"):
        raise Refused("format: parquet or csv.")
    folder = s.root / EXPORT_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    path, tmp = folder / f"{filename}.{fmt}", folder / f"{filename}.{fmt}.tmp"
    con = connect(s, text, refs=refs, write_path=tmp)   # the COPY below is written here, not by the caller
    opts = "FORMAT PARQUET, COMPRESSION ZSTD" if fmt == "parquet" else "FORMAT CSV, HEADER true"
    timer = threading.Timer(s.query_timeout_seconds * 5, con.interrupt)
    timer.start()
    try:
        con.execute(f"COPY ({text}) TO {_quote(tmp)} ({opts})")
        n = con.execute(f"SELECT count(*) FROM ({text})").fetchone()[0]
    except duckdb.Error as e:
        tmp.unlink(missing_ok=True)
        raise Refused(f"Query error: {str(e)[:600]}")
    finally:
        timer.cancel()
        con.close()
    os.replace(tmp, path)
    return {"file": rel_of(s, path), "full_path": str(path), "rows": n, "kb": round(path.stat().st_size / 1024, 1),
            "note": f"Query it later as {{{{{rel_of(s, path)}}}}}."}


TOOLS = {"data_overview": data_overview, "list_files": list_files, "read_file": read_file,
         "search_files": search_files, "inspect_table": inspect_table, "query_sql": query_sql,
         "export_query": export_query}


def call(s: Settings, tool: str, **kwargs) -> dict:
    """Run one tool: turns errors into a message and logs the call."""
    t0 = time.time()
    try:
        if not s.root.is_dir():
            result = {"error": f"The data folder {s.root} is not there (unplugged drive, or wrong data_dir in "
                               f"config.json / LOCAL_DATA_DIR)."}
        else:
            result = TOOLS[tool](s, **kwargs)
        outcome = "error" if "error" in result else "ok"
    except Refused as e:
        result, outcome = {"error": str(e)}, "refused"
    except Exception as e:                                       # noqa: BLE001 - the server must keep running
        result, outcome = {"error": f"{type(e).__name__}: {str(e)[:500]}"}, "failed"
    try:
        s.log_dir.mkdir(parents=True, exist_ok=True)
        with open(s.log_dir / "calls.log", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "tool": tool,
                                 "args": {k: str(v)[:300] for k, v in kwargs.items()}, "outcome": outcome,
                                 "ms": int((time.time() - t0) * 1000)}) + "\n")
    except OSError:
        pass
    return result
