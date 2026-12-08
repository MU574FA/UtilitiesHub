"""Extract Hub Tk-free REST API (`/api/tools/screenshot/*`, `ocr_match`, `passport`, `similarity_search`, `badge_extractor`)."""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import itertools
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageGrab, ImageOps

from ...core import badges as B
from ...core import llm, ocr
from ...core.appendfile import AppendError, append_records, flush_pending
from ...core.candidate_lookup import SheetSource, resolve_tool_sheet_sources
from ...core.fields import ExtractContext, FieldEngine, FieldSpec, join_values, parse_specs
from ...core.fileops import batch_note, new_batch, predicted_name, transfer
from ...core.mrz import parse_mrz, passport_summary
from ...core.ocr_search import (
    CHANGE_POLICIES,
    SEARCH_MODES,
    CachedDoc,
    ChangedFile,
    CorpusIndex,
    OcrTextStore,
    SearchHit,
    SearchOptions,
    classify_files,
    collect_search_files,
    find_highlight_spans,
    format_doc_pages,
    index_files,
    make_pasted_doc,
    norm_path,
    ocr_config_signature,
    search_by_documents,
    search_documents,
)
from ...core.readers import DocInfo, ReadOptions, read_document, supported_extensions
from ...core.sheets import formula_safe, write_csv, write_xlsx
from ...core.templates import render_clipboard
from ...core.textmatch import TextHit, find_text, split_patterns
from ...core.textutil import human_size, parse_ext_list
from ...core.watcher import FolderWatcher
from ..fs_api import stage_upload_bytes, validate_safe_path

SHOT_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff", ".gif")
_FILE_TYPE_CHOICES = [
    ("all", "All supported"),
    ("pdf", "PDF"),
    ("images", "Images"),
    ("office", "Office"),
    ("text", "Plain text"),
]

_shot_cap_ids = itertools.count(1)
_shot_row_ids = itertools.count(1)
_badge_ids = itertools.count(1)


def _decode_b64_image(raw_b64: str) -> Image.Image:
    s = str(raw_b64 or "").strip()
    if "," in s and s.startswith("data:"):
        s = s.split(",", 1)[1]
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"Invalid base64 image: {exc}") from exc
    im = Image.open(io.BytesIO(raw))
    im.load()
    return im


def _encode_image_b64(img: Image.Image, fmt: str = "png") -> tuple[str, str]:
    buf = io.BytesIO()
    if fmt.lower() in ("jpg", "jpeg"):
        im = img.convert("RGB") if img.mode not in ("RGB", "L") else img
        im.save(buf, "JPEG", quality=88)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/png"


# =========================================================================== 1. Screenshot Extractor
@dataclass
class CaptureItem:
    id: str
    image: Image.Image | None
    source: str
    text: str = ""
    values: dict[str, list[str]] = field(default_factory=dict)
    ai_fields: list[str] = field(default_factory=list)
    when: datetime = field(default_factory=datetime.now)


class ScreenshotController:
    """Headless Screenshot Extractor controller (wired to `WebAppContext` clipboard poller)."""

    id = "screenshot"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.rows: list[dict[str, Any]] = []
        self.captures: dict[str, CaptureItem] = {}
        self.latest_capture_id: str | None = None

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"screenshot.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"screenshot.{key}", value)

    def specs(self) -> list[FieldSpec]:
        return parse_specs(self._get("fields") or [])

    # ------------------------------------------------------------------ automation hooks
    def can_automate(self) -> bool:
        return bool(self._get("watch_clipboard", False))

    def auto_running(self) -> bool:
        return bool(self._get("watch_clipboard", False)) and bool(
            getattr(self.ctx, "_bg_started", False) and not self.ctx._stop_event.is_set()
        )

    def start_auto(self) -> None:
        self._put("watch_clipboard", True)
        if not self.ctx._bg_started:
            self.ctx.start_background_services()

    def stop_auto(self) -> None:
        self._put("watch_clipboard", False)

    def auto_summary(self) -> str:
        return f"{len(self.rows)} rows in the session"

    def stats(self) -> dict[str, Any]:
        return {"Rows": len(self.rows)}

    def badge(self) -> str:
        return ""

    # ------------------------------------------------------------------ extraction & ingest
    def extract_into(self, cap: CaptureItem) -> None:
        engine = FieldEngine(self.specs(), ExtractContext.from_settings(self.ctx.settings))
        if not cap.text.strip():
            cap.values, cap.ai_fields = {}, []
            return
        result = engine.extract_detailed(cap.text, None)
        cap.values = result.values
        label = {sp.key: sp.label for sp in engine.specs}
        cap.ai_fields = [label.get(k, k) for k in result.ai_keys()]
        for err in result.errors:
            self.ctx.log(f"AI: {err} (the Rules result was used where possible)", "warn", tool=self.id)

    def _ocr_and_extract(self, cap: CaptureItem) -> None:
        cfg = ocr.OcrConfig.from_settings(self.ctx.settings)
        if cap.image is not None:
            cap.text = ocr.safe_ocr(cap.image, cfg) if cfg.enabled else ""
        self.extract_into(cap)
        self.ctx.last_text = cap.text

    def _serialize_capture(self, cap: CaptureItem, include_image: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": cap.id,
            "source": cap.source,
            "text": cap.text,
            "values": {k: list(v) for k, v in cap.values.items()},
            "joined": {
                s.key: join_values(cap.values.get(s.key, []), s)
                for s in self.specs()
                if s.enabled
            },
            "ai_fields": list(cap.ai_fields),
            "when": cap.when.strftime("%H:%M:%S"),
            "has_image": cap.image is not None,
        }
        if include_image and cap.image is not None:
            im = cap.image.copy()
            im.thumbnail((900, 700))
            b64, mime = _encode_image_b64(im, "png")
            out["image_base64"] = b64
            out["mime"] = mime
        return out

    def _header(self) -> list[tuple[str, str]]:
        return [("_time", "Time")] + [(s.key, s.label) for s in self.specs() if s.enabled]

    def _matrix(self) -> list[list[str]]:
        head = self._header()
        return [[h for _, h in head]] + [[str(r.get(k, "")) for k, _ in head] for r in self.rows]

    def _autosave(self) -> None:
        path = str(self._get("autosave_path", "") or "").strip()
        if path:
            try:
                write_csv(path, self._matrix())
            except OSError as exc:
                self.ctx.log(f"Could not write {path}: {exc}", "error", tool=self.id)

    def _render_clipboard_for(self, values: dict[str, str], source: str) -> str:
        fmt = str(self._get("copy_format", "") or "").strip()
        if not fmt:
            return ""
        rec = next((r for r in (self._get("clipboard") or []) if r.get("name") == fmt), None)
        if not rec:
            return ""
        fields = {k: [v] for k, v in values.items() if v}
        return render_clipboard(rec.get("template", ""), fields, source)

    def add_row(self, source: str, values: dict[str, str], when: datetime | None = None) -> tuple[dict[str, Any], str]:
        row_id = f"sr-{next(_shot_row_ids)}"
        when = when or datetime.now()
        row: dict[str, Any] = {
            "_id": row_id,
            "_time": when.strftime("%H:%M:%S"),
            "_source": source,
            **values,
        }
        with self._lock:
            self.rows.append(row)
        self._autosave()
        append_file = str(self._get("append_file", "") or "").strip()
        if append_file:
            try:
                flush_pending(append_file)
                append_records(
                    append_file,
                    [{"source": source, **{h: row.get(k, "") for k, h in self._header()[1:]}}],
                )
            except AppendError:
                pass
        clip_txt = self._render_clipboard_for(values, source)
        self.ctx.log(f"Added screenshot row ({source})", "ok", tool=self.id)
        return row, clip_txt

    def ingest_image(self, image: Image.Image, source: str = "clipboard") -> dict[str, Any]:
        """Called both by API endpoints and `WebAppContext._poll_clipboard_once`."""
        try:
            clean_img = ImageOps.exif_transpose(image).convert("RGB")
        except Exception:
            clean_img = image.convert("RGB")
        cap = CaptureItem(id=f"cap-{next(_shot_cap_ids)}", image=clean_img, source=source)
        self._ocr_and_extract(cap)
        specs = self.specs()
        missing = [
            s
            for s in specs
            if s.enabled and s.searched and s.level == "required" and not cap.values.get(s.key)
        ]
        mode = str(self._get("auto_mode", "off") or "off")
        if (mode == "always" and cap.text.strip()) or (
            mode == "clean" and cap.text.strip() and not missing
        ):
            vals = {
                s.key: join_values(
                    cap.values.get(s.key, [])[:1] if s.kind not in ("keywords",) else cap.values.get(s.key, []),
                    s,
                )
                for s in specs
            }
            row, clip_txt = self.add_row(cap.source, vals, cap.when)
            self.ctx.events.publish(
                "tool_update",
                {"tool": self.id, "event": "row_added", "payload": {"row": row, "clipboard_text": clip_txt}},
            )
            return {"auto_added": True, "row": row, "clipboard_text": clip_txt, "capture": self._serialize_capture(cap)}

        with self._lock:
            self.captures[cap.id] = cap
            self.latest_capture_id = cap.id
        ser = self._serialize_capture(cap)
        self.ctx.events.publish("tool_update", {"tool": self.id, "event": "capture", "payload": ser})
        return {"auto_added": False, "row": None, "clipboard_text": "", "capture": ser}

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        for raw in paths:
            f = Path(raw)
            files = (
                [x for x in sorted(f.iterdir()) if x.is_file() and x.suffix.lower() in SHOT_IMAGE_EXTS]
                if f.is_dir()
                else [f]
            )
            for x in files:
                if x.suffix.lower() not in SHOT_IMAGE_EXTS or not x.is_file():
                    continue
                try:
                    with Image.open(x) as im:
                        im.load()
                        self.ingest_image(im.copy(), x.name)
                except Exception as exc:
                    self.ctx.log(f"{x.name}: {exc}", "error", tool=self.id)

    def state(self) -> dict[str, Any]:
        with self._lock:
            specs = self.specs()
            cols = [{"key": "_time", "label": "Time"}] + [
                {"key": s.key, "label": s.label, "kind": s.kind, "level": s.level}
                for s in specs
                if s.enabled
            ]
            pending = (
                self._serialize_capture(self.captures[self.latest_capture_id])
                if self.latest_capture_id and self.latest_capture_id in self.captures
                else None
            )
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "watch_clipboard": bool(self._get("watch_clipboard", False)),
                    "poll_ms": int(self._get("poll_ms", 700) or 700),
                    "auto_mode": str(self._get("auto_mode", "off") or "off"),
                    "copy_format": str(self._get("copy_format", "") or ""),
                    "autosave_path": str(self._get("autosave_path", "") or ""),
                    "fields": list(self._get("fields") or []),
                    "clipboard": list(self._get("clipboard") or []),
                    "links": list(self._get("links") or []),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "watching": bool(self._get("watch_clipboard", False)),
                "columns": cols,
                "rows": list(self.rows),
                "row_count": len(self.rows),
                "pending_capture": pending,
                "captures_count": len(self.captures),
            }


