"""Tk-free Visa Tracker controller & REST routes."""
from __future__ import annotations

import copy
import datetime as dt
import logging
import threading
from pathlib import Path
from typing import Any

from ...core import ocr as ocr_core
from ...core import visa as V
from ...core import visa_files, visa_io
from ...core.candidate_lookup import (
    Hit,
    SheetSource,
    match_candidate_in_sources,
    match_status,
    parse_multi_values,
    resolve_tool_sheet_sources,
)
from ...core.mrz import passport_summary
from ...core.nationality import detect_nationality_detailed, normalize_nationality
from ...core.readers import ReadOptions, read_document
from ...core.render import PreviewUnavailable
from ...core.settings import data_dir
from ...core.sheets import SheetError, load_book, write_csv, write_xlsx
from ..fs_api import validate_safe_path
from . import extract_request_paths

log = logging.getLogger(__name__)

# key, heading, width, anchor (mirrored from utilshub/tools/visa_tracker.py)
COLUMNS: list[tuple[str, str, int, str]] = [
    ("lvl", "●", 36, "center"),
    ("name", "Name", 170, "w"),
    ("nationality", "Nationality", 110, "w"),
    ("days", "Days left", 70, "e"),
    ("deadline", "Deadline", 95, "w"),
    ("todo", "To do", 190, "w"),
    ("ticket", "Ticket", 120, "w"),
    ("flight", "Flight", 90, "w"),
    ("last", "Last contact", 100, "w"),
    ("next", "Next follow-up", 105, "w"),
    ("phone", "Phone", 115, "w"),
    ("passport", "Passport", 100, "w"),
    ("position", "Position", 110, "w"),
    ("group", "Group", 90, "w"),
    ("issued", "Visa issued", 95, "w"),
    ("status", "Status", 120, "w"),
]
DEFAULT_COLUMNS = ["lvl", "name", "nationality", "days", "deadline", "todo", "ticket", "last", "next", "phone"]
CHIPS: dict[str, str] = {
    "active": "Waiting",
    "todo": "📞 To do today",
    "overdue": "🔴 Overdue",
    "d7": "🔴 Critical",
    "d14": "🟠 Urgent",
    "d30": "🟡 Soon",
    "noticket": "🎫 No ticket",
    "closed": "📁 Closed",
    "all": "Everyone",
}
ALL_GROUPS = "All groups"
ALL_NATIONALITIES = "All nationalities"
AUTO_CHOICES = [
    ("", "Only when I pick it"),
    ("check", "Normal check-in"),
    ("ticket", "When the ticket is booked"),
    ("urgent", "When time is running out"),
]


def _serialize_hit(h: Hit) -> dict[str, Any]:
    return {
        "score": h.score,
        "percent": int(round(h.score * 100)),
        "row": h.row,
        "candidate_name": h.candidate_name,
        "matched_by": h.matched_by,
        "matched_column": h.matched_column,
        "source_path": h.source_path,
        "source_label": h.source_label,
        "sheet": h.sheet,
        "fields": [[k, v] for k, v in h.fields],
        "field_map": h.field_map(),
    }


