"""USAspending and Canada collectors. Field and column names are the live ones (2026-11-15)."""

import gzip
import json
from datetime import date

import pytest

from gov_contracts_scrapper import matching, pipeline_canada, rawcache, state, storage
from gov_contracts_scrapper.collectors import canada, usaspending
from gov_contracts_scrapper.fetch import Fetcher

from conftest import FakeResp, FakeSession
from test_matching import write_map


def tx(award, mod, name, day, amount, **kw):
    """A row shaped like the live spending_by_transaction response."""
    return {"Award ID": award, "Mod": mod, "Recipient Name": name, "Recipient UEI": kw.get("uei", "D7GMZLLJLXB3"),
            "Action Date": day, "Action Type": "C", "Transaction Amount": amount,
            "Awarding Agency": "General Services Administration", "Awarding Sub Agency": "Federal Acquisition Service",
            "Funding Agency": "Department of Defense", "Award Type": kw.get("type", "DEFINITIVE CONTRACT"),
            "Transaction Description": "FUNDING REALIGNMENT", "Issued Date": "2020-06-11", "naics_code": "541715",
            "product_or_service_code": "AC21", "pop_state_code": "CO", "pop_country_name": "UNITED STATES",
            "cfda_number": kw.get("cfda"), "internal_id": 281082168,
            "generated_internal_id": f"CONT_AWD_{award}_4732_-NONE-_-NONE-"}


class Api(FakeSession):
    """Fake USAspending: answers by award group and date range, 2 rows per page."""

    def __init__(self, data):
        super().__init__()
        self.data = data          # (group first code, 'bf' or 'inc') -> list of rows

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        if method == "GET":                      # award detail (fields as the live API returns them)
            self.details = getattr(self, "details", []) + [url]
            import json as j
            return FakeResp(200, j.dumps({
                "generated_unique_award_id": url.rstrip("/").rsplit("/", 1)[-1], "piid": "N0001920C0001",
                "total_obligation": 371699225.6, "base_exercised_options": 466324812, "base_and_all_options": 500000000,
                "date_signed": "2020-06-11", "description": "TARGET DRONES",
                "period_of_performance": {"last_modified_date": "2026-11-05"},
                "recipient": {"recipient_name": "KRATOS UNMANNED AERIAL SYSTEMS, INC.", "recipient_uei": "D7GMZLLJLXB3",
                              "parent_recipient_name": "KRATOS DEFENSE & SECURITY SOLUTIONS, INC.",
                              "parent_recipient_uei": "PARENTUEI123"}}))
        self.calls.append(json)
        f = json["filters"]
        period = f["time_period"][0]
        inc = period.get("date_type") == "last_modified_date"
        rows = [r for r in self.data.get((f["award_type_codes"][0], "inc" if inc else "bf"), [])
                if f["recipient_search_text"][0].lower() in r["Recipient Name"].lower()
                and (inc or period["start_date"] <= r["Action Date"] <= period["end_date"])]
        page = json["page"]
        chunk = rows[(page - 1) * 2: page * 2]
        import json as j
        return FakeResp(200, j.dumps({"results": chunk, "page_metadata": {"page": page, "hasNext": page * 2 < len(rows)}}))


@pytest.fixture
def ucfg(cfg):
    cfg.settings["backfill"] = {"start_date": f"{date.today().year - 1}-01-01"}
    cfg.settings["usaspending"] = {"award_groups": ["contracts", "grants"], "overlap_days": 7}
    write_map(cfg, [r"US,\bKratos\b,KTOS,Nasdaq,,,,", r"CA,\bCalian\b,CGY,TSX,,,,",
                    r"CA,\bLockheed Martin Canada,LMT,,,,,", r"US,\bIBM\b,IBM,NYSE,,,,"])
    return cfg


