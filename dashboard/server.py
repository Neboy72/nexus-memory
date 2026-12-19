#!/usr/bin/env python3
"""Nexus Memory Dashboard - FastAPI Backend.

Serves the Nexus Memory dashboard with:
- Agent management (list, trust-level toggle)
- Memory stats
- Health check
- Graph data
- Backup trigger

Run: python3 dashboard.py --port 9120
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse
from pathlib import Path
from datetime import datetime, timezone

# ── Load user .env so the dashboard inherits Hermes env vars ──────────
# When launched via LaunchAgent, environment variables from ~/.hermes/.env
# are not inherited. This ensures VOYAGE_API_KEY etc. are always available.
def _load_user_env():
    for env_path in [
        Path.home() / ".hermes" / ".env",
        Path(__file__).parent.parent / ".env",
    ]:
        if env_path.exists():
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    key, val = key.strip(), val.strip()
                    if key and key not in os.environ:
                        os.environ[key] = val

_load_user_env()

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from nexus_memory.agent_detect import (
    load_agents_registry,
    set_agent_role,
    set_agent_trust_level,
    detect_all_agents,
    cleanup_removed_agents,
)
from nexus_memory.reranker import load_rerank_config
from nexus_memory.safe_http import open_url as _safe_open
from nexus_memory import service_log

_logger = logging.getLogger(__name__)

HERMES_CONFIG_PATH = Path.home() / ".hermes" / "config.yaml"

# The second binding the "Connect a model" form writes: the fuel chain reads
# its explicit custom station from here when the environment names none
# (same file and location as chat_wizard._get_config_path()). One form, both
# tiles — recall ordering reads the Hermes config, memory AI reads this one.
NEXUS_CONFIG_PATH = Path.home() / ".nexus-memory" / "config.json"
FUEL_CONFIG_KEY = "fuel"

try:
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
    from pydantic import BaseModel
    from fastapi.staticfiles import StaticFiles
    import uvicorn
except ImportError:
    print("FastAPI not installed. Run: pip install fastapi uvicorn")
    sys.exit(1)

# Config
QDRANT_URL = os.getenv("NEXUS_QDRANT_URL", "http://localhost:6333")
COLLECTION = os.getenv("NEXUS_COLLECTION", "nexus")

# Node budget for the graph view — spread over categories, not a raw first page.
GRAPH_NODE_BUDGET = 500
DASHBOARD_DIR = Path(__file__).parent

app = FastAPI(title="Nexus Memory Dashboard", version="0.5.0")


def _qdrant_request(endpoint: str, data: dict = None) -> dict:
    """Make a Qdrant API request."""
    url = f"{QDRANT_URL}{endpoint}"
    if data:
        req = urllib.request.Request(
            url,
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json"}
        )
    else:
        req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())
    except Exception as e:
        return {"error": str(e)}


async def _qdrant_request_async(endpoint: str, data: dict = None) -> dict:
    """W30-1 (blocking I/O moved off the event loop).

    ``_qdrant_request`` uses a blocking urllib call with a 5s timeout. Every
    async handler must go through this wrapper — a direct call would freeze
    the whole event loop (all other requests AND WebSockets) for the duration
    of the Qdrant round-trip.
    """
    return await asyncio.to_thread(_qdrant_request, endpoint, data)


def _probe_ollama(timeout: float = 2.0) -> None:
    """Blocking ollama liveness probe (W30-1) — call via ``asyncio.to_thread``."""
    urllib.request.urlopen("http://localhost:11434/api/tags", timeout=timeout)


# ---------------------------------------------------------------------------
# W30-3 CSRF/local-origin guard
# ---------------------------------------------------------------------------
# State-changing routes (POST/PATCH/DELETE) are only reachable from the local
# dashboard: they require the custom header below AND, when the browser sends
# Origin/Referer, a loopback host. A cross-site page can neither set a custom
# header without a CORS preflight nor forge these, which closes the
# DNS-rebinding / cross-origin-POST hole on the localhost port.
# NOTE: this is not an auth system — the server binds loopback only
# (uvicorn default host 127.0.0.1, see ``main()``); if that ever changes to
# 0.0.0.0 the guard must be revisited (TODO, intentionally not changed here).
_ALLOWED_ORIGIN_HOSTS = {"localhost", "127.0.0.1", "::1"}


def verify_local_mutation(request: Request) -> None:
    """FastAPI dependency: reject non-local state-changing requests (W30-3)."""
    if request.headers.get("X-Nexus-Dashboard") != "1":
        raise HTTPException(
            status_code=403,
            detail="missing X-Nexus-Dashboard header — dashboard mutations only",
        )
    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin:
        try:
            host = urlparse(origin).hostname
        except ValueError:
            host = None
        if host not in _ALLOWED_ORIGIN_HOSTS:
            # Same-origin beats any allowlist: a browser talking to the very
            # host it loaded the page from is not a cross-site request. Without
            # this, access over a LAN or tunnel address 403s every mutation.
            request_host = (request.headers.get("host") or "").split(":")[0].strip()
            if not request_host or host != request_host:
                raise HTTPException(
                    status_code=403,
                    detail="cross-origin mutation blocked",
                )


# ---------------------------------------------------------------------------
# Memory Inspector backend (parity with webui/main.py — Astra item 3).
# Soft-only writes: deprecate sets lifecycle_status=deprecated (recoverable),
# never hard-delete. Legacy numeric point IDs are normalized to int
# (Qdrant accepts unsigned ints or UUIDs, not numeric strings).
# ---------------------------------------------------------------------------
def _qdrant_id(memory_id: str):
    mid = (memory_id or "").strip()
    if re.fullmatch(r"\d+", mid):
        return int(mid)
    return memory_id


def _retrieve_payload(memory_id: str) -> dict | None:
    body = {"ids": [_qdrant_id(memory_id)], "with_payload": True}
    resp = _qdrant_request(f"/collections/{COLLECTION}/points", body)
    if "error" in resp:
        # A transport failure is not a missing memory: without this, every
        # inspector route would answer a misleading 404 for a Qdrant outage.
        raise HTTPException(
            status_code=503,
            detail=f"Qdrant unavailable: {resp['error']}",
        )
    result = resp.get("result")
    # Qdrant returns result as a LIST of points for /points (retrieve)
    points = result if isinstance(result, list) else (result.get("points") if isinstance(result, dict) else None)
    if not points:
        return None
    return points[0].get("payload") or {}


def _set_payload(memory_id: str, payload: dict) -> bool:
    body = {"payload": payload, "points": [_qdrant_id(memory_id)]}
    resp = _qdrant_request(f"/collections/{COLLECTION}/points/payload?wait=true", body)
    if "error" in resp:
        # Same distinction as _retrieve_payload: an unreachable Qdrant must not
        # be reported as a generic write failure (misleads retry/diagnostics).
        raise HTTPException(
            status_code=503,
            detail=f"Qdrant unavailable: {resp['error']}",
        )
    return resp.get("status") == "ok"


def _env_float(name: str, default: str) -> float:
    """Parse a float env var defensively — a malformed value (e.g. "5,00")
    must not abort the whole response with a ValueError."""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


SEARCH_RESULT_LIMIT = 50


@app.get("/api/memories/search")
async def search_memories(q: str = "", limit: int = 5):
    """Vector search over the live collection.

    The web UI has always called this path, but the route never existed — the
    search box therefore could not return anything. The embedding is taken from
    the running service (POST /embed): it already holds the same provider and
    vector space, and building a second model inside this process is what
    blocked the whole UI on 12.10.
    """
    query = (q or "").strip()
    if not query:
        return {"query": "", "count": 0, "memories": []}
    try:
        limit = max(1, min(int(limit or 5), SEARCH_RESULT_LIMIT))
    except (TypeError, ValueError):
        limit = 5

    try:
        vec = await asyncio.to_thread(_service_embed, query)
    except Exception as e:
        # Fail loud: an empty result must never look like "nothing found".
        _logger.warning("Suche: Dienst lieferte kein Embedding: %s", e)
        return {"query": query, "count": 0, "memories": [], "error": f"embedding unavailable: {e}"}

    name = _named_vector()
    body = {"vector": {"name": name, "vector": vec}, "limit": limit, "with_payload": True} \
        if name else {"vector": vec, "limit": limit, "with_payload": True}
    try:
        resp = await _qdrant_request_async(f"/collections/{COLLECTION}/points/search", body)
    except Exception as e:
        _logger.warning("Suche: Qdrant-Abfrage fehlgeschlagen: %s", e)
        return {"query": query, "count": 0, "memories": [], "error": str(e)}

    memories = []
    for hit in resp.get("result", []) or []:
        fields = _extract_memory_fields(hit.get("payload", {}))
        memories.append({
            "id": str(hit.get("id", "")),
            "text": fields.get("text", ""),
            "title": fields.get("title", ""),
            "category": fields.get("category"),
            "access_level": fields.get("access_level"),
            "confidence": fields.get("confidence", 0.7),
            "source": fields.get("source"),
            "created_at": fields.get("created_at"),
            "score": hit.get("score"),
        })
    return {"query": query, "count": len(memories), "memories": memories}


@app.get("/api/memories/{memory_id}/why")
async def inspector_why(memory_id: str):
    """Full metadata: WHY this memory exists and how it behaves."""
    pl = await asyncio.to_thread(_retrieve_payload, memory_id)
    if pl is None:
        return JSONResponse({"error": "Memory not found"}, status_code=404)
    return {
        "id": memory_id,
        "text": (pl.get("content") or pl.get("text") or pl.get("title") or "")[:2000],
        "category": pl.get("category"),
        "access_level": pl.get("access_level"),
        "scope": pl.get("scope", "default"),
        "lifecycle_status": pl.get("lifecycle_status"),
        "source": pl.get("source"),
        "source_url": pl.get("source_url"),
        "confidence": pl.get("confidence"),
        "created_at": pl.get("created_at") or pl.get("created"),
        "deprecated_at": pl.get("deprecated_at"),
        "superseded": pl.get("superseded"),
        "agent": pl.get("agent"),
    }


@app.patch("/api/memories/{memory_id}/text", dependencies=[Depends(verify_local_mutation)])
async def inspector_patch_text(memory_id: str, body: dict | None = None):
    """Edit-in-place: replace the memory's text in its payload."""
    if not body:
        return JSONResponse({"error": "body required"}, status_code=400)
    new_text = str(body.get("text") or "").strip()
    if not new_text:
        return JSONResponse({"error": "text must not be empty"}, status_code=400)
    pl = await asyncio.to_thread(_retrieve_payload, memory_id)
    if pl is None:
        return JSONResponse({"error": "Memory not found"}, status_code=404)
    # set_payload MERGES, so send only the changed fields: writing the whole
    # read payload back would clobber any field changed by a concurrent edit /
    # deprecate between the read above and this write.
    changes = {"updated_at": datetime.now(timezone.utc).isoformat()}
    if "content" in pl:
        changes["content"] = new_text
    if "text" in pl or "content" not in pl:
        changes["text"] = new_text
    if not await asyncio.to_thread(_set_payload, memory_id, changes):
        return JSONResponse({"error": "Qdrant update failed"}, status_code=500)
    return {"status": "ok", "id": memory_id, "text": new_text[:120]}


@app.post("/api/memories/{memory_id}/deprecate", dependencies=[Depends(verify_local_mutation)])
async def inspector_deprecate(memory_id: str):
    """Soft-delete: mark deprecated (recoverable — never hard delete)."""
    pl = await asyncio.to_thread(_retrieve_payload, memory_id)
    if pl is None:
        return JSONResponse({"error": "Memory not found"}, status_code=404)
    # Merge-write only the changed fields (see inspector_patch_text).
    changes = {
        "lifecycle_status": "deprecated",
        "deprecated_at": datetime.now(timezone.utc).isoformat(),
    }
    if not await asyncio.to_thread(_set_payload, memory_id, changes):
        return JSONResponse({"error": "Qdrant write failed"}, status_code=500)
    return {"status": "ok", "id": memory_id, "lifecycle_status": "deprecated"}


