"""Comprehensive integration tests for Milestone M3A: Web Tool APIs (Docs & CRM)."""
from __future__ import annotations

import base64
import http.client
import io
import json
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import uuid
import zipfile
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utilshub.core import visa as V  # noqa: E402
from utilshub.core.sheets import write_xlsx  # noqa: E402
from utilshub.web import context as ctx_mod  # noqa: E402
from utilshub.web import server  # noqa: E402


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
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, resp_headers, data


def _json(port: int, method: str, path: str, token: str, json_body=None):
    st, hdrs, raw = _req(port, method, path, token=token, json_body=json_body)
    return st, hdrs, json.loads(raw.decode("utf-8"))


def _multipart(port: int, path: str, token: str, fields: dict[str, str], files: list[tuple[str, str, bytes, str]]):
    boundary = "----uhboundary" + uuid.uuid4().hex[:10]
    buf = io.BytesIO()
    for k, v in fields.items():
        buf.write(f"--{boundary}\r\n".encode())
        buf.write(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
    for field_name, fname, data, ctype in files:
        buf.write(f"--{boundary}\r\n".encode())
        buf.write(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{fname}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        )
        buf.write(data)
        buf.write(b"\r\n")
    buf.write(f"--{boundary}--\r\n".encode())
    st, hdrs, raw = _req(
        port,
        "POST",
        path,
        token=token,
        raw_body=buf.getvalue(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return st, hdrs, json.loads(raw.decode("utf-8"))


def _make_pdf(path: Path, pages_text: list[str]) -> Path:
    import pymupdf

    doc = pymupdf.open()
    for text in pages_text:
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 70), text, fontsize=12)
    doc.save(str(path))
    doc.close()
    return path


def _make_png(path: Path, size: tuple[int, int] = (240, 320), color: tuple[int, int, int] = (230, 235, 245)) -> Path:
    img = Image.new("RGB", size, color)
    img.save(str(path), "PNG")
    return path


# --------------------------------------------------------------------------- Tk-free & Route Registry
def test_tk_free_m3a_boundary_and_registration(isolated_home):
    assert tk._default_root is None
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "\n".join([
                "import sys",
                "from utilshub.web import tools",
                "from utilshub.web.tools import home_api, visa_api, cv_sorter_api, docpacker_api, candidate_lookup_api",
                "assert 'tkinter' not in sys.modules",
                "for m in (tools, home_api, visa_api, cv_sorter_api, docpacker_api, candidate_lookup_api):",
                "    assert 'tk' not in m.__dict__ and 'tkinter' not in m.__dict__",
                "import tkinter as tk",
                "from utilshub.web import context, server",
                "ctx = context.WebAppContext()",
                "srv = server.create_server(ctx=ctx, host='127.0.0.1', port=0)",
                "assert tk._default_root is None",
                "assert set(['home', 'visa', 'cv_sorter', 'docpacker', 'candidate_lookup']).issubset(ctx.controllers)",
                "ctx.shutdown()",
                "srv.server_close()",
            ]),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env={**dict(__import__("os").environ), "UTILSHUB_HOME": str(isolated_home)},
    )
    assert probe.returncode == 0, probe.stderr
    assert tk._default_root is None


# --------------------------------------------------------------------------- Home API
def test_home_state_and_drop_sse(web_srv, tmp_path):
    srv, ctx, port = web_srv
    tok = srv.session_token

    st, _, body = _json(port, "GET", "/api/tools/home/state", tok)
    assert st == 200 and body["ok"]
    card_ids = [c["id"] for c in body["cards"]]
    assert "home" not in card_ids
    assert "visa" in card_ids and "cv_sorter" in card_ids and "docpacker" in card_ids

    sample = tmp_path / "sample.txt"
    sample.write_text("Name: Ali Hassan\nEmail: ali@example.com\nPhone: 07501234567\n", encoding="utf-8")

    # Drop without target returns choices
    st, _, body = _json(port, "POST", "/api/tools/home/drop", tok, {"paths": [str(sample)]})
    assert st == 200 and body["dispatched"] is False
    assert any(t["id"] == "cv_sorter" for t in body["targets"])

    # Drop with target emits navigate SSE and sends file to cv_sorter
    q = ctx.events.subscribe()
    try:
        dest_dir = tmp_path / "sorted_cvs"
        _json(port, "POST", "/api/settings/set", tok, {"key": "cv_sorter.dest_folder", "value": str(dest_dir)})
        st, _, body = _json(
            port,
            "POST",
            "/api/tools/home/drop",
            tok,
            {"paths": [str(sample)], "target_tool": "cv_sorter"},
        )
        assert st == 200 and body["dispatched"] is True
        assert body["navigate"]["tool"] == "cv_sorter"

        events = []
        deadline = time.time() + 1.0
        while time.time() < deadline:
            try:
                events.append(q.get(timeout=0.1))
            except Exception:
                break
        assert any(ev[0] == "navigate" and ev[1]["tool"] == "cv_sorter" for ev in events)
    finally:
        ctx.events.unsubscribe(q)
    assert tk._default_root is None


