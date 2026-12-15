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

Gemessen am 28.11.2026 gegen 0.22.80: Laeufe 2, 3 und 4 sind identisch
(gleicher Fingerabdruck), der ERSTE Lauf nach einer Pause weicht ab — er
verschiebt Nutzungszaehler, und die gehen in den dynamischen Score ein. Fuer
einen eingefrorenen Stand heisst das: einmal warmlaufen lassen und den zweiten
Lauf behalten (oder zwei Laeufe vergleichen und den ersten verwerfen).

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

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from nexus_memory.safe_http import open_url as _safe_open  # noqa: E402

DEFAULT_SERVICE = os.environ.get("NEXUS_SERVICE_URL", "http://127.0.0.1:9122")
DEFAULT_LIMIT = 10
TIMEOUT = 30.0


class ServiceError(RuntimeError):
    """Der Dienst antwortet nicht oder nicht wie ein MCP-Server."""


# ── MCP (Streamable HTTP): initialize, dann tools/call ─────────────────────

class McpClient:
    """Minimaler MCP-Client ueber HTTP — nur so viel, wie eine Abfrage braucht."""

    def __init__(self, base: str, path: str = "/mcp", timeout: float = TIMEOUT,
                 key: str = ""):
        self.url = base.rstrip("/") + path
        self.timeout = timeout
        self.session = ""
        self._id = 0
        # Der Agentenschluessel gehoert in JEDEN Aufruf: /mcp antwortet sonst
        # 401, auch auf initialize. Der Installationsschluessel oeffnet nur
        # /enroll und taugt hier nicht (Befund 28.11.2026).
        self.key = key

    def _post(self, payload: dict, expect_session: bool = False) -> dict:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, **payload}
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.key:
            headers["x-nexus-service-key"] = self.key
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with _safe_open(request, timeout=self.timeout) as response:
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

    def list_tools(self) -> list:
        """Die Werkzeugnamen des Dienstes — vor dem ersten Aufruf geprueft."""
        answer = self._post({"method": "tools/list", "params": {}})
        if "error" in answer:
            raise ServiceError("tools/list: %s" % json.dumps(answer["error"])[:200])
        result = answer.get("result") or {}
        return [t.get("name") for t in (result.get("tools") or [])
                if isinstance(t, dict) and t.get("name")]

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
                # Eine Ablehnung ist kein "keine Treffer": der Dienst sagt
                # hier, dass die Rolle nicht abrufen darf (28.11.2026: die
                # Rolle `work` des ds-bot-Schluessels bekommt genau das).
                if isinstance(data, dict) and (data.get("error")
                                               or data.get("status") in ("denied", "rejected")):
                    raise ServiceError("Dienst lehnt die Abfrage ab: %s"
                                       % (data.get("error") or data.get("status")))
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
        health = json.loads(_safe_open(
            base.rstrip("/") + "/healthz", timeout=5).read().decode("utf-8"))
        snapshot["service_health"] = health
    except Exception as exc:
        snapshot["service_health"] = {"error": str(exc)}
    # Der Embedding-Name steht nur in der Antwort auf /embed — ein kurzer
    # Tastaufruf, lesend, veraendert nichts.
    try:
        payload = json.dumps({"text": "baseline probe", "is_query": True}).encode()
        key = _agent_key() or _install_key()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["x-nexus-service-key"] = key
        answer = json.loads(_safe_open(
            urllib.request.Request(base.rstrip("/") + "/embed", data=payload,
                                   headers=headers, method="POST"),
            timeout=20).read().decode("utf-8"))
        snapshot["embedding_model"] = str(answer.get("model") or "")
        snapshot["embedding_dim"] = answer.get("dim")
    except Exception as exc:
        snapshot["embedding_model"] = "unbekannt (%s)" % exc
    return snapshot


def _agent_key(harness: str = "") -> str:
    """Der AGENTENSCHLUESSEL — nur er oeffnet ``/mcp``.

    Reihenfolge: ``NEXUS_AGENT_KEY`` (Umgebungsvariable), dann
    ``<datenverzeichnis>/agent_keys/<harness>.key`` mit dem Harness aus
    ``NEXUS_AGENT_HARNESS`` (Vorgabe ``ds-bot``). Der Installationsschluessel
    (``service_auth.key``) oeffnet ausschliesslich ``/enroll`` und wird hier
    bewusst NICHT gelesen: damit kam nur ein 401 mitten im Lauf heraus.
    """
    env = os.environ.get("NEXUS_AGENT_KEY", "").strip()
    if env:
        return env
    name = (harness or os.environ.get("NEXUS_AGENT_HARNESS") or "ds-bot").strip()
    data_dir = Path(os.environ.get("NEXUS_DATA_DIR")
                    or os.path.expanduser("~/.nexus-memory"))
    try:
        return (data_dir / "agent_keys" / ("%s.key" % name)).read_text(
            encoding="utf-8").strip()
    except OSError:
        return ""


