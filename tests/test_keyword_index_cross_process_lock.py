"""Test 8 (0.22.97): prozessuebergreifender Build-Lock (.build.lock).

Ein zweiter Halter des Locks (Subprozess) verhindert den Bau; der Worker baut
nicht und setzt nur eine Retry-Zeit. Nach Freigabe genau ein Build.
"""
from __future__ import annotations

import subprocess
import sys
import time

import pytest

from conftest import _requires_fcntl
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


_HOLDER = r"""
import fcntl, sys
lock_path = sys.argv[1]
fd = open(lock_path, "w")
fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.readline()
fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
fd.close()
print("released", flush=True)
"""


@_requires_fcntl
def test_worker_skips_build_while_other_process_holds_lock(tmp_path, monkeypatch):
    # Der Halter im Subprozess nimmt ein echtes flock; ohne fcntl (Windows)
    # gilt der bewusste In-Process-Fallback des Workers, daher uebersprungen.
    path = tmp_path / "nexus-fts.db"
    records = [{"id": "p1", "payload": {"content": "Kessel im Flur"}}]
    fake = _FakeQdrant(records)

    builds = []
    original_build = fts.build_from_qdrant

    def spy_build(qdrant, collection, path=None):
        builds.append(1)
        return original_build(qdrant, collection, path=path)

    monkeypatch.setattr(fts, "build_from_qdrant", spy_build)

    lock_path = fts._build_lock_path(path)
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(lock_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "locked"
        assert fts.ensure_index(fake, "testcoll", path) is None
        t0 = time.monotonic()
        # Verify -> Abweichung -> Debounce; zweiter Takt will bauen, Lock ist weg.
        fts._tick_for_test(now=t0)
        fts._tick_for_test(now=t0 + 2.01)
        state = fts._state_for(path)
        assert builds == [], "Worker baute trotz fremdem Lock"
        assert state["building"] is False
        assert state["dirty"] is True
        assert state["next_build_at"] > t0 + 2.0
        assert not path.exists()

        proc.stdin.write("go\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "released"
        proc.wait(timeout=5)

        t_retry = state["next_build_at"] + 0.01
        fts._tick_for_test(now=t_retry)
        assert len(builds) == 1
        assert fts.KeywordIndex(path, "testcoll").meta()["complete"] == "1"
        assert fts.KeywordIndex(path, "testcoll").count() == 1
        for _ in range(3):
            fts._tick_for_test(now=t_retry + 5.0)
        assert len(builds) == 1
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
