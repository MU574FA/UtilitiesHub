"""Built-in workflow bricks and starter templates (loaded by `utilshub.core.workflow`)."""
from __future__ import annotations

import re
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .fileops import rename_in_place, resolve_target, transfer
from .textutil import human_size, parse_ext_list
from .workflow import BRICKS, Flow, FlowStop, Param, Params, Step, Workflow, brick


def _dedupe(paths: list[Path]) -> list[Path]:
    seen, out = set(), []
    for p in paths:
        k = str(p.resolve()) if p.exists() else str(p)
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _is_pdf(p: Path) -> bool:
    return p.suffix.lower() == ".pdf"


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _pdfs_only(flow: Flow, what: str) -> list[Path]:
    pdfs = [p for p in flow.files if _is_pdf(p)]
    if len(pdfs) < len(flow.files):
        flow.log(f"{what}: skipped {len(flow.files) - len(pdfs)} file(s) that are not PDFs", "warn")
    return pdfs


def _plural(n: int, word: str = "file") -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# ---------------------------------------------------------------- get files
@brick("given", "Files I give it", "source", "📥",
       "Starts with the files you choose on the Workflows screen (or choose with 'Choose files').", source=True)
def b_given(flow: Flow, p: Params):
    files = _dedupe([f for f in flow.inputs if f.is_file()])
    if not files:
        raise FlowStop("No files were given. Press 'Choose files…'.")
    flow.files = files
    return _plural(len(files)) + " given"


@brick("folder", "Files in a folder", "source", "📂", "Starts with the files found in a folder.",
       [Param("folder", "Folder", "folder", "", required=True),
        Param("types", "Only these types", "str", "", help="e.g. pdf, jpg   (empty = every file)"),
        Param("recursive", "Include sub-folders", "bool", False)], source=True,
       summary=lambda p: f"{p.str('folder') or '(choose a folder)'}" + (f"  •  {p.str('types')}" if p.str("types") else ""))
def b_folder(flow: Flow, p: Params):
    root = Path(p.str("folder").strip('"'))
    if not root.is_dir():
        raise FlowStop(f"Folder not found: {root}")
    exts = parse_ext_list(p.str("types"))
    it = root.rglob("*") if p.bool("recursive") else root.iterdir()
    files = []
    for f in it:
        try:
            if f.is_file() and not f.name.startswith(("~$", ".")) and (not exts or f.suffix.lower() in exts):
                files.append(f)
        except OSError:
            continue
    flow.files = sorted(files, key=lambda x: str(x).lower())
    if not flow.files:
        raise FlowStop(f"No matching files in {root.name}.")
    return f"found {_plural(len(flow.files))}"


# ---------------------------------------------------------------- filter
@brick("keep_types", "Keep only types", "filter", "🧹", "Keeps (or removes) files by their type.",
       [Param("types", "File types", "str", "pdf", required=True, help="e.g. pdf, jpg, png, docx"),
        Param("mode", "Action", "choice", "keep", [("keep", "Keep these"), ("drop", "Remove these")])],
       summary=lambda p: f"{'keep' if p.str('mode') != 'drop' else 'remove'}: {p.str('types')}")
def b_keep_types(flow: Flow, p: Params):
    exts, keep = parse_ext_list(p.str("types")), p.str("mode") != "drop"
    before = len(flow.files)
    flow.files = [f for f in flow.files if (f.suffix.lower() in exts) == keep]
    return f"{before} → {len(flow.files)}"


@brick("name_has", "Name contains", "filter", "🔤", "Keeps (or removes) files whose name has certain words.",
       [Param("words", "Words", "str", "", required=True, help="Several words separated by commas"),
        Param("match", "Match", "choice", "any", [("any", "any of the words"), ("all", "all of the words"),
                                                  ("starts", "name starts with"), ("ends", "name ends with"),
                                                  ("regex", "regular expression (name without .ext)")]),
        Param("mode", "Action", "choice", "keep", [("keep", "Keep matching"), ("drop", "Remove matching")])],
       summary=lambda p: f"{'keep' if p.str('mode') != 'drop' else 'remove'} {p.str('match')}: {p.str('words')}")
