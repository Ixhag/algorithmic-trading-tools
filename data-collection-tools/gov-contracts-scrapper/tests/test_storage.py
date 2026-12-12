import pytest

from gov_contracts_scrapper import rawcache, state, storage

RUN = "2026-11-13T22:05:00Z"


def test_append_and_query(cfg):
    rows = [{"source": "dow", "source_record_id": "dow:1:0:0", "awardee": "Kratos", "amount_headline": "12500000",
             "n_awardees": 1, "small_business": False, "is_idiq": 1, "published_date": "2026-11-13"}]
    path = storage.append(cfg, "us_dow_awards", rows, RUN)
    assert path.name == "20261113T220500Z_000.parquet"
    second = storage.append(cfg, "us_dow_awards", [{"source_record_id": "dow:2:0:0", "awardee": "KBR"}], RUN)
    assert second.name.endswith("_001.parquet")
    con = storage.connect(cfg)
    got = con.execute("SELECT awardee, amount_headline, n_awardees, small_business, is_idiq, run_ts "
                      "FROM us_dow_awards ORDER BY source_record_id").fetchall()
    assert got[0] == ("Kratos", 12500000.0, 1, False, True, RUN)
    assert got[1][0] == "KBR" and got[1][1] is None and got[1][3] is None
    assert not list(cfg.raw.rglob("*.tmp"))        # temp files were renamed away


def test_columns_keep_one_type_across_runs(cfg):
    """A column that was empty in one run and filled in another must still read as one table."""
    storage.append(cfg, "us_usaspending", [{"source_record_id": "a", "obligation": None, "naics": None}], RUN)
    storage.append(cfg, "us_usaspending", [{"source_record_id": "b", "obligation": 5.5, "naics": 336411}],
                   "2026-11-14T22:05:00Z")
    con = storage.connect(cfg)
    assert con.execute("SELECT sum(obligation), max(naics) FROM us_usaspending").fetchone() == (5.5, "336411")


def test_empty_rows_write_nothing(cfg):
    assert storage.append(cfg, "matches", [], RUN) is None
    assert not storage.has_table(cfg, "matches")
    assert storage.existing_ids(cfg, "us_dow_awards") == set()


def test_existing_ids(cfg):
    storage.append(cfg, "us_dow_awards", [{"source_record_id": "x"}, {"source_record_id": "y"}], RUN)
    assert storage.existing_ids(cfg, "us_dow_awards") == {"x", "y"}


def test_every_schema_starts_with_run_ts_and_has_no_duplicates():
    for table, cols in storage.SCHEMAS.items():
        assert cols[0] == "run_ts", table
        assert len(cols) == len(set(cols)), table


def test_award_tables_record_when_they_became_public():
    for table in ("us_dow_awards", "us_usaspending", "us_sam", "ca_canadabuys_awards",
                  "ca_contract_history", "ca_proactive_contracts", "ca_grants"):
        for col in ("source", "source_record_id", "first_seen_utc", "published_date"):
            assert col in storage.SCHEMAS[table], (table, col)


def test_atomic_write_replaces_and_leaves_no_temp(tmp_path):
    p = tmp_path / "sub" / "x.json"
    storage.atomic_write_text(p, "one")
    storage.atomic_write_text(p, "two")
    assert p.read_text() == "two" and [f.name for f in p.parent.iterdir()] == ["x.json"]


def test_rawcache_roundtrip(cfg):
    rawcache.put(cfg, "dow", "2024/3741245.html", "<html>Contracts For May. 15, 2024 &amp; more</html>")
    assert rawcache.exists(cfg, "dow", "2024/3741245.html")
    assert "May. 15, 2024" in rawcache.get_text(cfg, "dow", "2024/3741245.html")
    assert rawcache.get(cfg, "dow", "nope") is None
    assert rawcache.keys(cfg, "dow") == ["2024/3741245.html"]
    assert (cfg.raw_cache / "dow" / "2024" / "3741245.html.gz").exists()


def test_rawcache_keys_cannot_leave_the_cache(cfg):
    path = rawcache.put(cfg, "dow", "../../../evil?.txt", b"x")
    assert cfg.raw_cache in path.parents
    with pytest.raises(ValueError):
        rawcache.put(cfg, "dow", "../..", b"x")


def test_rawcache_damaged_file_reads_as_missing(cfg):
    p = rawcache.put(cfg, "dow", "a.html", "x")
    p.write_bytes(b"not gzip")
    assert rawcache.get(cfg, "dow", "a.html") is None


def test_state_roundtrip_and_deadline(cfg):
    assert state.load_state(cfg, "dow_backfill") == {}
    state.save_state(cfg, "dow_backfill", {"page": 12, "done": ["1", "2"]})
    assert state.load_state(cfg, "dow_backfill")["page"] == 12
    (cfg.cache / "state" / "bad.json").write_text("{not json")
    assert state.load_state(cfg, "bad", default={"page": 1}) == {"page": 1}

    t = [0.0]
    d = state.Deadline(1, clock=lambda: t[0])
    assert not d.expired() and d.remaining() == 60
    t[0] = 61
    assert d.expired() and d.remaining() == 0
    assert not state.Deadline(0, clock=lambda: 1e12).expired()
