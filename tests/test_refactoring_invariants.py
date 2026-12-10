"""Architectural, caching, concurrency, and test-seam regression checks for the refactored codebase."""
from __future__ import annotations

import ast
import datetime as dt
import importlib
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

UTILSHUB_DIR = ROOT / "utilshub"
TESTS_DIR = ROOT / "tests"


def _iter_py_files(base: Path) -> list[Path]:
    return sorted(p for p in base.rglob("*.py") if "__pycache__" not in p.parts)


# --------------------------------------------------------------------------- 1. AST & Layering Invariants
def test_layering_and_import_invariants():
    core_violations: list[tuple[str, int, str]] = []
    ui_violations: list[tuple[str, int, str]] = []
    fitz_violations: list[tuple[str, int, str]] = []
    dunder_logging: list[tuple[str, int]] = []

    for path in _iter_py_files(UTILSHUB_DIR) + _iter_py_files(TESTS_DIR):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        is_core = rel.startswith("utilshub/core/")
        is_ui = rel.startswith("utilshub/ui/")
        is_pdf_backend = rel == "utilshub/core/_pdf_backend.py"

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "__import__"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "logging"
                and rel.startswith("utilshub/")
            ):
                dunder_logging.append((rel, node.lineno))

            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    top = name.split(".")[0]
                    if is_core and (top == "tkinter" or name.startswith(("utilshub.ui", "utilshub.tools"))):
                        core_violations.append((rel, node.lineno, f"import {name}"))
                    if is_ui and name.startswith("utilshub.tools"):
                        ui_violations.append((rel, node.lineno, f"import {name}"))
                    if top == "fitz" and not is_pdf_backend:
                        fitz_violations.append((rel, node.lineno, f"import {name}"))

            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".")[0] if mod else ""
                lvl = node.level
                names = [a.name for a in node.names]
                if is_core:
                    if top == "tkinter" or mod.startswith(("utilshub.ui", "utilshub.tools")):
                        core_violations.append((rel, node.lineno, f"from {mod} import {names}"))
                    if lvl >= 2 and (
                        mod == "ui"
                        or mod.startswith("ui.")
                        or mod == "tools"
                        or mod.startswith("tools.")
                        or (not mod and any(n in ("ui", "tools") for n in names))
                    ):
                        core_violations.append((rel, node.lineno, f"from {'.' * lvl}{mod} import {names}"))
                if is_ui:
                    if mod.startswith("utilshub.tools"):
                        ui_violations.append((rel, node.lineno, f"from {mod} import {names}"))
                    if lvl >= 2 and (
                        mod == "tools"
                        or mod.startswith("tools.")
                        or (not mod and "tools" in names)
                    ):
                        ui_violations.append((rel, node.lineno, f"from {'.' * lvl}{mod} import {names}"))
                if top == "fitz" and not is_pdf_backend:
                    fitz_violations.append((rel, node.lineno, f"from {mod} import {names}"))

    assert core_violations == [], f"Forbidden imports in utilshub/core/: {core_violations}"
    assert ui_violations == [], f"Forbidden imports in utilshub/ui/: {ui_violations}"
    assert fitz_violations == [], f"Direct `fitz` imports outside _pdf_backend.py: {fitz_violations}"
    assert dunder_logging == [], f"Legacy __import__('logging') found: {dunder_logging}"


