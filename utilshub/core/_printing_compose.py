"""PDF page-selection, sorting, sheet estimation, and WYSIWYG print composition helpers."""
from __future__ import annotations

import html
import io
import logging
import math
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PIL import Image, ImageOps

from . import arabic
from ._pdf_backend import FITZ_LOCK, fitz
from .imaging import IMAGE_EXTS
from .office import OFFICE_EXTS, OfficeError, docx_fallback_pdf, to_pdf_cached
from .settings import data_dir, temp_dir

if TYPE_CHECKING:
    from .printing import ComposedPrint, PrintItem, PrintSettings

_log = logging.getLogger(__name__)


def parse_page_range(spec: str, total: int) -> list[int]:
    """Parse 1-based page range string ('1-3, 5, 7-') into deduplicated 0-based page indices."""
    if total <= 0:
        return []
    spec = (spec or "").strip()
    if not spec:
        return list(range(total))
    seen: set[int] = set()
    out: list[int] = []
    for part in re.split(r"[,\s;]+", spec):
        if not part:
            continue
        if "-" in part:
            a_s, _, b_s = part.partition("-")
            try:
                start = int(a_s) if a_s.strip() else 1
                end = int(b_s) if b_s.strip() else total
            except ValueError:
                continue
            step = 1 if start <= end else -1
            for n in range(start, end + step, step):
                idx = n - 1
                if 0 <= idx < total and idx not in seen:
                    seen.add(idx)
                    out.append(idx)
        else:
            try:
                idx = int(part) - 1
            except ValueError:
                continue
            if 0 <= idx < total and idx not in seen:
                seen.add(idx)
                out.append(idx)
    return out


def select_page_indices(
    total: int,
    scope: str = "all",
    range_str: str = "",
    subset: str = "all",
    reverse: bool = False,
) -> list[int]:
    """Select 0-based page indices given scope ('all'|'first'|'range'), subset ('all'|'odd'|'even') and reverse."""
    if total <= 0:
        return []
    if scope == "first":
        indices = [0]
    elif scope == "range" and (range_str or "").strip():
        indices = parse_page_range(range_str, total)
    else:
        indices = list(range(total))
    if subset == "odd":
        indices = [i for i in indices if (i + 1) % 2 == 1]
    elif subset == "even":
        indices = [i for i in indices if (i + 1) % 2 == 0]
    if reverse:
        indices = list(reversed(indices))
    return indices


def sort_print_items(items: list["PrintItem"], order: str) -> list["PrintItem"]:
    """Return a sorted copy of `items` ('keep'|'name'|'file'|'type')."""
    if order == "name":
        return sorted(items, key=lambda it: (it.label.casefold(), it.path.name.casefold()))
    if order == "file":
        return sorted(items, key=lambda it: it.path.name.casefold())
    if order == "type":
        def rank(p: Path) -> tuple[int, str, str]:
            ext = p.suffix.lower()
            grp = 0 if ext == ".pdf" else 1 if ext in IMAGE_EXTS else 2 if ext in OFFICE_EXTS else 3
            return (grp, ext, p.name.casefold())
        return sorted(items, key=lambda it: rank(it.path))
    return list(items)


def count_file_pages(path: Path, libreoffice_cmd: str = "") -> int | None:
    """Fast page count for PDF, images, text, or cached Office documents."""
    from .printing import TEXT_EXTS

    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            with FITZ_LOCK, fitz.open(path) as doc:
                return len(doc)
        if ext in IMAGE_EXTS:
            with Image.open(path) as im:
                return max(1, int(getattr(im, "n_frames", 1)))
        if ext in TEXT_EXTS:
            lines = len(path.read_text(encoding="utf-8", errors="replace").splitlines())
            return max(1, math.ceil(max(1, lines) / 48))
        if ext in OFFICE_EXTS:
            pdf = to_pdf_cached(path, data_dir() / "cache", libreoffice_cmd)
            with FITZ_LOCK, fitz.open(pdf) as doc:
                return len(doc)
    except (OSError, RuntimeError, ValueError, OfficeError):
        _log.debug("Failed counting pages for %s", path, exc_info=True)
        return None
    return None