# =========================================================================== 2. OCR & Match
class OcrMatchController:
    id = "ocr_match"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.docs: dict[str, DocInfo] = {}
        self.hits: list[dict[str, Any]] = []
        self.summary: str = ""

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"ocr_match.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"ocr_match.{key}", value)

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        self.add_paths(paths)

    def add_paths(self, paths: list[str]) -> list[str]:
        supported = set(supported_extensions())
        files: list[str] = []
        for p in map(Path, paths):
            found = (
                [f for f in sorted(p.rglob("*")) if f.is_file() and f.suffix.lower() in supported]
                if p.is_dir()
                else [p]
            )
            files.extend(str(f) for f in found if f.is_file())
        with self._lock:
            files = [f for f in dict.fromkeys(files) if f not in self.docs]
        if not files:
            return []
        cfg = ocr.OcrConfig.from_settings(self.ctx.settings)
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
        added: list[str] = []
        for f in files:
            doc = read_document(f, cfg, opts)
            with self._lock:
                self.docs[f] = doc
            added.append(f)
        self.summary = f"{len(self.docs)} file(s) read."
        return added

    @staticmethod
    def _format_doc_text(d: DocInfo) -> str:
        pages = d.page_texts or [d.text]
        return (
            "\n".join(
                (f"──── page {i} ────\n" if len(pages) > 1 else "") + t.strip() + "\n"
                for i, t in enumerate(pages, 1)
            )
            or "(no text could be read)"
        )

    def state(self) -> dict[str, Any]:
        with self._lock:
            docs_out = [
                {
                    "path": path,
                    "file": Path(path).name,
                    "pages": d.pages,
                    "chars": len(d.text.strip()),
                    "how": "OCR" if d.used_ocr else "text layer",
                    "note": d.error or ("" if d.text.strip() else "no text found"),
                    "error": d.error,
                    "text": d.text,
                    "page_texts": list(d.page_texts),
                    "formatted_text": self._format_doc_text(d),
                }
                for path, d in self.docs.items()
            ]
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "mode": str(self._get("mode", "regex") or "regex"),
                    "threshold": int(self._get("threshold", 80) or 80),
                    "ignore_case": bool(self._get("ignore_case", True)),
                    "patterns": str(self._get("patterns", "") or ""),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "docs": docs_out,
                "hits": list(self.hits),
                "summary": self.summary,
            }

    def stats(self) -> dict[str, Any]:
        return {"Files read": len(self.docs)}

    def badge(self) -> str:
        return ""


# =========================================================================== 3. Passport & MRZ
class PassportController:
    id = "passport"
    HEADERS = [
        "File",
        "Surname",
        "Given names",
        "Passport no",
        "Nationality",
        "Date of birth",
        "Sex",
        "Expiry",
        "Days left",
        "Expiry status",
        "MRZ",
        "Issues",
    ]
    KEYS = [
        "file",
        "surname",
        "given",
        "number",
        "country",
        "dob",
        "sex",
        "expiry",
        "days_left",
        "status",
        "mrz",
        "issues",
    ]

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.rows: dict[str, dict[str, Any]] = {}
        self.texts: dict[str, str] = {}

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"passport.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"passport.{key}", value)

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        self.add_paths(paths)

    @staticmethod
    def _tag(rec: dict[str, Any]) -> str:
        if rec["mrz"] in ("check digits failed", "line 2 unreadable") or rec["status"] == "expired":
            return "expired" if rec["status"] == "expired" else "bad"
        return {"valid": "valid", "expires soon": "soon"}.get(
            rec["status"], "bad" if rec["mrz"] == "not found" else ""
        )

    @staticmethod
    def _describe(text: str) -> str:
        mz = parse_mrz(text)
        if not mz:
            return "No MRZ found in the text.\n\n--- text read ---\n" + text.strip()
        lines = [
            f"Name: {mz['full']}",
            f"Surname: {mz['surname']}   Given: {mz['given']}",
            f"Nationality: {mz['country']}",
            f"Passport no: {mz['number']}",
            f"Born: {mz['dob']}   Sex: {mz['sex'].replace('<', '')}",
            f"Expiry: {mz['expiry']}",
            "",
        ]
        lines += [f"{'✔' if ok else '✘'} check digit of {name}" for name, ok in mz["checks"]] or [
            "(second MRZ line not readable)"
        ]
        return "\n".join(lines)

    def add_paths(self, paths: list[str]) -> list[str]:
        supported = set(supported_extensions())
        files: list[str] = []
        for p in map(Path, paths):
            found = (
                [f for f in sorted(p.rglob("*")) if f.is_file() and f.suffix.lower() in supported]
                if p.is_dir()
                else [p]
            )
            files.extend(str(f) for f in found if f.is_file())
        with self._lock:
            files = [f for f in dict.fromkeys(files) if f not in self.rows]
        if not files:
            return []
        cfg = ocr.OcrConfig.from_settings(self.ctx.settings)
        cfg.mrz = True
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=True, deskew=cfg.deskew)
        months = int(self._get("min_months", 6) or 6)
        added: list[str] = []
        for f in files:
            doc = read_document(f, cfg, opts)
            rec = passport_summary(doc.text, months)
            if doc.error:
                rec["issues"].insert(0, doc.error)
            rec["file"] = Path(f).name
            with self._lock:
                self.rows[f] = rec
                self.texts[f] = doc.text
            added.append(f)
        return added

    def state(self) -> dict[str, Any]:
        with self._lock:
            rows_out = []
            for path, rec in self.rows.items():
                txt = self.texts.get(path, "")
                rows_out.append(
                    {
                        "path": path,
                        **rec,
                        "issues_str": "; ".join(rec.get("issues") or []),
                        "tag": self._tag(rec),
                        "details": self._describe(txt),
                        "text": txt,
                    }
                )
            bad = sum(1 for r in self.rows.values() if r.get("issues"))
            n = len(self.rows)
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "min_months": int(self._get("min_months", 6) or 6),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "rows": rows_out,
                "summary": f"{n} passport(s) • {bad} with issues" if n else "",
            }

    def stats(self) -> dict[str, Any]:
        return {"Passports read": len(self.rows)}

    def badge(self) -> str:
        return ""


