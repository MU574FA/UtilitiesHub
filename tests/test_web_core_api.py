"""Comprehensive tests for Milestone M2: Web Backend Core, Security & Shared APIs."""
from __future__ import annotations

import base64
import http.client
import json
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utilshub.core import settings as settings_mod  # noqa: E402
from utilshub.web import context as ctx_mod  # noqa: E402
from utilshub.web import fs_api, server, settings_api  # noqa: E402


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
    host_override: str | None = None,
):
    hdrs: dict[str, str] = dict(headers or {})
    if token is not None:
        hdrs["X-UtilsHub-Token"] = token
    body = raw_body
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    if host_override is not None:
        hdrs["Host"] = host_override
        conn.putrequest(method, path, skip_host=True)
        for k, v in hdrs.items():
            conn.putheader(k, v)
        if body is not None and "Content-Length" not in hdrs:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body:
            conn.send(body)
    else:
        conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, resp_headers, data


def _json(port: int, method: str, path: str, token: str | None = None, json_body=None):
    st, hdrs, raw = _req(port, method, path, token=token, json_body=json_body)
    return st, hdrs, json.loads(raw.decode("utf-8"))


# --------------------------------------------------------------------------- Tk-free & Context
def test_tk_free_boundary_and_context(isolated_home):
    import subprocess

    assert tk._default_root is None
    for name in (
        "utilshub.web",
        "utilshub.web.context",
        "utilshub.web.server",
        "utilshub.web.fs_api",
        "utilshub.web.preview_api",
        "utilshub.web.settings_api",
    ):
        mod = sys.modules[name]
        assert not hasattr(mod, "tk")
        assert "tkinter" not in mod.__dict__
        assert "ThemeManager" not in mod.__dict__

    # Verify in a clean process that importing utilshub.web + settings_api + compute_palette
    # never imports tkinter or utilshub.ui.theme
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from utilshub.core.settings import Settings; "
                "from utilshub.web import settings_api; "
                "s = Settings(autosave=False); "
                "p = settings_api.compute_palette(s); "
                "assert p['accent']; "
                "assert 'tkinter' not in sys.modules; "
                "assert 'utilshub.ui.theme' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert probe.returncode == 0, probe.stderr

    ctx = ctx_mod.WebAppContext(isolated_home / "settings.json")
    try:
        assert tk._default_root is None
        assert len(ctx.tool_metas) == 11
        assert len(ctx.settings_pages()) == 26
        assert "passport" in ctx.aliases and ctx.aliases["passport"] == "extract"

        # Bridge .root.after works and cancels cleanly on shutdown
        fired = threading.Event()
        cancelled = []
        ctx.bridge.root.after(10, fired.set)
        ctx.bridge.root.after(5000, lambda: cancelled.append(True))
        assert fired.wait(timeout=2.0)
    finally:
        ctx.shutdown()
    assert not cancelled
    assert tk._default_root is None


def test_router_matching():
    r = server.Router()
    r.get("/api/items/{item_id}/sub/{sub_id}", lambda req: req.params)
    route, params = r.match("GET", "/api/items/42/sub/hello%20world")
    assert route is not None
    assert params == {"item_id": "42", "sub_id": "hello world"}
    assert r.match("POST", "/api/items/42/sub/x")[0] is None


