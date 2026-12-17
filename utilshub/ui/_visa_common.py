"""Shared helpers, DateField widget, and Candidate Info popup for Visa Tracker dialogs."""
from __future__ import annotations

import datetime as dt
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Callable, Sequence

from ..core import visa as V
from ..core.candidate_lookup import (
    Hit,
    SheetSource,
    match_candidate_in_sources,
    parse_multi_values,
)
from ..core.system import open_path
from .widgets import Tooltip


def _vd():
    from . import visa_dialogs
    return visa_dialogs


def _grab(top: tk.Misc) -> None:
    try:
        top.grab_set()
    except tk.TclError:
        pass


def _bind_close(top: tk.Misc, close: Callable[[], None]) -> None:
    top.bind("<Escape>", lambda e: close())


def make_choice(parent: tk.Misc, pairs: list[tuple[str, str]], value: str, width: int = 24, state: str = "readonly"):
    """A combobox that shows labels and hands back the value.  Returns (widget, get, set)."""
    labels = [lbl for _, lbl in pairs]
    var = tk.StringVar(value=dict(pairs).get(value, value if state != "readonly" else (labels[0] if labels else "")))
    cb = ttk.Combobox(parent, textvariable=var, values=labels, state=state, width=width)

    def get() -> str:
        text = var.get()
        return next((v for v, lbl in pairs if lbl == text), text if state != "readonly" else "")

    def put(v: str) -> None:
        var.set(dict(pairs).get(v, v))

    return cb, get, put


class DateField(ttk.Frame):
    """A date box that understands what people type (15/11/2026, 15 Nov 2026, +30, today) and shows what it understood."""

    def __init__(self, parent: tk.Misc, tool, value: str | dt.date | None = None, width: int = 12,
                 on_change: Callable[[], None] | None = None, today_button: bool = True) -> None:
        super().__init__(parent)
        self.tool, self.on_change = tool, on_change
        d = V.to_date(value)
        self.var = tk.StringVar(value=tool.fmt(d) if d else "")
        self.entry = ttk.Entry(self, textvariable=self.var, width=width)
        self.entry.pack(side="left")
        if today_button:
            b = ttk.Button(self, text="Today", style="Tiny.TButton", command=lambda: self.set(tool.today()))
            b.pack(side="left", padx=(4, 0))
        self.hint = ttk.Label(self, style="Muted.TLabel", width=22)
        self.hint.pack(side="left", padx=(6, 0))
        self.var.trace_add("write", lambda *_: self._update())
        self._update(notify=False)                       # the owner is not ready yet while we are being built

    def get_date(self) -> dt.date | None:
        return V.parse_date_input(self.var.get(), self.tool.today(), self.tool.date_order())

    def text(self) -> str:
        return self.var.get().strip()

    def valid(self) -> bool:
        return not self.text() or self.get_date() is not None

    def set(self, value: dt.date | str | None) -> None:
        d = V.to_date(value)
        self.var.set(self.tool.fmt(d) if d else "")

    def iso(self) -> str:
        return V.iso(self.get_date())

    def _update(self, notify: bool = True) -> None:
        if not self.text():
            self.hint.configure(text="", style="Muted.TLabel")
        else:
            d = self.get_date()
            if d is None:
                self.hint.configure(text="✗ not a date", style="Err.TLabel")
            else:
                self.hint.configure(text=f"{self.tool.fmt(d)} · {self.tool.relative(d)}", style="Muted.TLabel")
        if notify and self.on_change:
            self.on_change()


# --------------------------------------------------------------------------- candidate info pop-up
def _resolve_candidate_sources(
    sources: Sequence[SheetSource] | None,
    path: str,
    tab: str,
    name_column: str,
    header_row: int,
) -> list[SheetSource]:
    if sources is not None:
        return [s for s in sources if s.enabled and s.path]
    clean_path = (path or "").strip()
    if not clean_path:
        return []
    raw_tab = (tab or "").strip()
    all_sheets = raw_tab == "*"
    return [SheetSource(
        path=clean_path,
        sheets=[] if all_sheets else parse_multi_values(raw_tab),
        columns=parse_multi_values(name_column),
        header_row=max(1, int(header_row or 1)),
        all_sheets=all_sheets,
    )]


def _hit_source_display(h: Hit, effective_sources: list[SheetSource]) -> str:
    fname = Path(h.source_path).name if h.source_path else Path(effective_sources[0].path).name
    if h.source_label and h.source_label != fname:
        return f"{h.source_label} ({fname})"
    return fname