# --------------------------------------------------------------------------- Visa Tracker API
def test_visa_tracker_full_workflow(web_srv, tmp_path):
    srv, ctx, port = web_srv
    tok = srv.session_token

    # Configure candidate sheet for Visa Tracker
    sheet_path = tmp_path / "candidates.xlsx"
    write_xlsx(
        sheet_path,
        {
            "Sheet1": [
                ["Full Name", "Passport No", "Nationality", "Phone", "Email", "Position", "Group"],
                ["Ali Hassan", "A1234567", "Indian", "+9647501112233", "ali@example.com", "Engineer", "BatchA"],
                ["Sara Noor", "B7654321", "Pakistani", "+9647509998877", "sara@example.com", "Nurse", "BatchB"],
            ]
        },
    )
    _json(port, "POST", "/api/settings/set", tok, {"key": "visa.info_sheet", "value": str(sheet_path)})

    # Initial empty state
    st, _, state = _json(port, "GET", "/api/tools/visa/state", tok)
    assert st == 200 and state["ok"]
    assert len(state["chips"]) == 9

    # Add person
    st, _, added = _json(
        port,
        "POST",
        "/api/tools/visa/person",
        tok,
        {
            "name": "Ali Hassan",
            "passport_no": "A1234567",
            "nationality": "Indian",
            "phone": "+9647501112233",
            "email": "ali@example.com",
            "position": "Engineer",
            "group": "BatchA",
            "visa_issue": "+0",
            "visa_days": 30,
            "extra": {"Agency": "AlphaRecruit"},
        },
    )
    assert st == 200 and added["ok"]
    pid = added["person"]["id"]
    assert added["person"]["days_left"] == 30
    assert added["person"]["extra"]["Agency"] == "AlphaRecruit"

    # Duplicate passport check -> 409, then force=true succeeds
    st, _, dup = _json(
        port,
        "POST",
        "/api/tools/visa/person",
        tok,
        {"name": "Ali Twin", "passport_no": "A1234567"},
    )
    assert st == 409 and dup["code"] == "duplicate_passport"

    # Update person
    st, _, upd = _json(
        port,
        "PUT",
        f"/api/tools/visa/person/{pid}",
        tok,
        {"position": "Senior Engineer"},
    )
    assert st == 200 and upd["person"]["position"] == "Senior Engineer"

    # Quick-log + Followup + Delete followup
    st, _, ql = _json(
        port,
        "POST",
        "/api/tools/visa/quick-log",
        tok,
        {"ids": [pid], "channel": "call", "outcome": "reached", "note": "Confirmed"},
    )
    assert st == 200 and ql["logged"] == 1
    st, _, fu = _json(
        port,
        "POST",
        "/api/tools/visa/followup",
        tok,
        {"ids": [pid], "channel": "whatsapp", "outcome": "sent", "next_followup": "+5", "note": "Reminder"},
    )
    assert st == 200 and fu["logged"] == 1

    st, _, state = _json(port, "GET", "/api/tools/visa/state", tok)
    fids = [f["id"] for f in state["people"][0]["followups"]]
    assert len(fids) == 2
    st, _, df = _json(port, "DELETE", f"/api/tools/visa/followup/{pid}/{fids[0]}", tok)
    assert st == 200 and df["deleted"] is True

    # Snooze, Ticket, Status, Undo, Redo
    st, _, sn = _json(port, "POST", "/api/tools/visa/snooze", tok, {"ids": [pid], "days": 3})
    assert st == 200 and sn["updated"] == 1
    st, _, tk_res = _json(port, "POST", "/api/tools/visa/ticket", tok, {"ids": [pid], "ticket_status": "booked"})
    assert st == 200 and tk_res["ticket_status"] == "booked"

    st, _, undo_res = _json(port, "POST", "/api/tools/visa/undo", tok)
    assert st == 200 and undo_res["did_undo"] is True
    st, _, redo_res = _json(port, "POST", "/api/tools/visa/redo", tok)
    assert st == 200 and redo_res["did_redo"] is True

    # Attach inspect + extract + delete doc
    multi_pdf = _make_pdf(
        tmp_path / "bundle.pdf",
        [
            "Random cover letter page without keywords.",
            "Republic of Iraq Electronic Visa\nFull Name: Ali Hassan\nPassport No: A1234567\n"
            "Date of Issue: 2026-11-01\nValid Until: 2027-01-30\nEntry Validity: 90",
        ],
    )
    st, _, insp = _json(
        port,
        "POST",
        "/api/tools/visa/attach/inspect",
        tok,
        {"path": str(multi_pdf), "pid": pid, "kind": "visa"},
    )
    assert st == 200 and insp["page_count"] == 2
    assert insp["best_page"] == 1
    assert 1 in insp["likely_pages"]

    st, _, ext = _json(
        port,
        "POST",
        "/api/tools/visa/attach/extract",
        tok,
        {
            "pid": pid,
            "kind": "visa",
            "source": str(multi_pdf),
            "pages": [1],
            "rotations": {"1": 90},
            "dates": insp["pages"][1]["dates"],
            "apply_dates": True,
        },
    )
    assert st == 200 and len(ext["person"]["docs"]) == 1
    doc_id = ext["person"]["docs"][0]["id"]
    st, _, del_doc = _json(port, "DELETE", f"/api/tools/visa/doc/{pid}/{doc_id}", tok)
    assert st == 200 and del_doc["deleted"] is True

    # Multi-visa PDF scan & import
    visa_pdf = _make_pdf(
        tmp_path / "visas_batch.pdf",
        [
            "Republic of Iraq Electronic Visa\nFull Name: Sara Noor\nPassport No.: B7654321\n"
            "Nationality: Pakistani\nEntry Visa No.: V-9988\nVisa Type: Work Visa\n"
            "Date of Issue: 2026-11-10\nEntry Validity: 90\n",
        ],
    )
    st, _, scan_res = _json(port, "POST", "/api/tools/visa/visa-pdf/scan", tok, {"path": str(visa_pdf)})
    assert st == 200 and scan_res["visas_count"] == 1
    assert scan_res["items"][0]["match_state"] == "match"
    st, _, vimp = _json(
        port,
        "POST",
        "/api/tools/visa/visa-pdf/import",
        tok,
        {"source": str(visa_pdf), "items": scan_res["items"], "attach_pages": True, "batch_group": "BatchB"},
    )
    assert st == 200 and vimp["added"] == 1 and vimp["attached"] == 1

    # Sheet import inspect & run (CSV)
    imp_csv = tmp_path / "import_people.csv"
    imp_csv.write_text("Name,Passport No,Phone,Group\nOmar Tariq,C9988776,+9647701231234,BatchC\n", encoding="utf-8")
    st, _, sinsp = _json(port, "POST", "/api/tools/visa/sheet-import/inspect", tok, {"path": str(imp_csv)})
    assert st == 200 and sinsp["people_count"] == 1
    st, _, srun = _json(
        port,
        "POST",
        "/api/tools/visa/sheet-import/run",
        tok,
        {"path": str(imp_csv), "sheet": sinsp["sheet"], "header_row": sinsp["header_row"], "mapping": sinsp["mapping"], "mode": "skip"},
    )
    assert st == 200 and srun["added"] == 1

    # Candidate info + Message render / wa-url / mailto + Templates save/reset
    st, _, cinfo = _json(port, "GET", f"/api/tools/visa/candidate-info?pid={pid}", tok)
    assert st == 200 and cinfo["configured"] and len(cinfo["hits"]) >= 1

    st, _, mren = _json(port, "POST", "/api/tools/visa/message/render", tok, {"pid": pid})
    assert st == 200 and "Ali" in mren["text"]
    st, _, wa_res = _json(port, "POST", "/api/tools/visa/message/wa-url", tok, {"pid": pid, "log_sent": True})
    assert st == 200 and wa_res["url"].startswith("https://wa.me/") and wa_res["logged"] is True
    st, _, mail_res = _json(port, "POST", "/api/tools/visa/message/mailto", tok, {"pid": pid})
    assert st == 200 and mail_res["url"].startswith("mailto:ali@example.com")

    st, _, tsave = _json(
        port,
        "POST",
        "/api/tools/visa/templates/save",
        tok,
        {"templates": [{"name": "Custom", "auto": "check", "text": "Hi {first_name}!"}]},
    )
    assert st == 200 and tsave["templates"][0]["name"] == "Custom"
    st, _, treset = _json(port, "POST", "/api/tools/visa/templates/reset", tok)
    assert st == 200 and len(treset["templates"]) >= 3

    # Dual Exports (staged download URL + summary + ICS + backup/restore)
    st, _, exp_p = _json(port, "POST", "/api/tools/visa/export/people", tok, {"format": "xlsx"})
    assert st == 200 and exp_p["count"] == 3 and exp_p["download_url"].startswith("/api/fs/download")
    st, _, dl_bytes = _req(port, "GET", exp_p["download_url"])
    assert st == 200 and dl_bytes[:2] == b"PK"

    st, _, exp_f = _json(port, "POST", "/api/tools/visa/export/followups", tok, {})
    assert st == 200 and exp_f["download_url"]
    st, _, exp_i = _json(port, "POST", "/api/tools/visa/export/ics", tok, {})
    assert st == 200 and Path(exp_i["path"]).read_text(encoding="utf-8").startswith("BEGIN:VCALENDAR")
    st, _, exp_s = _json(port, "GET", "/api/tools/visa/export/summary", tok)
    assert st == 200 and "Visa status" in exp_s["summary"]

    st, _, bkp = _json(port, "POST", "/api/tools/visa/backup", tok)
    assert st == 200 and Path(bkp["path"]).is_file()

    # Columns & Badge & Status & Delete
    st, _, cols_res = _json(port, "POST", "/api/tools/visa/columns", tok, {"columns": ["lvl", "name", "days", "status"]})
    assert st == 200 and cols_res["columns"] == ["lvl", "name", "days", "status"]

    st, _, tools_snap = _json(port, "GET", "/api/tools", tok)
    visa_tool = next(t for t in tools_snap["tools"] if t["id"] == "visa")
    assert visa_tool["badge"]  # non-empty badge count!

    # Passport MRZ scan (using text file containing TD3 MRZ lines)
    mrz_txt = tmp_path / "passport_mrz.txt"
    mrz_txt.write_text(
        "P<INDKUMAR<<RAJESH<<<<<<<<<<<<<<<<<<<<<<<<<<\n"
        "V7790175<0IND9001015M3001019<<<<<<<<<<<<<<04\n",
        encoding="utf-8",
    )
    st, _, pp_res = _json(port, "POST", "/api/tools/visa/person/from-passport", tok, {"path": str(mrz_txt)})
    assert st == 200 and pp_res["fields"]["passport_no"] == "V7790175"

    # Restore backup via upload
    bkp_bytes = Path(bkp["path"]).read_bytes()
    st, _, rest_res = _multipart(
        port, "/api/tools/visa/restore", tok, {}, [("file", "backup.json", bkp_bytes, "application/json")]
    )
    assert st == 200 and rest_res["restored"] == 3

    st, _, exp_csv = _json(port, "POST", "/api/tools/visa/export/people", tok, {"format": "csv"})
    assert st == 200 and exp_csv["count"] == 3 and Path(exp_csv["path"]).suffix == ".csv"

    st, _, st_arr = _json(
        port, "POST", "/api/tools/visa/status", tok, {"ids": [pid], "status": "arrived", "note": "Landed"}
    )
    assert st == 200 and st_arr["status"] == "arrived"
    st, _, st_reopen = _json(port, "POST", "/api/tools/visa/status", tok, {"ids": [pid], "status": "active"})
    assert st == 200 and st_reopen["status"] == "active"

    st, _, del_res = _json(port, "DELETE", "/api/tools/visa/people", tok, {"ids": [pid]})
    assert st == 200 and del_res["deleted"] == 1
    assert tk._default_root is None