# =========================================================================== 4. Similarity Search
class SimilaritySearchController:
    id = "similarity_search"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.store = OcrTextStore()
        self.pasted_docs: dict[str, CachedDoc] = {}
        self.active_docs: dict[str, CachedDoc] = {}
        self._corpus_index: CorpusIndex | None = None
        self.query_files: list[str] = []
        self.last_query_text: str = ""
        self.last_exclude: str = ""
        self.hits: dict[str, SearchHit] = {}
        self.pending_changed: list[ChangedFile] = []
        self._paste_seq = 0
        self.summary_text: str = "Add files/folders to index and search."

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"similarity_search.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"similarity_search.{key}", value)

    def on_close(self) -> None:
        self.store.close()

    def _invalidate_index(self) -> None:
        self._corpus_index = None

    def sources(self) -> list[str]:
        items = [s for s in (self._get("sources") or []) if Path(s).exists()]
        if not items:
            inp = str(self._get("input_folder", "") or "").strip()
            if inp and Path(inp).exists():
                return [inp]
        return items

    def _collect_target_files(self) -> list[Path]:
        srcs = self.sources()
        exts = parse_ext_list(str(self._get("extensions", "") or ""))
        rec = bool(self._get("recursive", True))
        ftype = str(self._get("file_type", "all") or "all")
        return collect_search_files(srcs, recursive=rec, extensions=exts, file_type=ftype)

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        if not paths:
            return
        cur = list(self._get("sources") or [])
        for p in paths:
            if p and p not in cur:
                cur.append(p)
        self._put("sources", cur)
        if bool(self._get("auto_index", True)):
            self.index_sources()

    def _finish_index(self, plan_cached: list[CachedDoc], fresh_docs: list[CachedDoc], reused_count: int) -> None:
        include_cached = bool(self._get("include_all_cached", False))
        merged: dict[str, CachedDoc] = {}
        if include_cached:
            for d in self.store.all_docs(existing_only=True):
                merged[d.norm_path] = d
        for d in plan_cached:
            merged[d.norm_path] = d
        for d in fresh_docs:
            merged[d.norm_path] = d
        for k, d in self.pasted_docs.items():
            merged[k] = d
        with self._lock:
            self.active_docs = merged
            self._invalidate_index()
            err_count = sum(1 for d in fresh_docs if d.error)
            self.summary_text = (
                f"{len(self.active_docs)} doc(s) ready "
                f"({len(plan_cached)} cached{f', {reused_count} reused' if reused_count else ''}, "
                f"{len(fresh_docs)} OCR'd{f', {err_count} error(s)' if err_count else ''})."
            )
        self.ctx.log(self.summary_text, "warn" if err_count else "ok", tool=self.id)

    def index_sources(self, force: bool = False) -> dict[str, Any]:
        files = self._collect_target_files()
        include_cached = bool(self._get("include_all_cached", False))
        if not files and not include_cached and not self.pasted_docs:
            raise ValueError("Add a folder, file, or pasted text first.")

        cfg = ocr.OcrConfig.from_settings(self.ctx.settings)
        ocr_sig = ocr_config_signature(cfg)
        check_sig = bool(self._get("reocr_on_cfg_change", False))

        if force:
            plan_cached: list[CachedDoc] = []
            to_ocr = [str(f) for f in files]
            reused_count = 0
            self.pending_changed = []
        else:
            plan = classify_files(files, self.store, ocr_sig=ocr_sig, check_ocr_sig=check_sig)
            plan_cached = list(plan.cached)
            reused_count = plan.reused_count
            to_ocr = list(plan.new_files)
            if plan.changed:
                policy = str(self._get("on_file_changed", "ask") or "ask")
                if policy == "auto":
                    to_ocr.extend(cf.path for cf in plan.changed)
                elif policy == "keep":
                    for cf in plan.changed:
                        cf.cached_doc.origin = "cached"
                        plan_cached.append(cf.cached_doc)
                else:
                    self.pending_changed = list(plan.changed)
                    # Also index non-changed new files or wait until decision
                    return {
                        "needs_changed_decision": True,
                        "changed": [
                            {
                                "path": cf.path,
                                "norm_path": cf.norm_path,
                                "name": Path(cf.path).name,
                                "reason": cf.reason,
                                "old_size": cf.old_size,
                                "new_size": cf.new_size,
                                "old_mtime": cf.old_mtime,
                                "new_mtime": cf.new_mtime,
                            }
                            for cf in plan.changed
                        ],
                        "state": self.state(),
                    }

        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
        fresh = index_files(to_ocr, self.store, cfg, opts) if to_ocr else []
        self._finish_index(plan_cached, fresh, reused_count)
        return {"needs_changed_decision": False, "state": self.state()}

    def resolve_changed(self, chosen_paths: list[str], always_auto: bool = False) -> dict[str, Any]:
        if always_auto:
            self._put("on_file_changed", "auto")
        files = self._collect_target_files()
        cfg = ocr.OcrConfig.from_settings(self.ctx.settings)
        ocr_sig = ocr_config_signature(cfg)
        check_sig = bool(self._get("reocr_on_cfg_change", False))
        plan = classify_files(files, self.store, ocr_sig=ocr_sig, check_ocr_sig=check_sig)
        plan_cached = list(plan.cached)
        to_ocr = list(plan.new_files)
        chosen_set = {norm_path(p) for p in chosen_paths}
        for cf in plan.changed:
            if cf.norm_path in chosen_set:
                to_ocr.append(cf.path)
            else:
                cf.cached_doc.origin = "cached"
                plan_cached.append(cf.cached_doc)
        self.pending_changed = []
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
        fresh = index_files(to_ocr, self.store, cfg, opts) if to_ocr else []
        self._finish_index(plan_cached, fresh, plan.reused_count)
        return self.state()

    def _search_options(self) -> SearchOptions:
        raw_ex = [t.strip() for t in self.last_exclude.replace(";", ",").split(",") if t.strip()]
        return SearchOptions(
            mode=str(self._get("mode", "smart") or "smart"),
            threshold=max(0.1, min(1.0, int(self._get("threshold", 60) or 60) / 100.0)),
            ocr_tolerant=bool(self._get("ocr_tolerant", True)),
            ignore_case=bool(self._get("ignore_case", True)),
            match_all_lines=bool(self._get("match_all_lines", False)),
            top_k=int(self._get("top_k", 200) or 200),
            file_type=str(self._get("file_type", "all") or "all"),
            exclude_terms=raw_ex,
        )

    def _ensure_corpus_loaded(self) -> bool:
        if self.active_docs:
            return True
        if bool(self._get("include_all_cached", False)):
            self.active_docs = {d.norm_path: d for d in self.store.all_docs(existing_only=True)}
        for k, d in self.pasted_docs.items():
            self.active_docs[k] = d
        if self.active_docs:
            self._invalidate_index()
            return True
        if self.sources():
            res = self.index_sources()
            return not res.get("needs_changed_decision") and bool(self.active_docs)
        return False

    def _remember_query(self, raw: str) -> None:
        q = " ".join(raw.split())[:140]
        if not q:
            return
        cur = [x for x in (self._get("recent_queries") or []) if x != q]
        cur.insert(0, q)
        self._put("recent_queries", cur[:15])

    def run_search(self, query: str | None = None, live: bool = False) -> dict[str, Any]:
        if query is not None:
            self.last_query_text = query
            if query.strip():
                self.query_files.clear()
        if not self._ensure_corpus_loaded():
            raise ValueError("Add files, folders, or pasted text to search first.")
        opts = self._search_options()
        corpus = list(self.active_docs.values())
        if self._corpus_index is None:
            self._corpus_index = CorpusIndex(corpus, opts.ocr_tolerant)
        if not self.query_files:
            raw_q = self.last_query_text
            if not raw_q.strip():
                raise ValueError("Type a query, or pick a file / folder / clipboard image.")
            if not live:
                self._remember_query(raw_q)
            hits = search_documents(corpus, raw_q, opts, index=self._corpus_index)
        else:
            cfg = ocr.OcrConfig.from_settings(self.ctx.settings)
            ocr_sig = ocr_config_signature(cfg)
            qplan = classify_files(
                self.query_files,
                self.store,
                ocr_sig=ocr_sig,
                check_ocr_sig=bool(self._get("reocr_on_cfg_change", False)),
            )
            q_cached = list(qplan.cached)
            q_to_ocr = list(qplan.new_files) + [cf.path for cf in qplan.changed]
            read_opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
            fresh = index_files(q_to_ocr, self.store, cfg, read_opts) if q_to_ocr else []
            hits = search_by_documents(corpus, q_cached + fresh, opts, exclude_self=True)

        with self._lock:
            self.hits = {f"h{i}": h for i, h in enumerate(hits)}
            n_files = len({h.path for h in hits})
            self.summary_text = f"{len(hits)} match(es) across {n_files} file(s) (corpus: {len(self.active_docs)} doc(s))."
        return self.state()

    @staticmethod
    def _serialize_hit(iid: str, h: SearchHit) -> dict[str, Any]:
        return {
            "id": iid,
            "score": round(h.score, 4),
            "score_pct": f"{h.score * 100:.0f}%",
            "band": h.band,
            "file": h.name,
            "path": h.path,
            "norm_path": h.path if h.is_virtual else norm_path(h.path),
            "is_virtual": h.is_virtual,
            "page": h.page,
            "hit_count": h.hit_count,
            "snippet": h.snippet,
            "source_kind": h.source_kind,
            "query": h.query,
            "why": h.why,
            "folder": h.folder,
            "matched_text": h.matched_text,
            "highlight_terms": list(h.highlight_terms or []),
        }

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "sources": list(self._get("sources") or []),
                    "recursive": bool(self._get("recursive", True)),
                    "auto_index": bool(self._get("auto_index", True)),
                    "include_all_cached": bool(self._get("include_all_cached", False)),
                    "extensions": str(self._get("extensions", "") or ""),
                    "file_type": str(self._get("file_type", "all") or "all"),
                    "on_file_changed": str(self._get("on_file_changed", "ask") or "ask"),
                    "reocr_on_cfg_change": bool(self._get("reocr_on_cfg_change", False)),
                    "mode": str(self._get("mode", "smart") or "smart"),
                    "threshold": int(self._get("threshold", 60) or 60),
                    "ocr_tolerant": bool(self._get("ocr_tolerant", True)),
                    "ignore_case": bool(self._get("ignore_case", True)),
                    "match_all_lines": bool(self._get("match_all_lines", False)),
                    "live_search": bool(self._get("live_search", True)),
                    "top_k": int(self._get("top_k", 200) or 200),
                    "preview": bool(self._get("preview", True)),
                    "recent_queries": list(self._get("recent_queries") or []),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "file_type_choices": [list(x) for x in _FILE_TYPE_CHOICES],
                "search_modes": [list(x) for x in SEARCH_MODES],
                "change_policies": [list(x) for x in CHANGE_POLICIES],
                "pasted_docs": [
                    {"norm_path": k, "name": d.name, "char_count": d.char_count}
                    for k, d in self.pasted_docs.items()
                ],
                "query_text": self.last_query_text,
                "query_files": list(self.query_files),
                "exclude": self.last_exclude,
                "active_count": len(self.active_docs),
                "cache_stats": self.store.stats(),
                "hits": [self._serialize_hit(iid, h) for iid, h in self.hits.items()],
                "pending_changed": [
                    {"path": cf.path, "name": Path(cf.path).name, "reason": cf.reason}
                    for cf in self.pending_changed
                ],
                "summary": self.summary_text,
            }

    def stats(self) -> dict[str, Any]:
        return {
            "Sources": len(self.sources()) + len(self.pasted_docs),
            "Cached docs": self.store.stats()["docs"],
        }

    def badge(self) -> str:
        return ""


# =========================================================================== 5. Badge Extractor
@dataclass
class BadgeItem:
    id: str
    path: Path
    status: str = "reading"
    ar_name: str = ""
    en_name: str = ""
    job_title: str = ""
    badge_no: str = ""
    raw_text: str = ""
    ocr_source: str = ""
    warnings: list[str] = field(default_factory=list)
    rotation: int = 0
    matches: list[B.CandidateMatch] = field(default_factory=list)
    selected_match: B.CandidateMatch | None = None
    match_error: str = ""
    saved_path: Path | None = None
    error_msg: str = ""
    en_edited_manually: bool = False


