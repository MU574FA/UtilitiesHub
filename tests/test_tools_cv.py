"""GUI smoke test for CV Sorter + Screenshot (needs a display: run under xvfb-run)."""
import os
import shutil
import tempfile
from pathlib import Path

import pytest

tk = pytest.importorskip("tkinter")

CV = """John Smith
Senior Software Engineer at Acme Inc.
Email: john.smith@example.com
Phone: +1 415 555 0134
Python, SQL, Docker
8 years of experience
"""


def pump(app, cond, timeout=20):
    import time
    end = time.time() + timeout
    while time.time() < end:
        app.root.update()
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture()
def app():
    home = tempfile.mkdtemp()
    os.environ["UTILSHUB_HOME"] = home
    try:
        from utilshub.app import App
        a = App()
    except tk.TclError:
        pytest.skip("no display")
    yield a
    try:
        a.quit()
    except Exception:
        pass
    shutil.rmtree(home, ignore_errors=True)


def test_cv_sorter_auto_and_review(app):
    work = Path(tempfile.mkdtemp())
    (work / "cv1.txt").write_text(CV, encoding="utf-8")
    (work / "cv2.txt").write_text("just some words without any fields\n", encoding="utf-8")
    app.settings.set("cv_sorter.watch_folder", str(work))
    app.settings.set("cv_sorter.auto_mode", "clean")
    app.settings.set("cv_sorter.popup", False)
    app.show_tool("cv_sorter")
    tool = app.tools["cv_sorter"]
    tool.process_folder()
    assert pump(app, lambda: len(tool.items) == 2 and all(i.status != "queued" for i in tool.items.values())
                and tool.counts["saved"] + sum(i.status == "review" for i in tool.items.values()) == 2)
    saved = [i for i in tool.items.values() if i.status == "saved"]
    assert saved and saved[0].saved_as == "John Smith.txt"
    assert (work / "Sorted" / "John Smith.txt").exists()
    review = [i for i in tool.items.values() if i.status == "review"]
    assert len(review) == 1
    tool.open_review(review[0])
    app.root.update()
    assert tool.dialog.winfo_exists()
    tool.dialog.form.assign("name", "Jane Doe")
    app.settings.set("cv_sorter.folder_template", "{name|last}")
    csv_out = work / "cv_append.csv"
    app.settings.set("cv_sorter.append_file", str(csv_out))
    tool.dialog.save(False)
    assert review[0].status == "saved" and (work / "Sorted" / "Doe" / "Jane Doe.txt").exists()
    assert csv_out.exists() and "Jane Doe" in csv_out.read_text(encoding="utf-8-sig")
    tool.undo_last()
    assert (work / "cv2.txt").exists()


def test_cv_sorter_watcher(app):
    work = Path(tempfile.mkdtemp())
    app.settings.set("cv_sorter.watch_folder", str(work))
    app.settings.set("cv_sorter.popup", False)
    app.settings.set("cv_sorter.watch", True)
    app.show_tool("cv_sorter")
    tool = app.tools["cv_sorter"]
    assert tool.auto_running()
    (work / "new.txt").write_text(CV, encoding="utf-8")
    assert pump(app, lambda: tool.counts["saved"] == 1, 30)
    tool.stop_auto()


def test_screenshot(app):
    from PIL import Image
    app.show_tool("screenshot")
    t = app.tool("screenshot")
    from utilshub.tools.screenshot import Capture
    cap = Capture(Image.new("RGB", (50, 50), "white"), "test")
    cap.text = "Call me on +964 770 123 4567 or mail a.b@example.org"
    t.extract_into(cap)
    assert cap.values["email"] == ["a.b@example.org"]
    t.add_row(cap, {"phone": "9647701234567", "email": "a.b@example.org"})
    assert len(t.rows) == 1 and len(t.table.tree.get_children()) == 1
    t.delete_selected()
    t.table.tree.selection_set(t.table.tree.get_children())
    t.delete_selected()
    assert not t.rows
    from utilshub.tools.screenshot import CapturePopup
    p = CapturePopup(t, cap, lambda c, f: None)
    app.root.update()
    p.win.destroy()


