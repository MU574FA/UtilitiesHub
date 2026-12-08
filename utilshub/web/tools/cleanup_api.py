"""Clean-up Hub Tk-free REST API (`/api/tools/duplicates/*`, `/api/tools/scan_cleaner/*` + CleanEditor)."""
from __future__ import annotations

import base64
import io
import itertools
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ...core import scanclean as sc
from ...core import similarity as sim
from ...core.appendfile import AppendError, append_records, flush_pending
from ...core.fileops import batch_note, new_batch, resolve_target, transfer
from ...core.imaging import IMAGE_EXTS
from ...core.ocr import OcrConfig, detect_skew, find_tesseract
from ...core.scanclean import PageEdit
from ...core.settings import data_dir
from ...core.sheets import write_xlsx
from ...core.textutil import human_size, parse_ext_list
from ..fs_api import validate_safe_path

DUP_MODES = [
    ("manual", "Manual"),
    ("assisted", "Assisted"),
    ("auto", "Auto"),
]

PRESET_CHOICES = [(k, v[0]) for k, v in sc.PRESETS.items()] + [("custom", "Custom")]
ON_ADD_CHOICES = [
    ("nothing", "Do nothing"),
    ("analyse", "Analyse them (show what is wrong)"),
    ("clean", "Analyse and clean right away"),
]
DENOISE_CHOICES = [(0, "Off"), (1, "Light"), (2, "Strong (slow)")]
SCAN_FILE_EXTS = sorted(IMAGE_EXTS | {".pdf"})

_scan_ids = itertools.count(1)


