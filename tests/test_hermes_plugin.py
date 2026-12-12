"""Pytest tests for the Nexus Memory Hermes Plugin (MemoryProvider).

Tests the NexusMemoryProvider class from plugins/memory/nexus/__init__.py,
which speaks directly to Qdrant via qdrant_client and uses the shared
EmbeddingProvider from nexus_memory.embeddings.

The plugin lives at plugins/memory/nexus/ (package name: 'nexus'), but the
repo root also contains a top-level 'nexus' package.  To avoid import
ambiguity we load the plugin module point-blank with importlib.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path setup — must happen before any Nexus imports
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC = str(_REPO_ROOT / "src")

# Make nexus_memory.* importable (needed by the plugin's internal imports)
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

# Load the Hermes plugin module directly from its file path so we don't
# collide with the top-level ``nexus`` package at the repo root.
_PLUGIN_PATH = _REPO_ROOT / "plugins" / "memory" / "nexus" / "__init__.py"
_spec = importlib.util.spec_from_file_location(
    "nexus_hermes_plugin", str(_PLUGIN_PATH)
)
assert _spec is not None, f"Could not create module spec for {_PLUGIN_PATH}"
nexus_plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nexus_plugin)

NexusMemoryProvider = nexus_plugin.NexusMemoryProvider
_Embedder = nexus_plugin._Embedder
_QD_HOST = nexus_plugin._HOST
_QD_PORT = nexus_plugin._PORT
_COLLECTION = nexus_plugin._COLLECTION


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def provider():
    """Return a fresh, un-initialised NexusMemoryProvider instance."""
    return NexusMemoryProvider()


@pytest.fixture(autouse=True)
def _host_embedder_opted_in(monkeypatch):
    """Diese Datei prueft den Plugin-Kern mit einem Wirt, der SELBST einbettet.

    Seit 15.10.2026 laedt der Wirt auf Apple Silicon kein Modell mehr: dort
    waehlt die Bibliothek "mps", und PyTorch-MPS riss den ganzen Prozess mit
    (neun harte Abbrueche in fuenf Tagen). Der Wirt wird hier deshalb
    ausdruecklich erlaubt — so prueft dieselbe Datei auf jeder Maschine
    denselben Kern. Die Plattform-Regel selbst deckt
    ``test_embed_host_never_loads_model.py`` ab.

    Der entfernte Einbetter gehoert NICHT dazu: exportiert die Shell eine
    ``NEXUS_EMBED_SERVICE_URL`` (auf diesem Rechner der Dienst auf der K16),
    nimmt das Plugin den Dienstpfad und scheitert dort ohne Agentenschluessel —
    sechs Tests wurden rot, ohne dass am Code etwas kaputt war (12.12.2026).
    """
    monkeypatch.setenv("NEXUS_EMBED_IN_HOST", "1")
    monkeypatch.delenv("NEXUS_EMBED_SERVICE_URL", raising=False)
    monkeypatch.delenv("NEXUS_SERVICE_AUTH_KEY", raising=False)


@pytest.fixture
def tmp_hermes_home():
    """Temp hermes_home with a THROWAWAY collection name.

    Writes ``nexus/config.json`` pointing at a per-run collection so these
    integration tests never touch the developer's/production collection
    (previously they inherited ``NEXUS_COLLECTION`` and poked whatever live
    collection that pointed at — including a non-empty LEGACY one, which
    Regel B rightly refuses).
    """
    tmp = tempfile.mkdtemp(prefix="test-nexus-")
    coll = f"test-plugin-{uuid.uuid4().hex[:12]}"
    os.makedirs(os.path.join(tmp, "nexus"), exist_ok=True)
    with open(os.path.join(tmp, "nexus", "config.json"), "w", encoding="utf-8") as f:
        json.dump({"collection_name": coll}, f)
    yield tmp
    # Drop the throwaway collection so the test host stays clean.
    try:
        from qdrant_client import QdrantClient as _QC
        _QC(host=nexus_plugin._HOST, port=nexus_plugin._PORT).delete_collection(coll)
    except Exception:
        pass
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture
def initialized_provider(tmp_hermes_home):
    """Return a fully initialised provider (connected to real Qdrant)."""
    import socket
    try:
        with socket.create_connection((nexus_plugin._HOST, nexus_plugin._PORT), timeout=0.5):
            pass
    except OSError:
        pytest.skip("requires a live Qdrant on localhost:6333")
    p = NexusMemoryProvider()
    p.initialize("test-session", hermes_home=tmp_hermes_home)
    yield p
    # Shut down cleanly
    try:
        p.shutdown()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestProviderBasics:
    """Tests that don't require initialisation."""

    def test_provider_name(self, provider):
        """Provider name must be 'nexus'."""
        assert provider.name == "nexus"

    def test_is_available(self, provider):
        """is_available returns True when Qdrant is up and nexus_memory is importable."""
        import socket
        try:
            with socket.create_connection((nexus_plugin._HOST, nexus_plugin._PORT), timeout=0.5):
                pass
        except OSError:
            pytest.skip("requires a live Qdrant on localhost:6333")
        assert provider.is_available() is True

    def test_tool_schemas(self, provider):
        """get_tool_schemas returns all expected tools."""
        schemas = provider.get_tool_schemas()
        assert len(schemas) == 12  # recall, remember, forget, guardrail_check, guardrail_override + 4 KG + 2 cost routing + 1 SICA
        names = {s["name"] for s in schemas}
        assert names == {"nexus_recall", "nexus_remember", "nexus_forget",
                        "nexus_guardrail_check", "nexus_guardrail_override",
                        "nexus_graph_traverse", "nexus_find_entities",
                        "nexus_get_subgraph", "nexus_get_related",
                        "nexus_cost_routing_stats", "nexus_cost_routing_explain",
                        "nexus_sica_run"}

    def test_config_schema(self, provider):
        """get_config_schema returns qdrant_url and collection_name."""
        schema = provider.get_config_schema()
        assert len(schema) == 2
        keys = {item["key"] for item in schema}
        assert keys == {"qdrant_url", "collection_name"}

    def test_system_prompt_block(self, provider):
        """system_prompt_block returns a non-empty string mentioning Nexus Memory."""
        block = provider.system_prompt_block()
        assert isinstance(block, str)
        assert len(block) > 0
        assert "Nexus Memory" in block