def test_phone_leading_zero_and_whatsapp_url():
    from utilshub.core.fields import normalize_phone, strip_leading_zero_phone
    from utilshub.tools.cv_sorter import whatsapp_search_url

    assert strip_leading_zero_phone("01234") == "1234"
    assert strip_leading_zero_phone("001234") == "1234"
    assert strip_leading_zero_phone("+964 750 123 4567") == "+964 750 123 4567"
    assert normalize_phone("01234", "") == "1234"
    assert normalize_phone("0750 123 4567", "") == "750 123 4567"
    assert normalize_phone("+964 750 123 4567", "") == "+964 750 123 4567"
    assert normalize_phone("0750 123 4567", "digits", "964") == "9647501234567"
    assert normalize_phone("01234", "digits") == "1234"

    assert whatsapp_search_url("+964 750 123 4567") == "https://wa.me/9647501234567"
    assert whatsapp_search_url("0750 123 4567", "964") == "https://wa.me/9647501234567"
    assert whatsapp_search_url("750 123 4567", "964") == "https://wa.me/9647501234567"
    assert whatsapp_search_url("0750 123 4567") == "https://wa.me/7501234567"
    assert whatsapp_search_url("") == ""
    assert whatsapp_search_url("12") == ""


def test_cv_sorter_review_buttons_label_and_phone_zero_strip(app, monkeypatch):
    import webbrowser
    import utilshub.tools.cv_sorter as cv_mod
    from utilshub.tools.cv_sorter import Item

    work = Path(tempfile.mkdtemp())
    cv_path = work / "raw_scan_01.txt"
    cv_path.write_text("Jane Roe\nPhone: 01234\n", encoding="utf-8")
    sorted_dir = work / "Sorted"
    sorted_dir.mkdir()
    old_cv = sorted_dir / "Jane Roe.pdf"
    old_cv.write_bytes(b"%PDF-1.4 old")

    sheet = work / "candidates.csv"
    sheet.write_text("Name,Phone,Role\nJane Roe,9647501234567,Engineer\n", encoding="utf-8")
    names_list = work / "names.txt"
    names_list.write_text("Jane Roe\n", encoding="utf-8")
    app.settings.set("cv_sorter.watch_folder", str(work))
    app.settings.set("match.names_list_path", str(names_list))
    app.settings.set("docpacker.info_sheet", str(sheet))
    app.settings.set("match.default_country_code", "964")

    app.show_tool("cv_sorter")
    tool = app.tools["cv_sorter"]
    item = Item(cv_path, text="Jane Roe\nPhone: 01234", candidates={"name": ["Jane Roe"], "phone": ["07501234567"]})
    tool._register(item)
    tool.open_review(item)
    app.root.update()

    dlg = tool.dialog
    assert dlg is not None and dlg.winfo_exists()
    assert set(dlg.form.action_buttons) == {"name", "nationality", "phone"}
    assert dlg.form.action_buttons["name"].cget("text") == "👤"
    assert dlg.form.action_buttons["nationality"].cget("text") == "🌍"
    assert dlg.form.action_buttons["phone"].cget("text") == "💬"

    # Name check warning/status, "Open old CV", and required warnings sit directly below the last form field
    slaves = dlg.left.pack_slaves()
    assert dlg._warn_box.pack_info()["side"] == "top"
    assert slaves.index(dlg._warn_box) == slaves.index(dlg.form_host) + 1
    assert dlg._reg_row.master is dlg._warn_box
    assert dlg.warn_lbl.master is dlg._warn_box
    assert dlg.open_old_cv_btn.master is dlg._reg_row
    assert "Already in the list" in dlg.reg_lbl.cget("text")
    assert dlg._reg_row.winfo_manager() == "pack"
    assert dlg.open_old_cv_btn.winfo_manager() == "pack"

    # Clicking "Open old CV" opens the side-by-side comparison window (single match -> no compact list panel)
    from utilshub.ui.cv_compare_dialog import CvCompareDialog

    before_cmp = {str(w) for w in dlg.winfo_children()}
    dlg.open_old_cv_btn.invoke()
    app.root.update()
    cmp_wins = [w for w in dlg.winfo_children() if str(w) not in before_cmp and isinstance(w, CvCompareDialog)]
    assert len(cmp_wins) == 1
    assert cmp_wins[0].list_panel is None
    assert cmp_wins[0].match_tree is None
    cmp_wins[0].destroy()

    # When multiple stored CVs match, the comparison window shows the compact list panel
    old_cv_2 = sorted_dir / "Jane Roe Resume.pdf"
    old_cv_2.write_bytes(b"%PDF-1.4 old2")
    before_multi = {str(w) for w in dlg.winfo_children()}
    dlg.open_old_cv_btn.invoke()
    app.root.update()
    multi_wins = [w for w in dlg.winfo_children() if str(w) not in before_multi and isinstance(w, CvCompareDialog)]
    assert len(multi_wins) == 1
    assert multi_wins[0].list_panel is not None
    assert multi_wins[0].match_tree is not None
    assert len(multi_wins[0].match_tree.get_children()) == 2
    multi_wins[0].destroy()

    # Changing to a new name hides the "Open old CV" button; clearing name hides the whole row
    dlg.form.vars["name"].set("Completely New Person")
    app.root.update()
    assert "New name" in dlg.reg_lbl.cget("text")
    assert dlg._reg_row.winfo_manager() == "pack"
    assert dlg.open_old_cv_btn.winfo_manager() == ""
    dlg.form.vars["name"].set("")
    app.root.update()
    assert dlg.reg_lbl.cget("text") == ""
    assert dlg._reg_row.winfo_manager() == ""
    dlg.form.vars["name"].set("Jane Roe")
    app.root.update()
    assert "Already in the list" in dlg.reg_lbl.cget("text")
    assert dlg._reg_row.winfo_manager() == "pack"
    assert dlg.open_old_cv_btn.winfo_manager() == "pack"

    # Name-check result and old-CV alert are shown on separate lines (one never hides the other)
    from utilshub.core.registry import NameCheck
    from utilshub.tools._cv_review import StoredCvMatch

    dlg._render_reg_status(NameCheck("new", []), [StoredCvMatch(path=old_cv_2, name_score=0.9, similarity=None)])
    app.root.update()
    assert "New name" in dlg.reg_lbl.cget("text")
    assert "Old CV found" in dlg.old_cv_lbl.cget("text")
    assert dlg.reg_lbl.winfo_manager() == "pack" and dlg.old_cv_lbl.winfo_manager() == "pack"
    assert dlg.open_old_cv_btn.winfo_manager() == "pack"
    dlg._refresh(initial=True)
    app.root.update()

    # Filename preview uses "original file name -> new file name"
    lbl_text = dlg.name_lbl.cget("text")
    assert lbl_text == "raw_scan_01.txt -> Jane Roe.txt"
    assert "Will be saved as" not in lbl_text

    # Leading zero stripped on init and on edit/assign
    assert dlg.form.vars["phone"].get() == "7501234567"
    dlg.form.vars["phone"].set("01234")
    app.root.update()
    assert dlg.form.vars["phone"].get() == "1234"
    assert dlg.form.fields()["phone"] == ["1234"]
    dlg.form.assign("phone", "07501234567")
    assert dlg.form.vars["phone"].get() == "7501234567"

    # Search on WhatsApp button opens wa.me URL
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    dlg.form.action_buttons["phone"].invoke()
    assert opened == ["https://wa.me/9647501234567"]

    # Candidate info button opens the popup (falls back to docpacker.info_sheet)
    before = {str(w) for w in dlg.winfo_children()}
    dlg.form.action_buttons["name"].invoke()
    app.root.update()
    popups = [w for w in dlg.winfo_children() if str(w) not in before and isinstance(w, tk.Toplevel)]
    assert len(popups) == 1
    assert "Candidate info - Jane Roe" in popups[0].title()
    popups[0].destroy()
    dlg.destroy()


