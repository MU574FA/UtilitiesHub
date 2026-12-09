"""Dynamic multi-file, multi-sheet, multi-column Candidate Info Excel/CSV source editor UI."""
from __future__ import annotations

import copy
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable, Sequence

from ..core import candidate_lookup as CL
from ..core import candidate_profile as CP
from ..core.sheets import SheetError
from .widgets import FolderEntry, ScrollFrame, Tooltip, confirm, error, modal, safe_after_cancel


def _summarize_sheets(rec: dict) -> str:
    if rec.get("all_sheets"):
        return "All sheets"
    sheets = CL.parse_multi_values(rec.get("sheets"))
    if not sheets:
        return "First sheet"
    if len(sheets) <= 2:
        return ", ".join(sheets)
    return f"{sheets[0]}, {sheets[1]} (+{len(sheets) - 2})"


def _summarize_columns(rec: dict) -> str:
    cols = CL.parse_multi_values(rec.get("columns"))
    if not cols:
        return "Auto-detect"
    if len(cols) <= 2:
        return ", ".join(cols)
    return f"{cols[0]}, {cols[1]} (+{len(cols) - 2})"


class SheetSourceDialog:
    """Modal configuration window for one Excel/CSV source with dynamic sheet and column selection."""

    def __init__(self, parent: tk.Misc, app, record: dict, *, new: bool = False) -> None:
        self.app = app
        self.new = new
        working = CL.normalize_sheet_source(record)
        self.top, self.body = modal(
            parent,
            "Add Excel / CSV Source" if new else "Edit Excel / CSV Source",
            width=660,
            height=620,
        )
        self.top.minsize(560, 480)
        self.top.resizable(True, True)
        self.top.transient(parent.winfo_toplevel())

        self.result: dict[str, dict | None] = {"rec": None}
        self.path_var = tk.StringVar(value=working["path"])
        self.label_var = tk.StringVar(value=working["label"])
        self.hdr_var = tk.StringVar(value=str(working["header_row"]))
        self.all_sheets_var = tk.BooleanVar(value=bool(working["all_sheets"]))
        self.enabled_var = tk.BooleanVar(value=bool(working["enabled"]))
        self.custom_tab_var = tk.StringVar()
        self.custom_col_var = tk.StringVar()
        self.col_filter_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Pick an Excel (.xlsx / .xlsm) or CSV file to load its sheets and columns.")
        self.summary_var = tk.StringVar()

        self.selected_sheets: list[str] = list(working["sheets"])
        self.selected_cols: list[str] = list(working["columns"])
        self.custom_tabs: list[str] = []
        self.custom_cols: list[str] = []

        self.state: dict = {
            "all_tabs": [],
            "cols_by_tab": {},
            "inspect_job": None,
            "sheet_vars": {},
            "col_vars": {},
            "error": "",
            "result": self.result,
        }

        self._build_file_section()
        self._build_bottom_bar()
        self._build_sheets_section()
        self._build_columns_section()
        self._bind_events()

        self._inspect_now()
        self.top.update_idletasks()

    # ------------------------------------------------------------------ UI builders
    def _build_file_section(self) -> None:
        top_box = ttk.LabelFrame(self.body, text="Spreadsheet File", padding=(10, 6))
        top_box.pack(fill="x", pady=(0, 6))
        top_box.columnconfigure(1, weight=1)

        ttk.Label(top_box, text="File:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        fe = FolderEntry(
            top_box,
            self.path_var,
            kind="file",
            filetypes=[("Spreadsheets", "*.xlsx *.xlsm *.csv"), ("All files", "*.*")],
            width=44,
            title="Choose Excel / CSV spreadsheet",
        )
        fe.grid(row=0, column=1, columnspan=3, sticky="ew", pady=2)

        ttk.Label(top_box, text="Label:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        lbl_entry = ttk.Entry(top_box, textvariable=self.label_var, width=28)
        lbl_entry.grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=2)
        Tooltip(lbl_entry, "Optional friendly name (defaults to filename)")

        ttk.Label(top_box, text="Header row:").grid(row=1, column=2, sticky="w", padx=(0, 6), pady=2)
        hdr_row_ctl = ttk.Frame(top_box)
        hdr_row_ctl.grid(row=1, column=3, sticky="e", pady=2)
        ttk.Spinbox(hdr_row_ctl, from_=1, to=50, width=5, textvariable=self.hdr_var).pack(side="left")
        self.reload_btn = ttk.Button(
            hdr_row_ctl, text="↻ Reload", style="Tiny.TButton",
            command=lambda: self._inspect_now(clear_cache=True),
        )
        self.reload_btn.pack(side="left", padx=(6, 0))

        ttk.Checkbutton(top_box, text="Enabled for lookups", variable=self.enabled_var).grid(
            row=2, column=1, sticky="w", pady=(2, 0),
        )
        ttk.Label(
            top_box, textvariable=self.status_var, style="Muted.TLabel", wraplength=590, justify="left",
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

    def _build_bottom_bar(self) -> None:
        # Packed before expanding boxes so action buttons never clip
        btns = ttk.Frame(self.body)
        btns.pack(side="bottom", fill="x", pady=(6, 0))
        self.save_btn = ttk.Button(
            btns, text="＋ Add source" if self.new else "Save", style="Accent.TButton", command=self._save,
        )
        self.save_btn.pack(side="right")
        self.cancel_btn = ttk.Button(btns, text="Cancel", command=self.top.destroy)
        self.cancel_btn.pack(side="right", padx=(0, 6))

        ttk.Label(
            self.body, textvariable=self.summary_var, style="Muted.TLabel", wraplength=610, justify="left",
        ).pack(side="bottom", anchor="w", pady=(2, 4))

        self.state["save_btn"] = self.save_btn
        self.state["cancel_btn"] = self.cancel_btn

    def _build_sheets_section(self) -> None:
        sheets_box = ttk.LabelFrame(self.body, text="Sheets / Tabs (leave unchecked = first tab)", padding=(8, 6))
        sheets_box.pack(fill="both", expand=True, pady=(0, 6))

        s_bar = ttk.Frame(sheets_box)
        s_bar.pack(fill="x", pady=(0, 4))
        ttk.Checkbutton(s_bar, text="Search all sheets in this workbook", variable=self.all_sheets_var).pack(side="left")
        ttk.Button(s_bar, text="Select all", style="Tiny.TButton", command=self._select_all_sheets).pack(side="right")
        ttk.Button(s_bar, text="Clear (first)", style="Tiny.TButton", command=self._clear_sheets).pack(side="right", padx=(0, 4))

        self.s_scroll = ScrollFrame(sheets_box)
        self.s_scroll.pack(fill="both", expand=True)
        if hasattr(self.s_scroll, "canvas"):
            self.s_scroll.canvas.configure(height=80)

        s_add_bar = ttk.Frame(sheets_box)
        s_add_bar.pack(fill="x", pady=(4, 0))
        ttk.Label(s_add_bar, text="Add tab:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        s_add_entry = ttk.Entry(s_add_bar, textvariable=self.custom_tab_var, width=26)
        s_add_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        s_add_entry.bind("<Return>", self._add_custom_tab)
        ttk.Button(s_add_bar, text="＋ Add", style="Tiny.TButton", command=self._add_custom_tab).pack(side="left")

    def _build_columns_section(self) -> None:
        cols_box = ttk.LabelFrame(self.body, text="Lookup Columns (leave unchecked = auto-detect)", padding=(8, 6))
        cols_box.pack(fill="both", expand=True, pady=(0, 4))

        c_bar = ttk.Frame(cols_box)
        c_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(c_bar, text="Filter:").pack(side="left", padx=(0, 4))
        ttk.Entry(c_bar, textvariable=self.col_filter_var, width=22).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(c_bar, text="Select all", style="Tiny.TButton", command=self._select_all_cols).pack(side="right")
        ttk.Button(c_bar, text="Clear (auto)", style="Tiny.TButton", command=self._clear_cols).pack(side="right", padx=(0, 4))

        self.c_scroll = ScrollFrame(cols_box)
        self.c_scroll.pack(fill="both", expand=True)
        if hasattr(self.c_scroll, "canvas"):
            self.c_scroll.canvas.configure(height=120)

        c_add_bar = ttk.Frame(cols_box)
        c_add_bar.pack(fill="x", pady=(4, 0))
        ttk.Label(c_add_bar, text="Add column:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        c_add_entry = ttk.Entry(c_add_bar, textvariable=self.custom_col_var, width=26)
        c_add_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        c_add_entry.bind("<Return>", self._add_custom_col)
        ttk.Button(c_add_bar, text="＋ Add", style="Tiny.TButton", command=self._add_custom_col).pack(side="left")

    def _bind_events(self) -> None:
        self.path_var.trace_add("write", self._inspect_async)
        self.hdr_var.trace_add("write", self._inspect_async)
        self.all_sheets_var.trace_add("write", self._on_all_sheets_toggle)
        self.col_filter_var.trace_add("write", lambda *_: self._rebuild_cols_ui())
        self.top.bind("<Escape>", lambda _e: self.top.destroy())
        self.top.bind("<Control-Return>", self._save)
        self.top.bind("<Destroy>", self._on_destroy)

    # ------------------------------------------------------------------ logic
    def _parse_header_row(self) -> int:
        try:
            return max(1, min(50, int(float(self.hdr_var.get() or 1))))
        except (TypeError, ValueError):
            return 1

    def _active_tabs_for_columns(self) -> list[str]:
        all_tabs = self.state["all_tabs"]
        if not all_tabs:
            return []
        if self.all_sheets_var.get():
            return list(all_tabs)
        if self.selected_sheets:
            wanted = {s.casefold() for s in self.selected_sheets}
            matched = [t for t in all_tabs if t.casefold() in wanted]
            return matched or [all_tabs[0]]
        return [all_tabs[0]]

    def _update_summary(self) -> None:
        s_txt = "All sheets" if self.all_sheets_var.get() else (
            ", ".join(self.selected_sheets) if self.selected_sheets else "First sheet"
        )
        c_txt = ", ".join(self.selected_cols) if self.selected_cols else "Auto-detect"
        self.summary_var.set(f"Active selection → Sheets: {s_txt}   |   Columns: {c_txt}")

    @staticmethod
    def _set_unique(target: list[str], item: str, add: bool) -> None:
        key = item.casefold()
        for existing in list(target):
            if existing.casefold() == key:
                target.remove(existing)
        if add:
            target.append(item)

    @staticmethod
    def _unique_names(*groups: Sequence[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for grp in groups:
            for name in grp:
                s = name.strip()
                if s and s.casefold() not in seen:
                    seen.add(s.casefold())
                    out.append(s)
        return out

    def _rebuild_sheets_ui(self) -> None:
        if not self.s_scroll.winfo_exists():
            return
        for w in self.s_scroll.body.winfo_children():
            w.destroy()
        self.state["sheet_vars"].clear()

        candidates = self._unique_names(self.state["all_tabs"], self.selected_sheets, self.custom_tabs)
        if not candidates:
            ttk.Label(
                self.s_scroll.body,
                text="No sheets loaded yet — browse for a file or add a tab name below.",
                style="Muted.TLabel",
            ).pack(anchor="w", padx=4, pady=4)
            self._update_summary()
            return

        selected_low = {s.casefold() for s in self.selected_sheets}
        in_file_low = {s.casefold() for s in self.state["all_tabs"]}
        is_all = bool(self.all_sheets_var.get())
        self.s_scroll.body.columnconfigure(0, weight=1)
        self.s_scroll.body.columnconfigure(1, weight=1)

        for idx, tab_name in enumerate(candidates):
            var = tk.BooleanVar(value=(tab_name.casefold() in selected_low))
            self.state["sheet_vars"][tab_name] = var
            disp = tab_name if (not in_file_low or tab_name.casefold() in in_file_low) else f"{tab_name} (custom)"
            chk = ttk.Checkbutton(self.s_scroll.body, text=disp, variable=var)
            if is_all:
                chk.configure(state="disabled")
            chk.grid(row=idx // 2, column=idx % 2, sticky="w", padx=6, pady=2)

            def on_toggle(*_a, name=tab_name, v=var) -> None:
                self._set_unique(self.selected_sheets, name, bool(v.get()))
                self._rebuild_cols_ui()
                self._update_summary()

            var.trace_add("write", on_toggle)

        self.s_scroll.bind_children()
        self._update_summary()

    def _rebuild_cols_ui(self) -> None:
        if not self.c_scroll.winfo_exists():
            return
        for w in self.c_scroll.body.winfo_children():
            w.destroy()
        self.state["col_vars"].clear()

        loaded_cols = CL.union_columns(self.state["cols_by_tab"], self._active_tabs_for_columns())
        candidates = self._unique_names(loaded_cols, self.selected_cols, self.custom_cols)
        q = self.col_filter_var.get().strip().casefold()
        shown = [c for c in candidates if not q or q in c.casefold()]

        if not shown:
            msg = (
                "No columns match the filter."
                if candidates and q
                else "No columns loaded yet — browse for a file or add a column heading below."
            )
            ttk.Label(self.c_scroll.body, text=msg, style="Muted.TLabel").pack(anchor="w", padx=4, pady=4)
            self._update_summary()
            return

        selected_low = {c.casefold() for c in self.selected_cols}
        in_file_low = {c.casefold() for c in loaded_cols}
        self.c_scroll.body.columnconfigure(0, weight=1)
        self.c_scroll.body.columnconfigure(1, weight=1)

        for idx, col_name in enumerate(shown):
            var = tk.BooleanVar(value=(col_name.casefold() in selected_low))
            self.state["col_vars"][col_name] = var
            disp = col_name if (not in_file_low or col_name.casefold() in in_file_low) else f"{col_name} (custom)"
            ttk.Checkbutton(self.c_scroll.body, text=disp, variable=var).grid(
                row=idx // 2, column=idx % 2, sticky="w", padx=6, pady=2,
            )

            def on_toggle(*_a, name=col_name, v=var) -> None:
                self._set_unique(self.selected_cols, name, bool(v.get()))
                self._update_summary()

            var.trace_add("write", on_toggle)

        self.c_scroll.bind_children()
        self._update_summary()

    def _inspect_now(self, *_args, clear_cache: bool = False) -> None:
        if self.state["inspect_job"] is not None:
            safe_after_cancel(self.top, self.state["inspect_job"])
            self.state["inspect_job"] = None
        if clear_cache:
            CL.clear_caches()
        raw_path = self.path_var.get().strip()
        if not raw_path:
            self.state["all_tabs"] = []
            self.state["cols_by_tab"] = {}
            self.state["error"] = ""
            self.status_var.set("Pick an Excel (.xlsx / .xlsm) or CSV file to load its sheets and columns.")
            self._rebuild_sheets_ui()
            self._rebuild_cols_ui()
            return

        p = Path(raw_path)
        if not p.is_file():
            self.state["all_tabs"] = []
            self.state["cols_by_tab"] = {}
            self.state["error"] = f"File not found: {raw_path}"
            self.status_var.set(f"⚠ File not found: {p.name or raw_path}")
            self._rebuild_sheets_ui()
            self._rebuild_cols_ui()
            return

        hdr = self._parse_header_row()
        try:
            all_tabs, cols_by_tab = CL.inspect_workbook(str(p), header_row=hdr, all_sheets=True)
            self.state["all_tabs"] = all_tabs
            self.state["cols_by_tab"] = cols_by_tab
            self.state["error"] = ""
            total_cols = len(CL.union_columns(cols_by_tab))
            self.status_var.set(f"✔ Loaded {p.name}: {len(all_tabs)} sheet(s), {total_cols} column(s) at row {hdr}.")
        except SheetError as exc:
            self.state["all_tabs"] = []
            self.state["cols_by_tab"] = {}
            self.state["error"] = str(exc)
            self.status_var.set(f"⚠ {exc}")
        except Exception as exc:
            self.state["all_tabs"] = []
            self.state["cols_by_tab"] = {}
            self.state["error"] = str(exc)
            self.status_var.set(f"⚠ Could not read file: {exc}")

        self._rebuild_sheets_ui()
        self._rebuild_cols_ui()

    def _inspect_async(self, *_args) -> None:
        if self.state["inspect_job"] is not None:
            safe_after_cancel(self.top, self.state["inspect_job"])
        self.state["inspect_job"] = self.top.after(120, self._inspect_now)

    def _add_custom_tab(self, _e=None) -> None:
        val = self.custom_tab_var.get().strip()
        if not val:
            return
        for part in CL.parse_multi_values(val):
            self._set_unique(self.custom_tabs, part, True)
            self._set_unique(self.selected_sheets, part, True)
        self.custom_tab_var.set("")
        self.all_sheets_var.set(False)
        self._rebuild_sheets_ui()
        self._rebuild_cols_ui()

    def _add_custom_col(self, _e=None) -> None:
        val = self.custom_col_var.get().strip()
        if not val:
            return
        for part in CL.parse_multi_values(val):
            self._set_unique(self.custom_cols, part, True)
            self._set_unique(self.selected_cols, part, True)
        self.custom_col_var.set("")
        self._rebuild_cols_ui()

    def _select_all_sheets(self) -> None:
        self.all_sheets_var.set(False)
        for tab in self.state["all_tabs"]:
            self._set_unique(self.selected_sheets, tab, True)
        self._rebuild_sheets_ui()
        self._rebuild_cols_ui()

    def _clear_sheets(self) -> None:
        self.all_sheets_var.set(False)
        self.selected_sheets.clear()
        self._rebuild_sheets_ui()
        self._rebuild_cols_ui()

    def _select_all_cols(self) -> None:
        active_cols = CL.union_columns(self.state["cols_by_tab"], self._active_tabs_for_columns())
        q = self.col_filter_var.get().strip().casefold()
        for col_name in active_cols:
            if not q or q in col_name.casefold():
                self._set_unique(self.selected_cols, col_name, True)
        self._rebuild_cols_ui()

    def _clear_cols(self) -> None:
        self.selected_cols.clear()
        self._rebuild_cols_ui()

    def _on_all_sheets_toggle(self, *_args) -> None:
        self._rebuild_sheets_ui()
        self._rebuild_cols_ui()

    def _save(self, _e=None) -> None:
        raw_path = self.path_var.get().strip()
        if not raw_path:
            error(self.top, "Choose an Excel or CSV file first.")
            return
        self.result["rec"] = CL.normalize_sheet_source({
            "path": raw_path,
            "sheets": [] if self.all_sheets_var.get() else list(self.selected_sheets),
            "columns": list(self.selected_cols),
            "header_row": self._parse_header_row(),
            "all_sheets": bool(self.all_sheets_var.get()),
            "enabled": bool(self.enabled_var.get()),
            "label": self.label_var.get().strip(),
        })
        self.top.destroy()

    def _on_destroy(self, event) -> None:
        if event.widget is self.top and self.state["inspect_job"] is not None:
            safe_after_cancel(self.top, self.state["inspect_job"])
            self.state["inspect_job"] = None


def _build_sheet_source_dialog(
    parent: tk.Misc,
    app,
    record: dict,
    *,
    new: bool = False,
) -> tuple[tk.Toplevel, dict]:
    """Build the Excel/CSV source modal and return `(top, state)`."""
    dlg = SheetSourceDialog(parent, app, record, new=new)
    return dlg.top, dlg.state


def edit_sheet_source_dialog(
    parent: tk.Misc,
    app,
    record: dict,
    *,
    new: bool = False,
) -> dict | None:
    """Modal dialog to configure one Excel/CSV file with dynamic sheet and column multi-select."""
    top, state = _build_sheet_source_dialog(parent, app, record, new=new)
    top.grab_set()
    top.wait_window()
    return state["result"]["rec"]


class CandidateSheetsEditor(ttk.Frame):
    """Multi-file, multi-sheet, multi-column Excel/CSV source editor widget."""

    def __init__(
        self,
        parent: tk.Misc,
        app,
        value: list[dict] | None = None,
        on_change: Callable[[list[dict]], None] | None = None,
        *,
        height: int = 6,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.on_change = on_change
        self.records: list[dict] = [CL.normalize_sheet_source(r) for r in (value or []) if isinstance(r, dict)]

        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 4))
        ttk.Button(bar, text="＋ Add Excel / CSV…", style="Accent.TButton", command=self.add_files).pack(side="left")
        ttk.Button(bar, text="Edit…", command=self.edit).pack(side="left", padx=(4, 2))
        ttk.Button(bar, text="Duplicate", command=self.duplicate).pack(side="left", padx=2)
        ttk.Button(bar, text="Remove", command=self.remove).pack(side="left", padx=2)
        ttk.Button(bar, text="▲", width=3, command=lambda: self.move(-1)).pack(side="left", padx=(8, 1))
        ttk.Button(bar, text="▼", width=3, command=lambda: self.move(1)).pack(side="left")
        ttk.Button(bar, text="On / Off", style="Tiny.TButton", command=self.toggle_selected).pack(side="right")

        cols = ("_on", "file", "sheets", "columns", "header")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", height=height, selectmode="extended")
        self.tree.heading("_on", text="On")
        self.tree.heading("file", text="Excel / CSV File")
        self.tree.heading("sheets", text="Sheets / Tabs")
        self.tree.heading("columns", text="Lookup Columns")
        self.tree.heading("header", text="Hdr")

        self.tree.column("_on", width=36, anchor="center", stretch=False)
        self.tree.column("file", width=210, stretch=True)
        self.tree.column("sheets", width=155, stretch=False)
        self.tree.column("columns", width=175, stretch=False)
        self.tree.column("header", width=42, anchor="center", stretch=False)

        ys = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)

        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<Return>", lambda _e: self.edit())
        self.tree.bind("<Delete>", lambda _e: self.remove())
        self.tree.bind("<space>", lambda _e: self.toggle_selected())
        self.tree.tag_configure("off", foreground=app.theme.p["muted"])
        app.theme.on_change(lambda: self.tree.winfo_exists() and self.tree.tag_configure("off", foreground=app.theme.p["muted"]))

        self.refresh()

    def get(self) -> list[dict]:
        return copy.deepcopy(self.records)

    def set(self, records: list[dict] | None) -> None:
        self.records = [CL.normalize_sheet_source(r) for r in (records or []) if isinstance(r, dict)]
        self.refresh()

    def _changed(self) -> None:
        self.refresh()
        if self.on_change is not None:
            self.on_change(self.get())

    def refresh(self) -> None:
        sel = []
        for iid in self.tree.selection():
            try:
                sel.append(self.tree.index(iid))
            except tk.TclError:
                pass
        self.tree.delete(*self.tree.get_children())
        for idx, rec in enumerate(self.records):
            path_str = rec.get("path", "")
            label = rec.get("label") or (Path(path_str).name if path_str else "(no file)")
            if path_str and not Path(path_str).is_file():
                label = f"⚠ {label}"
            vals = (
                "✔" if rec.get("enabled", True) else "—",
                label,
                _summarize_sheets(rec),
                _summarize_columns(rec),
                rec.get("header_row", 1),
            )
            tags = () if rec.get("enabled", True) else ("off",)
            self.tree.insert("", "end", iid=str(idx), values=vals, tags=tags)
        valid_sel = [str(i) for i in sel if 0 <= i < len(self.records)]
        if valid_sel:
            self.tree.selection_set(valid_sel)

    def _sel(self) -> list[int]:
        out: list[int] = []
        for iid in self.tree.selection():
            try:
                out.append(int(iid))
            except (TypeError, ValueError):
                pass
        return sorted(out)

    def add_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Choose one or more candidate Excel / CSV files",
            filetypes=[("Spreadsheets", "*.xlsx *.xlsm *.csv"), ("All files", "*.*")],
            parent=self.winfo_toplevel(),
        )
        if not paths:
            return
        if len(paths) == 1:
            rec = edit_sheet_source_dialog(
                self,
                self.app,
                {"path": paths[0], "sheets": [], "columns": [], "header_row": 1, "all_sheets": False, "enabled": True},
                new=True,
            )
            if rec is not None:
                self.records.append(rec)
                self._changed()
                self.tree.selection_set(str(len(self.records) - 1))
            return

        start = len(self.records)
        for p in paths:
            self.records.append(CL.normalize_sheet_source({
                "path": p,
                "sheets": [],
                "columns": [],
                "header_row": 1,
                "all_sheets": False,
                "enabled": True,
            }))
        self._changed()
        self.tree.selection_set([str(i) for i in range(start, len(self.records))])

    def add_record(self, rec: dict) -> None:
        self.records.append(CL.normalize_sheet_source(rec))
        self._changed()
        self.tree.selection_set(str(len(self.records) - 1))

    def edit(self) -> None:
        sel = self._sel()
        if not sel:
            return
        idx = sel[0]
        updated = edit_sheet_source_dialog(self, self.app, self.records[idx], new=False)
        if updated is not None:
            self.records[idx] = updated
            self._changed()
            self.tree.selection_set(str(idx))

    def duplicate(self) -> None:
        sel = self._sel()
        if not sel:
            return
        for idx in reversed(sel):
            self.records.insert(idx + 1, copy.deepcopy(self.records[idx]))
        self._changed()

    def remove(self) -> None:
        sel = self._sel()
        if not sel:
            return
        noun = "spreadsheet source" if len(sel) == 1 else "spreadsheet sources"
        if confirm(self, f"Remove {len(sel)} {noun}?"):
            for idx in reversed(sel):
                del self.records[idx]
            self._changed()

    def move(self, step: int) -> None:
        sel = self._sel()
        if not sel:
            return
        order = sel if step < 0 else sel[::-1]
        for idx in order:
            nxt = idx + step
            if 0 <= nxt < len(self.records) and nxt not in sel:
                self.records[idx], self.records[nxt] = self.records[nxt], self.records[idx]
        self._changed()
        moved = [str(i + step) for i in sel if 0 <= i + step < len(self.records)]
        if moved:
            self.tree.selection_set(moved)

    def toggle_selected(self) -> str:
        sel = self._sel()
        if sel:
            for idx in sel:
                self.records[idx]["enabled"] = not self.records[idx].get("enabled", True)
            self._changed()
        return "break"

    def _on_double(self, event) -> None:
        identify_region = getattr(self.tree, "identify_region", None)
        if callable(identify_region) and identify_region(event.x, event.y) != "cell":
            return
        identify_col = getattr(self.tree, "identify_column", None)
        if callable(identify_col) and identify_col(event.x) == "#1":
            self.toggle_selected()
        else:
            self.edit()


def open_candidate_sheets_dialog(
    parent: tk.Misc,
    app,
    setting_key: str,
    *,
    title: str = "Candidate Info Excel Sources",
    fallback_sources: Sequence[CL.SheetSource] = (),
    on_saved: Callable[[], None] | None = None,
) -> tk.Toplevel:
    """Open a modal dialog to manage multi-file/multi-sheet/multi-column sources for `setting_key`."""
    top, body = modal(parent, title, width=740, height=480)
    top.minsize(600, 380)
    top.resizable(True, True)
    top.transient(parent.winfo_toplevel())

    ttk.Label(
        body,
        text=(
            "Add one or more Excel / CSV files and click Edit… on any file to choose its sheets/tabs and "
            "lookup columns dynamically. Changes save automatically."
        ),
        style="Muted.TLabel",
        wraplength=690,
        justify="left",
    ).pack(anchor="w", pady=(0, 8))

    initial = app.settings.get(setting_key, []) or []
    editor_holder: dict[str, CandidateSheetsEditor | None] = {"ed": None}

    def handle_change(recs: list[dict]) -> None:
        app.settings.set(setting_key, recs)
        CP.clear_caches()
        if on_saved is not None:
            on_saved()

    bar = ttk.Frame(body)
    bar.pack(side="bottom", fill="x", pady=(8, 0))

    ed = CandidateSheetsEditor(body, app, initial, handle_change, height=10)
    editor_holder["ed"] = ed
    ed.pack(fill="both", expand=True)

    if not initial and fallback_sources:
        def import_active() -> None:
            ed_ref = editor_holder["ed"]
            if ed_ref is None:
                return
            imported = [CL.sheet_source_to_dict(s) for s in fallback_sources if s.path]
            if not imported:
                return
            ed_ref.set(imported)
            handle_change(ed_ref.get())
            import_btn.configure(state="disabled")

        import_btn = ttk.Button(bar, text="Import active sheet(s)", command=import_active)
        import_btn.pack(side="left")

    def close() -> None:
        CP.clear_caches()
        if on_saved is not None:
            on_saved()
        top.destroy()

    ttk.Button(bar, text="Done", style="Accent.TButton", command=close).pack(side="right")
    top.bind("<Escape>", lambda _e: close())
    top.update_idletasks()
    top.grab_set()
    return top
