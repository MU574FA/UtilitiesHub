"""DocPacker: recognise the documents of one person, check them, fix pages by hand and build ONE PDF package."""
from __future__ import annotations

import datetime as dt
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, ttk

from ..core import aidocs, ocr, whatsapp as wa
from ..core.aidocs import AiContext, detect_groups  # noqa: F401  (detect_groups is re-exported here)
from ..core.aitasks import FieldAsk
from ..core.candidate_lookup import SheetSource, find_candidate, resolve_tool_sheet_sources
from ..core.sheets import SheetError
from ..core.docpack_util import (  # noqa: F401  (re-exported)
    compress_at_least, custom_keys, draw_cover, page_info, visa_remaining_days,
)
from ..core.dates import parse_any_date
from ..core.doctypes import CheckContext, DocType, default_doctypes, run_check
from ..core.fileops import resolve_target
from ..core.mrz import looks_like_passport
from ..core.nationality import detect_nationality_from_documents, normalize_nationality
from ..core.pdfops import AssembleOptions, Piece, assemble
from ..core.readers import DocInfo, ReadOptions, read_document, supported_extensions
from ..core.schema import Opt
from ..core.system import open_path
from ..core.templates import render, render_folder, tidy_filename
from ..core.textutil import format_page_ranges, parse_page_ranges
from ..core.textutil import slugify
from ..ui.autocomplete import attach as autocomplete
from ..ui.date_fetch import DateFetchDropdown
from ..ui.nationality_fetch import NationalityFetchDropdown
from ..ui.thumbs import ThumbGrid, ThumbItem
from ..ui.viewer import PageViewer
from ..ui.visa_dialogs import show_candidate_info_popup
from ..ui.whatsapp_import import WhatsAppImport
from ..ui.widgets import DataTable, Tooltip, confirm, error, info as info_box, modal
from .base import Command, Tool

_log = __import__("logging").getLogger(__name__)

UNASSIGNED, EXCLUDED = "", "__skip__"
SEVERITY = {"fail": 4, "warn": 3, "manual": 2, "info": 1, "ok": 0, "manual_ok": 0, "skip": 0}
SYMBOL = {"ok": "✔", "manual_ok": "✔", "fail": "✘", "warn": "!", "manual": "☐", "info": "i", "skip": "–"}


@dataclass
class Entry:
    path: str
    info: DocInfo | None = None
    dtype: str = UNASSIGNED
    score: float = 0.0
    auto: bool = True                                   # assigned by recognition (False = by hand)
    results: list[tuple[str, str, str]] = field(default_factory=list)       # label, status, detail
    manual_ok: set[str] = field(default_factory=set)
    rot: dict[int, int] = field(default_factory=dict)   # manual + auto rotation per source page
    pages: list[int] | None = None                      # kept pages (None = all)
    busy: bool = True
    key: str = ""                                       # table id; parts of a split file share `path` but not `key`
    full: DocInfo | None = None                         # the whole file's info while it is split into parts
    src: str = ""                                       # who recognised it: "rules" | "ai" | "" (by hand / not recognised)
    reason: str = ""                                    # the AI's short reason
    pending: bool = False                               # an AI answer for this file is still on its way
    conflict: str = ""                                  # cross-check: the type the other method chose

    def __post_init__(self) -> None:
        self.key = self.key or self.path

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def is_part(self) -> bool:
        return self.full is not None or self.key != self.path

    def worst(self) -> str:
        if self.info is not None and self.info.error:
            return "fail"
        worst = "ok"
        for _label, status, _d in self.results:
            if SEVERITY.get(status, 0) > SEVERITY[worst]:
                worst = status
        return worst


