"""Dubletten-Schutz im Builtin-Spiegel des Hermes-Memory-Providers.

Prueft genau die drei Punkte aus dem Auftrag vom 21.12.2026:

1. ``add``/``replace`` schreiben mit fester Kennung (``uuid5`` aus
   ``hermes-builtin:`` + normalisiertem Text). ``replace`` ueberschreibt den
   Punkt, der aus ``metadata.previous_content``/``metadata.old_text`` folgt;
   unveraenderter Text loest keinen Schreibvorgang aus.
2. ``remove`` markiert den passenden Spiegel-Punkt als ueberholt
   (``lifecycle_status="deprecated"``, ``superseded_at``, ``valid_to``,
   ``supersede_reason``) statt ihn zu loeschen.
3. ``_fact_dedup_text`` entfernt Backticks und einfache Markdown-Zeichen,
   damit `` `echo hi` `` und ``echo hi`` denselben Schluessel ergeben.

Kein echter Qdrant, kein Embedder, kein Netzwerk: das Plugin wird per
``importlib`` von seinem Dateipfad geladen, der Client ist eine Attrappe.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROOT = str(_REPO_ROOT)
_SRC = str(_REPO_ROOT / "src")

# nexus_memory.* (src) und nexus.write_gate (Repo-Wurzel) importierbar machen.
for _path in (_SRC, _ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

_PLUGIN_PATH = _REPO_ROOT / "plugins" / "memory" / "nexus" / "__init__.py"
_spec = importlib.util.spec_from_file_location(
    "nexus_hermes_plugin_write_dedup", str(_PLUGIN_PATH)
)
assert _spec is not None, f"Could not load {_PLUGIN_PATH}"
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

NexusMemoryProvider = plugin.NexusMemoryProvider


# ── Attrappen ───────────────────────────────────────────────────────────────


class _FakeQdrant:
    """Qdrant-Attrappe mit genau den drei benutzten Wegen."""

    def __init__(self) -> None:
        self.points: dict[str, dict] = {}
        self.upserts: list[list[str]] = []
        self.set_payloads: list[dict] = []

    def retrieve(self, collection_name=None, ids=None, with_payload=True,
                 with_vectors=False, **kwargs):
        return [
            SimpleNamespace(id=pid, payload=dict(self.points[pid]["payload"]))
            for pid in (ids or [])
            if str(pid) in self.points
        ]

    def upsert(self, collection_name=None, points=None, **kwargs):
        self.upserts.append([str(p.id) for p in (points or [])])
        for point in points or []:
            self.points[str(point.id)] = {
                "payload": dict(getattr(point, "payload", None) or {}),
                "vector": getattr(point, "vector", None),
            }

    def set_payload(self, collection_name=None, payload=None, points=None, **kwargs):
        self.set_payloads.append({
            "points": [str(pid) for pid in (points or [])],
            "payload": dict(payload or {}),
        })
        for pid in points or []:
            if str(pid) in self.points:
                self.points[str(pid)]["payload"].update(payload or {})

    def scroll(self, collection_name=None, scroll_filter=None, limit=10,
               offset=None, with_payload=True, with_vectors=False, **kwargs):
        def _match(cond, payload):
            val = (payload or {}).get(getattr(cond, "key", ""))
            match = getattr(cond, "match", None)
            if match is not None and hasattr(match, "value"):
                return val == match.value
            if match is not None and hasattr(match, "any"):
                return val in (match.any or [])
            return False

        def _ok(payload):
            flt = scroll_filter
            if flt is None:
                return True
            if not all(_match(c, payload) for c in (getattr(flt, "must", None) or [])):
                return False
            if any(_match(c, payload) for c in (getattr(flt, "must_not", None) or [])):
                return False
            should = getattr(flt, "should", None) or []
            return not should or any(_match(c, payload) for c in should)

        ids = [pid for pid, entry in self.points.items()
               if _ok(entry["payload"])][:limit]
        return [
            SimpleNamespace(id=pid, payload=dict(self.points[pid]["payload"]))
            for pid in ids
        ], None


def _provider(qdrant: _FakeQdrant) -> NexusMemoryProvider:
    """Provider ohne ``__init__`` (der wuerde Embedder-Dienst/Qdrant pruefen)."""
    p = NexusMemoryProvider.__new__(NexusMemoryProvider)
    p._session_id = "sess-write-dedup"
    p._hermes_home = ""
    p._collection = "test-collection"
    p.vector_name = None
    p._qdrant = qdrant
    p._embedder = SimpleNamespace(
        embed=lambda text, is_query=False: [0.1, 0.2, 0.3, 0.4]
    )
    p._bump_agent_stats = lambda **kwargs: None
    return p


def _builtin_id(text: str) -> str:
    key = "hermes-builtin:" + plugin._fact_dedup_text(text, source="hermes-builtin")
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, key))


@pytest.fixture
def movements(monkeypatch):
    """Bewegungsprotokoll und Stichwortindex abfangen (keine Dateien)."""
    recorded: list = []
    monkeypatch.setattr(plugin, "_log_movement", lambda *a, **k: recorded.append((a, k)))
    monkeypatch.setattr(plugin, "_index_written_point", lambda *a, **k: None)
    return recorded


@pytest.fixture
def qdrant():
    return _FakeQdrant()


@pytest.fixture
def provider(qdrant, movements):
    return _provider(qdrant)


# ── (a) add: feste Kennung, zweiter Aufruf schreibt nicht ───────────────────


class TestAddFixedIdentity:
    def test_add_twice_same_text_creates_one_point_and_second_writes_nothing(
        self, provider, qdrant, movements
    ):
        provider.on_memory_write("add", "memory", "echo hi")

        assert len(qdrant.points) == 1
        assert len(qdrant.upserts) == 1
        assert len(movements) == 1
        assert _builtin_id("echo hi") in qdrant.points

        provider.on_memory_write("add", "memory", "echo hi")

        assert len(qdrant.points) == 1
        assert len(qdrant.upserts) == 1
        assert len(movements) == 1

    def test_add_with_markdown_variant_hits_same_point(
        self, provider, qdrant, movements
    ):
        provider.on_memory_write("add", "memory", "echo hi")
        provider.on_memory_write("add", "memory", "`echo hi`")

        assert len(qdrant.points) == 1
        assert len(qdrant.upserts) == 1
        assert len(movements) == 1


# ── (b) replace: gleicher Punkt, neuer Inhalt ───────────────────────────────


class TestReplaceOverwritesExistingPoint:
    @pytest.mark.parametrize("meta_key", ["previous_content", "old_text"])
    def test_replace_updates_same_point_id_and_point_count(
        self, provider, qdrant, movements, meta_key
    ):
        provider.on_memory_write("add", "memory", "Alter Text")
        old_id = next(iter(qdrant.points))
        assert len(qdrant.points) == 1

        provider.on_memory_write(
            "replace", "memory", "Neuer Text",
            {meta_key: "Alter Text"},
        )

        assert list(qdrant.points) == [old_id]
        assert len(qdrant.points) == 1
        assert qdrant.points[old_id]["payload"]["content"] == "Neuer Text"
        assert len(qdrant.upserts) == 2
        assert len(movements) == 2

    def test_replace_unchanged_text_does_not_write(
        self, provider, qdrant, movements
    ):
        provider.on_memory_write("add", "memory", "echo hi")
        pid = next(iter(qdrant.points))

        provider.on_memory_write(
            "replace", "memory", "  ECHO   hi. ",
            {"previous_content": "echo hi", "old_text": "echo hi"},
        )

        assert len(qdrant.points) == 1
        assert pid in qdrant.points
        assert len(qdrant.upserts) == 1
        assert len(movements) == 1
        assert len(qdrant.set_payloads) == 0

    def test_replace_without_old_point_falls_back_to_fixed_new_key(
        self, provider, qdrant, movements
    ):
        """Altbestand mit Zufalls-ID: alter Punkt nicht auffindbar."""
        provider.on_memory_write(
            "replace", "memory", "Neuer Text",
            {"previous_content": "Alter Text"},
        )

        assert list(qdrant.points) == [_builtin_id("Neuer Text")]
        assert qdrant.points[_builtin_id("Neuer Text")]["payload"]["content"] == "Neuer Text"


# ── (c) remove: ueberholt markieren, nicht loeschen ─────────────────────────


class TestRemoveMarksDeprecated:
    @pytest.mark.parametrize(
        "content, metadata",
        [
            ("", {"previous_content": "echo hi"}),
            ("", {"old_text": "echo hi"}),
            ("echo hi", {}),
        ],
    )
    def test_remove_sets_deprecated_payload_and_keeps_point(
        self, provider, qdrant, movements, content, metadata
    ):
        provider.on_memory_write("add", "memory", "echo hi")
        pid = next(iter(qdrant.points))

        provider.on_memory_write("remove", "memory", content, metadata)

        assert pid in qdrant.points
        assert len(qdrant.points) == 1
        payload = qdrant.points[pid]["payload"]
        assert payload["lifecycle_status"] == "deprecated"
        assert payload["supersede_reason"] == "hermes-builtin remove"
        assert payload["superseded_at"]
        assert payload["valid_to"]
        assert "superseded_by" not in payload
        assert payload["content"] == "echo hi"
        assert len(qdrant.set_payloads) == 1

    def test_remove_unknown_point_only_logs_and_does_not_raise(
        self, provider, qdrant, movements
    ):
        provider.on_memory_write(
            "remove", "memory", "", {"previous_content": "gibt es nicht"}
        )

        assert qdrant.points == {}
        assert qdrant.set_payloads == []

    @pytest.mark.parametrize("meta_key", ["previous_content", "old_text"])
    def test_remove_after_replace_finds_point_by_old_key(
        self, provider, qdrant, movements, meta_key
    ):
        """replace haelt die alte Kennung, remove kommt mit dem neuen Text."""
        provider.on_memory_write("add", "memory", "Alter Text")
        old_id = next(iter(qdrant.points))

        provider.on_memory_write(
            "replace", "memory", "Neuer Text",
            {meta_key: "Alter Text"},
        )
        assert list(qdrant.points) == [old_id]

        provider.on_memory_write(
            "remove", "memory", "", {"old_text": "Neuer Text"},
        )

        assert list(qdrant.points) == [old_id]
        assert len(qdrant.points) == 1
        payload = qdrant.points[old_id]["payload"]
        assert payload["lifecycle_status"] == "deprecated"
        assert payload["supersede_reason"] == "hermes-builtin remove"
        assert payload["superseded_at"]
        assert payload["valid_to"]
        assert "superseded_by" not in payload
        assert payload["content"] == "Neuer Text"
        assert len(qdrant.set_payloads) == 1
        assert len(qdrant.upserts) == 2

        # Ein zweites remove findet den ueberholten Punkt nicht mehr.
        provider.on_memory_write(
            "remove", "memory", "", {"old_text": "Neuer Text"},
        )
        assert len(qdrant.set_payloads) == 1


# ── (d) _fact_dedup_text ────────────────────────────────────────────────────


class TestFactDedupText:
    def test_backticks_and_markdown_do_not_change_key(self):
        a = plugin._fact_dedup_text("`echo hi`", source="hermes-builtin")
        b = plugin._fact_dedup_text("echo hi", source="hermes-builtin")
        assert a == b

        assert plugin._fact_dedup_text("foo_bar") != plugin._fact_dedup_text("foobar")

    def test_different_content_stays_different(self):
        assert plugin._fact_dedup_text("echo hi") != plugin._fact_dedup_text("echo bye")

    def test_whitespace_case_and_edge_punctuation_still_normalized(self):
        assert plugin._fact_dedup_text("  ECHO   hi. ") == plugin._fact_dedup_text("echo hi")


# ── (e) add eines geaenderten Textes ohne replace-Metadaten ─────────────────


class TestAddChangedTextWithoutReplaceMetadata:
    def test_new_fixed_point_and_no_error(self, provider, qdrant, movements):
        provider.on_memory_write("add", "memory", "Text A")
        provider.on_memory_write("add", "memory", "Text B")

        assert len(qdrant.points) == 2
        assert _builtin_id("Text A") in qdrant.points
        assert _builtin_id("Text B") in qdrant.points
        assert qdrant.points[_builtin_id("Text B")]["payload"]["content"] == "Text B"
        # Wiederholung von B legt keinen dritten Punkt an.
        provider.on_memory_write("add", "memory", "Text B")
        assert len(qdrant.points) == 2
        assert len(qdrant.upserts) == 2
