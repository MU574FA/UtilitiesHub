"""Tk-free CV Sorter controller & REST routes."""
from __future__ import annotations

import itertools
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from ...core import ocr
from ...core.badges import find_candidate_cvs
from ...core.candidate_lookup import SheetSource, match_candidate_in_sources, resolve_tool_sheet_sources
from ...core.cv_compare import CvSimilarity, StoredCvMatch, compare_cvs, sort_stored_matches
from ...core.fields import (
    ExtractContext,
    FieldEngine,
    FieldSpec,
    join_values,
    map_lookup,
    parse_specs,
    strip_leading_zero_phone,
)
from ...core.fileops import transfer
from ...core.fuzzy import name_score, prep_name
from ...core.history import HistoryLog
from ...core.pdfops import rotate_image_file, rotate_pdf_pages
from ...core.readers import ReadOptions, read_document, supported_extensions
from ...core.registry import NameRegistry
from ...core.settings import data_dir
from ...core.system import open_path
from ...core.templates import base_values, render, render_clipboard, render_filename, render_folder, render_link
from ...core.textutil import parse_ext_list, sanitize_filename
from ...core.watcher import FolderWatcher
from . import append_csv_headless, extract_request_paths

log = logging.getLogger(__name__)

DEFAULT_EXTS = "pdf, docx, doc, txt, jpg, jpeg, png"
_IDS = itertools.count(1)


def expand_paths(paths, extensions) -> list[Path]:
    exts = {e.lower() for e in extensions}
    out: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            out += sorted(
                f
                for f in p.rglob("*")
                if f.is_file() and f.suffix.lower() in exts and not f.name.startswith(("~$", "."))
            )
        elif p.is_file():
            out.append(p)
    return out


def whatsapp_search_url(phone: str, default_cc: str = "") -> str:
    s = re.sub(r"[^\d+]", "", phone or "")
    if not s:
        return ""
    digits = re.sub(r"\D", "", s)
    if s.startswith("+"):
        pass
    elif digits.startswith("00"):
        digits = digits[2:]
    else:
        digits = digits.lstrip("0")
        cc = re.sub(r"\D", "", default_cc or "")
        if cc and digits and not digits.startswith(cc) and len(digits) <= 10:
            digits = cc + digits
    return f"https://wa.me/{digits}" if 7 <= len(digits) <= 15 else ""


class CvItem:
    def __init__(
        self,
        path: Path,
        text: str = "",
        candidates: dict[str, list[str]] | None = None,
        *,
        status: str = "review",
        problems: list[str] | None = None,
        registry: str = "",
        saved_as: str = "",
        rotations: dict[int, int] | None = None,
        fix: dict | None = None,
        error: str = "",
        iid: str = "",
        auto: bool = False,
        ai_fields: list[str] | None = None,
        conflicts: dict[str, list[str]] | None = None,
        stored_matches: list[StoredCvMatch] | None = None,
        best_similarity: CvSimilarity | None = None,
    ) -> None:
        self.path = path
        self.text = text
        self.candidates = candidates or {}
        self.status = status
        self.problems = problems or []
        self.registry = registry
        self.saved_as = saved_as
        self.rotations = rotations or {}
        self.fix = fix
        self.error = error
        self.iid = iid
        self.auto = auto
        self.ai_fields = ai_fields or []
        self.conflicts = conflicts or {}
        self.stored_matches = stored_matches or []
        self.best_similarity = best_similarity


def _serialize_similarity(sim: CvSimilarity | None) -> dict[str, Any] | None:
    if sim is None:
        return None
    return {
        "overall": sim.overall,
        "overall_pct": sim.overall_pct,
        "text_score": sim.text_score,
        "text_pct": sim.text_pct,
        "visual_score": sim.visual_score,
        "visual_pct": sim.visual_pct,
        "identical_bytes": sim.identical_bytes,
        "reason": sim.reason,
        "label": sim.label,
    }


def _serialize_stored_match(m: StoredCvMatch) -> dict[str, Any]:
    return {
        "path": str(m.path),
        "name": m.path.name,
        "name_score": m.name_score,
        "name_pct": int(round(m.name_score * 100)),
        "similarity": _serialize_similarity(m.similarity),
    }


