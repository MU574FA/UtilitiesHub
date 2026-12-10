"""PDF Desk-style pre-processing Page Organizer pop-up window with keyboard shortcuts."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import tkinter as tk
import uuid
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable

from ..core import ocr
from ..core._pdf_backend import FITZ_LOCK, fitz
from ..core.docpack_util import compress_at_least
from ..core.pdfops import (
    COMPRESSION_LEVELS,
    AssembleOptions,
    PageSpec,
    assemble,
    make_searchable,
    pieces_from_pages,
    split_pdf,
)
from ..core.settings import temp_dir
from ..core.system import open_path, reveal
from ..core.textutil import parse_page_ranges, sanitize_filename
from .thumbs import ThumbGrid, ThumbItem
from .viewer import PageViewer
from .widgets import Tooltip, confirm, error, info as info_box, modal

ORGANIZER_PICK_EXTS = [
    ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp",
    ".docx", ".doc", ".pptx", ".ppt", ".rtf", ".odt",
]

ORGANIZER_MODES: list[tuple[str, str]] = [
    ("separate", "Separate documents (apply edits)"),
    ("combined_split", "One combined PDF (auto-split)"),
    ("combined", "One combined PDF (single file)"),
]

SHORTCUTS: list[tuple[str, str]] = [
    ("R / ]", "Rotate selected pages right (+90°)"),
    ("L / [", "Rotate selected pages left (−90°)"),
    ("F", "Rotate selected pages 180°"),
    ("Ctrl+R", "Rotate all pages +90°"),
    ("← / →", "Move selected pages earlier / later"),
    ("Home / End", "Move selected pages to start / end"),
    ("Del / Backspace", "Delete selected pages"),
    ("Shift+Del", "Remove all pages of selected file(s)"),
    ("K", "Keep only selected pages"),
    ("Ctrl+D", "Duplicate selected page(s)"),
    ("M / Ctrl+M", "Merge selected pages into one PDF"),
    ("S / V", "Sort by filename / Reverse page order"),
    ("Ctrl+A / Ctrl+Shift+A", "Select all / Clear selection"),
    ("Ctrl+Z / Ctrl+Y", "Undo / Redo page edits"),
    ("Ctrl+O / Ctrl+Shift+O", "Add files / Add folder"),
    ("Ctrl+S", "Save combined PDF to disk (PDF Desk)"),
    ("Ctrl+E", "Extract selected pages to PDF"),
    ("O", "Open selected page's original file"),
    ("F1 / ?", "Show shortcuts help"),
    ("Ctrl+Enter", "Continue to Doc Packer"),
    ("Esc", "Cancel"),
]

_TEXT_INPUT_CLASSES = (tk.Entry, ttk.Entry, ttk.Spinbox, ttk.Combobox, tk.Text)


def _natural_key(path: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", Path(path).name)]


class PageOrganizerDialog:
    """Combined PDF Desk-style pop-up window for rearranging, rotating, deleting, and merging pages."""

    def __init__(
        self,
        parent: tk.Misc,
        app,
        initial_paths: list[str] | None = None,
        *,
        initial_specs: list[PageSpec] | None = None,
        initial_sources: dict[str, int] | None = None,
        passthrough_files: list[str] | None = None,
        initial_mode: str = "separate",
        pre_organize: bool = True,
        on_toggle_pre_organize: Callable[[bool], None] | None = None,
        on_mode_change: Callable[[str], None] | None = None,
        on_continue: Callable[[list[PageSpec], dict[str, int], str, list[str], list[str]], None] | None = None,
        on_skip: Callable[[], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        title: str = "Organize & Combine Pages — Doc Packer",
        continue_label: str = "▶ Continue to Doc Packer (Ctrl+Enter)",
        show_skip: bool = True,
        initial_dir: str | None = None,
    ) -> None:
        self.parent = parent
        self.app = app
        self.initial_dir = initial_dir or ""
        self.on_toggle_pre_organize = on_toggle_pre_organize
        self.on_mode_change = on_mode_change
        self.on_continue = on_continue
        self.on_skip = on_skip
        self.on_cancel = on_cancel
        self.continue_label = continue_label
        self.show_skip = show_skip

        self.sources: dict[str, int] = dict(initial_sources or {})
        self.passthrough_files: list[str] = list(passthrough_files or [])
        self._merged_temp_dirs: list[str] = []
        self.last_output = ""
        self.loading = False
        self._closed = False
        self._undo: list[list[tuple]] = []
        self._redo: list[list[tuple]] = []
        self._last_snapshot: list[tuple] = []
        self._initial_snapshot: list[tuple] = []
        self._restoring_history = False
        self._pending_initial_reset = bool(initial_paths and not initial_specs)
        self._shortcuts_win: tk.Toplevel | None = None

        self._mode_by_label = {label: key for key, label in ORGANIZER_MODES}
        self._label_by_mode = {key: label for key, label in ORGANIZER_MODES}
        mode_key = initial_mode if initial_mode in self._label_by_mode else "separate"
        self.mode_var = tk.StringVar(value=self._label_by_mode[mode_key])
        self.pre_org_var = tk.BooleanVar(value=bool(pre_organize))

        self._build_window(title)
        self._bind_shortcuts()

        if initial_specs:
            self._load_specs(initial_specs)
        elif initial_paths:
            self.add_paths(list(initial_paths), reset_history=True)
        else:
            self._update_counts()

    # ------------------------------------------------------------------ window & UI
    def _build_window(self, title: str) -> None:
        p = self.app.theme.p
        top = self.top = tk.Toplevel(self.parent)
        top.title(title)
        top.geometry("1180x740")
        top.minsize(880, 540)
        try:
            top.configure(background=p["bg"])
            top.app = self.app
        except tk.TclError:
            pass
        top.update_idletasks()
        root = self.parent.winfo_toplevel()
        x = root.winfo_rootx() + max(20, (root.winfo_width() - 1180) // 2)
        y = root.winfo_rooty() + max(20, (root.winfo_height() - 740) // 3)
        top.geometry(f"1180x740+{x}+{y}")
        top.protocol("WM_DELETE_WINDOW", self.cancel)

        body = ttk.Frame(top, padding=10)
        body.pack(fill="both", expand=True)

        self._build_toolbars(body)
        self._build_bottom_bar(body)
        self._build_workspace(body)

    def _build_toolbars(self, body: ttk.Frame) -> None:
        r1 = ttk.Frame(body)
        r1.pack(fill="x", pady=(0, 3))
        for text, cmd, tip in (
            ("+ Add files…", self.pick_files, "Add PDF, image or Office files (Ctrl+O)"),
            ("+ Add folder…", self.pick_folder, "Add all supported files from a folder (Ctrl+Shift+O)"),
            ("Remove file", self.remove_files_of_selection, "Remove all pages of the selected file(s) (Shift+Del)"),
            ("↩ Undo", self.undo, "Undo last page edit (Ctrl+Z)"),
            ("↪ Redo", self.redo, "Redo page edit (Ctrl+Y)"),
            ("Reset", self.reset, "Restore the original pages and rotations"),
        ):
            b = ttk.Button(r1, text=text, command=cmd)
            b.pack(side="left", padx=(0, 4))
            Tooltip(b, tip)

        help_b = ttk.Button(r1, text="? Shortcuts (F1)", style="Tiny.TButton", command=self.show_shortcuts_popup)
        help_b.pack(side="right", padx=(6, 0))
        Tooltip(help_b, "Show keyboard shortcuts (F1 or ?)")
        self.count_lbl = ttk.Label(r1, style="Muted.TLabel")
        self.count_lbl.pack(side="right", padx=(6, 4))

        r2 = ttk.Frame(body)
        r2.pack(fill="x", pady=(0, 4))
        for text, cmd, tip in (
            ("⟲ Left [L]", lambda: self.rotate_selected(-90), "Rotate selected pages 90° left (L or [)"),
            ("⟳ Right [R]", lambda: self.rotate_selected(90), "Rotate selected pages 90° right (R or ])"),
            ("↻ 180° [F]", lambda: self.rotate_selected(180), "Rotate selected pages 180° (F)"),
            ("All ⟳", lambda: self.rotate_all(90), "Rotate all pages 90° right (Ctrl+R)"),
        ):
            b = ttk.Button(r2, text=text, style="Tiny.TButton", command=cmd)
            b.pack(side="left", padx=(0, 3))
            Tooltip(b, tip)
        ttk.Separator(r2, orient="vertical").pack(side="left", fill="y", padx=5, pady=1)
        for text, cmd, tip in (
            ("◀ [←]", lambda: self.move_selected(-1), "Move selected earlier (Left arrow)"),
            ("▶ [→]", lambda: self.move_selected(1), "Move selected later (Right arrow)"),
            ("⏮ Start [Home]", lambda: self.move_selected_to("start"), "Move selected pages to the start (Home)"),
            ("⏭ End [End]", lambda: self.move_selected_to("end"), "Move selected pages to the end (End)"),
        ):
            b = ttk.Button(r2, text=text, style="Tiny.TButton", command=cmd)
            b.pack(side="left", padx=(0, 3))
            Tooltip(b, tip)
        ttk.Separator(r2, orient="vertical").pack(side="left", fill="y", padx=5, pady=1)
        for text, cmd, tip in (
            ("Duplicate [Ctrl+D]", self.duplicate_selected, "Duplicate selected page(s) (Ctrl+D)"),
            ("🔗 Merge sel. [M]", self.merge_selected_in_place, "Merge selected pages into one combined PDF in-place (M or Ctrl+M)"),
            ("Keep sel. [K]", self.keep_selected, "Keep only the selected pages (K)"),
            ("🗑 Delete [Del]", self.delete_selected, "Delete selected pages (Del / Backspace)"),
        ):
            b = ttk.Button(r2, text=text, style="Tiny.TButton", command=cmd)
            b.pack(side="left", padx=(0, 3))
            Tooltip(b, tip)
        ttk.Separator(r2, orient="vertical").pack(side="left", fill="y", padx=5, pady=1)
        for text, cmd, tip in (
            ("Sort [S]", self.sort_by_name, "Sort pages by filename (S)"),
            ("Reverse [V]", self.reverse, "Reverse page order (V)"),
        ):
            b = ttk.Button(r2, text=text, style="Tiny.TButton", command=cmd)
            b.pack(side="left", padx=(0, 3))
            Tooltip(b, tip)

    def _build_workspace(self, body: ttk.Frame) -> None:
        paned = ttk.PanedWindow(body, orient="horizontal")
        paned.pack(fill="both", expand=True, pady=(2, 4))

        left = ttk.Frame(paned)
        paned.add(left, weight=3)
        self.grid = ThumbGrid(left, self.app, bind_keys=False)
        self.grid.pack(fill="both", expand=True)
        self.grid.on_change = self._grid_changed
        self.grid.on_select = self._selected
        self.grid.on_open = self._open_item
        self.grid.on_context = self._context_menu

        right = ttk.Frame(paned)
        paned.add(right, weight=2)
        nb = ttk.Notebook(right)
        nb.pack(fill="x")
        self._build_pdf_desk_tab(nb)
        self._build_shortcuts_tab(nb)
        self.viewer = PageViewer(right, self.app)
        self.viewer.pack(fill="both", expand=True, pady=(4, 0))
        self.viewer.on_rotate = self._viewer_rotated

    def _build_pdf_desk_tab(self, nb: ttk.Notebook) -> None:
        f = ttk.Frame(nb, padding=(6, 4))
        nb.add(f, text="PDF Desk")
        s = self.app.settings
        self.page_size_var = tk.StringVar(value=str(s.get("pdf_desk.page_size", "a4") or "a4"))
        self.comp_var = tk.StringVar(value=str(s.get("pdf_desk.compression", 0) or 0))
        self.max_mb_var = tk.StringVar(value=str(s.get("pdf_desk.max_mb", 0.0) or 0.0))
        self.page_numbers_var = tk.StringVar(value=str(s.get("pdf_desk.page_numbers", "") or ""))
        self.watermark_var = tk.StringVar(value=str(s.get("pdf_desk.watermark", "") or ""))
        self.bookmarks_var = tk.BooleanVar(value=bool(s.get("pdf_desk.bookmarks", True)))
        self.searchable_var = tk.BooleanVar(value=bool(s.get("pdf_desk.searchable", False)))
        self.split_var = tk.StringVar(value="1-3, 4-6")
        self.every_var = tk.StringVar(value="1")

        ttk.Label(f, text="Page size").grid(row=0, column=0, sticky="w", pady=1)
        ttk.Combobox(f, textvariable=self.page_size_var, values=["a4", "letter", "fit"], state="readonly", width=8).grid(
            row=0, column=1, sticky="w", padx=(4, 10), pady=1
        )
        ttk.Label(f, text="Compression").grid(row=0, column=2, sticky="w", pady=1)
        ttk.Spinbox(f, textvariable=self.comp_var, from_=0, to=len(COMPRESSION_LEVELS) - 1, width=4).grid(
            row=0, column=3, sticky="w", padx=4, pady=1
        )
        ttk.Label(f, text="Max MB").grid(row=1, column=0, sticky="w", pady=1)
        ttk.Spinbox(f, textvariable=self.max_mb_var, from_=0, to=500, increment=0.5, width=7).grid(
            row=1, column=1, sticky="w", padx=(4, 10), pady=1
        )
        ttk.Label(f, text="Page numbers").grid(row=1, column=2, sticky="w", pady=1)
        ttk.Entry(f, textvariable=self.page_numbers_var, width=14).grid(row=1, column=3, sticky="ew", padx=4, pady=1)
        ttk.Label(f, text="Watermark").grid(row=2, column=0, sticky="w", pady=1)
        ttk.Entry(f, textvariable=self.watermark_var, width=16).grid(row=2, column=1, columnspan=3, sticky="ew", padx=4, pady=1)
        f.columnconfigure(3, weight=1)

        chk = ttk.Frame(f)
        chk.grid(row=3, column=0, columnspan=4, sticky="w", pady=(2, 2))
        ttk.Checkbutton(chk, text="Bookmarks", variable=self.bookmarks_var).pack(side="left")
        ttk.Checkbutton(chk, text="Make searchable (OCR)", variable=self.searchable_var).pack(side="left", padx=(10, 0))

        btns = ttk.Frame(f)
        btns.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(2, 2))
        ttk.Button(btns, text="Merge & save… (Ctrl+S)", command=self.merge_save).pack(side="left")
        ttk.Button(btns, text="Extract selected… (Ctrl+E)", command=self.extract_selected).pack(side="left", padx=4)
        ttk.Button(btns, text="Reveal", style="Tiny.TButton",
                   command=lambda: self.last_output and reveal(self.last_output)).pack(side="right")

        spl = ttk.Frame(f)
        spl.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(2, 0))
        ttk.Label(spl, text="Ranges:").pack(side="left")
        ttk.Entry(spl, textvariable=self.split_var, width=12).pack(side="left", padx=3)
        ttk.Button(spl, text="Split…", style="Tiny.TButton", command=self.split_ranges).pack(side="left")
        ttk.Label(spl, text="or every").pack(side="left", padx=(8, 3))
        ttk.Spinbox(spl, textvariable=self.every_var, from_=1, to=1000, width=4).pack(side="left")
        ttk.Button(spl, text="Split…", style="Tiny.TButton", command=self.split_every).pack(side="left", padx=(3, 0))

    def _build_shortcuts_tab(self, nb: ttk.Notebook) -> None:
        f = ttk.Frame(nb, padding=4)
        nb.add(f, text="Shortcuts")
        tree = ttk.Treeview(f, columns=("key", "action"), show="headings", height=6)
        ys = ttk.Scrollbar(f, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        tree.heading("key", text="Shortcut")
        tree.heading("action", text="Action")
        tree.column("key", width=130, minwidth=90, stretch=False)
        tree.column("action", width=220, minwidth=120, stretch=True)
        for key, action in SHORTCUTS:
            tree.insert("", "end", values=(key, action))

    def _build_bottom_bar(self, body: ttk.Frame) -> None:
        bot = ttk.Frame(body)
        bot.pack(side="bottom", fill="x", pady=(4, 0))

        left = ttk.Frame(bot)
        left.pack(side="left", fill="x", expand=True)
        ttk.Label(left, text="Send to Doc Packer as:").pack(side="left")
        self.mode_box = ttk.Combobox(
            left,
            textvariable=self.mode_var,
            values=[label for _k, label in ORGANIZER_MODES],
            state="readonly",
            width=30,
        )
        self.mode_box.pack(side="left", padx=(6, 10))
        self.mode_box.bind("<<ComboboxSelected>>", self._mode_picked)
        if self.on_toggle_pre_organize is not None:
            ttk.Checkbutton(
                left,
                text="Open automatically before processing",
                variable=self.pre_org_var,
                command=lambda: self.on_toggle_pre_organize(bool(self.pre_org_var.get())),
            ).pack(side="left", padx=(0, 8))
        if self.passthrough_files:
            ttk.Label(
                left,
                text=f"+ {len(self.passthrough_files)} non-visual file(s) pass through unchanged",
                style="Muted.TLabel",
            ).pack(side="left")

        right = ttk.Frame(bot)
        right.pack(side="right")
        self.continue_btn = ttk.Button(
            right,
            text=self.continue_label,
            style="Accent.TButton",
            command=self.confirm_continue,
        )
        self.continue_btn.pack(side="right")
        if self.show_skip and self.on_skip is not None:
            ttk.Button(right, text="Skip & load originals", command=self.skip).pack(side="right", padx=(0, 6))
        ttk.Button(right, text="Cancel (Esc)", command=self.cancel).pack(side="right", padx=(0, 6))

        hint = (
            "Shortcuts: R/L Rotate • F 180° • ←/→ Move • Home/End Start/End • Del Delete • "
            "Ctrl+D Duplicate • M Merge sel. • Ctrl+Z/Y Undo/Redo • Ctrl+A All • Ctrl+Enter Continue • ? Help"
        )
        ttk.Label(body, text=hint, style="Muted.TLabel", wraplength=1120, justify="left").pack(
            side="bottom", fill="x", pady=(2, 0)
        )

    # ------------------------------------------------------------------ shortcuts
    def _in_text_input(self) -> bool:
        try:
            focus_fn = getattr(self.top, "focus_get", None)
            w = focus_fn() if callable(focus_fn) else None
        except (tk.TclError, AttributeError):
            return False
        return isinstance(w, _TEXT_INPUT_CLASSES)

    def _bind_key(
        self,
        seq: str,
        fn: Callable[[], None],
        *,
        allow_in_entry: bool = False,
        require_no_ctrl: bool = False,
        shift_state: bool | None = None,
    ) -> None:
        def handler(e=None):
            if not allow_in_entry and self._in_text_input():
                return None
            state = getattr(e, "state", 0) or 0
            if require_no_ctrl and (state & 4 or state & 8):
                return None
            if shift_state is not None and bool(state & 1) != shift_state:
                return None
            fn()
            return "break"

        self.top.bind(seq, handler)

    def _bind_shortcuts(self) -> None:
        for seq in ("<r>", "<R>", "<bracketright>"):
            self._bind_key(seq, lambda: self.rotate_selected(90), require_no_ctrl=True)
        for seq in ("<l>", "<L>", "<bracketleft>"):
            self._bind_key(seq, lambda: self.rotate_selected(-90), require_no_ctrl=True)
        for seq in ("<f>", "<F>"):
            self._bind_key(seq, lambda: self.rotate_selected(180), require_no_ctrl=True)
        for seq in ("<k>", "<K>"):
            self._bind_key(seq, self.keep_selected, require_no_ctrl=True)
        for seq in ("<m>", "<M>"):
            self._bind_key(seq, self.merge_selected_in_place, require_no_ctrl=True)
        for seq in ("<o>", "<O>"):
            self._bind_key(seq, self.open_selected_file, require_no_ctrl=True)
        for seq in ("<s>", "<S>"):
            self._bind_key(seq, self.sort_by_name, require_no_ctrl=True)
        for seq in ("<v>", "<V>"):
            self._bind_key(seq, self.reverse, require_no_ctrl=True)

        self._bind_key("<Left>", lambda: self.move_selected(-1), require_no_ctrl=True)
        self._bind_key("<Right>", lambda: self.move_selected(1), require_no_ctrl=True)
        self._bind_key("<Home>", lambda: self.move_selected_to("start"), require_no_ctrl=True)
        self._bind_key("<End>", lambda: self.move_selected_to("end"), require_no_ctrl=True)
        self._bind_key("<Delete>", self.delete_selected, require_no_ctrl=True, shift_state=False)
        self._bind_key("<BackSpace>", self.delete_selected, require_no_ctrl=True, shift_state=False)
        self._bind_key("<Shift-Delete>", self.remove_files_of_selection, require_no_ctrl=True)

        self._bind_key("<Control-a>", lambda: self.grid.select_all(), shift_state=False)
        self._bind_key("<Control-A>", lambda: self.grid.select_all(), shift_state=False)
        for seq in ("<Control-Shift-a>", "<Control-Shift-A>"):
            self._bind_key(seq, lambda: self.grid.clear_selection())
        for seq in ("<Control-d>", "<Control-D>"):
            self._bind_key(seq, self.duplicate_selected)
        for seq in ("<Control-m>", "<Control-M>"):
            self._bind_key(seq, self.merge_selected_in_place)
        for seq in ("<Control-r>", "<Control-R>"):
            self._bind_key(seq, lambda: self.rotate_all(90))
        self._bind_key("<Control-z>", self.undo, shift_state=False)
        self._bind_key("<Control-Z>", self.undo, shift_state=False)
        for seq in ("<Control-y>", "<Control-Y>", "<Control-Shift-z>", "<Control-Shift-Z>"):
            self._bind_key(seq, self.redo)
        self._bind_key("<Control-o>", self.pick_files, shift_state=False, allow_in_entry=True)
        self._bind_key("<Control-O>", self.pick_files, shift_state=False, allow_in_entry=True)
        for seq in ("<Control-Shift-o>", "<Control-Shift-O>"):
            self._bind_key(seq, self.pick_folder, allow_in_entry=True)
        for seq in ("<Control-s>", "<Control-S>"):
            self._bind_key(seq, self.merge_save, allow_in_entry=True)
        for seq in ("<Control-e>", "<Control-E>"):
            self._bind_key(seq, self.extract_selected, allow_in_entry=True)

        self._bind_key("<F1>", self.show_shortcuts_popup, allow_in_entry=True)
        self._bind_key("<question>", self.show_shortcuts_popup, require_no_ctrl=True)
        self._bind_key("<Control-Return>", self.confirm_continue, allow_in_entry=True)
        self._bind_key("<Escape>", self.cancel, allow_in_entry=True)

    def show_shortcuts_popup(self) -> None:
        if self._shortcuts_win is not None and self._shortcuts_win.winfo_exists():
            self._shortcuts_win.lift()
            return
        top, body = modal(self.top, "Page Organizer Keyboard Shortcuts", 540, 480)
        self._shortcuts_win = top
        ttk.Label(
            body,
            text="Use these shortcuts while arranging, rotating, deleting, or combining pages:",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        tree = ttk.Treeview(body, columns=("key", "action"), show="headings", height=18)
        ys = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        tree.heading("key", text="Shortcut")
        tree.heading("action", text="Action")
        tree.column("key", width=165, minwidth=120, stretch=False)
        tree.column("action", width=330, minwidth=180, stretch=True)
        for key, action in SHORTCUTS:
            tree.insert("", "end", values=(key, action))
        ttk.Button(body, text="Close (Esc)", command=top.destroy).pack(anchor="e", pady=(8, 0))
        top.bind("<Escape>", lambda _e: top.destroy())

    # ------------------------------------------------------------------ state & history
    def _snapshot(self) -> list[tuple]:
        return [
            (it.path, it.page, it.rotation % 360, dict(it.fix) if it.fix else None, it.label, it.badge)
            for it in self.grid.items
        ]

    @staticmethod
    def _items_from_snapshot(snap: list[tuple]) -> list[ThumbItem]:
        return [
            ThumbItem(path, page, rot, dict(fix) if fix else None, label, badge=badge)
            for path, page, rot, fix, label, badge in snap
        ]

    def _record_change(self) -> None:
        if self._restoring_history:
            return
        cur = self._snapshot()
        if cur != self._last_snapshot:
            self._undo.append(self._last_snapshot)
            if len(self._undo) > 50:
                self._undo.pop(0)
            self._redo.clear()
            self._last_snapshot = cur

    def _grid_changed(self) -> None:
        self._record_change()
        self._update_counts()

    def _update_counts(self) -> None:
        if not self.top.winfo_exists():
            return
        n = len(self.grid.items)
        files = len({it.path for it in self.grid.items})
        suffix = " (loading…)" if self.loading else ""
        self.count_lbl.configure(text=f"{n} page(s) from {files} file(s){suffix}")

    def undo(self) -> None:
        if not self._undo:
            return
        sel_idx = next((i for i, it in enumerate(self.grid.items) if it.selected), 0)
        prev = self._undo.pop()
        self._redo.append(self._last_snapshot)
        self._restoring_history = True
        try:
            self.grid.set_items(self._items_from_snapshot(prev))
            self._last_snapshot = prev
            self._update_counts()
            if self.grid.items:
                self.grid.select_index(min(sel_idx, len(self.grid.items) - 1))
            else:
                self.viewer.clear()
        finally:
            self._restoring_history = False

    def redo(self) -> None:
        if not self._redo:
            return
        sel_idx = next((i for i, it in enumerate(self.grid.items) if it.selected), 0)
        nxt = self._redo.pop()
        self._undo.append(self._last_snapshot)
        self._restoring_history = True
        try:
            self.grid.set_items(self._items_from_snapshot(nxt))
            self._last_snapshot = nxt
            self._update_counts()
            if self.grid.items:
                self.grid.select_index(min(sel_idx, len(self.grid.items) - 1))
            else:
                self.viewer.clear()
        finally:
            self._restoring_history = False

    def reset(self) -> None:
        if not self._initial_snapshot:
            return
        self._restoring_history = True
        try:
            cur = self._snapshot()
            if cur != self._initial_snapshot:
                self._undo.append(cur)
                self._redo.clear()
            self.grid.set_items(self._items_from_snapshot(self._initial_snapshot))
            self._last_snapshot = list(self._initial_snapshot)
            self._update_counts()
            if self.grid.items:
                self.grid.select_index(0)
        finally:
            self._restoring_history = False

    # ------------------------------------------------------------------ adding & loading files
    def _load_specs(self, specs: list[PageSpec]) -> None:
        items = [
            ThumbItem(
                s.path,
                s.page,
                s.rotation % 360,
                dict(s.fix) if s.fix else None,
                label=s.label or (f"{Path(s.path).stem[:18]} p.{s.page + 1}"),
            )
            for s in specs
        ]
        self.grid.set_items(items)
        self._last_snapshot = self._snapshot()
        self._initial_snapshot = list(self._last_snapshot)
        self._update_counts()
        if items:
            self.grid.select_index(0)

    def pick_files(self) -> None:
        pats = " ".join(f"*{e}" for e in ORGANIZER_PICK_EXTS)
        chosen = list(
            filedialog.askopenfilenames(
                title="Add files to Page Organizer",
                initialdir=self.initial_dir or None,
                filetypes=[("PDF, images, Office", pats), ("All files", "*.*")],
                parent=self.top,
            )
        )
        if chosen:
            self.add_paths(chosen)

    def pick_folder(self) -> None:
        folder = filedialog.askdirectory(
            title="Add all files from a folder",
            initialdir=self.initial_dir or None,
            parent=self.top,
        )
        if folder:
            self.add_paths([folder])

    def add_paths(self, paths: list[str], *, reset_history: bool = False) -> None:
        ok = set(ORGANIZER_PICK_EXTS)
        files: list[str] = []
        sort_nat = bool(self.app.settings.get("pdf_desk.sort_natural", True))
        for p in map(Path, paths):
            if p.is_dir():
                found = [str(f) for f in p.iterdir() if f.is_file() and not f.name.startswith(("~$", ".")) and f.suffix.lower() in ok]
                files.extend(sorted(found, key=_natural_key) if sort_nat else sorted(found))
            elif p.is_file():
                if p.suffix.lower() in ok:
                    files.append(str(p))
                elif str(p) not in self.passthrough_files:
                    self.passthrough_files.append(str(p))
        files = list(dict.fromkeys(files))
        if not files:
            self._update_counts()
            return
        self.loading = True
        try:
            self.continue_btn.configure(state="disabled")
        except tk.TclError:
            pass
        self._update_counts()

        def work(job):
            out = []
            for n, f in enumerate(files):
                job.progress(n, len(files), Path(f).name)
                try:
                    out.append((f, max(1, self.app.renderer.page_count(f))))
                except Exception as exc:
                    out.append((f, exc))
            return out

        def done(results) -> None:
            self._added(results, reset_history=reset_history)

        def fail(msg: str) -> None:
            self.loading = False
            if self.top.winfo_exists():
                try:
                    self.continue_btn.configure(state="normal")
                except tk.TclError:
                    pass
                self._update_counts()
                error(self.top, msg)

        self.app.jobs.submit(
            work,
            f"Loading {len(files)} file(s) into Page Organizer",
            tool="docpacker",
            on_done=done,
            on_error=fail,
            serial_key="docpacker.organizer.add",
        )

    def _added(self, results, *, reset_history: bool = False) -> None:
        self.loading = False
        if not self.top.winfo_exists():
            return
        try:
            self.continue_btn.configure(state="normal")
        except tk.TclError:
            pass
        had_items = bool(self.grid.items)
        items = list(self.grid.items)
        for f, count in results or []:
            if isinstance(count, Exception):
                self.app.log(f"{Path(f).name}: {count}", "warn", tool="docpacker")
                continue
            self.sources[f] = count
            stem = Path(f).stem
            items.extend(
                ThumbItem(f, p, label=f"{stem[:18]} p.{p + 1}" if count > 1 else stem[:24])
                for p in range(count)
            )
        self._restoring_history = True
        try:
            self.grid.set_items(items)
            cur = self._snapshot()
            if reset_history or self._pending_initial_reset or not had_items:
                self._pending_initial_reset = False
                self._undo.clear()
                self._redo.clear()
                self._initial_snapshot = list(cur)
            elif cur != self._last_snapshot:
                self._undo.append(self._last_snapshot)
                self._redo.clear()
            self._last_snapshot = cur
            self._update_counts()
            if items and not self.grid.selected():
                self.grid.select_index(0)
        finally:
            self._restoring_history = False

    # ------------------------------------------------------------------ grid & viewer sync
    def _selected(self, items: list[ThumbItem]) -> None:
        if not items or not self.top.winfo_exists():
            return
        first = items[0]
        if self.viewer.path is None or str(self.viewer.path) != first.path:
            rots = {i.page: i.rotation for i in self.grid.items if i.path == first.path and i.rotation}
            self.viewer.show(first.path, rots, first.fix)
        self.viewer.after(200, lambda p=first.page: self.viewer.winfo_exists() and self.viewer.goto(p))

    def _open_item(self, item: ThumbItem) -> None:
        open_path(item.path)

    def open_selected_file(self) -> None:
        sel = self.grid.selected()
        if sel:
            open_path(sel[0].path)

    def _viewer_rotated(self, page: int, total: int) -> None:
        if self.viewer.path is None:
            return
        changed = False
        cur_path = str(self.viewer.path)
        for it in self.grid.items:
            if it.path == cur_path and it.page == page:
                if it.rotation != total:
                    it.rotation = total
                    changed = True
        if changed:
            self._record_change()
            self.grid.redraw()

    def _context_menu(self, ev, idx: int) -> None:
        if idx < 0 and not self.grid.selected():
            return
        m = tk.Menu(self.grid.canvas, tearoff=False)
        m.add_command(label="Rotate right +90° (R)", command=lambda: self.rotate_selected(90))
        m.add_command(label="Rotate left −90° (L)", command=lambda: self.rotate_selected(-90))
        m.add_command(label="Rotate 180° (F)", command=lambda: self.rotate_selected(180))
        m.add_separator()
        m.add_command(label="Move earlier (←)", command=lambda: self.move_selected(-1))
        m.add_command(label="Move later (→)", command=lambda: self.move_selected(1))
        m.add_command(label="Move to start (Home)", command=lambda: self.move_selected_to("start"))
        m.add_command(label="Move to end (End)", command=lambda: self.move_selected_to("end"))
        m.add_separator()
        m.add_command(label="Duplicate page(s) (Ctrl+D)", command=self.duplicate_selected)
        m.add_command(label="Merge selected into one PDF (M)", command=self.merge_selected_in_place)
        m.add_command(label="Keep only selected (K)", command=self.keep_selected)
        m.add_command(label="Extract selected to PDF… (Ctrl+E)", command=self.extract_selected)
        m.add_separator()
        m.add_command(label="Delete selected page(s) (Del)", command=self.delete_selected)
        m.add_command(label="Remove all pages of file(s) (Shift+Del)", command=self.remove_files_of_selection)
        m.add_command(label="Open original file (O)", command=self.open_selected_file)
        m.tk_popup(ev.x_root, ev.y_root)

    # ------------------------------------------------------------------ page actions
    def _ensure_selection(self) -> list[ThumbItem]:
        sel = self.grid.selected()
        if not sel and self.grid.items:
            self.grid.select_index(0)
            sel = self.grid.selected()
        return sel

    def _sync_viewer_after_edit(self) -> None:
        sel = self.grid.selected()
        if not sel:
            return
        first = sel[0]
        if self.viewer.path is not None and str(self.viewer.path) == first.path:
            rots = {i.page: i.rotation for i in self.grid.items if i.path == first.path and i.rotation}
            self.viewer.rotations = rots
            self.viewer._relayout()

    def rotate_selected(self, deg: int) -> None:
        if not self._ensure_selection():
            return
        self.grid.rotate_selected(deg)
        self._sync_viewer_after_edit()

    def rotate_all(self, deg: int) -> None:
        if not self.grid.items:
            return
        for it in self.grid.items:
            it.rotation = (it.rotation + deg) % 360
        self.grid._changed()
        self._sync_viewer_after_edit()

    def move_selected(self, step: int) -> None:
        if not self._ensure_selection():
            return
        self.grid.move_selected(step)

    def move_selected_to(self, edge: str) -> None:
        if not self._ensure_selection():
            return
        self.grid.move_selected_to(edge)

    def delete_selected(self) -> None:
        if not self.grid.selected():
            return
        sel_idx = next((i for i, it in enumerate(self.grid.items) if it.selected), 0)
        self.grid.delete_selected()
        if self.grid.items:
            self.grid.select_index(min(sel_idx, len(self.grid.items) - 1))
        else:
            self.viewer.clear()

    def remove_files_of_selection(self) -> None:
        paths = {i.path for i in self.grid.selected()}
        if not paths:
            return
        self.grid.set_items([i for i in self.grid.items if i.path not in paths])
        self._grid_changed()
        if self.grid.items:
            self.grid.select_index(0)
        else:
            self.viewer.clear()

    def keep_selected(self) -> None:
        sel = self.grid.selected()
        if not sel:
            return
        self.grid.set_items(sel)
        for it in sel:
            it.selected = False
        self._grid_changed()
        if self.grid.items:
            self.grid.select_index(0)

    def duplicate_selected(self) -> None:
        if not self._ensure_selection():
            return
        self.grid.duplicate_selected()

    def sort_by_name(self) -> None:
        if not self.grid.items:
            return
        self.grid.items.sort(key=lambda i: (_natural_key(i.path), i.page))
        self.grid._changed()

    def reverse(self) -> None:
        if not self.grid.items:
            return
        self.grid.items.reverse()
        self.grid._changed()

    def merge_selected_in_place(self) -> None:
        sel = self.grid.selected()
        if len(sel) < 2:
            info_box(self.top, "Select two or more pages first to merge them into one PDF.")
            return
        specs = [PageSpec(it.path, it.page, it.rotation, it.fix, it.label) for it in sel]
        sel_uids = {it.uid for it in sel}
        sources_snap = dict(self.sources)
        mdir = Path(temp_dir()) / "docpacker_merge" / uuid.uuid4().hex[:8]
        mdir.mkdir(parents=True, exist_ok=True)
        self._merged_temp_dirs.append(str(mdir))
        stem = sanitize_filename(Path(sel[0].path).stem) or "merged"
        dest = mdir / f"{stem}_merged.pdf"
        opts = AssembleOptions(
            page_size=self.page_size_var.get(),
            bookmarks=False,
            quality=int(self.app.settings.get("pdf_desk.image_quality", 90) or 90),
            libreoffice_cmd=self.app.settings.get("ocr.libreoffice_cmd"),
            dedupe_pieces=False,
        )

        def work(_job):
            res = assemble(pieces_from_pages(specs, sources_snap), dest, opts)
            return res.pages

        def done(n_pages: int) -> None:
            if not self.top.winfo_exists():
                return
            merged_path = str(dest)
            self.sources[merged_path] = n_pages
            new_thumbs = [
                ThumbItem(
                    merged_path,
                    p,
                    0,
                    None,
                    label=f"{dest.stem[:18]} p.{p + 1}" if n_pages > 1 else dest.stem[:24],
                    selected=True,
                )
                for p in range(n_pages)
            ]
            rebuilt: list[ThumbItem] = []
            inserted = False
            for it in self.grid.items:
                if it.uid in sel_uids:
                    if not inserted:
                        rebuilt.extend(new_thumbs)
                        inserted = True
                else:
                    rebuilt.append(it)
            if not inserted:
                rebuilt.extend(new_thumbs)
            self.grid.set_items(rebuilt)
            self._grid_changed()
            if new_thumbs:
                idx = rebuilt.index(new_thumbs[0])
                self.grid.select_index(idx)
            self.app.notify(f"Merged {len(specs)} pages into {dest.name}", "ok")

        self.app.jobs.submit(
            work,
            "Merging selected pages",
            tool="docpacker",
            on_done=done,
            on_error=lambda m: error(self.top, f"Could not merge selected pages:\n{m}"),
            serial_key="docpacker.organizer.merge",
        )

    # ------------------------------------------------------------------ PDF Desk save/extract/split
    def _assemble_options(self) -> AssembleOptions:
        return AssembleOptions(
            page_size=self.page_size_var.get(),
            bookmarks=bool(self.bookmarks_var.get()),
            page_numbers=self.page_numbers_var.get(),
            watermark=self.watermark_var.get(),
            quality=int(self.app.settings.get("pdf_desk.image_quality", 90) or 90),
            libreoffice_cmd=self.app.settings.get("ocr.libreoffice_cmd"),
            metadata={"creator": "Utils Hub"},
            dedupe_pieces=False,
        )

    def _ask_save(self, initial: str) -> str:
        return filedialog.asksaveasfilename(
            title="Save PDF as",
            defaultextension=".pdf",
            initialfile=initial,
            filetypes=[("PDF", "*.pdf")],
            parent=self.top,
        )

    def _finish_pdf_desk_save(self, path: str, size: int = 0, pages: int = 0, extra: str = "") -> None:
        self.last_output = path
        size = size or (os.path.getsize(path) if os.path.exists(path) else 0)
        msg = f"Saved {Path(path).name} ({pages or '?'} pages, {size / 1024 / 1024:.2f} MB){extra}"
        self.app.log(msg, "ok", tool="pdf_desk")
        self.app.notify(msg, "ok")
        if self.app.settings.get("pdf_desk.open_after", True):
            open_path(path)

    def merge_save(self) -> None:
        if not self.grid.items:
            info_box(self.top, "Add some files first.")
            return
        first = Path(self.grid.items[0].path).stem
        out = self._ask_save(sanitize_filename(f"{first} - merged") + ".pdf")
        if not out:
            return
        specs = self.page_specs()
        pieces = pieces_from_pages(specs, self.sources)
        opts = self._assemble_options()
        try:
            level = max(0, min(int(float(self.comp_var.get() or 0)), len(COMPRESSION_LEVELS) - 1))
        except ValueError:
            level = 0
        try:
            target = max(0, int(float(self.max_mb_var.get() or 0.0) * 1024 * 1024))
        except ValueError:
            target = 0
        searchable = bool(self.searchable_var.get())
        cfg = ocr.OcrConfig.from_settings(self.app.settings)

        def work(job):
            res = assemble(pieces, out, opts, progress=lambda n, t, name: job.progress(n, t, name))
            if level or target:
                job.progress(0, 0, "Compressing…")
                res.size = compress_at_least(res.path, level, target)
            if searchable:
                job.progress(0, 0, "Running OCR…")
                tmp = res.path + ".ocr.pdf"
                make_searchable(res.path, tmp, cfg)
                os.replace(tmp, res.path)
                res.size = os.path.getsize(res.path)
            return res

        self.app.jobs.submit(
            work,
            "Merging PDF",
            tool="pdf_desk",
            on_done=lambda res: self._finish_pdf_desk_save(
                res.path, res.size, res.pages, f" - skipped: {'; '.join(res.skipped)}" if res.skipped else ""
            ),
            on_error=lambda m: error(self.top, f"Could not merge:\n{m}"),
            serial_key="pdf_desk.build",
        )

    def extract_selected(self) -> None:
        sel = self.grid.selected()
        if not sel:
            info_box(self.top, "Select the pages to extract first.")
            return
        out = self._ask_save(sanitize_filename(f"{Path(sel[0].path).stem} - extract") + ".pdf")
        if not out:
            return
        specs = [PageSpec(it.path, it.page, it.rotation, it.fix, it.label) for it in sel]
        pieces = pieces_from_pages(specs, self.sources)
        opts = self._assemble_options()
        opts.bookmarks, opts.page_numbers, opts.watermark = False, "", ""

        self.app.jobs.submit(
            lambda _job: assemble(pieces, out, opts),
            "Extracting pages",
            tool="pdf_desk",
            on_done=lambda r: self._finish_pdf_desk_save(r.path, r.size, r.pages),
            on_error=lambda m: error(self.top, m),
            serial_key="pdf_desk.build",
        )

    def _split(self, groups_fn) -> None:
        if not self.grid.items:
            info_box(self.top, "Add some files first.")
            return
        folder = filedialog.askdirectory(title="Save the parts to", parent=self.top)
        if not folder:
            return
        Path(folder).mkdir(parents=True, exist_ok=True)
        stem = sanitize_filename(Path(self.grid.items[0].path).stem)
        pieces = pieces_from_pages(self.page_specs(), self.sources)
        opts = AssembleOptions(
            page_size=self.page_size_var.get(),
            bookmarks=False,
            libreoffice_cmd=self.app.settings.get("ocr.libreoffice_cmd"),
            dedupe_pieces=False,
        )

        def work(job):
            if fitz is None:
                raise RuntimeError("PyMuPDF is required to split PDFs.")
            fd, tmp = tempfile.mkstemp(suffix=".pdf", prefix="pdfdesk_", dir=temp_dir())
            os.close(fd)
            assemble(pieces, tmp, opts, progress=lambda n, t, name: job.progress(n, t, name))
            with FITZ_LOCK:
                with fitz.open(tmp) as d:
                    total = len(d)
            groups = groups_fn(total)
            return split_pdf(tmp, groups, folder, stem), tmp

        def done(res) -> None:
            files, tmp = res
            try:
                os.remove(tmp)
            except OSError:
                pass
            self.app.log(f"Split into {len(files)} file(s) in {folder}", "ok", tool="pdf_desk")
            self.app.notify(f"Split into {len(files)} file(s)", "ok")
            if self.app.settings.get("pdf_desk.open_after", True):
                open_path(folder)

        self.app.jobs.submit(
            work,
            "Splitting PDF",
            tool="pdf_desk",
            on_done=done,
            on_error=lambda m: error(self.top, f"Could not split:\n{m}"),
            serial_key="pdf_desk.build",
        )

    def split_ranges(self) -> None:
        text = self.split_var.get()
        parts = [p.strip() for p in text.replace(";", ",").split(",") if p.strip()]
        if not parts:
            return
        try:
            for p in parts:
                parse_page_ranges(p, 10 ** 6)
        except ValueError as exc:
            error(self.top, str(exc))
            return
        self._split(lambda total: [g for g in (parse_page_ranges(p, total) for p in parts) if g])

    def split_every(self) -> None:
        try:
            n = max(1, int(self.every_var.get()))
        except ValueError:
            return
        self._split(lambda total: [list(range(i, min(i + n, total))) for i in range(0, total, n)])

    # ------------------------------------------------------------------ handoff & lifecycle
    def _mode_picked(self, _e=None) -> None:
        if self.on_mode_change is not None:
            self.on_mode_change(self.selected_mode())

    def selected_mode(self) -> str:
        return self._mode_by_label.get(self.mode_var.get(), "separate")

    def page_specs(self) -> list[PageSpec]:
        return [
            PageSpec(it.path, it.page, it.rotation % 360, dict(it.fix) if it.fix else None, it.label)
            for it in self.grid.items
        ]

    def confirm_continue(self) -> None:
        if self.loading:
            info_box(self.top, "Still loading files — please wait a moment.")
            return
        specs = self.page_specs()
        if not specs and not self.passthrough_files:
            if not confirm(self.top, "No pages remain in the list. Close without adding anything?"):
                return
            self.cancel()
            return
        if self.on_continue is not None:
            self.on_continue(
                specs,
                dict(self.sources),
                self.selected_mode(),
                list(self.passthrough_files),
                list(self._merged_temp_dirs),
            )

    def skip(self) -> None:
        cb = self.on_skip
        self.close(cleanup_merges=True)
        if cb is not None:
            cb()

    def cancel(self) -> None:
        cb = self.on_cancel
        self.close(cleanup_merges=True)
        if cb is not None:
            cb()

    def lift(self) -> None:
        if self.top.winfo_exists():
            self.top.lift()
            self.top.focus_force()

    def close(self, cleanup_merges: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        if self._shortcuts_win is not None and self._shortcuts_win.winfo_exists():
            try:
                self._shortcuts_win.destroy()
            except tk.TclError:
                pass
        if hasattr(self, "viewer"):
            try:
                self.viewer.clear()
            except tk.TclError:
                pass
        if self.top.winfo_exists():
            try:
                self.top.destroy()
            except tk.TclError:
                pass
        if cleanup_merges:
            for d in list(self._merged_temp_dirs):
                shutil.rmtree(d, ignore_errors=True)
            self._merged_temp_dirs.clear()