# --------------------------------------------------------------------------- Security & Auth
def test_security_host_origin_csrf_and_cors(web_srv):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    # GET / serves HTML with injected meta token and never Access-Control-Allow-Origin: *
    st, hdrs, body = _req(port, "GET", "/")
    assert st == 200
    assert "access-control-allow-origin" not in hdrs
    html_text = body.decode("utf-8")
    assert f'<meta name="utilshub-token" content="{tok}">' in html_text

    # DNS rebinding Host protection -> 403 on both / and /api/*
    st, hdrs, _ = _req(port, "GET", "/", host_override=f"evil.attacker:{port}")
    assert st == 403
    assert "access-control-allow-origin" not in hdrs
    st, _, _ = _req(port, "GET", "/api/bootstrap", token=tok, host_override=f"127.0.0.1:{port + 1}")
    assert st == 403

    # Cross-origin Origin / Referer / Sec-Fetch-Site -> 403
    st, _, _ = _req(port, "GET", "/api/bootstrap", token=tok, headers={"Origin": "http://evil.com"})
    assert st == 403
    st, _, _ = _req(port, "GET", "/api/bootstrap", token=tok, headers={"Referer": "http://evil.com/p"})
    assert st == 403
    st, _, _ = _req(port, "GET", "/api/bootstrap", token=tok, headers={"Sec-Fetch-Site": "cross-site"})
    assert st == 403

    # Same-origin localhost / 127.0.0.1 Origin allowed
    st, _, _ = _req(
        port,
        "GET",
        "/api/bootstrap",
        token=tok,
        headers={"Origin": f"http://localhost:{port}", "Sec-Fetch-Site": "same-origin"},
    )
    assert st == 200

    # Mutating requests require X-UtilsHub-Token (query token alone must fail on POST)
    st, _, _ = _req(port, "POST", "/api/settings/set", json_body={"key": "ui.theme", "value": "dark"})
    assert st == 403
    st, _, _ = _req(
        port,
        "POST",
        f"/api/settings/set?token={tok}",
        json_body={"key": "ui.theme", "value": "dark"},
    )
    assert st == 403
    st, _, _ = _req(port, "POST", "/api/settings/set", token="wrong-token", json_body={"key": "ui.theme", "value": "dark"})
    assert st == 403

    # Sensitive GETs require token via header or ?token=
    for path in (
        "/api/bootstrap",
        "/api/settings/values",
        "/api/settings/export",
        "/api/fs/list",
        "/api/fs/complete?prefix=C",
        "/api/logs",
        "/api/jobs",
        "/api/events",
        "/api/preview/meta?path=missing.txt",
    ):
        st, _, _ = _req(port, "GET", path)
        assert st == 403, f"Expected 403 without token on {path}"
        st_wrong, _, _ = _req(port, "GET", path, token="bad")
        assert st_wrong == 403


def test_secret_masking_and_export_stripping(web_srv):
    srv, ctx, port = web_srv
    tok = srv.session_token

    # Set a secret API key
    st, _, data = _json(port, "POST", "/api/settings/set", token=tok, json_body={"key": "ai.api_key", "value": "sk-super-secret"})
    assert st == 200
    assert data["values"]["ai.api_key"] == {"__masked__": True, "has_value": True}

    # GET /api/settings/values never returns plaintext secret
    st, _, vals = _json(port, "GET", "/api/settings/values", token=tok)
    assert st == 200
    assert vals["values"]["ai.api_key"] == {"__masked__": True, "has_value": True}
    assert "sk-super-secret" not in json.dumps(vals)

    # Posting masked sentinel back preserves original key
    st, _, _ = _json(
        port,
        "POST",
        "/api/settings/set",
        token=tok,
        json_body={"key": "ai.api_key", "value": {"__masked__": True, "has_value": True}},
    )
    assert st == 200
    assert ctx.settings.get("ai.api_key") == "sk-super-secret"

    # GET /api/settings/export strips secret keys
    st, _, exp = _json(port, "GET", "/api/settings/export", token=tok)
    assert st == 200
    assert "ai.api_key" not in exp["settings"]
    assert "sk-super-secret" not in json.dumps(exp)


# --------------------------------------------------------------------------- SSE, Jobs & Lifecycle
def test_sse_stream_and_shutdown_sentinel(web_srv):
    srv, ctx, port = web_srv
    tok = srv.session_token

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", f"/api/events?token={urllib.parse.quote(tok)}")
    resp = conn.getresponse()
    assert resp.status == 200
    assert "text/event-stream" in resp.getheader("Content-Type", "")
    assert resp.getheader("Access-Control-Allow-Origin") is None

    # Read initial comment
    first_line = resp.fp.readline().decode("utf-8")
    assert first_line.startswith(":")
    resp.fp.readline()  # blank line

    # Publish toast & navigate event
    ctx.notify("Hello SSE", "ok")
    ctx.events.publish("navigate", {"tool": "visa", "tab": ""})

    chunks = []
    for _ in range(8):
        line = resp.fp.readline().decode("utf-8")
        if not line:
            break
        chunks.append(line)
        if "Hello SSE" in "".join(chunks) and '"tool": "visa"' in "".join(chunks):
            break
    joined = "".join(chunks)
    assert "event: toast" in joined
    assert "Hello SSE" in joined
    assert "event: navigate" in joined

    # Close bus -> SSE handler unblocks immediately
    ctx.events.close_all()
    tail = resp.read()
    assert tail.strip() == b""
    conn.close()