class TestEmbedder:
    """Tests for the internal _Embedder class."""

    def test_embedder_init(self):
        """_Embedder initialises and reports dim > 0."""
        embedder = _Embedder()
        assert embedder.dim > 0

    def test_embedder_embed(self):
        """_Embedder.embed('test') returns a list of floats with len == dim."""
        embedder = _Embedder()
        dim = embedder.dim
        vector = embedder.embed("test")
        assert isinstance(vector, list)
        assert len(vector) == dim
        assert all(isinstance(v, float) for v in vector)


class TestProviderInitialized:
    """Tests that require a fully initialised provider."""

    def test_initialize(self, tmp_hermes_home):
        """initialize() does not crash and sets up internals."""
        import socket
        try:
            with socket.create_connection((nexus_plugin._HOST, nexus_plugin._PORT), timeout=0.5):
                pass
        except OSError:
            pytest.skip("requires a live Qdrant on localhost:6333")
        p = NexusMemoryProvider()
        p.initialize("test-session-init", hermes_home=tmp_hermes_home)
        assert p._session_id == "test-session-init"
        assert p._qdrant is not None
        assert p._embedder is not None
        p.shutdown()

    def test_handle_tool_call_recall(self, initialized_provider):
        """nexus_recall returns valid JSON (even if empty results)."""
        result_json = initialized_provider.handle_tool_call(
            "nexus_recall", {"query": "test recall query", "limit": 3}
        )
        result = json.loads(result_json)
        # Should be a list (or empty list)
        assert isinstance(result, list)

    def test_graph_boost_returns_list(self, initialized_provider):
        """_graph_boost returns a list (may be empty if no graph edges exist)."""
        # Create a memory first so there's at least one point
        remember_json = initialized_provider.handle_tool_call(
            "nexus_remember",
            {"text": "graph boost test memory", "category": "temp"},
        )
        created = json.loads(remember_json)
        assert created.get("status") == "ok"

        # Run a vector search to get points, then boost
        vector = initialized_provider._embedder.embed("graph boost test")
        # Regel B: a query on a named-vector collection must pass `using`.
        pts = initialized_provider._qdrant.query_points(
            collection_name=initialized_provider._collection,
            query=vector, limit=3,
            using=initialized_provider.vector_name,
        ).points
        boosted = initialized_provider._graph_boost(pts, max_boost=3)
        assert isinstance(boosted, list)

        # Clean up
        if created.get("id"):
            initialized_provider.handle_tool_call(
                "nexus_forget", {"memory_id": created["id"]}
            )

    def test_recall_includes_graph_results(self, initialized_provider):
        """nexus_recall results may include graph-boosted entries (category='graph')."""
        result_json = initialized_provider.handle_tool_call(
            "nexus_recall", {"query": "Wallbox ABL eMH3", "limit": 10}
        )
        result = json.loads(result_json)
        assert isinstance(result, list)
        # Graph entries have category="graph" and source="graph-boost"
        graph_entries = [r for r in result if r.get("category") == "graph"]
        for ge in graph_entries:
            assert ge.get("source") == "graph-boost"
            assert ge.get("score") == 0.0
            assert isinstance(ge.get("text"), str)
            assert ge["text"].startswith("[graph:")

    def test_handle_tool_call_remember(self, initialized_provider):
        """nexus_remember returns JSON with 'id' and 'status': 'ok'."""
        result_json = initialized_provider.handle_tool_call(
            "nexus_remember",
            {"text": "test memory from pytest", "category": "temp"},
        )
        result = json.loads(result_json)
        assert result.get("status") == "ok"
        assert "id" in result
        assert result.get("category") == "temp"

    def test_handle_tool_call_forget(self, initialized_provider):
        """nexus_forget deletes a memory that was just created."""
        # First, create a memory
        remember_json = initialized_provider.handle_tool_call(
            "nexus_remember",
            {"text": "ephemeral test memory to be deleted", "category": "temp"},
        )
        created = json.loads(remember_json)
        assert created.get("status") == "ok"
        memory_id = created["id"]

        # Now delete it
        forget_json = initialized_provider.handle_tool_call(
            "nexus_forget", {"memory_id": memory_id}
        )
        result = json.loads(forget_json)
        assert result.get("status") == "ok"
        assert result.get("id") == memory_id

    def test_handle_unknown_tool(self, initialized_provider):
        """Calling an unknown tool returns JSON with an 'error' key."""
        result_json = initialized_provider.handle_tool_call("unknown_tool", {})
        result = json.loads(result_json)
        assert "error" in result
        assert "Unknown tool" in result["error"]

    def test_save_config(self, tmp_hermes_home):
        """save_config writes a nexus/config.json file."""
        p = NexusMemoryProvider()
        p.save_config(
            {"qdrant_url": "http://localhost:6333", "collection_name": "nexus"},
            tmp_hermes_home,
        )
        config_path = Path(tmp_hermes_home) / "nexus" / "config.json"
        assert config_path.is_file()

        with open(config_path, encoding="utf-8") as f:
            data = json.load(f)
        assert data["qdrant_url"] == "http://localhost:6333"
        assert data["collection_name"] == "nexus"
