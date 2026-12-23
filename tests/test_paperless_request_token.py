"""Per-Request-Paperless-Token auf einem gemeinsamen Dienst (0.22.111).

Restrisiko aus 0.22.110: ``_paperless_map`` las den Token aus der
Startumgebung; ein bereits laufender gemeinsamer Dienst auf 127.0.0.1:9122
behielt den Token des Profils, das ihn gestartet hatte. Jetzt kann ein
authentifizierter HTTP-Aufruf sein Profil-Token im Kopf
``x-nexus-paperless-token`` mitgeben. Der Wert wird nie geloggt, der Cache
ist je Token getrennt, und ein explizit leerer Kopf blockiert den
Startumgebungs-Fallback.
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


def test_without_request_token_environment_is_the_fallback(monkeypatch, fake_paperless):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "env-token")
    token = _use_request_token(None)
    try:
        result = mcp._paperless_map("correspondents")
    finally:
        _reset_request_token(token)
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
    seen = []

    class FakeEmbedder:
        available = True
        name = "fake"
        dim = 2

        async def embed(self, text, is_query=True):
            seen.append(mcp._request_paperless_token())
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

    assert seen == ["profile-a-token", "", None]
    assert "profile-a-token" not in caplog.text
    assert mcp._request_paperless_token() is None
