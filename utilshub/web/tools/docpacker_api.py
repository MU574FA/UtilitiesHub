"""Tk-free DocPacker & WhatsApp Import controller & REST routes."""
from __future__ import annotations

import datetime as dt
import logging
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...core import aidocs, ocr, whatsapp as wa
from ...core.aidocs import AiContext, detect_groups
from ...core.aitasks import FieldAsk
from ...core.candidate_lookup import SheetSource, match_candidate_in_sources, resolve_tool_sheet_sources
from ...core.dates import extract_date_candidates, fmt_date, parse_any_date
from ...core.docpack_util import compress_at_least, custom_keys, draw_cover, page_info, visa_remaining_days
from ...core.doctypes import CheckContext, DocType, run_check
from ...core.fileops import resolve_target
from ...core.mrz import looks_like_passport
from ...core.pdfops import AssembleOptions, Piece, assemble
from ...core.readers import DocInfo, ReadOptions, read_document, supported_extensions
from ...core.templates import render, render_folder, tidy_filename
from ...core.textutil import format_page_ranges, parse_page_ranges
from ..fs_api import validate_safe_path
from . import append_csv_headless, extract_request_paths

log = logging.getLogger(__name__)

UNASSIGNED, EXCLUDED = "", "__skip__"
SEVERITY = {"fail": 4, "warn": 3, "manual": 2, "info": 1, "ok": 0, "manual_ok": 0, "skip": 0}
SYMBOL = {"ok": "✔", "manual_ok": "✔", "fail": "✘", "warn": "!", "manual": "☐", "info": "i", "skip": "–"}

_NON_PERSON_DIRS = frozenset({
    "documents", "downloads", "desktop", "scans", "input", "docs input", "docs",
    "inbox", "incoming", "temp", "tmp", "new folder", "whatsapp", "files",
})


@dataclass
class DocEntry:
    path: str
    info: DocInfo | None = None
    dtype: str = UNASSIGNED
    score: float = 0.0
    auto: bool = True
    results: list[tuple[str, str, str]] = field(default_factory=list)
    manual_ok: set[str] = field(default_factory=set)
    rot: dict[int, int] = field(default_factory=dict)
    pages: list[int] | None = None
    busy: bool = False
    key: str = ""
    full: DocInfo | None = None
    src: str = ""
    reason: str = ""
    pending: bool = False
    conflict: str = ""

    def __post_init__(self) -> None:
        self.key = self.key or self.path

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def is_part(self) -> bool:
        return self.full is not None or self.key != self.path

    def worst(self) -> str:
        if self.info is not None and self.info.error:
            return "fail"
        worst = "ok"
        for _label, status, _d in self.results:
            if SEVERITY.get(status, 0) > SEVERITY[worst]:
                worst = status
        return worst


@dataclass
class WaItem:
    pkg: wa.WaPackage
    f: wa.WaFile
    importable: bool = False
    use: bool = False
    type_id: str | None = None
    several: bool = False
    suggest: str = ""
    added: bool = False
    merged_into: str = ""

    @property
    def iid(self) -> str:
        return f"{self.pkg.index}:{self.f.name}"


def _fmt_when(w: dt.datetime | None) -> str:
    return w.strftime("%d %b %Y %H:%M") if w else ""


