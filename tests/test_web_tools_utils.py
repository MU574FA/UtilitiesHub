"""Comprehensive integration tests for Milestone M3B: Utilities, Extract, Match & Automation Tool APIs."""
from __future__ import annotations

import base64
import http.client
import io
import json
import shutil
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utilshub.core import printing as P  # noqa: E402
from utilshub.core.mrz import check_digit as mrz_check  # noqa: E402
from utilshub.web import context as ctx_mod  # noqa: E402
from utilshub.web import server  # noqa: E402
from utilshub.web.tools import (  # noqa: E402
    automation_api,
    cleanup_api,
    extract_api,
    file_picker_api,
    match_api,
    pdf_desk_api,
)

try:
    import pymupdf as fitz
except ImportError:
    import fitz  # type: ignore


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "uh_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("UTILSHUB_HOME", str(home))
    return home


@pytest.fixture
def web_srv(isolated_home):
    ctx = ctx_mod.WebAppContext(isolated_home / "settings.json")
    srv = server.create_server(ctx=ctx, host="127.0.0.1", port=0)
    # Register M3B modules only if tools/__init__.py did not already register them
    for ctl_id, mod in (
        ("file_picker", file_picker_api),
        ("duplicates", cleanup_api),
        ("pdf_desk", pdf_desk_api),
        ("screenshot", extract_api),
        ("name_matcher", match_api),
        ("workflows", automation_api),
    ):
        if ctl_id not in ctx.controllers:
            mod.register_routes(srv.router, ctx)

    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield srv, ctx, port
    ctx.shutdown()
    srv.shutdown()
    srv.server_close()
    t.join(timeout=2.0)


def _req(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    json_body=None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
):
    hdrs: dict[str, str] = dict(headers or {})
    if token is not None:
        hdrs["X-UtilsHub-Token"] = token
    body = raw_body
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, resp_headers, data


def _json(port: int, method: str, path: str, token: str, json_body=None):
    st, hdrs, raw = _req(port, method, path, token=token, json_body=json_body)
    return st, hdrs, json.loads(raw.decode("utf-8"))


def _multipart_upload(port: int, path: str, token: str, field_name: str, filename: str, payload: bytes, ctype: str):
    boundary = "----UtilsHubM3BBoundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8") + payload + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return _req(
        port,
        "POST",
        path,
        token=token,
        raw_body=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )


def _make_pdf(path: Path, texts: list[str]) -> Path:
    doc = fitz.open()
    for txt in texts:
        pg = doc.new_page(width=400, height=500)
        pg.insert_text((40, 80), txt, fontsize=14)
    doc.save(str(path))
    doc.close()
    return path


def _make_image(path: Path, color=(240, 240, 240), size=(240, 160), draw_box: bool = True) -> Path:
    im = Image.new("RGB", size, color)
    if draw_box:
        d = ImageDraw.Draw(im)
        d.rectangle([20, 20, size[0] - 20, size[1] - 20], outline=(20, 20, 20), width=4)
        d.text((35, 50), "UtilsHub Test", fill=(10, 10, 10))
    im.save(str(path))
    return path


def _make_xlsx(path: Path, sheets: dict[str, list[list]]) -> Path:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
    wb.save(str(path))
    return path


# --------------------------------------------------------------------------- Tk-free Boundary
def test_m3b_tk_free_controllers(web_srv):
    _srv, ctx, _port = web_srv
    assert tk._default_root is None
    for mod_name in (
        "utilshub.web.tools.file_picker_api",
        "utilshub.web.tools.cleanup_api",
        "utilshub.web.tools.pdf_desk_api",
        "utilshub.web.tools.extract_api",
        "utilshub.web.tools.match_api",
        "utilshub.web.tools.automation_api",
    ):
        mod = sys.modules[mod_name]
        assert "tkinter" not in mod.__dict__
        assert "ttk" not in mod.__dict__
    expected_ids = {
        "file_picker",
        "duplicates",
        "scan_cleaner",
        "pdf_desk",
        "screenshot",
        "ocr_match",
        "passport",
        "similarity_search",
        "badge_extractor",
        "name_matcher",
        "sheet_sync",
        "workflows",
        "autopilot",
        "history",
    }
    assert expected_ids.issubset(set(ctx.controllers))