class BadgeExtractorController:
    id = "badge_extractor"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.items: dict[str, BadgeItem] = {}
        self.current_id: str | None = None
        self.watcher: FolderWatcher | None = None
        self._seen_paths: set[str] = set()
        self._saved_badges: dict[str, str] = {}

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"badge_extractor.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"badge_extractor.{key}", value)

    # ------------------------------------------------------------------ automation hooks
    def can_automate(self) -> bool:
        return bool(str(self._get("input_folder") or "").strip())

    def auto_running(self) -> bool:
        return self.watcher is not None and self.watcher.running

    def start_auto(self) -> None:
        self.start_watching()

    def stop_auto(self) -> None:
        self.stop_watching()

    def auto_summary(self) -> str:
        if not self.auto_running():
            return ""
        folder = Path(str(self._get("input_folder") or "")).name or "folder"
        pending = sum(1 for it in self.items.values() if it.status == "pending")
        return f"watching {folder} ({pending} pending)" if pending else f"watching {folder}"

    def on_close(self) -> None:
        self.stop_watching()

    def stats(self) -> dict[str, Any]:
        return {
            "Pending": sum(1 for it in self.items.values() if it.status == "pending"),
            "Saved": sum(1 for it in self.items.values() if it.status == "saved"),
        }

    def badge(self) -> str:
        pending = sum(1 for it in self.items.values() if it.status == "pending")
        return str(pending) if pending else ""

    # ------------------------------------------------------------------ watching & adding
    def start_watching(self) -> bool:
        folder_str = str(self._get("input_folder") or "").strip()
        if not folder_str:
            return False
        folder = Path(folder_str)
        exts = parse_ext_list(str(self._get("watch_extensions") or "jpg, jpeg, png, bmp, tif, tiff, webp"))
        quiet = max(0.0, float(self._get("quiet_seconds") or 1.5))
        proc_existing = bool(self._get("process_existing", False))
        self.stop_watching()

        def on_file(path: Path) -> None:
            self.ctx.bridge.call(lambda p=path: self._on_watched_file(p))

        self.watcher = FolderWatcher(
            folder=folder,
            extensions=exts or B.IMAGE_EXTENSIONS,
            quiet_seconds=quiet,
            on_file=on_file,
            process_existing=proc_existing,
            recursive=False,
        )
        self.watcher.start()
        self.ctx.log(f"Watching badge folder: {folder}", "ok", tool=self.id)
        return True

    def stop_watching(self) -> None:
        if self.watcher is not None:
            self.watcher.stop()
            self.watcher = None

    def _on_watched_file(self, path: Path) -> None:
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in self._seen_paths:
            return
        self.ctx.notify(f"New badge detected: {path.name}", "info")
        self.add_paths([str(path)])
        self.ctx.events.publish("tool_update", {"tool": self.id, "event": "watched_file", "payload": self.state()})
        self.ctx.refresh_badges()

    def _effective_sheets(self) -> list[SheetSource]:
        chain: list[tuple[str, str, str]] = []
        if bool(self._get("use_docpacker_sheet_fallback", True)):
            chain.append(("docpacker", "info_name_column", "DocPacker sheet"))
        chain.append(("candidate_lookup", "info_name_column", "Candidate Lookup sheet"))
        return resolve_tool_sheet_sources(
            self.ctx.settings,
            "badge_extractor",
            col_key="info_search_column",
            own_label="Badge Extractor sheet",
            fallback_chain=chain,
        )

    def _effective_cv_folder(self) -> tuple[str, bool]:
        explicit = str(self._get("cv_folder") or "").strip()
        if explicit:
            return explicit, False
        raw = str(self.ctx.settings.get("cv_sorter.dest_folder", "") or "").strip()
        if raw:
            if "{" in raw:
                fixed = re.split(r"\{", raw, 1)[0]
                fixed = re.sub(r"[^/\\]*$", "", fixed)
                if fixed.strip():
                    return str(Path(fixed)), True
            else:
                return raw, True
        watch = str(self.ctx.settings.get("cv_sorter.watch_folder", "") or "").strip()
        if watch:
            return str(Path(watch) / "Sorted"), True
        return "", False

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        self.add_paths(paths)

    def _extract_item(self, it: BadgeItem) -> None:
        cfg = ocr.OcrConfig.from_settings(self.ctx.settings)
        langs = str(self._get("ocr_languages") or "ara+eng").strip() or "ara+eng"
        crop_mode = str(self._get("crop_mode") or "auto")
        sources = self._effective_sheets()
        search_by = str(self._get("search_by") or "en_name")
        thr = max(0.30, min(1.0, int(self._get("similarity_threshold") or 55) / 100.0))
        max_m = max(1, int(self._get("max_matches") or 10))
        try:
            data = B.extract_badge(it.path, cfg, languages=langs, crop_mode=crop_mode, rotation=it.rotation)
            matches: list[B.CandidateMatch] = []
            m_err = ""
            if sources:
                matches, errs = B.search_badge_candidates_multi(
                    sources,
                    en_name=data.en_name,
                    ar_name=data.ar_name,
                    badge_no=data.badge_no,
                    search_by=search_by,
                    threshold=thr,
                    limit=max_m,
                )
                if errs and not matches:
                    m_err = errs[0]
            it.ar_name = data.ar_name
            it.en_name = data.en_name
            it.job_title = data.job_title
            it.badge_no = data.badge_no
            it.raw_text = data.raw_text
            it.ocr_source = data.ocr_source
            it.warnings = list(data.warnings)
            it.matches = matches
            it.selected_match = matches[0] if matches else None
            it.match_error = m_err
            it.en_edited_manually = False
            it.error_msg = ""
            it.status = "pending"
        except Exception as exc:
            it.status = "error"
            it.error_msg = str(exc)

    def add_paths(self, paths: list[str]) -> list[BadgeItem]:
        exts = parse_ext_list(str(self._get("watch_extensions") or "jpg, jpeg, png, bmp, tif, tiff, webp")) or B.IMAGE_EXTENSIONS
        files: list[Path] = []
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                files.extend(
                    f
                    for f in sorted(p.rglob("*"))
                    if f.is_file() and f.suffix.lower() in exts and not f.name.startswith(("~$", "."))
                )
            elif p.is_file() and p.suffix.lower() in exts:
                files.append(p)
        new_items: list[BadgeItem] = []
        for f in files:
            key = str(f.resolve())
            with self._lock:
                if key in self._seen_paths:
                    continue
                self._seen_paths.add(key)
                it = BadgeItem(id=f"badge-{next(_badge_ids)}", path=f, status="reading")
                self.items[it.id] = it
                new_items.append(it)
        for it in new_items:
            self._extract_item(it)
            if self.current_id is None and it.status == "pending":
                self.current_id = it.id
        self.ctx.refresh_badges()
        return new_items

    def _predicted_filename(self, it: BadgeItem) -> str:
        tpl = str(self._get("filename_template") or B.DEFAULT_FILENAME_TEMPLATE)
        matched_name = it.selected_match.name_value if it.selected_match else ""
        stem = B.render_badge_stem(
            tpl,
            ar_name=it.ar_name,
            en_name=it.en_name,
            job_title=it.job_title,
            badge_no=it.badge_no,
            matched_name=matched_name,
            original=it.path,
        )
        suffix = it.path.suffix.lower() or ".jpg"
        out_str = str(self._get("output_folder") or "").strip()
        out_dir = Path(out_str) if out_str else None
        if out_dir and out_dir.is_dir():
            return predicted_name(out_dir, stem, suffix, str(self._get("duplicate_policy") or "number"))
        return f"{stem}{suffix}"

    @staticmethod
    def _serialize_match(m: B.CandidateMatch, idx: int) -> dict[str, Any]:
        return {
            "index": idx,
            "score": round(m.score, 4),
            "percent": m.percent,
            "name_value": m.name_value,
            "matched_value": m.matched_value,
            "source_path": m.source_path,
            "sheet": m.sheet,
            "row": m.row,
            "matched_by": m.matched_by,
            "matched_column": m.matched_column,
            "summary": m.summary(),
            "fields": [list(pair) for pair in m.fields],
        }

    def _serialize_item(self, it: BadgeItem) -> dict[str, Any]:
        sel_idx = 0
        if it.selected_match is not None and it.selected_match in it.matches:
            sel_idx = it.matches.index(it.selected_match)
        elif not it.matches:
            sel_idx = -1
        dup_warn = ""
        if it.badge_no and it.badge_no in self._saved_badges:
            dup_warn = f"Badge #{it.badge_no} already saved ({self._saved_badges[it.badge_no]})"
        return {
            "id": it.id,
            "path": str(it.path),
            "file": it.path.name,
            "status": it.status,
            "ar_name": it.ar_name,
            "en_name": it.en_name,
            "job_title": it.job_title,
            "badge_no": it.badge_no,
            "raw_text": it.raw_text,
            "ocr_source": it.ocr_source,
            "warnings": list(it.warnings),
            "rotation": it.rotation,
            "ambiguous": B.has_ambiguous_matches(it.matches),
            "matches": [self._serialize_match(m, idx) for idx, m in enumerate(it.matches)],
            "selected_match_index": sel_idx,
            "match_error": it.match_error,
            "saved_path": str(it.saved_path) if it.saved_path else "",
            "error_msg": it.error_msg,
            "en_edited_manually": it.en_edited_manually,
            "predicted_filename": self._predicted_filename(it),
            "duplicate_warning": dup_warn,
        }

    def _select_next_pending(self) -> None:
        nxt = next((it.id for it in self.items.values() if it.status == "pending"), None)
        self.current_id = nxt

    def state(self) -> dict[str, Any]:
        with self._lock:
            items_out = [self._serialize_item(it) for it in self.items.values()]
            sources = self._effective_sheets()
            cv_dir, cv_from_sorter = self._effective_cv_folder()
            pending = sum(1 for it in self.items.values() if it.status == "pending")
            saved = sum(1 for it in self.items.values() if it.status == "saved")
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "cv_folder": str(self._get("cv_folder", "") or ""),
                    "action": str(self._get("action", "move") or "move"),
                    "duplicate_policy": str(self._get("duplicate_policy", "number") or "number"),
                    "watch_extensions": str(self._get("watch_extensions", "jpg, jpeg, png, bmp, tif, tiff, webp") or ""),
                    "quiet_seconds": float(self._get("quiet_seconds", 1.5) or 1.5),
                    "process_existing": bool(self._get("process_existing", False)),
                    "filename_template": str(self._get("filename_template") or B.DEFAULT_FILENAME_TEMPLATE),
                    "ocr_languages": str(self._get("ocr_languages", "ara+eng") or "ara+eng"),
                    "crop_mode": str(self._get("crop_mode", "auto") or "auto"),
                    "search_by": str(self._get("search_by", "en_name") or "en_name"),
                    "similarity_threshold": int(self._get("similarity_threshold", 55) or 55),
                    "max_matches": int(self._get("max_matches", 10) or 10),
                    "use_docpacker_sheet_fallback": bool(self._get("use_docpacker_sheet_fallback", True)),
                    "auto_log_csv": bool(self._get("auto_log_csv", False)),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "choices": {
                    "crop_modes": [list(x) for x in B.CROP_MODE_CHOICES],
                    "search_by": [list(x) for x in B.SEARCH_BY_CHOICES],
                    "filename_presets": [list(x) for x in B.FILENAME_PRESETS],
                },
                "watching": self.auto_running(),
                "items": items_out,
                "current_id": self.current_id,
                "saved_badges": dict(self._saved_badges),
                "effective_sheets": [
                    {"path": s.path, "sheets": list(s.sheets), "columns": list(s.columns), "header_row": s.header_row}
                    for s in sources
                ],
                "cv_folder_info": {"folder": cv_dir, "from_cv_sorter": cv_from_sorter},
                "summary": f"{pending} to review • {saved} saved",
                "can_undo": self.ctx.journal.last_undoable(self.id) is not None,
            }


