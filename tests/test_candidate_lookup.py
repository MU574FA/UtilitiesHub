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
