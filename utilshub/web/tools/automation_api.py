"""Automation Hub Tk-free REST API (`/api/tools/workflows/*`, `/api/tools/autopilot/*`, `/api/tools/history/*`)."""
from __future__ import annotations

import csv
import json
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ...core.fileops import batch_of
from ...core.ocr import OcrConfig
from ...core.settings import data_dir
from ...core.sheets import formula_safe
from ...core.system import open_path, reveal
from ...core.triggers import Trigger, TriggerRunner, TriggerStore, parse_extensions
from ...core.workflow import (
    BRICKS,
    GROUPS,
    TEMPLATES,
    Params,
    RunEnv,
    RunReport,
    Step,
    StepResult,
    Workflow,
    WorkflowStore,
    bricks_by_group,
    check_workflow,
    export_workflow,
    import_workflow,
    run_workflow,
)
from ..fs_api import stage_upload_bytes, validate_safe_path


# =========================================================================== 1. Workflows
class WorkflowsController:
    id = "workflows"

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._lock = threading.RLock()
        self.store = WorkflowStore(data_dir() / "workflows.json")
        self.wf = Workflow(self.store.unique_name("New workflow"))
        self.saved_name: str | None = None
        self.dirty = False
        self.inputs: list[str] = []
        self.results: dict[int, StepResult] = {}
        self.last_report: RunReport | None = None
        self.running = False

        last = str(self._get("last", "") or "")
        if last and self.store.get(last):
            self.wf = self.store.get(last).copy()
            self.saved_name = last

    def _get(self, key: str, default: Any = None) -> Any:
        return self.ctx.settings.get(f"workflows.{key}", default)

    def _put(self, key: str, value: Any) -> None:
        self.ctx.settings.set(f"workflows.{key}", value)

    def accept_files(self, paths: list[str], select_id: str = "") -> None:
        files: list[str] = []
        for p in paths:
            path = Path(p)
            if path.is_dir():
                files += sorted(
                    str(f) for f in path.iterdir() if f.is_file() and not f.name.startswith((".", "~$"))
                )
            elif path.is_file():
                files.append(str(path))
        self.inputs = files

    def _serialize_step(self, i: int, step: Step, issues_map: dict[int, list[str]]) -> dict[str, Any]:
        b = BRICKS.get(step.brick)
        summary = ""
        if b is not None and b.summary:
            try:
                summary = b.summary(Params(b, step.params))
            except Exception:
                summary = ""
        res = self.results.get(i)
        badge = ""
        if res:
            badge = (
                {"error": "failed", "skipped": "skipped", "stopped": "stopped"}.get(res.status)
                or (f"{res.n_in} → {res.n_out}" if res.n_in != res.n_out else f"{res.n_out}")
            )
        return {
            "index": i,
            "id": step.id,
            "brick": step.brick,
            "params": dict(step.params),
            "enabled": step.enabled,
            "title": b.title if b else "Unknown brick",
            "icon": b.icon if b else "❓",
            "color": b.color if b else "#667085",
            "summary": summary,
            "issues": issues_map.get(i, []),
            "result": (
                {
                    "status": res.status,
                    "n_in": res.n_in,
                    "n_out": res.n_out,
                    "message": res.message,
                    "seconds": round(res.seconds, 3),
                    "badge": badge,
                }
                if res
                else None
            ),
        }

    @staticmethod
    def _serialize_catalog() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        groups_out: list[dict[str, Any]] = []
        bricks_map: dict[str, Any] = {}
        for gid, title, color, blist in bricks_by_group():
            b_ids: list[str] = []
            for b in blist:
                b_ids.append(b.id)
                bricks_map[b.id] = {
                    "id": b.id,
                    "title": b.title,
                    "group": b.group,
                    "icon": b.icon,
                    "color": b.color,
                    "description": b.description,
                    "source": b.source,
                    "side_effect": b.side_effect,
                    "virtual_ok": b.virtual_ok,
                    "params": [
                        {
                            "key": p.key,
                            "label": p.label,
                            "kind": p.kind,
                            "default": p.default,
                            "choices": [list(c) for c in p.choice_pairs()] if p.choices else [],
                            "help": p.help,
                            "required": p.required,
                        }
                        for p in b.params
                    ],
                }
            groups_out.append({"id": gid, "title": title, "color": color, "brick_ids": b_ids})
        return groups_out, bricks_map

    def apply_workflow_dict(self, raw: dict[str, Any]) -> None:
        if not isinstance(raw, dict):
            return
        self.wf = Workflow.from_dict(raw)
        self.dirty = True

    def state(self) -> dict[str, Any]:
        with self._lock:
            issues_map = check_workflow(self.wf)
            groups_out, bricks_map = self._serialize_catalog()
            report_dict = None
            if self.last_report is not None:
                r = self.last_report
                report_dict = {
                    "workflow": r.workflow,
                    "preview": r.preview,
                    "ok": r.ok,
                    "message": r.message,
                    "summary": r.summary(),
                    "files": list(r.files),
                    "made": list(r.made),
                    "work_dir": r.work_dir,
                    "steps": [asdict(s) for s in r.steps],
                }
            return {
                "tool_id": self.id,
                "settings": {
                    "input_folder": str(self._get("input_folder", "") or ""),
                    "output_root": str(self._get("output_root", "") or ""),
                    "confirm_changes": bool(self._get("confirm_changes", True)),
                    "last": str(self._get("last", "") or ""),
                },
                "workflow": {
                    "name": self.wf.name,
                    "description": self.wf.description,
                    "output_folder": self.wf.output_folder,
                    "steps": [self._serialize_step(i, s, issues_map) for i, s in enumerate(self.wf.steps)],
                    "starts_with_input": self.wf.starts_with_input(),
                },
                "saved_name": self.saved_name,
                "dirty": self.dirty,
                "saved_names": self.store.names(),
                "saved_workflows": [
                    {"name": w.name, "description": w.description, "steps_count": len(w.steps)}
                    for w in self.store.items
                ],
                "templates": [
                    {
                        "index": idx,
                        "name": t.name,
                        "description": t.description,
                        "workflow": t.to_dict(),
                    }
                    for idx, t in enumerate(TEMPLATES)
                ],
                "brick_groups": groups_out,
                "bricks": bricks_map,
                "inputs": list(self.inputs),
                "issues": {str(k): v for k, v in issues_map.items()},
                "valid": len(issues_map) == 0,
                "last_report": report_dict,
                "running": self.running,
            }

    def stats(self) -> dict[str, Any]:
        return {"Saved workflows": len(self.store.items)}

    def badge(self) -> str:
        return ""

    def commands(self) -> list[dict[str, Any]]:
        return [
            {
                "id": f"workflow.run.{w.name}",
                "title": f"Run workflow: {w.name}",
                "group": "Workflows",
                "keywords": w.description,
                "shortcut": "",
            }
            for w in self.store.items
        ]

    def run_command(self, cmd_id: str, params: dict[str, Any] | None = None) -> Any:
        if cmd_id.startswith("workflow.run."):
            name = cmd_id[len("workflow.run.") :]
            wf = self.store.get(name)
            if wf is not None:
                self.wf = wf.copy()
                self.saved_name = name
                self.dirty = False
                return self.execute(preview=bool((params or {}).get("preview", False)))
        return None

    def execute(self, preview: bool = False) -> dict[str, Any]:
        issues = check_workflow(self.wf)
        if issues:
            first = min(issues)
            raise ValueError(f"Brick {first + 1}: {issues[first][0]}")
        self.results.clear()
        self.running = True
        wf_copy = self.wf.copy()
        inputs = list(self.inputs)
        out_root = Path(str(self._get("output_root", "") or (data_dir() / "workflow_output")))
        cfg = OcrConfig.from_settings(self.ctx.settings)

        def on_step(res: StepResult) -> None:
            self.results[res.index] = res

        try:
            env = RunEnv(
                out_root=out_root,
                journal=self.ctx.journal,
                ocr_cfg=cfg,
                log=lambda m, lv="info": self.ctx.log(m, lv, tool=self.id),
                notify=lambda m: self.ctx.notify(m, "ok"),
                open_path=lambda p: None,
                tool_id=self.id,
            )
            report = run_workflow(wf_copy, inputs, env, preview=preview, on_step=on_step)
            self.last_report = report
        finally:
            self.running = False

        return {
            "report": {
                "workflow": report.workflow,
                "preview": report.preview,
                "ok": report.ok,
                "message": report.message,
                "summary": report.summary(),
                "files": list(report.files),
                "made": list(report.made),
                "work_dir": report.work_dir,
                "steps": [asdict(s) for s in report.steps],
            },
            "state": self.state(),
        }