def _item_effective_indices(it: "PrintItem", settings: "PrintSettings", total: int) -> list[int]:
    if (it.page_range or "").strip():
        return select_page_indices(total, "range", it.page_range, settings.page_subset, settings.reverse_order)
    return select_page_indices(
        total, settings.page_scope, settings.page_range, settings.page_subset, settings.reverse_order
    )


def estimate_sheets(items: list["PrintItem"], settings: "PrintSettings") -> tuple[int, int]:
    """Estimate (logical_pages_in_one_copy_pass, total_physical_sheets) for enabled items."""
    enabled = [it for it in items if it.enabled]
    if not enabled:
        return (0, 0)
    nup = max(1, int(settings.nup or 1))
    global_copies = max(1, int(settings.copies or 1))
    total_logical = 0
    total_faces = 0
    last_label = object()

    for it in enabled:
        pages_guess = it.page_count if (it.page_count is not None and it.page_count > 0) else 1
        sel = _item_effective_indices(it, settings, pages_guess)
        item_pages = len(sel)
        item_copies = max(1, int(it.copies)) if it.copies > 0 else 1

        sep_faces = 0
        if settings.separator == "per_file":
            sep_faces = 1
        elif settings.separator == "per_name" and it.label != last_label:
            sep_faces = 1
        last_label = it.label

        faces_one = sep_faces + math.ceil(item_pages / nup)
        total_logical += item_pages * item_copies
        total_faces += faces_one * item_copies

    if settings.duplex in ("long", "short"):
        sheets_per_pass = math.ceil(total_faces / 2)
    else:
        sheets_per_pass = total_faces
    return (total_logical * global_copies, sheets_per_pass * global_copies)


def _paper_points(paper_size: str) -> tuple[float, float]:
    key = (paper_size or "a4").strip().lower()
    if key == "default" or key not in ("a4", "letter", "legal", "a5"):
        key = "a4"
    w, h = fitz.paper_size(key)
    return (float(w), float(h))


def _text_to_pdf_doc(path: Path, paper_pts: tuple[float, float]) -> "fitz.Document":
    raw = path.read_text(encoding="utf-8", errors="replace")
    paras = []
    for line in raw.splitlines():
        esc = html.escape(line) if line.strip() else "&nbsp;"
        paras.append(f"<p dir='auto' style='margin:0 0 3pt 0'>{esc}</p>")
    if not paras:
        paras.append("<p>&nbsp;</p>")
    body = "<body style='font-size:10pt;line-height:1.35;font-family:sans-serif'>" + "".join(paras) + "</body>"
    buf = io.BytesIO()
    with FITZ_LOCK:
        story = fitz.Story(body)
        writer = fitz.DocumentWriter(buf)
        rect = fitz.Rect(0, 0, paper_pts[0], paper_pts[1])
        where = rect + (42, 42, -42, -42)
        more = True
        while more:
            dev = writer.begin_page(rect)
            more, _ = story.place(where)
            story.draw(dev)
            writer.end_page()
        writer.close()
        return fitz.open(stream=buf.getvalue(), filetype="pdf")