def b_name_has(flow: Flow, p: Params):
    words, how, keep = [w.lower() for w in p.words("words")], p.str("match"), p.str("mode") != "drop"
    if how == "regex":
        try:
            rx = re.compile(p.str("words"), re.I)
        except re.error as exc:
            raise ValueError(f"Bad regular expression: {exc}") from exc

    def hit(f: Path) -> bool:
        name = f.stem.lower()
        if how == "regex":
            return bool(rx.search(f.stem))
        if how == "all":
            return all(w in name for w in words)
        if how == "starts":
            return any(name.startswith(w) for w in words)
        if how == "ends":
            return any(name.endswith(w) for w in words)
        return any(w in name for w in words)

    before = len(flow.files)
    flow.files = [f for f in flow.files if hit(f) == keep]
    return f"{before} → {len(flow.files)}"


@brick("size", "Size between", "filter", "📏", "Keeps files by size (in MB). 0 means no limit.",
       [Param("min_mb", "At least (MB)", "float", 0), Param("max_mb", "At most (MB)", "float", 0)],
       summary=lambda p: f"{p.float('min_mb'):g} – {p.float('max_mb') or '∞'} MB")
def b_size(flow: Flow, p: Params):
    lo, hi = p.float("min_mb") * 1048576, p.float("max_mb") * 1048576
    before = len(flow.files)
    flow.files = [f for f in flow.files if _size(f) >= lo and (hi <= 0 or _size(f) <= hi)]
    return f"{before} → {len(flow.files)}"


@brick("text_has", "Text contains", "filter", "🔎", "Reads each file (OCR for scans) and keeps those mentioning the words.",
       [Param("words", "Words", "str", "", required=True, help="Several words separated by commas"),
        Param("match", "Match", "choice", "any", [("any", "any of the words"), ("all", "all of the words")]),
        Param("mode", "Action", "choice", "keep", [("keep", "Keep matching"), ("drop", "Remove matching")])],
       summary=lambda p: f"{'keep' if p.str('mode') != 'drop' else 'remove'} text with {p.str('match')}: {p.str('words')}")
def b_text_has(flow: Flow, p: Params):
    words, keep = [w.lower() for w in p.words("words")], p.str("mode") != "drop"
    out, n = [], len(flow.files)
    for i, f in enumerate(flow.files):
        flow.check_cancel()
        flow.env.progress(i, n, f.name)
        text = flow.read_text(f).lower()
        ok = all(w in text for w in words) if p.str("match") == "all" else any(w in text for w in words)
        if ok == keep:
            out.append(f)
    before, flow.files = len(flow.files), out
    return f"{before} → {len(out)}"


@brick("no_dupes", "Remove duplicates", "filter", "👯", "Drops files that are exact copies of an earlier file (same content).",
       [Param("by", "Compare", "choice", "content", [("content", "File content"), ("name", "File name")])])
def b_no_dupes(flow: Flow, p: Params):
    from .readers import file_hash
    seen, out, dupes = set(), [], 0
    for f in flow.files:
        key = file_hash(f) if p.str("by") != "name" and f.exists() else f.name.lower()
        if key in seen:
            dupes += 1
            continue
        seen.add(key)
        out.append(f)
    flow.files = out
    return f"removed {_plural(dupes, 'duplicate')}"


@brick("sort", "Sort / take first", "filter", "↕️", "Puts the files in order (matters before merging) and can keep only the first few.",
       [Param("by", "Sort by", "choice", "name", [("name", "Name (natural: 2 before 10)"), ("date", "Date modified"),
                                                   ("size", "Size"), ("type", "Type")]),
        Param("reverse", "Reverse order", "bool", False),
        Param("limit", "Keep only the first … (0 = all)", "int", 0)],
       summary=lambda p: f"by {p.str('by')}" + (" ↓" if p.bool("reverse") else "") + (f", first {p.int('limit')}" if p.int("limit") else ""))
def b_sort(flow: Flow, p: Params):
    def natural(s: str):
        return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s.lower())]
    keys = {"name": lambda f: natural(f.name), "date": _mtime, "size": _size, "type": lambda f: (f.suffix.lower(), natural(f.name))}
    flow.files = sorted(flow.files, key=keys.get(p.str("by"), keys["name"]), reverse=p.bool("reverse"))
    if p.int("limit") > 0:
        flow.files = flow.files[:p.int("limit")]
    return f"{_plural(len(flow.files))} in order"


@brick("stop_unless", "Continue only if", "filter", "🚦", "Stops the workflow quietly unless enough files are left.",
       [Param("min", "At least this many files", "int", 1)], summary=lambda p: f"at least {p.int('min')} file(s)")
def b_stop_unless(flow: Flow, p: Params):
    if len(flow.files) < max(1, p.int("min")):
        raise FlowStop(f"Stopped: only {_plural(len(flow.files))} left (needed {max(1, p.int('min'))}).")
    return "enough files, continuing"