def test_no_unused_top_level_imports_in_refactored_modules():
    """Confirm previously flagged unused top-level imports remain absent (respecting __all__ and noqa: F401)."""
    checked_modules = [
        "utilshub/core/badges.py",
        "utilshub/core/candidate_profile.py",
        "utilshub/core/doctypes.py",
        "utilshub/core/ocr_search.py",
        "utilshub/tools/badge_extractor.py",
        "utilshub/tools/cv_sorter.py",
        "utilshub/tools/docpacker.py",
        "utilshub/tools/similarity_search.py",
        "utilshub/ui/visa_dialogs.py",
    ]
    # Facade re-exports in candidate_profile.py, ocr_search.py, and docpacker.py are intentional helper/API seams.
    allowed_reexports = {
        "utilshub/core/candidate_profile.py": {
            "ResolvedSource", "resolve_badge_folder", "resolve_cv_folder", "resolve_package_folder",
            "resolve_sheet_config", "resolve_sheet_configs", "resolve_visa_folder", "strip_template_root",
        },
        "utilshub/core/ocr_search.py": {
            "_char_4grams", "_cosine", "_doc_matches_exclude", "_DocVec", "_filter_corpus",
            "_fuzzy_line_match", "_fuzzy_page_scattered", "_make_snippet", "_passage_score",
            "_query_to_window_score", "_search_exact", "_search_fuzzy", "_search_semantic",
            "_token_set_ratio", "_word_ngrams", "_JUNK_FILES", "_SKIP_DIRS",
        },
        "utilshub/tools/docpacker.py": {"modal"},
    }

    findings: dict[str, list[str]] = {}
    for rel in checked_modules:
        path = ROOT / rel
        lines = path.read_text(encoding="utf-8").splitlines()
        tree = ast.parse("\n".join(lines), filename=str(path))
        all_exports: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                    all_exports.update(
                        el.value for el in node.value.elts if isinstance(el, ast.Constant) and isinstance(el.value, str)
                    )

        imported: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported[alias.asname or alias.name.split(".")[0]] = node.lineno
            elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
                for alias in node.names:
                    if alias.name != "*":
                        imported[alias.asname or alias.name] = node.lineno

        used: set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name):
                    used.add(sub.id)
                elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    for tok in sub.value.replace("[", " ").replace("]", " ").replace(",", " ").replace("|", " ").split():
                        used.add(tok)

        unused = []
        for sym, lineno in imported.items():
            if sym in used or sym in all_exports or sym in allowed_reexports.get(rel, set()):
                continue
            if "noqa: F401" in lines[lineno - 1]:
                continue
            unused.append(sym)
        if unused:
            findings[rel] = unused

    assert findings == {}, f"Unexpected unused top-level imports: {findings}"


# --------------------------------------------------------------------------- 2. FITZ_LOCK & Backend Identity
def test_fitz_lock_identity_and_reentrancy():
    from utilshub.core import (
        _pdf_backend,
        _printing_compose,
        arabic,
        cv_compare,
        imaging,
        office,
        pdfops,
        printing,
        readers,
        render,
        scanclean,
        similarity,
        visa_files,
    )
    from utilshub.tools import pdf_desk

    base_lock = imaging.FITZ_LOCK
    assert _pdf_backend.FITZ_LOCK is base_lock
    for mod in (scanclean, similarity, printing, _printing_compose, pdf_desk):
        assert mod.FITZ_LOCK is base_lock
    assert cv_compare._FITZ_LOCK is base_lock

    # Reentrant acquisition on the same thread must succeed
    with base_lock:
        with base_lock:
            pass

    # Mutual exclusion across threads must hold
    other_acquired: list[bool] = []

    def try_acquire() -> None:
        got = base_lock.acquire(blocking=False)
        other_acquired.append(got)
        if got:
            base_lock.release()

    with base_lock:
        t = threading.Thread(target=try_acquire)
        t.start()
        t.join(timeout=5)
    assert other_acquired == [False]

    for mod in (scanclean, readers, pdfops, render, similarity, printing, cv_compare, visa_files, arabic, office, _printing_compose):
        assert mod.fitz is _pdf_backend.fitz


