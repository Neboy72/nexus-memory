"""Test 10 (0.22.97): nexus.events.ensure_collection beim Dienststart.

_serve_warmup ruft genau einmal auf; eine Exception darin bricht den Start
nicht; create_event im remember-Pfad bleibt in try/except (Fehler schluckt).
"""
from __future__ import annotations

import asyncio
import logging
import sys
import types
import uuid
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def test_serve_warmup_calls_ensure_collection_once(monkeypatch, caplog):
    import nexus.events as events
    import nexus_memory.mcp_server as mcp

    calls = []

    def fake_ensure():
        calls.append(1)
        return True

    monkeypatch.setattr(events, "ensure_collection", fake_ensure)
    monkeypatch.setattr(mcp, "get_store", lambda: types.SimpleNamespace(_consolidator=None))
    monkeypatch.delenv("NEXUS_SERVE_NO_WARMUP", raising=False)

    with caplog.at_level(logging.INFO):
        mcp._serve_warmup()

    assert calls == [1]
    assert "nexus_events ensure_collection: True" in caplog.text


def test_serve_warmup_survives_ensure_collection_exception(monkeypatch, caplog):
    import nexus.events as events
    import nexus_memory.mcp_server as mcp

    calls = []

    def broken_ensure():
        calls.append(1)
        raise RuntimeError("Qdrant nicht erreichbar")

    monkeypatch.setattr(events, "ensure_collection", broken_ensure)
    monkeypatch.setattr(mcp, "get_store", lambda: types.SimpleNamespace(_consolidator=None))
    monkeypatch.delenv("NEXUS_SERVE_NO_WARMUP", raising=False)

    with caplog.at_level(logging.WARNING):
        mcp._serve_warmup()  # darf nicht werfen

    assert calls == [1]
    assert "nexus_events ensure_collection failed" in caplog.text


def test_serve_warmup_events_even_if_store_fails(monkeypatch):
    import nexus.events as events
    import nexus_memory.mcp_server as mcp

    calls = []
    monkeypatch.setattr(events, "ensure_collection", lambda: calls.append(1) or True)
    monkeypatch.setattr(mcp, "get_store", lambda: (_ for _ in ()).throw(RuntimeError("store kaputt")))
    monkeypatch.delenv("NEXUS_SERVE_NO_WARMUP", raising=False)

    mcp._serve_warmup()
    assert calls == [1]


@pytest.mark.asyncio
async def test_create_event_failure_does_not_break_remember(monkeypatch):
    import nexus.events as events
    import nexus_memory.mcp_server as mcp

    class _Client:
        def query_points(self, **_kwargs):
            return types.SimpleNamespace(points=[])

        def retrieve(self, **_kwargs):
            return []

        def upsert(self, **_kwargs):
            return types.SimpleNamespace(status="ok")

    store = object.__new__(mcp.MemoryStore)
    store.client = _Client()
    store.vector_name = None
    store._hybrid_retriever = None
    store._skill_graph = None
    store._scope_centroids = None
    store._update_check_result = None
    store._update_nudged_at = 0.0

    async def _embed(_text, is_query=True):
        return [0.1, 0.2, 0.3, 0.4]

    store._embed = _embed
    monkeypatch.setattr(mcp, "_index_written_point", lambda _payload: None)
    monkeypatch.setattr(mcp, "_count_memory_access", lambda read=False, write=False: None)
    monkeypatch.setattr(mcp.service_log, "record", lambda *a, **k: None)
    monkeypatch.setattr(mcp.service_log, "content_hash", lambda _text: "hash")
    monkeypatch.setattr(mcp, "_request_agent_id", lambda: "tester")

    def broken_create_event(*_args, **_kwargs):
        raise RuntimeError("Events kaputt")

    monkeypatch.setattr(events, "create_event", broken_create_event)

    result = await store.remember(
        "Ein Fakt trotz kaputter Event-Ablage",
        access_level="private",
        category="fact",
        source="test",
        memory_id=str(uuid.uuid4()),
        actor="tester",
    )
    assert result["status"] == "ok"