# ---------------------------------------------------------------- PDF & pages
@brick("to_pdf", "Turn each into a PDF", "pdf", "📄", "Photos and Word / PowerPoint files become PDFs (one PDF per file).",
       [Param("page", "Page size (photos)", "choice", "a4", [("a4", "A4"), ("letter", "Letter"), ("fit", "Same as the photo")]),
        Param("quality", "Photo quality", "int", 85)])
def b_to_pdf(flow: Flow, p: Params):
    from .pdfops import AssembleOptions, Piece, assemble
    opts = AssembleOptions(page_size=p.str("page") or "a4", quality=max(30, min(100, p.int("quality") or 85)),
                           libreoffice_cmd=getattr(flow.ocr_cfg(), "libreoffice_cmd", ""))
    out, failed = [], 0
    for f in flow.files:
        flow.check_cancel()
        if _is_pdf(f):
            out.append(f)
            continue
        try:
            res = assemble([Piece(str(f))], flow.new_file(f.stem, ".pdf"), opts)
            out.append(Path(res.path))
            flow.written.append(Path(res.path))
            flow.move_state(f, Path(res.path))
        except Exception as exc:
            failed += 1
            flow.log(f"{f.name}: could not convert ({exc})", "warn")
    flow.files = out
    return f"{_plural(len(out), 'PDF')}" + (f", {failed} could not be converted" if failed else "")


@brick("merge_pdf", "Merge into one PDF", "pdf", "🧩", "Joins all files (PDFs, photos, Word) into a single PDF, in the current order.",
       [Param("name", "New file name", "str", "Merged"),
        Param("page", "Page size (photos)", "choice", "a4", [("a4", "A4"), ("letter", "Letter"), ("fit", "Same as the photo")]),
        Param("numbers", "Page numbers", "choice", "", [("", "None"), ("{n}", "1, 2, 3"), ("Page {n} of {total}", "Page 1 of 10")]),
        Param("watermark", "Watermark text", "str", "", help="Leave empty for none")],
       summary=lambda p: p.str("name") + ".pdf")
def b_merge_pdf(flow: Flow, p: Params):
    from .pdfops import AssembleOptions, Piece, assemble
    opts = AssembleOptions(page_size=p.str("page") or "a4", page_numbers=p.str("numbers"), watermark=p.str("watermark"),
                           libreoffice_cmd=getattr(flow.ocr_cfg(), "libreoffice_cmd", ""))
    res = assemble([Piece(str(f)) for f in flow.files], flow.new_file(p.str("name") or "Merged", ".pdf"), opts)
    out = Path(res.path)
    flow.written.append(out)
    flow.files = [out]
    extra = f", {len(res.skipped)} skipped" if res.skipped else ""
    if res.skipped:
        flow.log(f"merge: {len(res.skipped)} file(s) could not be added", "warn")
    return f"{res.pages} page(s) from {_plural(len(res.starts))}{extra}"


@brick("split_pdf", "Split PDF", "pdf", "✂️", "Cuts each PDF into parts of a fixed number of pages.",
       [Param("every", "Pages per part", "int", 1)], summary=lambda p: f"{p.int('every') or 1} page(s) per part")
def b_split_pdf(flow: Flow, p: Params):
    from ._pdf_backend import FITZ_LOCK, fitz
    from .pdfops import split_pdf
    if fitz is None:
        raise ImportError("PyMuPDF is not installed")
    step, out = max(1, p.int("every")), []
    for f in _pdfs_only(flow, "Split"):
        flow.check_cancel()
        with FITZ_LOCK, fitz.open(f) as d:
            n = len(d)
        ranges = [list(range(i, min(i + step, n))) for i in range(0, n, step)]
        parts = [Path(x) for x in split_pdf(f, ranges, flow.work_dir, f.stem)]
        flow.written += parts
        out += parts
    flow.files = out
    return f"{_plural(len(out), 'part')}"


@brick("keep_pages", "Keep pages", "pdf", "🔢", "Keeps only some pages of each PDF, e.g. 1-3, 5, 8-",
       [Param("pages", "Pages", "str", "1", required=True, help="Like 1-3, 5, 8-  (8- means page 8 to the end)")],
       summary=lambda p: f"pages {p.str('pages')}")