def _make_pdf(path: Path, lines: list[str]) -> None:
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 20
    doc.save(str(path))
    doc.close()


def test_cv_sorter_similarity_no_names_list_pauses_clean_mode_and_notes(app):
    """Finding a stored CV pauses clean auto-confirm even without a names list, and shows % on button & Notes."""
    work = Path(tempfile.mkdtemp())
    sorted_dir = work / "Sorted"
    sorted_dir.mkdir()
    old_cv = sorted_dir / "John Smith.txt"
    old_cv.write_text(CV, encoding="utf-8")

    incoming_cv = work / "incoming_john.txt"
    incoming_cv.write_text(CV, encoding="utf-8")

    app.settings.set("match.names_list_path", "")
    app.settings.set("cv_sorter.watch_folder", str(work))
    app.settings.set("cv_sorter.auto_mode", "clean")
    app.settings.set("cv_sorter.popup", False)
    app.show_tool("cv_sorter")
    tool = app.tools["cv_sorter"]
    tool.process_folder()

    assert pump(app, lambda: len(tool.items) == 1)
    item = next(iter(tool.items.values()))
    assert item.status == "review"
    assert item.best_similarity is not None and item.best_similarity.overall_pct == 100
    assert any("100% similar" in p for p in item.problems)

    row_vals = tool.table.tree.item(item.iid, "values")
    assert any("100% similar" in str(v) for v in row_vals)

    tool.open_review(item)
    app.root.update()
    dlg = tool.dialog
    assert dlg is not None and dlg.winfo_exists()
    assert dlg.open_old_cv_btn.winfo_manager() == "pack"
    assert "100%" in dlg.open_old_cv_btn.cget("text")
    assert "Old CV found" in dlg.old_cv_lbl.cget("text")
    assert dlg.reg_lbl.cget("text") == ""          # no names list -> no name-check line
    dlg.destroy()


