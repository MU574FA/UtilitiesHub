"""PDF Desk Tk-free REST API (`/api/tools/pdf_desk/*`)."""
from __future__ import annotations

import itertools
import os
import re
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...core import ocr
from ...core.appendfile import AppendError, append_records, flush_pending
from ...core.docpack_util import compress_at_least
from ...core.pdfops import COMPRESSION_LEVELS, AssembleOptions, Piece, assemble, make_searchable, split_pdf
from ...core.settings import data_dir, temp_dir
from ...core.system import reveal
from ...core.textutil import parse_page_ranges, sanitize_filename
from ..fs_api import validate_safe_path

PICK_EXTS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".bmp",
    ".webp",
    ".docx",
    ".doc",
    ".pptx",
    ".ppt",
    ".rtf",
    ".odt",
}

_item_ids = itertools.count(1)


def _natural_key(path: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", Path(path).name)]


@dataclass
class PdfPageItem:
    id: str
    path: str
    page: int
    label: str
    rotation: int = 0


class PdfDeskController:
    """Headless PDF Desk controller."""

    id = "pdf_desk"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.items: list[PdfPageItem] = []
        self.sources: dict[str, int] = {}
        self.last_output: str = ""
        self.last_split_files: list[str] = []

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"pdf_desk.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"pdf_desk.{key}", value)

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        self.add_paths(paths)

    def add_paths(self, paths: list[str]) -> list[PdfPageItem]:
        files: list[str] = []
        natural = bool(self._get("sort_natural", True))
        for p in map(Path, paths):
            if p.is_dir():
                found = [str(f) for f in p.iterdir() if f.is_file() and f.suffix.lower() in PICK_EXTS]
                files.extend(sorted(found, key=_natural_key) if natural else sorted(found))
            elif p.is_file() and p.suffix.lower() in PICK_EXTS:
                files.append(str(p))
        if not files:
            return []

        added: list[PdfPageItem] = []
        for f in files:
            try:
                count = max(1, self.ctx.renderer.page_count(f))
            except Exception as exc:
                self.ctx.log(f"{Path(f).name}: {exc}", "warn", tool=self.id)
                continue
            with self._lock:
                self.sources[f] = count
                for p in range(count):
                    lbl = f"{Path(f).stem[:18]} p.{p + 1}" if count > 1 else Path(f).stem[:24]
                    it = PdfPageItem(id=f"pg-{next(_item_ids)}", path=f, page=p, label=lbl, rotation=0)
                    self.items.append(it)
                    added.append(it)
        return added

    def pieces(self, subset: list[PdfPageItem] | None = None) -> list[Piece]:
        out: list[Piece] = []
        with self._lock:
            seq = list(subset) if subset is not None else list(self.items)
            sources_copy = dict(self.sources)
        for it in seq:
            if out and out[-1].path == it.path and out[-1].pages is not None:
                piece = out[-1]
            else:
                piece = Piece(it.path, pages=[], title=Path(it.path).stem)
                out.append(piece)
            assert piece.pages is not None
            piece.pages.append(it.page)
            if it.rotation:
                piece.page_rotate[it.page] = it.rotation
        for piece in out:
            if piece.pages == list(range(sources_copy.get(piece.path, -1))):
                piece.pages = None
        return out

    def _assemble_options(self, overrides: dict[str, Any] | None = None) -> AssembleOptions:
        ov = overrides or {}
        for k in (
            "page_size",
            "bookmarks",
            "page_numbers",
            "watermark",
            "image_quality",
            "compression",
            "max_mb",
            "searchable",
            "open_after",
        ):
            if k in ov and ov[k] is not None:
                self._put(k, ov[k])
        return AssembleOptions(
            page_size=str(self._get("page_size", "a4") or "a4"),
            bookmarks=bool(self._get("bookmarks", True)),
            page_numbers=str(self._get("page_numbers", "") or ""),
            watermark=str(self._get("watermark", "") or ""),
            quality=int(self._get("image_quality", 90) or 90),
            libreoffice_cmd=str(self.ctx.settings.get("ocr.libreoffice_cmd", "") or ""),
            metadata={"creator": "Utils Hub"},
        )

    def _resolve_save_path(self, default_filename: str, dest_path: str = "", stage: bool = False) -> Path:
        if dest_path:
            p = validate_safe_path(dest_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            return p
        out_folder = str(self._get("output_folder", "") or "").strip()
        if out_folder and not stage:
            folder = Path(out_folder)
            folder.mkdir(parents=True, exist_ok=True)
            base = folder / default_filename
            n = 2
            while base.exists():
                base = folder / f"{Path(default_filename).stem} ({n}){Path(default_filename).suffix}"
                n += 1
            return base
        return self.ctx.staged_export_path(default_filename)

    def _finish(self, path: str, size: int = 0, pages: int = 0, extra: str = "") -> None:
        self.last_output = path
        size = size or (os.path.getsize(path) if os.path.exists(path) else 0)
        msg = f"Saved {Path(path).name} ({pages or '?'} pages, {size / 1024 / 1024:.2f} MB){extra}"
        self.ctx.log(msg, "ok", tool=self.id)
        append_file = str(self._get("append_file", "") or "").strip()
        if append_file:
            try:
                flush_pending(append_file)
                append_records(
                    append_file,
                    [
                        {
                            "output_file": path,
                            "pages": pages or "",
                            "size_mb": round(size / 1024 / 1024, 2),
                            "note": extra.strip(" ()-"),
                        }
                    ],
                )
            except AppendError:
                pass

    def state(self) -> dict[str, Any]:
        with self._lock:
            items_out = [
                {
                    "id": it.id,
                    "path": it.path,
                    "file": Path(it.path).name,
                    "page": it.page,
                    "label": it.label,
                    "rotation": it.rotation,
                    "total_pages": self.sources.get(it.path, 1),
                }
                for it in self.items
            ]
            file_cnt = len({it.path for it in self.items})
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "open_after": bool(self._get("open_after", True)),
                    "page_size": str(self._get("page_size", "a4") or "a4"),
                    "bookmarks": bool(self._get("bookmarks", True)),
                    "page_numbers": str(self._get("page_numbers", "") or ""),
                    "watermark": str(self._get("watermark", "") or ""),
                    "image_quality": int(self._get("image_quality", 90) or 90),
                    "compression": int(self._get("compression", 0) or 0),
                    "max_mb": float(self._get("max_mb", 0.0) or 0.0),
                    "searchable": bool(self._get("searchable", False)),
                    "sort_natural": bool(self._get("sort_natural", True)),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "items": items_out,
                "sources": dict(self.sources),
                "page_count": len(items_out),
                "file_count": file_cnt,
                "summary": f"{len(items_out)} page(s) from {file_cnt} file(s)",
                "last_output": self.last_output,
                "last_split_files": list(self.last_split_files),
                "compression_levels": len(COMPRESSION_LEVELS),
            }

    def stats(self) -> dict[str, Any]:
        return {"Pages loaded": len(self.items)}

    def badge(self) -> str:
        return ""


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    ctl = PdfDeskController(ctx)
    ctx.register_controller(ctl.id, ctl)

    router.get("/api/tools/pdf_desk/state", lambda _req: ctl.state())

    def handle_add_paths(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        if not paths:
            raise ApiError(400, "Provide 'paths' list.")
        added = ctl.add_paths(paths)
        st = ctl.state()
        st["added_count"] = len(added)
        return st

    router.post("/api/tools/pdf_desk/add-paths", handle_add_paths)

    def handle_reorder(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        with ctl._lock:
            if isinstance(body.get("order"), list):
                by_id = {it.id: it for it in ctl.items}
                ordered = [by_id[str(i)] for i in body["order"] if str(i) in by_id]
                seen = {it.id for it in ordered}
                for it in ctl.items:
                    if it.id not in seen:
                        ordered.append(it)
                ctl.items = ordered
            elif "from_index" in body and "to_index" in body:
                fi = int(body["from_index"])
                ti = int(body["to_index"])
                if not (0 <= fi < len(ctl.items)) or not (0 <= ti < len(ctl.items)):
                    raise ApiError(400, "Index out of range.")
                item = ctl.items.pop(fi)
                ctl.items.insert(ti, item)
            else:
                raise ApiError(400, "Provide 'order' list or 'from_index'/'to_index'.")
        return ctl.state()

    router.post("/api/tools/pdf_desk/reorder", handle_reorder)

    def handle_rotate(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = body.get("ids")
        delta = int(body.get("delta", 90) or 0)
        explicit_rot = body.get("rotation")
        with ctl._lock:
            targets = (
                [it for it in ctl.items if it.id in set(map(str, ids))]
                if isinstance(ids, list) and ids
                else list(ctl.items)
            )
            for it in targets:
                if explicit_rot is not None:
                    it.rotation = int(explicit_rot) % 360
                else:
                    it.rotation = (it.rotation + delta) % 360
        return ctl.state()

    router.post("/api/tools/pdf_desk/rotate", handle_rotate)

    def handle_delete_pages(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = {str(i) for i in (body.get("ids") or [])}
        if not ids:
            raise ApiError(400, "Provide 'ids' to delete.")
        with ctl._lock:
            ctl.items = [it for it in ctl.items if it.id not in ids]
        return ctl.state()

    router.post("/api/tools/pdf_desk/delete-pages", handle_delete_pages)

    def handle_sort_by_name(_req: RequestContext) -> dict[str, Any]:
        with ctl._lock:
            ctl.items.sort(key=lambda i: (_natural_key(i.path), i.page))
        return ctl.state()

    router.post("/api/tools/pdf_desk/sort-by-name", handle_sort_by_name)

    def handle_reverse(_req: RequestContext) -> dict[str, Any]:
        with ctl._lock:
            ctl.items.reverse()
        return ctl.state()

    router.post("/api/tools/pdf_desk/reverse", handle_reverse)

    def handle_keep_selected(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = {str(i) for i in (body.get("ids") or [])}
        if not ids:
            raise ApiError(400, "Provide 'ids' to keep.")
        with ctl._lock:
            ctl.items = [it for it in ctl.items if it.id in ids]
        return ctl.state()

    router.post("/api/tools/pdf_desk/keep-selected", handle_keep_selected)

    def handle_remove_files(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = {str(i) for i in (body.get("ids") or [])}
        paths = {str(p) for p in (body.get("paths") or [])}
        with ctl._lock:
            if ids:
                paths.update(it.path for it in ctl.items if it.id in ids)
            ctl.items = [it for it in ctl.items if it.path not in paths]
            for p in paths:
                ctl.sources.pop(p, None)
        return ctl.state()

    router.post("/api/tools/pdf_desk/remove-files", handle_remove_files)

    def handle_clear(_req: RequestContext) -> dict[str, Any]:
        with ctl._lock:
            ctl.items.clear()
            ctl.sources.clear()
        return ctl.state()

    router.post("/api/tools/pdf_desk/clear", handle_clear)

    def handle_merge_save(req: RequestContext) -> dict[str, Any]:
        with ctl._lock:
            if not ctl.items:
                raise ApiError(400, "Add some files first.")
            first = Path(ctl.items[0].path).stem
        body = req.json_body()
        opts = ctl._assemble_options(body)
        pieces = ctl.pieces()
        default_name = sanitize_filename(f"{first} - merged") + ".pdf"
        out = ctl._resolve_save_path(
            default_name,
            dest_path=str(body.get("dest_path") or body.get("path") or "").strip(),
            stage=bool(body.get("stage", False)),
        )
        res = assemble(pieces, str(out), opts)
        level = int(ctl._get("compression", 0) or 0)
        target_bytes = int(float(ctl._get("max_mb", 0.0) or 0.0) * 1024 * 1024)
        if level or target_bytes:
            res.size = compress_at_least(res.path, level, target_bytes)
        if bool(ctl._get("searchable", False)):
            cfg = ocr.OcrConfig.from_settings(ctx.settings)
            tmp = res.path + ".ocr.pdf"
            make_searchable(res.path, tmp, cfg)
            os.replace(tmp, res.path)
            res.size = os.path.getsize(res.path)
        extra = f" - skipped: {'; '.join(res.skipped)}" if res.skipped else ""
        ctl._finish(res.path, res.size, res.pages, extra)
        return {
            "path": res.path,
            "download_url": req.download_url(res.path),
            "size": res.size,
            "pages": res.pages,
            "skipped": res.skipped,
            "state": ctl.state(),
        }

    router.post("/api/tools/pdf_desk/merge-save", handle_merge_save)

    def handle_extract_selected(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = {str(i) for i in (body.get("ids") or [])}
        with ctl._lock:
            sel = [it for it in ctl.items if it.id in ids]
        if not sel:
            raise ApiError(400, "Select the pages to extract first.")
        opts = ctl._assemble_options(body)
        opts.bookmarks = False
        opts.page_numbers = ""
        opts.watermark = ""
        pieces = ctl.pieces(sel)
        default_name = sanitize_filename(f"{Path(sel[0].path).stem} - extract") + ".pdf"
        out = ctl._resolve_save_path(
            default_name,
            dest_path=str(body.get("dest_path") or body.get("path") or "").strip(),
            stage=bool(body.get("stage", False)),
        )
        res = assemble(pieces, str(out), opts)
        ctl._finish(res.path, res.size, res.pages)
        return {
            "path": res.path,
            "download_url": req.download_url(res.path),
            "size": res.size,
            "pages": res.pages,
            "state": ctl.state(),
        }

    router.post("/api/tools/pdf_desk/extract-selected", handle_extract_selected)

    def _run_split(req: RequestContext, groups_fn, dest_folder_raw: str) -> dict[str, Any]:
        with ctl._lock:
            if not ctl.items:
                raise ApiError(400, "Add some files first.")
            stem = sanitize_filename(Path(ctl.items[0].path).stem)
        if dest_folder_raw:
            folder = validate_safe_path(dest_folder_raw)
        else:
            out_cfg = str(ctl._get("output_folder", "") or "").strip()
            if out_cfg:
                folder = Path(out_cfg)
            else:
                folder = (data_dir() / "tmp" / "exports" / f"split_{stem}_{uuid.uuid4().hex[:6]}").resolve()
        folder.mkdir(parents=True, exist_ok=True)

        fd, tmp = tempfile.mkstemp(suffix=".pdf", prefix="pdfdesk_", dir=temp_dir())
        os.close(fd)
        try:
            assemble(
                ctl.pieces(),
                tmp,
                AssembleOptions(
                    page_size=str(ctl._get("page_size", "a4") or "a4"),
                    bookmarks=False,
                    libreoffice_cmd=str(ctx.settings.get("ocr.libreoffice_cmd", "") or ""),
                ),
            )
            try:
                import pymupdf as fitz
            except ImportError:
                import fitz
            with fitz.open(tmp) as d:
                total = len(d)
            groups = groups_fn(total)
            if not groups:
                raise ApiError(400, "No valid page groups to split.")
            files = split_pdf(tmp, groups, str(folder), stem)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

        ctl.last_split_files = [str(f) for f in files]
        if files:
            ctl.last_output = str(files[0])
        ctx.log(f"Split into {len(files)} file(s) in {folder}", "ok", tool=ctl.id)
        return {
            "folder": str(folder),
            "count": len(files),
            "files": [
                {"path": str(f), "name": Path(f).name, "download_url": req.download_url(f)}
                for f in files
            ],
            "state": ctl.state(),
        }

    def handle_split_ranges(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        text = str(body.get("ranges") or "")
        parts = [p.strip() for p in text.replace(";", ",").split(",") if p.strip()]
        if not parts:
            raise ApiError(400, "Provide page ranges (e.g. '1-3, 4-6').")
        try:
            for p in parts:
                parse_page_ranges(p, 10**6)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return _run_split(
            req,
            lambda total: [g for g in (parse_page_ranges(p, total) for p in parts) if g],
            str(body.get("dest_folder") or body.get("folder") or "").strip(),
        )

    router.post("/api/tools/pdf_desk/split-ranges", handle_split_ranges)

    def handle_split_every(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        try:
            n = max(1, int(body.get("every", 1) or 1))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "Invalid 'every' integer.") from exc
        return _run_split(
            req,
            lambda total: [list(range(i, min(i + n, total))) for i in range(0, total, n)],
            str(body.get("dest_folder") or body.get("folder") or "").strip(),
        )

    router.post("/api/tools/pdf_desk/split-every", handle_split_every)

    def handle_reveal_last(_req: RequestContext) -> dict[str, Any]:
        target = ctl.last_output or (ctl.last_split_files[0] if ctl.last_split_files else "")
        if not target:
            raise ApiError(404, "No output file yet.")
        reveal(target)
        return {"path": target}

    router.post("/api/tools/pdf_desk/reveal-last", handle_reveal_last)
