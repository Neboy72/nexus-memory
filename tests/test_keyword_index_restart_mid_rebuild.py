"""Test 6 (0.22.97): Neustart mitten im Rebuild.

(a) halbe Temp-Datei neben vollstaendiger dienender Datei -> Orphan-Aufraeumen
    entfernt sie, die dienende Datei bleibt lesbar und complete=1.
(b) nur Temp, keine dienende Datei -> keine halbe Datei im Dienst; nach dem
    Worker-Build gibt es eine vollstaendige Datei.
(c) genau ein Nachbau nach Ablauf des Verify-Intervalls.
"""
from __future__ import annotations

import os
import time

import pytest

from plugins.memory.nexus import keyword_index as fts


class _FakeQdrant:
    def __init__(self, records):
        self.records = list(records)

    def count(self, collection_name, exact=True):
        return type("R", (), {"count": len(self.records)})()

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


def _punkte(n, prefix="p"):
    return [{"id": f"{prefix}{i}", "payload": {"content": f"Kessel {prefix} {i}"}}
            for i in range(n)]


def test_orphan_temp_next_to_complete_index_is_removed(tmp_path):
    path = tmp_path / "nexus-fts.db"
    fts.build_index(_punkte(4, "alt"), path, "testcoll", expected=4)

    dead_pid = 2_000_000  # lebt sicher nicht
    orphan = tmp_path / f"nexus-fts.db.new.{dead_pid}.deadbeef"
    orphan.write_bytes(b"halb geschriebene sqlite datei")
    old_tmp = tmp_path / "nexus-fts.db.tmp"
    old_tmp.write_bytes(b"legacy temp")
    old = time.time() - 7200
    os.utime(old_tmp, (old, old))
    live = tmp_path / f"nexus-fts.db.new.{os.getpid()}.cafebabe"
    live.write_bytes(b"laeuft noch")

    removed = fts._cleanup_orphans(path)
    assert orphan.name in removed
    assert old_tmp.name in removed
    assert not orphan.exists() and not old_tmp.exists()
    # Frische Temp-Datei eines lebenden Prozesses bleibt stehen.
    assert live.exists()

    index = fts.KeywordIndex(path, "testcoll")
    assert index.meta()["complete"] == "1"
    assert index.count() == 4
    assert index.search("Kessel alt")


def test_only_temp_no_serving_file_never_half_served(tmp_path):
    path = tmp_path / "nexus-fts.db"
    temp = tmp_path / f"nexus-fts.db.new.{2_000_001}.12345678"
    temp.write_bytes(b"kaputte haelfte")
    fts._cleanup_orphans(path)
    assert not temp.exists()
    assert not path.exists()
    assert fts.KeywordIndex(path, "testcoll").count() == -1

    fake = _FakeQdrant(_punkte(6, "neu"))
    assert fts.ensure_index(fake, "testcoll", path) is None
    t0 = time.monotonic()
    fts._tick_for_test(now=t0)
    fts._tick_for_test(now=t0 + 2.01)

    index = fts.KeywordIndex(path, "testcoll")
    assert index.meta()["complete"] == "1"
    assert index.count() == 6
    leftovers = [p.name for p in tmp_path.iterdir()
                 if ".new." in p.name or p.name.endswith(".tmp")]
    assert leftovers == []  # kein Temp-Rest; .build.lock gehoert zum neuen Stand


def test_verify_interval_causes_exactly_one_rebuild(tmp_path, monkeypatch):
    path = tmp_path / "nexus-fts.db"
    fts.build_index(_punkte(3, "alt"), path, "testcoll", expected=3)
    fake = _FakeQdrant(_punkte(3, "alt"))

    builds = []
    original_build = fts.build_from_qdrant

    def spy_build(qdrant, collection, path=None):
        builds.append(1)
        return original_build(qdrant, collection, path=path)

    monkeypatch.setattr(fts, "build_from_qdrant", spy_build)

    assert fts.ensure_index(fake, "testcoll", path) is not None
    t0 = time.monotonic()
    # Erste Pruefung: Punktzahl passt -> kein Bau, naechste Pruefung in 300 s.
    fts._tick_for_test(now=t0 + 1.0)
    assert builds == []
    # Sammlung aendert sich; vor Ablauf des Verify-Intervalls keine Pruefung.
    fake.records.append({"id": "neu1", "payload": {"content": "Kessel neu 1"}})
    fts._tick_for_test(now=t0 + 2.0)
    assert builds == []
    # Verify-Intervall abgelaufen -> Abweichung -> Debounce -> genau ein Bau.
    t_verify = t0 + 1.0 + 300.0 + 1.0
    fts._tick_for_test(now=t_verify)
    assert builds == []
    fts._tick_for_test(now=t_verify + 2.01)
    assert len(builds) == 1
    for _ in range(5):
        fts._tick_for_test(now=t_verify + 3.0)
    assert len(builds) == 1
    assert fts.KeywordIndex(path, "testcoll").count() == 4
