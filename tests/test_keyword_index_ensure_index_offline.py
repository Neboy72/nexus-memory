"""Test 3 (0.22.97): ensure_index liefert den Index ohne jeden Qdrant-Aufruf."""
from __future__ import annotations

import pytest

from plugins.memory.nexus import keyword_index as fts


class _ForbiddenQdrant:
    def count(self, *args, **kwargs):
        raise AssertionError("ensure_index darf qdrant.count nicht aufrufen")

    def scroll(self, *args, **kwargs):
        raise AssertionError("ensure_index darf qdrant.scroll nicht aufrufen")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    fts._reset_states_for_tests()
    yield
    fts._reset_states_for_tests()


def test_ensure_index_returns_existing_index_without_network(tmp_path):
    path = tmp_path / "nexus-fts.db"
    points = [
        {"id": "a", "payload": {"content": "Der Kessel ist ein Buderus"}},
        {"id": "b", "payload": {"content": "Die Wärmepumpe ist eine Vitocal"}},
    ]
    fts.build_index(points, path, "testcoll", expected=2)

    index = fts.ensure_index(_ForbiddenQdrant(), "testcoll", path)
    assert isinstance(index, fts.KeywordIndex)
    hits = index.search("Buderus Kessel")
    assert hits and hits[0][0] == "a"


def test_ensure_index_returns_none_for_missing_and_incomplete(tmp_path):
    path = tmp_path / "fehlt.db"
    assert fts.ensure_index(_ForbiddenQdrant(), "testcoll", path) is None
    assert not path.exists()

    # Unvollstaendig markiert -> None, ohne Netz.
    fts.build_index([{"id": "a", "payload": {"content": "Kessel"}}], path, "testcoll")
    fts._mark_incomplete(path, "testcoll")
    assert fts.ensure_index(_ForbiddenQdrant(), "testcoll", path) is None
