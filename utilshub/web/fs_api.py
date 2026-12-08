"""Local filesystem API: isolated-subprocess OS pickers, directory browser, upload staging, open/reveal/download."""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import string
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from ..core.settings import data_dir
from ..core.system import IS_WINDOWS, open_path, reveal
from ..core.textutil import parse_ext_list, sanitize_filename

_PICKER_SCRIPT = r"""
import json, sys, traceback
payload = json.loads(sys.stdin.read() or "{}")
mode = payload.get("mode", "files")
try:
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    kw = {}
    if payload.get("title"):
        kw["title"] = str(payload["title"])
    if payload.get("initialdir"):
        kw["initialdir"] = str(payload["initialdir"])
    fts = payload.get("filetypes")
    if isinstance(fts, list) and fts:
        kw["filetypes"] = [(str(a), str(b)) for a, b in fts if isinstance(a, str) or True]
    if mode == "folder":
        res = filedialog.askdirectory(**kw)
        print(json.dumps({"ok": True, "path": res or "", "cancelled": not bool(res)}))
    elif mode == "save":
        if payload.get("initialfile"):
            kw["initialfile"] = str(payload["initialfile"])
        if payload.get("defaultextension"):
            kw["defaultextension"] = str(payload["defaultextension"])
        if "confirmoverwrite" in payload:
            kw["confirmoverwrite"] = bool(payload["confirmoverwrite"])
        res = filedialog.asksaveasfilename(**kw)
        print(json.dumps({"ok": True, "path": res or "", "cancelled": not bool(res)}))
    else:
        if payload.get("multiple", True):
            res = filedialog.askopenfilenames(**kw)
            paths = [str(p) for p in (res or []) if str(p)]
        else:
            res = filedialog.askopenfilename(**kw)
            paths = [str(res)] if res else []
        print(json.dumps({"ok": True, "paths": paths, "cancelled": not bool(paths)}))
    try:
        root.destroy()
    except Exception:
        pass
except Exception as exc:
    print(json.dumps({"ok": False, "unavailable": True, "reason": str(exc) or exc.__class__.__name__}))
"""


def validate_safe_path(
    raw: str,
    *,
    must_exist: bool = False,
    must_be_file: bool = False,
    must_be_dir: bool = False,
) -> Path:
    """Validate user-supplied local path (rejects empty paths and null bytes)."""
    from .server import ApiError

    text = str(raw or "").strip()
    if not text:
        raise ApiError(400, "Path is required.")
    if "\x00" in text:
        raise ApiError(400, "Invalid path containing null byte.")
    p = Path(text)
    if must_be_file:
        if not p.exists() or not p.is_file():
            raise ApiError(404, f"File not found: {p.name or text}")
    elif must_be_dir:
        if not p.exists() or not p.is_dir():
            raise ApiError(404, f"Folder not found: {p.name or text}")
    elif must_exist:
        if not p.exists():
            raise ApiError(404, f"Path not found: {p.name or text}")
    return p


def _sanitize_batch_id(batch_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(batch_id or ""))
    return cleaned[:48] or uuid.uuid4().hex[:12]