def b_keep_pages(flow: Flow, p: Params):
    from ._pdf_backend import FITZ_LOCK, fitz
    from .pdfops import extract_pages
    from .textutil import parse_page_ranges
    if fitz is None:
        raise ImportError("PyMuPDF is not installed")
    out = []
    for f in _pdfs_only(flow, "Keep pages"):
        flow.check_cancel()
        with FITZ_LOCK, fitz.open(f) as d:
            n = len(d)
        pages = parse_page_ranges(p.str("pages"), n)
        if not pages:
            flow.log(f"{f.name}: none of those pages exist (it has {n})", "warn")
            continue
        target = flow.new_file(f.stem, ".pdf")
        extract_pages(f, pages, target)
        flow.written.append(target)
        out.append(target)
    flow.files = out
    return f"{_plural(len(out), 'PDF')}"


@brick("stamp_pdf", "Page numbers / watermark", "pdf", "🏷️", "Adds page numbers and/or a diagonal watermark to each PDF (copies).",
       [Param("numbers", "Page numbers", "choice", "Page {n} of {total}", [("", "None"), ("{n}", "1, 2, 3"), ("Page {n} of {total}", "Page 1 of 10")]),
        Param("watermark", "Watermark text", "str", "")])
def b_stamp_pdf(flow: Flow, p: Params):
    from ._pdf_backend import FITZ_LOCK, fitz
    from .pdfops import add_page_numbers, add_watermark
    if fitz is None:
        raise ImportError("PyMuPDF is not installed")
    out = []
    for f in _pdfs_only(flow, "Stamp"):
        flow.check_cancel()
        target = flow.new_file(f.stem, ".pdf")
        with FITZ_LOCK, fitz.open(f) as doc:
            if p.str("watermark"):
                add_watermark(doc, p.str("watermark"))
            if p.str("numbers"):
                add_page_numbers(doc, p.str("numbers"))
            doc.save(str(target), garbage=3, deflate=True)
        flow.written.append(target)
        flow.move_state(f, target)
        out.append(target)
    flow.files = out
    return f"{_plural(len(out), 'PDF')} stamped"


@brick("compress_pdf", "Make PDFs smaller", "pdf", "🗜️", "Shrinks PDFs (copies); tries harder until the target size is reached.",
       [Param("target_mb", "Target size (MB, 0 = just optimise)", "float", 0)],
       summary=lambda p: f"target {p.float('target_mb'):g} MB" if p.float("target_mb") else "optimise")
def b_compress_pdf(flow: Flow, p: Params):
    from .pdfops import compress_pdf
    out, before, after = [], 0, 0
    for f in _pdfs_only(flow, "Compress"):
        flow.check_cancel()
        target = flow.new_file(f.stem, ".pdf")
        size, _lvl = compress_pdf(f, target, int(p.float("target_mb") * 1048576))
        before, after = before + _size(f), after + size
        flow.written.append(target)
        flow.move_state(f, target)
        out.append(target)
    flow.files = out
    return f"{human_size(before)} → {human_size(after)}"


# ---------------------------------------------------------------- organise
_TOKENS_HELP = (
    "Tokens: {name} {ext} {n} {n:3} (001) {date} {parent} {text:20} (first 20 characters of the text) "
    "and any value made by a Grab / AI brick, e.g. {category}")


def _expand(pattern: str, f: Path, n: int, flow: Flow) -> str:
    """Fill {name} {ext} {n} {n:3} {date} {parent} {text:20} in a file-name pattern."""
    def sub(m: re.Match) -> str:
        key, arg = m.group(1).lower(), m.group(2)
        if key == "name":
            return f.stem
        if key == "ext":
            return f.suffix.lstrip(".").lower()
        if key == "n":
            return str(n).zfill(int(arg)) if arg and arg.isdigit() else str(n)
        if key == "date":
            return datetime.fromtimestamp(_mtime(f) or time.time()).strftime("%Y-%m-%d")
        if key == "parent":
            return f.parent.name
        if key == "text":
            txt = re.sub(r"\s+", " ", flow.read_text(f)).strip()
            return txt[:int(arg) if arg and arg.isdigit() else 30]
        for col, val in flow.rows.get(str(f), {}).items():        # values from Grab / AI bricks: {category} {value} ...
            if re.sub(r"\W+", "_", str(col)).strip("_").lower() == key and str(val).strip():
                return str(val)
        return m.group(0)
    return re.sub(r"\{(\w+)(?::(\w+))?\}", sub, pattern)


def _clean_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", s).strip(" .")