# --------------------------------------------------------------------------- CV Sorter API
def test_cv_sorter_full_workflow(web_srv, tmp_path):
    srv, ctx, port = web_srv
    tok = srv.session_token

    watch_dir = tmp_path / "cv_in"
    dest_dir = tmp_path / "cv_out"
    csv_log = tmp_path / "cv_results.csv"
    watch_dir.mkdir()
    dest_dir.mkdir()

    _json(
        port,
        "POST",
        "/api/settings/set",
        tok,
        {
            "updates": {
                "cv_sorter.watch_folder": str(watch_dir),
                "cv_sorter.dest_folder": str(dest_dir),
                "cv_sorter.append_file": str(csv_log),
                "cv_sorter.auto_mode": "off",
                "cv_sorter.copy_format": "Spreadsheet row",
                "match.names_auto_add": True,
            }
        },
    )

    cv1 = _make_pdf(
        watch_dir / "cv1.pdf",
        ["Curriculum Vitae\nName: John Smith\nEmail: john.smith@example.com\nPhone: 07501234567\nJob Title: Electrician\n"],
    )

    st, _, proc_res = _json(port, "POST", "/api/tools/cv_sorter/process-folder", tok, {})
    assert st == 200 and proc_res["queued"] == 1
    iid1 = proc_res["items"][0]["iid"]

    st, _, detail = _json(port, "GET", f"/api/tools/cv_sorter/item/{iid1}", tok)
    assert st == 200 and detail["item"]["filename"] == "cv1.pdf"
    assert detail["item"]["fields_current"]["phone"] == "7501234567"  # leading 0 stripped

    # Render copy
    st, _, rc = _json(
        port,
        "POST",
        f"/api/tools/cv_sorter/item/{iid1}/render-copy",
        tok,
        {
            "fields": {"name": "John Smith", "email": "john.smith@example.com", "phone": "07501234567", "job_title": "Electrician"},
            "format_name": "Spreadsheet row",
        },
    )
    assert st == 200 and "John Smith\tjohn.smith@example.com\t7501234567" in rc["text"]

    # Save with rotation + clipboard format
    st, _, sv = _json(
        port,
        "POST",
        f"/api/tools/cv_sorter/item/{iid1}/save",
        tok,
        {
            "fields": {"name": "John Smith", "email": "john.smith@example.com", "phone": "07501234567", "job_title": "Electrician"},
            "rotations": {"0": 90},
            "copy_format": "Spreadsheet row",
        },
    )
    assert st == 200 and sv["saved"] is True
    assert sv["saved_as"] == "John Smith.pdf"
    assert "John Smith" in sv["clipboard_text"]
    assert csv_log.is_file() and "John Smith" in csv_log.read_text(encoding="utf-8-sig")

    # Add a second CV for John Smith via multipart upload -> triggers stored CV match & compare
    cv2_bytes = _make_pdf(
        tmp_path / "cv2.pdf",
        ["Resume\nName: John Smith\nEmail: john.smith@example.com\nPhone: 07501234567\nJob Title: Electrician\n"],
    ).read_bytes()
    st, _, add_res = _multipart(
        port, "/api/tools/cv_sorter/add-files", tok, {}, [("file", "john_dup.pdf", cv2_bytes, "application/pdf")]
    )
    assert st == 200 and len(add_res["items"]) == 1
    iid2 = add_res["items"][0]["iid"]

    st, _, cmp_res = _json(
        port, "POST", f"/api/tools/cv_sorter/item/{iid2}/compare", tok, {"name": "John Smith"}
    )
    assert st == 200 and len(cmp_res["stored_matches"]) >= 1
    assert cmp_res["stored_matches"][0]["similarity"]["overall_pct"] is not None

    # Save & keep both via conflict_override="number"
    st, _, sv2 = _json(
        port,
        "POST",
        f"/api/tools/cv_sorter/item/{iid2}/save",
        tok,
        {"fields": {"name": "John Smith"}, "conflict_override": "number"},
    )
    assert st == 200 and sv2["saved"] is True and sv2["saved_as"].startswith("John Smith (2)")

    # Undo last filing
    st, _, undo_res = _json(port, "POST", "/api/tools/cv_sorter/undo", tok)
    assert st == 200 and undo_res["undone"] is True

    # Skip, reread, remove, watch toggle, whatsapp-url
    st, _, sk = _json(port, "POST", f"/api/tools/cv_sorter/item/{iid2}/skip", tok)
    assert st == 200 and sk["item"]["status"] == "skipped"
    st, _, rr = _json(port, "POST", f"/api/tools/cv_sorter/reread/{iid2}", tok)
    assert st == 200 and rr["item"]["status"] == "review"
    new_iid2 = rr["item"]["iid"]
    st, _, rm = _json(port, "POST", "/api/tools/cv_sorter/remove", tok, {"iids": [new_iid2]})
    assert st == 200 and rm["removed"] == 1

    st, _, wt = _json(port, "POST", "/api/tools/cv_sorter/watch/toggle", tok, {"enabled": True})
    assert st == 200 and wt["auto_running"] is True
    st, _, wt2 = _json(port, "POST", "/api/tools/cv_sorter/watch/toggle", tok, {"enabled": False})
    assert st == 200 and wt2["auto_running"] is False

    st, _, wa_url = _json(port, "POST", "/api/tools/cv_sorter/whatsapp-url", tok, {"phone": "+964 750 123 4567"})
    assert st == 200 and wa_url["url"] == "https://wa.me/9647501234567"
    assert tk._default_root is None