# --------------------------------------------------------------------------- 3. Shared Workbook Caching & Concurrency
def test_sheets_book_cache_invalidation_lru_clear_and_concurrency(tmp_path):
    from utilshub.core import candidate_lookup as CL
    from utilshub.core import candidate_profile as CP
    from utilshub.core import sheets

    sheets.clear_book_cache()
    CL.clear_caches()
    CP.clear_caches()

    with pytest.raises(sheets.SheetError, match="The sheet was not found:"):
        sheets.load_book_cached(tmp_path / "missing.xlsx")

    c1 = tmp_path / "one.csv"
    c2 = tmp_path / "two.csv"
    c3 = tmp_path / "three.csv"
    c1.write_text("Full Name,Phone\nAlice Smith,1234567\n", encoding="utf-8")
    c2.write_text("Full Name,Phone\nBob Jones,2222222\n", encoding="utf-8")
    c3.write_text("Full Name,Phone\nCarol Lee,3333333\n", encoding="utf-8")

    b1 = sheets.load_book_cached(c1, max_entries=2)
    assert sheets.load_book_cached(c1, max_entries=2) is b1

    # Invalidate on size + mtime change
    c1.write_text("Full Name,Phone\nAlice Smith,1234567\nDave Kim,9999999\n", encoding="utf-8")
    b1_size = sheets.load_book_cached(c1, max_entries=2)
    assert b1_size is not b1
    assert len(b1_size.table().rows) == 2

    # Invalidate on same-size mtime change
    old_st = c1.stat()
    c1.write_text("Full Name,Phone\nAlice Smith,8888888\nDave Kim,9999999\n", encoding="utf-8")
    os.utime(c1, ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 1_000_000_000))
    b1_mtime = sheets.load_book_cached(c1, max_entries=2)
    assert b1_mtime is not b1_size
    assert b1_mtime.table().rows[0][1] == "8888888"

    # LRU eviction with max_entries=2
    sheets.clear_book_cache()
    x1 = sheets.load_book_cached(c1, max_entries=2)
    x2 = sheets.load_book_cached(c2, max_entries=2)
    assert sheets.load_book_cached(c1, max_entries=2) is x1  # refresh c1 -> c2 is LRU
    sheets.load_book_cached(c3, max_entries=2)
    assert sheets.load_book_cached(c1, max_entries=2) is x1
    assert sheets.load_book_cached(c2, max_entries=2) is not x2

    # clear_caches wiring
    CL.find_candidate(str(c1), "Alice Smith")
    assert len(sheets._BOOK_CACHE) > 0
    assert len(CL._cache) > 0
    CL.clear_caches()
    assert len(sheets._BOOK_CACHE) == 0
    assert len(CL._cache) == 0

    CP._cached_table(str(c1), "", 1)
    assert len(CP._TABLE_CACHE) > 0
    assert len(sheets._BOOK_CACHE) > 0
    CP.clear_caches()
    assert len(CP._TABLE_CACHE) == 0
    assert len(CP._DIR_CACHE) == 0
    assert len(sheets._BOOK_CACHE) == 0

    # Concurrent multi-threaded reads + cache clears
    files = [c1, c2, c3]

    def worker(i: int) -> bool:
        target = files[i % 3]
        book = sheets.load_book_cached(target, max_entries=2)
        assert book.names
        hits = CL.find_candidate(str(c1), "Alice")
        assert len(hits) >= 1
        tbl, _ = CP._cached_table(str(target), "", 1)
        assert tbl.rows
        if i % 20 == 0:
            CP.clear_caches()
        return True

    with ThreadPoolExecutor(max_workers=6) as ex:
        assert all(ex.map(worker, range(90)))


# --------------------------------------------------------------------------- 4. Printing, Workflow, OCR Search, Dates, Doctypes, Nationality
def test_printing_batch_monkeypatch_routing(tmp_path, monkeypatch):
    from utilshub.core import printing as P

    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    f1.write_text("Doc A", encoding="utf-8")
    f2.write_text("Doc B", encoding="utf-8")

    calls: list[str] = []
    sleeps: list[float] = []

    def fake_direct(pdf_path, settings, job_name="", copies=1, **kw):
        calls.append(job_name)
        return 1 * copies

    monkeypatch.setattr(P, "print_pdf_direct", fake_direct)
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    items = [P.PrintItem(path=f1, label="Ali"), P.PrintItem(path=f2, label="Sara")]
    s1 = P.print_batch(items, P.PrintSettings(printer="Fake", job_mode="combined"))
    assert s1.printed_files == 2 and len(calls) == 1 and sleeps == []

    calls.clear()
    sleeps.clear()
    s2 = P.print_batch(items, P.PrintSettings(printer="Fake", job_mode="combined", delay_seconds=0.4))
    assert s2.printed_files == 2 and len(calls) == 2 and sum(sleeps) > 0


