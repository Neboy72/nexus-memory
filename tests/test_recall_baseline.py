"""Das Messgeraet fuer den Suchstand: schreibt eine Datei, ist wiederholbar.

Gegen einen Attrappen-Dienst (MCP ueber HTTP), damit die Pruefung nichts an
der laufenden Sammlung anfasst.
"""
from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "recall_baseline.py"


def _load():
    spec = importlib.util.spec_from_file_location("recall_baseline", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


baseline = _load()

HITS = [
    {"id": "aaa", "score": 0.91, "payload": {"id": "aaa", "category": "fact"}},
    {"id": "bbb", "score": 0.42, "payload": {"id": "bbb", "category": "rule"}},
]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, payload, status=200, extra_headers=None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            return self._json({"status": "ok", "qdrant": True})
        self._json({"error": "nein"}, status=404)

    def do_POST(self):
        laenge = int(self.headers.get("Content-Length") or 0)
        anfrage = json.loads(self.rfile.read(laenge) or b"{}")
        if self.path == "/embed":
            return self._json({"model": "test-embed", "dim": 8, "embedding": [0.1]})
        if self.path != "/mcp":
            return self._json({"error": "nein"}, status=404)
        methode = anfrage.get("method")
        if methode == "initialize":
            return self._json({"jsonrpc": "2.0", "id": anfrage.get("id"),
                               "result": {"protocolVersion": "2024-11-05",
                                          "capabilities": {}}},
                              extra_headers={"Mcp-Session-Id": "sitzung-1"})
        if methode == "notifications/initialized":
            return self._json({}, status=202)
        if methode == "tools/list":
            return self._json({"jsonrpc": "2.0", "id": anfrage.get("id"),
                               "result": {"tools": [{"name": "recall"}]}})
        if methode == "tools/call":
            return self._json({"jsonrpc": "2.0", "id": anfrage.get("id"),
                               "result": {"content": [{"type": "text",
                                          "text": json.dumps({"hits": HITS})}]}})
        self._json({"error": "unbekannt"}, status=400)


@pytest.fixture(autouse=True)
def _schluessel(monkeypatch):
    """Jeder Aufruf braucht den Agentenschluessel — in den Tests ein Platzhalter."""
    monkeypatch.setenv("NEXUS_AGENT_KEY", "test-agent-key")


@pytest.fixture()
def dienst():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % server.server_address[1]
    server.shutdown()


def _fragen(tmp_path):
    path = tmp_path / "fragen.json"
    path.write_text(json.dumps([
        {"question": "Wie sichere ich Nexus auf die Synology?", "target": "aaa"},
        {"question": "Welche Rolle hat Kiosha?", "target": ""},
    ]), encoding="utf-8")
    return path


def test_writes_a_baseline_file(dienst, tmp_path):
    out = tmp_path / "stand.json"
    rc = baseline.main(["--questions", str(_fragen(tmp_path)), "--out", str(out),
                        "--service", dienst])
    assert rc == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert len(doc["results"]) == 2
    first = doc["results"][0]
    assert first["hits"][0]["id"] == "aaa" and first["hits"][0]["rank"] == 1
    assert first["hits"][0]["target_hit"] is True
    assert doc["config"]["embedding_model"] == "test-embed"
    assert doc["config"]["service"] == dienst
    assert len(doc["fingerprint"]) == 16


def test_two_runs_are_identical(dienst, tmp_path):
    fragen = str(_fragen(tmp_path))
    eins, zwei = tmp_path / "a.json", tmp_path / "b.json"
    assert baseline.main(["--questions", fragen, "--out", str(eins), "--service", dienst]) == 0
    assert baseline.main(["--questions", fragen, "--out", str(zwei), "--service", dienst]) == 0
    a = json.loads(eins.read_text(encoding="utf-8"))
    b = json.loads(zwei.read_text(encoding="utf-8"))
    assert a["fingerprint"] == b["fingerprint"], "die Messung ist nicht wiederholbar"
    # Die Laufzeit je Frage ist Messwert, aber kein Teil der Messung: sie darf
    # sich unterscheiden, die Treffer nicht.
    def ohne_dauer(doc):
        return [{k: v for k, v in row.items() if k != "duration_s"}
                for row in doc["results"]]
    assert ohne_dauer(a) == ohne_dauer(b), "die Treffer unterscheiden sich zwischen Laeufen"
    assert a["config"]["captured_at"] and b["config"]["captured_at"]


def test_compare_against_an_earlier_run(dienst, tmp_path):
    fragen = str(_fragen(tmp_path))
    alt, neu = tmp_path / "alt.json", tmp_path / "neu.json"
    assert baseline.main(["--questions", fragen, "--out", str(alt), "--service", dienst]) == 0
    assert baseline.main(["--questions", fragen, "--out", str(neu), "--service", dienst,
                          "--gegen", str(alt)]) == 0


def test_without_questions_it_stops_with_a_hint(capsys):
    assert baseline.main(["--out", "/tmp/x.json"]) == 2
    assert "Kein --questions" in capsys.readouterr().err


def test_without_a_key_it_stops_before_the_first_call(tmp_path, capsys, monkeypatch):
    """Kein Schluessel: klare Meldung, kein 401 mitten im Lauf."""
    monkeypatch.delenv("NEXUS_AGENT_KEY", raising=False)
    monkeypatch.setenv("NEXUS_AGENT_HARNESS", "gibt-es-nicht")
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path))
    out = tmp_path / "stand.json"
    assert baseline.main(["--questions", str(_fragen(tmp_path)), "--out", str(out),
                          "--service", "http://127.0.0.1:9"]) == 2
    err = capsys.readouterr().err
    assert "kein Agentenschluessel" in err and "401" in err, err
    assert "agent_keys/gibt-es-nicht.key" in err, err
    assert not out.exists(), "es wurde trotzdem gemessen"