# --------------------------------------------------------------------------- DocPacker & WhatsApp API
def test_docpacker_and_whatsapp_workflow(web_srv, tmp_path):
    srv, ctx, port = web_srv
    tok = srv.session_token

    # Create a 2-page PDF (passport + contract) + image
    combo_pdf = _make_pdf(
        tmp_path / "combo.pdf",
        [
            "PASSPORT\nP<INDALI<<HASSAN<<<<<<<<<<<<<<<<<<<<<<<<<<<\nA1234567<0IND9001015M3001019<<<<<<<<<<<<<<04",
            "EMPLOYMENT CONTRACT\nOffer Letter and Employment Contract for Ali Hassan",
        ],
    )
    photo = _make_png(tmp_path / "photo.png")

    st, _, add_res = _json(
        port,
        "POST",
        "/api/tools/docpacker/add-paths",
        tok,
        {"paths": [str(combo_pdf), str(photo)]},
    )
    assert st == 200 and add_res["added"] == 2

    # Candidate fields + DateFetch parse
    st, _, dp = _json(
        port,
        "POST",
        "/api/tools/docpacker/date-parse",
        tok,
        {"text": "Expected joining date: +30d please confirm"},
    )
    assert st == 200 and len(dp["candidates"]) >= 1
    join_iso = dp["candidates"][0]["iso"]

    st, _, cf = _json(
        port,
        "POST",
        "/api/tools/docpacker/candidate-fields",
        tok,
        {"name": "Ali Hassan", "joining": join_iso, "phone": "+9647501112233"},
    )
    assert st == 200 and cf["state"]["candidate"]["visa_remaining"] == 60

    # Assign, rotate, split-suggest, split, unsplit, pages, manual-check
    combo_key = str(combo_pdf)
    st, _, rot_res = _json(port, "POST", "/api/tools/docpacker/entry/rotate", tok, {"key": combo_key, "page": 0, "degrees": 90})
    assert st == 200 and rot_res["rotations"]["0"] == 90

    st, _, pg_res = _json(
        port, "POST", "/api/tools/docpacker/entry/pages", tok, {"key": combo_key, "pages": [0], "rotations": {"0": 180}}
    )
    assert st == 200 and pg_res["entry"]["kept_pages"] == 1
    st, _, _ = _json(port, "POST", "/api/tools/docpacker/entry/pages", tok, {"key": combo_key, "pages": None})

    st, _, sug = _json(port, "POST", "/api/tools/docpacker/entry/split-suggest", tok, {"key": combo_key})
    assert st == 200 and sug["total_pages"] == 2

    st, _, spl = _json(
        port,
        "POST",
        "/api/tools/docpacker/entry/split",
        tok,
        {"key": combo_key, "groups": [{"dtype": "passport", "pages": "1"}, {"dtype": "offer", "pages": "2"}]},
    )
    assert st == 200 and len(spl["state"]["entries"]) == 3

    st, _, uns = _json(port, "POST", "/api/tools/docpacker/entry/unsplit", tok, {"key": combo_key})
    assert st == 200 and len(uns["state"]["entries"]) == 2

    st, _, asg = _json(
        port, "POST", "/api/tools/docpacker/entry/assign", tok, {"keys": [combo_key], "dtype": "passport"}
    )
    assert st == 200

    # Check confirm guard (missing required doctypes triggers 409 when check_confirm=True)
    st, _, cnf = _json(port, "POST", "/api/tools/docpacker/build-package", tok, {"check_confirm": True})
    assert st == 409 and cnf["code"] == "confirm_required" and cnf["issues"]

    # Report
    st, _, rep = _json(port, "GET", "/api/tools/docpacker/report", tok)
    assert st == 200 and "Ali Hassan" in rep["report"]

    # Build package (staged export with download_url)
    st, _, bld = _json(port, "POST", "/api/tools/docpacker/build-package", tok, {})
    assert st == 200 and bld["pages"] >= 2 and bld["download_url"].startswith("/api/fs/download")
    st, _, pdf_bytes = _req(port, "GET", bld["download_url"])
    assert st == 200 and pdf_bytes[:4] == b"%PDF"

    # WhatsApp ZIP import flow
    wa_zip = tmp_path / "WhatsApp Chat with Ali Hassan.zip"
    img1 = _make_png(tmp_path / "wa1.png", (300, 400), (200, 210, 220))
    img2 = _make_png(tmp_path / "wa2.png", (300, 400), (220, 210, 200))
    chat_txt = (
        "14/01/2026, 10:01 - HR Team: Please send your passport\n"
        "14/01/2026, 10:02 - Ali Hassan: IMG-1.png (file attached)\n"
        "14/01/2026, 10:03 - Ali Hassan: IMG-2.png (file attached)\n"
        "14/01/2026, 10:04 - Ali Hassan: My phone is +964 750 444 5566 and I join on 1st of March 2027\n"
    )
    with zipfile.ZipFile(wa_zip, "w") as zf:
        zf.writestr("_chat.txt", chat_txt)
        zf.write(img1, arcname="IMG-1.png")
        zf.write(img2, arcname="IMG-2.png")

    st, _, wa_open = _json(port, "POST", "/api/tools/docpacker/wa/open-zips", tok, {"paths": [str(wa_zip)]})
    assert st == 200 and wa_open["wa"]["open"] is True
    assert len(wa_open["wa"]["items"]) == 2
    assert wa_open["wa"]["person_info"]["name"] == "Ali Hassan"

    # Check preview extraction on wa/state
    iid_a = wa_open["wa"]["items"][0]["iid"]
    iid_b = wa_open["wa"]["items"][1]["iid"]
    st, _, wa_st = _json(port, "GET", f"/api/tools/docpacker/wa/state?preview_iid={urllib.parse.quote(iid_a)}", tok)
    assert st == 200 and wa_st["preview"]["download_url"]

    # Date order, select person, apply field, add field, merge PDFs, import, close
    st, _, _ = _json(port, "POST", "/api/tools/docpacker/wa/date-order", tok, {"order": "dmy"})
    st, _, _ = _json(port, "POST", "/api/tools/docpacker/wa/select-person", tok, {"sender": "Ali Hassan"})
    st, _, fill_p = _json(port, "POST", "/api/tools/docpacker/wa/fill-person", tok, {"replace": True})
    assert st == 200 and "phone" in fill_p["filled"]
    st, _, app_f = _json(
        port, "POST", "/api/tools/docpacker/wa/apply-field", tok, {"key": "joining", "value": "1st of March 2027"}
    )
    assert st == 200 and app_f["value"] == "2027-03-01"
    st, _, add_f = _json(port, "POST", "/api/tools/docpacker/wa/add-field", tok, {"label": "Sponsor", "value": "Acme"})
    assert st == 200 and add_f["key"] == "sponsor"

    st, _, mrg = _json(
        port, "POST", "/api/tools/docpacker/wa/merge-pdfs", tok, {"iids": [iid_a, iid_b], "out_name": "Merged Passport"}
    )
    assert st == 200 and mrg["merged_name"] == "Merged Passport.pdf"
    st, _, wimp = _json(
        port, "POST", "/api/tools/docpacker/wa/import", tok, {"iids": [mrg["merged_iid"]]}
    )
    assert st == 200 and wimp["imported"] == 1
    st, _, wcls = _json(port, "POST", "/api/tools/docpacker/wa/close", tok, {})
    assert st == 200 and wcls["wa"]["open"] is False

    # Clear
    st, _, clr = _json(port, "POST", "/api/tools/docpacker/clear", tok, {"delete_imported": False})
    assert st == 200 and clr["cleared"] is True and len(clr["state"]["entries"]) == 0
    assert tk._default_root is None