def test_cv_compare_dialog_breakdown_multi_switch_and_save_keep_both(app):
    """Comparison window displays Overall/Text/Visual %, switches multi-matches live, and Save & keep both preserves both."""
    from utilshub.tools.cv_sorter import Item
    from utilshub.ui.cv_compare_dialog import CvCompareDialog

    work = Path(tempfile.mkdtemp())
    sorted_dir = work / "Sorted"
    sorted_dir.mkdir()

    base_lines = [
        "John Smith",
        "Senior Software Engineer at Acme Inc.",
        "Email: john.smith@example.com",
        "Phone: +1 415 555 0134",
        "Skills: Python, SQL, Docker, Kubernetes",
        "8 years of experience",
    ]
    old_exact = sorted_dir / "John Smith.pdf"
    _make_pdf(old_exact, base_lines)
    old_diff = sorted_dir / "John Smith Archive.pdf"
    _make_pdf(old_diff, [
        "John Smith",
        "Pastry Chef and Kitchen Manager",
        "Skills: Baking, French Pastry, Catering",
        "12 years in hospitality",
    ])
    new_pdf = work / "incoming.pdf"
    _make_pdf(new_pdf, base_lines + ["Updated 2026: Staff Platform Engineer"])

    app.settings.set("match.names_list_path", "")
    app.settings.set("cv_sorter.watch_folder", str(work))
    app.settings.set("cv_sorter.conflict", "overwrite")
    app.settings.set("cv_sorter.popup", False)
    app.show_tool("cv_sorter")
    tool = app.tools["cv_sorter"]

    item = Item(
        new_pdf,
        text="\n".join(base_lines + ["Updated 2026: Staff Platform Engineer"]),
        candidates={"name": ["John Smith"], "email": ["john.smith@example.com"], "phone": ["+1 415 555 0134"]},
    )
    tool._register(item)
    tool.open_review(item)
    dlg = tool.dialog
    assert dlg is not None

    # Wait for background similarity calculation to finish
    assert pump(app, lambda: "%" in dlg.open_old_cv_btn.cget("text"))
    assert item.best_similarity is not None
    assert item.best_similarity.overall_pct is not None
    assert item.best_similarity.text_pct is not None
    assert item.best_similarity.visual_pct is not None

    # Notes column in main table updated with similarity %
    row_vals = tool.table.tree.item(item.iid, "values")
    assert any("% similar" in str(v) for v in row_vals)

    # Open comparison window
    dlg.open_old_cv_btn.invoke()
    app.root.update()
    cmp_dlg = dlg._compare_dlg
    assert isinstance(cmp_dlg, CvCompareDialog) and cmp_dlg.winfo_exists()

    # Single-view layout (no notebook tabs), header shows Overall, Text, Visual breakdown
    assert "Overall:" in cmp_dlg.overall_lbl.cget("text") and "%" in cmp_dlg.overall_lbl.cget("text")
    assert "Text:" in cmp_dlg.text_lbl.cget("text") and "%" in cmp_dlg.text_lbl.cget("text")
    assert "Visual / Layout:" in cmp_dlg.visual_lbl.cget("text") and "%" in cmp_dlg.visual_lbl.cget("text")
    assert cmp_dlg.match_tree is not None and len(cmp_dlg.match_tree.get_children()) == 2

    # Switch to second match in compact list panel -> updates header & stored preview path
    first_overall = cmp_dlg.overall_lbl.cget("text")
    cmp_dlg.match_tree.selection_set("1")
    cmp_dlg.match_tree.event_generate("<<TreeviewSelect>>")
    app.root.update()
    assert cmp_dlg.selected_index == 1
    assert cmp_dlg.overall_lbl.cget("text") != first_overall

    # Save & keep both closes comparison window and preserves both existing and new files even under conflict="overwrite"
    cmp_dlg.save_both_btn.invoke()
    app.root.update()
    assert not cmp_dlg.winfo_exists()
    assert item.status == "saved"
    assert old_exact.exists()
    assert (sorted_dir / "John Smith (2).pdf").exists()
    if dlg.winfo_exists():
        dlg.destroy()