def source_to_pdf_doc(path: Path, paper_pts: tuple[float, float], libreoffice_cmd: str = "") -> "fitz.Document":
    """Convert any printable file into an open `fitz.Document`."""
    from .printing import PrintError, TEXT_EXTS

    if not path.is_file():
        raise PrintError(f"File not found: {path}")
    ext = path.suffix.lower()
    if ext == ".pdf":
        with FITZ_LOCK:
            return fitz.open(path)
    if ext in IMAGE_EXTS:
        with FITZ_LOCK:
            doc = fitz.open()
            with Image.open(path) as raw:
                frames = max(1, int(getattr(raw, "n_frames", 1)))
                for idx in range(frames):
                    raw.seek(idx)
                    im = ImageOps.exif_transpose(raw.copy())
                    if im.mode not in ("RGB", "L"):
                        im = im.convert("RGB")
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=92)
                    w_pt = max(72.0, im.width * 72.0 / 150.0)
                    h_pt = max(72.0, im.height * 72.0 / 150.0)
                    pg = doc.new_page(width=w_pt, height=h_pt)
                    pg.insert_image(fitz.Rect(0, 0, w_pt, h_pt), stream=buf.getvalue())
            return doc
    if ext in OFFICE_EXTS:
        try:
            pdf = to_pdf_cached(path, data_dir() / "cache", libreoffice_cmd)
            with FITZ_LOCK:
                return fitz.open(pdf)
        except OfficeError:
            if ext == ".docx":
                with tempfile.TemporaryDirectory(dir=temp_dir(), ignore_cleanup_errors=True) as tmp:
                    out_pdf = Path(tmp) / "doc.pdf"
                    docx_fallback_pdf(path, out_pdf)
                    with FITZ_LOCK:
                        return fitz.open(stream=out_pdf.read_bytes(), filetype="pdf")
            raise PrintError(f"LibreOffice is needed to print {ext} directly (or use 'System shell print' engine).")
    if ext in TEXT_EXTS:
        return _text_to_pdf_doc(path, paper_pts)
    raise PrintError(f"Unsupported file type for direct printing: {ext or path.name}")


def draw_separator_page(
    doc: "fitz.Document",
    paper_pts: tuple[float, float],
    title: str,
    subtitle: str,
    entries: list[tuple[str, str]],
    timestamp: str,
    margins_pt: tuple[float, float, float, float] | None = None,
) -> None:
    """Append a crisp cover / separator sheet (supports Arabic + English)."""
    pw, ph = paper_pts
    with FITZ_LOCK:
        page = doc.new_page(width=pw, height=ph)
        ml, mt, mr, mb = margins_pt if margins_pt is not None else (44.0, 44.0, 44.0, 44.0)
        page.draw_rect(fitz.Rect(ml, mt, pw - mr, ph - mb), color=(0.25, 0.35, 0.55), width=1.4)
        page.draw_rect(
            fitz.Rect(ml, mt, pw - mr, mt + 62),
            color=(0.15, 0.38, 0.85),
            fill=(0.93, 0.96, 1.0),
            width=0.8,
        )
        arabic.draw_text(
            page, ml + 16, mt + 28, title or "Print Packet", size=18, bold=True,
            color=(0.10, 0.24, 0.55), right=pw - mr - 16,
        )
        if subtitle:
            arabic.draw_text(
                page, ml + 16, mt + 48, subtitle, size=10.5,
                color=(0.25, 0.30, 0.40), right=pw - mr - 16,
            )
        y = mt + 92
        arabic.draw_text(page, ml + 16, y, f"Files included ({len(entries)}):", size=11, bold=True)
        y += 22
        for idx, (fname, info_txt) in enumerate(entries[:32], 1):
            line = f"{idx}. {fname}" + (f"   ({info_txt})" if info_txt else "")
            arabic.draw_text(page, ml + 22, y, line[:95], size=9.5, right=pw - mr - 16)
            y += 17
            if y > ph - mb - 45:
                arabic.draw_text(
                    page, ml + 22, y, f"… and {len(entries) - idx} more file(s)", size=9.5,
                    color=(0.4, 0.4, 0.4),
                )
                break
        arabic.draw_text(
            page, ml + 16, ph - mb - 14, f"Utils Hub  •  {timestamp}", size=8.5,
            color=(0.45, 0.45, 0.5),
        )


def _oriented_paper(
    base_pts: tuple[float, float], orientation: str, src_w: float, src_h: float, nup: int
) -> tuple[float, float]:
    short_s, long_s = min(base_pts), max(base_pts)
    if orientation == "portrait":
        return (short_s, long_s)
    if orientation == "landscape":
        return (long_s, short_s)
    if nup == 2:
        return (long_s, short_s)
    if nup == 4:
        return (short_s, long_s)
    return (long_s, short_s) if src_w > src_h else (short_s, long_s)


