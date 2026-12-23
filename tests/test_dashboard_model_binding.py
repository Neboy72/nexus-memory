"""Wachen fuer "Modell anbinden" im Dashboard (0.22.111).

VERTRAG, den diese Datei festnagelt:

  GET  /api/settings/model
       configured  bool  — llm_configured aus demselben Resolver, den der
                           Reranker benutzt
       hint        str   — Klartext, wenn nichts angebunden ist
       hermes_model_hint str — verweist fuer das Agentenmodell auf `hermes model`
       kein api_key im Antwortkoerper

  POST /api/settings/model
       schreibt NUR in Nexus' eigene ``~/.nexus-memory/config.json``:
       ``rerank.llm.{base_url,api_key,model}`` und — mit Haken — ``fuel``.
       Hermes' ``~/.hermes/config.yaml`` wird NIE geschrieben oder gesichert.
       Mit Backup, atomar, mode 600 — fremde Nexus-Schluessel bleiben
       unberuehrt. Ungueltige Eingabe -> 400, Dateien unveraendert.

  POST /api/settings/rerank
       schreibt nur ``rerank.enabled`` in dieselbe Nexus-Config, nie nach
       Hermes.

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
    # ``load_rerank_config`` liest die eigene Datei über NEXUS_CONFIG bzw.
    # ~/.nexus-memory/config.json — im Test zeigt beides auf dieselbe Datei.
    monkeypatch.setenv("NEXUS_CONFIG", str(path))
    monkeypatch.delenv("NEXUS_FUEL_FLAT", raising=False)
    from nexus_memory import fuel_chain
    monkeypatch.setattr(fuel_chain, "NEXUS_CONFIG_PATH", path)


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """A private Hermes config that no route may rewrite; no env endpoint in the way."""
    for name in (
        "NEXUS_RERANK_LLM_BASE_URL",
        "NEXUS_RERANK_LLM_API_KEY",
        "NEXUS_RERANK_LLM_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.yaml"
    # Byte-genau: auf Windows uebersetzt write_text sonst \n in \r\n.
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
    assert "No AI model connected yet" in hint
    assert "already work" in hint
    assert "connecting one" in hint
    for jargon in ("llm_configured", "NEXUS_", "provider block", "endpoint"):
        assert jargon not in hint
    # Der Agenten-Hinweis nennt den Hermes-Befehl, nicht einen Schluessel.
    assert "hermes model" in body["hermes_model_hint"]
    assert "config.yaml" not in body["hermes_model_hint"]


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


# ── (b) Speichern schreibt NUR die Nexus-Config ───────────────────────────


def test_save_writes_only_nexus_config_and_never_touches_hermes(client, config_file):
    before = config_file.read_bytes()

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
    assert "hermes model" in body["hermes_model_hint"]

    written = json.loads(server.NEXUS_CONFIG_PATH.read_text(encoding="utf-8"))
    assert written["rerank"]["llm"] == {
        "base_url": LOCAL,
        "api_key": "ollama",  # lokaler Platzhalter, kein Geheimnis
        "model": "my-local-model",
    }
    assert written["fuel"] == {
        "base_url": LOCAL,
        "api_key": "ollama",
        "model": "my-local-model",
    }

    # Hermes' config.yaml: byte-gleich, kein Backup daneben, nichts angefasst.
    assert config_file.read_bytes() == before
    assert not list(config_file.parent.glob("config.yaml.bak-*"))
    assert not list(config_file.parent.glob("config.yaml.tmp-*"))

    # Frische Nexus-Datei: kein Backup noetig, aber privat (Schluessel drin).
    # Ein Backup bei bestehender Datei deckt test_save_also_binds_the_fuel_tile ab.
    assert not list(server.NEXUS_CONFIG_PATH.parent.glob("nexus-config.json.bak-*"))
    if os.name != "nt":
        assert stat.S_IMODE(server.NEXUS_CONFIG_PATH.stat().st_mode) == 0o600


def test_save_preserves_existing_nexus_keys_and_rerank_settings(
    client, config_file, tmp_path, monkeypatch
):
    nexus = tmp_path / "nexus-preset.json"
    nexus.write_text(
        json.dumps({
            "embedding_provider": "ollama",
            "trust_level": "trusted",
            "rerank": {"enabled": True, "reranker": "cross-encoder", "pool_k": 7},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    monkeypatch.setenv("NEXUS_CONFIG", str(nexus))

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "my-local-model"},
    )
    assert response.status_code == 200, response.text

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["embedding_provider"] == "ollama"
    assert written["trust_level"] == "trusted"
    assert written["rerank"]["enabled"] is True
    assert written["rerank"]["reranker"] == "cross-encoder"
    assert written["rerank"]["pool_k"] == 7
    assert written["rerank"]["llm"]["model"] == "my-local-model"


def test_save_ignores_existing_hermes_model_and_leaves_it_byte_identical(client, config_file):
    config_file.write_text(
        "model:\n"
        "  default: existing-model\n"
        "  provider: ollama-cloud\n"
        "providers:\n"
        "  ollama-cloud:\n"
        "    base_url: http://old-host:11434/v1\n"
        "    api_key: old-key\n",
        encoding="utf-8",
    )
    before = config_file.read_bytes()

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": "http://new-host:11434/v1", "api_key": "new-key", "model": "new-model"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["model"] == "new-model"

    assert config_file.read_bytes() == before
    written = json.loads(server.NEXUS_CONFIG_PATH.read_text(encoding="utf-8"))
    assert written["rerank"]["llm"] == {
        "base_url": "http://new-host:11434/v1",
        "api_key": "new-key",
        "model": "new-model",
    }


def test_save_creates_a_missing_nexus_config_without_creating_hermes(
    client, tmp_path, monkeypatch
):
    """A fresh, agent-less install has no files — only Nexus' config is created."""
    nexus = tmp_path / "fresh" / ".nexus-memory" / "config.json"
    hermes = tmp_path / "fresh" / ".hermes" / "config.yaml"
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    monkeypatch.setenv("NEXUS_CONFIG", str(nexus))
    monkeypatch.setattr(server, "HERMES_CONFIG_PATH", hermes)

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "m"},
    )
    assert response.status_code == 200, response.text

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["rerank"]["llm"]["model"] == "m"
    assert written["fuel"]["base_url"] == LOCAL
    assert not hermes.exists(), "Hermes' config must never be created by this form"
    assert not list(hermes.parent.glob("config.yaml.bak-*"))
    if os.name != "nt":
        assert stat.S_IMODE(nexus.stat().st_mode) == 0o600