@app.post("/api/memories/{memory_id}/restore", dependencies=[Depends(verify_local_mutation)])
async def inspector_restore(memory_id: str):
    """Undelete: deprecated → canonical (rollback of a soft-delete)."""
    pl = await asyncio.to_thread(_retrieve_payload, memory_id)
    if pl is None:
        return JSONResponse({"error": "Memory not found"}, status_code=404)
    # Merge-write only the changed fields (see inspector_patch_text).
    changes = {
        "lifecycle_status": "canonical",
        "restored_at": datetime.now(timezone.utc).isoformat(),
    }
    if not await asyncio.to_thread(_set_payload, memory_id, changes):
        return JSONResponse({"error": "Qdrant write failed"}, status_code=500)
    return {"status": "ok", "id": memory_id, "lifecycle_status": "canonical"}



# ── Embedding: EINE Quelle der Wahrheit ──────────────────────────────────────
# Der Dienst haelt den echten Provider und den passenden Vektorraum. Das
# Dashboard baut KEIN eigenes Modell mehr: ein sentence-transformers-Init im
# Event-Loop hat am 12.10. jeden Endpunkt blockiert (16-GB-Mac, Speicher voll).
SERVICE_URL = os.getenv("NEXUS_SERVE_URL", "http://127.0.0.1:9122")

# Seit 13.10.2026 verlangt der Dienst den Schluessel je Installation auf /embed.
# Der Name kommt aus dem Paket, damit Server und Dashboard nicht auseinanderlaufen.
from nexus_memory.service_auth import AUTH_HEADER as SERVICE_AUTH_HEADER
from nexus_memory.service_auth import load_service_key as load_service_key_for_service



def _detect_embed_provider() -> str:
    """Which embedding provider is actually in force.

    Same order as the engine itself (nexus_memory.embeddings): the environment
    variable wins, then the config file, then a present cloud key. The card used
    to read the config file and the keys only — it never looked at
    NEXUS_EMBEDDING_PROVIDER, so it named a provider that was not in use.
    """
    provider = os.environ.get("NEXUS_EMBEDDING_PROVIDER", "").strip().lower()
    if provider:
        return provider
    try:
        import yaml
        config_path = os.path.expanduser("~/.hermes/config.yaml")
        if os.path.exists(config_path):
            with open(config_path) as f:
                cfg = yaml.safe_load(f) or {}
            provider = (cfg.get("nexus-memory", {}).get("embed_provider") or "").strip().lower()
            if provider:
                return provider
    except Exception as e:
        _logger.debug("provider detect: config read failed: %s", e)
    for p, key in (("voyage", "VOYAGE_API_KEY"), ("openai", "OPENAI_API_KEY"),
                   ("google", "GOOGLE_API_KEY"), ("jina", "JINA_API_KEY")):
        if os.getenv(key):
            return p
    return "unknown"


def _named_vector() -> str:
    """Name of the vector space the collection actually holds ("" if anonymous)."""
    try:
        resp = _qdrant_request(f"/collections/{COLLECTION}")
        vectors = (resp.get("result", {}).get("config", {}).get("params", {}).get("vectors", {}) or {})
        if isinstance(vectors, dict) and vectors and "size" not in vectors:
            return next(iter(vectors))
    except Exception as e:
        _logger.debug("named vector lookup failed: %s", e)
    return ""


_SERVICE_AGENT_KEY: "str | None" = None


def _service_agent_key(force: bool = False) -> str:
    """Ein eigener Schluessel des Dashboards — wie ihn jedes Plugin holt.

    Seit 15.11.2026 liest der Installationsschluessel keine Daten mehr. Das
    Dashboard meldet sich deshalb ueber ``POST /enroll`` an (Loopback, wie
    jeder lokale Aufruf) und haelt seinen Schluessel NUR im Speicher: er
    landet weder auf der Platte noch in einer Antwort noch in einem Log.
    """
    global _SERVICE_AGENT_KEY
    if _SERVICE_AGENT_KEY and not force:
        return _SERVICE_AGENT_KEY
    # Eigener Ausweis (12.12.2026): liegt als Datei wie bei jedem Agenten.
    # Der Anmeldeweg (/enroll) nimmt nur Verbindungen von der eigenen
    # Maschine an — laeuft das Dashboard hinter der Netzadresse, scheitert er.
    # Der eigene Schluessel ist die stabile Loesung.
    _own_key_file = os.path.expanduser("~/.nexus-memory/agent_keys/dashboard.key")
    try:
        if os.path.exists(_own_key_file):
            _own = open(_own_key_file, encoding="utf-8").read().strip()
            if _own:
                _SERVICE_AGENT_KEY = _own
                return _SERVICE_AGENT_KEY
    except OSError:
        pass
    install = load_service_key_for_service()
    if not install:
        raise RuntimeError("no installation key — the dashboard cannot enrol")
    headers = {"Content-Type": "application/json", SERVICE_AUTH_HEADER: install}
    req = urllib.request.Request(
        f"{SERVICE_URL}/enroll",
        data=json.dumps({"harness": "dashboard",
                         "label": "Nexus Dashboard"}).encode("utf-8"),
        headers=headers)
    with _safe_open(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    key = payload.get("key")
    if not isinstance(key, str) or not key.strip():
        raise RuntimeError("enrol returned no key")
    _SERVICE_AGENT_KEY = key.strip()
    return _SERVICE_AGENT_KEY


def _service_embed(text: str) -> list:
    """Ask the running service for the vector (it holds the right provider)."""
    body = json.dumps({"text": text}).encode("utf-8")
    # Ein 401 heisst: der Dienst kennt unseren Schluessel nicht mehr (neu
    # eingeschrieben). Einmal neu anmelden und den Aufruf wiederholen.
    for attempt in (0, 1):
        headers = {"Content-Type": "application/json"}
        key = _service_agent_key(force=(attempt == 1))
        headers[SERVICE_AUTH_HEADER] = key
        req = urllib.request.Request(f"{SERVICE_URL}/embed", data=body,
                                     headers=headers)
        try:
            with _safe_open(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                continue
            raise
    vec = payload.get("embedding")
    if not isinstance(vec, list) or not vec:
        raise ValueError("service returned no embedding")
    return vec


def _store_state(collection_ok: bool, qdrant_reachable: bool) -> str:
    """A missing collection is NOT a dead Qdrant — the card called both that."""
    if collection_ok:
        return "ok"
    return "collection_missing" if qdrant_reachable else "qdrant_unreachable"


def _fuel_status(ollama_base: str | None = None, probe=None) -> dict:
    """Welche KI-Station wuerde die Kette JETZT nehmen — und ist sie geprueft?

    Duenner Wrapper: die Wahrheit ueber die Kette lebt in der Engine
    (``fuel_chain.station_status``). Diese Oberflaeche baut sie NICHT nach —
    genau daraus entstand der Defekt vom 12.10.2026, als die Kachel den
    Anbieter aus einem ":cloud" im Modellnamen riet. Signatur und Rueckgabe
    bleiben unveraendert (die Wachen in tests/ haengen daran); zusaetzlich
    traegt die Antwort die Budget-Zeile der Kachel.

    ``probe``: optionales ``callable(name) -> bool``, wird durchgereicht.

    BLOCKIEREND (HTTP-Probe, Ketten-Bau) — Aufrufer MUESSEN das ueber
    ``asyncio.to_thread`` erledigen; im Event-Loop legt genau das die ganze
    Oberflaeche lahm (Ausfall vom 12.10.).
    """
    out = {
        "enabled": True,
        "open_station": None,   # erste GEPRUEFT offene Station
        "next_station": None,   # was die Kette jetzt nehmen wuerde
        "model": "",
        "provider": "",
        "verified": False,
        "stations": [],
        "config_error": "",
        "budget_usd": _env_float("NEXUS_FUEL_BUDGET_USD", "5.00"),
        "spent_usd": 0.0,
    }
    # Verbrauch aus der Engine, NICHT aus einer eigenen Datei-Lesung. Die Engine
    # schreibt ihr Konto als {"year_month": ..., "spent_usd": ...} unter
    # NEXUS_FUEL_STATE (Standard ~/.nexus-memory/fuel_spend.json). Diese Stelle
    # suchte frueher einen Schluessel "2026-10" bzw. "total", fand deshalb NIE
    # etwas und stand dauerhaft auf $0.00 — auch wenn Geld verbraucht war. Eine
    # zweite Lesung ist eine zweite Wahrheit; hier gilt nur die der Engine.
    try:
        from nexus_memory.fuel_chain import fuel_exhausted_info
        info = fuel_exhausted_info()
        out["budget_usd"] = info.get("budget_usd", out["budget_usd"])
        out["spent_usd"] = info.get("spent_usd", 0.0)
    except Exception as e:
        _logger.debug("_fuel_status: fuel budget state unreadable: %s", e)

    # Import erst hier, nicht zur Modul-Zeit: kein Nebeneffekt beim Server-Start.
    try:
        from nexus_memory.fuel_chain import station_status  # single source of truth
    except Exception as e:
        # Fremde Umgebung ohne das Paket: lieber ehrlich "keine Station" als ein
        # geratener Modellname. Ein stiller Fehlschlag, der in eine Falschaussage
        # kippt, ist der schlechteste Ausgang.
        _logger.warning("_fuel_status: nexus_memory nicht verfuegbar: %s", e)
        return out

    try:
        out.update(station_status(ollama_base=ollama_base, probe=probe))
    except Exception as e:
        # Die Engine haelt sich selbst fail-safe; hier bleibt nur die letzte
        # Reissleine, damit die Kachel nie einen geratenen Namen zeigt.
        _logger.warning("_fuel_status: station_status fehlgeschlagen: %s", e)
    return out


@app.get("/api/status")
async def get_system_status():
    """Get overall system status: health, version, stats."""
    # Qdrant health — zwei verschiedene Fehler, zwei verschiedene Namen.
    # Eine fehlende Sammlung ist kein totes Qdrant; vorher hiess beides gleich.
    collection_ok = False
    qdrant_reachable = False
    points_count = 0
    try:
        resp = await _qdrant_request_async(f"/collections/{COLLECTION}")
        result = resp.get("result", {})
        # Qdrant returns "status" field (e.g. "green") not "collection_name"
        collection_ok = result.get("status") in ("green", "yellow", "red") or "points_count" in result
        qdrant_reachable = True
        points_count = result.get("points_count", 0)
    except Exception as e:
        # Fail-closed, aber LAUT: eine unbekannte Sammlung antwortet 404 und
        # wurde vorher stillschweigend als "Qdrant Offline" angezeigt.
        qdrant_reachable = not any(m in str(e) for m in ("doesn't exist", "Not found", "404"))
        _logger.warning("get_system_status: Sammlung %s nicht lesbar: %s", COLLECTION, e)

    qdrant_healthy = collection_ok
    store_state = _store_state(collection_ok, qdrant_reachable)

    # Embedding provider — EINE Quelle der Wahrheit, in der Reihenfolge der Engine
    config_path = os.path.expanduser("~/.hermes/config.yaml")
    embed_provider = _detect_embed_provider()
    if embed_provider == "unknown":
        try:
            await asyncio.to_thread(_probe_ollama, 2)
            embed_provider = "ollama"
        except Exception as e:
            _logger.debug("get_system_status: ollama probe failed: %s", e)

    # Version — aus dem INSTALLIERTEN nexus_memory-Paket (importlib.metadata),
    # NICHT aus dem Legacy-Repo-Root-Paket `nexus` (dessen __init__ ist veraltet
    # und bleibt z.B. auf 0.13.5 stehen — Fable-Bug-Muster: Docs/Code driftet).
    try:
        from importlib.metadata import version as _pkg_version
        version = _pkg_version("nexus-memory")
    except Exception:
        version = "unknown"

    # Fuel-Status: welche KI-Station nutzt der Konsolidierungs-Daemon, wie viel verbraucht?
    # Die Kette selbst befragen (kein fest eingebauter Name mehr) und das IMMER
    # im Thread: die Ollama-Probe ist HTTP und wuerde im Event-Loop JEDEN
    # anderen Endpunkt blockieren (Ausfall vom 12.10.).
    fuel = await asyncio.to_thread(_fuel_status)

    # Echter Modellname statt nur Provider-Label — Regel: volle Transparenz.
    # NIE auf dem Event-Loop bauen: ein sentence-transformers-Init dauert Minuten
    # und blockiert dann JEDEN anderen Endpunkt (genau der Ausfall vom 12.10.).
    # Der Fingerprint der Sammlung nennt das Modell, das wirklich drinliegt.
    embed_model = embed_provider
    named = _named_vector()
    if named and "__" in named:
        embed_model = named.split("__")[1]

    return {
        "version": version,
        "qdrant_healthy": qdrant_healthy,
        "store_state": store_state,
        "points_count": points_count,
        "embedding_provider": embed_model,  # echtes Modell, nicht nur Provider-Label
        "config_path": config_path,
        "fuel": fuel,
    }


class FuelPaidRequest(BaseModel):
    enabled: bool = True


@app.post("/api/fuel/paid", dependencies=[Depends(verify_local_mutation)])
async def api_fuel_paid(request: FuelPaidRequest):
    """User-Toggle für PAID Konsolidierungs-Stationen (OpenAI/OpenRouter).

    AN  (default): KI-Sortierung aktiv — Ollama immer, Fremd-Anbieter bei Budget.
    AUS:                keine Fremd-Anbieter mehr; Ollama (lokal/Cloud) bleibt.
    """
    try:
        enabled = bool(request.enabled)
        from nexus_memory import fuel_chain
        p = fuel_chain.FUEL_TOGGLE_PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        if enabled:
            p.touch()
            msg = "Memory AI sorting enabled — your memories are sorted automatically again."
        else:
            p.unlink(missing_ok=True)
            msg = "Memory AI sorting disabled — your memories are no longer sorted automatically."
        return JSONResponse({"ok": True, "enabled": enabled, "message": msg})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/fuel/flat", dependencies=[Depends(verify_local_mutation)])
async def api_fuel_flat(request: Request):
    """Set flat-rate mode immediately without re-entering the model key."""
    try:
        payload = await request.json()
        if not isinstance(payload, dict) or not isinstance(
            payload.get("enabled"), bool
        ):
            raise ValueError("'enabled' must be true or false")
        enabled = payload["enabled"]
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid input: {exc}")
    try:
        await asyncio.to_thread(_write_fuel_flat, enabled)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"write failed: {exc}")
    except Exception as exc:
        # Never echo values: a parser error may quote a key on the line.
        raise HTTPException(
            status_code=500, detail=f"write failed ({type(exc).__name__})"
        )
    return JSONResponse({"ok": True, "enabled": enabled})


@app.post("/api/fuel/reset", dependencies=[Depends(verify_local_mutation)])
async def api_fuel_reset():
    """Reset this month's counted fuel spending to $0.00 (with backup)."""
    try:
        from nexus_memory import fuel_chain

        result = await asyncio.to_thread(fuel_chain.reset_spend)
        if not result.get("ok"):
            return JSONResponse(
                {"ok": False, "error": "persist failed"}, status_code=500
            )
        return JSONResponse(result)
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "error": type(exc).__name__}, status_code=500
        )