@brick("rename", "Rename", "organise", "🏷️", "Renames the files from a pattern.  " + _TOKENS_HELP,
       [Param("pattern", "New name (without .ext)", "str", "{name}", required=True, help=_TOKENS_HELP)],
       side_effect=True, summary=lambda p: p.str("pattern"))
def b_rename(flow: Flow, p: Params):
    return _rename_all(flow, lambda n, f: _clean_name(_expand(p.str("pattern"), f, n, flow)) or f.stem)


def _rename_all(flow: Flow, stem_of) -> str:
    """Rename every file to `stem_of(n, file)` (+ its extension); previews only say what would happen."""
    out, changed = [], 0
    for n, f in enumerate(flow.files, 1):
        flow.check_cancel()
        stem = stem_of(n, f)
        new_name = stem + f.suffix
        if new_name == f.name:
            out.append(f)
            continue
        if flow.preview:
            target = resolve_target(f.parent, stem, f.suffix, "number") or f
            flow.log(f"would rename {f.name} → {target.name}")
            flow.virtual.add(target)
        else:
            target = rename_in_place(f, new_name, flow.env.journal, flow.env.tool_id)
            flow.move_state(f, target)
        changed += 1
        out.append(target)
    flow.files = out
    return f"{_plural(changed)} renamed" + (" (preview)" if flow.preview else "")


_BY = [("", "Don't make sub-folders"), ("type", "By type (pdf, jpg …)"), ("month", "By month (2026-11)"),
       ("year", "By year"), ("letter", "By first letter"), ("name", "By name (one folder per file)")]


def _subfolder(how: str, f: Path) -> str:
    if how == "type":
        return f.suffix.lstrip(".").lower() or "other"
    if how in ("month", "year"):
        return datetime.fromtimestamp(_mtime(f) or time.time()).strftime("%Y-%m" if how == "month" else "%Y")
    if how == "letter":
        return (f.stem[:1] or "_").upper()
    if how == "name":
        return _clean_name(f.stem) or "file"
    return ""


@brick("to_folder", "Put in a folder", "organise", "🗃️", "Copies or moves the files into a folder (moves can be undone in History).",
       [Param("dest", "Folder", "folder", "", required=True),
        Param("action", "Action", "choice", "copy", [("copy", "Copy"), ("move", "Move")]),
        Param("by", "Sort into sub-folders", "choice", "", _BY),
        Param("conflict", "If the name exists", "choice", "number", [("number", "Add (2), (3) …"), ("skip", "Skip it"), ("overwrite", "Replace it")])],
       side_effect=True, summary=lambda p: f"{'move' if p.str('action') == 'move' else 'copy'} → {p.str('dest') or '(choose a folder)'}")
def b_to_folder(flow: Flow, p: Params):
    dest, out, skipped = Path(p.str("dest").strip('"')), [], 0
    action = "move" if p.str("action") == "move" else "copy"
    for f in flow.files:
        flow.check_cancel()
        folder = dest / _subfolder(p.str("by"), f) if p.str("by") else dest
        if flow.preview:
            target = resolve_target(folder, f.stem, f.suffix, p.str("conflict") or "number")
            flow.log(f"would {action} {f.name} → {folder}")
            if target is None:
                skipped += 1
            else:
                flow.virtual.add(target)
                out.append(target)
            continue
        target = transfer(f, folder, None, action, p.str("conflict") or "number", flow.env.journal, flow.env.tool_id,
                          note=f"workflow: {flow.wf.name}")
        if target is None:
            skipped += 1
            continue
        flow.move_state(f, target)
        out.append(target)
    flow.files = out
    if skipped:
        flow.log(f"{_plural(skipped)} skipped (the name already exists or the policy says skip)", "warn")
    verb = "moved" if action == "move" else "copied"
    return f"{_plural(len(out))} {verb}" + (f", {skipped} skipped" if skipped else "") + (" (preview)" if flow.preview else "")


@brick("zip", "Zip them", "organise", "🤐", "Packs all files into one .zip file.",
       [Param("name", "Zip name", "str", "Files")], summary=lambda p: p.str("name") + ".zip")
def b_zip(flow: Flow, p: Params):
    target = flow.new_file(p.str("name") or "Files", ".zip")
    used: set[str] = set()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for f in flow.files:
            flow.check_cancel()
            arc, n = f.name, 2
            while arc in used:
                arc, n = f"{f.stem} ({n}){f.suffix}", n + 1
            used.add(arc)
            z.write(f, arc)
    flow.written.append(target)
    flow.files = [target]
    return f"{_plural(len(used))} → {human_size(_size(target))}"


