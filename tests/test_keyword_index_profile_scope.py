"""Profil- und Sammlungsbindung des Stichwortindex sowie Entwerten beim Loeschen.

Statischer Review-Befund am Hermes-Katalog-PR #173557 (28.12.2026):
- der Standardpfad haengt am prozessweiten HERMES_HOME statt am besitzenden Profil;
- Warteschlangeneintraege nutzen die zuletzt gewaehlte Sammlung;
- ein geloeschter Punkt konnte weiter aus dem Index auftauchen.
"""
from __future__ import annotations

import importlib.util
import os
import time
import types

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
    monkeypatch.delenv("NEXUS_FTS_DB", raising=False)
    monkeypatch.delenv("NEXUS_FTS_DEBOUNCE", raising=False)
    fts._reset_states_for_tests()
    yield
    fts._reset_states_for_tests()


def _payload(pid, content):
    return {"id": pid, "content": content, "category": "fact"}


def test_default_db_path_uses_owning_profile_not_process_home(tmp_path, monkeypatch):
    home_a = tmp_path / "profiles" / "alpha"
    home_b = tmp_path / "profiles" / "beta"
    monkeypatch.setenv("HERMES_HOME", str(home_a))  # Startprofil des Prozesses

    assert fts.default_db_path() == home_a / "state" / "nexus-fts.db"
    assert fts.default_db_path(hermes_home=str(home_b)) == \
        home_b / "state" / "nexus-fts.db"
    assert fts.default_db_path(hermes_home=str(home_a)) != \
        fts.default_db_path(hermes_home=str(home_b))

    # Auch der Wirts-Kontext (Hermes-Profilwechsel) gewinnt gegen den
    # prozessweiten Startwert, wenn kein explizites Home mitgegeben ist.
    fake_host = types.SimpleNamespace(get_hermes_home=lambda: home_b)
    monkeypatch.setitem(__import__("sys").modules, "hermes_constants", fake_host)
    assert fts.default_db_path() == home_b / "state" / "nexus-fts.db"


def test_two_profiles_interleaving_writes_keep_separate_paths_collections_queues(
        tmp_path, monkeypatch):
    home_a = tmp_path / "profiles" / "alpha"
    home_b = tmp_path / "profiles" / "beta"
    monkeypatch.setenv("HERMES_HOME", str(home_a))  # Startprofil bleibt alpha

    path_a = fts.default_db_path(hermes_home=str(home_a))
    path_b = fts.default_db_path(hermes_home=str(home_b))
    assert path_a != path_b
    assert path_a == home_a / "state" / "nexus-fts.db"
    assert path_b == home_b / "state" / "nexus-fts.db"

    fake_a = _FakeQdrant([])
    fake_b = _FakeQdrant([])

    # Abwechselnd: erst Profil A, dann B, dann wieder A, dann wieder B.
    assert fts.ensure_index(fake_a, "coll-a", hermes_home=str(home_a)) is None
    item_a1 = _payload("a1", "Profil Alpha Kessel Nordlicht")
    fake_a.records.append({"id": "a1", "payload": item_a1})
    fts.mark_dirty("coll-a", payload=item_a1, hermes_home=str(home_a))

    assert fts.ensure_index(fake_b, "coll-b", hermes_home=str(home_b)) is None
    item_b1 = _payload("b1", "Profil Beta Waermepumpe Vitocal")
    fake_b.records.append({"id": "b1", "payload": item_b1})
    fts.mark_dirty("coll-b", payload=item_b1, hermes_home=str(home_b))

    item_a2 = _payload("a2", "Profil Alpha Nachschlag Buderus")
    fake_a.records.append({"id": "a2", "payload": item_a2})
    fts.mark_dirty("coll-a", payload=item_a2, hermes_home=str(home_a))

    item_b2 = _payload("b2", "Profil Beta Nachschlag Speicher")
    fake_b.records.append({"id": "b2", "payload": item_b2})
    fts.mark_dirty("coll-b", payload=item_b2, hermes_home=str(home_b))

    # Schon vor dem Worker-Takt: getrennte Zustaende, und jeder Eintrag traegt
    # Profil und Sammlung seines Absenders.
    state_a = fts._state_for(path_a, "coll-a", str(home_a))
    state_b = fts._state_for(path_b, "coll-b", str(home_b))
    assert state_a is not state_b
    assert state_a["profile"] == fts._profile_key(str(home_a))
    assert state_b["profile"] == fts._profile_key(str(home_b))
    assert [i["id"] for i in state_a["queue"]] == ["a1", "a2"]
    assert {i["collection"] for i in state_a["queue"]} == {"coll-a"}
    assert {i["profile"] for i in state_a["queue"]} == {state_a["profile"]}
    assert [i["id"] for i in state_b["queue"]] == ["b1", "b2"]
    assert {i["collection"] for i in state_b["queue"]} == {"coll-b"}
    assert {i["profile"] for i in state_b["queue"]} == {state_b["profile"]}

    t0 = time.monotonic()
    fts._tick_for_test(now=t0)
    fts._tick_for_test(now=t0 + 2.01)

    assert path_a.exists() and path_b.exists()
    idx_a = fts.KeywordIndex(path_a, "coll-a", hermes_home=str(home_a))
    idx_b = fts.KeywordIndex(path_b, "coll-b", hermes_home=str(home_b))
    assert idx_a.meta()["collection"] == "coll-a"
    assert idx_b.meta()["collection"] == "coll-b"
    assert idx_a.meta()["points"] == "2"
    assert idx_b.meta()["points"] == "2"
    assert idx_a.is_current(2)
    assert idx_b.is_current(2)

    hits_a = idx_a.search("Kessel Nordlicht")
    assert [pid for pid, _ in hits_a] == ["a1"]
    assert idx_a.search("Waermepumpe Vitocal") == []
    hits_b = idx_b.search("Waermepumpe Vitocal")
    assert [pid for pid, _ in hits_b] == ["b1"]
    assert idx_b.search("Kessel Nordlicht") == []

    # Eine fremde Profil-Sicht auf dieselbe Datei liest keine Treffer.
    assert fts.KeywordIndex(path_a, "coll-a",
                            hermes_home=str(home_b)).search("Kessel") == []