# ── Recall ordering toggle (nexus-memory.rerank) ────────────────────────────
# Wirkt sofort: die Konfiguration wird pro Aufruf frisch gelesen.


_RERANK_LINE_RE = re.compile(r"^(?P<indent>[ \t]+)rerank[ \t]*:")


def _load_rerank_state() -> dict:
    """Rerank settings as the dashboard shows them.

    One source only: ``load_rerank_config`` already resolves the LLM endpoint,
    so the route and the engine cannot disagree about the five fields.
    """
    cfg = load_rerank_config(str(HERMES_CONFIG_PATH))
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "reranker": str(cfg.get("reranker", "llm")),
        "pool": int(cfg.get("pool_k", 20)),
        "llm_model": str(cfg.get("llm_model") or "unknown"),
        "llm_configured": bool(cfg.get("llm_configured", False)),
    }


def _write_rerank_flag(enabled: bool) -> None:
    """Set only ``nexus-memory.rerank`` in the Hermes config, atomically.

    Line-precise on purpose: the file carries comments and an ordering that a
    full YAML round-trip would drop (ruamel is not a dependency). The edited
    text is re-parsed and compared against the expected document before it
    replaces the original, so a mis-edit fails closed instead of rewriting the
    user's config.
    """
    import yaml

    original_text = HERMES_CONFIG_PATH.read_text(encoding="utf-8")
    original = yaml.safe_load(original_text) or {}
    if not isinstance(original, dict):
        raise ValueError("config is not a mapping")
    old_block = original.get("nexus-memory")
    if old_block is not None and not isinstance(old_block, dict):
        raise ValueError("'nexus-memory' is not a mapping")

    value = "true" if enabled else "false"
    lines = original_text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"

    start = next(
        (i for i, line in enumerate(lines) if re.match(r"nexus-memory\s*:", line)),
        None,
    )
    if start is None:
        lines.append(f"nexus-memory:\n  rerank: {value}\n")
    else:
        # Block ends at the next line that starts a top-level key.
        end = next(
            (
                i
                for i in range(start + 1, len(lines))
                if lines[i].strip() and not lines[i][:1].isspace()
            ),
            len(lines),
        )
        target = next(
            (i for i in range(start + 1, end) if _RERANK_LINE_RE.match(lines[i])),
            None,
        )
        if target is None:
            indent = next(
                (
                    m.group(1)
                    for i in range(start + 1, end)
                    if (m := re.match(r"^([ \t]+)\S", lines[i]))
                ),
                "  ",
            )
            lines.insert(start + 1, f"{indent}rerank: {value}\n")
        else:
            indent = _RERANK_LINE_RE.match(lines[target]).group("indent")
            lines[target] = f"{indent}rerank: {value}\n"

    new_text = "".join(lines)
    expected = dict(original)
    expected["nexus-memory"] = {**(old_block or {}), "rerank": enabled}
    if yaml.safe_load(new_text) != expected:
        raise ValueError("rerank edit did not round-trip; config left untouched")

    tmp_path = HERMES_CONFIG_PATH.with_suffix(
        HERMES_CONFIG_PATH.suffix + f".tmp-{os.getpid()}"
    )
    tmp_path.write_text(new_text, encoding="utf-8")
    os.replace(tmp_path, HERMES_CONFIG_PATH)


@app.get("/api/settings/rerank")
async def api_get_settings_rerank():
    """Return the current recall-rerank configuration."""
    return _load_rerank_state()


@app.post("/api/settings/rerank", dependencies=[Depends(verify_local_mutation)])
async def api_set_settings_rerank(request: Request):
    """Toggle only ``nexus-memory.rerank`` in ``~/.hermes/config.yaml``.

    Validation first (a 400 leaves the file untouched), then a timestamped
    backup, then an atomic single-line write that keeps every other key and
    all comments.
    """
    try:
        payload = await request.json()
        if not isinstance(payload, dict) or "enabled" not in payload:
            raise ValueError("body must be an object with 'enabled'")
        enabled = payload["enabled"]
        if not isinstance(enabled, bool):
            raise ValueError("'enabled' must be a boolean")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid input: {exc}")

    if not HERMES_CONFIG_PATH.exists():
        raise HTTPException(status_code=500, detail="Hermes config not found")

    backup = HERMES_CONFIG_PATH.with_suffix(
        HERMES_CONFIG_PATH.suffix + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    )
    try:
        shutil.copy2(HERMES_CONFIG_PATH, backup)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"backup failed: {exc}")

    try:
        _write_rerank_flag(enabled)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"write failed: {exc}")

    return _load_rerank_state()


# ── Model binding (model.default + provider block) ──────────────────────────
# The reranker (``nexus_memory.reranker.resolve_llm_endpoint``) and the
# consolidation model (``nexus_memory.consolidation.resolve_consolidation_model``)
# both read the model from the Hermes config: ``model.default`` plus the block
# ``providers.<provider>.{base_url,api_key}``. That is the ONE place a form has
# to write to — no second configuration source is introduced. The key is never
# returned to the browser and never logged.

MODEL_PROVIDER_NAME = "nexus"  # only used when the config names no provider yet
LOCAL_MODEL_BASE_URL = "http://127.0.0.1:11434/v1"
_LOCAL_MODEL_KEY = "ollama"  # placeholder; Ollama ignores it (same as llm_endpoint_config)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}

NO_MODEL_HINT = (
    "No AI model connected yet — search and saving already work; connecting "
    "one adds smarter ordering and automatic cleanup."
)


def _validate_model_binding(payload: dict) -> tuple[str, str, str]:
    """Return ``(base_url, api_key, model)`` or raise ``ValueError`` (-> HTTP 400).

    A key is required for a remote address. On a loopback address an empty key
    becomes the non-secret placeholder ``ollama`` — local Ollama ignores it, so
    binding a local model needs nothing but the model name.
    """
    values = {}
    for name in ("base_url", "api_key", "model"):
        value = payload.get(name, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"'{name}' must be a string")
        values[name] = value.strip()

    base_url = values["base_url"].rstrip("/")
    model = values["model"]
    if not model:
        raise ValueError("model name is required")
    if not base_url:
        raise ValueError("address is required")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("address must be an http:// or https:// URL")

    api_key = values["api_key"]
    if not api_key:
        if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
            raise ValueError("key is required for a non-local address")
        api_key = _LOCAL_MODEL_KEY
    return base_url, api_key, model


def _yaml_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _yaml_top_block(lines: list[str], key: str) -> tuple[int, int] | None:
    """``(first, end)`` line indices of a top-level mapping entry, or None."""
    start = next(
        (i for i, line in enumerate(lines) if re.match(rf"{re.escape(key)}\s*:", line)),
        None,
    )
    if start is None:
        return None
    # A block ends at the next line that starts a top-level key.
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].strip() and not lines[i][:1].isspace()
        ),
        len(lines),
    )
    return start, end


def _yaml_child_indent(lines: list[str], start: int, end: int, parent_indent: int) -> int:
    """Indent of the block's direct children, or one level deeper when empty."""
    for i in range(start + 1, end):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = _yaml_indent(line)
        if indent > parent_indent:
            return indent
    return parent_indent + 2


def _yaml_find_child(
    lines: list[str], start: int, end: int, key: str, indent: int
) -> int | None:
    for i in range(start + 1, end):
        line = lines[i]
        if not line.strip() or _yaml_indent(line) != indent:
            continue
        if re.match(rf"{re.escape(key)}\s*:", line.lstrip()):
            return i
    return None


def _yaml_insert_at(lines: list[str], start: int, end: int) -> int:
    """Insertion point at the end of a block, before trailing blank lines."""
    at = end
    while at > start + 1 and not lines[at - 1].strip():
        at -= 1
    return at


def _yaml_scalar(value: str) -> str:
    """Quote a value so it can never alter the document's structure."""
    return json.dumps(str(value))


def _yaml_set_child(
    lines: list[str], start: int, end: int, key: str, value: str
) -> None:
    """Set one scalar child of the block at ``lines[start]`` (comments stay)."""
    indent = _yaml_child_indent(lines, start, end, _yaml_indent(lines[start]))
    line = f"{' ' * indent}{key}: {_yaml_scalar(value)}\n"
    existing = _yaml_find_child(lines, start, end, key, indent)
    if existing is None:
        lines.insert(_yaml_insert_at(lines, start, end), line)
    else:
        lines[existing] = line