def test_workflow_exports_and_minimal_run(tmp_path):
    from utilshub.core import workflow as WF

    assert len(WF.BRICKS) == 27
    assert len(WF.TEMPLATES) == 5
    b_exports = [name for name in dir(WF) if name.startswith("b_")]
    assert len(b_exports) == 27
    for brick_obj in WF.BRICKS.values():
        assert callable(brick_obj.run)
        assert hasattr(WF, brick_obj.run.__name__)
    assert sum(len(bricks) for _g, _t, _c, bricks in WF.bricks_by_group()) == 27

    f1 = tmp_path / "b.txt"
    f2 = tmp_path / "a.txt"
    f1.write_text("b", encoding="utf-8")
    f2.write_text("a", encoding="utf-8")
    wf = WF.Workflow(name="SortTest", steps=[WF.Step("given"), WF.Step("sort", {"by": "name"})])
    assert WF.check_workflow(wf) == {}
    rep = WF.run_workflow(wf, inputs=[f1, f2], preview=True)
    assert rep.ok is True
    assert [Path(p).name for p in rep.files] == ["a.txt", "b.txt"]


def test_ocr_search_reexports_and_roundtrip(tmp_path):
    from utilshub.core import ocr_search as OS
    from utilshub.core.ocr import OcrConfig
    from utilshub.core.readers import ReadOptions

    for sym in (
        "band_of", "norm_path", "OcrTextStore", "SearchOptions", "classify_files",
        "collect_search_files", "index_files", "search_documents", "search_by_documents",
        "find_highlight_spans", "format_doc_pages", "parse_query_and_excludes",
        "CorpusIndex", "SearchHit", "_search_exact", "_search_fuzzy", "_search_semantic",
    ):
        assert hasattr(OS, sym), f"Missing {sym} in utilshub.core.ocr_search"

    d1 = tmp_path / "eng.txt"
    d1.write_text("Electrical Engineer in Basra", encoding="utf-8")
    store = OS.OcrTextStore(tmp_path / "ocr.db")
    try:
        cfg = OcrConfig()
        plan = OS.classify_files(OS.collect_search_files([tmp_path], extensions=[".txt"]), store, OS.ocr_config_signature(cfg))
        docs = OS.index_files(plan.new_files, store, cfg, opts=ReadOptions(ocr=False))
        corpus = OS.CorpusIndex(docs)
        hits = OS.search_documents(docs, "Electrical Engineer", OS.SearchOptions(mode="exact"), index=corpus)
        assert len(hits) == 1 and hits[0].name == "eng.txt"
    finally:
        store.close()


def test_dates_doctypes_and_nationality_edge_cases():
    from utilshub.core import dates, doctypes, nationality as NAT
    from utilshub.core.readers import DocInfo

    today = dt.date(2026, 4, 6)  # Monday
    assert dates.extract_date_candidates("") == []
    assert dates.extract_date_candidates("20260229", today=today) == []
    assert dates.extract_date_candidates("20240229", today=today)[0].date == dt.date(2024, 2, 29)
    assert dates.extract_date_candidates("next monday", today=today)[0].date == dt.date(2026, 4, 13)

    # Phone number +20 must not be misread as "+20 days"
    cands = dates.extract_date_candidates("Call +20 100 123 4567 or \u200f١٥/٠٥/٢٠٢٦", today=today)
    isos = {c.iso for c in cands}
    assert "2026-05-15" in isos
    assert "2026-04-26" not in isos

    pp_dt = next(doctypes.DocType.from_dict(d) for d in doctypes.default_doctypes() if d["id"] == "passport")
    assert doctypes.explain_doctype(pp_dt, DocInfo(path="e.pdf", kind="pdf", pages=1, text="")).score == 0.0
    pp_info = DocInfo(path="p.pdf", kind="pdf", pages=1, text="PASSPORT\nSurname: ALI\nP<IRQALI<<AHMED<<<<<\n")
    assert doctypes.explain_doctype(pp_dt, pp_info).score == pytest.approx(doctypes.score_doctype(pp_dt, pp_info))
    assert doctypes.run_check(doctypes.Check(type="missing_check"), pp_info, doctypes.CheckContext()) == ("skip", "unknown check")

    assert NAT.normalize_nationality("") == ""
    assert NAT.normalize_nationality("IRAQ") == "Iraqi"
    assert NAT.detect_nationality_detailed("")["nationality"] == ""
    assert NAT.detect_nationality_detailed("الجنسية: عراقي")["nationality"] == "Iraqi"
    assert NAT.detect_nationality_from_documents([])["nationality"] == ""


