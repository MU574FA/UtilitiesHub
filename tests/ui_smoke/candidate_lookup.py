"""Headless UI logic smoke test for CandidateLookup (fake tkinter)."""
from __future__ import annotations

import json
import logging
import sys
import tempfile
from pathlib import Path

import openpyxl
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))
logging.disable(logging.CRITICAL)

import faketk  # noqa: E402
faketk.install()
faketk.Widget.winfo_rootx = lambda self: 0
faketk.Widget.winfo_rooty = lambda self: 0
faketk.Widget.winfo_width = lambda self: 1100
faketk.Widget.winfo_height = lambda self: 720
faketk.Widget.winfo_reqheight = lambda self: 300
import fakeapp  # noqa: E402
from utilshub.app import discover_tool_classes  # noqa: E402
from utilshub.core import candidate_profile as CP  # noqa: E402
from utilshub.tools.badge_extractor import BadgeExtractor  # noqa: E402
from utilshub.tools.candidate_lookup import CandidateLookup  # noqa: E402
from utilshub.tools.cv_sorter import CvSorter  # noqa: E402
from utilshub.tools.docpacker import DocPacker  # noqa: E402
from utilshub.tools.visa_tracker import VisaTracker  # noqa: E402
from utilshub.ui.folders_panel import feature_path_keys  # noqa: E402

results: list[tuple[str, bool]] = []


def check(name: str, cond: bool, extra: object = "") -> None:
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))


class _DummyRenderer:
    def page_sizes(self, path, max_pages=None):
        return [(600.0, 800.0)]

    def render(self, path, page, zoom=1.0, rotation=0, fix=None):
        return Image.new("RGB", (300, 400), "white")


CP.clear_caches()
tmp = Path(tempfile.mkdtemp())
app = fakeapp.FakeApp(tmp)
app.renderer = _DummyRenderer()
app.sorted_tools = lambda: list(app.tools.values())

for cls in (CvSorter, DocPacker, BadgeExtractor, VisaTracker, CandidateLookup):
    app.settings.register(cls.options())

tool = CandidateLookup(app)
app.tools[tool.id] = tool

# 1. Tool discovery & Folders & paths inclusion
discovered_ids = [c.id for c in discover_tool_classes()]
check("CandidateLookup is registered in discover_tool_classes", "candidate_lookup" in discovered_ids, discovered_ids)

keys = feature_path_keys(app)
check(
    "Folders & paths includes candidate_lookup keys",
    {"candidate_lookup.cv_folder", "candidate_lookup.package_folder", "candidate_lookup.badge_folder",
     "candidate_lookup.output_folder", "candidate_lookup.info_sheet"}.issubset(keys),
    keys,
)

# 2. Set up real-like archive layout + sheet + visa data
archive = tmp / "CVs Archive"
cv_person1 = archive / "Ali Fareed" / "Firoj Khan - General Worker"
cv_person2 = archive / "Ali Fareed" / "Firoz Khan - Cleaner"
docs_dir = archive / "Documents"
badges_dir = archive / "Badges"
visa_dir = tmp / "visa_tracker"
export_dir = tmp / "exported"
for d in (cv_person1, cv_person2, docs_dir, badges_dir, visa_dir, export_dir):
    d.mkdir(parents=True, exist_ok=True)

