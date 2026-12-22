"""Test 1 (0.22.97): 20 mark_dirty in einem Schub -> genau EIN Rebuild.

Fake-Qdrant haelt Sammlung im Speicher und zaehlt Aufrufe. Der Worker ist
abgeschaltet (NEXUS_FTS_WORKER=0); die Tick-Schleife simuliert den Worker.
Debounce bleibt bei den Vorgabewerten (2 s), die Schleife laeuft bis 10 s.
"""
from __future__ import annotations

import time

import pytest

from plugins.memory.nexus import keyword_index as fts


class _FakeQdrant:
    def __init__(self, records):
        self.records = list(records)
        self.count_calls = 0
        self.scroll_calls = 0

    def count(self, collection_name, exact=True):
        self.count_calls += 1
        return type("R", (), {"count": len(self.records)})()

    def scroll(self, collection_name=None, limit=10, offset=None, **_kwargs):
        self.scroll_calls += 1
        start = 0 if offset is None else int(offset)
        page = self.records[start:start + limit]
        nxt = start + len(page)
        return page, (None if nxt >= len(self.records) else nxt)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    monkeypatch.delenv("NEXUS_FTS_DEBOUNCE", raising=False)
    fts._reset_states_for_tests()
    yield
    fts._reset_states_for_tests()


def test_burst_20_writes_exactly_one_rebuild(tmp_path, monkeypatch):
    base = [
        {"id": f"basis{i}", "payload": {"content": f"Grundbestand Notiz {i}"}}
        for i in range(5)
    ]
    path = tmp_path / "nexus-fts.db"
    fake = _FakeQdrant(base)

    builds = []
    original_build = fts.build_from_qdrant

    def spy_build(qdrant, collection, path=None):
        builds.append(collection)
        return original_build(qdrant, collection, path=path)

    monkeypatch.setattr(fts, "build_from_qdrant", spy_build)

    # Der Worker kennt qdrant erst aus ensure_index; es gibt noch keine Datei.
    assert fts.ensure_index(fake, "testcoll", path=path) is None

    t0 = time.monotonic()
    for i in range(20):
        payload = {"id": f"neu{i}", "content": f"Frischer Eintrag Nummer {i}",
                   "category": "fact"}
        fake.records.append({"id": f"neu{i}", "payload": payload})
        fts.mark_dirty("testcoll", payload=payload, path=path)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"20 mark_dirty brauchten {elapsed:.3f}s"

    state = fts._state_for(path)
    assert state["dirty"] is True
    assert state["queue"]

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and len(builds) == 0:
        fts._tick_for_test()
        time.sleep(0.05)
    # Ein weiterer Takt nach dem Bau darf nichts mehr ausloesen.
    for _ in range(5):
        fts._tick_for_test()
        time.sleep(0.01)

    assert len(builds) == 1, f"erwartet 1 Rebuild, war {len(builds)}"
    assert state["dirty"] is False
    assert len(state["queue"]) == 0

    index = fts.KeywordIndex(path, "testcoll")
    assert index.meta()["complete"] == "1"
    assert index.meta()["points"] == str(5 + 20)
    assert index.count() == 25
    hits = index.search("Frischer Eintrag Nummer 19")
    assert hits and hits[0][0] == "neu19"
    assert fake.scroll_calls == 1  # ein vollstaendiger Scroll, keine Kette
