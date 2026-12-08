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
from .widgets import FolderEntry, ScrollFrame, Tooltip, confirm, error, modal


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


def _build_sheet_source_dialog(
    parent: tk.Misc,
    app,
    record: dict,
    *,
    new: bool = False,
) -> tuple[tk.Toplevel, dict]:
    """Build the Excel/CSV source modal and return `(top, state)`."""
    working = CL.normalize_sheet_source(record)
    top, body = modal(
        parent,
        "Add Excel / CSV Source" if new else "Edit Excel / CSV Source",
        width=660,
        height=620,
    )
    top.minsize(560, 480)
    top.resizable(True, True)
    top.transient(parent.winfo_toplevel())

    result: dict[str, dict | None] = {"rec": None}

    path_var = tk.StringVar(value=working["path"])
    label_var = tk.StringVar(value=working["label"])
    hdr_var = tk.StringVar(value=str(working["header_row"]))
    all_sheets_var = tk.BooleanVar(value=bool(working["all_sheets"]))
    enabled_var = tk.BooleanVar(value=bool(working["enabled"]))
    custom_tab_var = tk.StringVar()
    custom_col_var = tk.StringVar()
    col_filter_var = tk.StringVar()
    status_var = tk.StringVar(value="Pick an Excel (.xlsx / .xlsm) or CSV file to load its sheets and columns.")
    summary_var = tk.StringVar()

    selected_sheets: list[str] = list(working["sheets"])
    selected_cols: list[str] = list(working["columns"])
    custom_tabs: list[str] = []
    custom_cols: list[str] = []

    state: dict = {
        "all_tabs": [],
        "cols_by_tab": {},
        "inspect_job": None,
        "sheet_vars": {},
        "col_vars": {},
        "error": "",
        "result": result,
    }

    # --- Top file & header controls ---
    top_box = ttk.LabelFrame(body, text="Spreadsheet File", padding=(10, 6))
    top_box.pack(fill="x", pady=(0, 6))
    top_box.columnconfigure(1, weight=1)

    ttk.Label(top_box, text="File:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
    fe = FolderEntry(
        top_box,
        path_var,
        kind="file",
        filetypes=[("Spreadsheets", "*.xlsx *.xlsm *.csv"), ("All files", "*.*")],
        width=44,
        title="Choose Excel / CSV spreadsheet",
    )
    fe.grid(row=0, column=1, columnspan=3, sticky="ew", pady=2)

    ttk.Label(top_box, text="Label:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
    lbl_entry = ttk.Entry(top_box, textvariable=label_var, width=28)
    lbl_entry.grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=2)
    Tooltip(lbl_entry, "Optional friendly name (defaults to filename)")

    ttk.Label(top_box, text="Header row:").grid(row=1, column=2, sticky="w", padx=(0, 6), pady=2)
    hdr_row_ctl = ttk.Frame(top_box)
    hdr_row_ctl.grid(row=1, column=3, sticky="e", pady=2)
    hdr_spin = ttk.Spinbox(hdr_row_ctl, from_=1, to=50, width=5, textvariable=hdr_var)
    hdr_spin.pack(side="left")
    reload_btn = ttk.Button(hdr_row_ctl, text="↻ Reload", style="Tiny.TButton")
    reload_btn.pack(side="left", padx=(6, 0))

    ttk.Checkbutton(top_box, text="Enabled for lookups", variable=enabled_var).grid(
        row=2, column=1, sticky="w", pady=(2, 0),
    )
    status_lbl = ttk.Label(top_box, textvariable=status_var, style="Muted.TLabel", wraplength=590, justify="left")
    status_lbl.grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

    # --- Bottom summary & action buttons (packed BEFORE expanding boxes so they never clip) ---
    btns = ttk.Frame(body)
    btns.pack(side="bottom", fill="x", pady=(6, 0))
    save_btn = ttk.Button(btns, text="＋ Add source" if new else "Save", style="Accent.TButton")
    save_btn.pack(side="right")
    cancel_btn = ttk.Button(btns, text="Cancel", command=top.destroy)
    cancel_btn.pack(side="right", padx=(0, 6))

    summary_lbl = ttk.Label(body, textvariable=summary_var, style="Muted.TLabel", wraplength=610, justify="left")
    summary_lbl.pack(side="bottom", anchor="w", pady=(2, 4))

    state["save_btn"] = save_btn
    state["cancel_btn"] = cancel_btn

    # --- Sheets / Tabs section ---
    sheets_box = ttk.LabelFrame(body, text="Sheets / Tabs (leave unchecked = first tab)", padding=(8, 6))
    sheets_box.pack(fill="both", expand=True, pady=(0, 6))

    s_bar = ttk.Frame(sheets_box)
    s_bar.pack(fill="x", pady=(0, 4))
    all_chk = ttk.Checkbutton(s_bar, text="Search all sheets in this workbook", variable=all_sheets_var)
    all_chk.pack(side="left")
    s_sel_all_btn = ttk.Button(s_bar, text="Select all", style="Tiny.TButton")
    s_sel_all_btn.pack(side="right")
    s_clear_btn = ttk.Button(s_bar, text="Clear (first)", style="Tiny.TButton")
    s_clear_btn.pack(side="right", padx=(0, 4))

    s_scroll = ScrollFrame(sheets_box)
    s_scroll.pack(fill="both", expand=True)
    if hasattr(s_scroll, "canvas"):
        s_scroll.canvas.configure(height=80)

    s_add_bar = ttk.Frame(sheets_box)
    s_add_bar.pack(fill="x", pady=(4, 0))
    ttk.Label(s_add_bar, text="Add tab:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
    s_add_entry = ttk.Entry(s_add_bar, textvariable=custom_tab_var, width=26)
    s_add_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
    s_add_btn = ttk.Button(s_add_bar, text="＋ Add", style="Tiny.TButton")
    s_add_btn.pack(side="left")

    # --- Columns section ---
    cols_box = ttk.LabelFrame(body, text="Lookup Columns (leave unchecked = auto-detect)", padding=(8, 6))
    cols_box.pack(fill="both", expand=True, pady=(0, 4))

    c_bar = ttk.Frame(cols_box)
    c_bar.pack(fill="x", pady=(0, 4))
    ttk.Label(c_bar, text="Filter:").pack(side="left", padx=(0, 4))
    c_filter_entry = ttk.Entry(c_bar, textvariable=col_filter_var, width=22)
    c_filter_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
    c_sel_all_btn = ttk.Button(c_bar, text="Select all", style="Tiny.TButton")
    c_sel_all_btn.pack(side="right")
    c_clear_btn = ttk.Button(c_bar, text="Clear (auto)", style="Tiny.TButton")
    c_clear_btn.pack(side="right", padx=(0, 4))

    c_scroll = ScrollFrame(cols_box)
    c_scroll.pack(fill="both", expand=True)
    if hasattr(c_scroll, "canvas"):
        c_scroll.canvas.configure(height=120)

    c_add_bar = ttk.Frame(cols_box)
    c_add_bar.pack(fill="x", pady=(4, 0))
    ttk.Label(c_add_bar, text="Add column:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
    c_add_entry = ttk.Entry(c_add_bar, textvariable=custom_col_var, width=26)
    c_add_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
    c_add_btn = ttk.Button(c_add_bar, text="＋ Add", style="Tiny.TButton")
    c_add_btn.pack(side="left")

    # --- Helper logic ---
    def _parse_header_row() -> int:
        try:
            return max(1, min(50, int(float(hdr_var.get() or 1))))
        except (TypeError, ValueError):
            return 1

    def _active_tabs_for_columns() -> list[str]:
        all_tabs = state["all_tabs"]
        if not all_tabs:
            return []
        if all_sheets_var.get():
            return list(all_tabs)
        if selected_sheets:
            wanted = {s.casefold() for s in selected_sheets}
            matched = [t for t in all_tabs if t.casefold() in wanted]
            return matched or [all_tabs[0]]
        return [all_tabs[0]]

    def _update_summary() -> None:
        s_txt = "All sheets" if all_sheets_var.get() else (
            ", ".join(selected_sheets) if selected_sheets else "First sheet"
        )
        c_txt = ", ".join(selected_cols) if selected_cols else "Auto-detect"
        summary_var.set(f"Active selection → Sheets: {s_txt}   |   Columns: {c_txt}")

    def _set_unique(target: list[str], item: str, add: bool) -> None:
        key = item.casefold()
        for existing in list(target):
            if existing.casefold() == key:
                target.remove(existing)
        if add:
            target.append(item)

    def _rebuild_sheets_ui() -> None:
        if not s_scroll.winfo_exists():
            return
        for w in s_scroll.body.winfo_children():
            w.destroy()
        state["sheet_vars"].clear()

        candidates: list[str] = []
        seen: set[str] = set()
        for name in [*state["all_tabs"], *selected_sheets, *custom_tabs]:
            s = name.strip()
            if s and s.casefold() not in seen:
                seen.add(s.casefold())
                candidates.append(s)

        if not candidates:
            ttk.Label(
                s_scroll.body,
                text="No sheets loaded yet — browse for a file or add a tab name below.",
                style="Muted.TLabel",
            ).pack(anchor="w", padx=4, pady=4)
            _update_summary()
            return

        selected_low = {s.casefold() for s in selected_sheets}
        in_file_low = {s.casefold() for s in state["all_tabs"]}
        is_all = bool(all_sheets_var.get())
        s_scroll.body.columnconfigure(0, weight=1)
        s_scroll.body.columnconfigure(1, weight=1)

        for idx, tab_name in enumerate(candidates):
            var = tk.BooleanVar(value=(tab_name.casefold() in selected_low))
            state["sheet_vars"][tab_name] = var
            disp = tab_name if (not in_file_low or tab_name.casefold() in in_file_low) else f"{tab_name} (custom)"
            chk = ttk.Checkbutton(s_scroll.body, text=disp, variable=var)
            if is_all:
                chk.configure(state="disabled")
            chk.grid(row=idx // 2, column=idx % 2, sticky="w", padx=6, pady=2)

            def on_toggle(*_a, name=tab_name, v=var) -> None:
                _set_unique(selected_sheets, name, bool(v.get()))
                _rebuild_cols_ui()
                _update_summary()

            var.trace_add("write", on_toggle)

        s_scroll.bind_children()
        _update_summary()

    def _rebuild_cols_ui() -> None:
        if not c_scroll.winfo_exists():
            return
        for w in c_scroll.body.winfo_children():
            w.destroy()
        state["col_vars"].clear()

        active_tabs = _active_tabs_for_columns()
        loaded_cols = CL.union_columns(state["cols_by_tab"], active_tabs)

        candidates: list[str] = []
        seen: set[str] = set()
        for col_name in [*loaded_cols, *selected_cols, *custom_cols]:
            s = col_name.strip()
            if s and s.casefold() not in seen:
                seen.add(s.casefold())
                candidates.append(s)

        q = col_filter_var.get().strip().casefold()
        shown = [c for c in candidates if not q or q in c.casefold()]

        if not shown:
            msg = (
                "No columns match the filter."
                if candidates and q
                else "No columns loaded yet — browse for a file or add a column heading below."
            )
            ttk.Label(c_scroll.body, text=msg, style="Muted.TLabel").pack(anchor="w", padx=4, pady=4)
            _update_summary()
            return

        selected_low = {c.casefold() for c in selected_cols}
        in_file_low = {c.casefold() for c in loaded_cols}
        c_scroll.body.columnconfigure(0, weight=1)
        c_scroll.body.columnconfigure(1, weight=1)

        for idx, col_name in enumerate(shown):
            var = tk.BooleanVar(value=(col_name.casefold() in selected_low))
            state["col_vars"][col_name] = var
            disp = col_name if (not in_file_low or col_name.casefold() in in_file_low) else f"{col_name} (custom)"
            chk = ttk.Checkbutton(c_scroll.body, text=disp, variable=var)
            chk.grid(row=idx // 2, column=idx % 2, sticky="w", padx=6, pady=2)

            def on_toggle(*_a, name=col_name, v=var) -> None:
                _set_unique(selected_cols, name, bool(v.get()))
                _update_summary()

            var.trace_add("write", on_toggle)

        c_scroll.bind_children()
        _update_summary()

    def _inspect_now(*_args, clear_cache: bool = False) -> None:
        if state["inspect_job"] is not None:
            try:
                top.after_cancel(state["inspect_job"])
            except Exception:
                pass
            state["inspect_job"] = None
        if clear_cache:
            CL.clear_caches()
        raw_path = path_var.get().strip()
        if not raw_path:
            state["all_tabs"] = []
            state["cols_by_tab"] = {}
            state["error"] = ""
            status_var.set("Pick an Excel (.xlsx / .xlsm) or CSV file to load its sheets and columns.")
            _rebuild_sheets_ui()
            _rebuild_cols_ui()
            return

        p = Path(raw_path)
        if not p.is_file():
            state["all_tabs"] = []
            state["cols_by_tab"] = {}
            state["error"] = f"File not found: {raw_path}"
            status_var.set(f"⚠ File not found: {p.name or raw_path}")
            _rebuild_sheets_ui()
            _rebuild_cols_ui()
            return

        hdr = _parse_header_row()
        try:
            all_tabs, cols_by_tab = CL.inspect_workbook(str(p), header_row=hdr, all_sheets=True)
            state["all_tabs"] = all_tabs
            state["cols_by_tab"] = cols_by_tab
            state["error"] = ""
            total_cols = len(CL.union_columns(cols_by_tab))
            status_var.set(f"✔ Loaded {p.name}: {len(all_tabs)} sheet(s), {total_cols} column(s) at row {hdr}.")
        except SheetError as exc:
            state["all_tabs"] = []
            state["cols_by_tab"] = {}
            state["error"] = str(exc)
            status_var.set(f"⚠ {exc}")
        except Exception as exc:
            state["all_tabs"] = []
            state["cols_by_tab"] = {}
            state["error"] = str(exc)
            status_var.set(f"⚠ Could not read file: {exc}")

        _rebuild_sheets_ui()
        _rebuild_cols_ui()

    def _schedule_inspect(*_args) -> None:
        if state["inspect_job"] is not None:
            try:
                top.after_cancel(state["inspect_job"])
            except Exception:
                pass
        state["inspect_job"] = top.after(120, _inspect_now)

    def _add_custom_tab(_e=None) -> None:
        val = custom_tab_var.get().strip()
        if not val:
            return
        for part in CL.parse_multi_values(val):
            _set_unique(custom_tabs, part, True)
            _set_unique(selected_sheets, part, True)
        custom_tab_var.set("")
        all_sheets_var.set(False)
        _rebuild_sheets_ui()
        _rebuild_cols_ui()

    def _add_custom_col(_e=None) -> None:
        val = custom_col_var.get().strip()
        if not val:
            return
        for part in CL.parse_multi_values(val):
            _set_unique(custom_cols, part, True)
            _set_unique(selected_cols, part, True)
        custom_col_var.set("")
        _rebuild_cols_ui()

    def _select_all_sheets() -> None:
        all_sheets_var.set(False)
        for tab in state["all_tabs"]:
            _set_unique(selected_sheets, tab, True)
        _rebuild_sheets_ui()
        _rebuild_cols_ui()

    def _clear_sheets() -> None:
        all_sheets_var.set(False)
        selected_sheets.clear()
        _rebuild_sheets_ui()
        _rebuild_cols_ui()

    def _select_all_cols() -> None:
        active_cols = CL.union_columns(state["cols_by_tab"], _active_tabs_for_columns())
        q = col_filter_var.get().strip().casefold()
        for col_name in active_cols:
            if not q or q in col_name.casefold():
                _set_unique(selected_cols, col_name, True)
        _rebuild_cols_ui()

    def _clear_cols() -> None:
        selected_cols.clear()
        _rebuild_cols_ui()

    def _on_all_sheets_toggle(*_args) -> None:
        _rebuild_sheets_ui()
        _rebuild_cols_ui()

    def _on_save(_e=None) -> None:
        raw_path = path_var.get().strip()
        if not raw_path:
            error(top, "Choose an Excel or CSV file first.")
            return
        result["rec"] = CL.normalize_sheet_source({
            "path": raw_path,
            "sheets": [] if all_sheets_var.get() else list(selected_sheets),
            "columns": list(selected_cols),
            "header_row": _parse_header_row(),
            "all_sheets": bool(all_sheets_var.get()),
            "enabled": bool(enabled_var.get()),
            "label": label_var.get().strip(),
        })
        top.destroy()

    def _on_destroy(event) -> None:
        if event.widget is top and state["inspect_job"] is not None:
            try:
                top.after_cancel(state["inspect_job"])
            except Exception:
                pass
            state["inspect_job"] = None

    reload_btn.configure(command=lambda: _inspect_now(clear_cache=True))
    s_sel_all_btn.configure(command=_select_all_sheets)
    s_clear_btn.configure(command=_clear_sheets)
    s_add_btn.configure(command=_add_custom_tab)
    s_add_entry.bind("<Return>", _add_custom_tab)
    c_sel_all_btn.configure(command=_select_all_cols)
    c_clear_btn.configure(command=_clear_cols)
    c_add_btn.configure(command=_add_custom_col)
    c_add_entry.bind("<Return>", _add_custom_col)
    save_btn.configure(command=_on_save)

    path_var.trace_add("write", _schedule_inspect)
    hdr_var.trace_add("write", _schedule_inspect)
    all_sheets_var.trace_add("write", _on_all_sheets_toggle)
    col_filter_var.trace_add("write", lambda *_: _rebuild_cols_ui())

    top.bind("<Escape>", lambda _e: top.destroy())
    top.bind("<Control-Return>", _on_save)
    top.bind("<Destroy>", _on_destroy)

    # Populate immediately on open
    _inspect_now()
    top.update_idletasks()
    return top, state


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
            except Exception:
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