# =========================================================================== Route Registration
def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    shot_ctl = ScreenshotController(ctx)
    ocr_ctl = OcrMatchController(ctx)
    pass_ctl = PassportController(ctx)
    sim_ctl = SimilaritySearchController(ctx)
    badge_ctl = BadgeExtractorController(ctx)

    for ctl in (shot_ctl, ocr_ctl, pass_ctl, sim_ctl, badge_ctl):
        ctx.register_controller(ctl.id, ctl)

    # ------------------------------------------------------------------ 1. Screenshot Extractor routes
    router.get("/api/tools/screenshot/state", lambda _req: shot_ctl.state())

    def _grab_server_clipboard() -> Image.Image | None:
        try:
            data = ImageGrab.grabclipboard()
        except Exception:
            return None
        if isinstance(data, Image.Image):
            return data
        if isinstance(data, list) and data and str(data[0]).lower().endswith(SHOT_IMAGE_EXTS):
            try:
                return Image.open(data[0])
            except Exception:
                return None
        return None

    def handle_shot_paste_clip(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        img: Image.Image | None = None
        source = "clipboard"
        if "multipart/form-data" in ctype:
            parts = req.multipart_parts()
            for part in parts:
                if part.data and (part.filename or part.content_type.startswith("image/")):
                    img = Image.open(io.BytesIO(part.data))
                    img.load()
                    source = part.filename or "clipboard"
                    break
        else:
            body = req.json_body()
            if body.get("image_base64") or body.get("data"):
                try:
                    img = _decode_b64_image(str(body.get("image_base64") or body.get("data")))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
                source = str(body.get("source") or "clipboard")
            else:
                img = _grab_server_clipboard()
        if img is None:
            raise ApiError(404, "No image on the clipboard.", "no_clipboard_image")
        res = shot_ctl.ingest_image(img, source=source)
        res["state"] = shot_ctl.state()
        return res

    router.post("/api/tools/screenshot/paste-clipboard", handle_shot_paste_clip)

    def handle_shot_upload_image(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        results: list[dict[str, Any]] = []
        if "multipart/form-data" in ctype:
            parts = req.multipart_parts()
            for part in parts:
                if not part.data or not (part.filename or part.content_type.startswith("image/")):
                    continue
                im = Image.open(io.BytesIO(part.data))
                im.load()
                results.append(shot_ctl.ingest_image(im, source=part.filename or "upload.png"))
        else:
            body = req.json_body()
            b64 = body.get("image_base64") or body.get("data")
            if b64:
                try:
                    im = _decode_b64_image(str(b64))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
                results.append(shot_ctl.ingest_image(im, source=str(body.get("filename") or "upload.png")))
        if not results:
            raise ApiError(400, "No image provided.")
        return {"results": results, "capture": results[-1]["capture"], "state": shot_ctl.state()}

    router.post("/api/tools/screenshot/upload-image", handle_shot_upload_image)

    def handle_shot_add_paths(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ApiError(400, "Provide 'paths' list.")
        shot_ctl.accept_files(paths)
        return shot_ctl.state()

    router.post("/api/tools/screenshot/add-paths", handle_shot_add_paths)

    def handle_shot_watch_toggle(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if "enabled" in body:
            enabled = bool(body["enabled"])
        else:
            enabled = not bool(shot_ctl._get("watch_clipboard", False))
        if enabled:
            shot_ctl.start_auto()
        else:
            shot_ctl.stop_auto()
        return {"watching": enabled, "state": shot_ctl.state()}

    router.post("/api/tools/screenshot/watch/toggle", handle_shot_watch_toggle)

    def _get_capture(cid: str | None) -> CaptureItem:
        target = cid or shot_ctl.latest_capture_id
        if not target or target not in shot_ctl.captures:
            raise ApiError(404, "No pending capture found.")
        return shot_ctl.captures[target]

    def handle_shot_cap_rotate(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        cap = _get_capture(body.get("capture_id"))
        if cap.image is None:
            raise ApiError(400, "Capture has no image.")
        deg = int(body.get("deg", 90) or 90)
        cap.image = cap.image.rotate(-deg, expand=True)
        shot_ctl._ocr_and_extract(cap)
        return {"capture": shot_ctl._serialize_capture(cap), "state": shot_ctl.state()}

    router.post("/api/tools/screenshot/capture/rotate", handle_shot_cap_rotate)

    def handle_shot_cap_rerun(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        cap = _get_capture(body.get("capture_id"))
        if "text" in body and body["text"] is not None:
            cap.text = str(body["text"]).strip()
        shot_ctl.extract_into(cap)
        return {"capture": shot_ctl._serialize_capture(cap), "state": shot_ctl.state()}

    router.post("/api/tools/screenshot/capture/rerun", handle_shot_cap_rerun)

    def handle_shot_cap_render_copy(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        raw_fields = body.get("fields")
        source = str(body.get("source") or "")
        if raw_fields is None and body.get("capture_id"):
            cap = _get_capture(body.get("capture_id"))
            fields = {k: list(v) for k, v in cap.values.items()}
            source = source or cap.source
        elif isinstance(raw_fields, dict):
            fields = {
                str(k): (list(v) if isinstance(v, list) else [str(v)] if str(v) else [])
                for k, v in raw_fields.items()
            }
        else:
            fields = {}

        clip_recs = list(shot_ctl._get("clipboard") or [])
        link_recs = list(shot_ctl._get("links") or [])
        rendered_clip = [
            {"name": r.get("name", ""), "text": render_clipboard(r.get("template", ""), fields, source)}
            for r in clip_recs
        ]
        rendered_links = [
            {"name": r.get("name", ""), "url": render_clipboard(r.get("template", ""), fields, source)}
            for r in link_recs
        ]
        selected_text = ""
        if body.get("template"):
            selected_text = render_clipboard(str(body["template"]), fields, source)
        elif body.get("format_name"):
            hit = next((c for c in rendered_clip if c["name"] == body["format_name"]), None)
            selected_text = hit["text"] if hit else ""
        elif rendered_clip:
            selected_text = rendered_clip[0]["text"]
        return {"text": selected_text, "clipboard": rendered_clip, "links": rendered_links}

    router.post("/api/tools/screenshot/capture/render-copy", handle_shot_cap_render_copy)

    def handle_shot_cap_accept(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        cid = body.get("capture_id") or shot_ctl.latest_capture_id
        cap = shot_ctl.captures.pop(cid, None) if cid else None
        if shot_ctl.latest_capture_id == cid:
            shot_ctl.latest_capture_id = next(reversed(shot_ctl.captures), None)
        raw_vals = body.get("values") or body.get("fields")
        if isinstance(raw_vals, dict):
            vals = {
                str(k): (", ".join(str(x) for x in v) if isinstance(v, list) else str(v))
                for k, v in raw_vals.items()
            }
        elif cap is not None:
            vals = {s.key: join_values(cap.values.get(s.key, []), s) for s in shot_ctl.specs()}
        else:
            raise ApiError(404, "No capture or values provided.")
        source = str(body.get("source") or (cap.source if cap else "manual"))
        row, clip_txt = shot_ctl.add_row(source, vals, cap.when if cap else None)
        return {"row": row, "clipboard_text": clip_txt, "state": shot_ctl.state()}

    router.post("/api/tools/screenshot/capture/accept", handle_shot_cap_accept)

    def handle_shot_update_row(req: RequestContext) -> dict[str, Any]:
        rid = req.params["row_id"]
        body = req.json_body()
        vals = body.get("values") or body.get("fields") or body
        with shot_ctl._lock:
            row = next((r for r in shot_ctl.rows if r.get("_id") == rid), None)
            if row is None:
                raise ApiError(404, f"Row not found: {rid}")
            for k, v in vals.items():
                if not str(k).startswith("_"):
                    row[str(k)] = ", ".join(str(x) for x in v) if isinstance(v, list) else str(v)
        shot_ctl._autosave()
        return {"row": row, "state": shot_ctl.state()}

    router.put("/api/tools/screenshot/row/{row_id}", handle_shot_update_row)

    def handle_shot_delete_rows(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = {str(i) for i in (body.get("ids") or [])}
        with shot_ctl._lock:
            shot_ctl.rows = [r for r in shot_ctl.rows if r.get("_id") not in ids]
        shot_ctl._autosave()
        return shot_ctl.state()

    router.post("/api/tools/screenshot/delete-rows", handle_shot_delete_rows)

    def handle_shot_clear(_req: RequestContext) -> dict[str, Any]:
        with shot_ctl._lock:
            shot_ctl.rows.clear()
        shot_ctl._autosave()
        return shot_ctl.state()

    router.post("/api/tools/screenshot/clear", handle_shot_clear)

    def handle_shot_export(req: RequestContext) -> dict[str, Any]:
        if not shot_ctl.rows:
            raise ApiError(400, "The table is empty.")
        body = req.json_body()
        fmt = str(body.get("format") or "xlsx").strip().lower()
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        if dest_raw:
            dest = validate_safe_path(dest_raw)
        else:
            ext = ".csv" if fmt == "csv" else ".xlsx"
            dest = ctx.staged_export_path(f"screenshots-{datetime.now():%Y%m%d-%H%M}{ext}")
        mat = shot_ctl._matrix()
        if dest.suffix.lower() == ".csv":
            write_csv(dest, mat)
        else:
            write_xlsx(dest, {"Session": mat})
        return {"path": str(dest), "download_url": req.download_url(dest), "rows": len(shot_ctl.rows)}

    router.post("/api/tools/screenshot/export", handle_shot_export)

    def handle_shot_copy_matrix(_req: RequestContext) -> dict[str, Any]:
        mat = shot_ctl._matrix()
        txt = "\n".join("\t".join(formula_safe(c) for c in r) for r in mat)
        return {"text": txt, "matrix": mat}

    router.post("/api/tools/screenshot/copy-matrix", handle_shot_copy_matrix)

    # ------------------------------------------------------------------ 2. OCR & Match routes
    router.get("/api/tools/ocr_match/state", lambda _req: ocr_ctl.state())

    def handle_ocr_add_paths(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ApiError(400, "Provide 'paths' list.")
        added = ocr_ctl.add_paths(paths)
        st = ocr_ctl.state()
        st["added_count"] = len(added)
        return st

    router.post("/api/tools/ocr_match/add-paths", handle_ocr_add_paths)

    def handle_ocr_clear(_req: RequestContext) -> dict[str, Any]:
        with ocr_ctl._lock:
            ocr_ctl.docs.clear()
            ocr_ctl.hits.clear()
            ocr_ctl.summary = ""
        return ocr_ctl.state()

    router.post("/api/tools/ocr_match/clear", handle_ocr_clear)

    def handle_ocr_find(req: RequestContext) -> dict[str, Any]:
        if not ocr_ctl.docs:
            raise ApiError(400, "Add some files first.")
        body = req.json_body()
        raw_pats = str(body.get("patterns") if body.get("patterns") is not None else ocr_ctl._get("patterns", ""))
        pats = split_patterns(raw_pats)
        if not pats:
            raise ApiError(400, "Type what to look for (one pattern per line).")
        ocr_ctl._put("patterns", raw_pats)
        if "mode" in body:
            ocr_ctl._put("mode", str(body["mode"]))
        if "threshold" in body:
            ocr_ctl._put("threshold", int(body["threshold"]))
        if "ignore_case" in body:
            ocr_ctl._put("ignore_case", bool(body["ignore_case"]))

        mode = str(ocr_ctl._get("mode", "regex") or "regex")
        thr = float(ocr_ctl._get("threshold", 80) or 80) / 100.0
        icase = bool(ocr_ctl._get("ignore_case", True))
        all_files = bool(body.get("all_files", True))
        sel_paths = set(map(str, body.get("selected_paths") or []))
        with ocr_ctl._lock:
            docs = (
                list(ocr_ctl.docs.values())
                if (all_files or not sel_paths)
                else [d for p, d in ocr_ctl.docs.items() if p in sel_paths]
            )
        hits_out: list[dict[str, Any]] = []
        for d in docs:
            for h in find_text(d.page_texts or [d.text], pats, mode, thr, icase):
                hits_out.append(
                    {
                        "path": d.path,
                        "file": Path(d.path).name,
                        "pattern": h.pattern,
                        "found": h.text,
                        "score": round(h.score, 4),
                        "score_pct": f"{h.score * 100:.0f}%" if mode == "similar" else "",
                        "page": h.page,
                        "line": h.line,
                        "context": h.context.strip(),
                    }
                )
        with ocr_ctl._lock:
            ocr_ctl.hits = hits_out
            ocr_ctl.summary = f"{len(hits_out)} match(es) in {len(docs)} file(s)"
        return {"hits": hits_out, "summary": ocr_ctl.summary, "state": ocr_ctl.state()}

    router.post("/api/tools/ocr_match/find", handle_ocr_find)

    def handle_ocr_save_text(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        text = body.get("text")
        if text is None:
            path_key = str(body.get("path") or "").strip()
            with ocr_ctl._lock:
                if path_key and path_key in ocr_ctl.docs:
                    text = ocr_ctl._format_doc_text(ocr_ctl.docs[path_key])
                elif ocr_ctl.docs:
                    first = next(iter(ocr_ctl.docs.values()))
                    text = ocr_ctl._format_doc_text(first)
                else:
                    raise ApiError(400, "No document text available.")
        dest_raw = str(body.get("dest_path") or "").strip()
        dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path("extracted-text.txt")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(str(text), encoding="utf-8")
        return {"path": str(dest), "download_url": req.download_url(dest)}

    router.post("/api/tools/ocr_match/save-text", handle_ocr_save_text)

    def handle_ocr_add_to_file(req: RequestContext) -> dict[str, Any]:
        if not ocr_ctl.hits:
            raise ApiError(400, "Find something first.")
        recs = [
            {
                "File": h["file"],
                "Looked for": h["pattern"],
                "Found": h["found"],
                "Score": h["score_pct"],
                "Page": h["page"],
                "Line": h["line"],
                "Line text": h["context"],
            }
            for h in ocr_ctl.hits
        ]
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or ocr_ctl._get("append_file", "") or "").strip()
        dest = validate_safe_path(raw_path) if raw_path else ctx.staged_export_path("ocr-matches.csv")
        if raw_path and body.get("save_setting"):
            ocr_ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/ocr_match/add-to-file", handle_ocr_add_to_file)

    # ------------------------------------------------------------------ 3. Passport & MRZ routes
    router.get("/api/tools/passport/state", lambda _req: pass_ctl.state())

    def handle_pass_add_paths(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ApiError(400, "Provide 'paths' list.")
        added = pass_ctl.add_paths(paths)
        st = pass_ctl.state()
        st["added_count"] = len(added)
        return st

    router.post("/api/tools/passport/add-paths", handle_pass_add_paths)

    def handle_pass_check_mrz(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        text = str(body.get("text") or "")
        if not text.strip():
            raise ApiError(400, "Paste the MRZ lines first.")
        months = int(body.get("min_months") or pass_ctl._get("min_months", 6) or 6)
        rec = passport_summary(text, months)
        mz = parse_mrz(text)
        mz_out = None
        if mz is not None:
            mz_out = {
                **mz,
                "dob": mz["dob"].isoformat() if mz.get("dob") else None,
                "expiry": mz["expiry"].isoformat() if mz.get("expiry") else None,
                "checks": [[name, bool(ok)] for name, ok in (mz.get("checks") or [])],
            }
        desc = pass_ctl._describe(text)
        issues_line = ("Issues: " + "; ".join(rec["issues"])) if rec["issues"] else "No issues."
        return {
            "summary": rec,
            "parsed": mz_out,
            "details": desc + "\n\n" + issues_line,
            "tag": pass_ctl._tag(rec),
        }

    router.post("/api/tools/passport/check-mrz", handle_pass_check_mrz)

    def handle_pass_clear(_req: RequestContext) -> dict[str, Any]:
        with pass_ctl._lock:
            pass_ctl.rows.clear()
            pass_ctl.texts.clear()
        return pass_ctl.state()

    router.post("/api/tools/passport/clear", handle_pass_clear)

    def handle_pass_add_to_file(req: RequestContext) -> dict[str, Any]:
        if not pass_ctl.rows:
            raise ApiError(400, "Add some passports first.")
        recs = [
            {h: ("; ".join(r[k]) if k == "issues" else r.get(k, "")) for h, k in zip(pass_ctl.HEADERS, pass_ctl.KEYS)}
            for r in pass_ctl.rows.values()
        ]
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or pass_ctl._get("append_file", "") or "").strip()
        dest = validate_safe_path(raw_path) if raw_path else ctx.staged_export_path("passports.csv")
        if raw_path and body.get("save_setting"):
            pass_ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/passport/add-to-file", handle_pass_add_to_file)

    # ------------------------------------------------------------------ 4. Similarity Search routes
    router.get("/api/tools/similarity_search/state", lambda _req: sim_ctl.state())

    def handle_sim_sources(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        action = str(body.get("action") or "add").lower()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        pasted_keys = [str(k) for k in (body.get("pasted_keys") or [])]
        cur = list(sim_ctl._get("sources") or [])
        if action == "clear":
            sim_ctl._put("sources", [])
            with sim_ctl._lock:
                sim_ctl.pasted_docs.clear()
                sim_ctl.active_docs.clear()
                sim_ctl.hits.clear()
                sim_ctl._invalidate_index()
                sim_ctl.summary_text = "Cleared sources (cached OCR text remains stored)."
            return sim_ctl.state()
        if action == "replace":
            cur = list(dict.fromkeys(paths))
        elif action == "remove":
            rm = set(paths)
            cur = [p for p in cur if p not in rm]
            for pk in pasted_keys:
                sim_ctl.pasted_docs.pop(pk, None)
                sim_ctl.active_docs.pop(pk, None)
            if not sim_ctl._get("include_all_cached", False):
                sim_ctl._put("sources", cur)
                keep_real = {norm_path(p) for p in sim_ctl._collect_target_files()} if sim_ctl.sources() else set()
                sim_ctl.active_docs = {
                    k: d for k, d in sim_ctl.active_docs.items() if d.is_virtual or k in keep_real
                }
                sim_ctl._invalidate_index()
                return sim_ctl.state()
        else:
            for p in paths:
                if p not in cur:
                    cur.append(p)
        sim_ctl._put("sources", cur)
        if action == "add" and bool(sim_ctl._get("auto_index", True)) and not body.get("skip_auto_index"):
            try:
                return sim_ctl.index_sources()
            except ValueError:
                pass
        return sim_ctl.state()

    router.post("/api/tools/similarity_search/sources", handle_sim_sources)

    def handle_sim_add_pasted(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        text = str(body.get("text") or "")
        if not text.strip():
            raise ApiError(400, "Pasted text cannot be empty.")
        sim_ctl._paste_seq += 1
        title = str(body.get("title") or f"Pasted text {sim_ctl._paste_seq}")
        doc = make_pasted_doc(title, text, key=f"pasted://{sim_ctl._paste_seq}")
        with sim_ctl._lock:
            sim_ctl.pasted_docs[doc.norm_path] = doc
            sim_ctl.active_docs[doc.norm_path] = doc
            sim_ctl._invalidate_index()
        return {
            "doc": {"norm_path": doc.norm_path, "name": doc.name, "char_count": doc.char_count},
            "state": sim_ctl.state(),
        }

    router.post("/api/tools/similarity_search/add-pasted", handle_sim_add_pasted)

    def handle_sim_index(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        force = bool(body.get("force", False))
        try:
            res = sim_ctl.index_sources(force=force)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        if body.get("then_search") and not res.get("needs_changed_decision") and (
            sim_ctl.query_files or sim_ctl.last_query_text.strip()
        ):
            try:
                sim_ctl.run_search()
                res["state"] = sim_ctl.state()
            except ValueError:
                pass
        return res

    router.post("/api/tools/similarity_search/index", handle_sim_index)

    def handle_sim_resolve_changed(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        chosen = [str(p) for p in (body.get("chosen_paths") or [])]
        always_auto = bool(body.get("always_auto", False))
        st = sim_ctl.resolve_changed(chosen, always_auto=always_auto)
        if body.get("then_search") and (sim_ctl.query_files or sim_ctl.last_query_text.strip()):
            try:
                st = sim_ctl.run_search()
            except ValueError:
                pass
        return st

    router.post("/api/tools/similarity_search/resolve-changed", handle_sim_resolve_changed)

    router.post("/api/tools/similarity_search/force-reocr-all", lambda _r: sim_ctl.index_sources(force=True))

    def handle_sim_reocr_one(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        p = validate_safe_path(body.get("path", ""), must_be_file=True)
        cfg = ocr.OcrConfig.from_settings(ctx.settings)
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
        docs = index_files([str(p)], sim_ctl.store, cfg, opts)
        with sim_ctl._lock:
            for d in docs:
                sim_ctl.active_docs[d.norm_path] = d
            sim_ctl._invalidate_index()
        return sim_ctl.state()

    router.post("/api/tools/similarity_search/force-reocr-one", handle_sim_reocr_one)

    def handle_sim_search(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        for k in ("mode", "threshold", "ocr_tolerant", "ignore_case", "match_all_lines", "top_k", "file_type"):
            if k in body and body[k] is not None:
                sim_ctl._put(k, body[k])
        if "exclude" in body:
            sim_ctl.last_exclude = str(body.get("exclude") or "")
        q = body.get("query")
        live = bool(body.get("live", False))
        try:
            return sim_ctl.run_search(query=None if q is None else str(q), live=live)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/similarity_search/search", handle_sim_search)

    def handle_sim_search_by_paths(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ApiError(400, "Provide 'paths' list.")
        files = collect_search_files(paths, recursive=True)
        if not files:
            raise ApiError(400, "No supported files found in selection.")
        sim_ctl.query_files = [str(f) for f in files]
        try:
            return sim_ctl.run_search()
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/similarity_search/search-by-paths", handle_sim_search_by_paths)

    def handle_sim_paste_query_image(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        img: Image.Image | None = None
        if "multipart/form-data" in ctype:
            for part in req.multipart_parts():
                if part.data and (part.filename or part.content_type.startswith("image/")):
                    img = Image.open(io.BytesIO(part.data))
                    img.load()
                    break
        else:
            body = req.json_body()
            if body.get("image_base64") or body.get("data"):
                try:
                    img = _decode_b64_image(str(body.get("image_base64") or body.get("data")))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
            else:
                img = _grab_server_clipboard()
        if img is None:
            raise ApiError(404, "No image found on clipboard.", "no_clipboard_image")
        cfg = ocr.OcrConfig.from_settings(ctx.settings)
        text = (ocr.ocr_image(img, cfg) or "").strip()
        sim_ctl.query_files.clear()
        sim_ctl.last_query_text = text
        st = sim_ctl.state()
        if text:
            try:
                st = sim_ctl.run_search(query=text)
            except ValueError:
                pass
        return {"ocr_text": text, "state": st}

    router.post("/api/tools/similarity_search/paste-query-image", handle_sim_paste_query_image)

    def handle_sim_get_doc(req: RequestContext) -> dict[str, Any]:
        np_raw = req.params["norm_path"]
        hit_id = req.q("hit_id", "")
        doc = sim_ctl.active_docs.get(np_raw) or sim_ctl.active_docs.get(norm_path(np_raw))
        if doc is None:
            doc = sim_ctl.store.get_by_path(np_raw)
        if doc is None:
            raise ApiError(404, f"Document not found: {np_raw}")
        display_txt, page_starts = format_doc_pages(doc)
        terms: list[str] = []
        if hit_id and hit_id in sim_ctl.hits:
            h = sim_ctl.hits[hit_id]
            terms = list(h.highlight_terms or ([h.matched_text] if h.matched_text else []))
        elif req.q("terms", ""):
            terms = [t for t in req.q("terms", "").split(",") if t.strip()]
        spans = find_highlight_spans(display_txt, terms, ignore_case=bool(sim_ctl._get("ignore_case", True)))
        return {
            "norm_path": doc.norm_path,
            "path": doc.path,
            "name": doc.name,
            "is_virtual": doc.is_virtual,
            "pages": doc.pages,
            "used_ocr": doc.used_ocr,
            "display_text": display_txt,
            "page_starts": [list(ps) for ps in page_starts],
            "highlight_terms": terms,
            "spans": [list(sp) for sp in spans],
        }

    router.get("/api/tools/similarity_search/doc/{norm_path}", handle_sim_get_doc)

    def _sim_resolve_paths(body: dict[str, Any]) -> list[str]:
        if isinstance(body.get("paths"), list) and body["paths"]:
            return list(
                dict.fromkeys(
                    str(p) for p in body["paths"] if str(p).strip() and Path(str(p)).is_file()
                )
            )
        ids = body.get("ids") or list(sim_ctl.hits.keys())
        return list(
            dict.fromkeys(
                sim_ctl.hits[i].path
                for i in ids
                if i in sim_ctl.hits and not sim_ctl.hits[i].is_virtual and Path(sim_ctl.hits[i].path).is_file()
            )
        )

    def handle_sim_copy_files(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = _sim_resolve_paths(body)
        if not paths:
            raise ApiError(400, "No matching files on disk to copy.")
        dest_raw = str(body.get("dest_dir") or body.get("dest_path") or "").strip()
        if not dest_raw:
            raise ApiError(400, "Provide 'dest_dir'.")
        dest_dir = validate_safe_path(dest_raw)
        dest_dir.mkdir(parents=True, exist_ok=True)
        batch = new_batch()
        copied, failed = [], []
        for p in paths:
            try:
                t = transfer(
                    Path(p),
                    dest_dir,
                    None,
                    "copy",
                    "number",
                    ctx.journal,
                    sim_ctl.id,
                    note=batch_note(batch, "similarity search match"),
                )
                if t is not None:
                    copied.append(str(t))
            except OSError as exc:
                failed.append({"path": p, "error": str(exc)})
        return {"copied": copied, "failed": failed, "dest_dir": str(dest_dir)}

    router.post("/api/tools/similarity_search/copy-files", handle_sim_copy_files)

    def handle_sim_undo_copy(_req: RequestContext) -> dict[str, Any]:
        j = ctx.journal
        batch = j.last_batch(sim_ctl.id)
        if batch:
            n, problems = j.undo_batch(batch, sim_ctl.id)
            return {"removed": n, "problems": problems, "message": f"Removed {n} copied file(s)"}
        e = j.last_undoable(sim_ctl.id)
        if not e:
            raise ApiError(404, "Nothing to undo.")
        msg = j.undo(e)
        return {"removed": 1, "problems": [], "message": msg}

    router.post("/api/tools/similarity_search/undo-copy", handle_sim_undo_copy)

    def _sim_records() -> list[dict[str, Any]]:
        return [
            {
                "Score %": f"{h.score * 100:.0f}",
                "Match": h.band,
                "File": h.name,
                "Page": h.page,
                "Hits": h.hit_count,
                "Snippet": h.snippet,
                "Source": h.source_kind,
                "Query": h.query,
                "Why": h.why,
                "Path": h.path,
            }
            for h in sim_ctl.hits.values()
        ]

    def handle_sim_export_excel(req: RequestContext) -> dict[str, Any]:
        recs = _sim_records()
        if not recs:
            raise ApiError(400, "Search first.")
        body = req.json_body()
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path("similarity-results.xlsx")
        heads = list(recs[0])
        write_xlsx(dest, {"Results": [heads] + [[r[h] for h in heads] for r in recs]})
        return {"path": str(dest), "download_url": req.download_url(dest), "rows": len(recs)}

    router.post("/api/tools/similarity_search/export-excel", handle_sim_export_excel)

    def handle_sim_add_to_file(req: RequestContext) -> dict[str, Any]:
        recs = _sim_records()
        if not recs:
            raise ApiError(400, "Search first.")
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or sim_ctl._get("append_file", "") or "").strip()
        dest = validate_safe_path(raw_path) if raw_path else ctx.staged_export_path("similarity-results.csv")
        if raw_path and body.get("save_setting"):
            sim_ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/similarity_search/add-to-file", handle_sim_add_to_file)

    def handle_sim_save_doc_text(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        np_key = str(body.get("norm_path") or body.get("path") or "").strip()
        doc = sim_ctl.active_docs.get(np_key) or sim_ctl.active_docs.get(norm_path(np_key)) or sim_ctl.store.get_by_path(np_key)
        if doc is None and body.get("text") is None:
            raise ApiError(404, "Document not found.")
        txt = str(body.get("text")) if body.get("text") is not None else format_doc_pages(doc)[0]
        init_name = f"{Path(doc.name).stem}_ocr.txt" if doc else "ocr-text.txt"
        dest_raw = str(body.get("dest_path") or "").strip()
        dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path(init_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(txt, encoding="utf-8")
        return {"path": str(dest), "download_url": req.download_url(dest)}

    router.post("/api/tools/similarity_search/save-doc-text", handle_sim_save_doc_text)

    def handle_sim_send_to(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        target_id = str(body.get("target_id") or "").strip()
        if not target_id:
            raise ApiError(400, "Missing 'target_id'.")
        paths = _sim_resolve_paths(body)
        nav = ctx.send_to(target_id, paths)
        return {"navigate": nav}

    router.post("/api/tools/similarity_search/send-to", handle_sim_send_to)

    # Cache Manager
    router.get(
        "/api/tools/similarity_search/cache/list",
        lambda _req: {"stats": sim_ctl.store.stats(), "docs": sim_ctl.store.list_summaries()},
    )

    def handle_sim_cache_delete(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        nps = [str(x) for x in (body.get("norm_paths") or []) if str(x).strip()]
        if nps:
            sim_ctl.store.delete(nps)
            for np in nps:
                sim_ctl.active_docs.pop(np, None)
            sim_ctl._invalidate_index()
        return {"stats": sim_ctl.store.stats(), "docs": sim_ctl.store.list_summaries()}

    router.post("/api/tools/similarity_search/cache/delete", handle_sim_cache_delete)

    def handle_sim_cache_prune(_req: RequestContext) -> dict[str, Any]:
        pruned = sim_ctl.store.prune_missing()
        for np in list(sim_ctl.active_docs):
            d = sim_ctl.active_docs[np]
            if not d.is_virtual and not Path(d.path).is_file():
                del sim_ctl.active_docs[np]
        sim_ctl._invalidate_index()
        return {"pruned": pruned, "stats": sim_ctl.store.stats(), "docs": sim_ctl.store.list_summaries()}

    router.post("/api/tools/similarity_search/cache/prune", handle_sim_cache_prune)

    def handle_sim_cache_export(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        fmt = str(body.get("format") or "json").strip().lower()
        dest_raw = str(body.get("dest_path") or "").strip()
        if fmt == "txt":
            dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path("ocr-cache.txt")
            n = sim_ctl.store.export_to_txt(dest)
        else:
            dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path("ocr-cache.json")
            n = sim_ctl.store.export_to_json(dest)
        return {"count": n, "path": str(dest), "download_url": req.download_url(dest)}

    router.post("/api/tools/similarity_search/cache/export", handle_sim_cache_export)

    def handle_sim_cache_clear(_req: RequestContext) -> dict[str, Any]:
        sim_ctl.store.clear()
        sim_ctl.active_docs.clear()
        sim_ctl._invalidate_index()
        return {"stats": sim_ctl.store.stats(), "docs": []}

    router.post("/api/tools/similarity_search/cache/clear", handle_sim_cache_clear)

    # ------------------------------------------------------------------ 5. Badge Extractor routes
    router.get("/api/tools/badge_extractor/state", lambda _req: badge_ctl.state())

    def handle_badge_watch_toggle(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        want = bool(body["enabled"]) if "enabled" in body else (not badge_ctl.auto_running())
        if want:
            folder_str = str(badge_ctl._get("input_folder") or "").strip()
            if not folder_str:
                raise ApiError(400, "Choose a Watch / Input folder first.")
            badge_ctl.start_watching()
        else:
            badge_ctl.stop_watching()
        return {"watching": badge_ctl.auto_running(), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/watch/toggle", handle_badge_watch_toggle)

    def handle_badge_scan(_req: RequestContext) -> dict[str, Any]:
        folder_str = str(badge_ctl._get("input_folder") or "").strip()
        if not folder_str or not Path(folder_str).is_dir():
            raise ApiError(400, "Choose an existing Input / Watch folder first.")
        exts = parse_ext_list(str(badge_ctl._get("watch_extensions") or "jpg, jpeg, png, bmp, tif, tiff, webp")) or B.IMAGE_EXTENSIONS
        files = [
            str(p)
            for p in sorted(Path(folder_str).iterdir())
            if p.is_file() and p.suffix.lower() in exts and not p.name.startswith(("~$", "."))
        ]
        added = badge_ctl.add_paths(files) if files else []
        st = badge_ctl.state()
        st["added_count"] = len(added)
        return st

    router.post("/api/tools/badge_extractor/scan", handle_badge_scan)

    def handle_badge_add_paths(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ApiError(400, "Provide 'paths' list.")
        added = badge_ctl.add_paths(paths)
        st = badge_ctl.state()
        st["added_count"] = len(added)
        return st

    router.post("/api/tools/badge_extractor/add-paths", handle_badge_add_paths)

    def _get_badge(bid: str) -> BadgeItem:
        it = badge_ctl.items.get(bid)
        if it is None:
            raise ApiError(404, f"Badge item not found: {bid}")
        return it

    def handle_badge_select(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        badge_ctl.current_id = it.id
        return badge_ctl.state()

    router.post("/api/tools/badge_extractor/select/{id}", handle_badge_select)

    def handle_badge_reocr(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        body = req.json_body()
        if body.get("crop_mode"):
            badge_ctl._put("crop_mode", str(body["crop_mode"]))
        badge_ctl._extract_item(it)
        ctx.refresh_badges()
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/reocr/{id}", handle_badge_reocr)

    def handle_badge_rotate(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        body = req.json_body()
        deg = int(body.get("deg", 90) or 90)
        it.rotation = (it.rotation + deg) % 360
        badge_ctl._extract_item(it)
        ctx.refresh_badges()
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/rotate/{id}", handle_badge_rotate)

    def handle_badge_update(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        body = req.json_body()
        if "filename_template" in body and body["filename_template"] is not None:
            badge_ctl._put("filename_template", str(body["filename_template"]))
        if "ar_name" in body and body["ar_name"] is not None:
            it.ar_name = str(body["ar_name"]).strip()
            if "en_name" not in body and not it.en_edited_manually:
                it.en_name = B.transliterate_arabic(it.ar_name)
        if "en_name" in body and body["en_name"] is not None:
            it.en_name = str(body["en_name"]).strip()
            it.en_edited_manually = True
        if "job_title" in body and body["job_title"] is not None:
            it.job_title = str(body["job_title"]).strip()
        if "badge_no" in body and body["badge_no"] is not None:
            it.badge_no = str(body["badge_no"]).strip()
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/update/{id}", handle_badge_update)

    def handle_badge_swap(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        it.ar_name, it.job_title = it.job_title, it.ar_name
        it.en_edited_manually = False
        if it.ar_name:
            it.en_name = B.transliterate_arabic(it.ar_name)
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/swap/{id}", handle_badge_swap)

    def handle_badge_retrans(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        if it.ar_name.strip():
            it.en_name = B.transliterate_arabic(it.ar_name.strip())
            it.en_edited_manually = False
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/retransliterate/{id}", handle_badge_retrans)

    def handle_badge_ai_trans(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        if not it.ar_name.strip():
            raise ApiError(400, "Arabic name is empty.")
        cfg = llm.LlmConfig.from_settings(ctx.settings)
        if not cfg.enabled:
            raise ApiError(400, "AI is disabled. Enable it in Settings > AI.")
        en = B.ai_transliterate(it.ar_name.strip(), cfg)
        if en:
            it.en_name = en
            it.en_edited_manually = True
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/ai-transliterate/{id}", handle_badge_ai_trans)

    def handle_badge_check_matches(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        body = req.json_body()
        if "search_by" in body and body["search_by"] is not None:
            badge_ctl._put("search_by", str(body["search_by"]))
        sources = badge_ctl._effective_sheets()
        if not sources:
            raise ApiError(400, "No Excel candidate sheet configured.")
        search_by = str(badge_ctl._get("search_by") or "en_name")
        thr = max(0.30, min(1.0, int(badge_ctl._get("similarity_threshold") or 55) / 100.0))
        max_m = max(1, int(badge_ctl._get("max_matches") or 10))
        matches, errs = B.search_badge_candidates_multi(
            sources,
            en_name=it.en_name,
            ar_name=it.ar_name,
            badge_no=it.badge_no,
            search_by=search_by,
            threshold=thr,
            limit=max_m,
        )
        it.matches = matches
        it.selected_match = matches[0] if matches else None
        it.match_error = errs[0] if (errs and not matches) else ""
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/check-matches/{id}", handle_badge_check_matches)

    def handle_badge_apply_match(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        body = req.json_body()
        idx = int(body.get("match_index", 0) or 0)
        if not (0 <= idx < len(it.matches)):
            raise ApiError(404, "Match index out of range.")
        m = it.matches[idx]
        it.selected_match = m
        chosen = (m.name_value or m.matched_value).strip()
        if chosen:
            if B.has_arabic(chosen):
                it.ar_name = chosen
            else:
                it.en_name = chosen
                it.en_edited_manually = True
        return {"item": badge_ctl._serialize_item(it), "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/apply-match/{id}", handle_badge_apply_match)

    def handle_badge_candidate_info(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        it = badge_ctl.items.get(str(body.get("id") or "")) if body.get("id") else None
        sources = badge_ctl._effective_sheets()
        if not sources:
            raise ApiError(400, "No candidates spreadsheet configured.")
        en = str(body.get("en_name") if body.get("en_name") is not None else (it.en_name if it else "")).strip()
        ar = str(body.get("ar_name") if body.get("ar_name") is not None else (it.ar_name if it else "")).strip()
        bn = str(body.get("badge_no") if body.get("badge_no") is not None else (it.badge_no if it else "")).strip()
        if not (en or ar or bn):
            raise ApiError(400, "Extract or type a name or badge number first.")
        search_by = str(body.get("search_by") or badge_ctl._get("search_by") or "en_name")
        thr = max(0.30, min(1.0, int(badge_ctl._get("similarity_threshold") or 55) / 100.0))
        max_m = max(1, int(badge_ctl._get("max_matches") or 10))
        hits, errs = B.search_badge_candidates_multi(
            sources,
            en_name=en,
            ar_name=ar,
            badge_no=bn,
            search_by=search_by,
            threshold=thr,
            limit=max_m,
        )
        if errs and not hits:
            raise ApiError(422, "\n".join(errs))
        if it is not None:
            it.matches = hits
            it.selected_match = hits[0] if hits else None
        return {
            "hits": [badge_ctl._serialize_match(h, i) for i, h in enumerate(hits)],
            "sources_count": len(sources),
            "state": badge_ctl.state(),
        }

    router.post("/api/tools/badge_extractor/candidate-info", handle_badge_candidate_info)

    def handle_badge_find_cvs(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if body.get("cv_folder"):
            badge_ctl._put("cv_folder", str(body["cv_folder"]).strip())
        cv_dir, _ = badge_ctl._effective_cv_folder()
        if not cv_dir or not Path(cv_dir).is_dir():
            raise ApiError(400, "CVs folder is not configured or does not exist.")
        it = badge_ctl.items.get(str(body.get("id") or "")) if body.get("id") else None
        matched_name = str(body.get("matched_name") or "").strip()
        if not matched_name and it and it.selected_match:
            matched_name = (it.selected_match.name_value or it.selected_match.matched_value).strip()
        en = str(body.get("en_name") if body.get("en_name") is not None else (it.en_name if it else "")).strip()
        ar = str(body.get("ar_name") if body.get("ar_name") is not None else (it.ar_name if it else "")).strip()
        bn = str(body.get("badge_no") if body.get("badge_no") is not None else (it.badge_no if it else "")).strip()
        if not (matched_name or en or ar or bn):
            raise ApiError(400, "Extract or type a name or badge number first.")
        hits = B.find_candidate_cvs(cv_dir, matched_name=matched_name, en_name=en, ar_name=ar, badge_no=bn)
        return {
            "cv_folder": cv_dir,
            "hits": [
                {
                    "score": round(score, 4),
                    "percent": int(round(score * 100)),
                    "path": str(p),
                    "name": p.name,
                    "rel_dir": str(p.parent.relative_to(cv_dir)) if p.parent != Path(cv_dir) else ".",
                }
                for score, p in hits
            ],
        }

    router.post("/api/tools/badge_extractor/find-cvs", handle_badge_find_cvs)

    def handle_badge_save(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        if it.status == "reading":
            raise ApiError(400, "OCR is still reading this badge.")
        body = req.json_body()
        for k in ("ar_name", "en_name", "job_title", "badge_no"):
            if k in body and body[k] is not None:
                setattr(it, k, str(body[k]).strip())
        if body.get("filename_template"):
            badge_ctl._put("filename_template", str(body["filename_template"]))
        if body.get("action"):
            badge_ctl._put("action", str(body["action"]))
        if body.get("duplicate_policy"):
            badge_ctl._put("duplicate_policy", str(body["duplicate_policy"]))
        out_str = str(body.get("dest_folder") or badge_ctl._get("output_folder") or "").strip()
        if not out_str:
            raise ApiError(400, "Choose an output folder first.")
        if body.get("dest_folder"):
            badge_ctl._put("output_folder", out_str)
        out_dir = validate_safe_path(out_str)
        if not it.path.is_file():
            raise ApiError(404, f"Source file no longer exists: {it.path}")

        tpl = str(badge_ctl._get("filename_template") or B.DEFAULT_FILENAME_TEMPLATE)
        matched_name = it.selected_match.name_value if it.selected_match else ""
        stem = B.render_badge_stem(
            tpl,
            ar_name=it.ar_name,
            en_name=it.en_name,
            job_title=it.job_title,
            badge_no=it.badge_no,
            matched_name=matched_name,
            original=it.path,
        )
        action = str(badge_ctl._get("action") or "move")
        policy = str(badge_ctl._get("duplicate_policy") or "number")
        dest = transfer(
            it.path,
            out_dir,
            stem=stem,
            action=action,
            policy=policy,
            journal=ctx.journal,
            tool=badge_ctl.id,
            note=f"badge {it.badge_no}".strip(),
        )
        if dest is None:
            it.status = "skipped"
            badge_ctl._select_next_pending()
            ctx.refresh_badges()
            return {"status": "skipped", "saved_path": "", "download_url": "", "state": badge_ctl.state()}

        it.status = "saved"
        it.saved_path = dest
        if it.badge_no:
            badge_ctl._saved_badges[it.badge_no] = dest.name
        if bool(badge_ctl._get("auto_log_csv", False)) and (badge_ctl._get("append_file") or "").strip():
            m = it.selected_match or (it.matches[0] if it.matches else None)
            try:
                append_records(
                    badge_ctl._get("append_file"),
                    [
                        {
                            "Arabic Name": it.ar_name,
                            "English Name": it.en_name,
                            "Job Title": it.job_title,
                            "Badge Number": it.badge_no,
                            "Matched Sheet Name": (m.name_value or m.matched_value) if m else "",
                            "Match %": f"{m.percent}%" if m else "",
                            "Excel Row": str(m.row) if m else "",
                            "Saved File": dest.name,
                            "Original File": it.path.name,
                        }
                    ],
                )
            except AppendError:
                pass
        badge_ctl._select_next_pending()
        ctx.refresh_badges()
        return {
            "status": "saved",
            "saved_path": str(dest),
            "download_url": req.download_url(dest),
            "state": badge_ctl.state(),
        }

    router.post("/api/tools/badge_extractor/save/{id}", handle_badge_save)

    def handle_badge_skip(req: RequestContext) -> dict[str, Any]:
        it = _get_badge(req.params["id"])
        it.status = "skipped"
        badge_ctl._select_next_pending()
        ctx.refresh_badges()
        return badge_ctl.state()

    router.post("/api/tools/badge_extractor/skip/{id}", handle_badge_skip)

    def handle_badge_remove(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = [str(i) for i in (body.get("ids") or [])]
        with badge_ctl._lock:
            for iid in ids:
                it = badge_ctl.items.pop(iid, None)
                if it is not None:
                    try:
                        badge_ctl._seen_paths.discard(str(it.path.resolve()))
                    except OSError:
                        pass
                if badge_ctl.current_id == iid:
                    badge_ctl.current_id = None
            if badge_ctl.current_id is None:
                badge_ctl._select_next_pending()
        ctx.refresh_badges()
        return badge_ctl.state()

    router.post("/api/tools/badge_extractor/remove", handle_badge_remove)

    def handle_badge_clear_done(_req: RequestContext) -> dict[str, Any]:
        with badge_ctl._lock:
            done_ids = [k for k, v in badge_ctl.items.items() if v.status in ("saved", "skipped")]
            for iid in done_ids:
                it = badge_ctl.items.pop(iid)
                try:
                    badge_ctl._seen_paths.discard(str(it.path.resolve()))
                except OSError:
                    pass
                if badge_ctl.current_id == iid:
                    badge_ctl.current_id = None
            if badge_ctl.current_id is None:
                badge_ctl._select_next_pending()
        ctx.refresh_badges()
        return badge_ctl.state()

    router.post("/api/tools/badge_extractor/clear-done", handle_badge_clear_done)

    def handle_badge_clear_all(_req: RequestContext) -> dict[str, Any]:
        with badge_ctl._lock:
            badge_ctl.items.clear()
            badge_ctl._seen_paths.clear()
            badge_ctl.current_id = None
        ctx.refresh_badges()
        return badge_ctl.state()

    router.post("/api/tools/badge_extractor/clear-all", handle_badge_clear_all)

    def handle_badge_undo(_req: RequestContext) -> dict[str, Any]:
        entry = ctx.journal.last_undoable(badge_ctl.id)
        if entry is None:
            raise ApiError(404, "Nothing to undo for Badge Extractor.")
        msg = ctx.journal.undo(entry)
        with badge_ctl._lock:
            for it in badge_ctl.items.values():
                if it.saved_path and str(it.saved_path) == entry.dest:
                    it.status = "pending"
                    it.saved_path = None
                    badge_ctl.current_id = it.id
                    break
        ctx.refresh_badges()
        return {"message": msg, "state": badge_ctl.state()}

    router.post("/api/tools/badge_extractor/undo", handle_badge_undo)

    def handle_badge_export_csv(req: RequestContext) -> dict[str, Any]:
        recs = []
        for it in badge_ctl.items.values():
            if it.status not in ("saved", "pending"):
                continue
            m = it.selected_match or (it.matches[0] if it.matches else None)
            recs.append(
                {
                    "Arabic Name": it.ar_name,
                    "English Name": it.en_name,
                    "Job Title": it.job_title,
                    "Badge Number": it.badge_no,
                    "Matched Sheet Name": (m.name_value or m.matched_value) if m else "",
                    "Match %": f"{m.percent}%" if m else "",
                    "Excel Row": str(m.row) if m else "",
                    "Saved File": it.saved_path.name if it.saved_path else "",
                    "Original File": it.path.name,
                }
            )
        if not recs:
            raise ApiError(400, "No extracted badges to export yet.")
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or badge_ctl._get("append_file", "") or "").strip()
        dest = validate_safe_path(raw_path) if raw_path else ctx.staged_export_path("badges.csv")
        if raw_path and body.get("save_setting"):
            badge_ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/badge_extractor/export-csv", handle_badge_export_csv)
