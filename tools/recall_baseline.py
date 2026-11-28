#!/usr/bin/env python3
"""Den heutigen Suchstand einfrieren, bevor sich etwas aendert.

Liest eine Fragen-Datei und fragt den laufenden Nexus-Dienst nach den Treffern —
**nur lesend** (MCP ``tools/call`` auf ``nexus_recall``). Je Frage landen die
Top-``limit`` Treffer mit Kennung, Rang, Punktzahl und Herkunft in der
Ausgabedatei, dazu die verwendete Konfiguration (Dienst-URL, Embedding-Name,
Reranker an/aus, Zeitstempel) und ein Fingerabdruck des Ergebnisteils.

Warum der Fingerabdruck: derselbe Aufruf muss zweimal dasselbe liefern, sonst
taugt die Messung nichts (ein Reranker mit Zufall, ein schwaemmender Index
oder eine unstetige Sortierung faellt damit sofort auf).

Fragen-Datei (JSON): eine Liste oder ``{"questions": [...]}`` mit
``{"question": "...", "target": "<kennung>"}`` je Eintrag; ``target`` ist die
Kennung, die als richtig gilt (darf fehlen).

Aufruf:
    python3 tools/recall_baseline.py --questions fragen.json --out stand-2026-11-28.json
    python3 tools/recall_baseline.py --questions fragen.json --out neu.json --gegen alt.json

Ohne ``--questions`` oder mit leerer Datei bricht das Werkzeug mit Hinweis ab —
es erfindet keine Fragen.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_SERVICE = os.environ.get("NEXUS_SERVICE_URL", "http://127.0.0.1:9122")
DEFAULT_LIMIT = 10
TIMEOUT = 30.0


class ServiceError(RuntimeError):
    """Der Dienst antwortet nicht oder nicht wie ein MCP-Server."""


# ── MCP (Streamable HTTP): initialize, dann tools/call ─────────────────────

class McpClient:
    """Minimaler MCP-Client ueber HTTP — nur so viel, wie eine Abfrage braucht."""

    def __init__(self, base: str, path: str = "/mcp", timeout: float = TIMEOUT):
        self.url = base.rstrip("/") + path
        self.timeout = timeout
        self.session = ""
        self._id = 0

    def _post(self, payload: dict, expect_session: bool = False) -> dict:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, **payload}
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                session = response.headers.get("Mcp-Session-Id", "")
                if expect_session and session:
                    self.session = session
                body = response.read().decode("utf-8", "replace")
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raise ServiceError("HTTP %s von %s: %s"
                               % (exc.code, self.url, exc.read()[:200]))
        except Exception as exc:
            raise ServiceError("Dienst %s nicht erreichbar: %s" % (self.url, exc))
        return _parse_body(body, content_type)

    def initialize(self) -> None:
        answer = self._post({"method": "initialize", "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "recall-baseline", "version": "1.0"},
        }}, expect_session=True)
        if "result" not in answer:
            raise ServiceError("initialize ohne result: %s" % json.dumps(answer)[:200])
        self._post({"method": "notifications/initialized", "params": {}})

    def call_tool(self, name: str, arguments: dict):
        answer = self._post({"method": "tools/call",
                             "params": {"name": name, "arguments": arguments}})
        if "error" in answer:
            raise ServiceError("tools/call %s: %s"
                               % (name, json.dumps(answer["error"])[:200]))
        return answer.get("result")


def _parse_body(body: str, content_type: str) -> dict:
    """JSON oder SSE (``data: {...}``) — der Dienst darf beides liefern."""
    if not (body or "").strip():
        return {}                     # 202 auf eine Benachrichtigung
    if "text/event-stream" in (content_type or "") or body.lstrip().startswith("event:"):
        for line in body.splitlines():
            if line.startswith("data:"):
                chunk = line[len("data:"):].strip()
                if chunk and chunk != "[DONE]":
                    try:
                        return json.loads(chunk)
                    except ValueError:
                        continue
        raise ServiceError("SSE-Antwort ohne JSON-Daten")
    try:
        return json.loads(body)
    except ValueError:
        raise ServiceError("Antwort ist kein JSON: %s" % body[:200])


def _hits_from(result) -> list:
    """``tools/call`` liefert ``content[0].text`` mit JSON — oder direkt Text."""
    if not isinstance(result, dict):
        return []
    content = result.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                try:
                    data = json.loads(part["text"])
                except ValueError:
                    continue
                return _hits_from(data)
    if isinstance(result, list):
        return result
    for key in ("hits", "results", "memories"):
        if isinstance(result.get(key), list):
            return result[key]
    return []


# ── Fragen, Konfiguration, Fingerabdruck ───────────────────────────────────

def load_questions(path: str) -> list:
    """Die Fragen aus der Datei — leer heisst: nichts zu messen."""
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, dict):
        data = data.get("questions") or []
    if not isinstance(data, list):
        raise ValueError("Fragen-Datei muss eine Liste sein (oder {questions: [...]})")
    out = []
    for entry in data:
        if isinstance(entry, str) and entry.strip():
            out.append({"question": entry.strip(), "target": ""})
        elif isinstance(entry, dict) and str(entry.get("question") or "").strip():
            out.append({"question": str(entry["question"]).strip(),
                        "target": str(entry.get("target") or "").strip()})
    return out


def config_snapshot(base: str, limit: int, questions: str) -> dict:
    """Was den Stand ausmacht — inklusive Embedding-Name, wenn er sich zeigt."""
    snapshot = {
        "service": base,
        "recall_limit": limit,
        "reranker": os.environ.get("NEXUS_RERANK", ""),
        "embedding_model": "",
        "questions_file": str(questions),
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        health = json.loads(urllib.request.urlopen(
            base.rstrip("/") + "/healthz", timeout=5).read().decode("utf-8"))
        snapshot["service_health"] = health
    except Exception as exc:
        snapshot["service_health"] = {"error": str(exc)}
    # Der Embedding-Name steht nur in der Antwort auf /embed — ein kurzer
    # Tastaufruf, lesend, veraendert nichts.
    try:
        payload = json.dumps({"text": "baseline probe", "is_query": True}).encode()
        key = _service_key()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["x-nexus-service-key"] = key
        answer = json.loads(urllib.request.urlopen(
            urllib.request.Request(base.rstrip("/") + "/embed", data=payload,
                                   headers=headers, method="POST"),
            timeout=20).read().decode("utf-8"))
        snapshot["embedding_model"] = str(answer.get("model") or "")
        snapshot["embedding_dim"] = answer.get("dim")
    except Exception as exc:
        snapshot["embedding_model"] = "unbekannt (%s)" % exc
    return snapshot


def _service_key() -> str:
    for candidate in (os.environ.get("NEXUS_SERVICE_AUTH_KEY", ""),
                      os.path.expanduser("~/.nexus-memory/service_auth.key")):
        if not candidate:
            continue
        if os.path.isfile(candidate):
            try:
                return Path(candidate).read_text(encoding="utf-8").strip()
            except OSError:
                continue
        else:
            return candidate.strip()
    return ""


def fingerprint(results: list) -> str:
    """Fingerabdruck des Messwerts: gleiche Treffer, gleiche Reihenfolge."""
    shape = [[h.get("id"), h.get("rank"), h.get("score")] for h in results]
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()[:16]


def collect(client, questions: list, limit: int) -> list:
    rows = []
    for entry in questions:
        started = time.monotonic()
        result = client.call_tool("nexus_recall", {"query": entry["question"],
                                                   "limit": limit})
        dauer = time.monotonic() - started
        hits = []
        for rank, hit in enumerate(_hits_from(result)[:limit], start=1):
            if not isinstance(hit, dict):
                continue
            payload = hit.get("payload") if isinstance(hit.get("payload"), dict) else {}
            hits.append({
                "rank": rank,
                "id": str(hit.get("id") or payload.get("id") or ""),
                "score": hit.get("score"),
                "category": payload.get("category"),
                "target_hit": bool(entry["target"]) and
                               str(hit.get("id") or payload.get("id") or "") == entry["target"],
            })
        rows.append({"question": entry["question"], "target": entry["target"],
                     "hits": hits, "duration_s": round(dauer, 3)})
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Suchstand einfrieren (nur lesend).")
    ap.add_argument("--questions", required=False, default="",
                    help="JSON: Liste von {question, target}")
    ap.add_argument("--out", default="", help="Zieldatei (JSON)")
    ap.add_argument("--service", default=DEFAULT_SERVICE, help="Dienst-URL")
    ap.add_argument("--path", default="/mcp", help="MCP-Pfad am Dienst")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--gegen", default="", help="frueheren Stand vergleichen")
    args = ap.parse_args(argv)

    if not args.questions:
        print("Kein --questions uebergeben: es gibt noch keine Fragen, also wird "
              "auch nichts gemessen. Erwartet wird eine JSON-Datei mit "
              "[{'question': '...', 'target': '<kennung>'}] — ein blosses "
              "Textfeld oder eine leere Liste bricht ebenso ab.", file=sys.stderr)
        return 2
    if not Path(args.questions).exists():
        print("FEHLER: Fragen-Datei fehlt: %s" % args.questions, file=sys.stderr)
        return 2
    questions = load_questions(args.questions)
    if not questions:
        print("FEHLER: %s enthaelt keine Fragen — nichts zu messen."
              % args.questions, file=sys.stderr)
        return 2

    out = Path(args.out or "recall-baseline-%s.json"
               % time.strftime("%Y%m%d-%H%M%S"))
    client = McpClient(args.service, args.path)
    try:
        client.initialize()
        rows = collect(client, questions, max(1, args.limit))
    except ServiceError as exc:
        print("FEHLER: %s" % exc, file=sys.stderr)
        return 1

    dokument = {"config": config_snapshot(args.service, args.limit, args.questions),
                "results": rows,
                "fingerprint": fingerprint([h for row in rows for h in row["hits"]])}
    out.write_text(json.dumps(dokument, ensure_ascii=False, indent=2, sort_keys=True),
                   encoding="utf-8")
    print("%d Frage(n) gemessen, Stand geschrieben: %s" % (len(rows), out))
    print("Fingerabdruck: %s" % dokument["fingerprint"])

    if args.gegen:
        alt = json.loads(Path(args.gegen).read_text(encoding="utf-8"))
        if alt.get("fingerprint") == dokument["fingerprint"]:
            print("Gleich wie %s — die Messung ist wiederholbar." % args.gegen)
            return 0
        print("UNTERSCHIED zu %s: %s vs %s"
              % (args.gegen, alt.get("fingerprint"), dokument["fingerprint"]),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
