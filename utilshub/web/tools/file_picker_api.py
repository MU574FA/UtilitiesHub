"""File Picker & Print Center Tk-free REST API (`/api/tools/file_picker/*`, `/api/print/*`)."""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import threading
import uuid
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from ...core import printing as P
from ...core.appendfile import AppendError, append_records, flush_pending
from ...core.fileops import transfer
from ...core.fuzzy import name_score, prep_name
from ...core.settings import data_dir
from ...core.sheets import SheetError, cell_text, load_book, write_xlsx
from ...core.textutil import human_size, normalise_name, parse_ext_list, sanitize_filename, split_list
from ..fs_api import stage_upload_bytes, validate_safe_path

MODES = [
    ("exact", "Exact (file name = name)"),
    ("starts", "File name starts with the name"),
    ("contains", "File name contains the name"),
    ("regex", "Each line is a regex"),
    ("fuzzy", "Fuzzy (typos, word order, Arabic spelling)"),
]


@dataclass
class Hit:
    name: str
    path: Path
    score: float = 1.0
    selected: bool = True


def list_files(folder: str | Path, recursive: bool, exts: set[str]) -> list[Path]:
    root = Path(folder)
    it = root.rglob("*") if recursive else root.glob("*")
    out: list[Path] = []
    for p in it:
        try:
            if p.is_file() and (not exts or p.suffix.lower() in exts):
                out.append(p)
        except OSError:
            continue
    return sorted(out)


def find_hits(
    names: list[str],
    files: list[Path],
    mode: str = "contains",
    ignore_case: bool = True,
    threshold: float = 0.8,
    use_fullname: bool = False,
    cancelled=None,
) -> dict[str, list[Hit]]:
    def key(p: Path) -> str:
        return p.name if use_fullname else p.stem

    out: dict[str, list[Hit]] = {n: [] for n in names}
    if mode == "regex":
        flags = re.I if ignore_case else 0
        for n in names:
            try:
                rx = re.compile(n, flags)
            except re.error:
                continue
            out[n] = [Hit(n, f) for f in files if rx.search(key(f))]
        return out
    norm = [(f, normalise_name(key(f))) for f in files]
    if mode == "fuzzy":
        pf = [(f, prep_name(key(f))) for f in files]
        for n in names:
            if cancelled and cancelled():
                break
            pn = prep_name(n)
            if not pn.s:
                continue
            hits = [Hit(n, f, s) for f, p in pf if (s := name_score(pn, p)) >= threshold]
            out[n] = sorted(hits, key=lambda h: -h.score)
        return out
    for n in names:
        nn = normalise_name(n) if ignore_case else n
        if not nn:
            continue
        for f, fn in norm:
            hay = fn if ignore_case else key(f)
            if (
                (mode == "exact" and hay == nn)
                or (mode == "starts" and hay.startswith(nn))
                or (mode == "contains" and nn in hay)
            ):
                out[n].append(Hit(n, f))
    return out