# --------------------------------------------------------------------------- 5. Jobs Destroyed-Root & Spec Seam Presence
def test_jobs_destroyed_root_tclerror_and_runtime_error():
    from utilshub.core import jobs

    class TclError(Exception):
        pass

    class DestroyedRoot:
        def __init__(self, exc_cls: type[Exception]) -> None:
            self.exc_cls = exc_cls
            self.calls = 0

        def after(self, _ms: int, _fn) -> None:
            self.calls += 1
            raise self.exc_cls("application has been destroyed")

    for exc_cls in (TclError, RuntimeError, OSError, AttributeError):
        root = DestroyedRoot(exc_cls)
        bridge = jobs.UiBridge(root, interval_ms=10)
        assert root.calls == 1
        runner = jobs.JobRunner(bridge, max_workers=1)
        job = jobs.Job(id=777_000, title="probe", status="done")
        runner.jobs[job.id] = job
        runner._progress_cbs[job.id] = lambda _j: None
        runner._cleanup(job.id)
        assert job.id not in runner.jobs
        assert job.id not in runner._progress_cbs
        runner.shutdown()


def test_refactored_public_and_seam_exports_present():
    expected = {
        "utilshub.core.sheets": ["load_book", "load_book_cached", "clear_book_cache", "digits_only"],
        "utilshub.core.candidate_lookup": [
            "clear_caches", "_load_book_cached", "_load_tab_table", "_resolve_search_cols",
            "_resolve_sheets", "_row_fields", "norm_passport", "score_cell_value", "resolve_tool_sheet_sources",
        ],
        "utilshub.core.candidate_profile": [
            "clear_caches", "ResolvedSource", "SheetConfig", "CandidateSources",
            "resolve_sources", "search_sheet", "find_candidate_files",
        ],
        "utilshub.ui.fetch_dropdown": ["BaseFetchDropdown"],
        "utilshub.ui.date_fetch": ["DateFetchDropdown"],
        "utilshub.ui.nationality_fetch": ["NationalityFetchDropdown"],
        "utilshub.ui.widgets": ["init_sashes", "set_tab_label", "safe_after_cancel"],
        "utilshub.ui.candidate_sheets_ui": ["_build_sheet_source_dialog", "SheetSourceDialog"],
        "utilshub.ui.print_dialog": ["load_print_settings", "save_print_settings", "PrintDialog", "PageViewer"],
        "utilshub.ui.visa_dialogs": [
            "ThumbGrid", "PagePreview", "modal", "confirm", "info", "error", "ask_text",
            "PersonDialog", "PagePicker", "VisaPdfImportDialog", "ImportDialog", "TemplateDialog",
        ],
        "utilshub.tools.docpacker": ["PageViewer", "read_document", "supported_extensions", "DocPacker", "Entry", "UNASSIGNED", "detect_groups"],
        "utilshub.tools.cv_sorter": ["webbrowser", "PageViewer", "FieldForm", "assign_menu", "ReviewDialog", "CvSorter"],
        "utilshub.tools.similarity_search": ["PageViewer", "SimilaritySearch", "ChangedFilesDialog", "CacheManagerDialog"],
    }
    for mod_name, syms in expected.items():
        mod = importlib.import_module(mod_name)
        for sym in syms:
            assert hasattr(mod, sym), f"{mod_name} missing {sym}"