def _populate_candidate_popup(
    parent: tk.Misc,
    app,
    name: str,
    passport_no: str,
    hits: list[Hit],
    effective_sources: list[SheetSource],
    settings_tool_id: str,
    on_apply: Callable[[Hit], None] | None,
) -> tk.Misc:
    vd = _vd()
    top, body = vd.modal(parent, f"Candidate info - {name or passport_no}", 530, 0)
    top.transient(parent.winfo_toplevel())
    top.bind("<Escape>", lambda e: top.destroy())
    head = tk.StringVar()
    sub_head = tk.StringVar()
    head_lbl = ttk.Label(body, textvariable=head, style="H3.TLabel", wraplength=490, justify="left")
    head_lbl.pack(anchor="w")
    ttk.Label(body, textvariable=sub_head, style="Muted.TLabel", wraplength=490, justify="left").pack(anchor="w", pady=(0, 2))
    tree = ttk.Treeview(
        body, columns=("field", "value"), show="headings",
        height=min(14, max(len(h.fields) for h in hits)), selectmode="browse",
    )
    tree.heading("field", text="Field")
    tree.heading("value", text="Value")
    tree.column("field", width=155, stretch=False)
    tree.column("value", width=340)

    current = [0]

    def show(i: int) -> None:
        current[0] = i
        h = hits[i]
        how = {
            "passport": "passport match", "dob+name": "DOB + name", "partial_name": "partial name",
            "exact": "exact match", "contains": "text match",
        }.get(h.matched_by, h.matched_by or "name")
        src_disp = _hit_source_display(h, effective_sources)
        tab_part = f"  •  Sheet: {h.sheet}" if h.sheet else ""
        col_part = f" [{h.matched_column}]" if h.matched_column else ""
        head.set(f"Fetched from: {src_disp}{tab_part}  •  Row {h.row}")
        path_part = f"  •  {h.source_path}" if h.source_path else ""
        sub_head.set(f"Match {h.score:.0%} ({how}{col_part}){path_part}")
        Tooltip(head_lbl, h.source_path or src_disp)
        tree.delete(*tree.get_children())
        for k, v in h.fields:
            tree.insert("", "end", values=(k, v))

    if len(hits) > 1:
        labels = []
        for h in hits:
            src_disp = _hit_source_display(h, effective_sources)
            tab_suffix = f" › {h.sheet}" if h.sheet else ""
            cand_lbl = h.candidate_name or (h.fields[0][1] if h.fields else "?")
            labels.append(f"{cand_lbl}  ({h.score:.0%}  •  {src_disp}{tab_suffix}  •  row {h.row})")
        pick = tk.StringVar(value=labels[0])
        cb = ttk.Combobox(body, textvariable=pick, values=labels, state="readonly")
        cb.pack(fill="x", pady=(6, 0))
        cb.bind("<<ComboboxSelected>>", lambda e: show(labels.index(pick.get())))
    tree.pack(fill="both", expand=True, pady=6)

    _build_candidate_popup_actions(top, body, app, tree, hits, current, effective_sources, settings_tool_id, on_apply)
    show(0)
    return top


def _build_candidate_popup_actions(
    top: tk.Misc,
    body: ttk.Frame,
    app,
    tree: ttk.Treeview,
    hits: list[Hit],
    current: list[int],
    effective_sources: list[SheetSource],
    settings_tool_id: str,
    on_apply: Callable[[Hit], None] | None,
) -> None:
    def copy_row(_event=None) -> str:
        sel = tree.selection()
        if sel:
            text = "\n".join(str(tree.item(s, "values")[1]) for s in sel)
        else:
            rows = [tree.item(c, "values") for c in tree.get_children()]
            text = "\n".join(f"{k}: {v}" for k, v in rows)
        top.clipboard_clear()
        top.clipboard_append(text)
        return "break"

    tree.bind("<Control-c>", copy_row)

    def open_source_file() -> None:
        h = hits[current[0]]
        target = h.source_path or effective_sources[0].path
        if target and Path(target).is_file():
            open_path(target)

    def open_sheets() -> None:
        from .candidate_sheets_ui import open_candidate_sheets_dialog
        open_candidate_sheets_dialog(
            top, app, f"{settings_tool_id}.info_sources",
            title="Candidate Info Excel Sources", fallback_sources=effective_sources,
        )

    bar = ttk.Frame(body)
    bar.pack(fill="x")
    if on_apply is not None:
        def apply_now() -> None:
            on_apply(hits[current[0]])
            top.destroy()
        ttk.Button(bar, text="Fill empty fields", command=apply_now).pack(side="left")
    ttk.Button(bar, text="Open file", command=open_source_file).pack(side="left", padx=(6 if on_apply is not None else 0, 0))
    ttk.Button(bar, text="⚙ Sheets…", command=open_sheets).pack(side="left", padx=(6, 0))
    ttk.Button(bar, text="Close", style="Accent.TButton", command=top.destroy).pack(side="right")
    ttk.Button(bar, text="Copy", command=copy_row).pack(side="right", padx=6)


def show_candidate_info_popup(
    parent: tk.Misc,
    app,
    name: str,
    path: str = "",
    tab: str = "",
    name_column: str = "",
    header_row: int = 1,
    passport_no: str = "",
    dob: str = "",
    settings_tool_id: str = "visa",
    on_apply: Callable[[Hit], None] | None = None,
    *,
    sources: Sequence[SheetSource] | None = None,
) -> tk.Misc | None:
    """Show the candidate's row from one or more configured spreadsheets in a pop-up."""
    vd = _vd()
    effective_sources = _resolve_candidate_sources(sources, path, tab, name_column, header_row)
    if not effective_sources:
        if vd.confirm(parent, "No candidates sheet is chosen yet.\n\nOpen the settings to choose one?"):
            app.open_settings(settings_tool_id)
        return None
    name = (name or "").strip()
    passport_no = (passport_no or "").strip()
    if not name and not passport_no:
        vd.info(parent, "Select a candidate or enter a name first.")
        return None

    hits, errs = match_candidate_in_sources(
        effective_sources, name=name, passport_no=passport_no, dob=dob, threshold=0.55, limit=10,
    )
    if errs and not hits:
        vd.error(parent, "\n".join(errs))
        return None
    if not hits:
        label = name or passport_no
        src_desc = (
            f"{len(effective_sources)} sheets"
            if len(effective_sources) > 1
            else Path(effective_sources[0].path).name
        )
        vd.info(parent, f"No row for “{label}” was found in {src_desc}.")
        return None

    return _populate_candidate_popup(parent, app, name, passport_no, hits, effective_sources, settings_tool_id, on_apply)
