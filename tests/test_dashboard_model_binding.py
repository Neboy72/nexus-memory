"""Wachen fuer "Modell anbinden" im Dashboard.

Der Fall, der uns gefehlt hat: ein Mensch installiert Nexus Memory neu, sieht
die Kacheln "Memory AI (Fuel)" und "Recall ordering" — und erfaehrt nirgends,
DASS er ein Modell anbinden muss, WOFUER es gut ist und WIE es geht.

VERTRAG, den diese Datei festnagelt:

  GET  /api/settings/model
       configured  bool  — llm_configured aus demselben Resolver, den der
                           Reranker benutzt
       hint        str   — Klartext, wenn nichts angebunden ist: was fehlt,
                           was trotzdem funktioniert, was zu tun ist
       kein api_key im Antwortkoerper

  POST /api/settings/model
       schreibt GENAU dorthin, wo Rerank und Konsolidierung lesen
       (``model.default`` + ``providers.<provider>.{base_url,api_key}`` in der
       Hermes-Config), mit Backup, atomar, mode 600 — und laesst jeden fremden
       Schluessel unberuehrt. Ungueltige Eingabe -> 400, Datei unveraendert.

  POST /api/settings/model/test
       eine echte Anfrage an das eingegebene Ziel; die Antwort ist ehrlich:
       ``ok: false`` mit Klartext bei toter Adresse oder abgelehntem
       Schluessel, und der Schluessel steht nie in der Meldung.

Beide POST-Routen tragen dieselbe Absicherung wie die bestehenden Mutationen
(``Depends(verify_local_mutation)``).
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

pytest.importorskip("fastapi", reason="dashboard-Server braucht fastapi")
pytest.importorskip("uvicorn", reason="dashboard-Server braucht uvicorn")
pytest.importorskip("httpx", reason="TestClient braucht httpx")

DASH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dashboard"
)
if DASH not in sys.path:
    sys.path.insert(0, DASH)

import server  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

HEADERS = {"X-Nexus-Dashboard": "1"}  # W30-3: local-origin guard
SECRET = "nur-ein-testwert-123"  # kein Schluesselmuster: der Push-Audit soll nicht auf einen Testwert anschlagen
LOCAL = "http://127.0.0.1:11434/v1"

BASE_CONFIG = """\
# Meine Agenten-Konfiguration — dieser Kommentar muss bleiben.
model:
  default: ""
  provider: ""
providers:
  openai:
    api_key: env:OPENAI_API_KEY
nexus-memory:
  rerank: true
  rerank_pool: 12
