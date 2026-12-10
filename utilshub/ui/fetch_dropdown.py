"""Shared base class for auto-detecting dropdown popups attached to Tk Entry / Combobox widgets."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

from .widgets import safe_after_cancel

_NAV_KEYS = {
    "Up", "Down", "Left", "Right", "Home", "End", "Prior", "Next", "Tab", "ISO_Left_Tab",
    "Return", "KP_Enter", "Escape", "Shift_L", "Shift_R", "Control_L", "Control_R",
    "Alt_L", "Alt_R", "Meta_L", "Meta_R", "Caps_Lock", "Num_Lock", "Scroll_Lock",
    "Super_L", "Super_R", "Win_L", "Win_R", "F1", "F2", "F3", "F4", "F5", "F6",
    "F7", "F8", "F9", "F10", "F11", "F12", "Insert", "Menu",
}
_CTRL = 0x4


class BaseFetchDropdown:
    """Watches an Entry/Combobox for pasted/typed text and offers a selectable dropdown popup."""

    _key_release_delay_ms: int = 20
    _max_rows: int = 10
    _max_popup_width: int = 580

    def __init__(
        self,
        app,
        widget: ttk.Entry,
        var: tk.StringVar,
        on_select: Callable[[Any], None] | None = None,
    ) -> None:
        self.app = app
        self.w = widget
        self.var = var
        self.on_select = on_select
        self.popup: tk.Toplevel | None = None
        self.listbox: tk.Listbox | None = None
        self.items: list[Any] = []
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

    # ------------------------------------------------------------------ subclass hooks
    def _detect(self, text: str, *, force: bool) -> list[Any]:
        raise NotImplementedError

    def _format_candidate(self, cand: Any, palette: dict[str, str]) -> tuple[str, str | None]:
        raise NotImplementedError

    def _candidate_value(self, cand: Any) -> Any:
        return cand

    def _text_for_var(self, value: Any) -> str:
        return str(value)

    def _on_down_closed(self) -> bool:
        return False

    # ------------------------------------------------------------------ widget events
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
        elif key == "Down" and self._on_down_closed():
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
        self._later(delay_ms=self._key_release_delay_ms, use_raw=False)

    def _force(self, _e=None):
        if not self._dead:
            self.detect_from_text(self._raw_text or self.var.get(), force=True)
        return "break"

    def _later(self, delay_ms: int = 20, use_raw: bool = False) -> None:
        if self._job is not None:
            safe_after_cancel(self.w, self._job)
        self._job = self.w.after(delay_ms, lambda: self._refresh(use_raw=use_raw))

    def _refresh(self, use_raw: bool = False) -> None:
        self._job = None
        if self._dead:
            return
        text = self._raw_text if (use_raw and self._raw_text) else self.var.get()
        self.detect_from_text(text, force=False)

    def detect_from_text(self, text: str, force: bool = False) -> list[Any]:
        if self._dead:
            return []
        cands = self._detect(text, force=force)
        if not cands:
            self.hide()
            return []
        self._show(cands)
        return cands

    # ------------------------------------------------------------------ popup lifecycle
    def _build(self) -> None:
        pop = tk.Toplevel(self.w)
        pop.wm_overrideredirect(True)
        try:
            pop.attributes("-topmost", True)
        except tk.TclError:
            pass
        lb = tk.Listbox(pop, exportselection=False, activestyle="none", width=0, borderwidth=0, takefocus=0)
        theme = getattr(self.app, "theme", None)
        if theme is not None and hasattr(theme, "style_listbox"):
            try:
                theme.style_listbox(lb)
            except tk.TclError:
                pass
        lb.pack(fill="both", expand=True)
        lb.bind("<Button-1>", self._click)
        lb.bind("<Motion>", self._hover)
        self.popup, self.listbox = pop, lb

    def _show(self, cands: list[Any]) -> None:
        self.items = cands
        self.sel = 0
        if self._hide_job is not None:
            safe_after_cancel(self.w, self._hide_job)
            self._hide_job = None
        if self.popup is None:
            self._build()
        pop, lb = self.popup, self.listbox
        pop.deiconify()
        pop.lift()
        lb.delete(0, "end")
        palette = getattr(getattr(self.app, "theme", None), "p", {})
        for i, cand in enumerate(cands):
            label, color = self._format_candidate(cand, palette)
            lb.insert("end", label)
            if color:
                try:
                    lb.itemconfigure(i, foreground=color)
                except tk.TclError:
                    pass
        lb.configure(height=min(len(cands), self._max_rows))
        lb.selection_clear(0, "end")
        lb.selection_set(0)
        self._place()

    def _place(self) -> None:
        if self.popup is None or self.listbox is None:
            return
        pop, lb, w = self.popup, self.listbox, self.w
        pop.update_idletasks()
        pw = max(w.winfo_width(), min(self._max_popup_width, lb.winfo_reqwidth() + 20))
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
            safe_after_cancel(self.w, self._hide_job)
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

    def accept(self, index: int | None = None):
        if not self.items:
            return None
        idx = self.sel if index is None else max(0, min(index, len(self.items) - 1))
        cand = self.items[idx]
        value = self._candidate_value(cand)
        self._raw_text = ""
        self.hide()
        self.var.set(self._text_for_var(value))
        try:
            self.w.icursor("end")
        except tk.TclError:
            pass
        if self.on_select is not None:
            self.on_select(value)
        return value

    def _focus_out(self, _e=None) -> None:
        if self.items and self._hide_job is None:
            self._hide_job = self.w.after(150, self.hide)

    def hide(self, destroy: bool = False) -> None:
        if self._hide_job is not None:
            safe_after_cancel(self.w, self._hide_job)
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
            safe_after_cancel(self.w, self._job)
            self._job = None
        self.hide(destroy=True)