def test_save_with_fuel_off_keeps_rerank_binding_only(client, config_file, tmp_path):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(
        json.dumps({
            "embedding_provider": "ollama",
            "fuel": {"base_url": LOCAL, "api_key": "old", "model": "old"},
        }),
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
    assert written["rerank"]["llm"]["model"] == "my-local-model"
    assert written["embedding_provider"] == "ollama"
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


def test_state_reads_the_saved_own_binding(client, config_file):
    assert client.get("/api/settings/model").json()["configured"] is False
    saved = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "my-local-model"},
    )
    assert saved.status_code == 200, saved.text

    body = client.get("/api/settings/model").json()
    assert body["configured"] is True
    assert body["model"] == "my-local-model"
    assert "hermes model" in body["hermes_model_hint"]


# ── (b2) dasselbe Modell versorgt die Fuel-Kachel ─────────────────────────


def test_save_also_binds_the_fuel_tile(client, config_file, tmp_path, monkeypatch):
    nexus = tmp_path / "nexus-config.json"
    nexus.write_text(
        json.dumps({"embedding_provider": "ollama", "trust_level": "trusted"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    monkeypatch.setenv("NEXUS_CONFIG", str(nexus))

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
    assert written["embedding_provider"] == "ollama"
    assert written["trust_level"] == "trusted"
    if os.name != "nt":
        assert stat.S_IMODE(nexus.stat().st_mode) == 0o600
    assert len(list(tmp_path.glob("nexus-config.json.bak-*"))) == 1

    assert client.get("/api/settings/model").json()["fuel_sorting"] is True
    assert SECRET not in json.dumps(written)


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
    monkeypatch.setenv("NEXUS_CONFIG", str(nexus))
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
    monkeypatch.setenv("NEXUS_CONFIG", str(nexus))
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
    """Ein Eintrag, beide Kacheln: Speichern -> die Kette findet die Station."""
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
    monkeypatch.setenv("NEXUS_FUEL_PAID", "1")
    monkeypatch.setattr(fuel_chain, "NEXUS_CONFIG_PATH", server.NEXUS_CONFIG_PATH)
    monkeypatch.setenv("NEXUS_CONFIG", str(server.NEXUS_CONFIG_PATH))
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
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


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
    assert nexus.read_bytes() == before
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")
    assert not list(config_file.parent.glob("config.yaml.bak-*"))
    assert not list(nexus.parent.glob("nexus-config.json.bak-*"))


def test_wrong_rerank_type_fails_closed_without_echoing_values(client, config_file):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(json.dumps({"rerank": "not-a-mapping"}), encoding="utf-8")
    before = nexus.read_bytes()

    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "api_key": SECRET, "model": "m"},
    )

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "'rerank' is not a mapping" in detail
    assert SECRET not in detail
    assert nexus.read_bytes() == before
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


# ── (c) ungueltige Eingabe -> 400 und Dateien unveraendert ────────────────


@pytest.mark.parametrize(
    "payload",
    [
        {"base_url": "http://host:1/v1", "api_key": "k"},
        {"api_key": "k", "model": "m"},
        {"base_url": "ftp://host/v1", "api_key": "k", "model": "m"},
        {"base_url": "http://remote.example/v1", "model": "m"},
        {"base_url": "http://host/v1", "api_key": "k", "model": 42},
        {"base_url": LOCAL, "model": "m", "fuel_sorting": "yes"},
        {"base_url": LOCAL, "model": "m", "fuel_flat": "yes"},
        {},
    ],
)
def test_invalid_input_is_400_and_both_files_stay_untouched(
    client, config_file, payload
):
    before_hermes = config_file.read_bytes()
    nexus_path = server.NEXUS_CONFIG_PATH
    before_nexus = nexus_path.read_bytes() if nexus_path.exists() else None

    response = client.post("/api/settings/model", headers=HEADERS, json=payload)

    assert response.status_code == 400, response.text
    assert "invalid input" in response.json()["detail"]
    assert config_file.read_bytes() == before_hermes
    assert not list(config_file.parent.glob("config.yaml.bak-*"))
    assert (nexus_path.read_bytes() if nexus_path.exists() else None) == before_nexus


def test_write_failure_echoes_no_secret_and_leaves_hermes_alone(
    client, config_file, monkeypatch
):
    def _boom(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(server, "_write_nexus_model_binding", _boom)
    before = config_file.read_bytes()
    response = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "api_key": SECRET, "model": "m"},
    )
    assert response.status_code == 500
    assert SECRET not in response.json()["detail"]
    assert "OSError" in response.json()["detail"]
    assert config_file.read_bytes() == before