def find_duplicates(files: list[Path], cancelled=None) -> list[list[Path]]:
    by_size: dict[int, list[Path]] = {}
    for f in files:
        try:
            by_size.setdefault(f.stat().st_size, []).append(f)
        except OSError:
            pass
    groups: list[list[Path]] = []
    for size, same in by_size.items():
        if len(same) < 2 or size == 0:
            continue
        by_hash: dict[str, list[Path]] = {}
        for f in same:
            if cancelled and cancelled():
                return groups
            h = hashlib.sha1()
            try:
                with open(f, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
            except OSError:
                continue
            by_hash.setdefault(h.hexdigest(), []).append(f)
        groups += [g for g in by_hash.values() if len(g) > 1]
    return groups


def _load_print_settings(ctx, prefix: str = "file_picker.print_") -> P.PrintSettings:
    g = ctx.settings.get
    gb = ctx.settings.get_bool
    gi = ctx.settings.get_int
    base_margin = max(0.0, float(g(prefix + "margin_mm", 6.0) or 6.0))

    def _m(key: str) -> float:
        raw = g(prefix + key, None)
        return base_margin if raw is None or raw == "" else max(0.0, float(raw))

    return P.PrintSettings(
        printer=str(g(prefix + "printer", "") or ""),
        copies=max(1, gi(prefix + "copies", 1)),
        collate=gb(prefix + "collate", True),
        duplex=str(g(prefix + "duplex", "simplex") or "simplex"),
        color_mode=str(g(prefix + "color_mode", "color") or "color"),
        orientation=str(g(prefix + "orientation", "auto") or "auto"),
        paper_size=str(g(prefix + "paper_size", "default") or "default"),
        scale_mode=str(g(prefix + "scale_mode", "fit") or "fit"),
        margin_mm=base_margin,
        margin_left_mm=_m("margin_left_mm"),
        margin_top_mm=_m("margin_top_mm"),
        margin_right_mm=_m("margin_right_mm"),
        margin_bottom_mm=_m("margin_bottom_mm"),
        nup=int(g(prefix + "nup", 1) or 1),
        nup_border=gb(prefix + "nup_border", True),
        page_scope=str(g(prefix + "page_scope", "all") or "all"),
        page_range=str(g(prefix + "page_range", "") or ""),
        page_subset=str(g(prefix + "page_subset", "all") or "all"),
        reverse_order=gb(prefix + "reverse_order", False),
        separator=str(g(prefix + "separator", "none") or "none"),
        header_text=str(g(prefix + "header_text", "") or ""),
        footer_text=str(g(prefix + "footer_text", "") or ""),
        job_mode=str(g(prefix + "job_mode", "combined") or "combined"),
        method=str(g(prefix + "method", "direct") or "direct"),
        delay_seconds=max(0.0, float(g(prefix + "delay_seconds", 0.0) or 0.0)),
        wait_for_job=gb(prefix + "wait_for_job", False),
        dpi=max(72, gi(prefix + "dpi", 200)),
        libreoffice_cmd=str(g("ocr.libreoffice_cmd", "") or ""),
    )


def _save_print_settings(ctx, s: P.PrintSettings, prefix: str = "file_picker.print_") -> None:
    for k in (
        "printer",
        "copies",
        "collate",
        "duplex",
        "color_mode",
        "orientation",
        "paper_size",
        "scale_mode",
        "margin_mm",
        "margin_left_mm",
        "margin_top_mm",
        "margin_right_mm",
        "margin_bottom_mm",
        "nup",
        "nup_border",
        "page_scope",
        "page_range",
        "page_subset",
        "reverse_order",
        "separator",
        "header_text",
        "footer_text",
        "job_mode",
        "method",
        "delay_seconds",
        "wait_for_job",
        "dpi",
    ):
        ctx.settings.set(prefix + k, getattr(s, k))


def _serialize_print_settings(s: P.PrintSettings) -> dict[str, Any]:
    ml, mt, mr, mb = s.margins_mm()
    return {
        "printer": s.printer,
        "copies": s.copies,
        "collate": s.collate,
        "duplex": s.duplex,
        "color_mode": s.color_mode,
        "orientation": s.orientation,
        "paper_size": s.paper_size,
        "scale_mode": s.scale_mode,
        "margin_mm": s.margin_mm,
        "margin_left_mm": ml,
        "margin_top_mm": mt,
        "margin_right_mm": mr,
        "margin_bottom_mm": mb,
        "nup": s.nup,
        "nup_border": s.nup_border,
        "page_scope": s.page_scope,
        "page_range": s.page_range,
        "page_subset": s.page_subset,
        "reverse_order": s.reverse_order,
        "separator": s.separator,
        "header_text": s.header_text,
        "footer_text": s.footer_text,
        "job_mode": s.job_mode,
        "method": s.method,
        "delay_seconds": s.delay_seconds,
        "wait_for_job": s.wait_for_job,
        "dpi": s.dpi,
    }


def _merge_print_settings(ctx, base: P.PrintSettings, raw: dict[str, Any] | None) -> P.PrintSettings:
    if not isinstance(raw, dict):
        return base
    out = P.PrintSettings(**base.__dict__)
    for f in fields(P.PrintSettings):
        if f.name not in raw:
            continue
        val = raw[f.name]
        if f.name in ("margin_left_mm", "margin_top_mm", "margin_right_mm", "margin_bottom_mm"):
            setattr(out, f.name, float(val) if val not in (None, "") else None)
            continue
        cur = getattr(out, f.name)
        if isinstance(cur, bool):
            setattr(out, f.name, bool(val))
        elif isinstance(cur, int):
            setattr(out, f.name, int(val))
        elif isinstance(cur, float):
            setattr(out, f.name, float(val))
        elif val is not None:
            setattr(out, f.name, str(val))
    out.libreoffice_cmd = str(ctx.settings.get("ocr.libreoffice_cmd", "") or "")
    return out


class FilePickerController:
    """Headless File Picker + Print Center controller."""

    id = "file_picker"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.hits: dict[str, list[Hit]] = {}
        self.rows: dict[str, Hit] = {}
        self.missing: list[str] = []
        self.last_scanned_files: int = 0
        self.last_summary: str = ""

        # Print Center state
        self.print_items: list[P.PrintItem] = []
        self.print_status: dict[int, str] = {}
        self.excluded_sheets: set[int] = set()
        self.failed_indices: list[int] = []
        self.last_preview: dict[str, Any] | None = None
        self.is_printing: bool = False
        self._cancel_ev = threading.Event()

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"file_picker.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"file_picker.{key}", value)

    def names(self) -> list[str]:
        raw = str(self._get("names", "") or "")
        seen: set[str] = set()
        out: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if line and line.lower() not in seen:
                seen.add(line.lower())
                out.append(line)
        return out

    def set_names(self, names: list[str], append: bool = False) -> list[str]:
        cur = self.names() if append else []
        merged = cur + [str(n).strip() for n in names if str(n).strip()]
        self._put("names", "\n".join(merged))
        return self.names()

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        if not paths:
            return
        p = Path(paths[0])
        if p.is_dir():
            self._put("source", str(p))
        elif p.is_file():
            self.load_names_from_file(p)

    def load_names_from_file(
        self,
        path: Path,
        sheet: str = "",
        header_row: int = 1,
        column: str = "",
        append: bool = False,
    ) -> dict[str, Any]:
        ext = path.suffix.lower()
        if ext == ".txt":
            loaded = [
                line.strip()
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
            final = self.set_names(loaded, append=append)
            return {
                "needs_column": False,
                "path": str(path),
                "loaded_count": len(loaded),
                "names": final,
                "count": len(final),
            }

        book = load_book(path)
        sheets = book.names
        chosen_sheet = sheet if sheet in sheets else (sheets[0] if sheets else "")
        tbl = book.table(chosen_sheet, max(0, int(header_row or 1) - 1))
        if len(tbl.headers) > 1 and not column:
            return {
                "needs_column": True,
                "path": str(path),
                "sheets": sheets,
                "sheet": tbl.sheet,
                "header_row": header_row,
                "headers": tbl.headers,
            }
        if not tbl.headers:
            loaded = []
        else:
            if column:
                if column not in tbl.headers:
                    raise ValueError(f"Column '{column}' not found in {tbl.sheet}.")
                col_idx = tbl.col(column)
            else:
                col_idx = 0
            loaded = [cell_text(r[col_idx]).strip() for r in tbl.rows if cell_text(r[col_idx]).strip()]
        final = self.set_names(loaded, append=append)
        return {
            "needs_column": False,
            "path": str(path),
            "sheets": sheets,
            "sheet": tbl.sheet,
            "column": column or (tbl.headers[0] if tbl.headers else ""),
            "loaded_count": len(loaded),
            "names": final,
            "count": len(final),
        }

    def _serialize_row(self, iid: str, h: Hit) -> dict[str, Any]:
        try:
            sz = h.path.stat().st_size
            sz_str = human_size(sz)
        except OSError:
            sz = 0
            sz_str = ""
        return {
            "id": iid,
            "sel": bool(h.selected),
            "name": h.name,
            "file": h.path.name,
            "path": str(h.path),
            "score": round(h.score, 4),
            "score_pct": f"{h.score * 100:.0f}%",
            "size": sz,
            "size_str": sz_str,
            "folder": str(h.path.parent),
            "missing": False,
        }

    def state(self) -> dict[str, Any]:
        with self._lock:
            rows = [self._serialize_row(iid, h) for iid, h in self.rows.items()]
            selected_count = sum(1 for h in self.rows.values() if h.selected)
            names_list = self.names()
            return {
                "tool_id": self.id,
                "settings": {
                    "source": str(self._get("source", "") or ""),
                    "dest": str(self._get("dest", "") or ""),
                    "recursive": bool(self._get("recursive", True)),
                    "extensions": str(self._get("extensions", "") or ""),
                    "mode": str(self._get("mode", "contains") or "contains"),
                    "threshold": int(self._get("threshold", 85) or 85),
                    "ignore_case": bool(self._get("ignore_case", True)),
                    "use_fullname": bool(self._get("use_fullname", False)),
                    "action": str(self._get("action", "copy") or "copy"),
                    "policy": str(self._get("policy", "number") or "number"),
                    "subfolder_per_name": bool(self._get("subfolder_per_name", False)),
                    "names": str(self._get("names", "") or ""),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "modes": [list(m) for m in MODES],
                "names": names_list,
                "names_count": len(names_list),
                "rows": rows,
                "missing": list(self.missing),
                "selected_count": selected_count,
                "scanned_files": self.last_scanned_files,
                "summary": self.last_summary,
                "can_undo": self.ctx.journal.last_undoable(self.id) is not None,
            }

    def stats(self) -> dict[str, Any]:
        return {"Names": len(self.names())}

    def badge(self) -> str:
        return ""

    def run_preview(self, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        ov = overrides or {}
        for k in ("names", "source", "mode", "extensions", "recursive", "ignore_case", "threshold", "use_fullname"):
            if k in ov and ov[k] is not None:
                val = "\n".join(ov[k]) if (k == "names" and isinstance(ov[k], list)) else ov[k]
                self._put(k, val)
        names = self.names()
        if not names:
            raise ValueError("Add some names first.")
        src = str(self._get("source", "") or "").strip()
        if not src or not Path(src).is_dir():
            raise ValueError("Choose an existing source folder.")
        mode = str(self._get("mode", "contains") or "contains")
        exts = parse_ext_list(str(self._get("extensions", "") or ""))
        rec = bool(self._get("recursive", True))
        ic = bool(self._get("ignore_case", True))
        th = float(self._get("threshold", 85) or 85) / 100.0
        full = bool(self._get("use_fullname", False))

        files = list_files(src, rec, exts)
        hits = find_hits(names, files, mode, ic, th, full)
        with self._lock:
            self.hits = hits
            self.rows = {}
            self.missing = [n for n, hs in hits.items() if not hs]
            idx = 0
            for _name, hs in hits.items():
                for h in hs:
                    self.rows[f"r{idx}"] = h
                    idx += 1
            self.last_scanned_files = len(files)
            found = len(hits) - len(self.missing)
            self.last_summary = (
                f"{len(files)} files scanned • {found}/{len(hits)} names found • "
                f"{len(self.rows)} files • {len(self.missing)} missing"
            )
        self.ctx.log(f"Preview: {found}/{len(hits)} names have files", tool=self.id)
        return self.state()

    def toggle_rows(self, row_ids: list[str] | None = None, selected: bool | None = None) -> dict[str, Any]:
        with self._lock:
            if not self.rows:
                return self.state()
            targets = list(self.rows.keys()) if (not row_ids or "all" in row_ids) else [i for i in row_ids if i in self.rows]
            for iid in targets:
                h = self.rows[iid]
                h.selected = (not h.selected) if selected is None else bool(selected)
        return self.state()

    def run_apply(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        for k in ("dest", "action", "policy", "subfolder_per_name"):
            if k in body and body[k] is not None:
                self._put(k, body[k])
        dest = str(self._get("dest", "") or "").strip()
        if not dest:
            raise ValueError("Choose a destination folder.")
        action = str(self._get("action", "copy") or "copy")
        policy = str(self._get("policy", "number") or "number")
        per = bool(self._get("subfolder_per_name", False))
        ids = body.get("ids")
        with self._lock:
            if isinstance(ids, list) and ids:
                chosen = [self.rows[i] for i in ids if i in self.rows]
            else:
                chosen = [h for h in self.rows.values() if h.selected]
        if not chosen:
            raise ValueError("Nothing is ticked.")

        ok = 0
        skipped = 0
        errors: list[dict[str, str]] = []
        dest_paths: list[str] = []
        for h in chosen:
            folder = Path(dest) / re.sub(r'[\\/:*?"<>|]+', "_", h.name) if per else Path(dest)
            try:
                t = transfer(h.path, folder, None, action, policy, self.ctx.journal, self.id, note=h.name)
                if t is None:
                    skipped += 1
                else:
                    ok += 1
                    dest_paths.append(str(t))
            except OSError as exc:
                errors.append({"file": h.path.name, "error": str(exc)})

        verb = "moved" if action == "move" else "copied"
        msg = f"{ok} file(s) {verb}" + (f", skipped {skipped}" if skipped else "")
        self.ctx.log(msg, "ok" if ok else "warn", tool=self.id)
        self.ctx.notify(msg, "ok" if ok else "warn")
        return {
            "applied": ok,
            "skipped": skipped,
            "action": action,
            "dest": dest,
            "dest_paths": dest_paths,
            "errors": errors,
            "state": self.state(),
        }

    def run_duplicates(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        for k in ("source", "extensions", "recursive"):
            if k in body and body[k] is not None:
                self._put(k, body[k])
        src = str(self._get("source", "") or "").strip()
        if not src or not Path(src).is_dir():
            raise ValueError("Choose a source folder first.")
        exts = parse_ext_list(str(self._get("extensions", "") or ""))
        rec = bool(self._get("recursive", True))
        files = list_files(src, rec, exts)
        groups = find_duplicates(files)
        with self._lock:
            self.hits = {}
            self.rows = {}
            self.missing = []
            idx = 0
            for gi, g in enumerate(groups, 1):
                lbl = f"duplicate group {gi}"
                for f in g:
                    h = Hit(lbl, f, 1.0, selected=(f is not g[0]))
                    self.hits.setdefault(lbl, []).append(h)
                    self.rows[f"r{idx}"] = h
                    idx += 1
            self.last_scanned_files = len(files)
            self.last_summary = (
                f"{len(groups)} group(s) of identical files. The first of each group is un-ticked (kept)."
            )
        return {
            "groups_count": len(groups),
            "groups": [[str(p) for p in g] for g in groups],
            "state": self.state(),
        }

    # ------------------------------------------------------------------ Print Center helpers
    def _resolve_print_items(self, raw_items: Any) -> list[P.PrintItem]:
        if isinstance(raw_items, list) and raw_items:
            out: list[P.PrintItem] = []
            for idx, it in enumerate(raw_items):
                if isinstance(it, str):
                    p = validate_safe_path(it, must_be_file=True)
                    out.append(P.PrintItem(path=p, label=p.stem))
                elif isinstance(it, dict):
                    p = validate_safe_path(it.get("path", ""), must_be_file=True)
                    out.append(
                        P.PrintItem(
                            path=p,
                            label=str(it.get("label") or p.stem),
                            copies=max(0, int(it.get("copies", 0) or 0)),
                            page_range=str(it.get("page_range") or ""),
                            enabled=bool(it.get("enabled", True)),
                            page_count=it.get("page_count"),
                        )
                    )
            self.print_items = out
            return out
        if self.print_items:
            return self.print_items
        with self._lock:
            chosen = [h for h in self.rows.values() if h.selected]
        if chosen:
            self.print_items = [P.PrintItem(path=h.path, label=h.name) for h in chosen]
            return self.print_items
        return []

    @staticmethod
    def _serialize_print_items(items: list[P.PrintItem], status_map: dict[int, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, it in enumerate(items):
            out.append(
                {
                    "index": idx,
                    "path": str(it.path),
                    "name": it.path.name,
                    "label": it.label,
                    "copies": it.copies,
                    "page_range": it.page_range,
                    "enabled": it.enabled,
                    "page_count": it.page_count,
                    "status": status_map.get(idx, "Ready" if it.enabled else "Skipped"),
                }
            )
        return out


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    ctl = FilePickerController(ctx)
    ctx.register_controller(ctl.id, ctl)

    # ------------------------------------------------------------------ File Picker routes
    router.get("/api/tools/file_picker/state", lambda _req: ctl.state())

    def handle_names_from_file(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        sheet = req.q("sheet", "")
        column = req.q("column", "")
        header_row = max(1, req.q_int("header_row", 1))
        append = req.q_bool("append", False)
        p: Path | None = None

        if "multipart/form-data" in ctype:
            parts = req.multipart_parts()
            for part in parts:
                if not part.filename:
                    val = part.data.decode("utf-8", errors="ignore").strip()
                    if part.name == "sheet":
                        sheet = val
                    elif part.name == "column":
                        column = val
                    elif part.name == "header_row" and val.isdigit():
                        header_row = max(1, int(val))
                    elif part.name == "append":
                        append = val.lower() in ("1", "true", "yes", "on")
            for part in parts:
                if part.filename:
                    p = stage_upload_bytes(part.filename, part.data, batch_id="fp_names")
                    break
            if p is None:
                raise ApiError(400, "No uploaded file found.")
        else:
            body = req.json_body()
            sheet = str(body.get("sheet") or sheet)
            column = str(body.get("column") or column)
            header_row = max(1, int(body.get("header_row") or header_row or 1))
            append = bool(body.get("append", append))
            if body.get("path"):
                p = validate_safe_path(body["path"], must_be_file=True)
            elif body.get("content_base64"):
                fname = str(body.get("filename") or "names.xlsx")
                b64 = str(body["content_base64"])
                if "," in b64 and b64.startswith("data:"):
                    b64 = b64.split(",", 1)[1]
                try:
                    raw = base64.b64decode(b64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ApiError(400, f"Invalid base64 payload: {exc}") from exc
                p = stage_upload_bytes(fname, raw, batch_id="fp_names")
            elif body.get("content") is not None:
                fname = str(body.get("filename") or "names.txt")
                p = stage_upload_bytes(fname, str(body["content"]).encode("utf-8"), batch_id="fp_names")
            else:
                raise ApiError(400, "Provide 'path', 'content', 'content_base64', or multipart file upload.")

        try:
            res = ctl.load_names_from_file(p, sheet=sheet, header_row=header_row, column=column, append=append)
        except (SheetError, OSError, ValueError) as exc:
            raise ApiError(422, str(exc), "names_load_error") from exc
        res["state"] = ctl.state()
        return res

    router.post("/api/tools/file_picker/names/from-file", handle_names_from_file)

    def handle_preview(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        try:
            return ctl.run_preview(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/file_picker/preview", handle_preview)

    def handle_toggle_row(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = body.get("ids")
        if ids is None and body.get("id") is not None:
            ids = [str(body["id"])]
        elif isinstance(ids, list):
            ids = [str(i) for i in ids]
        sel = body.get("selected")
        return ctl.toggle_rows(ids, selected=None if sel is None else bool(sel))

    router.post("/api/tools/file_picker/toggle-row", handle_toggle_row)

    def handle_apply(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        try:
            return ctl.run_apply(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/file_picker/apply", handle_apply)

    def handle_undo(_req: RequestContext) -> dict[str, Any]:
        e = ctx.journal.last_undoable(ctl.id)
        if not e:
            raise ApiError(404, "Nothing to undo.")
        ok, why = ctx.journal.can_undo(e)
        if not ok:
            raise ApiError(400, why)
        msg = ctx.journal.undo(e)
        ctx.log(msg, "ok", tool=ctl.id)
        return {"message": msg, "state": ctl.state()}

    router.post("/api/tools/file_picker/undo", handle_undo)

    def handle_duplicates(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        try:
            return ctl.run_duplicates(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/file_picker/duplicates", handle_duplicates)

    def handle_export_missing(req: RequestContext) -> dict[str, Any]:
        with ctl._lock:
            if not ctl.hits:
                raise ApiError(400, "Run a preview first.")
            found = [
                [h.name, h.path.name, f"{h.score * 100:.0f}%", str(h.path.parent)]
                for hs in ctl.hits.values()
                for h in hs
            ]
            missing_rows = [[n] for n in ctl.missing]
        body = req.json_body()
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        if dest_raw:
            dest = validate_safe_path(dest_raw)
        else:
            out_dir = str(ctl._get("dest", "") or "").strip()
            if out_dir and Path(out_dir).is_dir() and not body.get("stage"):
                dest = Path(out_dir) / "file-picker-report.xlsx"
            else:
                dest = ctx.staged_export_path("file-picker-report.xlsx")
        write_xlsx(dest, {"Missing": [["Name"]] + missing_rows, "Found": [["Name", "File", "Match", "Folder"]] + found})
        ctx.log(f"Report saved to {dest}", "ok", tool=ctl.id)
        return {
            "path": str(dest),
            "download_url": req.download_url(dest),
            "missing_count": len(missing_rows),
            "found_count": len(found),
        }

    router.post("/api/tools/file_picker/export-missing", handle_export_missing)

    def handle_add_to_file(req: RequestContext) -> dict[str, Any]:
        with ctl._lock:
            if not ctl.hits:
                raise ApiError(400, "Preview first.")
            recs: list[dict[str, Any]] = []
            for name, hs in ctl.hits.items():
                if not hs:
                    recs.append({"Name": name, "File": "", "Folder": "", "Match %": "", "Found": "no"})
                for h in hs:
                    recs.append(
                        {
                            "Name": name,
                            "File": h.path.name,
                            "Folder": str(h.path.parent),
                            "Match %": f"{h.score * 100:.0f}",
                            "Found": "yes",
                        }
                    )
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or ctl._get("append_file", "") or "").strip()
        if not raw_path:
            dest = ctx.staged_export_path("file-picker-results.csv")
        else:
            dest = validate_safe_path(raw_path)
            if body.get("save_setting"):
                ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/file_picker/add-to-file", handle_add_to_file)

    # ------------------------------------------------------------------ Print Center routes
    def handle_printers(_req: RequestContext) -> dict[str, Any]:
        printers = P.list_printers()
        return {
            "default_printer": P.default_printer(),
            "printers": [
                {
                    "name": p.name,
                    "driver": p.driver,
                    "port": p.port,
                    "status": p.status,
                    "is_default": p.is_default,
                    "is_shared": p.is_shared,
                    "jobs": p.jobs,
                    "comment": p.comment,
                }
                for p in printers
            ],
        }

    router.get("/api/print/printers", handle_printers)

    def handle_get_settings(req: RequestContext) -> dict[str, Any]:
        prefix = req.q("prefix", "file_picker.print_") or "file_picker.print_"
        ps = _load_print_settings(ctx, prefix)
        items = ctl.print_items
        pages, sheets = P.estimate_sheets(items, ps)
        return {
            "prefix": prefix,
            "settings": _serialize_print_settings(ps),
            "choices": {
                "duplex": [list(x) for x in P.DUPLEX_MODES],
                "color_mode": [list(x) for x in P.COLOR_MODES],
                "orientation": [list(x) for x in P.ORIENTATIONS],
                "paper_size": [list(x) for x in P.PAPER_SIZES],
                "scale_mode": [list(x) for x in P.SCALE_MODES],
                "page_scope": [list(x) for x in P.PAGE_SCOPES],
                "page_subset": [list(x) for x in P.PAGE_SUBSETS],
                "separator": [list(x) for x in P.SEPARATOR_MODES],
                "job_mode": [list(x) for x in P.JOB_MODES],
                "method": [list(x) for x in P.PRINT_METHODS],
                "sort_orders": [list(x) for x in P.SORT_ORDERS],
            },
            "items": ctl._serialize_print_items(items, ctl.print_status),
            "excluded_sheets": sorted(ctl.excluded_sheets),
            "failed_indices": list(ctl.failed_indices),
            "printing": ctl.is_printing,
            "estimate": {"pages": pages, "sheets": sheets},
            "preview": ctl.last_preview,
        }

    router.get("/api/print/settings", handle_get_settings)

    def handle_post_settings(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        prefix = str(body.get("prefix") or "file_picker.print_")
        ps = _merge_print_settings(ctx, _load_print_settings(ctx, prefix), body.get("settings") or body)
        _save_print_settings(ctx, ps, prefix)
        if "items" in body:
            ctl._resolve_print_items(body["items"])
            ctl.print_status.clear()
        if "sort_order" in body and body["sort_order"] in dict(P.SORT_ORDERS):
            ctl.print_items = P.sort_print_items(ctl.print_items, str(body["sort_order"]))
            ctl.print_status.clear()
        if "excluded_sheets" in body and isinstance(body["excluded_sheets"], list):
            ctl.excluded_sheets = {int(x) for x in body["excluded_sheets"]}
        pages, sheets = P.estimate_sheets(ctl.print_items, ps)
        return {
            "prefix": prefix,
            "settings": _serialize_print_settings(ps),
            "items": ctl._serialize_print_items(ctl.print_items, ctl.print_status),
            "excluded_sheets": sorted(ctl.excluded_sheets),
            "estimate": {"pages": pages, "sheets": sheets},
        }

    router.post("/api/print/settings", handle_post_settings)

    def handle_preview_build(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        prefix = str(body.get("prefix") or "file_picker.print_")
        items = ctl._resolve_print_items(body.get("items"))
        enabled = [it for it in items if it.enabled]
        if not enabled:
            raise ApiError(400, "No enabled files in print queue.")
        ps = _merge_print_settings(ctx, _load_print_settings(ctx, prefix), body.get("settings"))
        for it in items:
            if it.page_count is None:
                it.page_count = P.count_file_pages(it.path, ps.libreoffice_cmd)

        if "excluded_sheets" in body and isinstance(body["excluded_sheets"], list):
            ctl.excluded_sheets = {int(x) for x in body["excluded_sheets"]}

        tmp_dir = (data_dir() / "tmp" / "print_previews").resolve()
        tmp_dir.mkdir(parents=True, exist_ok=True)
        out_pdf = tmp_dir / f"preview_{uuid.uuid4().hex[:10]}.pdf"
        try:
            comp = P.compose_print_pdf(
                enabled,
                ps,
                out_pdf,
                include_copies=False,
                excluded_sheets=set(ctl.excluded_sheets) if body.get("apply_exclusions") and ctl.excluded_sheets else None,
                sheet_offset=max(0, int(body.get("sheet_offset", 0) or 0)),
                allow_empty=bool(body.get("allow_empty", False)),
            )
        except P.PrintError as exc:
            raise ApiError(422, str(exc), "print_error") from exc

        preview_data = {
            "pdf_path": str(comp.pdf_path),
            "download_url": req.download_url(comp.pdf_path),
            "total_sheets": comp.total_sheets,
            "source_pages": comp.source_pages,
            "unfiltered_sheets": comp.unfiltered_sheets,
            "sheet_labels": list(comp.sheet_labels),
            "sheet_groups": [list(g) for g in comp.sheet_groups],
            "skipped": [list(s) for s in comp.skipped],
            "file_pages": comp.file_pages,
            "items": ctl._serialize_print_items(items, ctl.print_status),
            "excluded_sheets": sorted(ctl.excluded_sheets),
        }
        ctl.last_preview = preview_data
        return preview_data

    router.post("/api/print/preview/build", handle_preview_build)

    def handle_save_pdf(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        prefix = str(body.get("prefix") or "file_picker.print_")
        items = ctl._resolve_print_items(body.get("items"))
        enabled = [it for it in items if it.enabled]
        if not enabled:
            raise ApiError(400, "Tick at least one file first.")
        ps = _merge_print_settings(ctx, _load_print_settings(ctx, prefix), body.get("settings"))
        excl = (
            {int(x) for x in body["excluded_sheets"]}
            if isinstance(body.get("excluded_sheets"), list)
            else set(ctl.excluded_sheets)
        )
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        if dest_raw:
            dest = validate_safe_path(dest_raw)
        else:
            dest = ctx.staged_export_path("print-packet.pdf")
        try:
            comp = P.compose_print_pdf(
                enabled,
                ps,
                dest,
                include_copies=False,
                include_item_copies=True,
                excluded_sheets=excl or None,
            )
        except P.PrintError as exc:
            raise ApiError(422, str(exc), "print_error") from exc
        return {
            "path": str(comp.pdf_path),
            "download_url": req.download_url(comp.pdf_path),
            "total_sheets": comp.total_sheets,
            "skipped": [list(s) for s in comp.skipped],
        }

    router.post("/api/print/save-pdf", handle_save_pdf)

    def _run_print(
        items: list[P.PrintItem],
        ps: P.PrintSettings,
        excl: set[int] | None,
        indices: list[int] | None = None,
    ) -> dict[str, Any]:
        if indices is not None:
            targets = [
                P.PrintItem(
                    it.path,
                    it.label,
                    it.copies,
                    it.page_range,
                    enabled=(idx in indices),
                    page_count=it.page_count,
                )
                for idx, it in enumerate(items)
            ]
            excl = None
        else:
            targets = list(items)
        if not any(it.enabled for it in targets):
            raise ApiError(400, "Tick at least one file to print.")

        ctl.is_printing = True
        ctl._cancel_ev.clear()
        ctl.failed_indices = []
        ctl.print_status.clear()

        def on_item_status(idx: int, st: str) -> None:
            ctl.print_status[idx] = st
            if "Failed" in st and idx not in ctl.failed_indices:
                ctl.failed_indices.append(idx)

        try:
            summary = P.print_batch(
                targets,
                ps,
                item_status_cb=on_item_status,
                cancelled=ctl._cancel_ev.is_set,
                excluded_sheets=excl,
            )
        except P.PrintError as exc:
            raise ApiError(422, str(exc), "print_error") from exc
        finally:
            ctl.is_printing = False

        return {
            "total_files": summary.total_files,
            "printed_files": summary.printed_files,
            "failed_files": summary.failed_files,
            "total_sheets": summary.total_sheets,
            "errors": [list(e) for e in summary.errors],
            "cancelled": summary.cancelled,
            "failed_indices": list(ctl.failed_indices),
            "item_status": dict(ctl.print_status),
        }

    def handle_start(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        prefix = str(body.get("prefix") or "file_picker.print_")
        items = ctl._resolve_print_items(body.get("items"))
        ps = _merge_print_settings(ctx, _load_print_settings(ctx, prefix), body.get("settings"))
        _save_print_settings(ctx, ps, prefix)
        excl = (
            {int(x) for x in body["excluded_sheets"]}
            if isinstance(body.get("excluded_sheets"), list)
            else (set(ctl.excluded_sheets) if ctl.excluded_sheets else None)
        )
        indices = [int(i) for i in body["indices"]] if isinstance(body.get("indices"), list) else None
        return _run_print(items, ps, excl, indices=indices)

    router.post("/api/print/start", handle_start)

    def handle_retry_failed(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        prefix = str(body.get("prefix") or "file_picker.print_")
        indices = (
            [int(i) for i in body["indices"]]
            if isinstance(body.get("indices"), list)
            else list(ctl.failed_indices)
        )
        if not indices:
            raise ApiError(400, "No failed print items to retry.")
        ps = _merge_print_settings(ctx, _load_print_settings(ctx, prefix), body.get("settings"))
        return _run_print(ctl.print_items, ps, None, indices=indices)

    router.post("/api/print/retry-failed", handle_retry_failed)

    def handle_cancel(_req: RequestContext) -> dict[str, Any]:
        ctl._cancel_ev.set()
        return {"cancelled": True, "printing": ctl.is_printing}

    router.post("/api/print/cancel", handle_cancel)

    def handle_test_page(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        printer = str(body.get("printer") or _load_print_settings(ctx).printer or P.default_printer() or "").strip()
        if not printer:
            raise ApiError(400, "No printer selected or available.")
        try:
            P.print_test_page(printer)
        except P.PrintError as exc:
            raise ApiError(422, str(exc), "print_error") from exc
        return {"printer": printer, "sent": True}

    router.post("/api/print/test-page", handle_test_page)

    def handle_spool_jobs(req: RequestContext) -> dict[str, Any]:
        printer = req.q("printer", "").strip() or _load_print_settings(ctx).printer or P.default_printer()
        jobs = P.list_print_jobs(printer) if printer else []
        return {
            "printer": printer,
            "jobs": [
                {"job_id": j.job_id, "document": j.document, "owner": j.owner, "pages": j.pages, "status": j.status}
                for j in jobs
            ],
        }

    router.get("/api/print/spool-jobs", handle_spool_jobs)

    def handle_spool_cancel(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        printer = str(body.get("printer") or _load_print_settings(ctx).printer or P.default_printer() or "").strip()
        if not printer:
            raise ApiError(400, "Printer is required.")
        try:
            job_id = int(body["job_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ApiError(400, "Valid integer 'job_id' is required.") from exc
        try:
            P.cancel_print_job(printer, job_id)
        except Exception as exc:
            raise ApiError(422, str(exc), "print_error") from exc
        return {"printer": printer, "job_id": job_id, "cancelled": True}

    router.post("/api/print/spool-cancel", handle_spool_cancel)

    def handle_printer_pause(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        printer = str(body.get("printer") or _load_print_settings(ctx).printer or P.default_printer() or "").strip()
        if not printer:
            raise ApiError(400, "Printer is required.")
        pause = bool(body.get("pause", True))
        try:
            P.pause_printer(printer, pause)
        except P.PrintError as exc:
            raise ApiError(422, str(exc), "print_error") from exc
        return {"printer": printer, "paused": pause}

    router.post("/api/print/printer-pause", handle_printer_pause)

    def handle_printer_queue(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        printer = str(body.get("printer") or _load_print_settings(ctx).printer or P.default_printer() or "").strip()
        if not printer:
            raise ApiError(400, "Printer is required.")
        P.open_printer_queue(printer)
        return {"printer": printer, "opened": True}

    router.post("/api/print/printer-queue", handle_printer_queue)

    def handle_printer_props(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        printer = str(body.get("printer") or _load_print_settings(ctx).printer or P.default_printer() or "").strip()
        if not printer:
            raise ApiError(400, "Printer is required.")
        P.open_printer_properties(printer)
        return {"printer": printer, "opened": True}

    router.post("/api/print/printer-props", handle_printer_props)

    def handle_quick_print(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        prefix = str(body.get("prefix") or "file_picker.print_")
        raw_items = body.get("items") or body.get("paths")
        items = ctl._resolve_print_items(raw_items)
        if not items:
            raise ApiError(400, "Select or tick at least one file first.")
        ps = _load_print_settings(ctx, prefix)
        printer = str(body.get("printer") or ps.printer or P.default_printer() or "").strip()
        if not printer:
            raise ApiError(400, "No default printer is configured.")
        ps.printer = printer
        return _run_print(items, ps, None)

    router.post("/api/print/quick-print", handle_quick_print)
    router.post("/api/tools/file_picker/quick-print", handle_quick_print)