def test_a_denied_recall_is_an_error_not_zero_hits(tmp_path, capsys, monkeypatch):
    """Der Dienst darf "nicht erlaubt" sagen — das ist kein leeres Ergebnis."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, payload, status=200, extra=None):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._json({"status": "ok"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/embed":
                return self._json({"model": "m", "dim": 2})
            if req.get("method") == "initialize":
                return self._json({"jsonrpc": "2.0", "id": req.get("id"),
                                   "result": {"protocolVersion": "2024-11-05"}},
                                  extra={"Mcp-Session-Id": "s"})
            if req.get("method") == "tools/list":
                return self._json({"jsonrpc": "2.0", "id": req.get("id"),
                                   "result": {"tools": [{"name": "recall"}]}})
            if req.get("method") == "tools/call":
                text = json.dumps({"status": "denied", "error": "not permitted: nexus_recall",
                                   "role": "work"})
                return self._json({"jsonrpc": "2.0", "id": req.get("id"),
                                   "result": {"content": [{"type": "text", "text": text}],
                                              "isError": False}})
            self._json({}, status=202)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        out = tmp_path / "stand.json"
        rc = baseline.main(["--questions", str(_fragen(tmp_path)), "--out", str(out),
                            "--service", "http://127.0.0.1:%d" % server.server_address[1]])
        assert rc == 1, "eine Ablehnung darf nicht als Erfolg durchgehen"
        err = capsys.readouterr().err
        assert "not permitted: nexus_recall" in err and "work" not in err.split("Dienst lehnt")[0]
        assert not out.exists()
    finally:
        server.shutdown()


def test_an_unknown_tool_stops_with_the_list(dienst, tmp_path, capsys):
    """Der Werkzeugname wird geprueft, nicht angenommen."""
    out = tmp_path / "stand.json"
    rc = baseline.main(["--questions", str(_fragen(tmp_path)), "--out", str(out),
                        "--service", dienst, "--tool", "nexus_recall"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "kein Werkzeug 'nexus_recall'" in err and "recall" in err, err
    assert not out.exists(), "trotz unbekanntem Werkzeug wurde geschrieben"
