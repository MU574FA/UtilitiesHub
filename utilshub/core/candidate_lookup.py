"""Find a candidate's row in one or more spreadsheets (multi-file, multi-sheet, multi-column, no Tk).

    hits = find_candidate("people.xlsx", "Ahmed Ali", sheet="", name_column="", header_row=1)
    hits[0].score, hits[0].fields   # -> 0.97, [("Full name", "Ahmed Ali"), ("Phone", "+964..."), ...]

    hits = match_candidate("people.xlsx", name="RAJESH KUMAR SHARMA", passport_no="V7790175")
    hits[0].matched_by              # -> "passport" | "name" | "partial_name" | "dob+name"

The sheet is re-read automatically when the file changes, so you can keep editing it in Excel.
Names are compared tolerant of word order, typos, passport vs. short names, and Arabic spelling variants.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .dates import find_dates
from .fuzzy import lev_ratio, name_score, prep_name
from .sheets import (
    Book,
    SheetError,
    Table,
    cell_text,
    clear_book_cache,
    digits_only,
    guess_name_column,
    load_book_cached,
)
from .textutil import has_arabic

log = logging.getLogger(__name__)
_cache_lock = threading.RLock()
_cache: dict[tuple, tuple[tuple[int, int], Table]] = {}

_PLACEHOLDER_COL_RE = re.compile(r"^Column\s+\d+$", re.I)
_AR_TO_EN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

_KNOWN_HEADER_RE = re.compile(
    r"\b(?:full\s*name|name|arabic|job|title|position|role|profession|trade|phone|mobile|whatsapp|tel|contact|"
    r"e-?mail|passport|badge|id|dob|birth|date|status|interview(?:er)?|offer|salary|payment|payement|"
    r"visa|ticket|joining|national(?:ity)?|country|notes?|comments?|documents?|cv|agency|ref|group|dept|"
    r"department|company|project|airport|permit|evaluation)\b"
    r"|الاسم|الإسم|اسم|الهاتف|جوال|موبايل|واتساب|البريد|الجواز|الباج|الوظيفة|المهنة|الجنسية|الحالة|تاريخ|ملاحظات",
    re.I,
)
_DATA_LIKE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}|^\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}|@|https?://|\d{6,}",
    re.I,
)

_PASSPORT_HDR = re.compile(r"passport\s*(?:no|num|number|#)?|pp\s*no|رقم\s*الجواز|جواز", re.I)
_DOB_HDR = re.compile(r"\bdob\b|date\s*of\s*birth|birth\s*date|birthday|تاريخ\s*الميلاد|الميلاد", re.I)
_PHONE_HDR = re.compile(r"phone|mobile|whatsapp|whats\s*app|tel|cell|contact|هاتف|موبايل|جوال|واتساب", re.I)
_EMAIL_HDR = re.compile(r"e-?mail|البريد|ايميل|إيميل", re.I)
_POS_HDR = re.compile(r"position|role|job|title|profession|trade|occupation|الوظيفة|المهنة", re.I)
_GROUP_HDR = re.compile(r"group|batch|project|agency|department|dept|company|المجموعة|المشروع|القسم", re.I)
_NAT_HDR = re.compile(r"national|country|citizenship|الجنسية", re.I)


def clear_caches() -> None:
    """Clear cached workbooks and tables."""
    with _cache_lock:
        _cache.clear()
    clear_book_cache()


@dataclass
class Hit:
    score: float
    row: int                                    # Excel row number
    fields: list[tuple[str, str]]               # (column heading, value) - empty cells left out
    matched_by: str = "name"                    # passport | name | partial_name | dob+name | ...
    candidate_name: str = ""                    # value from the sheet's name column
    source_path: str = ""                       # spreadsheet file path
    sheet: str = ""                             # worksheet / tab name
    matched_column: str = ""                    # column heading that produced the best match
    source_label: str = ""                      # friendly source label or filename

    def field_map(self) -> dict[str, str]:
        """Extract common candidate details (name, passport_no, phone, email, position, group, nationality)."""
        out: dict[str, str] = {}
        if self.candidate_name:
            out["name"] = self.candidate_name
        for heading, val in self.fields:
            h = heading.strip()
            v = val.strip()
            if not v:
                continue
            if "passport_no" not in out and _PASSPORT_HDR.search(h) and not re.search(r"expir|issue|type|valid", h, re.I):
                out["passport_no"] = v
            elif "phone" not in out and _PHONE_HDR.search(h):
                out["phone"] = v
            elif "email" not in out and _EMAIL_HDR.search(h):
                out["email"] = v
            elif "position" not in out and _POS_HDR.search(h):
                out["position"] = v
            elif "group" not in out and _GROUP_HDR.search(h):
                out["group"] = v
            elif "nationality" not in out and _NAT_HDR.search(h):
                out["nationality"] = v
        return out


@dataclass
class SheetSource:
    path: str
    sheets: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    header_row: int = 1
    all_sheets: bool = False
    enabled: bool = True
    label: str = ""
    source: str = ""
    is_override: bool = False

    @property
    def display_name(self) -> str:
        return self.label.strip() or (Path(self.path).name if self.path else "")

    @property
    def exists(self) -> bool:
        return bool(self.path) and Path(self.path).is_file()


def parse_multi_values(raw: str | Sequence[str] | None, *, exact_candidates: Sequence[str] = ()) -> list[str]:
    """Parse a string (comma/semicolon/newline separated) or sequence into unique trimmed values."""
    if raw is None:
        return []
    items: list[str]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if exact_candidates:
            exact_low = {c.strip().casefold() for c in exact_candidates if c and c.strip()}
            if text.casefold() in exact_low:
                return [text]
        items = re.split(r"[,;\n]+", text)
    else:
        items = [str(x) for x in raw]

    out: list[str] = []
    seen: set[str] = set()
    for part in items:
        s = part.strip()
        if not s:
            continue
        key = s.casefold()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _norm_path_key(path: str) -> str:
    s = (path or "").strip()
    if not s:
        return ""
    try:
        return str(Path(s).resolve()).casefold()
    except OSError:
        return s.casefold()


def normalize_sheet_source(raw: dict) -> dict:
    """Normalize a serialized SheetSource dictionary."""
    if not isinstance(raw, dict):
        return {"path": "", "sheets": [], "columns": [], "header_row": 1, "all_sheets": False, "enabled": True, "label": ""}
    path = str(raw.get("path") or "").strip()
    sheets = parse_multi_values(raw.get("sheets"))
    all_sheets = bool(raw.get("all_sheets", False))
    if not all_sheets and len(sheets) == 1 and sheets[0] == "*":
        all_sheets = True
        sheets = []
    columns = parse_multi_values(raw.get("columns"))
    try:
        header_row = max(1, int(raw.get("header_row", 1) or 1))
    except (TypeError, ValueError):
        header_row = 1
    return {
        "path": path,
        "sheets": sheets,
        "columns": columns,
        "header_row": header_row,
        "all_sheets": all_sheets,
        "enabled": bool(raw.get("enabled", True)),
        "label": str(raw.get("label") or "").strip(),
    }


def sheet_source_to_dict(src: SheetSource) -> dict:
    """Convert a `SheetSource` into a plain JSON-serializable dict."""
    return {
        "path": src.path.strip(),
        "sheets": list(src.sheets),
        "columns": list(src.columns),
        "header_row": max(1, int(src.header_row or 1)),
        "all_sheets": bool(src.all_sheets),
        "enabled": bool(src.enabled),
        "label": src.label.strip(),
    }


def parse_sheet_sources(
    raw: Any,
    *,
    source_label: str = "Custom",
    is_override: bool = True,
    include_disabled: bool = False,
) -> list[SheetSource]:
    """Parse a setting value (`list[dict]`) into `SheetSource` instances."""
    if not isinstance(raw, list):
        return []
    out: list[SheetSource] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        d = normalize_sheet_source(item)
        if not d["path"]:
            continue
        if not include_disabled and not d["enabled"]:
            continue
        out.append(SheetSource(
            path=d["path"],
            sheets=d["sheets"],
            columns=d["columns"],
            header_row=d["header_row"],
            all_sheets=d["all_sheets"],
            enabled=d["enabled"],
            label=d["label"],
            source=source_label,
            is_override=is_override,
        ))
    return out


def _sources_for_prefix(
    settings,
    prefix: str,
    col_key: str,
    label: str,
    is_override: bool,
) -> list[SheetSource]:
    """Collect enabled `SheetSource`s from `{prefix}.info_sources` plus legacy `{prefix}.info_sheet`."""
    raw_list = settings.get(f"{prefix}.info_sources", [])
    all_parsed = parse_sheet_sources(raw_list, source_label=label, is_override=is_override, include_disabled=True)
    known_paths = {_norm_path_key(s.path) for s in all_parsed if s.path}
    out = [s for s in all_parsed if s.enabled]

    legacy_path = str(settings.get(f"{prefix}.info_sheet", "") or "").strip()
    if legacy_path and _norm_path_key(legacy_path) not in known_paths:
        raw_tab = str(settings.get(f"{prefix}.info_tab", "") or "").strip()
        raw_col = str(settings.get(f"{prefix}.{col_key}", "") or "").strip()
        try:
            hdr = max(1, int(settings.get(f"{prefix}.info_header_row", 1) or 1))
        except (TypeError, ValueError):
            hdr = 1
        all_sheets = raw_tab == "*"
        tabs = [] if all_sheets else parse_multi_values(raw_tab)
        cols = parse_multi_values(raw_col)
        out.append(SheetSource(
            path=legacy_path,
            sheets=tabs,
            columns=cols,
            header_row=hdr,
            all_sheets=all_sheets,
            enabled=True,
            label=Path(legacy_path).name,
            source=label,
            is_override=is_override,
        ))
    return out


def resolve_tool_sheet_sources(
    settings,
    tool_id: str,
    *,
    col_key: str = "info_name_column",
    own_label: str = "Custom",
    fallback_chain: Sequence[tuple[str, str, str]] | None = None,
) -> list[SheetSource]:
    """Resolve `SheetSource` list for `tool_id`, falling back along `fallback_chain` when empty.

    Each fallback entry is `(prefix, col_key, label)`. Prefers the first fallback tool that has
    at least one existing file, then the first fallback tool with any configured source.
    """
    own = _sources_for_prefix(settings, tool_id, col_key, own_label, is_override=True)
    if own:
        return own
    if not fallback_chain:
        return []
    candidates: list[list[SheetSource]] = []
    for prefix, f_col_key, f_label in fallback_chain:
        srcs = _sources_for_prefix(settings, prefix, f_col_key, f_label, is_override=False)
        if srcs:
            candidates.append(srcs)
    for srcs in candidates:
        if any(s.exists for s in srcs):
            return srcs
    return candidates[0] if candidates else []


def norm_passport(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z]+", "", value or "").upper()


_norm_passport = norm_passport


def _norm_date(value: str) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    found = find_dates(s, allow2=True)
    return found[0].isoformat() if found else ""


def _load_book_cached(path: str | Path) -> Book:
    return load_book_cached(path)


def _table(path: str, sheet: str, header_row: int) -> Table:
    p = Path(path)
    if not p.is_file():
        raise SheetError(f"The sheet was not found: {path}")
    hdr = max(1, int(header_row or 1))
    key = (str(p), sheet, hdr)
    st = p.stat()
    sig = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _cache.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    book = _load_book_cached(path)
    if sheet and sheet not in book.sheets:
        raise SheetError(f"The sheet has no tab called '{sheet}'. Tabs: {', '.join(book.names)}")
    table = book.table(sheet or None, hdr - 1)
    with _cache_lock:
        _cache[key] = (sig, table)
        while len(_cache) > 64:
            _cache.pop(next(iter(_cache)))
    return table


def _active_headers(table: Table) -> list[str]:
    """Return real column headings, avoiding thousands of trailing empty Excel columns."""
    real = [h for h in table.headers if not _PLACEHOLDER_COL_RE.match(h.strip())]
    if real:
        return real
    upper = min(len(table.headers), 30)
    non_empty: list[str] = []
    for i in range(upper):
        if any(i < len(r) and cell_text(r[i]).strip() for r in table.rows[:50]):
            non_empty.append(table.headers[i])
    return non_empty or table.headers[:upper]


def inspect_workbook(
    path: str,
    header_row: int = 1,
    sheets: Sequence[str] | None = None,
    all_sheets: bool = False,
) -> tuple[list[str], dict[str, list[str]]]:
    """Inspect a workbook/CSV and return `(all_tab_names, columns_by_tab)` at `header_row`."""
    book = _load_book_cached(path)
    all_tabs = list(book.names)
    if not all_tabs:
        return [], {}

    if all_sheets or not sheets:
        tabs_to_inspect = all_tabs
    else:
        wanted = {s.strip().casefold() for s in sheets if s and s.strip()}
        tabs_to_inspect = [t for t in all_tabs if t.casefold() in wanted] or all_tabs[:1]

    hdr_idx = max(1, int(header_row or 1)) - 1
    cols_by_tab: dict[str, list[str]] = {}
    for tab in tabs_to_inspect:
        table = book.table(tab, hdr_idx)
        cols_by_tab[tab] = _active_headers(table)
    return all_tabs, cols_by_tab


def union_columns(
    columns_by_tab: dict[str, list[str]],
    selected_tabs: Sequence[str] | None = None,
) -> list[str]:
    """Return ordered case-insensitive unique column headings across `selected_tabs` (or all tabs)."""
    if selected_tabs:
        tab_lookup = {t.casefold(): t for t in columns_by_tab}
        tabs = [tab_lookup[s.strip().casefold()] for s in selected_tabs if s and s.strip().casefold() in tab_lookup]
    else:
        tabs = list(columns_by_tab.keys())

    out: list[str] = []
    seen: set[str] = set()
    for tab in tabs:
        for h in columns_by_tab.get(tab, []):
            s = h.strip()
            if not s:
                continue
            k = s.casefold()
            if k not in seen:
                seen.add(k)
                out.append(s)
    return out


def _resolve_sheets(
    book: Book,
    sheet: str | Sequence[str],
    *,
    all_sheets: bool = False,
    strict: bool = True,
) -> list[str]:
    if not book.names:
        return []
    if all_sheets or (isinstance(sheet, str) and sheet.strip() == "*"):
        return list(book.names)
    wanted = parse_multi_values(sheet, exact_candidates=book.names)
    if not wanted:
        return [book.names[0]]

    by_low = {name.casefold(): name for name in book.names}
    resolved: list[str] = []
    seen: set[str] = set()
    missing: list[str] = []
    for w in wanted:
        actual = by_low.get(w.casefold())
        if actual is None:
            missing.append(w)
        elif actual.casefold() not in seen:
            seen.add(actual.casefold())
            resolved.append(actual)

    if strict and missing:
        raise SheetError(f"The sheet has no tab called '{missing[0]}'. Tabs: {', '.join(book.names)}")
    if not resolved:
        raise SheetError(f"The sheet has no tab called '{wanted[0]}'. Tabs: {', '.join(book.names)}")
    return resolved


def _resolve_search_cols(
    table: Table,
    columns: str | Sequence[str],
    *,
    strict: bool = True,
) -> list[int]:
    if not table.headers:
        return []
    wanted = parse_multi_values(columns, exact_candidates=table.headers)
    if not wanted:
        return [guess_name_column(table.headers)]

    low_map = {h.casefold(): idx for idx, h in enumerate(table.headers)}
    indices: list[int] = []
    seen: set[int] = set()
    missing: list[str] = []
    for w in wanted:
        idx = low_map.get(w.casefold())
        if idx is None:
            missing.append(w)
        elif idx not in seen:
            seen.add(idx)
            indices.append(idx)

    if strict and missing:
        raise SheetError(f"The sheet has no column called '{missing[0]}'. Columns: {', '.join(_active_headers(table))}")
    if not indices:
        return [guess_name_column(table.headers)]
    return indices


def _passport_name_score(target, cand) -> tuple[float, str]:
    """Compare a passport full name against a candidate list name (which may omit middle/family names)."""
    base = name_score(target, cand)
    if not target.tokens or not cand.tokens:
        return base, "name"
    small, large = (target.tokens, cand.tokens) if len(target.tokens) <= len(cand.tokens) else (cand.tokens, target.tokens)
    matched_tokens = 0
    for tok in small:
        if len(tok) < 2:
            continue
        best = max((lev_ratio(tok, other) for other in large), default=0.0)
        if best >= 0.84:
            matched_tokens += 1
    sig_small = sum(1 for tok in small if len(tok) >= 2)
    if sig_small >= 2 and matched_tokens == sig_small and len(large) > len(small):
        # Every meaningful word of the shorter candidate-list name appears in the full passport name
        boosted = max(base, 0.90)
        return boosted, ("name" if base >= 0.85 else "partial_name")
    if sig_small >= 2 and matched_tokens >= 2:
        boosted = max(base, 0.72 + 0.12 * (matched_tokens / sig_small))
        return min(0.95, boosted), ("name" if base >= 0.75 else "partial_name")
    return base, "name"


def score_cell_value(query: str, cell_val: str, *, use_passport_name: bool = False) -> tuple[float, str]:
    """Score a single query string against a cell value (supports names, Arabic, IDs, phones, emails, codes)."""
    q = (query or "").strip()
    v = (cell_val or "").strip()
    if not q or not v:
        return 0.0, "name"

    q_low = q.casefold()
    v_low = v.casefold()
    if q_low == v_low:
        return 1.0, "exact"

    q_pp = norm_passport(q)
    if len(q_pp) >= 5 and re.search(r"[A-Za-z]\d|\d[A-Za-z]", q) and norm_passport(v) == q_pp:
        return 1.0, "passport"

    if "@" in q:
        if q_low in v_low:
            return 0.90, "email"

    q_digits = digits_only(q)
    if len(q_digits) >= 6:
        v_digits = digits_only(v)
        if len(v_digits) >= 6:
            if q_digits == v_digits:
                return 0.99, "phone"
            if q_digits in v_digits or v_digits in q_digits:
                return 0.96, "phone"
            if len(q_digits) >= 7 and len(v_digits) >= 7 and q_digits[-7:] == v_digits[-7:]:
                return 0.94, "phone"

    if q.translate(_AR_TO_EN_DIGITS).strip().isdigit() and len(q_digits) >= 3:
        v_digits = digits_only(v)
        if v_digits == q_digits:
            return 1.0, "badge_no"
        if q_digits in v_digits:
            return 0.88, "badge_no"

    queries = [q]
    if has_arabic(q):
        from .badges import transliterate_arabic
        trans = transliterate_arabic(q)
        if trans and trans.casefold() != q_low:
            queries.append(trans)

    best_score = 0.0
    matched_by = "name"
    cand_prep = prep_name(v)
    if cand_prep.s:
        for nq in queries:
            target_prep = prep_name(nq)
            if not target_prep.s:
                continue
            if use_passport_name:
                sc, by = _passport_name_score(target_prep, cand_prep)
            else:
                sc, by = name_score(target_prep, cand_prep), "name"
            if sc > best_score:
                best_score, matched_by = sc, by

    if best_score < 0.88 and len(q) >= 3 and q_low in v_low:
        best_score, matched_by = 0.88, "contains"

    return best_score, matched_by


_score_cell_value = score_cell_value


def _display_name_col(table: Table, search_cols: list[int]) -> int:
    if not table.headers:
        return 0
    guessed = guess_name_column(table.headers)
    if guessed in search_cols or not search_cols:
        return guessed
    return search_cols[0]


def _row_header_stats(row: Sequence[Any], wanted_low: set[str]) -> tuple[int, int, int, int]:
    """Return `(non_empty, wanted_hits, known_hdr_hits, data_like_hits)` for a raw sheet row."""
    non_empty = 0
    wanted_hits = 0
    known_hits = 0
    data_hits = 0
    for cell in row:
        val = cell_text(cell).strip()
        if not val:
            continue
        non_empty += 1
        if wanted_low and val.casefold() in wanted_low:
            wanted_hits += 1
        if len(val) > 60 or _DATA_LIKE_RE.search(val):
            data_hits += 1
        elif len(val) <= 45 and _KNOWN_HEADER_RE.search(val):
            known_hits += 1
    return non_empty, wanted_hits, known_hits, data_hits


def detect_effective_header_row(
    book: Book,
    tab: str,
    header_row: int,
    *,
    wanted_columns: Sequence[str] = (),
    multi_tab: bool = False,
) -> int:
    """Resolve the effective 1-based header row for `tab`.

    Handles two common multi-tab Excel layouts automatically:
    1. A sparse merged section banner on `header_row` (e.g. "Candidate Information | Interview | Offer")
       with the actual column headings on `header_row + 1`.
    2. A workbook configured with `header_row > 1` where one tab starts its real column headings on row 1.
    """
    hdr = max(1, int(header_row or 1))
    aoa = book.sheets.get(tab, [])
    if not aoa:
        return hdr
    wanted_low = {c.strip().casefold() for c in wanted_columns if c and c.strip()}
    idx = hdr - 1

    # 1. Forward promotion: sparse section banner on `hdr`, real column headers on `hdr + 1`
    if idx + 2 < len(aoa):
        n0, w0, k0, _d0 = _row_header_stats(aoa[idx], wanted_low)
        n1, w1, k1, d1 = _row_header_stats(aoa[idx + 1], wanted_low)
        r1_header_like = n1 >= 2 and (d1 == 0 or (d1 / n1) < 0.20)
        if r1_header_like:
            if n1 >= max(3, n0 * 2) and (w1 > w0 or k1 > k0 or (k1 >= 2 and k0 == 0)):
                return hdr + 1
            if wanted_low and w0 == 0 and w1 >= 1 and n1 >= n0:
                return hdr + 1

    # 2. Backward fallback: multi-tab sheet configured with `header_row > 1` where this tab's headers are on row 1
    if multi_tab and hdr > 1 and len(aoa) >= 2:
        r_cfg = aoa[idx] if idx < len(aoa) else []
        n_cfg, w_cfg, k_cfg, d_cfg = _row_header_stats(r_cfg, wanted_low)
        n_first, w_first, k_first, d_first = _row_header_stats(aoa[0], wanted_low)
        first_header_like = n_first >= 2 and (d_first == 0 or (d_first / n_first) < 0.20)
        if first_header_like:
            if idx >= len(aoa) - 1 or n_cfg == 0:
                return 1
            if (
                (w_first > w_cfg and w_cfg == 0)
                or (d_cfg >= 1 and k_cfg == 0 and k_first >= 2)
                or (k_cfg == 0 and k_first >= 2 and n_first >= n_cfg)
            ):
                return 1

    return hdr


def _load_tab_table(
    book: Book,
    path: str,
    tab: str,
    header_row: int,
    *,
    multi_tab: bool,
    wanted_columns: Sequence[str] = (),
) -> Table:
    eff_hdr = detect_effective_header_row(
        book,
        tab,
        header_row,
        wanted_columns=wanted_columns,
        multi_tab=multi_tab,
    )
    table = _table(path, tab, eff_hdr)
    if multi_tab and eff_hdr > 1:
        if not table.rows or (table.headers and all(_PLACEHOLDER_COL_RE.match(h) for h in table.headers[:10])):
            t1 = _table(path, tab, 1)
            if t1.rows:
                return t1
    return table


def _row_fields(table: Table, row: list[Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for idx, (h, v) in enumerate(zip(table.headers, row)):
        val = cell_text(v).strip()
        if not val:
            continue
        if _PLACEHOLDER_COL_RE.match(h.strip()) and idx >= 30:
            continue
        out.append((h, val))
    return out


def find_candidate(
    path: str,
    name: str,
    sheet: str | Sequence[str] = "",
    name_column: str | Sequence[str] = "",
    header_row: int = 1,
    threshold: float = 0.75,
    limit: int = 5,
    *,
    all_sheets: bool = False,
) -> list[Hit]:
    """Best matching rows across one or more sheets and columns (best first)."""
    q = (name or "").strip()
    if not q:
        return []
    book = _load_book_cached(path)
    if not book.names:
        raise SheetError("The sheet is empty.")
    tabs = _resolve_sheets(book, sheet, all_sheets=all_sheets, strict=True)
    multi_tab = len(tabs) > 1 or all_sheets
    wanted_cols = parse_multi_values(name_column)
    multi_col = len(wanted_cols) > 1
    strict_cols = not (multi_tab or multi_col)

    hits: list[Hit] = []
    for tab in tabs:
        table = _load_tab_table(book, path, tab, header_row, multi_tab=multi_tab, wanted_columns=wanted_cols)
        if not table.headers:
            if multi_tab:
                continue
            raise SheetError("The sheet is empty.")
        cols = _resolve_search_cols(table, name_column, strict=strict_cols)
        if multi_col and not any(
            h.casefold() in {c.casefold() for c in parse_multi_values(name_column)}
            for h in table.headers
        ):
            if not multi_tab:
                wanted = parse_multi_values(name_column)[0]
                raise SheetError(f"The sheet has no column called '{wanted}'. Columns: {', '.join(_active_headers(table))}")
        disp_col = _display_name_col(table, cols)

        for row, excel_row in zip(table.rows, table.excel_rows):
            best_score = 0.0
            best_col_name = ""
            matched_by = "name"
            for ci in cols:
                if ci >= len(row):
                    continue
                val = cell_text(row[ci]).strip()
                if not val:
                    continue
                sc, by = score_cell_value(q, val, use_passport_name=False)
                if sc > best_score:
                    best_score = sc
                    best_col_name = table.headers[ci]
                    matched_by = by
            if best_score >= threshold:
                disp_name = cell_text(row[disp_col]).strip() if disp_col < len(row) else ""
                if not disp_name and best_col_name:
                    ci0 = table.headers.index(best_col_name)
                    disp_name = cell_text(row[ci0]).strip() if ci0 < len(row) else ""
                hits.append(Hit(
                    score=best_score,
                    row=excel_row,
                    fields=_row_fields(table, row),
                    matched_by=matched_by,
                    candidate_name=disp_name,
                    source_path=str(path),
                    sheet=table.sheet,
                    matched_column=best_col_name,
                ))
    hits.sort(key=lambda h: (-h.score, 0 if h.matched_by == "passport" else 1, h.sheet.casefold(), h.row))
    return hits[:max(1, limit)]


def match_candidate(
    path: str,
    name: str = "",
    passport_no: str = "",
    dob: str = "",
    sheet: str | Sequence[str] = "",
    name_column: str | Sequence[str] = "",
    header_row: int = 1,
    threshold: float = 0.55,
    limit: int = 5,
    *,
    all_sheets: bool = False,
) -> list[Hit]:
    """Match a visa/passport record against one or more sheets and columns of a workbook.

    Checks passport number first (exact match = 1.0), then compares names/values across all
    configured columns, and uses date of birth (if present) to strengthen uncertain matches.
    """
    target_name = prep_name(name)
    target_pp = norm_passport(passport_no)
    target_dob = _norm_date(dob)
    if not target_name.s and not target_pp:
        return []

    book = _load_book_cached(path)
    if not book.names:
        raise SheetError("The sheet is empty.")
    tabs = _resolve_sheets(book, sheet, all_sheets=all_sheets, strict=True)
    multi_tab = len(tabs) > 1 or all_sheets
    wanted_cols = parse_multi_values(name_column)
    multi_col = len(wanted_cols) > 1
    strict_cols = not (multi_tab or multi_col)

    hits: list[Hit] = []
    for tab in tabs:
        table = _load_tab_table(book, path, tab, header_row, multi_tab=multi_tab, wanted_columns=wanted_cols)
        if not table.headers:
            if multi_tab:
                continue
            raise SheetError("The sheet is empty.")
        cols = _resolve_search_cols(table, name_column, strict=strict_cols)
        if multi_col and not multi_tab and not any(
            h.casefold() in {c.casefold() for c in parse_multi_values(name_column)}
            for h in table.headers
        ):
            wanted = parse_multi_values(name_column)[0]
            raise SheetError(f"The sheet has no column called '{wanted}'. Columns: {', '.join(_active_headers(table))}")

        disp_col = _display_name_col(table, cols)
        pp_cols = [i for i, h in enumerate(table.headers)
                   if _PASSPORT_HDR.search(h) and not re.search(r"expir|issue|type|valid", h, re.I)]
        dob_cols = [i for i, h in enumerate(table.headers) if _DOB_HDR.search(h)]

        for row, excel_row in zip(table.rows, table.excel_rows):
            cand_name = cell_text(row[disp_col]).strip() if disp_col < len(row) else ""
            score = 0.0
            matched_by = "name"
            matched_col = ""

            # 1. Exact passport match wins immediately (handles completely different names in the sheet)
            if len(target_pp) >= 5 and pp_cols:
                for ci in pp_cols:
                    if ci < len(row) and norm_passport(cell_text(row[ci])) == target_pp:
                        score = 1.0
                        matched_by = "passport"
                        matched_col = table.headers[ci]
                        break

            # 2. Fuzzy / passport-vs-short-name / custom column match across all configured columns
            if score < 1.0 and name.strip():
                for ci in cols:
                    if ci >= len(row):
                        continue
                    val = cell_text(row[ci]).strip()
                    if not val:
                        continue
                    sc, by = score_cell_value(name, val, use_passport_name=True)
                    if sc > score:
                        score = sc
                        matched_by = by
                        matched_col = table.headers[ci]

                # 3. Date of birth corroboration when available in both visa and sheet
                if target_dob and dob_cols and score >= 0.35:
                    for ci in dob_cols:
                        if ci < len(row) and _norm_date(cell_text(row[ci])) == target_dob:
                            score = min(0.98, max(score + 0.20, 0.85))
                            matched_by = "dob+name"
                            break

            if score >= threshold:
                hits.append(Hit(
                    score=score,
                    row=excel_row,
                    fields=_row_fields(table, row),
                    matched_by=matched_by,
                    candidate_name=cand_name or (cell_text(row[cols[0]]).strip() if cols and cols[0] < len(row) else ""),
                    source_path=str(path),
                    sheet=table.sheet,
                    matched_column=matched_col,
                ))

    hits.sort(key=lambda h: (-h.score, 0 if h.matched_by == "passport" else 1, h.sheet.casefold(), h.row))
    return hits[:max(1, limit)]


def find_candidate_in_sources(
    sources: Sequence[SheetSource],
    name: str,
    *,
    threshold: float = 0.75,
    limit: int = 10,
) -> tuple[list[Hit], list[str]]:
    """Search every enabled `SheetSource` for `name`. Returns `(hits, warnings)`."""
    hits: list[Hit] = []
    warnings: list[str] = []
    for src in sources:
        if not src.enabled or not src.path:
            continue
        if not src.exists:
            warnings.append(f"Candidate sheet not found: {src.path}")
            continue
        try:
            src_hits = find_candidate(
                src.path,
                name,
                sheet=src.sheets,
                name_column=src.columns,
                header_row=src.header_row,
                threshold=threshold,
                limit=limit,
                all_sheets=src.all_sheets,
            )
            for h in src_hits:
                h.source_label = src.display_name
            hits.extend(src_hits)
        except SheetError as exc:
            warnings.append(f"{src.display_name}: {exc}")
        except Exception as exc:
            warnings.append(f"{src.display_name}: {exc}")
    hits.sort(key=lambda h: (-h.score, 0 if h.matched_by == "passport" else 1, h.source_path.casefold(), h.sheet.casefold(), h.row))
    return hits[:max(1, limit)], warnings


def match_candidate_in_sources(
    sources: Sequence[SheetSource],
    *,
    name: str = "",
    passport_no: str = "",
    dob: str = "",
    threshold: float = 0.55,
    limit: int = 10,
) -> tuple[list[Hit], list[str]]:
    """Match a record across all enabled `SheetSource`s. Returns `(hits, warnings)`."""
    hits: list[Hit] = []
    warnings: list[str] = []
    for src in sources:
        if not src.enabled or not src.path:
            continue
        if not src.exists:
            warnings.append(f"Candidate sheet not found: {src.path}")
            continue
        try:
            src_hits = match_candidate(
                src.path,
                name=name,
                passport_no=passport_no,
                dob=dob,
                sheet=src.sheets,
                name_column=src.columns,
                header_row=src.header_row,
                threshold=threshold,
                limit=limit,
                all_sheets=src.all_sheets,
            )
            for h in src_hits:
                h.source_label = src.display_name
            hits.extend(src_hits)
        except SheetError as exc:
            warnings.append(f"{src.display_name}: {exc}")
        except Exception as exc:
            warnings.append(f"{src.display_name}: {exc}")
    hits.sort(key=lambda h: (-h.score, 0 if h.matched_by == "passport" else 1, h.source_path.casefold(), h.sheet.casefold(), h.row))
    return hits[:max(1, limit)], warnings


def match_status(hits: list[Hit]) -> str:
    """'match' (high confidence) | 'possible' (needs manual check) | 'none'."""
    if not hits:
        return "none"
    top = hits[0]
    if top.matched_by in ("passport", "exact") or top.score >= 0.78:
        return "match"
    return "possible"
