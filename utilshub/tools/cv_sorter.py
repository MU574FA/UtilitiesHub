"""CV Sorter: watch a folder, read every CV, extract the fields, let you review (or auto-confirm) and file it.

Also exports the reusable `FieldForm` (editable extracted values + click-to-assign from the text) used by the
Screenshot tool, and `expand_paths`.
"""
from __future__ import annotations

import itertools
import re
import tkinter as tk
import webbrowser  # noqa: F401  (re-exported / resolved by _cv_review & tests)
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

from ..core import ocr
from ..core.badges import find_candidate_cvs
from ..core.cv_compare import CvSimilarity, StoredCvMatch, compare_cvs, sort_stored_matches
from ..core.fields import ExtractContext, FieldEngine, FieldSpec, default_cv_fields, parse_specs
from ..core.fileops import transfer
from ..core.fuzzy import name_score, prep_name
from ..core.history import HistoryLog
from ..core.nationality import fetch_nationality_from_sheets
from ..core.pdfops import rotate_image_file, rotate_pdf_pages
from ..core.readers import ReadOptions, read_document, supported_extensions
from ..core.registry import NameRegistry
from ..core.schema import Opt
from ..core.settings import data_dir
from ..core.system import open_path, reveal
from ..core.templates import base_values, render_clipboard, render_filename, render_folder
from ..core.textutil import parse_ext_list
from ..core.watcher import FolderWatcher
from ..ui.viewer import PageViewer  # noqa: F401  (re-exported / resolved by _cv_review)
from ..ui.widgets import DataTable, FolderEntry, Tooltip, confirm, copy_to_clipboard, error, info
from ._cv_review import FieldForm, ReviewDialog, assign_menu  # noqa: F401  (re-exported)
from .base import Command, Tool

DEFAULT_EXTS = "pdf, docx, doc, txt, jpg, jpeg, png"
_ids = itertools.count(1)


def default_cv_csv_columns() -> list[dict]:
    return [
        {"header": "Candidate Name", "value": "{name}", "enabled": True},
        {"header": "Nationality", "value": "{nationality}", "enabled": True},
        {"header": "Phone", "value": "{phone}", "enabled": True},
        {"header": "Email", "value": "{email}", "enabled": True},
        {"header": "Job Title", "value": "{job_title}", "enabled": True},
        {"header": "Company", "value": "{company}", "enabled": True},
        {"header": "Original File", "value": "{original_file}", "enabled": True},
        {"header": "Saved File", "value": "{saved_as}", "enabled": True},
        {"header": "Folder", "value": "{folder}", "enabled": True},
    ]


def expand_paths(paths, extensions) -> list[Path]:
    """Files as given + files inside dropped folders (recursive), filtered by extension."""
    exts = {e.lower() for e in extensions}
    out: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            out += sorted(f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in exts and not f.name.startswith(("~$", ".")))
        elif p.is_file():
            out.append(p)
    return out


def whatsapp_search_url(phone: str, default_cc: str = "") -> str:
    """Build a wa.me link for looking up/messaging `phone` on WhatsApp."""
    s = re.sub(r"[^\d+]", "", phone or "")
    if not s:
        return ""
    digits = re.sub(r"\D", "", s)
    if s.startswith("+"):
        pass
    elif digits.startswith("00"):
        digits = digits[2:]
    else:
        digits = digits.lstrip("0")
        cc = re.sub(r"\D", "", default_cc or "")
        if cc and digits and not digits.startswith(cc) and len(digits) <= 10:
            digits = cc + digits
    return f"https://wa.me/{digits}" if 7 <= len(digits) <= 15 else ""


# --------------------------------------------------------------------------- data
@dataclass
class Item:
    path: Path
    text: str = ""
    candidates: dict[str, list[str]] = field(default_factory=dict)
    status: str = "review"            # review | saved | skipped | error
    problems: list[str] = field(default_factory=list)
    registry: str = ""
    saved_as: str = ""
    rotations: dict[int, int] = field(default_factory=dict)
    fix: dict | None = None
    error: str = ""
    iid: str = ""
    auto: bool = False
    ai_fields: list[str] = field(default_factory=list)          # labels of fields the AI filled (check them!)
    conflicts: dict[str, list[str]] = field(default_factory=dict)  # label -> what the other method found (cross-check)
    stored_matches: list[StoredCvMatch] = field(default_factory=list)
    best_similarity: CvSimilarity | None = None


