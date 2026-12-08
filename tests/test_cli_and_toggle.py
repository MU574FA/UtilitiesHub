"""Tests for Milestone M1: CLI, UI mode supervisor loop, packaging, and Classic -> Web toggle."""
from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))

from utilshub import app as appmod  # noqa: E402


def test_parse_args_defaults_and_flags():
    args = appmod.parse_args([])
    assert args.ui == "web"
    assert args.host == "127.0.0.1"
    assert args.port == 0
    assert args.no_browser is False

    classic = appmod.parse_args(["--ui", "classic"])
    assert classic.ui == "classic"

    custom = appmod.parse_args([
        "--ui", "web",
        "--host", "127.0.0.1",
        "--port", "8765",
        "--no-browser",
    ])
    assert custom.ui == "web"
    assert custom.host == "127.0.0.1"
    assert custom.port == 8765
    assert custom.no_browser is True

    with pytest.raises(SystemExit):
        appmod.parse_args(["--ui", "invalid"])


def test_main_supervisor_loop_transitions(monkeypatch):
    calls: list[tuple[str, dict]] = []
    web_responses = iter(["classic", None])
    classic_responses = iter(["web"])

    def fake_run_web_mode(host: str = "127.0.0.1", port: int = 0, open_browser: bool = True):
        calls.append(("web", {"host": host, "port": port, "open_browser": open_browser}))
        return next(web_responses)

    def fake_run_classic_mode():
        calls.append(("classic", {}))
        return next(classic_responses)

    fake_web_pkg = types.ModuleType("utilshub.web")
    fake_web_server = types.ModuleType("utilshub.web.server")
    fake_web_server.run_web_mode = fake_run_web_mode
    fake_web_pkg.server = fake_web_server

    monkeypatch.setitem(sys.modules, "utilshub.web", fake_web_pkg)
    monkeypatch.setitem(sys.modules, "utilshub.web.server", fake_web_server)
    monkeypatch.setattr(appmod, "run_classic_mode", fake_run_classic_mode)

    rc = appmod.main(["--host", "127.0.0.1", "--port", "9123", "--no-browser"])
    assert rc == 0
    assert calls == [
        ("web", {"host": "127.0.0.1", "port": 9123, "open_browser": False}),
        ("classic", {}),
        ("web", {"host": "127.0.0.1", "port": 9123, "open_browser": False}),
    ]


def test_main_classic_only_does_not_import_web_server(monkeypatch):
    calls: list[str] = []

    def fake_run_classic_mode():
        calls.append("classic")
        return None

    monkeypatch.delitem(sys.modules, "utilshub.web.server", raising=False)
    monkeypatch.setattr(appmod, "run_classic_mode", fake_run_classic_mode)

    rc = appmod.main(["--ui", "classic"])
    assert rc == 0
    assert calls == ["classic"]


def test_run_classic_mode_sets_supervisor_flag(monkeypatch):
    created = []

    class DummyApp:
        def __init__(self):
            self._managed_by_supervisor = False
            self._switch_to = None
            self.ran = False
            created.append(self)

        def run(self):
            self.ran = True
            self._switch_to = "web"

    monkeypatch.setattr(appmod, "App", DummyApp)
    result = appmod.run_classic_mode()
    assert result == "web"
    assert len(created) == 1
    assert created[0]._managed_by_supervisor is True
    assert created[0].ran is True