def test_run_web_mode_switch_ui_and_shutdown(isolated_home):
    results: list[str | None] = []
    ready_port: list[int] = []

    orig_create = server.create_server

    def spy_create(*args, **kwargs):
        srv = orig_create(*args, **kwargs)
        ready_port.append(srv.server_address[1])
        return srv

    # 1. Switch to classic returns "classic"
    with patch.object(server, "create_server", side_effect=spy_create):
        t = threading.Thread(
            target=lambda: results.append(server.run_web_mode(host="127.0.0.1", port=0, open_browser=False)),
            daemon=True,
        )
        t.start()
        deadline = time.time() + 5
        while not ready_port and time.time() < deadline:
            time.sleep(0.02)
        port = ready_port[0]
        _, _, html_raw = _req(port, "GET", "/")
        tok = server._TOKEN_META_RX.search(html_raw.decode("utf-8")).group(0).split('content="')[1].split('"')[0]

        st, _, data = _json(port, "POST", "/api/system/switch-ui", token=tok, json_body={"mode": "classic"})
        assert st == 200
        assert data == {"ok": True, "mode": "classic"}
        t.join(timeout=5)
        assert not t.is_alive()
        assert results == ["classic"]

    # 2. Normal shutdown returns None and allows immediate rebind on same port
    ready_port.clear()
    results.clear()
    with patch.object(server, "create_server", side_effect=spy_create):
        t2 = threading.Thread(
            target=lambda: results.append(server.run_web_mode(host="127.0.0.1", port=port, open_browser=False)),
            daemon=True,
        )
        t2.start()
        deadline = time.time() + 5
        while not ready_port and time.time() < deadline:
            time.sleep(0.02)
        port2 = ready_port[0]
        _, _, html_raw2 = _req(port2, "GET", "/")
        tok2 = server._TOKEN_META_RX.search(html_raw2.decode("utf-8")).group(0).split('content="')[1].split('"')[0]
        st, _, data = _json(port2, "POST", "/api/system/shutdown", token=tok2, json_body={})
        assert st == 200
        assert data["action"] == "shutdown"
        t2.join(timeout=5)
        assert not t2.is_alive()
        assert results == [None]


def test_job_retention_and_cancel(web_srv):
    srv, ctx, port = web_srv
    tok = srv.session_token

    done_ev = threading.Event()

    def quick_work(job):
        job.progress(1, 2, "halfway")
        job.progress(2, 2, "finished")
        done_ev.set()
        return 42

    job = ctx.jobs.submit(quick_work, title="Quick Job", tool="cv_sorter")
    assert done_ev.wait(timeout=3.0)
    time.sleep(0.1)

    # Simulate JobRunner._cleanup dropping the finished job from jobs.jobs
    ctx.jobs.jobs.pop(job.id, None)
    st, _, res = _json(port, "GET", "/api/jobs", token=tok)
    assert st == 200
    found = [j for j in res["jobs"] if j["id"] == job.id]
    assert found and found[0]["status"] == "done"
    assert found[0]["title"] == "Quick Job"

    # Cancel a long-running job via API
    started = threading.Event()

    def slow_work(j):
        started.set()
        while not j.cancelled:
            time.sleep(0.02)

    j2 = ctx.jobs.submit(slow_work, title="Slow Job", tool="pdf_desk")
    assert started.wait(timeout=2.0)
    st, _, cres = _json(port, "POST", f"/api/jobs/{j2.id}/cancel", token=tok, json_body={})
    assert st == 200
    assert cres["cancelled"] is True
    time.sleep(0.1)
    st, _, res2 = _json(port, "GET", "/api/jobs", token=tok)
    found2 = [j for j in res2["jobs"] if j["id"] == j2.id]
    assert found2 and found2[0]["status"] == "cancelled"

    st, _, call = _json(port, "POST", "/api/jobs/cancel-all", token=tok, json_body={})
    assert st == 200 and call["cancelled"] is True