"""


@pytest.fixture(autouse=True)
def _isolated_nexus_config(tmp_path, monkeypatch):
    """Never write the developer's real ~/.nexus-memory/config.json."""
    path = tmp_path / "nexus-config.json"
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", path)
    monkeypatch.delenv("NEXUS_FUEL_FLAT", raising=False)
    from nexus_memory import fuel_chain
    monkeypatch.setattr(fuel_chain, "NEXUS_CONFIG_PATH", path)


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """A private Hermes config the routes may rewrite; no env endpoint in the way."""
    for name in (
        "NEXUS_RERANK_LLM_BASE_URL",
        "NEXUS_RERANK_LLM_API_KEY",
        "NEXUS_RERANK_LLM_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.yaml"
    # Byte-genau, nicht ueber den Textmodus: auf Windows uebersetzt write_text
    # jedes \n in \r\n, und die vier Tests, die "nichts wurde angefasst" gegen
    # BASE_CONFIG pruefen, verglichen dann \r\n mit \n — der CI-Lauf zu 0.22.85
    # war genau daran rot (12.12.2026). Die Bytes sind hier der Vertrag.
    path.write_bytes(BASE_CONFIG.encode("utf-8"))
    path.chmod(0o600)
    monkeypatch.setattr(server, "HERMES_CONFIG_PATH", path)
    return path


@pytest.fixture
def client():
    return TestClient(server.app)


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def _stub_endpoint(status: int, payload: dict):
    """A loopback OpenAI-compatible endpoint that answers with *status*."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib naming
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# ── (a) kein Modell -> der Hinweis wird geliefert ─────────────────────────


def test_no_model_delivers_a_plain_hint(client, config_file):
    response = client.get("/api/settings/model")
    assert response.status_code == 200
    body = response.json()

    assert body["configured"] is False
    assert body["model"] == ""
    hint = body["hint"]
    # Drei Teile in einem Satz: was fehlt, was trotzdem geht, was zu tun ist.
    assert "No AI model connected yet" in hint
    assert "already work" in hint
    assert "connecting one" in hint
    # Der Hinweis ist kein Fachjargon.
    for jargon in ("llm_configured", "NEXUS_", "provider block", "endpoint"):
        assert jargon not in hint


def test_no_key_ever_reaches_the_browser(client, config_file):
    saved = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": "https://api.example.com/v1", "api_key": SECRET, "model": "m"},
    )
    assert saved.status_code == 200, saved.text

    body = client.get("/api/settings/model").json()

    assert SECRET not in json.dumps(body)
    assert "api_key" not in body


# ── (b) Speichern schreibt die Werte, fremde Schluessel bleiben ──────────


def test_save_writes_the_binding_and_keeps_foreign_keys(client, config_file):
    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "api_key": "", "model": "my-local-model"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["model"] == "my-local-model"
    assert body["saved"] is True

    text = config_file.read_text(encoding="utf-8")
    written = yaml.safe_load(text)

    assert written["model"]["default"] == "my-local-model"
    assert written["model"]["provider"] == "custom:nexus"
    assert written["providers"]["nexus"]["base_url"] == LOCAL
    # Lokales Ollama ignoriert den Schluessel; der Platzhalter ist kein Geheimnis.
    assert written["providers"]["nexus"]["api_key"] == "ollama"

    # Fremde Schluessel und der Kommentar bleiben, wo sie waren.
    assert written["providers"]["openai"] == {"api_key": "env:OPENAI_API_KEY"}
    assert written["nexus-memory"] == {"rerank": True, "rerank_pool": 12}
    assert "# Meine Agenten-Konfiguration — dieser Kommentar muss bleiben." in text

    # Ein Backup liegt daneben, und die Datei ist privat (sie traegt einen Schluessel).
    backups = list(config_file.parent.glob("config.yaml.bak-*"))
    assert len(backups) == 1
    assert yaml.safe_load(backups[0].read_text(encoding="utf-8")) == yaml.safe_load(BASE_CONFIG)
    if os.name != "nt":  # POSIX mode bits do not exist on Windows
        assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600


def test_save_does_not_repoint_an_existing_provider(client, config_file):
    config_file.write_text(
        "model:\n"
        "  default: existing-model\n"
        "  provider: ollama-cloud\n"
        "providers:\n"
        "  ollama-cloud:\n"
        "    base_url: http://old-host:11434/v1\n"
        "    api_key: old-key\n"
        "  openai:\n"
        "    api_key: env:OPENAI_API_KEY\n",
        encoding="utf-8",
    )

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": "http://new-host:11434/v1", "api_key": "new-key", "model": "new-model"},
    )
    assert response.status_code == 200, response.text

    written = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    # Derselbe Provider bleibt benannt — die Wahl des Agenten wird nicht umgebogen.
    assert written["model"]["provider"] == "ollama-cloud"
    assert written["providers"]["ollama-cloud"] == {
        "base_url": "http://new-host:11434/v1",
        "api_key": "new-key",
    }
    assert written["providers"]["openai"] == {"api_key": "env:OPENAI_API_KEY"}


def test_save_creates_a_missing_config(client, tmp_path, monkeypatch):
    """A fresh, agent-less install has no Hermes config — the button still works."""
    path = tmp_path / "fresh" / ".hermes" / "config.yaml"
    monkeypatch.setattr(server, "HERMES_CONFIG_PATH", path)

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "m"},
    )
    assert response.status_code == 200, response.text

    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert written["model"] == {"default": "m", "provider": "custom:nexus"}
    assert written["providers"]["nexus"]["base_url"] == LOCAL
    # Nothing existed, so nothing had to be backed up.
    assert not list(path.parent.glob("config.yaml.bak-*"))
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ── (b2) dasselbe Modell versorgt die Fuel-Kachel ─────────────────────────
# Gespeichert wird dort, wo die Fuel-Kette liest (~/.nexus-memory/config.json,
# Block "fuel"). Ohne Haken wird der Block entfernt — ein alter Schluessel
# darf die Kachel nie weiter versorgen.


def test_save_also_binds_the_fuel_tile(client, config_file, tmp_path, monkeypatch):
    nexus = tmp_path / "nexus-config.json"
    nexus.write_text(
        json.dumps({"embedding_provider": "ollama", "trust_level": "trusted"}),
        encoding="utf-8",
    )

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "api_key": "", "model": "my-local-model"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["fuel_sorting"] is True

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["fuel"] == {
        "base_url": LOCAL,
        "api_key": "ollama",
        "model": "my-local-model",
    }
    # Fremde Schluessel der Nexus-Konfiguration bleiben unberuehrt.
    assert written["embedding_provider"] == "ollama"
    assert written["trust_level"] == "trusted"
    if os.name != "nt":
        assert stat.S_IMODE(nexus.stat().st_mode) == 0o600
    assert len(list(tmp_path.glob("nexus-config.json.bak-*"))) == 1

    # Die Kachel liest denselben Block und meldet den Haken.
    assert client.get("/api/settings/model").json()["fuel_sorting"] is True
    assert SECRET not in json.dumps(written)


def test_fuel_sorting_off_removes_the_binding(client, config_file, tmp_path):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(
        json.dumps(
            {
                "embedding_provider": "ollama",
                "fuel": {"base_url": LOCAL, "api_key": "old", "model": "old"},
            }
        ),
        encoding="utf-8",
    )

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "my-local-model", "fuel_sorting": False},
    )
    assert response.status_code == 200, response.text
    assert response.json()["fuel_sorting"] is False

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert "fuel" not in written
    assert written["embedding_provider"] == "ollama"
    assert len(list(nexus.parent.glob("nexus-config.json.bak-*"))) == 1

    # Erneutes Oeffnen des Formulars zeigt den Haken aus.
    assert client.get("/api/settings/model").json()["fuel_sorting"] is False


def test_fuel_sorting_defaults_on_when_the_field_is_missing(client, config_file):
    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "m"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["fuel_sorting"] is True
    written = json.loads(server.NEXUS_CONFIG_PATH.read_text(encoding="utf-8"))
    assert written["fuel"]["model"] == "m"


def test_fuel_binding_keeps_an_existing_flat_flag(tmp_path, monkeypatch):
    nexus = tmp_path / "nexus-config.json"
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    nexus.write_text(
        json.dumps(
            {"fuel": {"base_url": "a", "api_key": "b", "model": "m", "flat": True}}
        ),
        encoding="utf-8",
    )

    assert server._write_fuel_binding("http://x/v1", "k", "m2", True) is True

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["fuel"] == {
        "base_url": "http://x/v1",
        "api_key": "k",
        "model": "m2",
        "flat": True,
    }
    assert written["fuel"]["flat"] is True


def test_fuel_binding_writes_no_flat_key_when_none_existed(tmp_path, monkeypatch):
    nexus = tmp_path / "nexus-config.json"
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    nexus.write_text(
        json.dumps({"fuel": {"base_url": "a", "api_key": "b", "model": "m"}}),
        encoding="utf-8",
    )

    assert server._write_fuel_binding("http://x/v1", "k", "m2", True) is True

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert "flat" not in written["fuel"]


def test_the_form_entry_feeds_the_fuel_chain(
    client, config_file, tmp_path, monkeypatch
):
    """Ein Eintrag, beide Kacheln: Speichern -> die Kette findet die Station.

    Der Aufruf geht an einen lokalen Testserver (kein Cloud-Aufruf, keine
    Kosten). Die Umgebung ist leer — nur der gespeicherte Block traegt ihn.
    """
    from nexus_memory import fuel_chain

    for name in (
        "NEXUS_FUEL_BASE",
        "NEXUS_FUEL_KEY",
        "NEXUS_FUEL_MODEL",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "NOUS_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEXUS_FUEL_PAID", "1")  # die Kachel ist eingeschaltet
    monkeypatch.setattr(fuel_chain, "NEXUS_CONFIG_PATH", server.NEXUS_CONFIG_PATH)
    monkeypatch.setattr(fuel_chain, "FUEL_STATE", tmp_path / "fuel.json")
    monkeypatch.setattr(fuel_chain, "FUEL_TOGGLE_PATH", tmp_path / "paid")

    payload = {"choices": [{"message": {"content": "sorted"}}]}
    with _stub_endpoint(200, payload) as url:
        saved = client.post(
            "/api/settings/model",
            headers=HEADERS,
            json={"base_url": url, "api_key": SECRET, "model": "form-model"},
        )
        assert saved.status_code == 200, saved.text

        generate = fuel_chain.get_fuel("http://127.0.0.1:59999", "unused")
        assert generate is not None, "die Fuel-Kette liest den gespeicherten Block nicht"
        assert generate("sort these memories") == "sorted"


def test_a_corrupt_nexus_config_is_never_overwritten(client, config_file):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text("{ broken", encoding="utf-8")
    nexus.chmod(0o600)
    before = nexus.read_bytes()

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "m"},
    )

    assert response.status_code == 500
    assert "corrupt" in response.json()["detail"]
    # Nichts wurde angefasst: weder die Nexus-Datei noch die Hermes-Datei.
    assert nexus.read_bytes() == before
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")
    assert not list(config_file.parent.glob("config.yaml.bak-*"))


# ── (c) ungueltige Eingabe -> 400 und Datei unveraendert ──────────────────


@pytest.mark.parametrize(
    "payload",
    [
        {"base_url": "http://host:1/v1", "api_key": "k"},              # kein Modellname
        {"api_key": "k", "model": "m"},                                # keine Adresse
        {"base_url": "ftp://host/v1", "api_key": "k", "model": "m"},   # kein http(s)
        {"base_url": "http://remote.example/v1", "model": "m"},        # fern ohne Schluessel
        {"base_url": "http://host/v1", "api_key": "k", "model": 42},   # kein String
        {"base_url": LOCAL, "model": "m", "fuel_sorting": "yes"},      # kein Bool
        {},                                                            # leer
    ],
)
def test_invalid_input_is_400_and_the_file_stays_untouched(client, config_file, payload):
    before = config_file.read_bytes()

    response = client.post("/api/settings/model", headers=HEADERS, json=payload)

    assert response.status_code == 400, response.text
    assert "invalid input" in response.json()["detail"]
    assert config_file.read_bytes() == before
    assert not list(config_file.parent.glob("config.yaml.bak-*"))


def test_an_unwritable_config_fails_closed(client, config_file):
    """A layout the line editor cannot edit must leave the file byte-identical."""
    config_file.write_text("model: {default: '', provider: ''}\n", encoding="utf-8")
    before = config_file.read_bytes()

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": "https://api.example.com/v1", "api_key": SECRET, "model": "m"},
    )

    assert response.status_code == 500
    assert SECRET not in response.json()["detail"]
    assert config_file.read_bytes() == before


def test_mutation_routes_need_the_dashboard_header(client, config_file):
    before = config_file.read_bytes()
    body = {"base_url": LOCAL, "model": "m"}

    assert client.post("/api/settings/model", json=body).status_code == 403
    assert client.post("/api/settings/model/test", json=body).status_code == 403
    assert config_file.read_bytes() == before


# ── (d) der Test-Knopf meldet ehrlich ─────────────────────────────────────


def test_test_button_reports_a_dead_address(client, config_file):
    port = _free_port()
    response = client.post(
        "/api/settings/model/test",
        headers=HEADERS,
        json={"base_url": f"http://127.0.0.1:{port}/v1", "api_key": SECRET, "model": "m"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "not reachable" in body["message"]
    assert SECRET not in body["message"]
    # Der Test schreibt nichts.
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


def test_test_button_reports_a_rejected_key(client, config_file, caplog):
    with _stub_endpoint(401, {"error": {"message": f"bad key {SECRET}"}}) as url:
        response = client.post(
            "/api/settings/model/test",
            headers=HEADERS,
            json={"base_url": url, "api_key": SECRET, "model": "m"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "rejected the key" in body["message"]
    assert SECRET not in body["message"]
    assert SECRET not in caplog.text
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


def test_test_button_confirms_a_working_endpoint(client, config_file):
    payload = {"choices": [{"message": {"content": "ok"}}]}
    with _stub_endpoint(200, payload) as url:
        response = client.post(
            "/api/settings/model/test",
            headers=HEADERS,
            json={"base_url": url, "api_key": SECRET, "model": "m"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert "Connected" in body["message"]
    assert SECRET not in body["message"]


# ── (b7) zwei Ziele, ein Ergebnis: scheitert das zweite, wird das erste zurueckgebaut ──
# Inspector-Befund vom 12.12.2026: der Speichervorgang schreibt erst die
# Hermes-Config und danach den fuel-Block der Nexus-Config. Schlug der zweite
# Schritt fehl, blieb eine halb angewandte Bindung stehen — die Recall-Kachel
# suchte mit dem neuen Modell, die Memory-AI-Kachel weiter mit dem alten, und
# der Nutzer sah nur "write failed". Jetzt gilt: entweder beide oder keine.


def _boom(*args, **kwargs):
    raise OSError("disk gone")


def test_a_failed_fuel_write_restores_the_hermes_config(
    client, config_file, _isolated_nexus_config, monkeypatch
):
    monkeypatch.setattr(server, "_write_fuel_binding", _boom)
    before = config_file.read_bytes()

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "api_key": SECRET, "model": "m"},
    )

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "restored" in detail
    assert SECRET not in detail
    # Byte-gleich: der Schluessel und jede fremde Zeile stehen wieder wie vorher.
    assert config_file.read_bytes() == before
    if os.name != "nt":
        assert stat.S_IMODE(config_file.stat().st_mode) == 0o600


def test_a_failed_fuel_write_leaves_no_config_on_a_fresh_install(
    client, _isolated_nexus_config, tmp_path, monkeypatch
):
    """Ohne vorhandene Datei gibt es kein Backup — dann darf auch nichts bleiben."""
    path = tmp_path / "fresh" / ".hermes" / "config.yaml"
    monkeypatch.setattr(server, "HERMES_CONFIG_PATH", path)
    monkeypatch.setattr(server, "_write_fuel_binding", _boom)

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "api_key": SECRET, "model": "m"},
    )

    assert response.status_code == 500
    assert not path.exists()


def test_a_failed_rollback_says_so_instead_of_pretending(
    client, config_file, _isolated_nexus_config, monkeypatch
):
    """Kann der Rueckbau selbst nicht schreiben, muss die Meldung das sagen."""
    monkeypatch.setattr(server, "_write_fuel_binding", _boom)

    real_copy = server.shutil.copy2
    seen = {"n": 0}

    def _copy_fails_after_the_backup(*args, **kwargs):
        # Der erste Aufruf legt das Backup an und muss gelingen; erst der
        # Rueckbau scheitert.
        seen["n"] += 1
        if seen["n"] > 1:
            raise PermissionError("read-only")
        return real_copy(*args, **kwargs)

    monkeypatch.setattr(server.shutil, "copy2", _copy_fails_after_the_backup)

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "api_key": SECRET, "model": "m"},
    )

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "could not be restored" in detail
    assert SECRET not in detail


def test_the_test_button_never_forwards_the_key_across_a_redirect(client, config_file):
    """Ein 302 auf einen anderen Server darf den Bearer-Schluessel nicht mitnehmen.

    urllib kopiert auf die Weiterleitung jeden Header; der Test-Knopf lief
    frueher an safe_http vorbei.
    """
    seen: list = []

    class Recorder(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib naming
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            seen.append(dict(self.headers))
            body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST

        def log_message(self, *_args):
            pass

    second = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=second.serve_forever, daemon=True).start()

    class Redirect(BaseHTTPRequestHandler):
        def _redirect(self):  # noqa: D102
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://127.0.0.1:{second.server_address[1]}/v1/chat/completions",
            )
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = _redirect
        do_GET = _redirect

        def log_message(self, *_args):
            pass

    first = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=first.serve_forever, daemon=True).start()
    try:
        response = client.post(
            "/api/settings/model/test",
            headers=HEADERS,
            json={
                "base_url": f"http://127.0.0.1:{first.server_address[1]}/v1",
                "api_key": SECRET,
                "model": "m",
            },
        )
    finally:
        first.shutdown()
        first.server_close()
        second.shutdown()
        second.server_close()

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert SECRET not in body["message"]
    assert seen == []


# ── (e) Flatrate-Haken und Monatszaehler-Reset ─────────────────────────────


@pytest.mark.parametrize("value", [True, False])
def test_fuel_binding_writes_the_explicit_flat_value(tmp_path, monkeypatch, value):
    nexus = tmp_path / "nexus-config.json"
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    nexus.write_text(
        json.dumps({"fuel": {"base_url": "a", "api_key": "b", "model": "m"}}),
        encoding="utf-8",
    )

    assert server._write_fuel_binding("http://x/v1", "k", "m2", True, flat=value) is True

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["fuel"]["flat"] is value


def test_fuel_binding_flat_none_keeps_an_existing_true(tmp_path, monkeypatch):
    nexus = tmp_path / "nexus-config.json"
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    nexus.write_text(
        json.dumps({"fuel": {"base_url": "a", "api_key": "b", "model": "m", "flat": True}}),
        encoding="utf-8",
    )

    assert server._write_fuel_binding("http://x/v1", "k", "m2", True, flat=None) is True

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["fuel"]["flat"] is True


def test_load_model_state_mirrors_fuel_flat(client, config_file):
    assert client.get("/api/settings/model").json()["fuel_flat"] is False

    server.NEXUS_CONFIG_PATH.write_text(
        json.dumps({"fuel": {"base_url": LOCAL, "api_key": "k", "model": "m", "flat": True}}),
        encoding="utf-8",
    )
    assert client.get("/api/settings/model").json()["fuel_flat"] is True


def test_fuel_reset_endpoint_zeroes_the_ledger(client, tmp_path, monkeypatch):
    import time

    from nexus_memory import fuel_chain

    ledger = tmp_path / "fuel_spend.json"
    ledger.write_text(
        json.dumps({"year_month": time.strftime("%Y-%m"), "spent_usd": 3.0}),
        encoding="utf-8",
    )
    monkeypatch.setattr(fuel_chain, "FUEL_STATE", ledger)

    response = client.post("/api/fuel/reset", headers=HEADERS)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["spent_usd"] == 0.0
    assert body["previous_usd"] == 3.0
    assert json.loads(ledger.read_text(encoding="utf-8"))["spent_usd"] == 0.0


def test_set_model_writes_fuel_flat_true(client, config_file):
    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "m", "fuel_flat": True},
    )
    assert response.status_code == 200, response.text
    written = json.loads(server.NEXUS_CONFIG_PATH.read_text(encoding="utf-8"))
    assert written["fuel"]["flat"] is True


def test_set_model_rejects_a_non_bool_fuel_flat(client, config_file):
    before = config_file.read_bytes()
    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "m", "fuel_flat": "ja"},
    )
    assert response.status_code == 400, response.text
    assert "invalid input" in response.json()["detail"]
    assert config_file.read_bytes() == before
    assert not server.NEXUS_CONFIG_PATH.exists()


# ── (f) Flatrate sofort umschalten (ohne Schluessel neu einzutippen) ───────


@pytest.mark.parametrize("value", [True, False])
def test_fuel_flat_endpoint_keeps_existing_fuel_keys(client, value):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(
        json.dumps(
            {
                "embedding_provider": "ollama",
                "fuel": {"base_url": LOCAL, "api_key": "keep-me", "model": "m"},
            }
        ),
        encoding="utf-8",
    )

    response = client.post(
        "/api/fuel/flat", headers=HEADERS, json={"enabled": value}
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "enabled": value}
    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["fuel"] == {
        "base_url": LOCAL,
        "api_key": "keep-me",
        "model": "m",
        "flat": value,
    }
    assert written["embedding_provider"] == "ollama"
    if os.name != "nt":
        assert stat.S_IMODE(nexus.stat().st_mode) == 0o600
    assert len(list(nexus.parent.glob("nexus-config.json.bak-*"))) == 1


def test_fuel_flat_endpoint_creates_block_when_missing(client):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(
        json.dumps({"embedding_provider": "ollama"}), encoding="utf-8"
    )

    response = client.post(
        "/api/fuel/flat", headers=HEADERS, json={"enabled": True}
    )

    assert response.status_code == 200, response.text
    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["fuel"] == {"flat": True}
    assert written["embedding_provider"] == "ollama"


@pytest.mark.parametrize(
    "payload", [{"enabled": "yes"}, {"enabled": 1}, {}, [], None]
)
def test_fuel_flat_endpoint_rejects_non_bool(client, payload):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(json.dumps({"fuel": {"model": "m"}}), encoding="utf-8")
    before = nexus.read_bytes()

    response = client.post("/api/fuel/flat", headers=HEADERS, json=payload)

    assert response.status_code == 400, response.text
    assert nexus.read_bytes() == before
    assert not list(nexus.parent.glob("nexus-config.json.bak-*"))


def test_load_model_state_mirrors_flat_env_without_config(client, config_file, monkeypatch):
    assert not server.NEXUS_CONFIG_PATH.exists()

    monkeypatch.setenv("NEXUS_FUEL_FLAT", "1")

    assert server._load_model_state()["fuel_flat"] is True
