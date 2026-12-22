"""Test 7 (0.22.97): zu kurzer Aufbau tauscht nicht und bleibt laut.

count liefert weniger als gescrollt: kein Tausch, alte Datei unveraendert
lesbar, complete=0 unter Schreibsperre gesetzt, dirty=True, naechster Versuch
mit Backoff.
"""
from __future__ import annotations

import logging
import time

import pytest

from plugins.memory.nexus import keyword_index as fts

STOPP = frozenset({"der", "die", "das", "ist"})


class _ShortQdrant:
    def __init__(self, count_value, records):
        self.count_value = count_value
        self.records = records

    def count(self, collection_name, exact=True):
        return type("R", (), {"count": self.count_value})()

    def scroll(self, collection_name=None, limit=10, offset=None, **_kwargs):
        start = 0 if offset is None else int(offset)
        page = self.records[start:start + limit]
        nxt = start + len(page)
        return page, (None if nxt >= len(self.records) else nxt)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    fts._reset_states_for_tests()
    yield
    fts._reset_states_for_tests()


def test_incomplete_build_keeps_old_index_and_backs_off(tmp_path, caplog):
    path = tmp_path / "nexus-fts.db"
    old_points = [{"id": f"alt{i}", "payload": {"content": f"altbestand kessel {i}"}}
                  for i in range(4)]
    fts.build_index(old_points, path, "testcoll", expected=4)
    old_bytes = path.read_bytes()

    # Sammlung meldet 2 Punkte, der Scroll liefert 3 -> unvollstaendig.
    fake = _ShortQdrant(2, [{"id": f"neu{i}", "payload": {"content": f"neue notiz {i}"}}
                            for i in range(3)])
    assert fts.ensure_index(fake, "testcoll", path) is not None

    t0 = time.monotonic()
    with caplog.at_level(logging.ERROR,
                         logger="nexus.hermes_plugin.keyword_index"):
        fts._tick_for_test(now=t0)
        fts._tick_for_test(now=t0 + 2.01)

    state = fts._state_for(path)
    assert state["dirty"] is True
    assert state["attempts"] == 1
    assert state["building"] is False
    assert state["next_build_at"] > time.monotonic() + 20  # Backoff 30 s
    assert "unvollstaendig" in caplog.text
    assert "3 von 2" in caplog.text

    index = fts.KeywordIndex(path, "testcoll")
    meta = index.meta()
    assert meta["complete"] == "0"
    assert meta["points"] == "4"
    assert index.count() == 4
    # Die alte Fassung bleibt inhaltlich lesbar.
    assert index.search("altbestand kessel", stopwords=STOPP)
    assert index.search("neue notiz", stopwords=STOPP) == []
    # Der Tausch fand nicht statt: die Datei wurde nur in-place markiert.
    assert path.read_bytes() != old_bytes
    # Als unvollstaendig gilt sie nicht mehr als aktuell.
    assert not index.is_current(4)
    assert fts.ensure_index(fake, "testcoll", path) is None