def _encode_pil_b64(img, fmt: str = "jpeg", quality: int = 86) -> tuple[str, str]:
    buf = io.BytesIO()
    if fmt.lower() in ("jpg", "jpeg"):
        out = img.convert("RGB") if img.mode not in ("L", "RGB") else img
        out.save(buf, "JPEG", quality=quality, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    img.save(buf, "PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/png"


# --------------------------------------------------------------------------- Duplicate Finder Controller
class DuplicatesController:
    """Headless Duplicate Finder controller."""

    id = "duplicates"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.result: sim.ScanResult | None = None
        self.ticked: set[str] = set()
        self.rows: dict[str, tuple[sim.Group, sim.Member, bool]] = {}
        self.summary_text: str = ""

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"duplicates.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"duplicates.{key}", value)

    def sources(self) -> list[str]:
        items = [s for s in (self._get("sources") or []) if Path(s).exists()]
        if not items:
            inp = str(self._get("input_folder", "") or "").strip()
            if inp and Path(inp).exists():
                return [inp]
        return items

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        if not paths:
            return
        cur = list(self._get("sources") or [])
        for p in paths:
            if p and p not in cur:
                cur.append(p)
        self._put("sources", cur)
        if bool(self._get("scan_on_drop", True)):
            try:
                self.run_scan()
            except ValueError:
                pass

    def _options(self) -> sim.DupOptions:
        review = max(30, min(100, int(self._get("review") or 70))) / 100.0
        auto = max(review, min(1.0, int(self._get("auto") or 95) / 100.0))
        return sim.DupOptions(
            use_text=bool(self._get("use_text", True)),
            use_images=bool(self._get("use_images", True)),
            strict=bool(self._get("strict", True)),
            rotation_invariant=bool(self._get("rotation", True)),
            ocr_cfg=OcrConfig.from_settings(self.ctx.settings) if self._get("ocr", False) else None,
            review_threshold=review,
            auto_threshold=auto,
            keep=str(self._get("keep") or "largest"),
            protect=str(self._get("protect") or "").strip(),
            workers=max(2, self.ctx.settings.get_int("auto.max_parallel", 2) + 1),
        )

    def _serialize_member(self, iid: str, gi: int, m: sim.Member, is_keeper: bool) -> dict[str, Any]:
        p = Path(m.path)
        return {
            "id": iid,
            "group": gi,
            "is_keeper": is_keeper,
            "ticked": (m.path in self.ticked) and (not is_keeper) and (not m.protected),
            "protected": bool(m.protected),
            "path": str(m.path),
            "file": p.name,
            "folder": str(p.parent),
            "score": round(m.score, 4),
            "score_pct": "" if is_keeper else f"{m.score * 100:.0f}%",
            "band": "kept" if is_keeper else m.band,
            "why": "" if is_keeper else m.why,
            "size": m.size,
            "size_str": human_size(m.size),
            "mtime": m.mtime,
            "mod": datetime.fromtimestamp(m.mtime).strftime("%Y-%m-%d %H:%M") if m.mtime else "",
        }

    def _rebuild_rows(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        self.rows = {}
        flat_rows: list[dict[str, Any]] = []
        groups_out: list[dict[str, Any]] = []
        if not self.result:
            return flat_rows, groups_out
        idx = 0
        for gi, g in enumerate(self.result.groups, 1):
            kiid = f"d{idx}"
            idx += 1
            self.rows[kiid] = (g, g.keeper, True)
            k_dict = self._serialize_member(kiid, gi, g.keeper, True)
            flat_rows.append(k_dict)
            mem_dicts: list[dict[str, Any]] = []
            for m in g.members:
                miid = f"d{idx}"
                idx += 1
                self.rows[miid] = (g, m, False)
                m_dict = self._serialize_member(miid, gi, m, False)
                flat_rows.append(m_dict)
                mem_dicts.append(m_dict)
            groups_out.append(
                {
                    "group": gi,
                    "keeper": k_dict,
                    "members": mem_dicts,
                    "reclaimable": g.reclaimable,
                    "reclaimable_str": human_size(g.reclaimable),
                }
            )
        return flat_rows, groups_out

    def _selected_members(self) -> list[tuple[sim.Group, sim.Member]]:
        if not self.result:
            return []
        return [
            (g, m)
            for g in self.result.groups
            for m in g.members
            if m.path in self.ticked and not m.protected
        ]

    def _dest(self) -> Path:
        d = str(self._get("dest") or "").strip()
        if d:
            return Path(d)
        srcs = self.sources()
        first = Path(srcs[0]) if srcs else Path.cwd()
        return (first if first.is_dir() else first.parent) / sim.QUARANTINE_NAME

    def state(self) -> dict[str, Any]:
        with self._lock:
            flat_rows, groups_out = self._rebuild_rows()
            sel = self._selected_members()
            ticked_bytes = sum(m.size for _g, m in sel)
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "dest": str(self._get("dest", "") or ""),
                    "sources": list(self._get("sources") or []),
                    "recursive": bool(self._get("recursive", True)),
                    "extensions": str(self._get("extensions", "") or ""),
                    "min_size_kb": int(self._get("min_size_kb", 0) or 0),
                    "scan_on_drop": bool(self._get("scan_on_drop", True)),
                    "mode": str(self._get("mode", "assisted") or "assisted"),
                    "review": int(self._get("review", 70) or 70),
                    "auto": int(self._get("auto", 95) or 95),
                    "keep": str(self._get("keep", "largest") or "largest"),
                    "protect": str(self._get("protect", "") or ""),
                    "use_text": bool(self._get("use_text", True)),
                    "use_images": bool(self._get("use_images", True)),
                    "strict": bool(self._get("strict", True)),
                    "rotation": bool(self._get("rotation", True)),
                    "ocr": bool(self._get("ocr", False)),
                    "use_cache": bool(self._get("use_cache", True)),
                    "preview": bool(self._get("preview", True)),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "modes": [list(m) for m in DUP_MODES],
                "keep_rules": [list(k) for k in sim.KEEP_RULES],
                "groups": groups_out,
                "rows": flat_rows,
                "ticked_count": len(sel),
                "reclaimable_ticked": ticked_bytes,
                "reclaimable_ticked_str": human_size(ticked_bytes),
                "summary": self.summary_text,
                "problems": [list(x) for x in (self.result.problems if self.result else [])],
                "can_undo": bool(
                    self.ctx.journal.last_batch(self.id) or self.ctx.journal.last_undoable(self.id)
                ),
            }

    def stats(self) -> dict[str, Any]:
        return {"Places": len(self._get("sources") or [])}

    def badge(self) -> str:
        return ""

    def run_scan(self, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        ov = overrides or {}
        for k in (
            "sources",
            "mode",
            "keep",
            "review",
            "auto",
            "protect",
            "use_text",
            "use_images",
            "strict",
            "rotation",
            "ocr",
            "use_cache",
            "recursive",
            "extensions",
            "min_size_kb",
            "dest",
        ):
            if k in ov and ov[k] is not None:
                self._put(k, ov[k])

        sources = self.sources()
        if not sources:
            raise ValueError("Add a folder (or some files) to search first.")
        opts = self._options()
        exts = parse_ext_list(str(self._get("extensions") or ""))
        rec = bool(self._get("recursive", True))
        min_size = max(1, int(self._get("min_size_kb") or 0) * 1024)
        cache = (
            sim.FingerprintCache(data_dir() / "dupcache.json", opts.signature())
            if self._get("use_cache", True)
            else None
        )
        files = sim.collect_files(sources, rec, exts, min_size)
        res = sim.scan(files, opts, cache)
        with self._lock:
            self.result = res
            self.ticked.clear()
            mode = str(self._get("mode") or "assisted")
            if mode != "manual":
                auto = res.opts.auto_threshold
                self.ticked = {
                    m.path for g in res.groups for m in g.members if m.score >= auto and not m.protected
                }
            n = sum(len(g.members) for g in res.groups)
            free = sum(g.reclaimable for g in res.groups)
            sure = sum(1 for g in res.groups for m in g.members if m.score >= res.opts.auto_threshold and not m.protected)
            extra = f" • {len(res.problems)} unreadable" if res.problems else ""
            self.summary_text = (
                f"{res.files} files • {len(res.groups)} groups • {n} duplicates ({sure} confident) • "
                f"{human_size(free)} could be freed{extra}"
            )
        self.ctx.log(f"Scanned {res.files} files in {res.seconds:.1f}s: {len(res.groups)} group(s)", "ok", tool=self.id)

        auto_moved = 0
        if mode == "auto" and self.ticked and not ov.get("dry_run"):
            applied = self.run_apply()
            auto_moved = applied["moved"]
        st = self.state()
        st["auto_moved"] = auto_moved
        return st

    def run_apply(self, dest_override: str = "") -> dict[str, Any]:
        if dest_override:
            self._put("dest", dest_override)
        with self._lock:
            chosen = self._selected_members()
        if not chosen:
            raise ValueError("Nothing is ticked.")
        dest = self._dest()
        batch = new_batch()
        moved: list[str] = []
        failed: list[dict[str, str]] = []
        for g, m in chosen:
            try:
                transfer(
                    Path(m.path),
                    dest,
                    None,
                    "move",
                    "number",
                    self.ctx.journal,
                    self.id,
                    note=batch_note(batch, f"duplicate of {Path(g.keeper.path).name} ({m.score:.0%})"),
                )
                moved.append(m.path)
            except OSError as exc:
                failed.append({"path": m.path, "error": str(exc)})
        moved_set = set(moved)
        with self._lock:
            if self.result:
                for g in self.result.groups:
                    g.members = [m for m in g.members if m.path not in moved_set]
                self.result.groups[:] = [g for g in self.result.groups if g.members]
            self.ticked -= moved_set
        msg = f"Moved {len(moved)} duplicate(s) to {dest}" + (f", {len(failed)} failed" if failed else "")
        self.ctx.log(msg, "ok" if not failed else "warn", tool=self.id)
        return {
            "moved": len(moved),
            "moved_paths": moved,
            "failed": failed,
            "dest": str(dest),
            "state": self.state(),
        }

    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for gi, g in enumerate(self.result.groups if self.result else [], 1):
                for role, m in [("Keep", g.keeper)] + [("Duplicate", x) for x in g.members]:
                    out.append(
                        {
                            "Group": gi,
                            "Role": role,
                            "File": Path(m.path).name,
                            "Match %": "" if role == "Keep" else f"{m.score * 100:.0f}",
                            "How sure": "" if role == "Keep" else m.band,
                            "Why": m.why if role != "Keep" else "",
                            "Size": human_size(m.size),
                            "Folder": str(Path(m.path).parent),
                        }
                    )
            return out


# --------------------------------------------------------------------------- Scan Cleaner Controller
@dataclass
class ScanFileEntry:
    id: str
    path: str
    pages: int = 0
    size: int = 0
    analyses: list | None = None
    edits: dict[int, PageEdit] = field(default_factory=dict)
    status: str = ""
    out: str = ""


def _summarise_analyses(analyses: list | None) -> str:
    if analyses is None:
        return ""
    n = lambda pred: sum(1 for a in analyses if pred(a))  # noqa: E731
    parts = []
    for label, count in (
        ("turned", n(lambda a: a.rot)),
        ("tilted", n(lambda a: abs(a.skew) >= 0.5)),
        ("dark borders", n(lambda a: a.dark_edges)),
        ("blank", n(lambda a: a.blank)),
        ("has text", n(lambda a: a.native)),
    ):
        if count:
            parts.append(f"{label} ×{count}" if len(analyses) > 1 else label)
    return " · ".join(parts) if parts else "looks fine"


def _serialize_analysis(ana: sc.PageAnalysis | None) -> dict[str, Any] | None:
    if ana is None:
        return None
    return {
        "rot": ana.rot,
        "skew": ana.skew,
        "crop": list(ana.crop) if ana.crop else None,
        "ink": ana.ink,
        "blank": ana.blank,
        "native": ana.native,
        "dark_edges": ana.dark_edges,
        "issues": ana.issues(),
    }


def _serialize_edit(ed: PageEdit | None) -> dict[str, Any]:
    if ed is None:
        return {
            "rot": None,
            "skew": None,
            "crop": None,
            "enhance": None,
            "brightness": None,
            "contrast": None,
            "keep": None,
        }
    return {
        "rot": ed.rot,
        "skew": ed.skew,
        "crop": list(ed.crop) if isinstance(ed.crop, tuple) else ed.crop,
        "enhance": ed.enhance,
        "brightness": ed.brightness,
        "contrast": ed.contrast,
        "keep": ed.keep,
    }


class ScanCleanerController:
    """Headless Scan Cleaner + CleanEditor controller."""

    id = "scan_cleaner"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.entries: dict[str, ScanFileEntry] = {}
        self.path_to_id: dict[str, str] = {}

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"scan_cleaner.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"scan_cleaner.{key}", value)

    def spec(self) -> sc.CleanSpec:
        return sc.CleanSpec.from_settings(self.ctx.settings, "scan_cleaner.")

    def _ocr_cfg(self, spec: sc.CleanSpec) -> OcrConfig | None:
        if not spec.rotate:
            return None
        cfg = OcrConfig.from_settings(self.ctx.settings)
        if not find_tesseract(cfg.cmd):
            return None
        cfg.enabled = True
        return cfg

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        self.add_paths(paths)

    def add_paths(self, paths: list[str], skip_on_add: bool = False) -> list[ScanFileEntry]:
        rec = bool(self._get("recursive", True))
        found: list[str] = []
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                it = p.rglob("*") if rec else p.glob("*")
                found += [str(f) for f in sorted(it) if f.is_file() and f.suffix.lower() in SCAN_FILE_EXTS]
            elif p.is_file() and p.suffix.lower() in SCAN_FILE_EXTS:
                found.append(str(p))
        with self._lock:
            found = [f for f in dict.fromkeys(found) if f not in self.path_to_id]
        if not found:
            return []
        if any(f.lower().endswith(".pdf") for f in found) and sc.fitz is None:
            found = [f for f in found if not f.lower().endswith(".pdf")]

        added: list[ScanFileEntry] = []
        with self._lock:
            for f in found:
                iid = f"sc-{next(_scan_ids)}"
                try:
                    pages = sc.page_total(f)
                    size = Path(f).stat().st_size
                    err = ""
                except Exception as exc:
                    pages, size, err = 0, 0, str(exc)
                e = ScanFileEntry(id=iid, path=f, pages=pages, size=size, status=f"✖ {err}" if err else "")
                self.entries[iid] = e
                self.path_to_id[f] = iid
                if not err:
                    added.append(e)

        mode = str(self._get("on_add", "analyse") or "analyse")
        if not skip_on_add and added:
            if mode == "analyse":
                self.analyse([e.id for e in added])
            elif mode == "clean":
                self.clean_all([e.id for e in added])
        return added

    def _serialize_entry(self, e: ScanFileEntry) -> dict[str, Any]:
        p = Path(e.path)
        found = _summarise_analyses(e.analyses)
        if e.edits:
            found = (found + " · " if found else "") + f"edited ×{len(e.edits)}"
        return {
            "id": e.id,
            "path": e.path,
            "file": p.name,
            "folder": str(p.parent),
            "pages": e.pages,
            "size": e.size,
            "size_str": human_size(e.size),
            "found": found,
            "status": e.status,
            "out": e.out,
            "edited_count": len(e.edits),
            "analyses": [_serialize_analysis(a) for a in e.analyses] if e.analyses is not None else None,
            "edits": {str(k): _serialize_edit(v) for k, v in e.edits.items()},
        }

    def state(self) -> dict[str, Any]:
        with self._lock:
            entries = [self._serialize_entry(e) for e in self.entries.values()]
            total_pages = sum(e.pages for e in self.entries.values())
            summary = f"{len(entries)} file(s), {total_pages} page(s)" if entries else "Add scans: images or PDFs."
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "folder": str(self._get("folder", "") or ""),
                    "preset": str(self._get("preset", "document") or "document"),
                    "on_add": str(self._get("on_add", "analyse") or "analyse"),
                    "recursive": bool(self._get("recursive", True)),
                    "rotate": bool(self._get("rotate", True)),
                    "deskew": bool(self._get("deskew", True)),
                    "crop": str(self._get("crop", "auto") or "auto"),
                    "crop_margin": float(self._get("crop_margin", 0.015) or 0.015),
                    "enhance": str(self._get("enhance", "clean") or "clean"),
                    "denoise": int(self._get("denoise", 0) or 0),
                    "sharpen": bool(self._get("sharpen", False)),
                    "brightness": int(self._get("brightness", 0) or 0),
                    "contrast": int(self._get("contrast", 0) or 0),
                    "drop_blank": bool(self._get("drop_blank", True)),
                    "blank_threshold": float(self._get("blank_threshold", 0.001) or 0.001),
                    "keep_text_pages": bool(self._get("keep_text_pages", True)),
                    "searchable": bool(self._get("searchable", False)),
                    "dpi": int(self._get("dpi", 200) or 200),
                    "jpeg_quality": int(self._get("jpeg_quality", 90) or 90),
                    "output": str(self._get("output", "beside") or "beside"),
                    "suffix": str(self._get("suffix", "_clean") or "_clean"),
                    "policy": str(self._get("policy", "number") or "number"),
                    "open_when_done": bool(self._get("open_when_done", False)),
                },
                "presets": [list(x) for x in PRESET_CHOICES],
                "on_add_choices": [list(x) for x in ON_ADD_CHOICES],
                "crop_modes": [list(x) for x in sc.CROP_MODES],
                "enhance_modes": [list(x) for x in sc.ENHANCE_MODES],
                "denoise_choices": [list(x) for x in DENOISE_CHOICES],
                "entries": entries,
                "summary": summary,
                "can_undo": bool(self.ctx.journal.last_batch(self.id)),
            }

    def stats(self) -> dict[str, Any]:
        return {"Files": len(self.entries)}

    def badge(self) -> str:
        return ""

    def _targets(self, ids: list[str] | None = None) -> list[ScanFileEntry]:
        with self._lock:
            if ids:
                items = [self.entries[i] for i in ids if i in self.entries]
            else:
                items = list(self.entries.values())
            return [e for e in items if not e.status.startswith("✖")]

    def analyse(self, ids: list[str] | None = None) -> dict[str, Any]:
        entries = self._targets(ids)
        if not entries:
            raise ValueError("Add some scans first.")
        spec = self.spec()
        cfg = self._ocr_cfg(spec)
        for e in entries:
            try:
                res = sc.analyse_file(e.path, spec, cfg)
                e.analyses = res
                e.status = "analysed"
            except Exception as exc:
                e.status = f"✖ {exc}"
        return self.state()

    def ensure_analysis(self, e: ScanFileEntry) -> None:
        if e.analyses is not None:
            return
        spec = self.spec()
        cfg = self._ocr_cfg(spec)
        e.analyses = sc.analyse_file(e.path, spec, cfg)
        if not e.status:
            e.status = "analysed"

    def _out_path(self, e: ScanFileEntry) -> Path | None:
        src = Path(e.path)
        out_mode = str(self._get("output", "beside") or "beside")
        out_folder = str(self._get("folder", "") or "").strip()
        folder = Path(out_folder) if (out_mode == "folder" and out_folder) else src.parent
        suffix = str(self._get("suffix", "") or "")
        stem = src.stem + suffix
        ext = sc.output_suffix(src, e.pages if src.suffix.lower() != ".pdf" else 1)
        target = resolve_target(folder, stem, ext, str(self._get("policy", "number") or "number"))
        if target is not None and target.resolve() == src.resolve():
            target = resolve_target(folder, src.stem + "_clean", ext, "number")
        return target

    def clean_all(self, ids: list[str] | None = None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        ov = overrides or {}
        for k in ("output", "folder", "suffix", "policy"):
            if k in ov and ov[k] is not None:
                self._put(k, ov[k])
        entries = self._targets(ids)
        if not entries:
            raise ValueError("Add some scans first.")
        spec = self.spec()
        cfg = self._ocr_cfg(spec) if (spec.rotate or spec.searchable) else None
        if spec.searchable and cfg is None:
            cfg = OcrConfig.from_settings(self.ctx.settings)
            if not find_tesseract(cfg.cmd):
                spec.searchable, cfg = False, None
        batch = new_batch()
        cleaned: list[str] = []
        skipped: list[str] = []
        errors: list[dict[str, str]] = []
        for e in entries:
            try:
                out = self._out_path(e)
                if out is None:
                    e.status = "skipped (a file with that name exists)"
                    skipped.append(e.path)
                    continue
                res = sc.clean_file(e.path, out, spec, e.analyses, e.edits, cfg)
                self.ctx.journal.record(self.id, "copy", e.path, out, batch_note(batch, "cleaned"))
                e.out = res.out
                saved = res.bytes_in - res.bytes_out
                bits = [f"{res.pages_in}→{res.pages_out} pages"] if res.pages_in != res.pages_out else []
                bits.append(
                    f"{human_size(res.bytes_out)}"
                    + (f" ({'-' if saved > 0 else '+'}{human_size(abs(saved))})" if saved else "")
                )
                e.status = "✔ " + Path(res.out).name + " · " + " · ".join(bits + res.notes)
                cleaned.append(res.out)
            except Exception as exc:
                e.status = f"✖ {exc}"
                errors.append({"file": Path(e.path).name, "error": str(exc)})
        self.ctx.log(f"Cleaned {len(cleaned)} of {len(entries)} file(s)", "ok" if cleaned else "warn", tool=self.id)
        return {
            "cleaned": len(cleaned),
            "outputs": cleaned,
            "skipped": skipped,
            "errors": errors,
            "state": self.state(),
        }

    def editor_page_payload(self, e: ScanFileEntry, page: int, view: str = "edit", max_side: int = 1100) -> dict[str, Any]:
        if page < 0 or page >= max(1, e.pages):
            raise IndexError(f"Page {page + 1} out of range.")
        self.ensure_analysis(e)
        spec = self.spec()
        ana = e.analyses[page] if e.analyses and page < len(e.analyses) else None
        edit = e.edits.get(page)
        eff = sc.effective(spec, ana, edit)
        small = sc.load_page(e.path, page, dpi=spec.dpi, max_side=max_side)

        view_l = (view or "edit").strip().lower()
        crop_box = None
        if view_l == "original":
            img = small
        elif view_l == "result":
            img = sc.process_page(small, spec, ana, edit)
        else:
            geo, crop_box = sc.geometry(small, spec, ana, edit, with_crop=False)
            img = sc.enhance_image(geo, eff["enhance"], eff["brightness"], eff["contrast"])

        b64, mime = _encode_pil_b64(img, fmt="jpeg")
        dropped_by_default = bool(ana and ana.blank and spec.drop_blank and e.pages > 1)
        keep_val = edit.keep if (edit and edit.keep is not None) else (not dropped_by_default)
        return {
            "iid": e.id,
            "page": page,
            "pages": e.pages,
            "file": Path(e.path).name,
            "path": e.path,
            "view": view_l,
            "width": img.width,
            "height": img.height,
            "mime": mime,
            "image_base64": b64,
            "analysis": _serialize_analysis(ana),
            "edit": _serialize_edit(edit),
            "effective": eff,
            "crop_box": list(crop_box) if crop_box else None,
            "issues": ana.issues() if ana else [],
            "native": bool(ana and ana.native),
            "keep": keep_val,
        }


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    dup_ctl = DuplicatesController(ctx)
    scan_ctl = ScanCleanerController(ctx)
    ctx.register_controller(dup_ctl.id, dup_ctl)
    ctx.register_controller(scan_ctl.id, scan_ctl)

    # ------------------------------------------------------------------ Duplicate Finder routes
    router.get("/api/tools/duplicates/state", lambda _req: dup_ctl.state())

    def handle_dup_sources(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        action = str(body.get("action") or "add").lower()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        cur = list(dup_ctl._get("sources") or [])
        if action == "clear":
            cur = []
        elif action == "replace":
            cur = list(dict.fromkeys(paths))
        elif action == "remove":
            rm = set(paths)
            cur = [p for p in cur if p not in rm]
        else:
            for p in paths:
                if p not in cur:
                    cur.append(p)
        dup_ctl._put("sources", cur)
        return dup_ctl.state()

    router.post("/api/tools/duplicates/sources", handle_dup_sources)

    def handle_dup_scan(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        try:
            return dup_ctl.run_scan(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/duplicates/scan", handle_dup_scan)

    def handle_dup_toggle(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = body.get("ids")
        if ids is None and body.get("id") is not None:
            ids = [str(body["id"])]
        ticked_opt = body.get("ticked")
        with dup_ctl._lock:
            if isinstance(ids, list):
                for iid in ids:
                    entry = dup_ctl.rows.get(str(iid))
                    if not entry or entry[2] or entry[1].protected:
                        continue
                    p = entry[1].path
                    if ticked_opt is None:
                        dup_ctl.ticked.symmetric_difference_update({p})
                    elif ticked_opt:
                        dup_ctl.ticked.add(p)
                    else:
                        dup_ctl.ticked.discard(p)
            elif body.get("path"):
                p = str(body["path"])
                if ticked_opt is None:
                    dup_ctl.ticked.symmetric_difference_update({p})
                elif ticked_opt:
                    dup_ctl.ticked.add(p)
                else:
                    dup_ctl.ticked.discard(p)
        return dup_ctl.state()

    router.post("/api/tools/duplicates/toggle", handle_dup_toggle)

    def handle_dup_tick_confident(_req: RequestContext) -> dict[str, Any]:
        with dup_ctl._lock:
            if not dup_ctl.result:
                raise ApiError(400, "Scan first.")
            auto = dup_ctl.result.opts.auto_threshold
            dup_ctl.ticked = {
                m.path
                for g in dup_ctl.result.groups
                for m in g.members
                if m.score >= auto and not m.protected
            }
        return dup_ctl.state()

    router.post("/api/tools/duplicates/tick-confident", handle_dup_tick_confident)

    def handle_dup_untick_all(_req: RequestContext) -> dict[str, Any]:
        with dup_ctl._lock:
            dup_ctl.ticked.clear()
        return dup_ctl.state()

    router.post("/api/tools/duplicates/untick-all", handle_dup_untick_all)

    def handle_dup_keep(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        iid = str(body.get("id") or "").strip()
        target_path = str(body.get("path") or "").strip()
        with dup_ctl._lock:
            if not dup_ctl.result:
                raise ApiError(400, "Scan first.")
            if iid and iid in dup_ctl.rows:
                g, m, is_keeper = dup_ctl.rows[iid]
                if not is_keeper:
                    dup_ctl.ticked.discard(m.path)
                    dup_ctl.result.make_keeper(g, m.path)
            elif target_path:
                for g in dup_ctl.result.groups:
                    if any(m.path == target_path for m in g.members):
                        dup_ctl.ticked.discard(target_path)
                        dup_ctl.result.make_keeper(g, target_path)
                        break
        return dup_ctl.state()

    router.post("/api/tools/duplicates/keep", handle_dup_keep)

    def handle_dup_apply(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        try:
            return dup_ctl.run_apply(str(body.get("dest") or ""))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/duplicates/apply", handle_dup_apply)

    def handle_dup_undo(_req: RequestContext) -> dict[str, Any]:
        j = ctx.journal
        batch = j.last_batch(dup_ctl.id)
        if batch:
            n, problems = j.undo_batch(batch, dup_ctl.id)
            msg = f"Put {n} file(s) back" + (f" ({len(problems)} could not be restored)" if problems else "")
            ctx.log(msg, "ok" if n else "warn", tool=dup_ctl.id)
            return {"restored": n, "problems": problems, "message": msg, "state": dup_ctl.state()}
        e = j.last_undoable(dup_ctl.id)
        if not e:
            raise ApiError(404, "Nothing to undo.")
        ok, why = j.can_undo(e)
        if not ok:
            raise ApiError(400, why)
        msg = j.undo(e)
        ctx.log(msg, "ok", tool=dup_ctl.id)
        return {"restored": 1, "problems": [], "message": msg, "state": dup_ctl.state()}

    router.post("/api/tools/duplicates/undo", handle_dup_undo)

    def handle_dup_export(req: RequestContext) -> dict[str, Any]:
        recs = dup_ctl.records()
        if not recs:
            raise ApiError(400, "Scan first.")
        body = req.json_body()
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        if dest_raw:
            dest = validate_safe_path(dest_raw)
        else:
            dest = ctx.staged_export_path("duplicates-report.xlsx")
        heads = list(recs[0])
        write_xlsx(dest, {"Duplicates": [heads] + [[r[h] for h in heads] for r in recs]})
        return {"path": str(dest), "download_url": req.download_url(dest), "rows": len(recs)}

    router.post("/api/tools/duplicates/export-report", handle_dup_export)

    def handle_dup_add_to_file(req: RequestContext) -> dict[str, Any]:
        recs = dup_ctl.records()
        if not recs:
            raise ApiError(400, "Scan first.")
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or dup_ctl._get("append_file", "") or "").strip()
        dest = validate_safe_path(raw_path) if raw_path else ctx.staged_export_path("duplicates-log.csv")
        if raw_path and body.get("save_setting"):
            dup_ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/duplicates/add-to-file", handle_dup_add_to_file)

    # ------------------------------------------------------------------ Scan Cleaner routes
    router.get("/api/tools/scan_cleaner/state", lambda _req: scan_ctl.state())

    def handle_sc_preset(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        pid = str(body.get("preset") or body.get("id") or "").strip()
        if pid not in sc.PRESETS:
            raise ApiError(404, f"Unknown preset: {pid}")
        for k, v in sc.PRESETS[pid][1].items():
            scan_ctl._put(k, v)
        scan_ctl._put("preset", pid)
        return scan_ctl.state()

    router.post("/api/tools/scan_cleaner/preset", handle_sc_preset)

    def handle_sc_add_paths(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ApiError(400, "Provide 'paths' list.")
        if "recursive" in body:
            scan_ctl._put("recursive", bool(body["recursive"]))
        added = scan_ctl.add_paths(paths, skip_on_add=bool(body.get("skip_on_add", False)))
        st = scan_ctl.state()
        st["added_count"] = len(added)
        return st

    router.post("/api/tools/scan_cleaner/add-paths", handle_sc_add_paths)

    def handle_sc_remove(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = {str(x) for x in (body.get("ids") or [])}
        with scan_ctl._lock:
            for iid in list(ids):
                e = scan_ctl.entries.pop(iid, None)
                if e:
                    scan_ctl.path_to_id.pop(e.path, None)
        return scan_ctl.state()

    router.post("/api/tools/scan_cleaner/remove", handle_sc_remove)

    def handle_sc_clear(_req: RequestContext) -> dict[str, Any]:
        with scan_ctl._lock:
            scan_ctl.entries.clear()
            scan_ctl.path_to_id.clear()
        return scan_ctl.state()

    router.post("/api/tools/scan_cleaner/clear", handle_sc_clear)

    def handle_sc_reset_edits(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = body.get("ids")
        with scan_ctl._lock:
            targets = (
                [scan_ctl.entries[str(i)] for i in ids if str(i) in scan_ctl.entries]
                if isinstance(ids, list) and ids
                else list(scan_ctl.entries.values())
            )
            for e in targets:
                e.edits.clear()
        return scan_ctl.state()

    router.post("/api/tools/scan_cleaner/reset-edits", handle_sc_reset_edits)

    def handle_sc_analyse(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = [str(x) for x in body["ids"]] if isinstance(body.get("ids"), list) else None
        try:
            return scan_ctl.analyse(ids)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/scan_cleaner/analyse", handle_sc_analyse)

    def handle_sc_clean_all(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = [str(x) for x in body["ids"]] if isinstance(body.get("ids"), list) else None
        try:
            return scan_ctl.clean_all(ids, overrides=body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/scan_cleaner/clean-all", handle_sc_clean_all)

    def handle_sc_undo(_req: RequestContext) -> dict[str, Any]:
        j = ctx.journal
        batch = j.last_batch(scan_ctl.id)
        if not batch:
            raise ApiError(404, "Nothing to undo.")
        n, problems = j.undo_batch(batch, scan_ctl.id)
        with scan_ctl._lock:
            for e in scan_ctl.entries.values():
                if e.status.startswith("✔") and e.out and not Path(e.out).exists():
                    e.out = ""
                    e.status = "undone"
        return {"removed": n, "problems": problems, "state": scan_ctl.state()}

    router.post("/api/tools/scan_cleaner/undo", handle_sc_undo)

    # ------------------------------------------------------------------ CleanEditor routes
    def _get_entry(iid: str) -> ScanFileEntry:
        e = scan_ctl.entries.get(iid)
        if e is None:
            raise ApiError(404, f"Scan entry not found: {iid}")
        return e

    def handle_editor_get(req: RequestContext) -> dict[str, Any]:
        e = _get_entry(req.params["iid"])
        try:
            page = int(req.params["p"])
        except ValueError as exc:
            raise ApiError(400, "Invalid page index.") from exc
        view = req.q("view", "edit")
        max_side = max(120, min(2200, req.q_int("max_side", 1100)))
        try:
            return scan_ctl.editor_page_payload(e, page, view=view, max_side=max_side)
        except (sc.CleanError, IndexError) as exc:
            raise ApiError(422, str(exc)) from exc

    router.get("/api/tools/scan_cleaner/editor/{iid}/page/{p}", handle_editor_get)

    def handle_editor_edit(req: RequestContext) -> dict[str, Any]:
        e = _get_entry(req.params["iid"])
        try:
            page = int(req.params["p"])
        except ValueError as exc:
            raise ApiError(400, "Invalid page index.") from exc
        if page < 0 or page >= max(1, e.pages):
            raise ApiError(400, f"Page {page + 1} out of range.")
        body = req.json_body()
        cur = e.edits.get(page) or PageEdit()
        changes: dict[str, Any] = {}
        for k in ("rot", "skew", "crop", "enhance", "brightness", "contrast", "keep"):
            if k not in body:
                continue
            val = body[k]
            if k == "crop":
                if isinstance(val, (list, tuple)) and len(val) == 4:
                    changes["crop"] = tuple(float(x) for x in val)
                elif val in ("auto", "none", None):
                    changes["crop"] = val
            elif k == "rot":
                changes["rot"] = None if val is None else (int(val) % 360)
            elif k == "skew":
                changes["skew"] = None if val is None else round(float(val), 1)
            elif k == "enhance":
                changes["enhance"] = None if val is None else str(val)
            elif k in ("brightness", "contrast"):
                changes[k] = None if val is None else int(float(val))
            elif k == "keep":
                changes["keep"] = None if val is None else bool(val)
        new_edit = replace(cur, **changes)
        if new_edit.is_empty():
            e.edits.pop(page, None)
        else:
            e.edits[page] = new_edit
        view = str(body.get("view") or "edit")
        payload = scan_ctl.editor_page_payload(e, page, view=view)
        payload["entry"] = scan_ctl._serialize_entry(e)
        return payload

    router.post("/api/tools/scan_cleaner/editor/{iid}/page/{p}/edit", handle_editor_edit)

    def handle_editor_detect_tilt(req: RequestContext) -> dict[str, Any]:
        e = _get_entry(req.params["iid"])
        body = req.json_body()
        page = max(0, int(body.get("page", 0) or 0))
        if page >= max(1, e.pages):
            raise ApiError(400, f"Page {page + 1} out of range.")
        scan_ctl.ensure_analysis(e)
        spec = scan_ctl.spec()
        ana = e.analyses[page] if e.analyses and page < len(e.analyses) else None
        edit = e.edits.get(page)
        eff = sc.effective(spec, ana, edit)
        small = sc.load_page(e.path, page, dpi=spec.dpi, max_side=1100)
        straight, _box = sc.geometry(
            small, spec, None, PageEdit(rot=eff["rot"], skew=0.0, crop="none"), with_crop=False
        )
        skew = round(float(detect_skew(straight)), 1)
        e.edits[page] = replace(edit or PageEdit(), skew=skew)
        payload = scan_ctl.editor_page_payload(e, page, view=str(body.get("view") or "edit"))
        payload["detected_skew"] = skew
        payload["entry"] = scan_ctl._serialize_entry(e)
        return payload

    router.post("/api/tools/scan_cleaner/editor/{iid}/detect-tilt", handle_editor_detect_tilt)

    def handle_editor_apply_all(req: RequestContext) -> dict[str, Any]:
        e = _get_entry(req.params["iid"])
        body = req.json_body()
        page = max(0, int(body.get("page", 0) or 0))
        src = e.edits.get(page)
        if src is not None:
            for i in range(e.pages):
                if i != page:
                    cur_keep = e.edits.get(i, PageEdit()).keep
                    e.edits[i] = replace(src, keep=cur_keep)
        return {"entry": scan_ctl._serialize_entry(e), "state": scan_ctl.state()}

    router.post("/api/tools/scan_cleaner/editor/{iid}/apply-all", handle_editor_apply_all)

    def handle_editor_reset_page(req: RequestContext) -> dict[str, Any]:
        e = _get_entry(req.params["iid"])
        body = req.json_body()
        page = max(0, int(body.get("page", req.q_int("page", 0)) or 0))
        e.edits.pop(page, None)
        payload = scan_ctl.editor_page_payload(e, page, view=str(body.get("view") or "edit"))
        payload["entry"] = scan_ctl._serialize_entry(e)
        return payload

    router.post("/api/tools/scan_cleaner/editor/{iid}/reset-page", handle_editor_reset_page)