def test_search_terms():
    t = usaspending.search_terms
    assert t(r"\bMercury (Systems|Mission|Defense)") == ["Mercury"]
    assert t(r"\bRed Cat|\bTeal Drones") == ["Red Cat", "Teal Drones"]
    assert t(r"\bH[ée]roux-Devtek") == ["Héroux-Devtek"] and t(r"\bC3\.ai\b|\bC3 AI") == ["C3.ai", "C3 AI"]
    assert t(r"\bL3 ?Harris.*Canada") == ["L3 Harris"] and t(r"\bAI\b") == []


def test_backfill_stores_matches_counts_others_and_resumes(ucfg):
    y, y0 = str(date.today().year), str(date.today().year - 1)
    api = Api({("A", "bf"): [tx("47QFCA20C0019", "P00074", "KRATOS S2, INC", f"{y}-02-05", 1500000.0),
                             tx("70Z03827PA0000015", "P00002", "ROGERSON KRATOS", f"{y}-02-04", 56000.0),
                             tx("47QFCA20C0019", "P00073", "KRATOS S2, INC", f"{y}-01-20", 0.0),
                             tx("N0001920C0001", "0", "KRATOS UNMANNED AERIAL SYSTEMS, INC.", f"{y0}-06-01", 25e6)],
               ("02", "bf"): [tx("DEFE0031811", "0007", "KRATOS SRE, INC.", f"{y0}-02-23", 0.0,
                                 type="COOPERATIVE AGREEMENT (B)", cfda="81.089")]})
    m = matching.Matcher(ucfg, log=lambda x: None)
    f = Fetcher(ucfg, session=api, sleep=lambda s: None)
    col = usaspending.UsaSpendingCollector(ucfg, f, "2026-11-15T23:00:00Z", lambda x: None, m)
    assert col.terms() == ["Kratos", "IBM"]                 # U.S. patterns only
    result = col.run(state.Deadline(0))
    assert result["records_added"] == 5 and "backfill 4/4 searches done" in result["note"]
    # One search per company word and award type for the whole period (not one per year): 2 pages for Kratos
    # contracts, then one request each for the other three.
    assert len(api.calls) == 5 and api.calls[0]["filters"]["time_period"][0]["start_date"] == f"{y0}-01-01"
    body = api.calls[0]
    assert body["fields"] == usaspending.FIELDS and body["limit"] == 100
    assert body["filters"]["award_type_codes"] == ["A", "B", "C", "D"]
    con = storage.connect(ucfg)
    rows = con.execute("SELECT piid_fain, modification_number, recipient_name, action_date, obligation, award_category, "
                       "cfda, url, published_date FROM us_usaspending ORDER BY action_date DESC").fetchall()
    assert rows[0][:6] == ("47QFCA20C0019", "P00074", "KRATOS S2, INC", f"{y}-02-05", 1500000.0, "contracts")
    assert rows[0][7] == "https://www.usaspending.gov/award/CONT_AWD_47QFCA20C0019_4732_-NONE-_-NONE-"
    assert rows[0][8] is None                               # the API gives no publication date
    assert rows[-1][5] == "grants" and rows[-1][6] == "81.089"
    # "ROGERSON KRATOS" also matches \bKratos\b: the pattern decides, so it IS stored. (To exclude it,
    # write the pattern as ^Kratos.)
    assert con.execute("SELECT count(*) FROM matches WHERE ticker = 'KTOS'").fetchone()[0] == 5
    assert (ucfg.reference / "recipient_uei.csv").read_text().splitlines()[1].startswith("KTOS,D7GMZLLJLXB3")
    assert any(k.startswith("kratos/contracts/") for k in rawcache.keys(ucfg, "usaspending"))
    # Awards with a transaction of $1M or more get one extra request for parent and total value.
    assert len(api.details) == 2 and api.details[0].endswith("/api/v2/awards/CONT_AWD_N0001920C0001_4732_-NONE-_-NONE-/")
    assert con.execute("SELECT parent_recipient_name, total_obligation, potential_total_value, last_modified_date "
                       "FROM us_usaspending_awards ORDER BY award_id LIMIT 1").fetchone() == (
        "KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", 371699225.6, 500000000.0, "2026-11-05")

    # Second run: backfill is finished, the incremental window asks by last_modified_date, no duplicates.
    st = state.load_state(ucfg, "usaspending")
    st["last_incremental"] = "2026-01-01"
    state.save_state(ucfg, "usaspending", st)
    api.data[("A", "inc")] = [tx("47QFCA20C0019", "P00074", "KRATOS S2, INC", f"{y}-02-05", 1500000.0),
                              tx("47QFCA20C0019", "P00075", "KRATOS S2, INC", f"{y}-03-01", 99.0)]
    n = len(api.calls)
    col2 = usaspending.UsaSpendingCollector(ucfg, f, "2026-11-16T23:00:00Z", lambda x: None, m)
    assert col2.run(state.Deadline(0))["records_added"] == 1
    assert len(api.details) == 2                              # award details are not fetched twice
    new = api.calls[n:]
    assert len(new) == 4 and all(c["filters"]["time_period"][0]["date_type"] == "last_modified_date" for c in new)
    assert new[0]["filters"]["time_period"][0]["start_date"] == "2025-12-25"      # minus the 7-day overlap


