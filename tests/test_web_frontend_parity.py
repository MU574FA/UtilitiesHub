"""Automated parity & structural verification for M4 Web Frontend SPA."""
from __future__ import annotations

import re
import urllib.request
from pathlib import Path

from utilshub.web.context import WebAppContext
from utilshub.web.server import create_server

STATIC_DIR = Path(__file__).resolve().parent.parent / "utilshub" / "web" / "static"

ALL_LEAF_TOOLS = {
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

ALL_HUBS = {"cleanup", "extract", "match", "automation"}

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


def _all_static_files() -> list[Path]:
    return sorted(p for p in STATIC_DIR.rglob("*") if p.is_file())


def _all_js_files() -> list[Path]:
    return sorted((STATIC_DIR / "js").rglob("*.js"))


def test_static_assets_exist_and_zero_external_urls() -> None:
    assert (STATIC_DIR / "index.html").is_file()
    for css_name in ("tokens.css", "shell.css", "components.css", "tools.css"):
        assert (STATIC_DIR / "css" / css_name).is_file()
    assert (STATIC_DIR / "js" / "app.js").is_file()

    files = _all_static_files()
    assert len(files) >= 20

    ext_rx = re.compile(r"https?://", re.I)
    for f in files:
        txt = f.read_text(encoding="utf-8")
        assert txt.strip(), f"{f} is empty"
        assert not ext_rx.search(txt), f"External HTTP(S) URL found in {f}"


def test_es_module_imports_resolve_on_disk() -> None:
    import_rx = re.compile(r"""(?:import|from)\s+['"](\.[^'"]+)['"]""")
    for js_file in _all_js_files():
        txt = js_file.read_text(encoding="utf-8")
        for m in import_rx.finditer(txt):
            rel = m.group(1)
            target = (js_file.parent / rel).resolve()
            assert target.is_file(), f"Broken ES import {rel!r} in {js_file}"


def test_all_frontend_api_routes_match_backend_router(tmp_path: Path) -> None:
    ctx = WebAppContext(settings_path=tmp_path / "settings.json")
    srv = create_server(ctx=ctx, host="127.0.0.1", port=0, session_token="test-tok")
    try:
        router = srv.router
        # Extract static `/api/...` paths from JS (preserving template literals normalized to `{param}`)
        api_rx = re.compile(r"""['"`](/api/[^'"`\s?#]+)['"`]""")
        # Note: template literal expressions like ${...} become `{p}` for matching
        tmpl_rx = re.compile(r"\$\{[^}]+\}")

        discovered: set[str] = set()
        for js_file in _all_js_files():
            txt = js_file.read_text(encoding="utf-8")
            for m in api_rx.finditer(txt):
                raw = m.group(1)
                if raw.endswith("/"):
                    continue
                norm = tmpl_rx.sub("placeholder", raw)
                discovered.add(norm)

        assert len(discovered) >= 60

        methods = ("GET", "POST", "PUT", "PATCH", "DELETE")
        unmatched: list[str] = []
        for api_path in sorted(discovered):
            if any(router.match(meth, api_path)[0] is not None for meth in methods):
                continue
            # Also try with a trailing segment if path ends with `/` prefix concatenation
            unmatched.append(api_path)

        assert not unmatched, f"Frontend calls API routes not registered on backend: {unmatched}"
    finally:
        ctx.shutdown()
        srv.server_close()


def test_server_serves_index_with_token_and_all_static_assets(tmp_path: Path) -> None:
    ctx = WebAppContext(settings_path=tmp_path / "settings.json")
    srv = create_server(ctx=ctx, host="127.0.0.1", port=0, session_token="spa-secret-123")
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        import threading

        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        with urllib.request.urlopen(f"{base}/") as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert '<meta name="utilshub-token" content="spa-secret-123">' in html
            assert '/js/app.js' in html
            assert '/css/tokens.css' in html

        for css_name in ("tokens.css", "shell.css", "components.css", "tools.css"):
            with urllib.request.urlopen(f"{base}/css/{css_name}") as resp:
                assert resp.status == 200
                assert "text/css" in resp.headers.get("Content-Type", "")

        for js_file in _all_js_files():
            rel = js_file.relative_to(STATIC_DIR).as_posix()
            with urllib.request.urlopen(f"{base}/{rel}") as resp:
                assert resp.status == 200
                assert "javascript" in resp.headers.get("Content-Type", "")
    finally:
        srv.shutdown()
        ctx.shutdown()
        srv.server_close()


def test_frontend_parity_coverage_for_tools_editors_and_lifecycle() -> None:
    combined_js = "\n".join(p.read_text(encoding="utf-8") for p in _all_js_files())
    index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    # 1. All 19 leaf tools & 4 hubs referenced in frontend
    for tid in ALL_LEAF_TOOLS | ALL_HUBS:
        assert tid in combined_js, f"Tool/Hub '{tid}' not referenced in frontend JS"

    # 2. All 8 record editors implemented
    rec_js = (STATIC_DIR / "js" / "views" / "record_editors.js").read_text(encoding="utf-8")
    for ed in ALL_RECORD_EDITORS:
        assert ed in rec_js, f"Record editor '{ed}' missing from record_editors.js"

    # 3. Settings custom panels & schema rendering
    set_js = (STATIC_DIR / "js" / "views" / "settings.js").read_text(encoding="utf-8")
    for panel in ("folders", "toolmanager", "ai", "autocomplete"):
        assert panel in set_js, f"Settings custom panel '{panel}' missing from settings.js"

    # 4. Key web-native components & lifecycle features
    assert "EventSource" in combined_js
    for ev_name in ("job", "log", "toast", "badges", "navigate", "tool_update", "settings_changed", "ui_mode"):
        assert ev_name in combined_js, f"SSE event '{ev_name}' missing from frontend"
    assert "eventSource.close()" in combined_js
    assert "/api/system/switch-ui" in combined_js
    assert "/api/system/shutdown" in combined_js
    assert "Classic UI" in index_html
    assert "data-ac-field" in combined_js
    assert "CleanEditor" in combined_js
    assert "Print Center" in combined_js
    assert "WhatsApp Chat" in combined_js
    assert "Command Palette" in combined_js
