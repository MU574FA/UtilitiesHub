"""Milestone M5: End-to-End Black-Box Acceptance & Web Parity Tests.

Verifies `ORIGINAL_REQUEST.md` and `SPEC.md` end-to-end against live HTTP/SSE
servers, CLI entrypoints, bidirectional Classic <-> Web toggles, zero extra
dependencies, offline-first static assets, and parity across all 19 leaf tools,
4 hubs, 26 settings pages, and 8 record editors.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))

from utilshub import app as appmod  # noqa: E402
from utilshub.web import context as ctx_mod  # noqa: E402
from utilshub.web import server as srv_mod  # noqa: E402

STATIC_DIR = ROOT_DIR / "utilshub" / "web" / "static"

ALL_TOP_LEVEL_IDS = [
    "home",
    "visa",
    "cv_sorter",
    "docpacker",
    "candidate_lookup",
    "file_picker",
    "cleanup",
    "pdf_desk",
    "extract",
    "match",
    "automation",
]

ALL_HUB_IDS = {"cleanup", "extract", "match", "automation"}

ALL_LEAF_TOOL_IDS = {
    "home",
    "visa",
    "cv_sorter",
    "docpacker",
    "candidate_lookup",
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

EXPECTED_SETTINGS_GROUPS = [
    "App",
    "Engines & AI",
    "Documents & files",
    "Clean-up",
    "Extract",
    "Match & Sync",
    "Automation",
]

ALL_RECORD_EDITORS = {
    "fields",
    "checks",
    "doctypes",
    "csv_columns",
    "clipboard",
    "links",
    "rules",
    "candidate_sheets",
}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _extract_token(html_text: str) -> str:
    m = re.search(r'<meta\s+name=["\']utilshub-token["\']\s+content=["\']([^"\']*)["\']', html_text, re.I)
    assert m, "Could not find <meta name='utilshub-token'> in GET / response"
    return m.group(1)


def _http_get(url: str, token: str | None = None, timeout: float = 15.0) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {}
    if token:
        headers["X-UtilsHub-Token"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()


def _http_get_json(url: str, token: str) -> dict:
    st, _hdrs, raw = _http_get(url, token=token)
    assert st == 200
    return json.loads(raw.decode("utf-8"))


def _http_post_json(url: str, token: str, payload: dict | None = None, timeout: float = 20.0) -> dict:
    data = json.dumps(payload if payload is not None else {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "X-UtilsHub-Token": token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def _http_upload_multipart(url: str, token: str, field: str, filename: str, content: bytes, ctype: str) -> dict:
    boundary = "----UtilsHubE2E" + uuid.uuid4().hex[:10]
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "X-UtilsHub-Token": token,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def _make_pdf(path: Path, lines: list[str]) -> Path:
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz  # type: ignore

    doc = fitz.open()
    for text in lines:
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 80), text, fontsize=12)
    doc.save(str(path))
    doc.close()
    return path


class _SSEReader:
    """Background SSE stream consumer using stdlib http.client."""

    def __init__(self, port: int, token: str) -> None:
        self.port = port
        self.token = token
        self.connected = threading.Event()
        self.closed = threading.Event()
        self.events: list[tuple[str, dict]] = []
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        assert self.connected.wait(timeout=5.0), "SSE stream did not connect in time"

    def _run(self) -> None:
        try:
            self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            self._conn.request("GET", f"/api/events?token={self.token}")
            resp = self._conn.getresponse()
            if resp.status != 200:
                return
            ev_name = "message"
            data_lines: list[str] = []
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith(":"):
                    if "connected" in line:
                        self.connected.set()
                    continue
                if line == "":
                    if data_lines:
                        raw_data = "\n".join(data_lines)
                        try:
                            parsed = json.loads(raw_data)
                        except ValueError:
                            parsed = {"raw": raw_data}
                        with self._lock:
                            self.events.append((ev_name, parsed))
                    ev_name = "message"
                    data_lines = []
                    continue
                if line.startswith("event:"):
                    ev_name = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data_lines.append(line.split(":", 1)[1].strip())
        except OSError:
            pass
        finally:
            self.closed.set()

    def wait_for(self, event_type: str, predicate=None, timeout: float = 5.0) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                for ev, data in self.events:
                    if ev == event_type and (predicate is None or predicate(data)):
                        return data
            time.sleep(0.05)
        return None

    def close(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._thread.join(timeout=2.0)


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "utilshub_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("UTILSHUB_HOME", str(home))
    return home


# --------------------------------------------------------------------------- 1. Dependencies & Offline Static Assets
def test_zero_new_dependencies_and_offline_static_assets() -> None:
    expected_pyproject_deps = {
        "pymupdf",
        "pillow",
        "numpy",
        "pytesseract",
        "python-docx",
        "python-pptx",
        "openpyxl",
        "watchdog",
        "rapidfuzz",
        "arabic-reshaper",
        "python-bidi",
    }
    expected_req_deps = expected_pyproject_deps | {"send2trash"}

    req_lines = [
        line.strip()
        for line in (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    req_names = {re.split(r"[><=!~]", line, maxsplit=1)[0].strip().lower() for line in req_lines}
    assert req_names == expected_req_deps

    import tomllib

    pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    proj_deps = {
        re.split(r"[><=!~]", d, maxsplit=1)[0].strip().lower()
        for d in pyproject["project"]["dependencies"]
    }
    assert proj_deps == expected_pyproject_deps

    static_files = [p for p in STATIC_DIR.rglob("*") if p.is_file()]
    assert len(static_files) >= 20
    ext_url_rx = re.compile(r"https?://", re.I)
    for asset in static_files:
        text = asset.read_text(encoding="utf-8")
        assert not ext_url_rx.search(text), f"External CDN/URL found in {asset}"


# --------------------------------------------------------------------------- 2. Default Launch & --ui CLI Flags
def test_default_launch_opens_web_browser_and_cli_flags_dispatch(isolated_home, monkeypatch) -> None:
    # A. Subprocess entrypoint check without launching GUI/browser
    for code in (
        "import runpy, sys; sys.argv = ['run.py', '--help']; runpy.run_path('run.py', run_name='__main__')",
        "import runpy, sys; sys.argv = ['utilshub', '--help']; runpy.run_module('utilshub', run_name='__main__')",
    ):
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", code],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
        assert "--ui {web,classic}" in proc.stdout
        assert "--no-browser" in proc.stdout

    # B. Launching main([]) with NO --ui starts real web mode & calls webbrowser.open("http://127.0.0.1:<port>/")
    opened_urls: list[str] = []
    browser_called = threading.Event()

    def fake_open(url: str, new: int = 0, autoraise: bool = True) -> bool:
        opened_urls.append(url)
        browser_called.set()
        return True

    monkeypatch.setattr(srv_mod.webbrowser, "open", fake_open)
    monkeypatch.setattr(
        appmod,
        "run_classic_mode",
        lambda: (_ for _ in ()).throw(AssertionError("Default launch must NOT start classic mode")),
    )

    port = _find_free_port()
    exit_codes: list[int] = []

    def run_default():
        exit_codes.append(appmod.main(["--port", str(port)]))

    t = threading.Thread(target=run_default, daemon=True)
    t.start()
    try:
        assert browser_called.wait(timeout=8.0), "webbrowser.open was not called on default launch"
        assert len(opened_urls) == 1
        assert opened_urls[0] == f"http://127.0.0.1:{port}/"

        # Verify the live server responds and shut it down cleanly
        _st, _hdrs, html_bytes = _http_get(f"http://127.0.0.1:{port}/")
        tok = _extract_token(html_bytes.decode("utf-8"))
        res = _http_post_json(f"http://127.0.0.1:{port}/api/system/shutdown", tok, {})
        assert res["ok"] is True
    finally:
        t.join(timeout=8.0)

    assert exit_codes == [0]

    # C. Explicit --ui web --no-browser suppresses webbrowser.open
    opened_urls.clear()
    port2 = _find_free_port()
    exit_codes2: list[int] = []
    t2 = threading.Thread(
        target=lambda: exit_codes2.append(appmod.main(["--ui", "web", "--port", str(port2), "--no-browser"])),
        daemon=True,
    )
    t2.start()
    try:
        # Wait briefly for server socket to listen
        deadline = time.monotonic() + 8.0
        tok2 = ""
        while time.monotonic() < deadline:
            try:
                _st, _hdrs, html_bytes = _http_get(f"http://127.0.0.1:{port2}/")
                tok2 = _extract_token(html_bytes.decode("utf-8"))
                break
            except Exception:
                time.sleep(0.05)
        assert tok2, "Server did not start in --ui web --no-browser mode"
        assert opened_urls == []
        _http_post_json(f"http://127.0.0.1:{port2}/api/system/shutdown", tok2, {})
    finally:
        t2.join(timeout=8.0)
    assert exit_codes2 == [0]

    # D. Explicit --ui classic invokes classic mode without starting web mode
    classic_calls: list[str] = []
    monkeypatch.setattr(appmod, "run_classic_mode", lambda: classic_calls.append("classic") or None)
    assert appmod.main(["--ui", "classic"]) == 0
    assert classic_calls == ["classic"]


# --------------------------------------------------------------------------- 3. Live Server + SSE + Bidirectional Toggle + Port Reuse
def test_live_server_sse_switch_ui_port_reuse_and_classic_toggle_roundtrip(isolated_home) -> None:
    """Black-box roundtrip: web -> switch-ui('classic') -> classic(faketk switch_to_web) -> web(same port!) -> shutdown."""
    port = _find_free_port()

    # Phase 1: Real run_web_mode + live SSE + POST /api/system/switch-ui + port reuse
    web_results: list[str | None] = []
    t1 = threading.Thread(
        target=lambda: web_results.append(srv_mod.run_web_mode(host="127.0.0.1", port=port, open_browser=False)),
        daemon=True,
    )
    t1.start()

    tok1 = ""
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        try:
            _st, _hdrs, html_bytes = _http_get(f"http://127.0.0.1:{port}/")
            tok1 = _extract_token(html_bytes.decode("utf-8"))
            break
        except Exception:
            time.sleep(0.05)
    assert tok1

    sse = _SSEReader(port, tok1)
    sse.start()
    try:
        resp = _http_post_json(f"http://127.0.0.1:{port}/api/system/switch-ui", tok1, {"mode": "classic"})
        assert resp["ok"] is True
        assert resp["mode"] == "classic"

        ev = sse.wait_for("ui_mode", lambda d: d.get("mode") == "classic", timeout=5.0)
        assert ev is not None, "Expected ui_mode SSE event on switch-ui"
        assert sse.closed.wait(timeout=5.0), "SSE stream did not unblock/close cleanly on switch-ui"
    finally:
        sse.close()
        t1.join(timeout=8.0)

    assert not t1.is_alive()
    assert web_results == ["classic"]

    # Immediately rebind the EXACT SAME port (verifies allow_reuse_address + clean server_close)
    web_results2: list[str | None] = []
    t2 = threading.Thread(
        target=lambda: web_results2.append(srv_mod.run_web_mode(host="127.0.0.1", port=port, open_browser=False)),
        daemon=True,
    )
    t2.start()

    tok2 = ""
    deadline2 = time.monotonic() + 8.0
    while time.monotonic() < deadline2:
        try:
            _st, _hdrs, html_bytes = _http_get(f"http://127.0.0.1:{port}/")
            tok2 = _extract_token(html_bytes.decode("utf-8"))
            break
        except Exception:
            time.sleep(0.05)
    assert tok2, "Restarting run_web_mode on same port failed (Address already in use?)"

    sse2 = _SSEReader(port, tok2)
    sse2.start()
    try:
        shut = _http_post_json(f"http://127.0.0.1:{port}/api/system/shutdown", tok2, {})
        assert shut["ok"] is True
        ev2 = sse2.wait_for("ui_mode", lambda d: d.get("action") == "shutdown", timeout=5.0)
        assert ev2 is not None
        assert sse2.closed.wait(timeout=5.0)
    finally:
        sse2.close()
        t2.join(timeout=8.0)

    assert not t2.is_alive()
    assert web_results2 == [None]

    # Phase 2: Full supervisor loop in isolated subprocess with headless faketk Classic App.switch_to_web()
    sub_port = _find_free_port()
    script = f"""
