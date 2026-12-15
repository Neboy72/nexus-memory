"""An Authorization header must never cross to another origin on a redirect.

Regression tests for the Paperless token leak: a 302 to a different server
(scheme, host or port changes) must not receive the Authorization header, and
the fetch must fail cleanly instead of crashing.
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import nexus_memory.mcp_server as mcp  # noqa: E402
from nexus_memory.safe_http import requests_post  # noqa: E402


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
