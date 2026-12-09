"""Comprehensive tests for DocPacker automatic document recognition and 'Process folder now'."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from unittest import mock

import pytest

from utilshub.core import aidocs, mrz
from utilshub.core.doctypes import DocType, default_doctypes, explain_doctype, score_doctype
from utilshub.core.readers import DocInfo
from utilshub.core.rules import Rule, evaluate_rule


TYPES = [DocType.from_dict(d) for d in default_doctypes()]


def _legacy_doctypes() -> list[DocType]:
    """Minimal doctypes matching older saved settings.json configs (fewer signals, no ai_hint)."""
    return [
        DocType("passport", "Passport copy", signals=[
            Rule("Passport words", "keyword", "passport, passeport, date of birth, nationality, surname, given names",
                 match="contains"),
            Rule("MRZ start", "regex", r"P<[A-Z]{3}", ignore_case=False, compact=True),
            Rule("MRZ filler", "regex", r"[A-Z0-9<]{20,}<<", ignore_case=False, compact=True),
            Rule("File name hints", "keyword", "passport, pp", scope="filename", match="prefix", weight=0.4),
        ], min_signals=2.0),
        DocType("photo", "Half-length photo", kinds=["image"], min_score=0.3, low_text_bonus=True, signals=[
            Rule("File name hints", "keyword", "photo, half, portrait, selfie, pic, img",
                 scope="filename", match="prefix", weight=0.4),
        ]),
        DocType("bank", "Bank account letter", signals=[
            Rule("Bank words", "keyword",
                 "iban, swift, account number, bank, confidential, account number and iban confirmation",
                 match="contains"),
            Rule("File name hints", "keyword", "bank, iban, account", scope="filename", match="prefix", weight=0.4),
        ], min_signals=3.0),
        DocType("medical", "Medical report", signals=[
            Rule("Medical words", "keyword", "igra, hiv, hcv, hbsag, medical report, laboratory", match="contains"),
            Rule("File name hints", "keyword", "medical, lab, report, health", scope="filename", match="prefix", weight=0.4),
        ], min_signals=2.0),
    ]


# --------------------------------------------------------------------------- rules & tokenization
def test_filename_tokenization_underscores_camelcase_digits():
    r_pp = Rule("fn", "keyword", "passport, pp", scope="filename", match="prefix", weight=0.4)
    r_bank = Rule("fn", "keyword", "bank, iban, account", scope="filename", match="prefix", weight=0.4)
    r_med = Rule("fn", "keyword", "medical, lab, report, health", scope="filename", match="prefix", weight=0.4)

    assert evaluate_rule(r_pp, "", "john_passport_2026.pdf").hit
    assert evaluate_rule(r_pp, "", "PP_Ali.jpg").hit
    assert evaluate_rule(r_bank, "", "AhmedBankLetter.pdf").hit
    assert evaluate_rule(r_med, "", "01_medical_report.pdf").hit


def test_multiline_keywords_and_arabic_folding():
    r = Rule("kw", "keyword", "date of birth, account number, تقرير طبي, جواز سفر, كشف حساب", match="contains")
    assert evaluate_rule(r, "Date\nof  Birth: 1990-01-01").values == ["date of birth"]
    assert evaluate_rule(r, "Account\nNumber: 12345").values == ["account number"]
    # Arabic alef / ta marbuta / diacritics variants
    assert evaluate_rule(r, "تَقْرِيرٌ طِبِّيٌّ شامل").values == ["تقرير طبي"]
    assert evaluate_rule(r, "صورة جواز سفر").values == ["جواز سفر"]
    assert evaluate_rule(r, "كشف حساب بنكي").values == ["كشف حساب"]


def test_short_acronym_false_positive_protection():
    med = next(t for t in TYPES if t.id == "medical")
    archive_doc = DocInfo("/tmp/archive.pdf", "pdf", text="Document archive for immigration and migration records.")
    assert score_doctype(med, archive_doc, "archive.pdf") == 0.0

    real_med = DocInfo("/tmp/report.pdf", "pdf", text="HIV-1: Non-reactive\n(HCV): Negative\nIGRA-TB: Negative")
    assert score_doctype(med, real_med, "report.pdf") >= 0.8


def test_ocr_confusable_tolerance():
    pp = next(t for t in TYPES if t.id == "passport")
    med = next(t for t in TYPES if t.id == "medical")
    noisy_pp = DocInfo("/tmp/scan.pdf", "pdf", text="PASSP0RT\nNATI0NALITY: UGA\nSURNAME: DOE")
    assert score_doctype(pp, noisy_pp, "scan.pdf") >= pp.min_score

    noisy_med = DocInfo("/tmp/lab.pdf", "pdf", text="MED1CAL REP0RT\nLAB0RATORY RESULTS\nHIV: Negative")
    assert score_doctype(med, noisy_med, "lab.pdf") >= med.min_score


# --------------------------------------------------------------------------- domain & anti-confusion
@pytest.mark.parametrize("types_fn", [lambda: TYPES, _legacy_doctypes])
def test_medical_with_passport_headers_beats_passport(types_fn):
    types = types_fn()
    txt = (
        "CENTRAL DIAGNOSTIC LABORATORY\n"
        "Applicant Name: JOHN DOE\n"
        "Passport No: A12345678\n"
        "Date of Birth: 1992-05-14\n"
        "Nationality: Ugandan\n"
        "Hepatitis B Surface Antigen: Non-Reactive\n"
        "Hepatitis C: Negative\n"
        "QuantiFERON-TB Gold: Negative\n"
        "Medically Fit for Employment\n"
    )
    info = DocInfo("/tmp/scan01.pdf", "pdf", text=txt)
    tid, score, reason = aidocs.rules_recognise_detail(types, info, "scan01.pdf", 0.8)
    assert tid == "medical", (tid, score, reason)
    assert score >= 0.8
    assert reason


@pytest.mark.parametrize("types_fn", [lambda: TYPES, _legacy_doctypes])
def test_non_iban_bank_letter_recognised(types_fn):
    types = types_fn()
    txt = (
        "Equity Bank Uganda Limited\n"
        "Branch: Kampala Main\n"
        "Account Holder: John Doe\n"
        "Account No: 1002345678\n"
        "BIC: EQBLUGKA\n"
        "This letter serves as bank confirmation of the above account details.\n"
    )
    info = DocInfo("/tmp/doc_22.pdf", "pdf", text=txt)
    tid, score, _reason = aidocs.rules_recognise_detail(types, info, "doc_22.pdf", 0.8)
    assert tid == "bank", (tid, score)
    assert score >= 0.7


def test_passport_with_valid_mrz_beats_generic_overlaps():
    txt = (
        "REPUBLIC OF UGANDA\nPASSPORT\nSurname: DOE\nGiven Names: JOHN\n"
        "P<UGADOE<<JOHN<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<\n"
        "B1234567<9UGA9001015M3001018<<<<<<<<<<<<<<00\n"
    )
    # Check digit sanity: use a guaranteed valid MRZ or partial MRZ + bio fields
    assert mrz.looks_like_passport(txt)
    info = DocInfo("/tmp/scan.pdf", "pdf", text=txt)
    tid, score, reason = aidocs.rules_recognise_detail(TYPES, info, "scan.pdf", 0.8)
    assert tid == "passport"
    assert score >= 0.9
    assert "MRZ" in reason


def test_mrz_guillemet_and_surname_fallback():
    txt = "P«UGADOE««JOHN<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<\nB1234567<9UGA9001015M3001018<<<<<<<<<<<<<<00"
    assert mrz.looks_like_passport(txt)
    sn, src = mrz.extract_surname(txt)
    assert sn == "DOE" and src == "MRZ"


def test_photo_vs_whatsapp_document_image():
    photo_type = next(t for t in TYPES if t.id == "photo")
    # High-text image named IMG-20261201-WA0001.jpg is a document photo, NOT a portrait photo
    doc_photo = DocInfo(
        "/tmp/IMG-20261201-WA0001.jpg", "image", w=1200, h=1600,
        text=(
            "Account number and IBAN confirmation. Dear Customer, please find below your active bank account "
            "details and branch routing information as requested by your employer for payroll processing purposes. "
            "Issued by the branch manager on 12 November 2026 with official bank stamp and signature."
        ),
    )
    assert score_doctype(photo_type, doc_photo, "IMG-20261201-WA0001.jpg") < photo_type.min_score

    # Portrait image with OCR symbol noise still scores as photo
    portrait = DocInfo("/tmp/portrait.jpg", "image", w=600, h=800, text="| . ' _ ~ 1 ! 2")
    assert score_doctype(photo_type, portrait, "portrait.jpg") >= 0.5


def test_taken_penalty_prefers_untaken_but_allows_multiples():
    # Two types tie or near-tie: untaken wins; when only one valid type exists, already-taken still assigns
    info = DocInfo("/tmp/doc.pdf", "pdf", text="Account number and IBAN confirmation SWIFT bank confidential IBAN GB82WEST12345698765432")
    tid1, s1 = aidocs.rules_recognise(TYPES, info, "doc.pdf", 0.8, taken=frozenset())
    tid2, s2 = aidocs.rules_recognise(TYPES, info, "doc.pdf", 0.8, taken=frozenset({"bank"}))
    assert tid1 == "bank" and tid2 == "bank"
    assert s1 == s2 == 1.0

    # Custom tie scenario: two types both match at 0.8; untaken must win
    t1 = DocType("t1", "Type 1", signals=[Rule("k", "keyword", "alpha, beta")], min_signals=1.0)
    t2 = DocType("t2", "Type 2", signals=[Rule("k", "keyword", "alpha, gamma")], min_signals=1.0)
    tie_info = DocInfo("/tmp/tie.pdf", "pdf", text="alpha")
    assert aidocs.rules_recognise([t1, t2], tie_info, "tie.pdf", 0.8, taken=frozenset({"t1"}))[0] == "t2"
    assert aidocs.rules_recognise([t1, t2], tie_info, "tie.pdf", 0.8, taken=frozenset({"t2"}))[0] == "t1"


def test_batch_order_assigns_unambiguous_first():
    t1 = DocType("t1", "Type 1", signals=[Rule("k", "keyword", "alpha, beta")], min_signals=1.0)
    t2 = DocType("t2", "Type 2", signals=[Rule("k", "keyword", "alpha, gamma")], min_signals=1.0)
    # Listed in reverse order: ambiguous first, unambiguous t2 second
    ambig = DocInfo("/tmp/a.pdf", "pdf", text="alpha")
    clear_t2 = DocInfo("/tmp/b.pdf", "pdf", text="gamma")
    order = aidocs.batch_order([t1, t2], [("a", ambig, "a.pdf"), ("b", clear_t2, "b.pdf")], 0.8)
    assert order == ["b", "a"]

    # Assigning in batch_order lets clear_t2 claim t2, then ambig claims t1 instead of colliding on t2!
    by_k = {"a": ambig, "b": clear_t2}
    taken: set[str] = set()
    assigned: dict[str, str] = {}
    for k in order:
        tid, _s = aidocs.rules_recognise([t1, t2], by_k[k], f"{k}.pdf", 0.8, taken)
        assigned[k] = tid
        if tid:
            taken.add(tid)
    assert assigned == {"b": "t2", "a": "t1"}


def test_multipage_split_medical_with_passport_ref_and_passport():
    pages = [
        "MEDICAL FITNESS REPORT\nPassport No: B1234567\nDate of Birth: 1990-01-01\n"
        "Nationality: Kenyan\nIGRA: Negative\nHIV: Negative\nHCV: Negative\nHBsAg: Negative\nLaboratory",
        "PASSPORT\nSurname: DOE\nGiven Names: JANE\n"
        "P<KENDOE<<JANE<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<\n"
        "B1234567<9KEN9001015F3001018<<<<<<<<<<<<<<00",
    ]
    multi = DocInfo("/tmp/bundle.pdf", "pdf", text="\n".join(pages), pages=2, page_texts=pages)
    groups = aidocs.detect_groups(TYPES, multi, 0.8)
    assert [g[0] for g in groups] == ["medical", "passport"]


# --------------------------------------------------------------------------- Process folder now & UI
def _make_app(tmp_path, monkeypatch):
    monkeypatch.setenv("UTILSHUB_HOME", str(tmp_path))
    try:
        from utilshub.app import App
        app = App()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")
    app.root.geometry("1100x650")
    app.root.update()
    return app


def _pump(app, cond, timeout: float = 10.0) -> bool:
    import time
    end = time.time() + timeout
    while time.time() < end:
        app.root.update()
        if cond():
            return True
        time.sleep(0.02)
    return False


def _write_pdf(path: Path, lines: list[str]) -> None:
    import pymupdf as fitz

    doc = fitz.open()
    pg = doc.new_page()
    for idx, line in enumerate(lines):
        pg.insert_text((50, 80 + 18 * idx), line, fontsize=11)
    doc.save(path)
    doc.close()


def test_process_folder_now_button_and_flow(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        in_dir = tmp_path / "docs input"
        in_dir.mkdir()
        (in_dir / "~$temp.pdf").write_bytes(b"ignore me")
        _write_pdf(
            in_dir / "bank_letter.pdf",
            [
                "Account number and IBAN confirmation",
                "IBAN GB82WEST12345698765432",
                "SWIFT: WESTGB2L",
                "Bank Confidential",
            ],
        )
        _write_pdf(
            in_dir / "medical.pdf",
            [
                "Medical report",
                "Passport No: A111222",
                "Date of Birth: 1990-01-01",
                "Nationality: Kenyan",
                "IGRA: Negative",
                "HIV: Negative",
                "HCV: Negative",
                "HBsAg: Negative",
                "Laboratory",
            ],
        )
        app.settings.set("docpacker.input_folder", str(in_dir), save=False)
        app.settings.set("docpacker.pre_organize", False, save=False)
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        app.root.update()

        # Verify toolbar has "Process folder now" button and command
        assert any(c.id == "docpacker.process_folder" for c in dp.commands())

        dp.process_folder()
        assert _pump(app, lambda: len(dp.entries) == 2 and not any(e.busy for e in dp.entries.values()))

        # Temp ~$ file ignored, types assigned properly, input folder name NOT put in Full name box
        assert all("~$temp.pdf" not in k for k in dp.entries)
        assert dp.name_var.get() == ""
        by_name = {Path(k).name: e for k, e in dp.entries.items()}
        assert by_name["bank_letter.pdf"].dtype == "bank"
        assert by_name["medical.pdf"].dtype == "medical"
        assert str(in_dir) in dp._import_dirs

        # Processing again notifies without duplicating
        notes: list[str] = []
        monkeypatch.setattr(app, "notify", lambda msg, kind="info": notes.append(msg))
        dp.process_folder()
        assert any("already loaded" in n for n in notes)

        # Selecting an entry shows auto-recognition reason in checks panel
        dp.table.tree.selection_set(by_name["medical.pdf"].key)
        dp._selected([by_name["medical.pdf"].key])
        labels = [dp.checks.item(iid, "values")[1] for iid in dp.checks.get_children()]
        assert "Auto-recognised" in labels
    finally:
        app.quit()


def test_process_folder_now_empty_and_unset(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        app.root.update()

        import utilshub.tools.docpacker as dp_mod
        infos: list[str] = []
        monkeypatch.setattr(dp_mod, "info_box", lambda parent, msg: infos.append(msg))

        # Unset input folder -> prompts user to choose; if chosen, saves and scans
        empty_dir = tmp_path / "empty_in"
        empty_dir.mkdir()
        monkeypatch.setattr(dp_mod, "confirm", lambda parent, msg: True)
        monkeypatch.setattr(dp_mod.filedialog, "askdirectory", lambda **kw: str(empty_dir))
        dp.process_folder()
        assert dp.get("input_folder") == str(empty_dir)
        assert any("No supported documents found" in m for m in infos)
    finally:
        app.quit()
