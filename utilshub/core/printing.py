"""Cross-platform printing engine (no Tk): printer discovery, spooler control, WYSIWYG PDF composer & Win32 GDI."""
from __future__ import annotations

import ctypes
import logging
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from PIL import Image

from . import arabic
from ._pdf_backend import FITZ_LOCK, fitz
from ._printing_compose import (
    _convert_pdf_grayscale,
    _format_stamp,
    _item_effective_indices,
    _nup_grid,
    _oriented_paper,
    _paper_points,
    _place_page_in_cell,
    _text_to_pdf_doc,
    compose_print_pdf,
    count_file_pages,
    draw_separator_page,
    estimate_sheets,
    parse_page_range,
    select_page_indices,
    sort_print_items,
    source_to_pdf_doc,
)
from ._printing_win32 import (
    _DUPLEX_WIN_MAP,
    _PAPER_WIN_MAP,
    IS_MAC,
    IS_WINDOWS,
    _blit_pil_to_dc,
    _create_printer_dc,
    _decode_flags,
    cancel_print_job,
    default_printer,
    list_print_jobs,
    list_printers,
    open_printer_properties,
    open_printer_queue,
    pause_printer,
)
from .settings import temp_dir

if IS_WINDOWS:
    from ._printing_win32 import (
        _BITMAPINFOHEADER,
        _DEVMODEW_HEAD,
        _DOCINFOW,
        _JOB_INFO_1W,
        _JOB_STATUS_MAP,
        _PRINTER_INFO_2W,
        _PRINTER_STATUS_MAP,
        _SYSTEMTIME,
        _gdi32,
        _shell32,
        _winspool,
        wintypes,
    )

log = logging.getLogger(__name__)

TEXT_EXTS = {".txt", ".md", ".csv", ".log", ".json", ".xml", ".ini", ".cfg", ".py", ".html", ".htm", ".yaml", ".yml"}

PAPER_SIZES: list[tuple[str, str]] = [
    ("default", "Printer default (A4 preview)"),
    ("a4", "A4 (210 × 297 mm)"),
    ("letter", "Letter (8.5 × 11 in)"),
    ("legal", "Legal (8.5 × 14 in)"),
    ("a5", "A5 (148 × 210 mm)"),
]

DUPLEX_MODES: list[tuple[str, str]] = [
    ("simplex", "One-sided (Simplex)"),
    ("long", "Two-sided (Flip on long edge)"),
    ("short", "Two-sided (Flip on short edge)"),
]

COLOR_MODES: list[tuple[str, str]] = [
    ("color", "Color"),
    ("grayscale", "Grayscale / Black & White"),
]

ORIENTATIONS: list[tuple[str, str]] = [
    ("auto", "Auto (match page)"),
    ("portrait", "Portrait"),
    ("landscape", "Landscape"),
]

SCALE_MODES: list[tuple[str, str]] = [
    ("fit", "Fit to page"),
    ("shrink", "Shrink oversized only"),
    ("actual", "Actual size (100%)"),
    ("fill", "Fill page (crop edges)"),
]

PAGE_SCOPES: list[tuple[str, str]] = [
    ("all", "All pages"),
    ("first", "First page only"),
    ("range", "Custom range"),
]

PAGE_SUBSETS: list[tuple[str, str]] = [
    ("all", "All pages"),
    ("odd", "Odd pages only"),
    ("even", "Even pages only"),
]

SEPARATOR_MODES: list[tuple[str, str]] = [
    ("none", "None"),
    ("per_name", "Cover sheet per person / name"),
    ("per_file", "Cover sheet before each file"),
]

JOB_MODES: list[tuple[str, str]] = [
    ("combined", "Combined single print job"),
    ("per_name", "Separate job per person / name"),
    ("per_file", "Separate job per file"),
]

PRINT_METHODS: list[tuple[str, str]] = [
    ("direct", "Direct engine (full layout & options)"),
    ("shell", "System default app (shell print)"),
]