def _write_model_binding(base_url: str, api_key: str, model: str) -> None:
    """Write the model binding into the Hermes config, atomically.

    Line-precise like ``_write_rerank_flag``: comments and every foreign key
    stay untouched. The edited text is re-parsed and compared against the
    expected document before it replaces the original, so a mis-edit fails
    closed instead of rewriting the user's config. Only the provider the
    config already names is written to; a named provider is never repointed.
    """
    import yaml

    original_text = (
        HERMES_CONFIG_PATH.read_text(encoding="utf-8")
        if HERMES_CONFIG_PATH.exists()
        else ""
    )
    original = yaml.safe_load(original_text) or {}
    if not isinstance(original, dict):
        raise ValueError("config is not a mapping")
    model_block = original.get("model") or {}
    if not isinstance(model_block, dict):
        raise ValueError("'model' is not a mapping")
    providers = original.get("providers") or {}
    if not isinstance(providers, dict):
        raise ValueError("'providers' is not a mapping")

    provider = str(model_block.get("provider") or "").strip()
    if provider.startswith("custom:"):
        provider_name = provider[len("custom:"):]
    elif provider:
        provider_name = provider
    else:
        provider_name = MODEL_PROVIDER_NAME
        provider = f"custom:{MODEL_PROVIDER_NAME}"
    if not provider_name:
        raise ValueError("provider name is empty")
    existing_block = providers.get(provider_name) or {}
    if not isinstance(existing_block, dict):
        raise ValueError(f"'providers.{provider_name}' is not a mapping")

    lines = original_text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"

    block = _yaml_top_block(lines, "model")
    if block is None:
        lines.append("model:\n")
        block = (len(lines) - 1, len(lines))
    _yaml_set_child(lines, *block, "default", model)
    block = _yaml_top_block(lines, "model")
    _yaml_set_child(lines, *block, "provider", provider)

    block = _yaml_top_block(lines, "providers")
    if block is None:
        lines.append("providers:\n")
    start, end = _yaml_top_block(lines, "providers")
    indent = _yaml_child_indent(lines, start, end, 0)
    found = _yaml_find_child(lines, start, end, provider_name, indent)
    if found is None:
        at = _yaml_insert_at(lines, start, end)
        pad = " " * indent
        lines[at:at] = [
            f"{pad}{provider_name}:\n",
            f"{pad}  base_url: {_yaml_scalar(base_url)}\n",
            f"{pad}  api_key: {_yaml_scalar(api_key)}\n",
        ]
    else:
        p_end = next(
            (
                i
                for i in range(found + 1, end)
                if lines[i].strip() and _yaml_indent(lines[i]) <= indent
            ),
            end,
        )
        _yaml_set_child(lines, found, p_end, "base_url", base_url)
        p_end = next(
            (
                i
                for i in range(found + 1, end)
                if lines[i].strip() and _yaml_indent(lines[i]) <= indent
            ),
            end,
        )
        _yaml_set_child(lines, found, p_end, "api_key", api_key)

    new_text = "".join(lines)
    expected = dict(original)
    expected["model"] = {**model_block, "default": model, "provider": provider}
    expected["providers"] = {
        **providers,
        provider_name: {**existing_block, "base_url": base_url, "api_key": api_key},
    }
    if yaml.safe_load(new_text) != expected:
        raise ValueError("model edit did not round-trip; config left untouched")

    HERMES_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = HERMES_CONFIG_PATH.with_suffix(
        HERMES_CONFIG_PATH.suffix + f".tmp-{os.getpid()}"
    )
    tmp_path.write_text(new_text, encoding="utf-8")
    tmp_path.chmod(0o600)  # the file now carries an API key
    os.replace(tmp_path, HERMES_CONFIG_PATH)


def _read_nexus_config() -> dict:
    """Read ``~/.nexus-memory/config.json``; corruption is an explicit error.

    A silent ``{}`` would let the next write overwrite a recoverable file
    (the same rule chat_wizard follows). A missing file is a fresh install.
    """
    if not NEXUS_CONFIG_PATH.exists():
        return {}
    try:
        parsed = json.loads(NEXUS_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        raise ValueError(
            "config.json is corrupt and was NOT overwritten — fix or delete "
            "~/.nexus-memory/config.json, then retry")
    if not isinstance(parsed, dict):
        raise ValueError(
            "config.json is not a JSON object and was NOT overwritten")
    return parsed


def _fuel_sorting_enabled() -> bool:
    """Whether ``config.json`` carries a fuel binding -> the form's checkbox.

    A corrupt file reports ON: the checkbox must not silently opt the user out
    of a binding that may still be recoverable.
    """
    try:
        return isinstance(_read_nexus_config().get(FUEL_CONFIG_KEY), dict)
    except ValueError:
        return True


def _fuel_flat_enabled() -> bool:
    """Effective flat-rate state (env wins over config) -> checkbox."""
    try:
        from nexus_memory import fuel_chain
        return bool(fuel_chain.flat_rate_enabled())
    except Exception:
        pass
    try:
        fuel = _read_nexus_config().get(FUEL_CONFIG_KEY)
    except ValueError:
        return False
    if not isinstance(fuel, dict):
        return False
    flat = fuel.get("flat")
    return flat if isinstance(flat, bool) else False


def _persist_nexus_config(original: dict, config: dict) -> bool:
    """Write ``config.json`` atomically (0600, timestamped backup).

    Returns False when nothing changed. A corrupt file was already rejected by
    ``_read_nexus_config`` before this is reached, so it is never overwritten.
    """
    if config == original:
        return False  # unchanged: no backup, no rewrite
    if NEXUS_CONFIG_PATH.exists():
        backup = NEXUS_CONFIG_PATH.with_suffix(
            NEXUS_CONFIG_PATH.suffix
            + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        )
        shutil.copy2(NEXUS_CONFIG_PATH, backup)
        os.chmod(backup, 0o600)  # the backup carries the same key

    NEXUS_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = NEXUS_CONFIG_PATH.with_suffix(
        NEXUS_CONFIG_PATH.suffix + f".tmp-{os.getpid()}"
    )
    # 0600 from the first byte: the file carries a key.
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(config, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    tmp_path.chmod(0o600)
    os.replace(tmp_path, NEXUS_CONFIG_PATH)
    return True


def _write_fuel_binding(
    base_url: str,
    api_key: str,
    model: str,
    enabled: bool,
    flat: bool | None = None,
) -> bool:
    """Write (or remove) the ``fuel`` block in the Nexus config, atomically.

    Only reached when the form's "also sort old memories" checkbox is on;
    turning it OFF removes the block so a stale credential can never keep
    driving the fuel chain. ``flat`` None keeps an existing bool ``fuel.flat``;
    a bool writes exactly that value (including an explicit false). The file
    is mode 600 (it carries a key), a timestamped backup is kept, and a corrupt
    file is never overwritten. Returns False when nothing had to be written.
    """
    original = _read_nexus_config()
    config = dict(original)
    if enabled:
        fuel_block = {
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
        }
        if flat is None:
            previous_fuel = original.get(FUEL_CONFIG_KEY)
            if isinstance(previous_fuel, dict) and isinstance(
                previous_fuel.get("flat"), bool
            ):
                fuel_block["flat"] = previous_fuel["flat"]
        else:
            fuel_block["flat"] = bool(flat)
        config[FUEL_CONFIG_KEY] = fuel_block
    else:
        config.pop(FUEL_CONFIG_KEY, None)

    if not NEXUS_CONFIG_PATH.exists() and not enabled:
        return False  # fresh install, nothing to write and nothing to remove
    return _persist_nexus_config(original, config)


def _write_fuel_flat(enabled: bool) -> bool:
    """Set ``fuel.flat`` in the Nexus config, keeping every other fuel key."""
    original = _read_nexus_config()
    config = dict(original)
    existing = original.get(FUEL_CONFIG_KEY)
    fuel_block = dict(existing) if isinstance(existing, dict) else {}
    fuel_block["flat"] = bool(enabled)
    config[FUEL_CONFIG_KEY] = fuel_block
    return _persist_nexus_config(original, config)


def _load_model_state() -> dict:
    """The model binding as the dashboard shows it — one resolver, one truth."""
    cfg = load_rerank_config(str(HERMES_CONFIG_PATH))
    configured = bool(cfg.get("llm_configured"))
    return {
        "configured": configured,
        "model": str(cfg.get("llm_model") or ""),
        "base_url": str(cfg.get("llm_base_url") or ""),
        "local_base_url": LOCAL_MODEL_BASE_URL,
        "hint": "" if configured else NO_MODEL_HINT,
        "fuel_sorting": _fuel_sorting_enabled(),
        "fuel_flat": _fuel_flat_enabled(),
    }


def _test_model_connection(
    base_url: str, api_key: str, model: str, timeout: float = 12.0
) -> tuple[bool, str]:
    """One real chat-completion call. BLOCKING — call via ``asyncio.to_thread``.

    Returns ``(ok, plain-language message)``. The key never appears in the
    message (an endpoint-supplied error text is redacted first) and is never
    logged: only the HTTP status or the transport error is named.
    """
    def _redact(text: str) -> str:
        return text.replace(api_key, "***") if api_key else text

    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
            "max_tokens": 16,
            "temperature": 0,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    try:
        # Kein Authorization-Header an eine fremde Origin bei einer Weiterleitung
        # (gleiche Regel wie in nexus_memory.safe_http).
        from nexus_memory.safe_http import open_url as _safe_open

        with _safe_open(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
            error = payload.get("error")
            if isinstance(error, dict):
                detail = str(error.get("message") or "")
            elif error:
                detail = str(error)
            elif payload.get("message"):
                detail = str(payload["message"])
        except Exception:
            detail = ""
        detail = _redact(detail.strip())[:200]
        if exc.code in (401, 403):
            return False, f"The address answered, but it rejected the key (HTTP {exc.code})."
        if detail:
            return False, f"The address answered with HTTP {exc.code}: {detail}"
        if exc.code == 404:
            return False, (
                "The address answered with HTTP 404 — check it; an OpenAI-compatible "
                "endpoint usually ends in /v1."
            )
        return False, f"The address answered with HTTP {exc.code}."
    except urllib.error.URLError as exc:
        return False, _redact(f"The address is not reachable ({exc.reason}).")
    except Exception as exc:
        return False, f"The test failed ({type(exc).__name__})."

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return False, (
            "The address answered, but not with a chat completion — is this an "
            "OpenAI-compatible endpoint?"
        )
    return True, f"Connected — {model} answered."


@app.get("/api/settings/model")
async def api_get_settings_model():
    """The model binding (no key), plus the plain-language hint when none is set."""
    return await asyncio.to_thread(_load_model_state)


@app.post("/api/settings/model/test", dependencies=[Depends(verify_local_mutation)])
async def api_test_settings_model(request: Request):
    """Try a real call with the values in the form; the result is the answer.

    A negative result is a successful test (HTTP 200, ``ok: false``); invalid
    input is a 400. The call is blocking and runs off the event loop.
    """
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        base_url, api_key, model = _validate_model_binding(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid input: {exc}")

    ok, message = await asyncio.to_thread(
        _test_model_connection, base_url, api_key, model
    )
    return {"ok": ok, "message": message}


@app.post("/api/settings/model", dependencies=[Depends(verify_local_mutation)])
async def api_set_settings_model(request: Request):
    """Bind a model for BOTH tiles: search ordering and memory AI.

    Validation first (a 400 leaves both files untouched), then a timestamped
    backup and a line-precise write to the Hermes config that keeps every other
    key and all comments. Unless ``fuel_sorting`` is false, the same address,
    key and model are then written as the ``fuel`` block of the Nexus config,
    which the fuel chain reads at call time (no restart). Both files end up
    mode 600 — they carry an API key. A corrupt Nexus config fails closed
    before the Hermes file is touched.
    """
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        base_url, api_key, model = _validate_model_binding(payload)
        # Default ON: the whole point of the form is that one entry feeds both
        # tiles. Only an explicit false removes the fuel binding.
        fuel_sorting = payload.get("fuel_sorting", True)
        if not isinstance(fuel_sorting, bool):
            raise ValueError("'fuel_sorting' must be true or false")
        if "fuel_flat" in payload:
            fuel_flat = payload["fuel_flat"]
            if not isinstance(fuel_flat, bool):
                raise ValueError("'fuel_flat' must be true or false")
        else:
            fuel_flat = None
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid input: {exc}")

    # Pre-flight the second destination before touching the first: a corrupt
    # Nexus config must fail closed here, not after the Hermes write.
    try:
        await asyncio.to_thread(_read_nexus_config)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"write failed: {exc}")

    # Back up only what exists. A fresh installation (an MCP-only or OpenClaw
    # setup) may have no Hermes config yet; the write creates it with mode 600
    # instead of refusing the one button that makes the feature usable.
    backup: Path | None = None
    if HERMES_CONFIG_PATH.exists():
        backup = HERMES_CONFIG_PATH.with_suffix(
            HERMES_CONFIG_PATH.suffix + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        )
        try:
            shutil.copy2(HERMES_CONFIG_PATH, backup)
            os.chmod(backup, 0o600)  # the backup carries the same key
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"backup failed: {exc}")

    try:
        await asyncio.to_thread(_write_model_binding, base_url, api_key, model)
    except ValueError as exc:
        # Our own fail-closed verdicts name a key path, never a value.
        raise HTTPException(status_code=500, detail=f"write failed: {exc}")
    except Exception as exc:
        # A YAML parser error quotes the offending line — that line may carry a
        # credential, so only the exception type is reported.
        raise HTTPException(status_code=500, detail=f"write failed ({type(exc).__name__})")

    # Second destination: the fuel chain reads this at call time, so the
    # "Memory AI" tile is served without re-enrolling or restarting.
    # A failure here rolls the first file back. A binding that one tile accepts
    # and the other refuses is the one state the caller cannot see and cannot
    # undo — so the answer is a clean 500 with nothing written.
    try:
        await asyncio.to_thread(
            _write_fuel_binding, base_url, api_key, model, fuel_sorting,
            flat=fuel_flat,
        )
    except Exception as exc:
        if isinstance(exc, ValueError):
            detail = f"write failed: {exc}"
        else:
            detail = f"write failed ({type(exc).__name__})"
        try:
            if backup is not None:
                shutil.copy2(backup, HERMES_CONFIG_PATH)
                os.chmod(HERMES_CONFIG_PATH, 0o600)
            else:
                HERMES_CONFIG_PATH.unlink(missing_ok=True)
        except Exception as rollback_exc:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"{detail}; the Hermes config could not be restored "
                    f"({type(rollback_exc).__name__})"
                ),
            )
        raise HTTPException(status_code=500, detail=f"{detail} (Hermes config restored)")

    state = await asyncio.to_thread(_load_model_state)
    state["saved"] = True
    return state


