from gov_contracts_scrapper import datadir
from gov_contracts_scrapper.config import Config, load_config, load_env


def test_load_config_reads_yaml_and_env(tmp_path, monkeypatch):
    for k in ("SEC_CONTACT_NAME", "SEC_CONTACT_EMAIL", "ALPACA_API_KEY", "ALPACA_SECRET_KEY", "SAM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "config.yaml").write_text("dow:\n  max_minutes: 7\nstorage:\n  data_dir: data\n")
    (tmp_path / ".env").write_text("# comment\nSEC_CONTACT_NAME=Jane Doe\nSEC_CONTACT_EMAIL='j@x.org'\nALPACA_API_KEY=abc\n")
    cfg = load_config(root=tmp_path)
    assert cfg.get("dow.max_minutes") == 7
    assert cfg.get("dow.missing", 5) == 5
    assert cfg.get("nothing.at.all") is None
    assert cfg.sec_user_agent == "Jane Doe j@x.org"
    assert cfg.secret("ALPACA_API_KEY") == "abc"
    assert cfg.data_dir == tmp_path / "data" and cfg.data_dir_is_default
    assert cfg.raw == tmp_path / "data" / "raw"
    assert cfg.reports == tmp_path / "reports"


def test_placeholder_sec_contact_counts_as_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("SEC_CONTACT_NAME", raising=False)
    monkeypatch.delenv("SEC_CONTACT_EMAIL", raising=False)
    (tmp_path / ".env").write_text("SEC_CONTACT_NAME=Your Name\nSEC_CONTACT_EMAIL=you@yourdomain.com\n")
    assert load_config(root=tmp_path).sec_user_agent == ""


def test_env_variables_win_over_file(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SAM_API_KEY=fromfile\n")
    monkeypatch.setenv("SAM_API_KEY", "fromenv")
    assert load_env(tmp_path / ".env")["SAM_API_KEY"] == "fromenv"


def test_secrets_never_in_repr(tmp_path):
    cfg = Config(root=tmp_path, data_dir=tmp_path / "data", settings={}, env={"ALPACA_SECRET_KEY": "TOPSECRET"})
    assert "TOPSECRET" not in repr(cfg)


def test_default_data_folder_is_created_with_marker(tmp_path):
    cfg = Config(root=tmp_path, data_dir=tmp_path / "data", settings={})
    st = datadir.require(cfg)
    assert st.ok and (tmp_path / "data" / datadir.MARKER).exists()
    assert cfg.raw.is_dir() and cfg.prices.is_dir() and cfg.raw_cache.is_dir()


def test_external_folder_missing_writes_nothing(tmp_path):
    project, drive = tmp_path / "project", tmp_path / "E_drive"
    project.mkdir()
    cfg = Config(root=project, data_dir=drive / "gov-data", settings={})
    st = datadir.check(cfg)
    assert not st.ok and "not there" in st.message
    assert not drive.exists()                      # nothing was created
    try:
        datadir.require(cfg)
        raise AssertionError("should have refused")
    except datadir.DataDirUnavailable:
        pass


def test_external_folder_without_marker_is_refused_until_init(tmp_path):
    project, ext = tmp_path / "project", tmp_path / "ext"
    project.mkdir()
    ext.mkdir()
    cfg = Config(root=project, data_dir=ext, settings={})
    assert not datadir.check(cfg).ok               # a different drive with the same letter
    assert list(ext.iterdir()) == []
    assert datadir.init(cfg).ok
    assert datadir.require(cfg).ok


def test_init_refuses_a_folder_with_other_files(tmp_path):
    project, ext = tmp_path / "project", tmp_path / "ext"
    project.mkdir()
    ext.mkdir()
    (ext / "holiday.jpg").write_bytes(b"x")
    cfg = Config(root=project, data_dir=ext, settings={})
    st = datadir.init(cfg)
    assert not st.ok and "holiday.jpg" in st.message
    assert not (ext / datadir.MARKER).exists()


def test_wrong_volume_serial_is_refused(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path, data_dir=tmp_path / "data", settings={"storage": {"volume_serial": "AAAA-1111"}})
    monkeypatch.setattr(datadir, "volume_info", lambda p: ("NTFS", "BBBB2222"))
    st = datadir.check(cfg)
    assert not st.ok and "BBBB2222" in st.message
    monkeypatch.setattr(datadir, "volume_info", lambda p: ("NTFS", "AAAA1111"))
    assert datadir.check(cfg).ok


def test_fat32_and_exfat_warnings(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path, data_dir=tmp_path / "data", settings={})
    monkeypatch.setattr(datadir, "volume_info", lambda p: ("FAT32", "1"))
    assert "4 GB" in datadir.check(cfg).warnings[0]
    monkeypatch.setattr(datadir, "volume_info", lambda p: ("exFAT", "1"))
    assert "NTFS" in datadir.check(cfg).warnings[0]
    monkeypatch.setattr(datadir, "volume_info", lambda p: ("NTFS", "1"))
    assert datadir.check(cfg).warnings == ()


def test_shared_data_folder_is_default_and_created(tmp_path, monkeypatch):
    """The project's config.yaml points at ..\\..\\data\\gov-contracts-scrapper: created
    automatically like the in-project folder, with reports inside it."""
    for k in ("DATA_DIR", "REPORTS_DIR"):
        monkeypatch.delenv(k, raising=False)
    root = tmp_path / "data-collection-tools" / "gov-contracts-scrapper"
    root.mkdir(parents=True)
    (root / "config.yaml").write_text("storage:\n  data_dir: ../../data/gov-contracts-scrapper\n"
                                      "  reports_dir: ../../data/gov-contracts-scrapper/reports\n")
    cfg = load_config(root=root)
    shared = tmp_path / "data" / "gov-contracts-scrapper"
    assert cfg.data_dir == shared and cfg.data_dir_is_default
    assert cfg.reports == shared / "reports"
    assert cfg.prices == shared / "chart-data"
    assert datadir.check(cfg).ok and (shared / datadir.MARKER).exists()


def test_other_folder_outside_project_still_needs_init(tmp_path):
    root = tmp_path / "proj" / "gov-contracts-scrapper"
    root.mkdir(parents=True)
    cfg = Config(root=root, data_dir=tmp_path / "elsewhere", settings={})
    assert not cfg.data_dir_is_default
    assert not datadir.check(cfg).ok and not (tmp_path / "elsewhere").exists()