SORT_ORDERS: list[tuple[str, str]] = [
    ("keep", "Keep list order"),
    ("name", "Sort by person / name"),
    ("file", "Sort by file name"),
    ("type", "Sort by file type"),
]


class PrintError(Exception):
    """A user-facing printing failure."""


@dataclass
class PrinterInfo:
    name: str
    driver: str = ""
    port: str = ""
    status: str = "Ready"
    is_default: bool = False
    is_shared: bool = False
    jobs: int = 0
    comment: str = ""


@dataclass
class PrintJobInfo:
    job_id: int
    document: str
    owner: str = ""
    pages: int = 0
    status: str = ""


@dataclass
class PrintItem:
    path: Path
    label: str = ""
    copies: int = 0            # 0 = use global settings.copies
    page_range: str = ""       # "" = use global settings.page_scope / page_range
    enabled: bool = True
    page_count: int | None = None


@dataclass
class PrintSettings:
    printer: str = ""
    copies: int = 1
    collate: bool = True
    duplex: str = "simplex"           # simplex | long | short
    color_mode: str = "color"         # color | grayscale
    orientation: str = "auto"         # auto | portrait | landscape
    paper_size: str = "default"       # default | a4 | letter | legal | a5
    scale_mode: str = "fit"           # fit | fill | actual | shrink
    margin_mm: float = 6.0
    margin_left_mm: float | None = None
    margin_top_mm: float | None = None
    margin_right_mm: float | None = None
    margin_bottom_mm: float | None = None
    nup: int = 1                      # 1 | 2 | 4
    nup_border: bool = True
    page_scope: str = "all"           # all | first | range
    page_range: str = ""
    page_subset: str = "all"          # all | odd | even
    reverse_order: bool = False
    separator: str = "none"           # none | per_name | per_file
    header_text: str = ""
    footer_text: str = ""
    job_mode: str = "combined"        # combined | per_file | per_name
    method: str = "direct"            # direct | shell
    delay_seconds: float = 0.0
    wait_for_job: bool = False
    dpi: int = 200
    libreoffice_cmd: str = ""

    def margins_mm(self) -> tuple[float, float, float, float]:
        """Return (left, top, right, bottom) margins in mm."""
        base = max(0.0, float(self.margin_mm if self.margin_mm is not None else 6.0))
        return tuple(
            max(0.0, float(v if v is not None else base))
            for v in (self.margin_left_mm, self.margin_top_mm, self.margin_right_mm, self.margin_bottom_mm)
        )  # type: ignore[return-value]


@dataclass
class ComposedPrint:
    pdf_path: Path
    total_sheets: int
    source_pages: int
    file_pages: dict[str, int] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    sheet_labels: list[str] = field(default_factory=list)
    sheet_groups: list[tuple[str, str]] = field(default_factory=list)
    unfiltered_sheets: int = 0