def test_cv_sorter_form_typing_does_not_scan_synchronously(app, monkeypatch):
    """Editing form fields must not scan stored CVs or re-check registry synchronously on the UI thread."""
    import threading
    from utilshub.tools.cv_sorter import Item

    work = Path(tempfile.mkdtemp())
    sorted_dir = work / "Sorted"
    sorted_dir.mkdir()
    old_cv = sorted_dir / "John Smith.txt"
    old_cv.write_text(CV, encoding="utf-8")
    new_cv = work / "incoming.txt"
    new_cv.write_text(CV, encoding="utf-8")

    names_list = work / "names.txt"
    names_list.write_text("John Smith\n", encoding="utf-8")
    app.settings.set("match.names_list_path", str(names_list))
    app.settings.set("cv_sorter.watch_folder", str(work))
    app.settings.set("cv_sorter.popup", False)
    app.show_tool("cv_sorter")
    tool = app.tools["cv_sorter"]

    item = Item(
        new_cv,
        text=CV,
        candidates={"name": ["Alice"], "phone": ["7501112233"], "email": ["a@b.com"], "job_title": ["Engineer"]},
    )
    tool._register(item)
    tool.open_review(item)
    dlg = tool.dialog
    assert dlg is not None
    assert pump(app, lambda: dlg._sim_after is None)

    main_thread_id = threading.get_ident()
    find_threads: list[int] = []
    orig_find = tool.find_stored_cvs

    def spy_find(*args, **kwargs):
        find_threads.append(threading.get_ident())
        return orig_find(*args, **kwargs)

    monkeypatch.setattr(tool, "find_stored_cvs", spy_find)

    reg_checks: list[str] = []
    reg = tool.registry()
    orig_check = reg.check

    def spy_check(name: str, *args, **kwargs):
        reg_checks.append(name)
        return orig_check(name, *args, **kwargs)

    monkeypatch.setattr(reg, "check", spy_check)

    # Editing non-name fields must never trigger registry check or stored CV scan
    for key, val in (("phone", "7509998877"), ("email", "new@example.com"), ("job_title", "Lead Engineer")):
        dlg.form.vars[key].set(val)
        app.root.update()
    assert reg_checks == []
    assert find_threads == []

    # Rapidly editing the name field must not scan synchronously on the main thread
    for prefix in ("J", "Jo", "Joh", "John", "John ", "John S", "John Sm", "John Smith"):
        dlg.form.vars["name"].set(prefix)
        app.root.update()
    assert find_threads == []

    # After debounce settles, lookup runs off the UI thread and updates the button with %
    assert pump(app, lambda: "%" in dlg.open_old_cv_btn.cget("text"))
    assert len(find_threads) == 1
    assert find_threads[0] != main_thread_id
    dlg.destroy()
