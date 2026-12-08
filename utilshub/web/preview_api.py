"""Visual preview, text extraction, Scan Cleaner preview, and Print Center WYSIWYG preview API."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import uuid
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..core import ocr as ocr_core
from ..core import printing, scanclean
from ..core.readers import ReadOptions, read_document
from ..core.render import PreviewUnavailable
from ..core.settings import data_dir
from .fs_api import validate_safe_path


def _encode_pil(img, fmt: str = "png", quality: int = 88) -> tuple[bytes, str]:
    buf = io.BytesIO()
    fmt_l = (fmt or "png").strip().lower()
    if fmt_l in ("jpg", "jpeg"):
        out = img.convert("RGB") if img.mode not in ("L", "RGB") else img
        out.save(buf, "JPEG", quality=quality, optimize=True)
        return buf.getvalue(), "image/jpeg"
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue(), "image/png"


def _parse_clean_spec(ctx, raw: dict[str, Any] | None) -> scanclean.CleanSpec:
    spec = scanclean.CleanSpec.from_settings(ctx.settings)
    if not isinstance(raw, dict):
        return spec
    for f in fields(scanclean.CleanSpec):
        if f.name not in raw or raw[f.name] is None:
            continue
        cur = getattr(spec, f.name)
        val = raw[f.name]
        try:
            if isinstance(cur, bool):
                setattr(spec, f.name, bool(val))
            elif isinstance(cur, int):
                setattr(spec, f.name, int(val))
            elif isinstance(cur, float):
                setattr(spec, f.name, float(val))
            else:
                setattr(spec, f.name, str(val))
        except (TypeError, ValueError):
            pass
    return spec


def _parse_page_edit(raw: dict[str, Any] | None) -> scanclean.PageEdit:
    if not isinstance(raw, dict):
        return scanclean.PageEdit()
    crop = raw.get("crop")
    if isinstance(crop, (list, tuple)) and len(crop) == 4:
        try:
            crop = tuple(float(x) for x in crop)  # type: ignore[assignment]
        except (TypeError, ValueError):
            crop = None
    elif crop not in (None, "auto", "none"):
        crop = None
    return scanclean.PageEdit(
        rot=int(raw["rot"]) if raw.get("rot") is not None else None,
        skew=float(raw["skew"]) if raw.get("skew") is not None else None,
        crop=crop,
        enhance=str(raw["enhance"]) if raw.get("enhance") is not None else None,
        brightness=int(raw["brightness"]) if raw.get("brightness") is not None else None,
        contrast=int(raw["contrast"]) if raw.get("contrast") is not None else None,
        keep=bool(raw["keep"]) if raw.get("keep") is not None else None,
    )


def _parse_analysis(raw: dict[str, Any] | None) -> scanclean.PageAnalysis | None:
    if not isinstance(raw, dict):
        return None
    crop = raw.get("crop")
    if isinstance(crop, (list, tuple)) and len(crop) == 4:
        try:
            crop = tuple(float(x) for x in crop)
        except (TypeError, ValueError):
            crop = None
    else:
        crop = None
    return scanclean.PageAnalysis(
        rot=int(raw.get("rot", 0) or 0),
        skew=float(raw.get("skew", 0.0) or 0.0),
        crop=crop,
        ink=float(raw.get("ink", 0.0) or 0.0),
        blank=bool(raw.get("blank", False)),
        native=bool(raw.get("native", False)),
        dark_edges=bool(raw.get("dark_edges", False)),
    )


def _serialize_analysis(ana: scanclean.PageAnalysis | None) -> dict[str, Any] | None:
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


def _build_print_settings(ctx, raw: dict[str, Any] | None) -> printing.PrintSettings:
    ps = printing.PrintSettings(libreoffice_cmd=ctx.settings.get("ocr.libreoffice_cmd", ""))
    if not isinstance(raw, dict):
        return ps
    for f in fields(printing.PrintSettings):
        if f.name not in raw:
            continue
        val = raw[f.name]
        if f.name in ("margin_left_mm", "margin_top_mm", "margin_right_mm", "margin_bottom_mm"):
            setattr(ps, f.name, float(val) if val not in (None, "") else None)
            continue
        cur = getattr(ps, f.name)
        if isinstance(cur, bool):
            setattr(ps, f.name, bool(val))
        elif isinstance(cur, int):
            setattr(ps, f.name, int(val))
        elif isinstance(cur, float):
            setattr(ps, f.name, float(val))
        elif val is not None:
            setattr(ps, f.name, str(val))
    return ps


def register_routes(router, ctx) -> None:
    from .server import ApiError, RequestContext

    def handle_meta(req: RequestContext) -> dict[str, Any]:
        p = validate_safe_path(req.q("path", ""), must_be_file=True)
        kind = ctx.renderer.kind(p)
        size = p.stat().st_size
        pages = 0
        width, height = 0.0, 0.0
        visual = False
        err = ""
        try:
            pages = ctx.renderer.page_count(p)
            width, height = ctx.renderer.page_size(p, 0)
            visual = pages > 0
        except PreviewUnavailable as exc:
            err = str(exc)
        return {
            "path": str(p),
            "name": p.name,
            "ext": p.suffix.lower(),
            "kind": kind,
            "size": size,
            "pages": pages,
            "width": width,
            "height": height,
            "visual": visual,
            "error": err,
        }

    router.get("/api/preview/meta", handle_meta)

    def handle_page(req: RequestContext) -> None:
        p = validate_safe_path(req.q("path", ""), must_be_file=True)
        page = max(0, req.q_int("page", 0))
        width = max(60, min(3200, req.q_int("width", 900)))
        rot = req.q_int("rot", 0) % 360
        fmt = req.q("fmt", "png")
        try:
            img = ctx.renderer.render(p, page=page, width=width, rotation=rot)
        except PreviewUnavailable as exc:
            raise ApiError(422, str(exc), "preview_unavailable") from exc
        data, ctype = _encode_pil(img, fmt=fmt)
        req.send_bytes(data, ctype, extra_headers={"Cache-Control": "private, max-age=60"})

    router.get("/api/preview/page", handle_page)

    def handle_thumb(req: RequestContext) -> None:
        p = validate_safe_path(req.q("path", ""), must_be_file=True)
        page = max(0, req.q_int("page", 0))
        size = max(40, min(600, req.q_int("size", ctx.settings.get_int("preview.thumb_size", 140))))
        rot = req.q_int("rot", 0) % 360
        fmt = req.q("fmt", "jpeg")
        try:
            img = ctx.renderer.thumbnail(p, page=page, size=size, rotation=rot)
        except PreviewUnavailable as exc:
            raise ApiError(422, str(exc), "preview_unavailable") from exc
        data, ctype = _encode_pil(img, fmt=fmt, quality=84)
        req.send_bytes(data, ctype, extra_headers={"Cache-Control": "private, max-age=120"})

    router.get("/api/preview/thumb", handle_thumb)

    def handle_text(req: RequestContext) -> dict[str, Any]:
        p = validate_safe_path(req.q("path", ""), must_be_file=True)
        use_ocr = req.q_bool("ocr", False)
        max_chars = max(1000, min(2_000_000, req.q_int("max_chars", 200_000)))
        cfg = ocr_core.OcrConfig.from_settings(ctx.settings)
        info = read_document(p, cfg, ReadOptions(ocr=use_ocr))
        text = info.text[:max_chars] if info.text else ""
        return {
            "path": str(p),
            "name": p.name,
            "kind": info.kind,
            "pages": info.pages,
            "text": text,
            "truncated": len(info.text or "") > max_chars,
            "page_texts": info.page_texts,
            "used_ocr": info.used_ocr,
            "error": info.error,
        }

    router.get("/api/preview/text", handle_text)

    def handle_scanclean(req: RequestContext) -> Any:
        body = req.json_body()
        p = validate_safe_path(body.get("path", ""), must_be_file=True)
        page = max(0, int(body.get("page", 0) or 0))
        view = str(body.get("view") or "result").strip().lower()
        max_side = max(120, min(2400, int(body.get("max_side", 1000) or 1000)))
        fmt = str(body.get("fmt") or "jpeg").strip().lower()
        resp_mode = str(body.get("response") or "json").strip().lower()

        spec = _parse_clean_spec(ctx, body.get("spec"))
        edit = _parse_page_edit(body.get("edit"))
        ana = _parse_analysis(body.get("analysis"))
        try:
            small = scanclean.load_page(p, index=page, dpi=spec.dpi, max_side=max_side)
            if ana is None and body.get("analyse", False):
                cfg = ocr_core.OcrConfig.from_settings(ctx.settings)
                ana = scanclean.analyse_image(small, spec, cfg)
            crop_box = None
            if view == "original":
                img = scanclean.preview_image(small, spec, ana, edit, original=True)
            elif view == "edit":
                img, crop_box = scanclean.geometry(small, spec, ana, edit, with_crop=False)
            else:
                img = scanclean.preview_image(small, spec, ana, edit, original=False)
        except scanclean.CleanError as exc:
            raise ApiError(422, str(exc), "scanclean_error") from exc
        except IndexError as exc:
            raise ApiError(400, f"Page {page + 1} out of range.") from exc

        eff = scanclean.effective(spec, ana, edit)
        data, ctype = _encode_pil(img, fmt=fmt, quality=88)
        if resp_mode == "image":
            meta_hdr = json.dumps(
                {
                    "effective": eff,
                    "crop_box": list(crop_box) if crop_box else None,
                    "analysis": _serialize_analysis(ana),
                    "width": img.width,
                    "height": img.height,
                }
            )
            req.send_bytes(data, ctype, extra_headers={"X-ScanClean-Meta": meta_hdr})
            return None
        return {
            "path": str(p),
            "page": page,
            "view": view,
            "width": img.width,
            "height": img.height,
            "mime": ctype,
            "image_base64": base64.b64encode(data).decode("ascii"),
            "effective": eff,
            "crop_box": list(crop_box) if crop_box else None,
            "analysis": _serialize_analysis(ana),
        }

    router.post("/api/preview/scanclean", handle_scanclean)

    def handle_print_preview(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        raw_items = body.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise ApiError(400, "No print items provided.")
        items: list[printing.PrintItem] = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            p = validate_safe_path(it.get("path", ""), must_be_file=True)
            items.append(
                printing.PrintItem(
                    path=p,
                    label=str(it.get("label") or ""),
                    copies=int(it.get("copies", 0) or 0),
                    page_range=str(it.get("page_range") or ""),
                    enabled=bool(it.get("enabled", True)),
                    page_count=it.get("page_count"),
                )
            )
        ps = _build_print_settings(ctx, body.get("settings"))
        excluded = {int(x) for x in (body.get("excluded_sheets") or [])}
        sheet_offset = max(0, int(body.get("sheet_offset", 0) or 0))
        allow_empty = bool(body.get("allow_empty", False))

        tmp_dir = (data_dir() / "tmp" / "print_previews").resolve()
        tmp_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(
            json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:12]
        out_pdf = tmp_dir / f"preview_{digest}_{uuid.uuid4().hex[:6]}.pdf"
        try:
            composed = printing.compose_print_pdf(
                items,
                ps,
                out_pdf,
                excluded_sheets=excluded or None,
                sheet_offset=sheet_offset,
                allow_empty=allow_empty,
            )
        except printing.PrintError as exc:
            raise ApiError(422, str(exc), "print_error") from exc

        return {
            "pdf_path": str(composed.pdf_path),
            "total_sheets": composed.total_sheets,
            "source_pages": composed.source_pages,
            "unfiltered_sheets": composed.unfiltered_sheets,
            "sheet_labels": composed.sheet_labels,
            "sheet_groups": [list(g) for g in composed.sheet_groups],
            "skipped": [list(s) for s in composed.skipped],
            "file_pages": composed.file_pages,
            "download_url": req.download_url(composed.pdf_path),
        }

    router.post("/api/preview/print", handle_print_preview)