@dataclass
class PrintSummary:
    total_files: int
    printed_files: int
    failed_files: int
    total_sheets: int
    errors: list[tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False


# --------------------------------------------------------------------------- Direct GDI & system shell printing
def _sleep_with_cancel(
    seconds: float,
    cancelled: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
    done_n: int = 0,
    total_n: int = 0,
    label: str = "",
) -> bool:
    """Sleep for `seconds` in small steps, reporting countdown and returning False if cancelled."""
    total = max(0.0, float(seconds or 0.0))
    if total <= 0:
        return not (cancelled and cancelled())
    deadline = time.monotonic() + total
    last_reported = -1.0
    while True:
        if cancelled and cancelled():
            return False
        rem = deadline - time.monotonic()
        if rem <= 0:
            return True
        if progress_cb and (last_reported < 0 or (last_reported - rem) >= 0.4 or rem <= 0.2):
            last_reported = rem
            target = f" before {label}" if label else ""
            progress_cb(done_n, total_n, f"Waiting {rem:.1f}s{target}…")
        time.sleep(min(0.1, rem))


def _wait_for_spooler_job(
    printer: str,
    job_id: int,
    cancelled: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
    done_n: int = 0,
    total_n: int = 0,
    timeout: float = 120.0,
) -> bool:
    """Wait until `job_id` leaves the printer's spooler queue (or timeout/cancel)."""
    if not IS_WINDOWS or job_id <= 0 or not printer:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancelled and cancelled():
            return False
        jobs = list_print_jobs(printer)
        if not any(j.job_id == job_id for j in jobs):
            return True
        if progress_cb:
            progress_cb(done_n, total_n, f"Waiting for printer (job #{job_id})…")
        time.sleep(0.4)
    return True


def print_pdf_direct(
    pdf_path: Path,
    settings: PrintSettings,
    job_name: str = "Utils Hub Print",
    copies: int = 1,
    collate: bool = True,
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    output_file: str | None = None,
) -> int:
    """Send a composed PDF directly to the printer (Win32 GDI on Windows, `lp` on POSIX). Returns pages sent."""
    printer = (settings.printer or "").strip() or default_printer()
    if not printer:
        raise PrintError("No printer is selected and no system default printer is configured.")

    if not IS_WINDOWS:
        cmd = ["lp", "-d", printer, "-n", str(max(1, copies)), "-t", job_name]
        if settings.duplex == "long":
            cmd += ["-o", "sides=two-sided-long-edge"]
        elif settings.duplex == "short":
            cmd += ["-o", "sides=two-sided-short-edge"]
        else:
            cmd += ["-o", "sides=one-sided"]
        if settings.paper_size in ("a4", "letter", "legal", "a5"):
            cmd += ["-o", f"media={settings.paper_size}"]
        if not collate:
            cmd += ["-o", "Collate=False"]
        cmd.append(str(pdf_path))
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise PrintError(res.stderr.strip() or "lp failed.")
        with FITZ_LOCK, fitz.open(pdf_path) as d:
            return len(d) * max(1, copies)

    with FITZ_LOCK, fitz.open(pdf_path) as doc:
        n_pages = len(doc)
        if n_pages == 0:
            return 0
        n_copies = max(1, int(copies or 1))
        if collate:
            page_seq = list(range(n_pages)) * n_copies
        else:
            page_seq = [i for i in range(n_pages) for _ in range(n_copies)]

        hdc = _create_printer_dc(printer, settings)
        doc_started = False
        aborted = False
        completed = False
        job_id = 0
        sent = 0
        try:
            horz = _gdi32.GetDeviceCaps(hdc, 8)   # HORZRES
            vert = _gdi32.GetDeviceCaps(hdc, 10)  # VERTRES
            dpix = _gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
            dpiy = _gdi32.GetDeviceCaps(hdc, 90)  # LOGPIXELSY
            render_dpi = max(72, min(int(settings.dpi or 200), max(dpix, dpiy, 150)))
            zoom = render_dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            cs = fitz.csGRAY if settings.color_mode == "grayscale" else fitz.csRGB

            di = _DOCINFOW()
            di.cbSize = ctypes.sizeof(_DOCINFOW)
            di.lpszDocName = job_name[:200]
            di.lpszOutput = output_file
            di.lpszDatatype = None
            di.fwType = 0

            job_id = _gdi32.StartDocW(hdc, ctypes.byref(di))
            if job_id <= 0:
                raise PrintError(f"StartDocW failed for '{printer}' (error {ctypes.get_last_error()}).")
            doc_started = True

            for step, p_idx in enumerate(page_seq, 1):
                if cancelled and cancelled():
                    aborted = True
                    break
                if progress_cb:
                    progress_cb(step, len(page_seq), f"{job_name} (sheet {step}/{len(page_seq)})")
                if _gdi32.StartPage(hdc) <= 0:
                    raise PrintError(f"StartPage failed on sheet {step} (error {ctypes.get_last_error()}).")
                try:
                    pix = doc[p_idx].get_pixmap(matrix=mat, colorspace=cs, alpha=False)
                    mode = "L" if cs == fitz.csGRAY else "RGB"
                    pil_img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
                    _blit_pil_to_dc(hdc, pil_img, horz, vert)
                finally:
                    _gdi32.EndPage(hdc)
                sent += 1

            if aborted:
                _gdi32.AbortDoc(hdc)
            else:
                _gdi32.EndDoc(hdc)
                completed = True
        except Exception:
            if doc_started and not aborted:
                try:
                    _gdi32.AbortDoc(hdc)
                except (OSError, ctypes.ArgumentError):
                    log.debug("AbortDoc failed during error recovery", exc_info=True)
            raise
        finally:
            _gdi32.DeleteDC(hdc)

        if completed and settings.wait_for_job and job_id > 0 and not output_file:
            _wait_for_spooler_job(printer, job_id, cancelled=cancelled, progress_cb=progress_cb)
        return sent


def print_file_shell(path: Path, printer: str = "") -> None:
    """Ask the OS shell / associated app to print `path`."""
    if not path.is_file():
        raise PrintError(f"File not found: {path}")
    if IS_WINDOWS:
        verb = "printto" if printer else "print"
        params = f'"{printer}"' if printer else None
        rc = _shell32.ShellExecuteW(None, verb, str(path), params, None, 0)
        if rc <= 32:
            raise PrintError(f"No default print handler is registered for '{path.suffix}' (code {rc}).")
    else:
        cmd = ["lp"] + (["-d", printer] if printer else []) + [str(path)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode != 0:
            raise PrintError(res.stderr.strip() or "lp failed.")


def print_test_page(printer: str) -> None:
    """Generate and print a crisp 1-page diagnostic test page."""
    printer = (printer or "").strip() or default_printer()
    if not printer:
        raise PrintError("No printer selected.")
    with tempfile.TemporaryDirectory(dir=temp_dir(), ignore_cleanup_errors=True) as tmp:
        pdf_path = Path(tmp) / "test-page.pdf"
        with FITZ_LOCK:
            doc = fitz.open()
            pw, ph = fitz.paper_size("a4")
            pg = doc.new_page(width=pw, height=ph)
            pg.draw_rect(fitz.Rect(24, 24, pw - 24, ph - 24), color=(0.2, 0.35, 0.7), width=1.5)
            arabic.draw_text(pg, 44, 62, "Utils Hub — Printer Test Page", size=20, bold=True, color=(0.12, 0.25, 0.55))
            arabic.draw_text(pg, 44, 88, f"Printer: {printer}", size=12)
            arabic.draw_text(pg, 44, 108, f"Printed: {datetime.now():%Y-%m-%d %H:%M:%S}", size=10.5, color=(0.35, 0.35, 0.4))
            arabic.draw_text(pg, 44, 140, "Arabic text test: اختبار الطباعة باللغة العربية — ١٢٣٤٥", size=13, right=pw - 44)
            for i in range(6):
                shade = i / 5.0
                x0 = 44 + i * 82
                pg.draw_rect(fitz.Rect(x0, 170, x0 + 74, 200), color=(0.2, 0.2, 0.2), fill=(shade, shade, shade))
            doc.save(str(pdf_path))
            doc.close()
        s = PrintSettings(printer=printer, dpi=200)
        print_pdf_direct(pdf_path, s, job_name="Utils Hub Test Page")


def _print_batch_shell(
    indexed: list[tuple[int, PrintItem]],
    eff_settings: PrintSettings,
    printer: str,
    delay: float,
    progress_cb: Callable[[int, int, str], None] | None,
    item_status_cb: Callable[[int, str], None] | None,
    cancelled: Callable[[], bool] | None,
) -> PrintSummary:
    errors: list[tuple[str, str]] = []
    printed_files = 0
    total_sheets = 0
    n_copies = max(1, int(eff_settings.copies or 1))

    for step, (orig_i, it) in enumerate(indexed, 1):
        if cancelled and cancelled():
            return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
        if item_status_cb:
            item_status_cb(orig_i, "Printing…")
        if progress_cb:
            progress_cb(step, len(indexed), it.path.name)
        try:
            cnt = max(1, int(it.copies)) if it.copies > 0 else 1
            total_runs = cnt * n_copies
            for run_i in range(total_runs):
                if cancelled and cancelled():
                    return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
                print_file_shell(it.path, printer)
                is_last = (step == len(indexed) and run_i == total_runs - 1)
                if delay > 0 and not is_last:
                    nxt_lbl = it.path.name if run_i + 1 < total_runs else indexed[step][1].path.name
                    if not _sleep_with_cancel(delay, cancelled, progress_cb, step, len(indexed), nxt_lbl):
                        return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
            printed_files += 1
            total_sheets += (it.page_count or 1) * cnt * n_copies
            if item_status_cb:
                item_status_cb(orig_i, "Sent ✔")
        except Exception as exc:
            log.debug("Shell print failed for %s", it.path, exc_info=True)
            errors.append((it.path.name, str(exc)))
            if item_status_cb:
                item_status_cb(orig_i, "Failed ✘")
    return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors)


def _print_batch_combined(
    indexed: list[tuple[int, PrintItem]],
    eff_settings: PrintSettings,
    tmp_dir: Path,
    delay: float,
    progress_cb: Callable[[int, int, str], None] | None,
    item_status_cb: Callable[[int, str], None] | None,
    cancelled: Callable[[], bool] | None,
    excluded_sheets: set[int] | None,
) -> PrintSummary:
    errors: list[tuple[str, str]] = []
    printed_files = 0
    total_sheets = 0

    for orig_i, _it in indexed:
        if item_status_cb:
            item_status_cb(orig_i, "Composing…")
    out_pdf = tmp_dir / "combined.pdf"
    comp = compose_print_pdf(
        [it for _, it in indexed],
        eff_settings,
        out_pdf,
        progress_cb=progress_cb,
        cancelled=cancelled,
        include_copies=False,
        include_item_copies=True,
        excluded_sheets=excluded_sheets,
    )
    skipped_names = {name: msg for name, msg in comp.skipped}
    for orig_i, it in indexed:
        if it.path.name in skipped_names:
            errors.append((it.path.name, skipped_names[it.path.name]))
            if item_status_cb:
                item_status_cb(orig_i, "Failed ✘")
        elif item_status_cb:
            item_status_cb(orig_i, "Printing…")

    if cancelled and cancelled():
        return PrintSummary(len(indexed), 0, len(errors), 0, errors, cancelled=True)

    n_copies = max(1, int(eff_settings.copies or 1))
    if delay > 0 and n_copies > 1:
        for cp_i in range(1, n_copies + 1):
            if cancelled and cancelled():
                break
            sent = print_pdf_direct(
                comp.pdf_path,
                eff_settings,
                job_name=f"Utils Hub - {indexed[0][1].path.name} ({cp_i}/{n_copies})",
                copies=1,
                collate=eff_settings.collate,
                progress_cb=progress_cb,
                cancelled=cancelled,
            )
            total_sheets += sent
            if cp_i < n_copies:
                if not _sleep_with_cancel(delay, cancelled, progress_cb, cp_i, n_copies, f"copy {cp_i + 1}/{n_copies}"):
                    break
    else:
        sent = print_pdf_direct(
            comp.pdf_path,
            eff_settings,
            job_name=f"Utils Hub - {len(indexed) - len(comp.skipped)} file(s)",
            copies=eff_settings.copies,
            collate=eff_settings.collate,
            progress_cb=progress_cb,
            cancelled=cancelled,
        )
        total_sheets += sent

    was_cancelled = bool(cancelled and cancelled())
    for orig_i, it in indexed:
        if it.path.name not in skipped_names:
            if was_cancelled:
                if item_status_cb:
                    item_status_cb(orig_i, "Cancelled")
            else:
                printed_files += 1
                if item_status_cb:
                    item_status_cb(orig_i, "Sent ✔")
    return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=was_cancelled)