class DocPackerController:
    """Headless web controller for DocPacker & WhatsApp Import."""

    id = "docpacker"
    title = "Doc Packer"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.settings = ctx.settings
        self._lock = threading.RLock()
        self.entries: dict[str, DocEntry] = {}
        self._types: list[DocType] = []
        self._load_types()

        self.name_val = ""
        self.join_val = ""
        self.phone_val = ""
        self.custom_vals: dict[str, str] = {}
        self.ai_filled: dict[str, str] = {}
        self.wa_filled: dict[str, str] = {}
        self._wa_dirs: set[str] = set()
        self._wa_split: list[str] = []
        self._wa_sources: dict[str, str] = {}
        self._import_dirs: dict[str, bool] = {}
        self._ai_warned: set[tuple[str, str]] = set()
        self.last_output = ""

        # Active WhatsApp import session
        self.wa_pkgs: list[wa.WaPackage] = []
        self.wa_items: dict[str, WaItem] = {}
        self.wa_person: dict[int, str] = {}
        self.wa_cur_idx: int | None = None
        self.wa_from_filter: str = "Everyone"
        self.wa_date_order: str = "auto"
        self.wa_show_all: bool = False
        self.wa_added_pkgs: set[int] = set()

        try:
            wa.purge_old(max(1, self.settings.get_int("docpacker.wa_keep_days", 3)))
        except Exception:
            pass

        self._unsub_types = self.settings.subscribe("docpacker.doctypes", lambda _k, _v: self._on_types_changed())
        self._unsub_ai = self.settings.subscribe("ai.", lambda _k, _v: self._on_ai_changed())

    # ------------------------------------------------------------------ config & context
    def get(self, key: str) -> Any:
        return self.settings.get(f"{self.id}.{key}")

    def put(self, key: str, value: Any) -> None:
        self.settings.set(f"{self.id}.{key}", value)

    def _custom_labels(self) -> list[str]:
        return [str(x).strip() for x in (self.get("custom_fields") or []) if str(x).strip()]

    def _load_types(self) -> None:
        out: list[DocType] = []
        for d in self.get("doctypes") or []:
            try:
                out.append(DocType.from_dict(d))
            except Exception as exc:
                self.ctx.log(f"Skipped a broken document type: {exc}", "warn", tool=self.id)
        self._types = out

    def _on_types_changed(self) -> None:
        self._load_types()
        self.recheck(reassign=True)

    def _on_ai_changed(self) -> None:
        aidocs.clear_cache()
        if self.entries:
            self.recheck(reassign=True)

    def _type(self, tid: str) -> DocType | None:
        return next((t for t in self._types if t.id == tid), None)

    def visa_remaining(self, today: dt.date | None = None) -> tuple[int | None, int | None]:
        visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
        return visa_remaining_days(self.join_val, visa_days, today=today)

    def values(self) -> dict[str, str]:
        name = self.name_val.strip()
        visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
        rem, _gap = self.visa_remaining()
        out = {
            "name": name,
            "surname": name.split()[-1] if name else "",
            "joining": self.join_val.strip(),
            "phone": self.phone_val.strip(),
            "date": dt.date.today().isoformat(),
            "visa_remaining": "" if rem is None else str(rem),
            "visa_days": str(visa_days),
        }
        for label, key in custom_keys(self._custom_labels()).items():
            out[key] = self.custom_vals.get(label, "").strip()
        return out

    def ai_ctx(self, *, async_bg: bool = False) -> AiContext:
        ctx = AiContext.from_settings(self.settings)
        if async_bg:
            ctx.background = self._ai_background
            ctx.on_ready = self._ai_ready
        return ctx

    def _ai_background(self, work, done) -> None:
        self.ctx.jobs.submit(
            lambda _job: work(),
            "AI is checking a document",
            tool=self.id,
            on_done=lambda _r: done(),
            on_error=lambda _m: done(),
            serial_key="docpacker.ai",
        )

    def _ai_ready(self) -> None:
        self.recheck(reassign=True)
        self.ctx.events.publish("tool_update", {"tool": self.id, "event": "rechecked", "payload": {}})

    def _context(self) -> CheckContext:
        name = self.name_val.strip()
        surname = name.split()[-1] if name else ""
        joining = parse_any_date(self.join_val) if self.join_val.strip() else None
        return CheckContext(
            name=name,
            surname=surname,
            joining=joining,
            fuzzy_name=self.get("fuzzy_names"),
            sample_terms=list(self.get("sample_terms") or []),
            datecheck=self.get("date_checks"),
            mrz=self.settings.get_bool("ocr.mrz", True),
            ai=self.ai_ctx(),
        )

    def _folder_name_guess(self, first_file: str) -> str:
        if not first_file:
            return ""
        parent_path = Path(first_file).parent
        parent = parent_path.name
        if not parent or parent.lower() in _NON_PERSON_DIRS:
            return ""
        inp = str(self.get("input_folder") or "").strip()
        if inp:
            try:
                if parent_path.resolve() == Path(inp).resolve():
                    return ""
            except OSError:
                pass
        return parent

    def _get_field(self, key: str) -> str:
        if key == "name":
            return self.name_val
        if key == "joining":
            return self.join_val
        if key == "phone":
            return self.phone_val
        for label, k in custom_keys(self._custom_labels()).items():
            if k == key or label == key:
                return self.custom_vals.get(label, "")
        return ""

    def _set_field(self, key: str, value: str) -> bool:
        val = str(value or "")
        if key == "name":
            self.name_val = val
            return True
        if key == "joining":
            self.join_val = val
            return True
        if key == "phone":
            self.phone_val = val
            return True
        for label, k in custom_keys(self._custom_labels()).items():
            if k == key or label == key:
                self.custom_vals[label] = val
                return True
        return False

    def _prune_notes(self) -> None:
        for d in (self.ai_filled, self.wa_filled):
            for key, val in list(d.items()):
                if self._get_field(key).strip() != val:
                    del d[key]

    # ------------------------------------------------------------------ recognition & checks
    def _recognise(self, e: DocEntry) -> None:
        if e.info is None or e.info.error or not e.auto:
            return
        thr = self.settings.get_int("match.fuzzy_threshold", 80) / 100
        taken = {x.dtype for x in self.entries.values() if x is not e and x.dtype not in (UNASSIGNED, EXCLUDED)}
        rec = aidocs.recognise(self._types, e.info, e.name, thr, self.ai_ctx(), taken, blocking=False)
        e.dtype, e.score = rec.dtype, rec.score
        e.src, e.reason, e.pending, e.conflict = rec.source, rec.reason, rec.pending, rec.conflict
        if rec.error and (e.key, rec.error) not in self._ai_warned:
            self._ai_warned.add((e.key, rec.error))
            self.ctx.log(f"{e.name}: {rec.error} - the other method was used", "warn", tool=self.id)

    def _recognise_batch(self, entries: list[DocEntry]) -> None:
        auto_entries = [e for e in entries if e.auto and e.info is not None and not e.info.error]
        if not auto_entries:
            return
        thr = self.settings.get_int("match.fuzzy_threshold", 80) / 100
        for e in auto_entries:
            e.dtype = UNASSIGNED
        ordered = aidocs.batch_order(self._types, [(e.key, e.info, e.name) for e in auto_entries], thr)
        by_key = {e.key: e for e in auto_entries}
        for key in ordered:
            e = by_key.get(key)
            if e is not None:
                self._recognise(e)

    def _evaluate(self, e: DocEntry, ctx: CheckContext) -> None:
        e.results = []
        t = self._type(e.dtype)
        if e.info is None or t is None:
            return
        for ch in t.checks:
            if not ch.enabled:
                continue
            status, detail = run_check(ch, e.info, ctx)
            if status == "manual" and ch.label in e.manual_ok:
                status = "manual_ok"
            e.results.append((ch.label, status, detail))

    def recheck(self, reassign: bool = False) -> None:
        with self._lock:
            ctx = self._context()
            if reassign:
                self._recognise_batch([e for e in self.entries.values() if not e.busy and e.auto])
            for e in self.entries.values():
                if e.busy:
                    continue
                self._evaluate(e, ctx)

    def _missing(self) -> list[DocType]:
        have = {e.dtype for e in self.entries.values() if not e.busy}
        return [t for t in self._types if t.enabled and t.required and t.id not in have]

    def _problems(self) -> int:
        return sum(1 for e in self.entries.values() if e.dtype not in (UNASSIGNED, EXCLUDED) and e.worst() in ("fail",))

    def _remember_import_dir(self, p: Path) -> None:
        folder = p if p.is_dir() else p.parent
        key = str(folder)
        if key in self._wa_dirs:
            return
        self._import_dirs[key] = self._import_dirs.get(key, False) or (p.is_dir() and bool(self.get("recursive")))

    def add_paths(
        self, paths: list[str], presets: dict[str, str | None] | None = None, *, wait: bool = True
    ) -> dict[str, Any]:
        zips = [str(p) for p in paths if str(p).lower().endswith(".zip") and Path(p).is_file()]
        if zips:
            self.wa_open_zips(zips)
            paths = [p for p in paths if str(p) not in zips]

        supported = set(supported_extensions())
        files: list[str] = []
        for p in map(Path, paths):
            self._remember_import_dir(p)
            if p.is_dir():
                it = p.rglob("*") if self.get("recursive") else p.glob("*")
                files.extend(
                    str(f)
                    for f in sorted(it)
                    if f.is_file() and not f.name.startswith(("~$", ".")) and f.suffix.lower() in supported
                )
            elif p.is_file():
                files.append(str(p))
        files = [f for f in dict.fromkeys(files) if f not in self.entries]
        if not files:
            return {"added": 0, "zips_opened": len(zips)}

        if not self.name_val.strip() and str(Path(files[0]).parent) not in self._wa_dirs:
            guess = self._folder_name_guess(files[0])
            if guess:
                self.name_val = guess

        for f in files:
            e = DocEntry(f, busy=True)
            tid = (presets or {}).get(f)
            if tid:
                e.auto, e.dtype, e.score = False, tid, 1.0
            self.entries[f] = e

        cfg = ocr.OcrConfig.from_settings(self.settings)
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=cfg.mrz, deskew=cfg.deskew, page_images=True)
        ai0, types0 = self.ai_ctx(), list(self._types)
        thr0 = self.settings.get_int("match.fuzzy_threshold", 80) / 100
        want_split = bool(self.get("auto_split"))
        done_ev = threading.Event()

        def work(job):
            out = []
            for n, f in enumerate(files):
                if job.cancelled:
                    break
                job.progress(n, len(files), Path(f).name)
                info = read_document(f, cfg, opts)
                if ai0.mode("doctype") != "rules" and not info.error:
                    job.progress(n, len(files), f"AI: {Path(f).name}")
                    try:
                        aidocs.recognise(types0, info, Path(f).name, thr0, ai0, blocking=True)
                        if want_split and len(info.page_texts) > 1:
                            aidocs.page_labels(types0, info, thr0, ai0, blocking=True)
                    except Exception as exc:
                        self.ctx.log(f"AI could not read {Path(f).name}: {exc}", "warn", tool=self.id)
                out.append((f, info))
            return out

        def done(results) -> None:
            batch: list[DocEntry] = []
            for path, info in results or []:
                e = self.entries.get(path)
                if e is None:
                    continue
                e.info, e.busy = info, False
                if info.kind == "pdf" and info.page_rot:
                    e.rot = {i: r % 360 for i, r in enumerate(info.page_rot) if r % 360}
                batch.append(e)
            self._recognise_batch(batch)
            self._dedupe_notice()
            if self.get("auto_split"):
                thr = self.settings.get_int("match.fuzzy_threshold", 80) / 100
                ai = self.ai_ctx()
                for path, _info in results or []:
                    e = self.entries.get(path)
                    groups = (
                        detect_groups(self._types, e.full or e.info, thr, ai, blocking=False)
                        if e and e.info and e.auto
                        else []
                    )
                    if groups:
                        self.split_entry(e, [(None, pages) for _tid, pages in groups])
                        self.ctx.log(f"{e.name}: split into {len(groups)} documents", "info", tool=self.id)
            self.recheck()
            if self.get("ai_autofill"):
                self.autofill_cover(auto=True, sync=True)
            self.ctx.events.publish("tool_update", {"tool": self.id, "event": "files_ready", "payload": {"count": len(batch)}})
            done_ev.set()

        def fail(msg: str) -> None:
            for f in files:
                e = self.entries.get(f)
                if e:
                    e.busy = False
            self.ctx.log(f"Reading failed: {msg}", "error", tool=self.id)
            done_ev.set()

        self.ctx.jobs.submit(
            work, f"Reading {len(files)} file(s)", tool=self.id, on_done=done, on_error=fail, serial_key="docpacker.read"
        )
        if wait:
            done_ev.wait(timeout=120.0)
        return {"added": len(files), "zips_opened": len(zips)}

    def _dedupe_notice(self) -> None:
        seen: dict[str, str] = {}
        for e in self.entries.values():
            h = e.info.hash if e.info else ""
            if h and h in seen:
                self.ctx.log(f"{e.name} is an exact copy of {seen[h]}", "warn", tool=self.id)
            elif h:
                seen[h] = e.name

    def autofill_cover(self, *, auto: bool = False, sync: bool = True) -> dict[str, Any]:
        ai = self.ai_ctx()
        mode = ai.mode("cover")
        if not ai.enabled or mode == "rules":
            return {"ok": False, "skipped": True, "reason": "AI filling is off."}
        docs = []
        for e in self.entries.values():
            if e.info is None or e.info.error or e.dtype == EXCLUDED or e.is_part or not e.info.text.strip():
                continue
            t = self._type(e.dtype)
            docs.append((t.name if t else e.name, e.info.text, bool(looks_like_passport(e.info.text))))
        if not docs:
            return {"ok": False, "skipped": True, "reason": "Add the person's documents first."}
        asks: list[FieldAsk] = []
        if not self.name_val.strip():
            asks.append(FieldAsk("name", "Full name of the applicant (the person the documents are about)"))
        for label, key in custom_keys(self._custom_labels()).items():
            if not self.custom_vals.get(label, "").strip():
                asks.append(FieldAsk(key, label))
        if not asks:
            return {"ok": False, "skipped": True, "reason": "All cover boxes already have a value."}

        rules_values = {"name": self._folder_name_guess(next(iter(self.entries), ""))}
        require = self.settings.get_bool("ai.require_grounding", True)
        pairs = [(n, t) for n, t, _pp in sorted(docs, key=lambda d: not d[2])]

        res = aidocs.fill_cover(ai, pairs, asks, rules_values, require)
        for err in res.errors:
            self.ctx.log(err, "warn", tool=self.id)
        filled: list[str] = []
        for key, value in res.values.items():
            if self._get_field(key).strip():
                continue
            if res.sources.get(key) == "ai":
                self.ai_filled[key] = value
            self._set_field(key, value)
            filled.append(key)
            self.ctx.log(
                f"{key} filled by {'the AI' if res.sources.get(key) == 'ai' else 'the rules'}: {value}",
                "info",
                tool=self.id,
            )
        self._prune_notes()
        return {"filled": filled, "values": res.values, "sources": res.sources, "errors": res.errors}

    # ------------------------------------------------------------------ split / unsplit
    def _drop_parts(self, path: str) -> None:
        keys = [k for k, x in self.entries.items() if x.path == path and k != path]
        for k in keys:
            del self.entries[k]

    def split_entry(self, e: DocEntry, groups: list[tuple[str | None, list[int]]]) -> None:
        base = e.full or e.info
        if base is None:
            return
        self._drop_parts(e.path)
        e.full = base
        for n, (tid, pages) in enumerate(groups):
            if n == 0:
                part = e
            else:
                part = DocEntry(e.path, key=f"{e.path}::{n + 1}", busy=False, rot=dict(e.rot))
                self.entries[part.key] = part
            part.info = page_info(base, pages)
            part.pages = list(pages)
            part.manual_ok = set()
            if tid:
                part.auto, part.dtype, part.score = False, tid, 1.0 if tid != EXCLUDED else 0.0
            else:
                part.auto, part.dtype, part.score = True, UNASSIGNED, 0.0
                self._recognise(part)

    def unsplit(self, path: str) -> None:
        root = self.entries.get(path)
        if root is None or root.full is None:
            return
        self._drop_parts(path)
        root.info, root.full, root.pages, root.manual_ok = root.full, None, None, set()
        root.auto, root.dtype, root.score = True, UNASSIGNED, 0.0
        self._recognise(root)
        self.recheck()

    # ------------------------------------------------------------------ clear & cleanup
    @staticmethod
    def _unsafe_folder(folder: Path) -> bool:
        try:
            f = folder.resolve()
        except OSError:
            return True
        home = Path.home().resolve()
        shared = {
            home,
            *(home / n for n in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music", "OneDrive")),
        }
        return f == Path(f.anchor) or len(f.parts) <= 2 or f in shared or f in home.parents

    def _files_to_delete(self) -> tuple[list[Path], list[str]]:
        keep = {Path(self.last_output).resolve()} if self.last_output else set()
        files: dict[Path, None] = {}
        skipped: list[str] = []
        for folder, deep in self._import_dirs.items():
            fp = Path(folder)
            if not fp.is_dir():
                continue
            if self._unsafe_folder(fp):
                skipped.append(folder)
                continue
            for f in fp.rglob("*") if deep else fp.glob("*"):
                try:
                    if f.is_file() and not f.is_symlink() and f.resolve() not in keep:
                        files[f] = None
                except OSError:
                    continue
        return list(files), skipped

    @staticmethod
    def _recycle(path: Path) -> bool:
        try:
            from send2trash import send2trash
        except ImportError:
            path.unlink()
            return False
        send2trash(str(path))
        return True

    def _wa_cleanup(self) -> None:
        for d in list(self._wa_dirs):
            shutil.rmtree(d, ignore_errors=True)
        self._wa_dirs.clear()

    def clear_all(self, *, delete_imported: bool = False) -> dict[str, Any]:
        files, skipped = self._files_to_delete()
        try:
            self.ctx.renderer.clear()
        except Exception:
            pass
        self.entries.clear()
        self.name_val = ""
        self.join_val = ""
        self.phone_val = ""
        self.custom_vals.clear()
        self.ai_filled.clear()
        self.wa_filled.clear()
        self._wa_sources.clear()
        self._wa_split.clear()
        self._wa_cleanup()
        self._import_dirs.clear()
        self.last_output = ""
        self.wa_close()

        failed: list[str] = []
        deleted = 0
        if delete_imported and files:
            for f in files:
                try:
                    self._recycle(f)
                    deleted += 1
                except Exception as exc:
                    failed.append(f"{f.name} ({exc})")
            self.ctx.log(f"Cleared: {deleted} file(s) removed from the imported folder(s)", "info", tool=self.id)

        return {
            "cleared": True,
            "deleted_files": deleted,
            "skipped_folders": skipped,
            "failed": failed,
        }

    # ------------------------------------------------------------------ package & report
    def ordered_pieces(self) -> list[tuple[DocEntry, Piece]]:
        rank = {t.id: i for i, t in enumerate(self._types)}
        use = []
        for e in self.entries.values():
            if e.busy or (e.info is not None and e.info.error) or e.dtype == EXCLUDED:
                continue
            if e.dtype == UNASSIGNED and not self.get("include_unassigned"):
                continue
            use.append(e)
        use.sort(key=lambda e: rank.get(e.dtype, 10 ** 6))
        out = []
        for e in use:
            t = self._type(e.dtype)
            fix = e.info.fix if e.info and e.info.kind == "image" else None
            out.append(
                (
                    e,
                    Piece(
                        e.path,
                        pages=e.pages,
                        page_rotate=dict(e.rot),
                        fix=fix or None,
                        title=t.name if t else e.name,
                    ),
                )
            )
        return out

    def _package_name(self, vals: dict[str, str] | None = None) -> str:
        vals = dict(vals or self.values())
        vals["name"] = vals["name"] or "package"
        try:
            stem = render(self.get("output_name") or "{name} - package", vals)
        except ValueError:
            stem = vals["name"]
        return tidy_filename(stem) or "package"

    def report_text(self) -> str:
        lines = [f"Package report - {self.name_val.strip() or 'unnamed'}  ({dt.date.today().isoformat()})", ""]
        joining_str = self.join_val.strip()
        if joining_str:
            visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
            rem, _gap = self.visa_remaining()
            if rem is not None:
                lines.append(f"Expected joining date: {joining_str}  (Visa remaining: {rem} days of {visa_days})")
        for label in self._custom_labels():
            val = self.custom_vals.get(label, "").strip()
            if val:
                lines.append(f"{label}: {val}")
        for t in self._missing():
            lines.append(f"MISSING  {t.name}")
        for e in self.entries.values():
            t = self._type(e.dtype)
            lines.append("")
            where = f" [p. {format_page_ranges(e.pages)}]" if e.is_part and e.pages else ""
            lines.append(
                f"{e.name}{where}  ->  {t.name if t else '(not recognised)' if e.dtype == UNASSIGNED else '(excluded)'}"
            )
            if e.info is not None and e.info.error:
                lines.append(f"   ERROR: {e.info.error}")
            if e.auto and e.src == "ai":
                lines.append("   (recognised by the AI" + (f": {e.reason}" if e.reason else "") + ")")
            for label, status, detail in e.results:
                lines.append(f"   [{SYMBOL.get(status, '?')}] {label}" + (f" - {detail}" if detail else ""))
        if self.ai_filled:
            lines += [
                "",
                "Values filled by the AI (not edited afterwards): "
                + ", ".join(f"{k} = {v}" for k, v in self.ai_filled.items()),
            ]
        return "\n".join(lines)

    # ------------------------------------------------------------------ WhatsApp session
    def wa_types(self) -> list[DocType]:
        return [t for t in self._types if t.enabled]

    def wa_open_zips(self, paths: list[str]) -> list[str]:
        errors: list[str] = []
        first = not self.wa_pkgs
        supported = {e.lower() for e in supported_extensions()}
        thr = 0.8
        types = self.wa_types()
        for path in paths:
            if any(str(pk.path) == str(path) for pk in self.wa_pkgs):
                continue
            try:
                pkg = wa.WaPackage(path, index=len(self.wa_pkgs))
            except Exception as exc:
                errors.append(f"{Path(path).name}: {exc}")
                continue
            self.wa_pkgs.append(pkg)
            for f in pkg.files:
                imp = f.kind in ("document", "image") and Path(f.name).suffix.lower() in supported
                it = WaItem(pkg, f, importable=imp)
                if imp:
                    try:
                        it.suggest = wa.suggest_type(types, f, thr)
                    except Exception:
                        it.suggest = ""
                self.wa_items[it.iid] = it
            if pkg.chat is not None:
                names = [n for n, _c in pkg.chat.participants()]
                key = wa.chat_key(pkg.title, pkg.path.stem)
                saved = str((self.settings.get("docpacker.wa_people", {}) or {}).get(key, ""))
                self.wa_person[pkg.index] = saved if saved in names else wa.guess_person(pkg.chat, pkg.title)
        if self.wa_pkgs and self.wa_cur_idx is None:
            self.wa_cur_idx = 0
        if first and self.wa_pkgs:
            self.wa_fill_person(replace=False)
        return errors

    def _wa_cur_pkg(self) -> wa.WaPackage | None:
        if self.wa_cur_idx is None:
            return self.wa_pkgs[0] if self.wa_pkgs else None
        return next((p for p in self.wa_pkgs if p.index == self.wa_cur_idx), self.wa_pkgs[0] if self.wa_pkgs else None)

    def _wa_person_data(self) -> wa.PersonInfo:
        pkg = self._wa_cur_pkg()
        who = self.wa_person.get(pkg.index, "") if pkg else ""
        return wa.person_info(pkg.chat, who) if pkg and pkg.chat and who else wa.PersonInfo()

    def wa_fill_person(self, replace: bool = True) -> list[str]:
        pi = self._wa_person_data()
        if not pi.sender:
            return []
        done: list[str] = []
        for key, val in (("name", pi.name), ("phone", pi.phone)):
            if not val:
                continue
            cur = self._get_field(key).strip()
            if cur == val:
                continue
            if cur and not replace:
                continue
            self._set_field(key, val)
            self.ai_filled.pop(key, None)
            self.wa_filled[key] = val.strip()
            done.append(key)
        self._prune_notes()
        return done

    def wa_close(self) -> None:
        for pk in self.wa_pkgs:
            if pk.index in self.wa_added_pkgs and pk.workdir is not None:
                self._wa_dirs.add(str(pk.workdir))
            else:
                pk.cleanup()
        self.wa_pkgs.clear()
        self.wa_items.clear()
        self.wa_person.clear()
        self.wa_cur_idx = None
        self.wa_from_filter = "Everyone"
        self.wa_date_order = "auto"
        self.wa_show_all = False
        self.wa_added_pkgs.clear()

    def wa_state(self, *, preview_iid: str = "", req=None) -> dict[str, Any]:
        types_map = {t.id: t.name for t in self.wa_types()}
        cur_pkg = self._wa_cur_pkg()
        pi = self._wa_person_data()

        pkgs_out = []
        for pk in self.wa_pkgs:
            chat = pk.chat
            parts = chat.participants() if chat else []
            order_note = "No chat text in this ZIP - only the files."
            if chat is not None:
                what = {"dmy": "day / month", "mdy": "month / day", "ymd": "year first"}[chat.date_order]
                order_note = f"Dates read as {what}" + (
                    " (could be the other way round - change 'Dates')" if chat.ambiguous else ""
                )
            pkgs_out.append({
                "index": pk.index,
                "title": pk.title or pk.path.stem,
                "path": str(pk.path),
                "has_chat": chat is not None,
                "date_order": chat.date_order if chat else "dmy",
                "ambiguous": chat.ambiguous if chat else False,
                "order_note": order_note,
                "participants": [{"name": n, "count": c} for n, c in parts],
                "selected_person": self.wa_person.get(pk.index, ""),
            })

        messages_out = []
        if cur_pkg and cur_pkg.chat:
            sel_person = self.wa_person.get(cur_pkg.index, "")
            for m in cur_pkg.chat.messages:
                if self.wa_from_filter != "Everyone" and m.sender != self.wa_from_filter:
                    continue
                messages_out.append({
                    "n": m.n,
                    "when": m.when.isoformat(timespec="seconds") if m.when else "",
                    "time_str": m.when.strftime("%H:%M") if m.when else "",
                    "day_str": m.when.strftime("%A, %d %B %Y") if m.when else "",
                    "sender": m.sender,
                    "system": m.system,
                    "side": "me" if (sel_person and m.sender and m.sender != sel_person) else "them",
                    "text": m.text,
                    "caption": m.caption,
                    "body": (m.caption if m.files else m.text).strip(),
                    "files": list(m.files),
                    "omitted": m.omitted,
                })

        items_out = []
        for it in self.wa_items.values():
            f = it.f
            vis = self.wa_show_all or (it.importable and not f.noise) or it.use or it.added
            note = (
                "✔ added"
                if it.added
                else (
                    f"merged → {it.merged_into}"
                    if it.merged_into
                    else f"duplicate of {f.dup_of}"
                    if f.dup_of
                    else ("small image" if f.small else "")
                )
            )
            items_out.append({
                "iid": it.iid,
                "pkg_index": it.pkg.index,
                "name": f.name,
                "size": f.size,
                "kind": f.kind,
                "importable": it.importable,
                "visible": vis,
                "use": it.use,
                "type_id": it.type_id,
                "type_name": types_map.get(it.type_id or "", "(recognise)") if it.use else "",
                "several": it.several,
                "suggest": it.suggest,
                "suggest_name": types_map.get(it.suggest, ""),
                "added": it.added,
                "merged_into": it.merged_into,
                "dup_of": f.dup_of,
                "small": f.small,
                "noise": f.noise,
                "sender": f.sender,
                "when": _fmt_when(f.when),
                "caption": f.caption,
                "message": f.message,
                "note": note,
            })

        preview = None
        if preview_iid and preview_iid in self.wa_items:
            pit = self.wa_items[preview_iid]
            if pit.importable:
                try:
                    extracted_path = pit.pkg.extract(pit.f.name)
                    preview = {
                        "iid": preview_iid,
                        "path": str(extracted_path),
                        "download_url": req.download_url(extracted_path, inline=True) if req else "",
                    }
                except wa.WaError as exc:
                    preview = {"iid": preview_iid, "error": str(exc)}

        return {
            "open": bool(self.wa_pkgs),
            "cur_index": cur_pkg.index if cur_pkg else None,
            "from_filter": self.wa_from_filter,
            "date_order": self.wa_date_order,
            "show_all": self.wa_show_all,
            "packages": pkgs_out,
            "person_info": {
                "sender": pi.sender,
                "name": pi.name,
                "phone": pi.phone,
                "phone_from": pi.phone_from,
            },
            "messages": messages_out,
            "items": items_out,
            "types": [{"id": t.id, "name": t.name} for t in self.wa_types()],
            "field_choices": [
                ["name", "Full name"],
                ["joining", "Joining date"],
                ["phone", "Phone"],
                *[[k, lbl] for lbl, k in custom_keys(self._custom_labels()).items()],
            ],
            "counts": {
                "total": len(self.wa_items),
                "importable": sum(1 for i in self.wa_items.values() if i.importable),
                "marked": sum(1 for i in self.wa_items.values() if i.use and not i.added),
            },
            "preview": preview,
        }

    # ------------------------------------------------------------------ state serialization
    def candidate_sheet_sources(self) -> list[SheetSource]:
        return resolve_tool_sheet_sources(
            self.settings,
            "docpacker",
            col_key="info_name_column",
            own_label="DocPacker sheet",
            fallback_chain=[("candidate_lookup", "info_name_column", "Candidate Lookup sheet")],
        )

    def _serialize_entry(self, e: DocEntry) -> dict[str, Any]:
        t = self._type(e.dtype)
        worst = e.worst()
        if e.busy:
            typ, status_txt, tag = "reading…", "", "busy"
        elif e.info is not None and e.info.error:
            typ, status_txt, tag = "⚠ unreadable", e.info.error[:60], "fail"
        elif e.dtype == EXCLUDED:
            typ, status_txt, tag = "(excluded)", "", "busy"
        elif e.pending and t is None:
            typ, status_txt, tag = "✨ AI is reading…", "", "busy"
        elif t is None:
            typ, status_txt, tag = "? not recognised", "", "warn"
        else:
            typ = (
                t.name
                + ("" if e.auto else "  ✎")
                + ("  ✨" if e.auto and e.src == "ai" else "")
                + ("  ⚠" if e.conflict else "")
            )
            status_txt = {"ok": "✔ all good", "manual_ok": "✔ all good", "info": "✔ ok"}.get(worst, "")
            if not status_txt:
                n = sum(1 for _l, s, _d in e.results if s == worst)
                status_txt = {
                    "fail": f"✘ {n} failed",
                    "warn": f"! {n} warning(s)",
                    "manual": f"☐ {n} to confirm",
                }.get(worst, worst)
            tag = {"fail": "fail", "warn": "warn", "manual": "manual"}.get(worst, "ok")

        total_pages = (e.full or e.info).pages if (e.full or e.info) else 0
        kept_pages = len(e.pages) if e.pages is not None else (e.info.pages if e.info else 0)
        label = e.name + (f"  [p. {format_page_ranges(e.pages)}]" if e.is_part and e.pages else "")
        other = self._type(e.conflict) if e.conflict else None

        return {
            "key": e.key,
            "path": e.path,
            "name": e.name,
            "display_name": label,
            "dtype": e.dtype,
            "type_name": t.name if t else "",
            "type_label": typ,
            "score": e.score,
            "score_pct": int(round(e.score * 100)) if e.score and t else 0,
            "auto": e.auto,
            "src": e.src,
            "reason": e.reason,
            "pending": e.pending,
            "conflict": e.conflict,
            "conflict_name": other.name if other else e.conflict,
            "busy": e.busy,
            "is_part": e.is_part,
            "pages": list(e.pages) if e.pages is not None else None,
            "total_pages": total_pages,
            "kept_pages": kept_pages,
            "rotations": {str(k): v for k, v in e.rot.items()},
            "fix": e.info.fix if e.info and e.info.kind == "image" else None,
            "error": e.info.error if e.info else "",
            "worst": worst,
            "status_text": status_txt,
            "tag": tag,
            "manual_ok": sorted(e.manual_ok),
            "wa_source": self._wa_sources.get(e.path, ""),
            "results": [
                {"index": i, "label": lbl, "status": st, "symbol": SYMBOL.get(st, "?"), "detail": det}
                for i, (lbl, st, det) in enumerate(e.results)
            ],
        }

    def state(self, req=None) -> dict[str, Any]:
        visa_days = max(1, int(self.settings.get_int("docpacker.visa_days", 90) or 90))
        raw_join = self.join_val.strip()
        if not raw_join:
            visa_text, visa_level = "Visa: —", "muted"
            rem_days = None
        else:
            rem_days, _gap = self.visa_remaining()
            if rem_days is None:
                visa_text, visa_level = "Invalid date", "warn"
            elif rem_days < 0:
                visa_text, visa_level = f"Visa: {rem_days}d (over {visa_days}d)", "err"
            elif rem_days <= 14:
                visa_text, visa_level = f"Visa: {rem_days}d left", "warn"
            else:
                visa_text, visa_level = f"Visa: {rem_days}d left", "ok"

        miss = self._missing()
        probs = self._problems()
        warn_cnt = sum(1 for e in self.entries.values() if e.worst() in ("warn", "manual"))
        unk_cnt = sum(1 for e in self.entries.values() if e.dtype == UNASSIGNED and not e.busy)
        if not self.entries:
            summary_text = "Add the person's files (use Add files / Add folder)."
        else:
            parts = [f"{len(self.entries)} file(s)"]
            parts.append("MISSING: " + ", ".join(t.name for t in miss) if miss else "all required documents present")
            if probs:
                parts.append(f"{probs} file(s) with failed checks")
            if warn_cnt:
                parts.append(f"{warn_cnt} with warnings / things to confirm")
            if unk_cnt:
                parts.append(f"{unk_cnt} not recognised (assign manually)")
            summary_text = "  •  ".join(parts)

        custom_schema = [
            {"label": lbl, "key": k, "value": self.custom_vals.get(lbl, "")}
            for lbl, k in custom_keys(self._custom_labels()).items()
        ]
        last_out_exists = bool(self.last_output and Path(self.last_output).is_file())

        return {
            "candidate": {
                "name": self.name_val,
                "joining": self.join_val,
                "phone": self.phone_val,
                "custom": {lbl: self.custom_vals.get(lbl, "") for lbl in self._custom_labels()},
                "custom_schema": custom_schema,
                "visa_days": visa_days,
                "visa_remaining": rem_days,
                "visa_text": visa_text,
                "visa_level": visa_level,
            },
            "ai_filled": dict(self.ai_filled),
            "wa_filled": dict(self.wa_filled),
            "doctypes": [
                {"id": t.id, "name": t.name, "required": t.required, "enabled": t.enabled}
                for t in self._types
            ],
            "entries": [self._serialize_entry(e) for e in self.entries.values()],
            "missing": [t.name for t in miss],
            "problems_count": probs,
            "summary": summary_text,
            "last_output": self.last_output,
            "last_output_download_url": req.download_url(self.last_output) if (req and last_out_exists) else "",
            "wa_open": bool(self.wa_pkgs),
            "wa_split_pending": list(self._wa_split),
            "checks_width": self.settings.get_int("docpacker.checks_width", 0),
        }

    def stats(self) -> dict[str, Any]:
        return {"Files in package": len(self.entries)}

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        return None  # Classic disables drag & drop in DocPacker, explicit add-paths is used

    def on_close(self) -> None:
        self._wa_cleanup()
        self.wa_close()
        try:
            self._unsub_types()
            self._unsub_ai()
        except Exception:
            pass


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    ctl = DocPackerController(ctx)
    ctx.register_controller("docpacker", ctl)

    def _get_entry(key: str) -> DocEntry:
        e = ctl.entries.get(key)
        if e is None:
            raise ApiError(404, f"DocPacker entry '{key}' not found.")
        return e

    def handle_state(req: RequestContext) -> dict[str, Any]:
        return ctl.state(req=req)

    def handle_add_paths(req: RequestContext) -> dict[str, Any]:
        paths, body = extract_request_paths(req, allow_dirs=True)
        if not paths:
            raise ApiError(400, "No files or folders provided.")
        presets = body.get("presets") if isinstance(body.get("presets"), dict) else None
        wait = not bool(body.get("async", False))
        res = ctl.add_paths([str(p) for p in paths], presets=presets, wait=wait)
        return {**res, "state": ctl.state(req=req)}

    def handle_process_folder(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        folder_str = str(body.get("folder") or ctl.get("input_folder") or "").strip()
        if not folder_str or not Path(folder_str).is_dir():
            raise ApiError(400, "No valid Doc Packer input folder is configured.")
        folder = Path(folder_str)
        supported = set(supported_extensions())
        it = folder.rglob("*") if ctl.get("recursive") else folder.glob("*")
        docs: list[str] = []
        zips: list[str] = []
        for f in sorted(it):
            if not f.is_file() or f.name.startswith(("~$", ".")):
                continue
            suf = f.suffix.lower()
            if suf == ".zip":
                zips.append(str(f))
            elif suf in supported:
                docs.append(str(f))
        if not docs and not zips:
            raise ApiError(404, f"No supported documents found in “{folder.name}”.")
        wait = not bool(body.get("async", False))
        res = ctl.add_paths([str(folder), *zips], wait=wait)
        return {**res, "state": ctl.state(req=req)}

    def handle_clear(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        res = ctl.clear_all(delete_imported=bool(body.get("delete_imported", False)))
        return {**res, "state": ctl.state(req=req)}

    def handle_recheck(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ctl.recheck(reassign=bool(body.get("reassign", False)))
        return {"state": ctl.state(req=req)}

    def handle_autofill_cover(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        res = ctl.autofill_cover(auto=bool(body.get("auto", False)), sync=True)
        ctl.recheck()
        return {**res, "state": ctl.state(req=req)}

    def handle_candidate_fields(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if "name" in body:
            ctl.name_val = str(body.get("name") or "")
        if "joining" in body:
            ctl.join_val = str(body.get("joining") or "")
        if "phone" in body:
            ctl.phone_val = str(body.get("phone") or "")
        if isinstance(body.get("custom"), dict):
            key_to_label = {k: lbl for lbl, k in custom_keys(ctl._custom_labels()).items()}
            for k, v in body["custom"].items():
                lbl = key_to_label.get(str(k), str(k))
                ctl.custom_vals[lbl] = str(v or "")
        ctl._prune_notes()
        ctl.recheck()
        return {"state": ctl.state(req=req)}

    def handle_date_parse(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        text = str(body.get("text") or "")
        visa_days = max(1, int(ctx.settings.get_int("docpacker.visa_days", 90) or 90))
        today = dt.date.today()
        cands = extract_date_candidates(text, today=today, visa_days=visa_days)
        items = []
        for c in cands:
            rem = visa_days - (c.date - today).days
            level = "err" if rem < 0 else ("warn" if rem <= 14 else "ok")
            visa_tag = f"{rem}d left" if rem >= 0 else f"{rem}d over"
            items.append({
                "iso": c.iso,
                "display": fmt_date(c.date),
                "raw": c.raw,
                "context": c.context,
                "note": c.note,
                "score": c.score,
                "visa_remaining": rem,
                "visa_tag": visa_tag,
                "level": level,
            })
        return {"candidates": items, "visa_days": visa_days}

    def handle_entry_assign(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        keys = body.get("keys") or body.get("ids") or ([body["key"]] if body.get("key") else [])
        tid = str(body.get("dtype") if body.get("dtype") is not None else "")
        for k in keys:
            e = _get_entry(str(k))
            if tid == UNASSIGNED:
                e.auto, e.dtype = True, UNASSIGNED
                ctl._recognise(e)
            else:
                e.auto, e.dtype, e.score = False, tid, 1.0 if tid != EXCLUDED else 0.0
            e.manual_ok.clear()
        ctl.recheck()
        return {"state": ctl.state(req=req)}

    def handle_entry_remove(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        keys = body.get("keys") or body.get("ids") or ([body["key"]] if body.get("key") else [])
        removed = 0
        for k in keys:
            if ctl.entries.pop(str(k), None) is not None:
                removed += 1
        ctl.recheck()
        return {"removed": removed, "state": ctl.state(req=req)}

    def handle_entry_manual_check(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        e = _get_entry(str(body.get("key") or ""))
        label = str(body.get("label") or "").strip()
        if not label and body.get("index") is not None:
            idx = int(body["index"])
            if 0 <= idx < len(e.results):
                label = e.results[idx][0]
        if not label:
            raise ApiError(400, "Missing check 'label' or 'index'.")
        e.manual_ok ^= {label}
        ctl._evaluate(e, ctl._context())
        return {"state": ctl.state(req=req)}

    def handle_entry_pages(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        e = _get_entry(str(body.get("key") or ""))
        total = ctx.renderer.page_count(e.path)
        raw_pages = body.get("pages")
        if raw_pages is None:
            e.pages = None
        else:
            order = [int(p) for p in raw_pages]
            e.pages = None if order == list(range(total)) else order
        if isinstance(body.get("rotations"), dict):
            e.rot = {int(k): int(v) % 360 for k, v in body["rotations"].items() if int(v) % 360}
        ctl.recheck()
        return {"entry": ctl._serialize_entry(e), "state": ctl.state(req=req)}

    def handle_entry_rotate(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        e = _get_entry(str(body.get("key") or ""))
        page = max(0, int(body.get("page", 0) or 0))
        if "rotation" in body and body["rotation"] is not None:
            deg = int(body["rotation"]) % 360
        else:
            delta = int(body.get("degrees", 90) or 90)
            deg = (e.rot.get(page, 0) + delta) % 360
        if deg:
            e.rot[page] = deg
        else:
            e.rot.pop(page, None)
        return {"key": e.key, "rotations": {str(k): v for k, v in e.rot.items()}, "entry": ctl._serialize_entry(e)}

    def handle_entry_split_suggest(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        sel = _get_entry(str(body.get("key") or ""))
        root = ctl.entries.get(sel.path) or sel
        base = root.full or root.info
        if base is None or base.error:
            raise ApiError(400, "Select a file that was read successfully.")
        thr = ctx.settings.get_int("match.fuzzy_threshold", 80) / 100
        ai = ctl.ai_ctx()
        groups = detect_groups(ctl._types, base, thr, ai, blocking=(ai.mode("doctype") != "rules"))
        out = []
        for tid, pages in groups:
            t = ctl._type(tid or "")
            out.append({
                "dtype": tid or UNASSIGNED,
                "label": t.name if t else "(recognise automatically)",
                "pages": list(pages),
                "ranges": format_page_ranges(pages),
            })
        return {"groups": out, "total_pages": base.pages or len(base.page_texts) or 1}

    def handle_entry_split(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        sel = _get_entry(str(body.get("key") or ""))
        root = ctl.entries.get(sel.path) or sel
        base = root.full or root.info
        if base is None or base.error:
            raise ApiError(400, "Select a file that was read successfully.")
        total = base.pages or len(base.page_texts) or 1
        raw_groups = body.get("groups") or []
        if not isinstance(raw_groups, list) or not raw_groups:
            raise ApiError(400, "Give at least one document its pages.")
        groups: list[tuple[str | None, list[int]]] = []
        for g in raw_groups:
            if not isinstance(g, dict):
                continue
            raw_p = g.get("pages")
            if isinstance(raw_p, str):
                if not raw_p.strip():
                    continue
                pages = parse_page_ranges(raw_p, total)
            elif isinstance(raw_p, list):
                pages = [int(x) for x in raw_p if 0 <= int(x) < total]
            else:
                continue
            if not pages:
                raise ApiError(400, f"Group has no valid pages in file ({total} pages).")
            tid = g.get("dtype")
            if tid == UNASSIGNED:
                tid = None
            groups.append((str(tid) if tid is not None else None, pages))
        if not groups:
            raise ApiError(400, "Give at least one document its pages.")
        if len(groups) == 1 and sorted(groups[0][1]) == list(range(total)):
            ctl.unsplit(root.path)
            tid0 = groups[0][0] or UNASSIGNED
            if tid0:
                e0 = ctl.entries.get(root.key)
                if e0:
                    e0.auto, e0.dtype, e0.score = False, tid0, 1.0 if tid0 != EXCLUDED else 0.0
            ctl.recheck()
        else:
            ctl.split_entry(root, groups)
            ctl.recheck()
        return {"state": ctl.state(req=req)}

    def handle_entry_unsplit(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        sel = _get_entry(str(body.get("key") or ""))
        ctl.unsplit(sel.path)
        return {"state": ctl.state(req=req)}

    def handle_build_package(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        pairs = ctl.ordered_pieces()
        if not pairs:
            raise ApiError(400, "There is nothing to put in the package yet.")

        issues = []
        if ctl._missing():
            issues.append("missing: " + ", ".join(t.name for t in ctl._missing()))
        if ctl._problems():
            issues.append(f"{ctl._problems()} file(s) failed their checks")

        ai_docs = [e.name for e, _p in pairs if e.auto and e.src == "ai"]
        ai_warnings = []
        if ctl.get("ai_confirm_build") and (ai_docs or ctl.ai_filled):
            if ai_docs:
                ai_warnings.append(f"{len(ai_docs)} document(s) recognised by AI: {', '.join(ai_docs[:6])}")
            if ctl.ai_filled:
                ai_warnings.append(
                    "Values filled by AI: " + ", ".join(f"{k} = {v}" for k, v in ctl.ai_filled.items())
                )

        if bool(body.get("check_confirm", False)) and (issues or ai_warnings):
            req.send_json(
                {
                    "ok": False,
                    "code": "confirm_required",
                    "error": "Package has warnings requiring confirmation.",
                    "issues": issues,
                    "ai_warnings": ai_warnings,
                },
                status=409,
            )
            return {}

        vals = ctl.values()
        pkg_stem = ctl._package_name(vals)
        dest_raw = str(body.get("dest_path") or "").strip()
        out_folder_cfg = str(ctl.get("output_folder") or "").strip()
        if dest_raw:
            out = validate_safe_path(dest_raw)
            folder = out.parent
            folder.mkdir(parents=True, exist_ok=True)
        elif out_folder_cfg:
            base = Path(out_folder_cfg)
            folder = base / render_folder(ctl.get("output_subfolder") or "", {**vals, "name": vals["name"] or "package"})
            folder.mkdir(parents=True, exist_ok=True)
            out = folder / f"{pkg_stem}.pdf"
            if out.exists():
                n = 2
                while (folder / f"{out.stem} ({n}).pdf").exists():
                    n += 1
                out = folder / f"{out.stem} ({n}).pdf"
        else:
            out = ctx.staged_export_path(f"{pkg_stem}.pdf", subdir="exports")
            folder = out.parent

        opts = AssembleOptions(
            page_size=ctl.get("page_size"),
            bookmarks=ctl.get("bookmarks"),
            page_numbers=ctl.get("page_numbers"),
            watermark=ctl.get("watermark"),
            cover_pages=1 if ctl.get("cover") else 0,
            metadata={"title": pkg_stem, "author": vals["name"], "creator": "Utils Hub"},
            libreoffice_cmd=ctx.settings.get("ocr.libreoffice_cmd"),
        )
        pieces = [p for _e, p in pairs]
        names = [e for e, _p in pairs]
        level = ctl.get("compression")
        target = int(ctl.get("max_mb") * 1024 * 1024)
        report = ctl.report_text()
        missing = [t.name for t in ctl._missing()]
        rows = [(ctl._type(e.dtype).name if ctl._type(e.dtype) else e.name, e.worst()) for e in names]
        write_report = bool(ctl.get("write_report"))
        cover_vals = {**vals, "name": vals["name"] or "unnamed", "count": str(len(rows))}
        cover_cfg = dict(
            title=ctl.get("cover_title"),
            lines=list(ctl.get("cover_lines") or []),
            checklist=ctl.get("cover_checklist"),
            refs=ctl.get("cover_page_refs"),
            missing=ctl.get("cover_missing"),
        )
        parts_tpl = ctl.get("parts_folder") or ""
        parts_name = ctl.get("parts_name") or "{doctype}"
        part_jobs = [(i, rows[i][0], Path(e.path).stem, p) for i, (e, p) in enumerate(pairs)] if parts_tpl else []
        record = {
            **vals,
            "documents": "; ".join(r[0] for r in rows),
            "missing": "; ".join(missing),
            "failed_files": ctl._problems(),
        }

        def cover(doc, starts) -> None:
            if not opts.cover_pages or not len(doc):
                return
            draw_cover(doc[0], cover_vals, cover_cfg, rows, starts, missing)

        res = assemble(pieces, out, opts, before_save=cover)
        if level or target:
            res.size = compress_at_least(res.path, level, target)
        report_path = ""
        if write_report:
            rp = Path(str(res.path)[:-4] + "_report.txt")
            rp.write_text(report, encoding="utf-8")
            report_path = str(rp)
        part_paths: list[str] = []
        if part_jobs:
            base_parts = Path(out_folder_cfg) if out_folder_cfg else folder
            pdir = base_parts / render_folder(parts_tpl, {**vals, "name": vals["name"] or "package"})
            single = AssembleOptions(page_size=opts.page_size, bookmarks=False, libreoffice_cmd=opts.libreoffice_cmd)
            for i, doctype, stem, piece in part_jobs:
                fname = tidy_filename(render(parts_name, {**vals, "doctype": doctype, "file": stem, "n": str(i + 1)}))
                dest_part = resolve_target(pdir, fname or doctype, ".pdf", "number")
                pdir.mkdir(parents=True, exist_ok=True)
                assemble([piece], dest_part, single)
                part_paths.append(str(dest_part))

        ctl.last_output = res.path
        msg = f"Package saved: {Path(res.path).name} ({res.pages} pages, {res.size / 1024 / 1024:.1f} MB)"
        if res.skipped:
            msg += f" - skipped: {'; '.join(res.skipped)}"
        ctx.log(msg, "warn" if res.skipped else "ok", tool=ctl.id)
        append_csv_headless(
            ctx,
            str(ctl.get("append_file") or ""),
            [{**record, "package": res.path, "pages": res.pages}],
            timestamp=True,
            tool=ctl.id,
        )
        return {
            "path": res.path,
            "download_url": req.download_url(res.path),
            "pages": res.pages,
            "size": res.size,
            "skipped": list(res.skipped),
            "report_path": report_path,
            "report_download_url": req.download_url(report_path) if report_path else "",
            "parts": part_paths,
            "message": msg,
            "state": ctl.state(req=req),
        }

    def handle_report(_req: RequestContext) -> dict[str, Any]:
        return {"report": ctl.report_text()}

    def handle_candidate_info(req: RequestContext) -> dict[str, Any]:
        name = req.q("name", "").strip() or ctl.name_val.strip()
        sources = ctl.candidate_sheet_sources()
        if not sources:
            return {"configured": False, "hits": [], "errors": [], "sources_count": 0}
        if not name:
            raise ApiError(400, "Type the candidate's name first.")
        hits, errs = match_candidate_in_sources(sources, name=name, threshold=0.55, limit=10)
        return {
            "configured": True,
            "sources_count": len(sources),
            "hits": [
                {
                    "score": h.score,
                    "percent": int(round(h.score * 100)),
                    "row": h.row,
                    "candidate_name": h.candidate_name,
                    "matched_by": h.matched_by,
                    "matched_column": h.matched_column,
                    "source_path": h.source_path,
                    "source_label": h.source_label,
                    "sheet": h.sheet,
                    "fields": [[k, v] for k, v in h.fields],
                }
                for h in hits
            ],
            "errors": errs,
        }

    # ------------------------------------------------------------------ WhatsApp Import endpoints
    def handle_wa_open_zips(req: RequestContext) -> dict[str, Any]:
        paths, _body = extract_request_paths(req, allow_dirs=False, field_name="paths")
        if not paths:
            raise ApiError(400, "Provide at least one WhatsApp ZIP file.")
        errors = ctl.wa_open_zips([str(p) for p in paths])
        if errors and not ctl.wa_pkgs:
            raise ApiError(422, "\n".join(errors))
        return {"errors": errors, "wa": ctl.wa_state(req=req), "state": ctl.state(req=req)}

    def handle_wa_state(req: RequestContext) -> dict[str, Any]:
        return ctl.wa_state(preview_iid=req.q("preview_iid", ""), req=req)

    def handle_wa_select_chat(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        idx = int(body.get("index", 0))
        if not any(pk.index == idx for pk in ctl.wa_pkgs):
            raise ApiError(404, f"Chat index {idx} not found.")
        ctl.wa_cur_idx = idx
        ctl.wa_from_filter = "Everyone"
        return {"wa": ctl.wa_state(req=req)}

    def handle_wa_select_person(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if "from_filter" in body:
            ctl.wa_from_filter = str(body["from_filter"] or "Everyone")
        if "show_all" in body:
            ctl.wa_show_all = bool(body["show_all"])
        sender = str(body.get("sender") or "").strip()
        if sender:
            pkg = (
                next((pk for pk in ctl.wa_pkgs if pk.index == int(body["index"])), None)
                if body.get("index") is not None
                else ctl._wa_cur_pkg()
            )
            if pkg is None:
                raise ApiError(404, "No WhatsApp chat selected.")
            ctl.wa_person[pkg.index] = sender
            if bool(body.get("remember", True)):
                people = dict(ctx.settings.get("docpacker.wa_people", {}) or {})
                people[wa.chat_key(pkg.title, pkg.path.stem)] = sender
                ctx.settings.set("docpacker.wa_people", people)
        return {"wa": ctl.wa_state(req=req)}

    def handle_wa_date_order(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        order = str(body.get("order") or "auto").strip().lower()
        if order not in ("auto", "dmy", "mdy"):
            raise ApiError(400, "Date order must be 'auto', 'dmy', or 'mdy'.")
        ctl.wa_date_order = order
        for pk in ctl.wa_pkgs:
            try:
                pk.reparse(order)
            except wa.WaError as exc:
                raise ApiError(422, str(exc)) from exc
        return {"wa": ctl.wa_state(req=req)}

    def handle_wa_merge_pdfs(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        iids = [str(x) for x in (body.get("iids") or [])]
        chosen = [ctl.wa_items[i] for i in iids if i in ctl.wa_items and ctl.wa_items[i].importable and not ctl.wa_items[i].added]
        if len(chosen) < 2:
            raise ApiError(400, "Select two or more documents or photos to merge.")
        if len({it.pkg.index for it in chosen}) > 1:
            raise ApiError(400, "Only files of the same chat can be merged.")
        pkg = chosen[0].pkg
        tids = {it.type_id for it in chosen if it.use and it.type_id}
        tid = tids.pop() if len(tids) == 1 else None
        out_name = str(body.get("out_name") or "Merged documents").strip()
        try:
            merged, skipped = pkg.merge([it.f.name for it in chosen], out_name)
        except wa.WaError as exc:
            raise ApiError(422, str(exc)) from exc
        new_it = WaItem(pkg, merged, importable=True, use=True, type_id=tid)
        ctl.wa_items[new_it.iid] = new_it
        for it in chosen:
            it.use = False
            it.merged_into = merged.name
        return {"merged_iid": new_it.iid, "merged_name": merged.name, "skipped": skipped, "wa": ctl.wa_state(req=req)}

    def handle_wa_fill_person(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        done = ctl.wa_fill_person(replace=bool(body.get("replace", True)))
        ctl.recheck()
        return {"filled": done, "state": ctl.state(req=req), "wa": ctl.wa_state(req=req)}

    def handle_wa_apply_field(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        key = str(body.get("key") or "").strip()
        value = str(body.get("value") or "").strip()
        if not key:
            raise ApiError(400, "Field 'key' is required.")
        if key == "joining":
            d = wa.date_from_text(value)
            if d is None:
                raise ApiError(400, f"No date found in '{value[:80]}'.")
            value = d.isoformat()
        elif key == "phone":
            found = wa.find_phone([value]) or (wa.clean_phone(value) if wa.looks_like_phone(value) else "")
            if found:
                value = found
        if not ctl._set_field(key, value):
            raise ApiError(404, f"Unknown field '{key}'.")
        ctl.ai_filled.pop(key, None)
        ctl.wa_filled[key] = value
        ctl._prune_notes()
        ctl.recheck()
        return {"key": key, "value": value, "state": ctl.state(req=req)}

    def handle_wa_add_field(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        label = str(body.get("label") or "").strip()
        if not label:
            raise ApiError(400, "Field 'label' is required.")
        labels = ctl._custom_labels()
        if label not in labels:
            ctl.put("custom_fields", labels + [label])
        key = custom_keys(ctl._custom_labels()).get(label, "")
        if body.get("value") is not None and key:
            val = str(body.get("value") or "").strip()
            ctl._set_field(key, val)
            ctl.wa_filled[key] = val
            ctl._prune_notes()
        return {"key": key, "label": label, "state": ctl.state(req=req), "wa": ctl.wa_state(req=req)}

    def handle_wa_import(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        action = str(body.get("action") or "import").strip().lower()

        if action == "mark_all":
            for it in ctl.wa_items.values():
                if it.importable and not it.f.noise and not it.f.dup_of and not it.added:
                    it.use = True
            return {"wa": ctl.wa_state(req=req)}
        if action == "unmark_all":
            for it in ctl.wa_items.values():
                it.use = False
            return {"wa": ctl.wa_state(req=req)}
        if action == "use_suggestions":
            target_iids = set(body.get("iids") or [])
            targets = [ctl.wa_items[i] for i in target_iids if i in ctl.wa_items] if target_iids else [
                i for i in ctl.wa_items.values() if i.importable
            ]
            for it in targets:
                if it.suggest and it.importable:
                    it.use, it.type_id = True, it.suggest
            return {"wa": ctl.wa_state(req=req)}

        updates = body.get("updates")
        if isinstance(updates, list):
            for upd in updates:
                if not isinstance(upd, dict):
                    continue
                it = ctl.wa_items.get(str(upd.get("iid") or ""))
                if it is None:
                    continue
                if "use" in upd:
                    it.use = bool(upd["use"]) and it.importable
                if "type_id" in upd:
                    it.type_id = upd["type_id"] or None
                if "several" in upd:
                    it.several = bool(upd["several"]) and it.importable
                    if it.several:
                        it.use = True
            if action == "update_items":
                return {"wa": ctl.wa_state(req=req)}

        iids = body.get("iids")
        if iids is not None:
            chosen = [ctl.wa_items[str(i)] for i in iids if str(i) in ctl.wa_items and ctl.wa_items[str(i)].importable]
        elif body.get("only_selected"):
            iid = str(body.get("iid") or "")
            chosen = [ctl.wa_items[iid]] if iid in ctl.wa_items and ctl.wa_items[iid].importable else []
        else:
            chosen = [it for it in ctl.wa_items.values() if it.use and it.importable and not it.added]

        if not chosen:
            raise ApiError(400, "No marked or selected importable files to add.")

        extracted: list[tuple[str, str | None, bool, str]] = []
        presets: dict[str, str | None] = {}
        fresh: list[str] = []
        split_queue: list[str] = []
        for it in chosen:
            try:
                p_str = str(it.pkg.extract(it.f.name))
            except wa.WaError as exc:
                raise ApiError(422, str(exc)) from exc
            bits = [b for b in (it.f.sender, _fmt_when(it.f.when)) if b]
            src_note = ("from " + ", ".join(bits)) if bits else ""
            tid = it.type_id if it.use else None
            extracted.append((p_str, tid, it.several, src_note))
            ctl._wa_dirs.add(str(Path(p_str).parent))
            if tid:
                presets[p_str] = tid
            if it.several and p_str not in ctl._wa_split:
                ctl._wa_split.append(p_str)
                split_queue.append(p_str)
            if src_note:
                ctl._wa_sources[p_str] = src_note
            if p_str in ctl.entries:
                if tid:
                    e = ctl.entries[p_str]
                    e.auto, e.dtype, e.score = False, tid, 1.0
            else:
                fresh.append(p_str)
            it.added = True
            it.use = False
            ctl.wa_added_pkgs.add(it.pkg.index)

        if fresh:
            ctl.add_paths(fresh, presets=presets, wait=True)
        ctl.recheck()
        return {
            "imported": len(extracted),
            "split_keys": split_queue,
            "wa": ctl.wa_state(req=req),
            "state": ctl.state(req=req),
        }

    def handle_wa_close(req: RequestContext) -> dict[str, Any]:
        ctl.wa_close()
        return {"wa": ctl.wa_state(req=req), "state": ctl.state(req=req)}

    router.get("/api/tools/docpacker/state", handle_state)
    router.post("/api/tools/docpacker/add-paths", handle_add_paths)
    router.post("/api/tools/docpacker/process-folder", handle_process_folder)
    router.post("/api/tools/docpacker/clear", handle_clear)
    router.post("/api/tools/docpacker/recheck", handle_recheck)
    router.post("/api/tools/docpacker/autofill-cover", handle_autofill_cover)
    router.post("/api/tools/docpacker/candidate-fields", handle_candidate_fields)
    router.post("/api/tools/docpacker/date-parse", handle_date_parse)
    router.post("/api/tools/docpacker/entry/assign", handle_entry_assign)
    router.post("/api/tools/docpacker/entry/remove", handle_entry_remove)
    router.post("/api/tools/docpacker/entry/manual-check", handle_entry_manual_check)
    router.post("/api/tools/docpacker/entry/pages", handle_entry_pages)
    router.post("/api/tools/docpacker/entry/rotate", handle_entry_rotate)
    router.post("/api/tools/docpacker/entry/split-suggest", handle_entry_split_suggest)
    router.post("/api/tools/docpacker/entry/split", handle_entry_split)
    router.post("/api/tools/docpacker/entry/unsplit", handle_entry_unsplit)
    router.post("/api/tools/docpacker/build-package", handle_build_package)
    router.get("/api/tools/docpacker/report", handle_report)
    router.get("/api/tools/docpacker/candidate-info", handle_candidate_info)

    router.post("/api/tools/docpacker/wa/open-zips", handle_wa_open_zips)
    router.get("/api/tools/docpacker/wa/state", handle_wa_state)
    router.post("/api/tools/docpacker/wa/select-chat", handle_wa_select_chat)
    router.post("/api/tools/docpacker/wa/select-person", handle_wa_select_person)
    router.post("/api/tools/docpacker/wa/date-order", handle_wa_date_order)
    router.post("/api/tools/docpacker/wa/merge-pdfs", handle_wa_merge_pdfs)
    router.post("/api/tools/docpacker/wa/fill-person", handle_wa_fill_person)
    router.post("/api/tools/docpacker/wa/apply-field", handle_wa_apply_field)
    router.post("/api/tools/docpacker/wa/add-field", handle_wa_add_field)
    router.post("/api/tools/docpacker/wa/import", handle_wa_import)
    router.post("/api/tools/docpacker/wa/close", handle_wa_close)