def test_big_companies_are_cut_into_years_then_months_and_failed_searches_leave_no_hole(ucfg, monkeypatch):
    y, y0 = date.today().year, date.today().year - 1
    monkeypatch.setattr(usaspending, "MAX_PAGES", 2)                 # pretend the search stops serving after 4 rows
    rows = [tx(f"A{i}", "0", "KRATOS S2, INC", f"{y0}-{1 + i % 2 * 5:02d}-1{i}", float(i)) for i in range(6)] + [
        tx("B1", "0", "KRATOS S2, INC", f"{y}-01-05", 9.0)]
    api = Api({("A", "bf"): rows})
    write_map(ucfg, [r"US,\bKratos\b,KTOS,Nasdaq,,,,"])
    ucfg.settings["usaspending"]["award_groups"] = ["contracts"]
    m = matching.Matcher(ucfg, log=lambda x: None)
    col = usaspending.UsaSpendingCollector(ucfg, Fetcher(ucfg, session=api, sleep=lambda s: None), "2026-11-15T23:00:00Z",
                                           lambda x: None, m)
    col.run(state.Deadline(0))
    assert col.added == 7                                             # nothing lost past the row limit
    done = col.state["done_units"]
    assert "Kratos|contracts|all" in done and f"Kratos|contracts|{y0}" in done and f"Kratos|contracts|{y0}_06" in done

    # Incremental: a search that fails keeps the window where it was, so those days are asked again.
    st = state.load_state(ucfg, "usaspending")
    st["last_incremental"] = "2026-01-01"
    state.save_state(ucfg, "usaspending", st)

    class Down(FakeSession):
        def request(self, method, url, **kw):
            self.calls.append(1)
            return FakeResp(400, "bad request")

    col2 = usaspending.UsaSpendingCollector(ucfg, Fetcher(ucfg, session=Down(), sleep=lambda s: None), "x", lambda x: None, m)
    col2.run(state.Deadline(0))
    assert state.load_state(ucfg, "usaspending")["last_incremental"] == "2026-01-01"


def test_time_box_and_rematch(ucfg):
    y = str(date.today().year)
    api = Api({("A", "bf"): [tx("X1", "0", "KRATOS S2, INC", f"{y}-02-05", 5.0),
                             tx("X2", "0", "KRATOS-LIKE PRIVATE CO", f"{y}-02-04", 7.0)]})
    write_map(ucfg, [r"US,\bKratos (S2|Unmanned),KTOS,Nasdaq,,,,"])
    m = matching.Matcher(ucfg, log=lambda x: None)
    f = Fetcher(ucfg, session=api, sleep=lambda s: None)
    t = [0.0]
    col = usaspending.UsaSpendingCollector(ucfg, f, "2026-11-15T23:00:00Z", lambda x: None, m)
    real = col.query
    col.query = lambda *a: (real(*a), t.__setitem__(0, 999))[0]                   # time is up after one search
    col.run(state.Deadline(1, clock=lambda: t[0]))
    assert len(api.calls) == 1 and col.added == 1 and len(col.state["done_units"]) == 1
    assert ("usaspending", "KRATOS-LIKE PRIVATE CO") in m.unmatched
    # The private-looking company is approved later: rematch finds it in the cache, no requests.
    write_map(ucfg, [r"US,\bKratos (S2|Unmanned),KTOS,Nasdaq,,,,", r"US,^Kratos-Like,KLP,,,,,"])
    n = usaspending.rematch(ucfg, matching.Matcher(ucfg, log=lambda x: None), "2026-11-16T00:00:00Z")
    assert n == 1 and len(api.calls) == 1
    assert storage.connect(ucfg).execute("SELECT count(*) FROM us_usaspending").fetchone()[0] == 2