# =========================================================================== 2. Autopilot
class AutopilotController:
    id = "autopilot"

    def __init__(self, ctx, workflows_ctl: WorkflowsController) -> None:
        self.ctx = ctx
        self.workflows_ctl = workflows_ctl
        self.triggers = TriggerStore(data_dir() / "triggers.json")
        self.runner = TriggerRunner(
            self._from_watcher,
            say=lambda m, lv="info": self.ctx.log(m, lv, tool=self.id),
            max_per_minute=self.ctx.settings.get_int("autopilot.max_per_minute", 30),
        )
        self.last: dict[str, str] = {}
        self.ctx.settings.subscribe(
            "autopilot.max_per_minute",
            lambda _k, v: setattr(self.runner, "max_per_minute", max(3, int(v or 30))),
        )

    def _workflow_store(self) -> WorkflowStore:
        return self.workflows_ctl.store

    def _from_watcher(self, trig: Trigger, path: Path) -> None:
        self.ctx.bridge.call(self._submit, trig, [path], False)

    def _submit(self, trig: Trigger, files: list[Path], preview: bool = False) -> dict[str, Any] | None:
        wf = self._workflow_store().get(trig.workflow)
        if wf is None:
            self.ctx.log(
                f"Trigger '{trig.name}': the workflow '{trig.workflow}' no longer exists.", "error", tool=self.id
            )
            return None
        wf_copy = wf.copy()
        out_root = Path(str(self.ctx.settings.get("workflows.output_root", "") or (data_dir() / "workflow_output")))
        cfg = OcrConfig.from_settings(self.ctx.settings)
        label = files[0].name + (f" (+{len(files) - 1})" if len(files) > 1 else "")
        env = RunEnv(
            out_root=out_root,
            journal=self.ctx.journal,
            ocr_cfg=cfg,
            log=lambda m, lv="info": self.ctx.log(m, lv, tool=self.id),
            notify=lambda m: self.ctx.notify(m, "ok"),
            tool_id=self.id,
        )
        report = run_workflow(wf_copy, [str(p) for p in files], env, preview)
        if not preview:
            mine = {str(p) for p in files}
            for out in list(report.files) + list(report.made):
                if out not in mine:
                    self.runner.ignore(out)
        self.last[trig.id] = f"{time.strftime('%H:%M')} {report.summary() if report.ok else report.message}"[:80]
        msg = f"{trig.name}: {label} - " + (report.summary() if report.ok else report.message)
        self.ctx.log(msg, "ok" if report.ok else "error", tool=self.id)
        if self.ctx.settings.get_bool("auto.notify_done", True):
            self.ctx.notify(msg, "ok" if report.ok else "warn")
        self.ctx.events.publish("tool_update", {"tool": self.id, "event": "trigger_run", "payload": self.state()})
        return {
            "workflow": report.workflow,
            "preview": report.preview,
            "ok": report.ok,
            "message": report.message,
            "summary": report.summary(),
            "files": list(report.files),
            "made": list(report.made),
        }

    # ------------------------------------------------------------------ automation hooks
    def can_automate(self) -> bool:
        return any(t.enabled and not t.problem() for t in self.triggers.items)

    def auto_running(self) -> bool:
        return bool(self.runner.running_ids())

    def start_auto(self) -> None:
        for t in self.triggers.items:
            if t.enabled and not self.runner.is_running(t.id):
                self.runner.start(t)

    def stop_auto(self) -> None:
        self.runner.stop_all()

    def auto_incomplete(self) -> bool:
        wanted = [t for t in self.triggers.items if t.enabled and not t.problem()]
        return any(not self.runner.is_running(t.id) for t in wanted)

    def auto_summary(self) -> str:
        return f"{len(self.runner.running_ids())} of {len(self.triggers.items)} folder triggers on"

    def on_close(self) -> None:
        self.runner.stop_all()

    def stats(self) -> dict[str, Any]:
        return {"Triggers on": len(self.runner.running_ids())}

    def badge(self) -> str:
        return ""

    def commands(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "autopilot.start",
                "title": "Autopilot: start all watchers and triggers",
                "group": "Autopilot",
                "keywords": "watch triggers",
                "shortcut": "",
            },
            {
                "id": "autopilot.stop",
                "title": "Autopilot: stop all watchers and triggers",
                "group": "Autopilot",
                "keywords": "watch triggers",
                "shortcut": "",
            },
        ]

    def run_command(self, cmd_id: str, _params: dict[str, Any] | None = None) -> Any:
        if cmd_id == "autopilot.start":
            self.ctx.start_all_auto()
            return self.state()
        if cmd_id == "autopilot.stop":
            self.ctx.stop_all_auto()
            return self.state()
        return None

    def state(self) -> dict[str, Any]:
        tools_out: list[dict[str, Any]] = []
        for meta in self.ctx.iter_tool_metas():
            if meta.id == self.id:
                continue
            ctl = self.ctx.controllers.get(meta.id)
            if ctl is not None and hasattr(ctl, "can_automate") and ctl.can_automate():
                tools_out.append(
                    {
                        "id": meta.id,
                        "title": meta.title,
                        "icon": meta.icon,
                        "running": bool(ctl.auto_running()),
                        "summary": str(ctl.auto_summary()) if hasattr(ctl, "auto_summary") else "",
                    }
                )
        triggers_out: list[dict[str, Any]] = []
        for t in self.triggers.items:
            if t.id in self.runner.paused:
                state_lbl = "paused"
            elif self.runner.is_running(t.id):
                state_lbl = "on"
            else:
                state_lbl = "off" if t.enabled else "disabled"
            triggers_out.append(
                {
                    **t.to_dict(),
                    "state": state_lbl,
                    "running": self.runner.is_running(t.id),
                    "paused": t.id in self.runner.paused,
                    "problem": t.problem(),
                    "last": self.last.get(t.id, ""),
                    "handled_count": len(self.runner.handled_names(t.id)),
                }
            )
        return {
            "tool_id": self.id,
            "tools": tools_out,
            "triggers": triggers_out,
            "workflows": self._workflow_store().names(),
            "running_count": len(self.runner.running_ids()),
            "paused_count": len(self.runner.paused),
            "max_per_minute": self.runner.max_per_minute,
        }