def _safe_upload_filename(raw_name: str) -> str:
    leaf = str(raw_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    clean = sanitize_filename(leaf)
    if not clean or clean in (".", ".."):
        return "upload.bin"
    return clean


def stage_upload_bytes(filename: str, data: bytes, batch_id: str = "") -> Path:
    """Persist uploaded bytes strictly under `data_dir() / 'tmp' / 'uploads' / <batch_id>`."""
    bid = _sanitize_batch_id(batch_id)
    uploads_root = (data_dir() / "tmp" / "uploads").resolve()
    batch_dir = (uploads_root / bid).resolve()
    if not batch_dir.is_relative_to(uploads_root):
        raise ValueError("Invalid upload batch path.")
    batch_dir.mkdir(parents=True, exist_ok=True)

    safe_name = _safe_upload_filename(filename)
    candidate = (batch_dir / safe_name).resolve()
    if not candidate.is_relative_to(batch_dir):
        safe_name = "upload.bin"
        candidate = (batch_dir / safe_name).resolve()

    if candidate.exists():
        stem = candidate.stem
        suffix = candidate.suffix
        idx = 1
        while True:
            alt = (batch_dir / f"{stem}_{idx}{suffix}").resolve()
            if not alt.exists() and alt.is_relative_to(batch_dir):
                candidate = alt
                break
            idx += 1

    candidate.write_bytes(data)
    return candidate


def _run_picker_subprocess(mode: str, payload: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
    """Run native OS file/folder/save dialog in an isolated subprocess (never in-process Tk)."""
    inp = json.dumps({"mode": mode, **payload}, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _PICKER_SCRIPT],
            input=inp,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "paths": [] if mode == "files" else None,
            "path": "" if mode != "files" else None,
            "cancelled": True,
            "timed_out": True,
            "unavailable": False,
        }
    except Exception as exc:
        return {
            "paths": [],
            "path": "",
            "cancelled": True,
            "unavailable": True,
            "reason": str(exc),
        }

    out = (proc.stdout or "").strip().splitlines()
    if not out:
        return {
            "paths": [],
            "path": "",
            "cancelled": True,
            "unavailable": True,
            "reason": (proc.stderr or "Picker produced no output.").strip(),
        }
    try:
        data = json.loads(out[-1])
    except ValueError:
        return {
            "paths": [],
            "path": "",
            "cancelled": True,
            "unavailable": True,
            "reason": "Malformed picker response.",
        }
    if not data.get("ok"):
        return {
            "paths": [],
            "path": "",
            "cancelled": True,
            "unavailable": True,
            "reason": data.get("reason", "Native file dialog unavailable."),
        }
    if mode == "files":
        return {"paths": data.get("paths", []), "cancelled": bool(data.get("cancelled", False)), "unavailable": False}
    return {"path": data.get("path", ""), "cancelled": bool(data.get("cancelled", False)), "unavailable": False}


def _common_roots() -> list[dict[str, Any]]:
    home = Path.home()
    candidates = [
        ("Home", home),
        ("Desktop", home / "Desktop"),
        ("Documents", home / "Documents"),
        ("Downloads", home / "Downloads"),
        ("UtilsHub Data", data_dir()),
    ]
    roots: list[dict[str, Any]] = []
    seen: set[str] = set()
    for label, p in candidates:
        if p.is_dir():
            sp = str(p)
            if sp not in seen:
                seen.add(sp)
                roots.append({"name": label, "path": sp, "is_dir": True, "size": 0, "mtime": 0, "ext": ""})
    if IS_WINDOWS:
        for letter in string.ascii_uppercase:
            drive = Path(f"{letter}:\\")
            if drive.exists():
                sp = str(drive)
                if sp not in seen:
                    seen.add(sp)
                    roots.append({"name": sp, "path": sp, "is_dir": True, "size": 0, "mtime": 0, "ext": ""})
    elif Path("/").is_dir():
        if "/" not in seen:
            roots.append({"name": "/", "path": "/", "is_dir": True, "size": 0, "mtime": 0, "ext": ""})
    return roots


def _list_dir_entries(
    folder: Path,
    exts: set[str],
    show_hidden: bool = False,
    query: str = "",
    limit: int = 1000,
) -> list[dict[str, Any]]:
    q = query.strip().casefold()
    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                name = entry.name
                if not show_hidden and name.startswith("."):
                    continue
                if q and q not in name.casefold():
                    continue
                try:
                    is_dir = entry.is_dir()
                    st = entry.stat()
                    size = 0 if is_dir else int(st.st_size)
                    mtime = float(st.st_mtime)
                except OSError:
                    continue
                ext = "" if is_dir else Path(name).suffix.lower()
                if not is_dir and exts and ext not in exts:
                    continue
                rec = {
                    "name": name,
                    "path": entry.path,
                    "is_dir": is_dir,
                    "size": size,
                    "mtime": mtime,
                    "ext": ext,
                }
                if is_dir:
                    dirs.append(rec)
                else:
                    files.append(rec)
    except OSError as exc:
        from .server import ApiError

        raise ApiError(403, f"Could not read folder '{folder}': {exc}") from exc

    dirs.sort(key=lambda r: r["name"].casefold())
    files.sort(key=lambda r: r["name"].casefold())
    return (dirs + files)[:limit]


def register_routes(router, ctx) -> None:
    from .server import ApiError, RequestContext

    def handle_pick_files(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        timeout = max(5, min(300, int(body.get("timeout", 120) or 120)))
        return _run_picker_subprocess("files", body, timeout=timeout)

    def handle_pick_folder(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        timeout = max(5, min(300, int(body.get("timeout", 120) or 120)))
        return _run_picker_subprocess("folder", body, timeout=timeout)

    def handle_pick_save(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        timeout = max(5, min(300, int(body.get("timeout", 120) or 120)))
        return _run_picker_subprocess("save", body, timeout=timeout)

    router.post("/api/fs/pick-files", handle_pick_files)
    router.post("/api/fs/pick-folder", handle_pick_folder)
    router.post("/api/fs/pick-save", handle_pick_save)

    def handle_list(req: RequestContext) -> dict[str, Any]:
        raw_path = req.q("path", "").strip()
        if "\x00" in raw_path:
            raise ApiError(400, "Invalid path containing null byte.")
        if not raw_path:
            return {
                "path": "",
                "parent": "",
                "is_roots": True,
                "entries": _common_roots(),
            }
        folder = validate_safe_path(raw_path, must_be_dir=True)
        exts = parse_ext_list(req.q("filter", ""))
        show_hidden = req.q_bool("show_hidden", False)
        q = req.q("q", "")
        entries = _list_dir_entries(folder, exts, show_hidden=show_hidden, query=q)
        parent = str(folder.parent) if folder.parent != folder else ""
        return {
            "path": str(folder),
            "parent": parent,
            "is_roots": False,
            "entries": entries,
        }

    router.get("/api/fs/list", handle_list)

    def handle_complete(req: RequestContext) -> dict[str, Any]:
        prefix = req.q("prefix", "").strip()
        dirs_only = req.q_bool("dirs_only", False)
        limit = max(1, min(100, req.q_int("limit", 30)))
        if "\x00" in prefix:
            raise ApiError(400, "Invalid path containing null byte.")
        if not prefix:
            items = [{"name": r["name"], "path": r["path"], "is_dir": True} for r in _common_roots()]
            return {"items": items[:limit]}

        p = Path(prefix)
        if prefix.endswith(("/", "\\")) and p.is_dir():
            base_dir = p
            needle = ""
        else:
            base_dir = p.parent
            needle = p.name.casefold()
        if not base_dir.is_dir():
            return {"items": []}

        items: list[dict[str, Any]] = []
        try:
            with os.scandir(base_dir) as it:
                for entry in it:
                    is_dir = entry.is_dir()
                    if dirs_only and not is_dir:
                        continue
                    if needle and not entry.name.casefold().startswith(needle):
                        continue
                    items.append({"name": entry.name, "path": entry.path, "is_dir": is_dir})
        except OSError:
            return {"items": []}
        items.sort(key=lambda r: (not r["is_dir"], r["name"].casefold()))
        return {"items": items[:limit]}

    router.get("/api/fs/complete", handle_complete)

    def handle_upload(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        uploaded: list[dict[str, Any]] = []
        batch_id = _sanitize_batch_id(req.q("batch_id", ""))

        if "multipart/form-data" in ctype:
            parts = req.multipart_parts()
            for part in parts:
                if part.name == "batch_id" and not part.filename:
                    batch_id = _sanitize_batch_id(part.data.decode("utf-8", errors="ignore"))
            for part in parts:
                if not part.filename and part.name != "file":
                    continue
                if not part.filename:
                    continue
                dest = stage_upload_bytes(part.filename, part.data, batch_id=batch_id)
                uploaded.append({"name": dest.name, "path": str(dest), "size": len(part.data)})
        else:
            body = req.json_body()
            if body.get("batch_id"):
                batch_id = _sanitize_batch_id(str(body["batch_id"]))
            files = body.get("files") or []
            if not isinstance(files, list) or not files:
                raise ApiError(400, "No uploaded files provided.")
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
                dest = stage_upload_bytes(name, raw, batch_id=batch_id)
                uploaded.append({"name": dest.name, "path": str(dest), "size": len(raw)})

        if not uploaded:
            raise ApiError(400, "No files found in upload request.")
        return {
            "batch_id": batch_id,
            "files": uploaded,
            "paths": [u["path"] for u in uploaded],
        }

    router.post("/api/fs/upload", handle_upload)

    def handle_open(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        p = validate_safe_path(body.get("path", ""), must_exist=True)
        open_path(p)
        return {"path": str(p)}

    def handle_reveal(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        p = validate_safe_path(body.get("path", ""))
        if not p.exists() and not p.parent.is_dir():
            raise ApiError(404, f"Path not found: {p}")
        reveal(p)
        return {"path": str(p)}

    router.post("/api/fs/open", handle_open)
    router.post("/api/fs/reveal", handle_reveal)

    def handle_download(req: RequestContext) -> None:
        p = validate_safe_path(req.q("path", ""), must_be_file=True)
        inline = req.q_bool("inline", False)
        req.send_file(p, attachment=(not inline))

    router.get("/api/fs/download", handle_download)
