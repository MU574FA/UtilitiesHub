"""Tk-free Candidate Lookup controller & REST routes."""
from __future__ import annotations

import logging
import zipfile
from pathlib import Path
from typing import Any

from ...core import candidate_profile as CP
from ...core.settings import data_dir
from ...core.system import open_path
from ...core.textutil import human_size, sanitize_filename
from ..fs_api import validate_safe_path
from .cv_sorter_api import whatsapp_search_url

log = logging.getLogger(__name__)

_MAX_RECENT = 15


def _serialize_sheet_config(cfg: CP.SheetConfig) -> dict[str, Any]:
    return {
        "path": cfg.path,
        "tab": cfg.tab,
        "name_column": cfg.name_column,
        "header_row": cfg.header_row,
        "source": cfg.source,
        "is_override": cfg.is_override,
        "exists": cfg.exists,
        "tabs": list(cfg.tabs),
        "columns": list(cfg.columns),
        "all_sheets": cfg.all_sheets,
        "label": cfg.label,
    }


def _serialize_resolved_source(src: CP.ResolvedSource) -> dict[str, Any]:
    return {
        "path": src.path,
        "source": src.source,
        "is_override": src.is_override,
        "exists": src.exists,
    }


def _serialize_record(idx: int, rec: CP.SheetRecord) -> dict[str, Any]:
    details = " • ".join(
        v
        for v in (
            rec.summary_map.get("job_title", ""),
            rec.summary_map.get("interviewer", ""),
            rec.summary_map.get("phone", ""),
        )
        if v
    )
    tab_disp = f"{rec.source_label} › {rec.tab}" if rec.source_label else rec.tab
    return {
        "index": idx,
        "score": rec.score,
        "percent": rec.percent,
        "row": rec.row,
        "tab": rec.tab,
        "tab_display": tab_disp,
        "details": details,
        "candidate_name": rec.candidate_name,
        "matched_by": rec.matched_by,
        "matched_column": rec.matched_column,
        "source_path": rec.source_path,
        "source_label": rec.source_label,
        "fields": [[k, v] for k, v in rec.fields],
        "summary_map": dict(rec.summary_map),
    }


def _serialize_file_match(idx: int, m: CP.FileMatch, req=None) -> dict[str, Any]:
    third = (
        m.extra
        if m.kind == "badge"
        else (
            str(Path(m.relative).parent)
            if ("/" in m.relative or "\\" in m.relative)
            else m.path.parent.name
        )
    )
    if third == ".":
        third = m.path.parent.name
    exists = m.path.is_file()
    return {
        "index": idx,
        "kind": m.kind,
        "path": str(m.path),
        "name": m.path.name,
        "percent": m.percent,
        "score": m.score,
        "relative": m.relative,
        "folder": third,
        "size": m.size,
        "size_human": human_size(m.size),
        "mtime": m.mtime,
        "extra": m.extra,
        "exists": exists,
        "download_url": req.download_url(m.path, inline=True) if (req and exists) else "",
    }


def _serialize_visa_hit(v: CP.VisaSummary) -> dict[str, Any]:
    return {
        "person_id": v.person_id,
        "name": v.name,
        "passport_no": v.passport_no,
        "status": v.status,
        "status_label": v.status_label,
        "level": v.level,
        "level_icon": v.level_icon,
        "days_left": v.days_left,
        "deadline": v.deadline,
        "ticket_state": v.ticket_state,
        "flight_date": v.flight_date,
        "phone": v.phone,
        "position": v.position,
        "group": v.group,
        "score": v.score,
        "percent": v.percent,
    }


