"""Local stdlib HTTP/SSE server, security middleware, router, and shell/hub endpoints."""
from __future__ import annotations

import email.policy
import errno
import html
import hmac
import json
import logging
import mimetypes
import queue
import re
import secrets
import signal
import sys
import threading
import urllib.parse
import webbrowser
from dataclasses import dataclass
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .. import APP_NAME, __version__
from ..core import toolorder
from ..core.settings import data_dir
from . import fs_api, preview_api, settings_api
from .context import WebAppContext

log = logging.getLogger(__name__)


def _is_client_disconnect(exc: BaseException) -> bool:
    """True when a socket error indicates the peer closed/aborted the connection."""
    if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in (10053, 10054):
            return True
        if getattr(exc, "errno", None) in (errno.EPIPE, errno.ECONNRESET, errno.ECONNABORTED):
            return True
    return False

_PARAM_RX = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TOKEN_META_RX = re.compile(r'<meta\s+name=["\']utilshub-token["\'][^>]*>', re.I)

_FALLBACK_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="utilshub-token" content="">
  <title>Utils Hub</title>
</head>
<body>
  <div id="app">
    <h1>Utils Hub Web Backend</h1>
    <p>Backend server is running. Frontend assets will appear in <code>utilshub/web/static/</code>.</p>
  </div>