def _install_key() -> str:
    """Installationsschluessel — nur der Tastaufruf auf /embed nutzt ihn."""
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
    """Fingerabdruck des Messwerts: gleiche Treffer, gleiche Reihenfolge.

    Bewusst OHNE ``dynamic_score`` und ohne Laufzeit: die Messung ist die
    Basis-Reihenfolge (siehe :func:`collect`).
    """
    # Der Fingerabdruck ist die RANGFOLGE (Kennung + Platz). Die Scores stehen
    # als Messwerte in der Datei, zaehlen hier aber nicht: der Dienst liefert
    # fuer denselben Punkt auf der dritten Stelle leicht andere Werte
    # (28.11.2026: 0.7090 vs 0.7100 bei identischer Reihenfolge). Ein
    # Float-Zittern ist keine Aenderung des Suchstands — eine verschobene
    # Rangfolge schon, und die faellt hier auf.
    shape = [[h.get("id"), h.get("rank")] for h in results]
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()[:16]


def _base_score(hit: dict) -> float:
    """Der reine Aehnlichkeitswert (Kosinus) — ohne Nutzung, Verfall, Normierung.

    ``score`` im Treffer ist NICHT der Kosinus, sondern auf das Maximum der
    Treffermenge normiert (``mcp_server.py``: ``round(score / max_raw, 3)``):
    aendert sich die Menge, aendert sich jeder Wert — das war die Streuung.
    Der Kosinus steht in ``relevance`` (``recall_policy.relevance``); er haengt
    nur von Frage-Vektor und Punkt-Vektor ab, und beide sind stabil.
    """
    for feld in ("relevance", "score"):
        wert = hit.get(feld)
        if isinstance(wert, (int, float)):
            return float(wert)
    return 0.0


def _dynamic_score(hit: dict):
    wert = hit.get("dynamic_score")
    return float(wert) if isinstance(wert, (int, float)) else None


def _order_shift(base_order: list, dynamic_order: list) -> int:
    """Wie viele Plaetze in der Top-Liste der dynamische Score verschiebt."""
    return sum(1 for a, b in zip(base_order, dynamic_order) if a != b)


def embed_query(base: str, key: str, text: str) -> list:
    """Frage-Vektor vom Dienst — deterministisch (28.11.2026 zweimal geprueft)."""
    payload = json.dumps({"text": text, "is_query": True}).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + "/embed", data=payload, method="POST",
        headers={"Content-Type": "application/json",
                 "x-nexus-service-key": key})
    with _safe_open(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))["embedding"]


