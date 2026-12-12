"""Wachen fuer die zweite Quelle der Fuel-Kette (Nexus-Konfiguration).

Der Fall, der uns gefehlt hat: ein Mensch traegt im Dashboard sein Modell ein,
die Such-Sortierung laeuft — und die Kachel "Memory AI (FUEL)" bleibt tot,
weil die Kette ihre Station ausschliesslich aus der Umgebung des Dienstes
baute. Hier steht der Vertrag:

  * Umgebung leer  -> Adresse/Schluessel/Modell aus
                      ``~/.nexus-memory/config.json`` (Block ``fuel``).
  * Umgebung gesetzt -> Umgebung gewinnt IMMER; bestehende Installationen und
                      systemd-Einheiten verhalten sich unveraendert.
  * Datei kaputt   -> ehrlicher ``config_error``, kein Absturz, kein stilles
                      Leer-Ergebnis.
  * Aufrufzeit     -> die Datei wird bei jedem ``build_chain`` gelesen; ein
                      Speichern im Formular wirkt ohne Neustart.

Der Endpunkt-Test spricht einen lokalen Testserver an: kein Cloud-Aufruf,
keine Kosten.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from nexus_memory import fuel_chain  # noqa: E402

TOTE_OLLAMA = "http://127.0.0.1:59999"   # kein Ollama dahinter
FUEL_ENV = ("NEXUS_FUEL_BASE", "NEXUS_FUEL_KEY", "NEXUS_FUEL_MODEL",
            "OPENROUTER_API_KEY", "OPENAI_API_KEY", "NOUS_API_KEY")


@pytest.fixture
def clean(monkeypatch, tmp_path):
    """Keine Tuere in der Umgebung, keine geteilten Dateien auf dieser Maschine."""
    for name in FUEL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("NEXUS_FUEL_PAID", raising=False)
    monkeypatch.setattr(fuel_chain, "NEXUS_CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(fuel_chain, "FUEL_STATE", tmp_path / "fuel.json")
    monkeypatch.setattr(fuel_chain, "FUEL_TOGGLE_PATH", tmp_path / "paid")
    monkeypatch.setattr(fuel_chain, "FUEL_BUDGET_USD", 5.0)
    monkeypatch.setattr(fuel_chain, "MAX_PER_CALL_USD", 0.5)
    monkeypatch.setattr(fuel_chain, "_persist_failed", False)
    return tmp_path


def _write_fuel(path, base_url: str, api_key: str, model: str) -> None:
    path.write_text(
        json.dumps({"embedding_provider": "ollama", "fuel": {
            "base_url": base_url, "api_key": api_key, "model": model}}),
        encoding="utf-8",
    )


def _capture_generate(monkeypatch) -> dict:
    seen: dict = {}

    def fake(base, key, model, prompt, timeout=120):
        seen.update(base=base, key=key, model=model, prompt=prompt)
        return "answer", None

    monkeypatch.setattr(fuel_chain, "_openai_compat_generate", fake)
    return seen


# ── (a) Env leer + config.json gesetzt -> Station da ─────────────────────


def test_config_binding_builds_the_station(clean, monkeypatch):
    _write_fuel(clean / "config.json", "https://my.example/v1", "cfg-key", "cfg-model")

    chain = fuel_chain.build_chain(TOTE_OLLAMA, "unused")
    assert [s.name for s in chain] == ["ollama", "custom"], [s.name for s in chain]
    assert chain[1].model == "cfg-model"
    assert chain[1].paid is True

    seen = _capture_generate(monkeypatch)
    chain[1].generate("prompt")
    assert seen == {
        "base": "https://my.example/v1",
        "key": "cfg-key",
        "model": "cfg-model",
        "prompt": "prompt",
    }


def test_config_binding_is_visible_on_the_tile(clean):
    _write_fuel(clean / "config.json", "https://my.example/v1", "cfg-key", "cfg-model")

    status = fuel_chain.station_status(ollama_base=TOTE_OLLAMA, probe=lambda _n: False)

    assert [s["name"] for s in status["stations"]] == ["ollama", "custom"]
    assert status["stations"][1]["model"] == "cfg-model"
    assert status["next_station"] == "custom"
    assert status["provider"] == "custom"
    assert status["config_error"] == ""


def test_config_is_read_at_call_time_not_at_import(clean):
    """Speichern im Formular wirkt auf den naechsten Aufruf — ohne Neustart."""
    assert [s.name for s in fuel_chain.build_chain(TOTE_OLLAMA, "m")] == ["ollama"]

    _write_fuel(clean / "config.json", "https://my.example/v1", "cfg-key", "cfg-model")

    assert [s.name for s in fuel_chain.build_chain(TOTE_OLLAMA, "m")] == [
        "ollama", "custom"]


# ── (b) Env gesetzt + config.json anders -> Env gewinnt ──────────────────


def test_environment_wins_over_the_config(clean, monkeypatch):
    _write_fuel(clean / "config.json", "https://config.example/v1", "config-key",
                "config-model")
    monkeypatch.setenv("NEXUS_FUEL_BASE", "https://env.example/v1")
    monkeypatch.setenv("NEXUS_FUEL_KEY", "env-key")
    monkeypatch.setenv("NEXUS_FUEL_MODEL", "env-model")

    chain = fuel_chain.build_chain(TOTE_OLLAMA, "unused")
    custom = [s for s in chain if s.name == "custom"][0]
    seen = _capture_generate(monkeypatch)
    custom.generate("prompt")

    assert seen["base"] == "https://env.example/v1"
    assert seen["key"] == "env-key"
    assert seen["model"] == "env-model"


def test_a_half_environment_door_does_not_fall_back_to_config(clean, monkeypatch):
    """Bestehendes Verhalten bleibt: Basis ohne Schluessel ist keine Tuere.

    Die Konfiguration darf eine halbe Umgebungs-Tuere nicht heimlich
    vervollstaendigen — sonst aendert sich der heutige systemd-Betrieb.
    """
    _write_fuel(clean / "config.json", "https://config.example/v1", "config-key",
                "config-model")
    monkeypatch.setenv("NEXUS_FUEL_BASE", "https://env.example/v1")
    monkeypatch.setenv("NEXUS_FUEL_KEY", "")

    chain = fuel_chain.build_chain(TOTE_OLLAMA, "unused")
    assert [s.name for s in chain] == ["ollama"], [s.name for s in chain]


# ── (c) config.json kaputt/unlesbar -> ehrlicher Fehler, kein Absturz ────


def test_corrupt_config_is_reported_not_swallowed(clean):
    (clean / "config.json").write_text("{ not json", encoding="utf-8")

    chain = fuel_chain.build_chain(TOTE_OLLAMA, "unused")  # darf nicht werfen
    assert [s.name for s in chain] == ["ollama"]

    status = fuel_chain.station_status(ollama_base=TOTE_OLLAMA, probe=lambda _n: False)
    assert status["config_error"] == "config.json is not valid JSON"
    assert status["next_station"] is None
    assert status["model"] == ""
    assert [s["name"] for s in status["stations"]] == ["ollama"]


def test_unreadable_config_is_reported_not_swallowed(clean):
    """Ein Verzeichnis an der Stelle der Datei ist unlesbar (plattformfest)."""
    (clean / "config.json").mkdir()

    status = fuel_chain.station_status(ollama_base=TOTE_OLLAMA, probe=lambda _n: False)

    assert status["config_error"].startswith("config.json unreadable")
    assert status["next_station"] is None


# ── (d) Nachweis am Endpunkt: leerer Env, nur config.json, echter Aufruf ──


@contextmanager
def _stub_chat_endpoint():
    """Ein lokaler OpenAI-kompatibler Server; zeichnet Modell und Schluessel auf."""
    seen: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib naming
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length))
            seen["path"] = self.path
            seen["model"] = body.get("model")
            seen["auth"] = self.headers.get("Authorization")
            payload = {
                "choices": [{"message": {"content": "sorted"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/v1", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_a_real_call_works_from_config_only(clean, monkeypatch):
    """Kein NEXUS_FUEL_* in der Umgebung — nur der gespeicherte Block."""
    monkeypatch.setenv("NEXUS_FUEL_PAID", "1")  # die Kachel ist eingeschaltet
    with _stub_chat_endpoint() as (url, seen):
        _write_fuel(clean / "config.json", url, "stub-key", "stub-model")

        generate = fuel_chain.get_fuel(TOTE_OLLAMA, "unused")
        assert generate is not None, "die Kette hat die Konfiguration nicht gelesen"
        assert generate("sort these memories") == "sorted"

    assert seen["path"] == "/v1/chat/completions"
    assert seen["model"] == "stub-model"
    assert seen["auth"] == "Bearer stub-key"