# ---------------------------------------------------------------- read & record
@brick("read_text", "Read the text", "read", "👓", "Reads every file (OCR for scans) so later bricks can use the text.",
       [Param("save", "Also save a .txt for each", "bool", False)])
def b_read_text(flow: Flow, p: Params):
    n, empty = len(flow.files), 0
    for i, f in enumerate(flow.files):
        flow.check_cancel()
        flow.env.progress(i, n, f.name)
        text = flow.read_text(f)
        empty += not text.strip()
        if p.bool("save") and text.strip():
            t = flow.new_file(f.stem, ".txt")
            t.write_text(text, encoding="utf-8")
            flow.written.append(t)
    return f"read {_plural(n)}" + (f", {empty} had no text" if empty else "")


@brick("grab", "Grab a value", "read", "🎯", "Finds a value in each file's text (e.g. a passport number) and remembers it for the list.",
       [Param("column", "Name of the value", "str", "Value", required=True),
        Param("pattern", "Look for", "str", "", required=True,
              help="A regular expression. If it has a (group), the group is taken; e.g.  Passport\\s*No\\.?\\s*:?\\s*([A-Z]\\d{7})")],
       summary=lambda p: f"{p.str('column')} ← {p.str('pattern')}")
def b_grab(flow: Flow, p: Params):
    try:
        rx = re.compile(p.str("pattern"), re.I)
    except re.error as exc:
        raise ValueError(f"Bad pattern: {exc}") from exc
    found = 0
    for f in flow.files:
        flow.check_cancel()
        m = rx.search(flow.read_text(f))
        val = (m.group(1) if m and m.groups() else m.group(0)) if m else ""
        flow.row(f)[p.str("column")] = val.strip()
        found += bool(m)
    return f"found in {found} of {len(flow.files)}"


# ---------------------------------------------------------------- AI bricks (local Ollama, see core/aimode.py)
def _ai_modes():
    from .aimode import MODE_CHOICES
    return MODE_CHOICES


def _ai_setup(flow: Flow, mode: str) -> tuple[str, Any]:
    """(effective mode, LlmConfig).  AI off: 'ai' stops with a clear message, the combined modes use the Rules only."""
    from . import aimode
    cfg = flow.llm_cfg()
    mode = aimode.normalise(mode)
    if mode != aimode.RULES and not cfg.enabled:
        if mode == aimode.AI:
            raise ValueError("AI is switched off - turn it on in Settings > AI, or choose a mode with Rules.")
        flow.log("AI is switched off: the Rules are used instead.", "warn")
        return aimode.RULES, cfg
    return mode, cfg


_MODE_PARAM = Param("mode", "Method", "choice", "ai", [], help="Rules only • AI only • Rules first, AI if they find "
                    "nothing • AI first, Rules if it finds nothing.  Needs Settings > AI switched on.")


def _mode_param(default: str = "ai") -> Param:
    return Param("mode", _MODE_PARAM.label, "choice", default, _ai_modes(), help=_MODE_PARAM.help)


@brick("ai_read", "AI read the text", "read", "✨", "Reads every file with the local vision model (good for photos, "
       "handwriting and messy scans) so later bricks can use the text. Choose whether AI or Tesseract reads first.",
       [_mode_param("ai_rules")], summary=lambda p: p.str("mode").replace("_", " → ") or "ai")
def b_ai_read(flow: Flow, p: Params):
    from dataclasses import replace
    from .readers import read_document
    mode, cfg = _ai_setup(flow, p.str("mode") or "ai_rules")
    ocr_cfg = replace(flow.ocr_cfg(), ai_mode=mode, llm=cfg)
    n, empty = len(flow.files), 0
    for i, f in enumerate(flow.files):
        flow.check_cancel()
        flow.env.progress(i, n, f.name)
        if f in flow.virtual:
            continue
        info = read_document(f, ocr_cfg)
        if info.error:
            flow.log(f"{f.name}: {info.error}", "warn")
        flow.texts[str(f)] = info.text or ""
        empty += not (info.text or "").strip()
    return f"read {_plural(n)}" + (f", {empty} had no text" if empty else "")