# Canada --------------------------------------------------------------------------------
AWARD_COLS = ["title-titre-eng", "title-titre-fra", "referenceNumber-numeroReference",
              "amendmentNumber-numeroModification", "solicitationNumber-numeroSollicitation",
              "contractNumber-numeroContrat", "publicationDate-datePublication",
              "contractAwardDate-dateAttributionContrat", "contractAmount-montantContrat",
              "totalContractValue-valeurTotaleContrat", "contractCurrency-contratMonnaie",
              "awardStatus-attributionStatut-eng", "gsin-nibs", "unspsc",
              "procurementCategory-categorieApprovisionnement", "supplierLegalName-nomLegalFournisseur-eng",
              "supplierAddressCountry-fournisseurAdressePays-eng", "contractingEntityName-nomEntitContractante-eng",
              "contractingEntityName-nomEntitContractante-fra", "awardDescription-descriptionAttribution-eng"]
HISTORY_COLS = [c for c in AWARD_COLS if not c.startswith(("awardStatus", "awardDescription"))] + [
    "procurementNumber-numeroApprovisionnement", "contractStatus-statutContrat-eng",
    "supplierStandardizedName-nomNormaliseFournisseur-eng"]
PROACTIVE_COLS = ("reference_number,procurement_id,vendor_name,vendor_postal_code,buyer_name,contract_date,"
                  "economic_object_code,description_en,description_fr,contract_period_start,delivery_date,contract_value,"
                  "original_value,amendment_value,comments_en,comments_fr,commodity_type,commodity_code,country_of_vendor,"
                  "instrument_type,reporting_period,owner_org,owner_org_title").split(",")
GRANT_COLS = ("ref_number,amendment_number,amendment_date,agreement_type,recipient_type,recipient_business_number,"
              "recipient_legal_name,recipient_operating_name,recipient_country,recipient_province,prog_name_en,prog_name_fr,"
              "agreement_title_en,agreement_title_fr,agreement_number,agreement_value,agreement_start_date,"
              "agreement_end_date,description_en,description_fr,naics_identifier,owner_org,owner_org_title").split(",")


def csv_bytes(cols, rows):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    w.writerow(cols)
    for r in rows:
        w.writerow([r.get(c, "") for c in cols])
    return buf.getvalue().encode("utf-8")


def award(ref, vendor, day, value, **kw):
    return {"title-titre-eng": kw.get("title", "Engineering support"), "title-titre-fra": "Soutien technique",
            "referenceNumber-numeroReference": ref, "amendmentNumber-numeroModification": kw.get("amd", "000"),
            "solicitationNumber-numeroSollicitation": "W8486-217312/A", "contractNumber-numeroContrat": "W8486-217312/001",
            "publicationDate-datePublication": kw.get("pub", day), "contractAwardDate-dateAttributionContrat": day,
            "contractAmount-montantContrat": str(value), "totalContractValue-valeurTotaleContrat": str(value),
            "contractCurrency-contratMonnaie": "CAD", "awardStatus-attributionStatut-eng": "Active",
            "contractStatus-statutContrat-eng": "Active", "unspsc": "81100000",
            "procurementCategory-categorieApprovisionnement": "SRV", "supplierLegalName-nomLegalFournisseur-eng": vendor,
            "supplierStandardizedName-nomNormaliseFournisseur-eng": kw.get("std", ""),
            "supplierAddressCountry-fournisseurAdressePays-eng": "Canada",
            "contractingEntityName-nomEntitContractante-eng": "Department of National Defence",
            "contractingEntityName-nomEntitContractante-fra": "Ministère de la Défense nationale",
            "awardDescription-descriptionAttribution-eng": kw.get("desc", "Line one\r\nline two, with a comma"),
            "procurementNumber-numeroApprovisionnement": "PW-23-0001"}