def _print_batch_split(
    indexed: list[tuple[int, PrintItem]],
    eff_settings: PrintSettings,
    eff_mode: str,
    printer: str,
    tmp_dir: Path,
    delay: float,
    progress_cb: Callable[[int, int, str], None] | None,
    item_status_cb: Callable[[int, str], None] | None,
    cancelled: Callable[[], bool] | None,
    excluded_sheets: set[int] | None,
) -> PrintSummary:
    errors: list[tuple[str, str]] = []
    printed_files = 0
    total_sheets = 0

    if eff_mode == "per_name":
        groups: dict[str, list[tuple[int, PrintItem]]] = {}
        for orig_i, it in indexed:
            groups.setdefault(it.label or it.path.stem, []).append((orig_i, it))
        group_items = list(groups.items())
        offset = 0
        for g_idx, (lbl, grp) in enumerate(group_items, 1):
            if cancelled and cancelled():
                return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
            for orig_i, _ in grp:
                if item_status_cb:
                    item_status_cb(orig_i, "Printing…")
            if progress_cb:
                progress_cb(g_idx, len(group_items), lbl)
            did_print = False
            try:
                out_pdf = tmp_dir / f"grp-{g_idx}.pdf"
                comp = compose_print_pdf(
                    [it for _, it in grp], eff_settings, out_pdf,
                    include_copies=False, include_item_copies=True,
                    excluded_sheets=excluded_sheets, sheet_offset=offset, allow_empty=True,
                )
                offset += comp.unfiltered_sheets
                if comp.total_sheets == 0:
                    for orig_i, _ in grp:
                        if item_status_cb:
                            item_status_cb(orig_i, "Skipped (0 pages)")
                    continue
                skipped_names = {n: m for n, m in comp.skipped}
                sent = print_pdf_direct(
                    comp.pdf_path,
                    eff_settings,
                    job_name=f"Utils Hub - {lbl}",
                    copies=eff_settings.copies,
                    collate=eff_settings.collate,
                    progress_cb=progress_cb,
                    cancelled=cancelled,
                )
                total_sheets += sent
                did_print = True
                for orig_i, it in grp:
                    if it.path.name in skipped_names:
                        errors.append((it.path.name, skipped_names[it.path.name]))
                        if item_status_cb:
                            item_status_cb(orig_i, "Failed ✘")
                    else:
                        printed_files += 1
                        if item_status_cb:
                            item_status_cb(orig_i, "Sent ✔")
            except Exception as exc:
                log.debug("Per-name print failed for group %s", lbl, exc_info=True)
                for orig_i, it in grp:
                    errors.append((it.path.name, str(exc)))
                    if item_status_cb:
                        item_status_cb(orig_i, "Failed ✘")
            if did_print and delay > 0 and g_idx < len(group_items):
                nxt_lbl = group_items[g_idx][0]
                if not _sleep_with_cancel(delay, cancelled, progress_cb, g_idx, len(group_items), nxt_lbl):
                    return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
        return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors)

    # eff_mode == "per_file"
    offset = 0
    for step, (orig_i, it) in enumerate(indexed, 1):
        if cancelled and cancelled():
            return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
        if item_status_cb:
            item_status_cb(orig_i, "Printing…")
        if progress_cb:
            progress_cb(step, len(indexed), it.path.name)
        did_print = False
        try:
            out_pdf = tmp_dir / f"file-{step}.pdf"
            comp = compose_print_pdf(
                [it], eff_settings, out_pdf,
                include_copies=False,
                excluded_sheets=excluded_sheets,
                sheet_offset=offset,
                allow_empty=True,
            )
            offset += comp.unfiltered_sheets
            if comp.total_sheets == 0:
                if item_status_cb:
                    item_status_cb(orig_i, "Skipped (0 pages)")
                continue
            item_copies = (max(1, int(it.copies)) if it.copies > 0 else 1) * max(1, int(eff_settings.copies or 1))
            if delay > 0 and item_copies > 1:
                for cp_i in range(1, item_copies + 1):
                    if cancelled and cancelled():
                        return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
                    sent = print_pdf_direct(
                        comp.pdf_path, eff_settings,
                        job_name=f"{it.path.name} ({cp_i}/{item_copies})",
                        copies=1, collate=eff_settings.collate, cancelled=cancelled,
                    )
                    total_sheets += sent
                    if cp_i < item_copies:
                        if not _sleep_with_cancel(delay, cancelled, progress_cb, step, len(indexed), f"{it.path.name} copy {cp_i + 1}"):
                            return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
            else:
                sent = print_pdf_direct(
                    comp.pdf_path,
                    eff_settings,
                    job_name=it.path.name,
                    copies=item_copies,
                    collate=eff_settings.collate,
                    cancelled=cancelled,
                )
                total_sheets += sent
            printed_files += 1
            did_print = True
            if item_status_cb:
                item_status_cb(orig_i, "Sent ✔")
        except PrintError as exc:
            # Fall back to shell print if extension isn't supported by direct composer
            if "Unsupported file type" in str(exc):
                try:
                    print_file_shell(it.path, printer)
                    printed_files += 1
                    total_sheets += 1
                    did_print = True
                    if item_status_cb:
                        item_status_cb(orig_i, "Sent (shell) ✔")
                except Exception as sexc:
                    log.debug("Shell fallback failed for %s", it.path, exc_info=True)
                    errors.append((it.path.name, str(sexc)))
                    if item_status_cb:
                        item_status_cb(orig_i, "Failed ✘")
            else:
                errors.append((it.path.name, str(exc)))
                if item_status_cb:
                    item_status_cb(orig_i, "Failed ✘")
        except Exception as exc:
            log.debug("Per-file print failed for %s", it.path, exc_info=True)
            errors.append((it.path.name, str(exc)))
            if item_status_cb:
                item_status_cb(orig_i, "Failed ✘")
        if did_print and delay > 0 and step < len(indexed):
            nxt_lbl = indexed[step][1].path.name
            if not _sleep_with_cancel(delay, cancelled, progress_cb, step, len(indexed), nxt_lbl):
                return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors, cancelled=True)
    return PrintSummary(len(indexed), printed_files, len(errors), total_sheets, errors)


