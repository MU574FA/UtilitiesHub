"""Visa PDF review/import, document kind, spreadsheet import, and message template dialogs."""
from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import ttk
from typing import Callable

from ..core import visa as V
from ..core import visa_files, visa_io
from ..core.candidate_lookup import (
    Hit,
    SheetSource,
    match_candidate_in_sources,
    match_status,
    parse_multi_values,
)
from ..core.sheets import SheetError, load_book
from ._visa_common import _bind_close, _grab, _vd, make_choice
from .widgets import DataTable, ScrollFrame, style_text


# --------------------------------------------------------------------------- multi-visa PDF semi-auto review & import
@dataclass
class VisaImportItem:
    """One extracted visa page ready for user review before importing."""
    page: int
    extracted: visa_files.ExtractedVisa
    selected: bool = False
    candidate_hits: list[Hit] = field(default_factory=list)
    match_state: str = "nosheet"              # match | possible | none | nosheet
    selected_hit_idx: int = 0
    existing_id: str = ""
    fields: dict[str, str] = field(default_factory=dict)

    @property
    def current_hit(self) -> Hit | None:
        if 0 <= self.selected_hit_idx < len(self.candidate_hits):
            return self.candidate_hits[self.selected_hit_idx]
        return None


class VisaPdfImportDialog:
    """Semi-auto extraction from a multi-visa PDF: extracts every visa page, checks each against the candidate
    information sheet (handling passport vs. list name differences), and lets the user review, edit, and choose
    which visas to import before anything is added."""

    def __init__(self, tool, source: str,
                 on_done: Callable[[str, list[VisaImportItem], bool], None]) -> None:
        vd = _vd()
        self.tool, self.app, self.source, self.on_done = tool, tool.app, str(source), on_done
        self.items: list[VisaImportItem] = []
        self.current_page: int | None = None
        self._loading_editor = False
        self._sheet_error = ""

        name = Path(self.source).name
        self.win, frame = vd.modal(tool.frame, f"Review extracted visas - {name}", width=1240, height=780)
        self.win.minsize(960, 600)
        _bind_close(self.win, self.close)

        self._build_top_bar(frame, name)
        self._build_bottom_bar(frame)

        paned = ttk.PanedWindow(frame, orient="horizontal")
        paned.pack(fill="both", expand=True, pady=(8, 0))
        self._build_left_pane(paned)
        self._build_right_pane(paned, vd)

        _grab(self.win)
        self._start_extract()

    def _build_top_bar(self, frame: ttk.Frame, name: str) -> None:
        top = ttk.Frame(frame)
        top.pack(fill="x")
        ttk.Label(top, text=f"📄 {name}", style="H3.TLabel").pack(side="left")
        self.status = ttk.Label(top, text="Reading visa pages and checking candidate list…", style="Muted.TLabel")
        self.status.pack(side="left", padx=12)
        self.sheet_lbl = ttk.Label(top, text="", style="Muted.TLabel")
        self.sheet_lbl.pack(side="right")

    def _build_bottom_bar(self, frame: ttk.Frame) -> None:
        bottom = ttk.Frame(frame)
        bottom.pack(side="bottom", fill="x", pady=(8, 0))
        opts = ttk.Frame(bottom)
        opts.pack(fill="x", pady=(0, 6))
        self.attach_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opts, text="Attach each visa's single PDF page to the person's Documents", variable=self.attach_var,
        ).pack(side="left")
        ttk.Label(opts, text="Group (optional):").pack(side="left", padx=(16, 4))
        self.batch_group = tk.StringVar(value=self.tool._defaults().get("group", ""))
        ttk.Entry(opts, textvariable=self.batch_group, width=20).pack(side="left")

        btns = ttk.Frame(bottom)
        btns.pack(fill="x")
        self.summary_lbl = ttk.Label(btns, text="", style="H3.TLabel")
        self.summary_lbl.pack(side="left")
        self.import_btn = ttk.Button(
            btns, text="Import selected visas", style="Accent.TButton", command=self.run, state="disabled",
        )
        self.import_btn.pack(side="right")
        ttk.Button(btns, text="Cancel", command=self.close).pack(side="right", padx=6)

    def _build_left_pane(self, paned: ttk.PanedWindow) -> None:
        left = ttk.Frame(paned)
        paned.add(left, weight=3)
        tbar = ttk.Frame(left)
        tbar.pack(fill="x", pady=(0, 4))
        for text, cmd in (
            ("☑ Toggle use", self.toggle_selected),
            ("Select matched", self.select_matched),
            ("Select all", self.select_all),
            ("Select none", self.select_none),
        ):
            ttk.Button(tbar, text=text, style="Tiny.TButton", command=cmd).pack(side="left", padx=(0, 4))
        self.only_visas = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            tbar, text="Hide non-visa pages", variable=self.only_visas, command=self._rebuild_table,
        ).pack(side="right")

        cols = [
            ("use", "Use", 42, "center"), ("page", "Page", 48, "center"), ("name", "Name (review)", 165, "w"),
            ("nationality", "Nationality", 95, "w"), ("passport", "Passport", 92, "w"), ("issued", "Issued", 88, "w"),
            ("days", "Days", 46, "e"), ("candidate", "Candidate list check", 200, "w"), ("tracker", "Tracker", 68, "w"),
        ]
        self.table = DataTable(
            left, cols, height=16, searchable=True, stretch="candidate",
            on_select=self._row_selected, on_double=lambda iid: self.toggle_selected(),
        )
        self.table.tag_colors(match="ok", possible="warn", none="muted", nosheet="fg")
        self.table.pack(fill="both", expand=True)
        self.table.tree.bind("<space>", lambda e: (self.toggle_selected(), "break")[1])

    def _build_right_pane(self, paned: ttk.PanedWindow, vd) -> None:
        right = ttk.Frame(paned, padding=(8, 0, 0, 0))
        paned.add(right, weight=2)
        self.preview = vd.PagePreview(right, self.app)
        if hasattr(self.preview, "canvas"):
            self.preview.canvas.configure(height=240)
        self.preview.pack(fill="both", expand=True)
        self._build_editor_fields(right)
        self._build_candidate_panel(right)

    def _build_editor_fields(self, right: ttk.Frame) -> None:
        ed_box = ttk.LabelFrame(right, text="Extracted visa (review & edit)", padding=(8, 4, 8, 6))
        ed_box.pack(fill="x", pady=(6, 0))
        for c in range(3):
            ed_box.columnconfigure(c, weight=1, uniform="ed")
        self.ed_vars: dict[str, tk.StringVar] = {}
        ed_specs = [
            ("name", "Full name", 0, 0, 2), ("passport_no", "Passport no.", 0, 2, 1),
            ("nationality", "Nationality", 1, 0, 1), ("visa_issue", "Date of issue (YYYY-MM-DD)", 1, 1, 1),
            ("visa_days", "Entry validity (days)", 1, 2, 1),
            ("visa_no", "Entry visa no.", 2, 0, 1), ("visa_type", "Visa type", 2, 1, 2),
            ("phone", "Phone / WhatsApp", 3, 0, 1), ("email", "E-mail", 3, 1, 1), ("position", "Position", 3, 2, 1),
        ]
        for key, label, r, c, span in ed_specs:
            cell = ttk.Frame(ed_box)
            cell.grid(row=r, column=c, columnspan=span, sticky="ew", padx=(0, 6), pady=(0, 3))
            ttk.Label(cell, text=label, style="Muted.TLabel").pack(anchor="w")
            var = tk.StringVar()
            var.trace_add("write", lambda *_, k=key: self._field_edited(k))
            self.ed_vars[key] = var
            ttk.Entry(cell, textvariable=var).pack(fill="x")

    def _build_candidate_panel(self, right: ttk.Frame) -> None:
        cand_box = ttk.LabelFrame(right, text="Candidate list check", padding=(8, 4, 8, 6))
        cand_box.pack(fill="x", pady=(6, 0))
        self.cand_status_lbl = ttk.Label(
            cand_box, text="Select a visa page to inspect its match.", style="Muted.TLabel", wraplength=420, justify="left",
        )
        self.cand_status_lbl.pack(anchor="w")
        self.cand_pick_var = tk.StringVar()
        self.cand_pick_cb = ttk.Combobox(cand_box, textvariable=self.cand_pick_var, state="readonly")
        self.cand_pick_cb.pack(fill="x", pady=(4, 2))
        self.cand_pick_cb.bind("<<ComboboxSelected>>", lambda e: self._candidate_hit_picked())
        self.cand_detail_lbl = ttk.Label(cand_box, text="", style="Muted.TLabel", wraplength=420, justify="left")
        self.cand_detail_lbl.pack(anchor="w", pady=(2, 4))
        cbtns = ttk.Frame(cand_box)
        cbtns.pack(fill="x")
        ttk.Button(cbtns, text="Use candidate name", style="Tiny.TButton", command=self.use_candidate_name).pack(
            side="left", padx=(0, 4),
        )
        ttk.Button(cbtns, text="Fill contact info", style="Tiny.TButton", command=self.fill_from_candidate).pack(
            side="left", padx=(0, 4),
        )
        ttk.Button(cbtns, text="👤 View full row", style="Tiny.TButton", command=self.view_candidate_row).pack(side="left")

    # ------------------------------------------------------------------ background extraction
    def _start_extract(self) -> None:
        from ..core import ocr
        cfg = ocr.OcrConfig.from_settings(self.app.settings)
        ocr_pages = self.tool.get("find_ocr_pages")
        sources = self.tool.candidate_sheet_sources() if hasattr(self.tool, "candidate_sheet_sources") else []
        sheet_path, sheet_tab, name_col, header_row = self.tool.candidate_sheet_config()
        if not sources and sheet_path:
            all_sh = (sheet_tab or "").strip() == "*"
            sources = [SheetSource(
                path=sheet_path,
                sheets=[] if all_sh else parse_multi_values(sheet_tab),
                columns=parse_multi_values(name_col),
                header_row=max(1, int(header_row or 1)),
                all_sheets=all_sh,
            )]
        source = self.source

        def work(_job):
            texts, err = visa_files.read_page_texts(source, cfg, ocr_pages)
            extracted = visa_files.extract_visas_from_texts(texts)
            matches: list[tuple[list[Hit], str]] = []
            sheet_err = ""
            for ex in extracted:
                if sources and not sheet_err:
                    hits, errs = match_candidate_in_sources(
                        sources, name=ex.full_name, passport_no=ex.passport_no, dob=ex.date_of_birth, threshold=0.55,
                    )
                    if errs and not hits:
                        sheet_err = errs[0]
                        matches.append(([], "nosheet"))
                    else:
                        matches.append((hits, match_status(hits)))
                else:
                    matches.append(([], "nosheet"))
            return extracted, matches, err, sources, sheet_err

        self.app.jobs.submit(
            work, "Extracting visas from PDF", tool=self.tool.id, on_done=self._extract_done,
            on_error=self._extract_failed, serial_key="visa.pdf_import",
        )

    def _extract_failed(self, message: str) -> None:
        if self.win.winfo_exists():
            self.status.configure(text=f"Could not read PDF: {message}", style="Err.TLabel")

    def _item_from_extracted(
        self,
        ex: visa_files.ExtractedVisa,
        hits: list[Hit],
        mstate: str,
        has_active_sheet: bool,
    ) -> VisaImportItem:
        from ..core.nationality import normalize_nationality
        twin = self.tool.store.find_passport(ex.passport_no) if ex.passport_no else None
        fmap = hits[0].field_map() if (hits and mstate == "match") else {}
        note_parts = []
        if ex.application_no:
            note_parts.append(f"App No: {ex.application_no}")
        if ex.duration_of_stay:
            note_parts.append(f"Stay: {ex.duration_of_stay}d")
        if ex.requester:
            note_parts.append(f"Requester: {ex.requester}")
        fields = {
            "name": ex.full_name or fmap.get("name", ""),
            "passport_no": ex.passport_no or fmap.get("passport_no", ""),
            "nationality": normalize_nationality(ex.nationality or fmap.get("nationality", "")),
            "visa_no": ex.visa_no,
            "visa_type": ex.visa_type,
            "visa_issue": ex.visa_issue,
            "visa_days": str(ex.entry_validity or ""),
            "visa_deadline": ex.visa_deadline,
            "phone": ex.mobile or fmap.get("phone", ""),
            "email": ex.email or fmap.get("email", ""),
            "position": fmap.get("position", ""),
            "group": fmap.get("group", ""),
            "notes": " | ".join(note_parts),
        }
        default_use = bool(ex.is_visa and (mstate == "match" if has_active_sheet else True))
        return VisaImportItem(
            page=ex.page, extracted=ex, selected=default_use, candidate_hits=hits,
            match_state=mstate, selected_hit_idx=0, existing_id=twin.id if twin else "", fields=fields,
        )

    def _extract_done(self, result) -> None:
        if not self.win.winfo_exists():
            return
        extracted, matches, err, sources, sheet_err = result
        self._sheet_error = sheet_err
        if sources and not sheet_err:
            if len(sources) > 1:
                self.sheet_lbl.configure(text=f"Candidate sheets: {len(sources)} files")
            else:
                self.sheet_lbl.configure(text=f"Candidate sheet: {Path(sources[0].path).name}")
        elif sheet_err:
            self.sheet_lbl.configure(text=f"Sheet error: {sheet_err}", style="Warn.TLabel")
        else:
            self.sheet_lbl.configure(text="No candidate sheet configured (Settings > Visa Tracker)")

        has_active_sheet = bool(sources and not sheet_err)
        self.items = [
            self._item_from_extracted(ex, hits, mstate, has_active_sheet)
            for ex, (hits, mstate) in zip(extracted, matches)
        ]

        visas_found = sum(1 for it in self.items if it.extracted.is_visa)
        if not visas_found and self.items:
            self.only_visas.set(False)
        self.status.configure(
            text=f"{len(self.items)} page(s) read · {visas_found} visa(s) detected. Review and check the ones to import."
            + (f"  ({err})" if err else "")
        )
        self._rebuild_table()
        all_ids = self.table.all_ids()
        if all_ids:
            self.table.tree.selection_set(all_ids[0])
            self._row_selected([all_ids[0]])

    # ------------------------------------------------------------------ table & selection
    def _visible_items(self) -> list[VisaImportItem]:
        if self.only_visas.get():
            return [it for it in self.items if it.extracted.is_visa]
        return list(self.items)

    def _item_by_page(self, page: int) -> VisaImportItem | None:
        return next((it for it in self.items if it.page == page), None)

    @staticmethod
    def _match_text(it: VisaImportItem) -> str:
        if it.match_state == "nosheet":
            return "— No sheet"
        hit = it.current_hit
        if hit is None:
            return "✗ Not in candidate list"
        cname = hit.candidate_name or (hit.fields[0][1] if hit.fields else "?")
        if it.match_state == "match":
            tag = "passport" if hit.matched_by == "passport" else f"{hit.score:.0%}"
            return f"✔ {tag}: {cname}"
        return f"⚠ Possible ({hit.score:.0%}): {cname}"

    def _row_dict(self, it: VisaImportItem) -> dict:
        f = it.fields
        return {
            "use": "☑" if it.selected else "☐",
            "page": f"p.{it.page + 1}",
            "name": f.get("name") or "(no name)",
            "nationality": f.get("nationality", ""),
            "passport": f.get("passport_no", ""),
            "issued": f.get("visa_issue", ""),
            "days": f.get("visa_days", ""),
            "candidate": self._match_text(it),
            "tracker": "Update" if it.existing_id else "New",
        }

    def _rebuild_table(self) -> None:
        keep = list(self.table.selection())
        self.table.clear()
        for it in self._visible_items():
            self.table.add(self._row_dict(it), iid=str(it.page), tags=(it.match_state,))
        keep = [i for i in keep if self.table.tree.exists(i)]
        if keep:
            self.table.tree.selection_set(keep)
        self._update_summary()

    def _refresh_row(self, it: VisaImportItem) -> None:
        iid = str(it.page)
        if self.table.tree.exists(iid):
            row = self._row_dict(it)
            vals = [row.get(k, "") for k, *_ in self.table.columns]
            self.table.tree.item(iid, values=vals, tags=(it.match_state,))
            self.table._rows[iid] = (row, (it.match_state,))
        self._update_summary()

    def _update_summary(self) -> None:
        vis = self._visible_items()
        sel = sum(1 for it in self.items if it.selected)
        matched = sum(1 for it in vis if it.match_state == "match")
        possible = sum(1 for it in vis if it.match_state == "possible")
        parts = [f"{sel} of {len(vis)} selected"]
        if any(it.match_state != "nosheet" for it in vis):
            parts.append(f"{matched} matched")
            if possible:
                parts.append(f"{possible} possible (check)")
        self.summary_lbl.configure(text="  ·  ".join(parts))
        self.import_btn.configure(state="normal" if sel > 0 else "disabled")

    def toggle_selected(self) -> None:
        for iid in self.table.selection():
            it = self._item_by_page(int(iid))
            if it is not None:
                it.selected = not it.selected
                self._refresh_row(it)

    def select_matched(self) -> None:
        for it in self._visible_items():
            it.selected = it.match_state == "match"
            self._refresh_row(it)

    def select_all(self) -> None:
        for it in self._visible_items():
            it.selected = True
            self._refresh_row(it)

    def select_none(self) -> None:
        for it in self.items:
            it.selected = False
            self._refresh_row(it)

    # ------------------------------------------------------------------ right pane review & edit
    def _row_selected(self, ids) -> None:
        if not ids:
            self.current_page = None
            return
        it = self._item_by_page(int(ids[0]))
        if it is None:
            return
        self.current_page = it.page
        self.preview.show(self.source, it.page, 0)
        self._loading_editor = True
        try:
            for key, var in self.ed_vars.items():
                var.set(it.fields.get(key, ""))
        finally:
            self._loading_editor = False
        self._render_candidate_box(it)

    def _field_edited(self, key: str) -> None:
        if self._loading_editor or self.current_page is None:
            return
        it = self._item_by_page(self.current_page)
        if it is None:
            return
        it.fields[key] = self.ed_vars[key].get().strip()
        if key == "passport_no":
            twin = self.tool.store.find_passport(it.fields[key]) if it.fields[key] else None
            it.existing_id = twin.id if twin else ""
        self._refresh_row(it)

    def _render_candidate_box(self, it: VisaImportItem) -> None:
        if it.match_state == "nosheet":
            self.cand_status_lbl.configure(
                text=self._sheet_error or "No candidate sheet configured. Set one in Settings > Visa Tracker (or DocPacker).",
                style="Muted.TLabel",
            )
            self.cand_pick_cb.configure(values=[])
            self.cand_pick_var.set("")
            self.cand_detail_lbl.configure(text="")
            return
        if not it.candidate_hits:
            self.cand_status_lbl.configure(
                text=f"✗ Not found in candidate list (searched name “{it.extracted.full_name}” / passport “{it.extracted.passport_no}”).",
                style="Warn.TLabel",
            )
            self.cand_pick_cb.configure(values=[])
            self.cand_pick_var.set("")
            self.cand_detail_lbl.configure(text="Leave unchecked to skip this person, or check 'Use' to import anyway.")
            return
        labels = [
            f"{h.candidate_name or (h.fields[0][1] if h.fields else '?')}  ({h.score:.0%}, {h.matched_by}, row {h.row})"
            for h in it.candidate_hits
        ]
        self.cand_pick_cb.configure(values=labels)
        idx = max(0, min(it.selected_hit_idx, len(labels) - 1))
        self.cand_pick_var.set(labels[idx])
        hit = it.candidate_hits[idx]
        style = "Ok.TLabel" if it.match_state == "match" else "Warn.TLabel"
        prefix = "✔ Matched" if it.match_state == "match" else "⚠ Possible match (please check)"
        self.cand_status_lbl.configure(text=f"{prefix} — row {hit.row} ({hit.score:.0%}, {hit.matched_by})", style=style)
        preview_bits = [f"{k}: {v}" for k, v in hit.fields[:5]]
        self.cand_detail_lbl.configure(text="  ·  ".join(preview_bits))

    def _candidate_hit_picked(self) -> None:
        if self.current_page is None:
            return
        it = self._item_by_page(self.current_page)
        if it is None or not it.candidate_hits:
            return
        vals = list(self.cand_pick_cb.cget("values") or [])
        cur = self.cand_pick_var.get()
        if cur in vals:
            it.selected_hit_idx = vals.index(cur)
            self._render_candidate_box(it)
            self._refresh_row(it)

    def use_candidate_name(self) -> None:
        if self.current_page is None:
            return
        it = self._item_by_page(self.current_page)
        if it is None or it.current_hit is None:
            return
        cname = it.current_hit.candidate_name
        if cname:
            passport_name = it.extracted.full_name
            if passport_name and passport_name.lower() != cname.lower() and "Passport name:" not in it.fields.get("notes", ""):
                prefix = f"Passport name: {passport_name}"
                it.fields["notes"] = (prefix + " | " + it.fields["notes"]).strip(" |")
            self.ed_vars["name"].set(cname)

    def fill_from_candidate(self) -> None:
        if self.current_page is None:
            return
        it = self._item_by_page(self.current_page)
        if it is None or it.current_hit is None:
            return
        fmap = it.current_hit.field_map()
        for key in ("phone", "email", "position", "nationality"):
            if fmap.get(key) and not self.ed_vars[key].get().strip():
                self.ed_vars[key].set(fmap[key])
        if fmap.get("group") and not it.fields.get("group"):
            it.fields["group"] = fmap["group"]

    def view_candidate_row(self) -> None:
        if self.current_page is None:
            return
        it = self._item_by_page(self.current_page)
        if it is None:
            return
        sources = self.tool.candidate_sheet_sources() if hasattr(self.tool, "candidate_sheet_sources") else None
        path, tab, name_col, header_row = self.tool.candidate_sheet_config()
        _vd().show_candidate_info_popup(
            self.win, self.app, it.fields.get("name", ""), path, tab, name_col, header_row,
            passport_no=it.fields.get("passport_no", ""), dob=it.extracted.date_of_birth,
            settings_tool_id=self.tool.id, sources=sources,
        )

    # ------------------------------------------------------------------ confirm import
    def run(self) -> None:
        vd = _vd()
        chosen = [it for it in self.items if it.selected]
        if not chosen:
            vd.info(self.win, "Check at least one visa to import.")
            return
        grp = self.batch_group.get().strip()
        for it in chosen:
            if not it.fields.get("name", "").strip():
                vd.error(self.win, f"Page {it.page + 1} has no name. Enter a name or uncheck it.")
                return
            if grp and not it.fields.get("group", "").strip():
                it.fields["group"] = grp
        attach = bool(self.attach_var.get())
        self.close()
        self.on_done(self.source, chosen, attach)

    def close(self) -> None:
        self.win.destroy()


