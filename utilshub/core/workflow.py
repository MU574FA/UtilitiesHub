"""Workflows: small "bricks" snapped one after another into a procedure.

A *brick* is one step (get files, keep only PDFs, merge, copy to a folder ...).  A *workflow* is an ordered list
of bricks.  The files flow from one brick to the next like this:

    [Files I drop in] -> [Keep only types: pdf] -> [Merge into one PDF] -> [Put files in a folder]

Everything here is pure logic (no Tk), so it is testable and could also be run from a script or a watcher:

    wf = Workflow("Photos to PDF", [Step("given"), Step("sort", {"by": "name"}), Step("merge_pdf", {"name": "photos"})])
    report = run_workflow(wf, inputs=["a.jpg", "b.jpg"], env=RunEnv(out_root=Path("out")))

Adding a brick = writing one function and decorating it with @brick(...) in `core/_workflow_bricks.py`.
Bricks that need pymupdf / OCR import them lazily, so the engine itself loads without them.
"""
from __future__ import annotations

import copy
import json
import logging
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .fileops import Journal
from .settings import data_dir, temp_dir
from .textutil import split_list

log = logging.getLogger(__name__)

# group id -> (title, colour).  Colours are the "plastic" of the bricks in the UI.
GROUPS: dict[str, tuple[str, str]] = {
    "source": ("Get files", "#2f80ed"),
    "filter": ("Filter", "#f2994a"),
    "pdf": ("PDF & pages", "#eb5757"),
    "organise": ("Organise", "#27ae60"),
    "read": ("Read & record", "#9b51e0"),
    "finish": ("Finish", "#667085"),
}


# --------------------------------------------------------------------------- declarations
@dataclass
class Param:
    """One setting of a brick.  kind: str | text | int | float | bool | choice | folder | file | append"""
    key: str
    label: str
    kind: str = "str"
    default: Any = ""
    choices: list = field(default_factory=list)       # values, or (value, label) pairs
    help: str = ""
    required: bool = False

    def choice_pairs(self) -> list[tuple[Any, str]]:
        return [(c[0], str(c[1])) if isinstance(c, (tuple, list)) else (c, str(c)) for c in self.choices]


@dataclass
class Brick:
    id: str
    title: str
    group: str
    icon: str
    description: str
    params: list[Param]
    run: Callable[["Flow", "Params"], str | None]
    source: bool = False               # starts a workflow (does not need incoming files)
    side_effect: bool = False          # changes things outside the work folder (moves, renames, writes a CSV ...)
    summary: Callable[["Params"], str] | None = None      # one-line text shown on the brick
    virtual_ok: bool = False           # works on names only, so it can follow a preview step whose files don't exist yet

    @property
    def color(self) -> str:
        return GROUPS[self.group][1]


BRICKS: dict[str, Brick] = {}


def brick(id: str, title: str, group: str, icon: str, description: str, params: list[Param] | None = None, *,
          source: bool = False, side_effect: bool = False, summary: Callable[["Params"], str] | None = None,
          virtual_ok: bool = False):
    def deco(fn):
        BRICKS[id] = Brick(id, title, group, icon, description, params or [], fn, source, side_effect, summary, virtual_ok)
        return fn
    return deco


def bricks_by_group() -> list[tuple[str, str, str, list[Brick]]]:
    """[(group id, title, colour, [bricks])] in display order."""
    return [(g, t, c, [b for b in BRICKS.values() if b.group == g]) for g, (t, c) in GROUPS.items()]


