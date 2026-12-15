"""An Authorization header must never cross to another origin on a redirect.

Regression tests for the Paperless token leak: a 302 to a different server
(scheme, host or port changes) must not receive the Authorization header, and
the fetch must fail cleanly instead of crashing.
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import nexus_memory.mcp_server as mcp  # noqa: E402
from nexus_memory.safe_http import open_url, requests_post  # noqa: E402


class _RedirectHandler(BaseHTTPRequestHandler):
    target = ""
    seen: list = []

    def do_GET(self):  # noqa: N802
        self.seen.append(dict(self.headers))
        self.send_response(302)
        self.send_header("Location", self.target)
        self.end_headers()

    do_POST = do_GET

    def log_message(self, *args):  # noqa: D102
        pass


class _RecorderHandler(BaseHTTPRequestHandler):
    seen: list = []

    def _reply(self):  # noqa: D102
        self.seen.append(dict(self.headers))
        body = json.dumps({"results": [{"id": 1, "name": "secret"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _reply
    do_POST = _reply

    def log_message(self, *args):  # noqa: D102
        pass


def _serve(handler):
    handler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _stop(server) -> None:
    server.shutdown()
    server.server_close()


def _auth_headers(seen: list) -> list:
    return [h for h in seen if any(k.lower() == "authorization" for k in h)]


def test_paperless_cross_origin_redirect_leaks_no_token(monkeypatch):
    """302 to another port: second server gets no Authorization, call fails cleanly."""
    second = _serve(_RecorderHandler)
    try:
        target = f"http://127.0.0.1:{second.server_address[1]}/api/correspondents/"
        redirect = _RedirectHandler
        redirect.target = target
        first = _serve(redirect)
        try:
            monkeypatch.setenv(
                "NEXUS_PAPERLESS_URL", f"http://127.0.0.1:{first.server_address[1]}")
            monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "super-secret-token")
            monkeypatch.setattr(mcp, "_PAPERLESS_CACHE", {})

            result = mcp._paperless_map("correspondents")

            assert result == {}
            assert _RecorderHandler.seen == []
            assert _auth_headers(_RecorderHandler.seen) == []
        finally:
            _stop(first)
    finally:
        _stop(second)


def test_requests_post_strips_authorization_on_cross_origin_redirect():
    """requests-based call sites: no Authorization on the second origin either."""
    second = _serve(_RecorderHandler)
    try:
        target = f"http://127.0.0.1:{second.server_address[1]}/v1/embeddings"
        redirect = _RedirectHandler
        redirect.target = target
        first = _serve(redirect)
        try:
            resp = requests_post(
                f"http://127.0.0.1:{first.server_address[1]}/v1/embeddings",
                headers={"Authorization": "Bearer super-secret-token"},
            )
            assert resp.status_code == 200
            assert len(_RecorderHandler.seen) == 1
            assert _auth_headers(_RecorderHandler.seen) == []
        finally:
            _stop(first)
    finally:
        _stop(second)


# ===========================================================================
# Redirects on every 30x code: open_url and requests_post
# ===========================================================================

class _CodeRedirectHandler(BaseHTTPRequestHandler):
    code = 302
    target = ""
    seen: list = []

    def _redirect(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.seen.append(dict(self.headers))
        self.send_response(self.code)
        self.send_header("Location", self.target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = _redirect
    do_POST = _redirect

    def log_message(self, *args):  # noqa: D102
        pass


class _JsonRecorderHandler(BaseHTTPRequestHandler):
    seen: list = []

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.seen.append(dict(self.headers))
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _reply
    do_POST = _reply

    def log_message(self, *args):  # noqa: D102
        pass


class _SameOriginHandler(BaseHTTPRequestHandler):
    code = 307
    start_path = "/start"
    final_path = "/final"
    payload: bytes = b"ok"
    content_type = "text/plain"
    seen: list = []

    def _respond(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        path = self.path.split("?", 1)[0]
        if path == self.start_path:
            self.send_response(self.code)
            self.send_header("Location", self.final_path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.seen.append(dict(self.headers))
        self.send_response(200)
        self.send_header("Content-Type", self.content_type)
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    do_GET = _respond
    do_POST = _respond

    def log_message(self, *args):  # noqa: D102
        pass


def _code_redirect_handler(code: int, target: str):
    class _Handler(_CodeRedirectHandler):
        pass

    _Handler.code = code
    _Handler.target = target
    _Handler.seen = []
    return _Handler


def _same_origin_handler(code: int, start_path: str, final_path: str, *,
                         payload: bytes = b"ok",
                         content_type: str = "text/plain"):
    class _Handler(_SameOriginHandler):
        pass

    _Handler.code = code
    _Handler.start_path = start_path
    _Handler.final_path = final_path
    _Handler.payload = payload
    _Handler.content_type = content_type
    _Handler.seen = []
    return _Handler


def _authorization_values(seen: list) -> list:
    return [v for h in seen for k, v in h.items()
            if k.lower() == "authorization"]


def _dashboard_server():
    pytest.importorskip("fastapi", reason="dashboard-Server braucht fastapi")
    pytest.importorskip("uvicorn", reason="dashboard-Server braucht uvicorn")
    dash = str(Path(__file__).resolve().parents[1] / "dashboard")
    if dash not in sys.path:
        sys.path.insert(0, dash)
    import server
    return server


_REDIRECT_CODES = (301, 302, 303, 307, 308)


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_open_url_refuses_cross_origin_redirect_for_every_code(code):
    """301/302/303/307/308 to another port: second server sees nothing."""
    second = _serve(_JsonRecorderHandler)
    try:
        handler = _code_redirect_handler(
            code, f"http://127.0.0.1:{second.server_address[1]}/target")
        first = _serve(handler)
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{first.server_address[1]}/start",
                headers={"Authorization": "Bearer super-secret-token"},
            )
            with pytest.raises(Exception):
                open_url(req, timeout=5)
            assert _JsonRecorderHandler.seen == []
            assert _auth_headers(_JsonRecorderHandler.seen) == []
        finally:
            _stop(first)
    finally:
        _stop(second)


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_open_url_follows_same_origin_redirect_with_authorization(code):
    """Same origin, every redirect code: followed with the Authorization header."""
    handler = _same_origin_handler(code, "/start", "/final")
    srv = _serve(handler)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_address[1]}/start",
            headers={"Authorization": "Bearer super-secret-token"},
        )
        with open_url(req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"
        assert len(handler.seen) == 1
        assert _authorization_values(handler.seen) == [
            "Bearer super-secret-token"]
    finally:
        _stop(srv)


@pytest.mark.parametrize("code", (307, 308))
def test_open_url_keeps_post_method_and_body_on_same_origin_307_308(code):
    """307/308 must repeat the POST with its body, as the codes require."""
    seen = {}

    class _Echo(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            seen["body"] = self.rfile.read(length)
            seen["auth"] = self.headers.get("Authorization")
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        do_GET = do_POST

        def log_message(self, *args):  # noqa: D102
            pass

    class _Redirect(_Echo):
        def do_POST(self):  # noqa: N802
            if self.path == "/start":
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(code)
                self.send_header("Location", "/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            super().do_POST()

        do_GET = do_POST

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Redirect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_address[1]}/start",
            data=b'{"hello": "world"}',
            headers={"Authorization": "Bearer same-origin-token",
                     "Content-Type": "application/json"},
            method="POST",
        )
        with open_url(req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"
        assert seen["body"] == b'{"hello": "world"}'
        assert seen["auth"] == "Bearer same-origin-token"
    finally:
        _stop(srv)


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_requests_post_never_sends_authorization_across_origin(code):
    """Every redirect code to another port: no Authorization on the second."""
    second = _serve(_JsonRecorderHandler)
    try:
        handler = _code_redirect_handler(
            code, f"http://127.0.0.1:{second.server_address[1]}/final")
        first = _serve(handler)
        try:
            resp = requests_post(
                f"http://127.0.0.1:{first.server_address[1]}/start",
                json={"input": "x"},
                headers={"Authorization": "Bearer super-secret-token"},
            )
            assert resp.status_code == 200
            assert _auth_headers(_JsonRecorderHandler.seen) == []
            assert _authorization_values(_JsonRecorderHandler.seen) == []
        finally:
            _stop(first)
    finally:
        _stop(second)


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_requests_post_follows_same_origin_redirect_with_authorization(code):
    handler = _same_origin_handler(code, "/start", "/final")
    srv = _serve(handler)
    try:
        resp = requests_post(
            f"http://127.0.0.1:{srv.server_address[1]}/start",
            json={"input": "x"},
            headers={"Authorization": "Bearer super-secret-token"},
        )
        assert resp.status_code == 200
        assert len(handler.seen) == 1
        assert _authorization_values(handler.seen) == [
            "Bearer super-secret-token"]
    finally:
        _stop(srv)


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_model_connection_refuses_cross_origin_redirect(code):
    server = _dashboard_server()
    second = _serve(_JsonRecorderHandler)
    try:
        handler = _code_redirect_handler(
            code,
            f"http://127.0.0.1:{second.server_address[1]}/v1/chat/completions")
        first = _serve(handler)
        try:
            ok, message = server._test_model_connection(
                f"http://127.0.0.1:{first.server_address[1]}/v1",
                "super-secret-token", "test-model", timeout=5.0)
            assert ok is False
            assert "super-secret-token" not in message
            assert _JsonRecorderHandler.seen == []
            assert _auth_headers(_JsonRecorderHandler.seen) == []
        finally:
            _stop(first)
    finally:
        _stop(second)


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_model_connection_follows_same_origin_redirect(code):
    server = _dashboard_server()
    payload = json.dumps(
        {"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")
    handler = _same_origin_handler(
        code, "/chat/completions", "/v1/chat/completions",
        payload=payload, content_type="application/json")
    srv = _serve(handler)
    try:
        ok, message = server._test_model_connection(
            f"http://127.0.0.1:{srv.server_address[1]}",
            "super-secret-token", "test-model", timeout=5.0)
        assert ok is True, message
        assert "Connected" in message
        assert len(handler.seen) == 1
        assert _authorization_values(handler.seen) == [
            "Bearer super-secret-token"]
    finally:
        _stop(srv)