# --------------------------------------------------------------------------- what kind of file is it?
class KindDialog:
    """A dropped file: is it the visa, the ticket ...?"""

    def __init__(self, tool, filename: str, on_pick: Callable[[str], None]) -> None:
        vd = _vd()
        self.win, frame = vd.modal(tool.frame, "What is this file?", width=460)
        _bind_close(self.win, self.win.destroy)
        ttk.Label(frame, text=filename, style="H3.TLabel", wraplength=420).pack(anchor="w")
        ttk.Label(frame, text="Which document are you adding to this person?", style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        for kind, label in V.DOC_KINDS:
            ttk.Button(
                frame, text=f"{label}" + ("  - choose the page" if kind == "visa" else ""),
                command=lambda k=kind: (self.win.destroy(), on_pick(k)),
            ).pack(fill="x", pady=2)
        ttk.Button(frame, text="Cancel", command=self.win.destroy).pack(anchor="e", pady=(8, 0))
        _grab(self.win)


# --------------------------------------------------------------------------- spreadsheet import
class ImportDialog:
    """Choose which column is which, check the result, import.  on_done(people, mode, problems)."""

    NONE = "(not in the file)"

    def __init__(self, tool, path: str, on_done: Callable[[list[V.Person], str, list[str]], None]) -> None:
        vd = _vd()
        self.tool, self.on_done = tool, on_done
        try:
            self.book = load_book(path)
        except SheetError as exc:
            vd.error(tool.frame, str(exc))
            self.win = None
            return
        self.win, frame = vd.modal(tool.frame, f"Import people - {Path(path).name}", width=760, height=700)
        _bind_close(self.win, self.close)
        self.table = None
        self.people: list[V.Person] = []
        self.problems: list[str] = []

        self._build_header_bar(frame)
        self._build_bottom_bar(frame)
        self._build_mapping_area(frame)
        self._load_sheet()
        _grab(self.win)

    def _build_header_bar(self, frame: ttk.Frame) -> None:
        top = ttk.Frame(frame)
        top.pack(fill="x")
        ttk.Label(top, text="Sheet").pack(side="left")
        self.sheet = tk.StringVar(value=self.book.names[0] if self.book.names else "")
        sb = ttk.Combobox(top, textvariable=self.sheet, values=self.book.names, state="readonly", width=24)
        sb.pack(side="left", padx=6)
        sb.bind("<<ComboboxSelected>>", lambda e: self._load_sheet())
        ttk.Label(top, text="Header row").pack(side="left", padx=(12, 2))
        self.header_row = tk.StringVar(value="1")
        ttk.Spinbox(top, textvariable=self.header_row, from_=1, to=50, width=4).pack(side="left")
        self.header_row.trace_add("write", lambda *_: self._load_sheet(keep_header=True))

    def _build_bottom_bar(self, frame: ttk.Frame) -> None:
        bottom = ttk.Frame(frame)
        bottom.pack(side="bottom", fill="x", pady=(8, 0))
        self.result_lbl = ttk.Label(bottom, text="", style="H3.TLabel")
        self.result_lbl.pack(anchor="w")
        opts = ttk.Frame(bottom)
        opts.pack(fill="x", pady=4)
        ttk.Label(opts, text="If the person already exists (same passport):").pack(side="left")
        self.mode = tk.StringVar(value="skip")
        for value, label in (("skip", "Skip"), ("update", "Update"), ("add", "Add again")):
            ttk.Radiobutton(opts, text=label, value=value, variable=self.mode).pack(side="left", padx=6)
        grp = ttk.Frame(bottom)
        grp.pack(fill="x", pady=2)
        ttk.Label(grp, text="Put everybody into the group (optional):").pack(side="left")
        self.group = tk.StringVar()
        ttk.Entry(grp, textvariable=self.group, width=24).pack(side="left", padx=6)
        row = ttk.Frame(bottom)
        row.pack(fill="x", pady=(8, 0))
        self.import_btn = ttk.Button(row, text="Import", style="Accent.TButton", command=self.run)
        self.import_btn.pack(side="right")
        ttk.Button(row, text="Cancel", command=self.close).pack(side="right", padx=6)
        ttk.Button(row, text="Show problems…", command=self.show_problems).pack(side="left")

    def _build_mapping_area(self, frame: ttk.Frame) -> None:
        ttk.Label(
            frame, text="Match each field to a column of your sheet (done automatically - please check):", style="Muted.TLabel",
        ).pack(anchor="w", pady=(10, 2))
        sc = ScrollFrame(frame)
        sc.pack(fill="both", expand=True)
        self.map_vars: dict[str, tk.StringVar] = {}
        self.map_boxes: dict[str, ttk.Combobox] = {}
        for field_name, label, _ in visa_io.IMPORT_FIELDS[::-1]:          # name first
            r = ttk.Frame(sc.body)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=label + (" *" if field_name == "name" else ""), width=30).pack(side="left")
            var = tk.StringVar()
            cb = ttk.Combobox(r, textvariable=var, state="readonly", width=34)
            cb.pack(side="left")
            var.trace_add("write", lambda *_: self._recount())
            self.map_vars[field_name], self.map_boxes[field_name] = var, cb
        self._custom_cols = []

    def _guess_header_row(self, aoa: list[list]) -> int:
        best, best_n = 0, -1
        for i, row in enumerate(aoa[:10]):
            n = sum(1 for c in row if isinstance(c, str) and c.strip())
            if n > best_n:
                best, best_n = i, n
        return best

    def _load_sheet(self, keep_header: bool = False) -> None:
        aoa = self.book.sheets.get(self.sheet.get(), [])
        if not keep_header:
            self.header_row.set(str(self._guess_header_row(aoa) + 1))
        try:
            hr = max(0, int(self.header_row.get()) - 1)
        except ValueError:
            hr = 0
        self.table = self.book.table(self.sheet.get(), hr)
        headers = [self.NONE] + self.table.headers
        guess = visa_io.guess_mapping(self.table.headers)
        for name, cb in self.map_boxes.items():
            cb.configure(values=headers)
            self.map_vars[name].set(guess.get(name) or self.NONE)
        self._recount()

    def mapping(self) -> dict[str, str]:
        return {k: ("" if v.get() == self.NONE else v.get()) for k, v in self.map_vars.items()}

    def _recount(self) -> None:
        if self.table is None:
            return
        if not self.mapping().get("name"):
            self.people, self.problems = [], []
            self.result_lbl.configure(text="Choose the column that holds the names.", style="Warn.TLabel")
            self.import_btn.configure(state="disabled")
            return
        self.people, self.problems = visa_io.table_to_people(
            self.table.records(), self.mapping(), self.tool.today(), self.tool.date_order(), self.tool.custom_fields(),
        )
        text = f"{len(self.people)} people found"
        if self.problems:
            text += f"  ·  {len(self.problems)} problem(s)"
        self.result_lbl.configure(text=text, style="Warn.TLabel" if self.problems else "Ok.TLabel")
        self.import_btn.configure(state="normal" if self.people else "disabled")

    def show_problems(self) -> None:
        vd = _vd()
        if not self.problems:
            vd.info(self.win, "No problems found.")
            return
        more = f"\n... and {len(self.problems) - 25} more" if len(self.problems) > 25 else ""
        vd.info(self.win, "\n".join(self.problems[:25]) + more, "Problems found")

    def run(self) -> None:
        if not self.people:
            return
        grp = self.group.get().strip()
        if grp:
            for p in self.people:
                p.group = grp
        self.close()
        self.on_done(self.people, self.mode.get(), self.problems)

    def close(self) -> None:
        if self.win is not None:
            self.win.destroy()