# --------------------------------------------------------------------------- 6. Gate 1/2 Regression Checks
def test_doctypes_cv2_without_cascade_classifier_resilience(tmp_path, monkeypatch):
    """OpenCV 5 headless / partial cv2 (no CascadeClassifier) must not abort image scoring or batch_order."""
    from types import SimpleNamespace

    from PIL import Image

    from utilshub.core import aidocs, doctypes
    from utilshub.core.readers import DocInfo

    img_path = tmp_path / "photo.png"
    Image.new("RGB", (200, 250), (235, 235, 235)).save(img_path)

    class FakeCv2Error(Exception):
        pass

    fake_cv2 = SimpleNamespace(
        COLOR_RGB2GRAY=6,
        cvtColor=lambda arr, code: arr,
        error=FakeCv2Error,
        data=SimpleNamespace(),  # intentionally lacks haarcascades and cv2 lacks CascadeClassifier
    )
    fake_np = SimpleNamespace(asarray=lambda im: im)

    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)
    monkeypatch.setitem(sys.modules, "numpy", fake_np)
    doctypes._FACE_CACHE.clear()

    img_info = DocInfo(path=str(img_path), kind="image", pages=1, text="", w=200, h=250, hash="cv2_headless_img")
    pdf_info = DocInfo(
        path=str(tmp_path / "passport.pdf"),
        kind="pdf",
        pages=1,
        text="PASSPORT\nSurname: ALI\nNationality: IRAQ\nP<IRQALI<<AHMED<<<<<<<<\n",
    )

    assert doctypes._detect_photo_face(img_info) is None

    dts = [doctypes.DocType.from_dict(d) for d in doctypes.default_doctypes()]
    photo_dt = next((d for d in dts if d.low_text_bonus), dts[0])
    detail = doctypes.explain_doctype(photo_dt, img_info, filename="photo.png")
    assert detail.score >= 0.0

    ordered = aidocs.batch_order(
        dts,
        [("img", img_info, "photo.png"), ("pdf", pdf_info, "passport.pdf")],
        threshold=0.8,
    )
    assert ordered == ["pdf", "img"]


def test_candidate_profile_type_hints_resolve():
    """Runtime typing.get_type_hints must resolve all annotations on candidate_profile helpers."""
    import typing

    from utilshub.core import candidate_profile as CP

    for fn in (CP._table_column_groups, CP._prepare_sheet_query, CP._score_sheet_row):
        hints = typing.get_type_hints(fn)
        assert "return" in hints