import json, os, re, sys, threading, time, urllib.request
from pathlib import Path

ROOT = Path({str(ROOT_DIR)!r})
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "ui_smoke"))
os.environ["UTILSHUB_HOME"] = {str(isolated_home)!r}

import faketk
faketk.install()
faketk.Widget.winfo_rootx = lambda self: 0
faketk.Widget.winfo_rooty = lambda self: 0
faketk.Widget.winfo_height = lambda self: 600
faketk.Widget.winfo_reqheight = lambda self: 200
faketk.Widget.winfo_screenwidth = lambda self: 1920
faketk.Widget.winfo_screenheight = lambda self: 1080
faketk.Tk.tk = type("FakeTcl", (), {{"call": staticmethod(lambda *a, **k: None)}})()
faketk.Tk.winfo_fpixels = lambda self, *a: 96.0

from utilshub import app as appmod
from utilshub.web import server as srv_mod

opened_urls = []
srv_mod.webbrowser.open = lambda url, new=2: opened_urls.append(url) or True

# Patch classic App.run so once mainloop starts, it sets a persistent setting and invokes switch_to_web()
orig_run = appmod.App.run
classic_visited = []
def auto_toggle_run(self):
    classic_visited.append(self._managed_by_supervisor)
    self.settings.set("ui.accent", "Teal")
    self.root.mainloop = lambda: self.switch_to_web()
    orig_run(self)
