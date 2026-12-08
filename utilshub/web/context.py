"""Tk-free web application context, event bus, bridge, job retention, and tool metadata."""
from __future__ import annotations

import hashlib
import importlib
import io
import itertools
import logging
import logging.handlers
import queue
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from .. import APP_NAME, __version__
from ..core import autocomplete as autocomplete_core
from ..core import toolorder
from ..core.fileops import Journal
from ..core.jobs import Job, JobRunner
from ..core.render import FileRenderer
from ..core.schema import Opt, Page
from ..core.settings import Settings, data_dir
from ..core.system import open_path
from ..core.textutil import sanitize_filename
from ..options import all_shared_opts, shared_pages

log = logging.getLogger(__name__)

TOOL_MODULES = [
    "home",
    "visa_tracker",
    "cv_sorter",
    "docpacker",
    "candidate_lookup",
    "file_picker",
    "cleanup",
    "pdf_desk",
    "extract",
    "match",
    "automation",
]

STATE_OPTS = [
    Opt("window.geometry", "", "Window geometry", "str"),
    Opt("window.last_tool", "home", "Last tool", "str"),
    Opt("window.tool_order", [], "Tool order (ids; set it on the Home & tools page)", "list"),
]

RECENT_JOBS_MAX = 100


def discover_tool_classes() -> list[type]:
    """Import tool modules and collect top-level Tool subclasses sorted by order (no Tk root created)."""
    from ..tools.base import Tool

    out: list[type] = []
    pkg = __package__.rsplit(".", 1)[0]
    for name in TOOL_MODULES:
        try:
            mod = importlib.import_module(f"{pkg}.tools.{name}")
        except ModuleNotFoundError as exc:
            if exc.name and exc.name.endswith(f"tools.{name}"):
                continue
            log.exception("Tool %s failed to import", name)
            continue
        except Exception:
            log.exception("Tool %s failed to import", name)
            continue
        for obj in vars(mod).values():
            if isinstance(obj, type) and issubclass(obj, Tool) and obj is not Tool and obj.__module__ == mod.__name__:
                out.append(obj)
    return sorted(out, key=lambda c: c.order)


@dataclass
class ToolMeta:
    """Declarative Tk-free descriptor for a top-level tool, hub, or hub member."""

    id: str
    title: str
    icon: str
    description: str
    order: int
    cls: type
    stats_when_closed: bool = False
    input_path_key: str = ""
    output_path_key: str = ""
    settings_group: str = "Documents & files"
    is_hub: bool = False
    host_id: str = ""
    tab_label: str = ""
    members: list["ToolMeta"] = field(default_factory=list)


def _build_tool_meta(cls: type) -> ToolMeta:
    members: list[ToolMeta] = []
    is_hub = bool(getattr(cls, "MEMBERS", None)) and callable(getattr(cls, "member_classes", None))
    if is_hub:
        for mcls, label in cls.member_classes():
            members.append(
                ToolMeta(
                    id=mcls.id,
                    title=mcls.title,
                    icon=mcls.icon,
                    description=mcls.description,
                    order=mcls.order,
                    cls=mcls,
                    stats_when_closed=bool(getattr(mcls, "stats_when_closed", False)),
                    input_path_key=getattr(mcls, "input_path_key", "") or "",
                    output_path_key=getattr(mcls, "output_path_key", "") or "",
                    settings_group=getattr(mcls, "settings_group", "Documents & files"),
                    is_hub=False,
                    host_id=cls.id,
                    tab_label=label,
                )
            )
    return ToolMeta(
        id=cls.id,
        title=cls.title,
        icon=cls.icon,
        description=cls.description,
        order=cls.order,
        cls=cls,
        stats_when_closed=bool(getattr(cls, "stats_when_closed", False)),
        input_path_key=getattr(cls, "input_path_key", "") or "",
        output_path_key=getattr(cls, "output_path_key", "") or "",
        settings_group=getattr(cls, "settings_group", "Documents & files"),
        is_hub=is_hub,
        members=members,
    )


