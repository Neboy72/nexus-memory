"""Test 5 (0.22.97): Tausch unter Lesesperre, nie eine halbe Antwort.

Leser-Thread sucht in Schleife, waehrend 5 verschiedene vollstaendige
Fassungen eingetauscht werden. Jede Abfrage liefert eine vollstaendige
Antwort aus alter oder neuer Fassung, nie OperationalError / no such table.
Der Tausch wartet nachweislich (Event) auf einen laufenden Leser.
"""
from __future__ import annotations

import threading
import time

import pytest

from plugins.memory.nexus import keyword_index as fts


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    fts._reset_states_for_tests()
    yield
    fts._reset_states_for_tests()


def _build(path, marker: str, count: int = 30):
    points = [
        {"id": f"{marker}-{i}", "payload": {"content": f"{marker} Kessel Notiz {i}"}}
        for i in range(count)
    ]
    fts.build_index(points, path, "testcoll", expected=count)


def test_swap_waits_for_running_reader(tmp_path):
    path = tmp_path / "fts.db"
    _build(path, "alt", 10)
    new_tmp = tmp_path / "neu.db"
    _build(new_tmp, "neu", 10)

    reader_inside = threading.Event()
    release_reader = threading.Event()
    swap_done = threading.Event()

    def reader():
        with fts._read_lock(path):
            # Ein laufender Leser in der Mitte einer Abfrage.
            reader_inside.set()
            assert release_reader.wait(timeout=5)
        swap_done.set()

    t_reader = threading.Thread(target=reader)
    t_reader.start()
    assert reader_inside.wait(timeout=5)

    swapped = threading.Event()

    def swapper():
        fts._swap_file(new_tmp, path)
        swapped.set()

    t_swap = threading.Thread(target=swapper)
    t_swap.start()
    # Der Tausch darf nicht durchgehen, solange der Leser haelt.
    assert not swapped.wait(timeout=0.2), "Tausch lief trotz laufendem Leser durch"
    release_reader.set()
    assert swapped.wait(timeout=5), "Tausch kam nach Leser-Ende nicht durch"
    t_reader.join(timeout=5)
    t_swap.join(timeout=5)
    assert swap_done.is_set()
    hits = fts.KeywordIndex(path, "testcoll").search("neu Kessel")
    assert [pid for pid, _ in hits][:1] == ["neu-0"]


def test_reader_loop_never_sees_partial_index_during_5_swaps(tmp_path):
    path = tmp_path / "fts.db"
    _build(path, "v0", 30)
    errors: list[BaseException] = []
    stop = threading.Event()

    def reader_loop():
        try:
            while not stop.is_set():
                idx = fts.KeywordIndex(path, "testcoll")
                hits = idx.search("Kessel Notiz")
                # Jede Antwort stammt vollstaendig aus genau einer Fassung.
                assert len(hits) == 30, f"unvollstaendige Antwort: {len(hits)}"
                markers = {pid.split("-", 1)[0] for pid, _ in hits}
                assert len(markers) == 1, f"gemischte Fassungen: {markers}"
                assert idx.count() == 30
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=reader_loop)
    t.start()
    try:
        for version in range(1, 6):
            tmp = tmp_path / f"v{version}.db"
            _build(tmp, f"v{version}", 30)
            fts._swap_file(tmp, path)
            time.sleep(0.01)
    finally:
        stop.set()
        t.join(timeout=5)

    assert not errors, f"Leser sah Fehler: {errors!r}"
    final = fts.KeywordIndex(path, "testcoll").search("Kessel Notiz")
    assert {pid.split("-", 1)[0] for pid, _ in final} == {"v5"}