class CvSorterController:
    """Headless web controller for CV Sorter."""

    id = "cv_sorter"
    title = "CV Sorter"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.settings = ctx.settings
        self._lock = threading.RLock()
        self.items: dict[str, CvItem] = {}
        self._seen: set[str] = set()
        self.watcher: FolderWatcher | None = None
        self.history = HistoryLog(data_dir() / "cv_history.csv")
        self._registry: NameRegistry | None = None
        self._reg_key: tuple = ()
        self.counts = {"saved": 0, "skipped": 0, "auto": 0}
        self._unsub = self.settings.subscribe("cv_sorter.watch", lambda _k, v: self._watch_setting(v))

        pending = list(ctx.pending_files.pop("cv_sorter", []) or [])
        if pending:
            self.accept_files(pending)

    # ------------------------------------------------------------------ config helpers
    def get(self, key: str) -> Any:
        return self.settings.get(f"{self.id}.{key}")

    def put(self, key: str, value: Any) -> None:
        self.settings.set(f"{self.id}.{key}", value)

    def specs(self) -> list[FieldSpec]:
        specs = parse_specs(self.get("fields") or [])
        if self.settings.get_bool("cv_sorter.detect_nationality", True):
            if not any(s.key == "nationality" or s.kind == "nationality" for s in specs):
                specs.append(FieldSpec("nationality", "Nationality", "nationality", multiple=False))
        return specs

    def extensions(self) -> list[str]:
        exts = parse_ext_list(self.get("extensions")) or parse_ext_list(DEFAULT_EXTS)
        return [e for e in exts if e in supported_extensions()] or exts

    def registry(self) -> NameRegistry:
        s = self.settings
        key = (s.get("match.names_list_path"), s.get_int("match.name_match_threshold", 85))
        if self._registry is None or key != self._reg_key:
            self._registry, self._reg_key = NameRegistry(key[0], key[1] / 100), key
        return self._registry

    def get_registry_auto(self) -> bool:
        return self.settings.get_bool("match.names_auto_add", True) and self.registry().enabled

    def candidate_sheet_sources(self) -> list[SheetSource]:
        return resolve_tool_sheet_sources(
            self.settings,
            "cv_sorter",
            col_key="info_name_column",
            own_label="CV Sorter sheet",
            fallback_chain=(
                ("docpacker", "info_name_column", "DocPacker sheet"),
                ("candidate_lookup", "info_name_column", "Candidate Lookup sheet"),
                ("visa", "info_name_column", "Visa Tracker sheet"),
                ("badge_extractor", "info_search_column", "Badge Extractor sheet"),
            ),
        )

    def dest(self, fields: dict[str, list[str]] | None = None) -> Path | None:
        d = self.get("dest_folder")
        if d:
            if re.search(r"\{[A-Za-z_]\w*", d) and fields is not None:
                vals = base_values(fields)
                from ...core.templates import FILTERS

                def _safe_seg(m: re.Match) -> str:
                    key = m.group(1)
                    filters = [f.strip() for f in m.group(2).split("|") if f.strip()]
                    text = str(vals.get(key, ""))
                    for fn_name in filters:
                        fn = FILTERS.get(fn_name)
                        if fn:
                            text = fn(text)
                    return sanitize_filename(text) if text else ""

                ph = re.compile(r"\{\s*([A-Za-z_][\w]*)\s*((?:\|\s*[A-Za-z0-9_]+\s*)*)\}")
                resolved = ph.sub(_safe_seg, d)
                resolved = re.sub(r"[/\\]{2,}", "/", resolved).rstrip("/\\")
                return Path(resolved) if resolved else None
            return Path(d)
        w = self.get("watch_folder")
        return Path(w) / "Sorted" if w else None

    def in_dest(self, p: Path) -> bool:
        d = (self.get("dest_folder") or "").strip()
        if d:
            fixed = re.split(r"\{", d, maxsplit=1)[0]
            if "{" in d:
                fixed = re.sub(r"[^/\\]*$", "", fixed)
            guard = Path(fixed) if fixed.strip() else None
        else:
            w = self.get("watch_folder")
            guard = Path(w) / "Sorted" if w else None
        if guard is None:
            return False
        try:
            g, f = guard.resolve(), p.resolve()
            w = Path(self.get("watch_folder") or "").resolve() if self.get("watch_folder") else None
        except OSError:
            return False
        if w is not None and g == w:
            return f.parent != g and g in f.parents
        return g in f.parents

    def stem_for(self, item: CvItem, fields: dict[str, list[str]]) -> str:
        return render_filename(
            self.get("name_template") or "{name}", fields, item.path, fallback=item.path.stem
        )

    def stored_cv_folders(self) -> list[Path]:
        candidates: list[Path] = []
        raw_dest = str(self.get("dest_folder") or "").strip()
        if raw_dest:
            fixed = re.split(r"\{", raw_dest, maxsplit=1)[0]
            if "{" in raw_dest:
                fixed = re.sub(r"[^/\\]*$", "", fixed)
            if fixed.strip():
                candidates.append(Path(fixed.strip()))
        else:
            watch = str(self.get("watch_folder") or "").strip()
            if watch:
                candidates.append(Path(watch) / "Sorted")
        badge_cv = str(self.settings.get("badge_extractor.cv_folder", "") or "").strip()
        if badge_cv:
            candidates.append(Path(badge_cv))
        out: list[Path] = []
        seen: set[Path] = set()
        for folder in candidates:
            try:
                resolved = folder.resolve()
            except OSError:
                continue
            if folder.is_dir() and resolved not in seen:
                seen.add(resolved)
                out.append(folder)
        return out

    def find_stored_cvs(
        self, names: list[str], exclude: Path | None = None, threshold: float = 0.65, limit: int = 10
    ) -> list[tuple[float, Path]]:
        queries = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
        if not queries:
            return []
        try:
            excl_resolved = exclude.resolve() if exclude is not None else None
        except OSError:
            excl_resolved = None

        best_by_path: dict[Path, tuple[float, Path]] = {}

        def _record(score: float, path: Path) -> None:
            try:
                resolved = path.resolve()
            except OSError:
                return
            if (excl_resolved is not None and resolved == excl_resolved) or not path.is_file():
                return
            prev = best_by_path.get(resolved)
            if prev is None or score > prev[0]:
                best_by_path[resolved] = (score, path)

        prepared_queries = [prep_name(q) for q in queries]
        for entry in reversed(self.ctx.journal.entries(self.id)):
            if entry.undone or entry.action not in ("move", "copy", "rename"):
                continue
            dest = Path(entry.dest)
            if not dest.is_file():
                continue
            best = 0.0
            for cand in (entry.note, dest.stem):
                if not cand:
                    continue
                cp = prep_name(cand)
                if not cp.s:
                    continue
                for qp in prepared_queries:
                    best = max(best, name_score(qp, cp))
            if best >= threshold:
                _record(best, dest)

        for folder in self.stored_cv_folders():
            for score, path in find_candidate_cvs(
                folder,
                matched_name=queries[0],
                extra_names=queries[1:],
                threshold=threshold,
                limit=limit,
            ):
                _record(score, path)

        hits = sorted(best_by_path.values(), key=lambda it: (-it[0], it[1].name.casefold()))
        return hits[: max(1, limit)]

    def find_and_compare_stored_cvs(
        self,
        names: list[str],
        item_path: Path,
        item_text: str = "",
        *,
        compute_similarity: bool = True,
        ocr_cfg: ocr.OcrConfig | None = None,
        limit: int = 10,
    ) -> list[StoredCvMatch]:
        hits = self.find_stored_cvs(names, exclude=item_path, limit=limit)
        matches = [StoredCvMatch(path=p, name_score=score) for score, p in hits]
        if compute_similarity and matches:
            for m in matches:
                m.similarity = compare_cvs(item_path, m.path, new_text=item_text, ocr_cfg=ocr_cfg)
            matches = sort_stored_matches(matches)
        return matches

    # ------------------------------------------------------------------ pipeline
    @staticmethod
    def _format_match_problem(it: CvItem, chk=None) -> str:
        sim_suffix = (
            f" ({it.best_similarity.overall_pct}% similar)"
            if (it.best_similarity and it.best_similarity.overall_pct is not None)
            else ""
        )
        if chk is not None and chk.status in ("exact", "similar"):
            return (
                f"name {'already listed' if chk.status == 'exact' else 'similar to ' + chk.matches[0].name}"
                f"{sim_suffix}"
            )
        if it.stored_matches:
            return f"old CV found: {it.stored_matches[0].path.name}{sim_suffix}"
        return ""

    def update_item_stored_matches(self, it: CvItem, matches: list[StoredCvMatch], name: str | None = None) -> None:
        it.stored_matches = list(matches)
        it.best_similarity = matches[0].similarity if matches else None
        effective_name = name if name is not None else (it.candidates.get("name") or [""])[0]
        chk = self.registry().check(effective_name) if (effective_name and self.registry().enabled) else None
        it.registry = chk.status if chk else ""
        new_prob = self._format_match_problem(it, chk)
        filtered = [
            prob
            for prob in it.problems
            if not prob.startswith(("name already listed", "name similar to ", "old CV found:"))
        ]
        if new_prob:
            filtered.append(new_prob)
        it.problems = filtered

    def _problems(self, it: CvItem, missing: list[str]) -> None:
        it.problems = []
        if it.error:
            it.problems.append(it.error)
        if not it.text.strip():
            it.problems.append("no text found")
        if missing:
            it.problems.append("missing: " + ", ".join(missing))
        if it.ai_fields and self.settings.get_bool("ai.review_filled", True):
            it.problems.append("AI-filled, please check: " + ", ".join(it.ai_fields))
        if it.conflicts:
            it.problems.append("Rules and AI disagree on: " + ", ".join(it.conflicts))
        name = (it.candidates.get("name") or [""])[0]
        chk = self.registry().check(name) if (name and self.registry().enabled) else None
        it.registry = chk.status if chk else ""
        prob = self._format_match_problem(it, chk)
        if prob:
            it.problems.append(prob)

    def _process_one_sync(self, path: Path) -> CvItem:
        s = self.settings
        cfg = ocr.OcrConfig.from_settings(s)
        opts = ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
        specs = self.specs()
        extract_ctx = ExtractContext.from_settings(s)
        reg = self.registry()

        info_ = read_document(path, cfg, opts)
        engine = FieldEngine(specs, extract_ctx)
        result = engine.extract_detailed(info_.text, path) if info_.text.strip() else None
        values = result.values if result else {}
        cand_name = (values.get("name") or [""])[0]
        reg_names: list[str] = []
        if cand_name and reg.enabled:
            chk = reg.check(cand_name)
            if chk.status in ("exact", "similar"):
                reg_names = [m.name for m in chk.matches[:3]]
        queries = list(dict.fromkeys([*reg_names, *([cand_name] if cand_name else [])]))
        stored_matches = (
            self.find_and_compare_stored_cvs(queries, path, info_.text, compute_similarity=True, ocr_cfg=cfg)
            if queries
            else []
        )

        it = CvItem(
            path,
            info_.text,
            values,
            fix=info_.fix or None,
            error=info_.error,
            stored_matches=stored_matches,
            best_similarity=(stored_matches[0].similarity if stored_matches else None),
        )
        if result is not None:
            label = {sp.key: sp.label for sp in engine.specs}
            it.ai_fields = [label.get(k, k) for k in result.ai_keys()]
            it.conflicts = {label.get(k, k): v for k, v in result.conflicts.items()}
            for err in result.errors:
                self.ctx.log(f"{path.name}: AI - {err} (the Rules result was used where possible)", "warn", tool=self.id)

        self._problems(it, [s_.label for s_ in engine.missing(values)])
        with self._lock:
            it.iid = str(next(_IDS))
            self.items[it.iid] = it

        mode = self.get("auto_mode")
        if (mode == "always" and it.text.strip()) or (mode == "clean" and not it.problems):
            fields = {k: v[:1] for k, v in it.candidates.items() if v}
            it.auto = True
            ok, _err, _clip = self.save_item(it, fields, quiet=True)
            if ok:
                self.counts["auto"] += 1
                return it

        self.ctx.log(f"{it.path.name}: needs review ({'; '.join(it.problems) or 'review mode'})", "warn", tool=self.id)
        return it

    def submit(self, path: Path | str, force: bool = False, *, wait: bool = False) -> CvItem | None:
        p = Path(path)
        key = str(p.resolve()) if p.exists() else str(p)
        with self._lock:
            if not force and key in self._seen:
                return None
            self._seen.add(key)

        done_ev = threading.Event()
        holder: dict[str, Any] = {"item": None, "error": ""}

        def work(_job):
            return self._process_one_sync(p)

        def done(it: CvItem) -> None:
            holder["item"] = it
            self.ctx.events.publish(
                "tool_update",
                {"tool": self.id, "event": "item_ready", "payload": {"iid": it.iid, "status": it.status}},
            )
            done_ev.set()

        def fail(msg: str) -> None:
            it = CvItem(p, status="error", error=str(msg))
            with self._lock:
                it.iid = str(next(_IDS))
                self.items[it.iid] = it
            holder["item"] = it
            holder["error"] = str(msg)
            self.ctx.log(f"{p.name}: {msg}", "error", tool=self.id)
            self.ctx.events.publish(
                "tool_update",
                {"tool": self.id, "event": "item_error", "payload": {"iid": it.iid, "error": str(msg)}},
            )
            done_ev.set()

        self.ctx.jobs.submit(work, f"Reading {p.name}", self.id, done, fail, serial_key=self.id)
        if wait:
            done_ev.wait(timeout=120.0)
            return holder["item"]
        return None

    # ------------------------------------------------------------------ field normalization & templates
    def normalize_fields(self, raw_fields: dict[str, Any]) -> dict[str, list[str]]:
        specs = [s for s in self.specs() if s.enabled]
        out: dict[str, list[str]] = {}
        thr = min(1.0, max(0.5, self.settings.get_int("match.fuzzy_threshold", 80) / 100))

        for s in specs:
            raw = raw_fields.get(s.key)
            if isinstance(raw, list):
                vals = [str(x).strip() for x in raw if str(x).strip()]
            else:
                v = str(raw or "").strip()
                sep = s.join.strip()
                multi = s.multiple and s.kind in ("keywords", "regex", "label", "builtin") and sep and sep in v
                vals = ([x.strip() for x in v.split(sep) if x.strip()] if multi else [v]) if v else []
            if s.kind == "phone" or s.key == "phone":
                vals = [p for p in (strip_leading_zero_phone(x) for x in vals) if p]
            out[s.key] = vals

        for s in specs:
            if s.kind == "map" and not out.get(s.key):
                src_key = s.source or "job_title"
                src_vals = out.get(src_key) or []
                if src_vals:
                    out[s.key] = map_lookup(s, [src_vals[0]], thr)
        return out

    def _build_csv_record(
        self, it: CvItem, target: Path, sub: Path, fields: dict[str, list[str]], default_row: dict
    ) -> dict:
        columns_spec = self.get("csv_columns")
        if not columns_spec:
            return {"original_file": it.path.name, "saved_as": target.name, "folder": str(sub), **default_row}

        vals = base_values(fields, it.path, filename=target.name)
        vals["original_file"] = it.path.name
        vals["saved_as"] = target.name
        vals["folder"] = str(sub)
        vals["auto"] = "yes" if it.auto else ""
        vals["status"] = it.status
        vals["timestamp"] = datetime.now().isoformat(timespec="seconds")

        record = {}
        for col in columns_spec:
            if not col.get("enabled", True):
                continue
            header = str(col.get("header", "")).strip()
            if not header:
                continue
            tmpl = str(col.get("value", "")).strip()
            if not ("{" in tmpl and "}" in tmpl) and tmpl in vals:
                val = vals[tmpl]
            else:
                try:
                    val = render(tmpl, vals)
                except Exception:
                    val = vals.get(tmpl, "")
            record[header] = val

        return record if record else {
            "original_file": it.path.name,
            "saved_as": target.name,
            "folder": str(sub),
            **default_row,
        }

    def save_item(
        self,
        it: CvItem,
        fields: dict[str, list[str]],
        *,
        quiet: bool = False,
        conflict_override: str | None = None,
        copy_format: str | None = None,
    ) -> tuple[bool, str, str]:
        dest = self.dest(fields)
        if dest is None:
            msg = "Choose a folder to watch or a destination folder first."
            if quiet:
                self.ctx.log(f"{it.path.name}: {msg}", "warn", tool=self.id)
            return False, msg, ""
        try:
            stem = self.stem_for(it, fields)
            sub = render_folder(self.get("folder_template") or "", base_values(fields, it.path))
            conflict = conflict_override or self.get("conflict")
            target = transfer(
                it.path,
                dest / sub,
                stem,
                self.get("action"),
                conflict,
                self.ctx.journal,
                self.id,
                note=(fields.get("name") or [""])[0],
            )
            if target is not None and it.rotations:
                try:
                    if target.suffix.lower() == ".pdf":
                        rotate_pdf_pages(target, it.rotations, target)
                    elif it.rotations.get(0):
                        rotate_image_file(target, it.rotations[0])
                except Exception as exc:
                    self.ctx.log(
                        f"{target.name}: filed, but the page rotation could not be applied - {exc}",
                        "warn",
                        tool=self.id,
                    )
        except Exception as exc:
            self.ctx.log(f"{it.path.name}: could not save - {exc}", "error", tool=self.id)
            return False, str(exc), ""

        clipboard_text = ""
        if target is None:
            it.status, it.saved_as = "skipped", ""
            self.ctx.log(f"{it.path.name}: skipped (name already exists)", "warn", tool=self.id)
        else:
            it.status, it.saved_as = "saved", target.name
            for k, v in fields.items():
                if v:
                    it.candidates[k] = list(v)
            row = {k: ", ".join(v) for k, v in fields.items()}
            row["auto"] = "yes" if it.auto else ""
            self.history.append(row, "saved", it.path.name, target.name)
            csv_record = self._build_csv_record(it, target, sub, fields, row)
            use_ts = self.get("csv_include_timestamp") if self.get("csv_columns") else True
            append_csv_headless(
                self.ctx,
                str(self.get("append_file") or ""),
                [csv_record],
                timestamp=bool(use_ts),
                tool=self.id,
            )
            name = (fields.get("name") or [""])[0]
            if name and self.get_registry_auto():
                self.registry().add(name)
            fmt = copy_format if copy_format is not None else (self.get("copy_format") or "")
            rec = next((r for r in (self.get("clipboard") or []) if r.get("name") == fmt), None) if fmt else None
            if rec and not it.auto:
                clipboard_text = render_clipboard(rec["template"], fields, it.path, stem)
            self.counts["saved"] += 1
            self.ctx.log(f"{it.path.name} → {target.name}", "ok", tool=self.id)

        self.ctx.events.publish(
            "tool_update",
            {"tool": self.id, "event": "item_saved", "payload": {"iid": it.iid, "status": it.status}},
        )
        return True, "", clipboard_text

    def skip_item(self, it: CvItem) -> None:
        it.status = "skipped"
        d = self.get("skip_folder")
        if d:
            try:
                transfer(it.path, Path(d), None, "move", "number", self.ctx.journal, self.id, "skipped")
            except Exception as exc:
                self.ctx.log(f"{it.path.name}: {exc}", "error", tool=self.id)
        self.counts["skipped"] += 1
        self.ctx.events.publish(
            "tool_update",
            {"tool": self.id, "event": "item_skipped", "payload": {"iid": it.iid}},
        )

    def undo_last(self) -> tuple[bool, str]:
        entry = self.ctx.journal.last_undoable(self.id)
        if not entry:
            return False, "Nothing to undo."
        ok, why = self.ctx.journal.can_undo(entry)
        if not ok:
            return False, why
        msg = self.ctx.journal.undo(entry)
        with self._lock:
            for it in self.items.values():
                if it.saved_as and it.saved_as == Path(entry.dest).name:
                    it.status, it.saved_as = "review", ""
                    it.path = Path(entry.src)
                    self._seen.discard(str(it.path))
        self.ctx.log(f"Undone: {msg}", "info", tool=self.id)
        self.ctx.events.publish("tool_update", {"tool": self.id, "event": "undone", "payload": {"message": msg}})
        return True, msg

    # ------------------------------------------------------------------ automation & shell hooks
    def can_automate(self) -> bool:
        wf = self.get("watch_folder")
        return bool(self.get("watch") and wf and Path(wf).is_dir())

    def auto_running(self) -> bool:
        return self.watcher is not None

    def start_auto(self) -> None:
        if self.watcher or not self.get("watch_folder"):
            return
        folder = Path(self.get("watch_folder"))
        if not folder.is_dir():
            self.ctx.log("Watch folder does not exist", "error", tool=self.id)
            return

        def on_file(p: Path) -> None:
            if self.in_dest(p):
                return
            self.ctx.bridge.call(self.submit, p)

        self.watcher = FolderWatcher(
            folder,
            self.extensions(),
            self.settings.get_float("auto.stable_seconds", 1.5),
            on_file,
            self.get("process_existing"),
            self.get("recursive"),
        )
        self.watcher.start()
        self.ctx.log(f"Watching {folder}", "info", tool=self.id)

    def stop_auto(self) -> None:
        if self.watcher:
            self.watcher.stop()
            self.watcher = None
            self.ctx.log("Stopped watching", "info", tool=self.id)

    def _watch_setting(self, value: Any) -> None:
        if value and not self.watcher:
            self.start_auto()
        elif not value and self.watcher:
            self.stop_auto()

    def auto_summary(self) -> str:
        pend = sum(1 for i in self.items.values() if i.status == "review")
        return f"{self.counts['saved']} saved, {pend} to review"

    def stats(self) -> dict[str, Any]:
        pend = sum(1 for i in self.items.values() if i.status == "review")
        return {"Saved": self.counts["saved"], "To review": pend, "Auto-confirmed": self.counts["auto"]}

    def badge(self) -> str:
        pend = sum(1 for i in self.items.values() if i.status == "review")
        return str(pend) if pend else ""

    def accept_files(self, paths: list[str], select_id: str = "") -> list[CvItem]:
        files = expand_paths(paths, self.extensions())
        items: list[CvItem] = []
        for f in files:
            it = self.submit(f, wait=True)
            if it is not None:
                items.append(it)
        return items

    def on_close(self) -> None:
        self.stop_auto()
        try:
            self._unsub()
        except Exception:
            pass

    def commands(self) -> list[dict[str, Any]]:
        t = self.title
        return [
            {"id": "cv.watch", "title": f"{t}: start / stop watching", "group": t, "keywords": "watch", "shortcut": ""},
            {"id": "cv.undo", "title": f"{t}: undo last filing", "group": t, "keywords": "undo", "shortcut": ""},
        ]

    def run_command(self, cmd_id: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if cmd_id == "cv.watch":
            new_val = not self.auto_running()
            self.put("watch", new_val)
            return {"watch": new_val, "auto_running": self.auto_running()}
        if cmd_id == "cv.undo":
            ok, msg = self.undo_last()
            return {"undone": ok, "message": msg}
        return None

    # ------------------------------------------------------------------ serialization
    def serialize_summary_item(self, it: CvItem) -> dict[str, Any]:
        name = (it.candidates.get("name") or [""])[0]
        nationality = (it.candidates.get("nationality") or [""])[0]
        notes = f"→ {it.saved_as}" if it.saved_as else "; ".join(it.problems)
        return {
            "iid": it.iid,
            "path": str(it.path),
            "filename": it.path.name,
            "folder": str(it.path.parent),
            "name": name,
            "nationality": nationality,
            "status": it.status,
            "display_status": "auto-saved" if it.auto and it.status == "saved" else it.status,
            "notes": notes,
            "saved_as": it.saved_as,
            "problems": list(it.problems),
            "registry": it.registry,
            "auto": it.auto,
            "ai_fields": list(it.ai_fields),
            "conflicts": dict(it.conflicts),
            "rotations": {str(k): v for k, v in it.rotations.items()},
            "stored_matches_count": len(it.stored_matches),
            "best_similarity_pct": it.best_similarity.overall_pct if it.best_similarity else None,
            "error": it.error,
        }

    def serialize_detail_item(self, it: CvItem) -> dict[str, Any]:
        specs = [s for s in self.specs() if s.enabled]
        fields_current: dict[str, str] = {}
        for s in specs:
            raw_vals = list(it.candidates.get(s.key, []))
            if s.kind == "phone" or s.key == "phone":
                raw_vals = [p for p in (strip_leading_zero_phone(str(v)) for v in raw_vals) if p]
            fields_current[s.key] = join_values(raw_vals, s)
        # Ensure mapped fields populate if source exists
        thr = min(1.0, max(0.5, self.settings.get_int("match.fuzzy_threshold", 80) / 100))
        for s in specs:
            if s.kind == "map" and not fields_current.get(s.key):
                src_val = fields_current.get(s.source or "job_title", "")
                if src_val:
                    fields_current[s.key] = join_values(map_lookup(s, [src_val], thr), s)

        norm_fields = self.normalize_fields(fields_current)
        stem = self.stem_for(it, norm_fields)
        preview_dest_name = f"{stem}{it.path.suffix.lower()}"
        missing_required = [
            s.label for s in specs if s.level == "required" and s.searched and not norm_fields.get(s.key)
        ]

        name = (norm_fields.get("name") or [""])[0]
        chk = self.registry().check(name) if name else None
        reg_check = (
            {
                "enabled": self.registry().enabled,
                "status": chk.status,
                "matches": [{"name": m.name, "score": m.score, "pct": int(round(m.score * 100))} for m in chk.matches[:5]],
            }
            if chk
            else {"enabled": self.registry().enabled, "status": "", "matches": []}
        )

        clip_fmts = list(self.get("clipboard") or [])
        link_tpls = list(self.get("links") or [])
        rendered_clip = {
            r["name"]: render_clipboard(r["template"], norm_fields, it.path, stem)
            for r in clip_fmts
            if isinstance(r, dict) and r.get("name")
        }
        rendered_links = {
            r["name"]: render_link(r["template"], norm_fields, it.path, stem + it.path.suffix)
            for r in link_tpls
            if isinstance(r, dict) and r.get("name")
        }

        return {
            **self.serialize_summary_item(it),
            "text": it.text,
            "fix": it.fix,
            "specs": [
                {
                    "key": s.key,
                    "label": s.label,
                    "kind": s.kind,
                    "level": s.level,
                    "multiple": s.multiple,
                    "join": s.join,
                    "searched": s.searched,
                    "note": s.note,
                    "source": s.source,
                }
                for s in specs
            ],
            "candidates": dict(it.candidates),
            "fields_current": fields_current,
            "registry_check": reg_check,
            "stored_matches": [_serialize_stored_match(m) for m in it.stored_matches],
            "clipboard_formats": clip_fmts,
            "link_templates": link_tpls,
            "rendered_clipboard": rendered_clip,
            "rendered_links": rendered_links,
            "preview_dest_name": preview_dest_name,
            "missing_required": missing_required,
        }

    def state(self) -> dict[str, Any]:
        with self._lock:
            items_out = [self.serialize_summary_item(it) for it in self.items.values()]
        pend = sum(1 for it in items_out if it["status"] == "review")
        nationalities = sorted({it["nationality"] for it in items_out if it.get("nationality")}, key=str.lower)
        last_undo = self.ctx.journal.last_undoable(self.id)
        return {
            "watch_folder": str(self.get("watch_folder") or ""),
            "dest_folder": str(self.get("dest_folder") or ""),
            "extensions": str(self.get("extensions") or DEFAULT_EXTS),
            "watch": bool(self.get("watch")),
            "auto_running": self.auto_running(),
            "can_automate": self.can_automate(),
            "auto_mode": str(self.get("auto_mode") or "clean"),
            "detect_nationality": bool(self.settings.get_bool("cv_sorter.detect_nationality", True)),
            "copy_format": str(self.get("copy_format") or ""),
            "append_file": str(self.get("append_file") or ""),
            "preview_position": str(self.get("preview_position") or "right"),
            "counts": {**self.counts, "review": pend},
            "stats": self.stats(),
            "nationalities": nationalities,
            "clipboard_formats": list(self.get("clipboard") or []),
            "link_templates": list(self.get("links") or []),
            "items": items_out,
            "can_undo": last_undo.note if last_undo else "",
        }


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    ctl = CvSorterController(ctx)
    ctx.register_controller("cv_sorter", ctl)

    def _get_item(iid: str) -> CvItem:
        it = ctl.items.get(iid)
        if it is None:
            raise ApiError(404, f"CV item '{iid}' not found.")
        return it

    def handle_state(_req: RequestContext) -> dict[str, Any]:
        return ctl.state()

    def handle_add_files(req: RequestContext) -> dict[str, Any]:
        paths, body = extract_request_paths(req, allow_dirs=True)
        if not paths:
            raise ApiError(400, "No files or folders provided.")
        files = expand_paths(paths, ctl.extensions())
        if not files:
            raise ApiError(400, "No supported CV files found.")
        wait = not bool(body.get("async", False))
        added_items = []
        for f in files:
            it = ctl.submit(f, force=bool(body.get("force", False)), wait=wait)
            if it is not None:
                added_items.append(ctl.serialize_summary_item(it))
        return {"queued": len(files), "items": added_items, "state": ctl.state()}

    def handle_process_folder(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        folder_raw = str(body.get("folder") or ctl.get("watch_folder") or "").strip()
        if not folder_raw or not Path(folder_raw).is_dir():
            raise ApiError(400, "Choose a valid watch/source folder first.")
        folder = Path(folder_raw)
        files = (
            expand_paths([folder], ctl.extensions())
            if ctl.get("recursive")
            else [
                f
                for f in sorted(folder.iterdir())
                if f.is_file() and f.suffix.lower() in ctl.extensions() and not f.name.startswith(("~$", "."))
            ]
        )
        files = [f for f in files if not ctl.in_dest(f)]
        wait = not bool(body.get("async", False))
        added_items = []
        for f in files:
            it = ctl.submit(f, wait=wait)
            if it is not None:
                added_items.append(ctl.serialize_summary_item(it))
        ctx.log(f"Queued {len(files)} file(s)", "info", tool=ctl.id)
        return {"queued": len(files), "items": added_items, "state": ctl.state()}

    def handle_watch_toggle(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if "enabled" in body:
            want = bool(body["enabled"])
        else:
            want = not ctl.auto_running()
        ctl.put("watch", want)
        return {
            "watch": bool(ctl.get("watch")),
            "auto_running": ctl.auto_running(),
            "can_automate": ctl.can_automate(),
        }

    def handle_reread(req: RequestContext) -> dict[str, Any]:
        iid = req.params["iid"]
        old = _get_item(iid)
        path = old.path
        ctl.items.pop(iid, None)
        wait = not req.q_bool("async", False)
        new_it = ctl.submit(path, force=True, wait=wait)
        return {
            "old_iid": iid,
            "item": ctl.serialize_detail_item(new_it) if new_it else None,
            "state": ctl.state(),
        }

    def handle_remove(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        iids = body.get("iids") or body.get("ids") or ([body["iid"]] if body.get("iid") else [])
        removed = 0
        for iid in [str(x) for x in iids]:
            if ctl.items.pop(iid, None) is not None:
                removed += 1
        return {"removed": removed, "state": ctl.state()}

    def handle_get_item(req: RequestContext) -> dict[str, Any]:
        it = _get_item(req.params["iid"])
        return {"item": ctl.serialize_detail_item(it)}

    def handle_compare(req: RequestContext) -> dict[str, Any]:
        it = _get_item(req.params["iid"])
        body = req.json_body()
        name = str(body.get("name") or "").strip()
        if not name:
            name = (it.candidates.get("name") or [""])[0]

        chk = ctl.registry().check(name) if name else None
        reg_matches = [m.name for m in chk.matches[:3]] if (chk and chk.status in ("exact", "similar")) else []
        queries = list(dict.fromkeys([*reg_matches, *([name] if name else [])]))

        if queries:
            ocr_cfg = ocr.OcrConfig.from_settings(ctx.settings)
            matches = ctl.find_and_compare_stored_cvs(
                queries, it.path, it.text, compute_similarity=True, ocr_cfg=ocr_cfg
            )
            ctl.update_item_stored_matches(it, matches, name=name)
        else:
            matches = []
            ctl.update_item_stored_matches(it, [], name="")

        return {
            "registry_check": {
                "enabled": ctl.registry().enabled,
                "status": chk.status if chk else "",
                "matches": [
                    {"name": m.name, "score": m.score, "pct": int(round(m.score * 100))}
                    for m in (chk.matches[:5] if chk else [])
                ],
            },
            "stored_matches": [_serialize_stored_match(m) for m in matches],
            "stored_folders": [str(p) for p in ctl.stored_cv_folders()],
            "item": ctl.serialize_detail_item(it),
        }

    def handle_render_copy(req: RequestContext) -> dict[str, Any]:
        it = _get_item(req.params["iid"])
        body = req.json_body()
        raw_fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}
        norm_fields = ctl.normalize_fields(raw_fields)
        stem = ctl.stem_for(it, norm_fields)
        specs = [s for s in ctl.specs() if s.enabled]
        mapped_fields = {
            s.key: join_values(norm_fields.get(s.key, []), s)
            for s in specs
        }
        missing_required = [
            s.label for s in specs if s.level == "required" and s.searched and not norm_fields.get(s.key)
        ]

        clip_fmts = list(ctl.get("clipboard") or [])
        link_tpls = list(ctl.get("links") or [])
        rendered_clip = {
            r["name"]: render_clipboard(r["template"], norm_fields, it.path, stem)
            for r in clip_fmts
            if isinstance(r, dict) and r.get("name")
        }
        rendered_links = {
            r["name"]: render_link(r["template"], norm_fields, it.path, stem + it.path.suffix)
            for r in link_tpls
            if isinstance(r, dict) and r.get("name")
        }

        text = ""
        fmt_name = str(body.get("format_name") or "").strip()
        is_link = bool(body.get("is_link", False))
        if fmt_name:
            text = (rendered_links if is_link else rendered_clip).get(fmt_name, "")

        return {
            "text": text,
            "fields": mapped_fields,
            "preview_dest_name": f"{stem}{it.path.suffix.lower()}",
            "missing_required": missing_required,
            "rendered_clipboard": rendered_clip,
            "rendered_links": rendered_links,
        }

    def handle_save(req: RequestContext) -> dict[str, Any]:
        it = _get_item(req.params["iid"])
        body = req.json_body()
        raw_fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}
        norm_fields = ctl.normalize_fields(raw_fields)

        if "rotations" in body and isinstance(body["rotations"], dict):
            it.rotations = {
                int(k): int(v) % 360 for k, v in body["rotations"].items() if int(v) % 360
            }

        conflict_override = body.get("conflict_override")
        if conflict_override is not None:
            conflict_override = str(conflict_override).strip() or None

        copy_format = body.get("copy_format")
        if copy_format is not None:
            copy_format = str(copy_format)

        ok, err, clipboard_text = ctl.save_item(
            it,
            norm_fields,
            quiet=False,
            conflict_override=conflict_override,
            copy_format=copy_format,
        )
        if not ok:
            raise ApiError(400, err or "Could not save CV.")
        return {
            "saved": it.status == "saved",
            "status": it.status,
            "saved_as": it.saved_as,
            "clipboard_text": clipboard_text,
            "item": ctl.serialize_detail_item(it),
            "state": ctl.state(),
        }

    def handle_skip(req: RequestContext) -> dict[str, Any]:
        it = _get_item(req.params["iid"])
        ctl.skip_item(it)
        return {"item": ctl.serialize_detail_item(it), "state": ctl.state()}

    def handle_accept_clean(_req: RequestContext) -> dict[str, Any]:
        pend = [
            i for i in list(ctl.items.values()) if i.status == "review" and not i.problems and i.text.strip()
        ]
        if not pend:
            return {"saved": 0, "message": "No clean CVs waiting", "state": ctl.state()}
        saved = 0
        for it in pend:
            it.auto = True
            ok, _err, _clip = ctl.save_item(it, {k: v[:1] for k, v in it.candidates.items() if v}, quiet=True)
            if ok and it.status == "saved":
                saved += 1
        return {"saved": saved, "state": ctl.state()}

    def handle_undo(_req: RequestContext) -> dict[str, Any]:
        ok, msg = ctl.undo_last()
        if not ok:
            raise ApiError(400, msg)
        return {"undone": True, "message": msg, "state": ctl.state()}

    def handle_open_csv(_req: RequestContext) -> dict[str, Any]:
        path_str = str(ctl.get("append_file") or "").strip()
        if not path_str:
            raise ApiError(400, "No CSV file configured. Choose one in Settings → Output file.")
        p = validate_safe_path(path_str, must_be_file=True)
        open_path(p)
        return {"path": str(p)}

    def handle_candidate_info(req: RequestContext) -> dict[str, Any]:
        iid = req.q("iid", "").strip()
        name = req.q("name", "").strip()
        if not name and iid and iid in ctl.items:
            name = (ctl.items[iid].candidates.get("name") or [""])[0]
        sources = ctl.candidate_sheet_sources()
        if not sources:
            return {"configured": False, "hits": [], "errors": [], "sources_count": 0}
        if not name:
            raise ApiError(400, "Candidate name or item id is required.")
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

    def handle_detect_nationality(req: RequestContext) -> dict[str, Any]:
        from ...core.nationality import detect_nationality_detailed, normalize_nationality

        it = _get_item(req.params["iid"])
        det = detect_nationality_detailed(it.text or "", include_weak=True)
        nat = det["nationality"]
        cands = list(det["candidates"])
        source = det["source"]
        if not nat:
            name = (it.candidates.get("name") or [""])[0]
            sources = ctl.candidate_sheet_sources()
            if name and sources:
                hits, _ = match_candidate_in_sources(sources, name=name, threshold=0.55, limit=3)
                for h in hits:
                    raw = h.field_map().get("nationality", "")
                    if raw:
                        nat = normalize_nationality(raw)
                        if nat:
                            cands = [nat]
                            source = "candidate sheet"
                            break
        if nat:
            it.candidates["nationality"] = list(dict.fromkeys([*cands, *(it.candidates.get("nationality") or [])]))
        return {
            "nationality": nat,
            "candidates": cands,
            "source": source,
            "confidence": det["confidence"] if det["nationality"] else ("medium" if nat else ""),
            "item": ctl.serialize_detail_item(it),
            "state": ctl.state(),
        }

    def handle_whatsapp_url(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        phone = str(body.get("phone") or "").strip()
        if not phone:
            raise ApiError(400, "Enter a phone number first.")
        cc = str(ctx.settings.get("match.default_country_code", "") or "")
        url = whatsapp_search_url(phone, cc)
        if not url:
            raise ApiError(400, "Enter a valid phone number first.")
        return {"url": url}

    router.get("/api/tools/cv_sorter/state", handle_state)
    router.post("/api/tools/cv_sorter/add-files", handle_add_files)
    router.post("/api/tools/cv_sorter/process-folder", handle_process_folder)
    router.post("/api/tools/cv_sorter/watch/toggle", handle_watch_toggle)
    router.post("/api/tools/cv_sorter/reread/{iid}", handle_reread)
    router.post("/api/tools/cv_sorter/remove", handle_remove)
    router.get("/api/tools/cv_sorter/item/{iid}", handle_get_item)
    router.post("/api/tools/cv_sorter/item/{iid}/compare", handle_compare)
    router.post("/api/tools/cv_sorter/item/{iid}/detect-nationality", handle_detect_nationality)
    router.post("/api/tools/cv_sorter/item/{iid}/render-copy", handle_render_copy)
    router.post("/api/tools/cv_sorter/item/{iid}/save", handle_save)
    router.post("/api/tools/cv_sorter/item/{iid}/skip", handle_skip)
    router.post("/api/tools/cv_sorter/accept-clean", handle_accept_clean)
    router.post("/api/tools/cv_sorter/undo", handle_undo)
    router.post("/api/tools/cv_sorter/open-csv", handle_open_csv)
    router.get("/api/tools/cv_sorter/candidate-info", handle_candidate_info)
    router.post("/api/tools/cv_sorter/whatsapp-url", handle_whatsapp_url)