# =========================================================================== 3. History & Undo
class HistoryController:
    id = "history"

    def __init__(self, ctx) -> None:
        self.ctx = ctx

    def stats(self) -> dict[str, Any]:
        return {
            "Can be undone": sum(
                1
                for e in self.ctx.journal.entries()
                if not e.undone and e.action in ("move", "copy", "rename")
            )
        }

    def badge(self) -> str:
        return ""

    def list_entries(self, tool_filter: str = "all", query: str = "") -> dict[str, Any]:
        j = self.ctx.journal
        all_entries = j.entries()
        tools = sorted({e.tool for e in all_entries})
        flt = None if (not tool_filter or tool_filter == "all") else tool_filter
        needle = (query or "").strip().lower()
        entries_out: list[dict[str, Any]] = []
        for e in reversed(j.entries(flt)):
            if needle and needle not in f"{e.tool} {e.action} {e.src} {e.dest} {e.note}".lower():
                continue
            can, why = j.can_undo(e)
            entries_out.append(
                {
                    "id": e.id,
                    "time": e.time,
                    "time_display": e.time.replace("T", " "),
                    "tool": e.tool,
                    "action": e.action,
                    "src": e.src,
                    "dest": e.dest,
                    "note": e.note,
                    "undone": e.undone,
                    "batch": batch_of(e),
                    "can_undo": can,
                    "why_not": why,
                }
            )
        undoable_count = sum(1 for x in entries_out if x["can_undo"])
        return {
            "tools": ["all"] + tools,
            "entries": entries_out,
            "count": len(entries_out),
            "undoable_count": undoable_count,
        }