def test_classic_app_toggle_ui_and_quit_behavior():
    script = r'''
import os, sys, tempfile, subprocess
from pathlib import Path

HERE = Path.cwd()
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests" / "ui_smoke"))

import faketk
faketk.install()
faketk.Widget.winfo_rootx = lambda self: 0
faketk.Widget.winfo_rooty = lambda self: 0
faketk.Widget.winfo_height = lambda self: 600
faketk.Widget.winfo_reqheight = lambda self: 200
faketk.Widget.winfo_screenwidth = lambda self: 1920
faketk.Widget.winfo_screenheight = lambda self: 1080
faketk.Tk.tk = type("FakeTcl", (), {"call": staticmethod(lambda *a, **k: None)})()
faketk.Tk.winfo_fpixels = lambda self, *a: 96.0

tmp = Path(tempfile.mkdtemp())
os.environ["UTILSHUB_HOME"] = str(tmp / "data")

from utilshub import app as appmod

app = appmod.App(settings_path=tmp / "settings.json")
assert app._managed_by_supervisor is False
assert app._switch_to is None

# 1. Command palette exposes ui.web
cmds = {c.id: c for c in app.all_commands()}
assert "ui.web" in cmds
assert cmds["ui.web"].title == "Switch to Web UI (browser)"

# 2. View menu exposes Switch to Web UI
view_menu = next(menu for kind, label, menu in app.menubar.entries if kind == "cascade" and label == "View")
view_cmds = [(label, fn) for kind, label, fn in view_menu.entries if kind == "command"]
assert any(label == "Switch to Web UI" for label, _ in view_cmds), view_cmds

# 3. Nav bar exposes Web UI toggle button next to Settings
nav_texts = [w._kw.get("text", "") for w in app.nav.winfo_children() if hasattr(w, "_kw")]
assert any("Web UI" in str(t) for t in nav_texts), nav_texts
assert any("Settings" in str(t) for t in nav_texts), nav_texts

# 4. Cancelling quit during active job resets _switch_to = None and keeps root alive
class FakeActiveJob:
    fraction = 0.5
    title = "Working"

app.jobs.active = lambda: [FakeActiveJob()]
appmod.confirm = lambda *a, **k: False
destroyed = []
orig_destroy = app.root.destroy
app.root.destroy = lambda: destroyed.append(True) or orig_destroy()

app.switch_to_web()
assert app._switch_to is None, "Cancelled exit must reset _switch_to to None"
assert destroyed == [], "Cancelled exit must not destroy root"

# 5. Confirmed / idle switch_to_web sets _switch_to == "web" and quits cleanly
app.jobs.active = lambda: []
app.switch_to_web()
assert app._switch_to == "web"
assert destroyed == [True]

# 6. Standalone fallback in App.run() spawns web mode when _managed_by_supervisor is False
popen_calls = []
orig_popen = subprocess.Popen
subprocess.Popen = lambda cmd, *a, **k: popen_calls.append(cmd)
app.root.mainloop = lambda: None
app._managed_by_supervisor = False
app._switch_to = "web"
app.run()
assert popen_calls == [[sys.executable, "-m", "utilshub", "--ui", "web"]], popen_calls

# When managed by supervisor, App.run() does NOT spawn a subprocess
popen_calls.clear()
app._managed_by_supervisor = True
app._switch_to = "web"
app.run()
assert popen_calls == []

subprocess.Popen = orig_popen
print("CLASSIC_TOGGLE_OK")
'''
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        cwd=str(ROOT_DIR),
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "CLASSIC_TOGGLE_OK" in proc.stdout


def test_zero_new_third_party_deps_and_package_data():
    expected_deps = {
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

    req_lines = [
        line.strip()
        for line in (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    req_names = {line.split(">=")[0].split("==")[0].strip().lower() for line in req_lines}
    assert req_names == expected_deps | {"send2trash"}

    pyproject_text = (ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib
        data = tomllib.loads(pyproject_text)
        proj_deps = {
            d.split(">=")[0].split("==")[0].strip().lower()
            for d in data["project"]["dependencies"]
        }
        assert proj_deps == expected_deps
        pkg_data = data["tool"]["setuptools"]["package-data"]["utilshub"]
        for glob in ("web/static/*", "web/static/css/*", "web/static/js/*", "web/static/js/**/*"):
            assert glob in pkg_data
    except ModuleNotFoundError:
        assert "[tool.setuptools.package-data]" in pyproject_text
        for glob in ("web/static/*", "web/static/css/*", "web/static/js/*", "web/static/js/**/*"):
            assert glob in pyproject_text


def test_entrypoints_forward_cli_args():
    bat_text = (ROOT_DIR / "Start-UtilsHub.bat").read_text(encoding="utf-8")
    assert "python run.py %*" in bat_text

    for entry_code in (
        "import runpy, sys; sys.argv = ['run.py', '--help']; runpy.run_path('run.py', run_name='__main__')",
        "import runpy, sys; sys.argv = ['utilshub', '--help']; runpy.run_module('utilshub', run_name='__main__')",
    ):
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", entry_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            cwd=str(ROOT_DIR),
        )
        assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
        assert "--ui {web,classic}" in proc.stdout
        assert "--no-browser" in proc.stdout
