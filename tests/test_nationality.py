"""Tests for nationality normalization, multi-tier detection, core integration, and Web APIs."""
from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utilshub.core import visa as V  # noqa: E402
from utilshub.core import visa_files as VF  # noqa: E402
from utilshub.core import visa_io as IO  # noqa: E402
from utilshub.core.fields import ExtractContext, FieldEngine, default_cv_fields, parse_specs  # noqa: E402
from utilshub.core.mrz import parse_mrz, passport_summary  # noqa: E402
from utilshub.core.nationality import (  # noqa: E402
    KNOWN_NATIONALITIES,
    detect_nationalities,
    detect_nationality,
    detect_nationality_detailed,
    icao_to_nationality,
    normalize_nationality,
)
from utilshub.web import context as ctx_mod  # noqa: E402
from utilshub.web import server  # noqa: E402


def _json(port: int, method: str, path: str, token: str, json_body=None):
    hdrs = {"X-UtilsHub-Token": token}
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()
    return resp.status, data


@pytest.fixture
def web_srv(tmp_path, monkeypatch):
    home = tmp_path / "uh_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("UTILSHUB_HOME", str(home))
    ctx = ctx_mod.WebAppContext(home / "settings.json")
    srv = server.create_server(ctx=ctx, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield srv, ctx, port, tmp_path
    ctx.shutdown()
    srv.shutdown()
    srv.server_close()
    t.join(timeout=2.0)


# --------------------------------------------------------------------------- core unit tests
def test_icao_and_normalization():
    assert "Indian" in KNOWN_NATIONALITIES and "Nepalese" in KNOWN_NATIONALITIES
    assert icao_to_nationality("IND") == "Indian"
    assert icao_to_nationality("D<<") == "German"
    assert icao_to_nationality("D") == "German"
    assert icao_to_nationality("GBR") == "British"
    assert icao_to_nationality("GBD") == "British"
    assert icao_to_nationality("PSE") == "Palestinian"
    assert icao_to_nationality("UTO") == ""

    assert normalize_nationality("IND") == "Indian"
    assert normalize_nationality("India") == "Indian"
    assert normalize_nationality("Nepali") == "Nepalese"
    assert normalize_nationality("Srilankan") == "Sri Lankan"
    assert normalize_nationality("هندي") == "Indian"
    assert normalize_nationality("Indian  هندي") == "Indian"
    assert normalize_nationality("عراقي") == "Iraqi"
    assert normalize_nationality("United Arab Emirates") == "Emirati"
    assert normalize_nationality("Customlandian") == "Customlandian"


def test_detect_nationality_tiers_and_false_positive_guards():
    # Tier 1: MRZ line 2 nationality overrides line 1 issuing country when they differ
    # Issuing state = ARE, holder nationality = IND
    mrz_text = (
        "P<AREKUMAR<<RAJESH<<<<<<<<<<<<<<<<<<<<<<<<<<\n"
        "N123456789IND8805281M3001014<<<<<<<<<<<<<<00"
    )
    det_mrz = detect_nationality_detailed(mrz_text)
    assert det_mrz["nationality"] == "Indian"
    assert det_mrz["source"] == "mrz"
    assert det_mrz["confidence"] == "high"

    # Tier 2: Explicit labels (same line RTL, split line, Arabic)
    evisa_text = (
        "REPUBLIC OF IRAQ - MINISTRY OF INTERIOR - DIRECTORATE OF NATIONALITY\n"
        "RAJESH KUMAR  Full Name:\n"
        "Indian  هندي  الجنسيـــــــــة / Nationality:\n"
        "V7790175  Passport No.:"
    )
    det_label = detect_nationality_detailed(evisa_text)
    assert det_label["nationality"] == "Indian"
    assert det_label["source"] == "label"
    assert "Iraqi" not in det_label["candidates"]

    split_ar = "الاسم: علي حسن\nالجنسية:\nمصري\n"
    assert detect_nationality(split_ar) == "Egyptian"

    # Tier 3: Phrases
    assert detect_nationality("Senior Technician, Pakistani national seeking role.") == "Pakistani"
    assert detect_nationality("Place of Birth: Lahore, Pakistan") == "Pakistani"
    assert detect_nationality("Passport Holder: Bangladesh") == "Bangladeshi"

    # Tier 4: Weak text cues WITHOUT false positives on languages or e-Visa boilerplate
    lang_cv = (
        "John Smith\n"
        "Software Engineer\n"
        "Languages: English, Arabic, French, German, Hindi\n"
        "Skills: Python, SQL\n"
    )
    assert detect_nationality(lang_cv) == ""

    iraq_header_no_nat = (
        "REPUBLIC OF IRAQ - MINISTRY OF INTERIOR - IRAQ ELECTRONIC VISA\n"
        "جمهورية العراق - وزارة الداخلية - سمة دخول العراق\n"
        "Full Name: JOHN DOE\n"
    )
    assert detect_nationality(iraq_header_no_nat) == ""

    cv_with_address = "Ali Raza\nKarachi, Pakistan\nExperience: 5 years"
    assert detect_nationality(cv_with_address) == "Pakistani"


def test_mrz_and_passport_summary_nationality():
    t = (
        "P<INDSHARMA<<RAJESH<<<<<<<<<<<<<<<<<<<<<<<<<\n"
        "V7790175<1IND8805281M3001014<<<<<<<<<<<<<<<"
    )
    mz = parse_mrz(t)
    assert mz is not None
    assert mz["country"] == "IND"
    assert mz["nationality_code"] == "IND"
    assert mz["nationality"] == "Indian"

    ps = passport_summary(t)
    assert ps["nationality"] == "Indian"

    # Without MRZ, falls back to printed text
    no_mrz = "PASSPORT\nSurname: KHAN\nNationality: Pakistani\nDate of expiry: 10/10/2030"
    ps2 = passport_summary(no_mrz)
    assert ps2["mrz"] == "not found"
    assert ps2["nationality"] == "Pakistani"


def test_cv_field_engine_extracts_nationality():
    cv = (
        "Rajesh Kumar Sharma\n"
        "Mechanical Technician\n"
        "Nationality: Indian\n"
        "Phone: +91 98765 43210\n"
        "Email: rajesh@example.com\n"
        "Languages: English, Arabic, French\n"
    )
    ctx = ExtractContext(["cv", "resume"], ["technician"], ["llc"], [], 0.8)
    out = FieldEngine(parse_specs(default_cv_fields()), ctx).extract(cv)
    assert out["nationality"] == ["Indian"]


def test_visa_core_store_and_detect_person_nationality(tmp_path):
    st = V.Store(tmp_path / "visa_store")
    p1 = st.add(V.Person(name="Rajesh", passport_no="V1", notes="Indian national, Mumbai"))
    p2 = st.add(V.Person(name="Ali", passport_no="A1"))
    # Attach a text file as a passport/other doc for p2
    doc_path = st.new_doc_path(p2, "passport", ".txt")
    doc_path.write_text("PASSPORT\nNationality: Bangladeshi\nPassport No: A1\n", encoding="utf-8")
    st.add_doc(p2.id, "passport", doc_path, "scan.txt", [0])

    # Candidate sheet fallback for p3
    p3 = st.add(V.Person(name="Hassan Kareem", passport_no="H777"))
    sheet = tmp_path / "cands.csv"
    sheet.write_text("Name,Passport No,Nationality\nHassan Kareem,H777,عراقي\n", encoding="utf-8")
    from utilshub.core.candidate_lookup import SheetSource
    sources = [SheetSource(path=str(sheet), columns=["Name", "Passport No"])]

    r1 = V.detect_person_nationality(st.get(p1.id), st)
    assert r1["nationality"] == "Indian" and r1["source"] == "notes"

    r2 = V.detect_person_nationality(st.get(p2.id), st)
    assert r2["nationality"] == "Bangladeshi" and "passport document" in r2["source"]

    r3 = V.detect_person_nationality(st.get(p3.id), st, sheet_sources=sources)
    assert r3["nationality"] == "Iraqi" and r3["source"] == "candidate sheet"

    st.edit_many([p1.id], lambda q: setattr(q, "nationality", "Indian"), "set")
    st.edit_many([p2.id], lambda q: setattr(q, "nationality", "Bangladeshi"), "set")
    assert st.nationalities() == ["Bangladeshi", "Indian"]


def test_visa_io_normalizes_imported_nationality():
    recs = [
        {"Name": "A", "Nat": "IND"},
        {"Name": "B", "Nat": "هندي"},
        {"Name": "C", "Nat": "Nepali"},
    ]
    people, problems = IO.table_to_people(recs, {"name": "Name", "nationality": "Nat"})
    assert not problems
    assert [p.nationality for p in people] == ["Indian", "Indian", "Nepalese"]


# --------------------------------------------------------------------------- Web API tests
def test_web_cv_sorter_and_visa_nationality_apis(web_srv):
    srv, ctx, port, tmp_path = web_srv
    tok = srv.session_token

    # Even if saved cv_sorter.fields lacks nationality, cv_sorter.detect_nationality auto-adds it
    ctx.settings.set("cv_sorter.fields", [
        {"key": "name", "label": "Full name", "kind": "name", "enabled": True, "level": "required"},
        {"key": "email", "label": "Email", "kind": "email", "enabled": True, "level": "recommended"},
    ])
    dest_dir = tmp_path / "sorted_cvs"
    dest_dir.mkdir()
    ctx.settings.set("cv_sorter.dest_folder", str(dest_dir))

    cv_file = tmp_path / "sample_cv.txt"
    cv_file.write_text(
        "Amit Patel\n"
        "Site Engineer\n"
        "Nationality: Indian\n"
        "amit.patel@example.com\n"
        "Languages: English, Arabic\n",
        encoding="utf-8",
    )

    st, res = _json(port, "POST", "/api/tools/cv_sorter/add-files", tok, {"paths": [str(cv_file)]})
    assert st == 200 and res["queued"] == 1
    assert res["state"]["nationalities"] == ["Indian"]
    iid = res["items"][0]["iid"]
    assert res["items"][0]["nationality"] == "Indian"

    st, det = _json(port, "POST", f"/api/tools/cv_sorter/item/{iid}/detect-nationality", tok, {})
    assert st == 200 and det["nationality"] == "Indian" and det["source"] == "label"

    # Settings rule test endpoint works for built-in nationality kind
    st, rtest = _json(port, "POST", "/api/settings/rules/test", tok, {
        "sample": "Nationality: Pakistani\nLanguages: English",
        "field": {"key": "nationality", "label": "Nationality", "kind": "nationality", "multiple": False},
    })
    assert st == 200 and rtest["hit"] is True and rtest["values"] == ["Pakistani"]

    # Visa Tracker APIs: detect-nationality (by file, by ids, missing_only), state filter, from-passport
    pp_txt = tmp_path / "passport_scan.txt"
    pp_txt.write_text(
        "P<INDSHARMA<<RAJESH<<<<<<<<<<<<<<<<<<<<<<<<<\n"
        "V7790175<1IND8805281M3001014<<<<<<<<<<<<<<<",
        encoding="utf-8",
    )
    st, fp = _json(port, "POST", "/api/tools/visa/person/from-passport", tok, {"path": str(pp_txt)})
    assert st == 200 and fp["fields"]["nationality"] == "Indian"

    st, fdet = _json(port, "POST", "/api/tools/visa/detect-nationality", tok, {"path": str(pp_txt)})
    assert st == 200 and fdet["nationality"] == "Indian"

    # Add two people (one with notes, one already Indian)
    st, p_add1 = _json(port, "POST", "/api/tools/visa/person", tok, {
        "name": "Ravi Kumar", "passport_no": "R111", "nationality": "Indian",
    })
    assert st == 200
    st, p_add2 = _json(port, "POST", "/api/tools/visa/person", tok, {
        "name": "Bilal Khan", "passport_no": "B222", "notes": "Pakistani national from Lahore",
    })
    assert st == 200
    bilal_id = p_add2["person"]["id"]

    st, batch = _json(port, "POST", "/api/tools/visa/detect-nationality", tok, {
        "missing_only": True, "apply": True,
    })
    assert st == 200 and batch["updated"] == 1
    assert batch["results"][0]["id"] == bilal_id and batch["results"][0]["nationality"] == "Pakistani"

    # Filter state by nationality
    st, vs_all = _json(port, "GET", "/api/tools/visa/state", tok)
    assert st == 200 and "Indian" in vs_all["nationalities"] and "Pakistani" in vs_all["nationalities"]

    st, vs_pak = _json(port, "GET", "/api/tools/visa/state?nationality=Pakistani", tok)
    assert st == 200 and [p["name"] for p in vs_pak["people"]] == ["Bilal Khan"]
