"""Extracted review form, text assignment menu, and ReviewDialog for CV Sorter & Screenshot."""
from __future__ import annotations

import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import TYPE_CHECKING, Callable

from ..core import ocr
from ..core.cv_compare import CvSimilarity, StoredCvMatch, compare_cvs, sort_stored_matches
from ..core.fields import FieldSpec, join_values, map_lookup, strip_leading_zero_phone
from ..core.nationality import detect_nationality_detailed, fetch_nationality_from_sheets
from ..core.system import open_path
from ..core.templates import render_clipboard, render_link
from ..ui.autocomplete import attach as autocomplete
from ..ui.cv_compare_dialog import CvCompareDialog
from ..ui.nationality_fetch import NationalityFetchDropdown
from ..ui.visa_dialogs import show_candidate_info_popup
from ..ui.widgets import Tooltip, copy_to_clipboard, safe_after_cancel, style_text

if TYPE_CHECKING:
    from .cv_sorter import CvSorter, Item


def _cv():
    from . import cv_sorter as cv_mod

    return cv_mod


# --------------------------------------------------------------------------- reusable form
class FieldForm(ttk.Frame):
    """One editable row per field. `candidates` fill the drop-down; `assign(key, text)` sets a value."""

    def __init__(
        self,
        parent: tk.Misc,
        app,
        specs: list[FieldSpec],
        values: dict[str, list[str]],
        on_change: Callable[[], None] | None = None,
        hide_unsearched: bool = False,
        ac_prefix: str = "field",
        row_actions: dict[str, tuple[str, Callable[[], None], str]] | None = None,
        row_notes: set[str] | tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(parent)
        self.app, self.specs, self.on_change = app, [s for s in specs if s.enabled], on_change
        self.vars: dict[str, tk.StringVar] = {}
        self.boxes: dict[str, ttk.Combobox] = {}
        self.labels: dict[str, ttk.Label] = {}
        self.action_buttons: dict[str, ttk.Button] = {}
        self.row_note_labels: dict[str, ttk.Label] = {}
        self.row_note_frames: dict[str, ttk.Frame] = {}
        self._nat_fetches: dict[str, NationalityFetchDropdown] = {}
        self._auto: dict[str, str] = {}              # mapped field key -> last value filled automatically
        self._busy = False
        self.columnconfigure(1, weight=1)
        grid_r = 0
        for s in self.specs:
            grid_r = self._add_field_row(grid_r, s, values, ac_prefix, row_actions, row_notes)
        self._paint()

    def _add_field_row(
        self,
        grid_r: int,
        s: FieldSpec,
        values: dict[str, list[str]],
        ac_prefix: str,
        row_actions: dict[str, tuple[str, Callable[[], None], str]] | None,
        row_notes: set[str] | tuple[str, ...] | None,
    ) -> int:
        mark = " *" if s.level == "required" else ""
        lbl = ttk.Label(self, text=s.label + mark)
        lbl.grid(row=grid_r, column=0, sticky="w", padx=(0, 8), pady=3)
        raw_vals = list(values.get(s.key, []))
        if self._is_phone_spec(s):
            raw_vals = [p for p in (strip_leading_zero_phone(str(v)) for v in raw_vals) if p]
        var = tk.StringVar(value=join_values(raw_vals, s))
        box = ttk.Combobox(self, textvariable=var, values=raw_vals)
        action = (row_actions.get(s.key) or row_actions.get(s.kind)) if row_actions else None
        box.grid(row=grid_r, column=1, columnspan=(1 if action or not row_actions else 2), sticky="ew", pady=3)
        if action:
            icon, cmd, tip = action
            btn = ttk.Button(self, text=icon, width=3, style="Tiny.TButton", command=cmd)
            btn.grid(row=grid_r, column=2, sticky="e", padx=(4, 0), pady=3)
            Tooltip(btn, tip)
            self.action_buttons[s.key] = btn
        autocomplete(box, f"{ac_prefix}.{s.key}")
        if s.key == "nationality" or s.kind == "nationality":
            self._nat_fetches[s.key] = NationalityFetchDropdown(self.app, box, var)
        var.trace_add("write", lambda *_: self._changed())
        self.vars[s.key], self.boxes[s.key], self.labels[s.key] = var, box, lbl
        if s.kind == "map":
            self._auto[s.key] = var.get()
        if s.note:
            Tooltip(lbl, s.note)
        grid_r += 1
        if row_notes and (s.key in row_notes or s.kind in row_notes):
            note_row = ttk.Frame(self)
            note_row.grid(row=grid_r, column=1, columnspan=(2 if row_actions else 1), sticky="ew", pady=(0, 3))
            note_lbl = ttk.Label(note_row, wraplength=310, justify="left")
            note_lbl.pack(side="left", fill="x", expand=True)
            note_row.grid_remove()
            self.row_note_frames[s.key] = note_row
            self.row_note_labels[s.key] = note_lbl
            grid_r += 1
        return grid_r

    @staticmethod
    def _is_phone_spec(spec: FieldSpec) -> bool:
        return spec.kind == "phone" or spec.key == "phone"

    def _clean_phones(self) -> None:
        """Strip leading '0's from phone fields as values are entered or selected."""
        self._busy = True
        try:
            for s in self.specs:
                if not self._is_phone_spec(s) or s.key not in self.vars:
                    continue
                raw = self.vars[s.key].get()
                cleaned = re.sub(r"^(\s*)0+", r"\1", raw)
                if s.multiple and s.join.strip() == ",":
                    cleaned = re.sub(r"(,\s*)0+", r"\1", cleaned)
                if cleaned != raw:
                    self.vars[s.key].set(cleaned)
        finally:
            self._busy = False

    def _remap(self) -> None:
        """Mapped fields (e.g. Interviewer from Job title) follow the source while the user has not typed their own."""
        if self._busy:
            return
        self._busy = True
        try:
            thr = min(1.0, max(0.5, self.app.settings.get_int("match.fuzzy_threshold", 80) / 100))
            for s in self.specs:
                if s.kind != "map" or s.key not in self.vars:
                    continue
                var = self.vars[s.key]
                if var.get().strip() != self._auto.get(s.key, "").strip():
                    continue                              # edited by hand: leave it alone
                src = self.vars.get(s.source or "job_title")
                if src is None:
                    continue
                new = join_values(map_lookup(s, [src.get()], thr), s)
                self._auto[s.key] = new
                var.set(new)
        finally:
            self._busy = False

    def _changed(self) -> None:
        if self._busy:
            return
        self._clean_phones()
        self._remap()
        self._paint()
        if self.on_change:
            self.on_change()

    def _paint(self) -> None:
        p = self.app.theme.p
        for s in self.specs:
            empty = not self.vars[s.key].get().strip()
            bad = empty and s.level in ("required", "recommended") and s.kind != "manual"
            self.labels[s.key].configure(foreground=(p["err"] if s.level == "required" else p["warn"]) if bad else p["fg"])

    def get(self) -> dict[str, str]:
        return {k: v.get().strip() for k, v in self.vars.items()}

    def fields(self) -> dict[str, list[str]]:
        out = {}
        for s in self.specs:
            v = self.vars[s.key].get().strip()
            sep = s.join.strip()
            multi = s.multiple and s.kind in ("keywords", "regex", "label", "builtin") and sep and sep in v
            vals = ([x.strip() for x in v.split(sep) if x.strip()] if multi else [v]) if v else []
            if self._is_phone_spec(s):
                vals = [p for p in (strip_leading_zero_phone(x) for x in vals) if p]
            out[s.key] = vals
        return out

    def assign(self, key: str, text: str, append: bool = False) -> None:
        var = self.vars.get(key)
        if var is None:
            return
        text = " ".join(text.split())
        spec = next(s for s in self.specs if s.key == key)
        if self._is_phone_spec(spec):
            text = strip_leading_zero_phone(text)
            if not text:
                return
        var.set((var.get() + spec.join + text) if append and var.get().strip() else text)

    def labels_by_key(self) -> dict[str, str]:
        return {s.key: s.label for s in self.specs}


def assign_menu(widget: tk.Misc, text_widget: tk.Text, form_getter: Callable[[], FieldForm]) -> None:
    """Right-click on selected text -> 'Assign selection to <field>' (and 'Add to <field>')."""

    def popup(e):
        try:
            sel = text_widget.get("sel.first", "sel.last")
        except tk.TclError:
            return
        form = form_getter()
        if not sel.strip() or form is None:
            return
        m = tk.Menu(text_widget, tearoff=False)
        for s in form.specs:
            m.add_command(label=f"Set as {s.label}", command=lambda k=s.key: form.assign(k, sel))
        m.add_separator()
        for s in form.specs:
            m.add_command(label=f"Add to {s.label}", command=lambda k=s.key: form.assign(k, sel, True))
        m.add_separator()
        m.add_command(label="Copy", command=lambda: copy_to_clipboard(text_widget, sel))
        m.tk_popup(e.x_root, e.y_root)

    text_widget.bind("<Button-3>", popup)
    text_widget.bind("<Button-2>", popup)


# --------------------------------------------------------------------------- review dialog
class ReviewDialog(tk.Toplevel):
    def __init__(self, tool: CvSorter, item: Item) -> None:
        super().__init__(tool.app.root)
        self.tool, self.app = tool, tool.app
        self.configure(background=self.app.theme.p["bg"])
        self.geometry("1240x780")
        self.minsize(900, 560)
        self.title("Review CV / Document")
        self.item: Item | None = None
        self.form: FieldForm | None = None
        self._reg_matches: list[str] = []
        self._stored_matches: list[StoredCvMatch] = []
        self._compare_dlg: CvCompareDialog | None = None
        self._sim_token: int = 0
        self._last_checked_name: str | None = None
        self._last_chk = None
        self._sim_after = None

        pos = tool.get("preview_position") if self.app.settings.get_bool("preview.enabled", True) else "none"
        self.paned = ttk.PanedWindow(self, orient="vertical" if pos == "bottom" else "horizontal")
        self.paned.pack(fill="both", expand=True)
        self.left = ttk.Frame(self.paned, padding=10)
        self.paned.add(self.left, weight=1)
        self.viewer = None
        self.text = None
        if pos != "none":
            self._build_preview_notebook()
        self._build_form_and_warnings()
        self._build_action_bars()
        self._bind_shortcuts()
        self.show(item)

    def _build_preview_notebook(self) -> None:
        cv = _cv()
        right = ttk.Notebook(self.paned)
        self.paned.add(right, weight=2)
        self.viewer = cv.PageViewer(right, self.app, max_pages=self.app.settings.get_int("preview.max_pages", 8))
        right.add(self.viewer, text="Preview")
        self.viewer.on_rotate = lambda _p, _d: self._rotated()
        if self.app.settings.get_bool("preview.show_text_tab", True):
            tf = ttk.Frame(right)
            right.add(tf, text="Extracted text  (select → right-click to assign)")
            self.text = tk.Text(tf, wrap="word")
            sb = ttk.Scrollbar(tf, command=self.text.yview)
            self.text.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            self.text.pack(fill="both", expand=True)
            style_text(self, self.text)
            assign_menu(self, self.text, lambda: self.form)

    def _build_form_and_warnings(self) -> None:
        self.title_lbl = ttk.Label(self.left, style="H2.TLabel", wraplength=420)
        self.title_lbl.pack(anchor="w")
        self.sub_lbl = ttk.Label(self.left, style="Muted.TLabel", wraplength=420)
        self.sub_lbl.pack(anchor="w", pady=(0, 8))
        self.form_host = ttk.Frame(self.left)
        self.form_host.pack(fill="x")
        self._warn_box = ttk.Frame(self.left)
        self._warn_box.pack(fill="x", pady=(8, 0))
        self._reg_row = ttk.Frame(self._warn_box)
        # Two independent lines: the names-list check and the stored (old) CV alert, so neither hides the other
        self._reg_text = ttk.Frame(self._reg_row)
        self._reg_text.pack(side="left", fill="x", expand=True)
        self.reg_lbl = ttk.Label(self._reg_text, wraplength=310, justify="left")
        self.old_cv_lbl = ttk.Label(self._reg_text, wraplength=310, justify="left")
        self.open_old_cv_btn = ttk.Button(
            self._reg_row, text="📄 Open old CV", style="Tiny.TButton", command=self.open_stored_cv,
        )
        Tooltip(self.open_old_cv_btn, "Compare this CV side-by-side with the previously stored CV")
        self.warn_lbl = ttk.Label(self._warn_box, wraplength=420, justify="left")
        self.warn_lbl.pack(anchor="w", pady=(4, 0))
        self.name_lbl = ttk.Label(self.left, style="Muted.TLabel", wraplength=420)
        self.name_lbl.pack(anchor="w", pady=(4, 0))

    def _build_action_bars(self) -> None:
        bar = ttk.Frame(self.left)
        bar.pack(side="bottom", fill="x", pady=(10, 0))
        row1 = ttk.Frame(bar)
        row1.pack(fill="x")
        ttk.Button(row1, text="Save & next  (Enter)", style="Accent.TButton", command=lambda: self.save(True)).pack(side="left")
        ttk.Button(row1, text="Save  (Ctrl+S)", command=lambda: self.save(False)).pack(side="left", padx=4)
        ttk.Button(row1, text="Skip  (Esc)", command=self.skip).pack(side="left")
        ttk.Button(row1, text="Close  (Ctrl+W)", command=self.destroy).pack(side="right")
        row2 = ttk.Frame(bar)
        row2.pack(fill="x", pady=(6, 0))
        ttk.Button(row2, text="◀", width=3, command=lambda: self.step(-1)).pack(side="left")
        ttk.Button(row2, text="▶", width=3, command=lambda: self.step(1)).pack(side="left", padx=2)
        ttk.Button(row2, text="Open file", command=lambda: open_path(self.item.path)).pack(side="left", padx=4)
        mb = ttk.Menubutton(row2, text="Copy ▾")
        self.copy_menu = tk.Menu(mb, tearoff=False)
        mb["menu"] = self.copy_menu
        mb.pack(side="left")
        ttk.Label(bar, style="Muted.TLabel", text="Alt+←/→ previous / next without saving").pack(anchor="w", pady=(6, 0))

    def _bind_shortcuts(self) -> None:
        self.bind("<Return>", lambda e: self._key(e, lambda: self.save(True)))
        self.bind("<KP_Enter>", lambda e: self._key(e, lambda: self.save(True)))
        self.bind("<Control-Return>", lambda e: self._key(e, lambda: self.save(True), force=True))
        self.bind("<Control-s>", lambda e: self._key(e, lambda: self.save(False), force=True))
        self.bind("<Escape>", lambda e: self._key(e, self.skip, force=True))
        self.bind("<Control-w>", lambda _e: self.destroy())
        self.bind("<Alt-Left>", lambda _e: self.step(-1))
        self.bind("<Alt-Right>", lambda _e: self.step(1))

    def _key(self, event, action, force: bool = False) -> str | None:
        """Enter / Esc act on the CV, except inside the multi-line text where Enter must stay a new line."""
        if isinstance(event.widget, tk.Text) and not force:
            return None
        if not self.item or self.item.status != "review":
            return None
        action()
        return "break"

    def destroy(self) -> None:
        self._sim_token += 1
        safe_after_cancel(self, self._sim_after)
        self._sim_after = None
        self._close_compare_dialog()
        super().destroy()

    def _close_compare_dialog(self) -> None:
        dlg = self._compare_dlg
        self._compare_dlg = None
        if dlg is not None:
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except tk.TclError:
                pass

    # -- navigation
    def step(self, d: int) -> None:
        pend = [i for i in self.tool.items.values() if i.status == "review"]
        if not pend:
            self.destroy()
            return
        cur = pend.index(self.item) if self.item in pend else -1
        self.show(pend[(cur + d) % len(pend)] if cur >= 0 or d > 0 else pend[0])

    def show(self, item: Item) -> None:
        self._close_compare_dialog()
        self._sim_token += 1
        self._last_checked_name = None
        self._last_chk = None
        safe_after_cancel(self, self._sim_after)
        self._sim_after = None
        self.item = item
        self._stored_matches = list(item.stored_matches)
        for w in self.form_host.winfo_children():
            w.destroy()
        row_actions = {
            "name": ("👤", self.show_candidate_info, "Candidate info"),
            "phone": ("💬", self.search_whatsapp, "Search on WhatsApp"),
            "nationality": ("🌍", self.detect_nationality_now, "Detect / fetch nationality (CV text + candidate sheet)"),
        }
        self.form = FieldForm(self.form_host, self.app, self.tool.specs(), item.candidates,
                              self._refresh, ac_prefix="cv_sorter", row_actions=row_actions)
        self.form.pack(fill="x")
        self.title_lbl.configure(text=item.path.name)
        pend = sum(1 for i in self.tool.items.values() if i.status == "review")
        self.sub_lbl.configure(text=f"{pend} waiting for review • {item.path.parent}")
        if self.viewer:
            self.viewer.show(item.path, item.rotations, item.fix)
        if self.text is not None:
            self.text.configure(state="normal")
            self.text.delete("1.0", "end")
            self.text.insert("1.0", item.text or "(no text could be read)")
        self.app.last_text = item.text
        self.copy_menu.delete(0, "end")
        for rec in self.tool.get("clipboard") or []:
            self.copy_menu.add_command(label=rec["name"], command=lambda r=rec: self.copy(r))
        for rec in self.tool.get("links") or []:
            self.copy_menu.add_command(label=f"Link: {rec['name']}", command=lambda r=rec: self.copy(r, link=True))
        self._refresh(initial=True)

    def _first_field_value(self, key: str, kind: str) -> str:
        if not self.form:
            return ""
        fields = self.form.fields()
        vals = fields.get(key)
        if vals:
            return vals[0]
        for s in self.form.specs:
            if s.kind == kind and fields.get(s.key):
                return fields[s.key][0]
        return ""

    def show_candidate_info(self) -> None:
        """Open the Candidate Info lookup popup for the current full name."""
        name = self._first_field_value("name", "name")
        sources = self.tool.candidate_sheet_sources()
        path, tab, name_col, header_row = self.tool.candidate_sheet_config()
        show_candidate_info_popup(
            self, self.app, name, path, tab, name_col, header_row,
            settings_tool_id=self.tool.id,
            sources=sources,
        )

    def search_whatsapp(self) -> None:
        """Open the current phone number in WhatsApp."""
        cv = _cv()
        phone = self._first_field_value("phone", "phone")
        if not phone:
            cv.info(self, "Enter a phone number first.")
            return
        url = cv.whatsapp_search_url(phone, str(self.app.settings.get("match.default_country_code", "") or ""))
        if not url:
            cv.info(self, "Enter a valid phone number first.")
            return
        cv.webbrowser.open(url)

    def detect_nationality_now(self) -> None:
        """Detect nationality from the CV text (with candidate sheet fallback) and populate the field."""
        if not (self.item and self.form):
            return
        cv = _cv()
        det = detect_nationality_detailed(self.item.text or "", include_weak=True)
        nat = det["nationality"]
        cands = list(det["candidates"])
        source = det["source"]
        if not nat:
            name = self._first_field_value("name", "name")
            sources = self.tool.candidate_sheet_sources()
            if name and sources:
                sheet_res = fetch_nationality_from_sheets(sources, name=name)
                if sheet_res["nationality"]:
                    nat = sheet_res["nationality"]
                    cands = list(sheet_res["candidates"])
                    source = sheet_res["source"]
        if nat:
            self.form.assign("nationality", nat)
            if "nationality" in self.form.boxes:
                cur_vals = list(self.form.boxes["nationality"].cget("values") or [])
                merged = list(dict.fromkeys([*cands, *cur_vals]))
                self.form.boxes["nationality"].configure(values=merged)
            self.item.candidates["nationality"] = list(dict.fromkeys([*cands, *(self.item.candidates.get("nationality") or [])]))
            self.app.notify(f"Detected nationality: {nat} ({source})", "ok")
        else:
            cv.info(self, "No nationality could be detected from this CV.")

    def copy(self, rec: dict, link: bool = False) -> None:
        fields = self.form.fields()
        stem = self.tool.stem_for(self.item, fields)
        text = (
            render_link(rec["template"], fields, self.item.path, stem + self.item.path.suffix)
            if link
            else render_clipboard(rec["template"], fields, self.item.path, stem)
        )
        copy_to_clipboard(self, text)
        self.app.notify(f"Copied: {rec['name']}")

    def _rotated(self) -> None:
        if self.item and self.viewer:
            self.item.rotations = dict(self.viewer.rotations)

    @staticmethod
    def _norm_path_key(path: Path) -> str:
        try:
            return str(path.resolve()).casefold()
        except OSError:
            return str(path).casefold()

    def _collect_stored_matches(self, queries: list[str]) -> list[StoredCvMatch]:
        if not (self.item and queries):
            return []
        hits = self.tool.find_stored_cvs(queries, exclude=self.item.path)
        if not hits:
            return []
        existing: dict[str, CvSimilarity] = {}
        for source in (self.item.stored_matches, self._stored_matches):
            for m in source:
                if m.similarity is not None:
                    existing[self._norm_path_key(m.path)] = m.similarity
        matches = [
            StoredCvMatch(path=p, name_score=score, similarity=existing.get(self._norm_path_key(p)))
            for score, p in hits
        ]
        if any(m.similarity is not None for m in matches):
            return sort_stored_matches(matches)
        return matches

    def _update_old_cv_button(self, computing: bool = False) -> None:
        if self._stored_matches:
            best = self._stored_matches[0].similarity
            if best is not None and best.overall_pct is not None:
                self.open_old_cv_btn.configure(text=f"📄 Open old CV ({best.overall_pct}%)")
                return
            if computing:
                self.open_old_cv_btn.configure(text="📄 Open old CV (…)")
                return
        self.open_old_cv_btn.configure(text="📄 Open old CV")

    def _render_reg_status(self, chk, stored_hits: list[StoredCvMatch], *, computing: bool = False) -> None:
        p = self.app.theme.p
        listed = bool(chk and chk.status in ("exact", "similar"))

        # Line 1: names-list check
        if listed:
            self.reg_lbl.configure(
                foreground=p["err"] if chk.status == "exact" else p["warn"],
                text=("⚠ Already in the list: " if chk.status == "exact" else "⚠ Looks similar to: ")
                + ", ".join(f"{m.name} ({m.score:.0%})" for m in chk.matches[:3]),
            )
        elif chk and chk.status == "new":
            self.reg_lbl.configure(foreground=p["ok"], text="✓ New name (not in the list)")
        else:
            self.reg_lbl.configure(text="")

        # Line 2: stored (old) CV alert
        if stored_hits:
            best_hit = stored_hits[0]
            msg = (f"⚠ Old CV found: {best_hit.path.name}" if len(stored_hits) == 1
                   else f"⚠ {len(stored_hits)} old CVs found: {best_hit.path.name}")
            self.old_cv_lbl.configure(foreground=p["warn"], text=msg)
        else:
            self.old_cv_lbl.configure(text="")

        for lbl in (self.reg_lbl, self.old_cv_lbl):
            lbl.pack_forget()
            if lbl.cget("text"):
                lbl.pack(anchor="w", fill="x")

        if listed or stored_hits:
            self.open_old_cv_btn.pack(side="right", padx=(6, 0))
        else:
            self.open_old_cv_btn.pack_forget()
        if self.reg_lbl.cget("text") or self.old_cv_lbl.cget("text"):
            self._reg_row.pack(fill="x", before=self.warn_lbl)
        else:
            self._reg_row.pack_forget()
        self._update_old_cv_button(computing=computing)

    def _run_debounced_lookup(self, item: Item, name: str, queries: list[str]) -> None:
        self._sim_after = None
        if not self.winfo_exists() or self.item is not item:
            return
        self._start_stored_lookup_job(item, name, queries)

    def _start_stored_lookup_job(
        self,
        item: Item,
        name: str,
        queries: list[str],
        *,
        preset_matches: list[StoredCvMatch] | None = None,
    ) -> None:
        self._sim_token += 1
        token = self._sim_token
        ocr_cfg = ocr.OcrConfig.from_settings(self.app.settings)
        existing: dict[str, CvSimilarity] = {}
        for source in (item.stored_matches, self._stored_matches, preset_matches or ()):
            for m in source:
                if m.similarity is not None:
                    existing[self._norm_path_key(m.path)] = m.similarity
        preset = (
            [StoredCvMatch(path=m.path, name_score=m.name_score, similarity=m.similarity) for m in preset_matches]
            if preset_matches is not None
            else None
        )

        def work() -> None:
            if preset is not None:
                matches = preset
            else:
                hits = self.tool.find_stored_cvs(queries, exclude=item.path)
                if token != self._sim_token:
                    return
                matches = [
                    StoredCvMatch(path=p, name_score=score, similarity=existing.get(self._norm_path_key(p)))
                    for score, p in hits
                ]
            if not matches:
                self.app.bridge.call(self._on_stored_lookup_done, token, item, name, [])
                return
            if any(m.similarity is None for m in matches):
                self.app.bridge.call(self._on_stored_hits_ready, token, item, name, list(matches))
                for m in matches:
                    if token != self._sim_token:
                        return
                    if m.similarity is None:
                        m.similarity = compare_cvs(item.path, m.path, new_text=item.text, ocr_cfg=ocr_cfg)
            if token != self._sim_token:
                return
            ordered = sort_stored_matches(matches)
            self.app.bridge.call(self._on_stored_lookup_done, token, item, name, ordered)

        threading.Thread(target=work, daemon=True).start()

    def _on_stored_hits_ready(self, token: int, item: Item, name: str, matches: list[StoredCvMatch]) -> None:
        if token != self._sim_token or not self.winfo_exists() or self.item is not item:
            return
        self._stored_matches = list(matches)
        self._render_reg_status(self._last_chk, matches, computing=True)

    def _on_stored_lookup_done(self, token: int, item: Item, name: str, matches: list[StoredCvMatch]) -> None:
        if token != self._sim_token or not self.winfo_exists() or self.item is not item:
            return
        self._stored_matches = list(matches)
        self._render_reg_status(self._last_chk, matches, computing=False)
        self.tool.update_item_stored_matches(item, matches, name=name)
        if self._compare_dlg is not None:
            try:
                if self._compare_dlg.winfo_exists():
                    self._compare_dlg.update_matches(matches)
            except tk.TclError:
                self._compare_dlg = None

    def _refresh(self, initial: bool = False) -> None:
        if not (self.item and self.form):
            return
        p = self.app.theme.p
        fields = self.form.fields()
        new_name = f"{self.tool.stem_for(self.item, fields)}{self.item.path.suffix.lower()}"
        self.name_lbl.configure(text=f"{self.item.path.name} -> {new_name}")
        miss = [s.label for s in self.form.specs if s.level == "required" and s.searched and not fields.get(s.key)]
        self.warn_lbl.configure(foreground=p["err"], text=("Missing required: " + ", ".join(miss)) if miss else "")

        name = (fields.get("name") or [""])[0]
        if not initial and name == self._last_checked_name:
            return
        self._last_checked_name = name
        safe_after_cancel(self, self._sim_after)
        self._sim_after = None
        self._sim_token += 1

        chk = self.tool.registry().check(name) if name else None
        self._last_chk = chk
        self._reg_matches = [m.name for m in chk.matches[:3]] if (chk and chk.status in ("exact", "similar")) else []
        queries = list(dict.fromkeys([*self._reg_matches, *([name] if name else [])]))

        if not queries:
            self._stored_matches = []
            self._render_reg_status(chk, [], computing=False)
            self.tool.update_item_stored_matches(self.item, [], name="")
            return

        if initial and self.item.stored_matches:
            self._stored_matches = list(self.item.stored_matches)
            needs_compute = any(m.similarity is None for m in self._stored_matches)
            self._render_reg_status(chk, self._stored_matches, computing=needs_compute)
            if needs_compute:
                self._start_stored_lookup_job(self.item, name, queries, preset_matches=self._stored_matches)
            return

        self._stored_matches = []
        self._render_reg_status(chk, [], computing=bool(chk and chk.status in ("exact", "similar")))
        if initial:
            self._start_stored_lookup_job(self.item, name, queries)
        else:
            item_ref = self.item
            self._sim_after = self.after(250, lambda it=item_ref, nm=name, qs=queries: self._run_debounced_lookup(it, nm, qs))

    def open_stored_cv(self) -> None:
        """Open the side-by-side comparison window against previously stored CV(s)."""
        if not self.item:
            return
        cv = _cv()
        cur_name = self._first_field_value("name", "name")
        queries = list(dict.fromkeys([*self._reg_matches, *([cur_name] if cur_name else [])]))
        query_lbl = cur_name or (self._reg_matches[0] if self._reg_matches else "")
        if not queries:
            return
        matches = self._collect_stored_matches(queries)
        if not matches:
            folders = self.tool.stored_cv_folders()
            if folders:
                if cv.confirm(self, f"No stored CV file was found for “{query_lbl}” in:\n{folders[0]}\n\n"
                             "Open the stored CVs folder to browse manually?"):
                    open_path(folders[0])
            else:
                cv.info(self, f"No stored CV file was found for “{query_lbl}”. Set a destination folder in Settings > CV Sorter.")
            return
        self._stored_matches = matches
        self._close_compare_dialog()
        item_ref = self.item
        ocr_cfg = ocr.OcrConfig.from_settings(self.app.settings)

        def _compute_one(m: StoredCvMatch) -> CvSimilarity:
            return compare_cvs(item_ref.path, m.path, new_text=item_ref.text, ocr_cfg=ocr_cfg)

        self._compare_dlg = CvCompareDialog(
            self,
            self.app,
            item_ref.path,
            matches,
            candidate_label=query_lbl,
            new_rotations=item_ref.rotations,
            new_fix=item_ref.fix,
            on_save_keep_both=lambda: self.save(True, conflict_override="number"),
            on_compute_similarity=_compute_one,
        )

    def save(self, nxt: bool, conflict_override: str | None = None) -> None:
        if not self.item:
            return
        cv = _cv()
        fields = self.form.fields()
        miss = [s.label for s in self.tool.specs() if s.level == "required" and s.searched and not fields.get(s.key)]
        if miss and not cv.confirm(self, "Required fields are empty: " + ", ".join(miss) + "\nSave anyway?"):
            return
        self._rotated()
        done = self.item
        if self.tool.save(done, fields, conflict_override=conflict_override):
            self.after_action(nxt)

    def skip(self) -> None:
        self.tool.skip(self.item)
        self.after_action(True)

    def after_action(self, nxt: bool) -> None:
        pend = [i for i in self.tool.items.values() if i.status == "review"]
        if nxt and pend:
            self.show(pend[0])
        elif not pend:
            self.destroy()
        else:
            self.show(self.item)