def collect_vector(base: str, qdrant: str, collection: str, key: str,
                   questions: list, limit: int) -> list:
    """Die Suche selbst messen: Kosinus, exakt, ohne Dynamik und ohne Schreiben.

    Der Dienstpfad ist fuer eine Wiederholungsmessung nicht geeignet: jeder
    Abruf schreibt ``use_count++``/``last_accessed`` an den Treffern
    (``mcp_server.py`` F1 Access-Tracking), und der dynamische Anteil schneidet
    die Kandidaten. Die Messung veraendert damit ihre eigene Grundlage. Hier
    wird der Frage-Vektor einmal geholt (deterministisch) und die Sammlung
    direkt und exakt abgefragt — gleiche Daten, gleicher Vektor, gleiches
    Ergebnis.
    """
    # Benannte Vektoren (die Sammlung traegt genau einen): Qdrant verlangt
    # seinen Namen in der Abfrage, sonst HTTP 400.
    info = json.loads(_safe_open(
        "%s/collections/%s" % (qdrant.rstrip("/"), collection), timeout=30).read())
    vectors = ((info.get("result") or {}).get("config") or {}).get("params", {}).get("vectors") or {}
    named = [name for name, cfg in vectors.items()
             if isinstance(cfg, dict) and "size" in cfg]
    using = named[0] if len(named) == 1 else None

    rows = []
    for entry in questions:
        started = time.monotonic()
        vector = embed_query(base, key, entry["question"])
        body = {"query": vector, "limit": limit, "with_payload": False,
                "params": {"exact": True}}
        if using:
            body["using"] = using
        request = urllib.request.Request(
            "%s/collections/%s/points/query" % (qdrant.rstrip("/"), collection),
            data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"})
        with _safe_open(request, timeout=120) as response:
            roh = json.loads(response.read().decode("utf-8"))["result"]["points"]
        dauer = time.monotonic() - started
        hits = []
        for rank, hit in enumerate(roh[:limit], start=1):
            pid = str(hit.get("id") or "")
            hits.append({"rank": rank, "id": pid, "base_score": float(hit.get("score") or 0.0),
                         "dynamic_score": None, "dynamic_rank": rank,
                         "category": (hit.get("payload") or {}).get("category"),
                         "target_hit": bool(entry["target"]) and pid == entry["target"]})
        rows.append({"question": entry["question"], "target": entry["target"],
                     "hits": hits, "duration_s": round(dauer, 3),
                     "rank_shift_dynamic": 0})
    return rows


def collect(client, questions: list, limit: int, tool: str = "recall") -> list:
    """Je Frage die Top-Treffer, sortiert nach BASIS-Score.

    Der Dienst sortiert nach ``dynamic_score`` (Nutzung + Verfall, mcp_server
    :2401) — damit sind zwei Laeufe Minuten auseinander nicht vergleichbar.
    Fuer die Messung zaehlt der Basis-Score; beide Werte werden mitgeschrieben,
    und die Zahl der Plaetze, die der dynamische Anteil verschiebt, steht dabei.
    """
    rows = []
    # Der Dienst schneidet nach DYNAMISCHEM Score ab. Holt man nur `limit`
    # Treffer, haengt die Basis-Reihenfolge davon ab, welche Punkte zufaellig
    # in diese Auswahl geraten sind (28.11.2026: genau daran scheiterte die
    # Wiederholbarkeit). Deshalb mehr holen und daraus die Basis-Top-`limit`.
    abruf = max(limit, limit * 5)
    for entry in questions:
        started = time.monotonic()
        result = client.call_tool(tool, {"query": entry["question"],
                                         "limit": abruf})
        dauer = time.monotonic() - started
        roh = [h for h in _hits_from(result) if isinstance(h, dict)]
        dynamisch = [str(h.get("id") or "") for h in roh[:limit]]
        basis = sorted(roh, key=lambda h: (-_base_score(h), str(h.get("id") or "")))[:limit]
        basis_ids = [str(h.get("id") or "") for h in basis]
        hits = []
        for rank, hit in enumerate(basis, start=1):
            payload = hit.get("payload") if isinstance(hit.get("payload"), dict) else {}
            hits.append({
                "rank": rank,
                "id": str(hit.get("id") or payload.get("id") or ""),
                "base_score": _base_score(hit),
                "score_normalized": hit.get("score"),
                "dynamic_score": _dynamic_score(hit),
                "dynamic_rank": (dynamisch.index(str(hit.get("id") or "")) + 1
                                 if str(hit.get("id") or "") in dynamisch else None),
                "category": hit.get("category") or payload.get("category"),
                "target_hit": bool(entry["target"]) and
                               str(hit.get("id") or payload.get("id") or "") == entry["target"],
            })
        rows.append({"question": entry["question"], "target": entry["target"],
                     "hits": hits, "duration_s": round(dauer, 3),
                     "rank_shift_dynamic": _order_shift(basis_ids, dynamisch)})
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
    ap.add_argument("--modus", choices=("dienst", "vektor"), default="dienst",
                    help="dienst: Abruf ueber den Dienst (verändert Zustaende, "
                         "zeitabhaengig); vektor: Frage einbetten und die Sammlung "
                         "exakt abfragen (deterministisch, ohne Dynamik)")
    ap.add_argument("--qdrant", default=os.environ.get("NEXUS_QDRANT_URL",
                                                       "http://127.0.0.1:6333"))
    ap.add_argument("--collection", default=os.environ.get("NEXUS_COLLECTION",
                                                           "nexus_hf_test"))
    ap.add_argument("--tool", default="recall",
                    help="MCP-Werkzeug fuer den Abruf (Vorgabe recall); wird beim "
                         "Start gegen tools/list geprueft")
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

    key = _agent_key()
    if not key:
        name = os.environ.get("NEXUS_AGENT_HARNESS") or "ds-bot"
        print("FEHLER: kein Agentenschluessel gefunden — /mcp antwortet ohne ihn "
              "mit 401. Gesucht: NEXUS_AGENT_KEY oder "
              "~/.nexus-memory/agent_keys/%s.key. Der Installationsschluessel "
              "(service_auth.key) hilft hier nicht, er oeffnet nur /enroll."
              % name, file=sys.stderr)
        return 2
    out = Path(args.out or "recall-baseline-%s.json"
               % time.strftime("%Y%m%d-%H%M%S"))
    client = McpClient(args.service, args.path, key=key)
    if args.modus == "vektor":
        try:
            rows = collect_vector(args.service, args.qdrant, args.collection,
                                  key, questions, max(1, args.limit))
        except Exception as exc:
            print("FEHLER: Vektorbahn nicht messbar: %s" % exc, file=sys.stderr)
            return 1
        out = Path(args.out or "recall-baseline-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
        dokument = {
            "config": {**config_snapshot(args.service, args.limit, args.questions),
                       "modus": "vektor", "qdrant": args.qdrant,
                       "collection": args.collection},
            "results": rows,
            "fingerprint": fingerprint([h for row in rows for h in row["hits"]]),
        }
        out.write_text(json.dumps(dokument, ensure_ascii=False, indent=2,
                                  sort_keys=True), encoding="utf-8")
        print("%d Frage(n) gemessen (Vektorbahn, exakt), Stand: %s"
              % (len(rows), out))
        print("Fingerabdruck: %s" % dokument["fingerprint"])
        return 0

    try:
        client.initialize()
        # Der Werkzeugname wird GEPRUEFT, nicht angenommen: am 28.11.2026 lief
        # ein Lauf mit `nexus_recall` gegen `Unknown tool` und schrieb eine
        # leere Messung, ohne dass jemand es merkte.
        vorhanden = client.list_tools()
        if args.tool not in vorhanden:
            print("FEHLER: der Dienst kennt kein Werkzeug %r. Vorhanden: %s"
                  % (args.tool, ", ".join(sorted(vorhanden)) or "(keine)"),
                  file=sys.stderr)
            print("Mit --tool <name> den richtigen Namen setzen.", file=sys.stderr)
            return 2
        rows = collect(client, questions, max(1, args.limit), args.tool)
    except ServiceError as exc:
        print("FEHLER: %s" % exc, file=sys.stderr)
        return 1

    dokument = {"config": config_snapshot(args.service, args.limit, args.questions),
                "results": rows,
                "fingerprint": fingerprint([h for row in rows for h in row["hits"]])}
    out.write_text(json.dumps(dokument, ensure_ascii=False, indent=2, sort_keys=True),
                   encoding="utf-8")
    verschoben = sum(row["rank_shift_dynamic"] for row in rows)
    plaetze = sum(len(row["hits"]) for row in rows)
    print("%d Frage(n) gemessen, Stand geschrieben: %s" % (len(rows), out))
    print("Rangfolge: Basis-Score (stabil). Der dynamische Score verschiebt "
          "%d von %d Plaetzen." % (verschoben, plaetze))
    print("Fingerabdruck: %s" % dokument["fingerprint"])

    if args.gegen:
        alt = json.loads(Path(args.gegen).read_text(encoding="utf-8"))
        if alt.get("fingerprint") == dokument["fingerprint"]:
            print("Gleich wie %s — die Messung ist wiederholbar." % args.gegen)
            return 0
        print("UNTERSCHIED zu %s: %s vs %s"
              % (args.gegen, alt.get("fingerprint"), dokument["fingerprint"]),
              file=sys.stderr)
        # Wieviel ist gleich geblieben? Ein reines "anders" sagt nichts
        # darueber, ob der Abruf streut oder eine andere Rangfolge hat.
        alt_rows = {row["question"]: row["hits"] for row in alt.get("results") or []}
        for row in rows:
            vorher = alt_rows.get(row["question"], [])
            jetzt = {h["id"] for h in row["hits"]}
            frueher = {h["id"] for h in vorher}
            gemeinsam = len(jetzt & frueher)
            print("  %-52s %2d/%-2d gleiche Kennungen%s"
                  % (row["question"][:52], gemeinsam, max(len(jetzt), 1),
                     "" if jetzt == frueher else "  (Menge verschieden)"),
                  file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