def print_batch(
    items: list[PrintItem],
    settings: PrintSettings,
    progress_cb: Callable[[int, int, str], None] | None = None,
    item_status_cb: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    excluded_sheets: set[int] | None = None,
) -> PrintSummary:
    """Print `items` according to `settings` (combined, per-name, per-file, or shell)."""
    indexed = [(i, it) for i, it in enumerate(items) if it.enabled]
    if not indexed:
        raise PrintError("No files are ticked for printing.")

    printer = (settings.printer or "").strip() or default_printer()
    if not printer:
        raise PrintError("No printer selected and no system default printer is configured.")
    eff_settings = PrintSettings(**{**settings.__dict__, "printer": printer})
    delay = max(0.0, float(eff_settings.delay_seconds or 0.0))

    if eff_settings.method == "shell":
        return _print_batch_shell(
            indexed, eff_settings, printer, delay, progress_cb, item_status_cb, cancelled,
        )

    # When delay > 0 in combined mode with multiple files, split per-name / per-file so each job pauses in between
    eff_mode = eff_settings.job_mode
    if eff_mode == "combined" and delay > 0 and len(indexed) > 1:
        eff_mode = "per_name" if eff_settings.separator == "per_name" else "per_file"

    with tempfile.TemporaryDirectory(dir=temp_dir(), ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        if eff_mode == "combined":
            return _print_batch_combined(
                indexed, eff_settings, tmp_dir, delay, progress_cb, item_status_cb, cancelled, excluded_sheets,
            )
        return _print_batch_split(
            indexed, eff_settings, eff_mode, printer, tmp_dir, delay,
            progress_cb, item_status_cb, cancelled, excluded_sheets,
        )
