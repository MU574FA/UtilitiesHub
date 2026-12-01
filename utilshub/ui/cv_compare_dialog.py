"""Pop-up side-by-side Comparison Window for CV Sorter's 'Open old CV' flow."""
from __future__ import annotations

import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import ttk
from typing import Callable

from ..core.cv_compare import CvSimilarity, StoredCvMatch
from ..core.textutil import human_size
from .viewer import PageViewer


def _file_meta(path: Path) -> str:
    """Format concise file metadata: filename • size • modified timestamp."""
    try:
        st = path.stat()
        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        return f"{path.name}  •  {human_size(st.st_size)}  •  {mtime}"
    except OSError:
        return path.name


class CvCompareDialog(tk.Toplevel):
    """Side-by-side visual comparison between an incoming CV and one or more stored old CVs."""

    def __init__(
        self,
        parent: tk.Misc,
        app,
        new_path: Path,
        matches: list[StoredCvMatch],
        *,
        candidate_label: str = "",
        new_rotations: dict[int, int] | None = None,
        new_fix: dict | None = None,
        on_save_keep_both: Callable[[], None] | None = None,
        on_compute_similarity: Callable[[StoredCvMatch], CvSimilarity] | None = None,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.new_path = Path(new_path)
        self.matches: list[StoredCvMatch] = list(matches)
        self.selected_index: int = 0
        self._on_save_keep_both = on_save_keep_both
        self._on_compute_similarity = on_compute_similarity
        self._sim_token: int = 0
        self._syncing_tree: bool = False
        self._row_by_path: dict[str, str] = {}

        p = self.app.theme.p
        self.configure(background=p["bg"])
        self.transient(parent)
        self.geometry("1280x820")
        self.minsize(900, 560)
        self.title(f"Compare CV — {candidate_label or self.new_path.name}")
        self.bind("<Escape>", lambda _e: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        root_frame = ttk.Frame(self, padding=10)
        root_frame.pack(fill="both", expand=True)

        # --- Top Similarity Header Card
        header = ttk.Frame(root_frame, style="Card.TFrame", padding=(12, 8))
        header.pack(fill="x", pady=(0, 8))

        self.overall_lbl = ttk.Label(header, text="Overall: …", style="H2.TLabel", background=p["surface"])
        self.overall_lbl.pack(side="left")

        sep1 = ttk.Separator(header, orient="vertical")
        sep1.pack(side="left", fill="y", padx=12)

        self.text_lbl = ttk.Label(header, text="Text: …", style="Surface.TLabel")
        self.text_lbl.pack(side="left", padx=(0, 12))

        self.visual_lbl = ttk.Label(header, text="Visual / Layout: …", style="Surface.TLabel")
        self.visual_lbl.pack(side="left", padx=(0, 12))

        self.name_match_lbl = ttk.Label(header, text="Name match: …", style="Surface.TLabel")
        self.name_match_lbl.pack(side="left", padx=(0, 12))

        self.reason_lbl = ttk.Label(header, text="", style="Surface.TLabel", foreground=p["muted"])
        self.reason_lbl.pack(side="right")

        # --- Main body: optional compact match list + side-by-side preview
        max_pages = self.app.settings.get_int("preview.max_pages", 8)
        self.list_panel: ttk.Frame | None = None
        self.match_tree: ttk.Treeview | None = None

        if len(self.matches) > 1:
            outer = ttk.PanedWindow(root_frame, orient="horizontal")
            outer.pack(fill="both", expand=True)

            self.list_panel = ttk.Frame(outer, padding=(0, 0, 8, 0))
            outer.add(self.list_panel, weight=1)

            ttk.Label(
                self.list_panel,
                text=f"Matching old CVs ({len(self.matches)})",
                style="H3.TLabel",
            ).pack(anchor="w", pady=(0, 4))

            tree_wrap = ttk.Frame(self.list_panel)
            tree_wrap.pack(fill="both", expand=True)
            self.match_tree = ttk.Treeview(
                tree_wrap,
                columns=("sim", "name", "file"),
                show="headings",
                selectmode="browse",
            )
            self.match_tree.heading("sim", text="Sim %")
            self.match_tree.heading("name", text="Name")
            self.match_tree.heading("file", text="File")
            self.match_tree.column("sim", width=58, minwidth=50, anchor="e", stretch=False)
            self.match_tree.column("name", width=54, minwidth=48, anchor="e", stretch=False)
            self.match_tree.column("file", width=150, minwidth=100, anchor="w", stretch=True)
            tsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.match_tree.yview)
            self.match_tree.configure(yscrollcommand=tsb.set)
            tsb.pack(side="right", fill="y")
            self.match_tree.pack(side="left", fill="both", expand=True)

            for idx, m in enumerate(self.matches):
                iid = str(idx)
                self._row_by_path[self._norm_key(m.path)] = iid
                self.match_tree.insert("", "end", iid=iid, values=self._row_values(m))

            self.match_tree.bind("<<TreeviewSelect>>", self._on_select_match)
            self.compare_pane = ttk.PanedWindow(outer, orient="horizontal")
            outer.add(self.compare_pane, weight=4)
        else:
            self.compare_pane = ttk.PanedWindow(root_frame, orient="horizontal")
            self.compare_pane.pack(fill="both", expand=True)

        # Left preview column: Incoming CV (New)
        new_col = ttk.Frame(self.compare_pane, padding=(0, 0, 4, 0))
        self.compare_pane.add(new_col, weight=1)
        ttk.Label(new_col, text="Incoming CV (New)", style="H3.TLabel").pack(anchor="w")
        self.new_meta_lbl = ttk.Label(new_col, text=_file_meta(self.new_path), style="Muted.TLabel")
        self.new_meta_lbl.pack(anchor="w", pady=(0, 4))
        self.new_viewer = PageViewer(new_col, self.app, show_toolbar=True, max_pages=max_pages)
        self.new_viewer.pack(fill="both", expand=True)
        self.new_viewer.show(self.new_path, new_rotations, new_fix)

        # Right preview column: Stored CV (Old)
        old_col = ttk.Frame(self.compare_pane, padding=(4, 0, 0, 0))
        self.compare_pane.add(old_col, weight=1)
        ttk.Label(old_col, text="Stored CV (Old)", style="H3.TLabel").pack(anchor="w")
        self.old_meta_lbl = ttk.Label(old_col, text="", style="Muted.TLabel")
        self.old_meta_lbl.pack(anchor="w", pady=(0, 4))
        self.old_viewer = PageViewer(old_col, self.app, show_toolbar=True, max_pages=max_pages)
        self.old_viewer.pack(fill="both", expand=True)

        # --- Bottom Action Bar
        bbar = ttk.Frame(root_frame)
        bbar.pack(fill="x", pady=(8, 0))

        self.path_lbl = ttk.Label(bbar, text="", style="Muted.TLabel")
        self.path_lbl.pack(side="left", fill="x", expand=True)

        ttk.Button(bbar, text="Close", command=self.destroy).pack(side="right")
        self.save_both_btn = ttk.Button(
            bbar,
            text="Save & keep both",
            style="Accent.TButton",
            command=self._save_keep_both,
        )
        if self._on_save_keep_both is not None:
            self.save_both_btn.pack(side="right", padx=(0, 6))

        if self.matches:
            if self.match_tree is not None:
                self._syncing_tree = True
                try:
                    self.match_tree.selection_set("0")
                    self.match_tree.focus("0")
                finally:
                    self._syncing_tree = False
            self.select_index(0)

    @staticmethod
    def _norm_key(path: Path) -> str:
        try:
            return str(path.resolve()).casefold()
        except OSError:
            return str(path).casefold()

    @staticmethod
    def _row_values(m: StoredCvMatch) -> tuple[str, str, str]:
        sim_txt = m.similarity.label if m.similarity is not None else "…"
        name_txt = f"{int(round(m.name_score * 100))}%"
        return (sim_txt, name_txt, m.path.name)

    def _on_select_match(self, _e=None) -> None:
        if self._syncing_tree or self.match_tree is None:
            return
        sel = self.match_tree.selection()
        if not sel:
            return
        try:
            idx = int(sel[0])
        except ValueError:
            return
        if 0 <= idx < len(self.matches):
            self.select_index(idx)

    def select_index(self, idx: int) -> None:
        """Load the stored CV at `idx` into the right preview pane and update similarity header."""
        if not (0 <= idx < len(self.matches)):
            return
        self.selected_index = idx
        match = self.matches[idx]
        self.old_meta_lbl.configure(text=_file_meta(match.path))
        self.path_lbl.configure(text=str(match.path))
        self.old_viewer.show(match.path)
        self._render_header(match)

        if match.similarity is None and self._on_compute_similarity is not None:
            self._sim_token += 1
            token = self._sim_token

            def work() -> None:
                try:
                    sim = self._on_compute_similarity(match)
                except Exception:
                    sim = CvSimilarity(None, None, None, reason="Not comparable")
                self.app.bridge.call(self._apply_computed, token, idx, sim)

            threading.Thread(target=work, daemon=True).start()

    def _apply_computed(self, token: int, idx: int, sim: CvSimilarity) -> None:
        if token != self._sim_token or not self.winfo_exists():
            return
        if not (0 <= idx < len(self.matches)):
            return
        self.matches[idx].similarity = sim
        if self.match_tree is not None:
            iid = str(idx)
            if self.match_tree.exists(iid):
                self.match_tree.item(iid, values=self._row_values(self.matches[idx]))
        if self.selected_index == idx:
            self._render_header(self.matches[idx])

    def update_matches(self, matches: list[StoredCvMatch]) -> None:
        """Merge updated similarity results into the open dialog without disrupting selection."""
        by_key = {self._norm_key(m.path): m for m in matches}
        for idx, cur in enumerate(self.matches):
            updated = by_key.get(self._norm_key(cur.path))
            if updated is not None and updated.similarity is not None:
                cur.similarity = updated.similarity
                cur.name_score = updated.name_score
                if self.match_tree is not None and self.match_tree.exists(str(idx)):
                    self.match_tree.item(str(idx), values=self._row_values(cur))
        if 0 <= self.selected_index < len(self.matches):
            self._render_header(self.matches[self.selected_index])

    def _render_header(self, match: StoredCvMatch) -> None:
        p = self.app.theme.p
        sim = match.similarity
        name_pct = int(round(match.name_score * 100))
        self.name_match_lbl.configure(text=f"Name match: {name_pct}%")

        if sim is None:
            self.overall_lbl.configure(text="Overall: …", foreground=p["muted"])
            self.text_lbl.configure(text="Text: …")
            self.visual_lbl.configure(text="Visual / Layout: …")
            self.reason_lbl.configure(text="Computing similarity…")
            return

        if sim.overall is None:
            overall_txt = "Overall: N/A"
            color = p["muted"]
        elif sim.identical_bytes:
            overall_txt = f"Overall: {sim.overall_pct}% • Identical file"
            color = p["err"]
        else:
            overall_txt = f"Overall: {sim.overall_pct}%"
            if sim.overall >= 0.85:
                color = p["err"]
            elif sim.overall >= 0.55:
                color = p["warn"]
            else:
                color = p["ok"]

        self.overall_lbl.configure(text=overall_txt, foreground=color)
        self.text_lbl.configure(text=f"Text: {sim.text_pct}%" if sim.text_pct is not None else "Text: N/A")
        self.visual_lbl.configure(
            text=f"Visual / Layout: {sim.visual_pct}%" if sim.visual_pct is not None else "Visual / Layout: N/A"
        )
        self.reason_lbl.configure(text=sim.reason or "")

    def _save_keep_both(self) -> None:
        cb = self._on_save_keep_both
        self.destroy()
        if cb is not None:
            cb()
