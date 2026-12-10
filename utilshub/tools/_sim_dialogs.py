"""Extracted dialogs for `utilshub.tools.similarity_search`."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import tkinter as tk
from tkinter import filedialog, ttk

from ..core.ocr_search import ChangedFile
from ..core.textutil import human_size
from ..ui.widgets import DataTable, Tooltip, confirm, modal

if TYPE_CHECKING:
    from .similarity_search import SimilaritySearch


class ChangedFilesDialog:
    """Ask the user which modified/reconfigured cached files should be re-OCR'd."""

    def __init__(self, parent: tk.Misc, changed: list[ChangedFile], tool: SimilaritySearch) -> None:
        self.tool = tool
        self.changed = changed
        self.chosen: list[str] = []
        self.cancelled = True
        self.win, body = modal(parent, f"Changed files detected ({len(changed)})", 760, 440)
        self.win.minsize(600, 340)

        ttk.Label(
            body,
            text=(
                f"{len(changed)} cached file(s) changed since they were last OCR'd. "
                "Tick the files to re-OCR and update in the cache (unticked files keep their cached text):"
            ),
            wraplength=700,
            justify="left",
        ).pack(anchor="w", pady=(0, 8))

        self.vars: dict[str, tk.BooleanVar] = {}
        self._build_checklist(body, changed)

        sel_bar = ttk.Frame(body)
        sel_bar.pack(fill="x", pady=(6, 4))
        ttk.Button(sel_bar, text="Select all", style="Tiny.TButton", command=lambda: self._set_all(True)).pack(side="left")
        ttk.Button(sel_bar, text="Select none", style="Tiny.TButton", command=lambda: self._set_all(False)).pack(side="left", padx=6)
        self.always_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(sel_bar, text="Always re-OCR changed files automatically", variable=self.always_var).pack(side="right")

        btn_bar = ttk.Frame(body)
        btn_bar.pack(fill="x", pady=(8, 0))
        ttk.Button(btn_bar, text="Re-OCR selected", style="Accent.TButton", command=self._ok).pack(side="right")
        ttk.Button(btn_bar, text="Keep all cached", command=self._keep_all).pack(side="right", padx=6)
        ttk.Button(btn_bar, text="Cancel", command=self._cancel).pack(side="right")
        self.win.bind("<Escape>", lambda _e: self._cancel())
        self.win.protocol("WM_DELETE_WINDOW", self._cancel)
        self.win.grab_set()
        self.win.wait_window()

    def _build_checklist(self, body: ttk.Frame, changed: list[ChangedFile]) -> None:
        box = ttk.Frame(body)
        box.pack(fill="both", expand=True)

        canvas = tk.Canvas(box, highlightthickness=0, borderwidth=0)
        sb = ttk.Scrollbar(box, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas)
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))

        for cf in changed:
            v = tk.BooleanVar(value=True)
            self.vars[cf.path] = v
            row = ttk.Frame(inner, padding=(2, 3))
            row.pack(fill="x")
            why = "Content changed" if cf.reason == "modified" else "OCR settings changed"
            old_t = datetime.fromtimestamp(cf.old_mtime).strftime("%Y-%m-%d %H:%M") if cf.old_mtime else "?"
            new_t = datetime.fromtimestamp(cf.new_mtime).strftime("%Y-%m-%d %H:%M") if cf.new_mtime else "?"
            detail = f"{Path(cf.path).name}  —  {why}  ({human_size(cf.old_size)} → {human_size(cf.new_size)}, {old_t} → {new_t})"
            cb = ttk.Checkbutton(row, text=detail, variable=v)
            cb.pack(side="left", anchor="w")
            Tooltip(cb, cf.path)

    def _set_all(self, value: bool) -> None:
        for v in self.vars.values():
            v.set(value)

    def _ok(self) -> None:
        self.chosen = [p for p, v in self.vars.items() if v.get()]
        self.cancelled = False
        if self.always_var.get():
            self.tool.put("on_file_changed", "auto")
        self.win.destroy()

    def _keep_all(self) -> None:
        self.chosen = []
        self.cancelled = False
        self.win.destroy()

    def _cancel(self) -> None:
        self.chosen = []
        self.cancelled = True
        self.win.destroy()


