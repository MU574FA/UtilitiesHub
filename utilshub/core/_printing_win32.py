"""Win32 ctypes bindings, printer discovery, spooler control, and GDI device-context helpers."""
from __future__ import annotations

import ctypes
import logging
import re
import subprocess
import sys
from typing import TYPE_CHECKING

from PIL import Image

if TYPE_CHECKING:
    from .printing import PrinterInfo, PrintJobInfo, PrintSettings

_log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"

_PAPER_WIN_MAP = {"a4": 9, "letter": 1, "legal": 5, "a5": 11}
_DUPLEX_WIN_MAP = {"simplex": 1, "long": 2, "short": 3}  # DMDUP_SIMPLEX=1, VERTICAL=2, HORIZONTAL=3

if IS_WINDOWS:
    from ctypes import wintypes

    _PRINTER_STATUS_MAP = (
        (0x00000001, "Paused"),
        (0x00000002, "Error"),
        (0x00000004, "Deleting"),
        (0x00000008, "Paper Jam"),
        (0x00000010, "Paper Out"),
        (0x00000020, "Manual Feed"),
        (0x00000040, "Paper Problem"),
        (0x00000080, "Offline"),
        (0x00000400, "Printing"),
        (0x00000800, "Output Bin Full"),
        (0x00001000, "Not Available"),
        (0x00002000, "Waiting"),
        (0x00004000, "Processing"),
        (0x00020000, "Toner Low"),
        (0x00040000, "No Toner"),
        (0x00100000, "User Intervention"),
        (0x00400000, "Door Open"),
    )

    _JOB_STATUS_MAP = (
        (0x0001, "Paused"),
        (0x0002, "Error"),
        (0x0004, "Deleting"),
        (0x0008, "Spooling"),
        (0x0010, "Printing"),
        (0x0020, "Offline"),
        (0x0040, "Paper Out"),
        (0x0080, "Printed"),
        (0x0100, "Deleted"),
        (0x0200, "Blocked"),
        (0x0400, "Intervention"),
    )

    class _PRINTER_INFO_2W(ctypes.Structure):
        _fields_ = [
            ("pServerName", wintypes.LPWSTR),
            ("pPrinterName", wintypes.LPWSTR),
            ("pShareName", wintypes.LPWSTR),
            ("pPortName", wintypes.LPWSTR),
            ("pDriverName", wintypes.LPWSTR),
            ("pComment", wintypes.LPWSTR),
            ("pLocation", wintypes.LPWSTR),
            ("pDevMode", ctypes.c_void_p),
            ("pSepFile", wintypes.LPWSTR),
            ("pPrintProcessor", wintypes.LPWSTR),
            ("pDatatype", wintypes.LPWSTR),
            ("pParameters", wintypes.LPWSTR),
            ("pSecurityDescriptor", ctypes.c_void_p),
            ("Attributes", wintypes.DWORD),
            ("Priority", wintypes.DWORD),
            ("DefaultPriority", wintypes.DWORD),
            ("StartTime", wintypes.DWORD),
            ("UntilTime", wintypes.DWORD),
            ("Status", wintypes.DWORD),
            ("cJobs", wintypes.DWORD),
            ("AveragePPM", wintypes.DWORD),
        ]

    class _SYSTEMTIME(ctypes.Structure):
        _fields_ = [
            ("wYear", wintypes.WORD),
            ("wMonth", wintypes.WORD),
            ("wDayOfWeek", wintypes.WORD),
            ("wDay", wintypes.WORD),
            ("wHour", wintypes.WORD),
            ("wMinute", wintypes.WORD),
            ("wSecond", wintypes.WORD),
            ("wMilliseconds", wintypes.WORD),
        ]

    class _JOB_INFO_1W(ctypes.Structure):
        _fields_ = [
            ("JobId", wintypes.DWORD),
            ("pPrinterName", wintypes.LPWSTR),
            ("pMachineName", wintypes.LPWSTR),
            ("pUserName", wintypes.LPWSTR),
            ("pDocument", wintypes.LPWSTR),
            ("pDatatype", wintypes.LPWSTR),
            ("pStatus", wintypes.LPWSTR),
            ("Status", wintypes.DWORD),
            ("Priority", wintypes.DWORD),
            ("Position", wintypes.DWORD),
            ("TotalPages", wintypes.DWORD),
            ("PagesPrinted", wintypes.DWORD),
            ("Submitted", _SYSTEMTIME),
        ]

    class _DEVMODEW_HEAD(ctypes.Structure):
        _fields_ = [
            ("dmDeviceName", wintypes.WCHAR * 32),
            ("dmSpecVersion", wintypes.WORD),
            ("dmDriverVersion", wintypes.WORD),
            ("dmSize", wintypes.WORD),
            ("dmDriverExtra", wintypes.WORD),
            ("dmFields", wintypes.DWORD),
            ("dmOrientation", ctypes.c_short),
            ("dmPaperSize", ctypes.c_short),
            ("dmPaperLength", ctypes.c_short),
            ("dmPaperWidth", ctypes.c_short),
            ("dmScale", ctypes.c_short),
            ("dmCopies", ctypes.c_short),
            ("dmDefaultSource", ctypes.c_short),
            ("dmPrintQuality", ctypes.c_short),
            ("dmColor", ctypes.c_short),
            ("dmDuplex", ctypes.c_short),
        ]

    class _DOCINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_int),
            ("lpszDocName", wintypes.LPCWSTR),
            ("lpszOutput", wintypes.LPCWSTR),
            ("lpszDatatype", wintypes.LPCWSTR),
            ("fwType", wintypes.DWORD),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    _winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32.dll", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32.dll", use_last_error=True)

    _winspool.GetDefaultPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _winspool.GetDefaultPrinterW.restype = wintypes.BOOL
    _winspool.EnumPrintersW.argtypes = [
        wintypes.DWORD, wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    _winspool.EnumPrintersW.restype = wintypes.BOOL
    _winspool.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
    _winspool.OpenPrinterW.restype = wintypes.BOOL
    _winspool.ClosePrinter.argtypes = [wintypes.HANDLE]
    _winspool.ClosePrinter.restype = wintypes.BOOL
    _winspool.DocumentPropertiesW.argtypes = [
        wintypes.HWND, wintypes.HANDLE, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
    ]
    _winspool.DocumentPropertiesW.restype = wintypes.LONG
    _winspool.EnumJobsW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    _winspool.EnumJobsW.restype = wintypes.BOOL
    _winspool.SetJobW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    _winspool.SetJobW.restype = wintypes.BOOL
    _winspool.SetPrinterW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    _winspool.SetPrinterW.restype = wintypes.BOOL

    _gdi32.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
    _gdi32.CreateDCW.restype = wintypes.HDC
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
    _gdi32.GetDeviceCaps.restype = ctypes.c_int
    _gdi32.StartDocW.argtypes = [wintypes.HDC, ctypes.POINTER(_DOCINFOW)]
    _gdi32.StartDocW.restype = ctypes.c_int
    _gdi32.EndDoc.argtypes = [wintypes.HDC]
    _gdi32.EndDoc.restype = ctypes.c_int
    _gdi32.AbortDoc.argtypes = [wintypes.HDC]
    _gdi32.AbortDoc.restype = ctypes.c_int
    _gdi32.StartPage.argtypes = [wintypes.HDC]
    _gdi32.StartPage.restype = ctypes.c_int
    _gdi32.EndPage.argtypes = [wintypes.HDC]
    _gdi32.EndPage.restype = ctypes.c_int
    _gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
    _gdi32.SetStretchBltMode.restype = ctypes.c_int
    _gdi32.SetBrushOrgEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _gdi32.SetBrushOrgEx.restype = wintypes.BOOL
    _gdi32.StretchDIBits.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.DWORD,
    ]
    _gdi32.StretchDIBits.restype = ctypes.c_int

    _shell32.ShellExecuteW.argtypes = [
        wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
    ]
    _shell32.ShellExecuteW.restype = wintypes.HINSTANCE


