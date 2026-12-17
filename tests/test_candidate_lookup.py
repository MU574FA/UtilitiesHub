"""Unit, path-resolution, and headless UI smoke tests for Candidate Lookup."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import openpyxl
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utilshub import app as appmod  # noqa: E402
from utilshub.core import badges as B  # noqa: E402
from utilshub.core import candidate_lookup as CL  # noqa: E402
from utilshub.core import candidate_profile as CP  # noqa: E402
from utilshub.core.fileops import Journal  # noqa: E402
from utilshub.core.settings import Settings  # noqa: E402
from utilshub.options import all_shared_opts  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_caches():
    CP.clear_caches()
    yield
    CP.clear_caches()


def _make_settings(tmp_path: Path) -> Settings:
    s = Settings(tmp_path / "settings.json", autosave=False)
    s.register(all_shared_opts())
    s.register(appmod.STATE_OPTS)
    for cls in appmod.discover_tool_classes():
        s.register(cls.options())
    return s


def test_strip_template_root():
    assert CP.strip_template_root("") == ""
    assert CP.strip_template_root("C:/Archive/{interviewer}/{name} - {job_title}") == str(Path("C:/Archive"))
    assert CP.strip_template_root("/tmp/docs/{name}/") == str(Path("/tmp/docs"))
    assert CP.strip_template_root("/tmp/plain") == str(Path("/tmp/plain"))


def test_resolve_sources_defaults_and_overrides(tmp_path):
    s = _make_settings(tmp_path)
    archive = tmp_path / "CVs Archive"
    docs = archive / "Documents"
    badges = archive / "Badges"
    archive.mkdir()
    docs.mkdir()
    badges.mkdir()

    missing_sheet = tmp_path / "missing.xlsx"
    real_sheet = tmp_path / "real.xlsx"
    openpyxl.Workbook().save(real_sheet)

    # DocPacker points to a missing sheet, BadgeExtractor points to an existing sheet -> existing wins
    s.set("docpacker.info_sheet", str(missing_sheet))
    s.set("badge_extractor.info_sheet", str(real_sheet))
    s.set("badge_extractor.info_tab", "TabA")
    s.set("badge_extractor.info_search_column", "Full Name")
    s.set("badge_extractor.info_header_row", 2)

    # CV Sorter template root -> archive; omit docpacker/badge output to test subfolder auto-detection
    s.set("cv_sorter.dest_folder", f"{archive}/{{interviewer}}/{{name}}")

    src = CP.resolve_sources(s)
    assert src.sheet.path == str(real_sheet)
    assert src.sheet.tab == "TabA"
    assert src.sheet.name_column == "Full Name"
    assert src.sheet.header_row == 2
    assert src.sheet.source == "Badge Extractor sheet"
    assert src.sheet.exists is True

    assert src.cv_folder.path == str(archive)
    assert src.cv_folder.source == "CV Sorter output"
    assert src.package_folder.path == str(docs)
    assert src.package_folder.source == "Auto-detected under CVs folder"
    assert src.badge_folder.path == str(badges)
    assert src.badge_folder.source == "Auto-detected under CVs folder"

    # Explicit tool outputs take precedence over subfolder heuristics
    custom_docs = tmp_path / "DocsOut"
    custom_badges = tmp_path / "BadgesOut"
    custom_docs.mkdir()
    custom_badges.mkdir()
    s.set("docpacker.output_folder", str(custom_docs))
    s.set("badge_extractor.output_folder", str(custom_badges))
    src2 = CP.resolve_sources(s)
    assert src2.package_folder.path == str(custom_docs)
    assert src2.package_folder.source == "Doc Packer output"
    assert src2.badge_folder.path == str(custom_badges)
    assert src2.badge_folder.source == "Badge Extractor output"

    # Explicit candidate_lookup overrides beat everything
    override_cv = tmp_path / "OverrideCVs"
    override_cv.mkdir()
    s.set("candidate_lookup.cv_folder", str(override_cv))
    s.set("candidate_lookup.info_sheet", str(missing_sheet))
    src3 = CP.resolve_sources(s)
    assert src3.cv_folder.path == str(override_cv)
    assert src3.cv_folder.is_override is True
    assert src3.sheet.path == str(missing_sheet)
    assert src3.sheet.is_override is True


def test_search_sheet_matches_all_identifiers_and_wide_columns(tmp_path):
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Main"
    # Row 2 header with many trailing empty columns to simulate Excel exported wide sheets
    ws1.append(["Title Banner"])
    ws1.append(["Full Name", "Arabic Name", "Job Title", "Phone", "Email", "Passport No", "Badge ID"] + [None] * 250)
    ws1.append(["Firoj Khan", "فيروج خان الهندي", "General Worker", "+964 770 123 4567", "firoj@example.com", "P998877", "64847"])
    ws1.append(["Maseruka Dennis", "دينيس ماسيروكا", "Cleaner", "9647719998888", "dennis@example.com", "B554433", "64655"])

    ws2 = wb.create_sheet("ArchiveTab")
    ws2.append(["Full Name", "Job Title", "Phone", "Badge ID"])
    ws2.append(["Elijah N Nai", "Forklift", "9647720001111", "64650"])

    xlsx = tmp_path / "candidates.xlsx"
    wb.save(xlsx)

    cfg = CP.SheetConfig(str(xlsx), "Main", "Full Name", 2, "Test", False, True)

    # English fuzzy name
    h_name = CP.search_sheet(cfg, "Firoj Khan")
    assert h_name and h_name[0].candidate_name == "Firoj Khan"
    assert all(not k.startswith("Column ") for k, _v in h_name[0].fields)

    # Arabic query
    h_ar = CP.search_sheet(cfg, "فيروج خان")
    assert h_ar and h_ar[0].candidate_name == "Firoj Khan"

    # Phone digits
    h_phone = CP.search_sheet(cfg, "07719998888")
    assert h_phone and h_phone[0].candidate_name == "Maseruka Dennis"
    assert h_phone[0].matched_by == "phone"

    # Email
    h_mail = CP.search_sheet(cfg, "firoj@example.com")
    assert h_mail and h_mail[0].matched_by == "email"

    # Passport & badge no
    h_pp = CP.search_sheet(cfg, "B554433")
    assert h_pp and h_pp[0].candidate_name == "Maseruka Dennis" and h_pp[0].matched_by == "passport"
    h_bn = CP.search_sheet(cfg, "64847")
    assert h_bn and h_bn[0].candidate_name == "Firoj Khan" and h_bn[0].matched_by == "badge_no"

    # Cross-tab search
    assert CP.search_sheet(cfg, "Elijah Nai", all_tabs=False) == []
    h_tab2 = CP.search_sheet(cfg, "Elijah Nai", all_tabs=True)
    assert h_tab2 and h_tab2[0].tab == "ArchiveTab" and h_tab2[0].candidate_name == "Elijah N Nai"


def test_mixed_banner_headers_unnamed_data_cols_and_all_fields(tmp_path):
    """Tabs with a sparse section banner on row 1 + real headers on row 2 work alongside row-1-header tabs."""
    wb = openpyxl.Workbook()

    # Tab 1: sparse section banner on row 1, real headers on row 2, plus an unnamed email column (col 4)
    ws1 = wb.active
    ws1.title = "Raw Data"
    ws1.append(["Candidate Information", None, None, None, None, "Interview"])
    ws1.append(["Full Name", "Job Title", "Phone", None, "Date Received", "Ready", "Interviewer", "Notes"])
    ws1.append(["Kamadi Barugahare", "General Worker", "+966537868946", "kamadi@example.com", "2026-10-04", "Yes", "Ali Fareed", None])

    # Tab 2: section banner on row 1, row number col 0 + Full Name col 1 on row 2
    ws2 = wb.create_sheet("NO ANSWER")
    ws2.append(["Candidate Information", None, None, "Interview"])
    ws2.append(["N.", "Full Name", "Job Title", "Status", "Comment 1"])
    ws2.append([1, "MD Selim Reza", "Butcher", "On Hold", "wrong number"])

    # Tab 3: normal row-1 headers (no banner)
    ws3 = wb.create_sheet("Mr. Kash")
    ws3.append(["Name", "Position", "Interview date", "Notes"])
    ws3.append(["Suraj Upadhyay", "SAP Supervisor", "2026-12-06", "Waiting Interview"])
    ws3.append(["Second Person", "Technician", "2026-12-07", "Accepted"])

    xlsx = tmp_path / "collab_mixed.xlsx"
    wb.save(xlsx)

    # Configured with default header_row=1 and all_sheets=True (like docpacker.info_sources)
    cfg_r1 = CP.SheetConfig(str(xlsx), "", "", 1, "Test", False, True, columns=["Full Name", "Name"], all_sheets=True)

    # Raw Data: all populated columns including unnamed email column, plus all_fields including empty Notes
    hits_kamadi = CP.search_sheet(cfg_r1, "Kamadi Barugahare")
    assert len(hits_kamadi) == 1
    rec = hits_kamadi[0]
    assert rec.tab == "Raw Data"
    assert rec.matched_column == "Full Name"
    fdict = dict(rec.fields)
    assert fdict["Job Title"] == "General Worker"
    assert fdict["Phone"] == "+966537868946"
    assert fdict["Column 4"] == "kamadi@example.com"
    assert fdict["Interviewer"] == "Ali Fareed"
    assert "Notes" not in fdict
    assert dict(rec.all_fields)["Notes"] == ""
    assert len(rec.all_fields) == 8

    # Email lookup works even when the email column header cell is blank
    hits_email = CP.search_sheet(cfg_r1, "kamadi@example.com")
    assert len(hits_email) == 1 and hits_email[0].candidate_name == "Kamadi Barugahare"
    assert hits_email[0].matched_by == "email"

    # Phone lookup works on banner-header tab
    hits_phone = CP.search_sheet(cfg_r1, "966537868946")
    assert len(hits_phone) == 1 and hits_phone[0].candidate_name == "Kamadi Barugahare"
    assert hits_phone[0].matched_by == "phone"

    # NO ANSWER: Full Name is in column 1 (after N.) and is found with all columns
    hits_selim = CP.search_sheet(cfg_r1, "MD Selim Reza")
    assert len(hits_selim) == 1 and hits_selim[0].tab == "NO ANSWER"
    assert dict(hits_selim[0].fields)["Comment 1"] == "wrong number"

    # Mr. Kash: stays on row 1 headers
    hits_suraj = CP.search_sheet(cfg_r1, "Suraj Upadhyay")
    assert len(hits_suraj) == 1 and hits_suraj[0].tab == "Mr. Kash"
    assert dict(hits_suraj[0].fields)["Position"] == "SAP Supervisor"

    # Also verify header_row=2 falls back to row 1 on Mr. Kash when searching all tabs
    cfg_r2 = CP.SheetConfig(str(xlsx), "", "", 2, "Test", False, True, columns=["Full Name", "Name"], all_sheets=True)
    hits_suraj_r2 = CP.search_sheet(cfg_r2, "Suraj Upadhyay")
    assert len(hits_suraj_r2) == 1 and hits_suraj_r2[0].tab == "Mr. Kash"
    assert dict(hits_suraj_r2[0].fields)["Position"] == "SAP Supervisor"

    # Core find_candidate also detects banner headers
    cl_hits = CL.find_candidate(str(xlsx), "MD Selim Reza", sheet="*", name_column=["Full Name", "Name"])
    assert len(cl_hits) == 1 and cl_hits[0].sheet == "NO ANSWER"
    assert dict(cl_hits[0].fields)["Comment 1"] == "wrong number"


def test_file_discovery_exclusions_badges_packages_visa_and_export(tmp_path):
    s = _make_settings(tmp_path)
    archive = tmp_path / "CVs Archive"
    cv_dir = archive / "Ali Fareed" / "Firoj Khan - General Worker"
    docs_dir = archive / "Documents"
    badges_dir = archive / "Badges"
    dups_dir = archive / "_duplicates"
    visa_dir = tmp_path / "visa_data"
    for d in (cv_dir, docs_dir, badges_dir, dups_dir, visa_dir):
        d.mkdir(parents=True, exist_ok=True)

    cv_file = cv_dir / "Firoj Khan.pdf"
    cv_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
    (dups_dir / "Firoj Khan.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

    pkg_file = docs_dir / "Firoj Khan - package.pdf"
    pkg_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
    (docs_dir / "Firoj Khan - package.txt").write_text("report", encoding="utf-8")

    badge_file = badges_dir / "فيروج خان الهندي-Firoj Khan-64847-المجزر - عمال التنظيف.jpeg"
    Image.new("RGB", (100, 60), "white").save(badge_file)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Full Name", "Badge ID", "Passport No", "Phone"])
    ws.append(["Firoj Khan", "64847", "P888111", "9647700001111"])
    sheet_path = tmp_path / "people.xlsx"
    wb.save(sheet_path)

    (visa_dir / "people.json").write_text(json.dumps({
        "version": 1,
        "people": [{
            "id": "p1",
            "name": "Firoj Khan",
            "passport_no": "P888111",
            "visa_issue": "2026-11-10",
            "visa_days": 90,
            "status": "active",
            "ticket_status": "none",
        }],
    }), encoding="utf-8")

    s.set("cv_sorter.dest_folder", f"{archive}/{{interviewer}}/{{name}} - {{job_title}}")
    s.set("docpacker.output_folder", str(docs_dir))
    s.set("badge_extractor.output_folder", str(badges_dir))
    s.set("docpacker.info_sheet", str(sheet_path))
    s.set("visa.data_folder", str(visa_dir))

    profile = CP.lookup_candidate("Firoj Khan", s)
    assert len(profile.sheet_hits) == 1
    assert [m.path for m in profile.cvs] == [cv_file]
    assert [m.path for m in profile.packages] == [pkg_file]
    assert [m.path for m in profile.badges] == [badge_file]
    assert profile.badges[0].extra == "64847"
    assert len(profile.visa_hits) == 1 and profile.visa_hits[0].passport_no == "P888111"

    # Searching by badge number alone also resolves sheet + badge + CV (via sheet hit!)
    by_badge = CP.lookup_candidate("64847", s)
    assert by_badge.sheet_hits and by_badge.sheet_hits[0].candidate_name == "Firoj Khan"
    assert [m.path for m in by_badge.badges] == [badge_file]
    assert [m.path for m in by_badge.cvs] == [cv_file]

    # Export bundle records in Journal
    dest_root = tmp_path / "bundle_out"
    journal = Journal(tmp_path / "journal.jsonl")
    bundle_dir, written = CP.export_candidate_bundle(
        dest_root,
        "Firoj Khan",
        [("CV", cv_file), ("Package", pkg_file), ("Badge", badge_file)],
        profile.sheet_hits[0].fields,
        journal=journal,
    )
    assert bundle_dir == dest_root / "Firoj Khan"
    assert len(written) == 4
    assert (bundle_dir / "candidate_info.txt").is_file()
    assert len(journal.entries("candidate_lookup")) == 3


def test_inspect_workbook_and_union_columns(tmp_path):
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "TabA"
    ws1.append(["Banner Row"])
    ws1.append(["Full Name", "Agency Ref", "Phone"] + [None] * 250)
    ws1.append(["Ali Hassan", "AG-101", "9647701112222"])

    ws2 = wb.create_sheet("TabB")
    ws2.append(["Arabic Name", "Alt Name", "Passport No"])
    ws2.append(["علي حسن", "Ali H.", "P12345"])

    xlsx = tmp_path / "inspect.xlsx"
    wb.save(xlsx)

    tabs, cols_by_tab = CL.inspect_workbook(str(xlsx), header_row=2, all_sheets=True)
    assert tabs == ["TabA", "TabB"]
    assert cols_by_tab["TabA"] == ["Full Name", "Agency Ref", "Phone"]
    assert all(not c.startswith("Column ") for c in cols_by_tab["TabA"])
    assert CL.union_columns(cols_by_tab, ["TabA"]) == ["Full Name", "Agency Ref", "Phone"]

    tabs_r1, cols_r1 = CL.inspect_workbook(str(xlsx), header_row=1, all_sheets=True)
    assert tabs_r1 == ["TabA", "TabB"]
    assert cols_r1["TabB"] == ["Arabic Name", "Alt Name", "Passport No"]
    assert CL.union_columns(cols_r1) == ["Banner Row", "Arabic Name", "Alt Name", "Passport No"]

    csv_file = tmp_path / "people.csv"
    csv_file.write_text("Full Name,Email,Code\nSara Ali,sara@example.com,C-77\n", encoding="utf-8")
    csv_tabs, csv_cols = CL.inspect_workbook(str(csv_file), header_row=1, all_sheets=True)
    assert csv_tabs == ["people"]
    assert csv_cols["people"] == ["Full Name", "Email", "Code"]


def test_multi_file_sheet_and_column_lookup(tmp_path):
    wb1 = openpyxl.Workbook()
    s1 = wb1.active
    s1.title = "Batch1"
    s1.append(["Full Name", "Agency Ref", "Phone"])
    s1.append(["Firoj Khan", "A1-100", "9647701111111"])
    s2 = wb1.create_sheet("Batch2")
    s2.append(["Full Name", "Alt Name", "Agency Ref"])
    s2.append(["Zaid Karim", "Ali Hassan", "B2-774"])
    s3 = wb1.create_sheet("Excluded")
    s3.append(["Full Name", "Agency Ref"])
    s3.append(["Hidden Person", "X9-999"])
    p1 = tmp_path / "wb1.xlsx"
    wb1.save(p1)

    wb2 = openpyxl.Workbook()
    m1 = wb2.active
    m1.title = "Main"
    m1.append(["Candidate", "Arabic Name", "Badge ID", "Passport No"])
    m1.append(["Firoj Khan", "فيروج خان", "64847", "P778899"])
    m2 = wb2.create_sheet("Extra")
    m2.append(["Candidate", "Alt Name", "Passport No"])
    m2.append(["Tariq Omar", "Ali Hassan", "P556677"])
    p2 = tmp_path / "wb2.xlsx"
    wb2.save(p2)

    # Multi-sheet (excluding "Excluded") & multi-column in find_candidate
    hits_tabs = CL.find_candidate(
        str(p1),
        "B2-774",
        sheet=["Batch1", "Batch2"],
        name_column=["Full Name", "Agency Ref", "Alt Name"],
        threshold=0.75,
    )
    assert len(hits_tabs) == 1
    assert hits_tabs[0].sheet == "Batch2"
    assert hits_tabs[0].matched_column == "Agency Ref"
    assert hits_tabs[0].source_path == str(p1)
    assert CL.find_candidate(str(p1), "X9-999", sheet="Batch1, Batch2", name_column="Full Name, Agency Ref") == []
    assert len(CL.find_candidate(str(p1), "X9-999", sheet="*", name_column="Full Name, Agency Ref")) == 1

    # Multi-file lookup across SheetSources (including missing + disabled sources)
    missing = tmp_path / "missing.xlsx"
    sources = [
        CL.SheetSource(path=str(p1), sheets=["Batch1", "Batch2"], columns=["Full Name", "Alt Name", "Agency Ref"], label="File One"),
        CL.SheetSource(path=str(p2), all_sheets=True, columns=["Candidate", "Alt Name"], label="File Two"),
        CL.SheetSource(path=str(p1), sheets=["Excluded"], columns=["Agency Ref"], enabled=False, label="Disabled"),
        CL.SheetSource(path=str(missing), label="Missing File"),
    ]
    multi_hits, warnings = CL.find_candidate_in_sources(sources, "Ali Hassan", threshold=0.75, limit=10)
    assert len(multi_hits) == 2
    assert {h.source_path for h in multi_hits} == {str(p1), str(p2)}
    assert {h.source_label for h in multi_hits} == {"File One", "File Two"}
    assert {h.sheet for h in multi_hits} == {"Batch2", "Extra"}
    assert all(h.matched_column == "Alt Name" for h in multi_hits)
    assert len(warnings) == 1 and str(missing) in warnings[0]

    # Disabled source ("X9-999" only in Excluded) must not match
    dis_hits, _ = CL.find_candidate_in_sources(sources, "X9-999", threshold=0.75)
    assert dis_hits == []

    # match_candidate_in_sources
    m_hits, m_warn = CL.match_candidate_in_sources(sources, name="Firoj Khan", passport_no="P778899", threshold=0.55)
    assert len(m_hits) >= 2
    assert m_hits[0].source_path == str(p2) and m_hits[0].matched_by == "passport"
    assert any(h.source_path == str(p1) for h in m_hits)
    assert len(m_warn) == 1

    # CandidateProfile lookup_candidate across multi-file info_sources
    s = _make_settings(tmp_path)
    s.set("candidate_lookup.info_sources", [
        {"path": str(p1), "sheets": ["Batch1", "Batch2"], "columns": ["Full Name", "Alt Name", "Agency Ref"], "header_row": 1, "all_sheets": False, "enabled": True, "label": "Roster 1"},
        {"path": str(p2), "sheets": [], "columns": ["Candidate", "Alt Name"], "header_row": 1, "all_sheets": True, "enabled": True, "label": "Roster 2"},
        {"path": str(missing), "sheets": [], "columns": [], "header_row": 1, "all_sheets": False, "enabled": True, "label": "Missing"},
    ])
    profile = CP.lookup_candidate("Ali Hassan", s)
    assert len(profile.sheet_hits) == 2
    assert {r.source_path for r in profile.sheet_hits} == {str(p1), str(p2)}
    assert {r.tab for r in profile.sheet_hits} == {"Batch2", "Extra"}
    assert all(r.matched_column == "Alt Name" for r in profile.sheet_hits)
    assert len(profile.warnings) == 1

    # Badge Extractor multi-source lookup
    b_hits, b_warn = B.search_badge_candidates_multi(sources, en_name="Ali Hassan", search_by="en_name", threshold=0.60, limit=10)
    assert len(b_hits) == 2
    assert {m.source_path for m in b_hits} == {str(p1), str(p2)}
    assert {m.sheet for m in b_hits} == {"Batch2", "Extra"}
    assert all(m.matched_column == "Alt Name" for m in b_hits)
    assert len(b_warn) == 1


def test_resolve_tool_sheet_sources_dedup_and_disable(tmp_path):
    wb_a = tmp_path / "a.xlsx"
    wb_b = tmp_path / "b.xlsx"
    openpyxl.Workbook().save(wb_a)
    openpyxl.Workbook().save(wb_b)

    s = _make_settings(tmp_path)
    s.set("docpacker.info_sheet", str(wb_a))
    s.set("docpacker.info_tab", "Tab1, Tab2")
    s.set("docpacker.info_name_column", "Full Name, Alt Name")
    # Disabling wb_a in info_sources prevents silent fallback to legacy docpacker.info_sheet
    s.set("docpacker.info_sources", [
        {"path": str(wb_a), "sheets": [], "columns": [], "header_row": 1, "all_sheets": False, "enabled": False},
        {"path": str(wb_b), "sheets": ["Main"], "columns": ["Name"], "header_row": 1, "all_sheets": False, "enabled": True},
    ])
    resolved = CL.resolve_tool_sheet_sources(s, "docpacker")
    assert [r.path for r in resolved] == [str(wb_b)]

    # When wb_a is not in info_sources, both info_sources (wb_b) and legacy info_sheet (wb_a) are included
    s.set("docpacker.info_sources", [
        {"path": str(wb_b), "sheets": ["Main"], "columns": ["Name"], "header_row": 1, "all_sheets": False, "enabled": True},
    ])
    resolved2 = CL.resolve_tool_sheet_sources(s, "docpacker")
    assert [r.path for r in resolved2] == [str(wb_b), str(wb_a)]
    assert resolved2[1].sheets == ["Tab1", "Tab2"]
    assert resolved2[1].columns == ["Full Name", "Alt Name"]


def test_candidate_sheets_editor_and_settings_window(tmp_path):
    import tkinter as tk
    from utilshub.core import autocomplete as autocomplete_core
    from utilshub.options import shared_pages
    from utilshub.ui.candidate_sheets_ui import CandidateSheetsEditor
    from utilshub.ui.folders_panel import feature_path_keys
    from utilshub.ui.settings_ui import SettingsWindow
    from utilshub.ui.theme import ThemeManager

    class _MiniApp:
        sorted_tools = appmod.App.sorted_tools

        def __init__(self):
            self.tool_classes = appmod.discover_tool_classes()
            self.settings = _make_settings(tmp_path)
            self.autocomplete = autocomplete_core.create(self.settings, tmp_path / "learned.json")
            self.root = tk.Tk()
            self.root.withdraw()
            self.root.app = self
            self.theme = ThemeManager(self.root, self.settings)
            self.theme.apply()
            self.tools = {cls.id: cls(self) for cls in self.tool_classes}
            self.aliases = {}

        def settings_pages(self):
            pages = list(shared_pages())
            for cls in self.tool_classes:
                pages.extend(cls.pages())
            return sorted(pages, key=lambda p: p.order)

    wb1 = tmp_path / "s1.xlsx"
    wb2 = tmp_path / "s2.xlsx"
    wb_obj = openpyxl.Workbook()
    ws_obj = wb_obj.active
    ws_obj.title = "Sheet"
    ws_obj.append(["Full Name", "Phone", "Job Title", "Notes"])
    ws_obj.append(["Ali", "123", "Worker", "ok"])
    wb_obj.save(wb1)
    openpyxl.Workbook().save(wb2)

    app = _MiniApp()
    try:
        from utilshub.ui.candidate_sheets_ui import _build_sheet_source_dialog

        changes: list[list[dict]] = []
        ed = CandidateSheetsEditor(app.root, app, [], lambda recs: changes.append(recs))
        ed.add_record({"path": str(wb1), "sheets": ["Sheet"], "columns": ["Full Name"], "header_row": 1, "enabled": True})
        ed.add_record({"path": str(wb2), "sheets": [], "columns": [], "header_row": 2, "all_sheets": True, "enabled": True})
        assert len(ed.get()) == 2
        ed.tree.selection_set("0")
        ed.toggle_selected()
        assert ed.get()[0]["enabled"] is False
        ed.tree.selection_set("1")
        ed.move(-1)
        assert ed.get()[0]["path"] == str(wb2)
        ed.tree.selection_set("0")
        ed.duplicate()
        assert len(ed.get()) == 3
        assert len(changes) >= 4

        # Verify Add/Save and Cancel buttons fit visibly inside edit_sheet_source_dialog
        dlg, dlg_state = _build_sheet_source_dialog(
            app.root,
            app,
            {"path": str(wb1), "sheets": ["Sheet"], "columns": ["Full Name"], "header_row": 1, "enabled": True},
            new=True,
        )
        dlg.update()
        save_btn = dlg_state["save_btn"]
        cancel_btn = dlg_state["cancel_btn"]
        assert save_btn.cget("text") == "＋ Add source"
        assert save_btn.winfo_height() > 0 and cancel_btn.winfo_height() > 0
        assert save_btn.winfo_rooty() + save_btn.winfo_height() <= dlg.winfo_rooty() + dlg.winfo_height()
        dlg.destroy()

        # SettingsWindow renders candidate_sheets editor on candidate_lookup page and keeps info_sheet in Folders & paths
        keys = set(feature_path_keys(app))
        assert "candidate_lookup.info_sheet" in keys
        assert "candidate_lookup.info_sources" not in keys
        win = SettingsWindow.open(app, "candidate_lookup")
        app.root.update_idletasks()
        assert "candidate_lookup.info_sources" in {o.key for o in win._page_opts(next(p for p in app.settings_pages() if p.id == "candidate_lookup"))}
        win.destroy()
    finally:
        SettingsWindow._instance = None
        app.root.destroy()


def test_ui_smoke_candidate_lookup():
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "tests/ui_smoke/candidate_lookup.py"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "checks passed" in proc.stdout


def test_docpacker_candidate_info_popup_copy_selected_value_only(tmp_path):
    import tkinter as tk
    from tkinter import ttk
    from utilshub.ui.visa_dialogs import show_candidate_info_popup

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Candidates"
    ws.append(["Full Name", "Phone", "Job Title"])
    ws.append(["Kamadi Barugahare", "+966537868946", "General Worker"])
    xlsx = tmp_path / "people.xlsx"
    wb.save(xlsx)

    root = tk.Tk()
    root.withdraw()
    try:
        top = show_candidate_info_popup(
            root,
            app=None,
            name="Kamadi Barugahare",
            path=str(xlsx),
            settings_tool_id="docpacker",
        )
        assert top is not None
        top.update_idletasks()

        def _walk(widget):
            for ch in widget.winfo_children():
                yield ch
                yield from _walk(ch)

        tree = next(w for w in _walk(top) if isinstance(w, ttk.Treeview))
        copy_btn = next(
            w for w in _walk(top)
            if isinstance(w, ttk.Button) and str(w.cget("text")) == "Copy"
        )

        # Selecting the Phone row copies only the cell value (no "Phone: " prefix)
        phone_iid = next(iid for iid in tree.get_children() if tree.item(iid, "values")[0] == "Phone")
        tree.selection_set(phone_iid)
        copy_btn.invoke()
        assert top.clipboard_get() == "+966537868946"

        # With nothing selected, Copy copies the full Field: Value summary
        tree.selection_remove(tree.selection())
        copy_btn.invoke()
        full_clip = top.clipboard_get()
        assert "Full Name: Kamadi Barugahare" in full_clip
        assert "Phone: +966537868946" in full_clip

        top.destroy()
    finally:
        root.destroy()