class EventBus:
    """Thread-safe SSE pub/sub bus with bounded per-client queues and shutdown sentinels."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: set[queue.Queue] = set()
        self._closed = False

    def subscribe(self, maxsize: int = 256) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
            else:
                self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    def publish(self, event_type: str, data: Any) -> None:
        item = (event_type, data)
        with self._lock:
            if self._closed:
                return
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(item)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(item)
                except queue.Full:
                    pass

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            subs = list(self._subs)
        for q in subs:
            while True:
                try:
                    q.put_nowait(None)
                    break
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break


class _WebRoot:
    """Headless `.after(ms, fn)` shim backed by daemon `threading.Timer`s cancelled on shutdown."""

    def __init__(self, bridge: "WebUiBridge") -> None:
        self._bridge = bridge
        self._lock = threading.Lock()
        self._timers: dict[int, threading.Timer] = {}
        self._seq = itertools.count(1)
        self._closed = False

    def after(self, ms: int, fn: Callable, *args) -> int:
        delay = max(0.0, float(ms) / 1000.0)
        tid = next(self._seq)
        with self._lock:
            if self._closed:
                return tid

            def fire() -> None:
                with self._lock:
                    self._timers.pop(tid, None)
                    closed = self._closed
                if not closed:
                    self._bridge.call(fn, *args)

            timer = threading.Timer(delay, fire)
            timer.daemon = True
            self._timers[tid] = timer
            timer.start()
            return tid

    def after_idle(self, fn: Callable, *args) -> int:
        return self.after(0, fn, *args)

    def after_cancel(self, tid: int | None) -> None:
        if tid is None:
            return
        with self._lock:
            timer = self._timers.pop(tid, None)
        if timer is not None:
            timer.cancel()

    def bell(self) -> None:
        pass

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            timers = list(self._timers.values())
            self._timers.clear()
        for t in timers:
            t.cancel()


class WebUiBridge:
    """Tk-free drop-in replacement for `core.jobs.UiBridge`."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.root = _WebRoot(self)
        self._closed = False
        self._worker = threading.Thread(target=self._run, name="web-bridge", daemon=True)
        self._worker.start()

    def call(self, fn: Callable, *args, **kwargs) -> None:
        if self._closed:
            return
        self.q.put((fn, args, kwargs))

    def _run(self) -> None:
        while True:
            item = self.q.get()
            if item is None:
                break
            fn, args, kwargs = item
            try:
                fn(*args, **kwargs)
            except Exception:
                log.exception("WebUiBridge callback failed")

    def shutdown(self) -> None:
        self._closed = True
        self.root.shutdown()
        self.q.put(None)
        if self._worker.is_alive() and threading.current_thread() is not self._worker:
            self._worker.join(timeout=1.0)


def serialize_job(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "title": job.title,
        "tool": job.tool,
        "status": job.status,
        "done": job.done,
        "total": job.total,
        "fraction": job.fraction,
        "message": job.message,
        "error": job.error,
    }