class Files(FakeSession):
    """Fake file host with Last-Modified / If-Modified-Since."""

    def __init__(self, files):
        super().__init__()
        self.files = files            # name -> (last_modified, bytes)

    def get(self, url, headers=None, stream=False, timeout=None):
        name = url.rsplit("/", 1)[-1]
        self.calls.append({"name": name, "ims": (headers or {}).get("If-Modified-Since")})
        if name not in self.files:
            return _Stream(404, b"", {})
        lm, body = self.files[name]
        if (headers or {}).get("If-Modified-Since") == lm:
            return _Stream(304, b"", {})
        return _Stream(200, body, {"Last-Modified": lm})


class _Stream:
    def __init__(self, status, body, headers):
        self.status_code, self._body, self.headers = status, body, headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), 4096):
            yield self._body[i:i + 4096]


def test_fiscal_years_and_file_lists(ucfg):
    assert canada.fiscal_year(date(2026, 11, 15)) == "2026-2027" and canada.fiscal_year(date(2026, 3, 31)) == "2025-2026"
    ucfg.settings["backfill"] = {"start_date": "2019-01-01"}
    names = [n for n, _ in canada.files_for("contract_history", ucfg, date(2026, 11, 15))]
    assert names[0] == "2026-2027-contractHistory-contratsOctroyes.csv" and names[-1].startswith("2018-2019") and len(names) == 9
    aw = canada.files_for("canadabuys_awards", ucfg, date(2026, 11, 15))
    assert aw[0] == ("2026-2027-awardNotice-avisAttribution.csv",
                     "https://canadabuys.canada.ca/opendata/pub/2026-2027-awardNotice-avisAttribution.csv")
    assert len(aw) == 3 and canada.files_for("grants", ucfg, date.today())[0][1].endswith("/download/grants.csv")