def _decode_flags(value: int, table: tuple[tuple[int, str], ...], default: str) -> str:
    hits = [label for bit, label in table if value & bit]
    return ", ".join(hits) if hits else default


def default_printer() -> str:
    """Return the system's default printer name, or '' if none."""
    if IS_WINDOWS:
        size = wintypes.DWORD(0)
        _winspool.GetDefaultPrinterW(None, ctypes.byref(size))
        if size.value > 0:
            buf = ctypes.create_unicode_buffer(size.value)
            if _winspool.GetDefaultPrinterW(buf, ctypes.byref(size)):
                return buf.value
        return ""
    try:
        res = subprocess.run(["lpstat", "-d"], capture_output=True, text=True, timeout=4)
        m = re.search(r":\s*(.+)$", res.stdout.strip())
        return m.group(1).strip() if m else ""
    except (OSError, subprocess.SubprocessError):
        _log.debug("lpstat -d failed while querying default printer", exc_info=True)
        return ""


def list_printers() -> list["PrinterInfo"]:
    """Return installed printers, default printer first."""
    from .printing import PrinterInfo

    default = default_printer()
    printers: list[PrinterInfo] = []
    if IS_WINDOWS:
        flags = 0x00000002 | 0x00000004  # PRINTER_ENUM_LOCAL | PRINTER_ENUM_CONNECTIONS
        needed = wintypes.DWORD(0)
        returned = wintypes.DWORD(0)
        _winspool.EnumPrintersW(flags, None, 2, None, 0, ctypes.byref(needed), ctypes.byref(returned))
        if needed.value > 0:
            raw = (ctypes.c_byte * needed.value)()
            if _winspool.EnumPrintersW(flags, None, 2, raw, needed.value, ctypes.byref(needed), ctypes.byref(returned)):
                arr = ctypes.cast(raw, ctypes.POINTER(_PRINTER_INFO_2W))
                for i in range(returned.value):
                    p = arr[i]
                    name = p.pPrinterName or ""
                    if not name:
                        continue
                    printers.append(PrinterInfo(
                        name=name,
                        driver=p.pDriverName or "",
                        port=p.pPortName or "",
                        status=_decode_flags(p.Status, _PRINTER_STATUS_MAP, "Ready"),
                        is_default=(name.casefold() == default.casefold()) if default else False,
                        is_shared=bool(p.Attributes & 0x00000008),
                        jobs=int(p.cJobs),
                        comment=p.pComment or "",
                    ))
    else:
        try:
            res = subprocess.run(["lpstat", "-p"], capture_output=True, text=True, timeout=4)
            for line in res.stdout.splitlines():
                m = re.match(r"printer\s+(\S+)\s+(.*)", line)
                if m:
                    name = m.group(1)
                    st = "Paused" if "disabled" in m.group(2).lower() else "Ready"
                    printers.append(PrinterInfo(name=name, status=st, is_default=(name == default)))
        except (OSError, subprocess.SubprocessError):
            _log.debug("lpstat -p failed while listing printers", exc_info=True)
    printers.sort(key=lambda p: (not p.is_default, p.name.casefold()))
    return printers