@brick("ai_grab", "AI grab a value", "read", "✨", "Asks the AI a question about each file's text (e.g. 'passport number', "
       "'employer') and remembers the answer for the list. The Rules side is an optional regular expression.",
       [Param("column", "Name of the value", "str", "Value", required=True),
        Param("question", "What to find", "str", "", required=True, help="Plain words, e.g.  the candidate's current employer"),
        Param("pattern", "Rules: regular expression (optional)", "str", "",
              help="Used by the Rules methods. If it has a (group), the group is taken."),
        _mode_param("ai")],
       summary=lambda p: f"{p.str('column')} ← {p.str('question')}")
def b_ai_grab(flow: Flow, p: Params):
    from . import aimode, aitasks
    mode, cfg = _ai_setup(flow, p.str("mode") or "ai")
    rx = None
    if p.str("pattern"):
        try:
            rx = re.compile(p.str("pattern"), re.I)
        except re.error as exc:
            raise ValueError(f"Bad pattern: {exc}") from exc
    found, by_ai = 0, 0
    for i, f in enumerate(flow.files):
        flow.check_cancel()
        flow.env.progress(i, len(flow.files), f.name)
        text = flow.read_text(f)

        def rules(text=text) -> str:
            m = rx.search(text) if rx else None
            return ((m.group(1) if m.groups() else m.group(0)) if m else "").strip()

        out = aimode.run(mode, rules, lambda text=text, f=f: aitasks.answer_question(cfg, text, p.str("question"), f.name),
                         empty="")
        if out.error:
            flow.log(f"{f.name}: {out.error}", "warn")
        flow.row(f)[p.str("column")] = out.value or ""
        found += bool((out.value or "").strip())
        by_ai += out.from_ai
    return f"found in {found} of {len(flow.files)}" + (f" ({by_ai} by AI)" if by_ai else "")


@brick("ai_classify", "AI sort into categories", "read", "✨", "Decides which category each file belongs to and remembers it "
       "for the list (and for the {category} rename token). The Rules side is 'Category = word, word' lines.",
       [Param("column", "Name of the value", "str", "Category", required=True),
        Param("categories", "Categories (comma separated)", "str", "", required=True,
              help="e.g.  Invoice, Contract, CV, Passport"),
        Param("rules", "Rules: keywords per category (optional)", "text", "",
              help="One line per category:  Invoice = invoice, bill, amount due"),
        _mode_param("ai")],
       summary=lambda p: f"{p.str('column')} ∈ {p.str('categories')}")
def b_ai_classify(flow: Flow, p: Params):
    from . import aimode, aitasks
    mode, cfg = _ai_setup(flow, p.str("mode") or "ai")
    labels = p.words("categories")
    rule_map: dict[str, list[str]] = {}
    for line in str(p.get("rules") or "").splitlines():
        if "=" in line:
            cat, words = line.split("=", 1)
            rule_map[cat.strip()] = [w.strip().lower() for w in words.split(",") if w.strip()]
    done = 0
    for i, f in enumerate(flow.files):
        flow.check_cancel()
        flow.env.progress(i, len(flow.files), f.name)
        text = flow.read_text(f)

        def rules(text=text) -> str:
            low = text.lower()
            for cat, words in rule_map.items():
                if any(w in low for w in words):
                    return cat
            return ""

        out = aimode.run(mode, rules, lambda text=text, f=f: aitasks.classify_into(cfg, text, labels, f.name), empty="")
        if out.error:
            flow.log(f"{f.name}: {out.error}", "warn")
        flow.row(f)[p.str("column")] = out.value or ""
        done += bool(out.value)
    return f"{done} of {len(flow.files)} sorted"


@brick("ai_rename", "AI rename", "organise", "✨", "Gives each file a new name suggested by the AI from its content. "
       "The Rules side is a normal name pattern.  " + _TOKENS_HELP,
       [Param("instruction", "How should the name look?", "str", "document type - person's name", required=True,
              help="Plain words, e.g.  invoice number and company"),
        Param("pattern", "Rules: name pattern", "str", "{name}", help=_TOKENS_HELP),
        _mode_param("ai_rules")],
       side_effect=True, summary=lambda p: p.str("instruction"))
def b_ai_rename(flow: Flow, p: Params):
    from . import aimode, aitasks
    mode, cfg = _ai_setup(flow, p.str("mode") or "ai_rules")

    def stem_of(n: int, f: Path) -> str:
        def rules() -> str:
            return _clean_name(_expand(p.str("pattern") or "{name}", f, n, flow))

        def ask() -> str:
            return _clean_name(aitasks.suggest_filename(cfg, flow.read_text(f), p.str("instruction"), f.name))

        flow.env.progress(n - 1, len(flow.files), f.name)
        out = aimode.run(mode, rules, ask, empty="")
        if out.error:
            flow.log(f"{f.name}: {out.error}", "warn")
        return out.value or f.stem

    return _rename_all(flow, stem_of)