# --------------------------------------------------------------------------- System, Tools & Hubs
def test_bootstrap_commands_tools_and_hubs(web_srv):
    srv, ctx, port = web_srv
    tok = srv.session_token

    st, _, boot = _json(port, "GET", "/api/bootstrap", token=tok)
    assert st == 200
    assert boot["ok"] is True
    assert len(boot["tools"]) == 11
    assert "palette" in boot
    assert "settings_summary" in boot

    st, _, about = _json(port, "GET", "/api/system/about", token=tok)
    assert st == 200 and about["version"]

    st, _, cmds = _json(port, "GET", "/api/commands", token=tok)
    assert st == 200
    assert any(c["id"] == "theme.dark" for c in cmds["commands"])

    st, _, run_res = _json(port, "POST", "/api/commands/run", token=tok, json_body={"id": "theme.dark"})
    assert st == 200 and ctx.settings.get("ui.theme") == "dark"

    ctx.log("Sample log line", "info", "home")
    st, _, logs_res = _json(port, "GET", "/api/logs", token=tok)
    assert st == 200 and any(l["message"] == "Sample log line" for l in logs_res["logs"])

    # Tool visibility & ordering
    st, _, vis = _json(port, "POST", "/api/tools/visibility", token=tok, json_body={"id": "visa", "hidden": True})
    assert st == 200 and "visa" in vis["hidden_ids"]
    # Home cannot be hidden
    st, _, vis2 = _json(port, "POST", "/api/tools/visibility", token=tok, json_body={"id": "home", "hidden": True})
    assert st == 200 and "home" in vis2["visible_ids"]
    st, _, vis3 = _json(port, "POST", "/api/tools/show-all", token=tok, json_body={})
    assert st == 200 and vis3["hidden_ids"] == []

    # Send-to and hub shared files bar + SSE navigate
    q = ctx.events.subscribe()
    try:
        st, _, sent = _json(port, "POST", "/api/tools/send-to", token=tok, json_body={"tool_id": "passport", "paths": ["a.jpg"]})
        assert st == 200
        assert sent["navigate"]["tool"] == "extract"
        assert sent["navigate"]["tab"] == "passport"
        events = []
        for _ in range(10):
            ev = q.get(timeout=2.0)
            events.append(ev)
            if ev[0] == "navigate":
                break
        nav_evs = [e for e in events if e[0] == "navigate"]
        assert nav_evs and nav_evs[0][1]["tab"] == "passport"
    finally:
        ctx.events.unsubscribe(q)

    st, _, hf = _json(port, "GET", "/api/hubs/extract/files", token=tok)
    assert st == 200 and hf["files"] == ["a.jpg"]
    st, _, hf2 = _json(port, "POST", "/api/hubs/extract/files", token=tok, json_body={"paths": ["b.jpg"], "mode": "append"})
    assert st == 200 and hf2["files"] == ["a.jpg", "b.jpg"]
    st, _, htab = _json(port, "POST", "/api/hubs/extract/select-tab", token=tok, json_body={"tab_id": "ocr_match"})
    assert st == 200 and ctx.settings.get("extract.last_tab") == "ocr_match"
    st, _, hdel = _json(port, "POST", "/api/hubs/extract/deliver", token=tok, json_body={"tab_id": "screenshot"})
    assert st == 200 and hdel["navigate"]["tab"] == "screenshot"
    st, _, hclr = _json(port, "POST", "/api/hubs/extract/clear", token=tok, json_body={})
    assert st == 200 and hclr["files"] == []


