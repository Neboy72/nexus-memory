"""Test 9 (0.22.97): remember() blockiert den Event-Loop nicht.

Fake-Client mit time.sleep(0.3) in retrieve/query_points/upsert/set_payload,
langsamer Hybrid-Update und langsames create_event; paralleler Ticker-Task
misst den groessten Abstand. Zusatzlauf: 2 Threads x 10 remembers belegen,
dass der Qdrant-Client aus mehreren Threads sauber benutzt wird.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


class _FakeClient:
    def __init__(self, delay: float = 0.3):
        self.delay = delay
        self.lock = threading.Lock()
        self.points: dict[str, dict] = {}

    def retrieve(self, collection_name=None, ids=None, **_kwargs):
        time.sleep(self.delay)
        with self.lock:
            out = []
            for pid in ids or []:
                if str(pid) in self.points:
                    out.append(types.SimpleNamespace(
                        id=str(pid), payload=dict(self.points[str(pid)])))
            return out

    def query_points(self, **_kwargs):
        time.sleep(self.delay)
        return types.SimpleNamespace(points=[])

    def upsert(self, collection_name=None, points=None, **_kwargs):
        time.sleep(self.delay)
        with self.lock:
            for point in points or []:
                self.points[str(point.id)] = dict(point.payload or {})
        return types.SimpleNamespace(status="ok")

    def set_payload(self, collection_name=None, payload=None, points=None, **_kwargs):
        time.sleep(self.delay)
        with self.lock:
            for pid in points or []:
                self.points.setdefault(str(pid), {}).update(payload or {})


class _SlowHybrid:
    def __init__(self, delay: float = 0.3):
        self.delay = delay
        self.calls: list = []

    def update_index(self, **_kwargs):
        time.sleep(self.delay)
        self.calls.append(_kwargs)
        return {"added": 1, "removed": 0, "total_ids": 1, "bm25_built": True}


def _make_store(client, hybrid):
    import nexus_memory.mcp_server as mcp

    store = object.__new__(mcp.MemoryStore)
    store.client = client
    store.vector_name = None
    store._hybrid_retriever = hybrid
    store._skill_graph = None
    store._scope_centroids = None
    store._update_check_result = None
    store._update_nudged_at = 0.0

    async def _embed(_text, is_query=True):
        return [0.1, 0.2, 0.3, 0.4]

    store._embed = _embed
    return store


@pytest.fixture
def patched(monkeypatch):
    import nexus_memory.mcp_server as mcp
    import nexus.events as events

    monkeypatch.setattr(mcp, "_index_written_point", lambda _payload: None)
    monkeypatch.setattr(mcp, "_count_memory_access", lambda read=False, write=False: None)
    monkeypatch.setattr(mcp.service_log, "record", lambda *a, **k: None)
    monkeypatch.setattr(mcp.service_log, "content_hash", lambda _text: "hash")
    monkeypatch.setattr(mcp, "get_store", lambda: _CURRENT_STORE[0])
    monkeypatch.setattr(mcp, "_request_agent_id", lambda: "tester")

    def slow_event(*_args, **_kwargs):
        time.sleep(0.3)
        return "evt-1"

    monkeypatch.setattr(events, "create_event", slow_event)
    return mcp


_CURRENT_STORE: list = [None]


@pytest.mark.asyncio
async def test_remember_keeps_event_loop_responsive(patched):
    mcp = patched
    client = _FakeClient(delay=0.3)
    hybrid = _SlowHybrid(delay=0.3)
    store = _make_store(client, hybrid)
    _CURRENT_STORE[0] = store

    memory_id = str(uuid.uuid4())
    gaps: list[float] = []
    running = True

    async def ticker():
        last = time.perf_counter()
        while running:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    try:
        result = await store.remember(
            "Der Verteiler steht im Flur neben der Kellertuer",
            access_level="private",
            category="fact",
            source="test",
            memory_id=memory_id,
            actor="tester",
        )
    finally:
        running = False
        await task

    assert result["status"] == "ok"
    assert result["id"] == memory_id
    assert result["access_level"] == "private"
    assert result["category"] == "fact"
    assert result["scope"] == "default"
    assert result["superseded"] is None
    assert memory_id in client.points
    assert len(hybrid.calls) == 1
    assert len(gaps) > 20, "Ticker lief zu selten"
    max_gap = max(gaps)
    assert max_gap < 0.05, f"Event-Loop blockiert: max tick gap {max_gap * 1000:.1f} ms"


def test_remember_from_two_threads_x_10_calls(patched, monkeypatch):
    mcp = patched
    import nexus.events as events

    client = _FakeClient(delay=0.02)
    hybrid = _SlowHybrid(delay=0.02)
    store = _make_store(client, hybrid)
    _CURRENT_STORE[0] = store

    def slow_event(*_args, **_kwargs):
        time.sleep(0.02)
        return "evt"

    monkeypatch.setattr(events, "create_event", slow_event)

    errors: list[BaseException] = []

    def worker(thread_id: int):
        try:
            async def run_all():
                for i in range(10):
                    res = await store.remember(
                        f"Fakt aus Thread {thread_id} Nummer {i}",
                        access_level="private",
                        category="fact",
                        source="test",
                        actor="tester",
                    )
                    assert res["status"] == "ok"
            asyncio.run(run_all())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, f"Fehler in Threads: {errors!r}"
    assert all(not t.is_alive() for t in threads)
    assert len(client.points) == 20
    contents = [p.get("content") for p in client.points.values()]
    assert all(isinstance(c, str) and c for c in contents)
    assert len(hybrid.calls) == 20
