"""Tests for DocPacker's PDF Desk crossover, PageOrganizerDialog shortcuts, and page materialization."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import ttk
import time

import pytest
from PIL import Image, ImageDraw

from utilshub.core._pdf_backend import fitz
from utilshub.core.pdfops import (
    AssembleOptions,
    PageSpec,
    assemble,
    materialize_organized_pages,
    pieces_from_pages,
)


# --------------------------------------------------------------------------- helpers
def _write_pdf(path: Path, pages_lines: list[list[str]]) -> None:
    doc = fitz.open()
    for lines in pages_lines:
        pg = doc.new_page()
        for idx, line in enumerate(lines):
            pg.insert_text((50, 80 + 18 * idx), line, fontsize=11)
    doc.save(path)
    doc.close()


def _write_photo(path: Path, w: int = 800, h: int = 600) -> None:
    im = Image.new("RGB", (w, h), "white")
    ImageDraw.Draw(im).ellipse((150, 100, w - 150, h - 100), fill="gray")
    im.save(path)


def _make_app(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("UTILSHUB_HOME", str(tmp_path))
    try:
        from utilshub.app import App

        app = App()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")
    app.root.geometry("1150x680")
    app.root.update()
    return app


def _pump(app, cond, timeout: float = 12.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        app.root.update()
        if cond():
            return True
        time.sleep(0.02)
    return False


def _pump_ms(app, seconds: float = 0.08) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.root.update()
        time.sleep(0.01)


# --------------------------------------------------------------------------- pure core tests
def test_pieces_from_pages_and_assemble_duplicates(tmp_path):
    pdf_a = tmp_path / "a.pdf"
    pdf_b = tmp_path / "b.pdf"
    _write_pdf(pdf_a, [["Page A1"], ["Page A2"]])
    _write_pdf(pdf_b, [["Page B1"]])

    specs = [
        PageSpec(str(pdf_a), 0, 0),
        PageSpec(str(pdf_a), 0, 90),     # same page, different rotation -> must split into a new Piece
        PageSpec(str(pdf_b), 0, 0),
        PageSpec(str(pdf_a), 1, 0),      # non-contiguous second run of pdf_a
    ]
    pieces = pieces_from_pages(specs, {str(pdf_a): 2, str(pdf_b): 1})
    assert len(pieces) == 4
    assert pieces[0].pages == [0] and pieces[0].page_rotate == {}
    assert pieces[1].pages == [0] and pieces[1].page_rotate == {0: 90}
    assert pieces[2].pages is None
    assert pieces[3].pages == [1]

    out_pdf = tmp_path / "out.pdf"
    res = assemble(pieces, out_pdf, AssembleOptions(dedupe_pieces=False))
    assert res.pages == 4
    with fitz.open(out_pdf) as doc:
        assert len(doc) == 4
        assert "Page A1" in doc[0].get_text()
        assert "Page A1" in doc[1].get_text()
        assert doc[1].rotation == 90
        assert "Page B1" in doc[2].get_text()
        assert "Page A2" in doc[3].get_text()


def test_materialize_organized_pages_separate_and_combined(tmp_path):
    untouched = tmp_path / "untouched.pdf"
    edited = tmp_path / "edited.pdf"
    photo = tmp_path / "photo.jpg"
    _write_pdf(untouched, [["Untouched P1"]])
    _write_pdf(edited, [["Edited P1"], ["Edited P2"], ["Edited P3"]])
    _write_photo(photo, w=800, h=600)  # landscape initially

    sources = {str(untouched): 1, str(edited): 3, str(photo): 1}

    # Separate mode: untouched kept at original path, edited reordered/deleted/rotated,
    # non-contiguous edited runs become _part1/_part2, rotated photo staged as .jpg
    stage_sep = tmp_path / "stage_sep"
    specs_sep = [
        PageSpec(str(untouched), 0, 0),
        PageSpec(str(edited), 2, 90),
        PageSpec(str(photo), 0, 90),
        PageSpec(str(edited), 0, 0),
    ]
    out_sep = materialize_organized_pages(specs_sep, sources, stage_sep, mode="separate")
    assert len(out_sep) == 4
    assert out_sep[0] == str(untouched)
    assert Path(out_sep[1]).parent == stage_sep and Path(out_sep[1]).suffix == ".pdf"
    assert Path(out_sep[2]).parent == stage_sep and Path(out_sep[2]).suffix == ".jpg"
    assert Path(out_sep[3]).parent == stage_sep and "_part2" in Path(out_sep[3]).stem

    with fitz.open(out_sep[1]) as d1:
        assert len(d1) == 1
        assert "Edited P3" in d1[0].get_text()
        assert d1[0].rotation == 90
    with Image.open(out_sep[2]) as im:
        assert im.size == (600, 800)  # rotated 90° clockwise from 800x600
    with fitz.open(out_sep[3]) as d3:
        assert len(d3) == 1
        assert "Edited P1" in d3[0].get_text()

    # Combined / combined_split modes: one merged PDF with all pages in organized order
    stage_comb = tmp_path / "stage_comb"
    out_comb = materialize_organized_pages(
        specs_sep, sources, stage_comb, mode="combined_split", combined_name="John Doe"
    )
    assert len(out_comb) == 1
    assert Path(out_comb[0]).name == "John Doe.pdf"
    with fitz.open(out_comb[0]) as dc:
        assert len(dc) == 4
        assert "Untouched P1" in dc[0].get_text()
        assert "Edited P3" in dc[1].get_text()
        assert dc[1].rotation == 90
        assert "Edited P1" in dc[3].get_text()


# --------------------------------------------------------------------------- GUI & workflow tests
def test_docpacker_pre_organize_popup_shortcuts_and_continue(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        in_root = tmp_path / "input"
        in_dir = in_root / "John Doe"
        in_dir.mkdir(parents=True)
        _write_pdf(
            in_dir / "bank_letter.pdf",
            [
                ["Account number and IBAN confirmation", "IBAN GB82WEST12345698765432", "SWIFT: WESTGB2L", "Bank Confidential"],
                ["EXTRA JUNK PAGE TO DELETE"],
            ],
        )
        _write_pdf(
            in_dir / "medical.pdf",
            [
                [
                    "Medical report",
                    "Passport No: A111222",
                    "Date of Birth: 1990-01-01",
                    "Nationality: Kenyan",
                    "IGRA: Negative",
                    "HIV: Negative",
                    "HCV: Negative",
                    "HBsAg: Negative",
                    "Laboratory",
                ]
            ],
        )
        _write_photo(in_dir / "photo.jpg", w=800, h=600)

        app.settings.set("docpacker.input_folder", str(in_root), save=False)
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        app.root.update()

        # Default pre_organize=True: Process folder opens organizer pop-up BEFORE DocPacker processing
        assert dp.get("pre_organize") is True
        dp.process_folder()
        assert dp._organizer_dialog is not None
        dlg = dp._organizer_dialog
        assert _pump(app, lambda: not dlg.loading and len(dlg.grid.items) == 4)
        # DocPacker has NOT started processing yet
        assert dp.entries == {}

        # Test keyboard shortcuts via real Tk events on the dialog
        dlg.grid.select_index(1)  # bank_letter.pdf page 2 (junk page)
        dlg.top.focus_force()
        _pump_ms(app)

        # Rotate right ('r'), left ('l'), 180 ('f')
        dlg.top.event_generate("<KeyPress-r>", keysym="r")
        _pump_ms(app)
        assert dlg.grid.items[1].rotation == 90
        dlg.top.event_generate("<KeyPress-l>", keysym="l")
        _pump_ms(app)
        assert dlg.grid.items[1].rotation == 0
        dlg.top.event_generate("<KeyPress-f>", keysym="f")
        _pump_ms(app)
        assert dlg.grid.items[1].rotation == 180

        # Undo ('Ctrl+Z') and Redo ('Ctrl+Y')
        dlg.top.event_generate("<Control-z>", keysym="z")
        _pump_ms(app)
        assert dlg.grid.items[1].rotation == 0
        dlg.top.event_generate("<Control-y>", keysym="y")
        _pump_ms(app)
        assert dlg.grid.items[1].rotation == 180

        # Delete junk page ('Delete')
        dlg.top.event_generate("<Delete>", keysym="Delete")
        _pump_ms(app)
        assert len(dlg.grid.items) == 3

        # Duplicate and move to end / start
        dlg.grid.select_index(0)
        dlg.top.event_generate("<Control-d>", keysym="d")
        _pump_ms(app)
        assert len(dlg.grid.items) == 4
        dlg.grid.select_index(1)
        dlg.top.event_generate("<Delete>", keysym="Delete")
        _pump_ms(app)
        assert len(dlg.grid.items) == 3

        # Move medical (index 1) to start ('Home') then back ('Right')
        dlg.grid.select_index(1)
        dlg.top.event_generate("<Home>", keysym="Home")
        _pump_ms(app)
        assert Path(dlg.grid.items[0].path).name == "medical.pdf"
        dlg.top.event_generate("<Right>", keysym="Right")
        _pump_ms(app)
        assert Path(dlg.grid.items[1].path).name == "medical.pdf"

        # Single-key shortcuts must NOT fire when focus is inside a text Entry
        entry_widget = ttk.Entry(dlg.top)
        entry_widget.pack()
        entry_widget.focus_force()
        _pump_ms(app)
        dlg.grid.select_index(0)
        rot_before = dlg.grid.items[0].rotation
        entry_widget.event_generate("<KeyPress-r>", keysym="r")
        _pump_ms(app)
        assert dlg.grid.items[0].rotation == rot_before
        entry_widget.destroy()

        # Shortcuts help popup ('F1')
        dlg.top.focus_force()
        _pump_ms(app)
        dlg.top.event_generate("<F1>", keysym="F1")
        _pump_ms(app)
        assert dlg._shortcuts_win is not None and dlg._shortcuts_win.winfo_exists()
        dlg._shortcuts_win.destroy()

        # Rotate photo.jpg (now at index 2) +90° so it becomes portrait (600x800)
        photo_idx = next(i for i, it in enumerate(dlg.grid.items) if Path(it.path).name == "photo.jpg")
        dlg.grid.select_index(photo_idx)
        dlg.rotate_selected(90)
        assert dlg.grid.items[photo_idx].rotation == 90

        # Continue to DocPacker ('separate' mode)
        dlg.confirm_continue()
        assert _pump(app, lambda: dp._organizer_dialog is None and len(dp.entries) == 3 and not any(e.busy for e in dp.entries.values()))

        # Verify DocPacker processed the modified files properly
        by_name = {Path(k).name: e for k, e in dp.entries.items()}
        assert by_name["bank_letter.pdf"].dtype == "bank"
        assert by_name["bank_letter.pdf"].info.pages == 1  # junk page 2 was deleted
        assert by_name["medical.pdf"].dtype == "medical"
        assert by_name["photo.jpg"].dtype == "photo"
        assert (by_name["photo.jpg"].info.w, by_name["photo.jpg"].info.h) == (600, 800)
        assert dp.name_var.get() == "John Doe"
        assert str(in_root) in dp._import_dirs
        assert all(sd not in dp._import_dirs for sd in dp._stage_dirs)

        # Re-open organizer on existing entries, merge selected in-place, and continue in combined_split mode
        dp.open_organizer()
        dlg2 = dp._organizer_dialog
        assert dlg2 is not None and len(dlg2.grid.items) == 3
        dlg2.grid.items[0].selected = True
        dlg2.grid.items[1].selected = True
        dlg2.merge_selected_in_place()
        assert _pump(
            app,
            lambda: len(dlg2.grid.items) == 3
            and len({it.path for it in dlg2.grid.items}) == 2
            and any("_merged.pdf" in it.path for it in dlg2.grid.items)
            and not app.jobs.active(),
        )

        dlg2.mode_var.set("One combined PDF (auto-split)")
        dlg2.confirm_continue()
        assert _pump(
            app,
            lambda: dp._organizer_dialog is None
            and dp.entries
            and not any(e.busy for e in dp.entries.values()),
        )
        # Combined PDF auto-split into both recognized documents (bank & medical)
        dtypes = {e.dtype for e in dp.entries.values()}
        assert "bank" in dtypes and "medical" in dtypes

        # Clean up staging directories on close
        stage_dirs_copy = [Path(d) for d in dp._stage_dirs]
        assert stage_dirs_copy
        dp.on_close()
        assert not dp._stage_dirs
        assert all(not p.exists() for p in stage_dirs_copy)
    finally:
        app.quit()


def test_skip_organizer_and_pdf_desk_crossover(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        d = tmp_path / "raw"
        d.mkdir()
        _write_pdf(
            d / "bank.pdf",
            [["Account number and IBAN confirmation", "IBAN GB82WEST12345698765432", "SWIFT: WESTGB2L"]],
        )
        _write_pdf(
            d / "med.pdf",
            [["Medical report", "IGRA: Negative", "HIV: Negative", "HCV: Negative", "HBsAg: Negative", "Laboratory"]],
        )

        # Test "Skip & load originals"
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        dp.add_paths([str(d / "bank.pdf")], organize=True)
        dlg = dp._organizer_dialog
        assert dlg is not None
        assert _pump(app, lambda: not dlg.loading and len(dlg.grid.items) == 1)
        dlg.skip()
        assert _pump(app, lambda: dp._organizer_dialog is None and len(dp.entries) == 1 and not any(e.busy for e in dp.entries.values()))
        assert str(d / "bank.pdf") in dp.entries

        # Test PDF Desk -> Send to Doc Packer crossover
        app.show_tool("pdf_desk")
        desk = app.tools["pdf_desk"]
        desk.add_paths([str(d / "med.pdf")])
        assert _pump(app, lambda: len(desk.grid.items) == 1)
        desk.send_to_docpacker()
        assert _pump(
            app,
            lambda: app.current is dp and len(dp.entries) == 2 and not any(e.busy for e in dp.entries.values()),
        )
        dtypes = {e.dtype for e in dp.entries.values()}
        assert {"bank", "medical"} <= dtypes
    finally:
        app.quit()