class WebAppContext:
    """Headless web backend application state shared by all REST/SSE handlers."""

    def __init__(self, settings_path: Path | None = None) -> None:
        self.events = EventBus()
        self.tool_classes = discover_tool_classes()
        self.tool_metas: dict[str, ToolMeta] = {}
        for cls in self.tool_classes:
            try:
                self.tool_metas[cls.id] = _build_tool_meta(cls)
            except Exception:
                log.exception("Could not inspect tool metadata for %s", cls.id)

        self.aliases: dict[str, str] = {
            m.id: meta.id
            for meta in self.tool_metas.values()
            for m in meta.members
        }

        self.settings = Settings(settings_path)
        self.settings.register(all_shared_opts())
        self.settings.register(STATE_OPTS)
        for cls in self.tool_classes:
            try:
                self.settings.register(cls.options())
            except Exception:
                log.exception("Could not register options for %s", cls.id)

        self._migrate_tool_ids()
        self.autocomplete = autocomplete_core.create(self.settings, data_dir() / "autocomplete_learned.json")
        self._setup_logging()

        self.logs: deque = deque(maxlen=500)
        self.last_text: str = ""
        self.bridge = WebUiBridge()
        self.jobs = JobRunner(
            self.bridge,
            max_workers=max(2, self.settings.get_int("auto.max_parallel", 2) + 1),
        )
        self._jobs_lock = threading.Lock()
        self.recent_jobs: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self.jobs.on_change(self._job_changed)

        self.renderer = FileRenderer(
            self.settings.get("ocr.libreoffice_cmd"),
            self.settings.get_int("preview.cache_items", 120),
        )
        self.journal = Journal(data_dir() / "journal.jsonl")

        self.controllers: dict[str, Any] = {}
        self.hub_shared: dict[str, list[str]] = {
            tid: [] for tid, meta in self.tool_metas.items() if meta.is_hub
        }
        self.pending_files: dict[str, list[str]] = {}
        self.extra_commands: list[dict[str, Any]] = []
        self._command_handlers: dict[str, Callable[[dict[str, Any] | None], Any]] = {}
        self._close_hooks: list[Callable[[], None]] = []
        self._log_listeners: list[Callable[[str, str, str, str], None]] = []
        self._last_badges: dict[str, str] = {}

        self._stop_event = threading.Event()
        self._shutdown_done = False
        self._shutdown_lock = threading.Lock()
        self._bg_started = False
        self._visa_timer_thread: threading.Thread | None = None
        self._clip_thread: threading.Thread | None = None
        self._last_clip_hash = ""
        self._shutdown_callback: Callable[[str | None], None] | None = None

        self.settings.subscribe("ocr.libreoffice_cmd", lambda _k, v: setattr(self.renderer, "cmd", v))
        self.settings.subscribe("auto.max_parallel", lambda _k, v: self.jobs.resize(max(2, int(v or 1) + 1)))
        self.settings.subscribe("", self._on_setting_changed)

    # ------------------------------------------------------------------ setup & migration
    def _setup_logging(self) -> None:
        root = logging.getLogger()
        if any(getattr(h, "_utilshub", False) for h in root.handlers):
            return
        try:
            h = logging.handlers.RotatingFileHandler(
                data_dir() / "utilshub.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
            h._utilshub = True  # type: ignore[attr-defined]
            root.addHandler(h)
            root.setLevel(logging.INFO)
        except OSError:
            pass

    def _migrate_tool_ids(self) -> None:
        def mapped(ids):
            out: list[str] = []
            for i in ids or []:
                i = self.aliases.get(i, i)
                if i not in out:
                    out.append(i)
            return out

        s = self.settings
        old = s.get("window.tool_order") or []
        new = mapped(old)
        if new != list(old):
            s.set("window.tool_order", new)
        old_hidden = list(s.get("window.hidden_tools") or [])
        if any(i in self.aliases for i in old_hidden):
            hidden = [i for i in old_hidden if i not in self.aliases]
            for hub in self.tool_metas.values():
                if not hub.is_hub:
                    continue
                subs = [m.id for m in hub.members]
                if subs and all(i in old_hidden for i in subs) and hub.id not in hidden:
                    hidden.append(hub.id)
            s.set("window.hidden_tools", hidden)
        last = s.get("window.last_tool")
        if last in self.aliases:
            s.set("window.last_tool", self.aliases[last])

    def _on_setting_changed(self, key: str, value: Any) -> None:
        opt = self.settings.opt(key)
        if opt and opt.kind == "secret":
            payload_val: Any = {"__masked__": True, "has_value": bool(str(value or "").strip())}
        else:
            payload_val = value
        self.events.publish("settings_changed", {"key": key, "value": payload_val})
        if key in ("visa.badge", "visa.data_folder", "visa.remind_days", "visa.critical_days"):
            self.refresh_badges()

    # ------------------------------------------------------------------ logging & notifications
    def log(self, message: str, level: str = "info", tool: str = "") -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.logs.append((stamp, level, tool, message))
        logging.getLogger(f"tool.{tool}" if tool else "app").log(
            {"error": logging.ERROR, "warn": logging.WARNING}.get(level, logging.INFO),
            message,
        )
        self.events.publish("log", {"stamp": stamp, "level": level, "tool": tool, "message": message})
        for cb in list(self._log_listeners):
            try:
                cb(stamp, level, tool, message)
            except Exception:
                log.debug("ignored error", exc_info=True)

    def on_log(self, cb: Callable[[str, str, str, str], None]) -> None:
        self._log_listeners.append(cb)

    def notify(self, message: str, level: str = "info") -> None:
        if self.settings.get_bool("app.toasts", True):
            self.events.publish("toast", {"message": message, "level": level})

    def fuzzy_threshold(self) -> float:
        return self.settings.get_int("match.fuzzy_threshold", 80) / 100.0

    # ------------------------------------------------------------------ jobs
    def _job_changed(self, job: Job) -> None:
        snap = serialize_job(job)
        with self._jobs_lock:
            self.recent_jobs[job.id] = snap
            self.recent_jobs.move_to_end(job.id)
            while len(self.recent_jobs) > RECENT_JOBS_MAX:
                self.recent_jobs.popitem(last=False)
        self.events.publish("job", snap)

    def get_jobs(self) -> list[dict[str, Any]]:
        with self._jobs_lock:
            merged: dict[int, dict[str, Any]] = dict(self.recent_jobs)
        for jid, job in list(self.jobs.jobs.items()):
            merged[jid] = serialize_job(job)
        return [merged[k] for k in sorted(merged, reverse=True)]

    # ------------------------------------------------------------------ tools, hubs & pages
    def settings_pages(self) -> list[Page]:
        pages = list(shared_pages())
        for cls in self.tool_classes:
            pages.extend(cls.pages())
        return sorted(pages, key=lambda p: p.order)

    def sorted_tools(self) -> list[ToolMeta]:
        default = [c.id for c in self.tool_classes if c.id in self.tool_metas]
        ids = toolorder.ordered_ids(default, self.settings.get("window.tool_order"))
        return [self.tool_metas[i] for i in ids]

    def visible_tools(self) -> list[ToolMeta]:
        hidden = set(self.settings.get("window.hidden_tools") or [])
        return [t for t in self.sorted_tools() if t.id not in hidden or t.id == toolorder.PINNED]

    def hidden_tools(self) -> list[ToolMeta]:
        shown = {t.id for t in self.visible_tools()}
        return [t for t in self.sorted_tools() if t.id not in shown]

    def tool_order(self) -> list[str]:
        return [t.id for t in self.sorted_tools()]

    def set_tool_order(self, ids: list[str]) -> None:
        self.settings.set("window.tool_order", list(ids))

    def set_tool_hidden(self, tool_id: str, hidden: bool = True) -> None:
        current = self.settings.get("window.hidden_tools") or []
        self.settings.set("window.hidden_tools", toolorder.set_hidden(current, tool_id, hidden))

    def move_tool(self, tool_id: str, delta: int) -> None:
        self.set_tool_order(toolorder.move(self.tool_order(), tool_id, delta))

    def show_all_tools(self) -> None:
        self.settings.set("window.hidden_tools", [])

    def iter_tool_metas(self) -> list[ToolMeta]:
        out: list[ToolMeta] = []
        for t in self.sorted_tools():
            if t.is_hub:
                out.extend(t.members)
            else:
                out.append(t)
        return out

    def tool_meta(self, tool_id: str) -> ToolMeta | None:
        if tool_id in self.tool_metas:
            return self.tool_metas[tool_id]
        for meta in self.tool_metas.values():
            for m in meta.members:
                if m.id == tool_id:
                    return m
        return None

    def resolve_tool(self, tool_id: str) -> tuple[str, str | None]:
        if tool_id in self.aliases:
            return self.aliases[tool_id], tool_id
        return tool_id, None

    def register_controller(self, tool_id: str, controller: Any) -> None:
        self.controllers[tool_id] = controller

    def get_controller(self, tool_id: str) -> Any:
        return self.controllers.get(tool_id)

    def register_close_hook(self, fn: Callable[[], None]) -> None:
        self._close_hooks.append(fn)

    def _controller_stats(self, meta: ToolMeta) -> dict[str, Any]:
        if meta.is_hub:
            out: dict[str, Any] = {}
            for m in meta.members:
                ctl = self.controllers.get(m.id)
                if ctl is not None and hasattr(ctl, "stats"):
                    try:
                        st = ctl.stats() or {}
                    except Exception:
                        st = {}
                    for k, v in st.items():
                        out[f"{m.tab_label}: {k}" if len(meta.members) > 1 else k] = v
            return out
        ctl = self.controllers.get(meta.id)
        if ctl is not None and hasattr(ctl, "stats"):
            try:
                return dict(ctl.stats() or {})
            except Exception:
                return {}
        return {}

    def _controller_badge(self, meta: ToolMeta) -> str:
        if meta.is_hub:
            parts = [b for b in (self._controller_badge(m) for m in meta.members) if b]
            return ", ".join(parts)
        ctl = self.controllers.get(meta.id)
        if ctl is not None and hasattr(ctl, "badge"):
            try:
                return str(ctl.badge() or "")
            except Exception:
                return ""
        if meta.id == "visa":
            return self._fallback_visa_badge()
        return ""

    def _fallback_visa_badge(self) -> str:
        if not self.settings.get_bool("visa.badge", True):
            return ""
        try:
            from ..core import visa as V

            folder = Path(self.settings.get("visa.data_folder", "") or (data_dir() / "visa_tracker"))
            db = folder / "people.json"
            if not db.is_file():
                return ""
            st = V.VisaStore(folder)
            pol = V.Policy(
                warn=self.settings.get_int("visa.remind_days", 30),
                critical=self.settings.get_int("visa.critical_days", 7),
                followup_days=self.settings.get_int("visa.followup_days", 5),
                no_ticket_days=self.settings.get_int("visa.no_ticket_days", 14),
            )
            c = V.counts(st.all(), date.today(), pol)
            n = c.get("todo", 0)
            return str(n) if n else ""
        except Exception:
            return ""

    def compute_badges(self) -> dict[str, str]:
        badges: dict[str, str] = {}
        for meta in self.tool_metas.values():
            b = self._controller_badge(meta)
            if b:
                badges[meta.id] = b
            for m in meta.members:
                mb = self._controller_badge(m)
                if mb:
                    badges[m.id] = mb
        return badges

    def refresh_badges(self) -> dict[str, str]:
        badges = self.compute_badges()
        if badges != self._last_badges:
            self._last_badges = dict(badges)
        self.events.publish("badges", badges)
        return badges

    def serialize_tool(self, meta: ToolMeta, hidden_set: set[str] | None = None) -> dict[str, Any]:
        hidden_set = hidden_set if hidden_set is not None else set(self.settings.get("window.hidden_tools") or [])
        badge = self._controller_badge(meta)
        ctl = self.controllers.get(meta.id)
        item: dict[str, Any] = {
            "id": meta.id,
            "title": meta.title,
            "icon": meta.icon,
            "description": meta.description,
            "order": meta.order,
            "is_hub": meta.is_hub,
            "hidden": meta.id in hidden_set and meta.id != toolorder.PINNED,
            "badge": badge,
            "stats": self._controller_stats(meta),
            "input_path_key": meta.input_path_key,
            "output_path_key": meta.output_path_key,
            "can_automate": bool(ctl and getattr(ctl, "can_automate", lambda: False)()),
            "auto_running": bool(ctl and getattr(ctl, "auto_running", lambda: False)()),
            "auto_summary": str(ctl.auto_summary()) if (ctl and hasattr(ctl, "auto_summary")) else "",
        }
        if meta.is_hub:
            item["last_tab"] = self.settings.get(f"{meta.id}.last_tab", "") or (
                meta.members[0].id if meta.members else ""
            )
            item["show_filebar"] = self.settings.get_bool(f"{meta.id}.show_filebar", True)
            item["shared_files"] = list(self.hub_shared.get(meta.id, []))
            item["members"] = [
                {
                    "id": m.id,
                    "title": m.title,
                    "tab_label": m.tab_label or m.title,
                    "icon": m.icon,
                    "description": m.description,
                    "badge": self._controller_badge(m),
                    "stats": self._controller_stats(m),
                    "input_path_key": m.input_path_key,
                    "output_path_key": m.output_path_key,
                    "can_automate": bool(
                        (mc := self.controllers.get(m.id)) and getattr(mc, "can_automate", lambda: False)()
                    ),
                    "auto_running": bool(
                        (mc := self.controllers.get(m.id)) and getattr(mc, "auto_running", lambda: False)()
                    ),
                    "auto_summary": str(mc.auto_summary())
                    if ((mc := self.controllers.get(m.id)) and hasattr(mc, "auto_summary"))
                    else "",
                }
                for m in meta.members
            ]
        return item

    def tools_snapshot(self) -> dict[str, Any]:
        hidden_set = set(self.settings.get("window.hidden_tools") or [])
        ordered = self.sorted_tools()
        tools = [self.serialize_tool(t, hidden_set) for t in ordered]
        return {
            "tools": tools,
            "visible_ids": [t["id"] for t in tools if not t["hidden"]],
            "hidden_ids": [t["id"] for t in tools if t["hidden"]],
            "order": [t["id"] for t in tools],
        }

    def send_to(self, tool_id: str, paths: list[str], select_id: str = "") -> dict[str, Any]:
        top_id, tab_id = self.resolve_tool(tool_id)
        if top_id not in self.tool_metas:
            raise KeyError(f"Unknown tool: {tool_id}")
        clean_paths = [str(p) for p in paths if str(p).strip()]
        if tab_id:
            if clean_paths:
                self.hub_shared[top_id] = list(clean_paths)
            self.settings.set(f"{top_id}.last_tab", tab_id)
            self.settings.set("window.last_tool", top_id)
            ctl = self.controllers.get(tab_id)
            if ctl is not None and hasattr(ctl, "accept_files") and clean_paths:
                ctl.accept_files(list(clean_paths))
            elif clean_paths:
                self.pending_files[tab_id] = list(clean_paths)
        else:
            self.settings.set("window.last_tool", top_id)
            ctl = self.controllers.get(top_id)
            if ctl is not None and hasattr(ctl, "accept_files") and clean_paths:
                ctl.accept_files(list(clean_paths))
            elif clean_paths:
                self.pending_files[top_id] = list(clean_paths)
        nav = {"tool": top_id, "tab": tab_id or "", "select_id": select_id, "paths": clean_paths}
        self.events.publish("navigate", nav)
        return nav

    # ------------------------------------------------------------------ commands
    def register_command(
        self,
        cmd_id: str,
        title: str,
        callback: Callable[[dict[str, Any] | None], Any],
        group: str = "",
        keywords: str = "",
        shortcut: str = "",
    ) -> None:
        self._command_handlers[cmd_id] = callback
        self.extra_commands = [c for c in self.extra_commands if c["id"] != cmd_id]
        self.extra_commands.append(
            {
                "id": cmd_id,
                "title": title,
                "group": group,
                "keywords": keywords,
                "shortcut": shortcut,
            }
        )

    def all_commands(self) -> list[dict[str, Any]]:
        cmds: list[dict[str, Any]] = [
            {"id": "settings", "title": "Open settings", "group": "App", "keywords": "preferences options", "shortcut": "Ctrl+,"},
            {"id": "theme.dark", "title": "Dark theme", "group": "App", "keywords": "appearance", "shortcut": ""},
            {"id": "theme.light", "title": "Light theme", "group": "App", "keywords": "appearance", "shortcut": ""},
            {"id": "theme.system", "title": "System theme", "group": "App", "keywords": "appearance", "shortcut": ""},
            {"id": "ui.classic", "title": "Switch to Classic UI (Tkinter)", "group": "App", "keywords": "tkinter desktop toggle", "shortcut": ""},
            {"id": "auto.start", "title": "Start all watchers", "group": "Autopilot", "keywords": "watch automation", "shortcut": ""},
            {"id": "auto.stop", "title": "Stop all watchers", "group": "Autopilot", "keywords": "watch automation", "shortcut": ""},
            {"id": "data", "title": "Open data folder", "group": "App", "keywords": "logs files", "shortcut": ""},
            {"id": "autocomplete.toggle", "title": "Turn autocomplete on / off", "group": "App", "keywords": "suggestions shortcuts typing keywords", "shortcut": ""},
            {"id": "tools.customize", "title": "Customize tools: order, hide, show", "group": "App", "keywords": "rearrange sidebar home", "shortcut": ""},
        ]
        for t in self.sorted_tools():
            cmds.append({
                "id": f"go.{t.id}",
                "title": f"Go to {t.title}",
                "group": "Navigate",
                "keywords": t.description,
                "shortcut": "",
            })
            if t.is_hub:
                for m in t.members:
                    cmds.append({
                        "id": f"{t.id}.tab.{m.id}",
                        "title": f"{t.title}: open {m.tab_label or m.title}",
                        "group": t.title,
                        "keywords": f"{m.title} {m.description}",
                        "shortcut": "",
                    })
        for t in self.hidden_tools():
            cmds.append({
                "id": f"unhide.{t.id}",
                "title": f"Show {t.title} in the sidebar",
                "group": "App",
                "keywords": "unhide",
                "shortcut": "",
            })
        for meta in self.iter_tool_metas():
            ctl = self.controllers.get(meta.id)
            if ctl is not None and hasattr(ctl, "commands"):
                try:
                    for c in ctl.commands() or []:
                        if isinstance(c, dict):
                            cmds.append(dict(c))
                        else:
                            cmds.append({
                                "id": c.id,
                                "title": c.title,
                                "group": c.group or meta.title,
                                "keywords": getattr(c, "keywords", ""),
                                "shortcut": getattr(c, "shortcut", ""),
                            })
                except Exception:
                    log.exception("commands() failed for %s", meta.id)
        for p in self.settings_pages():
            cmds.append({
                "id": f"set.{p.id}",
                "title": f"Settings: {p.title}",
                "group": "Settings",
                "keywords": p.description,
                "shortcut": "",
            })
        cmds.extend(self.extra_commands)
        return cmds

    def run_command(self, cmd_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if cmd_id == "settings":
            return {"action": "open_settings", "page": (params or {}).get("page", "")}
        if cmd_id == "tools.customize":
            return {"action": "open_settings", "page": "home"}
        if cmd_id.startswith("set."):
            return {"action": "open_settings", "page": cmd_id[4:]}
        if cmd_id == "theme.dark":
            self.settings.set("ui.theme", "dark")
            return {"action": "theme", "theme": "dark"}
        if cmd_id == "theme.light":
            self.settings.set("ui.theme", "light")
            return {"action": "theme", "theme": "light"}
        if cmd_id == "theme.system":
            self.settings.set("ui.theme", "system")
            return {"action": "theme", "theme": "system"}
        if cmd_id == "ui.classic":
            if self._shutdown_callback:
                self.events.publish("ui_mode", {"mode": "classic"})
                self._shutdown_callback("classic")
            return {"action": "switch_ui", "mode": "classic"}
        if cmd_id == "auto.start":
            self.start_all_auto()
            return {"action": "auto_start"}
        if cmd_id == "auto.stop":
            self.stop_all_auto()
            return {"action": "auto_stop"}
        if cmd_id == "data":
            open_path(data_dir())
            return {"action": "open_data_dir", "path": str(data_dir())}
        if cmd_id == "autocomplete.toggle":
            new_val = not self.autocomplete.master()
            self.autocomplete.set_master(new_val)
            return {"action": "autocomplete_toggle", "enabled": new_val}
        if cmd_id.startswith("go."):
            tid = cmd_id[3:]
            nav = self.send_to(tid, [])
            return {"action": "navigate", "navigate": nav}
        if ".tab." in cmd_id:
            _hub, tab_id = cmd_id.split(".tab.", 1)
            nav = self.send_to(tab_id, [])
            return {"action": "navigate", "navigate": nav}
        if cmd_id.startswith("unhide."):
            tid = cmd_id[7:]
            self.set_tool_hidden(tid, False)
            return {"action": "unhide", "id": tid}
        if cmd_id in self._command_handlers:
            res = self._command_handlers[cmd_id](params)
            return {"action": "custom", "result": res}
        for meta in self.iter_tool_metas():
            ctl = self.controllers.get(meta.id)
            if ctl is not None and hasattr(ctl, "run_command"):
                res = ctl.run_command(cmd_id, params)
                if res is not None:
                    return {"action": "tool_command", "tool": meta.id, "result": res}
            if ctl is not None and hasattr(ctl, "commands"):
                for c in ctl.commands() or []:
                    cid = c["id"] if isinstance(c, dict) else getattr(c, "id", "")
                    if cid == cmd_id:
                        cb = c.get("callback") if isinstance(c, dict) else getattr(c, "callback", None)
                        if callable(cb):
                            res = cb()
                            return {"action": "tool_command", "tool": meta.id, "result": res}
        raise KeyError(f"Unknown command: {cmd_id}")

    # ------------------------------------------------------------------ automation
    def start_all_auto(self) -> None:
        for meta in self.iter_tool_metas():
            ctl = self.controllers.get(meta.id)
            if ctl is None or not hasattr(ctl, "can_automate") or not ctl.can_automate():
                continue
            if not ctl.auto_running() or (hasattr(ctl, "auto_incomplete") and ctl.auto_incomplete()):
                try:
                    ctl.start_auto()
                except Exception as exc:
                    self.log(f"{meta.title}: could not start - {exc}", "error")

    def stop_all_auto(self) -> None:
        for meta in self.iter_tool_metas():
            ctl = self.controllers.get(meta.id)
            if ctl is None or not hasattr(ctl, "can_automate") or not ctl.can_automate():
                continue
            if ctl.auto_running():
                try:
                    ctl.stop_auto()
                except Exception as exc:
                    self.log(f"{meta.title}: could not stop - {exc}", "error")

    # ------------------------------------------------------------------ background services (Tk-free)
    def start_background_services(self) -> None:
        if self._bg_started or self._stop_event.is_set():
            return
        self._bg_started = True
        if self.settings.get_bool("auto.start_watchers", True):
            self.start_all_auto()
        self._visa_timer_thread = threading.Thread(
            target=self._visa_reminder_loop, name="web-visa-reminders", daemon=True
        )
        self._visa_timer_thread.start()
        self._clip_thread = threading.Thread(
            target=self._clipboard_watch_loop, name="web-clipboard-watch", daemon=True
        )
        self._clip_thread.start()

    def _visa_reminder_loop(self) -> None:
        # Brief initial delay so client SSE has a chance to connect
        if self._stop_event.wait(1.0):
            return
        if self.settings.get_bool("visa.remind_on_start", True):
            self._emit_visa_reminder()
        self.refresh_badges()
        while not self._stop_event.is_set():
            mins = max(1, self.settings.get_int("visa.remind_every_min", 120))
            if self._stop_event.wait(mins * 60):
                break
            self._emit_visa_reminder()
            self.refresh_badges()

    def _emit_visa_reminder(self) -> None:
        try:
            from ..core import visa as V

            folder = Path(self.settings.get("visa.data_folder", "") or (data_dir() / "visa_tracker"))
            if not (folder / "people.json").is_file():
                return
            st = V.VisaStore(folder)
            pol = V.Policy(
                warn=self.settings.get_int("visa.remind_days", 30),
                critical=self.settings.get_int("visa.critical_days", 7),
                followup_days=self.settings.get_int("visa.followup_days", 5),
                no_ticket_days=self.settings.get_int("visa.no_ticket_days", 14),
            )
            c = V.counts(st.all(), date.today(), pol)
            bits = []
            if c.get("overdue"):
                bits.append(f"{c['overdue']} past the deadline")
            if c.get("d7"):
                bits.append(f"{c['d7']} critical (≤ {pol.critical} days)")
            if c.get("todo"):
                bits.append(f"{c['todo']} to contact today")
            if bits:
                text = "Visa Tracker: " + ", ".join(bits)
                self.log(text, "warn", tool="visa")
                self.notify(text, "warn")
        except Exception:
            log.debug("Visa reminder check skipped", exc_info=True)

    def _clipboard_watch_loop(self) -> None:
        while not self._stop_event.is_set():
            poll_s = max(0.2, min(5.0, self.settings.get_int("screenshot.poll_ms", 700) / 1000.0))
            if self.settings.get_bool("screenshot.watch_clipboard", False):
                self._poll_clipboard_once()
            if self._stop_event.wait(poll_s):
                break

    def _poll_clipboard_once(self) -> None:
        try:
            from PIL import Image, ImageGrab

            grabbed = ImageGrab.grabclipboard()
        except Exception:
            return
        if grabbed is None or isinstance(grabbed, list):
            return
        if not hasattr(grabbed, "save"):
            return
        try:
            buf = io.BytesIO()
            grabbed.convert("RGB").save(buf, "PNG")
            raw = buf.getvalue()
            h = hashlib.sha1(raw).hexdigest()
            if h == self._last_clip_hash:
                return
            self._last_clip_hash = h
            ctl = self.controllers.get("screenshot")
            if ctl is not None and hasattr(ctl, "ingest_image"):
                ctl.ingest_image(Image.open(io.BytesIO(raw)), source="clipboard")
            else:
                self.events.publish(
                    "tool_update",
                    {"tool": "screenshot", "event": "clipboard_image", "payload": {"hash": h}},
                )
        except Exception:
            log.debug("Clipboard poll failed", exc_info=True)

    # ------------------------------------------------------------------ staging helpers
    def staged_export_path(self, filename: str, subdir: str = "exports") -> Path:
        safe = sanitize_filename(Path(filename).name) or f"export_{uuid.uuid4().hex[:8]}"
        root = (data_dir() / "tmp" / subdir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        dest = (root / safe).resolve()
        if not dest.is_relative_to(root):
            dest = root / f"export_{uuid.uuid4().hex[:8]}"
        return dest

    # ------------------------------------------------------------------ shutdown
    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self._stop_event.set()
        try:
            self.stop_all_auto()
        except Exception:
            log.debug("stop_all_auto failed during shutdown", exc_info=True)
        for ctl in list(self.controllers.values()):
            if hasattr(ctl, "on_close"):
                try:
                    ctl.on_close()
                except Exception:
                    log.exception("Controller on_close failed")
        for fn in list(self._close_hooks):
            try:
                fn()
            except Exception:
                log.exception("Close hook failed")
        try:
            self.jobs.shutdown()
        except Exception:
            log.debug("jobs.shutdown failed", exc_info=True)
        try:
            self.autocomplete.flush()
        except Exception:
            log.debug("autocomplete.flush failed", exc_info=True)
        try:
            self.settings.flush()
        except Exception:
            log.debug("settings.flush failed", exc_info=True)
        self.events.close_all()
        self.bridge.shutdown()
