"""Der Titelaufruf in tools/title_ab.py: Deckel, Frist, Wiederholung, Zaehlung.

Gemessen am 2026-11-28 an der echten Ollama-Route: mit `max_tokens: 40` kommt
`content: ''` zurueck (finish_reason "length", Denktext in `reasoning`), mit
600 ein sauberer Titel. Ein haengender Aufruf blockierte den Lauf 20 Minuten
bei 1,4 s Rechenzeit. Diese Tests halten die vier Umbauten fest.
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    path = ROOT / "tools" / "title_ab.py"
    spec = importlib.util.spec_from_file_location("title_ab_unter_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ab = _load()


def _antwort(content: str, token: int = 300, finish: str = "stop") -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"completion_tokens": token}}


def _zaehler() -> dict:
    return {"erzeugt": 0, "bestanden": 0, "verworfen": 0, "aufrufe": 0,
            "rueckfall": 0, "aus_cache": 0, "leer": 0, "frist": 0, "fehler": 0,
            "ausgabe_token": 0}


def test_titelaufruf_schickt_mindestens_600_token_deckel(monkeypatch):
    """Ohne Deckel denkt das Modell, bis der Antwortpuffer voll ist."""
    gesehen = {}

    def falsches_post(url, body, headers=None, frist=None):
        gesehen["body"] = body
        return _antwort("Testsuite zuerst, rote Tests beheben")

    monkeypatch.setattr(ab, "_post_frist", falsches_post)
    zaehler = _zaehler()
    text = ab.ask_title_raw("http://x", "m", "Eintrag: ...", zaehler)

    assert text
    assert gesehen["body"].get("max_tokens", 0) >= 600, gesehen["body"]
    assert ab.TITLE_MAX_TOKENS >= 600


def test_leere_antwort_wird_genau_einmal_wiederholt(monkeypatch):
    """Leer heisst: Deckel beim Denken verbraucht — ein zweiter Versuch."""
    antworten = [_antwort("", 40, "length"), _antwort("Alle Fehler zuerst fixen")]

    def post(url, body, headers=None, frist=None):
        return antworten.pop(0)

    monkeypatch.setattr(ab, "_post_frist", post)
    zaehler = _zaehler()
    text = ab.ask_title_raw("http://x", "m", "Eintrag: ...", zaehler)

    assert text == "Alle Fehler zuerst fixen"
    assert zaehler["aufrufe"] == 2
    assert zaehler["leer"] == 1
    assert zaehler["ausgabe_token"] == 40 + 300


def test_zweite_leere_antwort_gibt_auf_und_zaehlt(monkeypatch):
    """Nach zwei leeren Antworten kein dritter Aufruf, sondern Rueckfall."""
    monkeypatch.setattr(ab, "_post_frist",
                        lambda *a, **k: _antwort("", 40, "length"))
    zaehler = _zaehler()

    assert ab.ask_title_raw("http://x", "m", "Eintrag: ...", zaehler) == ""
    assert zaehler["aufrufe"] == 2
    assert zaehler["leer"] == 2


def test_ai_titel_faellt_auf_kurztext_zurueck_und_zaehlt(monkeypatch):
    """Ein verworfener Titel darf die Messung nicht kippen, nur kosten."""
    monkeypatch.setattr(ab, "_post_frist", lambda *a, **k: _antwort("", 40, "length"))
    cache: dict = {}
    zaehler = _zaehler()

    titel = ab.ki_titel("id-1", "Der Lieferant liefert am Montag die Karten.", cache,
                        "http://x", "m", zaehler)

    assert titel == ""                       # leer -> build_arm nimmt den Kurztext
    assert cache["id-1"]["ok"] is False
    assert zaehler["erzeugt"] == 1
    assert zaehler["verworfen"] == 1
    assert zaehler["aufrufe"] == 2


def test_titel_wird_nicht_zweimal_bezahlt(monkeypatch):
    """Zweiter Lauf liest aus dem Cache, statt erneut zu zahlen."""
    aufrufe = {"n": 0}

    def post(url, body, headers=None, frist=None):
        aufrufe["n"] += 1
        return _antwort("Erst alle Fehler fixen", 236)

    monkeypatch.setattr(ab, "_post_frist", post)
    cache: dict = {}
    zaehler = _zaehler()
    ab.ki_titel("id-1", "Erst alle Fehler fixen, dann die Suite.", cache, "http://x",
                "m", zaehler)
    zweiter = _zaehler()
    ab.ki_titel("id-1", "Erst alle Fehler fixen, dann die Suite.", cache, "http://x",
                "m", zweiter)

    assert aufrufe["n"] == 1
    assert zweiter["aufrufe"] == 0
    assert zweiter["aus_cache"] == 1


def test_haengender_aufruf_wird_nach_der_frist_verlassen(monkeypatch):
    """urllib.timeout reicht nicht: der Faden wird nach der Frist verlassen."""

    def stummer_post(url, body, headers=None, timeout=None):
        time.sleep(5)
        return {}

    monkeypatch.setattr(ab, "_post", stummer_post)
    start = time.time()
    with pytest.raises(ab.Zeitueberschreitung):
        ab._post_frist("http://x", {}, frist=0.2)
    assert time.time() - start < 2.0


def test_frist_gilt_auch_fuer_den_zweiten_versuch(monkeypatch):
    def immer_frist(url, body, headers=None, frist=None):
        raise ab.Zeitueberschreitung("keine Antwort")

    monkeypatch.setattr(ab, "_post_frist", immer_frist)
    zaehler = _zaehler()

    assert ab.ask_title_raw("http://x", "m", "Eintrag: ...", zaehler) == ""
    assert zaehler["aufrufe"] == 2
    assert zaehler["frist"] == 2


def test_titelpruefung_haelt_zahlen_und_namen_heraus():
    quelle = "Der Lieferant liefert am Montag die RFID-Karten nach Regensburg."

    assert ab._title_gueltig("Lieferant liefert Karten nach Regensburg", quelle)[0]
    # Deutsch: grossgeschriebene Nomina sind keine Eigennamen. "Dienstag" steht
    # im Quelltext, also kein Verwerf-Grund (die alte Fassung verwarf hier).
    assert ab._title_gueltig("Lieferung am Dienstag in Regensburg", quelle)[0]
    # Erfundene Woerter sind Verdacht, kein automatischer Verwerf — erst ab
    # mehr als zwei solchen Woertern wird verworfen.
    ok, grund = ab._title_gueltig("Alpha Beta Gamma", quelle)
    assert not ok and "erfunden" in grund, (ok, grund)
    assert ab._title_gueltig("Lieferung von 14 Karten", quelle) == (
        False, "zahl 14 nicht im Text")
    assert ab._title_gueltig("nur zwei", quelle) == (False, "wortzahl")
    assert ab._title_gueltig("", quelle) == (False, "leer")