# --------------------------------------------------------------------------- File Picker & Print Center
def test_file_picker_and_print_center(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    src = tmp_path / "fp_src"
    dst = tmp_path / "fp_dst"
    src.mkdir()
    _make_pdf(src / "Alice Smith CV.pdf", ["Alice Smith Resume"])
    shutil.copy2(src / "Alice Smith CV.pdf", src / "Alice Smith CV_dup.pdf")
    (src / "Bob Jones.txt").write_text("Bob Jones notes", encoding="utf-8")

    # Upload names spreadsheet needing column selection first
    xlsx_path = _make_xlsx(
        tmp_path / "names.xlsx",
        {"Staff": [["ID", "Full Name"], [1, "Alice Smith"], [2, "Missing Person"]]},
    )
    st, _, res = _json(
        port, "POST", "/api/tools/file_picker/names/from-file", tok, {"path": str(xlsx_path)}
    )
    assert st == 200
    assert res["needs_column"] is True
    assert res["headers"] == ["ID", "Full Name"]

    st, _, res = _json(
        port,
        "POST",
        "/api/tools/file_picker/names/from-file",
        tok,
        {"path": str(xlsx_path), "sheet": "Staff", "column": "Full Name"},
    )
    assert st == 200 and res["needs_column"] is False
    assert res["names"] == ["Alice Smith", "Missing Person"]

    # Preview
    st, _, res = _json(
        port,
        "POST",
        "/api/tools/file_picker/preview",
        tok,
        {"source": str(src), "mode": "contains"},
    )
    assert st == 200
    assert len(res["rows"]) == 2
    assert res["missing"] == ["Missing Person"]

    # Toggle one row off, apply copy, undo
    first_id = res["rows"][0]["id"]
    st, _, tog = _json(port, "POST", "/api/tools/file_picker/toggle-row", tok, {"id": first_id})
    assert st == 200 and tog["selected_count"] == 1

    st, _, app = _json(
        port,
        "POST",
        "/api/tools/file_picker/apply",
        tok,
        {"dest": str(dst), "action": "copy"},
    )
    assert st == 200 and app["applied"] == 1
    assert len(list(dst.iterdir())) == 1

    st, _, undo = _json(port, "POST", "/api/tools/file_picker/undo", tok, {})
    assert st == 200 and not list(dst.iterdir())

    # Export missing & add-to-file (dual save -> staged download_url)
    st, _, exp = _json(port, "POST", "/api/tools/file_picker/export-missing", tok, {})
    assert st == 200 and Path(exp["path"]).is_file() and exp["download_url"].startswith("/api/fs/download")

    st, _, add_csv = _json(port, "POST", "/api/tools/file_picker/add-to-file", tok, {})
    assert st == 200 and add_csv["added"] >= 2 and Path(add_csv["path"]).is_file()

    # Duplicates inside source
    st, _, dup = _json(port, "POST", "/api/tools/file_picker/duplicates", tok, {"source": str(src)})
    assert st == 200 and dup["groups_count"] == 1

    # Print Center
    with patch.object(
        P,
        "list_printers",
        return_value=[P.PrinterInfo(name="MockPrinter", is_default=True, status="Ready")],
    ), patch.object(P, "default_printer", return_value="MockPrinter"):
        st, _, pr = _json(port, "GET", "/api/print/printers", tok)
        assert st == 200 and pr["default_printer"] == "MockPrinter"

        st, _, ps = _json(port, "GET", "/api/print/settings", tok)
        assert st == 200 and "settings" in ps

        st, _, saved_ps = _json(
            port,
            "POST",
            "/api/print/settings",
            tok,
            {"settings": {"printer": "MockPrinter", "copies": 2, "nup": 2}},
        )
        assert st == 200 and saved_ps["settings"]["nup"] == 2

    st, _, prev = _json(
        port,
        "POST",
        "/api/print/preview/build",
        tok,
        {"items": [{"path": str(src / "Alice Smith CV.pdf"), "label": "Alice", "enabled": True}]},
    )
    assert st == 200 and prev["total_sheets"] >= 1 and Path(prev["pdf_path"]).is_file()

    st, _, spdf = _json(port, "POST", "/api/print/save-pdf", tok, {})
    assert st == 200 and Path(spdf["path"]).is_file()

    with patch.object(
        P,
        "print_batch",
        return_value=P.PrintSummary(total_files=1, printed_files=1, failed_files=0, total_sheets=1),
    ):
        st, _, pstart = _json(port, "POST", "/api/print/start", tok, {})
        assert st == 200 and pstart["printed_files"] == 1

        st, _, qprint = _json(
            port,
            "POST",
            "/api/print/quick-print",
            tok,
            {"printer": "MockPrinter", "paths": [str(src / "Alice Smith CV.pdf")]},
        )
        assert st == 200 and qprint["printed_files"] == 1

    with patch.object(P, "print_test_page") as m_test, patch.object(
        P, "list_print_jobs", return_value=[P.PrintJobInfo(job_id=42, document="Doc", pages=1, status="Queued")]
    ), patch.object(P, "cancel_print_job") as m_cancel, patch.object(
        P, "pause_printer"
    ) as m_pause, patch.object(P, "open_printer_queue") as m_q, patch.object(
        P, "open_printer_properties"
    ) as m_props:
        assert _json(port, "POST", "/api/print/test-page", tok, {"printer": "MockPrinter"})[0] == 200
        assert _json(port, "GET", "/api/print/spool-jobs?printer=MockPrinter", tok)[2]["jobs"][0]["job_id"] == 42
        assert _json(port, "POST", "/api/print/spool-cancel", tok, {"printer": "MockPrinter", "job_id": 42})[0] == 200
        assert _json(port, "POST", "/api/print/printer-pause", tok, {"printer": "MockPrinter", "pause": True})[0] == 200
        assert _json(port, "POST", "/api/print/printer-queue", tok, {"printer": "MockPrinter"})[0] == 200
        assert _json(port, "POST", "/api/print/printer-props", tok, {"printer": "MockPrinter"})[0] == 200
        m_test.assert_called_once()
        m_cancel.assert_called_once_with("MockPrinter", 42)
        m_pause.assert_called_once_with("MockPrinter", True)
        m_q.assert_called_once()
        m_props.assert_called_once()

    assert _json(port, "POST", "/api/print/cancel", tok, {})[0] == 200


# --------------------------------------------------------------------------- Clean-up (Duplicates & Scan Cleaner + CleanEditor)
def test_cleanup_duplicates_and_scan_cleaner(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    dup_dir = tmp_path / "dups"
    dup_dir.mkdir()
    _make_pdf(dup_dir / "doc_a.pdf", ["Identical Content Page"])
    _make_pdf(dup_dir / "doc_b.pdf", ["Identical Content Page"])

    st, _, res = _json(
        port, "POST", "/api/tools/duplicates/sources", tok, {"action": "add", "paths": [str(dup_dir)]}
    )
    assert st == 200 and str(dup_dir) in res["settings"]["sources"]

    st, _, res = _json(port, "POST", "/api/tools/duplicates/scan", tok, {"mode": "assisted"})
    assert st == 200 and len(res["groups"]) == 1 and res["ticked_count"] == 1

    # Untick, tick-confident, keep swap, export, apply, undo
    assert _json(port, "POST", "/api/tools/duplicates/untick-all", tok, {})[2]["ticked_count"] == 0
    st, _, res = _json(port, "POST", "/api/tools/duplicates/tick-confident", tok, {})
    assert st == 200 and res["ticked_count"] == 1

    dup_member_id = res["groups"][0]["members"][0]["id"]
    dup_member_path = res["groups"][0]["members"][0]["path"]
    st, _, res = _json(port, "POST", "/api/tools/duplicates/keep", tok, {"id": dup_member_id})
    assert st == 200 and res["groups"][0]["keeper"]["path"] == dup_member_path

    assert _json(port, "POST", "/api/tools/duplicates/tick-confident", tok, {})[2]["ticked_count"] == 1
    assert _json(port, "POST", "/api/tools/duplicates/export-report", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/duplicates/add-to-file", tok, {})[0] == 200

    st, _, app = _json(port, "POST", "/api/tools/duplicates/apply", tok, {})
    assert st == 200 and app["moved"] == 1

    st, _, undo = _json(port, "POST", "/api/tools/duplicates/undo", tok, {})
    assert st == 200 and undo["restored"] == 1

    # Scan Cleaner & CleanEditor
    scan_dir = tmp_path / "scans"
    scan_dir.mkdir()
    img_path = _make_image(scan_dir / "scan1.png")

    st, _, res = _json(port, "POST", "/api/tools/scan_cleaner/preset", tok, {"preset": "bw"})
    assert st == 200 and res["settings"]["enhance"] == "bw"

    st, _, res = _json(
        port, "POST", "/api/tools/scan_cleaner/add-paths", tok, {"paths": [str(img_path)], "skip_on_add": True}
    )
    assert st == 200 and len(res["entries"]) == 1
    iid = res["entries"][0]["id"]

    st, _, res = _json(port, "POST", "/api/tools/scan_cleaner/analyse", tok, {"ids": [iid]})
    assert st == 200 and res["entries"][0]["status"] == "analysed"

    # CleanEditor endpoints
    st, _, ed = _json(port, "GET", f"/api/tools/scan_cleaner/editor/{iid}/page/0?view=edit", tok)
    assert st == 200 and ed["image_base64"] and ed["pages"] == 1

    st, _, ed = _json(
        port,
        "POST",
        f"/api/tools/scan_cleaner/editor/{iid}/page/0/edit",
        tok,
        {"rot": 90, "skew": 1.5, "crop": [0.1, 0.1, 0.9, 0.9], "brightness": 10},
    )
    assert st == 200 and ed["edit"]["rot"] == 90 and ed["edit"]["skew"] == 1.5

    st, _, dtilt = _json(port, "POST", f"/api/tools/scan_cleaner/editor/{iid}/detect-tilt", tok, {"page": 0})
    assert st == 200 and "detected_skew" in dtilt

    assert _json(port, "POST", f"/api/tools/scan_cleaner/editor/{iid}/apply-all", tok, {"page": 0})[0] == 200
    st, _, rst = _json(port, "POST", f"/api/tools/scan_cleaner/editor/{iid}/reset-page", tok, {"page": 0})
    assert st == 200 and rst["edit"]["rot"] is None

    # Clean all & undo
    out_dir = tmp_path / "scans_out"
    st, _, cln = _json(
        port,
        "POST",
        "/api/tools/scan_cleaner/clean-all",
        tok,
        {"ids": [iid], "output": "folder", "folder": str(out_dir)},
    )
    assert st == 200 and cln["cleaned"] == 1 and Path(cln["outputs"][0]).is_file()

    st, _, sc_undo = _json(port, "POST", "/api/tools/scan_cleaner/undo", tok, {})
    assert st == 200 and sc_undo["removed"] == 1 and not Path(cln["outputs"][0]).exists()

    assert _json(port, "POST", "/api/tools/scan_cleaner/reset-edits", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/scan_cleaner/remove", tok, {"ids": [iid]})[2]["entries"] == []
    assert _json(port, "POST", "/api/tools/scan_cleaner/clear", tok, {})[0] == 200


# --------------------------------------------------------------------------- PDF Desk
def test_pdf_desk(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    p1 = _make_pdf(tmp_path / "10_file.pdf", ["P1-A", "P1-B", "P1-C"])
    p2 = _make_pdf(tmp_path / "2_file.pdf", ["P2-A"])

    st, _, res = _json(port, "POST", "/api/tools/pdf_desk/add-paths", tok, {"paths": [str(p1), str(p2)]})
    assert st == 200 and res["page_count"] == 4

    assert _json(port, "POST", "/api/tools/pdf_desk/sort-by-name", tok, {})[2]["items"][0]["file"] == "2_file.pdf"
    assert _json(port, "POST", "/api/tools/pdf_desk/reverse", tok, {})[2]["items"][0]["file"] == "10_file.pdf"

    first_id = res["items"][0]["id"]
    st, _, rot = _json(port, "POST", "/api/tools/pdf_desk/rotate", tok, {"ids": [first_id], "delta": 90})
    assert st == 200 and any(it["id"] == first_id and it["rotation"] == 90 for it in rot["items"])

    # Reorder
    cur_ids = [it["id"] for it in rot["items"]]
    st, _, reord = _json(
        port, "POST", "/api/tools/pdf_desk/reorder", tok, {"order": list(reversed(cur_ids))}
    )
    assert st == 200 and [it["id"] for it in reord["items"]] == list(reversed(cur_ids))

    # Extract selected
    st, _, ext = _json(port, "POST", "/api/tools/pdf_desk/extract-selected", tok, {"ids": [cur_ids[0]]})
    assert st == 200 and ext["pages"] == 1 and Path(ext["path"]).is_file()

    # Merge & save
    st, _, merged = _json(port, "POST", "/api/tools/pdf_desk/merge-save", tok, {"page_numbers": "Page {n}"})
    assert st == 200 and merged["pages"] == 4 and Path(merged["path"]).is_file()

    # Split ranges & split every
    st, _, spl1 = _json(port, "POST", "/api/tools/pdf_desk/split-ranges", tok, {"ranges": "1-2, 3-4"})
    assert st == 200 and spl1["count"] == 2

    st, _, spl2 = _json(port, "POST", "/api/tools/pdf_desk/split-every", tok, {"every": 2})
    assert st == 200 and spl2["count"] == 2

    # Delete page, keep selected, remove files, clear
    st, _, dpg = _json(port, "POST", "/api/tools/pdf_desk/delete-pages", tok, {"ids": [reord["items"][-1]["id"]]})
    assert st == 200 and dpg["page_count"] == 3

    keep_ids = [it["id"] for it in dpg["items"][:2]]
    st, _, kept = _json(port, "POST", "/api/tools/pdf_desk/keep-selected", tok, {"ids": keep_ids})
    assert st == 200 and kept["page_count"] == 2

    assert _json(port, "POST", "/api/tools/pdf_desk/remove-files", tok, {"paths": [str(p1)]})[0] == 200
    assert _json(port, "POST", "/api/tools/pdf_desk/clear", tok, {})[2]["page_count"] == 0


# --------------------------------------------------------------------------- Extract Hub
def test_extract_screenshot_ocr_passport(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    # 1. Screenshot Extractor (mock OCR)
    img_path = _make_image(tmp_path / "shot.png")
    img_b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")

    with patch("utilshub.core.ocr.safe_ocr", return_value="Name: Sara Ali\nPhone: 07701234567\nEmail: sara@example.com"):
        st, _, res = _json(
            port,
            "POST",
            "/api/tools/screenshot/paste-clipboard",
            tok,
            {"image_base64": img_b64, "source": "browser"},
        )
        assert st == 200 and res["capture"]["text"].startswith("Name: Sara Ali")
        cap_id = res["capture"]["id"]

        st, _, rot = _json(
            port, "POST", "/api/tools/screenshot/capture/rotate", tok, {"capture_id": cap_id, "deg": 90}
        )
        assert st == 200

    st, _, rerun = _json(
        port,
        "POST",
        "/api/tools/screenshot/capture/rerun",
        tok,
        {"capture_id": cap_id, "text": "Sara Ali\n+9647701234567\nsara@example.com"},
    )
    assert st == 200 and "sara@example.com" in rerun["capture"]["joined"].get("email", "")

    st, _, rcopy = _json(
        port,
        "POST",
        "/api/tools/screenshot/capture/render-copy",
        tok,
        {"fields": {"phone": "07701234567", "email": "sara@example.com"}},
    )
    assert st == 200 and "07701234567\tsara@example.com" in rcopy["text"]

    st, _, acc = _json(
        port,
        "POST",
        "/api/tools/screenshot/capture/accept",
        tok,
        {"capture_id": cap_id, "values": {"name": "Sara Ali", "phone": "07701234567", "email": "sara@example.com"}},
    )
    assert st == 200 and acc["state"]["row_count"] == 1
    row_id = acc["row"]["_id"]

    st, _, upd = _json(
        port, "PUT", f"/api/tools/screenshot/row/{row_id}", tok, {"values": {"name": "Sara A."}}
    )
    assert st == 200 and upd["row"]["name"] == "Sara A."

    st, _, mat = _json(port, "POST", "/api/tools/screenshot/copy-matrix", tok, {})
    assert st == 200 and "sara@example.com" in mat["text"] and "07701234567" in mat["text"]

    st, _, exp = _json(port, "POST", "/api/tools/screenshot/export", tok, {"format": "csv"})
    assert st == 200 and Path(exp["path"]).is_file()

    assert _json(port, "POST", "/api/tools/screenshot/watch/toggle", tok, {"enabled": True})[2]["watching"] is True
    assert _json(port, "POST", "/api/tools/screenshot/watch/toggle", tok, {"enabled": False})[2]["watching"] is False
    assert _json(port, "POST", "/api/tools/screenshot/delete-rows", tok, {"ids": [row_id]})[2]["row_count"] == 0
    assert _json(port, "POST", "/api/tools/screenshot/clear", tok, {})[0] == 200

    # 2. OCR & Match
    pdf_path = _make_pdf(tmp_path / "contract.pdf", ["Employee: Tariq Hassan\nID: 123456789\nLocation: Baghdad"])
    st, _, om = _json(port, "POST", "/api/tools/ocr_match/add-paths", tok, {"paths": [str(pdf_path)]})
    assert st == 200 and len(om["docs"]) == 1

    st, _, omf = _json(
        port, "POST", "/api/tools/ocr_match/find", tok, {"mode": "regex", "patterns": r"\b\d{9}\b"}
    )
    assert st == 200 and len(omf["hits"]) == 1 and omf["hits"][0]["found"] == "123456789"
    assert _json(port, "POST", "/api/tools/ocr_match/save-text", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/ocr_match/add-to-file", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/ocr_match/clear", tok, {})[2]["docs"] == []

    # 3. Passport & MRZ
    l1 = "P<UTOERIKSSON<<ANNA<MARIA<<<<<<<<<<<<<<<<<<<"
    num = "L898902C3"
    dob = "740812"
    exp_d = "320415"
    p_no = f"{num}{mrz_check(num)}"
    b_d = f"{dob}{mrz_check(dob)}"
    e_d = f"{exp_d}{mrz_check(exp_d)}"
    pers = "ZE184226B<<<<<"
    pers_c = f"{pers}{mrz_check(pers)}"
    comp = f"{p_no}{b_d}{e_d}{pers_c}"
    l2 = f"{p_no}UTO{b_d}F{e_d}{pers_c}{mrz_check(comp)}"
    mrz_txt = f"{l1}\n{l2}"

    st, _, pm = _json(port, "POST", "/api/tools/passport/check-mrz", tok, {"text": mrz_txt})
    assert st == 200 and pm["summary"]["surname"] == "ERIKSSON" and pm["summary"]["mrz"] == "valid"

    pass_txt = tmp_path / "passport.txt"
    pass_txt.write_text(mrz_txt, encoding="utf-8")
    st, _, pa = _json(port, "POST", "/api/tools/passport/add-paths", tok, {"paths": [str(pass_txt)]})
    assert st == 200 and len(pa["rows"]) == 1
    assert _json(port, "POST", "/api/tools/passport/add-to-file", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/passport/clear", tok, {})[2]["rows"] == []


def test_extract_similarity_search_and_badge_extractor(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    # 4. Similarity Search + Cache Manager
    corp = tmp_path / "corpus"
    corp.mkdir()
    doc1 = _make_pdf(corp / "invoice_jan.pdf", ["Invoice #9981 for ACME Industrial Supplies Baghdad"])
    doc2 = _make_pdf(corp / "memo.pdf", ["Weekly safety checklist for warehouse staff"])

    st, _, res = _json(
        port, "POST", "/api/tools/similarity_search/sources", tok, {"action": "add", "paths": [str(corp)]}
    )
    assert st == 200 and res["state"]["active_count"] == 2

    st, _, pasted = _json(
        port,
        "POST",
        "/api/tools/similarity_search/add-pasted",
        tok,
        {"title": "Snippet", "text": "ACME Industrial Supplies delivery note"},
    )
    assert st == 200 and pasted["state"]["active_count"] == 3

    st, _, srch = _json(
        port, "POST", "/api/tools/similarity_search/search", tok, {"query": "ACME Industrial", "threshold": 40}
    )
    assert st == 200 and len(srch["hits"]) >= 1

    hit = srch["hits"][0]
    import urllib.parse

    enc_np = urllib.parse.quote(hit["norm_path"], safe="")
    st, _, doc_info = _json(
        port, "GET", f"/api/tools/similarity_search/doc/{enc_np}?hit_id={hit['id']}", tok
    )
    assert st == 200 and "ACME" in doc_info["display_text"]

    # Query by path & clipboard image
    st, _, qpath = _json(
        port, "POST", "/api/tools/similarity_search/search-by-paths", tok, {"paths": [str(doc1)]}
    )
    assert st == 200

    qimg = _make_image(tmp_path / "qimg.png")
    qb64 = base64.b64encode(qimg.read_bytes()).decode("ascii")
    with patch("utilshub.core.ocr.ocr_image", return_value="ACME Industrial"):
        st, _, pqi = _json(
            port, "POST", "/api/tools/similarity_search/paste-query-image", tok, {"image_base64": qb64}
        )
        assert st == 200 and pqi["ocr_text"] == "ACME Industrial"

    # Copy matching files & undo
    copy_dest = tmp_path / "sim_copied"
    st, _, cp = _json(
        port, "POST", "/api/tools/similarity_search/copy-files", tok, {"paths": [str(doc1)], "dest_dir": str(copy_dest)}
    )
    assert st == 200 and len(cp["copied"]) == 1
    assert _json(port, "POST", "/api/tools/similarity_search/undo-copy", tok, {})[2]["removed"] == 1

    assert _json(port, "POST", "/api/tools/similarity_search/export-excel", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/similarity_search/add-to-file", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/similarity_search/save-doc-text", tok, {"path": str(doc1)})[0] == 200

    st, _, sent = _json(
        port, "POST", "/api/tools/similarity_search/send-to", tok, {"target_id": "pdf_desk", "paths": [str(doc2)]}
    )
    assert st == 200 and sent["navigate"]["tool"] == "pdf_desk"

    # Cache Manager
    st, _, clist = _json(port, "GET", "/api/tools/similarity_search/cache/list", tok)
    assert st == 200 and clist["stats"]["docs"] >= 2
    assert _json(port, "POST", "/api/tools/similarity_search/cache/export", tok, {"format": "json"})[0] == 200
    assert _json(port, "POST", "/api/tools/similarity_search/cache/prune", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/similarity_search/cache/delete", tok, {"norm_paths": [clist["docs"][0]["norm_path"]]})[0] == 200
    assert _json(port, "POST", "/api/tools/similarity_search/cache/clear", tok, {})[2]["stats"]["docs"] == 0

    # 5. Badge Extractor
    badge_in = tmp_path / "badges_in"
    badge_out = tmp_path / "badges_out"
    cv_dir = tmp_path / "cvs"
    badge_in.mkdir()
    cv_dir.mkdir()
    bimg = _make_image(badge_in / "badge01.png")
    _make_pdf(cv_dir / "Ali Hassan CV.pdf", ["Ali Hassan Resume"])
    cand_xlsx = _make_xlsx(tmp_path / "candidates.xlsx", {"Sheet1": [["Name", "Badge"], ["Ali Hassan", "105"]]})

    # Configure badge_extractor settings via /api/settings/set
    _json(
        port,
        "POST",
        "/api/settings/set",
        tok,
        {
            "updates": {
                "badge_extractor.input_folder": str(badge_in),
                "badge_extractor.output_folder": str(badge_out),
                "badge_extractor.cv_folder": str(cv_dir),
                "badge_extractor.info_sheet": str(cand_xlsx),
                "badge_extractor.action": "copy",
            }
        },
    )

    from utilshub.core import badges as B

    fake_badge = B.BadgeData(
        ar_name="علي حسن",
        en_name="Ali Hassan",
        job_title="مهندس",
        badge_no="105",
        raw_text="علي حسن\nمهندس\n105",
        ocr_source="test",
    )
    with patch.object(B, "extract_badge", return_value=fake_badge):
        st, _, bres = _json(port, "POST", "/api/tools/badge_extractor/scan", tok, {})
        assert st == 200 and len(bres["items"]) == 1
        bid = bres["items"][0]["id"]

        assert _json(port, "POST", f"/api/tools/badge_extractor/select/{bid}", tok, {})[0] == 200
        assert _json(port, "POST", f"/api/tools/badge_extractor/reocr/{bid}", tok, {})[0] == 200
        assert _json(port, "POST", f"/api/tools/badge_extractor/rotate/{bid}", tok, {"deg": 90})[2]["item"]["rotation"] == 90

    st, _, bupd = _json(port, "POST", f"/api/tools/badge_extractor/update/{bid}", tok, {"badge_no": "105"})
    assert st == 200 and bupd["item"]["badge_no"] == "105"

    assert _json(port, "POST", f"/api/tools/badge_extractor/swap/{bid}", tok, {})[2]["item"]["ar_name"] == "مهندس"
    assert _json(port, "POST", f"/api/tools/badge_extractor/swap/{bid}", tok, {})[2]["item"]["ar_name"] == "علي حسن"
    assert _json(port, "POST", f"/api/tools/badge_extractor/retransliterate/{bid}", tok, {})[0] == 200

    st, _, chk = _json(port, "POST", f"/api/tools/badge_extractor/check-matches/{bid}", tok, {})
    assert st == 200 and len(chk["item"]["matches"]) >= 1
    assert _json(port, "POST", f"/api/tools/badge_extractor/apply-match/{bid}", tok, {"match_index": 0})[0] == 200

    st, _, cinfo = _json(port, "POST", "/api/tools/badge_extractor/candidate-info", tok, {"id": bid})
    assert st == 200 and len(cinfo["hits"]) >= 1

    st, _, fcvs = _json(port, "POST", "/api/tools/badge_extractor/find-cvs", tok, {"id": bid})
    assert st == 200 and len(fcvs["hits"]) == 1

    st, _, bsave = _json(port, "POST", f"/api/tools/badge_extractor/save/{bid}", tok, {})
    assert st == 200 and bsave["status"] == "saved" and Path(bsave["saved_path"]).is_file()

    st, _, bexp = _json(port, "POST", "/api/tools/badge_extractor/export-csv", tok, {})
    assert st == 200 and bexp["added"] == 1

    st, _, bundo = _json(port, "POST", "/api/tools/badge_extractor/undo", tok, {})
    assert st == 200 and not Path(bsave["saved_path"]).exists()

    assert _json(port, "POST", "/api/tools/badge_extractor/watch/toggle", tok, {"enabled": True})[2]["watching"] is True
    assert _json(port, "POST", "/api/tools/badge_extractor/watch/toggle", tok, {"enabled": False})[2]["watching"] is False
    assert _json(port, "POST", f"/api/tools/badge_extractor/skip/{bid}", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/badge_extractor/clear-done", tok, {})[2]["items"] == []
    assert _json(port, "POST", "/api/tools/badge_extractor/clear-all", tok, {})[0] == 200


# --------------------------------------------------------------------------- Match & Sync
def test_match_and_sync(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    list_a = _make_xlsx(tmp_path / "list_a.xlsx", {"Names": [["Name"], ["Mohammed Ali"], ["Muhammed Ali"], ["Unknown Person"]]})
    list_b = _make_xlsx(tmp_path / "list_b.xlsx", {"Ref": [["Employee"], ["Muhammad Ali"], ["Sara Hassan"]]})

    st, _, insp = _json(port, "POST", "/api/sheets/inspect", tok, {"path": str(list_b)})
    assert st == 200 and insp["sheets"] == ["Ref"] and insp["guessed_name_column"] == "Employee"

    # Name Matcher
    st, _, cmp_res = _json(
        port,
        "POST",
        "/api/tools/name_matcher/compare",
        tok,
        {"a_mode": "file", "a_path": str(list_a), "b_path": str(list_b), "threshold": 70},
    )
    assert st == 200 and cmp_res["total_rows"] == 3

    st, _, dup_res = _json(port, "POST", "/api/tools/name_matcher/duplicates", tok, {})
    assert st == 200 and dup_res["count"] >= 1

    st, _, man = _json(
        port, "POST", "/api/tools/name_matcher/manual-match", tok, {"a_index": 2, "b_index": 1}
    )
    assert st == 200 and man["rows"][2]["manual"] is True and man["rows"][2]["b"] == "Sara Hassan"

    st, _, clr = _json(port, "POST", "/api/tools/name_matcher/clear-choice", tok, {"a_index": 2})
    assert st == 200 and clr["rows"][2]["status"] == "none"

    assert _json(port, "POST", "/api/tools/name_matcher/rebuild", tok, {"one_to_one": False})[0] == 200
    assert _json(port, "POST", "/api/tools/name_matcher/export", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/name_matcher/add-to-file", tok, {})[0] == 200

    # Sheet Sync
    old_xlsx = _make_xlsx(
        tmp_path / "old.xlsx",
        {"Staff": [["ID", "Name", "Phone"], ["E01", "Ali", "111"], ["E02", "Omar", "222"]]},
    )
    new_xlsx = _make_xlsx(
        tmp_path / "new.xlsx",
        {"Staff": [["ID", "Name", "Phone"], ["E01", "Ali", "999"], ["E03", "Zaid", "333"]]},
    )

    st, _, ssp = _json(
        port,
        "POST",
        "/api/tools/sheet_sync/preview",
        tok,
        {"old_path": str(old_xlsx), "new_path": str(new_xlsx), "key": "ID", "columns": ["Name", "Phone"]},
    )
    assert st == 200 and ssp["stats"]["cells"] == 1 and ssp["stats"]["added"] == 1 and ssp["stats"]["missing"] == 1

    assert _json(port, "POST", "/api/tools/sheet_sync/toggle", tok, {"index": 0})[2]["changes"][0]["accepted"] is False
    assert _json(port, "POST", "/api/tools/sheet_sync/set-all", tok, {"accepted": True})[2]["changes"][0]["accepted"] is True

    st, _, applied = _json(port, "POST", "/api/tools/sheet_sync/apply", tok, {})
    assert st == 200 and Path(applied["path"]).is_file()
    assert _json(port, "POST", "/api/tools/sheet_sync/export-log", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/sheet_sync/add-log", tok, {})[0] == 200


# --------------------------------------------------------------------------- Automation (Workflows, Autopilot, History)
def test_automation_workflows_autopilot_history(web_srv, tmp_path):
    srv, ctx, port = web_srv
    tok = srv.session_token

    wf_in = tmp_path / "wf_in"
    wf_out = tmp_path / "wf_out"
    wf_in.mkdir()
    wf_out.mkdir()
    sample = wf_in / "note.txt"
    sample.write_text("hello workflow", encoding="utf-8")

    st, _, wf_state = _json(port, "GET", "/api/tools/workflows/state", tok)
    assert st == 200 and len(wf_state["templates"]) >= 1 and "given" in wf_state["bricks"]

    # Build, validate, save, run, export, import, delete
    wf_def = {
        "name": "Copy Text Files",
        "description": "Test workflow",
        "output_folder": str(wf_out),
        "steps": [
            {"brick": "given", "params": {}, "enabled": True},
            {"brick": "to_folder", "params": {"dest": str(wf_out), "action": "copy"}, "enabled": True},
        ],
    }
    st, _, val = _json(port, "POST", "/api/tools/workflows/validate", tok, {"workflow": wf_def})
    assert st == 200 and val["valid"] is True

    st, _, saved = _json(port, "POST", "/api/tools/workflows/save", tok, {"workflow": wf_def})
    assert st == 200 and "Copy Text Files" in saved["saved_names"]

    st, _, run_res = _json(
        port, "POST", "/api/tools/workflows/run", tok, {"inputs": [str(sample)], "preview": False}
    )
    assert st == 200 and run_res["report"]["ok"] is True and (wf_out / "note.txt").is_file()

    st, _, exp = _json(port, "POST", "/api/tools/workflows/export", tok, {})
    assert st == 200 and Path(exp["path"]).is_file()

    st, _, imp = _json(port, "POST", "/api/tools/workflows/import", tok, {"path": exp["path"]})
    assert st == 200 and imp["dirty"] is True

    assert _json(port, "POST", "/api/tools/workflows/load", tok, {"name": "Copy Text Files"})[0] == 200
    assert _json(port, "POST", "/api/tools/workflows/new", tok, {})[0] == 200

    # Autopilot
    trig_dir = tmp_path / "trig_watch"
    trig_dir.mkdir()
    (trig_dir / "auto.txt").write_text("trigger sample", encoding="utf-8")

    st, _, tsave = _json(
        port,
        "POST",
        "/api/tools/autopilot/trigger/save",
        tok,
        {
            "name": "Watch TXT",
            "folder": str(trig_dir),
            "workflow": "Copy Text Files",
            "extensions": "txt",
            "quiet_seconds": 0.2,
            "enabled": True,
        },
    )
    assert st == 200
    tid = tsave["trigger"]["id"]

    st, _, ttest = _json(port, "POST", f"/api/tools/autopilot/trigger/{tid}/test", tok, {})
    assert st == 200 and ttest["report"]["ok"] is True

    st, _, ttog = _json(port, "POST", f"/api/tools/autopilot/trigger/{tid}/toggle", tok, {"enabled": True})
    assert st == 200 and ttog["running_count"] == 1
    assert _json(port, "GET", f"/api/tools/autopilot/trigger/{tid}/handled", tok)[0] == 200
    assert _json(port, "POST", "/api/tools/autopilot/trigger/resume-paused", tok, {})[0] == 200
    assert _json(port, "POST", "/api/tools/autopilot/stop-all", tok, {})[2]["running_count"] == 0
    assert _json(port, "POST", "/api/tools/autopilot/start-all", tok, {})[2]["running_count"] == 1
    assert _json(port, "POST", "/api/tools/autopilot/stop-all", tok, {})[2]["running_count"] == 0
    assert _json(port, "DELETE", f"/api/tools/autopilot/trigger/{tid}", tok)[2]["triggers"] == []

    # Delete saved workflow
    assert _json(port, "POST", "/api/tools/workflows/delete", tok, {"name": "Copy Text Files"})[0] == 200

    # History & Undo
    st, _, hist = _json(port, "GET", "/api/tools/history/entries", tok)
    assert st == 200 and hist["count"] >= 1
    assert _json(port, "POST", "/api/tools/history/export", tok, {})[0] == 200
    st, _, ul = _json(port, "POST", "/api/tools/history/undo-last", tok, {})
    assert st == 200 and ul["undone"] == 1 and not (wf_out / "note.txt").exists()
    assert tk._default_root is None
