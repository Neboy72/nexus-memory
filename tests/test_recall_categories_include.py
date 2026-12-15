"""``nexus_recall(categories=...)`` is an INCLUDE filter ("only these").

Regression test: before the fix the plugin passed ``categories`` into the
``exclude`` parameter, so ``categories=["fact"]`` dropped facts and kept
everything else. The exclusion path used by the auto-recall prefetch must keep
working unchanged.
"""
from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

_PLUGIN_PATH = _REPO_ROOT / "plugins" / "memory" / "nexus" / "__init__.py"
_spec = importlib.util.spec_from_file_location(
    "nexus_hermes_plugin_categories", str(_PLUGIN_PATH))
nexus_plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nexus_plugin)

NexusMemoryProvider = nexus_plugin.NexusMemoryProvider


class _FakePoint:
    def __init__(self, point_id: str, payload: dict, score: float = 0.9):
        self.id = point_id
        self.payload = payload
        self.score = score


def _provider(points):
    prov = NexusMemoryProvider.__new__(NexusMemoryProvider)
    prov._collection = "c"
    prov._rerank_cfg = {"enabled": False}
    prov._rerank_lock = threading.Lock()
    prov._skill_graph = None
    prov._skill_graph_lock = threading.Lock()
    prov._prefetch_result = ""
    prov._prefetch_lock = threading.Lock()
    prov._scope_centroids = None
    prov._embedder = SimpleNamespace(dim=1024, embed=lambda t, is_query=True: [0.0] * 2)
    client = MagicMock()
    client.query_points.return_value = SimpleNamespace(points=points)
    prov._qdrant = client
    return prov


def test_categories_fact_includes_fact_and_rejects_session():
    fact = {"id": "f", "category": "fact", "content": "Ein Fakt"}
    session = {"id": "s", "category": "session", "content": "Sitzung"}
    assert nexus_plugin._recall_rule_passes(fact, 0.9, None, None,
                                            categories=["fact"]) is True
    assert nexus_plugin._recall_rule_passes(session, 0.9, None, None,
                                            categories=["fact"]) is False


def test_recall_tool_returns_only_requested_category():
    pts = [
        _FakePoint("f", {"id": "f", "category": "fact", "content": "Ein Fakt"}),
        _FakePoint("s", {"id": "s", "category": "session", "content": "Sitzung"}),
    ]
    out = _provider(pts)._recall("frage", limit=5, categories=["fact"])
    assert [r["id"] for r in out] == ["f"]


def test_exclude_path_still_rejects_excluded_category():
    fact = {"id": "f", "category": "fact", "content": "Ein Fakt"}
    session = {"id": "s", "category": "session", "content": "Sitzung"}
    assert nexus_plugin._recall_rule_passes(fact, 0.9, ["session"], None) is True
    assert nexus_plugin._recall_rule_passes(session, 0.9, ["session"], None) is False


def test_recall_tool_normalizes_uppercase_and_comma_categories():
    pts = [
        _FakePoint("f", {"id": "f", "category": "fact", "content": "Ein Fakt"}),
        _FakePoint("r", {"id": "r", "category": "rule", "content": "Eine Regel"}),
        _FakePoint("s", {"id": "s", "category": "session", "content": "Sitzung"}),
    ]
    upper = _provider(pts)._recall("frage", limit=5, categories=["FACT"])
    assert [r["id"] for r in upper] == ["f"]
    comma = _provider(pts)._recall("frage", limit=5, categories="fact, rule")
    assert [r["id"] for r in comma] == ["f", "r"]


def test_recall_tool_unknown_category_is_an_error_not_silent_empty():
    import json

    pts = [_FakePoint("f", {"id": "f", "category": "fact", "content": "x"})]
    aus = _provider(pts).handle_tool_call(
        "nexus_recall", {"query": "x", "categories": ["fakt"]})
    daten = json.loads(aus)
    assert "error" in daten
    assert "unbekannte Kategorie" in daten["error"]