(cv_person1 / "Firoj Khan.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
(cv_person2 / "Firoz Khan.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
(docs_dir / "Firoj Khan - package.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
(docs_dir / "Firoj Khan - package.txt").write_text("report", encoding="utf-8")
(docs_dir / "Firoz Khan - package.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
Image.new("RGB", (200, 120), "white").save(badges_dir / "فيروج خان الهندي-Firoj Khan-64847-عمال التنظيف.jpeg")
Image.new("RGB", (200, 120), "white").save(badges_dir / "فيروز خان-Firoz Khan-64899-عمال التنظيف.jpeg")

wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Candidates"
ws.append(["Full Name", "Job Title", "Phone", "Badge ID", "Passport No", "Notes"])
ws.append(["Firoj Khan", "General Worker", "9647701234567", "64847", "P1234567", ""])
ws.append(["Firoz Khan", "Cleaner", "9647707654321", "64899", "P7654321", "Ready"])
sheet_path = tmp / "collab.xlsx"
wb.save(sheet_path)

(visa_dir / "people.json").write_text(json.dumps({
    "version": 1,
    "people": [{
        "id": "v1",
        "name": "Firoj Khan",
        "passport_no": "P1234567",
        "visa_issue": "2026-11-01",
        "visa_days": 90,
        "status": "active",
        "ticket_status": "booked",
    }],
}), encoding="utf-8")

app.settings.set("cv_sorter.dest_folder", f"{archive}/{{interviewer}}/{{name}} - {{job_title}}")
app.settings.set("docpacker.output_folder", str(docs_dir))
app.settings.set("badge_extractor.output_folder", str(badges_dir))
app.settings.set("docpacker.info_sheet", str(sheet_path))
app.settings.set("visa.data_folder", str(visa_dir))
app.settings.set("candidate_lookup.output_folder", str(export_dir))

# 3. Build UI and verify auto-resolved defaults
tool.ensure_built(app.root)
faketk.flush()
check("CandidateLookup builds cleanly", tool.built)

src = tool.resolved_sources()
check(
    "Auto-resolved paths match tool outputs",
    src.cv_folder.path == str(archive)
    and src.package_folder.path == str(docs_dir)
    and src.badge_folder.path == str(badges_dir)
    and src.sheet.path == str(sheet_path),
    src,
)
check("Source status label shows CV Sorter output", "CV Sorter output" in tool._source_labels["cv_folder"]._kw["text"])

# 4. Search candidate
tool.lookup("Firoj Khan")
faketk.flush()
check("Sheet matches populated", len(tool.cand_tree.get_children()) >= 1)
check(
    "Single-file lookup shows source › sheet in cand_tree and Fetched from in info_meta",
    "collab.xlsx › Candidates" in str(tool.cand_tree.item("cand_0", "values")[3])
    and "Fetched from:" in tool.info_meta_var.get(),
    (tool.cand_tree.item("cand_0", "values"), tool.info_meta_var.get()),
)
check("Info tree populated", len(tool.info_tree.get_children()) >= 4)
filled_count = len(tool.info_tree.get_children())
tool.show_empty_cols_var.set(True)
tool._refresh_info_rows()
all_count = len(tool.info_tree.get_children())
check("Show empty columns reveals blank sheet columns", all_count > filled_count, (filled_count, all_count))
tool.show_empty_cols_var.set(False)
tool._refresh_info_rows()
check("CV tree matched only CVs (not Documents/Badges)", len(tool.file_trees["cv"].get_children()) >= 1)
cv_names = [tool.file_trees["cv"].item(i, "values")[1] for i in tool.file_trees["cv"].get_children()]
check("CV tree excludes package & badge files", all("package" not in n and "64847" not in n for n in cv_names), cv_names)
check("Package tree matched package", len(tool.file_trees["package"].get_children()) >= 1)
check("Badge tree matched badge", len(tool.file_trees["badge"].get_children()) >= 1)
check("Visa label shows matched Visa Tracker status", "Waiting to arrive" in tool.visa_lbl._kw["text"], tool.visa_lbl._kw["text"])

# 5. Switch selected candidate row in cand_tree
if len(tool.cand_tree.get_children()) >= 2:
    tool.cand_tree.selection_set("cand_1")
    tool._on_candidate_selected()
    faketk.flush()
    info_vals = {tool.info_tree.item(i, "values")[0]: tool.info_tree.item(i, "values")[1] for i in tool.info_tree.get_children()}
    check("Selecting second candidate updates Info tab", info_vals.get("Full Name") == "Firoz Khan", info_vals)
    badge_names = [tool.file_trees["badge"].item(i, "values")[1] for i in tool.file_trees["badge"].get_children()]
    check("Selecting second candidate updates Badge matches", any("Firoz Khan" in n for n in badge_names), badge_names)

# 6. Export bundle (avoid OS file explorer launch during test)
import utilshub.tools.candidate_lookup as cl_mod  # noqa: E402
orig_open = cl_mod.open_path
cl_mod.open_path = lambda _p: None
try:
    tool.export_bundle()
finally:
    cl_mod.open_path = orig_open

bundle_dir = export_dir / "Firoz Khan"
check(
    "Export bundle copies files and candidate_info.txt",
    bundle_dir.is_dir() and (bundle_dir / "candidate_info.txt").is_file() and len(list(bundle_dir.iterdir())) >= 4,
    list(bundle_dir.iterdir()) if bundle_dir.is_dir() else "missing",
)

# 7. Multi-file, multi-sheet, multi-column dynamic lookup & CandidateSheetsEditor smoke
wb_extra = openpyxl.Workbook()
ew1 = wb_extra.active
ew1.title = "AgencyA"
ew1.append(["Candidate", "Agency Ref", "Phone"])
ew1.append(["Firoj Khan", "REF-771", "9647701234567"])
ew2 = wb_extra.create_sheet("AgencyB")
ew2.append(["Candidate", "Alt Name", "Agency Ref"])
ew2.append(["Nadia Ali", "Firoj Khan", "REF-882"])
extra_sheet_path = tmp / "extra_roster.xlsx"
wb_extra.save(extra_sheet_path)

app.settings.set("candidate_lookup.info_sources", [
    {
        "path": str(sheet_path),
        "sheets": ["Candidates"],
        "columns": ["Full Name"],
        "header_row": 1,
        "all_sheets": False,
        "enabled": True,
        "label": "Collab",
    },
    {
        "path": str(extra_sheet_path),
        "sheets": ["AgencyA", "AgencyB"],
        "columns": ["Candidate", "Alt Name", "Agency Ref"],
        "header_row": 1,
        "all_sheets": False,
        "enabled": True,
        "label": "Extra",
    },
])
CP.clear_caches()
tool._refresh_source_labels()
check(
    "Multi-file status label summarizes multiple Excel files",
    "2 files" in tool._source_labels["info_sheet"]._kw["text"],
    tool._source_labels["info_sheet"]._kw["text"],
)

tool.lookup("Firoj Khan")
faketk.flush()
cand_tabs = [tool.cand_tree.item(i, "values")[3] for i in tool.cand_tree.get_children()]
check(
    "Multi-file lookup shows hits from both workbooks with source › tab",
    any("Collab › Candidates" in t for t in cand_tabs) and any("Extra › AgencyA" in t for t in cand_tabs),
    cand_tabs,
)
check(
    "Info meta shows matched column and source",
    "Fetched from:" in tool.info_meta_var.get() and "Match" in tool.info_meta_var.get() and "[" in tool.info_meta_var.get(),
    tool.info_meta_var.get(),
)

tool.lookup("REF-882")
faketk.flush()
check(
    "Multi-column lookup matches custom Agency Ref column in second tab",
    len(tool.cand_tree.get_children()) >= 1 and "[Agency Ref]" in tool.info_meta_var.get(),
    tool.info_meta_var.get(),
)

from utilshub.ui.candidate_sheets_ui import CandidateSheetsEditor  # noqa: E402
ed = CandidateSheetsEditor(app.root, app, app.settings.get("candidate_lookup.info_sources"))
check("CandidateSheetsEditor builds cleanly under faketk", len(ed.get()) == 2)
ed.tree.selection_set("0")
ed.toggle_selected()
check("CandidateSheetsEditor toggles enabled state", ed.get()[0]["enabled"] is False)
ed.tree.selection_set("1")
ed.move(-1)
check("CandidateSheetsEditor reorders rows", ed.get()[0]["label"] == "Extra")

passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
sys.exit(0 if passed == len(results) else 1)
