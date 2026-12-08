"""Tk-free Home dashboard controller & REST routes."""
from __future__ import annotations

from typing import Any

from . import extract_request_paths

_NOT_CARDS = ("home",)


class HomeController:
    """Headless web controller for the Home dashboard."""

    id = "home"

    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def targets(self) -> list[dict[str, Any]]:
        snap = self.ctx.tools_snapshot()
        return [t for t in snap["tools"] if not t["hidden"] and t["id"] not in _NOT_CARDS]

    def state(self) -> dict[str, Any]:
        s = self.ctx.settings
        snap = self.ctx.tools_snapshot()
        show_stats = s.get_bool("home.show_stats", True)
        show_desc = s.get_bool("home.show_descriptions", True)
        show_hidden = s.get_bool("home.show_hidden_strip", True)
        show_activity = s.get_bool("home.show_activity", True)

        cards: list[dict[str, Any]] = []
        hidden_strip: list[dict[str, Any]] = []
        for t in snap["tools"]:
            if t["id"] in _NOT_CARDS:
                continue
            if t["hidden"]:
                if show_hidden:
                    hidden_strip.append({
                        "id": t["id"],
                        "title": t["title"],
                        "icon": t["icon"],
                        "description": t["description"],
                    })
                continue
            meta = self.ctx.tool_meta(t["id"])
            can_show_stats = show_stats and (
                bool(meta and meta.stats_when_closed) or bool(t["stats"])
            )
            cards.append({
                "id": t["id"],
                "title": t["title"],
                "icon": t["icon"],
                "description": t["description"] if show_desc else "",
                "stats": t["stats"] if can_show_stats else {},
                "badge": t["badge"],
                "is_hub": t["is_hub"],
                "members": t.get("members", []),
            })

        logs_out = (
            [
                {"stamp": st, "level": lv, "tool": tl, "message": mg}
                for st, lv, tl, mg in list(self.ctx.logs)
            ]
            if show_activity
            else []
        )
        return {
            "columns": max(1, min(5, s.get_int("home.columns", 3))),
            "show_descriptions": show_desc,
            "show_stats": show_stats,
            "show_hidden_strip": show_hidden,
            "show_activity": show_activity,
            "cards": cards,
            "hidden_tools": hidden_strip,
            "activity": logs_out,
        }

    def accept_files(self, paths: list[str], select_id: str = "") -> dict[str, Any]:
        clean = [str(p) for p in paths if str(p).strip()]
        return {"paths": clean, "targets": self.targets()}

    def drop(self, paths: list[str], target_tool: str = "", select_id: str = "") -> dict[str, Any]:
        clean = [str(p) for p in paths if str(p).strip()]
        if not target_tool:
            return {"dispatched": False, "paths": clean, "targets": self.targets()}
        nav = self.ctx.send_to(target_tool, clean, select_id=select_id)
        return {"dispatched": True, "navigate": nav}


def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    ctl = HomeController(ctx)
    ctx.register_controller("home", ctl)

    def handle_state(_req: RequestContext) -> dict[str, Any]:
        return ctl.state()

    def handle_drop(req: RequestContext) -> dict[str, Any]:
        paths, body = extract_request_paths(req, allow_dirs=True)
        path_strs = [str(p) for p in paths]
        if not path_strs:
            raise ApiError(400, "No files or folders dropped.")
        target = str(body.get("target_tool") or body.get("tool_id") or "").strip()
        select_id = str(body.get("select_id") or "").strip()
        try:
            return ctl.drop(path_strs, target_tool=target, select_id=select_id)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc

    router.get("/api/tools/home/state", handle_state)
    router.post("/api/tools/home/drop", handle_drop)