def _nup_grid(nup: int, pw: float, ph: float) -> tuple[int, int]:
    if nup == 2:
        return (2, 1) if pw >= ph else (1, 2)
    if nup == 4:
        return (2, 2)
    return (1, 1)


def _place_page_in_cell(dst_page, src_doc, src_idx: int, cell: "fitz.Rect", scale_mode: str) -> None:
    sr = src_doc[src_idx].rect
    sw, sh = max(1.0, sr.width), max(1.0, sr.height)
    cw, ch = max(1.0, cell.width), max(1.0, cell.height)
    if scale_mode == "actual":
        target = fitz.Rect(
            cell.x0 + (cw - sw) / 2.0,
            cell.y0 + (ch - sh) / 2.0,
            cell.x0 + (cw + sw) / 2.0,
            cell.y0 + (ch + sh) / 2.0,
        )
        if sw <= cw and sh <= ch:
            dst_page.show_pdf_page(target, src_doc, src_idx, keep_proportion=True)
        else:
            clip_w = min(sw, cw)
            clip_h = min(sh, ch)
            clip_r = fitz.Rect(
                (sw - clip_w) / 2.0, (sh - clip_h) / 2.0,
                (sw + clip_w) / 2.0, (sh + clip_h) / 2.0,
            )
            fit_target = fitz.Rect(
                cell.x0 + (cw - clip_w) / 2.0, cell.y0 + (ch - clip_h) / 2.0,
                cell.x0 + (cw + clip_w) / 2.0, cell.y0 + (ch + clip_h) / 2.0,
            )
            dst_page.show_pdf_page(fit_target, src_doc, src_idx, keep_proportion=True, clip=clip_r)
        return
    if scale_mode == "shrink" and sw <= cw and sh <= ch:
        target = fitz.Rect(
            cell.x0 + (cw - sw) / 2.0,
            cell.y0 + (ch - sh) / 2.0,
            cell.x0 + (cw + sw) / 2.0,
            cell.y0 + (ch + sh) / 2.0,
        )
        dst_page.show_pdf_page(target, src_doc, src_idx, keep_proportion=True)
        return
    if scale_mode == "fill":
        scale = max(cw / sw, ch / sh)
        vis_w, vis_h = cw / scale, ch / scale
        clip_r = fitz.Rect(
            (sw - vis_w) / 2.0, (sh - vis_h) / 2.0,
            (sw + vis_w) / 2.0, (sh + vis_h) / 2.0,
        )
        dst_page.show_pdf_page(cell, src_doc, src_idx, keep_proportion=False, clip=clip_r)
        return
    # "fit"
    dst_page.show_pdf_page(cell, src_doc, src_idx, keep_proportion=True)


def _format_stamp(tpl: str, label: str, fname: str, page_num: int, total_pages: int, date_str: str) -> str:
    return (
        tpl.replace("{name}", label or "")
        .replace("{file}", fname or "")
        .replace("{page}", str(page_num))
        .replace("{total}", str(total_pages))
        .replace("{date}", date_str)
    )


def _convert_pdf_grayscale(doc: "fitz.Document", dpi: int = 180) -> "fitz.Document":
    with FITZ_LOCK:
        gray_doc = fitz.open()
        zoom = max(1.0, min(3.0, dpi / 72.0))
        mat = fitz.Matrix(zoom, zoom)
        for pg in doc:
            pix = pg.get_pixmap(matrix=mat, colorspace=fitz.csGRAY, alpha=False)
            out_pg = gray_doc.new_page(width=pg.rect.width, height=pg.rect.height)
            out_pg.insert_image(out_pg.rect, stream=pix.tobytes("png"))
        return gray_doc


@dataclass
class _ComposeLayout:
    base_pts: tuple[float, float]
    ml_pt: float
    mt_pt: float
    mr_pt: float
    mb_pt: float
    sep_margins: tuple[float, float, float, float]
    nup: int
    header_tpl: str
    footer_tpl: str
    top_extra: float
    bot_extra: float
    date_str: str
    ts_str: str