def test_canadabuys_daily_file_new_changed_and_unchanged(ucfg):
    ucfg.settings["backfill"] = {"start_date": "2019-01-01"}
    fy = canada.fiscal_year(date.today())
    name = f"{fy}-awardNotice-avisAttribution.csv"
    rows = [award("cb-1", "Calian Ltd.", "2026-11-10", 1250000.5), award("cb-2", "Private Plumbing Inc.", "2026-11-11", 9e6),
            award("cb-3", "Lockheed Martin Canada Inc.", "2026-11-12", 50e6), award("cb-4", "Calian Ltd.", "2018-05-01", 1.0),
            award("cb-5", "IBM Canada Ltd.", "2026-11-12", 3e6)]
    host = Files({name: ("Sun, 15 Nov 2026 10:30:12 GMT", csv_bytes(AWARD_COLS, rows))})
    m = matching.Matcher(ucfg, log=lambda x: None)
    f = Fetcher(ucfg, session=host, sleep=lambda s: None)
    out = []
    r = canada.CanadaCollector(ucfg, f, "2026-11-15T23:00:00Z", out.append, m).run(state.Deadline(0), ["canadabuys_awards"])
    assert r["records_added"] == 3
    con = storage.connect(ucfg)
    got = con.execute("SELECT c.reference_number, c.vendor_name, mt.ticker, mt.country, c.value_cad, c.currency, c.award_date, "
                      "c.published_date, c.department_fr, c.description_en, c.source FROM ca_canadabuys_awards c "
                      "JOIN matches mt ON mt.record_id = c.source_record_id ORDER BY 1").fetchall()
    assert [g[:4] for g in got] == [("cb-1", "Calian Ltd.", "CGY", "CA"), ("cb-3", "Lockheed Martin Canada Inc.", "LMT", "CA"),
                                    ("cb-5", "IBM Canada Ltd.", "IBM", "US")]       # US patterns apply in Canada too
    assert got[0][4:9] == (1250000.5, "CAD", "2026-11-10", "2026-11-10", "Ministère de la Défense nationale")
    assert got[0][9] == "Line one\r\nline two, with a comma" and got[0][10] == "ca_canadabuys_awards"
    assert m.unmatched[("ca_canadabuys_awards", "Private Plumbing Inc.")]["total_amount"] == 9e6
    folder = ucfg.raw_cache / "ca_canadabuys_awards"
    assert (folder / (name + ".parquet")).exists() and not (folder / (name + ".gz")).exists()     # converted once
    assert not list(folder.glob("*.tmp"))

    # Next morning: one row amended, one new, the rest unchanged -> only those two are added.
    rows[0] = award("cb-1", "Calian Ltd.", "2026-11-10", 1400000.0, amd="001")
    rows.append(award("cb-6", "Calian Ltd.", "2026-11-14", 77.0))
    host.files[name] = ("Mon, 16 Nov 2026 10:30:12 GMT", csv_bytes(AWARD_COLS, rows))
    col = canada.CanadaCollector(ucfg, f, "2026-11-16T23:00:00Z", out.append, m)
    assert col.run(state.Deadline(0), ["canadabuys_awards"])["records_added"] == 2
    assert host.calls[-3]["ims"] == "Sun, 15 Nov 2026 10:30:12 GMT"
    assert storage.connect(ucfg).execute("SELECT value_cad, amendment_number FROM ca_canadabuys_awards WHERE reference_number "
                                         "= 'cb-1' ORDER BY first_seen_utc, amendment_number").fetchall() == [
        (1250000.5, "000"), (1400000.0, "001")]
    # Unchanged file: the site answers 304 and nothing is read or stored.
    col = canada.CanadaCollector(ucfg, f, "2026-11-17T23:00:00Z", out.append, m)
    assert col.run(state.Deadline(0), ["canadabuys_awards"])["records_added"] == 0


def test_contract_history_other_layout_and_standardized_name(ucfg):
    ucfg.settings["backfill"] = {"start_date": "2026-01-01"}
    name = f"{canada.fiscal_year(date.today())}-contractHistory-contratsOctroyes.csv"
    rows = [award("ch-1", "1234567 Ontario Inc.", "2026-06-01", 5e6, std="Calian Ltd."),
            award("ch-2", "Nobody Corp", "2026-06-02", 1.0)]
    host = Files({name: ("x", csv_bytes(HISTORY_COLS, rows))})
    m = matching.Matcher(ucfg, log=lambda x: None)
    col = canada.CanadaCollector(ucfg, Fetcher(ucfg, session=host, sleep=lambda s: None), "2026-11-15T23:00:00Z", lambda x: None, m)
    assert col.run(state.Deadline(0), ["contract_history"])["records_added"] == 1
    got = storage.connect(ucfg).execute("SELECT c.vendor_name, c.vendor_standardized_name, c.procurement_number, c.award_status, "
                                        "mt.matched_field FROM ca_contract_history c JOIN matches mt ON mt.record_id = "
                                        "c.source_record_id").fetchall()
    assert got == [("1234567 Ontario Inc.", "Calian Ltd.", "PW-23-0001", "Active", "vendor_standardized_name")]


