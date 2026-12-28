"""Per-Request-Paperless-Token auf einem gemeinsamen Dienst.

Restrisiko aus 0.22.110: ``_paperless_map`` las den Token aus der
Startumgebung; ein bereits laufender gemeinsamer Dienst auf 127.0.0.1:9122
behielt den Token des Profils, das ihn gestartet hatte. Ein authentifizierter
HTTP-Aufruf kann sein Profil-Token im Kopf ``x-nexus-paperless-token``
mitgeben. Der Wert wird nie geloggt, der Cache ist je Token getrennt.

Review-Fix (0.22.112): Auf HTTP-Anfragen an den geteilten Dienst gilt ein
fehlender Kopf genau wie ein leerer: kein Paperless-Token für diese Anfrage,
kein Rückfall auf ``NEXUS_PAPERLESS_TOKEN`` aus der Startumgebung. Der
Startwert gilt nur noch im Einzelbetrieb ohne HTTP-Anfrage (stdio, Bibliothek,
direkte Funktionsaufrufe).
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import nexus_memory.mcp_server as mcp  # noqa: E402
from nexus_memory import safe_http  # noqa: E402


class _Resp:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def fake_paperless(monkeypatch):
    calls = []

    def fake_open(req, timeout=5):
        auth = req.get_header("Authorization")
        calls.append(auth)
        token = (auth or "").replace("Token ", "")
        return _Resp({"results": [{"id": 1, "name": f"name-for-{token}"}]})

    monkeypatch.setattr(safe_http, "open_url", fake_open)
    monkeypatch.setattr(mcp, "_PAPERLESS_CACHE", {})
    monkeypatch.setenv("NEXUS_PAPERLESS_URL", "http://127.0.0.1:8010")
    return calls


def _use_request_token(value):
    return mcp._REQUEST_PAPERLESS_TOKEN.set(value)


def _reset_request_token(token):
    if token is not None:
        mcp._REQUEST_PAPERLESS_TOKEN.reset(token)


def _jsonrpc_messages(response):
    if "text/event-stream" in response.headers.get("content-type", ""):
        out = []
        for line in response.text.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:"):].strip()
                if payload:
                    out.append(json.loads(payload))
        return out
    return [response.json()]


def _mcp_initialize(client, headers):
    accept = "application/json, text/event-stream"
    request_headers = {**headers, "Accept": accept}
    init = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                   "clientInfo": {"name": "pytest", "version": "1.0"}},
    }, headers=request_headers)
    assert init.status_code == 200, init.text
    session_id = init.headers.get("mcp-session-id")
    if session_id:
        request_headers["mcp-session-id"] = session_id
    notified = client.post("/mcp", json={
        "jsonrpc": "2.0", "method": "notifications/initialized",
    }, headers=request_headers)
    assert notified.status_code in (200, 202), notified.text
    return request_headers


def _mcp_search_documents(client, headers):
    request_headers = {**headers, "Accept": "application/json, text/event-stream"}
    r = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "search_documents",
                   "arguments": {"query": "Rechnung"}},
    }, headers=request_headers)
    assert r.status_code == 200, r.text
    call = next(m for m in _jsonrpc_messages(r) if m.get("id") == 2)
    assert not call.get("result", {}).get("isError"), call
    body = json.loads(call["result"]["content"][0]["text"])
    assert body["status"] == "ok", body


def test_request_token_wins_over_environment(monkeypatch, fake_paperless):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "env-token")
    token = _use_request_token("profile-a-token")
    try:
        result = mcp._paperless_map("correspondents")
    finally:
        _reset_request_token(token)

    assert result == {"1": "name-for-profile-a-token"}
    assert fake_paperless == ["Token profile-a-token"]


def test_explicit_empty_request_token_blocks_environment(monkeypatch, fake_paperless):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "env-token")
    token = _use_request_token("")
    try:
        assert mcp._paperless_map("correspondents") == {}
    finally:
        _reset_request_token(token)
    assert fake_paperless == []


def test_standalone_without_request_context_environment_is_the_fallback(
        monkeypatch, fake_paperless):
    """Ohne HTTP-Anfrage (stdio/Bibliothek/direkter Aufruf) gilt der Startwert."""
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "env-token")
    assert mcp._request_paperless_token() is None
    assert mcp._paperless_token_for_request() == "env-token"
    result = mcp._paperless_map("correspondents")
    assert result == {"1": "name-for-env-token"}
    assert fake_paperless == ["Token env-token"]


def test_cache_is_isolated_per_token_and_url(fake_paperless):
    token = _use_request_token("profile-a-token")
    try:
        assert mcp._paperless_map("correspondents") == {"1": "name-for-profile-a-token"}
        # Same token again: cached, no second HTTP call.
        assert mcp._paperless_map("correspondents") == {"1": "name-for-profile-a-token"}
        assert len(fake_paperless) == 1
    finally:
        _reset_request_token(token)

    token = _use_request_token("profile-b-token")
    try:
        assert mcp._paperless_map("correspondents") == {"1": "name-for-profile-b-token"}
    finally:
        _reset_request_token(token)
    assert fake_paperless == [
        "Token profile-a-token", "Token profile-b-token",
    ]


def test_middleware_carries_header_into_request_and_resets_it(monkeypatch, caplog):
    from starlette.testclient import TestClient
    from nexus_memory import service_auth

    monkeypatch.setenv("NEXUS_SERVICE_AUTH_KEY", "test-service-key")
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "startup-token")
    seen = []

    class FakeEmbedder:
        available = True
        name = "fake"
        dim = 2

        async def embed(self, text, is_query=True):
            seen.append((mcp._request_paperless_token(),
                         mcp._paperless_token_for_request()))
            return [0.1, 0.2]

    class FakeStore:
        _embedder = FakeEmbedder()

    monkeypatch.setattr(mcp, "get_store", lambda: FakeStore())
    key = service_auth.issue_key("hermes", "Hermes")
    client = TestClient(mcp.build_serve_app(), base_url="http://127.0.0.1:9122")
    auth = {service_auth.AUTH_HEADER: key}

    with caplog.at_level(logging.DEBUG):
        r = client.post(
            "/embed",
            json={"text": "hello"},
            headers={**auth, mcp.PAPERLESS_TOKEN_HEADER: "profile-a-token"},
        )
        assert r.status_code == 200, r.text
        r = client.post(
            "/embed",
            json={"text": "hello"},
            headers={**auth, mcp.PAPERLESS_TOKEN_HEADER: ""},
        )
        assert r.status_code == 200, r.text
        r = client.post("/embed", json={"text": "hello"}, headers=auth)
        assert r.status_code == 200, r.text

    assert seen == [
        ("profile-a-token", "profile-a-token"),
        ("", ""),
        ("", ""),
    ]
    assert "profile-a-token" not in caplog.text
    assert "startup-token" not in caplog.text
    assert mcp._request_paperless_token() is None


def test_shared_http_two_authorized_callers_own_token_then_without_header(
        monkeypatch, fake_paperless, caplog):
    """Review 28.12.2026: ein Aufrufer mit eigenem Token, dann einer ohne.

    Der erste berechtigte Aufrufer nutzt seinen Token aus dem Kopf; der zweite
    berechtigte Aufrufer ohne Kopf bekommt kein Paperless-Token und nie den
    Token aus der Startumgebung des Dienstes.
    """
    from starlette.testclient import TestClient
    from nexus_memory import service_auth

    monkeypatch.setenv("NEXUS_SERVICE_AUTH_KEY", "test-service-key")
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "startup-token")
    results = []

    class FakeEmbedder:
        available = True
        name = "fake"
        dim = 2

        async def embed(self, text, is_query=True):
            results.append(mcp._paperless_map("correspondents"))
            return [0.1, 0.2]

    class FakeStore:
        _embedder = FakeEmbedder()

    monkeypatch.setattr(mcp, "get_store", lambda: FakeStore())
    key_a = service_auth.issue_key("caller-a", "Caller A")
    key_b = service_auth.issue_key("caller-b", "Caller B")

    with caplog.at_level(logging.DEBUG):
        with TestClient(mcp.build_serve_app(),
                        base_url="http://127.0.0.1:9122") as client:
            r = client.post(
                "/embed", json={"text": "hello"},
                headers={service_auth.AUTH_HEADER: key_a,
                         mcp.PAPERLESS_TOKEN_HEADER: "profile-a-token"})
            assert r.status_code == 200, r.text
            r = client.post(
                "/embed", json={"text": "hello"},
                headers={service_auth.AUTH_HEADER: key_b})
            assert r.status_code == 200, r.text
            r = client.post(
                "/embed", json={"text": "hello"},
                headers={service_auth.AUTH_HEADER: key_b,
                         mcp.PAPERLESS_TOKEN_HEADER: ""})
            assert r.status_code == 200, r.text

    assert results == [{"1": "name-for-profile-a-token"}, {}, {}]
    assert fake_paperless == ["Token profile-a-token"]
    assert "profile-a-token" not in caplog.text
    assert "startup-token" not in caplog.text
    assert mcp._request_paperless_token() is None


def test_mcp_tool_call_uses_only_request_header_not_startup_token(
        monkeypatch, fake_paperless, caplog):
    """Auch der /mcp-Werkzeugweg fällt ohne Kopf nicht auf den Startwert zurück."""
    from types import SimpleNamespace
    from starlette.testclient import TestClient
    from nexus_memory import service_auth

    monkeypatch.setenv("NEXUS_SERVICE_AUTH_KEY", "test-service-key")
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "startup-token")
    monkeypatch.setattr(mcp, "_caller_max_level", lambda: "private")

    class FakeClient:
        def query_points(self, **kwargs):
            return SimpleNamespace(points=[])

    class FakeStore:
        client = FakeClient()
        vector_name = None

        async def _embed(self, query):
            return [0.1, 0.2]

    monkeypatch.setattr(mcp, "get_store", lambda: FakeStore())
    key_a = service_auth.issue_key("caller-a", "Caller A")
    key_b = service_auth.issue_key("caller-b", "Caller B")

    with caplog.at_level(logging.DEBUG):
        with TestClient(mcp.build_serve_app(),
                        base_url="http://127.0.0.1:9122") as client:
            # Erster berechtigter Aufrufer mit eigenem Token im Kopf.
            headers_a = _mcp_initialize(client, {
                service_auth.AUTH_HEADER: key_a,
                mcp.PAPERLESS_TOKEN_HEADER: "profile-a-token",
            })
            _mcp_search_documents(client, headers_a)
            assert fake_paperless == ["Token profile-a-token"] * 3

            # Gleiche Sitzung, nächster Aufruf ohne Kopf: kein Token, kein Startwert.
            headers_a_without = {k: v for k, v in headers_a.items()
                                 if k.lower() != mcp.PAPERLESS_TOKEN_HEADER}
            _mcp_search_documents(client, headers_a_without)
            assert fake_paperless == ["Token profile-a-token"] * 3

            # Zweiter berechtigter Aufrufer mit eigenem Schlüssel, ohne Kopf.
            headers_b = _mcp_initialize(client, {
                service_auth.AUTH_HEADER: key_b,
            })
            _mcp_search_documents(client, headers_b)
            assert fake_paperless == ["Token profile-a-token"] * 3

    # Einzelbetrieb ohne HTTP: der Startwert bleibt der Fallback.
    assert mcp._paperless_map("correspondents") == {"1": "name-for-startup-token"}
    assert fake_paperless[-1] == "Token startup-token"
    assert mcp._request_paperless_token() is None
    assert "profile-a-token" not in caplog.text
    assert "startup-token" not in caplog.text