def test_tool_candidate_sheet_config_and_fallback_chains(tmp_path):
    """Tool.candidate_sheet_config() returns exact 4-tuples and honors per-tool fallback chains."""
    from types import SimpleNamespace

    from utilshub.core.settings import Settings
    from utilshub.options import all_shared_opts
    from utilshub.tools.badge_extractor import BadgeExtractor
    from utilshub.tools.candidate_lookup import CandidateLookup
    from utilshub.tools.cv_sorter import CvSorter
    from utilshub.tools.docpacker import DocPacker
    from utilshub.tools.visa_tracker import VisaTracker

    settings = Settings(tmp_path / "settings.json")
    settings.register(all_shared_opts())
    for cls in (CvSorter, DocPacker, VisaTracker, BadgeExtractor, CandidateLookup):
        settings.register(cls.options())

    fake_app = SimpleNamespace(settings=settings, root=SimpleNamespace(after=lambda *_a, **_k: None))
    tools = {cls.id: cls(fake_app) for cls in (CvSorter, DocPacker, VisaTracker, BadgeExtractor, CandidateLookup)}

    # Unconfigured tools return the exact empty 4-tuple
    for tool in tools.values():
        assert tool.candidate_sheet_config() == ("", "", "", 1)

    # Create real CSVs so existing-file preference and fallback chains can be verified deterministically
    dp_csv = tmp_path / "docpacker.csv"
    cl_csv = tmp_path / "lookup.csv"
    be_csv = tmp_path / "badge.csv"
    dp_csv.write_text("Name\nAli\n", encoding="utf-8")
    cl_csv.write_text("Name\nSara\n", encoding="utf-8")
    be_csv.write_text("Name\nOmar\n", encoding="utf-8")

    # Configure Candidate Lookup first; DocPacker/VisaTracker/CvSorter/BadgeExtractor fall back to it
    settings.set("candidate_lookup.info_sheet", str(cl_csv))
    settings.set("candidate_lookup.info_tab", "TabA, TabB")
    settings.set("candidate_lookup.info_name_column", "Full Name")
    settings.set("candidate_lookup.info_header_row", 2)

    assert tools["candidate_lookup"].candidate_sheet_config() == (str(cl_csv), "TabA, TabB", "Full Name", 2)
    assert tools["docpacker"].candidate_sheet_config() == (str(cl_csv), "TabA, TabB", "Full Name", 2)
    assert tools["visa"].candidate_sheet_config() == (str(cl_csv), "TabA, TabB", "Full Name", 2)
    assert tools["cv_sorter"].candidate_sheet_config() == (str(cl_csv), "TabA, TabB", "Full Name", 2)
    assert tools["badge_extractor"].candidate_sheet_config() == (str(cl_csv), "TabA, TabB", "Full Name", 2)

    # Configure DocPacker; VisaTracker/CvSorter/BadgeExtractor prefer DocPacker, while CandidateLookup keeps its own cl_csv
    settings.set("docpacker.info_sheet", str(dp_csv))
    settings.set("docpacker.info_tab", "*")
    settings.set("docpacker.info_name_column", "Candidate")
    settings.set("docpacker.info_header_row", 3)

    assert tools["docpacker"].candidate_sheet_config() == (str(dp_csv), "*", "Candidate", 3)
    assert tools["visa"].candidate_sheet_config() == (str(dp_csv), "*", "Candidate", 3)
    assert tools["cv_sorter"].candidate_sheet_config() == (str(dp_csv), "*", "Candidate", 3)
    assert tools["candidate_lookup"].candidate_sheet_config() == (str(cl_csv), "TabA, TabB", "Full Name", 2)
    assert tools["badge_extractor"].candidate_sheet_config() == (str(dp_csv), "*", "Candidate", 3)

    # Clearing CandidateLookup's own override causes it to fall back to DocPacker
    settings.set("candidate_lookup.info_sheet", "")
    assert tools["candidate_lookup"].candidate_sheet_config() == (str(dp_csv), "*", "Candidate", 3)

    # Restore CandidateLookup; BadgeExtractor honors use_docpacker_sheet_fallback=False by skipping DocPacker
    settings.set("candidate_lookup.info_sheet", str(cl_csv))
    settings.set("badge_extractor.use_docpacker_sheet_fallback", False)
    assert tools["badge_extractor"].candidate_sheet_config() == (str(cl_csv), "TabA, TabB", "Full Name", 2)

    # Own override on BadgeExtractor uses info_search_column and wins over fallbacks
    settings.set("badge_extractor.info_sheet", str(be_csv))
    settings.set("badge_extractor.info_tab", "Badges")
    settings.set("badge_extractor.info_search_column", "Arabic Name, English Name")
    settings.set("badge_extractor.info_header_row", 4)
    assert tools["badge_extractor"].candidate_sheet_config() == (
        str(be_csv), "Badges", "Arabic Name, English Name", 4
    )