def test_proactive_contracts_grants_layout_change_and_rematch(ucfg, monkeypatch):
    ucfg.settings["backfill"] = {"start_date": "2019-01-01"}
    org = "National Defence | Défense nationale"
    pc = [dict(zip(PROACTIVE_COLS, ["C-2024-2025-Q1-7", "W1234", "CALIAN LTD", "", "", "2024-05-02", "0491", "Training",
                                    "Formation", "2024-05-02", "2025-05-01", "2500000.0", "2000000.0", "500000.0", "", "",
                                    "S", "R019", "CA", "A", "2024-2025-Q1", "dnd-mdn", org])),
          dict(zip(PROACTIVE_COLS, ["C-2", "", "Corner Store", "", "", "2024-05-02", "", "", "", "", "", "12000", "12000",
                                    "0", "", "", "G", "", "CA", "C", "2024-2025-Q1", "dnd-mdn", org]))]
    gr = [dict(zip(GRANT_COLS, ["G-1", "0", "", "C", "F", "123", "Kraken Robotic Systems Inc.", "", "CA", "NL", "Ocean fund",
                                "Fonds", "Sonar", "Sonar", "A1", "3000000", "2023-04-01", "2026-03-31", "desc", "desc fr",
                                "334511", "dfo-mpo", "Fisheries and Oceans Canada | Pêches et Océans Canada"]))]
    host = Files({"contracts.csv": ("a", csv_bytes(PROACTIVE_COLS, pc)), "grants.csv": ("b", csv_bytes(GRANT_COLS, gr))})
    real = Fetcher.__init__
    monkeypatch.setattr(Fetcher, "__init__", lambda self, cfg, **kw: real(self, cfg, session=host, sleep=lambda s: None, **kw))
    out = []
    args = type("A", (), {"sources": "proactive_contracts,grants", "max_minutes": None})()
    r = pipeline_canada.run(ucfg, args, log=out.append, run_ts="2026-11-15T23:00:00Z")
    assert r["records_added"] == 1                                              # Kraken is not in the map yet
    con = storage.connect(ucfg)
    assert con.execute("SELECT vendor_name, value_cad, original_value_cad, amendment_value_cad, department_en, department_fr, "
                       "reporting_period, instrument_type, published_date FROM ca_proactive_contracts").fetchall() == [
        ("CALIAN LTD", 2500000.0, 2000000.0, 500000.0, "National Defence", "Défense nationale", "2024-2025-Q1", "A", None)]
    report = (ucfg.reports / "canada" / "unmatched" / "unmatched_recipients.md").read_text()
    assert "| Kraken Robotic Systems Inc. | 1 | 3,000,000 | 2023-04-01 |" in report and "Corner Store" in report
    # Approve Kraken, rematch from the cached files (no downloads).
    n_calls = len(host.calls)
    write_map(ucfg, [r"CA,\bCalian\b,CGY,TSX,,,,", r"CA,\bKraken Robotic,PNG,TSXV,,,,"])
    assert matching.run_rematch(ucfg, None, log=lambda x: None, run_ts="2026-11-16T00:00:00Z")["records_added"] == 1
    assert len(host.calls) == n_calls
    assert storage.connect(ucfg).execute("SELECT recipient_legal_name, value_cad, program_en, department_en, naics FROM ca_grants"
                                         ).fetchall() == [("Kraken Robotic Systems Inc.", 3000000.0, "Ocean fund",
                                                           "Fisheries and Oceans Canada", "334511")]
    # A file whose vendor column disappeared is reported, not silently read as empty.
    (ucfg.raw_cache / "ca_proactive_contracts" / "contracts.csv.gz").write_bytes(gzip.compress(b"a,b\r\n1,2\r\n"))
    col = canada.CanadaCollector(ucfg, None, "x", out.append, matching.Matcher(ucfg, log=lambda x: None))
    assert col.process_file("proactive_contracts", "contracts.csv") == 0 and "LAYOUT CHANGED" in col.notes[0]


def test_download_failure_keeps_the_old_copy(ucfg, tmp_path):
    f = Fetcher(ucfg, session=Files({"a.csv": ("x", b"col\r\n1\r\n")}), sleep=lambda s: None)
    dest = tmp_path / "a.csv.gz"
    assert f.download("https://canadabuys.canada.ca/opendata/pub/a.csv", "t", dest).status == 200
    assert gzip.decompress(dest.read_bytes()) == b"col\r\n1\r\n"
    assert f.download("https://canadabuys.canada.ca/opendata/pub/missing.csv", "t", dest).status == 404
    assert gzip.decompress(dest.read_bytes()) == b"col\r\n1\r\n" and not list(tmp_path.glob("*.tmp"))
