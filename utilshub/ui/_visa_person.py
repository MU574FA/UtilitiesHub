"""Person form and contact follow-up dialogs for Visa Tracker."""
from __future__ import annotations

import copy
import datetime as dt
import tkinter as tk
from tkinter import filedialog, ttk
from typing import Callable

from ..core import visa as V
from ..core.candidate_lookup import Hit
from ..core.textutil import slugify
from ._visa_common import DateField, _bind_close, _grab, _vd, make_choice
from .autocomplete import attach as autocomplete
from .widgets import ScrollFrame, Tooltip, style_text


class PersonDialog:
    """Add or edit one person.  on_save(person) -> True when stored (False keeps the window open)."""

    def __init__(self, tool, person: V.Person | None, on_save: Callable[[V.Person], bool],
                 defaults: dict | None = None) -> None:
        vd = _vd()
        self.tool, self.app, self.on_save = tool, tool.app, on_save
        self.is_new = person is None
        self.person = copy.deepcopy(person) if person else V.Person(**(defaults or {}))
        self.win, frame = vd.modal(tool.frame, "Add person" if self.is_new else f"Edit {person.name}", width=860, height=720)
        self.win.minsize(720, 540)
        _bind_close(self.win, self.close)
        self.win.bind("<Control-Return>", lambda e: self.save())

        self._build_buttons(frame)
        scroll = ScrollFrame(frame)
        scroll.pack(fill="both", expand=True)
        body = scroll.body
        self.vars: dict[str, tk.StringVar] = {}

        self._build_candidate_section(body)
        self._build_visa_section(body)
        self._build_ticket_section(body)
        self._build_notes_section(body, frame)

        scroll.bind_children()
        self._recalc()
        _grab(self.win)

    def _build_buttons(self, frame: ttk.Frame) -> None:
        bar = ttk.Frame(frame)                                  # buttons first, so they are never pushed out of sight
        bar.pack(side="bottom", fill="x", pady=(8, 0))
        self.scan_btn = ttk.Button(bar, text="📷 Fill from passport scan…", command=self.fill_from_passport)
        self.scan_btn.pack(side="left")
        ttk.Button(bar, text="🌍 Detect nationality…", command=self.detect_nationality).pack(side="left", padx=6)
        ttk.Button(bar, text="👤 Candidate info", command=self.show_candidate_info).pack(side="left", padx=6)
        ttk.Button(bar, text="Save  (Ctrl+Enter)", style="Accent.TButton", command=lambda: self.save()).pack(side="right")
        if self.is_new:
            ttk.Button(bar, text="Save & add another", command=lambda: self.save(again=True)).pack(side="right", padx=6)
        ttk.Button(bar, text="Cancel", command=self.close).pack(side="right", padx=6)

    @staticmethod
    def _make_group(body: ttk.Frame, title: str, cols: int = 3) -> ttk.LabelFrame:
        box = ttk.LabelFrame(body, text=title, padding=(8, 4, 8, 6))
        box.pack(fill="x", pady=(0, 8))
        for c in range(cols):
            box.columnconfigure(c, weight=1, uniform=f"grp_{title}")
        return box

    @staticmethod
    def _place(box: ttk.LabelFrame, r: int, c: int, label: str, builder, colspan: int = 1) -> None:
        cell = ttk.Frame(box)
        cell.grid(row=r, column=c, columnspan=colspan, sticky="ew", padx=(0, 10), pady=(0, 4))
        ttk.Label(cell, text=label, style="Muted.TLabel").pack(anchor="w")
        builder(cell)

    def _entry(self, parent, key: str, width: int = 22, value=None) -> tk.StringVar:
        var = tk.StringVar(value=str(getattr(self.person, key) if value is None else value))
        self.vars[key] = var
        e = ttk.Entry(parent, textvariable=var, width=width)
        e.pack(fill="x")
        autocomplete(e, f"visa.{key}")
        return var

    def _build_candidate_section(self, body: ttk.Frame) -> None:
        p, t = self.person, self.tool
        cand_box = self._make_group(body, "Candidate", cols=3)
        self._place(cand_box, 0, 0, "Full name *", lambda c: self._entry(c, "name", 40), colspan=2)

        def group_box(c):
            cb = ttk.Combobox(
                c, textvariable=self.vars.setdefault("group", tk.StringVar(value=p.group)),
                values=t.store.groups(), width=20,
            )
            cb.pack(fill="x")
            autocomplete(cb, "visa.group", extra=t.store.groups)
            Tooltip(cb, "A batch, project or agency - lets you filter and report by group.")

        self._place(cand_box, 0, 2, "Group / batch", group_box)
        self._place(cand_box, 1, 0, "Passport no.", lambda c: self._entry(c, "passport_no", 18))
        self._place(cand_box, 1, 1, "Passport expiry", lambda c: self._date(c, "passport_expiry"), colspan=2)
        self._place(cand_box, 2, 0, "Nationality", lambda c: self._entry(c, "nationality", 18))
        self._place(cand_box, 2, 1, "Phone / WhatsApp", lambda c: self._entry(c, "phone", 20))
        self._place(cand_box, 2, 2, "Position", lambda c: self._entry(c, "position", 20))
        self._place(cand_box, 3, 0, "E-mail", lambda c: self._entry(c, "email", 28), colspan=2)

    def _build_visa_section(self, body: ttk.Frame) -> None:
        p, t = self.person, self.tool
        visa_box = self._make_group(body, "Visa", cols=3)
        self.vars["visa_type"] = tk.StringVar(value=p.visa_type)

        def type_box(c):
            cb = ttk.Combobox(c, textvariable=self.vars["visa_type"], values=[x for x in t.get("visa_types")], width=22)
            cb.pack(fill="x")
            autocomplete(cb, "visa.visa_type")

        self.days_var = tk.StringVar(value=str(p.visa_days or ""))

        def days_box(c):
            row_f = ttk.Frame(c)
            row_f.pack(fill="x")
            ttk.Spinbox(row_f, textvariable=self.days_var, from_=0, to=720, width=7).pack(side="left")
            ttk.Label(row_f, text=f"days (empty = {t.policy().default_days})", style="Muted.TLabel").pack(side="left", padx=6)

        self._place(visa_box, 0, 0, "Visa no.", lambda c: self._entry(c, "visa_no", 20))
        self._place(visa_box, 0, 1, "Visa type", type_box)
        self._place(visa_box, 0, 2, "Entry window", days_box)
        self._place(visa_box, 1, 0, "Issue date", lambda c: self._date(c, "visa_issue", recalc=True), colspan=2)
        self._place(visa_box, 2, 0, "Fixed last entry (optional)", lambda c: self._date(c, "visa_deadline", recalc=True), colspan=2)
        self.days_var.trace_add("write", lambda *_: self._recalc())

        dl_frame = ttk.Frame(visa_box)
        dl_frame.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        self.deadline_lbl = ttk.Label(dl_frame, text="", style="H3.TLabel")
        self.deadline_lbl.pack(anchor="w")
        ttk.Label(
            dl_frame,
            text="Fill the issue date and the deadline is worked out for you. Only use 'Fixed last entry' "
                 "when the visa shows an exact last day.",
            style="Muted.TLabel", wraplength=760, justify="left",
        ).pack(anchor="w")

    def _build_ticket_section(self, body: ttk.Frame) -> None:
        p = self.person
        ticket_box_grp = self._make_group(body, "Ticket", cols=3)
        ticket_cb_holder: dict = {}

        def ticket_box(c):
            cbx, get, _put = make_choice(c, V.TICKET_STATES, p.ticket_status, width=22)
            cbx.pack(fill="x")
            ticket_cb_holder["get"] = get

        self._place(ticket_box_grp, 0, 0, "Ticket status", ticket_box)
        self._place(ticket_box_grp, 0, 1, "Flight no.", lambda c: self._entry(c, "flight_no", 20))
        self._place(ticket_box_grp, 1, 0, "Flight date", lambda c: self._date(c, "flight_date"), colspan=2)
        self._ticket_get = lambda: ticket_cb_holder["get"]()

    def _build_notes_section(self, body: ttk.Frame, frame: ttk.Frame) -> None:
        p, t = self.person, self.tool
        notes_box = self._make_group(body, "Notes & Extra Fields", cols=3)
        self.extra_vars: dict[str, tk.StringVar] = {}
        custom = t.custom_fields()
        for n, label in enumerate(custom):
            var = tk.StringVar(value=str(p.extra.get(label, "")))
            self.extra_vars[label] = var
            r, c = divmod(n, 3)
            self._place(
                notes_box, r, c, label,
                lambda cell, v=var, l=label: autocomplete(
                    self._pack_fill(ttk.Entry(cell, textvariable=v)), f"visa.custom.{slugify(l)}",
                ),
            )
        note_row = (len(custom) + 2) // 3 if custom else 0
        nf = ttk.Frame(notes_box)
        nf.grid(row=note_row, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        ttk.Label(nf, text="Notes", style="Muted.TLabel").pack(anchor="w")
        self.notes = tk.Text(nf, height=4, wrap="word")
        style_text(frame, self.notes)
        self.notes.insert("1.0", p.notes)
        self.notes.pack(fill="x", pady=(2, 0))
        autocomplete(self.notes, "visa.notes")

    # ------------------------------------------------------------------ pieces
    @staticmethod
    def _pack_fill(widget):
        widget.pack(fill="x")
        return widget

    def _date(self, parent, key: str, recalc: bool = False) -> DateField:
        field_ = DateField(parent, self.tool, getattr(self.person, key), on_change=self._recalc if recalc else None)
        field_.pack(anchor="w")
        setattr(self, f"date_{key}", field_)
        return field_

    def _collect(self) -> tuple[V.Person, list[str]]:
        p, errors = copy.deepcopy(self.person), []
        for key, var in self.vars.items():
            setattr(p, key, var.get().strip())
        if not p.name:
            errors.append("Enter the name.")
        for key, label in (
            ("passport_expiry", "Passport expiry"), ("visa_issue", "Issue date"),
            ("visa_deadline", "Fixed last entry date"), ("flight_date", "Flight date"),
        ):
            f = getattr(self, f"date_{key}")
            if not f.valid():
                errors.append(f"{label}: '{f.text()}' is not a date. Try 15/11/2026, 15 Nov 2026 or +30.")
            setattr(p, key, f.iso())
        raw = self.days_var.get().strip()
        try:
            p.visa_days = int(raw) if raw else 0
        except ValueError:
            errors.append("Entry window: enter a number of days (or leave it empty).")
        p.ticket_status = self._ticket_get() or "none"
        p.notes = self.notes.get("1.0", "end").strip()
        p.extra = {k: v.get().strip() for k, v in self.extra_vars.items() if v.get().strip()} | \
                  {k: v for k, v in self.person.extra.items() if k not in self.extra_vars}
        return p, errors

    def _recalc(self) -> None:
        if not hasattr(self, "deadline_lbl") or not hasattr(self, "date_visa_deadline"):
            return
        p, _ = self._collect()
        pol, today = self.tool.policy(), self.tool.today()
        dl = V.deadline_of(p, pol)
        if dl is None:
            self.deadline_lbl.configure(text="Deadline: enter the issue date", style="Muted.TLabel")
            return
        n = (dl - today).days
        style = "Err.TLabel" if n < 0 or n <= pol.critical else "Warn.TLabel" if n <= pol.urgent else "Ok.TLabel"
        self.deadline_lbl.configure(
            text=f"Deadline: {self.tool.fmt(dl)}  ·  "
                 f"{V.human_days(n) + ' left' if n >= 0 else 'passed ' + V.human_days(n)}",
            style=style,
        )

    # ------------------------------------------------------------------ actions
    def show_candidate_info(self) -> None:
        sources = self.tool.candidate_sheet_sources() if hasattr(self.tool, "candidate_sheet_sources") else None
        path, tab, name_col, header_row = self.tool.candidate_sheet_config()

        def apply_hit(hit: Hit) -> None:
            fmap = hit.field_map()
            filled = []
            for key in ("name", "passport_no", "nationality", "phone", "email", "position", "group"):
                val = fmap.get(key, "")
                if val and key in self.vars and not self.vars[key].get().strip():
                    self.vars[key].set(val)
                    filled.append(key.replace("_", " "))
            if filled:
                self.app.notify("Filled from candidate sheet: " + ", ".join(filled), "ok")

        _vd().show_candidate_info_popup(
            self.win, self.app, self.vars["name"].get().strip(), path, tab, name_col, header_row,
            passport_no=self.vars["passport_no"].get().strip(), settings_tool_id=self.tool.id, on_apply=apply_hit,
            sources=sources,
        )

    def fill_from_passport(self) -> None:
        from ..core import ocr
        from ..core.mrz import passport_summary
        from ..core.nationality import normalize_nationality
        from ..core.readers import ReadOptions, read_document, supported_extensions
        vd = _vd()
        exts = " ".join(f"*{e}" for e in supported_extensions())
        path = filedialog.askopenfilename(
            title="Passport scan or photo", initialdir=self.tool.input_dir(),
            filetypes=[("Images & PDFs", exts), ("All", "*.*")], parent=self.win,
        )
        if not path:
            return
        cfg = ocr.OcrConfig.from_settings(self.app.settings)
        cfg.mrz = True
        months = self.tool.policy().min_passport_months

        def work(_job):
            doc = read_document(path, cfg, ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=True, deskew=cfg.deskew))
            return passport_summary(doc.text, months), doc.error

        def done(result):
            rec, err = result
            if not self.win.winfo_exists():
                return
            filled = []
            full = (rec.get("full") or "").strip().title()
            if full and not self.vars["name"].get().strip():
                self.vars["name"].set(full)
                filled.append("name")
            nat = rec.get("nationality") or normalize_nationality(rec.get("country") or "")
            for key, val in (("passport_no", rec.get("number")), ("nationality", nat)):
                if val and not self.vars[key].get().strip():
                    self.vars[key].set(val)
                    filled.append(key.replace("_", " "))
            if rec.get("expiry") and not self.date_passport_expiry.text():
                self.date_passport_expiry.set(rec["expiry"])
                filled.append("passport expiry")
            if filled:
                self.app.notify("Read from the passport: " + ", ".join(filled) + ". Please check them.", "ok")
            else:
                vd.info(self.win, "Nothing could be read from that file." + (f"\n\n{err}" if err else
                                                                              "\nTry a sharper scan of the photo page."))

        self.app.jobs.submit(
            work, "Reading passport", tool=self.tool.id, on_done=done,
            on_error=lambda m: vd.error(self.win, f"Reading failed: {m}"), serial_key="visa.passport",
        )

    def detect_nationality(self) -> None:
        """Detect nationality from stored docs / candidate sheet, or prompt for a passport/visa/CV file."""
        from ..core import ocr
        from ..core.nationality import detect_nationality_detailed
        from ..core.readers import ReadOptions, read_document, supported_extensions
        vd = _vd()

        cfg = ocr.OcrConfig.from_settings(self.app.settings)
        cfg.mrz = True
        sources = self.tool.candidate_sheet_sources() if hasattr(self.tool, "candidate_sheet_sources") else []

        if not self.is_new or self.vars["name"].get().strip() or self.vars["passport_no"].get().strip():
            probe = copy.deepcopy(self.person)
            probe.name = self.vars["name"].get().strip()
            probe.passport_no = self.vars["passport_no"].get().strip()
            probe.notes = self.notes.get("1.0", "end").strip()
            res = V.detect_person_nationality(probe, self.tool.store, ocr_cfg=cfg, sheet_sources=sources)
            if res["nationality"]:
                self.vars["nationality"].set(res["nationality"])
                self.app.notify(f"Detected nationality: {res['nationality']} ({res['source']})", "ok")
                return

        exts = " ".join(f"*{e}" for e in supported_extensions())
        path = filedialog.askopenfilename(
            title="Choose passport, visa, or CV file", initialdir=self.tool.input_dir(),
            filetypes=[("Documents & Images", exts), ("All", "*.*")], parent=self.win,
        )
        if not path:
            return

        def work(_job):
            doc = read_document(path, cfg, ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=True, deskew=cfg.deskew))
            return detect_nationality_detailed(doc.text, include_weak=True), doc.error

        def done(result):
            det, err = result
            if not self.win.winfo_exists():
                return
            if det["nationality"]:
                self.vars["nationality"].set(det["nationality"])
                self.app.notify(f"Detected nationality: {det['nationality']} ({det['source']})", "ok")
            else:
                vd.info(self.win, "No nationality could be detected from that file." + (f"\n\n{err}" if err else ""))

        self.app.jobs.submit(
            work, "Detecting nationality", tool=self.tool.id, on_done=done,
            on_error=lambda m: vd.error(self.win, f"Detection failed: {m}"), serial_key="visa.nat",
        )

    def save(self, again: bool = False) -> None:
        vd = _vd()
        p, errors = self._collect()
        if not errors:
            dl, issued = V.to_date(p.visa_deadline), V.to_date(p.visa_issue)
            if dl and issued and dl < issued:
                errors.append("The last entry date is before the issue date.")
        if errors:
            vd.error(self.win, "\n".join(errors))
            return
        twin = self.tool.store.find_passport(p.passport_no)
        if twin is not None and twin.id != p.id and p.passport_no.strip() and \
                (self.is_new or p.passport_no.strip() != self.person.passport_no.strip()):
            if not vd.confirm(self.win, f"{twin.name} already has this passport number ({p.passport_no}).\n\nSave anyway?"):
                return
        if not self.on_save(p):
            return
        if again:
            self.person = V.Person(
                group=p.group, visa_type=p.visa_type, position=p.position, visa_days=p.visa_days, nationality=p.nationality,
            )
            for key, var in self.vars.items():
                var.set(getattr(self.person, key, ""))
            for key in ("passport_expiry", "visa_issue", "visa_deadline", "flight_date"):
                getattr(self, f"date_{key}").set(None)
            self.days_var.set(str(self.person.visa_days or ""))
            self.notes.delete("1.0", "end")
            for var in self.extra_vars.values():
                var.set("")
            self.is_new = True
            self._recalc()
            self.app.notify(f"Saved {p.name}. Next person:", "ok")
        else:
            self.close()

    def close(self) -> None:
        self.win.destroy()


