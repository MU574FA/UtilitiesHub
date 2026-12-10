"""Internal dialog and package/AI helpers for `utilshub.tools.docpacker`."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
import uuid

import tkinter as tk
from tkinter import ttk

from ..core import aidocs
from ..core.aitasks import FieldAsk
from ..core.docpack_util import custom_keys
from ..core.fileops import resolve_target
from ..core.mrz import looks_like_passport
from ..core.nationality import detect_nationality_from_documents
from ..core.pdfops import AssembleOptions, PageSpec, assemble, materialize_organized_pages
from ..core.settings import temp_dir
from ..core.templates import render, render_folder, tidy_filename
from ..core.textutil import format_page_ranges, parse_page_ranges
from ..ui.page_organizer import ORGANIZER_PICK_EXTS, PageOrganizerDialog

if TYPE_CHECKING:
    from .docpacker import DocPacker


def _dp():
    from . import docpacker as dp_mod

    return dp_mod


# --------------------------------------------------------------------------- folder processing & clear
def run_process_folder(tool: DocPacker) -> None:
    """Load and recognise all supported documents (and WhatsApp ZIPs) from the configured Input folder."""
    dp = _dp()
    folder_str = str(tool.get("input_folder") or "").strip()
    if not folder_str or not Path(folder_str).is_dir():
        if not dp.confirm(tool.frame, "No existing input folder is set yet.\n\nChoose an input folder now?"):
            return
        chosen = dp.filedialog.askdirectory(title="Choose Doc Packer input folder", initialdir=tool.input_dir())
        if not chosen:
            return
        tool.put("input_folder", chosen)
        folder_str = chosen
    folder = Path(folder_str)
    supported = set(dp.supported_extensions())
    it = folder.rglob("*") if tool.get("recursive") else folder.glob("*")
    docs: list[str] = []
    zips: list[str] = []
    for f in sorted(it):
        if not f.is_file() or f.name.startswith(("~$", ".")):
            continue
        suf = f.suffix.lower()
        if suf == ".zip":
            zips.append(str(f))
        elif suf in supported:
            docs.append(str(f))
    if not docs and not zips:
        dp.info_box(tool.frame, f"No supported documents found in “{folder.name}”.")
        return
    fresh_docs = [f for f in docs if f not in tool.entries and f not in tool._loaded_sources]
    if not fresh_docs and not zips:
        tool.app.notify(f"All files in {folder.name} are already loaded.", "info")
        return
    tool.log(f"Processing input folder: {folder}", "info")
    tool.add_paths([str(folder), *zips], organize=None)


def run_clear(tool: DocPacker) -> None:
    dp = _dp()
    files, skipped = tool._files_to_delete()
    has_fields = any(
        v.get().strip()
        for v in (tool.name_var, tool.nat_var, tool.join_var, tool.phone_var, *tool.custom_vars.values())
    )
    if not (tool.entries or files or has_fields):
        return
    msg = "Clear the list and all the boxes?"
    if files:
        try:
            import send2trash  # noqa: F401
            how = "moved to the Recycle Bin"
        except ImportError:
            how = "DELETED FOR GOOD (cannot be undone - install 'send2trash' to use the Recycle Bin instead)"
        folders = "\n".join(f"   • {d}" for d, _ in tool._import_dirs.items() if not tool._unsafe_folder(Path(d)))
        msg += (
            f"\n\n{len(files)} file(s) in the folder(s) the documents came from will be {how}:\n{folders}\n\n"
            "This includes files that were not added to the list."
        )
    if skipped:
        msg += "\n\nNot touched (too important to wipe): " + ", ".join(skipped)
    if not dp.confirm(tool.frame, msg):
        return
    tool.viewer.clear()                                         # let go of the files before deleting them
    renderer = getattr(tool.app, "renderer", None)
    if renderer is not None:
        try:
            renderer.clear()
        except (OSError, RuntimeError, tk.TclError):
            dp._log.debug("ignored renderer clear error", exc_info=True)
    tool.entries.clear()
    tool.table.clear()
    tool.checks.delete(*tool.checks.get_children())
    tool._reset_fields()
    tool._wa_sources.clear()
    tool._wa_split.clear()
    tool._wa_cleanup()
    tool._stage_cleanup()
    tool._loaded_sources.clear()
    tool._force_split_paths.clear()
    tool._import_dirs.clear()
    tool.last_output = ""
    tool._refresh_summary()
    failed, trashed = [], 0
    for f in files:
        try:
            trashed += tool._recycle(f)
        except OSError as exc:
            failed.append(f"{f.name} ({exc})")
    if files:
        tool.log(f"Cleared: {len(files) - len(failed)} file(s) removed from the imported folder(s)", "info")
    if failed:
        dp.error(
            tool.frame,
            f"{len(failed)} file(s) could not be deleted (open in another program?):\n"
            + "\n".join(failed[:8])
            + (" …" if len(failed) > 8 else ""),
        )


# --------------------------------------------------------------------------- AI cover autofill
def run_autofill_cover(tool: DocPacker, auto: bool = False) -> None:
    """Fill EMPTY cover boxes from the documents (name, custom fields)."""
    dp = _dp()
    ai = tool.ai_ctx()
    mode = ai.mode("cover")
    if not ai.enabled or mode == "rules":
        if not auto:
            dp.info_box(
                tool.frame,
                "AI filling is off. Turn on Settings > AI and set 'Cover-page values' to "
                "something other than 'Rules only'.",
            )
        return
    docs = []
    for e in tool.entries.values():
        if e.info is None or e.info.error or e.dtype == dp.EXCLUDED or e.is_part or not e.info.text.strip():
            continue
        t = tool._type(e.dtype)
        docs.append((t.name if t else e.name, e.info.text, bool(looks_like_passport(e.info.text))))
    if not docs:
        if not auto:
            dp.info_box(tool.frame, "Add the person's documents first.")
        return
    asks: list[FieldAsk] = []
    if not tool.name_var.get().strip():
        asks.append(FieldAsk("name", "Full name of the applicant (the person the documents are about)"))
    nat_var = getattr(tool, "nat_var", None)
    if nat_var is not None and not nat_var.get().strip():
        asks.append(FieldAsk("nationality", "Nationality of the applicant (canonical demonym, e.g. Indian, Pakistani)"))
    for label, key in custom_keys(tool._custom_labels()).items():
        var = tool.custom_vars.get(label)
        if var is not None and not var.get().strip():
            asks.append(FieldAsk(key, label))
    if not asks:
        if not auto:
            dp.info_box(tool.frame, "All cover boxes already have a value - nothing to fill.")
        return
    nat_det = detect_nationality_from_documents(
        docs,
        name=tool.name_var.get().strip(),
        passport_no=tool._passport_no_hint(),
        sheet_sources=tool.candidate_sheet_sources(),
    )
    rules_values = {
        "name": tool._folder_name_guess(next(iter(tool.entries), "")),
        "nationality": nat_det["nationality"],
    }
    require = tool.settings.get_bool("ai.require_grounding", True)
    pairs = [(n, t) for n, t, _pp in sorted(docs, key=lambda d: not d[2])]    # passports first

    def work(_job):
        return aidocs.fill_cover(ai, pairs, asks, rules_values, require)

    tool.status_var.set("✨ The AI is reading the documents to fill the cover boxes…")
    tool.app.jobs.submit(
        work,
        "AI: filling the cover form",
        tool=tool.id,
        on_done=lambda r: apply_cover_filled(tool, r, auto),
        on_error=lambda m: tool.log(f"AI fill failed: {m}", "error"),
        serial_key="docpacker.ai",
    )


def apply_cover_filled(tool: DocPacker, res, auto: bool) -> None:
    dp = _dp()
    for err in res.errors:
        tool.log(err, "warn")
    filled = []
    for key, value in res.values.items():
        var = tool._var_for(key)
        if var is None or var.get().strip():                           # typed meanwhile: yours wins
            continue
        if res.sources.get(key) == "ai":
            tool.ai_filled[key] = value
        var.set(value)
        filled.append(key)
        tool.log(f"{key} filled by {'the AI' if res.sources.get(key) == 'ai' else 'the rules'}: {value}", "info")
    tool._ai_note()
    tool._refresh_summary()
    if not filled and not auto:
        dp.info_box(tool.frame, "Nothing could be filled: the documents do not show these values clearly enough.")


# --------------------------------------------------------------------------- Page Organizer (PDF Desk crossover)
def open_page_organizer(
    tool: DocPacker,
    paths: list[str] | None = None,
    *,
    passthrough: list[str] | None = None,
    presets: dict[str, str | None] | None = None,
    import_roots: list[str] | None = None,
) -> None:
    dp = _dp()
    dlg = getattr(tool, "_organizer_dialog", None)
    if dlg is not None and getattr(dlg, "top", None) is not None and dlg.top.winfo_exists():
        if paths:
            dlg.add_paths(paths)
        for p in passthrough or []:
            if p not in dlg.passthrough_files:
                dlg.passthrough_files.append(p)
        if presets:
            dlg._dp_presets.update(presets)
        if import_roots:
            for r in import_roots:
                if r not in dlg._dp_import_roots:
                    dlg._dp_import_roots.append(r)
        dlg.lift()
        return

    replace_existing = False
    initial_specs: list[PageSpec] | None = None
    initial_sources: dict[str, int] = {}
    passthrough_list = list(passthrough or [])

    if paths is None and tool.entries:
        replace_existing = True
        visual_exts = set(ORGANIZER_PICK_EXTS)
        specs: list[PageSpec] = []
        ids = list(tool.table.tree.get_children()) if hasattr(tool, "table") else list(tool.entries.keys())
        for iid in ids:
            e = tool.entries.get(iid)
            if e is None or e.busy or (e.info is not None and e.info.error):
                continue
            if Path(e.path).suffix.lower() not in visual_exts:
                if e.path not in passthrough_list:
                    passthrough_list.append(e.path)
                continue
            try:
                total = max(1, tool.app.renderer.page_count(e.path))
            except Exception:
                if e.path not in passthrough_list:
                    passthrough_list.append(e.path)
                continue
            initial_sources[e.path] = total
            kept = e.pages if e.pages is not None else list(range(total))
            fix = e.info.fix if e.info and e.info.kind == "image" else None
            stem = Path(e.path).stem
            for p in kept:
                specs.append(
                    PageSpec(
                        e.path,
                        p,
                        e.rot.get(p, 0),
                        dict(fix) if fix else None,
                        label=f"{stem[:18]} p.{p + 1}" if total > 1 else stem[:24],
                    )
                )
        if specs:
            initial_specs = specs

    accumulated_roots = list(import_roots if import_roots is not None else (paths or []))
    accumulated_presets = dict(presets or {})

    def on_continue(
        specs: list[PageSpec],
        sources: dict[str, int],
        mode: str,
        extra_passthrough: list[str],
        merge_dirs: list[str],
    ) -> None:
        tool._stage_dirs.update(merge_dirs)
        all_sources = list(dict.fromkeys(list(sources.keys()) + (paths or [])))
        stage_dir = Path(temp_dir()) / "docpacker_stage" / uuid.uuid4().hex[:8]
        tool._stage_dirs.add(str(stage_dir))
        first_src = (paths[0] if paths else "") or (specs[0].path if specs else "")
        combined_name = (
            tool.name_var.get().strip()
            or (tool._folder_name_guess(first_src) if first_src else "")
            or (f"{Path(specs[0].path).stem} - combined" if specs else "combined_documents")
        )
        opts = AssembleOptions(
            page_size=tool.get("page_size"),
            bookmarks=tool.get("bookmarks"),
            libreoffice_cmd=tool.settings.get("ocr.libreoffice_cmd"),
            dedupe_pieces=False,
        )
        active_dlg = tool._organizer_dialog
        if active_dlg is not None and active_dlg.top.winfo_exists():
            try:
                active_dlg.continue_btn.configure(state="disabled")
            except tk.TclError:
                pass

        def work(job):
            return materialize_organized_pages(
                specs,
                sources,
                stage_dir,
                mode=mode,
                combined_name=combined_name,
                opts=opts,
                progress=lambda n, t, name: job.progress(n, t, name),
            )

        def done(staged_paths: list[str]) -> None:
            if active_dlg is not None:
                active_dlg.close(cleanup_merges=False)
            if tool._organizer_dialog is active_dlg:
                tool._organizer_dialog = None
            if replace_existing:
                tool.viewer.clear()
                tool.entries.clear()
                tool.table.clear()
                tool.checks.delete(*tool.checks.get_children())
                tool._loaded_sources.clear()
                tool._force_split_paths.clear()
                tool._refresh_summary()
            final_paths = list(staged_paths) + list(extra_passthrough)
            if final_paths:
                roots = list(active_dlg._dp_import_roots) if active_dlg is not None else accumulated_roots
                p_map = dict(active_dlg._dp_presets) if active_dlg is not None else accumulated_presets
                tool._ingest_files(
                    final_paths,
                    presets=p_map,
                    import_roots=[] if replace_existing else roots,
                    force_auto_split=(mode == "combined_split"),
                    name_hint_path=first_src,
                    loaded_sources=all_sources,
                )

        def fail(msg: str) -> None:
            if active_dlg is not None and active_dlg.top.winfo_exists():
                try:
                    active_dlg.continue_btn.configure(state="normal")
                except tk.TclError:
                    pass
                dp.error(active_dlg.top, f"Could not prepare pages:\n{msg}")
            else:
                dp.error(tool.frame, f"Could not prepare pages:\n{msg}")

        tool.app.jobs.submit(
            work,
            "Preparing organized pages",
            tool=tool.id,
            on_done=done,
            on_error=fail,
            serial_key="docpacker.organize",
        )

    def on_skip() -> None:
        active_dlg = tool._organizer_dialog
        tool._organizer_dialog = None
        raw_files = list(paths or []) + list(passthrough or [])
        if raw_files:
            roots = list(active_dlg._dp_import_roots) if active_dlg is not None else accumulated_roots
            p_map = dict(active_dlg._dp_presets) if active_dlg is not None else accumulated_presets
            tool._ingest_files(raw_files, presets=p_map, import_roots=roots)

    def on_cancel() -> None:
        tool._organizer_dialog = None

    dlg = PageOrganizerDialog(
        tool.frame,
        tool.app,
        initial_paths=paths,
        initial_specs=initial_specs,
        initial_sources=initial_sources,
        passthrough_files=passthrough_list,
        initial_mode=str(tool.get("organizer_mode") or "separate"),
        pre_organize=bool(tool.get("pre_organize")),
        on_toggle_pre_organize=lambda v: tool.put("pre_organize", bool(v)),
        on_mode_change=lambda m: tool.put("organizer_mode", m),
        on_continue=on_continue,
        on_skip=on_skip if paths else None,
        on_cancel=on_cancel,
        show_skip=bool(paths),
        initial_dir=tool.input_dir(),
    )
    dlg._dp_import_roots = accumulated_roots
    dlg._dp_presets = accumulated_presets
    tool._organizer_dialog = dlg


def receive_pages_from_pdf_desk(tool: DocPacker, specs: list[PageSpec], sources: dict[str, int]) -> None:
    dp = _dp()
    if not specs:
        return
    mode = str(tool.get("organizer_mode") or "separate")
    stage_dir = Path(temp_dir()) / "docpacker_stage" / uuid.uuid4().hex[:8]
    tool._stage_dirs.add(str(stage_dir))
    first_src = specs[0].path
    combined_name = (
        tool.name_var.get().strip()
        or tool._folder_name_guess(first_src)
        or f"{Path(first_src).stem} - combined"
    )
    opts = AssembleOptions(
        page_size=tool.get("page_size"),
        bookmarks=tool.get("bookmarks"),
        libreoffice_cmd=tool.settings.get("ocr.libreoffice_cmd"),
        dedupe_pieces=False,
    )

    def work(job):
        return materialize_organized_pages(
            specs,
            sources,
            stage_dir,
            mode=mode,
            combined_name=combined_name,
            opts=opts,
            progress=lambda n, t, name: job.progress(n, t, name),
        )

    def done(staged_paths: list[str]) -> None:
        if staged_paths:
            tool._ingest_files(
                staged_paths,
                import_roots=[],
                force_auto_split=(mode == "combined_split"),
                name_hint_path=first_src,
                loaded_sources=[],
            )
            tool.app.notify(f"Sent {len(specs)} page(s) from PDF Desk to Doc Packer", "ok")

    tool.app.jobs.submit(
        work,
        "Sending pages from PDF Desk to Doc Packer",
        tool=tool.id,
        on_done=done,
        on_error=lambda m: dp.error(tool.frame, f"Could not import pages from PDF Desk:\n{m}"),
        serial_key="docpacker.organize",
    )


# --------------------------------------------------------------------------- page editor & split dialogs
def run_edit_pages(tool: DocPacker, iid: str | None = None) -> None:
    dp = _dp()
    ids = tool.table.selection()
    iid = iid or (ids[0] if ids else "")
    e = tool.entries.get(iid)
    if e is None or e.busy:
        return
    try:
        total = tool.app.renderer.page_count(e.path)
    except (OSError, ValueError, RuntimeError) as exc:
        dp.error(tool.frame, f"Cannot open the pages: {exc}")
        return
    top, body = dp.modal(tool.frame, f"Pages of {e.name}", 860, 600)
    ttk.Label(
        body,
        text="Click to select, drag to reorder, ⟳ rotate, 🗑 remove a page from the package.",
        style="Muted.TLabel",
    ).pack(anchor="w")
    grid = dp.ThumbGrid(body, tool.app)
    grid.pack(fill="both", expand=True, pady=6)
    kept = e.pages if e.pages is not None else list(range(total))
    fix = e.info.fix if e.info and e.info.kind == "image" else None
    grid.set_items([dp.ThumbItem(e.path, p, e.rot.get(p, 0), fix, label=f"page {p + 1}") for p in kept])

    def apply() -> None:
        order = [it.page for it in grid.items]
        e.pages = None if order == list(range(total)) else order
        e.rot = {it.page: it.rotation for it in grid.items if it.rotation}
        top.destroy()
        tool._refresh_row(e)
        if tool.table.selection() and tool.table.selection()[0] == e.key:
            tool._selected([e.key])

    row = ttk.Frame(body)
    row.pack(fill="x")
    ttk.Button(
        row,
        text="Reset",
        command=lambda: grid.set_items([dp.ThumbItem(e.path, p, 0, fix, label=f"page {p + 1}") for p in range(total)]),
    ).pack(side="left")
    ttk.Button(row, text="Apply", style="Accent.TButton", command=apply).pack(side="right")
    ttk.Button(row, text="Cancel", command=top.destroy).pack(side="right", padx=6)


def open_split_dialog(tool: DocPacker, iid: str) -> None:
    dp = _dp()
    sel = tool.entries.get(iid)
    root = tool.entries.get(sel.path) if sel else None
    if root is None or root.busy or root.info is None or root.info.error:
        dp.info_box(tool.frame, "Select a file that was read successfully.")
        return
    base = root.full or root.info
    total = base.pages or len(base.page_texts) or 1
    thr = tool.settings.get_int("match.fuzzy_threshold", 80) / 100
    auto_lbl, skip_lbl = "(recognise automatically)", "(exclude from the package)"
    by_name = {t.name: t.id for t in tool._types}
    names = list(by_name) + [auto_lbl, skip_lbl]

    def label_of(tid: str | None) -> str:
        t = tool._type(tid or "")
        return t.name if t else skip_lbl if tid == dp.EXCLUDED else auto_lbl

    top, body = dp.modal(tool.frame, f"One file, several documents - {root.name}", 660, 460)
    ttk.Label(
        body,
        wraplength=620,
        style="Muted.TLabel",
        text=(
            f"This file has {total} page(s). Add one row per document: its type and its pages (e.g. 1-2, 5). "
            "Pages left out of every row are not put in the package."
        ),
    ).pack(anchor="w")
    host = ttk.Frame(body)
    host.pack(fill="both", expand=True, pady=8)
    rows: list[tuple[tk.StringVar, tk.StringVar, ttk.Frame]] = []

    def add_row(type_label: str = auto_lbl, pages: str = "") -> None:
        fr = ttk.Frame(host)
        fr.pack(fill="x", pady=2)
        tv, pv = tk.StringVar(value=type_label), tk.StringVar(value=pages)
        ttk.Combobox(fr, textvariable=tv, values=names, state="readonly", width=34).pack(side="left")
        ttk.Label(fr, text="pages").pack(side="left", padx=(10, 4))
        ttk.Entry(fr, textvariable=pv, width=16).pack(side="left")
        item = (tv, pv, fr)
        ttk.Button(
            fr,
            text="✕",
            width=3,
            style="Tiny.TButton",
            command=lambda: (rows.remove(item), fr.destroy()),
        ).pack(side="left", padx=6)
        rows.append(item)

    def fill(groups: list[tuple[str | None, list[int]]]) -> None:
        for _tv, _pv, fr in rows:
            fr.destroy()
        rows.clear()
        for tid, pages in groups:
            add_row(label_of(tid), format_page_ranges(pages))

    def current() -> list[tuple[str | None, list[int]]]:
        parts = [x for x in tool.entries.values() if x.path == root.path and x.pages is not None]
        if root.full is not None:
            return [(x.dtype, x.pages or []) for x in parts]
        return [(root.dtype, list(range(total)))]

    def show_suggestion(groups) -> None:
        if not top.winfo_exists():
            return
        if groups:
            fill(groups)
        else:
            dp.info_box(top, "The pages all look like one document. Add the rows yourself.")

    def suggest() -> None:
        ai = tool.ai_ctx()
        if ai.mode("doctype") == "rules":
            show_suggestion(dp.detect_groups(tool._types, base, thr))
            return
        types_now = list(tool._types)
        tool.app.jobs.submit(
            lambda _job: dp.detect_groups(types_now, base, thr, ai, blocking=True),
            "AI: looking at the pages",
            tool=tool.id,
            on_done=show_suggestion,
            on_error=lambda m: tool.log(f"Suggestion failed: {m}", "error"),
            serial_key="docpacker.ai",
        )

    def free_pages() -> str:
        used: set[int] = set()
        for _tv, pv, _fr in rows:
            try:
                used |= set(parse_page_ranges(pv.get(), total))
            except ValueError:
                pass
        return format_page_ranges([p for p in range(total) if p not in used])

    def apply() -> None:
        groups: list[tuple[str | None, list[int]]] = []
        for tv, pv, _fr in rows:
            text = pv.get().strip()
            if not text:
                continue
            try:
                pages = parse_page_ranges(text, total)
            except ValueError as exc:
                dp.error(top, str(exc))
                return
            if not pages:
                dp.error(top, f"'{text}' has no page in this file ({total} pages).")
                return
            lab = tv.get()
            groups.append((dp.EXCLUDED if lab == skip_lbl else by_name.get(lab), pages))
        if not groups:
            dp.error(top, "Give at least one document its pages.")
            return
        top.destroy()
        if len(groups) == 1 and sorted(groups[0][1]) == list(range(total)):  # not a split after all
            tool.unsplit(root.path)
            tool.assign([root.key], groups[0][0] or dp.UNASSIGNED)
        else:
            tool.split_entry(root, groups)
            tool.recheck()

    fill(current())
    bar = ttk.Frame(body)
    bar.pack(fill="x")
    ttk.Button(bar, text="Add document", command=lambda: add_row(auto_lbl, free_pages())).pack(side="left")
    ttk.Button(bar, text="Suggest from page contents", command=suggest).pack(side="left", padx=6)
    ttk.Button(bar, text="Apply", style="Accent.TButton", command=apply).pack(side="right")
    ttk.Button(bar, text="Cancel", command=top.destroy).pack(side="right", padx=6)


# --------------------------------------------------------------------------- package build & report
def _confirm_package_build(tool: DocPacker, pairs: list) -> bool:
    dp = _dp()
    issues = []
    if tool._missing():
        issues.append("missing: " + ", ".join(t.name for t in tool._missing()))
    if tool._problems():
        issues.append(f"{tool._problems()} file(s) failed their checks")
    if issues and not dp.confirm(tool.frame, "The package has problems (" + "; ".join(issues) + ").\n\nBuild it anyway?"):
        return False
    if tool.get("ai_confirm_build"):
        ai_docs = [e.name for e, _p in pairs if e.auto and e.src == "ai"]
        if ai_docs or tool.ai_filled:
            lines = []
            if ai_docs:
                lines.append(
                    f"{len(ai_docs)} document(s) were recognised by the AI (marked ✨): "
                    + ", ".join(ai_docs[:6])
                    + (" …" if len(ai_docs) > 6 else "")
                )
            if tool.ai_filled:
                lines.append("Values filled by the AI: " + ", ".join(f"{k} = {v}" for k, v in tool.ai_filled.items()))
            prompt = (
                "\n\n".join(lines)
                + "\n\nHave you checked them? (Assign a type by hand or edit "
                "a box to confirm it yourself.)\n\nBuild the package now?"
            )
            if not dp.confirm(tool.frame, prompt):
                return False
    return True


def _resolve_package_output(tool: DocPacker, pairs: list, vals: dict[str, str]) -> tuple[Path, Path, Path]:
    base = Path(tool.get("output_folder") or Path(pairs[0][0].path).parent)
    folder = base / render_folder(tool.get("output_subfolder") or "", {**vals, "name": vals["name"] or "package"})
    out = folder / f"{tool._package_name(vals)}.pdf"
    if out.exists():
        n = 2
        while (folder / f"{out.stem} ({n}).pdf").exists():
            n += 1
        out = folder / f"{out.stem} ({n}).pdf"
    return base, folder, out


def run_build_package(tool: DocPacker) -> None:
    dp = _dp()
    pairs = tool.ordered_pieces()
    if not pairs:
        dp.info_box(tool.frame, "There is nothing to put in the package yet.")
        return
    if not _confirm_package_build(tool, pairs):
        return

    vals = tool.values()
    base, folder, out = _resolve_package_output(tool, pairs, vals)
    opts = AssembleOptions(
        page_size=tool.get("page_size"),
        bookmarks=tool.get("bookmarks"),
        page_numbers=tool.get("page_numbers"),
        watermark=tool.get("watermark"),
        cover_pages=1 if tool.get("cover") else 0,
        metadata={"title": tool._package_name(vals), "author": vals["name"], "creator": "Utils Hub"},
        libreoffice_cmd=tool.settings.get("ocr.libreoffice_cmd"),
    )
    pieces = [p for _e, p in pairs]
    names = [e for e, _p in pairs]
    level, target = tool.get("compression"), int(tool.get("max_mb") * 1024 * 1024)
    report = tool.report_text()
    missing = [t.name for t in tool._missing()]
    rows = [(tool._type(e.dtype).name if tool._type(e.dtype) else e.name, e.worst()) for e in names]
    write_report = tool.get("write_report")
    cover_vals = {**vals, "name": vals["name"] or "unnamed", "count": str(len(rows))}
    cover_cfg = dict(
        title=tool.get("cover_title"),
        lines=list(tool.get("cover_lines") or []),
        checklist=tool.get("cover_checklist"),
        refs=tool.get("cover_page_refs"),
        missing=tool.get("cover_missing"),
    )
    parts_tpl, parts_name = tool.get("parts_folder") or "", tool.get("parts_name") or "{doctype}"
    part_jobs = [(i, rows[i][0], Path(e.path).stem, p) for i, (e, p) in enumerate(pairs)] if parts_tpl else []
    record = {
        **vals,
        "documents": "; ".join(r[0] for r in rows),
        "missing": "; ".join(missing),
        "failed_files": tool._problems(),
    }

    def cover(doc, starts) -> None:
        if not opts.cover_pages or not len(doc):
            return
        dp.draw_cover(doc[0], cover_vals, cover_cfg, rows, starts, missing)

    def work(job):
        folder.mkdir(parents=True, exist_ok=True)
        res = assemble(pieces, out, opts, before_save=cover, progress=lambda n, t, name: job.progress(n, t, name))
        if level or target:
            res.size = dp.compress_at_least(res.path, level, target)
        if write_report:
            Path(str(out)[:-4] + "_report.txt").write_text(report, encoding="utf-8")
        if part_jobs:
            pdir = base / render_folder(parts_tpl, {**vals, "name": vals["name"] or "package"})
            single = AssembleOptions(page_size=opts.page_size, bookmarks=False, libreoffice_cmd=opts.libreoffice_cmd)
            for i, doctype, stem, piece in part_jobs:
                fname = tidy_filename(render(parts_name, {**vals, "doctype": doctype, "file": stem, "n": str(i + 1)}))
                dest = resolve_target(pdir, fname or doctype, ".pdf", "number")
                pdir.mkdir(parents=True, exist_ok=True)
                assemble([piece], dest, single)
        return res

    tool.app.jobs.submit(
        work,
        "Building package",
        tool=tool.id,
        on_done=lambda res: tool._built(res, record),
        on_error=lambda m: dp.error(tool.frame, f"Could not build the package:\n{m}"),
        serial_key="docpacker.build",
    )


def show_report_dialog(tool: DocPacker) -> None:
    dp = _dp()
    top, body = dp.modal(tool.frame, "Package report", 720, 560)
    txt = tk.Text(body, wrap="word")
    tool.app.theme.style_text(txt)
    txt.insert("1.0", tool.report_text())
    txt.configure(state="disabled")
    txt.pack(fill="both", expand=True)
    ttk.Button(
        body,
        text="Copy",
        command=lambda: (top.clipboard_clear(), top.clipboard_append(tool.report_text())),
    ).pack(anchor="e", pady=6)
