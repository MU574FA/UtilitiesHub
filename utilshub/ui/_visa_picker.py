"""PagePreview and PagePicker dialogs for selecting visa/ticket/passport pages from a multi-page PDF."""
from __future__ import annotations

import threading
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import ttk
from typing import Callable

from PIL import ImageTk

from ..core import visa as V
from ..core import visa_files
from ..core.render import PreviewUnavailable
from ._visa_common import DateField, _bind_close, _grab, _vd
from .thumbs import ThumbItem
from .widgets import Tooltip, safe_after_cancel


@dataclass
class PickResult:
    source: str
    pages: list[int]                                  # 0-based pages of the source
    rotations: dict[int, int] = field(default_factory=dict)
    dates: dict = field(default_factory=dict)         # {"issue": date, "expiry": date} / {"flight": date}
    apply_dates: bool = False
    nationality: str = ""


class PagePreview(ttk.Frame):
    """One page of a file, fitted into the box (rendered in a thread)."""

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent)
        self.app = app
        self.canvas = tk.Canvas(self, highlightthickness=0, width=420, height=520)
        self.canvas.pack(fill="both", expand=True)
        app.theme.style_canvas(self.canvas)
        self._photo = None
        self._token = 0
        self._req: tuple | None = None
        self._after = None
        self.canvas.bind("<Configure>", lambda e: self._later())

    def _later(self) -> None:
        if self._after:
            safe_after_cancel(self, self._after)
        self._after = self.after(150, self.render)

    def show(self, path: str, page: int, rotation: int = 0) -> None:
        self._req = (path, page, rotation)
        self.render()

    def clear(self, message: str = "") -> None:
        self._req = None
        self._token += 1
        self.canvas.delete("all")
        if message:
            self.canvas.create_text(20, 20, anchor="nw", text=message, width=380, fill=self.app.theme.p["muted"])

    def render(self) -> None:
        self._after = None
        if not self._req:
            return
        path, page, rot = self._req
        cw, ch = max(200, self.canvas.winfo_width() - 16), max(200, self.canvas.winfo_height() - 16)
        self._token += 1
        token = self._token

        def work() -> None:
            try:
                w0, h0 = self.app.renderer.page_size(path, page)
                if rot % 180:
                    w0, h0 = h0, w0
                width = max(150, min(cw, int(ch * w0 / max(1.0, h0))))
                img = self.app.renderer.render(path, page, width, rot)
            except Exception as exc:
                img = f"No preview: {exc}"
            self.app.bridge.call(self._done, token, img)

        threading.Thread(target=work, daemon=True).start()

    def _done(self, token: int, img) -> None:
        if token != self._token or not self.winfo_exists():
            return
        self.canvas.delete("all")
        if isinstance(img, str):
            self.canvas.create_text(20, 20, anchor="nw", text=img, width=380, fill=self.app.theme.p["muted"])
            return
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.create_image(self.canvas.winfo_width() // 2, 8, anchor="n", image=self._photo)


class PagePicker:
    """Pick the visa page (or ticket pages) out of a big file.  The file is read in the background; likely pages get a ★
    and the best one is selected.  on_done(PickResult) is called when the user confirms."""

    KIND_TEXT = {"visa": "visa page", "ticket": "ticket page(s)", "passport": "passport page", "other": "page(s)"}

    def __init__(self, tool, person: V.Person, kind: str, source: str, on_done: Callable[[PickResult], None]) -> None:
        vd = _vd()
        self.tool, self.app, self.person, self.kind, self.source, self.on_done = (
            tool, tool.app, person, kind, str(source), on_done,
        )
        self.texts: list[str] = []
        self.scores: list[visa_files.PageScore] = []
        self._scanned = False
        name = Path(self.source).name
        self.win, frame = vd.modal(
            tool.frame, f"Choose the {self.KIND_TEXT.get(kind, 'page')} - {person.name}", width=1180, height=780,
        )
        self.win.minsize(900, 560)
        _bind_close(self.win, self.close)
        self.win.bind("<Return>", lambda e: self.save())
        try:
            self.total = self.app.renderer.page_count(self.source)
        except PreviewUnavailable as exc:
            ttk.Label(frame, text=str(exc), wraplength=520, justify="left").pack(padx=20, pady=20)
            ttk.Button(frame, text="Close", command=self.close).pack()
            self.total = 0
            return

        self._build_top_bar(frame, name)
        bottom = ttk.Frame(frame)                                # packed before the big panes so it keeps its room
        bottom.pack(side="bottom", fill="x", pady=(8, 0))
        self._build_panes(frame, vd)
        self._build_bottom_bar(bottom)
        _grab(self.win)
        self._start_scan()

    def _build_top_bar(self, frame: ttk.Frame, name: str) -> None:
        top = ttk.Frame(frame)
        top.pack(fill="x")
        ttk.Label(top, text=f"{name}  ·  {self.total} page(s)", style="H3.TLabel").pack(side="left")
        self.status = ttk.Label(top, text="Reading the text of the pages…", style="Muted.TLabel")
        self.status.pack(side="left", padx=12)
        right_tools = ttk.Frame(top)
        right_tools.pack(side="right")
        self.find_var = tk.StringVar()
        fe = ttk.Entry(right_tools, textvariable=self.find_var, width=18)
        fe.pack(side="left")
        fe.bind("<Return>", lambda e: (self.find_next(), "break")[1])
        Tooltip(fe, "Search the text of the pages (Enter = next match)")
        ttk.Button(right_tools, text="Find next", style="Tiny.TButton", command=self.find_next).pack(side="left", padx=2)
        self.only_likely = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            right_tools, text="Only likely pages", variable=self.only_likely, command=self._filter,
        ).pack(side="left", padx=8)

    def _build_panes(self, frame: ttk.Frame, vd) -> None:
        paned = ttk.PanedWindow(frame, orient="horizontal")
        paned.pack(fill="both", expand=True, pady=(8, 0))
        left = ttk.Frame(paned)
        paned.add(left, weight=3)
        self.grid_ = vd.ThumbGrid(left, self.app, size=120, toolbar=False)
        self.grid_.pack(fill="both", expand=True)
        self.grid_.delete_selected = lambda: None                # this window never removes pages
        self.grid_.move_selected = self._step                    # arrow keys walk through the pages
        self.grid_.on_select = self._selected
        self.grid_.on_open = lambda it: self.save()
        right = ttk.Frame(paned)
        paned.add(right, weight=2)
        self.preview = vd.PagePreview(right, self.app)
        self.preview.pack(fill="both", expand=True)

        self.items = [ThumbItem(self.source, page=i, label=f"p.{i + 1}") for i in range(self.total)]
        self.grid_.set_items(list(self.items))

    def _build_bottom_bar(self, bottom: ttk.Frame) -> None:
        self.sel_lbl = ttk.Label(bottom, text="Click the page you want (Ctrl / Shift for several).", style="Muted.TLabel")
        self.sel_lbl.pack(anchor="w")
        self.date_fields: dict[str, DateField] = {}
        self.apply_var = tk.BooleanVar(value=False)
        self._detected_nationality = ""
        if self.kind in ("visa", "ticket"):
            drow = ttk.Frame(bottom)
            drow.pack(fill="x", pady=4)
            specs = [("issue", "Issue date"), ("expiry", "Valid until")] if self.kind == "visa" else [("flight", "Flight date")]
            for key, label in specs:
                ttk.Label(drow, text=label).pack(side="left", padx=(0, 4))
                f = DateField(drow, self.tool, None, today_button=False)
                f.pack(side="left", padx=(0, 14))
                self.date_fields[key] = f
            self.apply_chk = ttk.Checkbutton(
                drow,
                text=("Use these dates for this person" if self.kind == "ticket"
                      else "Use these dates for this person (deadline is recalculated)"),
                variable=self.apply_var,
            )
            self.apply_chk.pack(side="left")
        btns = ttk.Frame(bottom)
        btns.pack(fill="x", pady=(4, 0))
        ttk.Button(btns, text="⟲", width=3, style="Tiny.TButton", command=lambda: self.rotate(-90)).pack(side="left")
        ttk.Button(btns, text="⟳", width=3, style="Tiny.TButton", command=lambda: self.rotate(90)).pack(side="left", padx=2)
        ttk.Label(btns, text="turn the selected page", style="Muted.TLabel").pack(side="left", padx=6)
        ttk.Button(btns, text="Save this page", style="Accent.TButton", command=self.save).pack(side="right")
        ttk.Button(btns, text="Cancel", command=self.close).pack(side="right", padx=6)

    # ------------------------------------------------------------------ reading the text
    def _start_scan(self) -> None:
        from ..core import ocr
        cfg = ocr.OcrConfig.from_settings(self.app.settings)
        pages = self.tool.get("find_ocr_pages")
        path = self.source

        def work(_job):
            return visa_files.read_page_texts(path, cfg, pages)

        self.app.jobs.submit(
            work, "Looking for the page", tool=self.tool.id, on_done=self._scan_done,
            on_error=self._scan_failed, serial_key="visa.scan",
        )

    def _scan_failed(self, message: str) -> None:
        if self.win.winfo_exists():
            self.status.configure(text=f"Could not read the text ({message}). Choose the page by looking at it.")

    def _scan_done(self, result) -> None:
        if not self.win.winfo_exists():
            return
        texts, err = result
        self.texts = texts
        self._scanned = True
        self.scores = visa_files.rank_pages(texts, self.kind, self.person.passport_no, self.person.name)
        best = visa_files.likely_pages(self.scores)
        self._likely = {s.page for s in best}
        for s in best:
            if s.page < len(self.items):
                self.items[s.page].label = f"p.{s.page + 1} ★ " + ", ".join(s.reasons[:3])
        if best and not self.grid_.selected():
            self._select([best[0].page])
            self.status.configure(text=f"{len(best)} likely page(s) marked ★ - the best one is selected. Check it on the right.")
        elif best:
            self.status.configure(text=f"{len(best)} likely page(s) marked ★.")
        else:
            has_text = any(t.strip() for t in texts)
            self.status.configure(
                text="No page looks like it - choose it by looking at the pages." if has_text else
                     "No text could be read (a scan without OCR) - choose the page by looking at it."
                     + (f"  {err}" if err else ""),
            )
        self.grid_.redraw()
        if self.grid_.selected():
            self._selected(self.grid_.selected())

    # ------------------------------------------------------------------ selecting
    def _select(self, pages: list[int]) -> None:
        for it in self.items:
            it.selected = it.page in pages
        self.grid_.redraw()
        self._selected(self.grid_.selected())
        if pages:
            self._scroll_to(pages[0])

    def _scroll_to(self, page: int) -> None:
        shown = [it.page for it in self.grid_.items]
        if page not in shown or not self.grid_._pos:
            return
        _x, y, _w, _h = self.grid_._pos[shown.index(page)]
        last = self.grid_._pos[-1]
        total = max(1, last[1] + last[3] + 20)
        try:
            self.grid_.canvas.yview_moveto(max(0.0, (y - 30) / total))
        except tk.TclError:
            pass

    def _step(self, step: int) -> None:
        shown = self.grid_.items
        sel = [i for i, it in enumerate(shown) if it.selected]
        if not shown:
            return
        base = (sel[-1] if step > 0 else sel[0]) if sel else (-1 if step > 0 else len(shown))
        n = max(0, min(len(shown) - 1, base + step))
        self._select([shown[n].page])

    def _selected(self, items: list[ThumbItem]) -> None:
        if not items:
            self.sel_lbl.configure(text="Click the page you want (Ctrl / Shift for several).")
            return
        pages = [it.page for it in items]
        self.sel_lbl.configure(
            text=("Selected: page " if len(pages) == 1 else "Selected: pages ")
                 + ", ".join(str(p + 1) for p in pages[:12]) + (" …" if len(pages) > 12 else ""),
        )
        self.preview.show(self.source, pages[0], items[0].rotation)
        if pages[0] < len(self.texts):
            if self.kind in ("visa", "passport"):
                self._detected_nationality = visa_files.detect_page_nationality(self.texts[pages[0]])
            if self.date_fields:
                found = visa_files.suggest_dates(self.texts[pages[0]], self.kind, self.tool.today())
                filled = False
                for key, f in self.date_fields.items():
                    f.set(found.get(key))
                    filled = filled or bool(found.get(key))
                if filled:
                    current = V.to_date(self.person.visa_issue if self.kind == "visa" else self.person.flight_date)
                    self.apply_var.set(current is None)           # a person without dates gets them filled in

    def rotate(self, degrees: int) -> None:
        self.grid_.rotate_selected(degrees)
        sel = self.grid_.selected()
        if sel:
            self.preview.show(self.source, sel[0].page, sel[0].rotation)

    def find_next(self) -> None:
        q = self.find_var.get().strip().lower()
        if not q or not self.texts:
            return
        sel = self.grid_.selected()
        start = (sel[-1].page + 1) if sel else 0
        order = list(range(start, len(self.texts))) + list(range(0, start))
        hit = next((p for p in order if q in self.texts[p].lower()), None)
        if hit is None:
            self.status.configure(text=f"'{q}' was not found in the text of the pages.")
        else:
            self._select([hit])

    def _filter(self) -> None:
        if self.only_likely.get() and getattr(self, "_likely", None):
            self.grid_.set_items([it for it in self.items if it.page in self._likely])
        else:
            self.grid_.set_items(list(self.items))

    # ------------------------------------------------------------------ result
    def save(self) -> None:
        vd = _vd()
        chosen = self.grid_.selected()
        if not chosen:
            vd.info(self.win, "Click the page you want first.")
            return
        for f in self.date_fields.values():
            if not f.valid():
                vd.error(self.win, "One of the dates is not a date. Correct it or clear the box.")
                return
        dates = {k: f.get_date() for k, f in self.date_fields.items() if f.get_date()}
        apply_nat = self._detected_nationality if (self.kind == "passport" or self.apply_var.get()) else ""
        result = PickResult(
            self.source, sorted(it.page for it in chosen),
            {it.page: it.rotation for it in chosen if it.rotation % 360}, dates,
            bool(self.apply_var.get() and dates), nationality=apply_nat,
        )
        self.close()
        self.on_done(result)

    def close(self) -> None:
        self.win.destroy()