def test_call_time_monkeypatch_propagation(tmp_path, monkeypatch):
    """Monkeypatches on facade modules (vd.*, dp.*, cs.*) take effect inside split helper submodules."""
    from types import SimpleNamespace

    from utilshub.tools import _cv_review, _docpacker_helpers, cv_sorter as cs, docpacker as dp
    from utilshub.ui import _visa_common, _visa_import, _visa_person, _visa_picker, visa_dialogs as vd

    # 1. vd.* -> _visa_*
    assert _visa_common._vd() is vd
    vd_errors: list[str] = []
    vd_modals: list[str] = []

    class _ModalSentinel(RuntimeError):
        pass

    def fake_vd_error(_parent, msg, *a, **k):
        vd_errors.append(msg)

    def fake_vd_modal(_parent, title, *a, **k):
        vd_modals.append(title)
        raise _ModalSentinel(title)

    monkeypatch.setattr(vd, "error", fake_vd_error)
    monkeypatch.setattr(vd, "modal", fake_vd_modal)

    fake_visa_tool = SimpleNamespace(frame=None, app=SimpleNamespace(), _defaults=lambda: {})
    dlg = _visa_import.ImportDialog(fake_visa_tool, str(tmp_path / "missing.xlsx"), lambda *_: None)
    assert dlg.win is None and len(vd_errors) == 1

    from utilshub.core import visa as V

    for factory in (
        lambda: _visa_import.KindDialog(fake_visa_tool, "scan.pdf", lambda _k: None),
        lambda: _visa_import.VisaPdfImportDialog(fake_visa_tool, str(tmp_path / "visas.pdf"), lambda *_: None),
        lambda: _visa_person.PersonDialog(fake_visa_tool, None, lambda _p: True),
        lambda: _visa_picker.PagePicker(fake_visa_tool, V.Person(name="Ali"), "visa", str(tmp_path / "scan.pdf"), lambda _r: None),
    ):
        with pytest.raises(_ModalSentinel):
            factory()
    assert len(vd_modals) == 4

    # 2. dp.* -> _docpacker_helpers
    assert _docpacker_helpers._dp() is dp
    dp_confirms: list[str] = []
    dp_infos: list[str] = []
    dp_errors: list[str] = []
    monkeypatch.setattr(dp, "confirm", lambda _p, msg, *a, **k: (dp_confirms.append(msg), False)[1])
    monkeypatch.setattr(dp, "info_box", lambda _p, msg, *a, **k: dp_infos.append(msg))
    monkeypatch.setattr(dp, "error", lambda _p, msg, *a, **k: dp_errors.append(msg))
    monkeypatch.setattr(dp, "supported_extensions", lambda: [".pdf"])

    empty_dir = tmp_path / "empty_in"
    empty_dir.mkdir()
    dp_vals = {"input_folder": "", "recursive": False}
    fake_dp_tool = SimpleNamespace(
        frame=None,
        get=lambda k: dp_vals.get(k, ""),
        table=SimpleNamespace(selection=lambda: []),
        entries={"item1": SimpleNamespace(busy=False, path="bad.pdf", name="bad.pdf")},
        app=SimpleNamespace(renderer=SimpleNamespace(page_count=lambda _p: (_ for _ in ()).throw(OSError("unreadable")))),
    )
    _docpacker_helpers.run_process_folder(fake_dp_tool)
    assert len(dp_confirms) == 1
    dp_vals["input_folder"] = str(empty_dir)
    _docpacker_helpers.run_process_folder(fake_dp_tool)
    assert len(dp_infos) == 1
    _docpacker_helpers.run_edit_pages(fake_dp_tool, "item1")
    assert len(dp_errors) == 1 and "unreadable" in dp_errors[0]

    # 3. cs.* -> _cv_review
    assert _cv_review._cv() is cs
    opened_urls: list[str] = []
    cs_infos: list[str] = []
    monkeypatch.setattr(cs, "webbrowser", SimpleNamespace(open=lambda url: opened_urls.append(url)))
    monkeypatch.setattr(cs, "info", lambda _p, msg, *a, **k: cs_infos.append(msg))

    fake_rev_empty = SimpleNamespace(
        item=SimpleNamespace(),
        _first_field_value=lambda _k, _kind: "",
        app=SimpleNamespace(settings=SimpleNamespace(get=lambda _k, d="": d)),
    )
    _cv_review.ReviewDialog.search_whatsapp(fake_rev_empty)
    assert len(cs_infos) == 1 and opened_urls == []

    fake_rev_phone = SimpleNamespace(
        item=SimpleNamespace(),
        _first_field_value=lambda _k, _kind: "+9647701234567",
        app=SimpleNamespace(settings=SimpleNamespace(get=lambda _k, d="": d)),
    )
    _cv_review.ReviewDialog.search_whatsapp(fake_rev_phone)
    assert opened_urls == ["https://wa.me/9647701234567"]
