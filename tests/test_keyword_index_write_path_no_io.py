"""Test 2 (0.22.97): mark_dirty macht kein I/O und bleibt unter 5 ms."""
from __future__ import annotations

import os
import sqlite3
import time

import pytest

from plugins.memory.nexus import keyword_index as fts


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    fts._reset_states_for_tests()
    yield
    fts._reset_states_for_tests()


def test_mark_dirty_no_sqlite_connection_and_fast(tmp_path, monkeypatch):
    path = tmp_path / "nexus-fts.db"

    def boom(*_args, **_kwargs):
        raise AssertionError("mark_dirty darf sqlite3.connect nicht aufrufen")

    monkeypatch.setattr(sqlite3, "connect", boom)

    payload = {"id": "p1", "content": "Ein frischer Eintrag", "category": "fact"}
    t0 = time.perf_counter()
    fts.mark_dirty("testcoll", payload=payload, path=path)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.005, f"mark_dirty brauchte {elapsed * 1000:.2f} ms"
    state = fts._state_for(path)
    assert state["dirty"] is True
    assert len(state["queue"]) == 1
    assert state["queue"][0]["id"] == "p1"
    assert state["queue"][0]["payload"]["content"] == "Ein frischer Eintrag"
    assert not path.exists()


def test_mark_dirty_queue_capped_but_dirty_stays(tmp_path):
    path = tmp_path / "nexus-fts.db"
    for i in range(fts._QUEUE_CAP + 30):
        fts.mark_dirty("testcoll", payload={"id": f"p{i}", "content": "x"}, path=path)
    state = fts._state_for(path)
    assert len(state["queue"]) == fts._QUEUE_CAP
    assert state["dirty"] is True


def test_active_hermes_home_does_not_attempt_import_when_host_module_absent(
        monkeypatch, tmp_path):
    """Ohne geladenes Hermes-Modul darf kein Importversuch auf dem Schreibpfad laufen.

    Windows-Audit 0.22.113: ein fehlschlagender Import von hermes_constants bei
    jedem mark_dirty-Aufruf kostete Millisekunden und riss die 5-ms-Schwelle.
    """
    import builtins
    import sys

    monkeypatch.delitem(sys.modules, "hermes_constants", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    attempts = []
    real_import = builtins.__import__

    def recording_import(name, *args, **kwargs):
        if name == "hermes_constants":
            attempts.append(name)
            raise ImportError("blocked in test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", recording_import)
    assert fts._active_hermes_home() == str(tmp_path)
    assert attempts == []


def test_mark_dirty_resolves_profile_once_per_call(tmp_path, monkeypatch):
    """Ein mark_dirty-Aufruf bestimmt das Profil genau einmal, nicht dreimal."""
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = tmp_path / "nexus-fts.db"
    calls = []
    real_profile_home = fts._profile_home

    def counting_profile_home(hermes_home=None):
        calls.append(hermes_home)
        return real_profile_home(hermes_home)

    monkeypatch.setattr(fts, "_profile_home", counting_profile_home)
    fts.mark_dirty("testcoll", payload={"id": "p1", "content": "x"}, path=path)

    assert len(calls) == 1
    state = fts._state_for(path)
    assert state["profile"] == os.path.normpath(os.path.abspath(str(home)))
    assert state["queue"][0]["profile"] == state["profile"]
    assert state["queue"][0]["collection"] == "testcoll"