class DocPacker(Tool):
    id = "docpacker"
    title = "Doc Packer"
    icon = "📦"
    order = 20
    input_path_key = "input_folder"
    output_path_key = "output_folder"
    description = "Recognise a person's documents, check them, fix pages by hand and build one PDF package."

    @classmethod
    def options(cls) -> list[Opt]:
        return [
            Opt("docpacker.input_folder", "", "Input folder", "folder", section="Folders",
                help="Folder loaded by 'Process folder now', and default folder when clicking Add files, Add folder or WhatsApp ZIP."),
            Opt("docpacker.output_folder", "", "Output folder (save packages to)", "folder", section="Folders",
                help="Where built PDF packages are saved (empty = next to the first file)."),
            Opt("docpacker.doctypes", default_doctypes(), "Document types", "record", editor="doctypes",
                section="Documents & checks",
                help="Each type has signals (how it is recognised - toggle, set necessity and weight) and checks."),
            Opt("docpacker.sample_terms", [], "Sample names / details that must NOT appear", "list",
                section="Documents & checks", help="Used by the 'no sample terms' check, e.g. names in template letters."),
            Opt("docpacker.fuzzy_names", True, "Tolerate typos / OCR errors when comparing names", "bool",
                section="Documents & checks"),
            Opt("docpacker.date_checks", True, "Run date based checks (age of letters, passport validity)", "bool",
                section="Documents & checks"),
            Opt("docpacker.visa_days", 90, "Visa duration (days)", "int", min=1, max=3650,
                section="Documents & checks",
                help="Total visa days used to calculate remaining visa days between today and the expected joining date (default 90)."),
            Opt("docpacker.detect_nationality", True, "Detect nationality automatically", "bool",
                section="Documents & checks",
                help="Automatically detect candidate nationality from loaded documents (passport MRZ, visas, CVs) and candidate sheets."),
            Opt("docpacker.info_sources", [], "Candidate info sheets (multi-file, multi-sheet, multi-column)",
                "record", editor="candidate_sheets", section="Candidate info",
                help="Add multiple Excel/CSV files and choose which sheets and columns to search dynamically."),
            Opt("docpacker.info_sheet", "", "Candidates sheet (.xlsx / .csv)", "file", section="Candidate info",
                filetypes=[("Spreadsheets", "*.xlsx *.xlsm *.csv"), ("All", "*.*")],
                help="The 👤 Candidate info button looks the name up in this sheet and shows the row in a pop-up."),
            Opt("docpacker.info_tab", "", "Tab name(s) (comma-separated, * = all, empty = first tab)", "str",
                section="Candidate info"),
            Opt("docpacker.info_name_column", "", "Column heading(s) to search (comma-separated, empty = auto)", "str",
                section="Candidate info"),
            Opt("docpacker.info_header_row", 1, "Row that holds the column headings", "int", min=1, max=50,
                section="Candidate info"),
            Opt("docpacker.recursive", True, "Look inside sub-folders when adding a folder", "bool", section="Adding files"),
            Opt("docpacker.include_unassigned", False, "Also put unrecognised files at the end of the package", "bool",
                section="Package"),
            Opt("docpacker.output_subfolder", "", "Sub-folder for each package", "str", section="Package",
                help="Created inside the folder above. Any field, e.g. {surname} or {year}/{name}. Empty = none."),
            Opt("docpacker.output_name", "{name} - package", "Package file name", "str", section="Package",
                help="{name} {surname} {nationality} {joining} {visa_remaining} {phone} {date} and your custom fields, e.g. {name} - {passport_no}"),
            Opt("docpacker.parts_folder", "", "Also save every document as its own PDF in folder", "str", section="Package",
                help="Relative to the folder above, e.g. {name}/documents. Empty = only the one package."),
            Opt("docpacker.parts_name", "{doctype}", "Name of those separate files", "str", section="Package",
                help="{doctype} {file} {n} plus the fields above"),
            Opt("docpacker.page_size", "a4", "Page size for images", "choice", section="Package",
                choices=[("a4", "A4"), ("letter", "Letter"), ("fit", "Same as the image")]),
            Opt("docpacker.bookmarks", True, "Add bookmarks (one per document)", "bool", section="Package"),
            Opt("docpacker.page_numbers", "Page {n} of {total}", "Page numbers (empty = none)", "str", section="Package",
                help="Arabic works too, e.g. صفحة {n} من {total}"),
            Opt("docpacker.watermark", "", "Watermark text (empty = none)", "str", section="Package"),
            Opt("docpacker.compression", 0, "Compression level (0 = none, 4 = strongest)", "int", min=0, max=4,
                section="Package"),
            Opt("docpacker.max_mb", 0.0, "Target size in MB (0 = no limit; compresses harder until it fits)", "float",
                min=0, max=500, section="Package"),
            Opt("docpacker.open_after", True, "Open the package when finished", "bool", section="Package"),
            Opt("docpacker.write_report", True, "Write a .txt report next to the package", "bool", section="Package"),
            Opt("docpacker.custom_fields", [], "Custom fields (one label per line)", "list", section="Custom fields",
                help="Extra boxes shown above the file list, e.g. Passport no. / Employer / Project. Each gets a "
                     "placeholder (shown in the box's tooltip) for the cover page and the file / folder names."),
            Opt("docpacker.auto_split", False, "Try to split a multi-page file into separate documents", "bool",
                section="One file, several documents",
                help="Off: you assign a file by hand (right-click → Split into documents). On: every page is "
                     "recognised on its own and neighbouring pages of one type become one document."),
            Opt("docpacker.cover", True, "Add a cover page", "bool", section="Cover page"),
            Opt("docpacker.cover_title", "Document package - {name}", "Title", "str", section="Cover page",
                help="{name} {surname} {nationality} {joining} {visa_remaining} {phone} {date} {count} (documents) and your custom fields. Arabic is fine."),
            Opt("docpacker.cover_lines", ["{date}"], "Lines under the title (one per line)", "list", section="Cover page",
                help="e.g. Passport no: {passport_no} • A line whose fields are all empty is left out."),
            Opt("docpacker.cover_checklist", True, "Show the checklist of documents", "bool", section="Cover page"),
            Opt("docpacker.cover_page_refs", True, "Show the page number of each document", "bool", section="Cover page"),
            Opt("docpacker.cover_missing", True, "Show missing required documents", "bool", section="Cover page"),
            Opt("docpacker.ai_autofill", True, "After reading the files, fill empty cover boxes (name, custom "
                "fields) with the AI", "bool", section="AI (Settings > AI turns it on and sets the modes)",
                help="Only when AI is switched on and 'Cover-page values' is not 'Rules only'. Never overwrites what you typed; "
                     "values the AI filled are listed so you can check them, and you are asked again before building."),
            Opt("docpacker.ai_confirm_build", True, "Ask me to check AI-recognised documents and AI-filled values before "
                "building the package", "bool", section="AI (Settings > AI turns it on and sets the modes)"),
            Opt("docpacker.wa_keep_days", 3, "Keep files unzipped from WhatsApp for (days)", "int", section="WhatsApp import",
                help="Chats are private. Files taken out of a WhatsApp ZIP are deleted after this many days (and when you "
                     "press Clear). The ZIP itself is never changed."),
            *cls.append_opts(auto=True),
        ]

    # ------------------------------------------------------------------ build
    def build(self, parent: ttk.Frame) -> None:
        self.entries: dict[str, Entry] = {}
        self._types: list[DocType] = []
        self._load_types()
        self.settings.subscribe("docpacker.doctypes", lambda k, v: self._types_changed())
        self.name_var, self.join_var = tk.StringVar(), tk.StringVar()
        self.nat_var = tk.StringVar()
        self.visa_rem_var = tk.StringVar(value="Visa: —")
        self.phone_var = tk.StringVar()
        self.wa_note_var = tk.StringVar(value="")
        self.wa_filled: dict[str, str] = {}                     # box key -> value taken from WhatsApp (until you edit it)
        self._wa_dialog: WhatsAppImport | None = None
        self._wa_dirs: set[str] = set()                         # unzipped WhatsApp folders still in use
        self._wa_split: list[str] = []                          # files to open the split view for once they are read
        self._wa_sources: dict[str, str] = {}                   # path -> "from Ahmed, 14 Jan 10:02"
        self._import_dirs: dict[str, bool] = {}                 # folder files were imported from -> look in sub-folders too
        try:
            wa.purge_old(max(1, self.settings.get_int("docpacker.wa_keep_days", 3)))
        except Exception:                                       # a stuck folder must not stop the tool
            _log.debug("ignored error", exc_info=True)
        self.status_var = tk.StringVar(value="Add the person's files (use Add files / Add folder).")
        self.ai_note_var = tk.StringVar(value="")
        self.ai_filled: dict[str, str] = {}                     # cover box key -> value the AI put there (until you edit it)
        self._ai_after = None
        self._ai_warned: set = set()
        self.last_output = ""

        # -- toolbar (actions, grouped) ------------------------------------------------------------
        bar = ttk.Frame(parent)
        bar.pack(fill="x")
        for text, cmd, tip in (("▶ Process folder now", self.process_folder, "Load all documents from your configured Input folder"),
                               ("Add files…", self.pick_files, "Add the person's documents"),
                               ("Add folder…", self.pick_folder, "Add every document in a folder"),
                               ("💬 WhatsApp ZIP…", self.open_whatsapp, "Take documents (and the name / phone) from a WhatsApp export")):
            b = ttk.Button(bar, text=text, command=cmd)
            b.pack(side="left", padx=(0, 3))
            Tooltip(b, tip)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=5, pady=2)
        for text, cmd, tip in (("✨ Fill fields", self.autofill_cover, "Fill the empty boxes from the documents"),
                               ("👤 Candidate info", self.show_candidate_info, "Show this candidate's row from your sheet"),
                               ("Re-check", self.recheck, "Run all checks again")):
            b = ttk.Button(bar, text=text, command=cmd)
            b.pack(side="left", padx=(0, 3))
            Tooltip(b, tip)
        clr = ttk.Button(bar, text="🗑 Clear", style="Danger.TButton", command=self.clear)
        clr.pack(side="right")
        Tooltip(clr, "Empty the list and all boxes, and delete the files of the imported folder")

        # -- the candidate's boxes (name, joining date, phone + your custom fields) ---------
        self.custom_vars: dict[str, tk.StringVar] = {}
        self.custom_host = ttk.LabelFrame(parent, text="Candidate", padding=(8, 3, 8, 4))
        self.custom_host.pack(fill="x", pady=(4, 0))
        self._build_custom()
        self._refresh_visa_remaining()
        self.settings.subscribe("docpacker.custom_fields", lambda k, v: self._build_custom())
        self.settings.subscribe("docpacker.visa_days", lambda k, v: self._refresh_visa_remaining())
        for var in (self.name_var, self.join_var):
            var.trace_add("write", lambda *_: self._ctx_changed())

        bot = ttk.Frame(parent)
        bot.pack(side="bottom", fill="x", pady=(4, 0))
        ttk.Button(bot, text="Build package  (Ctrl+B)", style="Accent.TButton", command=self.build_package).pack(side="right")
        ttk.Button(bot, text="Report…", command=self.show_report).pack(side="right", padx=4)
        self.open_btn = ttk.Button(bot, text="Open last package", command=lambda: self.last_output and open_path(self.last_output))
        self.open_btn.pack(side="right")
        self.summary = ttk.Label(parent, textvariable=self.status_var, wraplength=680, justify="left")
        self.summary.pack(side="bottom", fill="x")
        ttk.Label(parent, textvariable=self.ai_note_var, style="Muted.TLabel", wraplength=680,
                  justify="left").pack(side="bottom", fill="x")
        ttk.Label(parent, textvariable=self.wa_note_var, style="Muted.TLabel", wraplength=680,
                  justify="left").pack(side="bottom", fill="x")
        self.settings.subscribe("ai.", lambda k, v: self._ai_settings_changed())

        paned = ttk.PanedWindow(parent, orient="horizontal")
        paned.pack(fill="both", expand=True, pady=(4, 4))
        left = ttk.Frame(paned)
        paned.add(left, weight=3)
        # checks panel (left, collapsible & resizable) | documents list (right)
        hdr = ttk.Frame(left)
        hdr.pack(fill="x")
        self._checks_open = True
        self._checks_btn = ttk.Button(hdr, text="◀ Hide checks", style="Tiny.TButton", command=self._toggle_checks_panel)
        self._checks_btn.pack(side="left")
        Tooltip(self._checks_btn, "Hide or show the checks panel (drag the divider to expand or shrink)")
        inner = ttk.PanedWindow(left, orient="horizontal")
        inner.pack(fill="both", expand=True, pady=(3, 0))
        self._inner = inner
        self._checks_width = self.settings.get_int("docpacker.checks_width", 0)
        self._checks_frame = ttk.LabelFrame(inner, text="Checks (double-click ☐)", padding=4)
        tbl_host = ttk.Frame(inner)
        inner.add(self._checks_frame, weight=0)
        inner.add(tbl_host, weight=1)
        inner.bind("<ButtonRelease-1>", self._save_checks_width, add="+")
        self.table = DataTable(tbl_host, [("file", "File", 115), ("type", "Document", 100), ("score", "Match", 44, "e"),
                                          ("status", "Checks", 65), ("pages", "Pg", 32, "e")], height=8,
                               on_select=self._selected, on_double=lambda i: self.edit_pages(i))
        self.table.tag_colors(fail="err", warn="warn", ok="ok", manual="muted", busy="muted")
        self.table.pack(fill="both", expand=True)
        self.table.tree.bind("<Button-3>", self._menu, add="+")
        self.table.tree.bind("<Delete>", lambda e: self.remove_selected())
        self.checks = ttk.Treeview(self._checks_frame, columns=("s", "label", "detail"), show="headings", height=9)
        c_ys = ttk.Scrollbar(self._checks_frame, orient="vertical", command=self.checks.yview)
        c_xs = ttk.Scrollbar(self._checks_frame, orient="horizontal", command=self.checks.xview)
        self.checks.configure(yscrollcommand=c_ys.set, xscrollcommand=c_xs.set)
        c_ys.pack(side="right", fill="y")
        c_xs.pack(side="bottom", fill="x")
        for k, h, w, mw in (("s", "", 22, 16), ("label", "Check", 85, 30), ("detail", "Details", 78, 30)):
            self.checks.heading(k, text=h)
            self.checks.column(k, width=w, minwidth=mw, stretch=(k == "detail"))
        self.checks.pack(fill="both", expand=True)
        self.checks.bind("<Double-1>", self._toggle_manual)
        for tag, col in (("fail", "err"), ("warn", "warn"), ("ok", "ok")):
            self.checks.tag_configure(tag, foreground=self.app.theme.p[col])
        if self._checks_width > 0:
            parent.after(80, self._restore_checks_sash)
        right = ttk.Frame(paned)
        paned.add(right, weight=2)
        bar = ttk.Frame(right)
        bar.pack(fill="x", pady=(0, 2))
        ttk.Button(bar, text="Pages…", command=self.edit_pages, style="Tiny.TButton").pack(side="left")
        ttk.Button(bar, text="Split…", style="Tiny.TButton",
                   command=lambda: self.table.selection() and self.split_dialog(self.table.selection()[0])).pack(side="left", padx=3)
        rot_hint = ttk.Label(bar, text="Rotations apply on build", style="Muted.TLabel")
        rot_hint.pack(side="right")
        Tooltip(rot_hint, "Rotate pages in the viewer; the package uses your rotation.")
        self.viewer = PageViewer(right, self.app)
        self.viewer.pack(fill="both", expand=True)
        self.viewer.on_rotate = self._rotated
        self.app.theme.on_change(self._repaint_checks)

    def _save_checks_width(self, _ev=None, persist: bool = True) -> None:
        """Remember the current checks panel width (and optionally persist it to settings)."""
        if not self._checks_open or not self._inner.winfo_exists():
            return
        try:
            if len(self._inner.panes()) < 2:
                return
            pos = self._inner.sashpos(0)
        except Exception:
            return
        if isinstance(pos, int) and pos > 0:
            self._checks_width = pos
            if persist:
                self.settings.set("docpacker.checks_width", pos)

    def _restore_checks_sash(self) -> None:
        """Apply the saved checks panel width clamped to the available PanedWindow width."""
        if not self._checks_open or not self._checks_width or not self._inner.winfo_exists():
            return
        try:
            if len(self._inner.panes()) < 2:
                return
            total = self._inner.winfo_width()
            target = (
                max(60, min(self._checks_width, total - 80))
                if isinstance(total, int) and total > 140
                else max(60, self._checks_width)
            )
            self._inner.sashpos(0, target)
        except Exception:
            pass

    def _toggle_checks_panel(self) -> None:
        if self._checks_open:
            self._save_checks_width(persist=True)
            self._inner.forget(self._checks_frame)
            self._checks_btn.configure(text="▶ Show checks")
        else:
            self._inner.insert(0, self._checks_frame, weight=0)
            self._checks_btn.configure(text="◀ Hide checks")
            if self._checks_width > 0:
                self._inner.after_idle(self._restore_checks_sash)
        self._checks_open = not self._checks_open

    def _repaint_checks(self) -> None:
        if self.checks.winfo_exists():
            for tag, col in (("fail", "err"), ("warn", "warn"), ("ok", "ok")):
                self.checks.tag_configure(tag, foreground=self.app.theme.p[col])
        self._refresh_visa_remaining()

    # ------------------------------------------------------------------ custom fields
    def _custom_labels(self) -> list[str]:
        return [str(x).strip() for x in self.get("custom_fields") or [] if str(x).strip()]

    FIELD_COLUMNS = 4

    def _build_custom(self) -> None:
        """One tidy grid: name, joining date, phone, then your custom fields (label above each box).
        Typed values survive a rebuild."""
        if not hasattr(self, "custom_host") or not self.custom_host.winfo_exists():
            return
        old = {k: v.get() for k, v in self.custom_vars.items()}
        if hasattr(self, "_join_fetch") and self._join_fetch is not None:
            self._join_fetch.hide(destroy=True)
            self._join_fetch = None
        if hasattr(self, "_nat_fetch") and self._nat_fetch is not None:
            self._nat_fetch.hide(destroy=True)
            self._nat_fetch = None
        for w in self.custom_host.winfo_children():
            w.destroy()
        self.custom_vars = {}
        cells: list[tuple[str, tk.StringVar, str, str]] = [        # label, variable, autocomplete id, tooltip
            ("Full name", self.name_var, "docpacker.name", "Placeholder: {name}"),
            ("Nationality", self.nat_var, "docpacker.nationality",
             "Placeholder: {nationality} • Paste text/MRZ/country to auto-fetch (Ctrl+Space), or click 🌍 to detect from documents & candidate sheet"),
            ("Joining date (DD-Mon-YYYY)", self.join_var, "",
             "Placeholder: {joining} • Paste any copied text or message with dates to auto-detect and pick from the dropdown (Ctrl+Space)"),
            ("Phone", self.phone_var, "docpacker.phone", "Placeholder: {phone}")]
        keys = custom_keys(self._custom_labels())
        for label, key in keys.items():
            var = tk.StringVar(value=old.get(label, ""))
            self.custom_vars[label] = var
            var.trace_add("write", lambda *_: self._ai_prune())
            cells.append((label, var, f"docpacker.custom.{slugify(label)}", f"Placeholder: {{{key}}}"))
        cols = min(self.FIELD_COLUMNS, max(1, len(cells)))
        for c in range(self.FIELD_COLUMNS):
            self.custom_host.columnconfigure(c, weight=1 if c < cols else 0, uniform="fld" if c < cols else "")
        for n, (label, var, ac_id, tip) in enumerate(cells):
            r, c = divmod(n, cols)
            cell = ttk.Frame(self.custom_host)
            cell.grid(row=r, column=c, sticky="ew", padx=(0, 10), pady=(0, 4))
            if var is self.join_var:
                hdr = ttk.Frame(cell)
                hdr.pack(fill="x")
                ttk.Label(hdr, text=label, style="Muted.TLabel").pack(side="left")
                self._visa_rem_lbl = ttk.Label(hdr, textvariable=self.visa_rem_var, style="Muted.TLabel")
                self._visa_rem_lbl.pack(side="right")
                Tooltip(self._visa_rem_lbl,
                        "Remaining visa days = Visa duration (Settings > Doc Packer) − days from today to expected joining date. Placeholder: {visa_remaining}")
            else:
                ttk.Label(cell, text=label, style="Muted.TLabel").pack(anchor="w")
            if var is self.nat_var:
                row_f = ttk.Frame(cell)
                row_f.pack(fill="x")
                e = ttk.Entry(row_f, textvariable=var)
                e.pack(side="left", fill="x", expand=True)
                det_btn = ttk.Button(row_f, text="🌍", width=3, style="Tiny.TButton", command=self.detect_nationality_now)
                det_btn.pack(side="right", padx=(3, 0))
                Tooltip(det_btn, "Detect / fetch nationality from loaded documents and candidate sheets")
                self._nat_fetch = NationalityFetchDropdown(self.app, e, self.nat_var)
            else:
                e = ttk.Entry(cell, textvariable=var)
                e.pack(fill="x")
            if var is self.join_var:
                self._join_fetch = DateFetchDropdown(
                    self.app, e, self.join_var,
                    get_visa_days=lambda: max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90)),
                )
            if ac_id:
                autocomplete(e, ac_id)
            Tooltip(e, tip)
        self._refresh_visa_remaining()
        if not getattr(self, "_phone_traced", False):
            self._phone_traced = True
            self.phone_var.trace_add("write", lambda *_: self._wa_prune())
            self.nat_var.trace_add("write", lambda *_: (self._ai_prune(), self._wa_prune()))
        if keys:
            rows = (len(cells) + cols - 1) // cols
            ttk.Button(self.custom_host, text="Fields…", style="Tiny.TButton",
                       command=lambda: self.app.open_settings(self.id)).grid(row=rows, column=cols - 1, sticky="e")

    def visa_remaining(self, today: dt.date | None = None) -> tuple[int | None, int | None]:
        """Return `(remaining_visa_days, days_until_joining)` using `docpacker.visa_days` (default 90)."""
        visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
        return visa_remaining_days(self.join_var.get(), visa_days, today=today)

    def _refresh_visa_remaining(self) -> None:
        if not hasattr(self, "visa_rem_var"):
            return
        raw = self.join_var.get().strip()
        visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
        if not raw:
            text, color_key = "Visa: —", "muted"
        else:
            rem, _gap = self.visa_remaining()
            if rem is None:
                text, color_key = "Invalid date", "warn"
            elif rem < 0:
                text, color_key = f"Visa: {rem}d (over {visa_days}d)", "err"
            elif rem <= 14:
                text, color_key = f"Visa: {rem}d left", "warn"
            else:
                text, color_key = f"Visa: {rem}d left", "ok"
        self.visa_rem_var.set(text)
        if hasattr(self, "_visa_rem_lbl") and self._visa_rem_lbl.winfo_exists():
            self._visa_rem_lbl.configure(foreground=self.app.theme.p[color_key])

    def values(self) -> dict[str, str]:
        """Placeholder values for the cover, the file name and the folders."""
        name = self.name_var.get().strip()
        visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
        rem, _gap = self.visa_remaining()
        nat_var = getattr(self, "nat_var", None)
        out = {"name": name, "surname": name.split()[-1] if name else "",
               "nationality": nat_var.get().strip() if nat_var is not None else "",
               "joining": self.join_var.get().strip(), "phone": self.phone_var.get().strip(),
               "date": dt.date.today().isoformat(),
               "visa_remaining": "" if rem is None else str(rem), "visa_days": str(visa_days)}
        for label, key in custom_keys(self._custom_labels()).items():
            var = self.custom_vars.get(label)
            out[key] = var.get().strip() if var else ""
        return out

    # ------------------------------------------------------------------ types & context
    def _load_types(self) -> None:
        out = []
        for d in self.get("doctypes") or []:
            try:
                out.append(DocType.from_dict(d))
            except Exception as exc:
                self.log(f"Skipped a broken document type: {exc}", "warn")
        self._types = out

    def _types_changed(self) -> None:
        self._load_types()
        if self.built:
            self.recheck(reassign=True)

    def _type(self, tid: str) -> DocType | None:
        return next((t for t in self._types if t.id == tid), None)

    def _context(self) -> CheckContext:
        name = self.name_var.get().strip()
        surname = name.split()[-1] if name else ""
        joining = parse_any_date(self.join_var.get()) if self.join_var.get().strip() else None
        return CheckContext(name=name, surname=surname, joining=joining, fuzzy_name=self.get("fuzzy_names"),
                            sample_terms=list(self.get("sample_terms") or []), datecheck=self.get("date_checks"),
                            mrz=self.settings.get_bool("ocr.mrz", True), ai=self.ai_ctx())

    # ------------------------------------------------------------------ AI plumbing
    def ai_ctx(self) -> AiContext:
        """Current AI settings + the hooks that let AI answers arrive in the background (UI stays responsive)."""
        ctx = AiContext.from_settings(self.settings)
        ctx.background = self._ai_background
        ctx.on_ready = self._ai_ready
        return ctx

    def _ai_background(self, work, done) -> None:
        self.app.jobs.submit(lambda job: work(), "AI is checking a document", tool=self.id,
                             on_done=lambda _r: done(), on_error=lambda _m: done(), serial_key="docpacker.ai")

    def _ai_ready(self) -> None:
        """An AI answer arrived: re-check everything once (answers are cached, so this is cheap)."""
        if not self.built:
            return
        if self._ai_after:
            self.frame.after_cancel(self._ai_after)
        self._ai_after = self.frame.after(250, lambda: self.recheck(reassign=True))

    def _ai_settings_changed(self) -> None:
        aidocs.clear_cache()
        if self.built and self.entries:
            self._ai_ready()

    def _ctx_changed(self) -> None:
        self._refresh_visa_remaining()
        self._ai_prune()
        self._wa_prune()
        if getattr(self, "_after", None):
            self.frame.after_cancel(self._after)
        self._after = self.frame.after(500, lambda: self.recheck())

    # ------------------------------------------------------------------ AI-filled cover boxes
    _NON_PERSON_DIRS = frozenset({
        "documents", "downloads", "desktop", "scans", "input", "docs input", "docs",
        "inbox", "incoming", "temp", "tmp", "new folder", "whatsapp", "files",
    })

    def _folder_name_guess(self, first_file: str) -> str:
        """A folder named after the person is a good guess for the name (the classic, rules-based way)."""
        if not first_file:
            return ""
        parent_path = Path(first_file).parent
        parent = parent_path.name
        if not parent or parent.lower() in self._NON_PERSON_DIRS:
            return ""
        inp = str(self.get("input_folder") or "").strip() if hasattr(self, "settings") else ""
        if inp:
            try:
                if parent_path.resolve() == Path(inp).resolve():
                    return ""
            except OSError:
                pass
        return parent

    def _var_for(self, key: str) -> tk.StringVar | None:
        if key == "name":
            return self.name_var
        if key == "nationality":
            return getattr(self, "nat_var", None)
        if key == "joining":
            return self.join_var
        if key == "phone":
            return self.phone_var
        for label, k in custom_keys(self._custom_labels()).items():
            if k == key:
                return self.custom_vars.get(label)
        return None

    def _ai_prune(self) -> None:
        """Forget AI-filled values you have edited since (they are yours now) and refresh the note."""
        if not hasattr(self, "ai_filled"):
            return
        for key, val in list(self.ai_filled.items()):
            var = self._var_for(key)
            if var is None or var.get().strip() != val:
                del self.ai_filled[key]
        self._ai_note()

    def _ai_note(self) -> None:
        names = {"name": "Full name", "nationality": "Nationality"}
        for label, k in custom_keys(self._custom_labels()).items():
            names[k] = label
        self.ai_note_var.set("✨ Filled by the AI - please check: " + ", ".join(
            f"{names.get(k, k)} = {v}" for k, v in self.ai_filled.items()) if self.ai_filled else "")

    def _package_docs_for_detection(self) -> list[tuple[str, str, bool]]:
        docs: list[tuple[str, str, bool]] = []
        for e in self.entries.values():
            if e.info is None or e.info.error or e.dtype == EXCLUDED or e.is_part or not e.info.text.strip():
                continue
            t = self._type(e.dtype)
            label = t.name if t else e.name
            is_pp = bool(e.dtype == "passport" or looks_like_passport(e.info.text))
            docs.append((label, e.info.text, is_pp))
        docs.sort(key=lambda d: not d[2])
        return docs

    def _passport_no_hint(self) -> str:
        for label, key in custom_keys(self._custom_labels()).items():
            if "passport" in key:
                var = self.custom_vars.get(label)
                if var and var.get().strip():
                    return var.get().strip()
        return ""

    def detect_nationality_now(self, *, auto: bool = False) -> str:
        """Detect nationality from loaded documents (passports first) with candidate-sheet fetch fallback."""
        if auto and self.nat_var.get().strip():
            return self.nat_var.get().strip()
        docs = self._package_docs_for_detection()
        name = self.name_var.get().strip()
        pp = self._passport_no_hint()
        sources = self.candidate_sheet_sources()
        det = detect_nationality_from_documents(docs, name=name, passport_no=pp, sheet_sources=sources)
        nat = det["nationality"]
        if nat:
            self.nat_var.set(nat)
            src = det["source"] or "documents"
            self.log(f"Detected nationality: {nat} ({src})", "info")
            if not auto:
                self.app.notify(f"Detected nationality: {nat} ({src})", "ok")
            return nat
        if not auto:
            info_box(self.frame, "No nationality could be detected from the loaded documents or candidate sheets.")
        return ""

    def autofill_cover(self, auto: bool = False) -> None:
        """Fill EMPTY cover boxes from the documents (name, custom fields) - modes: Settings > AI > cover values."""
        ai = self.ai_ctx()
        mode = ai.mode("cover")
        if not ai.enabled or mode == "rules":
            if not auto:
                info_box(self.frame, "AI filling is off. Turn on Settings > AI and set 'Cover-page values' to "
                                     "something other than 'Rules only'.")
            return
        docs = []
        for e in self.entries.values():
            if e.info is None or e.info.error or e.dtype == EXCLUDED or e.is_part or not e.info.text.strip():
                continue
            t = self._type(e.dtype)
            docs.append((t.name if t else e.name, e.info.text, bool(looks_like_passport(e.info.text))))
        if not docs:
            if not auto:
                info_box(self.frame, "Add the person's documents first.")
            return
        asks: list[FieldAsk] = []
        if not self.name_var.get().strip():
            asks.append(FieldAsk("name", "Full name of the applicant (the person the documents are about)"))
        nat_var = getattr(self, "nat_var", None)
        if nat_var is not None and not nat_var.get().strip():
            asks.append(FieldAsk("nationality", "Nationality of the applicant (canonical demonym, e.g. Indian, Pakistani)"))
        for label, key in custom_keys(self._custom_labels()).items():
            var = self.custom_vars.get(label)
            if var is not None and not var.get().strip():
                asks.append(FieldAsk(key, label))
        if not asks:
            if not auto:
                info_box(self.frame, "All cover boxes already have a value - nothing to fill.")
            return
        nat_det = detect_nationality_from_documents(
            docs,
            name=self.name_var.get().strip(),
            passport_no=self._passport_no_hint(),
            sheet_sources=self.candidate_sheet_sources(),
        )
        rules_values = {
            "name": self._folder_name_guess(next(iter(self.entries), "")),
            "nationality": nat_det["nationality"],
        }
        require = self.settings.get_bool("ai.require_grounding", True)
        pairs = [(n, t) for n, t, _pp in sorted(docs, key=lambda d: not d[2])]        # passports first

        def work(job):
            return aidocs.fill_cover(ai, pairs, asks, rules_values, require)

        self.status_var.set("✨ The AI is reading the documents to fill the cover boxes…")
        self.app.jobs.submit(work, "AI: filling the cover form", tool=self.id, on_done=lambda r: self._cover_filled(r, auto),
                             on_error=lambda m: self.log(f"AI fill failed: {m}", "error"), serial_key="docpacker.ai")

    def _cover_filled(self, res, auto: bool) -> None:
        for err in res.errors:
            self.log(err, "warn")
        filled = []
        for key, value in res.values.items():
            var = self._var_for(key)
            if var is None or var.get().strip():                       # typed meanwhile: yours wins
                continue
            if res.sources.get(key) == "ai":
                self.ai_filled[key] = value
            var.set(value)
            filled.append(key)
            self.log(f"{key} filled by {'the AI' if res.sources.get(key) == 'ai' else 'the rules'}: {value}", "info")
        self._ai_note()
        self._refresh_summary()
        if not filled and not auto:
            info_box(self.frame, "Nothing could be filled: the documents do not show these values clearly enough.")

    # ------------------------------------------------------------------ adding files
    def accept_files(self, paths: list[str]) -> None:
        return                      # drag & drop is disabled in DocPacker

    def pick_files(self) -> None:
        exts = " ".join(f"*{e}" for e in supported_extensions())
        paths = filedialog.askopenfilenames(title="Add documents", initialdir=self.input_dir(),
                                            filetypes=[("Documents & images", exts), ("All", "*.*")])
        if paths:
            self.add_paths(list(paths))

    def process_folder(self) -> None:
        """Load and recognise all supported documents (and WhatsApp ZIPs) from the configured Input folder."""
        folder_str = str(self.get("input_folder") or "").strip()
        if not folder_str or not Path(folder_str).is_dir():
            if not confirm(self.frame, "No existing input folder is set yet.\n\nChoose an input folder now?"):
                return
            chosen = filedialog.askdirectory(title="Choose Doc Packer input folder", initialdir=self.input_dir())
            if not chosen:
                return
            self.put("input_folder", chosen)
            folder_str = chosen
        folder = Path(folder_str)
        supported = set(supported_extensions())
        it = folder.rglob("*") if self.get("recursive") else folder.glob("*")
        docs: list[str] = []
        zips: list[str] = []
        for f in sorted(it):
            if not f.is_file() or f.name.startswith(("~$", ".")):
                continue
            suf = f.suffix.lower()
            if suf == ".zip":
                zips.append(str(f))
            elif suf in supported:
                docs.append(str(f))
        if not docs and not zips:
            info_box(self.frame, f"No supported documents found in “{folder.name}”.")
            return
        fresh_docs = [f for f in docs if f not in self.entries]
        if not fresh_docs and not zips:
            self.app.notify(f"All files in {folder.name} are already loaded.", "info")
            return
        self.log(f"Processing input folder: {folder}", "info")
        self.add_paths([str(folder), *zips])

    def pick_folder(self) -> None:
        folder = filedialog.askdirectory(title="Folder with the person's documents", initialdir=self.input_dir())
        if folder:
            self.add_paths([folder])

    def add_paths(self, paths: list[str], presets: dict[str, str | None] | None = None) -> None:
        zips = [str(p) for p in paths if str(p).lower().endswith(".zip") and Path(p).is_file()]
        if zips:                                                # a WhatsApp export (or any ZIP of documents)
            self.open_whatsapp(zips)
            paths = [p for p in paths if str(p) not in zips]
        supported = set(supported_extensions())
        files: list[str] = []
        for p in map(Path, paths):
            self._remember_import_dir(p)
            if p.is_dir():
                it = p.rglob("*") if self.get("recursive") else p.glob("*")
                files.extend(
                    str(f) for f in sorted(it)
                    if f.is_file() and not f.name.startswith(("~$", ".")) and f.suffix.lower() in supported
                )
            elif p.is_file():
                files.append(str(p))
        files = [f for f in dict.fromkeys(files) if f not in self.entries]
        if not files:
            return
        if not self.name_var.get().strip() and str(Path(files[0]).parent) not in self._wa_dirs:   # a folder named after the person is a good guess
            guess = self._folder_name_guess(files[0])
            if guess:
                self.name_var.set(guess)
        for f in files:
            self.entries[f] = Entry(f)
            tid = (presets or {}).get(f)
            if tid:                                             # the type was chosen by hand in the WhatsApp window
                self.entries[f].auto, self.entries[f].dtype, self.entries[f].score = False, tid, 1.0
            self.table.add({"file": Path(f).name, "type": "reading…", "score": "", "status": "", "pages": ""}, iid=f,
                           tags=("busy",))
        cfg = ocr.OcrConfig.from_settings(self.settings)
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=cfg.mrz, deskew=cfg.deskew, page_images=True)

        ai0, types0 = self.ai_ctx(), list(self._types)
        thr0 = self.settings.get_int("match.fuzzy_threshold", 80) / 100
        want_split = bool(self.get("auto_split"))

        def work(job):
            out = []
            for n, f in enumerate(files):
                if job.cancelled:
                    break
                job.progress(n, len(files), Path(f).name)
                info = read_document(f, cfg, opts)
                if ai0.mode("doctype") != "rules" and not info.error:       # ask the AI here, off the UI thread;
                    job.progress(n, len(files), f"AI: {Path(f).name}")      # the answers are cached for the table
                    try:
                        aidocs.recognise(types0, info, Path(f).name, thr0, ai0, blocking=True)
                        if want_split and len(info.page_texts) > 1:
                            aidocs.page_labels(types0, info, thr0, ai0, blocking=True)
                    except Exception as exc:                                  # never lose the file because of the AI
                        self.app.bridge.call(self.log, f"AI could not read {Path(f).name}: {exc}", "warn")
                out.append((f, info))
            return out

        self.app.jobs.submit(work, f"Reading {len(files)} file(s)", tool=self.id, on_done=self._read_done,
                             on_error=lambda m: self.log(f"Reading failed: {m}", "error"), serial_key="docpacker.read")

    def _read_done(self, results) -> None:
        batch: list[Entry] = []
        for path, info in results or []:
            e = self.entries.get(path)
            if e is None:
                continue
            e.info, e.busy = info, False
            if info.kind == "pdf" and info.page_rot:
                e.rot = {i: r % 360 for i, r in enumerate(info.page_rot) if r % 360}
            batch.append(e)
        self._recognise_batch(batch)
        self._dedupe_notice()
        if self.get("auto_split"):
            thr = self.settings.get_int("match.fuzzy_threshold", 80) / 100
            ai = self.ai_ctx()
            for path, _info in results or []:
                e = self.entries.get(path)
                groups = detect_groups(self._types, e.full or e.info, thr, ai, blocking=False) if e and e.info and e.auto else []
                if groups:
                    self.split_entry(e, [(None, pages) for _tid, pages in groups])
                    self.log(f"{e.name}: split into {len(groups)} documents", "info")
        self.recheck()
        if self.settings.get_bool("docpacker.detect_nationality", True) and not self.nat_var.get().strip():
            self.detect_nationality_now(auto=True)
        if self.get("ai_autofill"):
            self.autofill_cover(auto=True)
        self._wa_split_next()

    # ------------------------------------------------------------------ WhatsApp import (the window is ui/whatsapp_import.py)
    def open_whatsapp(self, zips: list[str] | None = None) -> None:
        if not zips:
            zips = list(filedialog.askopenfilenames(title="WhatsApp export (ZIP)", initialdir=self.input_dir(),
                                                    filetypes=[("ZIP files", "*.zip"), ("All", "*.*")]))
            if not zips:
                return
        dlg = self._wa_dialog
        if dlg is not None and dlg.top.winfo_exists():
            dlg.add_zips(zips)
            dlg.lift()
            return
        self._wa_dialog = WhatsAppImport(self.frame, self, zips)

    # -- what the window asks of us
    def wa_types(self) -> list[DocType]:
        return [t for t in self._types if t.enabled]

    def wa_supported(self) -> list[str]:
        return list(supported_extensions())

    def wa_field_choices(self) -> list[tuple[str, str]]:
        """The boxes a WhatsApp message can fill."""
        out = [("name", "Full name"), ("nationality", "Nationality"), ("joining", "Joining date"), ("phone", "Phone")]
        return out + [(k, label) for label, k in custom_keys(self._custom_labels()).items()]

    def wa_current(self, key: str) -> str:
        var = self._var_for(key)
        return var.get() if var is not None else ""

    def wa_apply_field(self, key: str, value: str) -> None:
        var = self._var_for(key)
        if var is None:
            return
        var.set(value)
        self.ai_filled.pop(key, None)                           # it is from WhatsApp now, not from the AI
        self.wa_filled[key] = value.strip()
        self._ai_note()
        self._wa_note()

    def wa_add_field(self, label: str) -> tuple[str, str] | None:
        labels = self._custom_labels()
        if label not in labels:
            self.put("custom_fields", labels + [label])         # the boxes are rebuilt by the settings subscription
        key = custom_keys(self._custom_labels()).get(label)
        return (key, label) if key else None

    def wa_fill_person(self, person, replace: bool = False) -> list[str]:
        """Name and phone of the person from the chat.  What you typed yourself is kept unless you asked to replace it."""
        done = []
        for key, label, val in (("name", "name", person.name), ("phone", "phone", person.phone)):
            if not val:
                continue
            cur = self.wa_current(key).strip()
            if cur == val:
                continue
            if cur and not replace:
                continue
            if cur and cur != self.wa_filled.get(key) and not confirm(
                    self.frame, f"Replace {label} “{cur}” with “{val}” from WhatsApp?"):
                continue
            self.wa_apply_field(key, val)
            done.append(label)
        return done

    def wa_people_get(self, key: str) -> str:
        return str((self.settings.get("docpacker.wa_people", {}) or {}).get(key, ""))

    def wa_people_set(self, key: str, sender: str) -> None:
        people = dict(self.settings.get("docpacker.wa_people", {}) or {})
        people[key] = sender
        self.settings.set("docpacker.wa_people", people)

    def wa_import(self, items: list[tuple], note: str = "") -> None:
        """items: (path, type id | None, several documents, "from Ahmed, 14 Jan").  The files are read like any others."""
        presets: dict[str, str | None] = {}
        fresh: list[str] = []
        for path, tid, several, source in items:
            self._wa_dirs.add(str(Path(path).parent))
            if tid:
                presets[path] = tid
            if several and path not in self._wa_split:
                self._wa_split.append(path)
            if source:
                self._wa_sources[path] = source
            if path in self.entries:
                if tid:
                    self.assign([path], tid)
            else:
                fresh.append(path)
        if fresh:
            self.add_paths(fresh, presets)
        elif self._wa_split:
            self._wa_split_next()
        self.log(f"{note or 'WhatsApp'}: {len(items)} file(s) added", "info")
        for path, _t, _s, source in items:
            if source:
                self.log(f"{Path(path).name} - {source}", "info")

    def wa_closed(self, keep: list[str]) -> None:
        self._wa_dirs |= set(keep)
        self._wa_dialog = None

    # -- bookkeeping
    def _wa_prune(self) -> None:
        """Forget WhatsApp-filled values you edited since (they are yours now) and refresh the note."""
        if not hasattr(self, "wa_filled"):
            return
        for key, val in list(self.wa_filled.items()):
            var = self._var_for(key)
            if var is None or var.get().strip() != val:
                del self.wa_filled[key]
        self._wa_note()

    def _wa_note(self) -> None:
        names = {"name": "Full name", "nationality": "Nationality", "joining": "Joining date", "phone": "Phone"}
        for label, k in custom_keys(self._custom_labels()).items():
            names[k] = label
        self.wa_note_var.set("💬 Taken from WhatsApp - please check: " + ", ".join(
            f"{names.get(k, k)} = {v}" for k, v in self.wa_filled.items()) if self.wa_filled else "")

    def _wa_split_next(self) -> None:
        """Open the split view of the next file you marked 'several documents' (once it has been read)."""
        while self._wa_split:
            path = self._wa_split[0]
            e = self.entries.get(path)
            if e is None:
                self._wa_split.pop(0)
                continue
            if e.busy or e.info is None:
                return                                          # still being read: _read_done calls us again
            self._wa_split.pop(0)
            if e.info.error or e.is_part:
                continue
            if self._wa_split:
                self.log(f"{len(self._wa_split)} more file(s) wait for their split view", "info")
            self.split_dialog(e.key)
            return

    def _wa_cleanup(self) -> None:
        """Delete the unzipped copies (chats are private); the ZIPs are never touched."""
        dirs = getattr(self, "_wa_dirs", None)
        if not dirs:
            return
        import shutil
        for d in list(dirs):
            shutil.rmtree(d, ignore_errors=True)
        dirs.clear()

    def _dedupe_notice(self) -> None:
        seen: dict[str, str] = {}
        for e in self.entries.values():
            h = e.info.hash if e.info else ""
            if h and h in seen:
                self.log(f"{e.name} is an exact copy of {seen[h]}", "warn")
            elif h:
                seen[h] = e.name

    # ------------------------------------------------------------------ recognition & checks
    def _recognise(self, e: Entry) -> None:
        if e.info is None or e.info.error or not e.auto:
            return
        thr = self.settings.get_int("match.fuzzy_threshold", 80) / 100
        taken = {x.dtype for x in self.entries.values() if x is not e and x.dtype not in (UNASSIGNED, EXCLUDED)}
        rec = aidocs.recognise(self._types, e.info, e.name, thr, self.ai_ctx(), taken, blocking=False)
        e.dtype, e.score = rec.dtype, rec.score
        e.src, e.reason, e.pending, e.conflict = rec.source, rec.reason, rec.pending, rec.conflict
        if rec.error and (e.key, rec.error) not in self._ai_warned:
            self._ai_warned.add((e.key, rec.error))
            self.log(f"{e.name}: {rec.error} - the other method was used", "warn")

    def _recognise_batch(self, entries: list[Entry]) -> None:
        """Recognise a batch of entries in margin-first order so unambiguous docs claim types first."""
        auto_entries = [e for e in entries if e.auto and e.info is not None and not e.info.error]
        if not auto_entries:
            return
        thr = self.settings.get_int("match.fuzzy_threshold", 80) / 100
        for e in auto_entries:
            e.dtype = UNASSIGNED
        ordered = aidocs.batch_order(self._types, [(e.key, e.info, e.name) for e in auto_entries], thr)
        by_key = {e.key: e for e in auto_entries}
        for key in ordered:
            e = by_key.get(key)
            if e is not None:
                self._recognise(e)

    def _evaluate(self, e: Entry, ctx: CheckContext) -> None:
        e.results = []
        t = self._type(e.dtype)
        if e.info is None or t is None:
            return
        for ch in t.checks:
            if not ch.enabled:
                continue
            status, detail = run_check(ch, e.info, ctx)
            if status == "manual" and ch.label in e.manual_ok:
                status = "manual_ok"
            e.results.append((ch.label, status, detail))

    def recheck(self, reassign: bool = False) -> None:
        if not self.built:
            return
        ctx = self._context()
        if reassign:
            self._recognise_batch([e for e in self.entries.values() if not e.busy and e.auto])
        for e in self.entries.values():
            if e.busy:
                continue
            self._evaluate(e, ctx)
            self._refresh_row(e)
        self._refresh_summary()
        self._show_checks()

    def _refresh_row(self, e: Entry) -> None:
        t = self._type(e.dtype)
        if e.busy:
            return
        if e.info is not None and e.info.error:
            typ, status, tag = "⚠ unreadable", e.info.error[:60], "fail"
        elif e.dtype == EXCLUDED:
            typ, status, tag = "(excluded)", "", "busy"
        elif e.pending and t is None:
            typ, status, tag = "✨ AI is reading…", "", "busy"
        elif t is None:
            typ, status, tag = "? not recognised", "", "warn"
        else:
            worst = e.worst()
            typ = t.name + ("" if e.auto else "  ✎") + ("  ✨" if e.auto and e.src == "ai" else "") + \
                  ("  ⚠" if e.conflict else "")
            status = {"ok": "✔ all good", "manual_ok": "✔ all good", "info": "✔ ok"}.get(worst, "")
            if not status:
                n = sum(1 for _l, s, _d in e.results if s == worst)
                status = {"fail": f"✘ {n} failed", "warn": f"! {n} warning(s)", "manual": f"☐ {n} to confirm"}.get(worst, worst)
            tag = {"fail": "fail", "warn": "warn", "manual": "manual"}.get(worst, "ok")
        pages = (len(e.pages) if e.pages is not None else (e.info.pages if e.info else 0)) or ""
        label = e.name + (f"  [p. {format_page_ranges(e.pages)}]" if e.is_part and e.pages else "")
        self.table.update_row(e.key, {"file": label, "type": typ, "score": f"{e.score:.0%}" if e.score and t else "",
                                      "status": status, "pages": pages}, tags=(tag,))

    def _missing(self) -> list[DocType]:
        have = {e.dtype for e in self.entries.values() if not e.busy}
        return [t for t in self._types if t.enabled and t.required and t.id not in have]

    def _problems(self) -> int:
        return sum(1 for e in self.entries.values() if e.dtype not in (UNASSIGNED, EXCLUDED) and e.worst() in ("fail",))

    def _refresh_summary(self) -> None:
        if not self.entries:
            self.status_var.set("Add the person's files (use Add files / Add folder).")
            return
        miss = self._missing()
        warn = sum(1 for e in self.entries.values() if e.worst() in ("warn", "manual"))
        unk = sum(1 for e in self.entries.values() if e.dtype == UNASSIGNED and not e.busy)
        parts = [f"{len(self.entries)} file(s)"]
        parts.append("MISSING: " + ", ".join(t.name for t in miss) if miss else "all required documents present")
        if self._problems():
            parts.append(f"{self._problems()} file(s) with failed checks")
        if warn:
            parts.append(f"{warn} with warnings / things to confirm")
        if unk:
            parts.append(f"{unk} not recognised (right-click → assign)")
        self.status_var.set("  •  ".join(parts))

    # ------------------------------------------------------------------ selection, viewer, checks
    def _selected(self, ids: list[str]) -> None:
        self._show_checks()
        e = self.entries.get(ids[0]) if ids else None
        if e is None:
            return
        fix = e.info.fix if e.info and e.info.kind == "image" else None
        self.viewer.show(e.path, e.rot, fix)

    def _rotated(self, page: int, total: int) -> None:
        ids = self.table.selection()
        e = self.entries.get(ids[0]) if ids else None
        if e is not None:
            if total:
                e.rot[page] = total
            else:
                e.rot.pop(page, None)

    def _show_checks(self) -> None:
        self.checks.delete(*self.checks.get_children())
        ids = self.table.selection()
        e = self.entries.get(ids[0]) if ids else None
        if e is None:
            return
        if e.info is not None and e.info.error:
            self.checks.insert("", "end", values=("✘", "Could not read the file", e.info.error), tags=("fail",))
        if e.auto and e.src == "ai":
            self.checks.insert("", "end", values=("✨", "Recognised by the AI", e.reason or "no reason given"))
        elif e.auto and e.src == "rules" and e.reason:
            self.checks.insert("", "end", values=("ℹ", "Auto-recognised", e.reason))
        if e.conflict:
            other = self._type(e.conflict)
            self.checks.insert("", "end", values=("⚠", "The other method disagrees",
                                                  f"it chose '{other.name if other else e.conflict}'"), tags=("warn",))
        if e.pending:
            self.checks.insert("", "end", values=("✨", "AI is reading this file…", "the list updates by itself"))
        for i, (label, status, detail) in enumerate(e.results):
            tag = {"fail": "fail", "warn": "warn", "ok": "ok", "manual_ok": "ok"}.get(status, "")
            self.checks.insert("", "end", iid=str(i), values=(SYMBOL.get(status, "?"), label, detail), tags=(tag,))

    def _toggle_manual(self, _e) -> None:
        sel, ids = self.checks.selection(), self.table.selection()
        if not sel or not ids or not sel[0].isdigit():
            return
        e = self.entries[ids[0]]
        label, status, _d = e.results[int(sel[0])]
        if status not in ("manual", "manual_ok"):
            return
        e.manual_ok ^= {label}
        self._evaluate(e, self._context())
        self._refresh_row(e)
        self._show_checks()
        self._refresh_summary()

    # ------------------------------------------------------------------ manual editing
    def _menu(self, ev) -> None:
        iid = self.table.tree.identify_row(ev.y)
        if iid and iid not in self.table.selection():
            self.table.tree.selection_set(iid)
        ids = self.table.selection()
        if not ids:
            return
        m = tk.Menu(self.table.tree, tearoff=False)
        sub = tk.Menu(m, tearoff=False)
        for t in self._types:
            sub.add_command(label=t.name, command=lambda tid=t.id: self.assign(ids, tid))
        sub.add_separator()
        sub.add_command(label="Exclude from the package", command=lambda: self.assign(ids, EXCLUDED))
        sub.add_command(label="Recognise automatically again", command=lambda: self.assign(ids, UNASSIGNED))
        m.add_cascade(label="Assign to…", menu=sub)
        m.add_command(label="Split into documents… (one file, several documents)", command=lambda: self.split_dialog(ids[0]))
        if self.entries[ids[0]].is_part:
            m.add_command(label="Undo split (back to one document)", command=lambda: self.unsplit(self.entries[ids[0]].path))
        m.add_command(label="Pages (rotate / reorder / delete)…", command=lambda: self.edit_pages(ids[0]))
        m.add_command(label="Open file", command=lambda: open_path(self.entries[ids[0]].path))
        m.add_separator()
        m.add_command(label="Remove from the list", command=self.remove_selected)
        m.tk_popup(ev.x_root, ev.y_root)

    def assign(self, ids: list[str], tid: str) -> None:
        for i in ids:
            e = self.entries.get(i)
            if e is None:
                continue
            if tid == UNASSIGNED:
                e.auto, e.dtype = True, UNASSIGNED
                self._recognise(e)
            else:
                e.auto, e.dtype, e.score = False, tid, 1.0 if tid != EXCLUDED else 0.0
            e.manual_ok.clear()
        self.recheck()

    def remove_selected(self) -> None:
        ids = self.table.selection()
        for i in ids:
            self.entries.pop(i, None)
        self.table.remove(ids)
        self.viewer.clear()
        self.recheck()

    # -- Clear: empties the list and every box, and removes the files of the folder they were imported from
    def _remember_import_dir(self, p: Path) -> None:
        folder = p if p.is_dir() else p.parent
        key = str(folder)
        if key in self._wa_dirs:                                # unzipped WhatsApp folders are cleaned separately
            return
        self._import_dirs[key] = self._import_dirs.get(key, False) or (p.is_dir() and bool(self.get("recursive")))

    @staticmethod
    def _unsafe_folder(folder: Path) -> bool:
        """Never wipe a drive root, the home folder or its standard folders (Desktop, Documents, Downloads ...)."""
        try:
            f = folder.resolve()
        except OSError:
            return True
        home = Path.home().resolve()
        shared = {home, *(home / n for n in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music", "OneDrive"))}
        return f == Path(f.anchor) or len(f.parts) <= 2 or f in shared or f in home.parents

    def _files_to_delete(self) -> tuple[list[Path], list[str]]:
        """(files, folders skipped for safety).  The package built in this session is kept."""
        keep = {Path(self.last_output).resolve()} if self.last_output else set()
        files: dict[Path, None] = {}
        skipped: list[str] = []
        for folder, deep in self._import_dirs.items():
            fp = Path(folder)
            if not fp.is_dir():
                continue
            if self._unsafe_folder(fp):
                skipped.append(folder)
                continue
            for f in (fp.rglob("*") if deep else fp.glob("*")):
                try:
                    if f.is_file() and not f.is_symlink() and f.resolve() not in keep:
                        files[f] = None
                except OSError:
                    continue
        return list(files), skipped

    @staticmethod
    def _recycle(path: Path) -> bool:
        """Move to the Recycle Bin when possible (True); otherwise delete for good (False)."""
        try:
            from send2trash import send2trash
        except ImportError:
            path.unlink()
            return False
        send2trash(str(path))
        return True

    def _reset_fields(self) -> None:
        if hasattr(self, "_join_fetch") and self._join_fetch is not None:
            self._join_fetch.hide()
        if hasattr(self, "_nat_fetch") and self._nat_fetch is not None:
            self._nat_fetch.hide()
        for var in (self.name_var, self.nat_var, self.join_var, self.phone_var, *self.custom_vars.values()):
            var.set("")
        self.ai_filled.clear()
        self.wa_filled.clear()
        self.ai_note_var.set("")
        self.wa_note_var.set("")

    def clear(self) -> None:
        files, skipped = self._files_to_delete()
        has_fields = any(v.get().strip() for v in (self.name_var, self.nat_var, self.join_var, self.phone_var,
                                                   *self.custom_vars.values()))
        if not (self.entries or files or has_fields):
            return
        msg = "Clear the list and all the boxes?"
        if files:
            try:
                import send2trash  # noqa: F401
                how = "moved to the Recycle Bin"
            except ImportError:
                how = "DELETED FOR GOOD (cannot be undone - install 'send2trash' to use the Recycle Bin instead)"
            folders = "\n".join(f"   • {d}" for d, _ in self._import_dirs.items() if not self._unsafe_folder(Path(d)))
            msg += (f"\n\n{len(files)} file(s) in the folder(s) the documents came from will be {how}:\n{folders}\n\n"
                    "This includes files that were not added to the list.")
        if skipped:
            msg += "\n\nNot touched (too important to wipe): " + ", ".join(skipped)
        if not confirm(self.frame, msg):
            return
        self.viewer.clear()                                     # let go of the files before deleting them
        try:
            self.app.renderer.clear()
        except Exception:
            _log.debug("ignored error", exc_info=True)
        self.entries.clear()
        self.table.clear()
        self.checks.delete(*self.checks.get_children())
        self._reset_fields()
        self._wa_sources.clear()
        self._wa_split.clear()
        self._wa_cleanup()
        self._import_dirs.clear()
        self.last_output = ""
        self._refresh_summary()
        failed, trashed = [], 0
        for f in files:
            try:
                trashed += self._recycle(f)
            except Exception as exc:
                failed.append(f"{f.name} ({exc})")
        if files:
            self.log(f"Cleared: {len(files) - len(failed)} file(s) removed from the imported folder(s)", "info")
        if failed:
            error(self.frame, f"{len(failed)} file(s) could not be deleted (open in another program?):\n"
                  + "\n".join(failed[:8]) + (" …" if len(failed) > 8 else ""))

    def on_close(self) -> None:
        self._wa_cleanup()                                 # unzipped WhatsApp chats are private: never leave them behind

    def edit_pages(self, iid: str | None = None) -> None:
        ids = self.table.selection()
        iid = iid or (ids[0] if ids else "")
        e = self.entries.get(iid)
        if e is None or e.busy:
            return
        try:
            total = self.app.renderer.page_count(e.path)
        except Exception as exc:
            error(self.frame, f"Cannot open the pages: {exc}")
            return
        top, body = modal(self.frame, f"Pages of {e.name}", 860, 600)
        ttk.Label(body, text="Click to select, drag to reorder, ⟳ rotate, 🗑 remove a page from the package.",
                  style="Muted.TLabel").pack(anchor="w")
        grid = ThumbGrid(body, self.app)
        grid.pack(fill="both", expand=True, pady=6)
        kept = e.pages if e.pages is not None else list(range(total))
        fix = e.info.fix if e.info and e.info.kind == "image" else None
        grid.set_items([ThumbItem(e.path, p, e.rot.get(p, 0), fix, label=f"page {p + 1}") for p in kept])

        def apply() -> None:
            order = [it.page for it in grid.items]
            e.pages = None if order == list(range(total)) else order
            e.rot = {it.page: it.rotation for it in grid.items if it.rotation}
            top.destroy()
            self._refresh_row(e)
            if self.table.selection() and self.table.selection()[0] == e.key:
                self._selected([e.key])

        row = ttk.Frame(body)
        row.pack(fill="x")
        ttk.Button(row, text="Reset", command=lambda: grid.set_items(
            [ThumbItem(e.path, p, 0, fix, label=f"page {p + 1}") for p in range(total)])).pack(side="left")
        ttk.Button(row, text="Apply", style="Accent.TButton", command=apply).pack(side="right")
        ttk.Button(row, text="Cancel", command=top.destroy).pack(side="right", padx=6)

    # ------------------------------------------------------------------ one file, several documents
    def _drop_parts(self, path: str) -> None:
        keys = [k for k, x in self.entries.items() if x.path == path and k != path]
        for k in keys:
            del self.entries[k]
        self.table.remove(keys)

    def split_entry(self, e: Entry, groups: list[tuple[str | None, list[int]]]) -> None:
        """Make `e` (a whole file) one entry per group: (type id | None = recognise it, 0-based pages)."""
        base = e.full or e.info
        if base is None:
            return
        self._drop_parts(e.path)
        e.full = base
        for n, (tid, pages) in enumerate(groups):
            if n == 0:
                part = e
            else:
                part = Entry(e.path, key=f"{e.path}::{n + 1}", busy=False, rot=dict(e.rot))
                self.entries[part.key] = part
                self.table.add({"file": e.name, "type": "", "score": "", "status": "", "pages": ""}, iid=part.key)
            part.info, part.pages, part.manual_ok = page_info(base, pages), list(pages), set()
            if tid:
                part.auto, part.dtype, part.score = False, tid, 1.0 if tid != EXCLUDED else 0.0
            else:
                part.auto, part.dtype, part.score = True, UNASSIGNED, 0.0
                self._recognise(part)
        if self._wa_split:                                      # more files from WhatsApp wait for their split view
            self.frame.after(300, self._wa_split_next)

    def unsplit(self, path: str) -> None:
        root = self.entries.get(path)
        if root is None or root.full is None:
            return
        self._drop_parts(path)
        root.info, root.full, root.pages, root.manual_ok = root.full, None, None, set()
        root.auto, root.dtype, root.score = True, UNASSIGNED, 0.0
        self._recognise(root)
        self.recheck()

    def split_dialog(self, iid: str) -> None:
        sel = self.entries.get(iid)
        root = self.entries.get(sel.path) if sel else None
        if root is None or root.busy or root.info is None or root.info.error:
            info_box(self.frame, "Select a file that was read successfully.")
            return
        base = root.full or root.info
        total = base.pages or len(base.page_texts) or 1
        thr = self.settings.get_int("match.fuzzy_threshold", 80) / 100
        AUTO, SKIP = "(recognise automatically)", "(exclude from the package)"
        by_name = {t.name: t.id for t in self._types}
        names = list(by_name) + [AUTO, SKIP]

        def label_of(tid: str | None) -> str:
            t = self._type(tid or "")
            return t.name if t else SKIP if tid == EXCLUDED else AUTO

        top, body = modal(self.frame, f"One file, several documents - {root.name}", 660, 460)
        ttk.Label(body, wraplength=620, style="Muted.TLabel",
                  text=f"This file has {total} page(s). Add one row per document: its type and its pages (e.g. 1-2, 5). "
                       "Pages left out of every row are not put in the package.").pack(anchor="w")
        host = ttk.Frame(body)
        host.pack(fill="both", expand=True, pady=8)
        rows: list[tuple[tk.StringVar, tk.StringVar, ttk.Frame]] = []

        def add_row(type_label: str = AUTO, pages: str = "") -> None:
            fr = ttk.Frame(host)
            fr.pack(fill="x", pady=2)
            tv, pv = tk.StringVar(value=type_label), tk.StringVar(value=pages)
            ttk.Combobox(fr, textvariable=tv, values=names, state="readonly", width=34).pack(side="left")
            ttk.Label(fr, text="pages").pack(side="left", padx=(10, 4))
            ttk.Entry(fr, textvariable=pv, width=16).pack(side="left")
            item = (tv, pv, fr)
            ttk.Button(fr, text="✕", width=3, style="Tiny.TButton",
                       command=lambda: (rows.remove(item), fr.destroy())).pack(side="left", padx=6)
            rows.append(item)

        def fill(groups: list[tuple[str | None, list[int]]]) -> None:
            for _tv, _pv, fr in rows:
                fr.destroy()
            rows.clear()
            for tid, pages in groups:
                add_row(label_of(tid), format_page_ranges(pages))

        def current() -> list[tuple[str | None, list[int]]]:
            parts = [x for x in self.entries.values() if x.path == root.path and x.pages is not None]
            return [(x.dtype, x.pages or []) for x in parts] if root.full is not None else [(root.dtype, list(range(total)))]

        def show_suggestion(groups) -> None:
            if not top.winfo_exists():
                return
            if groups:
                fill(groups)
            else:
                info_box(top, "The pages all look like one document. Add the rows yourself.")

        def suggest() -> None:
            ai = self.ai_ctx()
            if ai.mode("doctype") == "rules":
                show_suggestion(detect_groups(self._types, base, thr))
                return
            types_now = list(self._types)
            self.app.jobs.submit(lambda job: detect_groups(types_now, base, thr, ai, blocking=True),
                                 "AI: looking at the pages", tool=self.id, on_done=show_suggestion,
                                 on_error=lambda m: self.log(f"Suggestion failed: {m}", "error"), serial_key="docpacker.ai")

        def free_pages() -> str:
            used: set[int] = set()
            for _tv, pv, _fr in rows:
                try:
                    used |= set(parse_page_ranges(pv.get(), total))
                except ValueError:
                    pass
            return format_page_ranges([p for p in range(total) if p not in used])

        def apply() -> None:
            groups: list[tuple[str | None, list[int]]] = []
            for tv, pv, _fr in rows:
                text = pv.get().strip()
                if not text:
                    continue
                try:
                    pages = parse_page_ranges(text, total)
                except ValueError as exc:
                    error(top, str(exc))
                    return
                if not pages:
                    error(top, f"'{text}' has no page in this file ({total} pages).")
                    return
                lab = tv.get()
                groups.append((EXCLUDED if lab == SKIP else by_name.get(lab), pages))
            if not groups:
                error(top, "Give at least one document its pages.")
                return
            top.destroy()
            if len(groups) == 1 and sorted(groups[0][1]) == list(range(total)):      # not a split after all
                self.unsplit(root.path)
                self.assign([root.key], groups[0][0] or UNASSIGNED)
            else:
                self.split_entry(root, groups)
                self.recheck()

        fill(current())
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        ttk.Button(bar, text="Add document", command=lambda: add_row(AUTO, free_pages())).pack(side="left")
        ttk.Button(bar, text="Suggest from page contents", command=suggest).pack(side="left", padx=6)
        ttk.Button(bar, text="Apply", style="Accent.TButton", command=apply).pack(side="right")
        ttk.Button(bar, text="Cancel", command=top.destroy).pack(side="right", padx=6)

    # ------------------------------------------------------------------ candidate info pop-up
    def candidate_sheet_sources(self) -> list[SheetSource]:
        """Return configured candidate sheets for DocPacker (falling back to Candidate Lookup if empty)."""
        return resolve_tool_sheet_sources(
            self.settings,
            "docpacker",
            col_key="info_name_column",
            own_label="DocPacker sheet",
            fallback_chain=[("candidate_lookup", "info_name_column", "Candidate Lookup sheet")],
        )

    def show_candidate_info(self) -> None:
        """One click: a pop-up with the candidate's row from the configured sheet(s)."""
        name = self.name_var.get().strip()
        sources = self.candidate_sheet_sources()
        if not sources:
            if confirm(self.frame, "No candidates sheet is chosen yet.\n\nOpen the settings to choose one?"):
                self.app.open_settings(self.id)
            return
        if not name:
            info_box(self.frame, "Type the candidate's name first.")
            return
        def apply_hit(hit) -> None:
            fmap = hit.field_map()
            filled = []
            for key, var in (("name", self.name_var), ("nationality", self.nat_var), ("phone", self.phone_var)):
                val = fmap.get(key, "")
                if key == "nationality" and val:
                    val = normalize_nationality(val)
                if val and not var.get().strip():
                    var.set(val)
                    filled.append(key)
            if filled:
                self.app.notify("Filled from candidate sheet: " + ", ".join(filled), "ok")

        show_candidate_info_popup(
            self.frame,
            self.app,
            name,
            settings_tool_id=self.id,
            on_apply=apply_hit,
            sources=sources,
        )

    # ------------------------------------------------------------------ package
    def ordered_pieces(self) -> list[tuple[Entry, Piece]]:
        rank = {t.id: i for i, t in enumerate(self._types)}
        use = []
        for e in self.entries.values():
            if e.busy or (e.info is not None and e.info.error) or e.dtype == EXCLUDED:
                continue
            if e.dtype == UNASSIGNED and not self.get("include_unassigned"):
                continue
            use.append(e)
        use.sort(key=lambda e: rank.get(e.dtype, 10 ** 6))
        out = []
        for e in use:
            t = self._type(e.dtype)
            fix = e.info.fix if e.info and e.info.kind == "image" else None
            out.append((e, Piece(e.path, pages=e.pages, page_rotate=dict(e.rot), fix=fix or None,
                                 title=t.name if t else e.name)))
        return out

    def _package_name(self, vals: dict[str, str] | None = None) -> str:
        vals = dict(vals or self.values())
        vals["name"] = vals["name"] or "package"
        try:
            stem = render(self.get("output_name") or "{name} - package", vals)
        except ValueError:
            stem = vals["name"]
        return tidy_filename(stem) or "package"

    def build_package(self) -> None:
        pairs = self.ordered_pieces()
        if not pairs:
            info_box(self.frame, "There is nothing to put in the package yet.")
            return
        issues = []
        if self._missing():
            issues.append("missing: " + ", ".join(t.name for t in self._missing()))
        if self._problems():
            issues.append(f"{self._problems()} file(s) failed their checks")
        if issues and not confirm(self.frame, "The package has problems (" + "; ".join(issues) + ").\n\nBuild it anyway?"):
            return
        if self.get("ai_confirm_build"):
            ai_docs = [e.name for e, _p in pairs if e.auto and e.src == "ai"]
            if ai_docs or self.ai_filled:
                lines = []
                if ai_docs:
                    lines.append(f"{len(ai_docs)} document(s) were recognised by the AI (marked ✨): " + ", ".join(ai_docs[:6])
                                 + (" …" if len(ai_docs) > 6 else ""))
                if self.ai_filled:
                    lines.append("Values filled by the AI: " + ", ".join(f"{k} = {v}" for k, v in self.ai_filled.items()))
                if not confirm(self.frame, "\n\n".join(lines) + "\n\nHave you checked them? (Assign a type by hand or edit "
                                           "a box to confirm it yourself.)\n\nBuild the package now?"):
                    return
        vals = self.values()
        base = Path(self.get("output_folder") or Path(pairs[0][0].path).parent)
        folder = base / render_folder(self.get("output_subfolder") or "", {**vals, "name": vals["name"] or "package"})
        out = folder / f"{self._package_name(vals)}.pdf"
        if out.exists():
            n = 2
            while (folder / f"{out.stem} ({n}).pdf").exists():
                n += 1
            out = folder / f"{out.stem} ({n}).pdf"
        opts = AssembleOptions(page_size=self.get("page_size"), bookmarks=self.get("bookmarks"),
                               page_numbers=self.get("page_numbers"), watermark=self.get("watermark"),
                               cover_pages=1 if self.get("cover") else 0,
                               metadata={"title": self._package_name(vals), "author": vals["name"],
                                         "creator": "Utils Hub"},
                               libreoffice_cmd=self.settings.get("ocr.libreoffice_cmd"))
        pieces = [p for _e, p in pairs]
        names = [e for e, _p in pairs]
        level, target = self.get("compression"), int(self.get("max_mb") * 1024 * 1024)
        report = self.report_text()
        missing = [t.name for t in self._missing()]
        rows = [(self._type(e.dtype).name if self._type(e.dtype) else e.name, e.worst()) for e in names]
        write_report = self.get("write_report")
        cover_vals = {**vals, "name": vals["name"] or "unnamed", "count": str(len(rows))}
        cover_cfg = dict(title=self.get("cover_title"), lines=list(self.get("cover_lines") or []),
                         checklist=self.get("cover_checklist"), refs=self.get("cover_page_refs"),
                         missing=self.get("cover_missing"))
        parts_tpl, parts_name = self.get("parts_folder") or "", self.get("parts_name") or "{doctype}"
        part_jobs = [(i, rows[i][0], Path(e.path).stem, p) for i, (e, p) in enumerate(pairs)] if parts_tpl else []
        record = {**vals, "documents": "; ".join(r[0] for r in rows), "missing": "; ".join(missing),
                  "failed_files": self._problems()}

        def cover(doc, starts) -> None:
            if not opts.cover_pages or not len(doc):
                return
            draw_cover(doc[0], cover_vals, cover_cfg, rows, starts, missing)

        def work(job):
            folder.mkdir(parents=True, exist_ok=True)
            res = assemble(pieces, out, opts, before_save=cover,
                           progress=lambda n, t, name: job.progress(n, t, name))
            if level or target:
                res.size = compress_at_least(res.path, level, target)
            if write_report:
                Path(str(out)[:-4] + "_report.txt").write_text(report, encoding="utf-8")
            if part_jobs:
                pdir = base / render_folder(parts_tpl, {**vals, "name": vals["name"] or "package"})
                single = AssembleOptions(page_size=opts.page_size, bookmarks=False, libreoffice_cmd=opts.libreoffice_cmd)
                for i, doctype, stem, piece in part_jobs:
                    fname = tidy_filename(render(parts_name, {**vals, "doctype": doctype, "file": stem, "n": str(i + 1)}))
                    dest = resolve_target(pdir, fname or doctype, ".pdf", "number")
                    pdir.mkdir(parents=True, exist_ok=True)
                    assemble([piece], dest, single)
            return res

        self.app.jobs.submit(work, "Building package", tool=self.id, on_done=lambda res: self._built(res, record),
                             on_error=lambda m: error(self.frame, f"Could not build the package:\n{m}"),
                             serial_key="docpacker.build")

    def _built(self, res, record: dict | None = None) -> None:
        self.last_output = res.path
        msg = f"Package saved: {Path(res.path).name} ({res.pages} pages, {res.size / 1024 / 1024:.1f} MB)"
        if res.skipped:
            msg += f" - skipped: {'; '.join(res.skipped)}"
        self.log(msg, "warn" if res.skipped else "ok")
        self.app.notify(msg, "warn" if res.skipped else "ok")
        if record is not None:
            self.append_rows([{**record, "package": res.path, "pages": res.pages}], quiet=True)
        if self.get("open_after"):
            open_path(res.path)

    # ------------------------------------------------------------------ report
    def report_text(self) -> str:
        lines = [f"Package report - {self.name_var.get().strip() or 'unnamed'}  ({dt.date.today().isoformat()})", ""]
        nat_var = getattr(self, "nat_var", None)
        nat_str = nat_var.get().strip() if nat_var is not None else ""
        if nat_str:
            lines.append(f"Nationality: {nat_str}")
        joining_str = self.join_var.get().strip()
        if joining_str:
            visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
            rem, _gap = self.visa_remaining()
            if rem is not None:
                lines.append(f"Expected joining date: {joining_str}  (Visa remaining: {rem} days of {visa_days})")
        for label in self._custom_labels():
            var = self.custom_vars.get(label)
            if var is not None and var.get().strip():
                lines.append(f"{label}: {var.get().strip()}")
        for t in self._missing():
            lines.append(f"MISSING  {t.name}")
        for e in self.entries.values():
            t = self._type(e.dtype)
            lines.append("")
            where = f" [p. {format_page_ranges(e.pages)}]" if e.is_part and e.pages else ""
            lines.append(f"{e.name}{where}  ->  {t.name if t else '(not recognised)' if e.dtype == UNASSIGNED else '(excluded)'}")
            if e.info is not None and e.info.error:
                lines.append(f"   ERROR: {e.info.error}")
            if e.auto and e.src == "ai":
                lines.append("   (recognised by the AI" + (f": {e.reason}" if e.reason else "") + ")")
            for label, status, detail in e.results:
                lines.append(f"   [{SYMBOL.get(status, '?')}] {label}" + (f" - {detail}" if detail else ""))
        if self.ai_filled:
            lines += ["", "Values filled by the AI (not edited afterwards): " +
                      ", ".join(f"{k} = {v}" for k, v in self.ai_filled.items())]
        return "\n".join(lines)

    def show_report(self) -> None:
        top, body = modal(self.frame, "Package report", 720, 560)
        txt = tk.Text(body, wrap="word")
        self.app.theme.style_text(txt)
        txt.insert("1.0", self.report_text())
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True)
        ttk.Button(body, text="Copy", command=lambda: (top.clipboard_clear(), top.clipboard_append(self.report_text()))).pack(
            anchor="e", pady=6)

    # ------------------------------------------------------------------ app integration
    def commands(self) -> list[Command]:
        return [Command("docpacker.process_folder", "Doc Packer: process input folder now", self.process_folder, self.title, "input folder scan"),
                Command("docpacker.add", "Doc Packer: add files", self.pick_files, self.title, "documents package"),
                Command("docpacker.build", "Doc Packer: build package", self.build_package, self.title, "pdf merge"),
                Command("docpacker.recheck", "Doc Packer: re-check all files", self.recheck, self.title)]

    def keys(self) -> dict:
        return {"<Control-b>": self.build_package, "<Control-o>": self.pick_files, "<F5>": self.recheck}

    def stats(self) -> dict:
        return {"Files in package": len(self.entries) if self.built else 0}
