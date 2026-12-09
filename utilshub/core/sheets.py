"""Reading and writing spreadsheets (.xlsx / .csv) as plain Python tables.

    book = load_book("people.xlsx")             # all sheets as rows
    table = book.table("Sheet1", header_row=0)  # unique headers, blank rows dropped, Excel row numbers kept
    write_xlsx("out.xlsx", {"Matches": [[...], ...]})
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .textutil import slugify

_AR_TO_EN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_BOOK_CACHE_LOCK = threading.RLock()
_BOOK_CACHE: OrderedDict[str, tuple[tuple[int, int], "Book"]] = OrderedDict()


class SheetError(Exception):
    """Unreadable spreadsheet (message is user-friendly)."""


@dataclass
class Table:
    headers: list[str]
    rows: list[list[Any]]                       # data rows only
    excel_rows: list[int]                       # 1-based sheet row number of each data row
    header_row: int = 0                         # 0-based row index of the header in the sheet
    sheet: str = ""

    def col(self, name: str) -> int:
        return self.headers.index(name)

    def column(self, name: str) -> list[Any]:
        i = self.col(name)
        return [r[i] if i < len(r) else "" for r in self.rows]

    def records(self) -> list[dict[str, Any]]:
        return [{h: (r[i] if i < len(r) else "") for i, h in enumerate(self.headers)} for r in self.rows]


@dataclass
class Book:
    path: str
    fmt: str                                    # xlsx | csv
    sheets: dict[str, list[list[Any]]] = field(default_factory=dict)

    @property
    def names(self) -> list[str]:
        return list(self.sheets)

    def table(self, sheet: str | None = None, header_row: int = 0) -> Table:
        sheet = sheet or (self.names[0] if self.names else "")
        aoa = self.sheets.get(sheet, [])
        head_raw = aoa[header_row] if header_row < len(aoa) else []
        width = max([len(head_raw)] + [len(r) for r in aoa[header_row + 1:header_row + 200]] or [0])
        headers, seen = [], {}
        for i in range(width):
            h = cell_text(head_raw[i]).strip() if i < len(head_raw) else ""
            h = h or f"Column {i + 1}"
            if h in seen:
                seen[h] += 1
                h = f"{h} ({seen[h]})"
            else:
                seen[h] = 1
            headers.append(h)
        rows, excel_rows = [], []
        for n, r in enumerate(aoa[header_row + 1:], start=header_row + 2):
            if any(cell_text(c).strip() for c in r):
                rows.append(list(r) + [""] * (width - len(r)))
                excel_rows.append(n)
        return Table(headers, rows, excel_rows, header_row, sheet)


def cell_text(value: Any) -> str:
    """Display / comparison text of a cell value."""
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M") if (value.hour or value.minute) else value.strftime("%Y-%m-%d")
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def digits_only(value: Any) -> str:
    """Extract ASCII digits from a value (converting Arabic-Indic / Persian digits)."""
    text = value if isinstance(value, str) else cell_text(value)
    return re.sub(r"\D", "", text.translate(_AR_TO_EN_DIGITS))


def _read_csv(path: Path) -> list[list[str]]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1256", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeError:
            continue
    else:
        text = raw.decode("latin-1")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [row for row in csv.reader(io.StringIO(text), dialect)]


def load_book(path: str | Path) -> Book:
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".csv", ".txt", ".tsv"):
        try:
            return Book(str(path), "csv", {path.stem: _read_csv(path)})
        except OSError as exc:
            raise SheetError(f"Could not read {path.name}: {exc}") from exc
    if ext in (".xlsx", ".xlsm"):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            sheets = {ws.title: [list(row) for row in ws.iter_rows(values_only=True)] for ws in wb.worksheets}
            wb.close()
        except Exception as exc:
            raise SheetError(f"Could not read {path.name}: {exc}") from exc
        return Book(str(path), "xlsx", sheets)
    if ext == ".xls":
        raise SheetError("Old .xls files are not supported. Open it in Excel and save it as .xlsx.")
    raise SheetError(f"Unsupported spreadsheet type: {ext or '(none)'}")


def clear_book_cache() -> None:
    """Clear the shared cached workbooks."""
    with _BOOK_CACHE_LOCK:
        _BOOK_CACHE.clear()


def load_book_cached(path: str | Path, *, max_entries: int = 16) -> Book:
    """Load a workbook with thread-safe bounded LRU caching validated by mtime + size."""
    p = Path(path)
    if not p.is_file():
        raise SheetError(f"The sheet was not found: {path}")
    try:
        st = p.stat()
        key = str(p.resolve())
    except OSError as exc:
        raise SheetError(f"The sheet was not found: {path}") from exc
    sig = (st.st_mtime_ns, st.st_size)

    if max_entries > 0:
        with _BOOK_CACHE_LOCK:
            cached = _BOOK_CACHE.get(key)
            if cached and cached[0] == sig:
                _BOOK_CACHE.move_to_end(key)
                return cached[1]

    book = load_book(p)
    if max_entries > 0:
        limit = max(1, int(max_entries))
        with _BOOK_CACHE_LOCK:
            _BOOK_CACHE[key] = (sig, book)
            _BOOK_CACHE.move_to_end(key)
            while len(_BOOK_CACHE) > limit:
                _BOOK_CACHE.popitem(last=False)
    return book


def write_xlsx(path: str | Path, sheets: dict[str, list[list[Any]]], header: bool = True,
               widths: bool = True) -> str:
    """Write several sheets (first row = header, styled).  Returns the path."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(title=(name or "Sheet")[:31])
        for row in rows:
            ws.append([_excel_clean(c) for c in row])
            for cell in ws[ws.max_row]:                   # real text cells: no visible apostrophe needed
                if isinstance(cell.value, str) and cell.data_type != "s":
                    cell.data_type = "s"
        if header and rows:
            for cell in ws[1]:
                cell.font = Font(bold=True)
                cell.fill = PatternFill("solid", fgColor="E8EEF4")
                cell.alignment = Alignment(vertical="center")
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
        if widths:
            for col in ws.columns:
                longest = max((len(str(c.value)) for c in col[:300] if c.value is not None), default=8)
                ws.column_dimensions[col[0].column_letter].width = min(60, max(9, longest + 2))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(path))
    return str(path)