@app.get("/api/agents")
async def get_agents():
    """List all connected agents with trust levels.

    Self-healing: ghost entries (agents uninstalled from this machine) are
    cleaned from the registry before serving the list.
    """
    try:
        cleanup_removed_agents()
    except Exception as e:
        # cleanup must never break the agents listing — log for diagnosis.
        _logger.debug("agents list: cleanup_removed_agents failed: %s", e)
    registry = load_agents_registry()
    # Das Dashboard meldet sich selbst an, um einbetten zu duerfen — es ist
    # aber kein Agent und gehoert nicht in die Liste.
    # 28.11.2026: stillgelegte Eintraege (retired_at gesetzt) sind Grabsteine —
    # sie bleiben im Register, damit alte Schreibvorgaenge zurechenbar sind,
    # gehoeren aber nicht in die Liste der verbundenen Agenten.
    registry["agents"] = [
        agent for agent in registry.get("agents", [])
        if not (isinstance(agent, dict) and (
            agent.get("harness") == "dashboard" or agent.get("retired_at")))
    ]
    # 15.11.2026: der Browser sieht nie den Schluessel-Hash — nur, OB ein
    # eigener Schluessel hinterlegt ist, und wann/wie oft sich der Agent
    # eingeschrieben hat (Selbst-Anmeldung ueber POST /enroll).
    for agent in registry.get("agents", []):
        if not isinstance(agent, dict):
            continue
        stored = agent.pop("key_hash", None)
        agent["has_own_key"] = isinstance(stored, str) and bool(stored.strip())
        agent.setdefault("enrolled_at", "")
        agent.setdefault("enroll_count", 0)
    return registry


@app.post("/api/agents/cleanup", dependencies=[Depends(verify_local_mutation)])
async def cleanup_agents():
    """Manually trigger ghost-agent cleanup. Returns the removal report."""
    return cleanup_removed_agents()


@app.post("/api/agents/{agent_id}/trust", dependencies=[Depends(verify_local_mutation)])
async def update_trust_level(agent_id: str, level: str):
    """Change trust level for an agent."""
    result = set_agent_trust_level(agent_id, level)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/api/agents/{agent_id}/role", dependencies=[Depends(verify_local_mutation)])
async def update_agent_role(agent_id: str, role: str):
    """Change the role of an agent (admin | work | know).

    Wirkt beim naechsten Aufruf: der Dienst liest die Rolle bei jedem
    Werkzeugaufruf frisch aus ``agents.json`` — kein Neustart noetig.
    """
    result = set_agent_role(agent_id, role)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    service_log.record(
        "role_change", "ok", target_id=agent_id,
        detail=f"role {result.get('role', role)}", via="http", actor=agent_id,
    )
    return result


@app.get("/api/agent-logo/{slug}")
def agent_logo(slug: str):
    """Serve an agent's logo, fetching it ONCE from a fixed source list.

    The dashboard asks for this only when the local library has no file. The
    fetched image is stored next to the others, so the second view costs
    nothing and the library grows by itself.

    Safety: the caller supplies a slug, never a URL — the server builds the
    address from a fixed list, so this endpoint cannot be used to make the
    machine fetch arbitrary hosts. The slug is restricted to [a-z0-9-] and the
    path is built below the logo directory only.
    """
    import re as _re
    import urllib.request as _url

    name = (slug or "").strip().lower()
    if not _re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise HTTPException(status_code=400, detail="invalid logo slug")

    logo_dir = Path(__file__).parent / "assets" / "agent-logos"
    for ext, ctype in ((".svg", "image/svg+xml"), (".png", "image/png")):
        local = logo_dir / f"{name}{ext}"
        if local.exists():
            return FileResponse(str(local), media_type=ctype)

    sources = (
        f"https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/{name}.svg",
        f"https://cdn.simpleicons.org/{name}/ffffff",
    )
    for url in sources:
        try:
            req = _url.Request(url, headers={"User-Agent": "nexus-memory-dashboard"})
            with _url.urlopen(req, timeout=6) as resp:
                body = resp.read(200_000 + 1)
            if len(body) > 200_000 or body.lstrip()[:4] != b"<svg":
                continue
            target = logo_dir / f"{name}.svg"
            target.write_bytes(body)
            return FileResponse(str(target), media_type="image/svg+xml")
        except Exception as exc:  # noqa: BLE001 — a missing logo must never 500 the page
            _logger.debug("agent logo fetch failed for %s from %s: %s", name, url, exc)

    raise HTTPException(status_code=404, detail="no logo available")


@app.get("/api/memories/stats")
async def get_memory_stats():
    """Get memory statistics from Qdrant - scrolls ALL points for accurate counts."""
    # Sync urllib scroll (up to 500 requests) — off the event loop.
    points = await asyncio.to_thread(_scroll_all_memories, 500_000)
    
    categories = {}
    access_levels = {}
    for p in points:
        payload = p.get("payload", {})
        fields = _extract_memory_fields(payload)
        cat = fields.get("category", "unknown")
        level = fields.get("access_level", "none")
        categories[cat] = categories.get(cat, 0) + 1
        access_levels[level] = access_levels.get(level, 0) + 1
    
    total = len(points)
    
    return {
        "total": total,
        "by_category": categories,
        "by_access_level": access_levels,
    }


def _scroll_all_memories(max_points: int = 5000) -> list:
    """Scroll ALL memories from Qdrant using pagination. Returns all payloads.

    Safe cap: 500_000 points — a runaway loop guard, NOT a practical limit.
    """
    all_points = []
    offset = None
    while len(all_points) < max_points:
        body = {"limit": min(1000, max_points - len(all_points)), "with_payload": True, "with_vector": False}
        if offset:
            body["offset"] = offset
        resp = _qdrant_request(f"/collections/{COLLECTION}/points/scroll", body)
        result = resp.get("result", {})
        points = result.get("points", [])
        if not points:
            break
        all_points.extend(points)
        offset = result.get("next_page_offset")
        if not offset:
            break
    return all_points


# Payload keys that identify a scanned document (Paperless and similar imports).
_DOCUMENT_KEYS = ("doc_id", "document_id", "document_type")
# `type` values of the free-text notes from the old openclaw-memory collection.
_NOTE_TYPES = ("turn", "memory", "index")


def _display_category(payload: dict) -> str:
    """Readable category label for DISPLAY ONLY — never written back to Qdrant.

    ~4.3k points carry no `category` field, and they are not one leftover
    bucket: ~2.7k are scanned documents (doc_id/title/correspondent,
    source="paperless"), ~1.6k are free-text notes from the former
    `openclaw-memory` collection (type=turn/memory/index). Showing both as
    "uncategorized" reads like an unfinished state. The raw payloads stay
    untouched — this is a view, not a migration.
    """
    category = payload.get("category")
    if category and (not isinstance(category, str) or category.strip()):
        return str(category)

    source = payload.get("source")
    if (
        any(payload.get(k) for k in _DOCUMENT_KEYS)
        or source == "paperless"
        or (payload.get("url") and source)
    ):
        return "document"

    if payload.get("type") in _NOTE_TYPES or payload.get("_source_collection"):
        return "note"

    return "other"


def _extract_memory_fields(payload: dict) -> dict:
    """Extract normalized fields from a Qdrant payload, handling 32+ schema variants."""
    text = payload.get("text") or payload.get("content") or payload.get("title") or ""
    source = payload.get("source") or "unknown"
    category = _display_category(payload)

    # Access level: PAPERLESS = ALWAYS PRIVATE, no exceptions
    if source == "paperless":
        access_level = "private"
    elif payload.get("access_level"):
        access_level = payload.get("access_level")
    else:
        trust = payload.get("trust")
        if trust is not None:
            if trust <= 0.3:
                access_level = "private"
            elif trust >= 0.8:
                access_level = "public"
            else:
                access_level = "trusted"
        elif source in ("wiki", "hermes-plugin", "hermes-builtin"):
            access_level = "public"
        else:
            # Altbestaende ohne Stufe (12.12.2026): Der Standard beim Schreiben
            # ist "privat". Sie als "unbekannt" zu fuehren liess die Summe der
            # Stufen unter dem Gesamtstand bleiben (32 Eintraege). Vorsichtige
            # Seite: privat.
            access_level = "private"

    # Drift: explicit field only, no guessing
    drift = payload.get("drift") or "not_tracked"

    return {
        "text": text,
        "title": payload.get("title", ""),
        "category": category,
        "access_level": access_level,
        "drift": drift,
        "source": source,
        "confidence": payload.get("confidence", 0.7),
        "created_at": payload.get("created_at") or payload.get("created") or payload.get("modified") or payload.get("timestamp"),
    }