# =========================================================================== Route Registration
def register_routes(router, ctx) -> None:
    from ..server import ApiError, RequestContext

    wf_ctl = WorkflowsController(ctx)
    auto_ctl = AutopilotController(ctx, wf_ctl)
    hist_ctl = HistoryController(ctx)

    for ctl in (wf_ctl, auto_ctl, hist_ctl):
        ctx.register_controller(ctl.id, ctl)

    # ------------------------------------------------------------------ 1. Workflows routes
    router.get("/api/tools/workflows/state", lambda _req: wf_ctl.state())

    def handle_wf_load(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if body.get("name"):
            name = str(body["name"])
            wf = wf_ctl.store.get(name)
            if wf is None:
                raise ApiError(404, f"Workflow not found: {name}")
            with wf_ctl._lock:
                wf_ctl.wf = wf.copy()
                wf_ctl.saved_name = name
                wf_ctl.dirty = False
                wf_ctl.results.clear()
                wf_ctl._put("last", name)
            return wf_ctl.state()
        if "template_index" in body or "template_name" in body:
            tpl: Workflow | None = None
            if "template_index" in body:
                idx = int(body["template_index"])
                if 0 <= idx < len(TEMPLATES):
                    tpl = TEMPLATES[idx]
            else:
                tname = str(body["template_name"])
                tpl = next((t for t in TEMPLATES if t.name == tname), None)
            if tpl is None:
                raise ApiError(404, "Template not found.")
            wf = tpl.copy()
            wf.name = wf_ctl.store.unique_name(wf.name)
            with wf_ctl._lock:
                wf_ctl.wf = wf
                wf_ctl.saved_name = None
                wf_ctl.dirty = True
                wf_ctl.results.clear()
            return wf_ctl.state()
        raise ApiError(400, "Provide 'name' or 'template_index'/'template_name'.")

    router.post("/api/tools/workflows/load", handle_wf_load)

    def handle_wf_new(_req: RequestContext) -> dict[str, Any]:
        with wf_ctl._lock:
            wf_ctl.wf = Workflow(wf_ctl.store.unique_name("New workflow"))
            wf_ctl.saved_name = None
            wf_ctl.dirty = False
            wf_ctl.results.clear()
        return wf_ctl.state()

    router.post("/api/tools/workflows/new", handle_wf_new)

    def handle_wf_save(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        with wf_ctl._lock:
            if isinstance(body.get("workflow"), dict):
                wf_ctl.apply_workflow_dict(body["workflow"])
            if body.get("name"):
                wf_ctl.wf.name = str(body["name"]).strip() or wf_ctl.wf.name
            if body.get("save_as"):
                wf_ctl.saved_name = None
            name = (wf_ctl.wf.name or "").strip() or "Workflow"
            wf_ctl.wf.name = name
            if wf_ctl.saved_name and wf_ctl.saved_name != name:
                wf_ctl.store.remove(wf_ctl.saved_name)
            wf_ctl.store.put(wf_ctl.wf)
            wf_ctl.saved_name = name
            wf_ctl.dirty = False
            wf_ctl._put("last", name)
        ctx.notify(f"Saved '{name}'", "ok")
        return wf_ctl.state()

    router.post("/api/tools/workflows/save", handle_wf_save)

    def handle_wf_delete(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        target = str(body.get("name") or wf_ctl.saved_name or "").strip()
        with wf_ctl._lock:
            if target and wf_ctl.store.get(target):
                wf_ctl.store.remove(target)
            wf_ctl.wf = Workflow(wf_ctl.store.unique_name("New workflow"))
            wf_ctl.saved_name = None
            wf_ctl.dirty = False
            wf_ctl.results.clear()
        return wf_ctl.state()

    router.post("/api/tools/workflows/delete", handle_wf_delete)

    def handle_wf_import(req: RequestContext) -> dict[str, Any]:
        ctype = (req.headers.get("Content-Type") or "").lower()
        wf: Workflow | None = None
        if "multipart/form-data" in ctype:
            for part in req.multipart_parts():
                if part.filename and part.data:
                    p = stage_upload_bytes(part.filename, part.data, batch_id="wf_import")
                    try:
                        wf = import_workflow(p)
                    except ValueError as exc:
                        raise ApiError(400, str(exc)) from exc
                    break
        else:
            body = req.json_body()
            if isinstance(body.get("data"), dict):
                d = body["data"]
                if "steps" not in d:
                    raise ApiError(400, "This file does not contain a workflow.")
                wf = Workflow.from_dict(d)
            elif body.get("content") is not None:
                try:
                    d = json.loads(str(body["content"]))
                except ValueError as exc:
                    raise ApiError(400, f"Not a workflow file: {exc}") from exc
                if not isinstance(d, dict) or "steps" not in d:
                    raise ApiError(400, "This file does not contain a workflow.")
                wf = Workflow.from_dict(d)
            elif body.get("path"):
                p = validate_safe_path(body["path"], must_be_file=True)
                try:
                    wf = import_workflow(p)
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
        if wf is None:
            raise ApiError(400, "Provide workflow 'path', 'content', 'data', or multipart upload.")
        wf.name = wf_ctl.store.unique_name(wf.name)
        with wf_ctl._lock:
            wf_ctl.wf = wf
            wf_ctl.saved_name = None
            wf_ctl.dirty = True
            wf_ctl.results.clear()
        return wf_ctl.state()

    router.post("/api/tools/workflows/import", handle_wf_import)

    def handle_wf_export(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        wf = Workflow.from_dict(body["workflow"]) if isinstance(body.get("workflow"), dict) else wf_ctl.wf
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path(f"{wf.name or 'workflow'}.json")
        dest.parent.mkdir(parents=True, exist_ok=True)
        export_workflow(wf, dest)
        return {
            "path": str(dest),
            "download_url": req.download_url(dest),
            "workflow": wf.to_dict(),
        }

    router.post("/api/tools/workflows/export", handle_wf_export)

    def handle_wf_validate(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if isinstance(body.get("workflow"), dict):
            wf = Workflow.from_dict(body["workflow"])
            if body.get("apply"):
                wf_ctl.apply_workflow_dict(body["workflow"])
        else:
            wf = wf_ctl.wf
        issues = check_workflow(wf)
        return {"valid": len(issues) == 0, "issues": {str(k): v for k, v in issues.items()}}

    router.post("/api/tools/workflows/validate", handle_wf_validate)

    def handle_wf_run(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        if isinstance(body.get("workflow"), dict):
            wf_ctl.apply_workflow_dict(body["workflow"])
        if isinstance(body.get("inputs"), list):
            wf_ctl.inputs = [str(p) for p in body["inputs"] if str(p).strip()]
        preview = bool(body.get("preview", False))
        try:
            return wf_ctl.execute(preview=preview)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    router.post("/api/tools/workflows/run", handle_wf_run)

    def handle_wf_open_results(_req: RequestContext) -> dict[str, Any]:
        r = wf_ctl.last_report
        target: str = ""
        if r and r.work_dir:
            target = r.work_dir
        elif r and r.made:
            target = str(Path(r.made[-1]).parent)
        if not target:
            raise ApiError(404, "No workflow results folder yet.")
        open_path(target)
        return {"path": target}

    router.post("/api/tools/workflows/open-results", handle_wf_open_results)

    # ------------------------------------------------------------------ 2. Autopilot routes
    router.get("/api/tools/autopilot/state", lambda _req: auto_ctl.state())

    def handle_auto_start_all(_req: RequestContext) -> dict[str, Any]:
        ctx.start_all_auto()
        return auto_ctl.state()

    def handle_auto_stop_all(_req: RequestContext) -> dict[str, Any]:
        ctx.stop_all_auto()
        return auto_ctl.state()

    router.post("/api/tools/autopilot/start-all", handle_auto_start_all)
    router.post("/api/tools/autopilot/stop-all", handle_auto_stop_all)

    def handle_auto_tool_toggle(req: RequestContext) -> dict[str, Any]:
        tid = req.params["id"]
        ctl = ctx.controllers.get(tid)
        if ctl is None or not hasattr(ctl, "can_automate") or not ctl.can_automate():
            raise ApiError(404, f"Automatable tool not found or not configured: {tid}")
        body = req.json_body()
        want = bool(body["enabled"]) if "enabled" in body else (not ctl.auto_running())
        if want:
            ctl.start_auto()
        else:
            ctl.stop_auto()
        return auto_ctl.state()

    router.post("/api/tools/autopilot/tool/{id}/toggle", handle_auto_tool_toggle)

    def handle_auto_trigger_save(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        tid = str(body.get("id") or "").strip()
        existing = auto_ctl.triggers.get(tid) if tid else None
        trig = Trigger.from_dict(existing.to_dict()) if existing else Trigger(name=f"Trigger {len(auto_ctl.triggers.items) + 1}")
        if "name" in body and body["name"] is not None:
            trig.name = str(body["name"]).strip() or trig.name
        if "folder" in body and body["folder"] is not None:
            trig.folder = str(body["folder"]).strip()
        if "workflow" in body and body["workflow"] is not None:
            trig.workflow = str(body["workflow"]).strip()
        if "extensions" in body and body["extensions"] is not None:
            trig.extensions = ", ".join(sorted(e.lstrip(".") for e in parse_extensions(str(body["extensions"]))))
        if "quiet_seconds" in body and body["quiet_seconds"] is not None:
            try:
                trig.quiet_seconds = max(0.0, float(str(body["quiet_seconds"]).replace(",", ".")))
            except ValueError:
                trig.quiet_seconds = 3.0
        if "recursive" in body:
            trig.recursive = bool(body["recursive"])
        if "process_existing" in body:
            trig.process_existing = bool(body["process_existing"])
        if "enabled" in body:
            trig.enabled = bool(body["enabled"])
        why = trig.problem()
        if why:
            raise ApiError(400, f"Cannot save trigger: {why}.")
        was_on = auto_ctl.runner.is_running(trig.id)
        auto_ctl.triggers.put(trig)
        if was_on:
            auto_ctl.runner.start(trig)
        return {"trigger": trig.to_dict(), "state": auto_ctl.state()}

    router.post("/api/tools/autopilot/trigger/save", handle_auto_trigger_save)

    def handle_auto_trigger_delete(req: RequestContext) -> dict[str, Any]:
        tid = req.params["id"]
        t = auto_ctl.triggers.get(tid)
        if t is None:
            raise ApiError(404, f"Trigger not found: {tid}")
        auto_ctl.runner.stop(t.id)
        auto_ctl.triggers.remove(t.id)
        return auto_ctl.state()

    router.delete("/api/tools/autopilot/trigger/{id}", handle_auto_trigger_delete)

    def handle_auto_trigger_toggle(req: RequestContext) -> dict[str, Any]:
        tid = req.params["id"]
        t = auto_ctl.triggers.get(tid)
        if t is None:
            raise ApiError(404, f"Trigger not found: {tid}")
        body = req.json_body()
        want = bool(body["enabled"]) if "enabled" in body else (not auto_ctl.runner.is_running(t.id))
        if want:
            ok = auto_ctl.runner.start(t)
            if not ok:
                raise ApiError(400, f"Could not start trigger '{t.name}': {t.problem() or 'check folder'}")
        else:
            auto_ctl.runner.stop(t.id)
        return auto_ctl.state()

    router.post("/api/tools/autopilot/trigger/{id}/toggle", handle_auto_trigger_toggle)

    def handle_auto_trigger_test(req: RequestContext) -> dict[str, Any]:
        tid = req.params["id"]
        t = auto_ctl.triggers.get(tid)
        if t is None:
            raise ApiError(404, f"Trigger not found: {tid}")
        exts, folder = parse_extensions(t.extensions), Path(t.folder)
        if not folder.is_dir():
            raise ApiError(404, f"Trigger folder not found: {t.folder}")
        files = sorted(
            p
            for p in folder.iterdir()
            if p.is_file() and not p.name.startswith((".", "~$")) and (not exts or p.suffix.lower() in exts)
        )[:5]
        if not files:
            raise ApiError(400, "No matching files in that folder to test with.")
        report = auto_ctl._submit(t, files, preview=True)
        if report is None:
            raise ApiError(404, f"Workflow '{t.workflow}' no longer exists.")
        return {"files_tested": [str(f) for f in files], "report": report, "state": auto_ctl.state()}

    router.post("/api/tools/autopilot/trigger/{id}/test", handle_auto_trigger_test)

    def handle_auto_trigger_resume_paused(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        target_id = str(body.get("id") or "").strip()
        paused = [t for t in auto_ctl.triggers.items if t.id in auto_ctl.runner.paused and (not target_id or t.id == target_id)]
        resumed = 0
        for t in paused:
            if auto_ctl.runner.start(t):
                resumed += 1
        return {"resumed": resumed, "state": auto_ctl.state()}

    router.post("/api/tools/autopilot/trigger/resume-paused", handle_auto_trigger_resume_paused)

    def handle_auto_trigger_handled(req: RequestContext) -> dict[str, Any]:
        tid = req.params["id"]
        t = auto_ctl.triggers.get(tid)
        if t is None:
            raise ApiError(404, f"Trigger not found: {tid}")
        names = auto_ctl.runner.handled_names(t.id)
        return {"id": t.id, "name": t.name, "count": len(names), "files": names}

    router.get("/api/tools/autopilot/trigger/{id}/handled", handle_auto_trigger_handled)

    # ------------------------------------------------------------------ 3. History & Undo routes
    def handle_hist_entries(req: RequestContext) -> dict[str, Any]:
        return hist_ctl.list_entries(req.q("tool", "all"), req.q("q", ""))

    router.get("/api/tools/history/entries", handle_hist_entries)

    def handle_hist_undo_selected(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        ids = set(map(str, body.get("ids") or []))
        if not ids:
            raise ApiError(400, "Provide 'ids' list.")
        entries = [e for e in ctx.journal.entries() if e.id in ids][::-1]
        done, failed = 0, []
        for e in entries:
            try:
                ctx.journal.undo(e)
                done += 1
            except OSError as exc:
                failed.append(f"{e.dest}: {exc}")
        ctx.log(f"Undid {done} operation(s)", "ok" if done else "warn", tool=hist_ctl.id)
        return {"undone": done, "failed": failed, **hist_ctl.list_entries()}

    router.post("/api/tools/history/undo-selected", handle_hist_undo_selected)

    def handle_hist_undo_last(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        flt = str(body.get("tool") or "all")
        tool = None if flt == "all" else flt
        e = ctx.journal.last_undoable(tool)
        if e is None:
            raise ApiError(404, "Nothing to undo.")
        try:
            msg = ctx.journal.undo(e)
        except OSError as exc:
            raise ApiError(400, str(exc)) from exc
        ctx.log(msg, "ok", tool=hist_ctl.id)
        return {"message": msg, "undone": 1, **hist_ctl.list_entries(flt)}

    router.post("/api/tools/history/undo-last", handle_hist_undo_last)

    def handle_hist_undo_batch(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        flt = str(body.get("tool") or "all")
        tool = None if flt == "all" else flt
        batch = str(body.get("batch") or "").strip() or ctx.journal.last_batch(tool)
        if not batch:
            e = ctx.journal.last_undoable(tool)
            if e is None:
                raise ApiError(404, "Nothing to undo.")
            msg = ctx.journal.undo(e)
            return {"undone": 1, "problems": [], "message": msg, **hist_ctl.list_entries(flt)}
        done, problems = ctx.journal.undo_batch(batch, tool)
        ctx.log(f"Undid {done} operation(s) of the last run", "ok" if done else "warn", tool=hist_ctl.id)
        return {"undone": done, "problems": problems, **hist_ctl.list_entries(flt)}

    router.post("/api/tools/history/undo-batch", handle_hist_undo_batch)

    def handle_hist_export(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        data = hist_ctl.list_entries(str(body.get("tool") or "all"), str(body.get("q") or ""))
        dest_raw = str(body.get("dest_path") or body.get("path") or "").strip()
        dest = validate_safe_path(dest_raw) if dest_raw else ctx.staged_export_path("history.csv")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "tool", "action", "from", "to", "state"])
            for row in data["entries"]:
                vals = [
                    row["time_display"],
                    row["tool"],
                    row["action"],
                    row["src"],
                    row["dest"],
                    "undone" if row["undone"] else "",
                ]
                w.writerow([formula_safe(str(v)) for v in vals])
        return {"path": str(dest), "download_url": req.download_url(dest), "count": len(data["entries"])}

    router.post("/api/tools/history/export", handle_hist_export)

    def handle_hist_reveal(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        eid = str(body.get("id") or "").strip()
        entry = next((e for e in ctx.journal.entries() if e.id == eid), None)
        if entry is None:
            raise ApiError(404, f"Journal entry not found: {eid}")
        target = Path(entry.dest or entry.src)
        if target.exists():
            reveal(target)
        elif target.parent.is_dir():
            open_path(target.parent)
        return {"path": str(target)}

    router.post("/api/tools/history/reveal", handle_hist_reveal)