# --------------------------------------------------------------------------- message templates
AUTO_CHOICES = [
    ("", "Only when I pick it"), ("check", "Normal check-in"),
    ("ticket", "When the ticket is booked"), ("urgent", "When time is running out"),
]


class TemplateDialog:
    """Edit the message texts.  Placeholders in {braces} are replaced with the person's data."""

    HELP = ("Placeholders: {name} {first_name} {deadline} {days_left} {days_text} {issue_date} {flight_date} "
            "{flight_no} {position} {passport_no} {my_name} {company} {today}  - and your own extra fields, "
            "e.g. {agency}.")

    def __init__(self, tool, on_done: Callable[[], None] | None = None) -> None:
        vd = _vd()
        self.tool, self.on_done = tool, on_done
        self.items: list[dict] = [dict(t) for t in tool.templates()]
        self.win, frame = vd.modal(tool.frame, "Message templates", width=820, height=560)
        _bind_close(self.win, self.close)
        ttk.Label(frame, text=self.HELP, style="Muted.TLabel", wraplength=760, justify="left").pack(anchor="w", pady=(0, 6))
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        left.pack(side="left", fill="y")
        self.listbox = tk.Listbox(left, width=26, height=14, exportselection=False)
        self.listbox.pack(fill="y", expand=True)
        self.listbox.bind("<<ListboxSelect>>", lambda e: self._pick())
        lb = ttk.Frame(left)
        lb.pack(fill="x", pady=4)
        ttk.Button(lb, text="＋ New", style="Tiny.TButton", command=self.add).pack(side="left")
        ttk.Button(lb, text="Delete", style="Tiny.TButton", command=self.delete).pack(side="left", padx=4)
        right = ttk.Frame(body, padding=(10, 0))
        right.pack(side="left", fill="both", expand=True)
        ttk.Label(right, text="Name").pack(anchor="w")
        self.name = tk.StringVar()
        ttk.Entry(right, textvariable=self.name).pack(fill="x")
        ttk.Label(right, text="Use it automatically").pack(anchor="w", pady=(6, 0))
        cb, self._auto_get, self._auto_set = make_choice(right, AUTO_CHOICES, "", width=30)
        cb.pack(anchor="w")
        ttk.Label(right, text="Text").pack(anchor="w", pady=(6, 0))
        self.text = tk.Text(right, height=10, wrap="word")
        style_text(frame, self.text)
        self.text.pack(fill="both", expand=True)
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(8, 0))
        ttk.Button(row, text="Save", style="Accent.TButton", command=self.save).pack(side="right")
        ttk.Button(row, text="Cancel", command=self.close).pack(side="right", padx=6)
        ttk.Button(row, text="Back to the standard texts", command=self.reset).pack(side="left")
        self.current = -1
        self._fill_list()
        if self.items:
            self._show(0)
        _grab(self.win)

    def _fill_list(self) -> None:
        self.listbox.delete(0, "end")
        for t in self.items:
            self.listbox.insert("end", t.get("name", "?"))

    def _store_current(self) -> None:
        if 0 <= self.current < len(self.items):
            self.items[self.current].update(
                name=self.name.get().strip() or "Untitled", auto=self._auto_get(),
                text=self.text.get("1.0", "end").strip(),
            )

    def _show(self, index: int) -> None:
        self.current = index
        t = self.items[index]
        self.name.set(t.get("name", ""))
        self._auto_set(t.get("auto", ""))
        self.text.delete("1.0", "end")
        self.text.insert("1.0", t.get("text", ""))
        self.listbox.selection_set(index)

    def _pick(self) -> None:
        sel = self.listbox.curselection()
        if sel and sel[0] != self.current:
            self._store_current()
            self._fill_list()
            self._show(sel[0])

    def add(self) -> None:
        self._store_current()
        self.items.append({"name": "New template", "auto": "", "text": "Hello {first_name}, "})
        self._fill_list()
        self._show(len(self.items) - 1)

    def delete(self) -> None:
        if 0 <= self.current < len(self.items) and len(self.items) > 1:
            del self.items[self.current]
            self._fill_list()
            self._show(min(self.current, len(self.items) - 1))

    def reset(self) -> None:
        if _vd().confirm(self.win, "Replace all templates by the standard ones?"):
            self.items = [dict(t) for t in visa_io.DEFAULT_TEMPLATES]
            self._fill_list()
            self._show(0)

    def save(self) -> None:
        self._store_current()
        self.tool.put_templates(self.items)
        self.close()
        if self.on_done:
            self.on_done()

    def close(self) -> None:
        self.win.destroy()