def list_print_jobs(printer: str) -> list["PrintJobInfo"]:
    """List currently spooled jobs on `printer`."""
    from .printing import PrintJobInfo

    if not printer:
        return []
    jobs: list[PrintJobInfo] = []
    if IS_WINDOWS:
        h = wintypes.HANDLE()
        if not _winspool.OpenPrinterW(printer, ctypes.byref(h), None):
            return []
        try:
            needed = wintypes.DWORD(0)
            returned = wintypes.DWORD(0)
            _winspool.EnumJobsW(h, 0, 100, 1, None, 0, ctypes.byref(needed), ctypes.byref(returned))
            if needed.value > 0:
                raw = (ctypes.c_byte * needed.value)()
                if _winspool.EnumJobsW(h, 0, 100, 1, raw, needed.value, ctypes.byref(needed), ctypes.byref(returned)):
                    arr = ctypes.cast(raw, ctypes.POINTER(_JOB_INFO_1W))
                    for i in range(returned.value):
                        j = arr[i]
                        jobs.append(PrintJobInfo(
                            job_id=int(j.JobId),
                            document=j.pDocument or "(untitled)",
                            owner=j.pUserName or "",
                            pages=int(j.TotalPages),
                            status=(j.pStatus or "").strip() or _decode_flags(j.Status, _JOB_STATUS_MAP, "Queued"),
                        ))
        finally:
            _winspool.ClosePrinter(h)
    else:
        try:
            res = subprocess.run(["lpq", "-P", printer], capture_output=True, text=True, timeout=4)
            for line in res.stdout.splitlines()[2:]:
                parts = line.split()
                if len(parts) >= 4 and parts[2].isdigit():
                    jobs.append(PrintJobInfo(job_id=int(parts[2]), document=" ".join(parts[3:-2] or [parts[3]]),
                                             owner=parts[1], status=parts[0]))
        except (OSError, subprocess.SubprocessError):
            _log.debug("lpq failed while listing jobs for %s", printer, exc_info=True)
    return jobs


def cancel_print_job(printer: str, job_id: int) -> None:
    """Cancel a spooled print job by ID."""
    from .printing import PrintError

    if IS_WINDOWS:
        h = wintypes.HANDLE()
        if not _winspool.OpenPrinterW(printer, ctypes.byref(h), None):
            raise PrintError(f"Could not open printer '{printer}'.")
        try:
            if not _winspool.SetJobW(h, job_id, 0, None, 5):  # JOB_CONTROL_DELETE = 5
                raise PrintError(f"Could not cancel job #{job_id}.")
        finally:
            _winspool.ClosePrinter(h)
    else:
        subprocess.run(["cancel", str(job_id)], check=True, capture_output=True, timeout=5)


