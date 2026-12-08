"""Pure-Python Theme palette, Settings schema/values/backup, Folders panel, AI test, Rules test, Libraries, Sheets & Autocomplete APIs."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from ..core import candidate_lookup as CL
from ..core import llm
from ..core.aimode import INHERIT, MODE_CHOICES_INHERIT
from ..core.autocomplete import (
    MATCH_MODES as AC_MATCH_MODES,
    format_shortcuts,
    parse_keywords as ac_parse_keywords,
    parse_shortcuts as ac_parse_shortcuts,
    validate_shortcut,
)
from ..core.doctypes import CHECK_TYPES
from ..core.fields import ALL_KINDS, BUILTIN_KINDS, ExtractContext, FieldEngine, FieldSpec, map_error, parse_map_rules
from ..core.migrate import import_old_settings
from ..core.rules import (
    BUILTIN_DETECTORS,
    KIND_LABELS,
    KINDS,
    LEVEL_HELP,
    LEVEL_LABELS,
    LEVELS,
    MATCH_MODES,
    REGEX_SNIPPETS,
    RULE_LIBRARY,
    SCOPES,
    Rule,
    evaluate_rule,
)
from ..core.schema import Opt, Page
from ..core.sheets import SheetError
from ..core.system import system_prefers_dark
from ..core.templates import FILTERS
from ..core.textutil import slugify
from ..options import shared_pages
from .fs_api import validate_safe_path

# Pure-Python Theme constants mirrored from utilshub/ui/theme.py (strictly Tk-free)
LIGHT = dict(
    bg="#f3f4f6",
    surface="#ffffff",
    surface2="#eceef2",
    fg="#1c2128",
    muted="#667085",
    line="#d0d5dd",
    input="#ffffff",
    ok="#157f3b",
    warn="#b45309",
    err="#b42318",
    info="#1d4ed8",
    sel_fg="#ffffff",
    canvas="#e4e7ec",
    hover="#e6e9ee",
)
DARK = dict(
    bg="#16191e",
    surface="#1f242b",
    surface2="#272d35",
    fg="#e6e9ee",
    muted="#98a2b3",
    line="#363d47",
    input="#171b20",
    ok="#4ade80",
    warn="#fbbf24",
    err="#f87171",
    info="#60a5fa",
    sel_fg="#0b1220",
    canvas="#101317",
    hover="#2d343d",
)
ACCENTS = {
    "Blue": "#2563eb",
    "Teal": "#0d9488",
    "Green": "#16a34a",
    "Purple": "#7c3aed",
    "Orange": "#ea580c",
    "Rose": "#e11d48",
    "Slate": "#475569",
}
DENSITY_PAD = {"compact": 2, "normal": 4, "comfortable": 7}
DENSITY_ROW = {"compact": 22, "normal": 26, "comfortable": 32}

PATH_KINDS = ("folder", "file", "append", "save")
_KIND_BADGES = {
    "folder": "Folder",
    "file": "File",
    "append": "CSV log",
    "save": "Save file",
}
_CUSTOM_PANEL_MAP = {
    "home": "toolmanager",
    "folders": "folders",
    "ai": "ai",
    "autocomplete": "autocomplete",
}


def _mix(c1: str, c2: str, t: float) -> str:
    a = [int(c1[i : i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i : i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def _default_font_family() -> str:
    if sys.platform.startswith("win"):
        return "Segoe UI"
    if sys.platform == "darwin":
        return "Helvetica Neue"
    return "sans-serif"


def compute_palette(settings) -> dict[str, Any]:
    """Pure-Python ThemeManager-compatible palette computation (no Tk)."""
    g = settings.get
    mode = str(g("ui.theme", "system") or "system")
    dark = system_prefers_dark() if mode == "system" else (mode == "dark")
    p: dict[str, Any] = dict(DARK if dark else LIGHT)
    high_contrast = bool(g("ui.high_contrast", False))
    if high_contrast:
        p.update(fg="#ffffff" if dark else "#000000", line=p["muted"])

    accent_name = str(g("ui.accent", "Blue") or "Blue")
    acc = ACCENTS.get(accent_name, accent_name if accent_name.startswith("#") else ACCENTS["Blue"])
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", acc):
        acc = ACCENTS["Blue"]

    p["accent"] = acc
    p["accent_fg"] = (
        "#0b1220" if dark and sum(int(acc[i : i + 2], 16) for i in (1, 3, 5)) > 450 else "#ffffff"
    )
    p["accent_soft"] = _mix(acc, p["surface"], 0.82 if not dark else 0.72)
    p["accent_hover"] = _mix(acc, "#000000" if not dark else "#ffffff", 0.12)
    p["sel_fg"] = p["accent_fg"]

    for key in ("ok", "warn", "err"):
        custom = str(g(f"ui.color_{key}", "") or "").strip()
        if custom:
            p[key] = custom

    density = str(g("ui.density", "normal") or "normal")
    font_size = int(float(g("ui.font_size", 10) or 10))
    font_family = str(g("ui.font_family", "") or "").strip() or _default_font_family()
    scale = float(g("ui.scale", 1.0) or 1.0)
    p.update(
        {
            "dark": dark,
            "theme_mode": mode,
            "accent_name": accent_name,
            "high_contrast": high_contrast,
            "density": density,
            "pad": DENSITY_PAD.get(density, 4),
            "row_height": int(DENSITY_ROW.get(density, 26) * scale * font_size / 10),
            "font_size": font_size,
            "font_family": font_family,
            "scale": scale,
            "accents": dict(ACCENTS),
        }
    )
    return p


def is_managed_path_opt(opt: Opt) -> bool:
    return opt.kind in PATH_KINDS and not opt.advanced


def _ordered_member_path_opts(member, opts: list[Opt]) -> list[Opt]:
    in_key = f"{member.id}.{member.input_path_key}" if getattr(member, "input_path_key", "") else ""
    out_key = f"{member.id}.{member.output_path_key}" if getattr(member, "output_path_key", "") else ""

    def sort_key(opt: Opt) -> tuple[int, str]:
        if opt.key == in_key:
            return (0, opt.key)
        if opt.key == out_key:
            return (1, opt.key)
        if opt.kind == "folder":
            return (2, opt.label.lower())
        if opt.kind == "file":
            return (3, opt.label.lower())
        return (4, opt.label.lower())

    return sorted(opts, key=sort_key)


def feature_path_groups(ctx) -> list[tuple[str, str, str, list[Opt]]]:
    groups: list[tuple[str, str, str, list[Opt]]] = []
    for page in shared_pages():
        if page.id == "folders":
            continue
        opts = [
            o
            for o in page.opts
            if is_managed_path_opt(o) and ctx.settings.opt(o.key) is not None
        ]
        if opts:
            groups.append((page.id, page.icon, page.title, opts))

    for tool in ctx.sorted_tools():
        members = tool.members if tool.is_hub else [tool]
        for member in members:
            raw_opts = ctx.settings.opts(f"{member.id}.")
            managed = [o for o in raw_opts if is_managed_path_opt(o)]
            if managed:
                groups.append(
                    (member.id, member.icon, member.title, _ordered_member_path_opts(member, managed))
                )
    return groups


def feature_path_keys(ctx) -> list[str]:
    return [opt.key for _gid, _icon, _title, opts in feature_path_groups(ctx) for opt in opts]


def _raw_page_opts(ctx, page: Page) -> list[Opt]:
    if page.opts:
        return list(page.opts)
    return [o for o in ctx.settings.opts("") if o.page_id == page.id]


def _page_opts(ctx, page: Page) -> list[Opt]:
    if page.id == "folders":
        return []
    return [o for o in _raw_page_opts(ctx, page) if not is_managed_path_opt(o)]


def _moved_path_opts(ctx, page: Page) -> list[Opt]:
    if page.id == "folders":
        return []
    return [o for o in _raw_page_opts(ctx, page) if is_managed_path_opt(o)]


def _serialize_opt(opt: Opt) -> dict[str, Any]:
    return {
        "key": opt.key,
        "default": None if opt.kind == "secret" else opt.default,
        "label": opt.label,
        "kind": opt.kind,
        "help": opt.help,
        "section": opt.section,
        "choices": [[val, lbl] for val, lbl in opt.choice_pairs()] if opt.choices else None,
        "min": opt.min,
        "max": opt.max,
        "step": opt.step,
        "advanced": opt.advanced,
        "editor": opt.editor,
        "filetypes": opt.filetypes,
        "width": opt.width,
        "page_id": opt.page_id,
    }


def _redacted_values(ctx) -> tuple[dict[str, Any], dict[str, bool]]:
    raw = ctx.settings.all_values()
    out: dict[str, Any] = {}
    is_def: dict[str, bool] = {}
    for k, v in raw.items():
        opt = ctx.settings.opt(k)
        is_def[k] = ctx.settings.is_default(k)
        if opt and opt.kind == "secret":
            out[k] = {"__masked__": True, "has_value": bool(str(v or "").strip())}
        else:
            out[k] = v
    return out, is_def


def _field_library() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    kind_map = {"keyword": "keywords"}
    for group, rule in RULE_LIBRARY:
        spec = FieldSpec(
            key=slugify(rule.label),
            label=rule.label,
            kind=kind_map.get(rule.kind, rule.kind),
            pattern=rule.pattern,
            ignore_case=rule.ignore_case,
            multiple=rule.multiple,
        )
        out.append({"group": group, "label": rule.label, "record": spec.to_dict()})
    out.append(
        {
            "group": "Built-in smart",
            "label": "Full name",
            "record": FieldSpec("name", "Full name", "name", level="required").to_dict(),
        }
    )
    out.append(
        {
            "group": "Built-in smart",
            "label": "Nationality",
            "record": FieldSpec("nationality", "Nationality", "nationality", multiple=False).to_dict(),
        }
    )
    out.append(
        {
            "group": "Built-in smart",
            "label": "Job title",
            "record": FieldSpec("job_title", "Job title", "job_title").to_dict(),
        }
    )
    out.append(
        {
            "group": "Built-in smart",
            "label": "Company",
            "record": FieldSpec("company", "Company", "company").to_dict(),
        }
    )
    out.append(
        {
            "group": "AI (needs Ollama, Settings > AI)",
            "label": "Described in plain words",
            "record": FieldSpec(
                "custom_value", "My value", "ai", ai_mode="ai", ai_hint="describe it here"
            ).to_dict(),
        }
    )
    out.append(
        {
            "group": "Other",
            "label": "Mapped from job title (e.g. Interviewer)",
            "record": FieldSpec(
                "interviewer",
                "Interviewer",
                "map",
                source="job_title",
                fuzzy=True,
                multiple=False,
                pattern="Muhasan = general worker, labourer",
            ).to_dict(),
        }
    )
    out.append(
        {
            "group": "Other",
            "label": "Today's date",
            "record": FieldSpec("date", "Date", "today").to_dict(),
        }
    )
    out.append(
        {
            "group": "Other",
            "label": "Manual note (typed)",
            "record": FieldSpec("notes", "Notes", "manual").to_dict(),
        }
    )
    return out


def _csv_library() -> list[dict[str, Any]]:
    return [
        {"group": "Candidate details", "label": "Candidate name", "record": {"header": "Candidate Name", "value": "{name}", "enabled": True}},
        {"group": "Candidate details", "label": "Phone", "record": {"header": "Phone", "value": "{phone}", "enabled": True}},
        {"group": "Candidate details", "label": "Email", "record": {"header": "Email", "value": "{email}", "enabled": True}},
        {"group": "Candidate details", "label": "Job title", "record": {"header": "Job Title", "value": "{job_title}", "enabled": True}},
        {"group": "Candidate details", "label": "Company", "record": {"header": "Company", "value": "{company}", "enabled": True}},
        {"group": "Candidate details", "label": "Nationality", "record": {"header": "Nationality", "value": "{nationality}", "enabled": True}},
        {"group": "Interview & Review", "label": "Interviewer", "record": {"header": "Interviewer", "value": "{interviewer}", "enabled": True}},
        {"group": "Interview & Review", "label": "Interview date", "record": {"header": "Date", "value": "{date}", "enabled": True}},
        {"group": "Interview & Review", "label": "Review status", "record": {"header": "Status", "value": "{status}", "enabled": True}},
        {"group": "File details", "label": "Saved file name", "record": {"header": "Saved File", "value": "{saved_as}", "enabled": True}},
        {"group": "File details", "label": "Original file name", "record": {"header": "Original File", "value": "{original_file}", "enabled": True}},
        {"group": "File details", "label": "Sub-folder", "record": {"header": "Folder", "value": "{folder}", "enabled": True}},
        {"group": "File details", "label": "Timestamp", "record": {"header": "Timestamp", "value": "{timestamp}", "enabled": True}},
    ]


def _map_probe(d: dict[str, Any]) -> str:
    words = [
        v[3:] if v.lower().startswith("re:") else re.escape(v)
        for _, vs in parse_map_rules(d.get("pattern", ""))
        for v in vs
    ]
    return "|".join(words) or "(?!)"


def _serialize_ac_field(ac, d) -> dict[str, Any]:
    cfg = ac.config(d.id)
    return {
        "id": d.id,
        "label": d.label,
        "group": d.group,
        "mode": d.mode,
        "separators": d.separators,
        "sensitive": d.sensitive,
        "default_enabled": d.default_enabled,
        "description": d.description,
        "linked": list(d.linked),
        "enabled": cfg.enabled,
        "keywords": list(cfg.keywords),
        "shortcuts": dict(cfg.shortcuts),
        "learn": cfg.learn,
        "learned_count": ac.learned_count(d.id),
        "customised": ac.is_customised(d.id),
    }


def register_routes(router, ctx) -> None:
    from .server import ApiError, RequestContext

    # ------------------------------------------------------------------ theme
    router.get("/api/theme/palette", lambda _r: {"palette": compute_palette(ctx.settings)})

    # ------------------------------------------------------------------ schema & values
    def handle_schema(_req: RequestContext) -> dict[str, Any]:
        pages_out: list[dict[str, Any]] = []
        groups_order: list[str] = []
        by_group: dict[str, list[str]] = {}
        for p in ctx.settings_pages():
            grp = p.group or "Other"
            if grp not in by_group:
                groups_order.append(grp)
                by_group[grp] = []
            by_group[grp].append(p.id)
            opts = _page_opts(ctx, p)
            moved = _moved_path_opts(ctx, p)
            pages_out.append(
                {
                    "id": p.id,
                    "title": p.title,
                    "icon": p.icon,
                    "order": p.order,
                    "description": p.description,
                    "group": grp,
                    "custom_panel": _CUSTOM_PANEL_MAP.get(p.id, ""),
                    "moved_paths_count": len(moved),
                    "opts": [_serialize_opt(o) for o in opts],
                }
            )
        return {
            "pages": pages_out,
            "groups": [{"name": g, "page_ids": by_group[g]} for g in groups_order],
            "managed_path_keys": feature_path_keys(ctx),
        }

    router.get("/api/settings/schema", handle_schema)

    def handle_values(_req: RequestContext) -> dict[str, Any]:
        vals, is_def = _redacted_values(ctx)
        return {"values": vals, "is_default": is_def}

    router.get("/api/settings/values", handle_values)

    def _apply_setting(key: str, value: Any) -> None:
        opt = ctx.settings.opt(key)
        if opt and opt.kind == "secret":
            if isinstance(value, dict) and value.get("__masked__"):
                return
            value = "" if value is None else str(value).strip()
        elif opt:
            if opt.kind == "bool":
                value = bool(value)
            elif opt.kind in ("int", "percent"):
                try:
                    num = int(float(value))
                except (TypeError, ValueError) as exc:
                    raise ApiError(400, f"Invalid integer value for '{key}'.") from exc
                if opt.min is not None:
                    num = max(int(opt.min), num)
                if opt.max is not None:
                    num = min(int(opt.max), num)
                value = num
            elif opt.kind == "float":
                try:
                    fnum = float(value)
                except (TypeError, ValueError) as exc:
                    raise ApiError(400, f"Invalid number value for '{key}'.") from exc
                if opt.min is not None:
                    fnum = max(float(opt.min), fnum)
                if opt.max is not None:
                    fnum = min(float(opt.max), fnum)
                value = fnum
            elif opt.kind in ("folder", "file", "append", "color", "font"):
                value = str(value or "").strip()
        ctx.settings.set(key, value)

    def handle_set(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if "updates" in body:
            updates = body.get("updates")
            if not isinstance(updates, dict):
                raise ApiError(400, "Expected 'updates' object.")
            for k, v in updates.items():
                _apply_setting(str(k), v)
        else:
            key = str(body.get("key") or "").strip()
            if not key:
                raise ApiError(400, "Missing setting 'key'.")
            _apply_setting(key, body.get("value"))
        vals, is_def = _redacted_values(ctx)
        return {"values": vals, "is_default": is_def, "palette": compute_palette(ctx.settings)}

    router.post("/api/settings/set", handle_set)

    def handle_reset(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        key = str(body.get("key") or "").strip()
        if not key:
            raise ApiError(400, "Missing setting 'key'.")
        ctx.settings.reset(key)
        vals, is_def = _redacted_values(ctx)
        return {"key": key, "values": vals, "is_default": is_def, "palette": compute_palette(ctx.settings)}

    router.post("/api/settings/reset", handle_reset)

    def handle_reset_page(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        page_id = str(body.get("page_id") or "").strip()
        page = next((p for p in ctx.settings_pages() if p.id == page_id), None)
        if page is None:
            raise ApiError(404, f"Unknown settings page: {page_id}")
        keys = feature_path_keys(ctx) if page_id == "folders" else [o.key for o in _page_opts(ctx, page)]
        for k in keys:
            ctx.settings.reset(k)
        vals, is_def = _redacted_values(ctx)
        return {
            "page_id": page_id,
            "reset_keys": keys,
            "values": vals,
            "is_default": is_def,
            "palette": compute_palette(ctx.settings),
        }

    router.post("/api/settings/reset-page", handle_reset_page)

    def handle_export(req: RequestContext) -> Any:
        dest_raw = req.q("dest_path", "").strip()
        if dest_raw:
            dest = validate_safe_path(dest_raw)
        else:
            dest = ctx.staged_export_path("utilshub-settings.json", subdir="exports")
        ctx.settings.export_to(dest)
        if req.q_bool("raw", False):
            req.send_file(dest, content_type="application/json; charset=utf-8", filename=dest.name, attachment=True)
            return None
        exported = json.loads(dest.read_text(encoding="utf-8"))
        return {
            "path": str(dest),
            "download_url": req.download_url(dest),
            "settings": exported,
        }

    router.get("/api/settings/export", handle_export)

    def handle_import(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        data: Any = None
        if "multipart/form-data" in ctype:
            parts = req.multipart_parts()
            for part in parts:
                if part.data:
                    try:
                        data = json.loads(part.data.decode("utf-8"))
                        break
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise ApiError(400, f"Invalid JSON upload: {exc}") from exc
        else:
            body = req.json_body()
            if isinstance(body.get("data"), dict):
                data = body["data"]
            elif body.get("path"):
                p = validate_safe_path(body["path"], must_be_file=True)
                try:
                    n = ctx.settings.import_from(p)
                except (OSError, ValueError) as exc:
                    raise ApiError(400, f"Could not import settings: {exc}") from exc
                vals, is_def = _redacted_values(ctx)
                return {"imported": n, "values": vals, "is_default": is_def}
        if not isinstance(data, dict):
            raise ApiError(400, "Expected JSON object or settings file.")
        count = 0
        for key, value in data.items():
            if str(key).startswith("_"):
                continue
            ctx.settings.set(str(key), value, save=False)
            count += 1
        ctx.settings._schedule_save()
        vals, is_def = _redacted_values(ctx)
        return {"imported": count, "values": vals, "is_default": is_def}

    router.post("/api/settings/import", handle_import)

    def handle_import_old(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        folder = validate_safe_path(body.get("folder", ""), must_be_dir=True)
        lines = import_old_settings(ctx.settings, folder)
        vals, is_def = _redacted_values(ctx)
        return {"lines": lines, "values": vals, "is_default": is_def}

    router.post("/api/settings/import-old", handle_import_old)

    # ------------------------------------------------------------------ folders, AI, rules, libraries, sheets
    def handle_folders(_req: RequestContext) -> dict[str, Any]:
        groups_out: list[dict[str, Any]] = []
        for gid, icon, title, opts in feature_path_groups(ctx):
            items = []
            for o in opts:
                d = _serialize_opt(o)
                d["badge"] = _KIND_BADGES.get(o.kind, o.kind.title())
                d["value"] = ctx.settings.get(o.key, "")
                d["is_default"] = ctx.settings.is_default(o.key)
                items.append(d)
            groups_out.append({"id": gid, "icon": icon, "title": title, "opts": items})
        return {"groups": groups_out}

    router.get("/api/settings/folders", handle_folders)

    def handle_ai_test(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        cfg = llm.LlmConfig.from_settings(ctx.settings)
        cfg.enabled = True
        ov = body.get("overrides") if isinstance(body.get("overrides"), dict) else {}
        for attr in ("provider", "host", "api_key", "text_model", "vision_model"):
            if attr in ov and ov[attr] is not None:
                setattr(cfg, attr, str(ov[attr]))
        ok, msg, models = llm.ping(cfg)
        return {"connected": ok, "message": msg, "models": models}

    router.post("/api/settings/ai/test", handle_ai_test)

    def handle_ai_models(_req: RequestContext) -> dict[str, Any]:
        cfg = llm.LlmConfig.from_settings(ctx.settings)
        models: list[str] = []
        err = ""
        try:
            models = llm.list_models(cfg)
        except llm.LlmError as exc:
            err = str(exc)
        return {
            "models": models,
            "error": err,
            "suggested_text": list(llm.SUGGESTED_TEXT_MODELS),
            "suggested_vision": list(llm.SUGGESTED_VISION_MODELS),
            "presets": [{"label": a, "provider": b, "host": c} for a, b, c in llm.PRESETS],
        }

    router.get("/api/settings/ai/models", handle_ai_models)

    def handle_rules_test(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        sample = str(body.get("sample") or "")
        filename = str(body.get("filename") or "")
        if not sample.strip() and not filename.strip():
            return {"hit": False, "values": [], "spans": [], "error": ""}
        if isinstance(body.get("field"), dict):
            fd = body["field"]
            if fd.get("kind") in BUILTIN_KINDS:
                spec = FieldSpec.from_dict(fd)
                extracted = FieldEngine([spec], ExtractContext.from_settings(ctx.settings)).extract(sample)
                vals = list(extracted.get(spec.key) or [])
                return {"hit": bool(vals), "values": vals, "spans": [], "error": ""}
            if fd.get("kind") == "map":
                rule = Rule(label=fd.get("label", ""), kind="regex", pattern=_map_probe(fd))
            else:
                rule = FieldSpec.from_dict(fd).rule()
        else:
            rule = Rule.from_dict(body.get("rule") or {})
        res = evaluate_rule(rule, sample, filename, ctx.fuzzy_threshold())
        return {
            "hit": res.hit,
            "values": res.values,
            "spans": [list(sp) for sp in res.spans],
            "error": res.error,
        }

    router.post("/api/settings/rules/test", handle_rules_test)

    def handle_libraries(_req: RequestContext) -> dict[str, Any]:
        return {
            "field_library": _field_library(),
            "csv_library": _csv_library(),
            "rule_library": [
                {"group": g, "label": r.label, "record": r.to_dict()} for g, r in RULE_LIBRARY
            ],
            "regex_snippets": [{"label": lbl, "pattern": pat} for lbl, pat in REGEX_SNIPPETS],
            "field_kinds": [[k, v] for k, v in ALL_KINDS.items()],
            "rule_kinds": [[k, KIND_LABELS[k]] for k in KINDS],
            "levels": [[lv, LEVEL_LABELS[lv], LEVEL_HELP[lv]] for lv in LEVELS],
            "match_modes": [list(m) for m in MATCH_MODES],
            "scopes": [list(s) for s in SCOPES],
            "ai_mode_choices": [list(m) for m in MODE_CHOICES_INHERIT],
            "check_types": [
                {
                    "id": k,
                    "label": ct.label,
                    "help": ct.help,
                    "arg_label": ct.arg_label,
                    "arg_default": ct.arg_default,
                }
                for k, ct in CHECK_TYPES.items()
            ],
            "template_filters": list(FILTERS),
            "builtin_detectors": [[k, v[0]] for k, v in BUILTIN_DETECTORS.items()],
            "inherit_sentinel": INHERIT,
        }

    router.get("/api/settings/libraries", handle_libraries)

    def handle_sheets_inspect(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if body.get("clear_cache"):
            CL.clear_caches()
        p = validate_safe_path(body.get("path", ""), must_be_file=True)
        try:
            hdr = max(1, min(50, int(float(body.get("header_row", 1) or 1))))
        except (TypeError, ValueError):
            hdr = 1
        try:
            all_tabs, cols_by_tab = CL.inspect_workbook(str(p), header_row=hdr, all_sheets=True)
        except SheetError as exc:
            raise ApiError(422, str(exc), "sheet_error") from exc
        return {
            "path": str(p),
            "header_row": hdr,
            "sheets": all_tabs,
            "columns_by_tab": cols_by_tab,
            "all_columns": CL.union_columns(cols_by_tab),
        }

    router.post("/api/settings/sheets/inspect", handle_sheets_inspect)

    # ------------------------------------------------------------------ Autocomplete APIs
    def handle_ac_fields(_req: RequestContext) -> dict[str, Any]:
        ac = ctx.autocomplete
        opts = ac.options()
        return {
            "options": {
                "enabled": opts.enabled,
                "auto_popup": opts.auto_popup,
                "min_chars": opts.min_chars,
                "max_items": opts.max_items,
                "match": opts.match,
                "expand_on_space": opts.expand_on_space,
                "tab_accepts": opts.tab_accepts,
                "learn": opts.learn,
            },
            "match_modes": [list(m) for m in AC_MATCH_MODES],
            "fields": [_serialize_ac_field(ac, d) for d in ac.fields()],
        }

    router.get("/api/autocomplete/fields", handle_ac_fields)

    def handle_ac_field_get(req: RequestContext) -> dict[str, Any]:
        ac = ctx.autocomplete
        fid = req.params["id"]
        d = ac.definition(fid)
        out = _serialize_ac_field(ac, d)
        out["learned"] = ac.learned.get(fid)
        return {"field": out}

    router.get("/api/autocomplete/field/{id}", handle_ac_field_get)

    def handle_ac_field_post(req: RequestContext) -> dict[str, Any]:
        ac = ctx.autocomplete
        fid = req.params["id"]
        body = req.json_body()
        if "enabled" in body:
            ac.set_enabled(fid, bool(body["enabled"]))
        if "learn" in body:
            ac.set_learn(fid, bool(body["learn"]))
        if "keywords" in body:
            kws = body["keywords"]
            if isinstance(kws, str):
                kws = ac_parse_keywords(kws)
            elif not isinstance(kws, list):
                raise ApiError(400, "Expected 'keywords' list or string.")
            ac.set_keywords(fid, [str(x) for x in kws])
        if body.get("sort_keywords"):
            cur_kw = ac.config(fid).keywords
            ac.set_keywords(fid, sorted(cur_kw, key=str.casefold))
        if body.get("add_keyword"):
            ac.add_keyword(fid, str(body["add_keyword"]))
        if "shortcuts" in body:
            sc = body["shortcuts"]
            if isinstance(sc, str):
                parsed, problems = ac_parse_shortcuts(sc)
                if problems and not parsed:
                    raise ApiError(400, problems[0])
                sc = parsed
            elif not isinstance(sc, dict):
                raise ApiError(400, "Expected 'shortcuts' object.")
            ac.set_shortcuts(fid, {str(k): str(v) for k, v in sc.items()})
        if "add_shortcut" in body and isinstance(body["add_shortcut"], dict):
            item = body["add_shortcut"]
            abbr = str(item.get("abbr") or "").strip()
            exp = str(item.get("text") or "").strip()
            replacing = str(item.get("replacing") or "").strip()
            cur = dict(ac.config(fid).shortcuts)
            err = validate_shortcut(abbr, exp, cur, replacing=replacing or (abbr if abbr in cur else ""))
            if err:
                raise ApiError(400, err)
            if replacing:
                cur.pop(replacing, None)
            cur[abbr] = exp
            ac.set_shortcuts(fid, cur)
        if body.get("delete_shortcut"):
            cur = dict(ac.config(fid).shortcuts)
            cur.pop(str(body["delete_shortcut"]), None)
            ac.set_shortcuts(fid, cur)
        d = ac.definition(fid)
        out = _serialize_ac_field(ac, d)
        out["learned"] = ac.learned.get(fid)
        return {"field": out}

    router.post("/api/autocomplete/field/{id}", handle_ac_field_post)

    def handle_ac_field_reset(req: RequestContext) -> dict[str, Any]:
        ac = ctx.autocomplete
        fid = req.params["id"]
        ac.reset_field(fid)
        return {"field": _serialize_ac_field(ac, ac.definition(fid))}

    router.post("/api/autocomplete/field/{id}/reset", handle_ac_field_reset)

    def handle_ac_field_forget(req: RequestContext) -> dict[str, Any]:
        ac = ctx.autocomplete
        fid = req.params["id"]
        ac.clear_learned(fid)
        return {"field": _serialize_ac_field(ac, ac.definition(fid))}

    router.post("/api/autocomplete/field/{id}/forget", handle_ac_field_forget)

    def handle_ac_query(req: RequestContext) -> dict[str, Any]:
        ac = ctx.autocomplete
        body = req.json_body()
        fid = str(body.get("field_id") or "").strip()
        if not fid:
            raise ApiError(400, "Missing 'field_id'.")
        text = str(body.get("text") or "")
        cursor = body.get("cursor")
        cursor_i = int(cursor) if cursor is not None else None
        extra = [str(x) for x in (body.get("extra") or [])]
        box_values = [str(x) for x in (body.get("box_values") or [])]
        force = bool(body.get("force", False))
        limit = int(body["limit"]) if body.get("limit") is not None else None
        multiline = bool(body.get("multiline", False))
        res = ac.suggest(
            fid,
            text,
            cursor=cursor_i,
            extra=extra,
            box_values=box_values,
            force=force,
            limit=limit,
            multiline=multiline,
        )
        if res is None:
            return {"enabled": ac.is_enabled(fid), "result": None}
        return {
            "enabled": ac.is_enabled(fid),
            "result": {
                "start": res.start,
                "end": res.end,
                "token": res.token,
                "items": [
                    {
                        "text": it.text,
                        "kind": it.kind,
                        "abbr": it.abbr,
                        "label": it.label,
                        "score": it.score,
                        "caret": it.caret,
                    }
                    for it in res.items
                ],
            },
        }

    router.post("/api/autocomplete/query", handle_ac_query)

    def handle_ac_expand(req: RequestContext) -> dict[str, Any]:
        ac = ctx.autocomplete
        body = req.json_body()
        fid = str(body.get("field_id") or "").strip()
        if not fid:
            raise ApiError(400, "Missing 'field_id'.")
        text = str(body.get("text") or "")
        cursor = int(body.get("cursor") if body.get("cursor") is not None else len(text))
        multiline = bool(body.get("multiline", False))
        exp = ac.expansion(fid, text, cursor, multiline=multiline)
        if exp is None:
            return {"expansion": None}
        return {
            "expansion": {
                "start": exp.start,
                "end": exp.end,
                "abbr": exp.abbr,
                "text": exp.text,
                "caret": exp.caret,
            }
        }

    router.post("/api/autocomplete/expand", handle_ac_expand)

    def handle_ac_learn(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        fid = str(body.get("field_id") or "").strip()
        val = str(body.get("value") or "")
        if not fid:
            raise ApiError(400, "Missing 'field_id'.")
        n = ctx.autocomplete.learn(fid, val)
        return {"stored": n, "learned_count": ctx.autocomplete.learned_count(fid)}

    router.post("/api/autocomplete/learn", handle_ac_learn)

    def handle_ac_master(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        on = bool(body.get("enabled", True))
        ctx.autocomplete.set_master(on)
        return {"enabled": ctx.autocomplete.master()}

    router.post("/api/autocomplete/master", handle_ac_master)

    def handle_ac_bulk(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        fids = [str(x) for x in (body.get("field_ids") or [])]
        on = bool(body.get("enabled", True))
        ctx.autocomplete.set_many_enabled(fids, on)
        return {"count": len(fids), "enabled": on}

    router.post("/api/autocomplete/bulk", handle_ac_bulk)

    def _read_import_text(req: RequestContext) -> tuple[str, str]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        if "multipart/form-data" in ctype:
            parts = req.multipart_parts()
            fid = req.q("field_id", "")
            text = ""
            for p in parts:
                if p.name == "field_id" and not p.filename:
                    fid = p.data.decode("utf-8", errors="ignore").strip()
                elif p.data:
                    text = p.data.decode("utf-8-sig", errors="replace")
            return fid, text
        body = req.json_body()
        fid = str(body.get("field_id") or "").strip()
        if body.get("path"):
            p = validate_safe_path(body["path"], must_be_file=True)
            return fid, p.read_text(encoding="utf-8-sig", errors="replace")
        return fid, str(body.get("text") or "")

    def handle_ac_import_keywords(req: RequestContext) -> dict[str, Any]:
        fid, raw_text = _read_import_text(req)
        if not fid:
            raise ApiError(400, "Missing 'field_id'.")
        ac = ctx.autocomplete
        extra = ac_parse_keywords(raw_text)
        before = ac.config(fid).keywords
        merged = ac_parse_keywords("\n".join(before + extra))
        ac.set_keywords(fid, merged)
        return {"field_id": fid, "added": max(0, len(merged) - len(before)), "keywords": merged}

    router.post("/api/autocomplete/import-keywords", handle_ac_import_keywords)

    def handle_ac_import_shortcuts(req: RequestContext) -> dict[str, Any]:
        fid, raw_text = _read_import_text(req)
        if not fid:
            raise ApiError(400, "Missing 'field_id'.")
        ac = ctx.autocomplete
        parsed, problems = ac_parse_shortcuts(raw_text)
        cur = dict(ac.config(fid).shortcuts)
        cur.update(parsed)
        ac.set_shortcuts(fid, cur)
        return {
            "field_id": fid,
            "imported": len(parsed),
            "problems": problems,
            "shortcuts": cur,
        }

    router.post("/api/autocomplete/import-shortcuts", handle_ac_import_shortcuts)

    def handle_ac_export_shortcuts(req: RequestContext) -> Any:
        fid = req.params["id"]
        ac = ctx.autocomplete
        content = format_shortcuts(ac.config(fid).shortcuts) + "\n"
        dest = ctx.staged_export_path(f"shortcuts_{slugify(fid)}.txt", subdir="exports")
        dest.write_text(content, encoding="utf-8")
        if req.q_bool("raw", False) or req.q_bool("download", False):
            req.send_file(dest, content_type="text/plain; charset=utf-8", filename="shortcuts.txt", attachment=True)
            return None
        return {
            "field_id": fid,
            "content": content,
            "path": str(dest),
            "download_url": req.download_url(dest),
        }

    router.get("/api/autocomplete/export-shortcuts/{id}", handle_ac_export_shortcuts)
