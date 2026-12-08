"""Tool API route registration and shared Tk-free helpers for UtilsHub Web Backend."""
from __future__ import annotations

import base64
import binascii
import importlib
import logging
from pathlib import Path
from typing import Any

from ..fs_api import stage_upload_bytes, validate_safe_path

log = logging.getLogger(__name__)

M3A_MODULES = (
    "home_api",
    "visa_api",
    "cv_sorter_api",
    "docpacker_api",
    "candidate_lookup_api",
)

M3B_MODULES = (
    "file_picker_api",
    "cleanup_api",
    "pdf_desk_api",
    "extract_api",
    "match_api",
    "automation_api",
)


def extract_request_paths(req, *, allow_dirs: bool = True, field_name: str = "paths") -> tuple[list[Path], dict[str, Any]]:
    """Accept server `path` / `paths` JSON OR `multipart/form-data` / base64 uploads.

    Returns `(paths, body_dict)`.
    """
    from ..server import ApiError

    ctype = (req.headers.get("Content-Type") or "").lower()
    if "multipart/form-data" in ctype:
        parts = req.multipart_parts()
        out: list[Path] = []
        meta: dict[str, Any] = {}
        batch_id = req.q("batch_id", "")
        for part in parts:
            if not part.filename:
                val = part.data.decode("utf-8", errors="replace")
                if part.name == "batch_id":
                    batch_id = val
                elif part.name:
                    meta[part.name] = val
        for part in parts:
            if not part.filename:
                continue
            out.append(stage_upload_bytes(part.filename, part.data, batch_id=batch_id))
        return out, meta

    body = req.json_body()
    if not isinstance(body, dict):
        raise ApiError(400, "Expected JSON object payload.")

    out = []
    files = body.get("files")
    if isinstance(files, list) and files:
        batch_id = str(body.get("batch_id") or "")
        for item in files:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "upload.bin")
            b64 = str(item.get("content_base64") or item.get("data") or "")
            if "," in b64 and b64.startswith("data:"):
                b64 = b64.split(",", 1)[1]
            try:
                raw = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ApiError(400, f"Invalid base64 payload for '{name}'.") from exc
            out.append(stage_upload_bytes(name, raw, batch_id=batch_id))

    raw_list = body.get(field_name)
    if raw_list is None and "path" in body and body.get("path"):
        raw_list = [body.get("path")]
    if isinstance(raw_list, (str, Path)):
        raw_list = [raw_list]
    if isinstance(raw_list, list):
        for raw in raw_list:
            s = str(raw or "").strip()
            if not s:
                continue
            if allow_dirs:
                p = validate_safe_path(s, must_exist=True)
            else:
                p = validate_safe_path(s, must_be_file=True)
            out.append(p)
    return out, body


def append_csv_headless(ctx, path_str: str, records: list[dict], *, timestamp: bool = True, tool: str = "") -> bool:
    """Tk-free equivalent of `Tool.append_rows(..., quiet=True)`."""
    from ...core.appendfile import AppendError, append_records, flush_pending, pending_path

    path = (path_str or "").strip()
    if not path or not records:
        return False
    try:
        moved = flush_pending(path)
        if moved:
            ctx.log(f"Added {moved} waiting row(s) to {path}", "ok", tool=tool)
        n = append_records(path, records, timestamp=timestamp)
        ctx.log(f"Added {n} row(s) to {path}", "ok", tool=tool)
        return True
    except AppendError as exc:
        try:
            append_records(pending_path(path), records, timestamp=timestamp)
            ctx.log(
                f"{exc} The row was kept in {pending_path(path).name} and will be added later.",
                "warn",
                tool=tool,
            )
            return True
        except AppendError:
            ctx.log(str(exc), "error", tool=tool)
            return False


def register_all_tool_routes(router, ctx) -> None:
    """Register all M3A and M3B tool API modules."""
    pkg = __package__
    for name in M3A_MODULES:
        mod = importlib.import_module(f"{pkg}.{name}")
        mod.register_routes(router, ctx)

    for name in M3B_MODULES:
        fqn = f"{pkg}.{name}"
        try:
            mod = importlib.import_module(fqn)
        except ModuleNotFoundError as exc:
            if exc.name == fqn:
                continue
            raise
        mod.register_routes(router, ctx)
