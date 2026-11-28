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
        if methode == "tools/call":
            return self._json({"jsonrpc": "2.0", "id": anfrage.get("id"),
                               "result": {"content": [{"type": "text",
                                          "text": json.dumps({"hits": HITS})}]}})
        self._json({"error": "unbekannt"}, status=400)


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