class CacheManagerDialog:
    """Inspect, search, prune, export, or clear the persistent OCR cache."""

    def __init__(self, parent: tk.Misc, tool: SimilaritySearch) -> None:
        self.tool = tool
        self.win, body = modal(parent, "OCR Cache Manager", 820, 520)
        self.win.minsize(640, 380)

        self.stats_lbl = ttk.Label(body, style="Muted.TLabel")
        self.stats_lbl.pack(anchor="w", pady=(0, 6))

        self.table = DataTable(
            body,
            [
                ("file", "File", 210),
                ("kind", "Type", 65),
                ("pages", "Pages", 55, "e"),
                ("chars", "Chars", 75, "e"),
                ("how", "Read by", 85),
                ("status", "Status", 80),
                ("folder", "Folder", 240),
            ],
            height=14,
            searchable=True,
            stretch="folder",
        )
        self.table.pack(fill="both", expand=True)
        self.table.tag_colors(missing="err", ok="ok")

        bar = ttk.Frame(body)
        bar.pack(fill="x", pady=(8, 0))
        ttk.Button(bar, text="Remove selected", command=self.remove_selected).pack(side="left")
        ttk.Button(bar, text="Prune missing", command=self.prune_missing).pack(side="left", padx=6)
        ttk.Button(bar, text="Export TXT…", command=self.export_txt).pack(side="left")
        ttk.Button(bar, text="Export JSON…", command=self.export_json).pack(side="left", padx=6)
        ttk.Button(bar, text="Clear all", command=self.clear_all).pack(side="left")
        ttk.Button(bar, text="Close", command=self.win.destroy).pack(side="right")

        self.refresh()

    def refresh(self) -> None:
        self.table.clear()
        for row in self.tool.store.list_summaries():
            status = "OK" if row["exists"] else "Missing"
            tag = () if row["exists"] else ("missing",)
            self.table.add(
                {
                    "file": row["name"],
                    "kind": row["kind"],
                    "pages": row["pages"],
                    "chars": row["char_count"],
                    "how": "OCR" if row["used_ocr"] else "text layer",
                    "status": status,
                    "folder": row["folder"],
                },
                iid=row["norm_path"],
                tags=tag,
            )
        st = self.tool.store.stats()
        self.stats_lbl.configure(
            text=(
                f"{st['docs']} cached document(s) • {st['pages']} page(s) • {st['chars']:,} character(s) • "
                f"DB size {human_size(st['db_bytes'])} • {st['db_path']}"
            )
        )
        self.tool._refresh_cache_btn()

    def remove_selected(self) -> None:
        sel = self.table.selection()
        if not sel:
            return
        self.tool.store.delete(sel)
        for np in sel:
            self.tool.active_docs.pop(np, None)
        self.tool._invalidate_index()
        self.refresh()

    def prune_missing(self) -> None:
        removed = self.tool.store.prune_missing()
        self.tool._drop_missing_active()
        self.refresh()
        self.tool.app.notify(f"Pruned {removed} missing file(s) from cache")

    def export_txt(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Export cached OCR text",
            defaultextension=".txt",
            initialdir=self.tool.output_dir(),
            initialfile="ocr-cache.txt",
            filetypes=[("Text", "*.txt")],
            parent=self.win,
        )
        if path:
            n = self.tool.store.export_to_txt(path)
            self.tool.app.notify(f"Exported {n} document(s) to {Path(path).name}")

    def export_json(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Export cached OCR JSON",
            defaultextension=".json",
            initialdir=self.tool.output_dir(),
            initialfile="ocr-cache.json",
            filetypes=[("JSON", "*.json")],
            parent=self.win,
        )
        if path:
            n = self.tool.store.export_to_json(path)
            self.tool.app.notify(f"Exported {n} document(s) to {Path(path).name}")

    def clear_all(self) -> None:
        if confirm(self.win, "Clear all cached OCR text from the database?"):
            self.tool.store.clear()
            self.tool.active_docs.clear()
            self.tool._invalidate_index()
            self.refresh()