class CandidateLookupController:
    """Headless web controller for Candidate Lookup."""

    id = "candidate_lookup"
    title = "Candidate Lookup"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.settings = ctx.settings
        self.profile: CP.CandidateProfile | None = None
        self.selected_index: int = 0
        self.selected_record: CP.SheetRecord | None = None

    def get(self, key: str) -> Any:
        return self.settings.get(f"{self.id}.{key}")

    def put(self, key: str, value: Any) -> None:
        self.settings.set(f"{self.id}.{key}", value)

    def resolved_sources(self) -> CP.CandidateSources:
        return CP.resolve_sources(self.settings)

    def sources_payload(self) -> dict[str, Any]:
        src = self.resolved_sources()
        return {
            "sheet": _serialize_sheet_config(src.sheet),
            "sheets": [_serialize_sheet_config(s) for s in src.sheets],
            "cv_folder": _serialize_resolved_source(src.cv_folder),
            "package_folder": _serialize_resolved_source(src.package_folder),
            "badge_folder": _serialize_resolved_source(src.badge_folder),
            "visa_folder": _serialize_resolved_source(src.visa_folder),
            "overrides": {
                "info_sheet": str(self.get("info_sheet") or ""),
                "cv_folder": str(self.get("cv_folder") or ""),
                "package_folder": str(self.get("package_folder") or ""),
                "badge_folder": str(self.get("badge_folder") or ""),
                "output_folder": str(self.get("output_folder") or ""),
                "info_sources": list(self.get("info_sources") or []),
            },
            "search_all_tabs": bool(self.get("search_all_tabs")),
            "threshold": int(self.get("threshold") or 55),
            "max_results": int(self.get("max_results") or 15),
            "recent_queries": [str(x) for x in (self.get("recent_queries") or []) if str(x).strip()],
        }

    def _record_recent(self, query: str) -> list[str]:
        recent = [str(x) for x in (self.get("recent_queries") or []) if str(x).strip()]
        recent = [q for q in recent if q.casefold() != query.casefold()]
        recent.insert(0, query)
        recent = recent[:_MAX_RECENT]
        self.put("recent_queries", recent)
        return recent

    def search(
        self,
        query: str,
        *,
        all_tabs: bool | None = None,
        threshold_pct: int | None = None,
        limit: int | None = None,
    ) -> CP.CandidateProfile:
        q = query.strip()
        self._record_recent(q)
        use_all = bool(self.get("search_all_tabs")) if all_tabs is None else bool(all_tabs)
        thr_val = int(self.get("threshold") or 55) if threshold_pct is None else int(threshold_pct)
        thr = max(0.30, min(1.0, thr_val / 100.0))
        lim = max(1, int(self.get("max_results") or 15) if limit is None else int(limit))
        hist_path = data_dir() / "cv_history.csv"

        profile = CP.lookup_candidate(
            q,
            self.settings,
            all_tabs=use_all,
            threshold=thr,
            limit=lim,
            history_path=hist_path,
        )
        self.profile = profile
        self.selected_index = 0
        self.selected_record = profile.sheet_hits[0] if profile.sheet_hits else None
        return profile

    def serialize_profile(self, req=None) -> dict[str, Any]:
        if self.profile is None:
            return {
                "has_profile": False,
                "query": "",
                "sheet_hits": [],
                "selected_index": 0,
                "selected_record": None,
                "cvs": [],
                "packages": [],
                "badges": [],
                "visa_hits": [],
                "warnings": [],
                "best_preview": None,
                "summary": "",
                "recent_queries": [str(x) for x in (self.get("recent_queries") or []) if str(x).strip()],
            }
        p = self.profile
        cvs = [_serialize_file_match(i, m, req=req) for i, m in enumerate(p.cvs)]
        pkgs = [_serialize_file_match(i, m, req=req) for i, m in enumerate(p.packages)]
        badges = [_serialize_file_match(i, m, req=req) for i, m in enumerate(p.badges)]

        best_preview = None
        candidates = []
        for kind, items in (("cv", p.cvs), ("package", p.packages), ("badge", p.badges)):
            if items:
                candidates.append((kind, items[0]))
        if candidates:
            b_kind, b_match = max(candidates, key=lambda kv: kv[1].score)
            best_preview = {
                "kind": b_kind,
                "index": 0,
                "path": str(b_match.path),
                "name": b_match.path.name,
                "percent": b_match.percent,
                "exists": b_match.path.is_file(),
            }

        summary_parts = [
            f"Sheet: {len(p.sheet_hits)}",
            f"CVs: {len(p.cvs)}",
            f"Packages: {len(p.packages)}",
            f"Badges: {len(p.badges)}",
        ]
        if p.visa_hits:
            summary_parts.append(f"Visa: {len(p.visa_hits)}")
        if p.warnings:
            summary_parts.append(p.warnings[0])

        return {
            "has_profile": True,
            "query": p.query,
            "sheet_hits": [_serialize_record(i, r) for i, r in enumerate(p.sheet_hits)],
            "selected_index": self.selected_index,
            "selected_record": (
                _serialize_record(self.selected_index, self.selected_record)
                if self.selected_record is not None
                else None
            ),
            "cvs": cvs,
            "packages": pkgs,
            "badges": badges,
            "visa_hits": [_serialize_visa_hit(v) for v in p.visa_hits],
            "warnings": list(p.warnings),
            "best_preview": best_preview,
            "summary": "  |  ".join(summary_parts),
            "recent_queries": [str(x) for x in (self.get("recent_queries") or []) if str(x).strip()],
        }

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        if paths:
            stem = Path(paths[0]).stem
            if stem:
                self.search(stem)

    def stats(self) -> dict[str, Any]:
        if self.profile is None:
            return {}
        return {
            "Sheet matches": len(self.profile.sheet_hits),
            "Files": len(self.profile.cvs) + len(self.profile.packages) + len(self.profile.badges),
        }


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    ctl = CandidateLookupController(ctx)
    ctx.register_controller("candidate_lookup", ctl)

    def handle_sources(_req: RequestContext) -> dict[str, Any]:
        return {
            "sources": ctl.sources_payload(),
            "profile": ctl.serialize_profile(),
        }

    def handle_search(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        query = str(body.get("query") or "").strip()
        if not query:
            raise ApiError(400, "Enter a candidate name, phone, email, passport number, or badge number.")
        all_tabs = body.get("all_tabs")
        if all_tabs is not None:
            ctl.put("search_all_tabs", bool(all_tabs))
        ctl.search(
            query,
            all_tabs=all_tabs,
            threshold_pct=body.get("threshold"),
            limit=body.get("limit"),
        )
        return {
            "profile": ctl.serialize_profile(req=req),
            "sources": ctl.sources_payload(),
        }

    def handle_refresh(req: RequestContext) -> dict[str, Any]:
        CP.clear_caches()
        body = req.json_body()
        query = str(body.get("query") or "").strip() or (ctl.profile.query if ctl.profile else "")
        if query:
            ctl.search(query, all_tabs=body.get("all_tabs"))
        return {
            "sources": ctl.sources_payload(),
            "profile": ctl.serialize_profile(req=req),
        }

    def handle_select_record(req: RequestContext) -> dict[str, Any]:
        if ctl.profile is None:
            raise ApiError(400, "Run a candidate search first.")
        body = req.json_body()
        try:
            idx = int(body.get("index", 0))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "Invalid record 'index'.") from exc
        if not (0 <= idx < len(ctl.profile.sheet_hits)):
            raise ApiError(404, f"Candidate record index {idx} out of range.")
        rec = ctl.profile.sheet_hits[idx]
        ctl.selected_index = idx
        ctl.selected_record = rec

        thr = max(0.30, min(1.0, int(ctl.get("threshold") or 55) / 100.0))
        limit = max(1, int(ctl.get("max_results") or 15))
        hist_path = data_dir() / "cv_history.csv"
        cvs, pkgs, badges, visas = CP.lookup_files_for_record(
            rec,
            ctl.profile.query,
            ctl.profile.sources,
            settings=ctx.settings,
            threshold=thr,
            limit=limit,
            history_path=hist_path,
        )
        ctl.profile.cvs = cvs
        ctl.profile.packages = pkgs
        ctl.profile.badges = badges
        ctl.profile.visa_hits = visas
        return {"profile": ctl.serialize_profile(req=req)}

    def handle_export_bundle(req: RequestContext) -> dict[str, Any]:
        if ctl.profile is None:
            raise ApiError(400, "Run a candidate search first.")
        body = req.json_body()
        rec = ctl.selected_record
        cand_name = (rec.candidate_name if rec else "") or ctl.profile.query or "Candidate"

        files: list[tuple[str, Path]] = []
        cv_idx = int(body.get("cv_index", 0) or 0)
        pkg_idx = int(body.get("package_index", 0) or 0)
        badge_idx = int(body.get("badge_index", 0) or 0)
        if 0 <= cv_idx < len(ctl.profile.cvs):
            files.append(("CV", ctl.profile.cvs[cv_idx].path))
        if 0 <= pkg_idx < len(ctl.profile.packages):
            files.append(("Package", ctl.profile.packages[pkg_idx].path))
        if 0 <= badge_idx < len(ctl.profile.badges):
            files.append(("Badge", ctl.profile.badges[badge_idx].path))

        fields = rec.fields if rec else []
        if not files and not fields:
            raise ApiError(400, "Nothing to export for this candidate.")

        dest_raw = str(body.get("dest_path") or body.get("dest_folder") or "").strip()
        out_cfg = str(ctl.get("output_folder") or "").strip()
        staged = False
        if dest_raw:
            dest_root = validate_safe_path(dest_raw)
        elif out_cfg and not bool(body.get("stage", False)):
            dest_root = Path(out_cfg)
        else:
            dest_root = (data_dir() / "tmp" / "exports" / "bundles").resolve()
            dest_root.mkdir(parents=True, exist_ok=True)
            staged = True

        bundle_dir, written = CP.export_candidate_bundle(
            dest_root,
            cand_name,
            files,
            fields,
            journal=ctx.journal,
        )

        # Also create a downloadable ZIP artifact for browser downloads
        safe_cand = sanitize_filename(cand_name) or "Candidate"
        zip_path = ctx.staged_export_path(f"{safe_cand}_bundle.zip", subdir="exports")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for wf in written:
                if wf.is_file():
                    zf.write(wf, arcname=f"{bundle_dir.name}/{wf.name}")

        ctx.log(f"Exported {len(written)} file(s) for {cand_name} to {bundle_dir}", "ok", tool=ctl.id)
        return {
            "bundle_dir": str(bundle_dir),
            "written": [str(w) for w in written],
            "count": len(written),
            "staged": staged,
            "zip_path": str(zip_path),
            "download_url": req.download_url(zip_path),
        }

    def handle_whatsapp_url(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        phone = str(body.get("phone") or "").strip()
        if not phone and ctl.selected_record is not None:
            phone = ctl.selected_record.summary_map.get("phone", "")
        if not phone:
            raise ApiError(400, "No phone number found for this candidate.")
        cc = str(ctx.settings.get("match.default_country_code", "") or "")
        url = whatsapp_search_url(phone, cc)
        if not url:
            raise ApiError(400, f"Invalid phone number: {phone}")
        return {"url": url}

    def handle_open_sheet(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        target = str(body.get("path") or "").strip()
        if not target:
            target = (
                ctl.selected_record.source_path
                if ctl.selected_record is not None and ctl.selected_record.source_path
                else ctl.resolved_sources().sheet.path
            )
        if not target or not Path(target).is_file():
            raise ApiError(404, "No candidate sheet file is currently available.")
        p = validate_safe_path(target, must_be_file=True)
        open_path(p)
        return {"path": str(p)}

    def handle_open_in_visa(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        pid = str(body.get("person_id") or "").strip()
        if not pid:
            if ctl.profile and ctl.profile.visa_hits:
                pid = ctl.profile.visa_hits[0].person_id
        if not pid:
            raise ApiError(400, "No Visa Tracker record selected.")
        nav = ctx.send_to("visa", [], select_id=pid)
        return {"person_id": pid, "navigate": nav}

    router.get("/api/tools/candidate_lookup/sources", handle_sources)
    router.post("/api/tools/candidate_lookup/search", handle_search)
    router.post("/api/tools/candidate_lookup/refresh", handle_refresh)
    router.post("/api/tools/candidate_lookup/select-record", handle_select_record)
    router.post("/api/tools/candidate_lookup/export-bundle", handle_export_bundle)
    router.post("/api/tools/candidate_lookup/whatsapp-url", handle_whatsapp_url)
    router.post("/api/tools/candidate_lookup/open-sheet", handle_open_sheet)
    router.post("/api/tools/candidate_lookup/open-in-visa", handle_open_in_visa)