@app.get("/api/memories")
async def get_memories(category: str = "all", access_level: str = "all", drift: str = "all", source: str = "", limit: int = 500):
    """Get memories list with optional filters. Used by the D3 graph page.

    Active filters scroll the FULL collection (cap 50k) so the limit counts
    MATCHING points — otherwise rare access levels (e.g. trusted: 202 of
    21.8k) come back nearly empty and the graph looks broken.
    """
    # IMMER die volle Sammlung lesen. Ohne Filter wurde vorher nur die erste
    # Seite gelesen — ein beliebiger Ausschnitt, kein Querschnitt: bei ~75 %
    # Fakten enthaelt er praktisch nur Fakten, und die Graph-Seite zeigte dann
    # nur zwei Farben. Die volle Sammlung kostet ~0,6 s (gemessen) und macht
    # Auswahl, Zaehlung UND Filter ehrlich.
    all_points = await asyncio.to_thread(_scroll_all_memories, 500_000)

    memories = []

    for p in all_points:
        payload = p.get("payload", {})
        f = _extract_memory_fields(payload)

        # Apply filters
        if category != "all" and f["category"] != category:
            continue
        if access_level != "all" and f["access_level"] != access_level:
            continue
        if drift != "all" and f["drift"] != drift:
            continue
        if source and f["source"] != source:
            continue

        mem = {
            "id": str(p.get("id", "")),
            "text": f["text"],
            "title": f["title"],
            "category": f["category"],
            "access_level": f["access_level"],
            "access": f["access_level"],
            "confidence": f["confidence"],
            "drift": f["drift"],
            "source": f["source"],
            "created_at": f["created_at"],
            "fullText": f["text"],
        }
        memories.append(mem)

    # ECHTE Verteilung, bevor ausgewaehlt wird: die Legende darf nicht die
    # gekuerzte Auswahl widerspiegeln, sonst stuenden dort 33 statt 28.931.
    by_cat_full: dict = {}
    for mem in memories:
        by_cat_full.setdefault(mem["category"], []).append(mem)
    category_counts = {cat: len(mems) for cat, mems in by_cat_full.items()}

    # H189: trim to the requested limit. Aber als QUERSCHNITT: Round-Robin
    # ueber die Kategorien, damit eine kleine Kategorie nicht von der
    # Faktenmasse verdraengt wird.
    if len(memories) > limit:
        ordered = sorted(by_cat_full.items(), key=lambda kv: -len(kv[1]))
        picked: list = []
        idx = 0
        while len(picked) < limit:
            moved = False
            for _, group in ordered:
                if idx < len(group):
                    picked.append(group[idx])
                    moved = True
                    if len(picked) >= limit:
                        break
            if not moved:
                break
            idx += 1
        memories = picked

    # Group the (trimmed) memories for edge building.
    by_cat: dict = {}
    by_source: dict = {}
    for mem in memories:
        by_cat.setdefault(mem["category"], []).append(mem)
        by_source.setdefault(mem["source"], []).append(mem)

    # Build edges: connect memories sharing the same source OR same category
    # Each memory connects to its nearest neighbors (max 3 per group) to avoid clutter
    edges = []
    seen_pairs = set()
    for group in [by_cat, by_source]:
        for key, mems in group.items():
            if len(mems) < 2:
                continue
            # Connect each memory to up to 3 others in same group
            for i, m1 in enumerate(mems):
                for j in range(i + 1, min(i + 4, len(mems))):
                    m2 = mems[j]
                    pair = tuple(sorted([m1["id"], m2["id"]]))
                    if pair not in seen_pairs:
                        edges.append({"source": m1["id"], "target": m2["id"]})
                        seen_pairs.add(pair)

    return {"memories": memories, "edges": edges, "category_counts": category_counts}