def test_mutation_routes_need_the_dashboard_header(client, config_file):
    before = config_file.read_bytes()
    body = {"base_url": LOCAL, "model": "m"}

    assert client.post("/api/settings/model", json=body).status_code == 403
    assert client.post("/api/settings/model/test", json=body).status_code == 403
    assert client.post("/api/settings/rerank", json={"enabled": True}).status_code == 403
    assert config_file.read_bytes() == before


def test_old_hermes_writer_is_gone():
    assert not hasattr(server, "_write_model_binding")
    assert not hasattr(server, "_write_rerank_flag")


# ── (d) der Test-Knopf meldet ehrlich ─────────────────────────────────────


def test_test_button_reports_a_dead_address(client, config_file):
    port = _free_port()
    before = config_file.read_bytes()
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
    assert config_file.read_bytes() == before
    assert not server.NEXUS_CONFIG_PATH.exists()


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


def test_the_test_button_never_forwards_the_key_across_a_redirect(client, config_file):
    """Ein 302 auf einen anderen Server darf den Bearer-Schluessel nicht mitnehmen."""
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


# ── (e) Recall-Toggle schreibt nur die Nexus-Config ───────────────────────


def test_rerank_toggle_writes_only_nexus_config(client, config_file):
    before_hermes = config_file.read_bytes()
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(
        json.dumps({"embedding_provider": "ollama"}),
        encoding="utf-8",
    )

    response = client.post(
        "/api/settings/rerank", headers=HEADERS, json={"enabled": True}
    )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is True

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["rerank"]["enabled"] is True
    assert written["embedding_provider"] == "ollama"
    assert config_file.read_bytes() == before_hermes
    assert not list(config_file.parent.glob("config.yaml.bak-*"))
    assert len(list(nexus.parent.glob("nexus-config.json.bak-*"))) == 1

    response = client.post(
        "/api/settings/rerank", headers=HEADERS, json={"enabled": False}
    )
    assert response.status_code == 200, response.text
    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["rerank"]["enabled"] is False
    assert config_file.read_bytes() == before_hermes


