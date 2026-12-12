"""The shared data folder: <repo>\\data\\retail-scrapper, found relative to this project."""
from retail_scrapper import config


def test_default_paths_are_inside_the_shared_data_folder():
    assert config.SHARED_DATA == config.ROOT.parent.parent / "data" / "retail-scrapper"
    assert config.SHARED_REPORTS == config.SHARED_DATA / "reports"