# --------------------------------------------------------------------------- the tool
class CvSorter(Tool):
    id = "cv_sorter"
    title = "CV Sorter"
    icon = "📄"
    order = 10
    input_path_key = "watch_folder"
    output_path_key = "dest_folder"
    sheet_prefix = "cv_sorter"
    sheet_col_key = "info_name_column"
    sheet_label = "CV Sorter sheet"
    sheet_fallbacks = (
        ("docpacker", "info_name_column", "DocPacker sheet"),
        ("candidate_lookup", "info_name_column", "Candidate Lookup sheet"),
        ("visa", "info_name_column", "Visa Tracker sheet"),
        ("badge_extractor", "info_search_column", "Badge Extractor sheet"),
    )
    description = "Watch a folder of CVs, extract name / contact / job fields, review and file them automatically."

    @classmethod
    def options(cls) -> list[Opt]:
        p = cls.id + "."
        return [
            Opt(p + "watch_folder", "", "Input / watch folder", "folder", section="Folders",
                help="Folder watched or processed by 'Process folder now', and default folder for 'Add files…'."),
            Opt(p + "dest_folder", "", "Output folder (save sorted CVs to)", "folder", section="Folders",
                help="Base path, optionally with {placeholders}: e.g. C:/Archive/{interviewer}/{name}  "
                     "— empty = a 'Sorted' folder inside the watched folder"),
            Opt(p + "extensions", DEFAULT_EXTS, "File types", "str", section="Files", help="e.g. pdf, docx, jpg"),
            Opt(p + "recursive", False, "Include sub-folders", "bool", section="Files"),
            Opt(p + "watch", False, "Watch the folder automatically", "bool", section="Automation",
                help="New files are read as soon as they finish copying"),
            Opt(p + "process_existing", False, "Also process files already in the folder when watching starts", "bool",
                section="Automation"),
            Opt(p + "auto_mode", "clean", "Auto-confirm", "choice", section="Automation",
                choices=[("off", "Never - I review every CV"), ("clean", "Only when all required fields are found and the name is new"),
                         ("always", "Always (save whatever was found)")]),
            Opt(p + "popup", True, "Open the review window when a CV needs attention", "bool", section="Automation"),
            Opt(p + "action", "move", "Filing", "choice", choices=[("move", "Move the file"), ("copy", "Copy (keep the original)")],
                section="Saving"),
            Opt(p + "conflict", "number", "If the name already exists", "choice", section="Saving",
                choices=[("number", "Add a number: name (2)"), ("overwrite", "Overwrite"), ("skip", "Skip")]),
            Opt(p + "name_template", "{name}", "New file name", "str", section="Saving",
                help="Placeholders: {name} {nationality} {email} {phone} {job_title} {company} {date} {original} ... plus filters {name|upper}"),
            Opt(p + "skip_folder", "", "Move skipped CVs to (optional)", "folder", section="Saving"),
            Opt(p + "folder_template", "", "Sub-folder inside the destination", "str", section="Saving",
                help="Any field, e.g. {nationality} or {job_title} or {company}/{year}. Folders are created as needed; empty = none."),
            Opt(p + "copy_format", "", "After saving, copy to the clipboard using format", "str", section="Saving",
                help="Name of one of the clipboard formats below (empty = off)"),
            Opt(p + "preview_position", "right", "Preview position", "choice", section="Review window",
                choices=[("right", "Beside the form"), ("bottom", "Below the form"), ("none", "No preview")]),
            Opt(p + "info_sources", [], "Candidate info sheets (multi-file, multi-sheet, multi-column)",
                "record", editor="candidate_sheets", section="Candidate info",
                help="Add multiple Excel/CSV files and choose which sheets and columns to search dynamically."),
            Opt(p + "info_sheet", "", "Candidates sheet (.xlsx / .csv)", "file", section="Candidate info",
                filetypes=[("Spreadsheets", "*.xlsx *.xlsm *.csv"), ("All", "*.*")],
                help="The 👤 button in the review window looks the candidate up in this sheet (empty = uses DocPacker's or Visa Tracker's sheet)."),
            Opt(p + "info_tab", "", "Tab name(s) (comma-separated, * = all, empty = first tab)", "str",
                section="Candidate info"),
            Opt(p + "info_name_column", "", "Column heading(s) to search (comma-separated, empty = auto)", "str",
                section="Candidate info"),
            Opt(p + "info_header_row", 1, "Row that holds the column headings", "int", min=1, max=50,
                section="Candidate info"),
            Opt(p + "detect_nationality", True, "Detect nationality automatically", "bool", section="Fields",
                help="Automatically extract candidate nationality from CVs even if not added manually to the fields list."),
            Opt(p + "fields", default_cv_fields(), "Fields to extract", "record", editor="fields", section="Fields",
                help="Toggle, reorder, set how necessary each field is, add your own keyword / regex fields."),
            Opt(p + "clipboard", [{"name": "Spreadsheet row", "template": r"{name}\t{email}\t{phone}\t{job_title}\t{company}"}],
                "Clipboard formats", "record", editor="clipboard", section="Copy formats"),
            Opt(p + "links", [], "Link templates", "record", editor="links", section="Copy formats"),
            Opt(p + "append_file", "", "Add results to this CSV file", "append", section="Output file",
                filetypes=[("CSV (opens in Excel)", "*.csv")],
                help="Pick a new name to create the file, or an existing .csv to add rows to it. Saved automatically when filing."),
            Opt(p + "csv_include_timestamp", False, "Include automatic timestamp column", "bool", section="Output file",
                help="Add an automatic 'timestamp' column as the very first column in the CSV file."),
            Opt(p + "csv_columns", default_cv_csv_columns(), "CSV columns & arrangement", "record", editor="csv_columns", section="Output file",
                help="Customize which columns get saved to the CSV file and their exact arrangement/order. Use ▲ and ▼ to reorder; uncheck to exclude."),
        ]

    def __init__(self, app) -> None:
        super().__init__(app)
        self.items: dict[str, Item] = {}
        self._seen: set[str] = set()
        self.watcher: FolderWatcher | None = None
        self.dialog: ReviewDialog | None = None
        self.history = HistoryLog(data_dir() / "cv_history.csv")
        self._registry: NameRegistry | None = None
        self._reg_key: tuple = ()
        self.counts = {"saved": 0, "skipped": 0, "auto": 0}
        app.settings.subscribe(self.id + ".watch", lambda k, v: self._watch_setting(v))

    # ------------------------------------------------------------------ helpers
    def specs(self) -> list[FieldSpec]:
        specs = parse_specs(self.get("fields") or [])
        if self.settings.get_bool("cv_sorter.detect_nationality", True):
            if not any(s.key == "nationality" or s.kind == "nationality" for s in specs):
                specs.append(FieldSpec("nationality", "Nationality", "nationality", multiple=False))
        return specs

    def extensions(self) -> list[str]:
        exts = parse_ext_list(self.get("extensions")) or parse_ext_list(DEFAULT_EXTS)
        return [e for e in exts if e in supported_extensions()] or exts

    def registry(self) -> NameRegistry:
        s = self.settings
        key = (s.get("match.names_list_path"), s.get_int("match.name_match_threshold", 85))
        if self._registry is None or key != self._reg_key:
            self._registry, self._reg_key = NameRegistry(key[0], key[1] / 100), key
        return self._registry

    def dest(self, fields: dict[str, list[str]] | None = None) -> Path | None:
        d = self.get("dest_folder")
        if d:
            # Resolve any {placeholders} in the path using the current CV's fields.
            # Placeholders that contain path separators (/) are allowed so that
            # e.g.  C:/Archive/{interviewer}/{name}  creates nested sub-folders.
            if re.search(r"\{[A-Za-z_]\w*", d) and fields is not None:
                vals = base_values(fields)
                from ..core.templates import FILTERS
                # Render; sanitize each segment but preserve the separators.
                def _safe_seg(m: re.Match) -> str:
                    key = m.group(1)
                    filters = [f.strip() for f in m.group(2).split("|") if f.strip()]
                    text = str(vals.get(key, ""))
                    for fn_name in filters:
                        fn = FILTERS.get(fn_name)
                        if fn:
                            text = fn(text)
                    from ..core.textutil import sanitize_filename
                    return sanitize_filename(text) if text else ""
                import re as _re
                _PH = _re.compile(r"\{\s*([A-Za-z_][\w]*)\s*((?:\|\s*[A-Za-z0-9_]+\s*)*)\}")
                resolved = _PH.sub(_safe_seg, d)
                # Collapse any double separators left by empty placeholders
                resolved = re.sub(r"[/\\]{2,}", "/", resolved).rstrip("/\\")
                return Path(resolved) if resolved else None
            return Path(d)
        w = self.get("watch_folder")
        return Path(w) / "Sorted" if w else None

    def in_dest(self, p: Path) -> bool:
        """True for a file that is already inside the destination (also when the destination has {placeholders}:
        then the fixed part in front of the first placeholder counts), so our own output is never read again."""
        d = (self.get("dest_folder") or "").strip()
        if d:
            fixed = re.split(r"\{", d, 1)[0]
            if "{" in d:
                fixed = re.sub(r"[^/\\]*$", "", fixed)                # keep whole folders only
            guard = Path(fixed) if fixed.strip() else None
        else:
            w = self.get("watch_folder")
            guard = Path(w) / "Sorted" if w else None
        if guard is None:
            return False
        try:
            g, f = guard.resolve(), p.resolve()
            w = Path(self.get("watch_folder") or "").resolve() if self.get("watch_folder") else None
        except OSError:
            return False
        if w is not None and g == w:                               # the destination is the watched folder itself
            return f.parent != g and g in f.parents
        return g in f.parents

    def stem_for(self, item: Item, fields: dict[str, list[str]]) -> str:
        return render_filename(self.get("name_template") or "{name}", fields, item.path, fallback=item.path.stem)

    def stored_cv_folders(self) -> list[Path]:
        """Existing folders where sorted/stored CVs live."""
        candidates: list[Path] = []
        raw_dest = str(self.get("dest_folder") or "").strip()
        if raw_dest:
            fixed = re.split(r"\{", raw_dest, 1)[0]
            if "{" in raw_dest:
                fixed = re.sub(r"[^/\\]*$", "", fixed)
            if fixed.strip():
                candidates.append(Path(fixed.strip()))
        else:
            watch = str(self.get("watch_folder") or "").strip()
            if watch:
                candidates.append(Path(watch) / "Sorted")
        badge_cv = str(self.settings.get("badge_extractor.cv_folder", "") or "").strip()
        if badge_cv:
            candidates.append(Path(badge_cv))
        out: list[Path] = []
        seen: set[Path] = set()
        for folder in candidates:
            try:
                resolved = folder.resolve()
            except OSError:
                continue
            if folder.is_dir() and resolved not in seen:
                seen.add(resolved)
                out.append(folder)
        return out

    def find_stored_cvs(self, names: list[str], exclude: Path | None = None,
                        threshold: float = 0.65, limit: int = 10) -> list[tuple[float, Path]]:
        """Find previously stored CV files matching `names` via journal history and stored CV folders."""
        queries = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
        if not queries:
            return []
        try:
            excl_resolved = exclude.resolve() if exclude is not None else None
        except OSError:
            excl_resolved = None

        best_by_path: dict[Path, tuple[float, Path]] = {}

        def _record(score: float, path: Path) -> None:
            try:
                resolved = path.resolve()
            except OSError:
                return
            if (excl_resolved is not None and resolved == excl_resolved) or not path.is_file():
                return
            prev = best_by_path.get(resolved)
            if prev is None or score > prev[0]:
                best_by_path[resolved] = (score, path)

        prepared_queries = [prep_name(q) for q in queries]
        for entry in reversed(self.app.journal.entries(self.id)):
            if entry.undone or entry.action not in ("move", "copy", "rename"):
                continue
            dest = Path(entry.dest)
            if not dest.is_file():
                continue
            best = 0.0
            for cand in (entry.note, dest.stem):
                if not cand:
                    continue
                cp = prep_name(cand)
                if not cp.s:
                    continue
                for qp in prepared_queries:
                    best = max(best, name_score(qp, cp))
            if best >= threshold:
                _record(best, dest)

        for folder in self.stored_cv_folders():
            for score, path in find_candidate_cvs(
                folder,
                matched_name=queries[0],
                extra_names=queries[1:],
                threshold=threshold,
                limit=limit,
            ):
                _record(score, path)

        hits = sorted(best_by_path.values(), key=lambda it: (-it[0], it[1].name.casefold()))
        return hits[:max(1, limit)]

    def find_and_compare_stored_cvs(
        self,
        names: list[str],
        item_path: Path,
        item_text: str = "",
        *,
        compute_similarity: bool = True,
        ocr_cfg: ocr.OcrConfig | None = None,
        limit: int = 10,
    ) -> list[StoredCvMatch]:
        """Find previously stored CVs matching `names` and optionally compute similarity against `item_path`."""
        hits = self.find_stored_cvs(names, exclude=item_path, limit=limit)
        matches = [StoredCvMatch(path=p, name_score=score) for score, p in hits]
        if compute_similarity and matches:
            for m in matches:
                m.similarity = compare_cvs(item_path, m.path, new_text=item_text, ocr_cfg=ocr_cfg)
            matches = sort_stored_matches(matches)
        return matches

    # ------------------------------------------------------------------ pipeline
    def submit(self, path: Path | str, force: bool = False) -> None:
        path = Path(path)
        key = str(path.resolve()) if path.exists() else str(path)
        if not force and key in self._seen:
            return
        self._seen.add(key)
        s = self.settings
        cfg = ocr.OcrConfig.from_settings(s)
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
        specs = self.specs()
        ctx = ExtractContext.from_settings(s)
        reg = self.registry()
        detect_nat = s.get_bool("cv_sorter.detect_nationality", True)
        sheet_sources = self.candidate_sheet_sources() if detect_nat else []

        def work(job):
            info_ = read_document(path, cfg, opts)
            engine = FieldEngine(specs, ctx)
            result = engine.extract_detailed(info_.text, path) if info_.text.strip() else None
            values = result.values if result else {}
            cand_name = (values.get("name") or [""])[0]
            if detect_nat and not values.get("nationality") and cand_name and sheet_sources:
                sheet_res = fetch_nationality_from_sheets(sheet_sources, name=cand_name)
                if sheet_res["candidates"]:
                    values["nationality"] = list(sheet_res["candidates"])
            reg_names: list[str] = []
            if cand_name and reg.enabled:
                chk = reg.check(cand_name)
                if chk.status in ("exact", "similar"):
                    reg_names = [m.name for m in chk.matches[:3]]
            queries = list(dict.fromkeys([*reg_names, *([cand_name] if cand_name else [])]))
            stored_matches = (
                self.find_and_compare_stored_cvs(queries, path, info_.text, compute_similarity=True, ocr_cfg=cfg)
                if queries
                else []
            )
            return info_, engine, values, result, stored_matches

        def done(res):
            info_, engine, values, result, stored_matches = res
            it = Item(
                path,
                info_.text,
                values,
                fix=info_.fix or None,
                error=info_.error,
                stored_matches=stored_matches,
                best_similarity=(stored_matches[0].similarity if stored_matches else None),
            )
            if result is not None:
                label = {sp.key: sp.label for sp in engine.specs}
                it.ai_fields = [label.get(k, k) for k in result.ai_keys()]
                it.conflicts = {label.get(k, k): v for k, v in result.conflicts.items()}
                for err in result.errors:
                    self.log(f"{path.name}: AI - {err} (the Rules result was used where possible)", "warn")
            self._ready(it, [s_.label for s_ in engine.missing(values)])

        def fail(msg):
            it = Item(path, status="error", error=str(msg))
            self._register(it)
            self.log(f"{path.name}: {msg}", "error")

        self.app.jobs.submit(work, f"Reading {path.name}", self.id, done, fail, serial_key=self.id)

    def _register(self, it: Item) -> None:
        it.iid = str(next(_ids))
        self.items[it.iid] = it
        if self.built:
            self._add_row(it)

    @staticmethod
    def _format_match_problem(it: Item, chk=None) -> str:
        sim_suffix = (
            f" ({it.best_similarity.overall_pct}% similar)"
            if (it.best_similarity and it.best_similarity.overall_pct is not None)
            else ""
        )
        if chk is not None and chk.status in ("exact", "similar"):
            return f"name {'already listed' if chk.status == 'exact' else 'similar to ' + chk.matches[0].name}{sim_suffix}"
        if it.stored_matches:
            return f"old CV found: {it.stored_matches[0].path.name}{sim_suffix}"
        return ""

    def update_item_stored_matches(self, it: Item, matches: list[StoredCvMatch], name: str | None = None) -> None:
        it.stored_matches = list(matches)
        it.best_similarity = matches[0].similarity if matches else None
        effective_name = name if name is not None else (it.candidates.get("name") or [""])[0]
        chk = self.registry().check(effective_name) if (effective_name and self.registry().enabled) else None
        it.registry = chk.status if chk else ""
        new_prob = self._format_match_problem(it, chk)
        filtered = [
            prob for prob in it.problems
            if not prob.startswith(("name already listed", "name similar to ", "old CV found:"))
        ]
        if new_prob:
            filtered.append(new_prob)
        it.problems = filtered
        self._update_row(it)

    def _problems(self, it: Item, missing: list[str]) -> None:
        it.problems = []
        if it.error:
            it.problems.append(it.error)
        if not it.text.strip():
            it.problems.append("no text found")
        if missing:
            it.problems.append("missing: " + ", ".join(missing))
        if it.ai_fields and self.settings.get_bool("ai.review_filled", True):
            it.problems.append("AI-filled, please check: " + ", ".join(it.ai_fields))
        if it.conflicts:
            it.problems.append("Rules and AI disagree on: " + ", ".join(it.conflicts))
        name = (it.candidates.get("name") or [""])[0]
        chk = self.registry().check(name) if (name and self.registry().enabled) else None
        it.registry = chk.status if chk else ""
        prob = self._format_match_problem(it, chk)
        if prob:
            it.problems.append(prob)

    def _ready(self, it: Item, missing: list[str]) -> None:
        self._problems(it, missing)
        self._register(it)
        mode = self.get("auto_mode")
        if mode == "always" and it.text.strip() or mode == "clean" and not it.problems:
            fields = {k: v[:1] for k, v in it.candidates.items() if v}
            it.auto = True
            if self.save(it, fields, quiet=True):
                self.counts["auto"] += 1
                return
        self.log(f"{it.path.name}: needs review ({'; '.join(it.problems) or 'review mode'})", "warn")
        self.app.notify(f"{it.path.name} needs your review", "warn")
        self._refresh_status()
        if self.get("popup") and (self.dialog is None or not self.dialog.winfo_exists()):
            self.open_review(it)

    def save(self, it: Item, fields: dict[str, list[str]], quiet: bool = False,
             conflict_override: str | None = None) -> bool:
        """File one CV.  `quiet`: unattended (auto-confirm) - problems go to the log and the CV waits for review, no pop-ups."""
        dest = self.dest(fields)
        if dest is None:
            if quiet:
                self.log(f"{it.path.name}: choose a destination folder first - left for review", "warn")
            else:
                error(self.app.root, "Choose a folder to watch or a destination folder first.")
            return False
        try:
            stem = self.stem_for(it, fields)
            sub = render_folder(self.get("folder_template") or "", base_values(fields, it.path))
            conflict = conflict_override or self.get("conflict")
            target = transfer(it.path, dest / sub, stem, self.get("action"), conflict, self.app.journal, self.id,
                              note=(fields.get("name") or [""])[0])
            if target is not None and it.rotations:                     # turn the FILED file: the original is never edited
                try:
                    if target.suffix.lower() == ".pdf":
                        rotate_pdf_pages(target, it.rotations, target)
                    elif it.rotations.get(0):
                        rotate_image_file(target, it.rotations[0])
                except Exception as exc:
                    self.log(f"{target.name}: filed, but the page rotation could not be applied - {exc}", "warn")
        except Exception as exc:
            self.log(f"{it.path.name}: could not save - {exc}", "error")
            if not quiet:
                error(self.app.root, f"Could not save {it.path.name}:\n{exc}")
            return False
        if target is None:
            it.status, it.saved_as = "skipped", ""
            self.log(f"{it.path.name}: skipped (name already exists)", "warn")
        else:
            it.status, it.saved_as = "saved", target.name
            for k, v in fields.items():
                if v:
                    it.candidates[k] = list(v)
            row = {k: ", ".join(v) for k, v in fields.items()}
            row["auto"] = "yes" if it.auto else ""
            self.history.append(row, "saved", it.path.name, target.name)
            csv_record = self._build_csv_record(it, target, sub, fields, row)
            use_ts = self.get("csv_include_timestamp") if self.get("csv_columns") else True
            self.append_rows([csv_record], quiet=True, timestamp=bool(use_ts))
            name = (fields.get("name") or [""])[0]
            if name and self.get_registry_auto():
                self.registry().add(name)
            fmt = self.get("copy_format")
            rec = next((r for r in self.get("clipboard") or [] if r["name"] == fmt), None) if fmt else None
            if rec and not it.auto:
                copy_to_clipboard(self.app.root, render_clipboard(rec["template"], fields, it.path, stem))
            self.counts["saved"] += 1
            self.log(f"{it.path.name} → {target.name}", "ok")
        self._update_row(it)
        self._refresh_status()
        return True

    def _build_csv_record(self, it: Item, target: Path, sub: Path, fields: dict[str, list[str]], default_row: dict) -> dict:
        columns_spec = self.get("csv_columns")
        if not columns_spec:
            return {"original_file": it.path.name, "saved_as": target.name, "folder": str(sub), **default_row}

        vals = base_values(fields, it.path, filename=target.name)
        vals["original_file"] = it.path.name
        vals["saved_as"] = target.name
        vals["folder"] = str(sub)
        vals["auto"] = "yes" if it.auto else ""
        vals["status"] = it.status
        vals["timestamp"] = datetime.now().isoformat(timespec="seconds")

        from ..core.templates import render
        record = {}
        for col in columns_spec:
            if not col.get("enabled", True):
                continue
            header = str(col.get("header", "")).strip()
            if not header:
                continue
            tmpl = str(col.get("value", "")).strip()
            if not ("{" in tmpl and "}" in tmpl) and tmpl in vals:
                val = vals[tmpl]
            else:
                try:
                    val = render(tmpl, vals)
                except (ValueError, KeyError, TypeError):
                    val = vals.get(tmpl, "")
            record[header] = val

        return record if record else {"original_file": it.path.name, "saved_as": target.name, "folder": str(sub), **default_row}

    def open_csv(self) -> None:
        path = (self.get("append_file") or "").strip()
        if not path:
            self.app.notify("No CSV file configured. Choose one in ⚙ Settings → Output file.", "warn")
            return
        p = Path(path)
        if not p.exists():
            self.app.notify(f"CSV file does not exist yet ({p.name}). It will be created when a CV is saved.", "warn")
            return
        open_path(p)

    def get_registry_auto(self) -> bool:
        return self.settings.get_bool("match.names_auto_add", True) and self.registry().enabled

    def skip(self, it: Item) -> None:
        it.status = "skipped"
        d = self.get("skip_folder")
        if d:
            try:
                transfer(it.path, Path(d), None, "move", "number", self.app.journal, self.id, "skipped")
            except OSError as exc:
                self.log(f"{it.path.name}: {exc}", "error")
        self.counts["skipped"] += 1
        self._update_row(it)
        self._refresh_status()

    def undo_last(self) -> None:
        entry = self.app.journal.last_undoable(self.id)
        if not entry:
            self.app.notify("Nothing to undo", "warn")
            return
        ok, why = self.app.journal.can_undo(entry)
        if not ok:
            error(self.app.root, why)
            return
        msg = self.app.journal.undo(entry)
        for it in self.items.values():
            if it.saved_as and it.saved_as == Path(entry.dest).name:
                it.status, it.saved_as = "review", ""
                it.path = Path(entry.src)
                self._seen.discard(str(it.path))
                self._update_row(it)
        self.log(f"Undone: {msg}", "info")
        self._refresh_status()

    # ------------------------------------------------------------------ input
    def accept_files(self, paths: list[str]) -> None:
        files = expand_paths(paths, self.extensions())
        if not files:
            self.app.notify("No supported files", "warn")
            return
        if not self.get("dest_folder") and not self.get("watch_folder"):
            # never guess: filing into a folder next to the dropped files would surprise the user (and auto-confirm would run)
            chosen = filedialog.askdirectory(title="Where should the sorted CVs be saved?", parent=self.app.root)
            if not chosen:
                self.app.notify("Choose a destination folder first (Settings > CV Sorter)", "warn")
                return
            self.put("dest_folder", chosen)
        for f in files:
            self.submit(f)

    def process_folder(self) -> None:
        folder = self.get("watch_folder")
        if not folder or not Path(folder).is_dir():
            error(self.app.root, "Choose the folder first.")
            return
        files = expand_paths([folder], self.extensions()) if self.get("recursive") else \
            [f for f in sorted(Path(folder).iterdir()) if f.is_file() and f.suffix.lower() in self.extensions()
             and not f.name.startswith(("~$", "."))]
        files = [f for f in files if not self.in_dest(f)]
        for f in files:
            self.submit(f)
        self.log(f"Queued {len(files)} file(s)", "info")

    # ------------------------------------------------------------------ automation
    def can_automate(self) -> bool:
        return bool(self.get("watch") and self.get("watch_folder") and Path(self.get("watch_folder")).is_dir())

    def auto_running(self) -> bool:
        return self.watcher is not None

    def start_auto(self) -> None:
        if self.watcher or not self.get("watch_folder"):
            return
        folder = Path(self.get("watch_folder"))
        if not folder.is_dir():
            self.log("Watch folder does not exist", "error")
            return

        def on_file(p: Path) -> None:
            if self.in_dest(p):
                return
            self.app.bridge.call(self.submit, p)

        self.watcher = FolderWatcher(folder, self.extensions(), self.settings.get_float("auto.stable_seconds", 1.5), on_file,
                                     self.get("process_existing"), self.get("recursive"))
        self.watcher.start()
        self.log(f"Watching {folder}", "info")
        self._sync_watch_var()

    def stop_auto(self) -> None:
        if self.watcher:
            self.watcher.stop()
            self.watcher = None
            self.log("Stopped watching", "info")
        self._sync_watch_var()

    def _watch_setting(self, value) -> None:
        if value and not self.watcher:
            self.start_auto()
        elif not value and self.watcher:
            self.stop_auto()

    def auto_summary(self) -> str:
        return f"{self.counts['saved']} saved, {sum(1 for i in self.items.values() if i.status == 'review')} to review"

    def stats(self) -> dict:
        return {"Saved": self.counts["saved"], "To review": sum(1 for i in self.items.values() if i.status == "review"),
                "Auto-confirmed": self.counts["auto"]}

    def on_close(self) -> None:
        self.stop_auto()

    def commands(self) -> list[Command]:
        return [Command("cv.process", "CV Sorter: process the folder now", self.process_folder, self.title, "run scan"),
                Command("cv.review", "CV Sorter: review next CV", self.review_next, self.title),
                Command("cv.undo", "CV Sorter: undo last filing", self.undo_last, self.title),
                Command("cv.add", "CV Sorter: add files…", self.add_files, self.title),
                Command("cv.watch", "CV Sorter: start / stop watching", self.toggle_watch, self.title),
                Command("cv.open_csv", "CV Sorter: open results CSV file", self.open_csv, self.title)]

    def keys(self) -> dict:
        return {"<Control-o>": self.add_files, "<F5>": self.process_folder, "<Control-r>": self.review_next}

    # ------------------------------------------------------------------ UI
    def build(self, parent: ttk.Frame) -> None:
        self.vars: dict[str, tk.Variable] = {}
        self._build_folder_rows(parent)
        self._build_toolbar(parent)
        self._build_table(parent)
        for it in self.items.values():
            self._add_row(it)
        self._refresh_nat_filter()
        self._refresh_status()

    def _build_folder_rows(self, parent: ttk.Frame) -> None:
        top = ttk.Frame(parent)
        top.pack(fill="x")
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="Watch / source folder").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        watch_var = tk.StringVar(value=self.get("watch_folder"))
        watch_var.trace_add("write", lambda *_: self.put("watch_folder", watch_var.get().strip()))
        FolderEntry(top, watch_var, "dir", width=32, open_button=True).grid(row=0, column=1, sticky="ew", pady=2)
        self.vars["watch_folder"] = watch_var
        self.sync_var("watch_folder", watch_var)

        ttk.Label(top, text="Save sorted CVs to").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        dest_var = tk.StringVar(value=self.get("dest_folder"))
        dest_var.trace_add("write", lambda *_: self.put("dest_folder", dest_var.get().strip()))
        dest_frame = ttk.Frame(top)
        dest_frame.columnconfigure(0, weight=1)
        dest_entry = ttk.Entry(dest_frame, textvariable=dest_var, width=30)
        dest_entry.grid(row=0, column=0, sticky="ew")

        def _browse_dest():
            cur = dest_var.get().strip()
            base = re.sub(r"[\\/]\{[^}]*\}.*$", "", cur).strip(" \\/")
            init = base if base and Path(base).exists() else None
            chosen = filedialog.askdirectory(
                title="Choose base destination folder",
                initialdir=init,
                parent=parent.winfo_toplevel(),
            )
            if chosen:
                suffix = re.sub(r"^[^{]*", "", cur[len(base):]) if base and cur.startswith(base) else ""
                dest_var.set(chosen + (suffix or ""))

        def _open_dest():
            raw = dest_var.get().strip()
            path = re.sub(r"\{[^}]*\}", "", raw).rstrip("/\\ ")
            if path:
                open_path(path)

        ttk.Button(dest_frame, text="Browse…", command=_browse_dest, style="Tiny.TButton").grid(row=0, column=1, padx=(4, 0))
        ttk.Button(dest_frame, text="Open", command=_open_dest, style="Tiny.TButton").grid(row=0, column=2, padx=(4, 0))
        dest_frame.grid(row=1, column=1, sticky="ew", pady=2)
        Tooltip(
            dest_entry,
            "Supports {placeholders}  e.g.  C:/Archive/{interviewer}/{name}\n"
            "Available: {name} {nationality} {email} {phone} {job_title} {company} {date} {year} {month} {interviewer} …\n"
            "Filters: {name|upper}  {name|slug}  {name|first}  etc.\n"
            "Empty = a 'Sorted' folder inside the watched folder",
        )
        self.vars["dest_folder"] = dest_var
        self.sync_var("dest_folder", dest_var)

    def _build_toolbar(self, parent: ttk.Frame) -> None:
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(4, 4))
        self.watch_var = tk.BooleanVar(value=self.auto_running())
        ttk.Checkbutton(
            bar,
            text="Watch automatically",
            variable=self.watch_var,
            command=lambda: self.put("watch", self.watch_var.get()),
        ).pack(side="left")
        for text, cmd, tip_ in (
            ("Process folder", self.process_folder, "Read every file in the source folder (F5)"),
            ("Add files…", self.add_files, "Pick files to sort (Ctrl+O)"),
            ("Review next ▶", self.review_next, "Open the next CV that needs review (Ctrl+R)"),
            ("Accept clean", self.accept_clean, "Save every waiting CV that has no problems"),
            ("Undo last", self.undo_last, "Move the last filed CV back"),
        ):
            b = ttk.Button(bar, text=text, command=cmd, style="Accent.TButton" if text.startswith("Review") else "TButton")
            b.pack(side="left", padx=(4, 0))
            Tooltip(b, tip_)
        ttk.Button(bar, text="⚙ Settings", command=lambda: self.app.open_settings(self.id)).pack(side="right")
        b_csv = ttk.Button(bar, text="📊 Open CSV", command=self.open_csv)
        b_csv.pack(side="right", padx=(0, 4))
        Tooltip(b_csv, "Open the configured output CSV file in Excel / default app")
        self.nat_var = tk.StringVar(value="All nationalities")
        self.nat_box = ttk.Combobox(bar, textvariable=self.nat_var, state="readonly", width=16, values=["All nationalities"])
        self.nat_box.pack(side="right", padx=(0, 4))
        self.nat_box.bind("<<ComboboxSelected>>", lambda _e: self._refresh_table())
        self.summary = ttk.Label(bar, style="Muted.TLabel")
        self.summary.pack(side="right", padx=6)

    def _build_table(self, parent: ttk.Frame) -> None:
        self.table = DataTable(
            parent,
            [
                ("file", "File", 200, "w"),
                ("name", "Name", 150, "w"),
                ("nationality", "Nationality", 110, "w"),
                ("status", "Status", 85, "w"),
                ("notes", "Notes", 240, "w"),
            ],
            height=10,
            searchable=True,
            on_double=lambda iid: self.open_review(self.items[iid]),
            stretch="notes",
        )
        self.table.pack(fill="both", expand=True, pady=(4, 0))
        self.table.tree.bind("<Return>", lambda _e: self._each_selected(lambda i: self.open_review(i), 1))
        ttk.Label(
            parent,
            style="Muted.TLabel",
            wraplength=900,
            text="Shortcuts: Enter = review selected • Ctrl+R = review next • Ctrl+O = add files • F5 = process folder | "
                 "Review: Enter = save & next • Esc = skip • Ctrl+S = save • Alt+←/→ = prev/next",
        ).pack(anchor="w", pady=(3, 0))
        p = self.app.theme.p
        for tag, col in (("saved", p["ok"]), ("review", p["warn"]), ("error", p["err"]), ("skipped", p["muted"])):
            self.table.tree.tag_configure(tag, foreground=col)
        menu = tk.Menu(self.table.tree, tearoff=False)
        menu.add_command(label="Review…", command=lambda: self._each_selected(lambda i: self.open_review(i), 1))
        menu.add_command(label="Show in folder", command=lambda: self._each_selected(lambda i: reveal(i.path), 1))
        menu.add_command(label="Re-read this file", command=lambda: self._each_selected(self._reread))
        menu.add_command(label="Skip", command=lambda: self._each_selected(self.skip))
        menu.add_command(label="Remove from list", command=self._remove_selected)
        self.table.tree.bind(
            "<Button-3>",
            lambda e: (
                self.table.tree.identify_row(e.y) and self.table.tree.selection_set(self.table.tree.identify_row(e.y)),
                menu.tk_popup(e.x_root, e.y_root),
            ),
        )

    def _each_selected(self, fn, limit: int = 0) -> None:
        self.each_selected(self.table, lambda iid: iid in self.items and fn(self.items[iid]), limit=limit)

    def _remove_selected(self) -> None:
        sel = self.table.selection()
        for iid in sel:
            self.items.pop(iid, None)
        self.table.remove(sel)
        self._refresh_status()

    def _reread(self, it: Item) -> None:
        self.items.pop(it.iid, None)
        if self.built:
            self.table.remove([it.iid])
        self.submit(it.path if it.path.exists() else it.path, force=True)

    def _row(self, it: Item) -> dict:
        name = (it.candidates.get("name") or [""])[0]
        nat = (it.candidates.get("nationality") or [""])[0]
        notes = f"→ {it.saved_as}" if it.saved_as else "; ".join(it.problems)
        return {"file": it.path.name, "name": name, "nationality": nat,
                "status": ("auto-saved" if it.auto and it.status == "saved" else it.status),
                "notes": notes}

    def _matches_nat_filter(self, it: Item) -> bool:
        if not hasattr(self, "nat_var"):
            return True
        sel = self.nat_var.get()
        if not sel or sel == "All nationalities":
            return True
        nat = (it.candidates.get("nationality") or [""])[0]
        return nat == sel

    def _refresh_nat_filter(self) -> None:
        if not (self.built and hasattr(self, "nat_box")):
            return
        nats = sorted({(it.candidates.get("nationality") or [""])[0] for it in self.items.values()} - {""}, key=str.lower)
        vals = ["All nationalities"] + nats
        self.nat_box.configure(values=vals)
        if self.nat_var.get() not in vals:
            self.nat_var.set("All nationalities")

    def _refresh_table(self) -> None:
        if not self.built:
            return
        self.table.clear()
        for it in self.items.values():
            if self._matches_nat_filter(it):
                self.table.add(self._row(it), iid=it.iid, tags=(it.status,))

    def _add_row(self, it: Item) -> None:
        self._refresh_nat_filter()
        if self._matches_nat_filter(it):
            self.table.add(self._row(it), iid=it.iid, tags=(it.status,))

    def _update_row(self, it: Item) -> None:
        if self.built and it.iid in self.items:
            self._refresh_nat_filter()
            if self.table.tree.exists(it.iid):
                if self._matches_nat_filter(it):
                    self.table.update_row(it.iid, self._row(it), (it.status,))
                else:
                    self.table.remove([it.iid])
            elif self._matches_nat_filter(it):
                self.table.add(self._row(it), iid=it.iid, tags=(it.status,))

    def _refresh_status(self) -> None:
        if self.built:
            pend = sum(1 for i in self.items.values() if i.status == "review")
            self.summary.configure(text=f"{pend} to review • {self.counts['saved']} saved • {self.counts['skipped']} skipped")

    def _sync_watch_var(self) -> None:
        if self.built:
            self.watch_var.set(self.auto_running())

    def toggle_watch(self) -> None:
        self.put("watch", not self.auto_running())

    def add_files(self) -> None:
        self.pick_files_into(
            self.extensions(),
            self.accept_files,
            title="Choose CVs",
            type_label="CVs",
            file_dialog=filedialog,
        )

    def review_next(self) -> None:
        pend = [i for i in self.items.values() if i.status == "review"]
        if not pend:
            self.app.notify("Nothing waiting for review")
            return
        self.open_review(pend[0])

    def open_review(self, it: Item) -> None:
        if it.status != "review":
            if it.status == "error":
                info(self.app.root, it.error or "This file could not be read.")
            return
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.show(it)
            self.dialog.lift()
            return
        self.dialog = ReviewDialog(self, it)

    def accept_clean(self) -> None:
        pend = [i for i in self.items.values() if i.status == "review" and not i.problems and i.text.strip()]
        if not pend:
            self.app.notify("No clean CVs waiting", "warn")
            return
        if not confirm(self.app.root, f"Save {len(pend)} CV(s) with the detected values?"):
            return
        for it in pend:
            it.auto = True
            self.save(it, {k: v[:1] for k, v in it.candidates.items() if v})
