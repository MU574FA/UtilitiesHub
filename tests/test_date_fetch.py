"""Tests for smart date extraction from copied text and the Joining date dropdown."""
from __future__ import annotations

import datetime as dt
import tkinter as tk
from types import SimpleNamespace

import pytest

from utilshub.core.dates import extract_date_candidates, fmt_date
from utilshub.core.docpack_util import visa_remaining_days


# --------------------------------------------------------------------------- core extraction & ranking
def test_extract_ranks_joining_date_above_timestamp_dob_and_expiry():
    today = dt.date(2026, 12, 5)
    msg = (
        "[05/12/2026, 09:41] Ahmed: Hi,\n"
        "DOB: 14-03-1991\n"
        "Passport Expiry: 2029-08-20\n"
        "Expected joining date is 18 Jan 2027 in Riyadh.\n"
        "Backup flight: 25 Jan 2027"
    )
    cands = extract_date_candidates(msg, today=today, visa_days=90)
    dates = [c.date for c in cands]
    assert dt.date(2027, 1, 18) in dates
    assert dt.date(2027, 1, 25) in dates
    assert dt.date(1991, 3, 14) in dates
    assert dt.date(2029, 8, 20) in dates
    # Joining cue + plausible window must put 2027-01-18 first!
    assert cands[0].date == dt.date(2027, 1, 18)


def test_ordinals_of_and_ambiguous_numeric_dates():
    today = dt.date(2026, 12, 5)
    cands = extract_date_candidates(
        "I will join on the 1st of March 2027 or 15th Feb 2027", today=today
    )
    assert {c.date for c in cands} == {dt.date(2027, 3, 1), dt.date(2027, 2, 15)}

    ambig = extract_date_candidates("03/04/2027", today=today)
    assert [(c.date, c.note) for c in ambig] == [
        (dt.date(2027, 4, 3), "DD/MM"),
        (dt.date(2027, 3, 4), "MM/DD"),
    ]


def test_yearless_and_compact_and_excel_formats():
    today = dt.date(2026, 12, 5)
    cands = extract_date_candidates(
        "Joining 15 Jan\nFlight 20FEB\nBackup March 1st\nRef 20270118\nAlt 15JAN27\nExcel 2027-02-01 00:00:00",
        today=today,
    )
    got = {c.date for c in cands}
    assert {
        dt.date(2027, 1, 15),
        dt.date(2027, 2, 20),
        dt.date(2027, 3, 1),
        dt.date(2027, 1, 18),
        dt.date(2027, 2, 1),
    }.issubset(got)


def test_relative_and_arabic_dates():
    today = dt.date(2026, 12, 5)
    text = (
        "in 2 weeks\n"
        "after 30 days\n"
        "tomorrow\n"
        "next week\n"
        "end of month\n"
        "+20\n"
        "١٥/٠١/٢٠٢٧\n"
        "المباشرة 20 فبراير 2027\n"
        "بعد اسبوعين"
    )
    cands = extract_date_candidates(text, today=today)
    got = {c.date for c in cands}
    assert dt.date(2026, 12, 19) in got   # in 2 weeks / بعد اسبوعين
    assert dt.date(2027, 1, 4) in got     # after 30 days
    assert dt.date(2026, 12, 6) in got    # tomorrow
    assert dt.date(2026, 12, 12) in got   # next week
    assert dt.date(2026, 12, 31) in got   # end of month
    assert dt.date(2026, 12, 25) in got   # +20
    assert dt.date(2027, 1, 15) in got    # ١٥/٠١/٢٠٢٧
    assert dt.date(2027, 2, 20) in got    # 20 فبراير 2027


def test_deduplication_and_ignores_phone_numbers():
    today = dt.date(2026, 12, 5)
    cands = extract_date_candidates(
        "Call +966501234567 or +20 1002345678. Join 2027-01-20 or 20/01/2027. Hello world!",
        today=today,
    )
    assert [c.date for c in cands] == [dt.date(2027, 1, 20)]
    assert extract_date_candidates("No dates here, phone +966501234567", today=today) == []
    assert visa_remaining_days("in 2 weeks", visa_days=90, today=today) == (76, 14)


# --------------------------------------------------------------------------- UI dropdown integration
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


def test_docpacker_joining_date_paste_dropdown_and_keyboard(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    try:
        app.show_tool("docpacker")
        dp = app.tools["docpacker"]
        app.root.update()

        fetch = dp._join_fetch
        assert fetch is not None

        today = dt.date.today()
        d1 = today + dt.timedelta(days=20)
        d2 = today + dt.timedelta(days=45)
        copied = f"From WhatsApp:\nDOB: 1990-05-05\nExpected joining: {d1.isoformat()}\nBackup date: {d2.strftime('%d/%m/%Y')}"

        # Simulate multi-line clipboard paste into the Joining date Entry
        monkeypatch.setattr(fetch.w, "clipboard_get", lambda: copied)
        res = fetch._on_paste()
        assert res == "break"

        # Pump after(10, ...) refresh
        import time
        end = time.time() + 1.5
        while time.time() < end and not fetch.items:
            app.root.update()
            time.sleep(0.02)

        assert len(fetch.items) >= 3
        assert fetch.items[0].date == d1
        assert fetch.popup is not None and fetch.listbox is not None
        assert fetch.listbox.size() == len(fetch.items)
        # Visa remaining preview appears in dropdown rows with DD-Mon-YYYY format
        d1_disp = fmt_date(d1)
        first_row = fetch.listbox.get(0)
        assert d1_disp in first_row and "70d left" in first_row

        # Keyboard navigation: Down moves selection, Return accepts
        assert fetch._key_press(SimpleNamespace(keysym="Down", state=0)) == "break"
        assert fetch.sel == 1
        assert fetch._key_press(SimpleNamespace(keysym="Up", state=0)) == "break"
        assert fetch.sel == 0
        assert fetch._key_press(SimpleNamespace(keysym="Return", state=0)) == "break"

        app.root.update()
        assert dp.join_var.get() == d1_disp
        assert dp.visa_rem_var.get() == "Visa: 70d left"
        assert not fetch.items

        # Clean DD-Mon-YYYY (and YYYY-MM-DD) does not auto-open dropdown
        assert fetch.detect_from_text(d1_disp, force=False) == []
        assert fetch.detect_from_text(d1.isoformat(), force=False) == []

        # Escape closes open dropdown
        fetch.detect_from_text(copied, force=True)
        assert len(fetch.items) >= 3
        assert fetch._key_press(SimpleNamespace(keysym="Escape", state=0)) == "break"
        assert not fetch.items

        # Rebuilding custom_fields cleanly replaces _join_fetch without dangling popups
        app.settings.set("docpacker.custom_fields", ["Position"], save=False)
        app.root.update()
        assert dp._join_fetch is not None and dp._join_fetch is not fetch
        assert fetch._dead
    finally:
        app.quit()
