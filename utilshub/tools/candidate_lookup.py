"""Candidate Lookup: search and view a candidate's sheet info, CV, document package, ID badge, and visa status."""
from __future__ import annotations

import itertools
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, ttk

from ..core import candidate_profile as CP
from ..core.settings import data_dir
from ..core.schema import Opt
from ..core.system import open_path, reveal
from ..core.textutil import human_size
from ..ui.autocomplete import attach as autocomplete
from ..ui.viewer import PageViewer
from ..ui.widgets import FolderEntry, Tooltip, copy_to_clipboard, error, info, init_sashes, set_tab_label
from .base import Command, Tool
from .cv_sorter import whatsapp_search_url

_MAX_RECENT = 15


class CandidateLookup(Tool):
    id = "candidate_lookup"
    title = "Candidate Lookup"
    icon = "👤"
    order = 25
    input_path_key = "cv_folder"
    output_path_key = "output_folder"
    sheet_prefix = "candidate_lookup"
    sheet_col_key = "info_name_column"
    sheet_label = "Custom"
    sheet_fallbacks = (
        ("docpacker", "info_name_column", "Doc Packer sheet"),
        ("badge_extractor", "info_search_column", "Badge Extractor sheet"),
        ("cv_sorter", "info_name_column", "CV Sorter sheet"),
        ("visa", "info_name_column", "Visa Tracker sheet"),
    )
    description = (
        "Look up any candidate's sheet info, CV, document package, and ID badge in one place "
        "using automatic paths from each tool."
    )

    @classmethod
    def options(cls) -> list[Opt]:
        p = f"{cls.id}."
        return [
            Opt(p + "cv_folder", "", "CVs folder (empty = auto from CV Sorter / Badge Extractor / File Picker)",
                "folder", section="Folders",
                help="Overrides the automatic CV archive folder detected from CV Sorter, Badge Extractor, or File Picker."),
            Opt(p + "package_folder", "", "Packages folder (empty = auto from Doc Packer output)",
                "folder", section="Folders",
                help="Overrides the automatic package folder detected from Doc Packer's output folder."),
            Opt(p + "badge_folder", "", "Badges folder (empty = auto from Badge Extractor output)",
                "folder", section="Folders",
                help="Overrides the automatic ID badge folder detected from Badge Extractor's output folder."),
            Opt(p + "output_folder", "", "Export bundle folder", "folder", section="Folders",
                help="Default destination folder when clicking 'Export bundle…'."),
            Opt(p + "info_sources", [], "Candidate info sheets (multi-file, multi-sheet, multi-column)",
                "record", editor="candidate_sheets", section="Candidate sheet",
                help="Add multiple Excel/CSV files and pick which sheets/tabs and lookup columns to search dynamically."),
            Opt(p + "info_sheet", "", "Candidates sheet (.xlsx / .csv, empty = auto from tools)",
                "file", section="Candidate sheet",
                filetypes=[("Spreadsheets", "*.xlsx *.xlsm *.csv"), ("All", "*.*")],
                help="Overrides the automatic sheet detected from Doc Packer, Badge Extractor, CV Sorter, or Visa Tracker."),
            Opt(p + "info_tab", "", "Tab name(s) (comma-separated, * = all, empty = first tab)", "str",
                section="Candidate sheet"),
            Opt(p + "info_name_column", "", "Column heading(s) to search (comma-separated, empty = auto)", "str",
                section="Candidate sheet"),
            Opt(p + "info_header_row", 1, "Row that holds the column headings", "int", min=1, max=50,
                section="Candidate sheet"),
            Opt(p + "search_all_tabs", False, "Search all tabs in the workbook", "bool", section="Search"),
            Opt(p + "threshold", 55, "Minimum match %", "percent", min=30, max=100, section="Search"),
            Opt(p + "max_results", 15, "Maximum matches per section", "int", min=1, max=100, section="Search"),
            Opt(p + "recent_queries", [], "Recent candidate searches", "list", advanced=True),
        ]

    def __init__(self, app) -> None:
        super().__init__(app)
        self._search_token = itertools.count(1)
        self._active_token = 0
        self._profile: CP.CandidateProfile | None = None
        self._selected_record: CP.SheetRecord | None = None
        self._records_by_iid: dict[str, CP.SheetRecord] = {}
        self._files_by_iid: dict[str, dict[str, CP.FileMatch]] = {"cv": {}, "package": {}, "badge": {}}
        self._preview_path: Path | None = None
        self._unsubs: list = []
        self._source_labels: dict[str, ttk.Label] = {}
        self._path_vars: dict[str, tk.StringVar] = {}
        self._paths_open = False

    def on_close(self) -> None:
        for unsub in list(self._unsubs):
            try:
                unsub()
            except (tk.TclError, ValueError):
                pass
        self._unsubs.clear()

    # ------------------------------------------------------------------ UI
    def build(self, parent: ttk.Frame) -> None:
        self.query_var = tk.StringVar()
        self.all_tabs_var = tk.BooleanVar(value=bool(self.get("search_all_tabs")))
        self.sync_var("search_all_tabs", self.all_tabs_var)
        self.all_tabs_var.trace_add("write", lambda *_: self.put("search_all_tabs", bool(self.all_tabs_var.get())))

        self._build_search_bar(parent)
        self._build_paths_drawer(parent)
        self._build_summary_bar(parent)

        self._h_panes = ttk.PanedWindow(parent, orient="horizontal")
        self._h_panes.pack(fill="both", expand=True)
        left = ttk.Frame(self._h_panes, padding=(0, 0, 6, 0))
        right = ttk.Frame(self._h_panes)
        self._h_panes.add(left, weight=5)
        self._h_panes.add(right, weight=5)

        self._build_matches_pane(left)
        self._build_detail_notebook(left)
        self._build_preview_pane(right)

        # Subscribe to all relevant tool path settings so resolved defaults stay live
        for prefix in ("candidate_lookup.", "cv_sorter.", "docpacker.", "badge_extractor.", "visa.", "file_picker."):
            self._unsubs.append(self.settings.subscribe(prefix, lambda _k, _v: self._refresh_source_labels()))
        parent.bind("<Destroy>", lambda e: e.widget is parent and self.on_close())

        self._refresh_source_labels()
        init_sashes(
            self._h_panes,
            lambda p: (int(p.winfo_width() * 0.52),) if p.winfo_width() > 300 else (),
            delay_ms=120,
        )

    def _build_search_bar(self, parent: ttk.Frame) -> None:
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(0, 4))
        ttk.Label(bar, text="Candidate:").pack(side="left", padx=(0, 6))
        recent = [str(x) for x in (self.get("recent_queries") or []) if str(x).strip()]
        self.query_box = ttk.Combobox(bar, textvariable=self.query_var, values=recent, width=30)
        self.query_box.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.query_box.bind("<Return>", lambda _e: self.search())
        autocomplete(self.query_box, "candidate_lookup.query")
        Tooltip(self.query_box, "Search by name (English or Arabic), phone, email, passport no., or badge no.")

        ttk.Button(bar, text="🔍 Search", style="Accent.TButton", command=self.search).pack(side="left")

        all_chk = ttk.Checkbutton(bar, text="All tabs", variable=self.all_tabs_var)
        all_chk.pack(side="left", padx=(8, 0))
        Tooltip(all_chk, "Search every tab in the Excel workbook instead of just the configured tab")

        refresh_btn = ttk.Button(bar, text="↻ Refresh", command=self.refresh_search)
        refresh_btn.pack(side="left", padx=(6, 0))
        Tooltip(refresh_btn, "Clear caches and re-read sheet and folders (F5)")

        sources = self.resolved_sources()
        has_any = any((
            bool(sources.sheets),
            bool(sources.cv_folder.path),
            bool(sources.package_folder.path),
            bool(sources.badge_folder.path),
        ))
        self._paths_open = not has_any
        self.paths_btn = ttk.Button(
            bar,
            text="📁 Paths ▴" if self._paths_open else "📁 Paths ▾",
            command=self._toggle_paths,
        )
        self.paths_btn.pack(side="left", padx=(6, 0))
        Tooltip(self.paths_btn, "Inspect or override the auto-detected Sheet, CV, Package, and Badge paths")

        gear_btn = ttk.Button(bar, text="⚙", width=3, command=lambda: self.app.open_settings(self.id))
        gear_btn.pack(side="right")
        Tooltip(gear_btn, "Candidate Lookup settings")

        self.export_btn = ttk.Button(bar, text="📦 Export bundle…", command=self.export_bundle)
        self.export_btn.pack(side="right", padx=(0, 4))
        self.export_btn.configure(state="disabled")
        Tooltip(self.export_btn, "Copy matched CV, Package, Badge, and candidate_info.txt into one folder")

    def _build_paths_drawer(self, parent: ttk.Frame) -> None:
        self._paths_frame = ttk.LabelFrame(parent, text="Sources & Paths (auto-detected from tool outputs)", padding=(8, 4))
        self._paths_frame.columnconfigure(1, weight=1)
        self._paths_frame.columnconfigure(2, weight=1)

        path_rows = (
            ("info_sheet", "Sheet:", "file", [("Spreadsheets", "*.xlsx *.xlsm *.csv"), ("All", "*.*")], "Candidate sheet"),
            ("cv_folder", "CVs:", "dir", None, "Candidate CVs folder"),
            ("package_folder", "Packages:", "dir", None, "DocPacker packages folder"),
            ("badge_folder", "Badges:", "dir", None, "ID Badges folder"),
            ("output_folder", "Export:", "dir", None, "Default bundle export folder"),
        )
        for row_idx, (key, lbl, kind, ftypes, dlg_title) in enumerate(path_rows):
            ttk.Label(self._paths_frame, text=lbl).grid(row=row_idx, column=0, sticky="w", padx=(0, 6), pady=2)
            var = tk.StringVar(value=str(self.get(key) or ""))
            self._path_vars[key] = var
            self.sync_var(key, var)
            var.trace_add("write", lambda *_a, k=key, v=var: self._on_path_var_write(k, v))
            fe = FolderEntry(self._paths_frame, var, kind, ftypes, width=28, open_button=(kind == "dir"), title=dlg_title)
            fe.grid(row=row_idx, column=1, sticky="ew", padx=(0, 8), pady=2)
            src_lbl = ttk.Label(self._paths_frame, text="", style="Muted.TLabel")
            src_lbl.grid(row=row_idx, column=2, sticky="w", padx=(0, 6), pady=2)
            self._source_labels[key] = src_lbl

            def _clear_override(k: str = key) -> None:
                self.put(k, "")
                if k == "info_sheet":
                    self.put("info_sources", [])
                self._refresh_source_labels()

            auto_btn = ttk.Button(self._paths_frame, text="↺ Auto", style="Tiny.TButton", command=_clear_override)
            auto_btn.grid(row=row_idx, column=3, sticky="e", pady=2)
            Tooltip(auto_btn, "Clear override and use automatic path from the corresponding tool")
            if key == "info_sheet":
                multi_btn = ttk.Button(
                    self._paths_frame,
                    text="＋ Sheets & Columns…",
                    style="Tiny.TButton",
                    command=self.manage_sheets,
                )
                multi_btn.grid(row=row_idx, column=4, sticky="e", padx=(4, 0), pady=2)
                Tooltip(multi_btn, "Add multiple Excel/CSV files and select sheets and columns dynamically")

        if self._paths_open:
            self._paths_frame.pack(fill="x", pady=(0, 4))

    def _build_summary_bar(self, parent: ttk.Frame) -> None:
        self._summary_bar = ttk.Frame(parent)
        self._summary_bar.pack(fill="x", pady=(0, 6))
        self.summary_lbl = ttk.Label(
            self._summary_bar,
            text="Enter a candidate name, phone, passport, or badge number.",
            style="Muted.TLabel",
        )
        self.summary_lbl.pack(side="left", fill="x", expand=True)

        self.quick_badge_btn = ttk.Button(self._summary_bar, text="🪪 Open Badge", style="Tiny.TButton",
                                          command=lambda: self._open_first("badge"))
        self.quick_badge_btn.pack(side="right", padx=(4, 0))
        self.quick_pkg_btn = ttk.Button(self._summary_bar, text="📦 Open Package", style="Tiny.TButton",
                                        command=lambda: self._open_first("package"))
        self.quick_pkg_btn.pack(side="right", padx=(4, 0))
        self.quick_cv_btn = ttk.Button(self._summary_bar, text="📄 Open CV", style="Tiny.TButton",
                                       command=lambda: self._open_first("cv"))
        self.quick_cv_btn.pack(side="right", padx=(4, 0))
        for b in (self.quick_cv_btn, self.quick_pkg_btn, self.quick_badge_btn):
            b.configure(state="disabled")

    def _build_matches_pane(self, left: ttk.Frame) -> None:
        cand_frame = ttk.LabelFrame(left, text="Matching Candidates", padding=(6, 4))
        cand_frame.pack(fill="x", pady=(0, 6))
        self.cand_tree = ttk.Treeview(
            cand_frame,
            columns=("pct", "name", "details", "tab", "row"),
            show="headings",
            height=4,
            selectmode="browse",
        )
        for col, title, width, stretch in (
            ("pct", "%", 50, False),
            ("name", "Name", 170, True),
            ("details", "Position / Details", 160, True),
            ("tab", "Source / Sheet", 165, False),
            ("row", "Row", 45, False),
        ):
            self.cand_tree.heading(col, text=title)
            self.cand_tree.column(col, width=width, stretch=stretch, anchor=("center" if col in ("pct", "row") else "w"))
        cand_ys = ttk.Scrollbar(cand_frame, orient="vertical", command=self.cand_tree.yview)
        self.cand_tree.configure(yscrollcommand=cand_ys.set)
        self.cand_tree.pack(side="left", fill="x", expand=True)
        cand_ys.pack(side="right", fill="y")
        self.cand_tree.bind("<<TreeviewSelect>>", self._on_candidate_selected)

    def _build_detail_notebook(self, left: ttk.Frame) -> None:
        self.nb = ttk.Notebook(left)
        self.nb.pack(fill="both", expand=True)

        self.info_tab = ttk.Frame(self.nb, padding=(6, 6))
        self.cv_tab = ttk.Frame(self.nb, padding=(6, 6))
        self.pkg_tab = ttk.Frame(self.nb, padding=(6, 6))
        self.badge_tab = ttk.Frame(self.nb, padding=(6, 6))

        self.nb.add(self.info_tab, text="📋 Info")
        self.nb.add(self.cv_tab, text="📄 CV (0)")
        self.nb.add(self.pkg_tab, text="📦 Package (0)")
        self.nb.add(self.badge_tab, text="🪪 Badge (0)")

        self._build_info_tab(self.info_tab)
        self.file_trees: dict[str, ttk.Treeview] = {}
        self.file_trees["cv"] = self._build_file_tab(self.cv_tab, "cv")
        self.file_trees["package"] = self._build_file_tab(self.pkg_tab, "package")
        self.file_trees["badge"] = self._build_file_tab(self.badge_tab, "badge")

    def _build_preview_pane(self, right: ttk.Frame) -> None:
        prev_bar = ttk.Frame(right)
        prev_bar.pack(fill="x", pady=(0, 4))
        self.preview_lbl = ttk.Label(prev_bar, text="Preview: select a CV, package, or badge", style="Muted.TLabel")
        self.preview_lbl.pack(side="left", fill="x", expand=True)
        self.prev_reveal_btn = ttk.Button(prev_bar, text="Show in folder", style="Tiny.TButton",
                                          command=lambda: self._preview_path and reveal(self._preview_path))
        self.prev_reveal_btn.pack(side="right", padx=(4, 0))
        self.prev_open_btn = ttk.Button(prev_bar, text="Open", style="Tiny.TButton",
                                        command=lambda: self._preview_path and open_path(self._preview_path))
        self.prev_open_btn.pack(side="right")
        self.prev_reveal_btn.configure(state="disabled")
        self.prev_open_btn.configure(state="disabled")

        self.viewer = PageViewer(right, self.app)
        self.viewer.pack(fill="both", expand=True)
        self.viewer.clear("Search for a candidate to inspect their sheet info, CV, package, and badge.")

    def _build_info_tab(self, parent: ttk.Frame) -> None:
        hdr = ttk.Frame(parent)
        hdr.pack(fill="x", pady=(0, 4))
        self.info_meta_var = tk.StringVar(value="No sheet record selected.")
        self.info_meta_lbl = ttk.Label(hdr, textvariable=self.info_meta_var, style="H3.TLabel", wraplength=380, justify="left")
        self.info_meta_lbl.pack(side="left", fill="x", expand=True)

        self.wa_btn = ttk.Button(hdr, text="💬 WhatsApp", style="Tiny.TButton", command=self._open_whatsapp)
        self.wa_btn.pack(side="right", padx=(4, 0))
        self.wa_btn.configure(state="disabled")

        self.visa_bar = ttk.Frame(parent)
        self.visa_bar.pack(fill="x", pady=(0, 4))
        self.visa_lbl = ttk.Label(self.visa_bar, text="", style="Muted.TLabel")
        self.visa_lbl.pack(side="left", fill="x", expand=True)
        self.visa_open_btn = ttk.Button(self.visa_bar, text="🛫 Open in Visa Tracker", style="Tiny.TButton",
                                        command=self._open_in_visa_tracker)
        self.visa_open_btn.pack(side="right")
        self.visa_open_btn.configure(state="disabled")

        tree_frame = ttk.Frame(parent)
        tree_frame.pack(fill="both", expand=True)
        self.info_tree = ttk.Treeview(tree_frame, columns=("field", "value"), show="headings", selectmode="extended")
        self.info_tree.heading("field", text="Field")
        self.info_tree.heading("value", text="Value")
        self.info_tree.column("field", width=160, stretch=False)
        self.info_tree.column("value", width=260, stretch=True)
        ys = ttk.Scrollbar(tree_frame, orient="vertical", command=self.info_tree.yview)
        self.info_tree.configure(yscrollcommand=ys.set)
        self.info_tree.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")

        actions = ttk.Frame(parent)
        actions.pack(fill="x", pady=(6, 0))
        ttk.Button(actions, text="Copy selected", style="Tiny.TButton", command=lambda: self._copy_info(False)).pack(side="left")
        ttk.Button(actions, text="Copy all", style="Tiny.TButton", command=lambda: self._copy_info(True)).pack(side="left", padx=(4, 0))
        self.show_empty_cols_var = tk.BooleanVar(value=False)
        empty_chk = ttk.Checkbutton(
            actions,
            text="Show empty columns",
            variable=self.show_empty_cols_var,
            command=self._refresh_info_rows,
        )
        empty_chk.pack(side="left", padx=(10, 0))
        Tooltip(empty_chk, "Include columns from this sheet row that currently have empty cells")
        self.open_sheet_btn = ttk.Button(actions, text="📋 Open Sheet", style="Tiny.TButton", command=self._open_sheet)
        self.open_sheet_btn.pack(side="right")

    def _build_file_tab(self, parent: ttk.Frame, kind: str) -> ttk.Treeview:
        third_col = ("badge_no", "Badge No", 95) if kind == "badge" else ("folder", "Folder", 175)
        tree_frame = ttk.Frame(parent)
        tree_frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(
            tree_frame,
            columns=("pct", "file", third_col[0], "size"),
            show="headings",
            selectmode="browse",
        )
        tree.heading("pct", text="%")
        tree.heading("file", text="File")
        tree.heading(third_col[0], text=third_col[1])
        tree.heading("size", text="Size")
        tree.column("pct", width=50, stretch=False, anchor="center")
        tree.column("file", width=210, stretch=True)
        tree.column(third_col[0], width=third_col[2], stretch=False)
        tree.column("size", width=70, stretch=False, anchor="e")
        ys = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ys.set)
        tree.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")

        tree.bind("<<TreeviewSelect>>", lambda _e, k=kind: self._on_file_selected(k))
        tree.bind("<Double-1>", lambda _e, k=kind: self._open_selected_file(k))

        menu = tk.Menu(tree, tearoff=False)
        menu.add_command(label="Open", command=lambda k=kind: self._open_selected_file(k))
        menu.add_command(label="Show in folder", command=lambda k=kind: self._reveal_selected_file(k))
        menu.add_separator()
        if kind == "cv":
            menu.add_command(label="Send to Doc Packer", command=lambda k=kind: self._send_selected(k, "docpacker"))
        if kind in ("cv", "package"):
            menu.add_command(label="Send to PDF Desk", command=lambda k=kind: self._send_selected(k, "pdf_desk"))
        if kind == "badge":
            menu.add_command(label="Send to Badge Extractor", command=lambda k=kind: self._send_selected(k, "badge_extractor"))
        tree.bind("<Button-3>", lambda e, m=menu: m.tk_popup(e.x_root, e.y_root))

        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(6, 0))
        ttk.Button(bar, text="Open", style="Tiny.TButton", command=lambda k=kind: self._open_selected_file(k)).pack(side="left")
        ttk.Button(bar, text="Show in folder", style="Tiny.TButton", command=lambda k=kind: self._reveal_selected_file(k)).pack(side="left", padx=(4, 0))
        if kind == "cv":
            ttk.Button(bar, text="Send to Doc Packer", style="Tiny.TButton",
                       command=lambda k=kind: self._send_selected(k, "docpacker")).pack(side="right")
            ttk.Button(bar, text="Send to PDF Desk", style="Tiny.TButton",
                       command=lambda k=kind: self._send_selected(k, "pdf_desk")).pack(side="right", padx=(0, 4))
        elif kind == "package":
            ttk.Button(bar, text="Send to PDF Desk", style="Tiny.TButton",
                       command=lambda k=kind: self._send_selected(k, "pdf_desk")).pack(side="right")
        else:
            ttk.Button(bar, text="Send to Badge Extractor", style="Tiny.TButton",
                       command=lambda k=kind: self._send_selected(k, "badge_extractor")).pack(side="right")
        return tree

    # ------------------------------------------------------------------ helpers & path sync
    def _toggle_paths(self) -> None:
        self._paths_open = not self._paths_open
        if self._paths_open:
            self._paths_frame.pack(fill="x", pady=(0, 4), before=self._summary_bar)
            self.paths_btn.configure(text="📁 Paths ▴")
        else:
            self._paths_frame.pack_forget()
            self.paths_btn.configure(text="📁 Paths ▾")

    def _on_path_var_write(self, key: str, var: tk.StringVar) -> None:
        self.put(key, var.get().strip())
        self._refresh_source_labels()

    def resolved_sources(self) -> CP.CandidateSources:
        return CP.resolve_sources(self.settings)

    def _format_source_status(self, label: str, path: str, is_override: bool, exists: bool) -> str:
        if not path:
            return "Not set (configure here or in the corresponding tool)"
        prefix = "Custom" if is_override else f"Auto ({label})"
        name = Path(path).name or path
        mark = "✔" if exists else "⚠ missing"
        return f"{prefix}: {name}  {mark}"

    def manage_sheets(self) -> None:
        """Open the dynamic multi-file / multi-sheet / multi-column sheet manager."""
        from ..ui.candidate_sheets_ui import open_candidate_sheets_dialog

        open_candidate_sheets_dialog(
            self.frame,
            self.app,
            "candidate_lookup.info_sources",
            title="Candidate Lookup — Excel / CSV Sources",
            fallback_sources=self.candidate_sheet_sources(),
            on_saved=self.refresh_search,
        )

    def _refresh_source_labels(self) -> None:
        if not self._source_labels:
            return
        src = self.resolved_sources()
        sheet_lbl = self._source_labels.get("info_sheet")
        if sheet_lbl is not None and sheet_lbl.winfo_exists():
            if len(src.sheets) > 1:
                exist_cnt = sum(1 for c in src.sheets if c.exists)
                tab_cnt = sum(len(c.tabs) for c in src.sheets)
                prefix = "Custom" if any(c.is_override for c in src.sheets) else f"Auto ({src.sheets[0].source})"
                mark = "✔" if exist_cnt == len(src.sheets) else f"⚠ {exist_cnt}/{len(src.sheets)} ok"
                tab_part = f" ({tab_cnt} tabs)" if tab_cnt else ""
                sheet_lbl.configure(text=f"{prefix}: {len(src.sheets)} files{tab_part}  {mark}")
                Tooltip(sheet_lbl, "\n".join(c.path for c in src.sheets))
            else:
                sheet_lbl.configure(text=self._format_source_status(src.sheet.source, src.sheet.path, src.sheet.is_override, src.sheet.exists))
                Tooltip(sheet_lbl, src.sheet.path or "No automatic or custom path resolved yet.")

        mapping = {
            "cv_folder": (src.cv_folder.source, src.cv_folder.path, src.cv_folder.is_override, src.cv_folder.exists),
            "package_folder": (src.package_folder.source, src.package_folder.path, src.package_folder.is_override, src.package_folder.exists),
            "badge_folder": (src.badge_folder.source, src.badge_folder.path, src.badge_folder.is_override, src.badge_folder.exists),
        }
        for key, (label, path, is_ov, exists) in mapping.items():
            lbl = self._source_labels.get(key)
            if lbl is not None and lbl.winfo_exists():
                lbl.configure(text=self._format_source_status(label, path, is_ov, exists))
                Tooltip(lbl, path or "No automatic or custom path resolved yet.")
        exp_lbl = self._source_labels.get("output_folder")
        if exp_lbl is not None and exp_lbl.winfo_exists():
            exp_path = str(self.get("output_folder") or "").strip()
            exp_lbl.configure(text=(f"Folder: {Path(exp_path).name}" if exp_path else "Ask on export"))

    # ------------------------------------------------------------------ searching
    def lookup(self, query: str) -> None:
        """Programmatic entry point to search for `query` and display the results."""
        q = (query or "").strip()
        if self.built:
            self.query_var.set(q)
        self.search(q)

    def refresh_search(self) -> None:
        CP.clear_caches()
        self._refresh_source_labels()
        if self.built and self.query_var.get().strip():
            self.search()

    def search(self, query_override: str | None = None) -> None:
        query = (query_override if query_override is not None else (self.query_var.get() if self.built else "")).strip()
        if not query:
            if self.built:
                info(self.frame, "Enter a candidate name, phone, email, passport number, or badge number.")
            return

        self._record_recent(query)
        token = next(self._search_token)
        self._active_token = token
        all_tabs = bool(self.all_tabs_var.get()) if self.built else bool(self.get("search_all_tabs"))
        thr = max(0.30, min(1.0, int(self.get("threshold") or 55) / 100.0))
        limit = max(1, int(self.get("max_results") or 15))
        hist_path = data_dir() / "cv_history.csv"

        if self.built:
            self.summary_lbl.configure(text=f"Searching for “{query}”…")

        def work(_job):
            return CP.lookup_candidate(
                query,
                self.settings,
                all_tabs=all_tabs,
                threshold=thr,
                limit=limit,
                history_path=hist_path,
            )

        def done(profile: CP.CandidateProfile) -> None:
            if token != self._active_token:
                return
            self._apply_profile(profile)

        def fail(err: str) -> None:
            if token == self._active_token and self.built:
                self.summary_lbl.configure(text=f"Search failed: {err}")
                error(self.frame, f"Candidate lookup failed: {err}")

        self.app.jobs.submit(work, title=f"Lookup: {query}", tool=self.id, on_done=done, on_error=fail)

    def _record_recent(self, query: str) -> None:
        recent = [str(x) for x in (self.get("recent_queries") or []) if str(x).strip()]
        recent = [q for q in recent if q.casefold() != query.casefold()]
        recent.insert(0, query)
        recent = recent[:_MAX_RECENT]
        self.put("recent_queries", recent)
        if self.built:
            self.query_box.configure(values=recent)

    def _apply_profile(self, profile: CP.CandidateProfile) -> None:
        self._profile = profile
        self._selected_record = profile.sheet_hits[0] if profile.sheet_hits else None
        if not self.built:
            return

        self.cand_tree.delete(*self.cand_tree.get_children())
        self._records_by_iid.clear()
        for idx, rec in enumerate(profile.sheet_hits):
            iid = f"cand_{idx}"
            self._records_by_iid[iid] = rec
            details = " • ".join(
                v for v in (
                    rec.summary_map.get("job_title", ""),
                    rec.summary_map.get("interviewer", ""),
                    rec.summary_map.get("phone", ""),
                ) if v
            )
            tab_disp = f"{rec.source_label} › {rec.tab}" if rec.source_label else rec.tab
            self.cand_tree.insert("", "end", iid=iid, values=(
                f"{rec.percent}%",
                rec.candidate_name,
                details,
                tab_disp,
                rec.row,
            ))

        self._populate_info(self._selected_record, profile)
        self._populate_files(profile.cvs, profile.packages, profile.badges, profile.visa_hits)
        self._update_summary(profile)

        if profile.sheet_hits:
            self.cand_tree.selection_set("cand_0")
        self._auto_preview_best()

    def _on_candidate_selected(self, _event=None) -> None:
        if not self.built or self._profile is None:
            return
        sel = self.cand_tree.selection()
        if not sel:
            return
        rec = self._records_by_iid.get(sel[0])
        if rec is None or rec is self._selected_record:
            return
        self._selected_record = rec
        self._populate_info(rec, self._profile)

        token = next(self._search_token)
        self._active_token = token
        thr = max(0.30, min(1.0, int(self.get("threshold") or 55) / 100.0))
        limit = max(1, int(self.get("max_results") or 15))
        hist_path = data_dir() / "cv_history.csv"
        sources = self._profile.sources
        query = self._profile.query

        def work(_job):
            return CP.lookup_files_for_record(
                rec,
                query,
                sources,
                settings=self.settings,
                threshold=thr,
                limit=limit,
                history_path=hist_path,
            )

        def done(res) -> None:
            if token != self._active_token or self._profile is None:
                return
            cvs, pkgs, badges, visas = res
            self._profile.cvs = cvs
            self._profile.packages = pkgs
            self._profile.badges = badges
            self._profile.visa_hits = visas
            self._populate_info(rec, self._profile)
            self._populate_files(cvs, pkgs, badges, visas)
            self._update_summary(self._profile)
            self._auto_preview_best()

        self.app.jobs.submit(work, title=f"Files: {rec.candidate_name}", tool=self.id, on_done=done)

    def _refresh_info_rows(self) -> None:
        if not self.built:
            return
        self.info_tree.delete(*self.info_tree.get_children())
        rec = self._selected_record
        if rec is None:
            return
        show_empty = bool(getattr(self, "show_empty_cols_var", None) and self.show_empty_cols_var.get())
        rows = rec.all_fields if (show_empty and rec.all_fields) else rec.fields
        for k, v in rows:
            self.info_tree.insert("", "end", values=(k, v if v else "—"))

    def _populate_info(self, rec: CP.SheetRecord | None, profile: CP.CandidateProfile) -> None:
        self.info_tree.delete(*self.info_tree.get_children())
        if rec is None:
            if len(profile.sources.sheets) > 1:
                sheet_note = f"No sheet matches across {len(profile.sources.sheets)} candidate sheets."
            elif profile.sources.sheet.path and profile.sources.sheet.exists:
                sheet_note = f"No sheet matches in {Path(profile.sources.sheet.path).name}."
            else:
                sheet_note = "No candidate sheet configured."
            self.info_meta_var.set(sheet_note)
            self.wa_btn.configure(state="disabled")
        else:
            sheet_name = (
                rec.source_label
                or (Path(rec.source_path).name if rec.source_path else "")
                or (Path(profile.sources.sheet.path).name if profile.sources.sheet.path else "Sheet")
            )
            col_part = f" [{rec.matched_column}]" if rec.matched_column else ""
            total_cols = len(rec.all_fields) or len(rec.fields)
            cols_note = f"  •  {len(rec.fields)}/{total_cols} cols" if total_cols else ""
            self.info_meta_var.set(
                f"Fetched from: {sheet_name}  •  Sheet: {rec.tab}  •  Row {rec.row}  •  Match {rec.percent}% ({rec.matched_by}{col_part}){cols_note}"
            )
            Tooltip(self.info_meta_lbl, rec.source_path or sheet_name)
            self._refresh_info_rows()
            phone = rec.summary_map.get("phone", "")
            self.wa_btn.configure(state="normal" if phone else "disabled")

        if profile.visa_hits:
            vh = profile.visa_hits[0]
            days_txt = f" ({vh.days_left}d left)" if vh.days_left is not None else ""
            dline_txt = f" • Deadline {vh.deadline}" if vh.deadline else ""
            self.visa_lbl.configure(
                text=f"Visa Tracker: {vh.level_icon} {vh.status_label}{days_txt}{dline_txt} • {vh.ticket_state}"
            )
            self.visa_open_btn.configure(state="normal")
        else:
            self.visa_lbl.configure(text="Visa Tracker: no matching record")
            self.visa_open_btn.configure(state="disabled")

    def _populate_files(
        self,
        cvs: list[CP.FileMatch],
        packages: list[CP.FileMatch],
        badges: list[CP.FileMatch],
        visas: list[CP.VisaSummary],
    ) -> None:
        groups = (("cv", cvs), ("package", packages), ("badge", badges))
        for kind, items in groups:
            tree = self.file_trees[kind]
            tree.delete(*tree.get_children())
            self._files_by_iid[kind].clear()
            for idx, m in enumerate(items):
                iid = f"{kind}_{idx}"
                self._files_by_iid[kind][iid] = m
                third = m.extra if kind == "badge" else (str(Path(m.relative).parent) if "/" in m.relative or "\\" in m.relative else m.path.parent.name)
                if third == ".":
                    third = m.path.parent.name
                tree.insert("", "end", iid=iid, values=(
                    f"{m.percent}%",
                    m.path.name,
                    third,
                    human_size(m.size),
                ))

        set_tab_label(self.nb, self.cv_tab, f"📄 CV ({len(cvs)})")
        set_tab_label(self.nb, self.pkg_tab, f"📦 Package ({len(packages)})")
        set_tab_label(self.nb, self.badge_tab, f"🪪 Badge ({len(badges)})")

        self.quick_cv_btn.configure(state="normal" if cvs else "disabled")
        self.quick_pkg_btn.configure(state="normal" if packages else "disabled")
        self.quick_badge_btn.configure(state="normal" if badges else "disabled")

        has_exportable = bool(cvs or packages or badges or self._selected_record is not None)
        self.export_btn.configure(state="normal" if has_exportable else "disabled")

    def _update_summary(self, profile: CP.CandidateProfile) -> None:
        sheet_part = f"Sheet: {len(profile.sheet_hits)}" if profile.sheet_hits else "Sheet: 0"
        parts = [
            sheet_part,
            f"CVs: {len(profile.cvs)}",
            f"Packages: {len(profile.packages)}",
            f"Badges: {len(profile.badges)}",
        ]
        if profile.visa_hits:
            parts.append(f"Visa: {len(profile.visa_hits)}")
        if profile.warnings:
            parts.append(profile.warnings[0])
        self.summary_lbl.configure(text="  |  ".join(parts))

    def _auto_preview_best(self) -> None:
        if not self.built or self._profile is None:
            return
        candidates: list[tuple[str, CP.FileMatch]] = []
        for kind, items in (("cv", self._profile.cvs), ("package", self._profile.packages), ("badge", self._profile.badges)):
            if items:
                candidates.append((kind, items[0]))
        if not candidates:
            self._clear_preview("No CV, package, or badge file matched for this candidate.")
            return
        best_kind, best_match = max(candidates, key=lambda kv: kv[1].score)
        tree = self.file_trees[best_kind]
        first_iid = f"{best_kind}_0"
        if tree.exists(first_iid):
            tree.selection_set(first_iid)
        self._preview_file(best_kind, best_match)

    def _clear_preview(self, msg: str) -> None:
        self._preview_path = None
        if self.built:
            self.preview_lbl.configure(text=msg)
            self.prev_open_btn.configure(state="disabled")
            self.prev_reveal_btn.configure(state="disabled")
            self.viewer.clear(msg)

    def _preview_file(self, kind: str, match: CP.FileMatch) -> None:
        self._preview_path = match.path
        label = {"cv": "CV", "package": "Package", "badge": "Badge"}.get(kind, kind)
        self.preview_lbl.configure(text=f"{label}: {match.path.name} ({match.percent}%)")
        self.prev_open_btn.configure(state="normal")
        self.prev_reveal_btn.configure(state="normal")
        if match.path.is_file():
            self.viewer.show(match.path)
        else:
            self.viewer.clear(f"File not found: {match.path}")

    # ------------------------------------------------------------------ file & info actions
    def _selected_match(self, kind: str) -> CP.FileMatch | None:
        tree = self.file_trees.get(kind)
        if tree is None:
            return None
        sel = tree.selection()
        if not sel:
            return None
        return self._files_by_iid[kind].get(sel[0])

    def _on_file_selected(self, kind: str) -> None:
        m = self._selected_match(kind)
        if m is not None:
            self._preview_file(kind, m)

    def _open_selected_file(self, kind: str) -> None:
        m = self._selected_match(kind)
        if m is not None and m.path.is_file():
            open_path(m.path)

    def _reveal_selected_file(self, kind: str) -> None:
        m = self._selected_match(kind)
        if m is not None and m.path.exists():
            reveal(m.path)

    def _open_first(self, kind: str) -> None:
        if self._profile is None:
            return
        items = {"cv": self._profile.cvs, "package": self._profile.packages, "badge": self._profile.badges}.get(kind, [])
        if items and items[0].path.is_file():
            open_path(items[0].path)

    def _send_selected(self, kind: str, target_tool: str) -> None:
        m = self._selected_match(kind)
        if m is None:
            items = self._files_by_iid[kind]
            m = next(iter(items.values()), None)
        if m is not None and m.path.is_file():
            self.app.send_to(target_tool, [str(m.path)])

    def _copy_info(self, all_rows: bool) -> None:
        sel = () if all_rows else self.info_tree.selection()
        rows = [self.info_tree.item(s, "values") for s in sel] or [
            self.info_tree.item(c, "values") for c in self.info_tree.get_children()
        ]
        if not rows:
            return
        copy_to_clipboard(self.frame, "\n".join(f"{k}: {v}" for k, v in rows))
        self.app.notify("Copied candidate details.", "ok")

    def _open_sheet(self) -> None:
        target = (
            self._selected_record.source_path
            if self._selected_record is not None and self._selected_record.source_path
            else self.resolved_sources().sheet.path
        )
        if target and Path(target).is_file():
            open_path(target)
        else:
            info(self.frame, "No candidate sheet file is currently available.")

    def _open_whatsapp(self) -> None:
        if self._selected_record is None:
            return
        phone = self._selected_record.summary_map.get("phone", "")
        if not phone:
            info(self.frame, "No phone number found for this candidate.")
            return
        url = whatsapp_search_url(phone, str(self.app.settings.get("match.default_country_code", "") or ""))
        if not url:
            info(self.frame, f"Invalid phone number: {phone}")
            return
        webbrowser.open(url)

    def _open_in_visa_tracker(self) -> None:
        if not (self._profile and self._profile.visa_hits):
            return
        pid = self._profile.visa_hits[0].person_id
        self.app.show_tool("visa")
        vt = self.app.tool("visa")
        if vt is not None and getattr(vt, "table", None) is not None:
            tree = vt.table.tree
            if tree.exists(pid):
                tree.selection_set(pid)
                tree.see(pid)
                vt._selected([pid])

    def export_bundle(self) -> None:
        """Copy matched CV, package, badge, and candidate_info.txt into a folder."""
        if self._profile is None:
            return
        rec = self._selected_record
        cand_name = (rec.candidate_name if rec else "") or self._profile.query or "Candidate"

        dest = str(self.get("output_folder") or "").strip()
        if not dest:
            chosen = filedialog.askdirectory(title="Choose destination folder for candidate bundle", parent=self.frame)
            if not chosen:
                return
            dest = chosen

        files: list[tuple[str, Path]] = []
        cv_m = self._selected_match("cv") or (self._profile.cvs[0] if self._profile.cvs else None)
        pkg_m = self._selected_match("package") or (self._profile.packages[0] if self._profile.packages else None)
        badge_m = self._selected_match("badge") or (self._profile.badges[0] if self._profile.badges else None)
        if cv_m is not None:
            files.append(("CV", cv_m.path))
        if pkg_m is not None:
            files.append(("Package", pkg_m.path))
        if badge_m is not None:
            files.append(("Badge", badge_m.path))

        fields = rec.fields if rec else []
        if not files and not fields:
            info(self.frame, "Nothing to export for this candidate.")
            return

        bundle_dir, written = CP.export_candidate_bundle(
            Path(dest),
            cand_name,
            files,
            fields,
            journal=self.app.journal,
        )
        self.log(f"Exported {len(written)} file(s) for {cand_name} to {bundle_dir}", "ok")
        self.app.notify(f"Exported bundle ({len(written)} file(s)) to {bundle_dir.name}", "ok")
        open_path(bundle_dir)

    # ------------------------------------------------------------------ commands & keys
    def commands(self) -> list[Command]:
        t = self.title
        return [
            Command("candidate_lookup.search", f"{t}: search", lambda: self.built and self.query_box.focus_set(), t,
                    "lookup candidate profile", "Ctrl+F"),
            Command("candidate_lookup.refresh", f"{t}: refresh caches & re-search", self.refresh_search, t,
                    "reload sheet folders", "F5"),
            Command("candidate_lookup.export", f"{t}: export candidate bundle", self.export_bundle, t,
                    "copy cv package badge info"),
        ]

    def keys(self) -> dict[str, object]:
        return {
            "<Control-f>": lambda: self.query_box.focus_set(),
            "<Control-l>": lambda: self.query_box.focus_set(),
            "<F5>": self.refresh_search,
        }
