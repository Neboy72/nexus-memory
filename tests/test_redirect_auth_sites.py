"""Every credential-bearing call site refuses a cross-origin redirect (W45).

The central helper is covered in test_redirect_auth_leak.py; this file checks
that the individual services, plugins, scripts and tools actually go through
it, so an install key, agent key or service key never lands on another port.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ── test servers ─────────────────────────────────────────────────────

class _Recorder(BaseHTTPRequestHandler):
    seen: list = []
    payload: bytes = b'{"ok": true}'

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.seen.append(dict(self.headers))
        body = self.payload
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _reply
    do_POST = _reply

    def log_message(self, *args):  # noqa: D102
        pass


class _Redirect(BaseHTTPRequestHandler):
    code = 302
    target = ""

    def _redirect(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(self.code)
        self.send_header("Location", self.target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = _redirect
    do_POST = _redirect

    def log_message(self, *args):  # noqa: D102
        pass


def _serve(handler):
    handler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _stop(server) -> None:
    server.shutdown()
    server.server_close()


def _redirect_pair(code: int = 302):
    second = _serve(_Recorder)
    handler = type("_R", (_Redirect,), {
        "code": code,
        "target": f"http://127.0.0.1:{second.server_address[1]}/target",
    })
    first = _serve(handler)
    return first, second


def _base(server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dashboard_server():
    pytest.importorskip("fastapi", reason="dashboard-Server braucht fastapi")
    pytest.importorskip("uvicorn", reason="dashboard-Server braucht uvicorn")
    dash = str(ROOT / "dashboard")
    if dash not in sys.path:
        sys.path.insert(0, dash)
    import server
    return server


# ── dashboard: service enrolment + embed ─────────────────────────────

def test_dashboard_service_enrol_never_sends_install_key_across_origin(monkeypatch):
    server = _dashboard_server()
    first, second = _redirect_pair()
    try:
        monkeypatch.setattr(server, "SERVICE_URL", _base(first))
        monkeypatch.setattr(server, "load_service_key_for_service",
                            lambda: "install-secret")
        monkeypatch.setattr(server, "_SERVICE_AGENT_KEY", None)
        with pytest.raises(Exception):
            server._service_agent_key(force=True)
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_dashboard_service_embed_never_sends_agent_key_across_origin(monkeypatch):
    server = _dashboard_server()
    first, second = _redirect_pair()
    try:
        monkeypatch.setattr(server, "SERVICE_URL", _base(first))
        monkeypatch.setattr(server, "_service_agent_key",
                            lambda force=False: "dashboard-agent-secret")
        with pytest.raises(Exception):
            server._service_embed("hallo")
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


# ── Hermes memory plugin: _enroll + _post_embed_attempt ──────────────

@pytest.fixture(scope="module")
def hermes_plugin():
    return _load(ROOT / "plugins/memory/nexus/__init__.py", "nexus_plugin_w45")


def test_plugin_enroll_never_sends_install_key_across_origin(
        monkeypatch, hermes_plugin):
    first, second = _redirect_pair()
    try:
        monkeypatch.setattr(hermes_plugin, "_install_key", lambda: "install-secret")
        monkeypatch.setattr(hermes_plugin, "_write_agent_key", lambda key: True)
        assert hermes_plugin._enroll(_base(first)) == ""
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_plugin_post_embed_attempt_never_sends_agent_key_across_origin(monkeypatch):
    first, second = _redirect_pair()
    try:
        result = _load(
            ROOT / "plugins/memory/nexus/__init__.py",
            "nexus_plugin_w45_embed")._post_embed_attempt(
                f"{_base(first)}/embed", b'{"text": "x"}',
                "embed-secret", timeout=3.0)
        assert result[0] is None
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_plugin_incident_report_never_sends_key_across_origin():
    mod = _load(ROOT / "plugins/memory/nexus/incident_report.py",
                "nexus_incident_w45")
    first, second = _redirect_pair()
    try:
        assert mod.report_incidents(
            [{"tool": "bash", "ok": False, "error": "x"}],
            base=_base(first), key="incident-secret") == 0
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


# ── Claude Code hooks (stdlib local helper) ──────────────────────────

@pytest.fixture(scope="module")
def cc_embedding():
    return _load(ROOT / "plugins/claude-code/scripts/_embedding.py",
                 "cc_embedding_w45")


def test_claude_code_enroll_never_sends_install_key_across_origin(
        monkeypatch, cc_embedding):
    first, second = _redirect_pair()
    try:
        monkeypatch.setenv("NEXUS_SERVE_URL", _base(first))
        monkeypatch.setattr(cc_embedding, "_install_key", lambda: "install-secret")
        monkeypatch.setattr(cc_embedding, "_write_agent_key", lambda key: True)
        assert cc_embedding._enroll() == ""
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_claude_code_embed_never_sends_agent_key_across_origin(
        monkeypatch, cc_embedding):
    first, second = _redirect_pair()
    try:
        monkeypatch.setenv("NEXUS_SERVE_URL", _base(first))
        monkeypatch.setattr(cc_embedding, "_service_auth_key",
                            lambda: "cc-embed-secret")
        assert cc_embedding.embed_via_serve("hallo") is None
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_claude_code_report_incidents_never_sends_key_across_origin():
    mod = _load(ROOT / "plugins/claude-code/scripts/report_incidents.py",
                "cc_incidents_w45")
    first, second = _redirect_pair()
    try:
        assert mod.report([{"tool": "bash", "ok": False, "error": "x"}],
                          base=_base(first), key="cc-secret") == 0
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_claude_code_local_safe_http_keeps_same_origin_307_post():
    mod = _load(ROOT / "plugins/claude-code/scripts/_safe_http.py",
                "cc_safe_http_w45")
    seen = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if self.path == "/start":
                if length:
                    self.rfile.read(length)
                self.send_response(307)
                self.send_header("Location", "/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            seen["body"] = self.rfile.read(length)
            seen["key"] = self.headers.get("x-nexus-service-key")
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):  # noqa: D102
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_address[1]}/start",
            data=b"payload",
            headers={"x-nexus-service-key": "local-secret"},
            method="POST")
        with mod.open_url(req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"
        assert seen == {"body": b"payload", "key": "local-secret"}
    finally:
        _stop(srv)


# ── repository scripts and tools ─────────────────────────────────────

def test_ereignisse_aus_hermes_never_sends_key_across_origin(tmp_path):
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (id TEXT, started_at REAL, "
                 "tool_call_count INTEGER)")
    conn.execute("CREATE TABLE messages (session_id TEXT, role TEXT, "
                 "tool_name TEXT, content TEXT, timestamp REAL)")
    conn.execute("INSERT INTO sessions VALUES ('s1', ?, 3)", (time.time(),))
    conn.execute("INSERT INTO messages VALUES ('s1', 'tool', 'bash', ?, ?)",
                 (json.dumps({"exit_code": 2, "output": "boom"}), time.time()))
    conn.commit()
    conn.close()
    key_file = tmp_path / "hermes.key"
    key_file.write_text("script-secret", encoding="utf-8")

    first, second = _redirect_pair()
    try:
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts/ereignisse-aus-hermes.py"),
             "--db", str(db), "--days", "1", "--url", f"{_base(first)}/events",
             "--key-file", str(key_file)],
            capture_output=True, text=True, timeout=30)
        assert done.returncode == 1
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_recall_baseline_never_sends_key_across_origin():
    rb = _load(ROOT / "tools/recall_baseline.py", "recall_baseline_w45")
    first, second = _redirect_pair()
    try:
        client = rb.McpClient(base=_base(first), key="rb-secret", timeout=3)
        with pytest.raises(Exception):
            client._post({"method": "initialize", "params": {}})
        with pytest.raises(Exception):
            rb.embed_query(_base(first), "rb-secret", "hallo")
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_title_ab_never_sends_key_across_origin():
    ta = _load(ROOT / "tools/title_ab.py", "title_ab_w45")
    first, second = _redirect_pair()
    try:
        with pytest.raises(Exception):
            ta._post(f"{_base(first)}/embed",
                     {"text": "hallo", "is_query": True},
                     {"x-nexus-service-key": "title-secret"}, timeout=3)
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_nexus_release_never_sends_key_across_origin(tmp_path, monkeypatch):
    nr = _load(ROOT / "tools/nexus_release.py", "nexus_release_w45")
    keys = tmp_path / "agent_keys"
    keys.mkdir()
    (keys / "ds-bot.key").write_text("release-secret", encoding="utf-8")
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path))
    first, second = _redirect_pair()
    try:
        with pytest.raises(Exception):
            nr._mcp_server_version(_base(first), timeout=3)
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_messlatte_rpc_never_sends_key_across_origin(tmp_path, monkeypatch):
    ml = _load(ROOT / "benchmarks/messlatte.py", "messlatte_w45")
    keys = tmp_path / "agent_keys"
    keys.mkdir()
    (keys / "ds-bot.key").write_text("bench-secret", encoding="utf-8")
    monkeypatch.setattr(ml, "_DATA_DIR", str(tmp_path))
    first, second = _redirect_pair()
    monkeypatch.setattr(ml, "SERVE_URL", _base(first))
    try:
        rpc = ml.rpc_factory()
        with pytest.raises(Exception):
            rpc("initialize", {})
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)


def test_dsh_smoke_test_never_sends_key_across_origin(tmp_path, monkeypatch):
    key_file = tmp_path / "missing.key"
    first, second = _redirect_pair()
    try:
        monkeypatch.setattr(sys, "argv",
                            ["smoke-test-http.py", _base(first), str(key_file)])
        mod = _load(ROOT / "plugins/dsh/smoke-test-http.py", "dsh_smoke_w45")
        assert mod._enroll("install-secret") == ""
        status, _headers, _text = mod.post("/mcp", {"jsonrpc": "2.0"})
        assert status == 302
        assert _Recorder.seen == []
    finally:
        _stop(first)
        _stop(second)