def test_queued_write_keeps_submitting_collection_when_other_collection_selected(
        tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "alpha"
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = fts.default_db_path(hermes_home=str(home))

    fts.build_index(
        [{"id": "alt", "payload": {"content": "Basis Bestand Kessel"}}],
        path, "coll-a", hermes_home=str(home),
    )
    fake_a = _FakeQdrant([
        {"id": "alt", "payload": {"content": "Basis Bestand Kessel"}},
        {"id": "neu", "payload": {"content": "Frischer Eintrag Alpha"}},
    ])
    fts.ensure_index(fake_a, "coll-a", hermes_home=str(home))
    fts.mark_dirty("coll-a", payload=_payload("neu", "Frischer Eintrag Alpha"),
                   hermes_home=str(home))

    # Eine andere Sammlung wird am selben Profilpfad ausgewaehlt, bevor der
    # Worker den Eintrag fuer coll-a abholt.
    fts.ensure_index(_FakeQdrant([]), "coll-b", path=path,
                     hermes_home=str(home))

    fts._tick_for_test(now=time.monotonic())

    idx_a = fts.KeywordIndex(path, "coll-a", hermes_home=str(home))
    hits = idx_a.search("Alpha")
    assert [pid for pid, _ in hits] == ["neu"]
    assert idx_a.meta()["points"] == "2"
    assert idx_a.meta()["collection"] == "coll-a"


def test_remove_points_invalidates_index_and_removes_queued_write(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "alpha"
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = fts.default_db_path(hermes_home=str(home))
    points = [
        {"id": "p1", "payload": {"content": "Vergessenes Kessel Geheimnis"}},
        {"id": "p2", "payload": {"content": "Bleibt im Bestand Waermepumpe"}},
    ]
    fts.build_index(points, path, "coll-a", expected=2,
                    hermes_home=str(home))
    # Ein noch wartender Schreibvorgang fuer denselben Punkt darf ihn nach dem
    # Loeschen nicht wieder in den Index tragen.
    fts.mark_dirty("coll-a", payload=_payload("p1", "Vergessenes Kessel Geheimnis"),
                   hermes_home=str(home))
    state = fts._state_for(path, "coll-a", str(home))
    assert len(state["queue"]) == 1

    removed = fts.remove_points(["p1"], collection="coll-a",
                                hermes_home=str(home))
    assert removed == 1
    assert state["dirty"] is True
    assert list(state["queue"]) == []

    index = fts.KeywordIndex(path, "coll-a", hermes_home=str(home))
    assert index.search("Kessel Geheimnis") == []
    assert [pid for pid, _ in index.search("Waermepumpe")] == ["p2"]
    assert index.meta()["points"] == "1"
    assert not index.is_current(2)

    # Auch ein Worker-Lauf bringt den geloeschten Punkt nicht zurueck.
    fake = _FakeQdrant([points[1]])
    fts.ensure_index(fake, "coll-a", hermes_home=str(home))
    t0 = time.monotonic()
    fts._tick_for_test(now=t0)
    fts._tick_for_test(now=t0 + 2.01)
    assert index.search("Kessel Geheimnis") == []
    assert [pid for pid, _ in index.search("Waermepumpe")] == ["p2"]


def test_provider_forget_removes_point_from_keyword_index(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "alpha"
    monkeypatch.setenv("HERMES_HOME", str(home))
    spec = importlib.util.spec_from_file_location(
        "nexus_plugin_delete_test",
        os.path.join(os.path.dirname(__file__), "..", "plugins", "memory",
                     "nexus", "__init__.py"),
    )
    plug = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plug)
    ki = plug._keyword_index_mod
    assert ki is not None
    ki._reset_states_for_tests()
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    monkeypatch.delenv("NEXUS_FTS_DB", raising=False)
    path = ki.default_db_path(hermes_home=str(home))
    points = [
        {"id": "p1", "payload": {"content": "Vergessenes Kessel Geheimnis"}},
        {"id": "p2", "payload": {"content": "Bleibt im Bestand Waermepumpe"}},
    ]
    ki.build_index(points, path, "coll-a", expected=2,
                   hermes_home=str(home))

    deleted = []

    class FakeQdrant:
        def delete(self, collection_name, points_selector):
            deleted.append((collection_name, points_selector))
            return types.SimpleNamespace(status="completed")

    prov = object.__new__(plug.NexusMemoryProvider)
    prov._qdrant = FakeQdrant()
    prov._collection = "coll-a"
    prov._hermes_home = str(home)

    result = prov._forget("p1")
    try:
        assert result == {"status": "ok", "id": "p1"}
        assert len(deleted) == 1 and deleted[0][0] == "coll-a"
        index = ki.KeywordIndex(path, "coll-a", hermes_home=str(home))
        assert index.search("Kessel Geheimnis") == []
        assert [pid for pid, _ in index.search("Waermepumpe")] == ["p2"]
        state = ki._state_for(path, "coll-a", str(home))
        assert state["dirty"] is True
    finally:
        ki._reset_states_for_tests()


def test_provider_on_memory_write_remove_clears_keyword_index(tmp_path, monkeypatch):
    import uuid

    home = tmp_path / "profiles" / "alpha"
    monkeypatch.setenv("HERMES_HOME", str(home))
    spec = importlib.util.spec_from_file_location(
        "nexus_plugin_remove_test",
        os.path.join(os.path.dirname(__file__), "..", "plugins", "memory",
                     "nexus", "__init__.py"),
    )
    plug = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plug)
    ki = plug._keyword_index_mod
    assert ki is not None
    ki._reset_states_for_tests()
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    monkeypatch.delenv("NEXUS_FTS_DB", raising=False)
    text = "Vergessenes Kessel Geheimnis"
    key = "hermes-builtin:" + plug._fact_dedup_text(text, source="hermes-builtin")
    pid = str(uuid.uuid5(uuid.NAMESPACE_DNS, key))
    path = ki.default_db_path(hermes_home=str(home))
    ki.build_index([
        {"id": pid, "payload": {"content": text}},
        {"id": "p2", "payload": {"content": "Bleibt im Bestand Waermepumpe"}},
    ], path, "coll-a", expected=2, hermes_home=str(home))
    deprecated = []

    class FakeQdrant:
        def set_payload(self, collection_name, payload, points):
            deprecated.append((collection_name, payload, points))

    prov = object.__new__(plug.NexusMemoryProvider)
    prov._qdrant = FakeQdrant()
    prov._collection = "coll-a"
    prov._hermes_home = str(home)
    prov._point_exists = lambda _pid: True
    try:
        prov.on_memory_write("remove", "memory", text, {})
        assert len(deprecated) == 1
        index = ki.KeywordIndex(path, "coll-a", hermes_home=str(home))
        assert index.search("Kessel Geheimnis") == []
        assert [p for p, _ in index.search("Waermepumpe")] == ["p2"]
        assert ki._state_for(path, "coll-a", str(home))["dirty"] is True
    finally:
        ki._reset_states_for_tests()


@pytest.mark.asyncio
async def test_mcp_forget_calls_keyword_index_removal(monkeypatch):
    from nexus_memory import mcp_server as mcp

    calls = []

    class FakeModule:
        @staticmethod
        def remove_points(point_ids, collection="", **kwargs):
            calls.append((list(point_ids), collection, kwargs))

    class FakeClient:
        def delete(self, collection_name, points_selector):
            return types.SimpleNamespace(status="completed")

    monkeypatch.setattr(mcp, "_count_memory_access", lambda **kw: None)
    monkeypatch.setattr(mcp, "_keyword_index_module", lambda: FakeModule)
    store = object.__new__(mcp.MemoryStore)
    store.client = FakeClient()

    assert await store.forget("p1") is True
    assert len(calls) == 1
    assert calls[0][0] == ["p1"]
    assert calls[0][1] == mcp.COLLECTION_NAME