# --------------------------------------------------------------------------- FS APIs
def test_fs_upload_list_complete_download_and_pickers(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    # Subprocess picker mocks (ensure no in-process Tk created)
    fake_proc = type("P", (), {"stdout": json.dumps({"ok": True, "paths": ["C:/test/a.pdf"], "cancelled": False}), "stderr": ""})()
    with patch.object(fs_api.subprocess, "run", return_value=fake_proc) as m_run:
        st, _, res = _json(port, "POST", "/api/fs/pick-files", token=tok, json_body={"title": "Pick"})
        assert st == 200 and res["paths"] == ["C:/test/a.pdf"]
        assert m_run.call_args[0][0][0] == sys.executable
    assert tk._default_root is None

    # Multipart upload + traversal sanitization
    boundary = "----WebKitFormBoundaryTest123"
    mp_body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="batch_id"\r\n\r\n'
        f"../evil_batch!\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="../../evil\\secret.txt"\r\n'
        f"Content-Type: text/plain\r\n\r\n"
        f"hello multipart\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    st, _, up_raw = _req(
        port,
        "POST",
        "/api/fs/upload",
        token=tok,
        raw_body=mp_body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert st == 200
    up = json.loads(up_raw.decode("utf-8"))
    staged = Path(up["paths"][0]).resolve()
    uploads_root = (settings_mod.data_dir() / "tmp" / "uploads").resolve()
    assert staged.is_file()
    assert staged.is_relative_to(uploads_root)
    assert staged.read_text(encoding="utf-8") == "hello multipart"

    # JSON base64 upload
    b64 = base64.b64encode(b"json upload bytes").decode("ascii")
    st, _, up2 = _json(
        port,
        "POST",
        "/api/fs/upload",
        token=tok,
        json_body={"batch_id": "batch42", "files": [{"name": "note.txt", "content_base64": b64}]},
    )
    assert st == 200 and Path(up2["paths"][0]).read_bytes() == b"json upload bytes"

    # FS list & complete
    st, _, roots = _json(port, "GET", "/api/fs/list", token=tok)
    assert st == 200 and roots["is_roots"] is True and len(roots["entries"]) >= 1

    sample_dir = tmp_path / "browse"
    sample_dir.mkdir()
    (sample_dir / "alpha.pdf").write_bytes(b"%PDF-1.4")
    (sample_dir / "beta.txt").write_text("hi", encoding="utf-8")
    st, _, listed = _json(
        port,
        "GET",
        "/api/fs/list?" + urllib.parse.urlencode({"path": str(sample_dir), "filter": "txt"}),
        token=tok,
    )
    assert st == 200
    assert [e["name"] for e in listed["entries"]] == ["beta.txt"]

    st, _, comp = _json(
        port,
        "GET",
        "/api/fs/complete?" + urllib.parse.urlencode({"prefix": str(sample_dir / "al")}),
        token=tok,
    )
    assert st == 200 and [i["name"] for i in comp["items"]] == ["alpha.pdf"]

    # Safe download: file OK, dir rejected, null byte rejected
    st, hdrs, dl = _req(
        port,
        "GET",
        "/api/fs/download?" + urllib.parse.urlencode({"path": str(sample_dir / "beta.txt"), "token": tok}),
    )
    assert st == 200 and dl == b"hi"
    assert "attachment" in hdrs["content-disposition"]

    st, _, _ = _req(
        port,
        "GET",
        "/api/fs/download?" + urllib.parse.urlencode({"path": str(sample_dir), "token": tok}),
    )
    assert st == 404

    st, _, _ = _req(
        port,
        "GET",
        "/api/fs/download?" + urllib.parse.urlencode({"path": "bad\x00path.txt", "token": tok}),
    )
    assert st == 400

    with patch.object(fs_api, "open_path") as m_open, patch.object(fs_api, "reveal") as m_rev:
        st, _, _ = _json(port, "POST", "/api/fs/open", token=tok, json_body={"path": str(sample_dir / "beta.txt")})
        assert st == 200 and m_open.called
        st, _, _ = _json(port, "POST", "/api/fs/reveal", token=tok, json_body={"path": str(sample_dir / "beta.txt")})
        assert st == 200 and m_rev.called


# --------------------------------------------------------------------------- Preview APIs
def test_preview_meta_page_thumb_text_scanclean_and_print(web_srv, tmp_path):
    srv, _ctx, port = web_srv
    tok = srv.session_token

    img_path = tmp_path / "scan.png"
    Image.new("RGB", (320, 440), color=(245, 245, 245)).save(img_path)
    txt_path = tmp_path / "notes.txt"
    txt_path.write_text("Candidate: Jane Doe\nEmail: jane@example.com", encoding="utf-8")

    st, _, meta = _json(
        port, "GET", "/api/preview/meta?" + urllib.parse.urlencode({"path": str(img_path)}), token=tok
    )
    assert st == 200 and meta["kind"] == "image" and meta["pages"] == 1 and meta["visual"] is True

    st, hdrs, png_bytes = _req(
        port,
        "GET",
        "/api/preview/page?" + urllib.parse.urlencode({"path": str(img_path), "page": 0, "width": 200}),
        token=tok,
    )
    assert st == 200 and hdrs["content-type"] == "image/png" and png_bytes.startswith(b"\x89PNG")

    st, hdrs, thumb_bytes = _req(
        port,
        "GET",
        "/api/preview/thumb?" + urllib.parse.urlencode({"path": str(img_path), "size": 100}),
        token=tok,
    )
    assert st == 200 and hdrs["content-type"] == "image/jpeg" and len(thumb_bytes) > 50

    st, _, text_res = _json(
        port, "GET", "/api/preview/text?" + urllib.parse.urlencode({"path": str(txt_path)}), token=tok
    )
    assert st == 200 and "Jane Doe" in text_res["text"]

    # ScanClean preview
    st, _, sc_res = _json(
        port,
        "POST",
        "/api/preview/scanclean",
        token=tok,
        json_body={"path": str(img_path), "page": 0, "view": "edit", "edit": {"rot": 90}},
    )
    assert st == 200 and sc_res["effective"]["rot"] == 90 and len(base64.b64decode(sc_res["image_base64"])) > 50

    # Print WYSIWYG preview
    st, _, pr_res = _json(
        port,
        "POST",
        "/api/preview/print",
        token=tok,
        json_body={
            "items": [{"path": str(img_path), "label": "Jane Doe", "enabled": True}],
            "settings": {"paper_size": "a4", "nup": 1},
        },
    )
    assert st == 200 and pr_res["total_sheets"] >= 1 and Path(pr_res["pdf_path"]).is_file()


# --------------------------------------------------------------------------- Settings, Palette, Rules, Sheets & Autocomplete
def test_settings_schema_palette_rules_sheets_and_autocomplete(web_srv, tmp_path):
    srv, ctx, port = web_srv
    tok = srv.session_token

    # All 26 pages & 7 groups
    st, _, schema = _json(port, "GET", "/api/settings/schema", token=tok)
    assert st == 200
    assert len(schema["pages"]) == 26
    assert [g["name"] for g in schema["groups"]] == [
        "App",
        "Engines & AI",
        "Documents & files",
        "Clean-up",
        "Extract",
        "Match & Sync",
        "Automation",
    ]

    # Theme palette computation (pure Python)
    _json(port, "POST", "/api/settings/set", token=tok, json_body={"updates": {"ui.theme": "dark", "ui.accent": "Teal", "ui.high_contrast": True}})
    st, _, pal = _json(port, "GET", "/api/theme/palette", token=tok)
    assert st == 200 and pal["palette"]["dark"] is True and pal["palette"]["accent"] == "#0d9488" and pal["palette"]["fg"] == "#ffffff"
    assert "ThemeManager" not in settings_api.__dict__

    # Reset single & reset page
    st, _, _ = _json(port, "POST", "/api/settings/reset", token=tok, json_body={"key": "ui.accent"})
    assert st == 200 and ctx.settings.get("ui.accent") == "Blue"
    st, _, rp = _json(port, "POST", "/api/settings/reset-page", token=tok, json_body={"page_id": "ui"})
    assert st == 200 and "ui.theme" in rp["reset_keys"]

    # Import JSON & import-old
    old_dir = tmp_path / "old_apps"
    old_dir.mkdir()
    (old_dir / "docpacker_config.json").write_text(json.dumps({"min_chars": 75}), encoding="utf-8")
    st, _, imp_old = _json(port, "POST", "/api/settings/import-old", token=tok, json_body={"folder": str(old_dir)})
    assert st == 200 and any("docpacker" in line for line in imp_old["lines"])

    st, _, imp = _json(port, "POST", "/api/settings/import", token=tok, json_body={"data": {"home.columns": 4}})
    assert st == 200 and ctx.settings.get("home.columns") == 4

    # Folders & libraries
    st, _, folders = _json(port, "GET", "/api/settings/folders", token=tok)
    assert st == 200 and len(folders["groups"]) >= 5
    st, _, libs = _json(port, "GET", "/api/settings/libraries", token=tok)
    assert st == 200 and len(libs["field_library"]) >= 5 and len(libs["csv_library"]) >= 5

    # Rules test
    st, _, rtest = _json(
        port,
        "POST",
        "/api/settings/rules/test",
        token=tok,
        json_body={
            "rule": {"kind": "builtin", "pattern": "email", "level": "required"},
            "sample": "Contact alice@example.com today",
        },
    )
    assert st == 200 and rtest["hit"] is True and rtest["values"] == ["alice@example.com"]

    # Sheets inspect
    csv_path = tmp_path / "candidates.csv"
    csv_path.write_text("Full Name,Phone,Position\nAli,123,Welder\n", encoding="utf-8")
    st, _, sh = _json(port, "POST", "/api/settings/sheets/inspect", token=tok, json_body={"path": str(csv_path), "header_row": 1})
    assert st == 200 and sh["all_columns"] == ["Full Name", "Phone", "Position"]

    # AI test & models (mocked)
    with patch.object(settings_api.llm, "ping", return_value=(True, "Connected", ["llama3.2"])), patch.object(
        settings_api.llm, "list_models", return_value=["llama3.2", "qwen2.5vl"]
    ):
        st, _, ait = _json(port, "POST", "/api/settings/ai/test", token=tok, json_body={})
        assert st == 200 and ait["connected"] is True and ait["models"] == ["llama3.2"]
        st, _, aim = _json(port, "GET", "/api/settings/ai/models", token=tok)
        assert st == 200 and "qwen2.5vl" in aim["models"]

    # Autocomplete full flow
    st, _, ac_fields = _json(port, "GET", "/api/autocomplete/fields", token=tok)
    assert st == 200 and any(f["id"] == "visa.position" for f in ac_fields["fields"])

    st, _, ac_f = _json(port, "GET", "/api/autocomplete/field/visa.position", token=tok)
    assert st == 200 and ac_f["field"]["id"] == "visa.position"

    st, _, _ = _json(
        port,
        "POST",
        "/api/autocomplete/field/visa.position",
        token=tok,
        json_body={"add_keyword": "Pipeline Inspector", "add_shortcut": {"abbr": "pi", "text": "Pipeline Inspector"}},
    )
    assert st == 200

    st, _, qres = _json(
        port, "POST", "/api/autocomplete/query", token=tok, json_body={"field_id": "visa.position", "text": "Pipe"}
    )
    assert st == 200 and any(it["text"] == "Pipeline Inspector" for it in qres["result"]["items"])

    st, _, eres = _json(
        port, "POST", "/api/autocomplete/expand", token=tok, json_body={"field_id": "visa.position", "text": "pi", "cursor": 2}
    )
    assert st == 200 and eres["expansion"]["text"] == "Pipeline Inspector"

    st, _, lres = _json(
        port, "POST", "/api/autocomplete/learn", token=tok, json_body={"field_id": "visa.name", "value": "Zaid Tariq"}
    )
    assert st == 200 and lres["stored"] == 1

    st, _, _ = _json(port, "POST", "/api/autocomplete/field/visa.name/forget", token=tok, json_body={})
    assert st == 200 and ctx.autocomplete.learned_count("visa.name") == 0

    st, _, _ = _json(
        port, "POST", "/api/autocomplete/import-keywords", token=tok, json_body={"field_id": "visa.position", "text": "Crane Operator\nRigger"}
    )
    assert st == 200

    st, _, imp_sc = _json(
        port, "POST", "/api/autocomplete/import-shortcuts", token=tok, json_body={"field_id": "visa.position", "text": "co = Crane Operator"}
    )
    assert st == 200 and imp_sc["imported"] == 1

    st, _, exp_sc = _json(port, "GET", "/api/autocomplete/export-shortcuts/visa.position", token=tok)
    assert st == 200 and "co = Crane Operator" in exp_sc["content"]

    st, _, _ = _json(port, "POST", "/api/autocomplete/bulk", token=tok, json_body={"field_ids": ["visa.position"], "enabled": False})
    assert st == 200 and ctx.autocomplete.is_enabled("visa.position") is False
    st, _, _ = _json(port, "POST", "/api/autocomplete/field/visa.position/reset", token=tok, json_body={})
    assert st == 200 and ctx.autocomplete.is_enabled("visa.position") is True
    st, _, _ = _json(port, "POST", "/api/autocomplete/master", token=tok, json_body={"enabled": False})
    assert st == 200 and ctx.autocomplete.master() is False


def test_aborted_preview_connection_does_not_print_traceback(web_srv, tmp_path, capsys):
    import socket
    import struct

    srv, ctx, port = web_srv
    tok = srv.session_token

    img_path = tmp_path / "large_preview.png"
    Image.effect_noise((1600, 1600), 64).convert("RGB").save(img_path, format="PNG")
    url_path = (
        "/api/preview/page?"
        + urllib.parse.urlencode({"path": str(img_path), "page": "0", "width": "1400", "fmt": "png", "token": tok})
    )

    capsys.readouterr()
    for _ in range(3):
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512)
            req_bytes = (
                f"GET {url_path} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req_bytes)
            try:
                sock.recv(16)
            except OSError:
                pass
        finally:
            sock.close()

    time.sleep(0.15)
    err_out = capsys.readouterr().err
    assert "Exception occurred during processing of request" not in err_out
    assert "ConnectionAbortedError" not in err_out

    st, _, boot = _json(port, "GET", "/api/bootstrap", token=tok)
    assert st == 200 and boot["ok"] is True