@dataclass
class _ComposeState:
    out_doc: "fitz.Document"
    file_pages: dict[str, int]
    skipped: list[tuple[str, str]]
    sheet_meta: list[tuple[str, str]]
    sheet_labels: list[str]
    sheet_groups: list[tuple[str, str]]
    total_source_pages: int = 0
    preview_idx: int = 0


def _prepare_compose_layout(settings: "PrintSettings") -> _ComposeLayout:
    base_pts = _paper_points(settings.paper_size)
    ml_mm, mt_mm, mr_mm, mb_mm = settings.margins_mm()
    pt_per_mm = 72.0 / 25.4
    ml_pt, mt_pt, mr_pt, mb_pt = ml_mm * pt_per_mm, mt_mm * pt_per_mm, mr_mm * pt_per_mm, mb_mm * pt_per_mm
    sep_margins = (max(28.0, ml_pt), max(28.0, mt_pt), max(28.0, mr_pt), max(28.0, mb_pt))
    nup = settings.nup if settings.nup in (1, 2, 4) else 1
    header_tpl = (settings.header_text or "").strip()
    footer_tpl = (settings.footer_text or "").strip()
    now = datetime.now()
    return _ComposeLayout(
        base_pts=base_pts,
        ml_pt=ml_pt,
        mt_pt=mt_pt,
        mr_pt=mr_pt,
        mb_pt=mb_pt,
        sep_margins=sep_margins,
        nup=nup,
        header_tpl=header_tpl,
        footer_tpl=footer_tpl,
        top_extra=16.0 if header_tpl else 0.0,
        bot_extra=16.0 if footer_tpl else 0.0,
        date_str=now.strftime("%Y-%m-%d"),
        ts_str=now.strftime("%Y-%m-%d %H:%M"),
    )


def _append_separator_if_needed(
    it: "PrintItem",
    indices: list[int],
    settings: "PrintSettings",
    layout: _ComposeLayout,
    state: _ComposeState,
    name_groups: dict[str, list["PrintItem"]],
    seen_name_sep: set[str],
    base_idx: int,
    excluded_sheets: set[int] | None,
    batch_id: str,
    batch_title: str,
) -> bool:
    if settings.separator == "per_name" and it.label not in seen_name_sep:
        seen_name_sep.add(it.label)
        if not (excluded_sheets and base_idx in excluded_sheets):
            grp_entries = [(g.path.name, "") for g in name_groups.get(it.label, [it])]
            draw_separator_page(
                state.out_doc,
                layout.base_pts,
                title=it.label or it.path.stem,
                subtitle="Document Packet",
                entries=grp_entries,
                timestamp=layout.ts_str,
                margins_pt=layout.sep_margins,
            )
            state.sheet_meta.append(("", ""))
            state.sheet_labels.append("Cover")
            state.sheet_groups.append((batch_id, batch_title))
        return True
    if settings.separator == "per_file":
        if not (excluded_sheets and base_idx in excluded_sheets):
            draw_separator_page(
                state.out_doc,
                layout.base_pts,
                title=it.path.name,
                subtitle=f"For: {it.label}" if it.label else "",
                entries=[(it.path.name, f"{len(indices)} page(s)")],
                timestamp=layout.ts_str,
                margins_pt=layout.sep_margins,
            )
            state.sheet_meta.append(("", ""))
            state.sheet_labels.append("Cover")
            state.sheet_groups.append((batch_id, batch_title))
        return True
    return False


