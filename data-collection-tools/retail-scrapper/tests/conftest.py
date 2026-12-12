import pytest

from retail_scrapper import fetch


@pytest.fixture(autouse=True)
def no_network_robots(monkeypatch):
    """Tests never download robots.txt: every test host behaves as if it has none (404)."""
    monkeypatch.setattr(fetch.Fetcher, "_robots_download", lambda self, url: (404, ""))


@pytest.fixture(autouse=True)
def fresh_collector_memory():
    """Things collectors learn during a run (review feeds, Amazon's list behaviour) start empty."""
    from retail_scrapper.collectors import amazon, generic

    amazon.Amazon._fixed_list = {}
    generic._FEED_TEMPLATE.clear()
    generic._FEED_FAILS.clear()


@pytest.fixture(autouse=True)
def read_every_product_page(monkeypatch):
    """Tests of the collection loop read every product's page whatever detail_coverage the
    user's config.yaml is tuned to; the coverage rule has its own test."""
    from retail_scrapper import collectors

    monkeypatch.setattr(collectors, "covered", lambda items, cfg: None)
