"""Dienste im Agentenregister (10.12.2026).

Ein Dienst ist kein Agent: der Paperless-Import haelt einen eigenen
Schluessel, hat aber keinen Detektor, keinen ``config_dir`` und keine Sitzung.
Er gehoert in die schmale Service-Zeile des Dashboards, nicht auf eine
Agentenkarte, die dauerhaft 0/0 zeigt.

Regression, die diese Tests festnageln: der alte Diensteintrag wurde vom
Aufraeumlauf geloescht (fuer einen Dienst sind zwei der drei
Loeschbedingungen immer wahr), die Neueinschreibung am 08.12. legte daraufhin
einen Eintrag OHNE ``kind`` an — und der Dienst stand wieder als Agent da.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _write_registry(path: Path, agents: list[dict]) -> None:
    path.write_text(json.dumps({"agents": agents}), encoding="utf-8")


def _read_registry(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["agents"]


def _by_harness(agents: list[dict], harness: str) -> dict:
    return next(a for a in agents if a.get("harness") == harness)


# ── Einschreiben ────────────────────────────────────────────────────────

def test_enrolling_a_service_labels_it(isolated_agents_registry):
    """Ein Dienst kommt mit ``kind: service`` und seiner Notiz ins Register."""
    from nexus_memory import service_auth

    service_auth.enroll("paperless-sync", "Paperless Sync")

    entry = _by_harness(_read_registry(isolated_agents_registry), "paperless-sync")
    assert entry["kind"] == "service"
    assert entry["service_note"].strip(), "ohne Notiz ist die Service-Zeile leer"
    assert entry.get("key_hash"), "ein Dienst braucht seinen eigenen Schluessel"


def test_enrolling_an_agent_gets_no_service_label(isolated_agents_registry):
    """Gegenprobe: ein echter Agent traegt kein Dienst-Etikett."""
    from nexus_memory import service_auth

    service_auth.enroll("dsh")

    entry = _by_harness(_read_registry(isolated_agents_registry), "dsh")
    assert "kind" not in entry
    assert "service_note" not in entry


def test_re_enrol_keeps_the_service_label(isolated_agents_registry):
    """Der echte Fall vom 08.12.: ein Dienst wird neu eingeschrieben.

    Weil der bestehende Eintrag schon einen Schluessel hat, entsteht ein
    NEUER Eintrag. Auch der muss das Etikett tragen — sonst steht der Dienst
    nach jeder Reparatur wieder als Agent im Dashboard.
    """
    from nexus_memory import service_auth

    first = service_auth.enroll("paperless-sync", "Paperless Sync")
    second = service_auth.enroll("paperless-sync", "Paperless Sync")
    assert second["agent_id"] != first["agent_id"], "Re-Enroll legt neu an"

    agents = _read_registry(isolated_agents_registry)
    assert len(agents) == 2
    for entry in agents:
        assert entry["kind"] == "service"
        assert entry["service_note"].strip()


# ── Aufraeumen ──────────────────────────────────────────────────────────

def test_cleanup_never_reaps_a_service(monkeypatch, isolated_agents_registry):
    """Ein Dienst ueberlebt den Aufraeumlauf, auch ohne jede Spur."""
    from nexus_memory import agent_detect

    monkeypatch.setattr(
        agent_detect, "detect_all_agents", lambda: {"agents": []})
    _write_registry(isolated_agents_registry, [{
        "id": "yed3ts",
        "name": "Paperless Sync",
        "harness": "paperless-sync",
        "config_dir": None,
        "last_seen": _iso(30),
        "kind": "service",
        "service_note": "Paperless import",
    }])

    report = agent_detect.cleanup_removed_agents(grace_days=14)

    assert report["removed"] == []
    assert [a["id"] for a in _read_registry(isolated_agents_registry)] == ["yed3ts"]


def test_cleanup_still_reaps_an_unlabelled_ghost(monkeypatch, isolated_agents_registry):
    """Gegenprobe: dieselben Daten OHNE Etikett sind und bleiben eine Leiche.

    Das Etikett ist die einzige Ausnahme — nicht der fehlende ``config_dir``.
    """
    from nexus_memory import agent_detect

    monkeypatch.setattr(
        agent_detect, "detect_all_agents", lambda: {"agents": []})
    _write_registry(isolated_agents_registry, [{
        "id": "yed3ts",
        "name": "Paperless Sync",
        "config_dir": None,
        "last_seen": _iso(30),
    }])

    report = agent_detect.cleanup_removed_agents(grace_days=14)

    assert [r["id"] for r in report["removed"]] == ["yed3ts"]