class Params:
    """Step settings with the brick's defaults filled in:  p.str("name"), p.int("n"), p.bool("x") ..."""

    def __init__(self, brick_: Brick, values: dict) -> None:
        self._defaults = {p.key: p.default for p in brick_.params}
        self._v = values or {}

    def get(self, key: str, fallback: Any = None) -> Any:
        v = self._v.get(key, self._defaults.get(key, fallback))
        return self._defaults.get(key, fallback) if v is None else v

    def str(self, key: str) -> str:
        return str(self.get(key, "") or "").strip()

    def int(self, key: str) -> int:
        try:
            return int(float(self.get(key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    def float(self, key: str) -> float:
        try:
            return float(self.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def bool(self, key: str) -> bool:
        v = self.get(key, False)
        return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")

    def words(self, key: str) -> list[str]:
        return split_list(self.str(key))


# --------------------------------------------------------------------------- the workflow itself
@dataclass
class Step:
    brick: str
    params: dict = field(default_factory=dict)
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    def to_dict(self) -> dict:
        return {"brick": self.brick, "params": self.params, "enabled": self.enabled}

    @classmethod
    def from_dict(cls, d: dict) -> "Step":
        return cls(str(d.get("brick", "")), dict(d.get("params") or {}), bool(d.get("enabled", True)))


@dataclass
class Workflow:
    name: str = "New workflow"
    steps: list[Step] = field(default_factory=list)
    description: str = ""
    output_folder: str = ""            # where files MADE by the workflow go ("" = the app's default)

    def to_dict(self) -> dict:
        return {"name": self.name, "description": self.description, "output_folder": self.output_folder,
                "steps": [s.to_dict() for s in self.steps]}

    @classmethod
    def from_dict(cls, d: dict) -> "Workflow":
        return cls(str(d.get("name") or "Workflow"), [Step.from_dict(s) for s in d.get("steps") or []],
                   str(d.get("description") or ""), str(d.get("output_folder") or ""))

    def copy(self) -> "Workflow":
        return Workflow.from_dict(copy.deepcopy(self.to_dict()))

    def starts_with_input(self) -> bool:
        first = next((s for s in self.steps if s.enabled), None)
        return bool(first and first.brick == "given")


def check_workflow(wf: Workflow) -> dict[int, list[str]]:
    """Problems per step index (empty dict = all good).  Used for the warning marks on the bricks."""
    issues: dict[int, list[str]] = {}
    have_files = False
    for i, step in enumerate(wf.steps):
        b = BRICKS.get(step.brick)
        if b is None:
            issues.setdefault(i, []).append(f"Unknown brick '{step.brick}' (from a newer version?).")
            continue
        if not step.enabled:
            continue
        if not b.source and not have_files:
            issues.setdefault(i, []).append("Nothing flows into this brick yet. Put a 'Get files' brick above it.")
        values = Params(b, step.params)
        for p in b.params:
            if p.required and not values.str(p.key):
                issues.setdefault(i, []).append(f"'{p.label}' is empty.")
        have_files = have_files or b.source
    return issues


# --------------------------------------------------------------------------- running
class FlowStop(Exception):
    """A brick asks the workflow to stop politely (e.g. no files left).  Not an error."""


@dataclass
class RunEnv:
    """What the engine needs from the outside world (the app supplies the real ones)."""
    out_root: Path = field(default_factory=lambda: data_dir() / "workflow_output")
    journal: Journal | None = None
    ocr_cfg: Any = None                                # core.ocr.OcrConfig (None = defaults)
    llm_cfg: Any = None                                # core.llm.LlmConfig (None = the one inside ocr_cfg, else AI off)
    log: Callable[[str, str], None] = lambda message, level="info": None
    cancelled: Callable[[], bool] = lambda: False
    progress: Callable[[int, int, str], None] = lambda done, total, message="": None
    notify: Callable[[str], None] = lambda message: None
    open_path: Callable[[Path], None] = lambda path: None
    tool_id: str = "workflows"


class Flow:
    """Everything the bricks share while one workflow runs."""

    def __init__(self, wf: Workflow, env: RunEnv, preview: bool, inputs: list[Path]) -> None:
        self.wf, self.env, self.preview = wf, env, preview
        self.inputs = inputs
        self.files: list[Path] = []
        self.texts: dict[str, str] = {}                # path -> extracted text (Read text brick)
        self.rows: dict[str, dict] = {}                # path -> values collected for the CSV brick
        self.written: list[Path] = []                  # new files made by this run
        self.virtual: set[Path] = set()                # preview only: files that WOULD exist after a rename / move
        self._work: Path | None = None
        self._tmp: Path | None = None
        self.started = datetime.now()
        self.warned = False

    # ---- folders
    @property
    def work_dir(self) -> Path:
        """Folder for files the workflow MAKES (originals are never touched by those bricks)."""
        if self._work is None:
            if self.preview:
                self._tmp = Path(tempfile.mkdtemp(prefix="utilshub_preview_", dir=temp_dir()))
                self._work = self._tmp
            else:
                base = Path(self.wf.output_folder.strip().strip('"')) if self.wf.output_folder.strip() else self.env.out_root
                safe = re.sub(r'[\\/:*?"<>|]+', "_", self.wf.name).strip() or "workflow"
                self._work = base / safe / self.started.strftime("%Y%m%d-%H%M%S")
                self._work.mkdir(parents=True, exist_ok=True)
        return self._work

    def new_file(self, stem: str, suffix: str) -> Path:
        """A fresh path inside the work folder (numbered if the name is taken)."""
        safe = re.sub(r'[\\/:*?"<>|]+', "_", stem).strip(" .") or "file"
        target = self.work_dir / f"{safe}{suffix}"
        n = 2
        while target.exists():
            target = self.work_dir / f"{safe} ({n}){suffix}"
            n += 1
        return target

    def cleanup(self) -> None:
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    # ---- helpers for bricks
    def log(self, message: str, level: str = "info") -> None:
        if level == "warn":
            self.warned = True                          # the engine marks the running step as 'warn'
        self.env.log(message, level)

    def check_cancel(self) -> None:
        if self.env.cancelled():
            raise FlowStop("Cancelled.")

    def row(self, path: Path) -> dict:
        return self.rows.setdefault(str(path), {})

    def move_state(self, old: Path, new: Path) -> None:
        """Keep collected text / values attached to a file that was renamed or moved."""
        for store in (self.texts, self.rows):
            if str(old) in store:
                store[str(new)] = store.pop(str(old))

    def ocr_cfg(self):
        if self.env.ocr_cfg is not None:
            return self.env.ocr_cfg
        from .ocr import OcrConfig
        return OcrConfig()

    def llm_cfg(self):
        """The local-AI settings (disabled when the app did not provide any)."""
        if self.env.llm_cfg is not None:
            return self.env.llm_cfg
        inner = getattr(self.ocr_cfg(), "llm", None)
        if inner is not None:
            return inner
        from .llm import LlmConfig
        return LlmConfig()

    def read_text(self, path: Path) -> str:
        key = str(path)
        if path in self.virtual:
            return ""
        if key not in self.texts:
            from .readers import read_document
            info = read_document(path, self.ocr_cfg())
            if info.error:
                self.log(f"{path.name}: {info.error}", "warn")
            self.texts[key] = info.text or ""
        return self.texts[key]


@dataclass
class StepResult:
    index: int
    brick: str
    title: str
    status: str = "ok"                  # ok | warn | error | skipped | stopped
    n_in: int = 0
    n_out: int = 0
    message: str = ""
    seconds: float = 0.0


@dataclass
class RunReport:
    workflow: str
    preview: bool
    steps: list[StepResult] = field(default_factory=list)
    ok: bool = True
    message: str = ""
    files: list[str] = field(default_factory=list)       # files at the end of the workflow
    made: list[str] = field(default_factory=list)        # new files written by the workflow
    work_dir: str = ""

    def summary(self) -> str:
        kind = "Preview" if self.preview else "Done"
        return f"{kind}: {self.message}" if self.message else kind


def _record_step(report: RunReport, res: StepResult, on_step: Callable[[StepResult], None] | None) -> None:
    report.steps.append(res)
    if on_step:
        on_step(res)


def _run_step(flow: Flow, report: RunReport, idx: int, step: Step, env: RunEnv, preview: bool,
              on_step: Callable[[StepResult], None] | None) -> bool:
    """Execute one step. Returns True to continue, False when stopped or failed."""
    b = BRICKS[step.brick]
    res = StepResult(idx, b.id, b.title, n_in=len(flow.files))
    t0 = time.monotonic()
    try:
        flow.check_cancel()
        flow.warned = False
        if preview and not b.virtual_ok and not b.source and any(f in flow.virtual for f in flow.files):
            res.status, res.n_out = "skipped", len(flow.files)
            res.message = "preview stops here: these files only exist once the earlier step really runs"
            _record_step(report, res, on_step)
            env.log(f"{b.icon} {b.title}: {res.message}", "info")
            return True
        res.message = b.run(flow, Params(b, step.params)) or ""
        res.n_out = len(flow.files)
    except FlowStop as stop:
        res.status, res.message, res.n_out = "stopped", str(stop), len(flow.files)
        res.seconds = time.monotonic() - t0
        _record_step(report, res, on_step)
        report.message = str(stop)
        report.ok = str(stop) != "Cancelled."
        return False
    except Exception as exc:                          # a brick failed: stop here, keep what was done
        log.exception("Brick %s failed", b.id)
        res.status = "error"
        res.message = f"{exc.__class__.__name__}: {exc}" if not str(exc) else str(exc)
        res.n_out = len(flow.files)
        res.seconds = time.monotonic() - t0
        _record_step(report, res, on_step)
        report.ok, report.message = False, f"'{b.title}' failed: {res.message}"
        return False
    res.seconds = time.monotonic() - t0
    if flow.warned:                                   # a brick logged a warning (not guessed from its message text)
        res.status = "warn"
    _record_step(report, res, on_step)
    env.log(f"{b.icon} {b.title}: {res.message or str(res.n_out) + ' file(s)'}", "warn" if res.status == "warn" else "info")
    return True


def run_workflow(wf: Workflow, inputs: list[str | Path] | None = None, env: RunEnv | None = None,
                 preview: bool = False, on_step: Callable[[StepResult], None] | None = None) -> RunReport:
    """Run the bricks top to bottom.  `preview=True` changes nothing outside a throw-away folder: bricks that move,
    rename or write elsewhere only say what they WOULD do."""
    env = env or RunEnv()
    flow = Flow(wf, env, preview, [Path(p) for p in (inputs or [])])
    report = RunReport(wf.name, preview)
    problems = check_workflow(wf)
    if problems:
        first = min(problems)
        report.ok, report.message = False, f"Step {first + 1}: {problems[first][0]}"
        return report
    active = [(i, s) for i, s in enumerate(wf.steps) if s.enabled]
    if not active:
        report.ok, report.message = False, "The workflow has no bricks yet."
        return report
    try:
        for n, (i, step) in enumerate(active):
            env.progress(n, len(active), BRICKS[step.brick].title)
            if not _run_step(flow, report, i, step, env, preview, on_step):
                break
        else:
            report.message = f"{len(flow.files)} file(s) at the end"
        report.files = [str(p) for p in flow.files]
        report.made = [str(p) for p in flow.written]
        report.work_dir = str(flow._work) if flow._work and not preview else ""
    finally:
        flow.cleanup()
    return report


# --------------------------------------------------------------------------- store
class WorkflowStore:
    """The user's own workflows, one JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.items: list[Workflow] = []
        self.load()

    def load(self) -> None:
        self.items = []
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.items = [Workflow.from_dict(d) for d in data.get("workflows", [])]
        except (OSError, ValueError, AttributeError, TypeError):
            log.exception("Could not read %s", self.path)
            try:
                self.path.replace(self.path.with_suffix(".broken.json"))      # keep it, don't lose the user's work
            except OSError:
                log.debug("Could not move broken workflow file %s", self.path, exc_info=True)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "workflows": [w.to_dict() for w in self.items]}, indent=2,
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def names(self) -> list[str]:
        return [w.name for w in self.items]

    def get(self, name: str) -> Workflow | None:
        return next((w for w in self.items if w.name == name), None)

    def put(self, wf: Workflow) -> None:
        for i, w in enumerate(self.items):
            if w.name == wf.name:
                self.items[i] = wf.copy()
                break
        else:
            self.items.append(wf.copy())
        self.save()

    def remove(self, name: str) -> None:
        self.items = [w for w in self.items if w.name != name]
        self.save()

    def unique_name(self, base: str) -> str:
        names, n, name = set(self.names()), 2, base
        while name in names:
            name, n = f"{base} ({n})", n + 1
        return name


def export_workflow(wf: Workflow, path: str | Path) -> None:
    Path(path).write_text(json.dumps({"utilshub_workflow": 1, **wf.to_dict()}, indent=2, ensure_ascii=False), encoding="utf-8")


def import_workflow(path: str | Path) -> Workflow:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Not a workflow file: {exc}") from exc
    if not isinstance(data, dict) or "steps" not in data:
        raise ValueError("This file does not contain a workflow.")
    return Workflow.from_dict(data)


# Populate BRICKS and re-export built-in bricks and templates at load time.
from ._workflow_bricks import (
    TEMPLATES,
    b_ai_classify,
    b_ai_grab,
    b_ai_read,
    b_ai_rename,
    b_compress_pdf,
    b_folder,
    b_given,
    b_grab,
    b_keep_pages,
    b_keep_types,
    b_merge_pdf,
    b_name_has,
    b_no_dupes,
    b_notify,
    b_open_result,
    b_read_text,
    b_rename,
    b_size,
    b_sort,
    b_split_pdf,
    b_stamp_pdf,
    b_stop_unless,
    b_text_has,
    b_to_csv,
    b_to_folder,
    b_to_pdf,
    b_zip,
)
