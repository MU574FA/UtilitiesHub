"""Auto-detect nationalities from copied/pasted text in a Tk Entry/Combobox and show a selectable dropdown list."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable

from ..core.nationality import (
    KNOWN_NATIONALITIES,
    NationalityCandidate,
    extract_nationality_candidates,
)
from .fetch_dropdown import BaseFetchDropdown

_CANON_SET = {n.casefold() for n in KNOWN_NATIONALITIES}


class NationalityFetchDropdown(BaseFetchDropdown):
    """Watches an Entry/Combobox for pasted/typed text containing nationalities and offers a selectable dropdown."""

    _key_release_delay_ms = 120
    _max_rows = 8
    _max_popup_width = 560

    def __init__(
        self,
        app,
        widget: ttk.Entry,
        var: tk.StringVar,
        on_select: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(app, widget, var, on_select=on_select)

    def _detect(self, text: str, *, force: bool) -> list[NationalityCandidate]:
        s = (text or "").strip()
        if not s:
            return []
        if not force and s.casefold() in _CANON_SET:
            return []
        cands = extract_nationality_candidates(text)
        if not cands:
            return []
        if not force and len(cands) == 1 and cands[0].nationality.casefold() == s.casefold():
            return []
        return cands

    @staticmethod
    def _format_row(cand: NationalityCandidate) -> str:
        src_tag = f" [{cand.source}]" if cand.source else ""
        ctx = cand.context.strip()
        ctx_tag = f"  —  {ctx}" if ctx and ctx.casefold() != cand.nationality.casefold() else ""
        return f" {cand.nationality}{src_tag}{ctx_tag}"

    def _format_candidate(self, cand: NationalityCandidate, palette: dict[str, str]) -> tuple[str, str | None]:
        color = palette.get("ok") if cand.confidence == "high" else (
            palette.get("accent") if cand.confidence == "medium" else None
        )
        return self._format_row(cand), color

    def _candidate_value(self, cand: NationalityCandidate) -> str:
        return cand.nationality

    def _text_for_var(self, value: str) -> str:
        return value
