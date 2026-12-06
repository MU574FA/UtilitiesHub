"""Unified Candidate Profile & Path Auto-Resolution engine (no Tk).

Resolves default candidate sheet, CV folder, DocPacker package folder, Badge Extractor
output folder, and Visa Tracker data folder from existing tool settings, and searches
across all of them for a candidate by name, phone, email, passport number, or badge number.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from . import candidate_lookup as CL
from .badges import _badge_no_score, _clean_cv_label, _name_similarity_score, transliterate_arabic
from .candidate_lookup import _norm_passport, _score_cell_value, parse_multi_values, resolve_tool_sheet_sources
from .fileops import transfer
from .fuzzy import lev_ratio, prep_name
from .settings import data_dir
from .sheets import Book, SheetError, Table, cell_text, guess_name_column, load_book
from .textutil import has_arabic, sanitize_filename
from .visa import LEVEL_ICON, STATUSES, TICKET_STATES, Person, Policy, days_left, deadline_of, level_of

CV_EXTS = {
    ".pdf", ".docx", ".doc", ".pptx", ".ppt", ".rtf", ".odt", ".txt",
    ".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp",
}
PACKAGE_EXTS = {".pdf", ".docx", ".doc", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}
BADGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".pdf"}

_PKG_NOISE = re.compile(
    r"\b(?:package|dossier|documents?|docs?|final|updated|new|copy|merged|compressed)\b",
    re.I,
)
_PLACEHOLDER_COL_RE = re.compile(r"^Column\s+\d+$", re.I)

_PASSPORT_HDR = re.compile(r"passport\s*(?:no|num|number|#)?|pp\s*no|رقم\s*الجواز|جواز", re.I)
_BADGE_HDR = re.compile(
    r"badge|emp(?:loyee)?\s*(?:id|no|num|#)|staff\s*(?:id|no)|id\s*(?:no|num|#)|card\s*(?:no|num|#)|"
    r"رقم\s*(?:الباج|البطاقة|الوظيفي|الموظف|الهوية)|باج",
    re.I,
)
_PHONE_HDR = re.compile(r"phone|mobile|whatsapp|whats\s*app|tel|cell|contact|هاتف|موبايل|جوال|واتساب", re.I)
_EMAIL_HDR = re.compile(r"e-?mail|البريد|ايميل|إيميل", re.I)
_JOB_HDR = re.compile(r"position|role|job|title|profession|trade|occupation|الوظيفة|المهنة", re.I)
_INTERVIEWER_HDR = re.compile(r"interviewer|recruiter|hiring|المقابل", re.I)
_NAT_HDR = re.compile(r"national|country|citizenship|الجنسية", re.I)
_STATUS_HDR = re.compile(r"^status$|joining\s*status|offer\s*status|حالة", re.I)
_VISA_STATUS_HDR = re.compile(r"visa\s*status|حالة\s*التأشيرة", re.I)
_JOIN_HDR = re.compile(r"joining\s*date|expected\s*join|تاريخ\s*المباشرة", re.I)
_AR_NAME_HDR = re.compile(r"arabic|عربي|الاسم", re.I)

_LATIN_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'.-]*")
_ARABIC_TOKEN_RE = re.compile(r"[\u0600-\u06FF]+")
_AR_TO_EN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

_DIR_CACHE_TTL = 30.0
_BOOK_CACHE: dict[str, tuple[float, Book]] = {}
_TABLE_CACHE: dict[tuple[str, str, int], tuple[float, Table, list[int]]] = {}
_DIR_CACHE: dict[tuple[str, tuple[str, ...]], tuple[float, list[Path]]] = {}


def clear_caches() -> None:
    """Clear workbook, table, and directory index caches (used by Refresh and tests)."""
    _BOOK_CACHE.clear()
    _TABLE_CACHE.clear()
    _DIR_CACHE.clear()
    CL.clear_caches()


# --------------------------------------------------------------------------- path resolution
def strip_template_root(raw: str | None) -> str:
    """Return the fixed directory root before any `{placeholder}` template segments."""
    text = (raw or "").strip()
    if not text:
        return ""
    if "{" in text:
        fixed = re.split(r"\{", text, maxsplit=1)[0]
        fixed = re.sub(r"[^/\\]*$", "", fixed)
        text = fixed.strip()
    text = text.rstrip("/\\")
    if len(text) == 2 and text[1] == ":":
        text += os.sep
    return str(Path(text)) if text else ""


@dataclass
class ResolvedSource:
    path: str
    source: str
    is_override: bool
    exists: bool


@dataclass
class SheetConfig:
    path: str
    tab: str
    name_column: str
    header_row: int
    source: str
    is_override: bool
    exists: bool
    tabs: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    all_sheets: bool = False
    label: str = ""


@dataclass
class CandidateSources:
    sheet: SheetConfig
    cv_folder: ResolvedSource
    package_folder: ResolvedSource
    badge_folder: ResolvedSource
    visa_folder: ResolvedSource
    sheets: list[SheetConfig] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.sheets and self.sheet.path:
            self.sheets = [self.sheet]


def _pick_source(candidates: list[tuple[str, str]], is_dir: bool = True) -> ResolvedSource:
    """Two-pass selection: prefer the first existing path, then the first configured non-empty path."""
    cleaned: list[tuple[str, str]] = []
    for raw, label in candidates:
        p = (raw or "").strip()
        if p:
            cleaned.append((p, label))
    for p, label in cleaned:
        ok = Path(p).is_dir() if is_dir else Path(p).is_file()
        if ok:
            return ResolvedSource(p, label, is_override=False, exists=True)
    if cleaned:
        p, label = cleaned[0]
        return ResolvedSource(p, label, is_override=False, exists=False)
    return ResolvedSource("", "Not configured", is_override=False, exists=False)


def _sheet_source_to_config(src: CL.SheetSource) -> SheetConfig:
    return SheetConfig(
        path=src.path,
        tab=(src.sheets[0] if src.sheets else ""),
        name_column=(src.columns[0] if src.columns else ""),
        header_row=src.header_row,
        source=src.source,
        is_override=src.is_override,
        exists=src.exists,
        tabs=list(src.sheets),
        columns=list(src.columns),
        all_sheets=src.all_sheets,
        label=src.display_name,
    )


def resolve_sheet_configs(settings) -> list[SheetConfig]:
    """Resolve all configured candidate sheet sources (custom overrides or tool fallbacks)."""
    sources = resolve_tool_sheet_sources(
        settings,
        "candidate_lookup",
        col_key="info_name_column",
        own_label="Custom",
        fallback_chain=(
            ("docpacker", "info_name_column", "Doc Packer sheet"),
            ("badge_extractor", "info_search_column", "Badge Extractor sheet"),
            ("cv_sorter", "info_name_column", "CV Sorter sheet"),
            ("visa", "info_name_column", "Visa Tracker sheet"),
        ),
    )
    return [_sheet_source_to_config(s) for s in sources]


def resolve_sheet_config(settings) -> SheetConfig:
    """Resolve primary candidate sheet path/tab/column/header_row from custom override or tool settings."""
    configs = resolve_sheet_configs(settings)
    if configs:
        for cfg in configs:
            if cfg.exists:
                return cfg
        return configs[0]
    return SheetConfig("", "", "", 1, "Not configured", is_override=False, exists=False)


def resolve_cv_folder(settings) -> ResolvedSource:
    """Resolve the candidate CVs root folder."""
    custom = str(settings.get("candidate_lookup.cv_folder", "") or "").strip()
    if custom:
        return ResolvedSource(custom, "Custom", is_override=True, exists=Path(custom).is_dir())

    candidates: list[tuple[str, str]] = []
    cv_dest = strip_template_root(str(settings.get("cv_sorter.dest_folder", "") or ""))
    if cv_dest:
        candidates.append((cv_dest, "CV Sorter output"))
    badge_cv = str(settings.get("badge_extractor.cv_folder", "") or "").strip()
    if badge_cv:
        candidates.append((badge_cv, "Badge Extractor CVs folder"))
    cv_watch = str(settings.get("cv_sorter.watch_folder", "") or "").strip()
    if cv_watch:
        candidates.append((str(Path(cv_watch) / "Sorted"), "CV Sorter watch/Sorted"))
    fp_src = str(settings.get("file_picker.source", "") or "").strip()
    if fp_src:
        candidates.append((fp_src, "File Picker source"))
    return _pick_source(candidates, is_dir=True)


def resolve_package_folder(settings, cv_folder: str = "") -> ResolvedSource:
    """Resolve the DocPacker package output folder (falling back to Documents/Packages under CVs)."""
    custom = str(settings.get("candidate_lookup.package_folder", "") or "").strip()
    if custom:
        return ResolvedSource(custom, "Custom", is_override=True, exists=Path(custom).is_dir())

    candidates: list[tuple[str, str]] = []
    dp_out = strip_template_root(str(settings.get("docpacker.output_folder", "") or ""))
    if dp_out:
        candidates.append((dp_out, "Doc Packer output"))
    if cv_folder and Path(cv_folder).is_dir():
        root = Path(cv_folder)
        for sub in ("Documents", "Packages"):
            cand = root / sub
            if cand.is_dir():
                candidates.append((str(cand), "Auto-detected under CVs folder"))
                break
    return _pick_source(candidates, is_dir=True)


def resolve_badge_folder(settings, cv_folder: str = "") -> ResolvedSource:
    """Resolve the Badge Extractor output folder (falling back to Badges under CVs)."""
    custom = str(settings.get("candidate_lookup.badge_folder", "") or "").strip()
    if custom:
        return ResolvedSource(custom, "Custom", is_override=True, exists=Path(custom).is_dir())

    candidates: list[tuple[str, str]] = []
    be_out = strip_template_root(str(settings.get("badge_extractor.output_folder", "") or ""))
    if be_out:
        candidates.append((be_out, "Badge Extractor output"))
    if cv_folder and Path(cv_folder).is_dir():
        cand = Path(cv_folder) / "Badges"
        if cand.is_dir():
            candidates.append((str(cand), "Auto-detected under CVs folder"))
    return _pick_source(candidates, is_dir=True)


def resolve_visa_folder(settings) -> ResolvedSource:
    """Resolve the Visa Tracker data folder (read-only check for people.json)."""
    raw = str(settings.get("visa.data_folder", "") or "").strip()
    if raw:
        folder = Path(raw)
        label = "Visa Tracker data folder"
    else:
        folder = data_dir() / "visa_tracker"
        label = "Default app data folder"
    return ResolvedSource(str(folder), label, is_override=False, exists=(folder / "people.json").is_file())


def resolve_sources(settings) -> CandidateSources:
    """Resolve all candidate data sources from settings."""
    sheets = resolve_sheet_configs(settings)
    sheet = next((c for c in sheets if c.exists), sheets[0]) if sheets else SheetConfig(
        "", "", "", 1, "Not configured", is_override=False, exists=False,
    )
    cv = resolve_cv_folder(settings)
    pkg = resolve_package_folder(settings, cv_folder=cv.path)
    badge = resolve_badge_folder(settings, cv_folder=cv.path)
    visa = resolve_visa_folder(settings)
    return CandidateSources(
        sheet=sheet,
        cv_folder=cv,
        package_folder=pkg,
        badge_folder=badge,
        visa_folder=visa,
        sheets=sheets,
    )


# --------------------------------------------------------------------------- data models
@dataclass
class SheetRecord:
    score: float
    row: int
    tab: str
    candidate_name: str
    matched_by: str
    fields: list[tuple[str, str]]
    summary_map: dict[str, str] = field(default_factory=dict)
    source_path: str = ""
    source_label: str = ""
    matched_column: str = ""

    @property
    def percent(self) -> int:
        return int(round(self.score * 100))

    def field_value(self, *patterns: str) -> str:
        """Return first non-empty field value whose heading matches any regex pattern."""
        compiled = [re.compile(p, re.I) for p in patterns]
        for heading, val in self.fields:
            if not val.strip():
                continue
            if any(rx.search(heading) for rx in compiled):
                return val.strip()
        return ""


@dataclass
class FileMatch:
    kind: str                                   # "cv" | "package" | "badge"
    path: Path
    score: float
    relative: str
    size: int
    mtime: float
    extra: str = ""

    @property
    def percent(self) -> int:
        return int(round(self.score * 100))


@dataclass
class VisaSummary:
    person_id: str
    name: str
    passport_no: str
    status: str
    status_label: str
    level: str
    level_icon: str
    days_left: int | None
    deadline: str
    ticket_state: str
    flight_date: str
    phone: str
    position: str
    group: str
    score: float

    @property
    def percent(self) -> int:
        return int(round(self.score * 100))


@dataclass
class CandidateProfile:
    query: str
    sources: CandidateSources
    sheet_hits: list[SheetRecord] = field(default_factory=list)
    cvs: list[FileMatch] = field(default_factory=list)
    packages: list[FileMatch] = field(default_factory=list)
    badges: list[FileMatch] = field(default_factory=list)
    visa_hits: list[VisaSummary] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- sheet loading & search
def _load_cached_book(path: str) -> Book:
    p = Path(path)
    if not p.is_file():
        raise SheetError(f"The sheet was not found: {path}")
    key = str(p)
    mtime = p.stat().st_mtime
    cached = _BOOK_CACHE.get(key)
    if cached and cached[0] == mtime:
        return cached[1]
    book = load_book(p)
    _BOOK_CACHE[key] = (mtime, book)
    return book


def _active_column_indices(table: Table) -> list[int]:
    """Return column indices with real headings or non-empty data (avoids 16k empty Excel columns)."""
    active: list[int] = []
    last_named = -1
    for i, h in enumerate(table.headers):
        if not _PLACEHOLDER_COL_RE.match(h.strip()):
            last_named = i
            active.append(i)
    if active:
        return active
    # Fallback when sheet has no named headers at all: scan first 50 columns for data
    upper = min(len(table.headers), max(last_named + 1, 50))
    for i in range(upper):
        if any(i < len(r) and cell_text(r[i]).strip() for r in table.rows[:50]):
            active.append(i)
    return active or list(range(min(len(table.headers), 30)))


def _cached_table(path: str, sheet: str, header_row: int) -> tuple[Table, list[int]]:
    p = Path(path)
    mtime = p.stat().st_mtime
    key = (str(p), sheet, max(1, int(header_row or 1)))
    cached = _TABLE_CACHE.get(key)
    if cached and cached[0] == mtime:
        return cached[1], cached[2]
    book = _load_cached_book(path)
    if sheet and sheet not in book.sheets:
        raise SheetError(f"The sheet has no tab called '{sheet}'. Tabs: {', '.join(book.names)}")
    table = book.table(sheet or None, key[2] - 1)
    active_cols = _active_column_indices(table)
    _TABLE_CACHE[key] = (mtime, table, active_cols)
    return table, active_cols


def _extract_summary_map(fields: list[tuple[str, str]], candidate_name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if candidate_name:
        out["name"] = candidate_name
    for heading, val in fields:
        h = heading.strip()
        v = val.strip()
        if not v:
            continue
        if "passport_no" not in out and _PASSPORT_HDR.search(h) and not re.search(r"expir|issue|type|valid", h, re.I):
            out["passport_no"] = v
        elif "badge_no" not in out and _BADGE_HDR.search(h):
            out["badge_no"] = v
        elif "phone" not in out and _PHONE_HDR.search(h):
            out["phone"] = v
        elif "email" not in out and _EMAIL_HDR.search(h):
            out["email"] = v
        elif "job_title" not in out and _JOB_HDR.search(h):
            out["job_title"] = v
        elif "interviewer" not in out and _INTERVIEWER_HDR.search(h):
            out["interviewer"] = v
        elif "nationality" not in out and _NAT_HDR.search(h):
            out["nationality"] = v
        elif "visa_status" not in out and _VISA_STATUS_HDR.search(h):
            out["visa_status"] = v
        elif "status" not in out and _STATUS_HDR.search(h):
            out["status"] = v
        elif "joining_date" not in out and _JOIN_HDR.search(h):
            out["joining_date"] = v
        elif "arabic_name" not in out and _AR_NAME_HDR.search(h) and has_arabic(v):
            out["arabic_name"] = v
    return out


def _digits(value: str) -> str:
    return re.sub(r"\D", "", (value or "").translate(_AR_TO_EN_DIGITS))


def _phone_score(query_digits: str, cell_val: str) -> float:
    cd = _digits(cell_val)
    if len(query_digits) < 6 or len(cd) < 6:
        return 0.0
    if query_digits == cd:
        return 0.99
    if query_digits in cd or cd in query_digits:
        return 0.96
    if len(query_digits) >= 7 and len(cd) >= 7 and query_digits[-7:] == cd[-7:]:
        return 0.94
    return 0.0


def _resolve_search_col_indices(
    headers: list[str],
    columns: Sequence[str] | str = "",
    *,
    strict: bool = True,
) -> list[int]:
    if not headers:
        return []
    wanted = parse_multi_values(columns, exact_candidates=headers)
    if not wanted:
        return [guess_name_column(headers)]
    low_map = {h.casefold(): idx for idx, h in enumerate(headers)}
    found: list[int] = []
    seen: set[int] = set()
    missing: list[str] = []
    for w in wanted:
        idx = low_map.get(w.casefold())
        if idx is None:
            missing.append(w)
        elif idx not in seen:
            seen.add(idx)
            found.append(idx)
    if strict and missing:
        raise SheetError(f"The sheet has no column called '{missing[0]}'. Columns: {', '.join(headers[:25])}")
    return found or [guess_name_column(headers)]


def _search_table(
    table: Table,
    active_cols: list[int],
    query: str,
    name_column: str = "",
    threshold: float = 0.55,
    *,
    columns: Sequence[str] | str = "",
    strict_columns: bool = True,
    source_path: str = "",
    source_label: str = "",
) -> list[SheetRecord]:
    if not table.headers or not table.rows:
        return []
    col_spec: Sequence[str] | str = columns if columns else name_column
    search_cols = _resolve_search_col_indices(table.headers, col_spec, strict=strict_columns)
    guessed_name = guess_name_column(table.headers)
    name_col = guessed_name if (not parse_multi_values(col_spec, exact_candidates=table.headers) or guessed_name in search_cols) else search_cols[0]

    active_set = set(active_cols) | set(search_cols) | {name_col}
    active_cols = sorted(active_set)

    pp_cols = [
        i for i in active_cols
        if _PASSPORT_HDR.search(table.headers[i]) and not re.search(r"expir|issue|type|valid", table.headers[i], re.I)
    ]
    badge_cols = [i for i in active_cols if _BADGE_HDR.search(table.headers[i])]
    phone_cols = [i for i in active_cols if _PHONE_HDR.search(table.headers[i])]
    email_cols = [i for i in active_cols if _EMAIL_HDR.search(table.headers[i])]
    ar_cols = [i for i in active_cols if i not in search_cols and _AR_NAME_HDR.search(table.headers[i])]

    q_clean = query.strip()
    q_pp = _norm_passport(q_clean)
    q_digits = _digits(q_clean)
    q_is_email = "@" in q_clean
    q_lower = q_clean.casefold()

    name_queries = [q_clean]
    if has_arabic(q_clean):
        trans = transliterate_arabic(q_clean)
        if trans and trans.casefold() != q_lower:
            name_queries.append(trans)

    hits: list[SheetRecord] = []
    for row, excel_row in zip(table.rows, table.excel_rows):
        cand_name = cell_text(row[name_col]).strip() if name_col < len(row) else ""
        best_score = 0.0
        matched_by = "name"
        matched_col = ""

        # 1. Exact passport match
        if len(q_pp) >= 5 and pp_cols:
            for ci in pp_cols:
                if ci < len(row) and _norm_passport(cell_text(row[ci])) == q_pp:
                    best_score, matched_by, matched_col = 1.0, "passport", table.headers[ci]
                    break

        # 2. Badge number match
        if best_score < 1.0 and len(q_digits) >= 3 and badge_cols:
            for ci in badge_cols:
                if ci < len(row):
                    s_badge = _badge_no_score(q_digits, cell_text(row[ci]))
                    if s_badge > best_score:
                        best_score, matched_by, matched_col = s_badge, "badge_no", table.headers[ci]

        # 3. Email match
        if best_score < 0.98 and q_is_email and email_cols:
            for ci in email_cols:
                if ci < len(row):
                    ev = cell_text(row[ci]).strip().casefold()
                    if ev == q_lower:
                        best_score, matched_by, matched_col = 0.99, "email", table.headers[ci]
                        break
                    if q_lower in ev and 0.90 > best_score:
                        best_score, matched_by, matched_col = 0.90, "email", table.headers[ci]

        # 4. Phone match
        if best_score < 0.96 and len(q_digits) >= 6 and phone_cols:
            for ci in phone_cols:
                if ci < len(row):
                    s_phone = _phone_score(q_digits, cell_text(row[ci]))
                    if s_phone > best_score:
                        best_score, matched_by, matched_col = s_phone, "phone", table.headers[ci]

        # 5. Selected search columns (name, Arabic name, custom columns, codes, etc.)
        if best_score < 1.0:
            for ci in search_cols:
                if ci >= len(row):
                    continue
                val = cell_text(row[ci]).strip()
                if not val:
                    continue
                col_hdr = table.headers[ci]
                for nq in name_queries:
                    s_name = _name_similarity_score(nq, val)
                    if s_name > best_score:
                        best_score, matched_by, matched_col = s_name, "name", col_hdr
                if best_score < 1.0:
                    s_val, by_val = _score_cell_value(q_clean, val, use_passport_name=False)
                    if s_val > best_score:
                        best_score = s_val
                        matched_by = by_val if ci != name_col else ("name" if by_val == "exact" else by_val)
                        matched_col = col_hdr

        # 6. Extra Arabic name column match
        if best_score < 0.99 and ar_cols:
            for ci in ar_cols:
                if ci < len(row):
                    av = cell_text(row[ci]).strip()
                    if av:
                        for nq in name_queries:
                            s_ar = _name_similarity_score(nq, av)
                            if s_ar > best_score:
                                best_score, matched_by, matched_col = s_ar, "arabic_name", table.headers[ci]

        if best_score >= threshold:
            fields = [
                (table.headers[i], cell_text(row[i]).strip())
                for i in active_cols
                if i < len(row) and cell_text(row[i]).strip()
            ]
            summary = _extract_summary_map(fields, cand_name)
            hits.append(SheetRecord(
                score=best_score,
                row=excel_row,
                tab=table.sheet,
                candidate_name=cand_name or (fields[0][1] if fields else ""),
                matched_by=matched_by,
                fields=fields,
                summary_map=summary,
                source_path=source_path,
                source_label=source_label,
                matched_column=matched_col,
            ))

    hits.sort(key=lambda r: (-r.score, r.row))
    return hits


def search_sheet(
    cfg: SheetConfig,
    query: str,
    *,
    all_tabs: bool = False,
    threshold: float = 0.55,
    limit: int = 15,
) -> list[SheetRecord]:
    """Search configured tab(s) (or all tabs) and column(s) of a candidate sheet."""
    q = (query or "").strip()
    if not q or not cfg.path:
        return []
    book = _load_cached_book(cfg.path)
    if not book.names:
        return []

    effective_all_tabs = bool(all_tabs or cfg.all_sheets or cfg.tab.strip() == "*")
    wanted_tabs = list(cfg.tabs) if cfg.tabs else ([] if cfg.tab.strip() == "*" else parse_multi_values(cfg.tab, exact_candidates=book.names))
    wanted_cols = list(cfg.columns) if cfg.columns else parse_multi_values(cfg.name_column)

    if effective_all_tabs:
        tabs_to_search = list(book.names)
    elif wanted_tabs:
        by_low = {n.casefold(): n for n in book.names}
        tabs_to_search = []
        seen_tabs: set[str] = set()
        missing_tabs: list[str] = []
        for wt in wanted_tabs:
            actual = by_low.get(wt.casefold())
            if actual is None:
                missing_tabs.append(wt)
            elif actual.casefold() not in seen_tabs:
                seen_tabs.add(actual.casefold())
                tabs_to_search.append(actual)
        if not tabs_to_search:
            raise SheetError(f"The sheet has no tab called '{missing_tabs[0]}'. Tabs: {', '.join(book.names)}")
        if len(wanted_tabs) == 1 and missing_tabs:
            raise SheetError(f"The sheet has no tab called '{missing_tabs[0]}'. Tabs: {', '.join(book.names)}")
    else:
        tabs_to_search = [book.names[0]]

    multi_tab = len(tabs_to_search) > 1 or effective_all_tabs
    strict_cols = (not multi_tab) and len(wanted_cols) <= 1
    src_label = cfg.label or Path(cfg.path).name

    all_hits: list[SheetRecord] = []
    for tab_name in tabs_to_search:
        try:
            table, active_cols = _cached_table(cfg.path, tab_name, cfg.header_row)
            if multi_tab and cfg.header_row > 1 and (
                not table.rows
                or (table.headers and all(_PLACEHOLDER_COL_RE.match(h) for h in table.headers[:10]))
            ):
                t1, c1 = _cached_table(cfg.path, tab_name, 1)
                if t1.rows:
                    table, active_cols = t1, c1
            if not table.rows:
                continue
            all_hits.extend(_search_table(
                table,
                active_cols,
                q,
                threshold=threshold,
                columns=wanted_cols,
                strict_columns=strict_cols,
                source_path=cfg.path,
                source_label=src_label,
            ))
        except SheetError:
            if not multi_tab:
                raise
            continue

    all_hits.sort(key=lambda r: (-r.score, r.tab.casefold(), r.row))
    return all_hits[:max(1, limit)]


def search_sheets(
    configs: Sequence[SheetConfig],
    query: str,
    *,
    all_tabs: bool = False,
    threshold: float = 0.55,
    limit: int = 15,
) -> tuple[list[SheetRecord], list[str]]:
    """Search across multiple `SheetConfig` sources. Returns `(hits, warnings)`."""
    q = (query or "").strip()
    if not q:
        return [], []
    all_hits: list[SheetRecord] = []
    warnings: list[str] = []
    for cfg in configs:
        if not cfg.path:
            continue
        if not cfg.exists:
            warnings.append(f"Candidate sheet not found: {cfg.path}")
            continue
        try:
            all_hits.extend(search_sheet(
                cfg,
                q,
                all_tabs=all_tabs,
                threshold=threshold,
                limit=limit,
            ))
        except SheetError as exc:
            warnings.append(str(exc))
        except Exception as exc:
            warnings.append(f"Sheet lookup error ({cfg.label or Path(cfg.path).name}): {exc}")

    all_hits.sort(key=lambda r: (-r.score, (r.source_label or r.source_path).casefold(), r.tab.casefold(), r.row))
    return all_hits[:max(1, limit)], warnings


# --------------------------------------------------------------------------- file indexing & matching
def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _index_files(root: Path, exts: set[str], exclude_dirs: tuple[Path, ...] = ()) -> list[Path]:
    """Walk `root` for matching extensions while pruning excluded subtrees and hidden/duplicate dirs."""
    if not root.is_dir():
        return []
    excl_resolved: list[Path] = []
    root_resolved = root.resolve()
    for ex in exclude_dirs:
        try:
            ex_res = ex.resolve()
        except OSError:
            continue
        if ex_res != root_resolved and _is_relative_to(ex_res, root_resolved):
            excl_resolved.append(ex_res)

    cache_key = (str(root_resolved), tuple(sorted(str(e) for e in excl_resolved)) + tuple(sorted(exts)))
    now = time.monotonic()
    cached = _DIR_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _DIR_CACHE_TTL:
        return [p for p in cached[1] if p.exists()]

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for d in dirnames:
            if d.startswith(".") or d == "_duplicates":
                continue
            sub = cur / d
            if any(_is_relative_to(sub, ex) for ex in excl_resolved):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in filenames:
            if fn.startswith(("~$", ".")):
                continue
            p = cur / fn
            if p.suffix.lower() in exts:
                files.append(p)

    _DIR_CACHE[cache_key] = (now, files)
    return files


def _build_queries(
    raw_query: str = "",
    candidate_name: str = "",
    arabic_name: str = "",
    extra_names: tuple[str, ...] | list[str] = (),
) -> list[tuple[str, list[str]]]:
    raw_list: list[str] = []
    for item in (candidate_name, raw_query, arabic_name, *extra_names):
        s = (item or "").strip()
        if not s:
            continue
        raw_list.append(s)
        if has_arabic(s):
            trans = transliterate_arabic(s)
            if trans:
                raw_list.append(trans)
    unique = list(dict.fromkeys(raw_list))
    out: list[tuple[str, list[str]]] = []
    for q in unique:
        tokens = [t for t in prep_name(q).tokens if len(t) >= 2]
        if q:
            out.append((q, tokens))
    return out


def _score_text_against_queries(candidate_text: str, queries: list[tuple[str, list[str]]]) -> float:
    if not candidate_text.strip():
        return 0.0
    best = 0.0
    cand_tokens = prep_name(candidate_text).tokens
    for q, q_tokens in queries:
        s = _name_similarity_score(q, candidate_text)
        if s < 0.92 and len(q_tokens) >= 2 and cand_tokens:
            if all(max((lev_ratio(t, c) for c in cand_tokens), default=0.0) >= 0.85 for t in q_tokens):
                s = max(s, 0.92)
        if s > best:
            best = s
    return best


def _clean_package_label(raw: str) -> str:
    spaced = re.sub(r"[_\-.]+", " ", raw or "")
    cleaned = _PKG_NOISE.sub(" ", spaced)
    return " ".join(cleaned.split()).strip()


def _badge_candidates_from_stem(stem: str) -> tuple[list[str], str]:
    """Extract searchable name segments and detected badge number from a badge filename stem."""
    segments = [s.strip() for s in re.split(r"[-_]+", stem) if s.strip()]
    latin = " ".join(_LATIN_TOKEN_RE.findall(stem))
    arabic = " ".join(_ARABIC_TOKEN_RE.findall(stem))
    digits = re.findall(r"\d{3,}", stem.translate(_AR_TO_EN_DIGITS))
    badge_no = digits[0] if digits else ""
    texts = [t for t in (stem.replace("-", " ").replace("_", " "), *segments, latin, arabic) if t and not t.isdigit()]
    return list(dict.fromkeys(texts)), badge_no


def _history_cv_files(history_path: Path | None) -> list[Path]:
    """Return existing destination CV paths recorded in `cv_history.csv`."""
    if history_path is None or not history_path.is_file():
        return []
    out: list[Path] = []
    try:
        with history_path.open(newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                for key in ("saved_path", "dest", "target"):
                    raw = (row.get(key) or "").strip()
                    if raw:
                        p = Path(raw)
                        if p.is_file():
                            out.append(p)
    except OSError:
        return []
    return out


def find_candidate_files(
    kind: str,
    folder: str | Path,
    *,
    raw_query: str = "",
    candidate_name: str = "",
    arabic_name: str = "",
    extra_names: tuple[str, ...] | list[str] = (),
    badge_no: str = "",
    passport_no: str = "",
    exclude_dirs: tuple[Path, ...] = (),
    history_path: Path | None = None,
    threshold: float = 0.55,
    limit: int = 15,
) -> list[FileMatch]:
    """Search a folder tree for candidate files of `kind` ('cv' | 'package' | 'badge')."""
    root = Path(folder) if folder else None
    queries = _build_queries(raw_query, candidate_name, arabic_name, extra_names)
    id_digits: list[str] = []
    for raw_id in (badge_no, raw_query):
        d = _digits(raw_id)
        if len(d) >= 3 and d not in id_digits:
            id_digits.append(d)
    pp_norm = _norm_passport(passport_no or (raw_query if re.search(r"[A-Za-z]\d|\d[A-Za-z]", raw_query) else ""))

    if not queries and not id_digits and len(pp_norm) < 5:
        return []

    exts = CV_EXTS if kind == "cv" else PACKAGE_EXTS if kind == "package" else BADGE_EXTS
    candidates = _index_files(root, exts, exclude_dirs=exclude_dirs) if (root and root.is_dir()) else []
    if kind == "cv" and history_path is not None:
        candidates = list(candidates) + _history_cv_files(history_path)

    best_by_resolved: dict[str, FileMatch] = {}
    for p in candidates:
        try:
            res_key = str(p.resolve()).casefold()
            st = p.stat()
        except OSError:
            continue

        parent_name = p.parent.name if (root and p.parent != root) else ""
        extra = ""

        if kind == "cv":
            stem_clean = _clean_cv_label(p.stem)
            parent_clean = _clean_cv_label(parent_name)
            parent_prefix = _clean_cv_label(parent_name.split(" - ", 1)[0]) if " - " in parent_name else ""
            texts = [t for t in (stem_clean, parent_clean, parent_prefix, f"{parent_clean} {stem_clean}".strip()) if t]
            score = max((_score_text_against_queries(t, queries) for t in texts), default=0.0)
        elif kind == "package":
            stem_head = p.stem.split(" - package", 1)[0] if " - package" in p.stem.casefold() else p.stem
            stem_clean = _clean_package_label(stem_head)
            parent_clean = _clean_package_label(parent_name)
            texts = [t for t in (stem_clean, parent_clean, f"{parent_clean} {stem_clean}".strip()) if t]
            score = max((_score_text_against_queries(t, queries) for t in texts), default=0.0)
        else:
            texts, detected_no = _badge_candidates_from_stem(p.stem)
            extra = detected_no
            score = max((_score_text_against_queries(t, queries) for t in texts), default=0.0)

        # Digit / badge / passport matching
        raw_id_hay = f"{p.stem} {parent_name}".translate(_AR_TO_EN_DIGITS)
        digit_groups = re.findall(r"\d+", raw_id_hay)
        joined_digits = "".join(digit_groups)
        for d in id_digits:
            if d in digit_groups:
                score = max(score, 0.99)
            elif d in joined_digits:
                score = max(score, 0.90)
        if len(pp_norm) >= 5 and pp_norm in _norm_passport(raw_id_hay):
            score = max(score, 0.98)

        if score < threshold:
            continue

        if root and _is_relative_to(p, root):
            try:
                rel = str(p.resolve().relative_to(root.resolve()))
            except (OSError, ValueError):
                rel = p.parent.name
        else:
            rel = str(p.parent)

        prev = best_by_resolved.get(res_key)
        if prev is None or score > prev.score:
            best_by_resolved[res_key] = FileMatch(
                kind=kind,
                path=p,
                score=score,
                relative=rel,
                size=st.st_size,
                mtime=st.st_mtime,
                extra=extra,
            )

    matches = list(best_by_resolved.values())
    matches.sort(key=lambda m: (-m.score, m.path.name.casefold()))
    return matches[:max(1, limit)]


def find_cvs(
    folder: str | Path,
    *,
    raw_query: str = "",
    candidate_name: str = "",
    arabic_name: str = "",
    badge_no: str = "",
    passport_no: str = "",
    exclude_dirs: tuple[Path, ...] = (),
    history_path: Path | None = None,
    threshold: float = 0.55,
    limit: int = 15,
) -> list[FileMatch]:
    return find_candidate_files(
        "cv",
        folder,
        raw_query=raw_query,
        candidate_name=candidate_name,
        arabic_name=arabic_name,
        badge_no=badge_no,
        passport_no=passport_no,
        exclude_dirs=exclude_dirs,
        history_path=history_path,
        threshold=threshold,
        limit=limit,
    )


def find_packages(
    folder: str | Path,
    *,
    raw_query: str = "",
    candidate_name: str = "",
    arabic_name: str = "",
    passport_no: str = "",
    threshold: float = 0.55,
    limit: int = 15,
) -> list[FileMatch]:
    return find_candidate_files(
        "package",
        folder,
        raw_query=raw_query,
        candidate_name=candidate_name,
        arabic_name=arabic_name,
        passport_no=passport_no,
        threshold=threshold,
        limit=limit,
    )


def find_badges(
    folder: str | Path,
    *,
    raw_query: str = "",
    candidate_name: str = "",
    arabic_name: str = "",
    badge_no: str = "",
    threshold: float = 0.55,
    limit: int = 15,
) -> list[FileMatch]:
    return find_candidate_files(
        "badge",
        folder,
        raw_query=raw_query,
        candidate_name=candidate_name,
        arabic_name=arabic_name,
        badge_no=badge_no,
        threshold=threshold,
        limit=limit,
    )


# --------------------------------------------------------------------------- Visa Tracker (read-only)
def find_visa_matches(
    visa_folder: str | Path,
    settings,
    *,
    query: str = "",
    candidate_name: str = "",
    passport_no: str = "",
    threshold: float = 0.55,
    limit: int = 5,
) -> list[VisaSummary]:
    """Read-only lookup in Visa Tracker's `people.json` without creating folders or files."""
    people_file = Path(visa_folder) / "people.json"
    if not people_file.is_file():
        return []
    try:
        raw_data = json.loads(people_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw_people = raw_data.get("people", []) if isinstance(raw_data, dict) else []
    if not raw_people:
        return []

    pol = Policy.from_settings(settings)
    today = dt.date.today()
    status_labels = dict(STATUSES)
    ticket_labels = dict(TICKET_STATES)

    queries = _build_queries(query, candidate_name)
    q_pp = _norm_passport(passport_no or (query if re.search(r"[A-Za-z]\d|\d[A-Za-z]", query) else ""))
    q_digits = _digits(query)

    hits: list[VisaSummary] = []
    for raw in raw_people:
        if not isinstance(raw, dict):
            continue
        p = Person.from_dict(raw)
        score = 0.0
        if len(q_pp) >= 5 and _norm_passport(p.passport_no) == q_pp:
            score = 1.0
        if score < 0.99 and len(q_digits) >= 6 and p.phone:
            score = max(score, _phone_score(q_digits, p.phone))
        if score < 0.99 and p.name and queries:
            score = max(score, _score_text_against_queries(p.name, queries))
        if score < threshold:
            continue

        dl = days_left(p, today, pol)
        dline = deadline_of(p, pol)
        lvl = level_of(p, today, pol)
        hits.append(VisaSummary(
            person_id=p.id,
            name=p.name,
            passport_no=p.passport_no,
            status=p.status,
            status_label=status_labels.get(p.status, p.status),
            level=lvl,
            level_icon=LEVEL_ICON.get(lvl, ""),
            days_left=dl,
            deadline=dline.isoformat() if dline else "",
            ticket_state=ticket_labels.get(p.ticket_status, p.ticket_status),
            flight_date=p.flight_date,
            phone=p.phone,
            position=p.position,
            group=p.group,
            score=score,
        ))

    hits.sort(key=lambda h: (-h.score, h.name.casefold()))
    return hits[:max(1, limit)]


# --------------------------------------------------------------------------- orchestration & export
def _cv_exclusions(sources: CandidateSources) -> tuple[Path, ...]:
    excl: list[Path] = []
    for src in (sources.package_folder, sources.badge_folder):
        if src.path:
            excl.append(Path(src.path))
    return tuple(excl)


def lookup_files_for_record(
    record: SheetRecord | None,
    query: str,
    sources: CandidateSources,
    settings=None,
    *,
    threshold: float = 0.55,
    limit: int = 15,
    history_path: Path | None = None,
) -> tuple[list[FileMatch], list[FileMatch], list[FileMatch], list[VisaSummary]]:
    """Find CVs, packages, badges, and Visa Tracker matches for a specific sheet record (or raw query)."""
    cand_name = record.candidate_name if record else ""
    ar_name = record.summary_map.get("arabic_name", "") if record else ""
    badge_no = record.summary_map.get("badge_no", "") if record else ""
    passport_no = record.summary_map.get("passport_no", "") if record else ""
    # When a sheet record is selected, prioritize its identifiers rather than unrelated phone/email digits
    q_for_files = "" if cand_name else query

    cvs = find_cvs(
        sources.cv_folder.path,
        raw_query=q_for_files,
        candidate_name=cand_name,
        arabic_name=ar_name,
        badge_no=badge_no,
        passport_no=passport_no,
        exclude_dirs=_cv_exclusions(sources),
        history_path=history_path,
        threshold=threshold,
        limit=limit,
    )
    packages = find_packages(
        sources.package_folder.path,
        raw_query=q_for_files,
        candidate_name=cand_name,
        arabic_name=ar_name,
        passport_no=passport_no,
        threshold=threshold,
        limit=limit,
    )
    badges = find_badges(
        sources.badge_folder.path,
        raw_query=q_for_files,
        candidate_name=cand_name,
        arabic_name=ar_name,
        badge_no=badge_no,
        threshold=threshold,
        limit=limit,
    )
    visa_hits = (
        find_visa_matches(
            sources.visa_folder.path,
            settings,
            query=q_for_files or query,
            candidate_name=cand_name,
            passport_no=passport_no,
            threshold=threshold,
        )
        if settings is not None and sources.visa_folder.exists
        else []
    )
    return cvs, packages, badges, visa_hits


def lookup_candidate(
    query: str,
    settings,
    *,
    all_tabs: bool = False,
    threshold: float = 0.55,
    limit: int = 15,
    history_path: Path | None = None,
    selected_record: SheetRecord | None = None,
) -> CandidateProfile:
    """Run unified lookup across sheet, CVs, packages, badges, and Visa Tracker."""
    q = (query or "").strip()
    sources = resolve_sources(settings)
    warnings: list[str] = []
    if not q:
        return CandidateProfile(query="", sources=sources)

    sheet_hits: list[SheetRecord] = []
    if sources.sheets:
        sheet_hits, sheet_warnings = search_sheets(
            sources.sheets,
            q,
            all_tabs=all_tabs,
            threshold=threshold,
            limit=limit,
        )
        warnings.extend(sheet_warnings)

    active_record = selected_record or (sheet_hits[0] if sheet_hits else None)
    cvs, packages, badges, visa_hits = lookup_files_for_record(
        active_record,
        q,
        sources,
        settings=settings,
        threshold=threshold,
        limit=limit,
        history_path=history_path,
    )

    return CandidateProfile(
        query=q,
        sources=sources,
        sheet_hits=sheet_hits,
        cvs=cvs,
        packages=packages,
        badges=badges,
        visa_hits=visa_hits,
        warnings=warnings,
    )


def export_candidate_bundle(
    dest_root: Path,
    candidate_name: str,
    files: list[tuple[str, Path]],
    info_fields: list[tuple[str, str]],
    journal=None,
) -> tuple[Path, list[Path]]:
    """Copy a candidate's CV/package/badge and write `candidate_info.txt` into `<dest_root>/<name>/`."""
    folder_name = sanitize_filename((candidate_name or "").strip()) or "Candidate"
    bundle_dir = Path(dest_root) / folder_name
    bundle_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for label, src in files:
        src_path = Path(src)
        if not src_path.is_file():
            continue
        stem = sanitize_filename(f"{label} - {src_path.stem}" if label else src_path.stem) or src_path.stem
        out = transfer(
            src_path,
            bundle_dir,
            stem,
            action="copy",
            policy="number",
            journal=journal,
            tool="candidate_lookup",
            note=f"candidate bundle: {folder_name}",
        )
        written.append(out)

    if info_fields:
        info_path = bundle_dir / "candidate_info.txt"
        lines = [f"{k}: {v}" for k, v in info_fields if str(v).strip()]
        info_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(info_path)

    return bundle_dir, written