class VisaController:
    """Headless web controller for Visa Tracker."""

    id = "visa"
    title = "Visa Tracker"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.settings = ctx.settings
        self._lock = threading.RLock()
        self.store: V.Store | None = None
        self.store_error = ""
        self.today = dt.date.today
        self.pending_files: list[str] = list(ctx.pending_files.pop("visa", []) or [])
        self.selected_id: str = ""
        self._unsub = self.settings.subscribe("visa.", self._on_setting_changed)

    # ------------------------------------------------------------------ config & store
    def policy(self) -> V.Policy:
        return V.Policy.from_settings(self.settings)

    def date_format(self) -> str:
        return str(self.settings.get("visa.date_format", "") or "")

    def fmt(self, d: dt.date | None) -> str:
        return visa_io.fmt(d, self.date_format())

    def date_order(self) -> str:
        return "mdy" if self.date_format() == "%m/%d/%Y" else "dmy"

    def relative(self, d: dt.date) -> str:
        n = (d - self.today()).days
        if n == 0:
            return "today"
        if n > 0:
            return f"in {n} day{'s' if n != 1 else ''}"
        return f"{-n} day{'s' if n != -1 else ''} ago"

    def custom_fields(self) -> list[str]:
        return [str(x).strip() for x in (self.settings.get("visa.custom_fields") or []) if str(x).strip()]

    def my_name(self) -> str:
        return str(self.settings.get("visa.my_name", "") or "").strip()

    def company(self) -> str:
        return str(self.settings.get("visa.company", "") or "").strip()

    def folder(self) -> Path:
        custom = str(self.settings.get("visa.data_folder", "") or "").strip().strip('"')
        return Path(custom) if custom else data_dir() / "visa_tracker"

    def output_dir(self) -> Path | None:
        raw = str(self.settings.get("visa.output_folder", "") or "").strip()
        if raw and Path(raw).is_dir():
            return Path(raw)
        return None

    def templates(self) -> list[dict]:
        raw = self.settings.get("visastate.templates")
        good = [t for t in raw if isinstance(t, dict) and t.get("text")] if isinstance(raw, list) else []
        return good or [dict(t) for t in visa_io.DEFAULT_TEMPLATES]

    def put_templates(self, items: list[dict]) -> None:
        self.settings.set("visastate.templates", items)

    def candidate_sheet_sources(self) -> list[SheetSource]:
        return resolve_tool_sheet_sources(
            self.settings,
            "visa",
            col_key="info_name_column",
            own_label="Visa Tracker sheet",
            fallback_chain=[
                ("docpacker", "info_name_column", "DocPacker sheet"),
                ("candidate_lookup", "info_name_column", "Candidate Lookup sheet"),
            ],
        )

    def ensure_store(self) -> V.Store | None:
        with self._lock:
            if self.store is None and not self.store_error:
                try:
                    keep = max(1, self.settings.get_int("visa.backups_keep", 14))
                    st = V.Store(self.folder(), keep)
                    st.on_change(self._on_store_changed)
                    self.store = st
                    if st.warning:
                        self.ctx.log(st.warning, "warn", tool=self.id)
                except OSError as exc:
                    self.store_error = f"The visa data folder cannot be opened ({self.folder()}): {exc}"
                    self.ctx.log(self.store_error, "error", tool=self.id)
            elif self.store is not None:
                self.store.refresh()
            return self.store

    def _on_setting_changed(self, key: str, _value: Any) -> None:
        if key == "visa.data_folder":
            with self._lock:
                self.store = None
                self.store_error = ""
        self.ctx.refresh_badges()
        self.ctx.events.publish("tool_update", {"tool": self.id, "event": "settings", "payload": {"key": key}})

    def _on_store_changed(self) -> None:
        self.ctx.refresh_badges()
        self.ctx.events.publish("tool_update", {"tool": self.id, "event": "changed", "payload": self.stats()})

    # ------------------------------------------------------------------ shell hooks
    def badge(self) -> str:
        if not self.settings.get_bool("visa.badge", True):
            return ""
        st = self.ensure_store()
        if st is None:
            return ""
        n = V.counts(st.all(), self.today(), self.policy()).get("todo", 0)
        return str(n) if n else ""

    def stats(self) -> dict[str, Any]:
        st = self.ensure_store()
        if st is None:
            return {}
        c = V.counts(st.all(), self.today(), self.policy())
        out: dict[str, Any] = {"Waiting": c["active"], "To do today": c["todo"]}
        if c["overdue"] + c["d7"]:
            out["Critical"] = c["overdue"] + c["d7"]
        return out

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        if select_id:
            self.selected_id = select_id
        for p in paths:
            sp = str(p).strip()
            if sp and sp not in self.pending_files:
                self.pending_files.append(sp)
        self.ctx.events.publish(
            "tool_update",
            {
                "tool": self.id,
                "event": "accept_files",
                "payload": {"paths": list(paths), "select_id": select_id},
            },
        )

    def commands(self) -> list[dict[str, Any]]:
        t = self.title
        return [
            {"id": "visa.todo", "title": f"{t}: show who to contact today", "group": t, "keywords": "follow up", "shortcut": ""},
            {"id": "visa.critical", "title": f"{t}: show critical visas", "group": t, "keywords": "urgent expiring", "shortcut": ""},
            {"id": "visa.detect_nationality", "title": f"{t}: detect missing nationalities", "group": t, "keywords": "nationality country passport", "shortcut": ""},
            {"id": "visa.undo", "title": f"{t}: undo the last change", "group": t, "keywords": "undo", "shortcut": "Ctrl+Z"},
            {"id": "visa.redo", "title": f"{t}: redo the last change", "group": t, "keywords": "redo", "shortcut": "Ctrl+Y"},
        ]

    def run_command(self, cmd_id: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if cmd_id == "visa.todo":
            self.settings.set("visastate.filter", "todo")
            return {"navigate": {"tool": self.id, "tab": "", "select_id": ""}}
        if cmd_id == "visa.critical":
            self.settings.set("visastate.filter", "d7")
            return {"navigate": {"tool": self.id, "tab": "", "select_id": ""}}
        if cmd_id == "visa.detect_nationality":
            return self.detect_nationalities(missing_only=True, apply=True)
        if cmd_id == "visa.undo":
            st = self.ensure_store()
            label = st.undo() if st else ""
            return {"undone": label}
        if cmd_id == "visa.redo":
            st = self.ensure_store()
            label = st.redo() if st else ""
            return {"redone": label}
        return None

    def on_close(self) -> None:
        try:
            self._unsub()
        except Exception:
            pass

    # ------------------------------------------------------------------ serialization
    def _serialize_person(
        self, p: V.Person, today: dt.date, pol: V.Policy, st: V.Store, req=None
    ) -> dict[str, Any]:
        lvl = V.level_of(p, today, pol)
        n = V.days_left(p, today, pol)
        dl = V.deadline_of(p, pol)
        due = V.next_due(p, today, pol)
        last = V.last_contact(p)

        if due is None:
            nxt_txt = ""
        elif due < today:
            nxt_txt = f"{(today - due).days} d late"
        elif due == today:
            nxt_txt = "today"
        else:
            nxt_txt = self.fmt(due)

        if last:
            k = (today - last.date()).days
            lc_txt = "today" if k == 0 else f"{k} day{'s' if k != 1 else ''} ago"
        elif p.status == "active":
            lc_txt = "never"
        else:
            lc_txt = ""

        if p.status == "active":
            urgency_text = (
                "No visa date"
                if n is None
                else (f"{V.human_days(n)} left" if n >= 0 else f"Expired {V.human_days(n)}")
            )
        else:
            urgency_text = visa_io.label_of(V.STATUSES, p.status) + (
                f" on {self.fmt(V.to_date(p.arrived_on))}" if p.arrived_on else ""
            )

        deadline_window = ""
        if dl:
            deadline_window = (
                "fixed date"
                if p.visa_deadline
                else f"issued {self.fmt(V.to_date(p.visa_issue))} + {p.visa_days or pol.default_days} days"
            )

        todos = V.todo(p, today, pol)
        issues_list = [{"level": iss.level, "text": iss.text} for iss in V.issues(p, today, pol)]

        row = {
            "lvl": V.LEVEL_ICON.get(lvl, ""),
            "name": p.name,
            "nationality": p.nationality,
            "days": "" if (n is None or p.status != "active") else n,
            "deadline": self.fmt(dl),
            "todo": "; ".join(todos),
            "ticket": visa_io.label_of(V.TICKET_STATES, p.ticket_status),
            "flight": self.fmt(V.to_date(p.flight_date)),
            "last": lc_txt,
            "next": nxt_txt,
            "phone": p.phone,
            "passport": p.passport_no,
            "position": p.position,
            "group": p.group,
            "issued": self.fmt(V.to_date(p.visa_issue)),
            "status": visa_io.label_of(V.STATUSES, p.status),
        }

        followups_out = []
        for f in sorted(p.followups, key=lambda x: str(x.get("when")), reverse=True):
            try:
                when_fmt = dt.datetime.fromisoformat(str(f.get("when"))).strftime("%d-%b-%Y %H:%M")
            except ValueError:
                when_fmt = str(f.get("when"))
            ch = f.get("channel", "")
            ch_lbl = "System" if ch == "system" else visa_io.label_of(V.CHANNELS, ch)
            followups_out.append({
                "id": str(f.get("id", "")),
                "when": str(f.get("when", "")),
                "when_fmt": when_fmt,
                "channel": ch,
                "channel_label": ch_lbl,
                "outcome": f.get("outcome", ""),
                "outcome_label": visa_io.label_of(V.OUTCOMES, f.get("outcome", "")),
                "by": f.get("by", ""),
                "note": f.get("note", ""),
            })

        docs_out = []
        for d in p.docs:
            doc_path = st.doc_path(d)
            exists = doc_path.is_file()
            docs_out.append({
                "id": str(d.get("id", "")),
                "kind": d.get("kind", ""),
                "kind_label": visa_io.label_of(V.DOC_KINDS, d.get("kind", "")),
                "name": d.get("name", ""),
                "file": d.get("file", ""),
                "path": str(doc_path),
                "exists": exists,
                "download_url": req.download_url(doc_path, inline=True) if (req and exists) else "",
                "source": d.get("source", ""),
                "pages": list(d.get("pages") or []),
                "added": str(d.get("added", "")),
            })

        return {
            "id": p.id,
            "name": p.name,
            "passport_no": p.passport_no,
            "passport_expiry": p.passport_expiry,
            "passport_expiry_fmt": self.fmt(V.to_date(p.passport_expiry)),
            "nationality": p.nationality,
            "phone": p.phone,
            "email": p.email,
            "position": p.position,
            "group": p.group,
            "visa_no": p.visa_no,
            "visa_type": p.visa_type,
            "visa_issue": p.visa_issue,
            "visa_issue_fmt": self.fmt(V.to_date(p.visa_issue)),
            "visa_days": p.visa_days,
            "visa_deadline": p.visa_deadline,
            "visa_deadline_fmt": self.fmt(V.to_date(p.visa_deadline)),
            "ticket_status": p.ticket_status,
            "ticket_label": visa_io.label_of(V.TICKET_STATES, p.ticket_status),
            "flight_date": p.flight_date,
            "flight_date_fmt": self.fmt(V.to_date(p.flight_date)),
            "flight_no": p.flight_no,
            "status": p.status,
            "status_label": visa_io.label_of(V.STATUSES, p.status),
            "arrived_on": p.arrived_on,
            "arrived_on_fmt": self.fmt(V.to_date(p.arrived_on)),
            "next_followup": p.next_followup,
            "next_followup_fmt": self.fmt(V.to_date(p.next_followup)),
            "notes": p.notes,
            "extra": dict(p.extra),
            "added_on": p.added_on,
            "added_on_fmt": self.fmt(V.to_date(p.added_on)),
            "updated_on": p.updated_on,
            "level": lvl,
            "level_label": V.LEVEL_LABEL.get(lvl, ""),
            "level_icon": V.LEVEL_ICON.get(lvl, ""),
            "days_left": n,
            "human_days": V.human_days(n),
            "urgency_text": urgency_text,
            "deadline": V.iso(dl),
            "deadline_fmt": self.fmt(dl),
            "deadline_window": deadline_window,
            "next_due": V.iso(due),
            "next_due_text": nxt_txt,
            "last_contact": last.isoformat(timespec="seconds") if last else "",
            "last_contact_text": lc_txt,
            "todo": todos,
            "issues": issues_list,
            "followups": followups_out,
            "docs": docs_out,
            "row": row,
        }

    def detect_nationalities(
        self,
        *,
        ids: list[str] | None = None,
        missing_only: bool = False,
        overwrite: bool = False,
        apply: bool = True,
    ) -> dict[str, Any]:
        st = self.ensure_store()
        if st is None:
            return {"checked": 0, "updated": 0, "results": []}
        if ids:
            targets = [st.get(str(i)) for i in ids if st.get(str(i)) is not None]
        elif missing_only:
            targets = [p for p in st.all() if not p.nationality.strip()]
        else:
            targets = st.all()

        cfg = ocr_core.OcrConfig.from_settings(self.settings)
        sources = self.candidate_sheet_sources()
        results: list[dict[str, Any]] = []
        updates: dict[str, str] = {}

        for p in targets:
            if not overwrite and p.nationality.strip() and not (ids and not missing_only):
                continue
            det = V.detect_person_nationality(p, st, ocr_cfg=cfg, sheet_sources=sources)
            nat = det["nationality"]
            will_update = bool(nat and (overwrite or not p.nationality.strip()))
            if will_update:
                updates[p.id] = nat
            results.append({
                "id": p.id,
                "name": p.name,
                "nationality": nat,
                "source": det["source"],
                "confidence": det["confidence"],
                "candidates": det["candidates"],
                "updated": bool(apply and will_update),
            })

        if apply and updates:
            def _apply(person: V.Person) -> None:
                if person.id in updates:
                    person.nationality = updates[person.id]

            st.edit_many(list(updates.keys()), _apply, "Detect nationalities")

        return {
            "checked": len(targets),
            "updated": len(updates) if apply else 0,
            "results": results,
        }

    def state(
        self,
        *,
        filter_key: str = "",
        group: str = "",
        nationality: str = "",
        query: str = "",
        select_id: str = "",
        save_filter: bool = False,
        req=None,
    ) -> dict[str, Any]:
        st = self.ensure_store()
        pol = self.policy()
        today = self.today()
        flt = (filter_key or self.settings.get("visastate.filter") or "active").strip()
        if flt not in CHIPS:
            flt = "active"
        if save_filter:
            self.settings.set("visastate.filter", flt)

        cols_cfg = list(self.settings.get("visastate.columns") or DEFAULT_COLUMNS)
        valid_col_keys = {k for k, *_ in COLUMNS}
        columns = [c for c in cols_cfg if c in valid_col_keys] or list(DEFAULT_COLUMNS)

        if st is None:
            return {
                "store_error": self.store_error,
                "store_warning": "",
                "data_folder": str(self.folder()),
                "filter": flt,
                "chips": [{"id": k, "label": lbl, "count": 0} for k, lbl in CHIPS.items()],
                "counts": {k: 0 for k in CHIPS},
                "group": ALL_GROUPS,
                "groups": [ALL_GROUPS],
                "nationality": ALL_NATIONALITIES,
                "nationalities": [ALL_NATIONALITIES],
                "columns": columns,
                "all_columns": [{"key": k, "heading": h, "width": w, "anchor": a} for k, h, w, a in COLUMNS],
                "people": [],
                "selected_id": "",
                "summary": {"text": self.store_error, "active": 0, "todo": 0, "critical": 0, "total": 0},
                "can_undo": "",
                "can_redo": "",
                "pending_files": list(self.pending_files),
            }

        people = st.all()
        counts = V.counts(people, today, pol)
        groups = [ALL_GROUPS] + st.groups()
        grp = group.strip() or ALL_GROUPS
        if grp not in groups:
            grp = ALL_GROUPS
        nationalities = [ALL_NATIONALITIES] + st.nationalities()
        nat_val = nationality.strip() or ALL_NATIONALITIES
        if nat_val not in nationalities:
            nat_val = ALL_NATIONALITIES

        q_low = query.strip().casefold()
        shown = [
            p
            for p in people
            if V.matches_filter(p, flt, today, pol)
            and (grp == ALL_GROUPS or p.group == grp)
            and (nat_val == ALL_NATIONALITIES or p.nationality == nat_val)
        ]
        if q_low:
            shown = [
                p
                for p in shown
                if q_low in p.name.casefold()
                or q_low in p.passport_no.casefold()
                or q_low in p.nationality.casefold()
                or q_low in p.phone.casefold()
                or q_low in p.position.casefold()
                or q_low in p.group.casefold()
                or q_low in p.visa_no.casefold()
                or q_low in p.notes.casefold()
            ]
        shown.sort(key=lambda x: V.priority(x, today, pol))
        serialized = [self._serialize_person(p, today, pol, st, req=req) for p in shown]

        sel_id = select_id or self.selected_id
        if sel_id and not any(p["id"] == sel_id for p in serialized):
            if select_id and st.get(select_id) is not None:
                # If specifically requested by select_id (e.g., Candidate Lookup -> Open in Visa Tracker),
                # ensure it's surfaced in serialized or keep sel_id valid
                pass
            else:
                sel_id = serialized[0]["id"] if serialized else ""
        if not sel_id and serialized:
            sel_id = serialized[0]["id"]
        self.selected_id = sel_id

        crit = counts["overdue"] + counts["d7"]
        summary_text = (
            f"{counts['active']} waiting to arrive  ·  {counts['todo']} to contact today  ·  {crit} critical"
            if people
            else "No people yet - add the first one or import your sheet."
        )

        return {
            "store_error": "",
            "store_warning": st.warning,
            "data_folder": str(st.folder),
            "filter": flt,
            "chips": [{"id": k, "label": lbl, "count": counts.get(k, 0)} for k, lbl in CHIPS.items()],
            "counts": counts,
            "group": grp,
            "groups": groups,
            "nationality": nat_val,
            "nationalities": nationalities,
            "columns": columns,
            "all_columns": [{"key": k, "heading": h, "width": w, "anchor": a} for k, h, w, a in COLUMNS],
            "people": serialized,
            "selected_id": sel_id,
            "summary": {
                "text": summary_text,
                "active": counts["active"],
                "todo": counts["todo"],
                "critical": crit,
                "total": len(people),
            },
            "policy": {
                "default_days": pol.default_days,
                "inclusive": pol.inclusive,
                "critical": pol.critical,
                "urgent": pol.urgent,
                "warn": pol.warn,
                "retry_days": pol.retry_days,
                "ticket_warn_days": pol.ticket_warn_days,
                "min_passport_months": pol.min_passport_months,
            },
            "statuses": [list(x) for x in V.STATUSES],
            "ticket_states": [list(x) for x in V.TICKET_STATES],
            "channels": [list(x) for x in V.CHANNELS],
            "outcomes": [list(x) for x in V.OUTCOMES],
            "doc_kinds": [list(x) for x in V.DOC_KINDS],
            "visa_types": list(self.settings.get("visa.visa_types") or []),
            "custom_fields": self.custom_fields(),
            "date_format": self.date_format(),
            "date_formats": [list(x) for x in visa_io.DATE_FORMATS],
            "templates": self.templates(),
            "auto_choices": [list(x) for x in AUTO_CHOICES],
            "can_undo": st.can_undo(),
            "can_redo": st._redo[-1][0] if st._redo else "",
            "pending_files": list(self.pending_files),
        }


def _parse_person_payload(
    ctl: VisaController, body: dict[str, Any], base: V.Person | None = None
) -> tuple[V.Person, list[str]]:
    p = copy.deepcopy(base) if base is not None else V.Person()
    errors: list[str] = []
    today = ctl.today()
    order = ctl.date_order()

    for key in (
        "name",
        "passport_no",
        "nationality",
        "phone",
        "email",
        "position",
        "group",
        "visa_no",
        "visa_type",
        "flight_no",
        "notes",
    ):
        if key in body:
            setattr(p, key, str(body.get(key) or "").strip())

    if not p.name:
        errors.append("Enter the name.")

    for key, label in (
        ("passport_expiry", "Passport expiry"),
        ("visa_issue", "Issue date"),
        ("visa_deadline", "Fixed last entry date"),
        ("flight_date", "Flight date"),
    ):
        if key in body:
            raw = str(body.get(key) or "").strip()
            if not raw:
                setattr(p, key, "")
            else:
                d = V.parse_date_input(raw, today, order)
                if d is None:
                    errors.append(
                        f"{label}: '{raw}' is not a date. Try 15/11/2026, 15 Nov 2026 or +30."
                    )
                else:
                    setattr(p, key, V.iso(d))

    if "visa_days" in body:
        raw_days = str(body.get("visa_days") or "").strip()
        if not raw_days:
            p.visa_days = 0
        else:
            try:
                p.visa_days = max(0, int(raw_days))
            except (TypeError, ValueError):
                errors.append("Entry window: enter a number of days (or leave it empty).")

    if "ticket_status" in body:
        ts = str(body.get("ticket_status") or "none").strip()
        valid_ts = {k for k, _ in V.TICKET_STATES}
        p.ticket_status = ts if ts in valid_ts else "none"

    if isinstance(body.get("extra"), dict):
        merged_extra = dict(p.extra)
        for k, v in body["extra"].items():
            ks = str(k).strip()
            if not ks:
                continue
            vs = str(v or "").strip()
            if vs:
                merged_extra[ks] = vs
            else:
                merged_extra.pop(ks, None)
        p.extra = merged_extra

    if not errors:
        dl, issued = V.to_date(p.visa_deadline), V.to_date(p.visa_issue)
        if dl and issued and dl < issued:
            errors.append("The last entry date is before the issue date.")

    return p, errors


def _require_ids(body: dict[str, Any]) -> list[str]:
    ids = body.get("ids")
    if ids is None and body.get("id"):
        ids = [body.get("id")]
    if isinstance(ids, str):
        ids = [ids]
    out = [str(i).strip() for i in (ids or []) if str(i).strip()]
    return out


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    ctl = VisaController(ctx)
    ctx.register_controller("visa", ctl)

    def _need_store() -> V.Store:
        st = ctl.ensure_store()
        if st is None:
            raise ApiError(500, ctl.store_error or "Visa Tracker store unavailable.", "store_error")
        return st

    def handle_state(req: RequestContext) -> dict[str, Any]:
        return ctl.state(
            filter_key=req.q("filter", ""),
            group=req.q("group", ""),
            nationality=req.q("nationality", ""),
            query=req.q("q", ""),
            select_id=req.q("select_id", ""),
            save_filter=req.q_bool("save_filter", False),
            req=req,
        )

    def handle_add_person(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        person, errors = _parse_person_payload(ctl, body)
        if errors:
            raise ApiError(400, "\n".join(errors), "validation_error")
        force = bool(body.get("force", False))
        twin = st.find_passport(person.passport_no) if person.passport_no.strip() else None
        if twin is not None and not force:
            req.send_json(
                {
                    "ok": False,
                    "error": f"{twin.name} already has this passport number ({person.passport_no}).",
                    "code": "duplicate_passport",
                    "duplicate": {"id": twin.id, "name": twin.name, "passport_no": twin.passport_no},
                },
                status=409,
            )
            return {}
        try:
            saved = st.add(person)
        except V.VisaError as exc:
            raise ApiError(400, str(exc), "visa_error") from exc
        ctl.selected_id = saved.id
        ctx.log(f"Saved {saved.name}", "ok", tool=ctl.id)
        return {
            "person": ctl._serialize_person(saved, ctl.today(), ctl.policy(), st, req=req),
        }

    def handle_update_person(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        pid = req.params["id"]
        existing = st.get(pid)
        if existing is None:
            raise ApiError(404, f"Person '{pid}' not found.")
        body = req.json_body()
        person, errors = _parse_person_payload(ctl, body, base=existing)
        if errors:
            raise ApiError(400, "\n".join(errors), "validation_error")
        force = bool(body.get("force", False))
        twin = st.find_passport(person.passport_no) if person.passport_no.strip() else None
        if (
            twin is not None
            and twin.id != existing.id
            and person.passport_no.strip() != existing.passport_no.strip()
            and not force
        ):
            req.send_json(
                {
                    "ok": False,
                    "error": f"{twin.name} already has this passport number ({person.passport_no}).",
                    "code": "duplicate_passport",
                    "duplicate": {"id": twin.id, "name": twin.name, "passport_no": twin.passport_no},
                },
                status=409,
            )
            return {}
        try:
            st.update(person)
        except V.VisaError as exc:
            raise ApiError(400, str(exc), "visa_error") from exc
        ctl.selected_id = person.id
        ctx.log(f"Saved {person.name}", "ok", tool=ctl.id)
        return {
            "person": ctl._serialize_person(person, ctl.today(), ctl.policy(), st, req=req),
        }

    def handle_delete_people(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        ids = _require_ids(body)
        if not ids:
            raise ApiError(400, "No people selected.")
        deleted = st.delete(ids)
        return {"deleted": deleted}

    def handle_from_passport(req: RequestContext) -> dict[str, Any]:
        paths, _body = extract_request_paths(req, allow_dirs=False, field_name="path")
        if not paths:
            raise ApiError(400, "Passport scan path or upload is required.")
        p = paths[0]
        cfg = ocr_core.OcrConfig.from_settings(ctx.settings)
        cfg.mrz = True
        months = ctl.policy().min_passport_months
        doc = read_document(
            p,
            cfg,
            ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=True, deskew=cfg.deskew),
        )
        rec = passport_summary(doc.text, months)
        nat = (rec.get("nationality") or normalize_nationality(rec.get("country") or "")).strip()
        fields_out = {
            "name": (rec.get("full") or "").strip().title(),
            "passport_no": (rec.get("number") or "").strip(),
            "nationality": nat,
            "passport_expiry": str(rec.get("expiry") or "").strip(),
        }
        return {"path": str(p), "fields": fields_out, "raw": rec, "error": doc.error}

    def handle_detect_nationality(req: RequestContext) -> dict[str, Any]:
        paths, body = extract_request_paths(req, allow_dirs=False, field_name="path")
        if paths:
            p = paths[0]
            cfg = ocr_core.OcrConfig.from_settings(ctx.settings)
            cfg.mrz = True
            doc = read_document(
                p,
                cfg,
                ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=True, deskew=cfg.deskew),
            )
            det = detect_nationality_detailed(doc.text, include_weak=True)
            ps = passport_summary(doc.text, ctl.policy().min_passport_months)
            nat = ps.get("nationality") or det["nationality"]
            src = det["source"] or ("mrz" if ps.get("mrz") not in ("not found", "") else "")
            return {
                "path": str(p),
                "nationality": nat,
                "candidates": det["candidates"],
                "source": src,
                "confidence": det["confidence"] or ("high" if nat else ""),
                "error": doc.error,
            }

        _need_store()
        raw_ids = body.get("ids")
        ids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, list) else None
        missing_only = bool(body.get("missing_only", False))
        overwrite = bool(body.get("overwrite", bool(ids)))
        apply = bool(body.get("apply", True))
        return ctl.detect_nationalities(ids=ids, missing_only=missing_only, overwrite=overwrite, apply=apply)

    def handle_quick_log(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        ids = _require_ids(body)
        if not ids:
            raise ApiError(400, "Select at least one person.")
        channel = str(body.get("channel") or "call").strip()
        outcome = str(body.get("outcome") or "reached").strip()
        note = str(body.get("note") or "").strip()
        count = st.log_followup(ids, channel, outcome, note, ctl.my_name())
        return {"logged": count}

    def handle_followup(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        ids = _require_ids(body)
        if not ids:
            raise ApiError(400, "Select at least one person.")
        channel = str(body.get("channel") or "call").strip()
        outcome = str(body.get("outcome") or "reached").strip()
        note = str(body.get("note") or "").strip()
        today = ctl.today()
        order = ctl.date_order()

        when_raw = str(body.get("when") or "").strip()
        if when_raw:
            when_d = V.parse_date_input(when_raw, today, order)
            if when_d is None:
                raise ApiError(400, f"Invalid date '{when_raw}'.")
            stamp = dt.datetime.now() if when_d == today else dt.datetime.combine(when_d, dt.time(12, 0))
        else:
            stamp = dt.datetime.now()

        nxt_raw = str(body.get("next_followup") or "").strip()
        nxt_d: dt.date | None = None
        if nxt_raw:
            nxt_d = V.parse_date_input(nxt_raw, today, order)
            if nxt_d is None:
                raise ApiError(400, f"Invalid next reminder date '{nxt_raw}'.")

        count = st.log_followup(ids, channel, outcome, note, ctl.my_name(), stamp, nxt_d)
        return {"logged": count}

    def handle_delete_followup(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        pid = req.params["pid"]
        fid = req.params["fid"]
        ok = st.delete_followup(pid, fid)
        if not ok:
            raise ApiError(404, "Follow-up entry not found.")
        return {"deleted": True, "pid": pid, "fid": fid}

    def handle_snooze(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        ids = _require_ids(body)
        if not ids:
            raise ApiError(400, "Select at least one person.")
        today = ctl.today()
        until: dt.date | None = None
        if body.get("clear") or (body.get("days") is None and not body.get("date")):
            until = None
        elif body.get("days") is not None:
            try:
                until = today + dt.timedelta(days=int(body["days"]))
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "Invalid snooze 'days'.") from exc
        else:
            raw = str(body.get("date") or "").strip()
            until = V.parse_date_input(raw, today, ctl.date_order())
            if until is None:
                raise ApiError(400, f"'{raw}' is not a date.")
        updated = st.snooze(ids, until)
        return {"updated": updated, "next_followup": V.iso(until)}

    def handle_status(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        ids = _require_ids(body)
        if not ids:
            raise ApiError(400, "Select at least one person.")
        status = str(body.get("status") or "").strip()
        if status not in {k for k, _ in V.STATUSES}:
            raise ApiError(400, f"Invalid status '{status}'.")
        note = str(body.get("note") or "").strip()
        on_date: dt.date | None = None
        if status == "arrived":
            raw = str(body.get("arrived_on") or "").strip()
            on_date = V.parse_date_input(raw, ctl.today(), ctl.date_order()) if raw else ctl.today()
            if on_date is None:
                raise ApiError(400, f"'{raw}' is not a date.")
        updated = st.set_status(ids, status, on=on_date, note=note, by=ctl.my_name())
        return {"updated": updated, "status": status}

    def handle_ticket(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        ids = _require_ids(body)
        if not ids:
            raise ApiError(400, "Select at least one person.")
        state = str(body.get("ticket_status") or body.get("state") or "").strip()
        labels = dict(V.TICKET_STATES)
        if state not in labels:
            raise ApiError(400, f"Invalid ticket status '{state}'.")
        label = labels[state]
        by = ctl.my_name()

        def apply(p: V.Person) -> None:
            p.ticket_status = state
            p.followups.append(V.make_followup("system", "", f"Ticket status: {label}", by))

        updated = st.edit_many(ids, apply, label)
        return {"updated": updated, "ticket_status": state}

    def handle_undo(_req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        what = st.undo()
        return {"undone": what, "did_undo": bool(what)}

    def handle_redo(_req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        what = st.redo()
        return {"redone": what, "did_redo": bool(what)}

    def handle_attach_inspect(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        paths, body = extract_request_paths(req, allow_dirs=False, field_name="path")
        if not paths:
            raise ApiError(400, "File path or upload is required.")
        p = paths[0]
        pid = str(body.get("pid") or req.q("pid", "")).strip()
        kind = str(body.get("kind") or req.q("kind", "visa")).strip() or "visa"
        person = st.get(pid) if pid else None

        if ctx.renderer.kind(p) == "other":
            raise ApiError(422, f"{p.name} cannot be used here. Use a PDF, an image or a Word file.")
        try:
            page_count = ctx.renderer.page_count(p)
        except PreviewUnavailable as exc:
            raise ApiError(422, str(exc)) from exc

        cfg = ocr_core.OcrConfig.from_settings(ctx.settings)
        ocr_pages = ctx.settings.get_int("visa.find_ocr_pages", 40)
        texts, err = visa_files.read_page_texts(p, cfg, ocr_pages)
        pp_no = person.passport_no if person else ""
        pname = person.name if person else ""
        scores = visa_files.rank_pages(texts, kind, pp_no, pname)
        best = visa_files.likely_pages(scores)
        likely_set = {s.page for s in best}
        score_map = {s.page: s for s in scores}

        pages_out = []
        today = ctl.today()
        for idx in range(max(1, page_count)):
            sc = score_map.get(idx)
            txt = texts[idx] if idx < len(texts) else ""
            sd = visa_files.suggest_dates(txt, kind, today) if kind in ("visa", "ticket") and txt else {}
            dates_iso = {
                k: V.iso(sd[k])
                for k in ("issue", "expiry", "flight")
                if sd.get(k) is not None
            }
            nat = visa_files.detect_page_nationality(txt) if kind in ("visa", "passport") and txt else ""
            pages_out.append({
                "page": idx,
                "label": f"p.{idx + 1}",
                "score": sc.score if sc else 0.0,
                "likely": idx in likely_set,
                "reasons": list(sc.reasons) if sc else [],
                "dates": dates_iso,
                "nationality": nat,
                "text_snippet": txt[:400],
            })

        return {
            "source": str(p),
            "name": p.name,
            "kind": kind,
            "page_count": page_count,
            "likely_pages": [s.page for s in best],
            "best_page": best[0].page if best else 0,
            "pages": pages_out,
            "error": err,
        }

    def handle_attach_extract(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        pid = str(body.get("pid") or "").strip()
        person = st.get(pid)
        if person is None:
            raise ApiError(404, f"Person '{pid}' not found.")
        kind = str(body.get("kind") or "visa").strip()
        if kind not in {k for k, _ in V.DOC_KINDS}:
            raise ApiError(400, f"Invalid document kind '{kind}'.")
        src = validate_safe_path(body.get("source") or body.get("path") or "", must_be_file=True)
        raw_pages = body.get("pages")
        if raw_pages is None:
            pages = [0]
        elif isinstance(raw_pages, list):
            pages = [int(x) for x in raw_pages]
        else:
            raise ApiError(400, "Expected 'pages' list.")
        raw_rot = body.get("rotations") or {}
        rotations = {int(k): int(v) % 360 for k, v in raw_rot.items() if int(v) % 360}
        dest = st.new_doc_path(person, kind)
        cmd = str(ctx.settings.get("ocr.libreoffice_cmd", "") or "")
        try:
            out_path = visa_files.extract_pages(src, pages, dest, rotations, cmd)
            doc = st.add_doc(pid, kind, out_path, src.name, pages)
        except (visa_files.VisaFileError, V.VisaError) as exc:
            raise ApiError(422, str(exc)) from exc

        apply_dates = bool(body.get("apply_dates", False))
        dates = body.get("dates") if isinstance(body.get("dates"), dict) else {}
        nat_arg = normalize_nationality(str(body.get("nationality") or "").strip())
        apply_nat = bool(nat_arg and (apply_dates or body.get("apply_nationality", False) or kind == "passport"))
        if kind == "ticket" or (apply_dates and dates) or apply_nat:
            today = ctl.today()
            order = ctl.date_order()

            def apply(q: V.Person) -> None:
                if kind == "ticket" and q.ticket_status in ("none", "requested"):
                    q.ticket_status = "booked"
                if apply_nat and not q.nationality.strip():
                    q.nationality = nat_arg
                if apply_dates:
                    if kind == "visa":
                        if dates.get("issue"):
                            d = V.parse_date_input(str(dates["issue"]), today, order)
                            if d:
                                q.visa_issue = V.iso(d)
                        if dates.get("expiry"):
                            d = V.parse_date_input(str(dates["expiry"]), today, order)
                            if d:
                                q.visa_deadline = V.iso(d)
                    elif kind == "ticket" and dates.get("flight"):
                        d = V.parse_date_input(str(dates["flight"]), today, order)
                        if d:
                            q.flight_date = V.iso(d)

            st.edit_many([pid], apply, "Update from the stored page")

        updated_person = st.get(pid)
        return {
            "doc": doc,
            "path": out_path,
            "download_url": req.download_url(out_path, inline=True),
            "person": ctl._serialize_person(updated_person, ctl.today(), ctl.policy(), st, req=req)
            if updated_person
            else None,
        }

    def handle_delete_doc(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        pid = req.params["pid"]
        doc_id = req.params["doc_id"]
        ok = st.remove_doc(pid, doc_id)
        if not ok:
            raise ApiError(404, "Document not found.")
        return {"deleted": True, "pid": pid, "doc_id": doc_id}

    def handle_visa_pdf_scan(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        paths, _body = extract_request_paths(req, allow_dirs=False, field_name="path")
        if not paths:
            raise ApiError(400, "Visa PDF path or upload is required.")
        src = paths[0]
        cfg = ocr_core.OcrConfig.from_settings(ctx.settings)
        ocr_pages = ctx.settings.get_int("visa.find_ocr_pages", 40)
        sources = ctl.candidate_sheet_sources()

        texts, err = visa_files.read_page_texts(src, cfg, ocr_pages)
        extracted = visa_files.extract_visas_from_texts(texts)

        items_out: list[dict[str, Any]] = []
        sheet_err = ""
        for ex in extracted:
            if sources and not sheet_err:
                hits, errs = match_candidate_in_sources(
                    sources,
                    name=ex.full_name,
                    passport_no=ex.passport_no,
                    dob=ex.date_of_birth,
                    threshold=0.55,
                )
                if errs and not hits:
                    sheet_err = errs[0]
                    mstate = "nosheet"
                else:
                    mstate = match_status(hits)
            else:
                hits, mstate = [], "nosheet"

            twin = st.find_passport(ex.passport_no) if ex.passport_no else None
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
            default_use = bool(ex.is_visa and (mstate == "match" if (sources and not sheet_err) else True))
            items_out.append({
                "page": ex.page,
                "is_visa": ex.is_visa,
                "score": ex.score,
                "selected": default_use,
                "match_state": mstate,
                "selected_hit_idx": 0,
                "existing_id": twin.id if twin else "",
                "fields": fields,
                "extracted": {
                    "full_name": ex.full_name,
                    "passport_no": ex.passport_no,
                    "date_of_birth": ex.date_of_birth,
                    "nationality": ex.nationality,
                    "visa_no": ex.visa_no,
                    "application_no": ex.application_no,
                    "visa_type": ex.visa_type,
                    "visa_issue": ex.visa_issue,
                    "entry_validity": ex.entry_validity,
                    "duration_of_stay": ex.duration_of_stay,
                    "visa_deadline": ex.visa_deadline,
                    "requester": ex.requester,
                    "email": ex.email,
                    "mobile": ex.mobile,
                },
                "candidate_hits": [_serialize_hit(h) for h in hits],
            })

        return {
            "source": str(src),
            "name": src.name,
            "pages_count": len(items_out),
            "visas_count": sum(1 for it in items_out if it["is_visa"]),
            "sheets_count": len(sources),
            "sheet_label": (
                f"{len(sources)} files"
                if len(sources) > 1
                else (Path(sources[0].path).name if sources else "")
            ),
            "sheet_error": sheet_err,
            "error": err,
            "items": items_out,
        }

    def handle_visa_pdf_import(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        src = validate_safe_path(body.get("source") or body.get("path") or "", must_be_file=True)
        raw_items = body.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise ApiError(400, "No visa items provided.")
        attach_pages = bool(body.get("attach_pages", True))
        batch_group = str(body.get("batch_group") or "").strip()

        people: list[V.Person] = []
        page_by_key: list[tuple[str, str, int]] = []
        today = ctl.today()
        order = ctl.date_order()

        for it in raw_items:
            if not isinstance(it, dict) or not it.get("selected", True):
                continue
            f = it.get("fields") if isinstance(it.get("fields"), dict) else it
            name = str(f.get("name") or "").strip()
            if not name:
                raise ApiError(400, f"Page {int(it.get('page', 0)) + 1} has no name.")
            days_raw = str(f.get("visa_days") or "").strip()
            try:
                vdays = max(0, int(days_raw)) if days_raw else 0
            except ValueError:
                vdays = 0
            issue_d = V.parse_date_input(str(f.get("visa_issue") or ""), today, order)
            dl_d = V.parse_date_input(str(f.get("visa_deadline") or ""), today, order)
            grp = str(f.get("group") or "").strip() or batch_group
            p = V.Person(
                name=name,
                passport_no=str(f.get("passport_no") or "").strip(),
                nationality=str(f.get("nationality") or "").strip(),
                phone=str(f.get("phone") or "").strip(),
                email=str(f.get("email") or "").strip(),
                position=str(f.get("position") or "").strip(),
                group=grp,
                visa_no=str(f.get("visa_no") or "").strip(),
                visa_type=str(f.get("visa_type") or "").strip(),
                visa_issue=V.iso(issue_d),
                visa_days=vdays,
                visa_deadline=V.iso(dl_d),
                notes=str(f.get("notes") or "").strip(),
            )
            people.append(p)
            page_by_key.append((p.passport_no, p.name, int(it.get("page", 0))))

        if not people:
            raise ApiError(400, "Select at least one visa to import.")
        try:
            added, updated, skipped = st.merge_people(people, mode="update", label="Import visas from PDF")
        except V.VisaError as exc:
            raise ApiError(400, str(exc)) from exc

        attached = 0
        attach_errors: list[str] = []
        if attach_pages:
            cmd = str(ctx.settings.get("ocr.libreoffice_cmd", "") or "")
            for pp, nm, pg in page_by_key:
                target = st.find_passport(pp) if pp else None
                if target is None:
                    target = next(
                        (q for q in st.all() if q.name.strip().lower() == nm.strip().lower()), None
                    )
                if target is None:
                    continue
                dest = st.new_doc_path(target, "visa")
                try:
                    out_path = visa_files.extract_pages(src, [pg], dest, {}, cmd)
                    st.add_doc(target.id, "visa", out_path, src.name, [pg])
                    attached += 1
                except Exception as exc:
                    attach_errors.append(f"p.{pg + 1}: {exc}")

        msg = f"Imported from PDF: {added} added, {updated} updated" + (
            f", {attached} visa page(s) attached." if attach_pages else "."
        )
        ctx.log(msg, "ok" if not attach_errors else "warn", tool=ctl.id)
        return {
            "added": added,
            "updated": updated,
            "skipped": skipped,
            "attached": attached,
            "errors": attach_errors,
            "message": msg,
        }

    def _inspect_sheet_common(path: Path, body: dict[str, Any]):
        try:
            book = load_book(path)
        except SheetError as exc:
            raise ApiError(422, str(exc)) from exc
        if not book.names:
            raise ApiError(422, f"{path.name} has no sheets.")
        sheet_name = str(body.get("sheet") or "").strip()
        if not sheet_name or sheet_name not in book.sheets:
            sheet_name = book.names[0]
        aoa = book.sheets.get(sheet_name, [])
        if body.get("header_row") is not None:
            try:
                hr_1 = max(1, min(50, int(body["header_row"])))
            except (TypeError, ValueError):
                hr_1 = 1
        else:
            best_i, best_n = 0, -1
            for i, row in enumerate(aoa[:10]):
                n = sum(1 for c in row if isinstance(c, str) and c.strip())
                if n > best_n:
                    best_i, best_n = i, n
            hr_1 = best_i + 1
        table = book.table(sheet_name, hr_1 - 1)
        guess = visa_io.guess_mapping(table.headers)
        mapping = body.get("mapping") if isinstance(body.get("mapping"), dict) else guess
        mapping = {k: str(mapping.get(k) or "") for k, _, _ in visa_io.IMPORT_FIELDS}
        return book, sheet_name, hr_1, table, mapping

    def handle_sheet_import_inspect(req: RequestContext) -> dict[str, Any]:
        paths, body = extract_request_paths(req, allow_dirs=False, field_name="path")
        if not paths:
            raise ApiError(400, "Spreadsheet path or upload is required.")
        p = paths[0]
        book, sheet_name, hr_1, table, mapping = _inspect_sheet_common(p, body)
        people: list[V.Person] = []
        problems: list[str] = []
        if mapping.get("name"):
            people, problems = visa_io.table_to_people(
                table.records(), mapping, ctl.today(), ctl.date_order(), ctl.custom_fields()
            )
        return {
            "path": str(p),
            "name": p.name,
            "sheets": book.names,
            "sheet": sheet_name,
            "header_row": hr_1,
            "headers": table.headers,
            "mapping": mapping,
            "import_fields": [
                {"key": f, "label": lbl} for f, lbl, _ in visa_io.IMPORT_FIELDS[::-1]
            ],
            "people_count": len(people),
            "problems": problems,
            "preview": [
                {
                    "name": person.name,
                    "passport_no": person.passport_no,
                    "visa_issue": person.visa_issue,
                    "visa_deadline": person.visa_deadline,
                    "phone": person.phone,
                    "position": person.position,
                    "group": person.group,
                    "status": person.status,
                }
                for person in people[:25]
            ],
        }

    def handle_sheet_import_run(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        p = validate_safe_path(body.get("path", ""), must_be_file=True)
        _book, sheet_name, hr_1, table, mapping = _inspect_sheet_common(p, body)
        if not mapping.get("name"):
            raise ApiError(400, "Choose the column that holds the names.")
        people, problems = visa_io.table_to_people(
            table.records(), mapping, ctl.today(), ctl.date_order(), ctl.custom_fields()
        )
        if not people:
            raise ApiError(400, "No valid people rows found to import.")
        grp = str(body.get("group") or "").strip()
        if grp:
            for person in people:
                person.group = grp
        mode = str(body.get("mode") or "skip").strip()
        if mode not in ("skip", "update", "add"):
            mode = "skip"
        try:
            added, updated, skipped = st.merge_people(people, mode, "Import")
        except V.VisaError as exc:
            raise ApiError(400, str(exc)) from exc
        msg = f"Imported: {added} added, {updated} updated, {skipped} skipped."
        ctx.log(msg, "ok", tool=ctl.id)
        return {
            "added": added,
            "updated": updated,
            "skipped": skipped,
            "problems": problems,
            "sheet": sheet_name,
            "header_row": hr_1,
            "message": msg,
        }

    def handle_candidate_info(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        pid = req.q("pid", "").strip()
        person = st.get(pid) if pid else None
        name = req.q("name", "").strip() or (person.name if person else "")
        passport_no = req.q("passport_no", "").strip() or (person.passport_no if person else "")
        dob = req.q("dob", "").strip()
        sources = ctl.candidate_sheet_sources()
        if not sources:
            return {"configured": False, "hits": [], "errors": [], "sources_count": 0}
        if not name and not passport_no:
            raise ApiError(400, "Provide a candidate name, passport number, or person id.")
        hits, errs = match_candidate_in_sources(
            sources,
            name=name,
            passport_no=passport_no,
            dob=dob,
            threshold=0.55,
            limit=10,
        )
        return {
            "configured": True,
            "sources_count": len(sources),
            "hits": [_serialize_hit(h) for h in hits],
            "errors": errs,
        }

    def handle_message_render(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        pid = str(body.get("pid") or "").strip()
        person = st.get(pid)
        if person is None:
            raise ApiError(404, f"Person '{pid}' not found.")
        tpls = ctl.templates()
        tpl_name = str(body.get("template_name") or "").strip()
        tpl = (
            next((t for t in tpls if t.get("name") == tpl_name), None)
            if tpl_name
            else visa_io.pick_template(tpls, person, ctl.today(), ctl.policy())
        ) or tpls[0]
        raw_text = str(body.get("text")) if body.get("text") is not None else str(tpl.get("text", ""))
        rendered = visa_io.render_template(
            raw_text, person, ctl.today(), ctl.policy(), ctl.date_format(), ctl.my_name(), ctl.company()
        )
        return {"template_name": tpl.get("name", ""), "text": rendered}

    def handle_message_wa_url(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        pid = str(body.get("pid") or "").strip()
        person = st.get(pid)
        if person is None:
            raise ApiError(404, f"Person '{pid}' not found.")
        text = str(body.get("text") or "").strip()
        tpl_name = str(body.get("template_name") or "").strip()
        if not text:
            tpls = ctl.templates()
            tpl = (
                next((t for t in tpls if t.get("name") == tpl_name), None)
                if tpl_name
                else visa_io.pick_template(tpls, person, ctl.today(), ctl.policy())
            ) or tpls[0]
            tpl_name = tpl.get("name", "")
            text = visa_io.render_template(
                tpl.get("text", ""),
                person,
                ctl.today(),
                ctl.policy(),
                ctl.date_format(),
                ctl.my_name(),
                ctl.company(),
            )
        cc = str(ctx.settings.get("match.default_country_code", "") or "")
        url = visa_io.whatsapp_url(person.phone, text, cc)
        if not url:
            raise ApiError(
                400,
                f"{person.name} has no usable phone number. Add it with the country code, e.g. +964 750 123 4567.",
            )
        logged = False
        if bool(body.get("log_sent", False)):
            note = f"Message sent (template: {tpl_name})" if tpl_name else "Message sent"
            st.log_followup(person.id, "whatsapp", "sent", note, ctl.my_name())
            logged = True
        return {"url": url, "text": text, "template_name": tpl_name, "logged": logged}

    def handle_message_mailto(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        pid = str(body.get("pid") or "").strip()
        person = st.get(pid)
        if person is None:
            raise ApiError(404, f"Person '{pid}' not found.")
        text = str(body.get("text") or "").strip()
        tpl_name = str(body.get("template_name") or "").strip()
        if not text:
            tpls = ctl.templates()
            tpl = (
                next((t for t in tpls if t.get("name") == tpl_name), None)
                if tpl_name
                else visa_io.pick_template(tpls, person, ctl.today(), ctl.policy())
            ) or tpls[0]
            tpl_name = tpl.get("name", "")
            text = visa_io.render_template(
                tpl.get("text", ""),
                person,
                ctl.today(),
                ctl.policy(),
                ctl.date_format(),
                ctl.my_name(),
                ctl.company(),
            )
        subject = str(body.get("subject") or "Your visa - please confirm your travel").strip()
        url = visa_io.mailto_url(person.email, subject, text)
        if not url:
            raise ApiError(400, f"{person.name} has no e-mail address.")
        logged = False
        if bool(body.get("log_sent", False)):
            note = f"Message sent (template: {tpl_name})" if tpl_name else "Message sent"
            st.log_followup(person.id, "email", "sent", note, ctl.my_name())
            logged = True
        return {"url": url, "text": text, "template_name": tpl_name, "logged": logged}

    def handle_templates_save(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        raw = body.get("templates")
        if not isinstance(raw, list) or not raw:
            raise ApiError(400, "Expected non-empty 'templates' list.")
        cleaned = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            txt = str(item.get("text") or "").strip()
            if not txt:
                continue
            cleaned.append({
                "name": str(item.get("name") or "Untitled").strip() or "Untitled",
                "auto": str(item.get("auto") or "").strip(),
                "text": txt,
            })
        if not cleaned:
            raise ApiError(400, "Templates must have non-empty text.")
        ctl.put_templates(cleaned)
        return {"templates": ctl.templates()}

    def handle_templates_reset(_req: RequestContext) -> dict[str, Any]:
        ctl.put_templates([dict(t) for t in visa_io.DEFAULT_TEMPLATES])
        return {"templates": ctl.templates()}

    def _resolve_export_dest(body: dict[str, Any], default_filename: str) -> tuple[Path, str]:
        raw = str(body.get("dest_path") or "").strip()
        if raw:
            dest = validate_safe_path(raw)
            dest.parent.mkdir(parents=True, exist_ok=True)
            return dest, ""
        out_dir = ctl.output_dir()
        if out_dir is not None and bool(body.get("use_output_folder", False)):
            dest = out_dir / default_filename
            return dest, ""
        return ctx.staged_export_path(default_filename, subdir="exports"), ""

    def handle_export_people(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        fmt = str(body.get("format") or "xlsx").strip().lower()
        if fmt not in ("xlsx", "csv"):
            raise ApiError(400, "Format must be 'xlsx' or 'csv'.")
        today = ctl.today()
        fname = f"visa-tracker-{today:%Y-%m-%d}.{fmt}"
        dest, _ = _resolve_export_dest(body, fname)
        rows = visa_io.people_table(
            st.all(), today, ctl.policy(), ctl.date_format(), ctl.custom_fields(), st
        )
        try:
            if fmt == "csv":
                write_csv(dest, rows)
            else:
                write_xlsx(
                    dest,
                    {
                        "People": rows,
                        "Follow-ups": visa_io.followup_table(st.all(), ctl.date_format()),
                    },
                )
        except OSError as exc:
            raise ApiError(500, f"Could not write the file: {exc}") from exc
        return {
            "path": str(dest),
            "download_url": req.download_url(dest),
            "count": max(0, len(rows) - 1),
        }

    def handle_export_followups(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        ids = _require_ids(body)
        people = [st.get(i) for i in ids if st.get(i)] if ids else st.all()
        today = ctl.today()
        dest, _ = _resolve_export_dest(body, f"followups-{today:%Y-%m-%d}.xlsx")
        rows = visa_io.followup_table(people, ctl.date_format())
        try:
            write_xlsx(dest, {"Follow-ups": rows})
        except OSError as exc:
            raise ApiError(500, f"Could not write the file: {exc}") from exc
        return {
            "path": str(dest),
            "download_url": req.download_url(dest),
            "count": max(0, len(rows) - 1),
        }

    def handle_export_ics(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        body = req.json_body()
        dest, _ = _resolve_export_dest(body, "visa-deadlines.ics")
        ics = visa_io.make_ics(st.all(), ctl.today(), ctl.policy())
        try:
            dest.write_text(ics, encoding="utf-8", newline="")
        except OSError as exc:
            raise ApiError(500, f"Could not write the file: {exc}") from exc
        return {"path": str(dest), "download_url": req.download_url(dest)}

    def handle_export_summary(_req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        return {
            "summary": visa_io.summary_text(
                st.all(), ctl.today(), ctl.policy(), ctl.date_format()
            )
        }

    def handle_backup(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        try:
            path = st.backup_now()
        except V.VisaError as exc:
            raise ApiError(500, str(exc)) from exc
        return {"path": str(path), "download_url": req.download_url(path)}

    def handle_restore(req: RequestContext) -> dict[str, Any]:
        st = _need_store()
        paths, _body = extract_request_paths(req, allow_dirs=False, field_name="path")
        if not paths:
            raise ApiError(400, "Backup file path or upload is required.")
        try:
            n = st.restore(paths[0])
        except V.VisaError as exc:
            raise ApiError(400, str(exc)) from exc
        return {"restored": n}

    def handle_columns(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        raw = body.get("columns")
        if not isinstance(raw, list):
            raise ApiError(400, "Expected 'columns' list.")
        valid = {k for k, *_ in COLUMNS}
        chosen = [c for c in raw if c in valid] or ["name"]
        ctx.settings.set("visastate.columns", chosen)
        return {"columns": chosen}

    router.get("/api/tools/visa/state", handle_state)
    router.post("/api/tools/visa/person", handle_add_person)
    router.put("/api/tools/visa/person/{id}", handle_update_person)
    router.delete("/api/tools/visa/people", handle_delete_people)
    router.post("/api/tools/visa/person/from-passport", handle_from_passport)
    router.post("/api/tools/visa/detect-nationality", handle_detect_nationality)
    router.post("/api/tools/visa/quick-log", handle_quick_log)
    router.post("/api/tools/visa/followup", handle_followup)
    router.delete("/api/tools/visa/followup/{pid}/{fid}", handle_delete_followup)
    router.post("/api/tools/visa/snooze", handle_snooze)
    router.post("/api/tools/visa/status", handle_status)
    router.post("/api/tools/visa/ticket", handle_ticket)
    router.post("/api/tools/visa/undo", handle_undo)
    router.post("/api/tools/visa/redo", handle_redo)
    router.post("/api/tools/visa/attach/inspect", handle_attach_inspect)
    router.post("/api/tools/visa/attach/extract", handle_attach_extract)
    router.delete("/api/tools/visa/doc/{pid}/{doc_id}", handle_delete_doc)
    router.post("/api/tools/visa/visa-pdf/scan", handle_visa_pdf_scan)
    router.post("/api/tools/visa/visa-pdf/import", handle_visa_pdf_import)
    router.post("/api/tools/visa/sheet-import/inspect", handle_sheet_import_inspect)
    router.post("/api/tools/visa/sheet-import/run", handle_sheet_import_run)
    router.get("/api/tools/visa/candidate-info", handle_candidate_info)
    router.post("/api/tools/visa/message/render", handle_message_render)
    router.post("/api/tools/visa/message/wa-url", handle_message_wa_url)
    router.post("/api/tools/visa/message/mailto", handle_message_mailto)
    router.post("/api/tools/visa/templates/save", handle_templates_save)
    router.post("/api/tools/visa/templates/reset", handle_templates_reset)
    router.post("/api/tools/visa/export/people", handle_export_people)
    router.post("/api/tools/visa/export/followups", handle_export_followups)
    router.post("/api/tools/visa/export/ics", handle_export_ics)
    router.get("/api/tools/visa/export/summary", handle_export_summary)
    router.post("/api/tools/visa/backup", handle_backup)
    router.post("/api/tools/visa/restore", handle_restore)
    router.post("/api/tools/visa/columns", handle_columns)
