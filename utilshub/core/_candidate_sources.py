"""Candidate data source & folder auto-resolution helpers (no Tk)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import candidate_lookup as CL
from .candidate_lookup import resolve_tool_sheet_sources
from .settings import data_dir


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