def test_rerank_toggle_preserves_existing_llm_binding(client, config_file):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(
        json.dumps({
            "rerank": {
                "llm": {"base_url": LOCAL, "api_key": "k", "model": "m"},
                "pool_k": 9,
            }
        }),
        encoding="utf-8",
    )

    response = client.post(
        "/api/settings/rerank", headers=HEADERS, json={"enabled": True}
    )
    assert response.status_code == 200, response.text

    written = json.loads(nexus.read_text(encoding="utf-8"))
    assert written["rerank"]["llm"] == {
        "base_url": LOCAL, "api_key": "k", "model": "m",
    }
    assert written["rerank"]["pool_k"] == 9
    assert written["rerank"]["enabled"] is True
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


def test_rerank_toggle_keeps_hermes_enabled_when_own_llm_was_saved(
    client, config_file
):
    """Speichern des Modells darf den Schalter aus Hermes nicht verdecken."""
    # BASE_CONFIG hat nexus-memory.rerank: true; eigenes rerank nur mit llm.
    saved = client.post(
        "/api/settings/model",
        headers=HEADERS,
        json={"base_url": LOCAL, "model": "m"},
    )
    assert saved.status_code == 200, saved.text
    # load_rerank_config liest Hermes' Schalter, weil die eigene Datei
    # enabled nicht gesetzt hat.
    assert client.get("/api/settings/model").json()["fuel_sorting"] is True
    assert client.get("/api/settings/rerank").json()["enabled"] is True


@pytest.mark.parametrize("payload", [{}, {"enabled": "yes"}, [], None])
def test_rerank_toggle_invalid_is_400_and_untouched(client, config_file, payload):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text(json.dumps({"rerank": {"enabled": False}}), encoding="utf-8")
    before = nexus.read_bytes()

    response = client.post("/api/settings/rerank", headers=HEADERS, json=payload)
    assert response.status_code == 400, response.text
    assert nexus.read_bytes() == before
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


def test_rerank_toggle_corrupt_nexus_config_fails_closed(client, config_file):
    nexus = server.NEXUS_CONFIG_PATH
    nexus.write_text("{ broken", encoding="utf-8")
    before = nexus.read_bytes()

    response = client.post(
        "/api/settings/rerank", headers=HEADERS, json={"enabled": True}
    )
    assert response.status_code == 500
    assert "corrupt" in response.json()["detail"]
    assert nexus.read_bytes() == before
    assert config_file.read_bytes() == BASE_CONFIG.encode("utf-8")


# ── (f) Flatrate-Haken und Monatszaehler-Reset ─────────────────────────────


@pytest.mark.parametrize("value", [True, False])
def test_fuel_binding_writes_the_explicit_flat_value(tmp_path, monkeypatch, value):
    nexus = tmp_path / "nexus-config.json"
    monkeypatch.setattr(server, "NEXUS_CONFIG_PATH", nexus)
    monkeypatch.setenv("NEXUS_CONFIG", str(nexus))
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
    monkeypatch.setenv("NEXUS_CONFIG", str(nexus))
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