# --------------------------------------------------------------------------- contact log
class FollowupDialog:
    """Write a contact into the log of one or several people."""

    def __init__(self, tool, ids: list[str], on_done: Callable[[], None] | None = None,
                 channel: str = "call", outcome: str = "reached") -> None:
        vd = _vd()
        self.tool, self.ids, self.on_done = tool, ids, on_done
        names = [tool.store.get(i).name for i in ids if tool.store.get(i)]
        title = f"Log contact - {names[0]}" if len(names) == 1 else f"Log contact - {len(names)} people"
        self.win, frame = vd.modal(tool.frame, title, width=560)
        _bind_close(self.win, self.close)
        self.win.bind("<Control-Return>", lambda e: self.save())
        if len(names) > 1:
            ttk.Label(
                frame, text=", ".join(names[:6]) + (" ..." if len(names) > 6 else ""),
                style="Muted.TLabel", wraplength=500, justify="left",
            ).pack(anchor="w", pady=(0, 6))
        grid = ttk.Frame(frame)
        grid.pack(fill="x")
        contact_channels = [c for c in V.CHANNELS]
        ttk.Label(grid, text="How").grid(row=0, column=0, sticky="w", pady=4)
        cb, self._ch_get, self._ch_set = make_choice(grid, contact_channels, channel, width=26)
        cb.grid(row=0, column=1, sticky="w")
        ttk.Label(grid, text="Result").grid(row=1, column=0, sticky="w", pady=4)
        cb2, self._out_get, self._out_set = make_choice(grid, V.OUTCOMES, outcome, width=26)
        cb2.grid(row=1, column=1, sticky="w")
        ttk.Label(grid, text="Date").grid(row=2, column=0, sticky="w", pady=4)
        self.when = DateField(grid, tool, tool.today())
        self.when.grid(row=2, column=1, sticky="w")
        ttk.Label(grid, text="Next reminder").grid(row=3, column=0, sticky="w", pady=4)
        nxt = ttk.Frame(grid)
        nxt.grid(row=3, column=1, sticky="w")
        self.next = DateField(nxt, tool, None, today_button=False, on_change=self._hint)
        self.next.pack(side="left")
        for label, days in (("+1d", 1), ("+3d", 3), ("+1w", 7)):
            ttk.Button(
                nxt, text=label, style="Tiny.TButton",
                command=lambda n=days: self.next.set(tool.today() + dt.timedelta(days=n)),
            ).pack(side="left", padx=1)
        self.auto_lbl = ttk.Label(frame, text="", style="Muted.TLabel", wraplength=500, justify="left")
        self.auto_lbl.pack(anchor="w")
        ttk.Label(frame, text="What was said").pack(anchor="w", pady=(8, 2))
        self.note = tk.Text(frame, height=5, width=60, wrap="word")
        style_text(frame, self.note)
        self.note.pack(fill="x")
        autocomplete(self.note, "visa.log_note")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="Save  (Ctrl+Enter)", style="Accent.TButton", command=self.save).pack(side="right")
        ttk.Button(row, text="Cancel", command=self.close).pack(side="right", padx=6)
        self._hint()
        _grab(self.win)

    def _hint(self) -> None:
        if self.next.text():
            self.auto_lbl.configure(text="")
        else:
            self.auto_lbl.configure(text="Empty = the next reminder follows your schedule (Settings > Visa Tracker).")

    def save(self) -> None:
        vd = _vd()
        if not self.when.valid() or not self.next.valid():
            vd.error(self.win, "One of the dates is not a date. Try 15/11/2026, 15 Nov 2026 or +3.")
            return
        day = self.when.get_date() or self.tool.today()
        stamp = dt.datetime.now() if day == self.tool.today() else dt.datetime.combine(day, dt.time(12, 0))
        n = self.tool.store.log_followup(
            self.ids, self._ch_get() or "call", self._out_get(), self.note.get("1.0", "end").strip(),
            self.tool.my_name(), stamp, self.next.get_date(),
        )
        self.close()
        if self.on_done:
            self.on_done()
        self.tool.app.notify(f"Logged for {n} person(s). Ctrl+Z undoes it.", "ok")

    def close(self) -> None:
        self.win.destroy()
