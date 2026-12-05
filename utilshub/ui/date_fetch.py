"""Auto-detect dates from copied/pasted text in a Tk Entry and show a selectable dropdown list."""
from __future__ import annotations

import datetime as dt
import re
import tkinter as tk
from tkinter import ttk
from typing import Callable

from ..core.dates import DateCandidate, extract_date_candidates, fmt_date

_CLEAN_DATE_RE = re.compile(r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}-[A-Za-z]{3}-\d{4})")
_NAV_KEYS = {
    "Up", "Down", "Left", "Right", "Home", "End", "Prior", "Next", "Tab", "ISO_Left_Tab",
    "Return", "KP_Enter", "Escape", "Shift_L", "Shift_R", "Control_L", "Control_R",
    "Alt_L", "Alt_R", "Meta_L", "Meta_R", "Caps_Lock", "Num_Lock", "Scroll_Lock",
    "Super_L", "Super_R", "Win_L", "Win_R", "F1", "F2", "F3", "F4", "F5", "F6",
    "F7", "F8", "F9", "F10", "F11", "F12", "Insert", "Menu",
}
_CTRL = 0x4


class DateFetchDropdown:
    """Watches an Entry for pasted/typed text containing dates and offers a clickable/keyboard dropdown."""

    def __init__(
        self,
        app,
        widget: ttk.Entry,
        var: tk.StringVar,
        get_visa_days: Callable[[], int] = lambda: 90,
        on_select: Callable[[dt.date], None] | None = None,
    ) -> None:
        self.app = app
        self.w = widget
        self.var = var
        self.get_visa_days = get_visa_days
        self.on_select = on_select
        self.popup: tk.Toplevel | None = None
        self.listbox: tk.Listbox | None = None
        self.items: list[DateCandidate] = []
        self.sel = 0
        self._raw_text = ""
        self._job = None
        self._hide_job = None
        self._dead = False

        widget.bind("<<Paste>>", self._on_paste, add="+")
        widget.bind("<<Cut>>", lambda _e: self._on_cut(), add="+")
        widget.bind("<KeyPress>", self._key_press, add="+")
        widget.bind("<KeyRelease>", self._key_release, add="+")
        widget.bind("<Control-space>", self._force, add="+")
        widget.bind("<FocusOut>", self._focus_out, add="+")
        widget.bind("<Button-1>", lambda _e: self.hide(), add="+")
        widget.bind("<Destroy>", self._destroy, add="+")

    def is_open(self) -> bool:
        return bool(self.popup is not None and self.items and self.popup.winfo_viewable())

    def _on_paste(self, _e=None):
        if self._dead:
            return None
        try:
            raw = self.w.clipboard_get()
        except tk.TclError:
            self._later(use_raw=False)
            return None
        if not isinstance(raw, str):
            return None
        collapsed = " ".join(raw.split())
        self._raw_text = raw if ("\n" in raw or "\r" in raw or "\t" in raw or len(collapsed) > 12) else ""
        try:
            if self.w.selection_present():
                self.w.delete("sel.first", "sel.last")
        except tk.TclError:
            pass
        try:
            self.w.insert("insert", collapsed)
        except tk.TclError:
            self.var.set(collapsed)
        self._later(delay_ms=10, use_raw=bool(self._raw_text))
        return "break"

    def _on_cut(self) -> None:
        self._raw_text = ""
        self._later(use_raw=False)

    def _key_press(self, e):
        if self._dead:
            return None
        key = e.keysym
        if self.items and self.popup is not None:
            if key == "Down":
                self._move(1)
                return "break"
            if key == "Up":
                self._move(-1)
                return "break"
            if key in ("Return", "KP_Enter", "Tab"):
                self.accept()
                return "break"
            if key == "Escape":
                self.hide()
                return "break"
        elif key == "Down":
            cands = self.detect_from_text(self._raw_text or self.var.get(), force=True)
            if cands:
                return "break"
        return None

    def _key_release(self, e) -> None:
        if self._dead:
            return
        key = e.keysym
        if key in _NAV_KEYS:
            return
        if (e.state & _CTRL) and key in ("v", "V"):
            return
        self._raw_text = ""
        self._later(use_raw=False)

    def _force(self, _e=None):
        if not self._dead:
            self.detect_from_text(self._raw_text or self.var.get(), force=True)
        return "break"

    def _later(self, delay_ms: int = 20, use_raw: bool = False) -> None:
        if self._job is not None:
            try:
                self.w.after_cancel(self._job)
            except Exception:
                pass
        self._job = self.w.after(delay_ms, lambda: self._refresh(use_raw=use_raw))

    def _refresh(self, use_raw: bool = False) -> None:
        self._job = None
        if self._dead:
            return
        text = self._raw_text if (use_raw and self._raw_text) else self.var.get()
        self.detect_from_text(text, force=False)

    def detect_from_text(self, text: str, force: bool = False) -> list[DateCandidate]:
        if self._dead:
            return []
        s = (text or "").strip()
        if not s or (not force and _CLEAN_DATE_RE.fullmatch(s)):
            self.hide()
            return []
        visa_days = max(1, int(self.get_visa_days() or 90))
        cands = extract_date_candidates(text, visa_days=visa_days)
        if not cands:
            self.hide()
            return []
        self._show(cands, visa_days)
        return cands

    def _build(self) -> None:
        pop = tk.Toplevel(self.w)
        pop.wm_overrideredirect(True)
        try:
            pop.attributes("-topmost", True)
        except tk.TclError:
            pass
        lb = tk.Listbox(pop, exportselection=False, activestyle="none", width=0, borderwidth=0, takefocus=0)
        try:
            self.app.theme.style_listbox(lb)
        except Exception:
            pass
        lb.pack(fill="both", expand=True)
        lb.bind("<Button-1>", self._click)
        lb.bind("<Motion>", self._hover)
        self.popup, self.listbox = pop, lb

    def _format_row(self, cand: DateCandidate, today: dt.date, visa_days: int) -> tuple[str, int]:
        rem = visa_days - (cand.date - today).days
        visa_tag = f"{rem}d left" if rem >= 0 else f"{rem}d over"
        note_tag = f" [{cand.note}]" if cand.note else ""
        disp = fmt_date(cand.date)
        ctx = cand.context.strip()
        ctx_tag = f"  —  {ctx}" if ctx and ctx.lower() != disp.lower() else ""
        label = f" {disp}  ({visa_tag}){note_tag}{ctx_tag}"
        return label, rem

    def _show(self, cands: list[DateCandidate], visa_days: int) -> None:
        self.items = cands
        self.sel = 0
        if self._hide_job is not None:
            try:
                self.w.after_cancel(self._hide_job)
            except Exception:
                pass
            self._hide_job = None
        if self.popup is None:
            self._build()
        pop, lb = self.popup, self.listbox
        pop.deiconify()
        pop.lift()
        lb.delete(0, "end")
        today = dt.date.today()
        palette = getattr(getattr(self.app, "theme", None), "p", {})
        for i, cand in enumerate(cands):
            label, rem = self._format_row(cand, today, visa_days)
            lb.insert("end", label)
            color = palette.get("err") if rem < 0 else (palette.get("warn") if rem <= 14 else None)
            if color:
                try:
                    lb.itemconfigure(i, foreground=color)
                except tk.TclError:
                    pass
        lb.configure(height=min(len(cands), 10))
        lb.selection_clear(0, "end")
        lb.selection_set(0)
        self._place()

    def _place(self) -> None:
        if self.popup is None or self.listbox is None:
            return
        pop, lb, w = self.popup, self.listbox, self.w
        pop.update_idletasks()
        pw = max(w.winfo_width(), min(580, lb.winfo_reqwidth() + 20))
        ph = pop.winfo_reqheight()
        px = w.winfo_rootx()
        py = w.winfo_rooty() + w.winfo_height() + 1
        try:
            if py + ph > w.winfo_screenheight() - 40:
                py = max(0, w.winfo_rooty() - ph - 2)
            px = max(0, min(px, max(0, w.winfo_screenwidth() - pw - 8)))
        except tk.TclError:
            pass
        pop.wm_geometry(f"{pw}x{ph}+{px}+{py}")

    def _move(self, delta: int) -> None:
        if not self.items or self.listbox is None:
            return
        self.sel = (self.sel + delta) % len(self.items)
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(self.sel)
        self.listbox.see(self.sel)

    def _hover(self, e) -> None:
        if self.listbox is None or not self.items:
            return
        i = self.listbox.nearest(e.y)
        if i != self.sel and 0 <= i < len(self.items):
            self.sel = i
            self.listbox.selection_clear(0, "end")
            self.listbox.selection_set(i)

    def _click(self, e):
        if self._hide_job is not None:
            try:
                self.w.after_cancel(self._hide_job)
            except Exception:
                pass
            self._hide_job = None
        if self.listbox is None or not self.items:
            return "break"
        idx = max(0, min(self.listbox.nearest(e.y), len(self.items) - 1))
        self.accept(idx)
        try:
            self.w.focus_set()
        except tk.TclError:
            pass
        return "break"

    def accept(self, index: int | None = None) -> dt.date | None:
        if not self.items:
            return None
        idx = self.sel if index is None else max(0, min(index, len(self.items) - 1))
        cand = self.items[idx]
        self._raw_text = ""
        self.hide()
        self.var.set(fmt_date(cand.date))
        try:
            self.w.icursor("end")
        except tk.TclError:
            pass
        if self.on_select is not None:
            self.on_select(cand.date)
        return cand.date

    def _focus_out(self, _e=None) -> None:
        if self.items and self._hide_job is None:
            self._hide_job = self.w.after(150, self.hide)

    def hide(self, destroy: bool = False) -> None:
        if self._hide_job is not None:
            try:
                self.w.after_cancel(self._hide_job)
            except Exception:
                pass
            self._hide_job = None
        self.items = []
        if self.popup is not None:
            try:
                if destroy:
                    self.popup.destroy()
                else:
                    self.popup.withdraw()
            except tk.TclError:
                pass
            if destroy:
                self.popup = self.listbox = None

    def _destroy(self, e=None) -> None:
        if e is not None and e.widget is not self.w:
            return
        self._dead = True
        if self._job is not None:
            try:
                self.w.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        self.hide(destroy=True)
