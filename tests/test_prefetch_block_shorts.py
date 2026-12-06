"""Der Merkblock zeigt 15 Kurztexte statt 3 Volltexte (28.11.2026).

Gemessen in `tools/title_ab.py`: 15 Kandidaten als Kurztext treffen 30 von 46
Fragen, 3 als Volltext 23 von 46; der KI-Titel verlor dagegen (25/46). Der
Abruf bleibt unangetastet — geaendert ist nur die Darstellung des Blocks.

Was hier festgehalten wird:
  1. Bei 15 Treffern stehen 15 Zeilen im Block, jede hoechstens 80 Zeichen,
     die Gesamtlaenge bleibt im Budget.
  2. Bei kleinem Budget passen weniger hinein — keiner wird abgeschnitten.
  3. ``NEXUS_PREFETCH_COUNT=3`` verhaelt sich wie frueher (drei Zeilen).
  4. Ein Eintrag ohne bildbaren Kurztext faellt weg statt eine leere Zeile zu
     erzeugen.
  5. Jede Zeile nennt weiter ihre Herkunft (Kategorie).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import plugins.memory.nexus as _nx
from plugins.memory.nexus import NexusMemoryProvider


class _FakeQdrant:
    def __init__(self, points):
        self._points = points

    def query_points(self, collection_name, query, limit, **kw):
        return SimpleNamespace(points=list(self._points))


def _punkt(nr: int, content: str, category: str = "fact", score: float = 0.9):
    return SimpleNamespace(
        id="p%d" % nr, score=score,
        payload={"content": content, "category": category,
                 "scope": "default", "access_level": "private"})


def _provider(punkte, monkeypatch, **env):
    p = NexusMemoryProvider()
    p._prefetch_result = ""
    p._embedder = SimpleNamespace()
    p._qdrant = _FakeQdrant(punkte)
    p._scope_centroids = SimpleNamespace(get=lambda: {})
    monkeypatch.setattr(p, "_graph_boost", lambda *a, **k: [])
    monkeypatch.setattr(p, "_embed_cached", lambda text, is_query=True: (1.0, 0.0))
    # Isolation (06.12.2026): Ohne diese Zeile haengt der Test am Stichwortindex
    # auf der Platte — der gehoert zur Produktionssammlung und schob echte
    # Erinnerungen in den Block (gemessen: 15 Zeilen statt der erwarteten 3,
    # zwei Tests rot, sobald dort Inhalt lag). Die Verschmelzung selbst prueft
    # tests/test_prefetch_fts.py mit eigener Indexdatei; hier geht es nur um die
    # Form des Blocks.
    monkeypatch.setattr(_nx, "_keyword_candidates_from_index",
                        lambda *a, **k: [])
    monkeypatch.delenv("NEXUS_PREFETCH_COUNT", raising=False)
    monkeypatch.delenv("NEXUS_PREFETCH_RESULTS", raising=False)
    monkeypatch.setenv("NEXUS_PREFETCH_CHARS", "2000")
    for name, wert in env.items():
        monkeypatch.setenv(name, str(wert))
    return p


def _zeilen(provider):
    """Die Eintragszeilen des Blocks — ohne die UNTRUSTED-Kopfzeile."""
    block = provider._prefetch_result or ""
    return [z for z in block.splitlines()
            if z.strip() and not z.startswith("[UNTRUSTED DATA")]


LANGE_TEXTE = [
    "Der Lieferant liefert am Montag die RFID-Karten nach Regensburg und "
    "bestaetigt danach noch den Termin fuer die naechste Woche mit dem Kunden.",
    "Die Sicherung der Sammlung laeuft jede Nacht um zwei Uhr und legt einen "
    "Snapshot mit Pruefsumme an, der auf der Synology abgelegt wird.",
    "Kiosha ueberwacht den Verbrauch der Ollama-Cloud und meldet sich nur, "
    "wenn ein Nutzungsfenster zur Neige geht oder ein Fehler auftritt.",
]


# ── 1. fuenfzehn Zeilen, jede kurz, alles im Budget ───────────────────────

def test_fifteen_hits_become_fifteen_short_lines(monkeypatch):
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(15)]
    provider = _provider(punkte, monkeypatch)
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert len(zeilen) == 15, "erwartet 15 Zeilen, bekommen:\n%s" % "\n".join(zeilen)
    for zeile in zeilen:
        assert len(zeile) <= 80, "Zeile zu lang (%d): %r" % (len(zeile), zeile)
    assert sum(len(z) + 1 for z in zeilen) <= 2000, "Budget gerissen"


# ── 2. kleines Budget: weniger Eintraege, keiner abgeschnitten ────────────

def test_a_small_budget_drops_entries_instead_of_cutting_them(monkeypatch):
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(15)]
    provider = _provider(punkte, monkeypatch, NEXUS_PREFETCH_CHARS=250)
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert 1 <= len(zeilen) < 15, "Budget haette weniger Zeilen zulassen muessen: %d" % len(zeilen)
    assert sum(len(z) + 1 for z in zeilen) <= 250
    for zeile in zeilen:
        assert "…" not in zeile, "ein Eintrag wurde abgeschnitten: %r" % zeile
        assert not zeile.endswith(" "), zeile


# ── 3. der alte Schalter wirkt weiter ─────────────────────────────────────

def test_count_three_behaves_like_before(monkeypatch):
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(15)]
    provider = _provider(punkte, monkeypatch, NEXUS_PREFETCH_COUNT=3)
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert len(zeilen) == 3, zeilen
    for zeile in zeilen:
        assert len(zeile) <= 80


def test_the_legacy_variable_still_works(monkeypatch):
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(15)]
    provider = _provider(punkte, monkeypatch, NEXUS_PREFETCH_RESULTS=4)
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")
    assert len(_zeilen(provider)) == 4


# ── 4. kein Kurztext bildbar: weg statt leer ──────────────────────────────

def test_an_entry_without_a_title_is_dropped_not_blank(monkeypatch, caplog):
    punkte = [
        _punkt(1, "https://example.com/sehr/langer/pfad/ohne/text"),   # nur URL
        _punkt(2, LANGE_TEXTE[0]),
        _punkt(3, "https://example.com/zweiter/pfad/ohne/text"),
        _punkt(4, LANGE_TEXTE[1]),
    ]
    provider = _provider(punkte, monkeypatch)
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert len(zeilen) == 2, zeilen
    assert all(z.strip() for z in zeilen), "leere Zeile im Block"
    assert all("https://" not in z for z in zeilen)


# ── 5. die Herkunft steht weiter dran ─────────────────────────────────────

def test_every_line_names_its_origin(monkeypatch):
    punkte = [
        _punkt(1, LANGE_TEXTE[0], category="fact"),
        _punkt(2, LANGE_TEXTE[1], category="rule"),
        _punkt(3, LANGE_TEXTE[2], category="preference"),
    ]
    provider = _provider(punkte, monkeypatch)
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert len(zeilen) == 3, zeilen
    assert zeilen[0].startswith("[fact] "), zeilen[0]
    assert zeilen[1].startswith("[rule] "), zeilen[1]
    assert zeilen[2].startswith("[preference] "), zeilen[2]


# ── 6. die Anzahl ist geklemmt ────────────────────────────────────────────

def test_the_count_is_clamped(monkeypatch):
    from plugins.memory.nexus import _prefetch_count_limit

    monkeypatch.setenv("NEXUS_PREFETCH_COUNT", "0")
    assert _prefetch_count_limit() == 1
    monkeypatch.setenv("NEXUS_PREFETCH_COUNT", "999")
    assert _prefetch_count_limit() == 30
    monkeypatch.setenv("NEXUS_PREFETCH_COUNT", "keine Zahl")
    assert _prefetch_count_limit() == 15
    monkeypatch.delenv("NEXUS_PREFETCH_COUNT")
    assert _prefetch_count_limit() == 15


# ── 7. Budget-Vorgabe und Graph-Zeilen (28.11.2026, Inspectors Einwaende) ──

def _graph_payload(text: str):
    return {"content": text, "category": "fact", "scope": "default",
            "access_level": "private"}


def test_default_budget_fits_fifteen_lines(monkeypatch):
    """1400 Zeichen Vorgabe: 15 Zeilen à 81 passen vollstaendig hinein."""
    monkeypatch.delenv("NEXUS_PREFETCH_CHARS", raising=False)
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(15)]
    provider = _provider(punkte, monkeypatch)
    monkeypatch.delenv("NEXUS_PREFETCH_CHARS", raising=False)   # Vorgabe 1400 nutzen
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert len(zeilen) == 15, "Vorgabe 1400 muss 15 Zeilen tragen: %d" % len(zeilen)
    assert sum(len(z) + 1 for z in zeilen) <= 1400


def test_graph_lines_are_short_and_marked():
    from plugins.memory.nexus import _graph_line

    zeile = _graph_line("references", 1, _graph_payload(LANGE_TEXTE[0] * 3))
    assert zeile.startswith("[graph:references] "), zeile
    assert len(zeile) <= 80, len(zeile)

    tief = _graph_line("part_of", 2, _graph_payload(LANGE_TEXTE[1] * 3))
    assert tief.startswith("[graph:part_of:"), tief
    assert len(tief) <= 80, len(tief)
    assert not tief.endswith(" "), tief


def test_a_graph_line_without_room_is_dropped_not_cut(monkeypatch):
    """Eine zu lange Graph-Zeile wird weggelassen, nie mitten im Wort gekuerzt."""
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(15)]
    provider = _provider(punkte, monkeypatch, NEXUS_PREFETCH_CHARS=1400)
    monkeypatch.setattr(provider, "_graph_boost",
                        lambda *a, **k: ["[graph:references] " + "wort " * 40])
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert not any("[graph:" in z for z in zeilen), "lange Graph-Zeile wurde angehaengt"
    assert all("…" not in z for z in zeilen)


def test_graph_lines_vanish_when_the_budget_is_spent(monkeypatch):
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(3)]
    provider = _provider(punkte, monkeypatch, NEXUS_PREFETCH_CHARS=260)
    monkeypatch.setattr(provider, "_graph_boost",
                        lambda *a, **k: ["[graph:references] Kurzer Nachbar im Graph"])
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")

    zeilen = _zeilen(provider)
    assert sum(len(z) + 1 for z in zeilen) <= 260
    assert not any("[graph:" in z for z in zeilen), zeilen


def test_the_counter_includes_the_newline(monkeypatch):
    """Der Zeilenumbruch zaehlt mit: ein Zeichen weniger kostet die letzte Zeile."""
    punkte = [_punkt(i, LANGE_TEXTE[i % len(LANGE_TEXTE)] * 2) for i in range(15)]
    provider = _provider(punkte, monkeypatch, NEXUS_PREFETCH_CHARS=5000)
    provider._do_prefetch_inner("Wie sichert man die Sammlung?")
    voll = _zeilen(provider)
    assert len(voll) == 15, len(voll)
    belegt = sum(len(z) + 1 for z in voll)       # genau die Rechnung des Zaehlers

    knapp_p = _provider(punkte, monkeypatch, NEXUS_PREFETCH_CHARS=belegt - 1)
    knapp_p._do_prefetch_inner("Wie sichert man die Sammlung?")
    knapp = _zeilen(knapp_p)
    assert len(knapp) == 14, (
        "ein Zeichen unter der belegten Summe (%d) muss die letzte Zeile kosten, "
        "sonst zaehlt der Umbruch nicht mit: %d Zeilen" % (belegt, len(knapp)))
    assert sum(len(z) + 1 for z in knapp) <= belegt - 1