@app.get("/api/stats")
async def get_full_stats():
    """Full stats for the D3 graph page - scans ALL memories."""
    # Sync urllib scroll (up to 500 requests) — off the event loop.
    all_points = await asyncio.to_thread(_scroll_all_memories, 500_000)

    total_resp = await _qdrant_request_async(f"/collections/{COLLECTION}")
    total = total_resp.get("result", {}).get("points_count", 0)

    by_cat = {}
    by_drift = {}
    sources = set()
    confidences = []
    confidences_real = 0
    grown_week = 0
    last_memory_at = None
    last_memory_dt = None

    import datetime as _dt
    week_ago = datetime.now(timezone.utc) - _dt.timedelta(days=7)

    for p in all_points:
        payload = p.get("payload", {})
        f = _extract_memory_fields(payload)

        by_cat[f["category"]] = by_cat.get(f["category"], 0) + 1
        by_drift[f["drift"]] = by_drift.get(f["drift"], 0) + 1
        sources.add(f["source"])
        # W30-2: `payload.get("confidence", 0.7)` only covers a MISSING key —
        # an explicit `"confidence": null` (or a str/bool) reached the
        # aggregation and crashed sum() with TypeError. Non-numeric values
        # fall back to the neutral default (bool is an int subclass — exclude
        # it explicitly).
        _conf = f["confidence"]
        confidences.append(
            _conf if isinstance(_conf, (int, float)) and not isinstance(_conf, bool) else 0.7
        )
        if payload.get("confidence") is not None:
            confidences_real += 1

        # Growth + freshness: created_at comes in many schema variants.
        created = f.get("created_at")
        ts = None
        if isinstance(created, (int, float)):
            # seconds or milliseconds epoch. An out-of-range value (absurdly
            # large or negative) makes fromtimestamp raise — that must not
            # abort the whole /api/stats response.
            try:
                ts = datetime.fromtimestamp(created / 1000 if created > 1e11 else created, tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                ts = None
        elif isinstance(created, str) and created.strip():
            try:
                raw = created.strip().replace("Z", "+00:00")
                ts = datetime.fromisoformat(raw)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
            except Exception:
                ts = None
        if ts is not None:
            if ts >= week_ago:
                grown_week += 1
            if last_memory_at is None or ts > last_memory_dt:
                last_memory_dt = ts
                last_memory_at = ts.isoformat()

    avg_conf = sum(confidences) / len(confidences) if confidences else 0.7

    # Count edges (same-source + same-category links)
    edge_count = sum(v - 1 for v in by_cat.values() if v > 1)

    # Map drift statuses to fresh/drifting/drifted for the dashboard
    drift_summary = {
        "fresh": by_drift.get("fresh", 0),
        "drifting": by_drift.get("drifting", 0),
        "drifted": by_drift.get("drifted", 0),
        "not_tracked": by_drift.get("not_tracked", 0),
    }

    return {
        "total_memories": total,
        "total_edges": edge_count,
        "avg_confidence": avg_conf,
        # Counted during the scan above — the previous second full pass over
        # every point was redundant (and the counter was dead code).
        "confidence_real_count": confidences_real,
        "total_unique_sources": len(sources),
        "by_category": by_cat,
        "by_drift_status": drift_summary,
        # Newbie-truth metrics: growth, freshness, duplicates
        "grown_this_week": grown_week,
        "last_memory_at": last_memory_at,
        "by_category_counts": {k: v for k, v in sorted(by_cat.items(), key=lambda x: -x[1])},
    }


@app.get("/api/graph")
async def get_graph_data():
    """Get memory graph data (categories as nodes, shared attributes as edges).

    The category counts come from the FULL collection. A single first-page
    scroll is an arbitrary window and not a sample: with roughly three quarters
    of the store being facts, the rare categories (session, belief, preference)
    never appear inside it, so the graph looked as if the store held nothing but
    facts. The counts are complete now, and the node budget is spread over the
    categories so a small one stays visible next to the mass of facts.
    """
    all_points = await asyncio.to_thread(_scroll_all_memories, 500_000)

    by_cat: dict[str, list] = {}
    for p in all_points:
        fields = _extract_memory_fields(p.get("payload", {}))
        # Same helper as _extract_memory_fields: both display paths must agree.
        cat = fields.get("category") or _display_category(p.get("payload", {}))
        text = (fields.get("text") or "")[:100]
        by_cat.setdefault(cat, []).append({
            "id": p.get("id", ""),
            "label": text[:50],
            "category": cat,
            "access_level": fields.get("access_level", "none"),
            "full_text": text,
        })

    categories = {cat: len(items) for cat, items in by_cat.items()}

    per_cat = max(1, GRAPH_NODE_BUDGET // max(1, len(by_cat)))
    nodes = [node for items in by_cat.values() for node in items[:per_cat]]
    
    # Build category nodes
    cat_nodes = [
        {"id": f"cat-{cat}", "label": cat, "category": "meta", "count": count}
        for cat, count in categories.items()
    ]
    
    # Build edges: memory → category
    edges = [
        {"source": n["id"], "target": f"cat-{n['category']}"}
        for n in nodes
    ]
    
    return {
        "nodes": cat_nodes + nodes,
        "edges": edges,
        "categories": categories,
    }


@app.get("/api/health")
async def health_check():
    """Detailed health check."""
    checks = {}
    
    # Qdrant
    def _probe_qdrant_healthz() -> None:
        # Only liveness matters — the body is not needed (no dead read).
        with urllib.request.urlopen(f"{QDRANT_URL}/healthz", timeout=5):
            pass

    try:
        # W30-1: blocking probe moved off the event loop.
        await asyncio.to_thread(_probe_qdrant_healthz)
        checks["qdrant"] = {"status": "ok", "detail": "alive"}
    except Exception as e:
        checks["qdrant"] = {"status": "error", "detail": str(e)}

    # Collection
    try:
        resp = await _qdrant_request_async(f"/collections/{COLLECTION}")
        result = resp.get("result", {})
        checks["collection"] = {
            "status": "ok" if result.get("status") in ("green", "yellow", "red") or "points_count" in result else "error",
            "name": COLLECTION,
            "points": result.get("points_count", 0),
            "vectors_config": result.get("config", {}).get("params", {}).get("vectors", {}),
        }
    except Exception as e:
        checks["collection"] = {"status": "error", "detail": str(e)}
    
    # Embedding provider - EINE Quelle der Wahrheit (siehe _detect_embed_provider)
    embed_provider = _detect_embed_provider()
    if embed_provider == "unknown":
        try:
            await asyncio.to_thread(_probe_ollama, 2)
            embed_provider = "ollama"
        except Exception as e:
            _logger.debug("health: ollama probe failed: %s", e)
    checks["embedding"] = {
        "status": "ok" if embed_provider != "unknown" else "warning",
        "provider": embed_provider,
    }
    
    # Overall
    all_ok = all(c.get("status") == "ok" for c in checks.values())
    checks["overall"] = "healthy" if all_ok else "issues"
    
    return checks


@app.post("/api/backup", dependencies=[Depends(verify_local_mutation)])
async def trigger_backup():
    """Trigger a manual backup (full JSON export via the production backup engine)."""
    try:
        from nexus_memory.mcp_server import MemoryStore, QDRANT_HOST, QDRANT_PORT
        from qdrant_client import QdrantClient

        store = MemoryStore.__new__(MemoryStore)
        # Only the pieces the backup engine touches — no embedding init, no
        # collection side effects. Fail loud if the engine grows a new dependency.
        store.client = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
        store._embedder = None
        store._hybrid_retriever = None
        store._skill_graph = None
        store._scope_centroids = None
        result = store._do_backup()
        return {"status": "ok", "backup_path": result}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def _new_agent_starts_as_owner() -> bool:
    """True while the registry is empty: the first agent is the owner.

    The owner gets private visibility and the admin role — otherwise a fresh
    installation has nobody who can manage it. Every later agent starts with
    trusted/know and is raised by the user, never by the connect button.
    """
    try:
        from nexus_memory.agent_detect import _load_registry_unlocked as _load_registry

        registry = _load_registry()
        # ``unidentified`` ist kein Agent, und das Dashboard ist nur das
        # Fenster auf sie — beide besetzen den Eigentuemer-Platz nicht.
        return not [
            a for a in (registry.get("agents") or [])
            if a.get("id") != "unidentified" and a.get("harness") != "dashboard"
        ]
    except Exception as exc:  # noqa: BLE001 — fail closed: assume an owner exists
        _logger.debug("connect: registry unreadable, assuming owner exists: %s", exc)
        return False


PLUGIN_NAME = "@local/dsh-nexus-memory"


def _tag_dsh_harness(agent_id: str) -> None:
    """Vermerke ``harness: dsh`` am Registereintrag.

    Damit trifft ein spaeteres ``POST /enroll`` desselben Harness DIESEN
    Eintrag (Wiederverwendung statt Waise) und legt keinen zweiten an.
    """
    try:
        from nexus_memory import agent_detect as _ad

        with _ad._registry_lock():
            registry = _ad._load_registry_unlocked()
            for entry in registry.get("agents", []):
                if not isinstance(entry, dict) or entry.get("id") != agent_id:
                    continue
                if entry.get("harness") != "dsh":
                    entry["harness"] = "dsh"
                    _ad._save_registry_unlocked(registry)
                return
    except Exception as exc:  # noqa: BLE001 — tagging is best-effort
        _logger.debug("connect dsh: harness tag failed: %s", exc)


def _write_dsh_profile(profile_dir: Path, plugin_dir: Path, inst_id: str,
                       service_key: str = "") -> dict:
    """Write the plugin into ONE DSH profile. Returns {ok, action, config}."""
    pkg_path = profile_dir / "package.json"
    existing: dict = {}
    if pkg_path.exists():
        try:
            existing = json.loads(pkg_path.read_text())
        except Exception as exc:
            return {"ok": False, "error": f"{profile_dir.name}: config unreadable: {exc}"}
        if not isinstance(existing, dict):
            return {"ok": False, "error": f"{profile_dir.name}: expected a JSON object"}
        backup = pkg_path.with_suffix(
            pkg_path.suffix + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        )
        backup.write_text(pkg_path.read_text())

    deps = existing.setdefault("dependencies", {})
    link = f"link:{plugin_dir}"
    already = deps.get(PLUGIN_NAME) == link
    deps[PLUGIN_NAME] = link

    profile = existing.setdefault("dsh", {}).setdefault("profile", {})
    bundles = profile.setdefault("bundles", [])
    if PLUGIN_NAME not in bundles:
        bundles.append(PLUGIN_NAME)

    pkg_path.write_text(json.dumps(existing, indent=2) + "\n")
    agent_note = _write_dsh_agent_id(profile_dir, plugin_dir, inst_id, service_key)
    return {
        "ok": True,
        "action": "already-connected" if already else "connected",
        "config": str(pkg_path),
        "profile": profile_dir.name,
        "agent_id_written": agent_note,
    }


def _write_dsh_agent_id(profile_dir: Path, plugin_dir: Path, inst_id: str,
                        service_key: str = "") -> str:
    """Make the profile say WHO it is, so its reads/writes are not anonymous.

    A profile patch REPLACES the bundle config instead of merging into it, so
    the block has to carry the full defaults. Those defaults are read from the
    plugin's own patch file — one source of truth.
    """
    patch_path = profile_dir / "cordis.patch.yml"
    defaults: dict = {}
    try:
        import re as _re

        src = (plugin_dir / "cordis.patch.yml").read_text()
        for key in ("transport", "baseUrl", "keyFile", "accessLevel", "captureCategory",
                    "recall", "recallLimit", "recallBudgetChars", "recallTimeoutMs",
                    "capture", "captureMinChars", "captureMaxChars", "captureSubagents"):
            m = _re.search(rf"^\s*{key}:\s*(.+?)\s*$", src, _re.MULTILINE)
            if m:
                defaults[key] = m.group(1).strip().strip("'\"")
    except Exception:  # noqa: BLE001 — fall back to a minimal block
        defaults = {}

    agent_id = str(inst_id).strip()
    lines = [
        "",
        "# == nexus memory: who is speaking (written by the dashboard connect)",
        "- id: nexus-memory",
        "  config:",
    ]
    for key, value in defaults.items():
        lines.append(f"    {key}: {value}")
    lines.append(f"    agentId: {agent_id}")
    key_line = f'    serviceKey: "{service_key}"' if service_key else ""
    if key_line:
        # Der eigene Schluessel des Harness (15.11.2026). Er steht in der
        # Profil-Datei, nicht in der Antwort — angezeigt wird er nie.
        lines.append(key_line)
    block = "\n".join(lines) + "\n"

    try:
        current = patch_path.read_text() if patch_path.exists() else ""
        if "agentId:" in current:
            if not key_line or "serviceKey:" in current:
                return "already-set"
            # Ein Profil aus der Zeit vor den Agentenschluesseln: die
            # Schluesselzeile in den BESTEHENDEN Block setzen (gleiche
            # Einrueckung), statt einen zweiten Block anzulegen.
            rows = current.splitlines()
            for index, row in enumerate(rows):
                if row.strip().startswith("agentId:"):
                    rows.insert(index + 1, key_line)
                    break
            if patch_path.exists():
                backup = patch_path.with_suffix(
                    patch_path.suffix + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
                )
                backup.write_text(current)
            patch_path.write_text("\n".join(rows) + "\n")
            return "key-added"
        if patch_path.exists():
            backup = patch_path.with_suffix(
                patch_path.suffix + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            )
            backup.write_text(current)
        patch_path.write_text(current.rstrip("\n") + "\n" + block)
        return "written"
    except Exception as exc:  # noqa: BLE001 — connect must not fail on this
        _logger.debug("connect dsh: agent id not written: %s", exc)
        return f"failed: {exc}"


def _connect_dsh(inst: dict):
    """Install the Nexus plugin into every profile of this DSH installation.

    Works for any profile on any OS: the installation folder comes from
    detection, the plugin from this repository. Each profile file is backed up
    before the write (Regel 1). Starting DSH stays the user's step — bundle
    lists are only read at start.
    """
    root = Path(inst.get("config_dir") or "")
    if not root.is_dir():
        return JSONResponse({"error": f"installation not found: {root}"}, status_code=400)

    plugin_dir = Path(__file__).parent.parent / "plugins" / "dsh"
    if not (plugin_dir / "package.json").exists():
        return JSONResponse(
            {"error": "the DSH plugin is missing from this installation"}, status_code=500
        )

    # Profiles live in <root>/profiles/<name>; a flat install has no profiles.
    profiles_dir = root / "profiles"
    targets = (
        sorted(p for p in profiles_dir.iterdir() if p.is_dir())
        if profiles_dir.is_dir()
        else [root]
    )
    if not targets:
        return JSONResponse({"error": f"no DSH profile found under {root}"}, status_code=400)

    inst_id = str(inst.get("id") or "")
    # VOR dem Ausstellen lesen: ``issue_key`` legt den Eintrag an, und danach
    # waere das Register nicht mehr leer — der erste Agent wuerde seinen
    # Eigentuemer-Status verlieren.
    owner = _new_agent_starts_as_owner()
    # 15.11.2026: der Harness bekommt einen EIGENEN Schluessel. Er wird in die
    # Profil-Datei geschrieben (nicht angezeigt) — der Installationsschluessel
    # in der Datei wuerde auf /mcp nur noch 401 bekommen.
    service_key = ""
    try:
        from nexus_memory.service_auth import issue_key

        service_key = issue_key(inst_id, inst.get("name") or "DSH")
        _tag_dsh_harness(inst_id)
    except Exception as exc:  # noqa: BLE001 — the plugin enrols itself as a fallback
        _logger.debug("connect dsh: key issue failed: %s", exc)

    results = [_write_dsh_profile(p, plugin_dir, inst_id, service_key)
               for p in targets]

    # Writing the entry is not enough: the bundle must be installed, otherwise
    # DSH skips it at boot ("cannot resolve profile bundle"). Run the official
    # installer per profile and report what happened.
    import subprocess

    for res, prof in zip(results, targets):
        if not res.get("ok"):
            continue
        try:
            run = subprocess.run(
                ["dsh", "plugin", "--profile", prof.name, "install"],
                capture_output=True, text=True, timeout=180,
            )
            res["installed"] = run.returncode == 0
            if run.returncode != 0:
                res["install_error"] = (run.stderr or run.stdout).strip()[-300:]
        except Exception as exc:  # noqa: BLE001 — report, never crash the click
            res["installed"] = False
            res["install_error"] = str(exc)[:300]

    failed = [r for r in results if not r.get("ok")]
    if failed and len(failed) == len(results):
        return JSONResponse({"error": failed[0]["error"]}, status_code=500)

    try:
        from nexus_memory.agent_detect import register_agent

        register_agent(
            agent_id=inst["id"],
            name=inst.get("name") or "DSH",
            icon="",  # never a stand-in animal: the logo comes from the database
            trust_level="private" if owner else "trusted",
            install_type="plugin+mcp",
            config_dir=str(root),
        )
        if owner:
            from nexus_memory.agent_detect import set_agent_role

            set_agent_role(inst["id"], "admin")
    except Exception as exc:  # noqa: BLE001 — registration is best-effort
        _logger.debug("connect dsh: registration failed: %s", exc)

    return {
        "status": "ok",
        "action": "already-connected" if all(r.get("action") == "already-connected" for r in results) else "connected",
        "profiles": [r for r in results if r.get("ok")],
        "failed": failed or None,
        "restart_required": True,
    }


@app.post("/api/agents/{agent_id}/connect", dependencies=[Depends(verify_local_mutation)])
async def connect_agent(agent_id: str):
    """One-click connect: write the nexus MCP entry into the agent's own config.

    Connection (maintainer semantics) — Nexus registers itself in a detected agent.
    Every config write is preceded by a timestamped .bak backup (Regel 1),
    the operation is idempotent (already connected → no-op success).
    """
    config_paths = {
        "windsurf": (Path.home() / ".codeium" / "windsurf" / "mcp_config.json", "json"),
        "pi": (Path.home() / ".pi" / "agent" / "settings.json", "json"),
    }
    if agent_id not in config_paths:
        # Not one of the fixed-config agents: look the INSTANCE up by its id and
        # connect it where it actually lives (a profile, any OS, any folder).
        try:
            from nexus_memory.agent_detect import detect_all_agents

            inst = next(
                (a for a in detect_all_agents().get("detected_agents", []) if a.get("id") == agent_id),
                None,
            )
        except Exception as exc:  # noqa: BLE001 — detection must not 500 the click
            _logger.debug("connect: detection failed: %s", exc)
            inst = None
        if inst and inst.get("type") == "deepseek-harness":
            return _connect_dsh(inst)
        return JSONResponse({"error": f"no config target known for '{agent_id}'"}, status_code=400)

    cfg_path, fmt = config_paths[agent_id]
    nexus_entry = {
        "nexus": {"command": "nexus-memory", "args": [], "env": {}}
    }

    existing: dict = {}
    if cfg_path.exists():
        try:
            existing = json.loads(cfg_path.read_text())
        except Exception as exc:
            return JSONResponse({"error": f"config unreadable: {exc}"}, status_code=500)
        if not isinstance(existing, dict):
            return JSONResponse(
                {"error": "config unreadable: expected a JSON object"},
                status_code=500,
            )

    servers = existing.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        # A non-object "mcpServers" would make servers.update() raise an opaque
        # 500 — fail with a clear error like the unreadable-config path above.
        return JSONResponse(
            {"error": "config unreadable: mcpServers must be a JSON object"},
            status_code=500,
        )
    already = "nexus" in servers
    if not already:
        # Backup before write (Regel 1: proof first)
        if cfg_path.exists():
            backup = cfg_path.with_suffix(
                cfg_path.suffix + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            )
            backup.write_text(cfg_path.read_text())

        servers.update(nexus_entry)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(existing, indent=2) + "\n")

    # Register in the agents registry so the agent moves to Connected Agents.
    meta: dict = {}
    try:
        from nexus_memory.agent_detect import detect_all_agents, register_agent

        detected = {a["id"]: a for a in detect_all_agents().get("detected_agents", [])}
        meta = detected.get(agent_id) or {}
        register_agent(
            agent_id=agent_id,
            name=meta.get("name") or agent_id,
            icon="",  # never a stand-in animal: the logo comes from the database
            # Rule (10.10.2026): the user connected this agent themselves on this
            # machine, so it is the owner — full read access by default. Narrowing
            # it down (trusted/public) stays a deliberate dashboard choice.
            trust_level="trusted",  # a newly connected agent starts here, never private
            install_type="mcp",
            config_dir=meta.get("config_dir") or str(cfg_path.parent),
        )
    except Exception as e:
        # registration is best-effort; the config write itself succeeded.
        _logger.debug("connect: agent registration failed: %s", e)

    # 15.11.2026: der Agent bekommt einen EIGENEN Schluessel — der
    # Installationsschluessel darf keine Daten mehr lesen. Der Klartext steht
    # GENAU EINMAL in dieser Antwort (Feld ``key``); gespeichert ist nur sein
    # SHA-256. Erneutes Verbinden stellt einen neuen aus, der alte verfaellt.
    try:
        from nexus_memory.service_auth import issue_key

        key = issue_key(agent_id, meta.get("name") or agent_id)
    except Exception as e:  # noqa: BLE001 — report, never half-connect silently
        _logger.debug("connect: key issue failed: %s", e)
        return JSONResponse(
            {"error": f"config written, but no agent key could be issued: {e}"},
            status_code=500)

    return {
        "status": "ok",
        "action": "connected" if not already else "already-connected",
        "config": str(cfg_path),
        "key": key,
        "key_notice": "shown once — this is the agent's own key; it is never shown again",
    }


@app.post("/api/agents/{agent_id}/disconnect", dependencies=[Depends(verify_local_mutation)])
async def disconnect_agent(agent_id: str):
    """Toggle Off: remove the nexus MCP entry from the agent's own config.

    Reverse of connect (maintainer toggle semantics). Guards:
    - only pure-MCP agents are disconnectable via the dashboard; agents
      whose install_type contains "plugin" are wired into the host core
      and must never be touched by a web click (Regel 1 spirit).
    - the config write is preceded by a timestamped .bak backup.
    """
    config_paths = {
        "windsurf": (Path.home() / ".codeium" / "windsurf" / "mcp_config.json", "json"),
        "pi": (Path.home() / ".pi" / "agent" / "settings.json", "json"),
    }
    if agent_id not in config_paths:
        return JSONResponse({"error": f"no config target known for '{agent_id}'"}, status_code=400)

    # Guard: never disconnect plugin-embedded agents from the web UI.
    try:
        from nexus_memory.agent_detect import load_agents_registry

        reg_entry = next(
            (a for a in load_agents_registry().get("agents", []) if a.get("id") == agent_id),
            None,
        )
        if reg_entry and "plugin" in (reg_entry.get("install_type") or ""):
            return JSONResponse(
                {"error": "plugin-embedded agent — disconnect only via its host config"},
                status_code=403,
            )
    except Exception as e:
        # registry read failure must not silently allow/deny; config is
        # authoritative — log it for diagnosis.
        _logger.debug("disconnect: registry read failed: %s", e)

    cfg_path, fmt = config_paths[agent_id]

    existing: dict = {}
    if not cfg_path.exists():
        # Nothing wired in the config: still drop a stale registry entry.
        removed = False
        try:
            from nexus_memory.agent_detect import unregister_agent

            removed = unregister_agent(agent_id)
        except Exception:
            removed = False
        return {"status": "ok", "action": "not-wired", "registry_removed": removed}

    try:
        existing = json.loads(cfg_path.read_text())
    except Exception as exc:
        return JSONResponse({"error": f"config unreadable: {exc}"}, status_code=500)
    if not isinstance(existing, dict):
        return JSONResponse(
            {"error": "config unreadable: expected a JSON object"},
            status_code=500,
        )

    servers = existing.get("mcpServers") or {}
    if "nexus" not in servers:
        removed = False
        try:
            from nexus_memory.agent_detect import unregister_agent

            removed = unregister_agent(agent_id)
        except Exception:
            removed = False
        return {"status": "ok", "action": "already-disconnected", "registry_removed": removed}

    # Backup before write (Regel 1: proof first)
    backup = cfg_path.with_suffix(
        cfg_path.suffix + f".bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    )
    backup.write_text(cfg_path.read_text())

    servers.pop("nexus")
    if servers or existing.keys() - {"mcpServers"}:
        existing["mcpServers"] = servers
        cfg_path.write_text(json.dumps(existing, indent=2) + "\n")
    else:
        # The file existed ONLY to hold the nexus entry — remove it entirely
        # so a bare leftover config does not re-trigger detection.
        cfg_path.unlink()

    # Drop the agent from the registry so it moves back to Available.
    removed = False
    try:
        from nexus_memory.agent_detect import unregister_agent

        removed = unregister_agent(agent_id)
    except Exception:
        removed = False
    return {"status": "ok", "action": "disconnected", "registry_removed": removed}


@app.get("/api/detect")
async def detect_agents():
    """Run agent auto-detection."""
    return detect_all_agents()


@app.get("/api/service-log")
async def service_log_events(limit: int = 200, action: str = "", actor: str = "",
                             date: str = ""):
    """Das Bewegungsprotokoll — wer hat wann was getan.

    Quelle ist ausschliesslich ``nexus_memory.service_log``: dieselben
    Funktionen, die das CLI benutzt (``read_events``, ``verify_chain``). Die
    Datei wird hier nicht nachgebaut, und ``serve.log`` (das technische
    Zugriffslog) wird nicht angefasst — dort stehen nur HTTP-Zeilen, keine
    Vorgaenge.

    Ein Tag ohne Datei ist ein LEERER Tag, kein Fehler: HTTP 200 mit
    ``count: 0``. Ein 404 waere eine Aussage ueber das Protokoll, die hier
    niemand treffen kann.
    """
    from nexus_memory import service_log

    # FastAPI weist ein nicht-numerisches ``limit`` selbst mit 422 ab; hier
    # bleibt nur die Spanne: 1..1000, Vorgabe 200.
    limit = max(1, min(limit, 1000))
    day = (date or "").strip() or datetime.now(timezone.utc).date().isoformat()
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        # Ein stillschweigend auf "heute" korrigiertes Datum zeigt einen
        # anderen Tag als angefragt — das muss der Aufrufer sehen.
        return JSONResponse({"error": f"date {day!r} is not YYYY-MM-DD"},
                            status_code=400)

    def _read() -> tuple[dict, list]:
        """Datei-I/O ausserhalb des Event-Loops (W30-1)."""
        path = (service_log.log_dir()
                / f"{service_log.FILE_PREFIX}{day}{service_log.FILE_SUFFIX}")
        chain = service_log.verify_chain(path)
        events = service_log.read_events(
            limit=limit, action=(action or "").strip() or None,
            actor=(actor or "").strip() or None, day=day,
        )
        return chain, events

    chain, events = await asyncio.to_thread(_read)
    return {"chain": chain, "count": len(events), "events": events}


@app.get("/", response_class=HTMLResponse)
async def dashboard_home():
    html_path = DASHBOARD_DIR / "static" / "index.html"
    if html_path.exists():
        return HTMLResponse(content=html_path.read_text(), headers={"Cache-Control": "no-cache"})
    return HTMLResponse(content="<h1>Nexus Memory Dashboard</h1><p>UI not found. Run from nexus-memory/dashboard/</p>")

@app.get("/graph", response_class=HTMLResponse)
async def graph_page():
    html_path = DASHBOARD_DIR / "static" / "graph.html"
    if html_path.exists():
        return HTMLResponse(content=html_path.read_text())
    return HTMLResponse(content="<h1>Graph not found</h1>")


# Static files — no-cache so the dashboard UI updates land immediately
# (cached stale CSS was serving the inspector unstyled = "hingerotzt" look).
static_dir = DASHBOARD_DIR / "static"

class NoCacheStatic(StaticFiles):
    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

if static_dir.exists():
    app.mount("/static", NoCacheStatic(directory=str(static_dir)), name="static")

# Handbook (offline user guide) — ships with the package, opens from the Docs button
handbook_dir = DASHBOARD_DIR / "handbook"
if handbook_dir.exists():
    # html=True so the mount itself serves index.html for "/handbook": the
    # mount is registered before the explicit route below and Starlette matches
    # in registration order, so without it that route was unreachable and
    # "/handbook" answered 404 (StaticFiles html=False on a directory path).
    app.mount("/handbook", NoCacheStatic(directory=str(handbook_dir), html=True), name="handbook")

    @app.get("/handbook", response_class=HTMLResponse, include_in_schema=False)
    async def handbook_index():
        idx = handbook_dir / "index.html"
        if idx.exists():
            return HTMLResponse(content=idx.read_text(), headers={"Cache-Control": "no-cache"})
        return HTMLResponse(content="<h1>Handbook not found</h1>")

# Assets directory (logos, brand)
assets_dir = DASHBOARD_DIR / "assets"
if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


# Success moment (project rule 07.09/09.09: a finished install AND every update must
# SHOW the dashboard): after boot, open the browser ONCE per installation/update
# (marker file prevents re-opening on every start) and ALWAYS print the URL +
# bookmark hint — headless systems get the hint instead of the browser.
_OPEN_MARKER = Path.home() / ".nexus-dashboard-opened"


def print_url_banner(url: str) -> None:
    """Always shown: the full URL + bookmark recommendation (belt & braces)."""
    line = "\u2500" * 62
    print()
    print(line)
    print("  \U0001f9e0 Nexus Memory Dashboard is running")
    print()
    print(f"      {url}")
    print()
    print("  Tip: bookmark this address in your browser so you can")
    print("  open your memory dashboard anytime \u2014 one click, no setup.")
    print(line)
    print()


def reset_open_marker() -> None:
    """Called after a successful update so the next dashboard start re-opens
    the browser \u2014 an update gets the same success moment as a fresh install."""
    import contextlib
    with contextlib.suppress(Exception):
        _OPEN_MARKER.unlink()


def maybe_open_browser(url: str) -> None:
    """Open the browser once per installation/update. Never crash, never nag.
    NEXUS_DASHBOARD_NO_OPEN=1 (headless hosts, e.g. the Mac Mini) skips the
    browser pop and keeps the banner \u2014 the URL hint is the success moment."""
    try:
        import os
        if os.environ.get("NEXUS_DASHBOARD_NO_OPEN", "").strip().lower() in ("1", "true", "yes"):
            return
        if _OPEN_MARKER.exists():
            return  # already shown before \u2014 no spam
        _OPEN_MARKER.parent.mkdir(parents=True, exist_ok=True)
        _OPEN_MARKER.write_text(url, encoding="utf-8")
        import webbrowser
        webbrowser.open(url)
        print(f"Opened dashboard in your browser: {url}")
    except Exception as exc:  # headless/SSH/no default browser \u2014 hint suffices
        logging.info("dashboard: browser auto-open skipped (%s)", exc)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Nexus Memory Dashboard")
    parser.add_argument("--port", type=int, default=9121)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    args = parser.parse_args()
    # Derive the printed/bookmarked URL from --host so it is reachable: a
    # wildcard bind (0.0.0.0) maps to loopback for the banner.
    host = args.host
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    url = f"http://{host}:{args.port}"

    print_url_banner(url)
    maybe_open_browser(url)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()