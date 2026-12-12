"""Wikidata brand mapping: label cleaning, ticker suffixes and merging into the universe."""

import pandas as pd

from retail_scrapper import brands, universe
from retail_scrapper.config import load_config


def _binding(ticker, company, brand):
    return {"ticker": {"value": ticker}, "companyLabel": {"value": company}, "brandLabel": {"value": brand}}


def test_clean_brand():
    assert brands.clean_brand("Clinique Laboratories, LLC") == "Clinique"
    assert brands.clean_brand("Origins Natural Resources, Inc.") == "Origins"
    assert brands.clean_brand("Aramis (fragrance)") == "Aramis"
    assert brands.clean_brand("The Cosmetics Company Store") is None
    assert brands.clean_brand("Q123456") is None
    assert brands.clean_brand("Bumble and bumble") == "Bumble and bumble"


def test_parse_sparql_suffixes():
    data = {"results": {"bindings": [_binding("EL", "Estée Lauder Companies", "Clinique Laboratories, LLC"),
                                     _binding("EL", "Estée Lauder Companies", "Clinique Laboratories, LLC")]}}
    df = brands.parse_sparql(data, "New York Stock Exchange")
    assert df.to_dict("records") == [{"ticker": "EL", "exchange": "NYSE", "company": "Estée Lauder Companies",
                                      "brand": "Clinique"}]
    tsx = brands.parse_sparql({"results": {"bindings": [_binding("JWEL", "Jamieson Wellness", "Jamieson")]}},
                              "Toronto Stock Exchange")
    assert tsx["ticker"].tolist() == ["JWEL.TO"]


def test_universe_uses_wikidata_for_found_companies(tmp_path, monkeypatch):
    monkeypatch.setattr(universe, "CACHE", tmp_path)
    cfg = load_config()
    cfg.universe_mode = "all"
    sec = pd.DataFrame({"ticker": ["ZZBR", "CRSR"], "exchange": ["NYSE", "Nasdaq"],
                        "company": ["Example Brands Co", "Corsair Gaming, Inc."], "country": "US",
                        "brands": ["Example Brands", "Corsair Gaming"], "active": "yes"})
    wiki = pd.DataFrame({"ticker": ["ZZBR", "ZZBR", "CRSR"], "exchange": "NYSE", "company": "",
                         "brand": ["Olay", "Pantene", "iCUE"]})
    monkeypatch.setattr(universe, "sec_companies", lambda cfg, log=print: sec)
    monkeypatch.setattr(universe, "tmx_companies", lambda cfg, log=print: pd.DataFrame())
    monkeypatch.setattr(universe, "fetch_wikidata_brands", lambda cfg, log=print: wiki)
    monkeypatch.setattr(universe, "load_exclusions", lambda: {("ZZBR", "pantene")})
    uni = universe.build_universe(cfg, log=lambda *a: None)
    found = set(uni.loc[uni["ticker"] == "ZZBR", "brand"])
    assert found == {"Example Brands", "Olay"}                       # Wikidata brand added, exclusion applied
    assert (uni.loc[uni["ticker"] == "ZZBR", "screen"] == "yes").all()
    assert "iCUE" not in set(uni.loc[uni["ticker"] == "CRSR", "brand"])   # watchlist brands stay curated
    sugg = pd.read_csv(tmp_path / "brand_suggestions.csv")
    assert sugg["brand"].tolist() == ["iCUE"]
