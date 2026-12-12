"""Makes this server importable for the tests. The gov_* tests also need the gov-contracts-scrapper
project (its package and test helpers); they are skipped when it is not on this computer."""

import importlib.util
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
PROJECT = Path(os.environ.get("GOV_CONTRACTS_PROJECT") or HERE.parent.parent / "data-collection-tools" / "gov-contracts-scrapper")
sys.path.insert(0, str(HERE))

collect_ignore = []
if (PROJECT / "gov_contracts_scrapper").is_dir() and (PROJECT / "tests" / "conftest.py").is_file():
    for p in (PROJECT / "tests", PROJECT):
        sys.path.insert(0, str(p))
    # The scrapper's shared fixtures (cfg, fake_time) and fake servers.
    _spec = importlib.util.spec_from_file_location("scrapper_conftest", PROJECT / "tests" / "conftest.py")
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    cfg, fake_time = _mod.cfg, _mod.fake_time
    FakeResp, FakeSession = _mod.FakeResp, _mod.FakeSession
else:
    collect_ignore.append("test_gov_tools.py")