def _render_nup_sheet(
    src_doc: "fitz.Document",
    chunk: list[int],
    it: "PrintItem",
    settings: "PrintSettings",
    layout: _ComposeLayout,
    state: _ComposeState,
    batch_id: str,
    batch_title: str,
) -> None:
    first_rect = src_doc[chunk[0]].rect
    pw, ph = _oriented_paper(layout.base_pts, settings.orientation, first_rect.width, first_rect.height, layout.nup)
    cols, rows = _nup_grid(layout.nup, pw, ph)
    dst_pg = state.out_doc.new_page(width=pw, height=ph)
    state.sheet_meta.append((it.label, it.path.name))
    pg_tag = f"p.{chunk[0] + 1}" if len(chunk) == 1 else f"p.{chunk[0] + 1}-{chunk[-1] + 1}"
    state.sheet_labels.append(pg_tag)
    state.sheet_groups.append((batch_id, batch_title))

    gap = 8.0 if layout.nup > 1 else 0.0
    avail_w = max(36.0, pw - layout.ml_pt - layout.mr_pt - gap * (cols - 1))
    avail_h = max(36.0, ph - layout.mt_pt - layout.mb_pt - layout.top_extra - layout.bot_extra - gap * (rows - 1))
    cell_w = avail_w / cols
    cell_h = avail_h / rows

    for slot_i, src_idx in enumerate(chunk):
        r, c = divmod(slot_i, cols)
        x0 = layout.ml_pt + c * (cell_w + gap)
        y0 = layout.mt_pt + layout.top_extra + r * (cell_h + gap)
        cell = fitz.Rect(x0, y0, x0 + cell_w, y0 + cell_h)
        _place_page_in_cell(dst_pg, src_doc, src_idx, cell, settings.scale_mode)
        if layout.nup > 1 and settings.nup_border:
            dst_pg.draw_rect(cell, color=(0.72, 0.75, 0.80), width=0.5)


def _append_item_sheets(
    idx: int,
    it: "PrintItem",
    src_doc: "fitz.Document",
    settings: "PrintSettings",
    layout: _ComposeLayout,
    state: _ComposeState,
    name_groups: dict[str, list["PrintItem"]],
    seen_name_sep: set[str],
    include_copies: bool,
    include_item_copies: bool,
    excluded_sheets: set[int] | None,
    sheet_offset: int,
) -> None:
    total_src = len(src_doc)
    state.file_pages[str(it.path)] = total_src
    indices = _item_effective_indices(it, settings, total_src)
    if not indices:
        return

    batch_id = str(sheet_offset + idx)
    batch_title = f"{it.label} — {it.path.name}" if it.label else it.path.name
    start_preview_idx = state.preview_idx
    item_copies = max(1, int(it.copies)) if ((include_copies or include_item_copies) and it.copies > 0) else 1

    for cp_i in range(item_copies):
        local_i = 0
        if _append_separator_if_needed(
            it, indices, settings, layout, state, name_groups, seen_name_sep,
            start_preview_idx + local_i, excluded_sheets, batch_id, batch_title,
        ):
            local_i += 1

        state.total_source_pages += len(indices)

        for chunk_start in range(0, len(indices), layout.nup):
            chunk = indices[chunk_start:chunk_start + layout.nup]
            base_idx = start_preview_idx + local_i
            local_i += 1
            if excluded_sheets and base_idx in excluded_sheets:
                continue
            _render_nup_sheet(src_doc, chunk, it, settings, layout, state, batch_id, batch_title)

        if cp_i == 0:
            state.preview_idx = start_preview_idx + local_i


def _stamp_headers_footers(state: _ComposeState, layout: _ComposeLayout) -> None:
    total_sheets = len(state.out_doc)
    if not (layout.header_tpl or layout.footer_tpl):
        return
    for i in range(total_sheets):
        lbl, fn = state.sheet_meta[i]
        if not (lbl or fn):
            continue
        pg = state.out_doc[i]
        pw, ph = pg.rect.width, pg.rect.height
        stamp_l = max(14.0, layout.ml_pt)
        stamp_r = pw - max(14.0, layout.mr_pt)
        if layout.header_tpl:
            txt = _format_stamp(layout.header_tpl, lbl, fn, i + 1, total_sheets, layout.date_str)
            arabic.draw_text(
                pg, stamp_l, max(14.0, layout.mt_pt + 10), txt, size=8.5,
                color=(0.35, 0.35, 0.40), right=stamp_r,
            )
        if layout.footer_tpl:
            txt = _format_stamp(layout.footer_tpl, lbl, fn, i + 1, total_sheets, layout.date_str)
            arabic.draw_text(
                pg, stamp_l, ph - max(10.0, layout.mb_pt), txt, size=8.5,
                color=(0.35, 0.35, 0.40), right=stamp_r,
            )