_DATEISH = re.compile(r"^\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$")
_NUMBERISH = re.compile(r"^(?=.*\d)[\d\s().,+\-/;]+$")


def formula_safe(text: str) -> str:
    """Stop text read from documents from running as a formula or being re-formatted as a number in Excel.

    `=...`, `@...`, `+/-...` and number-like strings (phone numbers such as +964 770 123 4567,
    leading-zero numbers, long digit sequences, negative numbers) get a leading apostrophe so
    Excel treats them as plain text instead of calculating or reformatting them."""
    if text and _DATEISH.match(text):
        return text                                          # dates stay clean (no apostrophe)
    if text and (text[0] in "=+-@\t\r" or _NUMBERISH.match(text)):
        return "'" + text
    return text


def _excel_clean(value: Any) -> Any:
    """Strip control characters only; text cells are marked as text in write_xlsx (no apostrophe)."""
    if isinstance(value, str):
        return "".join(ch for ch in value if ch == "\t" or ch == "\n" or ord(ch) >= 32)
    return value


def _excel_safe(value: Any) -> Any:
    if isinstance(value, str):
        value = "".join(ch for ch in value if ch == "\t" or ch == "\n" or ord(ch) >= 32)
        return formula_safe(value)                           # never let text become a formula
    return value


def write_csv(path: str | Path, rows: list[list[Any]], delimiter: str = ",") -> str:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        csv.writer(fh, delimiter=delimiter).writerows([[formula_safe(cell_text(c)) for c in r] for r in rows])
    return str(path)


def guess_name_column(headers: list[str]) -> int:
    import re
    rx = re.compile(r"name|full|اسم|الاسم|الإسم|nom|nombre", re.I)
    for i, h in enumerate(headers):
        if rx.search(h):
            return i
    return 0


def column_key(headers: list[str]) -> str:
    return slugify(headers[0]) if headers else ""
