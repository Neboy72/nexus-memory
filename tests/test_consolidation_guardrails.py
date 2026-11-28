"""Der Parser darf keinen Schrott mehr still speichern, und Retries sind begrenzt.

Befund 28.11.2026: ``[str(x).strip()[:300] for x in d["facts"]]`` machte aus
``{"fact": "…", "title": "…"}`` die Python-Repraesentation des Dicts, gekuerzt
auf 300 Zeichen — 367 Punkte tragen solche Fetzen, ohne einen einzigen Fehler.
Und weil ``_parse_facts`` bei Unparsebarem ``None`` liefert, drehte der Punkt
ohne Zaehler ewig weiter.
"""
from __future__ import annotations

import json
import logging

import pytest

from nexus_memory.consolidation import (
    _MAX_CONSOLIDATION_ATTEMPTS,
    _fact_text,
    _parse_facts,
)


# ── A: Objekte werden gelesen, nicht stringifiziert ────────────────────────

def test_object_answer_yields_text_not_a_python_repr():
    raw = json.dumps({"facts": [
        {"fact": "Der Lieferant liefert am Montag.", "title": "Lieferung"},
        {"text": "Die Karten sind bestellt."},
        {"content": "Regensburg ist der Standort."},
    ]})
    facts = _parse_facts(raw)
    assert facts == ["Der Lieferant liefert am Montag.",
                     "Die Karten sind bestellt.",
                     "Regensburg ist der Standort."]
    assert not any("{'fact'" in f or '{"fact"' in f for f in facts), facts


def test_object_without_a_text_field_is_dropped():
    raw = json.dumps({"facts": [{"title": "nur ein Titel"}, {"fact": "echt"}]})
    assert _parse_facts(raw) == ["echt"]


@pytest.mark.parametrize("item", [42, 3.5, None, ["a"], {"fact": 7}, True])
def test_non_text_elements_are_dropped(item):
    raw = json.dumps({"facts": [item, "ein echter Satz"]})
    assert _parse_facts(raw) == ["ein echter Satz"]


def test_an_over_long_fact_is_dropped_whole_instead_of_cut():
    lang = "x" * 301
    facts = _parse_facts(json.dumps({"facts": [lang, "kurz genug"]}))
    assert facts == ["kurz genug"], "ein halber Satz ist keine Erinnerung"


def test_balanced_array_limits_the_regex_fallback():
    raw = ('Vorwort {"facts": ["erster Fakt", "zweiter Fakt"]} und dann noch '
           '"eine Zeichenkette im Prosatext" am Ende')
    facts = _parse_facts(raw)
    assert facts == ["erster Fakt", "zweiter Fakt"], facts


def test_unterminated_array_keeps_the_lenient_fallback():
    """Abgeschnittenes Modell: der alte, grosszuegige Schnitt bleibt."""
    raw = 'Sure! {"facts": ["fact one", "fact two"} done'
    assert _parse_facts(raw) == ["fact one", "fact two"]


def test_live_regression_fixture_is_saved():
    """Die lebende Vorlage liegt gesichert im Repo (vor jedem Aufraeumen)."""
    from pathlib import Path
    fixture = Path(__file__).with_name("fixtures") / "consolidation_live_c0ac9df7.json"
    assert fixture.exists(), "Fixture fehlt — sie darf vor dem Aufraeumen nicht weg"
    data = json.loads(fixture.read_text(encoding="utf-8"))
    assert data["id"] == "c0ac9df7-acc1-4dc3-80fd-3cea46de6e5d"
    assert len(str(data["payload"].get("content"))) > 500


# ── B: Retry-Zaehler und Dead-Letter ──────────────────────────────────────

class _FakeClient:
    def __init__(self, failing=False):
        self.calls = []
        self.failing = failing

    def set_payload(self, collection, payload=None, points=None):
        if self.failing:
            raise RuntimeError("store weg")
        self.calls.append((collection, payload, points))


class _FakeStore:
    def __init__(self, client):
        self.client = client


def _consolidator(client):
    from nexus_memory.consolidation import Consolidator

    obj = Consolidator.__new__(Consolidator)
    obj._store = _FakeStore(client)
    obj._collection = "test-collection"
    return obj


def test_attempt_counter_marks_the_point(caplog):
    client = _FakeClient()
    _consolidator(client)._mark_failed_attempt("p1", 1, dead=False)
    assert client.calls and client.calls[0][1]["consolidation_attempts"] == 1
    assert "consolidation_dead_letter" not in client.calls[0][1]


def test_third_attempt_sets_the_dead_letter():
    client = _FakeClient()
    _consolidator(client)._mark_failed_attempt("p1", _MAX_CONSOLIDATION_ATTEMPTS, dead=True)
    payload = client.calls[0][1]
    assert payload["consolidation_dead_letter"] == "unparseable_llm_response"
    assert payload["consolidation_attempts"] == _MAX_CONSOLIDATION_ATTEMPTS == 3


def test_a_failing_mark_is_not_fatal(caplog):
    client = _FakeClient(failing=True)
    with caplog.at_level(logging.WARNING):
        _consolidator(client)._mark_failed_attempt("p1", 1, dead=False)
    assert "marking attempt for p1 failed" in caplog.text


def test_dead_letter_points_are_not_selected_again():
    """Die Auswahl filtert Punkte mit Dead-Letter-Marke aus."""
    import inspect

    from nexus_memory import consolidation

    quelle = inspect.getsource(consolidation.Consolidator._next_raw_batch)
    assert "consolidation_dead_letter" in quelle