def pause_printer(printer: str, pause: bool) -> None:
    """Pause or resume a printer queue."""
    from .printing import PrintError

    if not printer:
        return
    if IS_WINDOWS:
        h = wintypes.HANDLE()
        if not _winspool.OpenPrinterW(printer, ctypes.byref(h), None):
            raise PrintError(f"Could not open printer '{printer}'.")
        try:
            cmd = 1 if pause else 2  # PRINTER_CONTROL_PAUSE=1, PRINTER_CONTROL_RESUME=2
            if not _winspool.SetPrinterW(h, 0, None, cmd):
                raise PrintError(f"Windows denied {'pausing' if pause else 'resuming'} '{printer}' (check permissions).")
        finally:
            _winspool.ClosePrinter(h)
    else:
        subprocess.run(["cupsdisable" if pause else "cupsenable", printer], check=True, capture_output=True, timeout=5)


def open_printer_queue(printer: str) -> None:
    if IS_WINDOWS and printer:
        subprocess.Popen(["rundll32", "printui.dll,PrintUIEntry", "/o", "/n", printer])


def open_printer_properties(printer: str) -> None:
    if IS_WINDOWS and printer:
        subprocess.Popen(["rundll32", "printui.dll,PrintUIEntry", "/p", "/n", printer])


def _create_printer_dc(printer_name: str, settings: "PrintSettings"):
    from .printing import PrintError

    h = wintypes.HANDLE()
    if not _winspool.OpenPrinterW(printer_name, ctypes.byref(h), None):
        raise PrintError(f"Could not open printer '{printer_name}' (error {ctypes.get_last_error()}).")
    try:
        dm_size = _winspool.DocumentPropertiesW(None, h, printer_name, None, None, 0)
        if dm_size <= 0:
            raise PrintError(f"Could not query driver settings for '{printer_name}'.")
        dm_buf = (ctypes.c_byte * dm_size)()
        if _winspool.DocumentPropertiesW(None, h, printer_name, dm_buf, None, 2) < 0:  # DM_OUT_BUFFER
            raise PrintError(f"Could not read DEVMODE for '{printer_name}'.")

        dm = _DEVMODEW_HEAD.from_buffer(dm_buf)
        fields = dm.dmFields
        if settings.orientation == "portrait":
            dm.dmOrientation = 1
            fields |= 0x00000001
        elif settings.orientation == "landscape":
            dm.dmOrientation = 2
            fields |= 0x00000001
        if settings.paper_size in _PAPER_WIN_MAP:
            dm.dmPaperSize = _PAPER_WIN_MAP[settings.paper_size]
            fields |= 0x00000002
        if settings.duplex in _DUPLEX_WIN_MAP:
            dm.dmDuplex = _DUPLEX_WIN_MAP[settings.duplex]
            fields |= 0x00001000
        dm.dmColor = 1 if settings.color_mode == "grayscale" else 2
        fields |= 0x00000800
        dm.dmCopies = 1  # Copies & collation handled explicitly in page loop
        fields |= 0x00000100
        dm.dmFields = fields

        _winspool.DocumentPropertiesW(None, h, printer_name, dm_buf, dm_buf, 2 | 8)  # DM_OUT_BUFFER | DM_IN_BUFFER
    finally:
        _winspool.ClosePrinter(h)

    hdc = _gdi32.CreateDCW("WINSPOOL", printer_name, None, dm_buf)
    if not hdc:
        raise PrintError(f"Could not create printer device context for '{printer_name}' (error {ctypes.get_last_error()}).")
    return hdc


def _blit_pil_to_dc(hdc, img: Image.Image, target_w: int, target_h: int) -> None:
    from .printing import PrintError

    iw, ih = img.size
    stride = (iw * 3 + 3) & ~3
    raw_bgr = img.convert("RGB").tobytes("raw", "BGR", stride, 0)
    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = iw
    bmi.biHeight = -ih  # top-down DIB
    bmi.biPlanes = 1
    bmi.biBitCount = 24
    bmi.biCompression = 0  # BI_RGB
    bmi.biSizeImage = len(raw_bgr)

    scale = min(target_w / max(1, iw), target_h / max(1, ih))
    dw = max(1, int(round(iw * scale)))
    dh = max(1, int(round(ih * scale)))
    dx = max(0, (target_w - dw) // 2)
    dy = max(0, (target_h - dh) // 2)

    _gdi32.SetStretchBltMode(hdc, 4)  # HALFTONE
    _gdi32.SetBrushOrgEx(hdc, 0, 0, None)
    res = _gdi32.StretchDIBits(
        hdc, dx, dy, dw, dh,
        0, 0, iw, ih,
        raw_bgr, ctypes.byref(bmi), 0, 0x00CC0020,  # DIB_RGB_COLORS, SRCCOPY
    )
    if res == 0:
        raise PrintError(f"StretchDIBits failed while printing page (error {ctypes.get_last_error()}).")