appmod.App.run = auto_toggle_run

driver_errors = []
def client_driver():
    try:
        # 1. Wait for first web phase and switch to classic
        base = "http://127.0.0.1:{sub_port}"
        tok = ""
        for _ in range(100):
            try:
                with urllib.request.urlopen(base + "/") as r:
                    html = r.read().decode("utf-8")
                m = re.search(r'<meta\\s+name=["\\']utilshub-token["\\']\\s+content=["\\']([^"\\']*)["\\']', html)
                if m:
                    tok = m.group(1)
                    break
            except Exception:
                time.sleep(0.05)
        assert tok, "First web phase did not respond"
        req = urllib.request.Request(
            base + "/api/system/switch-ui",
            data=json.dumps({{"mode": "classic"}}).encode("utf-8"),
            headers={{"X-UtilsHub-Token": tok, "Content-Type": "application/json"}},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            assert json.loads(r.read().decode("utf-8"))["mode"] == "classic"

        # 2. Wait for classic -> web transition on the SAME port (with new token!)
        tok2 = ""
        for _ in range(120):
            try:
                with urllib.request.urlopen(base + "/") as r:
                    html2 = r.read().decode("utf-8")
                m2 = re.search(r'<meta\\s+name=["\\']utilshub-token["\\']\\s+content=["\\']([^"\\']*)["\\']', html2)
                if m2 and m2.group(1) != tok:
                    tok2 = m2.group(1)
                    break
            except Exception:
                time.sleep(0.05)
        assert tok2, "Second web phase after Classic.switch_to_web() did not start"

        # Verify Classic setting persisted into Web mode
        with urllib.request.urlopen(urllib.request.Request(base + "/api/bootstrap", headers={{"X-UtilsHub-Token": tok2}})) as r:
            boot = json.loads(r.read().decode("utf-8"))
        assert boot["settings_summary"]["ui.accent"] == "Teal", boot["settings_summary"]

        # 3. Clean shutdown
        req2 = urllib.request.Request(
            base + "/api/system/shutdown",
            data=b"{{}}",
            headers={{"X-UtilsHub-Token": tok2, "Content-Type": "application/json"}},
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=10) as r:
            assert json.loads(r.read().decode("utf-8"))["ok"] is True
    except Exception as exc:
        driver_errors.append(repr(exc))

drv = threading.Thread(target=client_driver, daemon=True)
drv.start()
rc = appmod.main(["--port", "{sub_port}"])
drv.join(timeout=10.0)
assert not driver_errors, driver_errors
assert rc == 0
assert classic_visited == [True]
assert opened_urls == ["http://127.0.0.1:{sub_port}/", "http://127.0.0.1:{sub_port}/"], opened_urls
print("SUPERVISOR_ROUNDTRIP_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "SUPERVISOR_ROUNDTRIP_OK" in proc.stdout


# --------------------------------------------------------------------------- 4. Full Live Server Parity Smoke & Interactive Roundtrips
@pytest.fixture
def live_server(isolated_home):
    ctx = ctx_mod.WebAppContext(isolated_home / "settings.json")
    srv = srv_mod.create_server(ctx=ctx, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield srv, ctx, port, f"http://127.0.0.1:{port}"
    ctx.shutdown()
    srv.shutdown()
    srv.server_close()
    t.join(timeout=3.0)


def test_live_server_full_parity_and_interactive_roundtrips(live_server, tmp_path) -> None:
    srv, ctx, port, base = live_server

    # 1. Fetch GET / and extract <meta name="utilshub-token">
    st, hdrs, html_bytes = _http_get(f"{base}/")
    assert st == 200
    assert "access-control-allow-origin" not in hdrs
    tok = _extract_token(html_bytes.decode("utf-8"))
    assert tok == srv.session_token

    # 2. Bootstrap, Tools (11 top-level, 4 hubs, 19 leaf tools), Settings (26 pages, 7 groups), Theme, Commands
    boot = _http_get_json(f"{base}/api/bootstrap", tok)
    assert boot["ok"] is True
    assert boot["app_name"]
    assert boot["palette"]["accent"]

    tools_res = _http_get_json(f"{base}/api/tools", tok)
    top_ids = [t["id"] for t in tools_res["tools"]]
    assert set(top_ids) == set(ALL_TOP_LEVEL_IDS)
    assert len(top_ids) == 11
    hub_ids = {t["id"] for t in tools_res["tools"] if t.get("is_hub")}
    assert hub_ids == ALL_HUB_IDS
    leaf_ids = set()
    for t in tools_res["tools"]:
        if t.get("is_hub"):
            for m in t.get("members", []):
                leaf_ids.add(m["id"])
        else:
            leaf_ids.add(t["id"])
    assert leaf_ids == ALL_LEAF_TOOL_IDS
    assert len(leaf_ids) == 19

    schema = _http_get_json(f"{base}/api/settings/schema", tok)
    assert len(schema["pages"]) == 26
    assert [g["name"] for g in schema["groups"]] == EXPECTED_SETTINGS_GROUPS
    editor_kinds = {
        o.get("editor")
        for p in schema["pages"]
        for o in p.get("opts", [])
        if o.get("editor")
    }
    assert {"fields", "doctypes", "csv_columns", "clipboard", "links", "candidate_sheets"} <= editor_kinds
    rec_editors_js = (STATIC_DIR / "js" / "views" / "record_editors.js").read_text(encoding="utf-8")
    assert ALL_RECORD_EDITORS <= {ed for ed in ALL_RECORD_EDITORS if ed in rec_editors_js}

    # Secret masking in /api/settings/values
    _http_post_json(f"{base}/api/settings/set", tok, {"key": "ai.api_key", "value": "sk-e2e-secret-999"})
    vals = _http_get_json(f"{base}/api/settings/values", tok)
    assert vals["values"]["ai.api_key"] == {"__masked__": True, "has_value": True}
    assert "sk-e2e-secret-999" not in json.dumps(vals)

    palette = _http_get_json(f"{base}/api/theme/palette", tok)
    assert palette["palette"]["bg"]

    libs = _http_get_json(f"{base}/api/settings/libraries", tok)
    assert libs["field_library"] and libs["csv_library"] and libs["rule_library"] and libs["check_types"]
    rule_test = _http_post_json(
        f"{base}/api/settings/rules/test",
        tok,
        {"sample": "Passport Number: A1234567", "rule": {"label": "Has passport", "kind": "keywords", "pattern": "passport"}},
    )
    assert rule_test["ok"] is True and rule_test["hit"] is True

    cmds = _http_get_json(f"{base}/api/commands", tok)
    cmd_titles = [c["title"] for c in cmds["commands"]]
    assert any("Switch to Classic UI" in t for t in cmd_titles)

    # 3. Verify every one of the 19 leaf tools responds cleanly over real HTTP
    leaf_get_endpoints = [
        "/api/tools/home/state",
        "/api/tools/visa/state",
        "/api/tools/cv_sorter/state",
        "/api/tools/docpacker/state",
        "/api/tools/candidate_lookup/sources",
        "/api/tools/file_picker/state",
        "/api/tools/duplicates/state",
        "/api/tools/scan_cleaner/state",
        "/api/tools/pdf_desk/state",
        "/api/tools/screenshot/state",
        "/api/tools/ocr_match/state",
        "/api/tools/passport/state",
        "/api/tools/similarity_search/state",
        "/api/tools/badge_extractor/state",
        "/api/tools/name_matcher/state",
        "/api/tools/sheet_sync/state",
        "/api/tools/workflows/state",
        "/api/tools/autopilot/state",
        "/api/tools/history/entries",
    ]
    assert len(leaf_get_endpoints) == 19
    for ep in leaf_get_endpoints:
        data = _http_get_json(f"{base}{ep}", tok)
        assert data["ok"] is True, f"Failed GET {ep}: {data}"

    # 4. Open SSE stream and exercise real HTTP roundtrips + SSE toast/job/navigate delivery
    sse = _SSEReader(port, tok)
    sse.start()
    try:
        # A. Upload PDF via POST /api/fs/upload -> stage in Hub shared bar -> deliver -> navigate SSE
        sample_pdf = _make_pdf(tmp_path / "e2e_sample.pdf", ["Ali Hassan\nPassport: P1234567\nCV Resume"])
        up = _http_upload_multipart(
            f"{base}/api/fs/upload",
            tok,
            field="file",
            filename="e2e_sample.pdf",
            content=sample_pdf.read_bytes(),
            ctype="application/pdf",
        )
        assert up["ok"] is True and len(up["paths"]) == 1
        uploaded_path = up["paths"][0]
        assert Path(uploaded_path).is_file()

        staged = _http_post_json(f"{base}/api/hubs/cleanup/files", tok, {"paths": [uploaded_path]})
        assert staged["files"] == [uploaded_path]
        delivered = _http_post_json(f"{base}/api/hubs/cleanup/deliver", tok, {"tab_id": "duplicates"})
        assert delivered["navigate"]["tool"] == "cleanup"
        assert delivered["navigate"]["tab"] == "duplicates"
        nav_ev = sse.wait_for("navigate", lambda d: d.get("tab") == "duplicates", timeout=5.0)
        assert nav_ev is not None, "Expected navigate SSE event after hub deliver"

        # B. Visa Tracker: create person -> export people XLSX -> download via /api/fs/download
        person_res = _http_post_json(
            f"{base}/api/tools/visa/person",
            tok,
            {
                "name": "Zaid Tariq",
                "passport_no": "A9988776",
                "phone": "+9647701234567",
                "visa_issue": "2026-11-01",
                "visa_days": "60",
            },
        )
        assert person_res["ok"] is True and person_res["person"]["name"] == "Zaid Tariq"

        exp_res = _http_post_json(f"{base}/api/tools/visa/export/people", tok, {"format": "xlsx"})
        assert exp_res["ok"] is True and exp_res["download_url"].startswith("/api/fs/download")
        st_dl, _hdrs_dl, xlsx_bytes = _http_get(f"{base}{exp_res['download_url']}")
        assert st_dl == 200 and xlsx_bytes[:2] == b"PK"

        # C. PDF Desk: add uploaded PDF -> merge-save -> download merged PDF
        _http_post_json(f"{base}/api/tools/pdf_desk/add-paths", tok, {"paths": [uploaded_path]})
        merged = _http_post_json(f"{base}/api/tools/pdf_desk/merge-save", tok, {"stage": True})
        assert merged["ok"] is True and merged["pages"] == 1
        st_pdf, _hdrs_pdf, pdf_bytes = _http_get(f"{base}{merged['download_url']}")
        assert st_pdf == 200 and pdf_bytes[:4] == b"%PDF"

        # D. DocPacker: add PDF -> verify state recognises/tracks entry
        dp_add = _http_post_json(f"{base}/api/tools/docpacker/add-paths", tok, {"paths": [uploaded_path]})
        assert dp_add["ok"] is True
        dp_state = _http_get_json(f"{base}/api/tools/docpacker/state", tok)
        assert dp_state["ok"] is True and len(dp_state["entries"]) == 1

        # E. CV Sorter: add CV PDF -> verify queue state
        cv_file = _make_pdf(tmp_path / "cv_candidate.pdf", ["Noor Al-Din\nSoftware Engineer\nPhone: 07701112233"])
        cv_add = _http_post_json(f"{base}/api/tools/cv_sorter/add-files", tok, {"paths": [str(cv_file)]})
        assert cv_add["ok"] is True and cv_add["queued"] == 1
        cv_state = _http_get_json(f"{base}/api/tools/cv_sorter/state", tok)
        assert cv_state["ok"] is True and len(cv_state["items"]) == 1

        # F. Workflows: save + run workflow -> verify toast SSE + History entries
        wf_dest = tmp_path / "wf_out"
        wf_save = _http_post_json(
            f"{base}/api/tools/workflows/save",
            tok,
            {
                "name": "E2E Copy",
                "workflow": {
                    "name": "E2E Copy",
                    "steps": [
                        {"brick": "given", "params": {}, "enabled": True},
                        {"brick": "to_folder", "params": {"dest": str(wf_dest), "action": "copy", "by": "none"}, "enabled": True},
                    ],
                },
            },
        )
        assert wf_save["ok"] is True
        toast_ev = sse.wait_for("toast", lambda d: "Saved" in str(d.get("message", "")), timeout=5.0)
        assert toast_ev is not None, "Expected toast SSE event after workflow save"

        wf_src = tmp_path / "wf_in.txt"
        wf_src.write_text("workflow payload", encoding="utf-8")
        wf_run = _http_post_json(
            f"{base}/api/tools/workflows/run",
            tok,
            {"inputs": [str(wf_src)], "preview": False},
        )
        assert wf_run["ok"] is True and (wf_dest / "wf_in.txt").is_file()

        hist = _http_get_json(f"{base}/api/tools/history/entries", tok)
        assert hist["ok"] is True and hist["count"] >= 1

        # G. Background Job -> verify `job` SSE event delivery
        job_done = threading.Event()
        ctx.jobs.submit(
            lambda j: (j.progress(1, 2, "halfway"), j.progress(2, 2, "done"), "ok")[-1],
            "E2E Background Job",
            tool="home",
            on_done=lambda _r: job_done.set(),
        )
        assert job_done.wait(timeout=5.0)
        job_ev = sse.wait_for("job", lambda d: d.get("title") == "E2E Background Job" and d.get("status") == "done", timeout=5.0)
        assert job_ev is not None, "Expected job SSE event for background job completion"
    finally:
        sse.close()