</body>
</html>
"""


class ApiError(Exception):
    """Structured HTTP error automatically rendered as `{"ok": false, "error": ...}`."""

    def __init__(self, status: int, message: str, code: str = "") -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.code = str(code)


@dataclass
class UploadedPart:
    name: str
    filename: str
    content_type: str
    data: bytes


def parse_multipart(content_type: str, body: bytes) -> list[UploadedPart]:
    """Parse `multipart/form-data` using stdlib `email.parser` (Python 3.10–3.14+ safe)."""
    if not content_type or "multipart/form-data" not in content_type.lower():
        raise ApiError(400, "Expected multipart/form-data Content-Type.")
    raw = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        + body
    )
    msg = BytesParser(policy=email.policy.default).parsebytes(raw)
    if not msg.is_multipart():
        raise ApiError(400, "Malformed multipart/form-data payload.")
    parts: list[UploadedPart] = []
    for part in msg.iter_parts():
        disp_name = part.get_param("name", header="content-disposition") or ""
        filename = part.get_filename() or ""
        ctype = part.get_content_type() or "application/octet-stream"
        payload = part.get_payload(decode=True)
        if payload is None:
            text_payload = part.get_payload()
            payload = text_payload.encode("utf-8") if isinstance(text_payload, str) else b""
        parts.append(
            UploadedPart(
                name=str(disp_name),
                filename=str(filename),
                content_type=str(ctype),
                data=bytes(payload),
            )
        )
    return parts


class RequestContext:
    """Per-request context and helper toolkit passed to all route handlers."""

    def __init__(
        self,
        handler: "_RequestHandler",
        server: "UtilsHubHTTPServer",
        method: str,
        path: str,
        params: dict[str, str],
        query: dict[str, list[str]],
    ) -> None:
        self.handler = handler
        self.server = server
        self.ctx: WebAppContext = server.ctx
        self.method = method
        self.path = path
        self.params = params
        self.query = query
        self.headers = handler.headers
        self.responded = False
        self._body_consumed = False

    # ------------------------------------------------------------------ query & body helpers
    def q(self, name: str, default: str = "") -> str:
        vals = self.query.get(name)
        return vals[0] if vals else default

    def q_int(self, name: str, default: int = 0) -> int:
        raw = self.q(name, "")
        if not raw:
            return default
        try:
            return int(float(raw))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, f"Invalid integer query parameter '{name}'.") from exc

    def q_bool(self, name: str, default: bool = False) -> bool:
        raw = self.q(name, "")
        if not raw:
            return default
        return raw.strip().lower() in ("1", "true", "yes", "on")

    def raw_body(self, max_bytes: int = 64 * 1024 * 1024) -> bytes:
        self._body_consumed = True
        raw_len = self.headers.get("Content-Length", "").strip()
        if not raw_len:
            return b""
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ApiError(400, "Invalid Content-Length header.") from exc
        if length < 0:
            raise ApiError(400, "Invalid negative Content-Length.")
        if length > max_bytes:
            raise ApiError(413, f"Request body exceeds limit ({max_bytes} bytes).")
        if length == 0:
            return b""
        return self.handler.rfile.read(length)

    def json_body(self, max_bytes: int = 16 * 1024 * 1024, allow_empty: bool = True) -> Any:
        raw = self.raw_body(max_bytes=max_bytes)
        if not raw.strip():
            if allow_empty:
                return {}
            raise ApiError(400, "Empty JSON request body.")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError(400, f"Invalid JSON body: {exc}") from exc

    def multipart_parts(self, max_bytes: int = 128 * 1024 * 1024) -> list[UploadedPart]:
        ctype = self.headers.get("Content-Type", "")
        raw = self.raw_body(max_bytes=max_bytes)
        return parse_multipart(ctype, raw)

    # ------------------------------------------------------------------ URL / staging helpers
    def download_url(self, path: str | Path, inline: bool = False) -> str:
        qs = urllib.parse.urlencode(
            {
                "path": str(path),
                "token": self.server.session_token,
                **({"inline": "1"} if inline else {}),
            }
        )
        return f"/api/fs/download?{qs}"

    def staged_export(self, filename: str, subdir: str = "exports") -> tuple[Path, str]:
        dest = self.ctx.staged_export_path(filename, subdir=subdir)
        return dest, self.download_url(dest)

    # ------------------------------------------------------------------ response writers
    def send_json(self, data: Any, status: int = 200) -> None:
        self.responded = True
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.handler._send_raw(
            status,
            body,
            "application/json; charset=utf-8",
            extra_headers={"Cache-Control": "no-store"},
        )

    def send_ok(self, data: dict[str, Any] | None = None, status: int = 200) -> None:
        payload: dict[str, Any] = {"ok": True}
        if data:
            payload.update(data)
        self.send_json(payload, status=status)

    def send_error(self, message: str, status: int = 400, code: str = "") -> None:
        self.responded = True
        if not self._body_consumed:
            self.handler._drain_small_body()
            self._body_consumed = True
            self.handler.close_connection = True
        payload: dict[str, Any] = {"ok": False, "error": message}
        if code:
            payload["code"] = code
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        extra = {"Cache-Control": "no-store"}
        if self.handler.close_connection:
            extra["Connection"] = "close"
        self.handler._send_raw(status, body, "application/json; charset=utf-8", extra_headers=extra)

    def send_bytes(
        self,
        data: bytes,
        content_type: str,
        filename: str = "",
        attachment: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.responded = True
        headers = dict(extra_headers or {})
        headers.setdefault("X-Content-Type-Options", "nosniff")
        if filename:
            disp = "attachment" if attachment else "inline"
            safe_ascii = re.sub(r'["\\\r\n]', "_", filename)
            utf8_name = urllib.parse.quote(filename)
            headers["Content-Disposition"] = (
                f'{disp}; filename="{safe_ascii}"; filename*=UTF-8\'\'{utf8_name}'
            )
        self.handler._send_raw(200, data, content_type, extra_headers=headers)

    def send_file(
        self,
        path: Path,
        content_type: str | None = None,
        filename: str | None = None,
        attachment: bool = False,
    ) -> None:
        data = path.read_bytes()
        ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_bytes(
            data,
            ctype,
            filename=filename or path.name,
            attachment=attachment,
            extra_headers={"Cache-Control": "no-store"},
        )


RouteHandler = Callable[[RequestContext], Any]


@dataclass
class _Route:
    method: str
    pattern: str
    regex: re.Pattern | None
    handler: RouteHandler
    auth: bool = True


def _compile_pattern(pattern: str) -> re.Pattern | None:
    if "{" not in pattern:
        return None
    parts: list[str] = ["^"]
    pos = 0
    for m in _PARAM_RX.finditer(pattern):
        parts.append(re.escape(pattern[pos:m.start()]))
        parts.append(f"(?P<{m.group(1)}>[^/]+)")
        pos = m.end()
    parts.append(re.escape(pattern[pos:]))
    parts.append("$")
    return re.compile("".join(parts))


class Router:
    """Lightweight pattern-matching HTTP router for GET/POST/PUT/PATCH/DELETE handlers."""

    def __init__(self) -> None:
        self._exact: dict[tuple[str, str], _Route] = {}
        self._dynamic: list[_Route] = []

    def add(self, method: str, pattern: str, handler: RouteHandler, *, auth: bool = True) -> None:
        m = method.upper()
        rx = _compile_pattern(pattern)
        route = _Route(method=m, pattern=pattern, regex=rx, handler=handler, auth=auth)
        if rx is None:
            self._exact[(m, pattern)] = route
        else:
            self._dynamic.append(route)

    def get(self, pattern: str, handler: RouteHandler, *, auth: bool = True) -> None:
        self.add("GET", pattern, handler, auth=auth)

    def post(self, pattern: str, handler: RouteHandler, *, auth: bool = True) -> None:
        self.add("POST", pattern, handler, auth=auth)

    def put(self, pattern: str, handler: RouteHandler, *, auth: bool = True) -> None:
        self.add("PUT", pattern, handler, auth=auth)

    def patch(self, pattern: str, handler: RouteHandler, *, auth: bool = True) -> None:
        self.add("PATCH", pattern, handler, auth=auth)

    def delete(self, pattern: str, handler: RouteHandler, *, auth: bool = True) -> None:
        self.add("DELETE", pattern, handler, auth=auth)

    def match(self, method: str, path: str) -> tuple[_Route | None, dict[str, str]]:
        m = method.upper()
        exact = self._exact.get((m, path))
        if exact is not None:
            return exact, {}
        for route in self._dynamic:
            if route.method != m or route.regex is None:
                continue
            hit = route.regex.match(path)
            if hit:
                params = {k: urllib.parse.unquote(v) for k, v in hit.groupdict().items()}
                return route, params
        return None, {}


class UtilsHubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        ctx: WebAppContext,
        router: Router,
        session_token: str,
        static_dir: Path,
    ) -> None:
        self.ctx = ctx
        self.router = router
        self.session_token = session_token
        self.static_dir = static_dir
        self.exit_mode: str | None = None
        self.allowed_hosts: set[str] = set()
        super().__init__(server_address, _RequestHandler)
        port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if exc is not None and _is_client_disconnect(exc):
            log.debug("Client %s aborted connection: %s", client_address, exc)
            return
        super().handle_error(request, client_address)


class _RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _headers_sent = False

    def log_message(self, format: str, *args) -> None:
        log.debug("HTTP %s - " + format, self.address_string(), *args)

    def _drain_small_body(self) -> None:
        """Read small unread request bodies before closing so Windows loopback avoids TCP RST."""
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if raw_len.isdigit():
            clen = int(raw_len)
            if 0 < clen <= 65536:
                try:
                    self.rfile.read(clen)
                except OSError:
                    pass

    def _send_raw(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        send_body: bool = True,
    ) -> None:
        self._headers_sent = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for k, v in extra_headers.items():
                    if k.lower() == "access-control-allow-origin":
                        continue
                    self.send_header(k, v)
            self.end_headers()
            if send_body and body:
                self.wfile.write(body)
        except BaseException as exc:
            if _is_client_disconnect(exc):
                self.close_connection = True
                log.debug("Client disconnected during response write (%s): %s", getattr(self, "path", ""), exc)
                return
            raise

    def _send_json_err(self, status: int, message: str, code: str = "") -> None:
        self._drain_small_body()
        self.close_connection = True
        payload: dict[str, Any] = {"ok": False, "error": message}
        if code:
            payload["code"] = code
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(
            status,
            raw,
            "application/json; charset=utf-8",
            {"Cache-Control": "no-store", "Connection": "close"},
        )

    def _check_security_headers(self) -> bool:
        srv: UtilsHubHTTPServer = self.server  # type: ignore[assignment]
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or host not in srv.allowed_hosts:
            self._send_json_err(HTTPStatus.FORBIDDEN, "Forbidden host header.", "forbidden_host")
            return False

        sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch == "cross-site":
            self._send_json_err(HTTPStatus.FORBIDDEN, "Cross-site requests are forbidden.", "cross_site")
            return False

        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            netloc = urllib.parse.urlparse(origin).netloc.lower()
            if netloc not in srv.allowed_hosts:
                self._send_json_err(HTTPStatus.FORBIDDEN, "Forbidden Origin header.", "forbidden_origin")
                return False

        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            netloc = urllib.parse.urlparse(referer).netloc.lower()
            if netloc not in srv.allowed_hosts:
                self._send_json_err(HTTPStatus.FORBIDDEN, "Forbidden Referer header.", "forbidden_referer")
                return False

        return True

    def _check_token(self, method: str, query: dict[str, list[str]], requires_auth: bool) -> bool:
        srv: UtilsHubHTTPServer = self.server  # type: ignore[assignment]
        expected = srv.session_token
        hdr_tok = (self.headers.get("X-UtilsHub-Token") or "").strip()
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            if not hdr_tok or not hmac.compare_digest(hdr_tok, expected):
                self._send_json_err(HTTPStatus.FORBIDDEN, "Missing or invalid X-UtilsHub-Token.", "invalid_token")
                return False
            return True
        if requires_auth:
            q_vals = query.get("token") or []
            q_tok = q_vals[0].strip() if q_vals else ""
            cand = hdr_tok or q_tok
            if not cand or not hmac.compare_digest(cand, expected):
                self._send_json_err(HTTPStatus.FORBIDDEN, "Missing or invalid session token.", "invalid_token")
                return False
        return True

    def _handle(self, method: str) -> None:
        self._headers_sent = False
        if not self._check_security_headers():
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path) or "/"
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        srv: UtilsHubHTTPServer = self.server  # type: ignore[assignment]
        if method in ("GET", "HEAD") and not path.startswith("/api/"):
            self._serve_static(path, head_only=(method == "HEAD"))
            return

        lookup_method = "GET" if method == "HEAD" else method
        route, params = srv.router.match(lookup_method, path)
        requires_auth = route.auth if route is not None else path.startswith("/api/")
        if not self._check_token(method, query, requires_auth):
            return

        if route is None:
            self._send_json_err(HTTPStatus.NOT_FOUND, f"Not found: {path}", "not_found")
            return

        rctx = RequestContext(self, srv, method, path, params, query)
        try:
            res = route.handler(rctx)
            if not rctx._body_consumed and not self.close_connection:
                raw_len = self.headers.get("Content-Length", "").strip()
                if raw_len.isdigit():
                    clen = int(raw_len)
                    if 0 < clen <= 65536:
                        self.rfile.read(clen)
                    elif clen > 65536:
                        self.close_connection = True
            if not rctx.responded and res is not None:
                if isinstance(res, dict) and "ok" not in res:
                    rctx.send_ok(res)
                else:
                    rctx.send_json(res)
        except ApiError as exc:
            if not rctx.responded and not self._headers_sent:
                rctx.send_error(exc.message, status=exc.status, code=exc.code)
        except KeyError as exc:
            if not rctx.responded and not self._headers_sent:
                rctx.send_error(str(exc.args[0] if exc.args else exc), status=404, code="not_found")
        except ValueError as exc:
            if not rctx.responded and not self._headers_sent:
                rctx.send_error(str(exc), status=400, code="bad_request")
        except Exception as exc:
            if _is_client_disconnect(exc):
                self.close_connection = True
                log.debug("Client disconnected during %s %s: %s", method, path, exc)
                return
            log.exception("Unhandled error for %s %s", method, path)
            if not rctx.responded and not self._headers_sent:
                try:
                    rctx.send_error(str(exc) or exc.__class__.__name__, status=500, code="internal_error")
                except OSError:
                    self.close_connection = True

    def _serve_static(self, path: str, head_only: bool = False) -> None:
        srv: UtilsHubHTTPServer = self.server  # type: ignore[assignment]
        if path in ("/", "/index.html"):
            index_file = srv.static_dir / "index.html"
            if index_file.is_file():
                raw_html = index_file.read_text(encoding="utf-8", errors="replace")
            else:
                raw_html = _FALLBACK_INDEX_HTML
            injected = _inject_session_token(raw_html, srv.session_token)
            body = injected.encode("utf-8")
            self._send_raw(
                200,
                body,
                "text/html; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
                send_body=not head_only,
            )
            return

        static_root = srv.static_dir.resolve()
        rel = path.lstrip("/")
        target = (static_root / rel).resolve()
        if not target.is_relative_to(static_root) or not target.is_file():
            self._send_json_err(HTTPStatus.NOT_FOUND, f"Asset not found: {path}", "not_found")
            return
        ext = target.suffix.lower()
        ctype = {
            ".js": "application/javascript; charset=utf-8",
            ".mjs": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".ico": "image/x-icon",
            ".woff2": "font/woff2",
        }.get(ext) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        data = target.read_bytes()
        self._send_raw(
            200,
            data,
            ctype,
            extra_headers={"Cache-Control": "no-cache"},
            send_body=not head_only,
        )

    def do_GET(self) -> None:
        self._handle("GET")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_PATCH(self) -> None:
        self._handle("PATCH")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:
        if not self._check_security_headers():
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _inject_session_token(raw_html: str, token: str) -> str:
    tag = f'<meta name="utilshub-token" content="{html.escape(token, quote=True)}">'
    if _TOKEN_META_RX.search(raw_html):
        return _TOKEN_META_RX.sub(tag, raw_html, count=1)
    if "</head>" in raw_html:
        return raw_html.replace("</head>", f"  {tag}\n</head>", 1)
    if "<head>" in raw_html:
        return raw_html.replace("<head>", f"<head>\n  {tag}", 1)
    return tag + "\n" + raw_html


def _schedule_server_stop(srv: UtilsHubHTTPServer, exit_mode: str | None) -> None:
    srv.exit_mode = exit_mode

    def stop() -> None:
        try:
            srv.ctx.shutdown()
        finally:
            try:
                srv.shutdown()
            except Exception:
                pass

    t = threading.Thread(target=stop, name="web-shutdown", daemon=True)
    t.start()


def _register_core_routes(router: Router, ctx: WebAppContext, srv_ref: dict[str, UtilsHubHTTPServer]) -> None:
    # ------------------------------------------------------------------ SSE
    def handle_events(req: RequestContext) -> None:
        h = req.handler
        h.close_connection = True
        h._headers_sent = True
        try:
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream; charset=utf-8")
            h.send_header("Cache-Control", "no-cache")
            h.send_header("Connection", "close")
            h.send_header("X-Accel-Buffering", "no")
            h.send_header("X-Content-Type-Options", "nosniff")
            h.end_headers()
        except OSError:
            return
        req.responded = True

        q = ctx.events.subscribe()
        try:
            h.wfile.write(b": connected\n\n")
            h.wfile.flush()
            while True:
                try:
                    item = q.get(timeout=15.0)
                except queue.Empty:
                    h.wfile.write(b": heartbeat\n\n")
                    h.wfile.flush()
                    continue
                if item is None:
                    break
                ev_type, data = item
                payload = json.dumps(data, ensure_ascii=False)
                msg = f"event: {ev_type}\ndata: {payload}\n\n".encode("utf-8")
                h.wfile.write(msg)
                h.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            h.close_connection = True
        finally:
            ctx.events.unsubscribe(q)

    router.get("/api/events", handle_events)

    # ------------------------------------------------------------------ System & Shell
    def handle_bootstrap(req: RequestContext) -> dict[str, Any]:
        s = ctx.settings
        snap = ctx.tools_snapshot()
        badges = ctx.compute_badges()
        return {
            "app_name": APP_NAME,
            "version": __version__,
            "data_dir": str(data_dir()),
            "palette": settings_api.compute_palette(s),
            "tools": snap["tools"],
            "visible_ids": snap["visible_ids"],
            "hidden_ids": snap["hidden_ids"],
            "order": snap["order"],
            "badges": badges,
            "jobs": ctx.get_jobs(),
            "logs": [
                {"stamp": st, "level": lv, "tool": tl, "message": mg}
                for st, lv, tl, mg in list(ctx.logs)
            ],
            "settings_summary": {
                "ui.theme": s.get("ui.theme", "system"),
                "ui.accent": s.get("ui.accent", "Blue"),
                "ui.density": s.get("ui.density", "normal"),
                "ui.font_size": s.get_int("ui.font_size", 10),
                "ui.font_family": s.get("ui.font_family", ""),
                "ui.scale": s.get_float("ui.scale", 1.0),
                "ui.high_contrast": s.get_bool("ui.high_contrast", False),
                "window.nav_style": s.get("window.nav_style", "sidebar"),
                "window.sidebar_compact": s.get_bool("window.sidebar_compact", False),
                "window.show_statusbar": s.get_bool("window.show_statusbar", True),
                "window.startup_tool": s.get("window.startup_tool", "last"),
                "window.last_tool": s.get("window.last_tool", "home"),
                "window.confirm_exit": s.get_bool("window.confirm_exit", True),
                "home.columns": s.get_int("home.columns", 3),
                "home.show_descriptions": s.get_bool("home.show_descriptions", True),
                "home.show_stats": s.get_bool("home.show_stats", True),
                "home.show_hidden_strip": s.get_bool("home.show_hidden_strip", True),
                "home.show_activity": s.get_bool("home.show_activity", True),
                "autocomplete.enabled": ctx.autocomplete.master(),
                "ai.enabled": s.get_bool("ai.enabled", False),
                "preview.enabled": s.get_bool("preview.enabled", True),
                "preview.default_zoom": s.get("preview.default_zoom", "width"),
                "preview.max_pages": s.get_int("preview.max_pages", 8),
                "preview.thumb_size": s.get_int("preview.thumb_size", 140),
                "preview.show_text_tab": s.get_bool("preview.show_text_tab", True),
            },
        }

    router.get("/api/bootstrap", handle_bootstrap)
    router.get("/api/commands", lambda _r: {"commands": ctx.all_commands()})

    def handle_commands_run(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        cmd_id = str(body.get("id") or "").strip()
        if not cmd_id:
            raise ApiError(400, "Missing command 'id'.")
        params = body.get("params") if isinstance(body.get("params"), dict) else None
        res = ctx.run_command(cmd_id, params)
        return {"id": cmd_id, **res}

    router.post("/api/commands/run", handle_commands_run)
    router.get(
        "/api/logs",
        lambda _r: {
            "logs": [
                {"stamp": st, "level": lv, "tool": tl, "message": mg}
                for st, lv, tl, mg in list(ctx.logs)
            ]
        },
    )
    router.get(
        "/api/system/about",
        lambda _r: {
            "app_name": APP_NAME,
            "version": __version__,
            "data_dir": str(data_dir()),
            "python": sys.version.split()[0],
            "platform": sys.platform,
        },
    )

    def handle_switch_ui(req: RequestContext) -> None:
        body = req.json_body()
        mode = str(body.get("mode") or "classic").strip().lower()
        if mode != "classic":
            raise ApiError(400, f"Unsupported UI mode target: {mode}")
        ctx.events.publish("ui_mode", {"mode": "classic"})
        req.send_ok({"mode": "classic"})
        srv = srv_ref.get("server")
        if srv is not None:
            _schedule_server_stop(srv, "classic")

    def handle_shutdown(req: RequestContext) -> None:
        ctx.events.publish("ui_mode", {"action": "shutdown"})
        req.send_ok({"action": "shutdown"})
        srv = srv_ref.get("server")
        if srv is not None:
            _schedule_server_stop(srv, None)

    router.post("/api/system/switch-ui", handle_switch_ui)
    router.post("/api/system/shutdown", handle_shutdown)

    # ------------------------------------------------------------------ Jobs
    router.get("/api/jobs", lambda _r: {"jobs": ctx.get_jobs()})

    def handle_jobs_cancel_all(_req: RequestContext) -> dict[str, Any]:
        ctx.jobs.cancel_all()
        return {"cancelled": True}

    def handle_job_cancel(req: RequestContext) -> dict[str, Any]:
        try:
            jid = int(req.params["id"])
        except (KeyError, ValueError) as exc:
            raise ApiError(400, "Invalid job id.") from exc
        job = ctx.jobs.jobs.get(jid)
        if job is None:
            with ctx._jobs_lock:
                exists_recent = jid in ctx.recent_jobs
            if not exists_recent:
                raise ApiError(404, f"Job {jid} not found.")
            return {"id": jid, "cancelled": False}
        job.cancel()
        return {"id": jid, "cancelled": True}

    router.post("/api/jobs/cancel-all", handle_jobs_cancel_all)
    router.post("/api/jobs/{id}/cancel", handle_job_cancel)

    # ------------------------------------------------------------------ Tools & Hubs
    router.get("/api/tools", lambda _r: ctx.tools_snapshot())

    def handle_tools_order(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        order = body.get("order")
        if not isinstance(order, list):
            raise ApiError(400, "Expected 'order' list.")
        ctx.set_tool_order([str(i) for i in order])
        return ctx.tools_snapshot()

    def handle_tools_visibility(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        tid = str(body.get("id") or "").strip()
        if not tid or tid not in ctx.tool_metas:
            raise ApiError(404, f"Unknown tool: {tid}")
        hidden = bool(body.get("hidden", True))
        ctx.set_tool_hidden(tid, hidden)
        return ctx.tools_snapshot()

    def handle_tools_move(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        tid = str(body.get("id") or "").strip()
        if not tid or tid not in ctx.tool_metas:
            raise ApiError(404, f"Unknown tool: {tid}")
        try:
            delta = int(body.get("delta", 0))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "Invalid delta.") from exc
        ctx.move_tool(tid, delta)
        return ctx.tools_snapshot()

    def handle_tools_show_all(_req: RequestContext) -> dict[str, Any]:
        ctx.show_all_tools()
        return ctx.tools_snapshot()

    def handle_tools_send_to(req: RequestContext) -> dict[str, Any]:
        body = req.json_body()
        tid = str(body.get("tool_id") or "").strip()
        paths = body.get("paths") or []
        select_id = str(body.get("select_id") or "")
        if not tid:
            raise ApiError(400, "Missing 'tool_id'.")
        if not isinstance(paths, list):
            raise ApiError(400, "Expected 'paths' list.")
        nav = ctx.send_to(tid, [str(p) for p in paths], select_id=select_id)
        return {"navigate": nav}

    router.post("/api/tools/order", handle_tools_order)
    router.post("/api/tools/visibility", handle_tools_visibility)
    router.post("/api/tools/move", handle_tools_move)
    router.post("/api/tools/show-all", handle_tools_show_all)
    router.post("/api/tools/send-to", handle_tools_send_to)

    def _require_hub(hub_id: str):
        meta = ctx.tool_metas.get(hub_id)
        if meta is None or not meta.is_hub:
            raise ApiError(404, f"Unknown hub: {hub_id}")
        return meta

    def handle_hub_get_files(req: RequestContext) -> dict[str, Any]:
        hub_id = req.params["hub_id"]
        meta = _require_hub(hub_id)
        return {
            "hub_id": hub_id,
            "files": list(ctx.hub_shared.get(hub_id, [])),
            "last_tab": ctx.settings.get(f"{hub_id}.last_tab", "")
            or (meta.members[0].id if meta.members else ""),
        }

    def handle_hub_post_files(req: RequestContext) -> dict[str, Any]:
        hub_id = req.params["hub_id"]
        _require_hub(hub_id)
        body = req.json_body()
        paths = [str(p) for p in (body.get("paths") or []) if str(p).strip()]
        mode = str(body.get("mode") or "replace").lower()
        if mode == "append":
            existing = list(ctx.hub_shared.get(hub_id, []))
            seen = set(existing)
            for p in paths:
                if p not in seen:
                    existing.append(p)
                    seen.add(p)
            ctx.hub_shared[hub_id] = existing
        else:
            ctx.hub_shared[hub_id] = paths
        files = list(ctx.hub_shared[hub_id])
        ctx.events.publish(
            "tool_update",
            {"tool": hub_id, "event": "shared_files", "payload": {"files": files}},
        )
        return {"hub_id": hub_id, "files": files}

    def handle_hub_deliver(req: RequestContext) -> dict[str, Any]:
        hub_id = req.params["hub_id"]
        meta = _require_hub(hub_id)
        body = req.json_body()
        tab_id = str(body.get("tab_id") or "").strip()
        if not tab_id or not any(m.id == tab_id for m in meta.members):
            raise ApiError(400, f"Invalid tab '{tab_id}' for hub '{hub_id}'.")
        paths = body.get("paths")
        if paths is None:
            paths = list(ctx.hub_shared.get(hub_id, []))
        elif not isinstance(paths, list):
            raise ApiError(400, "Expected 'paths' list.")
        nav = ctx.send_to(tab_id, [str(p) for p in paths])
        return {"hub_id": hub_id, "navigate": nav, "files": list(ctx.hub_shared.get(hub_id, []))}

    def handle_hub_clear(req: RequestContext) -> dict[str, Any]:
        hub_id = req.params["hub_id"]
        _require_hub(hub_id)
        ctx.hub_shared[hub_id] = []
        ctx.events.publish(
            "tool_update",
            {"tool": hub_id, "event": "shared_files", "payload": {"files": []}},
        )
        return {"hub_id": hub_id, "files": []}

    def handle_hub_select_tab(req: RequestContext) -> dict[str, Any]:
        hub_id = req.params["hub_id"]
        meta = _require_hub(hub_id)
        body = req.json_body()
        tab_id = str(body.get("tab_id") or "").strip()
        if not tab_id or not any(m.id == tab_id for m in meta.members):
            raise ApiError(400, f"Invalid tab '{tab_id}' for hub '{hub_id}'.")
        ctx.settings.set(f"{hub_id}.last_tab", tab_id)
        ctx.settings.set("window.last_tool", hub_id)
        ctx.events.publish(
            "tool_update",
            {"tool": hub_id, "event": "select_tab", "payload": {"tab_id": tab_id}},
        )
        return {"hub_id": hub_id, "tab_id": tab_id}

    router.get("/api/hubs/{hub_id}/files", handle_hub_get_files)
    router.post("/api/hubs/{hub_id}/files", handle_hub_post_files)
    router.post("/api/hubs/{hub_id}/deliver", handle_hub_deliver)
    router.post("/api/hubs/{hub_id}/clear", handle_hub_clear)
    router.post("/api/hubs/{hub_id}/select-tab", handle_hub_select_tab)


def _register_tool_routes_lazy(router: Router, ctx: WebAppContext) -> None:
    try:
        from .tools import register_all_tool_routes
    except ModuleNotFoundError as exc:
        if exc.name and (exc.name == f"{__package__}.tools" or exc.name.startswith(f"{__package__}.tools.")):
            return
        raise
    except ImportError:
        return
    if callable(register_all_tool_routes):
        register_all_tool_routes(router, ctx)


def create_server(
    ctx: WebAppContext | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    static_dir: Path | None = None,
    session_token: str | None = None,
) -> UtilsHubHTTPServer:
    """Build and wire the `UtilsHubHTTPServer` without entering `serve_forever`."""
    host = (host or "127.0.0.1").strip()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"Refusing to bind non-loopback host {host!r}; must be 127.0.0.1 or localhost.")
    ctx = ctx or WebAppContext()
    router = Router()
    srv_ref: dict[str, UtilsHubHTTPServer] = {}
    token = session_token or secrets.token_urlsafe(24)
    static_root = static_dir or (Path(__file__).resolve().parent / "static")

    _register_core_routes(router, ctx, srv_ref)
    fs_api.register_routes(router, ctx)
    preview_api.register_routes(router, ctx)
    settings_api.register_routes(router, ctx)
    _register_tool_routes_lazy(router, ctx)

    srv = UtilsHubHTTPServer((host, int(port)), ctx, router, token, static_root)
    srv_ref["server"] = srv

    def _request_shutdown(mode: str | None) -> None:
        _schedule_server_stop(srv, mode)

    ctx._shutdown_callback = _request_shutdown
    return srv


def run_web_mode(host: str = "127.0.0.1", port: int = 0, open_browser: bool = True) -> str | None:
    """Start the local web backend, open the browser UI, and block until shutdown or UI toggle.

    Returns `"classic"` if the user switched to Classic Tkinter UI, or `None` on normal exit.
    """
    ctx = WebAppContext()
    srv = create_server(ctx=ctx, host=host, port=port)
    actual_port = srv.server_address[1]
    url_host = "127.0.0.1" if host in ("", "127.0.0.1") else host
    url = f"http://{url_host}:{actual_port}/"

    ctx.start_background_services()
    ctx.log(f"Web UI running at {url}")

    if open_browser:
        threading.Thread(
            target=lambda: webbrowser.open(url, new=2),
            name="web-open-browser",
            daemon=True,
        ).start()

    prev_int = None
    prev_term = None
    in_main = threading.current_thread() is threading.main_thread()

    def _on_signal(_signum, _frame) -> None:
        _schedule_server_stop(srv, None)

    if in_main:
        try:
            prev_int = signal.signal(signal.SIGINT, _on_signal)
            if hasattr(signal, "SIGTERM"):
                prev_term = signal.signal(signal.SIGTERM, _on_signal)
        except Exception:
            pass

    try:
        srv.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        srv.exit_mode = None
    finally:
        if in_main:
            try:
                if prev_int is not None:
                    signal.signal(signal.SIGINT, prev_int)
                if prev_term is not None and hasattr(signal, "SIGTERM"):
                    signal.signal(signal.SIGTERM, prev_term)
            except Exception:
                pass
        ctx.shutdown()
        try:
            srv.server_close()
        except Exception:
            pass
    return srv.exit_mode