# --------------------------------------------------------------------------- Candidate Lookup API
def test_candidate_lookup_full_workflow(web_srv, tmp_path):
    srv, ctx, port = web_srv
    tok = srv.session_token

    sheet_path = tmp_path / "master.xlsx"
    write_xlsx(
        sheet_path,
        {
            "Candidates": [
                ["Full Name", "Passport No", "Phone", "Position", "Group"],
                ["Zaid Kareem", "P4455667", "+9647503334455", "Welder", "TeamX"],
            ]
        },
    )
    cv_dir = tmp_path / "cvs"
    pkg_dir = tmp_path / "pkgs"
    badge_dir = tmp_path / "badges"
    cv_dir.mkdir()
    pkg_dir.mkdir()
    badge_dir.mkdir()
    _make_pdf(cv_dir / "Zaid Kareem.pdf", ["Zaid Kareem CV"])
    _make_pdf(pkg_dir / "Zaid Kareem - package.pdf", ["Zaid Kareem Package"])
    _make_png(badge_dir / "Zaid Kareem - 9012.png")

    # Add Zaid to Visa Tracker as well
    st, _, vadd = _json(
        port,
        "POST",
        "/api/tools/visa/person",
        tok,
        {"name": "Zaid Kareem", "passport_no": "P4455667", "visa_issue": "+0", "visa_days": 45},
    )
    assert st == 200
    visa_pid = vadd["person"]["id"]

    _json(
        port,
        "POST",
        "/api/settings/set",
        tok,
        {
            "updates": {
                "candidate_lookup.info_sheet": str(sheet_path),
                "candidate_lookup.cv_folder": str(cv_dir),
                "candidate_lookup.package_folder": str(pkg_dir),
                "candidate_lookup.badge_folder": str(badge_dir),
            }
        },
    )

    st, _, srcs = _json(port, "GET", "/api/tools/candidate_lookup/sources", tok)
    assert st == 200 and srcs["sources"]["cv_folder"]["exists"] is True

    st, _, srch = _json(port, "POST", "/api/tools/candidate_lookup/search", tok, {"query": "Zaid Kareem"})
    assert st == 200
    prof = srch["profile"]
    assert len(prof["sheet_hits"]) == 1
    assert len(prof["cvs"]) == 1
    assert len(prof["packages"]) == 1
    assert len(prof["badges"]) == 1
    assert len(prof["visa_hits"]) == 1 and prof["visa_hits"][0]["person_id"] == visa_pid

    st, _, sel = _json(port, "POST", "/api/tools/candidate_lookup/select-record", tok, {"index": 0})
    assert st == 200 and sel["profile"]["selected_record"]["candidate_name"] == "Zaid Kareem"

    st, _, refr = _json(port, "POST", "/api/tools/candidate_lookup/refresh", tok, {})
    assert st == 200 and refr["profile"]["query"] == "Zaid Kareem"

    # Export bundle (staged -> download_url ZIP)
    st, _, bnd = _json(port, "POST", "/api/tools/candidate_lookup/export-bundle", tok, {})
    assert st == 200 and bnd["count"] == 4 and bnd["download_url"].startswith("/api/fs/download")
    st, _, zip_bytes = _req(port, "GET", bnd["download_url"])
    assert st == 200 and zip_bytes[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        assert any(n.endswith("candidate_info.txt") for n in names)

    # WhatsApp URL
    st, _, wa_res = _json(port, "POST", "/api/tools/candidate_lookup/whatsapp-url", tok, {})
    assert st == 200 and wa_res["url"] == "https://wa.me/9647503334455"

    # Open in Visa Tracker emits navigate SSE with select_id
    q = ctx.events.subscribe()
    try:
        st, _, oiv = _json(port, "POST", "/api/tools/candidate_lookup/open-in-visa", tok, {})
        assert st == 200 and oiv["person_id"] == visa_pid
        assert oiv["navigate"]["tool"] == "visa" and oiv["navigate"]["select_id"] == visa_pid

        events = []
        deadline = time.time() + 1.0
        while time.time() < deadline:
            try:
                events.append(q.get(timeout=0.1))
            except Exception:
                break
        assert any(
            ev[0] == "navigate" and ev[1]["tool"] == "visa" and ev[1]["select_id"] == visa_pid
            for ev in events
        )
    finally:
        ctx.events.unsubscribe(q)

    assert tk._default_root is None