@brick("to_csv", "Add to a list (CSV)", "read", "📋", "Adds one row per file to a CSV list that Excel opens. Values from 'Grab' bricks become columns.",
       [Param("file", "CSV file", "append", "", required=True, help="Pick a new name to create it, or an existing .csv to add rows to it."),
        Param("details", "Include", "choice", "basic", [("basic", "Name, folder, size, date"), ("name", "Only the name"), ("text", "Basic + first 200 characters of text")])],
       side_effect=True, summary=lambda p: p.str("file") or "(choose a file)")
def b_to_csv(flow: Flow, p: Params):
    from .appendfile import append_records
    rows = []
    for f in flow.files:
        rec = {"name": f.name}
        if p.str("details") != "name":
            rec |= {"folder": str(f.parent), "size": human_size(_size(f)),
                    "modified": datetime.fromtimestamp(_mtime(f)).strftime("%Y-%m-%d %H:%M") if f.exists() else ""}
        if p.str("details") == "text":
            rec["text"] = re.sub(r"\s+", " ", flow.read_text(f)).strip()[:200]
        rec |= flow.rows.get(str(f), {})
        rows.append(rec)
    if flow.preview:
        flow.log(f"would add {_plural(len(rows), 'row')} to {Path(p.str('file')).name}")
        return f"{_plural(len(rows), 'row')} would be added (preview)"
    n = append_records(p.str("file"), rows)
    return f"{_plural(n, 'row')} added to {Path(p.str('file')).name}"


# ---------------------------------------------------------------- finish
@brick("notify", "Show a message", "finish", "🔔", "Pops up a message when the workflow reaches this brick.",
       [Param("text", "Message", "str", "Done: {count} file(s)", help="{count} = number of files")],
       summary=lambda p: p.str("text"))
def b_notify(flow: Flow, p: Params):
    msg = p.str("text").replace("{count}", str(len(flow.files)))
    if not flow.preview:
        flow.env.notify(msg)
    return msg


@brick("open_result", "Open the result", "finish", "📂", "Opens the folder with the new files (or the first file's folder).")
def b_open_result(flow: Flow, p: Params):
    target = flow.written[-1].parent if flow.written else (flow.files[0].parent if flow.files else None)
    if target is None:
        return "nothing to open"
    if not flow.preview:
        flow.env.open_path(target)
    return f"opens {target.name}"


# bricks that only look at names / do bookkeeping, so they still make sense after a preview rename or move
for _id in ("keep_types", "name_has", "sort", "stop_unless", "rename", "to_folder", "to_csv", "notify", "open_result"):
    BRICKS[_id].virtual_ok = True


# --------------------------------------------------------------------------- starter workflows
def _t(name: str, description: str, *steps: tuple) -> Workflow:
    return Workflow(name, [Step(b, dict(pr)) for b, pr in steps], description)


TEMPLATES: list[Workflow] = [
    _t("Photos → one PDF", "Choose photos or scans; get a single PDF in the right order.",
       ("given", {}), ("keep_types", {"types": "jpg, jpeg, png, tif, tiff, pdf"}), ("sort", {"by": "name"}),
       ("merge_pdf", {"name": "Combined", "numbers": "Page {n} of {total}"}), ("open_result", {})),
    _t("Tidy a messy folder", "Pick a folder; remove exact duplicates and sort what is left into folders by type.",
       ("folder", {"folder": "", "recursive": False}), ("no_dupes", {}), ("to_folder", {"dest": "", "action": "copy", "by": "type"})),
    _t("Find files that mention…", "Reads the files (OCR for scans), keeps those with your words and lists them in a CSV.",
       ("given", {}), ("text_has", {"words": "", "match": "any"}), ("to_csv", {"file": "", "details": "basic"})),
    _t("Shrink big PDFs", "Keeps PDFs over 2 MB, compresses them to about 1 MB and puts the copies in a folder.",
       ("given", {}), ("keep_types", {"types": "pdf"}), ("size", {"min_mb": 2}), ("compress_pdf", {"target_mb": 1}),
       ("to_folder", {"dest": "", "action": "copy"})),
    _t("Zip files in order", "Sorts the files by name and packs them into one zip.",
       ("given", {}), ("sort", {"by": "name"}), ("zip", {"name": "Files"})),
]
