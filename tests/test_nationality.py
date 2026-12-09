"""Tests for nationality normalization, multi-tier detection, core integration, and desktop fetch/detection."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utilshub.core import visa as V  # noqa: E402
from utilshub.core import visa_io as IO  # noqa: E402
from utilshub.core.fields import ExtractContext, FieldEngine, default_cv_fields, parse_specs  # noqa: E402
from utilshub.core.mrz import parse_mrz, passport_summary  # noqa: E402
from utilshub.core.nationality import (  # noqa: E402
    KNOWN_NATIONALITIES,
    detect_nationality,
    detect_nationality_detailed,
    detect_nationality_from_documents,
    extract_nationality_candidates,
    fetch_nationality_from_sheets,
    icao_to_nationality,
    normalize_nationality,
)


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


# --------------------------------------------------------------------------- fetch & multi-doc detection tests
def test_extract_nationality_candidates_and_multi_doc_detection(tmp_path):
    from utilshub.core.candidate_lookup import SheetSource

    # Paste-to-fetch candidates from MRZ, bare ICAO code, bare country, Arabic, and WhatsApp snippet
    mrz_cands = extract_nationality_candidates(
        "P<INDSHARMA<<RAJESH<<<<<<<<<<<<<<<<<<<<<<<<<\n"
        "V7790175<1IND8805281M3001014<<<<<<<<<<<<<<<"
    )
    assert mrz_cands and mrz_cands[0].nationality == "Indian" and mrz_cands[0].source == "mrz"

    code_cands = extract_nationality_candidates("PHL")
    assert code_cands and code_cands[0].nationality == "Filipino" and code_cands[0].source == "code"

    country_cands = extract_nationality_candidates("India")
    assert country_cands and country_cands[0].nationality == "Indian"

    ar_cands = extract_nationality_candidates("الاسم علي - الجنسية: مصري")
    assert ar_cands and ar_cands[0].nationality == "Egyptian"

    wa_cands = extract_nationality_candidates("Hi, candidate is a Pakistani national joining on 20-May-2026")
    assert wa_cands and wa_cands[0].nationality == "Pakistani"

    # Multi-document detection prioritizes passport MRZ over weak CV mention
    docs = [
        ("CV", "Worked in Dubai, UAE\nExperience: 4 years", False),
        (
            "Passport",
            "P<NPLTHAPA<<BIKASH<<<<<<<<<<<<<<<<<<<<<<<<<<\n"
            "PA12345678NPL9001011M3001014<<<<<<<<<<<<<<00",
            True,
        ),
    ]
    det = detect_nationality_from_documents(docs)
    assert det["nationality"] == "Nepalese"
    assert "Passport" in det["source"] and "mrz" in det["source"]

    # Candidate-sheet fallback when documents have no nationality
    sheet = tmp_path / "candidates.csv"
    sheet.write_text("Full Name,Passport No,Nationality\nOmar Khalid,P998877,Jordanian\n", encoding="utf-8")
    sources = [SheetSource(path=str(sheet), columns=["Full Name", "Passport No"])]
    det_sheet = detect_nationality_from_documents(
        [("Letter", "Employment offer for Omar Khalid", False)],
        name="Omar Khalid",
        sheet_sources=sources,
    )
    assert det_sheet["nationality"] == "Jordanian"
    assert det_sheet["source"] == "candidate sheet"

    direct_sheet = fetch_nationality_from_sheets(sources, name="Omar Khalid")
    assert direct_sheet["nationality"] == "Jordanian"


def test_desktop_options_and_autocomplete_include_docpacker_nationality():
    from utilshub.core.autocomplete import builtin_fields
    from utilshub.tools.cv_sorter import CvSorter
    from utilshub.tools.docpacker import DocPacker

    dp_opt_keys = {o.key for o in DocPacker.options()}
    cv_opt_keys = {o.key for o in CvSorter.options()}
    assert "docpacker.detect_nationality" in dp_opt_keys
    assert "cv_sorter.detect_nationality" in cv_opt_keys

    ac_ids = {f.id for f in builtin_fields()}
    assert "docpacker.nationality" in ac_ids
    assert "cv_sorter.nationality" in ac_ids
