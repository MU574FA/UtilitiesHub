"""Auto-detect dates from copied/pasted text in a Tk Entry and show a selectable dropdown list."""
from __future__ import annotations

import datetime as dt
import re
import tkinter as tk
from tkinter import ttk
from typing import Callable

from ..core.dates import DateCandidate, extract_date_candidates, fmt_date
from .fetch_dropdown import BaseFetchDropdown

_CLEAN_DATE_RE = re.compile(r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}-[A-Za-z]{3}-\d{4})")


class DateFetchDropdown(BaseFetchDropdown):
    """Watches an Entry for pasted/typed text containing dates and offers a clickable/keyboard dropdown."""

    _key_release_delay_ms = 20
    _max_rows = 10
    _max_popup_width = 580

    def __init__(
        self,
        app,
        widget: ttk.Entry,
        var: tk.StringVar,
        get_visa_days: Callable[[], int] = lambda: 90,
        on_select: Callable[[dt.date], None] | None = None,
    ) -> None:
        self.get_visa_days = get_visa_days
        self._visa_days = 90
        super().__init__(app, widget, var, on_select=on_select)

    def _on_down_closed(self) -> bool:
        return bool(self.detect_from_text(self._raw_text or self.var.get(), force=True))

    def _detect(self, text: str, *, force: bool) -> list[DateCandidate]:
        s = (text or "").strip()
        if not s or (not force and _CLEAN_DATE_RE.fullmatch(s)):
            return []
        self._visa_days = max(1, int(self.get_visa_days() or 90))
        return extract_date_candidates(text, visa_days=self._visa_days)

    @staticmethod
    def _format_row(cand: DateCandidate, today: dt.date, visa_days: int) -> tuple[str, int]:
        rem = visa_days - (cand.date - today).days
        visa_tag = f"{rem}d left" if rem >= 0 else f"{rem}d over"
        note_tag = f" [{cand.note}]" if cand.note else ""
        disp = fmt_date(cand.date)
        ctx = cand.context.strip()
        ctx_tag = f"  —  {ctx}" if ctx and ctx.lower() != disp.lower() else ""
        label = f" {disp}  ({visa_tag}){note_tag}{ctx_tag}"
        return label, rem

    def _format_candidate(self, cand: DateCandidate, palette: dict[str, str]) -> tuple[str, str | None]:
        label, rem = self._format_row(cand, dt.date.today(), self._visa_days)
        color = palette.get("err") if rem < 0 else (palette.get("warn") if rem <= 14 else None)
        return label, color

    def _candidate_value(self, cand: DateCandidate) -> dt.date:
        return cand.date

    def _text_for_var(self, value: dt.date) -> str:
        return fmt_date(value)
