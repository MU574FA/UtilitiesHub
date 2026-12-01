"""Tests for expanding, shrinking, toggling, and persisting the DocPacker Checks panel width."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
import pytest


def _make_app(tmp_path, monkeypatch):
    monkeypatch.setenv("UTILSHUB_HOME", str(tmp_path))
    try:
        from utilshub.app import App
        app = App()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")
    app.root.geometry("1100x650")
    app.root.update()
    return app


def test_docpacker_checks_panel_expand_shrink_toggle_and_persist(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        app.root.update()

        assert isinstance(dp._inner, ttk.PanedWindow)
        panes = dp._inner.panes()
        assert len(panes) == 2
        assert panes[0] == str(dp._checks_frame)

        # Expand checks panel via sash
        dp._inner.sashpos(0, 380)
        app.root.update()
        expanded_w = dp._checks_frame.winfo_width()
        assert expanded_w >= 340, f"Expected expanded width >= 340, got {expanded_w}"

        # Shrink checks panel via sash
        dp._inner.sashpos(0, 90)
        app.root.update()
        shrunk_w = dp._checks_frame.winfo_width()
        assert shrunk_w <= 120, f"Expected shrunk width <= 120, got {shrunk_w}"
        assert shrunk_w < expanded_w

        # Set a custom width, toggle hide -> 1 pane and saved width, toggle show -> restored at index 0
        dp._inner.sashpos(0, 320)
        app.root.update()
        dp._toggle_checks_panel()
        app.root.update()
        assert len(dp._inner.panes()) == 1
        assert dp.settings.get_int("docpacker.checks_width", 0) == 320

        dp._toggle_checks_panel()
        app.root.update()
        restored_panes = dp._inner.panes()
        assert len(restored_panes) == 2
        assert restored_panes[0] == str(dp._checks_frame)
        assert abs(dp._inner.sashpos(0) - 320) <= 5
    finally:
        app.quit()


def test_docpacker_checks_panel_restores_persisted_width_on_build(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        app.settings.set("docpacker.checks_width", 350, save=False)
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        # Pump pending after(80, ...) restore callback
        import time
        end = time.time() + 1.0
        while time.time() < end and abs(dp._inner.sashpos(0) - 350) > 5:
            app.root.update()
            time.sleep(0.02)
        assert abs(dp._inner.sashpos(0) - 350) <= 5
    finally:
        app.quit()