def _finalize_composed_doc(
    state: _ComposeState,
    settings: "PrintSettings",
    out_pdf: Path,
    include_copies: bool,
) -> int:
    if include_copies and int(settings.copies or 1) > 1:
        n_copies = int(settings.copies)
        base_indices = list(range(len(state.out_doc)))
        if settings.collate:
            seq = base_indices * n_copies
        else:
            seq = [idx for idx in base_indices for _ in range(n_copies)]
        state.out_doc.select(seq)
        state.sheet_labels = [state.sheet_labels[i] for i in seq]
        state.sheet_groups = [state.sheet_groups[i] for i in seq]

    final_doc = state.out_doc
    if settings.color_mode == "grayscale":
        final_doc = _convert_pdf_grayscale(state.out_doc, dpi=min(200, max(120, int(settings.dpi or 200))))
        state.out_doc.close()

    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    final_doc.save(str(out_pdf))
    sheet_count = len(final_doc)
    final_doc.close()
    return sheet_count


def compose_print_pdf(
    items: list["PrintItem"],
    settings: "PrintSettings",
    out_pdf: Path,
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    include_copies: bool = False,
    include_item_copies: bool = False,
    excluded_sheets: set[int] | None = None,
    sheet_offset: int = 0,
    allow_empty: bool = False,
) -> "ComposedPrint":
    """Compose enabled `items` into one WYSIWYG print-ready PDF matching all layout/selection/stamp settings."""
    from .printing import ComposedPrint, PrintError

    enabled = [it for it in items if it.enabled]
    if not enabled:
        raise PrintError("No files are selected for printing.")

    layout = _prepare_compose_layout(settings)
    name_groups: dict[str, list["PrintItem"]] = {}
    for it in enabled:
        name_groups.setdefault(it.label, []).append(it)
    seen_name_sep: set[str] = set()

    with FITZ_LOCK:
        state = _ComposeState(
            out_doc=fitz.open(),
            file_pages={},
            skipped=[],
            sheet_meta=[],
            sheet_labels=[],
            sheet_groups=[],
            preview_idx=sheet_offset,
        )

        for idx, it in enumerate(enabled, 1):
            if cancelled and cancelled():
                break
            if progress_cb:
                progress_cb(idx, len(enabled), it.path.name)
            try:
                src_doc = source_to_pdf_doc(it.path, layout.base_pts, settings.libreoffice_cmd)
            except Exception as exc:
                _log.debug("Skipping %s during compose", it.path, exc_info=True)
                state.skipped.append((it.path.name, str(exc)))
                continue

            try:
                _append_item_sheets(
                    idx, it, src_doc, settings, layout, state, name_groups, seen_name_sep,
                    include_copies, include_item_copies, excluded_sheets, sheet_offset,
                )
            finally:
                src_doc.close()

        unfiltered_sheets = state.preview_idx - sheet_offset
        if len(state.out_doc) == 0:
            state.out_doc.close()
            if allow_empty:
                return ComposedPrint(
                    pdf_path=out_pdf,
                    total_sheets=0,
                    source_pages=state.total_source_pages,
                    file_pages=state.file_pages,
                    skipped=state.skipped,
                    sheet_labels=[],
                    sheet_groups=[],
                    unfiltered_sheets=unfiltered_sheets,
                )
            if excluded_sheets and not state.skipped:
                raise PrintError("All pages were unticked — nothing left to print.")
            detail = "; ".join(f"{n}: {e}" for n, e in state.skipped[:3])
            raise PrintError(f"Nothing could be composed for printing. {detail}".strip())

        _stamp_headers_footers(state, layout)
        sheet_count = _finalize_composed_doc(state, settings, out_pdf, include_copies)

        return ComposedPrint(
            pdf_path=out_pdf,
            total_sheets=sheet_count,
            source_pages=state.total_source_pages,
            file_pages=state.file_pages,
            skipped=state.skipped,
            sheet_labels=state.sheet_labels,
            sheet_groups=state.sheet_groups,
            unfiltered_sheets=unfiltered_sheets,
        )
