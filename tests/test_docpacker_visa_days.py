"""Tests for DocPacker visa remaining days calculation and configurable visa duration setting."""
from __future__ import annotations

import datetime as dt
import tkinter as tk
import pytest

from utilshub.core.docpack_util import visa_remaining_days


def test_visa_remaining_days_helper():
    today = dt.date(2026, 12, 5)
    assert visa_remaining_days((today + dt.timedelta(days=20)).isoformat(), 90, today=today) == (70, 20)
    assert visa_remaining_days((today + dt.timedelta(days=100)).isoformat(), 90, today=today) == (-10, 100)
    assert visa_remaining_days((today + dt.timedelta(days=15)).isoformat(), 60, today=today) == (45, 15)
    assert visa_remaining_days("25/12/2026", 90, today=today) == (70, 20)
    assert visa_remaining_days("25 Dec 2026", 90, today=today) == (70, 20)
    assert visa_remaining_days(dt.date(2026, 12, 25), 90, today=today) == (70, 20)
    assert visa_remaining_days("", 90, today=today) == (None, None)
    assert visa_remaining_days("not-a-date", 90, today=today) == (None, None)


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


def test_docpacker_visa_days_ui_and_settings(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        assert app.settings.get_int("docpacker.visa_days", 0) == 90
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        app.root.update()

        assert dp.visa_rem_var.get() == "Visa: —"
        assert dp.values()["visa_remaining"] == ""
        assert dp.values()["visa_days"] == "90"

        today = dt.date.today()
        dp.join_var.set((today + dt.timedelta(days=30)).isoformat())
        app.root.update()
        assert dp.visa_rem_var.get() == "Visa: 60d left"
        assert dp.values()["visa_remaining"] == "60"
        assert "Visa remaining: 60 days of 90" in dp.report_text()

        # Changing docpacker.visa_days updates the UI indicator and placeholder values immediately
        app.settings.set("docpacker.visa_days", 120, save=False)
        app.root.update()
        assert dp.visa_rem_var.get() == "Visa: 90d left"
        assert dp.values()["visa_remaining"] == "90"
        assert dp.values()["visa_days"] == "120"

        # Exceeding the configured visa duration reports negative remaining days with error color
        dp.join_var.set((today + dt.timedelta(days=130)).isoformat())
        app.root.update()
        assert dp.visa_rem_var.get() == "Visa: -10d (over 120d)"
        assert dp.values()["visa_remaining"] == "-10"
        assert str(dp._visa_rem_lbl.cget("foreground")) == app.theme.p["err"]

        # Clearing resets indicator and placeholder
        dp.join_var.set("")
        app.root.update()
        assert dp.visa_rem_var.get() == "Visa: —"
        assert dp.values()["visa_remaining"] == ""
    finally:
        app.quit()
