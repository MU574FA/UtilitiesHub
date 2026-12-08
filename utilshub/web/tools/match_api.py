"""Match & Sync Hub Tk-free REST API (`/api/sheets/inspect`, `/api/tools/name_matcher/*`, `/api/tools/sheet_sync/*`)."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...core.appendfile import AppendError, append_records, flush_pending
from ...core.matching import find_internal_duplicates, match_lists, one_to_one, status_for
from ...core.sheets import Book, SheetError, Table, cell_text, guess_name_column, load_book, write_csv, write_xlsx
from ...core.syncing import SyncOptions, SyncPlan, apply_plan, build_plan, change_log_rows, shared_columns
from ..fs_api import stage_upload_bytes, validate_safe_path

STATUS_LABEL = {
    "strong": "Strong",
    "probable": "Probable",
    "weak": "Weak",
    "none": "No match",
    "manual": "Manual",
}
SYNC_KIND = {"update": "Update", "add": "Add row", "missing": "Not in new file"}


def split_typed_names(text: str) -> list[str]:
    return [n.strip() for n in re.split(r"[\n;]+", text or "") if n.strip()]


@dataclass
class MatchRow:
    a_index: int
    a_name: str
    candidates: list[tuple[int, float]]
    chosen: int | None = None
    score: float = 0.0
    manual: bool = False

    def status(self, threshold: float, strong: float) -> str:
        if self.chosen is None:
            return "none"
        if self.manual:
            return "manual"
        return status_for(self.score, threshold, strong)


def build_rows(
    a_names: list[str],
    b_names: list[str],
    results: list[list[tuple[int, float]]],
    threshold: float,
    unique: bool,
    old: dict[int, MatchRow] | None = None,
) -> list[MatchRow]:
    rows = [MatchRow(i, n, c) for i, (n, c) in enumerate(zip(a_names, results))]
    pairs = (
        one_to_one(results, threshold)
        if unique
        else {i: c[0] for i, c in enumerate(results) if c and c[0][1] >= threshold}
    )
    for r in rows:
        if old and r.a_index in old and old[r.a_index].manual:
            r.chosen, r.score, r.manual = old[r.a_index].chosen, old[r.a_index].score, True
        elif r.a_index in pairs:
            r.chosen, r.score = pairs[r.a_index]
    return rows


def _load_table_from_path(path: str, sheet: str = "", header_row: int = 1) -> tuple[Book, Table]:
    p = validate_safe_path(path, must_be_file=True)
    book = load_book(p)
    sh = sheet if (sheet and sheet in book.names) else (book.names[0] if book.names else "")
    tbl = book.table(sh, max(0, int(header_row or 1) - 1))
    return book, tbl


# =========================================================================== Name Matcher Controller
class NameMatcherController:
    id = "name_matcher"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.rows: list[MatchRow] = []
        self.a: list[str] = []
        self.b: list[str] = []
        self.results: list[list[tuple[int, float]]] = []
        self.a_sheet: str = ""
        self.a_header_row: int = 1
        self.a_column: str = ""
        self.b_sheet: str = ""
        self.b_header_row: int = 1
        self.b_column: str = ""

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"name_matcher.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"name_matcher.{key}", value)

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        if len(paths) == 1 and str(self._get("a_mode", "file")) == "text":
            self._put("b_path", paths[0])
            return
        if len(paths) >= 1:
            self._put("a_path", paths[0])
        if len(paths) >= 2:
            self._put("b_path", paths[1])

    def _resolve_a_values(self) -> list[str]:
        if str(self._get("a_mode", "file")) == "text":
            return split_typed_names(str(self._get("a_text", "") or ""))
        a_path = str(self._get("a_path", "") or "").strip()
        if not a_path:
            return []
        _bk, tbl = _load_table_from_path(a_path, self.a_sheet, self.a_header_row)
        self.a_sheet = tbl.sheet
        if not tbl.headers:
            return []
        col = self.a_column if self.a_column in tbl.headers else tbl.headers[guess_name_column(tbl.headers)]
        self.a_column = col
        return [cell_text(v).strip() for v in tbl.column(col)]

    def _resolve_b_values(self) -> list[str]:
        b_path = str(self._get("b_path", "") or "").strip()
        if not b_path:
            return []
        _bk, tbl = _load_table_from_path(b_path, self.b_sheet, self.b_header_row)
        self.b_sheet = tbl.sheet
        if not tbl.headers:
            return []
        col = self.b_column if self.b_column in tbl.headers else tbl.headers[guess_name_column(tbl.headers)]
        self.b_column = col
        return [cell_text(v).strip() for v in tbl.column(col)]

    def _th(self) -> float:
        return float(self._get("threshold", 80) or 80) / 100.0

    def _strong(self) -> float:
        return float(self._get("strong", 92) or 92) / 100.0

    def _recompute_non_manual(self) -> None:
        th = self._th()
        uniq = bool(self._get("one_to_one", True))
        old = {r.a_index: r for r in self.rows}
        self.rows = build_rows(self.a, self.b, self.results, th, uniq, old)

    def state(self) -> dict[str, Any]:
        with self._lock:
            th = self._th()
            strong = self._strong()
            mode = str(self._get("show", "all") or "all")
            counts = {"strong": 0, "probable": 0, "weak": 0, "none": 0, "manual": 0}
            rows_out: list[dict[str, Any]] = []
            for r in self.rows:
                st = r.status(th, strong)
                counts[st] = counts.get(st, 0) + 1
                if (
                    (mode == "matched" and r.chosen is None)
                    or (mode == "unmatched" and r.chosen is not None)
                    or (mode == "review" and st not in ("probable", "weak", "none"))
                ):
                    continue
                best = (
                    self.b[r.chosen]
                    if r.chosen is not None
                    else (f"({self.b[r.candidates[0][0]]}?)" if r.candidates else "")
                )
                alt = " | ".join(f"{self.b[j]} ({s * 100:.0f}%)" for j, s in r.candidates if j != r.chosen)
                rows_out.append(
                    {
                        "id": f"a{r.a_index}",
                        "a_index": r.a_index,
                        "n": r.a_index + 1,
                        "a": r.a_name,
                        "b": best,
                        "chosen": r.chosen,
                        "score": round(r.score, 4) if r.chosen is not None else 0.0,
                        "score_pct": f"{r.score * 100:.0f}%" if r.chosen is not None else "",
                        "status": st,
                        "status_label": STATUS_LABEL[st],
                        "manual": r.manual,
                        "alt": alt,
                        "candidates": [
                            {"b_index": j, "name": self.b[j], "score": round(s, 4), "score_pct": f"{s * 100:.0f}%"}
                            for j, s in r.candidates
                        ],
                    }
                )
            summary = (
                " • ".join(f"{STATUS_LABEL[k]} {v}" for k, v in counts.items() if v) + f" • {len(self.rows)} names"
                if self.rows
                else ""
            )
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "threshold": int(self._get("threshold", 80) or 80),
                    "strong": int(self._get("strong", 92) or 92),
                    "one_to_one": bool(self._get("one_to_one", True)),
                    "top_n": int(self._get("top_n", 3) or 3),
                    "a_path": str(self._get("a_path", "") or ""),
                    "b_path": str(self._get("b_path", "") or ""),
                    "a_mode": str(self._get("a_mode", "file") or "file"),
                    "a_text": str(self._get("a_text", "") or ""),
                    "show": mode,
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "a_sheet": self.a_sheet,
                "a_header_row": self.a_header_row,
                "a_column": self.a_column,
                "b_sheet": self.b_sheet,
                "b_header_row": self.b_header_row,
                "b_column": self.b_column,
                "b_names": list(self.b),
                "rows": rows_out,
                "total_rows": len(self.rows),
                "counts": counts,
                "summary": summary,
            }

    def stats(self) -> dict[str, Any]:
        return {"Rows": len(self.rows)}

    def badge(self) -> str:
        return ""

    def export_rows(self) -> tuple[list[str], list[list[Any]]]:
        th = self._th()
        strong = self._strong()
        headers = ["Name in A", "Matched name in B", "Score %", "Status"]
        rows = [
            [
                r.a_name,
                self.b[r.chosen] if r.chosen is not None else "",
                round(r.score * 100) if r.chosen is not None else "",
                STATUS_LABEL[r.status(th, strong)],
            ]
            for r in self.rows
        ]
        return headers, rows


# =========================================================================== Sheet Sync Controller
class SheetSyncController:
    id = "sheet_sync"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.plan: SyncPlan | None = None
        self.old_book: Book | None = None
        self.old_sheet: str = ""
        self.old_header_row: int = 1
        self.new_sheet: str = ""
        self.new_header_row: int = 1
        self.key_col: str = ""
        self.selected_cols: list[str] = []
        self.shared_cols: list[str] = []

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"sheet_sync.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"sheet_sync.{key}", value)

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        if len(paths) >= 1:
            self._put("old_path", paths[0])
        if len(paths) >= 2:
            self._put("new_path", paths[1])

    def state(self) -> dict[str, Any]:
        with self._lock:
            changes_out: list[dict[str, Any]] = []
            stats: dict[str, int] = {}
            warnings: list[str] = []
            summary = ""
            if self.plan is not None:
                for i, c in enumerate(self.plan.changes):
                    changes_out.append(
                        {
                            "id": f"c{i}",
                            "index": i,
                            "kind": c.kind,
                            "kind_label": SYNC_KIND[c.kind],
                            "key": c.key,
                            "column": c.column,
                            "old": cell_text(c.old),
                            "new": cell_text(c.new) if c.kind != "add" else "(whole row)",
                            "accepted": bool(c.accepted),
                            "old_row": c.old_row,
                            "new_row": c.new_row,
                        }
                    )
                stats = self.plan.stats()
                warnings = list(self.plan.warnings)
                opts = self.plan.options
                missing_note = (
                    f"{stats['missing']} old rows not in the new file "
                    f"({'kept & tagged' if opts.keep_missing and opts.tag_missing else 'kept' if opts.keep_missing else 'removed'})"
                )
                summary = (
                    f"{stats['cells']} cells in {stats['updated_rows']} rows will change • "
                    f"{stats['added']} rows added • {missing_note}"
                )
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_folder": str(self._get("output_folder", "") or ""),
                    "ignore_case": bool(self._get("ignore_case", True)),
                    "add_new": bool(self._get("add_new", True)),
                    "skip_blank": bool(self._get("skip_blank", True)),
                    "add_columns": bool(self._get("add_columns", False)),
                    "keep_missing": bool(self._get("keep_missing", True)),
                    "tag_missing": bool(self._get("tag_missing", True)),
                    "missing_label": str(self._get("missing_label", "Not in new file") or "Not in new file"),
                    "status_column": bool(self._get("status_column", True)),
                    "status_name": str(self._get("status_name", "Sync status") or "Sync status"),
                    "old_path": str(self._get("old_path", "") or ""),
                    "new_path": str(self._get("new_path", "") or ""),
                    "append_file": str(self._get("append_file", "") or ""),
                },
                "old_sheet": self.old_sheet,
                "old_header_row": self.old_header_row,
                "new_sheet": self.new_sheet,
                "new_header_row": self.new_header_row,
                "shared_columns": list(self.shared_cols),
                "key": self.key_col,
                "selected_columns": list(self.selected_cols),
                "changes": changes_out,
                "stats": stats,
                "warnings": warnings,
                "summary": summary,
            }

    def stats(self) -> dict[str, Any]:
        return {"Changes": len(self.plan.changes) if self.plan else 0}

    def badge(self) -> str:
        return ""


# =========================================================================== Route Registration
def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    nm_ctl = NameMatcherController(ctx)
    ss_ctl = SheetSyncController(ctx)
    ctx.register_controller(nm_ctl.id, nm_ctl)
    ctx.register_controller(ss_ctl.id, ss_ctl)

    # ------------------------------------------------------------------ SheetPicker inspect
    def handle_sheets_inspect(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        sheet = req.q("sheet", "")
        header_row = max(1, req.q_int("header_row", 1))
        p: Path | None = None
        if "multipart/form-data" in ctype:
            parts = req.multipart_parts()
            for part in parts:
                if not part.filename:
                    val = part.data.decode("utf-8", errors="ignore").strip()
                    if part.name == "sheet":
                        sheet = val
                    elif part.name == "header_row" and val.isdigit():
                        header_row = max(1, int(val))
            for part in parts:
                if part.filename:
                    p = stage_upload_bytes(part.filename, part.data, batch_id="sheet_inspect")
                    break
            if p is None:
                raise ApiError(400, "No uploaded file found.")
        else:
            body = req.json_body()
            sheet = str(body.get("sheet") or sheet)
            header_row = max(1, int(body.get("header_row") or header_row or 1))
            p = validate_safe_path(body.get("path", ""), must_be_file=True)
        try:
            book = load_book(p)
        except SheetError as exc:
            raise ApiError(422, str(exc), "sheet_error") from exc
        sh = sheet if (sheet and sheet in book.names) else (book.names[0] if book.names else "")
        tbl = book.table(sh, max(0, header_row - 1))
        guessed = tbl.headers[guess_name_column(tbl.headers)] if tbl.headers else ""
        return {
            "path": str(p),
            "sheets": book.names,
            "sheet": tbl.sheet,
            "header_row": header_row,
            "headers": tbl.headers,
            "guessed_name_column": guessed,
            "row_count": len(tbl.rows),
            "preview_rows": [[cell_text(c) for c in r] for r in tbl.rows[:5]],
        }

    router.post("/api/sheets/inspect", handle_sheets_inspect)

    # ------------------------------------------------------------------ Name Matcher routes
    router.get("/api/tools/name_matcher/state", lambda _req: nm_ctl.state())

    def handle_nm_compare(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        for k in ("a_mode", "a_text", "a_path", "b_path", "threshold", "strong", "one_to_one", "top_n", "show"):
            if k in body and body[k] is not None:
                nm_ctl._put(k, body[k])
        if "a_sheet" in body:
            nm_ctl.a_sheet = str(body["a_sheet"] or "")
        if "a_header_row" in body:
            nm_ctl.a_header_row = max(1, int(body["a_header_row"] or 1))
        if "a_column" in body:
            nm_ctl.a_column = str(body["a_column"] or "")
        if "b_sheet" in body:
            nm_ctl.b_sheet = str(body["b_sheet"] or "")
        if "b_header_row" in body:
            nm_ctl.b_header_row = max(1, int(body["b_header_row"] or 1))
        if "b_column" in body:
            nm_ctl.b_column = str(body["b_column"] or "")

        try:
            a_vals = (
                [str(x) for x in body["a_names"]]
                if isinstance(body.get("a_names"), list)
                else nm_ctl._resolve_a_values()
            )
            b_vals = (
                [str(x) for x in body["b_names"]]
                if isinstance(body.get("b_names"), list)
                else nm_ctl._resolve_b_values()
            )
        except SheetError as exc:
            raise ApiError(422, str(exc), "sheet_error") from exc

        if not a_vals or not b_vals:
            raise ApiError(400, "Provide List A (file or typed names) and List B with its name column.")

        top_n = int(nm_ctl._get("top_n", 3) or 3)
        res = match_lists(a_vals, b_vals, top_n=top_n, floor=0.4)
        with nm_ctl._lock:
            nm_ctl.a = a_vals
            nm_ctl.b = b_vals
            nm_ctl.results = res
            nm_ctl.rows = build_rows(a_vals, b_vals, res, nm_ctl._th(), bool(nm_ctl._get("one_to_one", True)))
        ctx.log(f"Compared {len(a_vals)} × {len(b_vals)} names", "ok", tool=nm_ctl.id)
        return nm_ctl.state()

    router.post("/api/tools/name_matcher/compare", handle_nm_compare)

    def handle_nm_rebuild(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        for k in ("threshold", "strong", "one_to_one", "show"):
            if k in body and body[k] is not None:
                nm_ctl._put(k, body[k])
        with nm_ctl._lock:
            if nm_ctl.results:
                nm_ctl._recompute_non_manual()
        return nm_ctl.state()

    router.post("/api/tools/name_matcher/rebuild", handle_nm_rebuild)

    def handle_nm_manual_match(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if "a_index" in body:
            ai = int(body["a_index"])
        elif str(body.get("id") or "").startswith("a"):
            ai = int(str(body["id"])[1:])
        else:
            raise ApiError(400, "Provide 'a_index' or 'id'.")
        bi = int(body["b_index"])
        with nm_ctl._lock:
            if not (0 <= ai < len(nm_ctl.rows)) or not (0 <= bi < len(nm_ctl.b)):
                raise ApiError(404, "Index out of range.")
            r = nm_ctl.rows[ai]
            r.chosen = bi
            r.manual = True
            r.score = dict(r.candidates).get(bi, 0.0)
        return nm_ctl.state()

    router.post("/api/tools/name_matcher/manual-match", handle_nm_manual_match)

    def handle_nm_clear_choice(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        indices: list[int] = []
        if "a_index" in body:
            indices.append(int(body["a_index"]))
        for idx in body.get("a_indices") or []:
            indices.append(int(idx))
        for iid in body.get("ids") or []:
            if str(iid).startswith("a"):
                indices.append(int(str(iid)[1:]))
        with nm_ctl._lock:
            for ai in indices:
                if 0 <= ai < len(nm_ctl.rows):
                    r = nm_ctl.rows[ai]
                    r.chosen = None
                    r.score = 0.0
                    r.manual = True
        return nm_ctl.state()

    router.post("/api/tools/name_matcher/clear-choice", handle_nm_clear_choice)

    def handle_nm_duplicates(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        for k in ("a_mode", "a_text", "a_path", "threshold"):
            if k in body and body[k] is not None:
                nm_ctl._put(k, body[k])
        if "a_sheet" in body:
            nm_ctl.a_sheet = str(body["a_sheet"] or "")
        if "a_header_row" in body:
            nm_ctl.a_header_row = max(1, int(body["a_header_row"] or 1))
        if "a_column" in body:
            nm_ctl.a_column = str(body["a_column"] or "")
        names = (
            [str(x) for x in body["a_names"]]
            if isinstance(body.get("a_names"), list)
            else nm_ctl._resolve_a_values()
        )
        if not names:
            raise ApiError(400, "Give the names of List A first.")
        th = max(nm_ctl._th(), 0.8)
        pairs = find_internal_duplicates(names, th)
        return {
            "count": len(pairs),
            "pairs": [
                {"i": i, "j": j, "a": names[i], "b": names[j], "score": round(s, 4), "score_pct": f"{s * 100:.0f}%"}
                for i, j, s in pairs
            ],
        }

    router.post("/api/tools/name_matcher/duplicates", handle_nm_duplicates)

    def handle_nm_export(req: RequestContext) -> dict[str, Any]:
        if not nm_ctl.rows:
            raise ApiError(400, "Compare the lists first.")
        body = req.json_body()
        fmt = str(body.get("format") or "xlsx").strip().lower()
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        if dest_raw:
            dest = validate_safe_path(dest_raw)
        else:
            ext = ".csv" if fmt == "csv" else ".xlsx"
            dest = ctx.staged_export_path(f"name-matches{ext}")
        headers, rows = nm_ctl.export_rows()
        matched_b = {r.chosen for r in nm_ctl.rows if r.chosen is not None}
        only_b = [[n] for j, n in enumerate(nm_ctl.b) if j not in matched_b]
        if dest.suffix.lower() == ".csv":
            write_csv(dest, [headers] + rows)
        else:
            write_xlsx(
                dest,
                {
                    "Matches": [headers] + rows,
                    "Only in A": [["Name"]] + [[r[0]] for r in rows if not r[1]],
                    "Only in B": [["Name"]] + only_b,
                },
            )
        return {"path": str(dest), "download_url": req.download_url(dest), "rows": len(rows)}

    router.post("/api/tools/name_matcher/export", handle_nm_export)

    def handle_nm_add_to_file(req: RequestContext) -> dict[str, Any]:
        if not nm_ctl.rows:
            raise ApiError(400, "Compare the lists first.")
        headers, rows = nm_ctl.export_rows()
        recs = [dict(zip(headers, r)) for r in rows]
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or nm_ctl._get("append_file", "") or "").strip()
        dest = validate_safe_path(raw_path) if raw_path else ctx.staged_export_path("name-matches.csv")
        if raw_path and body.get("save_setting"):
            nm_ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/name_matcher/add-to-file", handle_nm_add_to_file)

    # ------------------------------------------------------------------ Sheet Sync routes
    router.get("/api/tools/sheet_sync/state", lambda _req: ss_ctl.state())

    def handle_ss_preview(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        for k in (
            "old_path",
            "new_path",
            "ignore_case",
            "add_new",
            "skip_blank",
            "add_columns",
            "keep_missing",
            "tag_missing",
            "missing_label",
            "status_column",
            "status_name",
        ):
            if k in body and body[k] is not None:
                ss_ctl._put(k, body[k])
        if "old_sheet" in body:
            ss_ctl.old_sheet = str(body["old_sheet"] or "")
        if "old_header_row" in body:
            ss_ctl.old_header_row = max(1, int(body["old_header_row"] or 1))
        if "new_sheet" in body:
            ss_ctl.new_sheet = str(body["new_sheet"] or "")
        if "new_header_row" in body:
            ss_ctl.new_header_row = max(1, int(body["new_header_row"] or 1))

        old_path = str(ss_ctl._get("old_path", "") or "").strip()
        new_path = str(ss_ctl._get("new_path", "") or "").strip()
        if not old_path or not new_path:
            raise ApiError(400, "Provide both 'old_path' and 'new_path'.")
        try:
            old_book, o = _load_table_from_path(old_path, ss_ctl.old_sheet, ss_ctl.old_header_row)
            new_book, n = _load_table_from_path(new_path, ss_ctl.new_sheet, ss_ctl.new_header_row)
        except SheetError as exc:
            raise ApiError(422, str(exc), "sheet_error") from exc

        shared = shared_columns(o, n)
        if not shared:
            raise ApiError(400, "No shared columns between old and new spreadsheets.")
        key = str(body.get("key") or ss_ctl.key_col or shared[0])
        if key not in o.headers or key not in n.headers:
            raise ApiError(400, f"Key column '{key}' must exist in both files.")

        if isinstance(body.get("columns"), list):
            chosen = [str(c) for c in body["columns"] if str(c) in shared and str(c) != key]
        elif ss_ctl.selected_cols:
            chosen = [c for c in ss_ctl.selected_cols if c in shared and c != key]
        else:
            chosen = [c for c in shared if c != key]

        opts = SyncOptions(
            key=key,
            columns=chosen,
            ignore_case=bool(ss_ctl._get("ignore_case", True)),
            add_new=bool(ss_ctl._get("add_new", True)),
            skip_blank=bool(ss_ctl._get("skip_blank", True)),
            add_columns=bool(ss_ctl._get("add_columns", False)),
            keep_missing=bool(ss_ctl._get("keep_missing", True)),
            tag_missing=bool(ss_ctl._get("tag_missing", True)),
            missing_label=str(ss_ctl._get("missing_label", "Not in new file") or "Not in new file"),
            status_column=bool(ss_ctl._get("status_column", True)),
            status_name=str(ss_ctl._get("status_name", "Sync status") or "Sync status"),
        )
        plan = build_plan(o, n, opts)
        with ss_ctl._lock:
            ss_ctl.old_book = old_book
            ss_ctl.old_sheet = o.sheet
            ss_ctl.new_sheet = n.sheet
            ss_ctl.shared_cols = shared
            ss_ctl.key_col = key
            ss_ctl.selected_cols = chosen
            ss_ctl.plan = plan
        ctx.log(f"Sync preview: {plan.stats()['total_changes']} changes", "ok", tool=ss_ctl.id)
        return ss_ctl.state()

    router.post("/api/tools/sheet_sync/preview", handle_ss_preview)

    def handle_ss_toggle(req: RequestContext) -> dict[str, Any]:
        if ss_ctl.plan is None:
            raise ApiError(400, "Preview first.")
        body = req.json_body()
        indices: list[int] = []
        if "index" in body:
            indices.append(int(body["index"]))
        elif str(body.get("id") or "").startswith("c"):
            indices.append(int(str(body["id"])[1:]))
        for idx in body.get("indices") or []:
            indices.append(int(idx))
        acc_opt = body.get("accepted")
        with ss_ctl._lock:
            for idx in indices:
                if 0 <= idx < len(ss_ctl.plan.changes):
                    c = ss_ctl.plan.changes[idx]
                    if c.kind != "missing":
                        c.accepted = (not c.accepted) if acc_opt is None else bool(acc_opt)
        return ss_ctl.state()

    router.post("/api/tools/sheet_sync/toggle", handle_ss_toggle)

    def handle_ss_set_all(req: RequestContext) -> dict[str, Any]:
        if ss_ctl.plan is None:
            raise ApiError(400, "Preview first.")
        body = req.json_body()
        on = bool(body.get("accepted", body.get("on", True)))
        with ss_ctl._lock:
            for c in ss_ctl.plan.changes:
                if c.kind != "missing":
                    c.accepted = on
        return ss_ctl.state()

    router.post("/api/tools/sheet_sync/set-all", handle_ss_set_all)

    def handle_ss_apply(req: RequestContext) -> dict[str, Any]:
        if ss_ctl.plan is None or ss_ctl.old_book is None:
            raise ApiError(400, "Preview first.")
        body = req.json_body()
        src = str(ss_ctl._get("old_path", "") or "")
        ext = ".csv" if src.lower().endswith((".csv", ".tsv", ".txt")) else ".xlsx"
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path(f"updated{ext}")
        try:
            apply_plan(ss_ctl.plan, ss_ctl.old_book, str(dest))
        except (OSError, SheetError, ValueError) as exc:
            raise ApiError(422, f"Could not write the file: {exc}") from exc
        ctx.log(f"Updated sheet saved to {dest}", "ok", tool=ss_ctl.id)
        return {
            "path": str(dest),
            "download_url": req.download_url(dest),
            "stats": ss_ctl.plan.stats(),
        }

    router.post("/api/tools/sheet_sync/apply", handle_ss_apply)

    def handle_ss_export_log(req: RequestContext) -> dict[str, Any]:
        if ss_ctl.plan is None:
            raise ApiError(400, "Preview first.")
        body = req.json_body()
        fmt = str(body.get("format") or "xlsx").strip().lower()
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        if dest_raw:
            dest = validate_safe_path(dest_raw)
        else:
            ext = ".csv" if fmt == "csv" else ".xlsx"
            dest = ctx.staged_export_path(f"sync-log{ext}")
        rows = change_log_rows(ss_ctl.plan)
        if dest.suffix.lower() == ".csv":
            write_csv(dest, rows)
        else:
            write_xlsx(dest, {"Changes": rows})
        return {"path": str(dest), "download_url": req.download_url(dest), "rows": max(0, len(rows) - 1)}

    router.post("/api/tools/sheet_sync/export-log", handle_ss_export_log)

    def handle_ss_add_log(req: RequestContext) -> dict[str, Any]:
        if ss_ctl.plan is None:
            raise ApiError(400, "Preview first.")
        rows = change_log_rows(ss_ctl.plan)
        if len(rows) <= 1:
            return {"path": "", "added": 0, "download_url": ""}
        recs = [dict(zip(rows[0], r)) for r in rows[1:]]
        body = req.json_body()
        raw_path = str(body.get("path") or body.get("dest_path") or ss_ctl._get("append_file", "") or "").strip()
        dest = validate_safe_path(raw_path) if raw_path else ctx.staged_export_path("sync-log.csv")
        if raw_path and body.get("save_setting"):
            ss_ctl._put("append_file", str(dest))
        try:
            flush_pending(dest)
            added = append_records(dest, recs, timestamp=bool(body.get("timestamp", True)))
        except AppendError as exc:
            raise ApiError(422, str(exc)) from exc
        return {"path": str(dest), "added": added, "download_url": req.download_url(dest)}

    router.post("/api/tools/sheet_sync/add-log", handle_ss_add_log)
