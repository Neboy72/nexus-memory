"""
nexus-memory — MCP Server (v0.4.0)
Universal Memory Layer for AI Agents

Integrates all nexus v2.8.0 features:
- MemoryCategory Enum (fact, belief, session, rule, preference, temp)
- Provenance (source_url, confidence)
- Guardrails (content length, PII hints)
- Access Control (public/trusted/private)
- Qdrant vector storage
- Embedding: auto-detect (sentence-transformers local; cloud only when named explicitly)
"""

import asyncio
import contextlib
import contextvars

# W32-14(a): fcntl is POSIX-only. A module-scope ``import fcntl`` made the
# whole MCP server unimportable on Windows; guard it and degrade to
# create-only locking below.
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

# msvcrt is Windows-only, the mirror image of the fcntl guard above. Same
# pattern as fuel_chain: both imports are optional so the module stays
# importable everywhere.
try:  # pragma: no cover - POSIX
    import msvcrt
except ImportError:
    msvcrt = None

import ipaddress
import json
import logging
import os
import re
import socket
import stat as stat_module
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import mcp.server.stdio
import mcp.types as types
from mcp.server import Server
from mcp.server.models import InitializationOptions
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

# Integrate from the nexus package (v2.8.0+ features)
import nexus
from nexus import MemoryCategory, __version__ as nexus_version

# Who stored a memory (explicit → NEXUS_AGENT_ID → UNIDENTIFIED_AGENT_ID).
# Distinct from ``source``, which says where the INFORMATION came from.
from nexus_memory.agent_detect import (
    MissingAgentIdError,
    agent_role,
    require_agent_id,
    resolve_agent_id,
    resolve_instance_id,
)

# Bewegungsprotokoll (wer hat wann was getan) — eine Zeile je Vorgang, ohne
# Inhalt. Fail-open: ein Protokollfehler verhindert keinen Vorgang.
from nexus_memory import service_log

# Rollen und Eigentum (15.11.2026): welche Stufe welches Werkzeug darf.
from nexus_memory import roles

# Die Auswahlregel des Abrufs (20.11.2026) — Kategorien und Mindestpunktzahl
# an EINER Stelle, damit MCP und Plugins dieselbe Regel benutzen.
from nexus_memory import recall_policy as _recall_policy

# Repo-Root dynamisch ableiten (nexus/ liegt im Repo-Root)
_NEXUS_REPO = os.path.dirname(os.path.dirname(nexus.__file__))
NEXUS_REPO_PATH = os.environ.get("NEXUS_REPO_PATH", _NEXUS_REPO)

# Strong references to fire-and-forget tasks: asyncio only keeps weak
# references, so an unreferenced task can be GC'd before it finishes and its
# exception is never observed. Discarded again on completion.
_BACKGROUND_TASKS: set = set()

# ── Auto-load .env files ──────────────────────────────────────────
# Load from NEXUS_ENV_FILE explicit path, then ~/.hermes/.env.
#
# NEVER the current working directory: this module is imported as a library
# by the Hermes provider (for `_normalize_scope`), so a `cwd/.env` read here
# would let any directory the host process happens to sit in inject arbitrary
# environment variables (API keys included) before the real server even starts.
# The server's own `~/.hermes/.env` read is the Hermes-sanctioned home config;
# an explicit path stays available through NEXUS_ENV_FILE for other setups.
#
# The shared ~/.hermes/.env also carries every other host secret (Telegram,
# gateway tokens, ...). Only keys Nexus itself reads are copied into the
# service process; foreign Hermes variables never enter the service env and
# values are never logged. NEXUS_ENV_FILE follows the same allow-list.
_ENV_FILE_PROVIDER_KEYS = frozenset({
    "OPENAI_API_KEY",
    "GOOGLE_API_KEY",
    "JINA_API_KEY",
    "OPENROUTER_API_KEY",
    "NOUS_API_KEY",
    "OLLAMA_API_KEY",
})


def _env_file_key_allowed(key: str) -> bool:
    """True only for keys Nexus really reads: NEXUS_* and provider keys."""
    return key.startswith("NEXUS_") or key in _ENV_FILE_PROVIDER_KEYS


def _load_env_file(env_path: Path, environ: Optional[dict] = None) -> None:
    """Copy allowed keys from one .env file; the process env always wins."""
    if not env_path.exists():
        return
    target = os.environ if environ is None else environ
    try:
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip("'\"")
                if _env_file_key_allowed(key) and key not in target:
                    target[key] = val
    except Exception as exc:
        # Name and exception type only; never a line or value from the file.
        logging.warning("env-file: could not read %s (%s)",
                        env_path, type(exc).__name__)


env_paths = []
custom_env = os.environ.get("NEXUS_ENV_FILE")
if custom_env:
    env_paths.append(Path(custom_env))
env_paths.append(Path.home() / ".hermes" / ".env")

for env_path in env_paths:
    _load_env_file(env_path)

# ── Config ────────────────────────────────────────────────────────

QDRANT_HOST = os.environ.get("NEXUS_QDRANT_HOST", "localhost")
QDRANT_PORT = int(os.environ.get("NEXUS_QDRANT_PORT", "6333"))
COLLECTION_NAME = os.environ.get("NEXUS_COLLECTION", "nexus")

# Kandidatenpool fuer die Hybride Suche — Untergrenze, unabhaengig von der
# Ausgabegrenze (16.11.2026). Begruendung: Der Pool wurde vorher aus `limit`
# abgeleitet (limit*2). Bei einer Grenze von 3 bis 5 — der Art, wie Agenten
# fragen — passten nur wenige Kandidaten hinein, und die waren oft fremde
# Sitzungsprotokolle, die der Aufrufer nicht sehen darf. Nach dem Aussieben
# blieb dann nichts uebrig, und ein leerer Abruf sieht aus wie "nicht
# vorhanden". Gemessen: Zitat-Abfrage lieferte bei Grenze 3/5/6 null Treffer,
# bei Grenze 20 zehn — mit dem gesuchten Eintrag auf Platz 1.
HYBRID_POOL_FLOOR = 100
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY", "")


# ── Webhook Subscriptions ─────────────────────────────────────────

# Event types emitted by the MCP server when memory state changes.
# Subscriptions are stored as plain JSON in ~/.nexus-webhooks.json so the
# feature has zero new dependencies and no impact on the Qdrant collection.
WEBHOOK_EVENTS = ("memory.remember", "memory.update", "memory.forget", "fuel.exhausted")
WEBHOOK_STORE_PATH = Path.home() / ".nexus-webhooks.json"


def _assert_ssrf_safe(url: str, *, what: str = "url") -> None:
    """Raise ValueError if ``url`` targets loopback/link-local/private/reserved
    space. Canonical SSRF gate (v0.20.2 hardening): hostname resolution via
    socket.getaddrinfo (covers decimal-IP, octal and zero-padded tricks like
    ``http://127.1/`` or ``http://2130706433/`` that ``ipaddress.ip_address``
    rejects as non-IPs), plus the original literal-IP check. Every resolved
    address must be safe.
    """
    host = urlsplit(url).hostname
    if not host:
        raise ValueError(f"{what} has no hostname: {url!r}")
    h = host.lower().rstrip(".")
    if h == "localhost" or h.endswith(".local") or h == "metadata.google.internal":
        raise ValueError(f"{what} must not target localhost/internal names")
    candidates: list[str] = []
    try:
        candidates.append(ipaddress.ip_address(h))
    except ValueError:
        try:
            candidates.append(ipaddress.ip_address(socket.inet_aton(h)))
        except (OSError, ValueError):
            pass
        try:
            for info in socket.getaddrinfo(h, None):
                try:
                    candidates.append(ipaddress.ip_address(info[4][0]))
                except ValueError:
                    pass
        except socket.gaierror:
            return
    for ip in candidates:
        if (ip.is_loopback or ip.is_link_local or ip.is_private
                or ip.is_unspecified or ip.is_reserved or ip.is_multicast):
            raise ValueError(f"{what} must not target a loopback/private/reserved IP")


_MSVCRT_LOCK_BYTES = 1
_LOCK_ACQUIRE_TIMEOUT_SEC = 10.0
_LOCK_RETRY_INTERVAL_SEC = 0.05
_LOCK_UNAVAILABLE_WARNED = False


def _warn_webhook_lock_unavailable() -> None:
    """Log the no-cross-process-locking fallback exactly once per process."""
    global _LOCK_UNAVAILABLE_WARNED
    if _LOCK_UNAVAILABLE_WARNED:
        return
    _LOCK_UNAVAILABLE_WARNED = True
    logging.warning(
        "WebhookStore: cross-process file lock unavailable on this platform — "
        "webhook store writes are NOT serialized against other processes "
        "(in-process lock only)"
    )


def _lock_webhook_file(fd: int) -> None:
    """Take the exclusive cross-process webhook-store lock on ``fd``.

    POSIX uses ``fcntl.flock`` exactly as before. Windows uses
    ``msvcrt.locking`` on a single byte at offset 0; msvcrt has no blocking
    mode, so acquisition is non-blocking and retried for up to
    ``_LOCK_ACQUIRE_TIMEOUT_SEC``. Mirrors ``fuel_chain._lock_budget_file``.
    With neither module available it warns once and proceeds — the asyncio
    lock still serializes coroutines in this process.
    """
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    if msvcrt is not None:
        deadline = time.monotonic() + _LOCK_ACQUIRE_TIMEOUT_SEC
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, _MSVCRT_LOCK_BYTES)
                return
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "could not acquire the webhook store lock within "
                        f"{_LOCK_ACQUIRE_TIMEOUT_SEC:.0f}s"
                    ) from exc
                time.sleep(_LOCK_RETRY_INTERVAL_SEC)
    _warn_webhook_lock_unavailable()


def _unlock_webhook_file(fd: int) -> None:
    """Release the lock taken by ``_lock_webhook_file`` on ``fd``."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, _MSVCRT_LOCK_BYTES)
        except OSError:
            pass
        return
    _warn_webhook_lock_unavailable()


class WebhookStore:
    """Persistent store for webhook subscriptions.

    Subscriptions are kept in a single JSON file (``~/.nexus-webhooks.json``
    by default) so we don't need a new Qdrant collection, a new SQLite
    database, or any new runtime dependency. The file is small (handful of
    entries) and is read / written through an ``asyncio.Lock`` so a
    concurrent ``subscribe()`` and ``unsubscribe()`` cannot lose data.

    Schema on disk::

        {
          "subscriptions": [
            {
              "id": "uuid4-string",
              "event_type": "memory.remember",
              "webhook_url": "https://example.com/hook",
              "created_at": "2026-06-13T12:34:56+00:00"
            }
          ]
        }
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else WEBHOOK_STORE_PATH
        self._lock = asyncio.Lock()

    # ---- low-level IO --------------------------------------------------

    @contextlib.contextmanager
    def _file_lock(self):
        """Cross-process flock over the WHOLE read-modify-write cycle.

        The asyncio.Lock above only serializes coroutines inside THIS
        process. Several MCP server processes can share
        ``~/.nexus-webhooks.json`` (multiple agents, parallel test runs),
        and read-modify-write without a file lock silently loses the other
        process' subscription. flock() conflicts across file descriptors,
        so it serializes other processes AND other threads (every caller
        opens its own fd on the sidecar lock file). Same pattern as the
        agent_detect registry (``_registry_lock``).
        """
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = open(lock_path, "a+")
        try:
            # W32-14(a): fcntl.flock on POSIX; on Windows msvcrt.locking on a
            # byte of the same sidecar file (cross-process serialization is
            # real on both platforms now). Only when neither module exists
            # does this degrade to the in-process asyncio.Lock — and it warns.
            _lock_webhook_file(lock_file.fileno())
            try:
                yield
            finally:
                _unlock_webhook_file(lock_file.fileno())
        finally:
            lock_file.close()

    @contextlib.asynccontextmanager
    async def _locked(self):
        """Hold the asyncio lock and the cross-process flock together."""
        async with self._lock:
            with self._file_lock():
                yield

    # ---- low-level IO --------------------------------------------------

    def _read_sync(self) -> list[dict]:
        """Synchronous read of the JSON file. Caller must hold both locks.

        Returns an empty list when the file is missing or unreadable so a
        fresh install / permission hiccup never breaks the MCP server.
        """
        if not self.path.exists():
            return []
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            logging.warning(f"Webhook store read failed: {exc}; starting empty")
            return []
        if not isinstance(data, dict):
            return []
        subs = data.get("subscriptions", [])
        return subs if isinstance(subs, list) else []

    def _write_sync(self, subs: list[dict]) -> bool:
        """Atomically replace the JSON file. Caller must hold both locks.

        Writes a unique temp file next to the store (flushed + fsynced)
        and os.replace()s it into place, so readers — in this or another
        process — always see either the old or the new complete document.

        Returns True on success, False when the write FAILED. Callers
        must propagate that failure: silently reporting success after a
        failed write loses the subscription on the next restart
        (data loss). Temp files are always cleaned up.
        """
        tmp_path = self.path.with_name(
            f"{self.path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
        )
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump({"subscriptions": subs}, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
        except OSError as exc:
            logging.error(f"Webhook store write failed: {exc}")
            return False
        finally:
            # Never leak the temp file, even on a failed replace.
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        return True

    # ---- public API ----------------------------------------------------

    async def list(self) -> list[dict]:
        """Return all subscriptions currently registered."""
        async with self._lock:
            return list(self._read_sync())

    async def subscribe(self, event_type: str, webhook_url: str) -> dict:
        """Register a new subscription and return it (with a fresh ``id``)."""
        if event_type not in WEBHOOK_EVENTS:
            raise ValueError(
                f"Unknown event_type {event_type!r}. "
                f"Valid: {', '.join(WEBHOOK_EVENTS)}"
            )
        if not webhook_url or not (
            webhook_url.startswith("http://") or webhook_url.startswith("https://")
        ):
            raise ValueError(
                "webhook_url must be a non-empty http:// or https:// URL"
            )

        # SSRF guard (v0.20.2 hardening): canonical gate with DNS +
        # numeric-form resolution (blocks http://127.1/, http://2130706433/).
        _assert_ssrf_safe(webhook_url, what="webhook_url")

        sub = {
            "id": str(uuid.uuid4()),
            "event_type": event_type,
            "webhook_url": webhook_url,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        async with self._locked():
            subs = self._read_sync()
            subs.append(sub)
            if not self._write_sync(subs):
                raise RuntimeError(
                    f"Webhook subscription could not be persisted to "
                    f"{self.path}: write failed"
                )
        logging.info(f"Webhook subscribed: {sub['id'][:8]} {event_type} -> {webhook_url}")
        return sub

    async def unsubscribe(self, subscription_id: str) -> bool:
        """Remove the subscription with ``subscription_id``. Returns True
        when something was actually removed, False when the id was unknown.

        Raises ``RuntimeError`` when the removal cannot be persisted —
        reporting success without a durable write would leave the
        subscription alive and let events fire after "unsubscribed".
        """
        async with self._locked():
            subs = self._read_sync()
            kept = [s for s in subs if s.get("id") != subscription_id]
            if len(kept) == len(subs):
                return False
            if not self._write_sync(kept):
                raise RuntimeError(
                    f"Webhook unsubscription could not be persisted to "
                    f"{self.path}: write failed"
                )
        logging.info(f"Webhook unsubscribed: {subscription_id[:8]}")
        return True

    async def matching(self, event_type: str) -> list:
        """Return subscriptions for ``event_type``. Used by the dispatcher."""
        async with self._lock:
            return [s for s in self._read_sync() if s.get("event_type") == event_type]


_webhook_store: Optional["WebhookStore"] = None

# Module-level singleton for MemoryStore — was missing entirely, so the first
# get_store() call raised NameError: name '_store' is not defined (every MCP
# tool call failed). Pattern mirrors _webhook_store above.
_store: Optional["MemoryStore"] = None


def get_webhook_store() -> WebhookStore:
    """Module-level singleton accessor — keeps the same pattern as
    ``get_store()`` so the webhook store can be patched in tests via
    ``monkeypatch.setattr(mcp, "_webhook_store", ...)``.
    """
    global _webhook_store
    if _webhook_store is None:
        _webhook_store = WebhookStore()
    return _webhook_store


async def dispatch_event(event_type: str, memory_id: str,
                         extra: Optional[dict] = None) -> None:
    """Fire-and-forget dispatch of ``event_type`` to every matching webhook.

    Each subscription is POSTed to in its own background task. Errors
    (timeouts, 4xx/5xx, connection failures) are caught and logged so
    a single broken subscriber can never crash the MCP server or block
    the main tool call.

    Body shape: ``{"event": ..., "memory_id": ..., "timestamp": ...}``
    plus any ``extra`` fields (e.g. fuel budget info on ``fuel.exhausted``).
    """
    if event_type not in WEBHOOK_EVENTS:
        return  # unknown events are silently ignored — defense in depth
    try:
        subs = await get_webhook_store().matching(event_type)
    except Exception as exc:
        logging.warning(f"Webhook lookup failed for {event_type}: {exc}")
        return
    if not subs:
        return

    payload = {
        "event": event_type,
        "memory_id": memory_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if isinstance(extra, dict):
        payload.update(extra)
    for sub in subs:
        url = sub.get("webhook_url")
        if not url:
            continue
        # create_task is enough — the inner coroutine catches all errors.
        try:
            task = asyncio.create_task(_post_webhook(url, payload))
            _BACKGROUND_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_TASKS.discard)
        except RuntimeError as exc:
            # No running loop (e.g. during interpreter shutdown).
            logging.debug(f"Skipping webhook fire (no loop): {exc}")


async def _post_webhook(url: str, payload: dict) -> None:
    """POST ``payload`` to ``url`` and swallow every error.

    Tried first with ``httpx.AsyncClient`` (already a transitive dep in
    the project's recall path); if it's not installed, falls back to
    ``urllib.request`` in a thread executor. Either way, every exception
    is caught and logged — webhooks are best-effort.
    """
    body = json.dumps(payload).encode("utf-8")
    try:
        # Defense-in-depth (v0.20.2): re-check at the sink — DNS may have
        # been poisoned between subscribe-time check and delivery, and
        # stored URLs predate the hardening.
        _assert_ssrf_safe(url, what="webhook_url")
        try:
            import httpx  # type: ignore
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(url, content=body,
                                          headers={"Content-Type": "application/json"})
                if resp.status_code >= 400:
                    logging.warning(
                        f"Webhook {url} returned {resp.status_code} for "
                        f"{payload.get('event')}"
                    )
                return
        except ImportError:
            pass

        # Fallback: blocking urllib in a thread so the event loop stays free.
        loop = asyncio.get_running_loop()

        def _send():
            import urllib.request
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                # Drain body so the connection can be reused.
                resp.read(1024)

        await loop.run_in_executor(None, _send)
    except Exception as exc:
        logging.warning(
            f"Webhook fire failed for {url} (event={payload.get('event')}): {exc}"
        )


# ── Embedding Provider ────────────────────────────────────────────

from nexus_memory.embeddings import EmbeddingProvider
from nexus_memory.collection_vectors import CollectionBinding, point_text
from nexus_memory.env_secret_store import _restrict_windows_acl

# ── Access Levels ──────────────────────────────────────────────────

ACCESS_PUBLIC = "public"      # All agents can see
ACCESS_TRUSTED = "trusted"    # Only trusted agents
ACCESS_PRIVATE = "private"    # Only owner / explicitly permitted

ALL_ACCESS_LEVELS = [ACCESS_PUBLIC, ACCESS_TRUSTED, ACCESS_PRIVATE]
ACCESS_HIERARCHY = {
    ACCESS_PUBLIC: 0,
    ACCESS_TRUSTED: 1,
    ACCESS_PRIVATE: 2,
}


def _salience_fallback(salience, category: str = "fact") -> float:
    """v0.15 Review-Fix: salience klemmen ohne memory_dynamics-Import.

    Identische Semantik zu normalize_salience(): Werte werden auf [0,1]
    begrenzt, None/ungültig → Kategorie-Default. Wird genutzt, falls der
    Import des Dynamics-Moduls fehlschlägt (fail-open, aber clampend).
    """
    defaults = {"rule": 0.8, "procedure": 0.8, "temp": 0.1, "session": 0.1}
    if salience is None:
        return defaults.get(category, 0.5)
    try:
        return min(1.0, max(0.0, float(salience)))
    except (TypeError, ValueError):
        return defaults.get(category, 0.5)


def _to_point_id(val):
    """Coerce a point ID to a Qdrant-friendly typed value.

    Qdrant accepts UUID strings, integer strings (auto-coerced to int), and
    raw ints. Anything else (None, unknown types) is returned as ``str(val)``.

    Returns:
        int | UUID | str
    """
    from uuid import UUID
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        if "-" in val and len(val) == 36:
            # A 36-char string with dashes is not necessarily a valid UUID
            # (non-hex shapes raise ValueError) — pass the raw id through
            # instead of failing the whole request.
            try:
                return UUID(val)
            except ValueError:
                return val
        try:
            return int(val)
        except ValueError:
            return val
    if val is None:
        return ""  # callers filter None out before calling
    return str(val)


def _read_legacy_collections() -> dict[str, str]:
    """Read the user-maintained legacy_collections mapping from config.

    This is the ONLY config read involved in Regel B (legacy unnamed
    collections). It never writes; the user must add the mapping manually.
    """
    import json as _json
    candidates = []
    hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
    # Canonical first (where the plugin's _load_config/save_config live),
    # then the bare home file, then the standalone data dir — same list as
    # the plugins, so one mapping is found wherever the user placed it.
    candidates.append(os.path.join(hermes_home, "nexus", "config.json"))
    candidates.append(os.path.join(hermes_home, "config.json"))
    candidates.append(os.path.expanduser("~/.nexus-memory/config.json"))
    for path in candidates:
        try:
            if os.path.exists(path):
                with open(path) as f:
                    cfg = _json.load(f)
                if isinstance(cfg.get("legacy_collections"), dict):
                    return dict(cfg["legacy_collections"])
        except Exception:
            continue
    return {}


def _token_jaccard(a: str, b: str) -> float:
    """Token-level Jaccard overlap between two texts (case/punctuation-agnostic).

    Used by auto-supersession as a second guard next to vector similarity:
    a high embedding score alone can fire on unrelated facts that merely
    share terminology, so replacement additionally requires substantial
    literal token overlap (>= 0.5 at the call site).
    """
    stop = {
        "the", "a", "an", "and", "or", "of", "to", "in", "on", "for",
        "is", "are", "was", "were", "be", "with", "as", "at", "by",
        "it", "its", "that", "this", "uses", "use", "via",
    }
    ta = {t for t in re.findall(r"[a-z0-9]+", (a or "").lower()) if t not in stop}
    tb = {t for t in re.findall(r"[a-z0-9]+", (b or "").lower()) if t not in stop}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _is_valid_access_level(level) -> bool:
    """True only for a known, non-empty access level string."""
    return isinstance(level, str) and level in ACCESS_HIERARCHY


# ── Scope (project/agent areas, unreleased) ─────────────────────────
_SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def _normalize_scope(scope) -> str:
    """Normalize a scope label for storage. Fail-open to 'default'.

    Valid: non-empty [a-z0-9-] string, max 40 chars. Anything else
    (None, empty, uppercase, too long, non-str) degrades to 'default'
    so callers never break — scope is a filter hint, not a contract.
    """
    if isinstance(scope, str):
        s = scope.strip().lower()
        if s and _SCOPE_RE.match(s):
            return s
    return "default"


# ── Geltungsbereich (scope, entschieden 15.11.2026) ──────────────────
# "default" ist der GEMEINSAME Bereich: Fakten, Regeln, Lehren, Prozeduren,
# Entities, Praeferenzen, Beliefs und Entscheidungen liegen dort, und jeder
# Agent liest sie, gleich wer sie geschrieben hat. Eine Zugriffsstufe heisst
# "nicht nach aussen", nicht "nur fuer den Schreiber".
# Jeder andere Wert ist ein VERBUND — die Agenten-Kennung. Dort bleiben die
# Sitzungsprotokolle (category "session"): was ein Aufbau mit seinem Modell
# bespricht, ist fuer einen fremden Aufbau Ballast (gemessen: ein fremder
# Trip-Wire-Eintrag landete im Kontext eines anderen Harness).
SHARED_SCOPE = "default"


def _caller_bundle() -> str:
    """Der Verbund des Aufrufers — seine Agenten-Kennung.

    Ein Punkt traegt ``[a-z0-9-]``; Punkt und Unterstrich einer Kennung
    (``dsh.harness``) werden auf denselben Namen abgebildet, damit eine
    plausible Kennung nicht stillschweigend im gemeinsamen Bereich landet.
    """
    return _normalize_scope(
        re.sub(r"[._]", "-", resolve_agent_id(_request_agent_id())))


def _scope_should(bundle: str) -> list:
    """Die drei Sichtbarkeits-Bedingungen als Qdrant-``should``.

    ``default`` (gemeinsam), der eigene Verbund, und Punkte OHNE ``scope``-
    Feld. Der Altbestand (27.948 Punkte am 15.11.2026) darf nicht
    verschwinden — er verhaelt sich wie ``default``.
    """
    return [
        qmodels.FieldCondition(key="scope",
                               match=qmodels.MatchValue(value=SHARED_SCOPE)),
        qmodels.FieldCondition(key="scope",
                               match=qmodels.MatchValue(value=bundle)),
        qmodels.IsEmptyCondition(is_empty=qmodels.PayloadField(key="scope")),
    ]


_PAPERLESS_CACHE: dict = {}
#: Per-request Paperless token. Authenticated clients on a shared service send
#: their profile's token in this header. Every authenticated HTTP request sets
#: the ContextVar: a missing header is stored as "" exactly like an explicitly
#: empty one, so no HTTP request can fall back to NEXUS_PAPERLESS_TOKEN from
#: the service's start environment. The header value is never logged.
PAPERLESS_TOKEN_HEADER = "x-nexus-paperless-token"
_REQUEST_PAPERLESS_TOKEN: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "nexus_request_paperless_token", default=None)


def _request_paperless_token() -> Optional[str]:
    """The Paperless token declared for the current HTTP request, or None."""
    return _REQUEST_PAPERLESS_TOKEN.get()


def _paperless_token_for_request() -> str:
    """Token for this call: the request's value, or the env in standalone use.

    On an HTTP request the middleware always sets a string: the header value,
    or "" when the header is missing. Missing and empty both mean "no Paperless
    token for this request" and never fall back to the service's start
    environment, including for the profile that started the service.
    ``None`` only means no HTTP request at all (stdio, library, direct calls),
    where ``NEXUS_PAPERLESS_TOKEN`` from the process stays the fallback.
    """
    request_token = _request_paperless_token()
    if request_token is not None:
        return request_token
    return os.environ.get("NEXUS_PAPERLESS_TOKEN") or ""


def _paperless_map(kind: str) -> dict:
    """Paperless-Kennung -> Name (correspondents, document_types, tags).

    Einmal je Stunde geholt, Fehler still: ohne Paperless zeigt die Belegsuche
    weiter Belegnummern und Titel, nur ohne Absendernamen. Der Cache ist je
    Ziel und Token getrennt (Token nur als Hash), damit zwei Profile auf einem
    gemeinsamen Dienst keine Namen des anderen sehen.
    """
    import hashlib
    import time as _t
    import urllib.request as _u
    from nexus_memory.safe_http import open_url as _safe_open
    url = (os.environ.get("NEXUS_PAPERLESS_URL") or "http://127.0.0.1:8010").rstrip("/")
    token = _paperless_token_for_request()
    if not token:
        return {}
    token_fp = hashlib.sha256(token.encode("utf-8")).hexdigest()
    cache_key = (kind, url, token_fp)
    hit = _PAPERLESS_CACHE.get(cache_key)
    if hit and _t.time() - hit[0] < 3600:
        return hit[1]
    try:
        req = _u.Request(f"{url}/api/{kind}/?page_size=1000",
                         headers={"Authorization": f"Token {token}",
                                  "Accept": "application/json"})
        with _safe_open(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        mapping = {str(item.get("id")): (item.get("name") or item.get("slug") or "")
                   for item in data.get("results", [])}
        _PAPERLESS_CACHE[cache_key] = (_t.time(), mapping)
        return mapping
    except Exception as exc:
        logging.debug(f"paperless map {kind} unavailable: {exc}")
        return {}


def _fold(text: str) -> str:
    """Kleinschreibung ohne Umlaute: "Heizöl" und "Heizoel" sind dasselbe Wort.

    Die Diktat- und Tippgewohnheit schreibt beides; ein Stichwortvergleich, der
    nur eine Form kennt, verwirft sonst jede passende Zeile.
    """
    folded = str(text or "").lower()
    for umlaut, ersatz in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        folded = folded.replace(umlaut, ersatz)
    return folded


def _excluded_sources() -> list[str]:
    """Herkunftsklassen, die nicht ins Gedaechtnis gehoeren (Belege).

    ``NEXUS_RECALL_EXCLUDE_SOURCES`` als Komma-Liste, Vorgabe leer. Belege
    werden nur ueber die Belegsuche gefunden, nie im Auto-Recall: Sie wuerden
    sonst Plaetze im Kandidatenfenster belegen und die Fakten verdraengen.
    """
    raw = os.environ.get("NEXUS_RECALL_EXCLUDE_SOURCES", "")
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


def _excluded_source_conditions() -> list[Any]:
    return [qmodels.FieldCondition(key="source", match=qmodels.MatchValue(value=s))
            for s in _excluded_sources()]


def _scope_filter(bundle: str) -> Any:
    """Dieselben drei Bedingungen als Qdrant-Filter (ohne ``must``)."""
    excluded = _excluded_source_conditions()
    if excluded:
        return qmodels.Filter(should=_scope_should(bundle), must_not=excluded)
    return qmodels.Filter(should=_scope_should(bundle))


def _scope_visible(payload: Any, bundle: str) -> bool:
    """Dieselben drei Bedingungen in Python — fuer Pfade ohne Qdrant-Filter.

    Der Volltextpfad (BM25/FTS5) laesst sich nicht in Qdrant filtern; ein
    zweiter Qdrant-Volltextfilter kostet Sekunden (gemessen). Ein fehlender
    Payload bleibt sichtbar: das ist der Altbestand-Fall, keine Freigabe
    fremder Verbunde.
    """
    if not isinstance(payload, dict):
        return True
    if str(payload.get("source") or "").lower() in _excluded_sources():
        return False                     # Belege gehoeren nicht ins Gedaechtnis
    scope = payload.get("scope")
    if scope is None:
        return True                      # Altbestand: kein Feld = gemeinsam
    text = scope.strip().lower() if isinstance(scope, str) else ""
    if not text:
        return True                      # leeres Feld ebenso
    return text in (SHARED_SCOPE, bundle)


# ── Melden statt Ueberschreiben (15.11.2026) ────────────────────────────────
# Eine Meldung haengt am Eintrag (Payload-Feld ``reports``), nicht in einer
# Oberflaeche. Der Inhalt des Punktes bleibt unberuehrt; Leser sehen den
# Zweifel als Warnzeile, entschieden wird beim Verwalter.
REPORT_STATUS_OPEN = "open"
REPORT_STATUS_ACCEPTED = "accepted"
REPORT_STATUS_REJECTED = "rejected"
REPORT_DECISIONS = ("accept", "reject")
REPORT_REASON_MIN_CHARS = 10
REPORT_WARN_MAX = 3


def _report_entries(payload: Any) -> list[dict]:
    """Die Meldungen eines Punktes — leere Liste, wenn es keine gibt."""
    if not isinstance(payload, dict):
        return []
    reports = payload.get("reports")
    if not isinstance(reports, list):
        return []
    return [r for r in reports if isinstance(r, dict)]


def _open_reports(payload: Any) -> list[dict]:
    return [r for r in _report_entries(payload)
            if r.get("status") == REPORT_STATUS_OPEN]


def _dispute_lines(payload: Any) -> list[str]:
    """Warnzeilen fuer offene Meldungen: je Meldung eine, hoechstens drei."""
    open_reports = _open_reports(payload)
    lines = [
        f"⚠ disputed by {r.get('by')}: {r.get('reason')}"
        for r in open_reports[:REPORT_WARN_MAX]
    ]
    if len(open_reports) > REPORT_WARN_MAX:
        lines.append(f"… and {len(open_reports) - REPORT_WARN_MAX} more")
    return lines


def _with_dispute_note(text: str, payload: Any) -> str:
    """Der Inhalt bleibt lesbar — die Warnzeilen kommen ZUSATZLICH darunter."""
    lines = _dispute_lines(payload)
    if not lines:
        return text
    return text + "\n" + "\n".join(lines)


def _reports_error(message: str) -> list[types.TextContent]:
    return [types.TextContent(
        type="text",
        text=json.dumps({"status": "error", "error": message}),
    )]



def _write_origin(source: str) -> str:
    """Herkunftsart fuer das Schreibtor: ``chat``, wenn keine Quelle genannt ist.

    Ein Aufruf ohne Quelle kommt aus einem Gespraech — der Agent gibt wieder,
    was er gehoert hat. Jede andere Quelle traegt ihren eigenen Namen, damit
    Text aus Dokument, Webseite oder Cron nicht als Regel durchgeht.
    """
    return str(source or "").strip().lower() or "chat"


def _valid_memory_id(value: Any) -> Optional[str]:
    """Eine vom Aufrufer gelieferte Kennung, aber nur als echtes UUID.

    Der HTTP-Schreibweg (``/write``) reicht die Kennung des Plugins durch,
    damit ein Wiederholungsversuch denselben Punkt ersetzt statt ihn zu
    verdoppeln. Alles andere wird verworfen; die Kennung wird dann frisch
    erzeugt.
    """
    if value is None or str(value).strip() == "":
        return None
    try:
        return str(uuid.UUID(str(value).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


_KEYWORD_INDEX_MODULE: object = False  # False = noch nicht geladen


def _keyword_index_module():
    """Das Stichwortindex-Modul aus dem Plugin-Verzeichnis, sonst ``None``.

    Gebaut und gelesen wird der Index im Hermes-Plugin; der Server zieht nach
    einem Schreiben nur nach. In einer reinen Paketinstallation fehlt der
    Pfad — dann bleibt das Schreiben davon unberuehrt.
    """
    global _KEYWORD_INDEX_MODULE
    if _KEYWORD_INDEX_MODULE is not False:
        return _KEYWORD_INDEX_MODULE
    module = None
    path = Path(NEXUS_REPO_PATH) / "plugins" / "memory" / "nexus" / "keyword_index.py"
    if path.is_file():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("nexus_keyword_index", path)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
        except Exception as exc:
            logging.debug(f"Stichwortindex-Modul nicht ladbar: {exc}")
    _KEYWORD_INDEX_MODULE = module
    return module


def _index_written_point(payload: dict) -> None:
    """Meldet einen erfolgreich geschriebenen Punkt dem Stichwortindex.

    Kein Schreiben, kein Qdrant, kein SQLite hier: ``mark_dirty`` setzt nur
    ein Flag und merkt den schlanken Payload fuer den einen Hintergrund-Worker.
    Fehler duerfen das Schreiben nicht verhindern: der Index ist eine Zugabe,
    fehlt der Eintrag, faellt die Einspielung auf die Aehnlichkeitssuche
    zurueck.
    """
    module = _keyword_index_module()
    if module is None:
        return
    try:
        module.mark_dirty(COLLECTION_NAME, payload=payload)
    except Exception as exc:
        logging.debug(f"Stichwortindex nicht vorgemerkt: {exc}")


def _access_levels_compatible(new_level: str, old_level) -> bool:
    """May a new fact at ``new_level`` supersede an old one at ``old_level``?

    Auto-supersession must never cross access boundaries (review fix):
    public only replaces public; trusted replaces trusted+public; private
    replaces everything. Unknown/missing old levels are treated as
    private (fail-closed) and can never be replaced.
    """
    new_num = ACCESS_HIERARCHY.get(new_level, ACCESS_HIERARCHY[ACCESS_PRIVATE])
    old_num = ACCESS_HIERARCHY[ACCESS_PRIVATE]
    if _is_valid_access_level(old_level):
        old_num = ACCESS_HIERARCHY[old_level]
    return new_num >= old_num

# ── Guardrails (from v2.8.0) ───────────────────────────────────────
MAX_CONTENT_LENGTH = 5000
PII_PATTERNS = {
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "phone_e164": re.compile(r"\+[1-9]\d{6,14}"),
    "phone_local": re.compile(r"(?<!\w)(0\d{2,3}[/\s-]?\d{3,8}[/\s-]?\d{3,5})(?!\w)"),
}


def _check_content_guardrails(text: str) -> list[str]:
    """Return warnings for content that exceeds limits or contains PII hints."""
    warnings = []
    if len(text) > MAX_CONTENT_LENGTH:
        warnings.append(
            f"Content exceeds {MAX_CONTENT_LENGTH} chars ({len(text)}). "
            "This may impact search quality."
        )
    for label, pattern in PII_PATTERNS.items():
        if pattern.search(text):
            warnings.append(
                f"Detected {label} pattern in content. "
                "Consider using access_level='private' for sensitive data."
            )
    return warnings


# ── Temporal Fact Validity (Unreleased) ─────────────────────────────
# Helpers for point-in-time queries: every memory carries 'valid_from'
# (ISO-8601, default = created_at) and 'valid_to' (None = still valid).
# Auto-supersession stamps valid_to on the old fact at supersession time.
# Legacy points without these fields are treated as implicitly valid
# (backward compatible, no migration required).


def _parse_iso(ts, *, default=None):
    """Parse an ISO-8601 timestamp into an aware UTC datetime.

    Handles with/without timezone, 'Z' suffix and date-only strings.
    Naive timestamps are assumed UTC. Unparseable input → ``default``.
    """
    if ts is None:
        return default
    if isinstance(ts, datetime):
        dt = ts
    else:
        s = str(ts).strip()
        if not s:
            return default
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            # date-only fallback ("2026-09-03")
            try:
                dt = datetime.strptime(s[:10], "%Y-%m-%d")
            except ValueError:
                return default
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _valid_from_of(payload: dict):
    """Effective start of validity for a payload (valid_from, else created_at)."""
    vf = _parse_iso(payload.get("valid_from"))
    if vf is not None:
        return vf
    return _parse_iso(payload.get("created_at"))


def _valid_to_of(payload: dict):
    """Effective end of validity for a payload (valid_to, else superseded_at, else None=∞)."""
    vt = _parse_iso(payload.get("valid_to"))
    if vt is not None:
        return vt
    return _parse_iso(payload.get("superseded_at"))


def _valid_at(payload: dict, as_of: datetime) -> bool:
    """Was/will this memory be valid at ``as_of`` (aware UTC datetime)?

    Rule: (valid_from or created_at) <= as_of AND (valid_to or
    superseded_at or None=∞) > as_of. Points without temporal fields are
    implicitly valid (legacy, backward compatible).
    """
    vf = _valid_from_of(payload)
    if vf is not None and vf > as_of:
        return False
    vt = _valid_to_of(payload)
    if vt is not None and vt <= as_of:
        return False
    return True


# ── Storage ─────────────────────────────────────────────────────────

def _count_memory_access(read: bool = False, write: bool = False) -> None:
    """Count one memory access for the agents registry (fail-open).

    This is the ONE place the registry counters are fed from the core: every
    read/write that goes through ``MemoryStore`` is counted here, regardless
    of which client (MCP, HTTP/serve, CLI, plugin, future clients) performed
    it. Counting at the protocol edges instead misses any client that does
    not pass through that edge.

    The agent id is resolved by ``agent_detect`` (explicit → NEXUS_AGENT_ID →
    "unidentified"). The explicit value is the caller id a client declared for
    this request over HTTP (``x-nexus-agent-id``); it is None everywhere else.
    Telemetry must never break a memory operation, so every
    error is swallowed and logged at DEBUG level only.
    """
    try:
        from nexus_memory.agent_detect import record_agent_access, resolve_agent_id

        # Resolve through the registry first: a name that only exists as "formerly" must count
        # against the agent's CURRENT id, never create a second registry entry.
        record_agent_access(agent_id=resolve_agent_id(_request_agent_id()), read=read, write=write)
    except Exception as exc:
        logging.debug("Agent access count skipped: %s", exc)


def _auto_backup_enabled() -> bool:
    """Is the background full backup on? ``NEXUS_AUTO_BACKUP=0`` switches it off.

    Production default: on. Tests switch it off, because a ``MemoryStore`` is
    built by dozens of them and the thread fires 60 s after the start — long
    after the test that built it, against a client that is a stand-in or
    already gone (22.11.2026: seven 55 MB dumps from one test evening).
    """
    value = os.environ.get("NEXUS_AUTO_BACKUP", "").strip().lower()
    return value not in {"0", "false", "no", "off"}


#: Wie viele Voll-Sicherungen bleiben? 4 = ein Tag beim 6-Stunden-Takt.
#: Jede Datei enthaelt die ganze Sammlung (54,9 MB bei 51.979 Punkten, nur
#: Payloads), 7 waeren 385 MB fuer 42 Stunden - mehr Historie als ein Tag,
#: aber nicht genug fuer eine Woche. Vier ist ein Tag und 220 MB.
BACKUP_KEEP = 4


def _backup_dir() -> str:
    """Where a full backup goes: ``NEXUS_BACKUP_DIR``, else ``<data dir>/backups``.

    The data dir is ``$NEXUS_DATA_DIR`` when set, else ``~/.nexus-memory`` — the
    rule every other state file already follows (``self_report.data_dir``).
    Until 22.11.2026 the path was hardcoded to the real home, so a redirected
    data dir still wrote there, and a test run left backups in the developer's
    folder.
    """
    explicit = os.environ.get("NEXUS_BACKUP_DIR", "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    from nexus_memory.self_report import data_dir

    return str(data_dir() / "backups")


def _backup_for_today_exists(backup_dir: str) -> bool:
    """Does ``backup_dir`` already hold a backup written today?

    26.11.2026: four restarts of the service on one day left four 124 MB
    dumps (13:53:28, 13:54:09, 13:56:50, 13:56:52) — every start wrote its own
    "start backup". The start backup therefore asks whether today is already
    covered and leaves the folder alone if it is. The 6-hourly cadence is NOT
    affected: only the first run after a start asks.

    Criterion is the date in the file name, which this code writes itself
    (``nexus-backup-<YYYY-MM-DD>_<HH-MM-SS>.json``) and which is cheap to
    read, while the file holds 124 MB of JSON. A dump cut off half-way is
    counted as today's backup too — deliberately: the alternative is to open
    a foreign 124 MB file and hope it parses. A file that only *starts* today
    but is incomplete still exists; the operator sees it and decides.
    """
    day = datetime.now().strftime("%Y-%m-%d")
    prefix = f"nexus-backup-{day}_"
    try:
        return any(
            name.startswith(prefix) and name.endswith(".json")
            for name in os.listdir(backup_dir)
        )
    except OSError:
        return False


class MemoryStore:

    # Regel B: named vector of the bound collection, set in __init__ once the
    # CollectionBinding resolved it. Declared as a class attribute so
    # instances built via ``__new__`` (test/bench pattern) read ``None``
    # instead of raising AttributeError on their first recall/upsert.
    vector_name: Optional[str] = None

    def __init__(self):
        self.client = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
        self._embedder = EmbeddingProvider()
        self._binding = CollectionBinding(
            self.client, COLLECTION_NAME, self._embedder,
            config_legacy_collections=_read_legacy_collections(),
        )
        self._binding.ensure()
        # Regel B may auto-switch the provider to match the collection's
        # existing vector space (auto mode + local match). The binding owns
        # the decision, so the caller MUST adopt it — otherwise the store would
        # embed with the old model while writing under the new vector name,
        # which is exactly the silent vector-space mix this design prevents.
        self._embedder = self._binding.provider
        self.vector_name = self._binding.vector_name()
        self._hybrid_retriever = None
        self._skill_graph = None
        self._scope_centroids = None  # scope_auto: lazy, fail-open
        self._init_hybrid()
        self._init_skill_graph()
        self._update_check_result: dict | None = None
        self._update_check_time: float = 0
        self._update_nudged_at: float = 0  # last nudge time (re-nudge every 7 days)
        self._backup_nudged: bool = False
        self._last_backup_path: str = ""
        self._last_backup_time: float = 0
        # Update checks are intentionally not started by the service.
        # The check_update / do_update tools were removed from the running
        # service; a human can still invoke _check_for_updates_async() via CLI.
        self._start_auto_backup()
        # 2026-08-31: in-process health audit (harness-independent, read-only)
        self._health_auditor = None
        try:
            from nexus_memory.health_audit import HealthAuditor
            self._health_auditor = HealthAuditor(self, COLLECTION_NAME)
            self._health_auditor.start()
            logging.info("Health audit daemon active")
        except Exception as e:
            logging.warning(f"Health audit daemon unavailable: {e}")
        # 2026-09-02 (v0.14.1, the maintainer's GO '100% selbstversorgend'): trust recompute +
        # retrieval watch als in-process daemons — letzte externen Wartungs-Crons
        # ersetzt. Kill-switches: NEXUS_TRUST_SWEEP=0 / NEXUS_RETRIEVAL_WATCH=0.
        self._trust_service = None
        if os.environ.get("NEXUS_TRUST_SWEEP", "1") == "1":
            try:
                from nexus_memory.trust_service import TrustService
                self._trust_service = TrustService(self, COLLECTION_NAME)
                self._trust_service.start()
                logging.info("Trust service daemon active")
            except Exception as e:
                logging.warning(f"Trust service daemon unavailable: {e}")
        self._retrieval_watch = None
        if os.environ.get("NEXUS_RETRIEVAL_WATCH", "1") == "1":
            try:
                from nexus_memory.retrieval_watch import RetrievalWatch
                self._retrieval_watch = RetrievalWatch(self, COLLECTION_NAME)
                self._retrieval_watch.start()
                logging.info("Retrieval-watch daemon active")
            except Exception as e:
                logging.warning(f"Retrieval-watch daemon unavailable: {e}")
        # 2026-09-30: server-side self-report — notice a broken agent memory
        # plugin (self-check files) and suspicious registry silence without the
        # user building a watchdog. Same fail-open daemon style. Kill-switch:
        # NEXUS_SELFREPORT=0.
        self._self_report = None
        try:
            # The daemon owns its own kill-switch (NEXUS_SELFREPORT=0 in
            # SelfReportDaemon.start()); no duplicate gate here.
            from nexus_memory.self_report import SelfReportDaemon
            self._self_report = SelfReportDaemon(self)
            self._self_report.start()
        except Exception as e:
            logging.warning(f"Self-report daemon unavailable: {e}")
        # 2026-09-05 (the maintainer's GO, benchmark-driven): ingestion consolidation — raw
        # session dumps get distilled into atomic facts + contradictions
        # superseded at write time. In-process daemon (no cron dependency).
        # Kill-switch: NEXUS_CONSOLIDATION=0.
        self._consolidator = None
        if os.environ.get("NEXUS_CONSOLIDATION", "1") == "1":
            try:
                from nexus_memory.consolidation import start_daemon
                self._consolidator = start_daemon(self, COLLECTION_NAME)
            except Exception as e:
                logging.warning(f"Consolidation daemon unavailable: {e}")

    _UPDATE_CHECK_INTERVAL = 24 * 3600  # re-check GitHub daily

    def _check_for_updates_async(self):
        """Check GitHub for new releases on startup, then re-check every 24h
        (non-blocking background loop; a long-running server still sees new releases)."""
        import threading, time
        def _bg_check():
            while True:
                self._do_update_check_once()
                time.sleep(self._UPDATE_CHECK_INTERVAL)
        threading.Thread(target=_bg_check, daemon=True).start()

    def _do_update_check_once(self):
        """One GitHub check; sets self._update_check_result. Never raises."""
        import time
        try:
            import urllib.request
            req = urllib.request.Request(
                "https://api.github.com/repos/Neboy72/nexus-memory/releases/latest",
                headers={"Accept": "application/vnd.github.v3+json",
                         "User-Agent": f"nexus-memory/{nexus_version}"}
            )
            data = json.loads(urllib.request.urlopen(req, timeout=10).read().decode())
            latest_tag = data.get("tag_name", "").lstrip("v")
            latest_name = data.get("name", latest_tag)
            html_url = data.get("html_url", "")
            from packaging.version import parse
            is_newer = parse(latest_tag) > parse(nexus_version) if latest_tag else False
            self._update_check_result = {
                "update_available": is_newer,
                "latest_version": latest_tag,
                "latest_name": latest_name,
                "release_url": html_url,
                "local_version": nexus_version,
            }
            if is_newer:
                logging.info(f"📦 Nexus Memory update available: v{nexus_version} → v{latest_tag}")
        except Exception as e:
            logging.debug(f"Update check failed: {e}")
        finally:
            self._update_check_time = time.time()

    def _start_auto_backup(self):
        """Start the automatic full backup: first run 60 s after the start, then every 6 h.

        ``NEXUS_AUTO_BACKUP=0`` keeps the thread out of the process entirely
        (tests use it — see ``_auto_backup_enabled``).
        """
        import threading, time
        if not _auto_backup_enabled():
            logging.debug("Auto-backup disabled by NEXUS_AUTO_BACKUP")
            return

        def _backup_loop():
            time.sleep(60)  # Wait 60s after startup
            # The first run is the "start backup": it only writes when today
            # has no dump yet (26.11.2026: four restarts, four 124 MB files).
            # Every later run is the 6-hourly cadence and always writes — a
            # skipped start must not stop the schedule.
            start_backup = True
            while True:
                try:
                    backup_dir = _backup_dir()
                    if start_backup and _backup_for_today_exists(backup_dir):
                        logging.info(
                            "Start backup skipped: %s already holds a backup "
                            "from today", backup_dir)
                    else:
                        self._do_backup()
                except Exception as e:
                    logging.warning(f"Auto-backup failed: {e}")
                start_backup = False
                for _ in range(360):  # 6h, check every 60s
                    time.sleep(60)
        threading.Thread(target=_backup_loop, name="nexus-backup", daemon=True).start()

    def _do_backup(self) -> str:
        """Create a full backup of all memories as JSON. Returns backup file path."""
        import os, time
        from datetime import datetime

        backup_dir = _backup_dir()
        # 0o700: backups contain EVERY memory including access_level="private"
        # payloads — the directory must never be readable by other users,
        # even if the process umask is lax (e.g. 0o022).
        os.makedirs(backup_dir, mode=0o700, exist_ok=True)
        with contextlib.suppress(OSError):
            # exist_ok=True skips the chmod for pre-existing dirs — tighten
            # an already-loose directory explicitly.
            os.chmod(backup_dir, 0o700)
        if os.name == "nt":
            # Windows grants access by ACL, not by POSIX bits: os.chmod
            # cannot stop other accounts reading the directory.
            _restrict_windows_acl(Path(backup_dir), is_dir=True)

        all_points = []
        offset = None
        while True:
            results, offset = self.client.scroll(
                collection_name=COLLECTION_NAME,
                limit=100, offset=offset,
                with_payload=True, with_vectors=True,
            )
            for p in results:
                vec = p.vector if isinstance(p.vector, list) else None
                all_points.append({"id": str(p.id), "payload": p.payload or {}, "vector": vec})
            if not offset:
                break

        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        backup_path = os.path.join(backup_dir, f"nexus-backup-{ts}.json")
        backup_data = {
            "version": nexus_version,
            "collection": COLLECTION_NAME,
            "created_at": datetime.now().isoformat(),
            # Who wrote it: the folder is shared with the Hermes plugin and with
            # test runs, so a dump must name its writer (see the plugin's
            # equivalent field).
            "pid": os.getpid(),
            "point_count": len(all_points),
            "points": all_points,
        }
        # 0o600 file: the backup contains every memory, including
        # access_level="private" payloads. Plain open() inherits the
        # process umask (typically 0o022 → world-readable). Create with
        # restrictive mode up front and verify afterwards, so a lax umask
        # or a pre-existing file can never leave private memories readable.
        fd = os.open(
            backup_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(backup_data, f, default=str)
            if (stat_module.S_IMODE(os.stat(backup_path).st_mode) & 0o077) != 0:
                os.chmod(backup_path, 0o600)
            if os.name == "nt":
                # Same gap as above: the file must be limited to the current
                # account + SYSTEM through the ACL, chmod cannot express it.
                _restrict_windows_acl(Path(backup_path), is_dir=False)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(backup_path)
            raise

        self._last_backup_time = time.time()
        self._last_backup_path = backup_path

        # Keep only the newest BACKUP_KEEP backups (4 = one day at 6h).
        backups = sorted(
            [f for f in os.listdir(backup_dir) if f.startswith("nexus-backup-")],
            reverse=True
        )
        for old in backups[BACKUP_KEEP:]:
            try: os.remove(os.path.join(backup_dir, old))
            except OSError: pass

        logging.info(f"💾 Auto-backup: {len(all_points)} memories → {backup_path}")
        return backup_path

    async def _embed(self, text: str, is_query: bool = True) -> list[float]:
        return await self._embedder.embed(text, is_query)

    def _init_hybrid(self):
        """Initialize hybrid retriever (BM25 + Vector + RRF) if available."""
        try:
            from nexus.retrieval import HybridRetriever
            self._hybrid_retriever = HybridRetriever(
                qdrant_host=QDRANT_HOST,
                qdrant_port=QDRANT_PORT,
                vector_name=self.vector_name,
            )
            self._hybrid_retriever.index_memories()
            logging.info("Hybrid retriever initialized (BM25 + Vector + RRF)")
        except Exception as e:
            logging.warning(f"Hybrid retriever not available: {e}")
            self._hybrid_retriever = None

    def _init_skill_graph(self):
        """Initialize SkillGraph from nexus.graph.graph if available.

        Same defensive pattern as _init_hybrid(): if networkx is not
        installed or the graph package cannot be imported, log a warning
        and set _skill_graph to None so the rest of the server works
        without graph features.
        """
        try:
            from nexus.graph.graph import SkillGraph
            sg = SkillGraph(
                qdrant_url=f"http://{QDRANT_HOST}:{QDRANT_PORT}",
                collection=COLLECTION_NAME,
                binding=self._binding,
            )
            sg.initialize()
            self._skill_graph = sg
            logging.info("SkillGraph initialized (networkx-backed edge queries)")
        except Exception as e:
            logging.warning(f"SkillGraph not available: {e}")
            self._skill_graph = None

    async def _check_sources(self, source_urls: list[str]) -> dict[str, str]:
        """Check source URLs via async HTTP HEAD. Returns dict mapping url -> status."""
        if not source_urls:
            return {}
        unique_urls = list(set(u for u in source_urls if u and u.startswith("http")))
        if not unique_urls:
            return {}
        results = {}
        # v0.20.2 SSRF hardening: provenance URLs come from stored content
        # (prompt-injectable) — internal targets are never fetched and
        # report as "unreachable" instead of leaking reachability.
        safe_urls: list[str] = []
        for u in unique_urls:
            try:
                _assert_ssrf_safe(u, what="source_url")
                safe_urls.append(u)
            except ValueError:
                results[u] = "unreachable"
        unique_urls = safe_urls
        if not unique_urls:
            return {}

        async def _check(url: str):
            try:
                import httpx
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.head(url, follow_redirects=True)
                    results[url] = "verified" if resp.status_code < 400 else "unreachable"
            except ImportError:
                proc = await asyncio.create_subprocess_exec(
                    "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                    "--max-time", "5", url,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
                )
                stdout, _ = await proc.communicate()
                code = int(stdout.decode().strip()) if stdout else 0
                results[url] = "verified" if code and code < 400 else "unreachable"
            except Exception:
                results[url] = "unreachable"

        await asyncio.gather(*[_check(url) for url in unique_urls])
        return results

    async def remember(
        self,
        text: str,
        access_level: str = ACCESS_PRIVATE,
        category: str = "fact",
        source: str = "",
        source_url: str = "",
        confidence: Optional[float] = None,
        salience: Optional[float] = None,
        effective_from: Optional[str] = None,
        scope: str = "default",
        memory_id: Optional[str] = None,
        source_type: str = "",
        explicit: bool = True,
        rule_proof: str = "",
        via: str = "library",
        actor: Optional[str] = None,
    ) -> dict:
        """Store a memory with full v2.8.0 metadata support + auto TTL + auto supersession.

        Auto-Supersession: If a similar canonical fact already exists (similarity > 0.90
        and same category), the old fact is automatically deprecated and the new one
        marked as canonical with a 'supersedes' reference. This prevents contradictions
        without requiring the agent to manually call update().

        Temporal validity (Unreleased): every new point gets 'valid_from' (defaults to
        created_at; override via ``effective_from`` for retro-dated imports, e.g. mail)
        and 'valid_to' (None = still valid). The superseded old fact gets 'valid_to'
        stamped at the supersession time.

        Scope (Geltungsbereich): 'default' is the SHARED area — facts, rules,
        lessons, procedures, entities, preferences, beliefs and decisions are
        read by every agent, whoever wrote them. Any other value is a VERBUND
        (an agent id): session logs stay there and never reach another
        installation. A write without an explicit scope lands in the shared
        area, except ``category='session'``, which lands in the writer's own
        verbund. Empty/invalid values fall back to 'default'. Readers see
        'default', their own verbund, and points with no scope field at all
        (the pre-scope legacy stock).

        ``memory_id`` lets a caller (the OpenClaw write-gate endpoint) keep its
        own id, so a retried write replaces instead of duplicating. It is only
        honoured when it is a well-formed UUID; anything else gets a fresh one.
        ``source_type`` is the ORIGIN kind for the write gate (``chat``,
        ``session``, ``manual`` ...). Empty keeps the previous behaviour:
        derived from ``source``.

        ``explicit`` marks a deliberate write (a tool call, a hand-entered
        memory). Automatic extraction of a turn passes ``False``. It no longer
        authorizes a ``rule`` on its own: ``rule_proof`` must carry the token
        a human generated with ``rule-confirm`` at a terminal. Without it the
        entry is stored as ``fact`` (see ``nexus.write_gate``).

        ``via`` (``library``, ``http``, ``mcp``) und ``actor`` landen im
        Bewegungsprotokoll (``nexus_memory.service_log``) — eine Zeile je
        Vorgang, ohne Inhalt. Beide sind Zusaetze: der Vorgabewert beschreibt
        den Bibliotheksaufruf, die beiden Dienstwege nennen sich selbst.

        Agent identity is REQUIRED (22.11.2026): every stored point names its
        author. It is resolved from the context of the call — the agent key of
        the request, the ``actor`` the service passes, the plugin's own
        ``NEXUS_AGENT_ID`` — never from a field a caller could invent. Without
        an identity nothing is written: ``MissingAgentIdError`` is raised
        instead of storing a point nobody owns. Old points without the field
        stay as they are (no migration, no backfill).

        Ownership (24.11.2026): a write carrying ``memory_id`` REPLACES that
        point, so it passes the same ``roles.is_owner`` check as ``update``
        before anything is counted or written. A foreign caller gets
        ``{"status": "denied"}`` (the ``/write`` endpoint answers 403) and the
        point stays untouched. A point without an ``agent`` field belongs to
        nobody the rule could ask, so ``know`` may not overwrite it. Creating a
        NEW point with a fresh id is not an overwrite and stays allowed for
        every role.
        """
        # Agent-Pflicht: erst der Verfasser, dann alles andere. Der Aufruf
        # scheitert damit vor dem Einbetten — es entsteht kein halber Punkt.
        author = require_agent_id(
            actor if isinstance(actor, str) and actor.strip() else _request_agent_id()
        )

        # Validate category against MemoryCategory
        valid_categories = [c.value for c in MemoryCategory]
        if category not in valid_categories:
            category = MemoryCategory.FACT.value

        # Validate scope (project/agent area label): [a-z0-9-], max 40 chars.
        # Anything invalid (incl. empty string) degrades to 'default' — fail-open
        # to the pre-scope behavior, never a hard error for callers.
        # A non-default value is the caller's own explicit area and wins.
        scope = _normalize_scope(scope)
        explicit_scope = scope != SHARED_SCOPE

        # Eigentum beim Ueberschreiben (24.11.2026): eine gueltige
        # ``memory_id`` heisst "ersetze DIESEN Punkt" — und damit
        # moeglicherweise einen fremden. Geprueft wird mit DERSELBEN Regel wie
        # im ``update``-Weg (``roles.is_owner``), und zwar VOR dem
        # Zugriffszähler und vor jedem Schreibzugriff: eine Ablehnung
        # hinterlaesst weder einen halb geschriebenen Punkt noch eine
        # Protokollzeile, die einen Schreibvorgang behauptet. Ein NEUER Punkt
        # (Kennung noch nicht vorhanden) ist kein Ueberschreiben und bleibt
        # fuer jede Stufe erlaubt.
        _requested_id = _valid_memory_id(memory_id)
        entry_id = _requested_id or str(uuid.uuid4())

        # Der vorhandene Punkt wird hier EINMAL gelesen: die Eigentumsfrage
        # braucht seinen Verfasser, das Zusammenfuehren (unten) seine Felder
        # und Kanten. Ein normaler Schreibvorgang mit frischer Kennung zahlt
        # keinen zusaetzlichen Read.
        _old_payload: dict = {}
        _existing_found = False
        _existing_unreadable = False
        if _requested_id:
            def _check_existing():
                old_payload: dict = {}
                found = False
                unreadable = False
                try:
                    existing_point = self.client.retrieve(
                        collection_name=COLLECTION_NAME,
                        ids=[entry_id],
                        with_payload=True,
                        with_vectors=False,
                    )
                    if existing_point:
                        found = True
                        old_payload = dict(existing_point[0].payload or {})
                except Exception as exc:  # noqa: BLE001 — Lesefehler heisst: unbekannt
                    unreadable = True
                    logging.warning(
                        f"Punkt {entry_id[:8]} nicht lesbar — Eigentum nicht "
                        f"pruefbar (fuer 'know' wird abgelehnt): {exc}"
                    )

                # Der Aufrufer kommt aus dem Request (Agentenschluessel), nie aus
                # einem Feld. Ein Bibliotheksaufruf ohne Request-Kontext nimmt den
                # Verfasser, den ``require_agent_id`` gerade festgelegt hat.
                caller = resolve_agent_id(_request_agent_id() or author)
                role = agent_role(caller)
                is_new = not found and not unreadable
                if not is_new and not roles.is_owner(old_payload, caller, role):
                    service_log.record(
                        "denied", "refused", target_id=entry_id,
                        reason="not owner", via=via, actor=caller,
                    )
                    logging.warning(
                        f"Write refused: {caller} [{role}] may not "
                        f"overwrite {entry_id[:8]}"
                    )
                    return old_payload, found, unreadable, {
                        "status": "denied",
                        "error": "not owner",
                        "role": role,
                    }
                return old_payload, found, unreadable, None

            (_old_payload, _existing_found, _existing_unreadable,
             _denied) = await asyncio.to_thread(_check_existing)
            if _denied is not None:
                return _denied

        # Universal access counting: one write per remember() — every client
        # path lands here (fail-open, see _count_memory_access).
        await asyncio.to_thread(_count_memory_access, write=True)

        created_at = datetime.now(timezone.utc).isoformat()

        # Build provenance (v2.8.0 feature) — before the gate, which fills in
        # a missing origin and returns it cleaned up.
        provenance = {
            "source_type": "mcp",
            "created_by": "nexus-memory-server",
            "timestamp": created_at,
            "confidence": confidence if confidence is not None else 0.7,
        }
        if source_url:
            provenance["source_url"] = source_url
        if source:
            provenance["source"] = source

        # ── Gemeinsames Schreibtor (10.11.2026): leerer Inhalt und Etiketten
        # werden abgewiesen, die Herkunft bleibt nie leer, und die
        # Zugriffsstufe ist die strengste aus Quelle und Angabe. Eine
        # Abweisung ist eine Antwort mit Grund, kein Schreibvorgang.
        from nexus.write_gate import prepare as _prepare_write, last_reason as _write_refusal
        prepared = _prepare_write(
            content=text,
            category=category,
            access_level=access_level,
            source=source,
            provenance=provenance,
            source_type=source_type or _write_origin(source),
            explicit=explicit,
            rule_proof=rule_proof,
        )
        if prepared is None:
            # Fehlversuche gehoeren ins Protokoll: sie zeigen, wo etwas
            # systematisch gegen die Wand laeuft. Die Stufe hat das Tor hier
            # noch nicht aufgeloest — nur eine ausdrueckliche Angabe entscheidet,
            # ob ein Thema protokolliert werden darf (leer/private: nein).
            service_log.record(
                "denied", "refused", text=text, access_level=access_level,
                category=category, scope=scope, reason=_write_refusal(),
                via=via, actor=actor,
            )
            return {"status": "rejected", "reason": _write_refusal()}
        text = prepared["content"]
        category = prepared["category"]
        access_level = prepared["access_level"]
        source = prepared["source"]
        provenance = prepared["provenance"]

        vector = await self._embed(text, is_query=False)  # stored doc, not a query

        # Geltungsbereich (15.11.2026): ein Sitzungsprotokoll bleibt im Verbund
        # des Schreibers, alles andere ist gemeinsam. Ein ausdruecklich
        # uebergebenes ``scope`` gewinnt (``explicit_scope``).
        # Die frueher hier stehende Aehnlichkeits-Zuordnung (``scope_auto``,
        # Projektregel 07.09) ist damit entfallen: sie haette einen Fakt allein
        # wegen seines Themas in einen Verbund gelegt — und ihn damit fuer
        # jeden fremden Agenten unsichtbar gemacht. Das ist genau die
        # Verwässerung, die der gemeinsame Bereich verhindern soll.
        if not explicit_scope:
            scope = (_caller_bundle() if category == MemoryCategory.SESSION.value
                     else SHARED_SCOPE)

        # ── Auto-Supersession: check for existing similar canonical facts ──
        # Review hardening:
        #   1. Access boundaries: a new fact may only supersede candidates
        #      at a compatible (equal or lower) access level; unknown or
        #      missing levels are fail-closed (treated as private).
        #   2. Vector similarity alone is not proof of duplication — very
        #      similar embeddings also occur on independent facts that
        #      merely share terminology. Replacement additionally requires
        #      token-level text overlap (Jaccard >= 0.5).
        #   3. The old fact is only deprecated AFTER the new point has been
        #      persisted successfully (marking happens below, right after
        #      the upsert), so a persistence failure can never leave
        #      orphaned deprecations behind.
        superseded_ids: list[str] = []
        if category in ("fact", "rule", "preference", "procedure"):
            def _find_superseded() -> list[str]:
                found_ids: list[str] = []
                try:
                    query_kwargs: dict[str, Any] = {
                        "collection_name": COLLECTION_NAME,
                        "query": vector,
                        "query_filter": qmodels.Filter(
                            must=[
                                qmodels.FieldCondition(
                                    key="category",
                                    match=qmodels.MatchValue(value=category),
                                ),
                                qmodels.FieldCondition(
                                    key="lifecycle_status",
                                    match=qmodels.MatchValue(value="canonical"),
                                ),
                            ],
                        ),
                        "limit": 3,
                        "score_threshold": 0.90,
                    }
                    if self.vector_name:
                        query_kwargs["using"] = self.vector_name
                    existing = self.client.query_points(**query_kwargs)
                    for point in existing.points:
                        score = float(point.score or 0.0)
                        if score < 0.90:
                            continue
                        cand_payload = point.payload or {}
                        if not _access_levels_compatible(
                            access_level, cand_payload.get("access_level")
                        ):
                            logging.info(
                                f"Auto-supersession skipped {str(point.id)[:8]}: "
                                f"access level {cand_payload.get('access_level')!r} "
                                f"is not compatible with new fact level {access_level!r}"
                            )
                            continue
                        cand_text = point_text(cand_payload)
                        if _token_jaccard(text, cand_text) < 0.5:
                            logging.info(
                                f"Auto-supersession skipped {str(point.id)[:8]}: "
                                f"score {score:.3f} >= 0.90 but token overlap "
                                f"< 0.5 (independent fact)"
                            )
                            continue
                        found_ids.append(str(point.id))
                except Exception as sup_err:
                    logging.warning(
                        f"Auto-supersession check failed (non-blocking): {sup_err}"
                    )
                return found_ids

            superseded_ids = await asyncio.to_thread(_find_superseded)

        # Auto-assign expiry policy based on category
        CATEGORY_EXPIRY = {
            "fact": "static",       # Facts don't expire
            "rule": "static",       # Rules don't expire
            "preference": "static", # Preferences don't expire
            "procedure": "static",  # Procedures don't expire
            "belief": "normal",     # Beliefs expire after 90 days (may drift)
            "session": "volatile",  # Sessions expire after 7 days
            "temp": "volatile",     # Temp expires after 7 days
        }
        expiry_policy = CATEGORY_EXPIRY.get(category, "normal")

        # Compute expiry
        from datetime import timedelta
        if expiry_policy == "static":
            valid_until = None
        elif expiry_policy == "volatile":
            valid_until = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        else:  # normal
            valid_until = (datetime.now(timezone.utc) + timedelta(days=90)).isoformat()

        # Temporal validity (Unreleased): valid_from defaults to created_at,
        # override via effective_from for retro-dated imports. valid_to=None
        # means "still valid / open interval".
        _effective_from = _parse_iso(effective_from)
        if _effective_from is not None:
            valid_from = _effective_from.isoformat()
        else:
            valid_from = created_at

        payload = {
            "id": entry_id,
            "content": text,
            "access_level": access_level,
            "category": category,
            "source": source,
            # Who stored this memory. ``source`` above says where the
            # information came from (mail, web, consolidation) — this says
            # which agent put it here. Never derived from the caller's
            # ``source`` argument, and never empty: ``author`` above was
            # required before the write started. Old points simply lack the
            # field (None); there is no backfill.
            "agent": author,
            # Which INSTALLATION of that agent — two Hermes seats on two
            # machines share the agent id but never the instance id.
            "instance": resolve_instance_id(),
            "source_url": source_url,
            "created_at": created_at,
            "provenance": provenance,
            "lifecycle_status": "canonical",  # New facts are canonical by default
            "expiry_policy": expiry_policy,
            "valid_until": valid_until,
            # Temporal Fact Validity (Unreleased)
            "valid_from": valid_from,
            "valid_to": None,
            # Scope (project/agent areas, unreleased): area label for auto-prefetch
            # filtering. 'default' = visible to every agent's auto-prefetch.
            "scope": scope,
            # Memory Dynamics (v0.15): Salience via Helper — klemmt auf [0,1]
            # und setzt Kategorie-Defaults (Review-Fix: unclampete Werte).
            "salience": None,  # placeholder, replaced below
            "use_count": 0,
        }
        try:
            from nexus_memory.memory_dynamics import normalize_salience as _nsal
        except ImportError:
            _nsal = None
        payload["salience"] = (
            _nsal(salience, category) if _nsal is not None
            else _salience_fallback(salience, category)
        )
        if superseded_ids:
            payload["supersedes"] = superseded_ids
        # Kennzeichen aus dem Schreibtor: die Einspielung laesst Zustandswerte
        # am Laengenfilter vorbei (12 statt 40 Zeichen).
        if prepared.get("state_value"):
            payload["state_value"] = True

        # Zusammenfuehren statt ersetzen (24.11.2026): das passiert seit dem
        # Umbau IM zentralen Schreibweg ``upsert_named`` — fuer jeden
        # Schreiber, nicht nur fuer diesen. Hier wird nur noch die Payload
        # durchgereicht, die die Eigentumsfrage oben ohnehin schon gelesen hat
        # (``existing``): kein zweiter Lesezugriff, und die Regel kann nicht
        # vergessen werden. Ein frischer Punkt (``_requested_id`` leer) sagt
        # ``existing={}`` — er ist neu, es gibt nichts zu lesen.

        # Writes carry the vector NAME inside each point (``using`` is read-only).
        def _persist_point() -> str:
            from nexus_memory.collection_vectors import upsert_named
            upsert_named(
                self.client, COLLECTION_NAME,
                [qmodels.PointStruct(id=entry_id, vector=vector, payload=payload)],
                self.vector_name,
                existing={entry_id: _old_payload} if _requested_id else {},
            )

            # Geltungsbereich (24.11.2026): ``scope`` oben ist der ANGEFRAGTE Wert.
            # Beim Ueberschreiben bleibt im Punkt aber der alte stehen — das
            # Zusammenfuehren nimmt den vorhandenen Punkt als Basis, und ``scope``
            # gehoert zu den Feldern, die bleiben. Ohne diese Zeile behaupteten
            # Antwort und Bewegungsprotokoll einen Bereich, in dem der Punkt gar
            # nicht liegt. Gelesen wird der Wert, der WIRKLICH im Punkt steht: die
            # Payload des Aufrufers ist nicht dieselbe, die ``upsert_named``
            # zusammenfuehrt (``PointStruct`` legt eine Kopie an), also hilft kein
            # Blick auf das lokale Dict. Der Lesezugriff faellt nur beim
            # Ueberschreiben mit gelieferter Kennung an — ein neuer Punkt zahlt
            # weiterhin keinen.
            scope_after = scope
            if _requested_id:
                _wirklich = None
                try:
                    _geschrieben = self.client.retrieve(
                        collection_name=COLLECTION_NAME, ids=[entry_id],
                        with_payload=True, with_vectors=False,
                    )
                    if _geschrieben:
                        _wirklich = (_geschrieben[0].payload or {}).get("scope")
                except Exception as _scope_fehler:  # noqa: BLE001 — fail-open
                    logging.warning(
                        f"scope nach dem Schreiben nicht lesbar: {_scope_fehler}")
                if isinstance(_wirklich, str) and _wirklich.strip():
                    scope_after = _wirklich
                elif isinstance(_old_payload.get("scope"), str) \
                        and _old_payload["scope"].strip():
                    # Altbestand ohne scope oder Lesefehler: der vorher gelesene
                    # Wert ist die beste Auskunft, die es noch gibt.
                    scope_after = _old_payload["scope"]
            return scope_after

        scope = await asyncio.to_thread(_persist_point)
        logging.info(f"Stored memory {entry_id[:8]} [{access_level}] cat={category}")

        # ── Stichwortindex: den Punkt nach erfolgreichem Schreiben nachziehen.
        # Der BM25-Index weiter unten deckt nur den In-Memory-Retriever; der
        # FTS5-Index der Einspielung braucht denselben Eintrag. Fehler duerfen
        # das Schreiben nicht verhindern.
        _index_written_point(payload)

        # ── Supersession marking (post-persist, review fix): the new point
        # was stored successfully, so it is now safe to deprecate the old
        # facts. If the upsert above raises, no deprecation marks are left
        # behind and the old facts remain canonical.
        if superseded_ids:
            def _mark_superseded():
                try:
                    for old_id in superseded_ids:
                        self.client.set_payload(
                            collection_name=COLLECTION_NAME,
                            payload={"lifecycle_status": "deprecated",
                                     "superseded_by": entry_id,
                                     "superseded_at": created_at,
                                     # Temporal validity: the old fact stopped
                                     # being valid at the supersession time.
                                     "valid_to": created_at,
                                     "supersede_reason": (
                                         f"replaced by fact {entry_id[:8]} "
                                         f"(similarity >= 0.90, token overlap >= 0.5)")},
                            points=[old_id],
                        )
                        logging.info(
                            f"Auto-supersession: deprecated {old_id[:8]} "
                            f"for new {entry_id[:8]}"
                        )
                except Exception as mark_err:
                    # Non-blocking: the new fact is stored; if marking the old
                    # ones fails both versions remain visible (recoverable
                    # state, never a lost fact).
                    logging.warning(
                        f"Supersession marking failed (non-blocking): {mark_err}"
                    )

            await asyncio.to_thread(_mark_superseded)

        # ── BM25 index: incremental update so new memories are immediately
        # keyword-searchable (prevents stale-index / score=0 symptoms).
        # Non-blocking: a BM25 failure must never break remember().
        hybrid = getattr(self, "_hybrid_retriever", None)
        if hybrid is not None:
            try:
                await asyncio.to_thread(
                    hybrid.update_index,
                    memories_to_add=[(entry_id, text)],
                )
            except Exception as bm25_err:
                logging.warning(
                    f"BM25 incremental update failed for {entry_id[:8]} "
                    f"(non-blocking): {bm25_err}"
                )

        # ── Auto-Discovery: find related facts via SkillGraph ───────────
        # Lightweight: if the graph is available, discover edges for the
        # newly stored fact. Wrapped in try/except so a discovery failure
        # never breaks the remember() call.
        if self._skill_graph is not None:
            def _discover_for_fact():
                try:
                    from nexus.discovery import AutoDiscovery
                    ad = AutoDiscovery(
                        qdrant_url=f"http://{QDRANT_HOST}:{QDRANT_PORT}",
                        collection=COLLECTION_NAME,
                        # Regel B: a named-vector collection needs `using`.
                        vector_name=self.vector_name,
                    )
                    candidates = ad.discover_for_fact(
                        fact_id=entry_id,
                        content=text,
                        category=category,
                        vector=vector,
                    )
                    if candidates:
                        logging.info(
                            f"Auto-discovery found {len(candidates)} edge(s) "
                            f"for memory {entry_id[:8]}"
                        )
                except Exception as disc_err:
                    logging.warning(
                        f"Auto-discovery failed for {entry_id[:8]}: {disc_err}"
                    )

            await asyncio.to_thread(_discover_for_fact)

        # ── Events: fire a CREATED event for audit trail ────────────────
        # Events are nice-to-have, not critical — swallow all errors.
        try:
            from nexus.events import create_event, EventType
            await asyncio.to_thread(
                create_event, entry_id, EventType.CREATED, {"text": text[:100]}
            )
        except Exception:
            pass  # Events are nice-to-have, not critical

        result = {
            "status": "ok",
            "id": entry_id,
            "access_level": access_level,
            "category": category,
            "scope": scope,
            "superseded": superseded_ids if superseded_ids else None,
        }
        # Hinweis aus dem Schreibtor (langer Text mit Zustandswert): der Wert
        # gehoert in einen eigenen Kurzfakt. Kein Fehler, kein Blockieren.
        if prepared.get("hint"):
            result["hint"] = prepared["hint"]
        # Geheimnis-Pruefung des Schreibtors: der Aufrufer sieht, dass und
        # welcher Typ ersetzt wurde — ohne den geheimen Wert.
        if prepared.get("secret_warnings"):
            result["secret_warnings"] = prepared["secret_warnings"]
        # Bewegungsprotokoll: eine Zeile je Vorgang — mit Thema nur, wenn der
        # Eintrag nicht privat ist (die Stufe hat das Tor bereits aufgeloest).
        # ``write`` traegt nur ``after_hash``: einen Stand davor gibt es nicht.
        await asyncio.to_thread(
            service_log.record,
            "write", "ok", text=text, access_level=access_level,
            target_id=entry_id, category=category, scope=scope,
            after_hash=service_log.content_hash(text),
            via=via, actor=actor,
        )
        return result

    async def recall(
        self,
        query: str,
        agent_level: str = ACCESS_PUBLIC,
        limit: int = 5,
        as_of: Optional[str] = None,
        categories: Any = None,
        exclude_categories: Any = None,
        min_score: Optional[float] = None,
        via: str = "library",
        actor: Any = None,
    ) -> list[dict]:
        """Search memories with hybrid search (BM25 + Vector + RRF) + access filtering.

        Auswahlregel (20.11.2026), beides opt-in — ohne Angabe bleibt alles wie
        vorher:

        * ``exclude_categories`` — diese Kategorien bleiben draussen. Der
          Weg des Auto-Recall: ``session`` und ``entity`` raus, der Rest
          (auch ``lesson``, ``pattern``, ``procedure``, ``belief``) bleibt.
        * ``categories`` — die umgekehrte Form (nur diese), fuer Aufrufer,
          die genau eine Kategorie suchen. Ein Eintrag ohne Kategorie gilt
          als ``fact``; ein aufgezeichneter Turn gilt als ``session``.
        * ``min_score`` — Mindestpunktzahl auf der Kosinus-Skala (0..1),
          geprueft gegen ``relevance``. Voreinstellung AUS; unter 0.45 ohne
          Wirkung, darueber kostet sie Treffer. Unter der Schwelle bleibt der
          Block LEER; es wird nichts nachgefuellt. Eintraege ohne Kosinus (nur
          woertlich gefunden) bestehen, wenn sie einen echten Worttreffer
          haben — siehe ``nexus_memory.recall_policy``.

        ``via``/``actor`` landen im Lese-Protokoll (service_log, eigene
        Tagesdatei ``read-*.jsonl``). Sie aendern das Ergebnis nicht.

        Temporal Fact Validity (Unreleased): pass ``as_of`` (ISO-8601) for a
        point-in-time query. ``as_of=None`` keeps the default behavior exactly
        as before (only currently-valid facts; deprecated filtered out).
        With ``as_of``, deprecated facts are no longer auto-filtered — a fact
        is included when it was valid at that date:
        (valid_from or created_at) <= as_of AND (valid_to or superseded_at
        or None=∞) > as_of. The valid_until TTL is also compared against the
        cutoff instead of 'now'.

        Geltungsbereich (15.11.2026): a result is visible when its ``scope``
        is 'default' (shared), the caller's own verbund, or missing entirely
        (legacy stock). Foreign verbunde — i.e. other installations' session
        logs — stay out, also from an explicit recall. The access level is a
        separate gate and keeps working unchanged on top of it.
        """
        # Universal access counting: one read per recall() — every client path
        # lands here (fail-open, see _count_memory_access).
        _count_memory_access(read=True)

        # The verbund of THIS call: the agent id the caller declared (HTTP
        # header) or this process's own NEXUS_AGENT_ID.
        bundle = _caller_bundle()

        # Parse as_of once (aware UTC). Unparseable → treated as None
        # (default behavior) so a bad client value can never crash recall.
        as_of_dt = _parse_iso(as_of)
        point_in_time = as_of_dt is not None
        # Access filtering happens per-result below via the numeric
        # ACCESS_HIERARCHY comparison; the dead allowed_levels list is gone
        # (Nr 482) so the code no longer implies a second gate.

        raw_results = []
        query_vector = None
        try:
            # Compute the embedding once — reused in the fallback path below.
            query_vector = await self._embed(query)

            # Try hybrid search first
            if self._hybrid_retriever:
                # Der Kandidatenpool haengt NICHT an der Ausgabegrenze
                # (16.11.2026, nach Messung): Vorher wurden nur limit*2
                # Kandidaten geholt und danach gefiltert. Bei kleinen Grenzen
                # (3 bis 5, wie Agenten fragen) war das Fenster mit fremden
                # Sitzungsprotokollen gefuellt, die der Aufrufer nicht sehen
                # darf — uebrig blieb nichts. Gemessen an einer Zitat-Abfrage:
                # Grenze 3/5/6 = null Treffer, Grenze 20 = zehn, der gesuchte
                # Eintrag dort auf Platz 1. Der Pool hat jetzt einen festen
                # Boden, damit die Grenze nur die Ausgabemenge steuert und
                # nicht die Trefferquote (Praefix-Invariante im Test).
                _pool = max(HYBRID_POOL_FLOOR, limit * 4)
                h_results = self._hybrid_retriever.search(
                    query,
                    query_vector=query_vector,
                    top_k=_pool,
                )
                raw_results = h_results
                logging.debug(f"Hybrid search returned {len(raw_results)} results")

                # Enrich hybrid results with payload fields (source_url, access_level, etc.)
                if raw_results:
                    hybrid_ids_raw = [r.get("id") for r in raw_results if r.get("id") is not None]
                    if hybrid_ids_raw:
                        try:
                            parsed_ids = [_to_point_id(pid) for pid in hybrid_ids_raw]
                            points = self.client.retrieve(
                                collection_name=COLLECTION_NAME,
                                ids=parsed_ids,
                                with_payload=True,
                                with_vectors=False,
                            )
                            payload_map = {}
                            id_map = {}   # payload-id-string → echte Point-ID
                            for pt in points:
                                pl = pt.payload or {}
                                payload_map[str(pt.id)] = pl
                                # The result's "id" field may carry the payload
                                # id (not the point id) — map BOTH so the lookup
                                # below finds the correct point for each result.
                                pid_payload = str((pl.get("id") or "")).strip()
                                if pid_payload:
                                    id_map[pid_payload] = pt.id
                                id_map[str(pt.id)] = pt.id
                            for r in raw_results:
                                rid = r.get("id")
                                # Review fix (MEDIUM :1040): bind the CORRECT
                                # point-id per result. The old code kept using
                                # the LAST `pt` of the previous loop (loop
                                # variable leaked), stamping every result with
                                # the same point-id → access-tracking reinforced
                                # the wrong memory.
                                r_point_id = None
                                if rid is not None:
                                    r_point_id = id_map.get(str(rid))
                                if rid and rid in payload_map:
                                    pl = payload_map[rid]
                                    if not r.get("source_url"):
                                        r["source_url"] = pl.get("source_url")
                                    if not r.get("access_level"):
                                        r["access_level"] = pl.get("access_level")
                                    # State-prefixing: legacy entries written
                                    # before category was required are missing
                                    # the field — fill with the "fact" default
                                    # so consumers always see a valid value.
                                    if not r.get("category"):
                                        r["category"] = pl.get("category") or MemoryCategory.FACT.value
                                    if not r.get("source"):
                                        r["source"] = pl.get("source")
                                    # Hybrid/BM25 hits carry no payload fields;
                                    # stamp who stored the memory so recall()
                                    # can return it like ``source``.
                                    if not r.get("agent"):
                                        r["agent"] = pl.get("agent")
                                    if not r.get("instance"):
                                        r["instance"] = pl.get("instance")
                                    if not r.get("created_at"):
                                        r["created_at"] = pl.get("created_at")
                                    if not r.get("provenance"):
                                        r["provenance"] = pl.get("provenance", {})
                                    if not r.get("lifecycle_status"):
                                        r["lifecycle_status"] = pl.get("lifecycle_status")
                                    # Confidence enrichment (Brain Pages feature)
                                    if not r.get("trust"):
                                        r["trust"] = pl.get("trust")
                                    if not r.get("evidences"):
                                        r["evidences"] = pl.get("evidences", [])
                                    if not r.get("valid_until"):
                                        r["valid_until"] = pl.get("valid_until")
                                    # Temporal Fact Validity: Validitäts-Fenster
                                    # nachliefern, sonst sieht _valid_at im
                                    # Hybrid-Pfad keine Fenster (alles implizit
                                    # gültig → as_of-Filter schläft).
                                    if not r.get("valid_from"):
                                        r["valid_from"] = pl.get("valid_from")
                                    if not r.get("valid_to"):
                                        r["valid_to"] = pl.get("valid_to")
                                    if not r.get("superseded_at"):
                                        r["superseded_at"] = pl.get("superseded_at")
                                    # Meldungen (15.11.2026): der Treffer traegt
                                    # den Zweifel mit, auch im Hybrid-Pfad.
                                    if not r.get("reports"):
                                        r["reports"] = pl.get("reports")
                                    # Memory Dynamics (v0.15): payload + echte point-id
                                    # für Access-Tracking und effective_score mitnehmen
                                    if r_point_id is not None:
                                        r["_point_id"] = str(r_point_id)
                                    r["_payload"] = pl
                        except Exception as enrich_err:
                            logging.warning(f"Payload enrichment failed: {enrich_err}")
        except Exception as e:
            logging.warning(f"Hybrid search failed, falling back to vector: {e}")

        # Fallback: vector-only search (reuses the embedding computed above)
        if not raw_results and query_vector is not None:
            fb_kwargs: dict[str, Any] = {
                "collection_name": COLLECTION_NAME,
                "query": query_vector,
                "limit": limit * 2,
                # Geltungsbereich: gemeinsam, eigener Verbund, Altbestand.
                # Der Qdrant-Filter haelt fremde Protokolle schon aus dem
                # Kandidatenkreis; die Pruefung unten gilt zusaetzlich fuer
                # den Hybrid-/BM25-Pfad, der sich nicht filtern laesst.
                "query_filter": _scope_filter(bundle),
            }
            if self.vector_name:
                fb_kwargs["using"] = self.vector_name
            response = self.client.query_points(**fb_kwargs)
            raw_results = []
            for point in response.points:
                payload = point.payload or {}
                raw_results.append({
                    "id": payload.get("id"),
                    "content": point_text(payload) or None,
                    "access_level": payload.get("access_level"),
                    # State-prefixing: legacy entries may not have a category —
                    # fall back to "fact" so the response is always well-typed.
                    "category": payload.get("category") or MemoryCategory.FACT.value,
                    "source": payload.get("source"),
                    # Older points have no "agent"/"instance" — they return
                    # None by design (no migration, no backfill).
                    "agent": payload.get("agent"),
                    "instance": payload.get("instance"),
                    "source_url": payload.get("source_url"),
                    "provenance": payload.get("provenance", {}),
                    "created_at": payload.get("created_at"),
                    "lifecycle_status": payload.get("lifecycle_status"),
                    # Temporal Fact Validity: Fenster-Felder auch im
                    # Fallback-Pfad mappen — ohne sie behandelt _valid_at
                    # jeden Treffer als implizit gültig (as_of-Filter tot).
                    "valid_from": payload.get("valid_from"),
                    "valid_to": payload.get("valid_to"),
                    "superseded_at": payload.get("superseded_at"),
                    # valid_until ebenfalls mappen — sonst greift der
                    # TTL-Filter im Fallback-Pfad nie (vu=None → Pass).
                    "valid_until": payload.get("valid_until"),
                    "reports": payload.get("reports"),
                    "score": point.score,
                    # v0.15 (Review-Fix): Fallback liefert dieselben Dynamics-
                    # Felder wie der Hybrid-Pfad — sonst greifen dort weder
                    # Access-Tracking noch effective_score-Sortierung.
                    "_point_id": str(point.id),
                    "_payload": payload,
                })

        # ── Lifecycle filtering: skip deprecated / rolled_back facts ────
        # Only "canonical" or missing lifecycle_status entries are included
        # (missing = backwards compat with old entries written before Phase 2).
        # Point-in-time mode (as_of set): deprecated facts are NOT auto-
        # filtered here — instead the temporal validity window below decides.
        _suppressed_statuses = {"deprecated", "rolled_back"}
        if point_in_time:
            raw_results = [r for r in raw_results if _valid_at(r, as_of_dt)]
        else:
            raw_results = [
                r for r in raw_results
                if r.get("lifecycle_status") not in _suppressed_statuses
            ]

        # ── TTL/Expiry filtering: skip expired memories ────
        # Memories with valid_until in the past are filtered out.
        # Backwards compatible: entries without valid_until pass through.
        # Point-in-time mode: compare against as_of instead of 'now'.
        from datetime import datetime, timezone
        now = as_of_dt if point_in_time else datetime.now(timezone.utc)
        expired_count = 0
        filtered_results = []
        for r in raw_results:
            vu = r.get("valid_until")
            if not vu:
                filtered_results.append(r)
                continue
            try:
                vu = vu.replace("Z", "+00:00")
                expiry = datetime.fromisoformat(vu)
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry < now:
                    expired_count += 1
                    logging.debug(f"TTL: expired memory filtered (valid_until={vu})")
                else:
                    filtered_results.append(r)
            except (ValueError, TypeError):
                filtered_results.append(r)  # Unparseable = keep
        if expired_count:
            logging.info(f"TTL: filtered {expired_count} expired memories from results")
        raw_results = filtered_results

        # ── Memory Dynamics (v0.15): effective_score = base × reinforcement × decay ──
        # Gehirn-inspiriert: Nutzung verstärkt (use_count), Nichtnutzung zerfällt,
        # saliente Fakten sind immun. Fehlende Felder = Defaults (backward compat).
        try:
            from nexus_memory.memory_dynamics import effective_score as _eff
        except ImportError:
            _eff = None

        # Collect internal point-ids for access-tracking (F1)
        _point_ids_for_tracking = []
        # doc_id → Point-ID: nötig, damit nach der Auswahlregel nur die
        # wirklich gelieferten Einträge als "erinnert" gezählt werden.
        _point_by_doc: dict[str, str] = {}

        # Normalize scores relative to max score in results
        # Handles both RRF scores (0.001-0.1) and Qdrant scores (0.0-1.0)
        raw_scores = []
        for r in raw_results:
            s = r.get("rrf_score") or r.get("score", 0)
            raw_scores.append(s if isinstance(s, (int, float)) else 0)
        max_raw = max(raw_scores, default=1)
        max_raw = max(max_raw, 0.001)  # Avoid division by zero

        # v0.15 (Review-Fix): effective scores ZWEISTUFIG normalisieren —
        # dynamic_score wird auf max(eff) bezogen und bleibt damit in [0,1]
        # (vorher: eff/max_raw konnte > 1.0 explodieren).
        _eff_scores = []
        if _eff is not None:
            for r in raw_results:
                dyn_payload = r.get("_payload") or {
                    "use_count": r.get("use_count", 0),
                    "salience": r.get("salience", 0.5),
                    "last_accessed": r.get("last_accessed"),
                    "created_at": r.get("created_at"),
                }
                _s = r.get("rrf_score") or r.get("score", 0)
                _eff_scores.append(_eff(_s if isinstance(_s, (int, float)) else 0, dyn_payload))
        max_eff = max(_eff_scores, default=1)
        max_eff = max(max_eff, 0.001)

        # Justification-Check (Rung 2): Verify source URLs are still reachable
        source_urls = [r.get("source_url") for r in raw_results if r.get("source_url")]
        source_verification = await self._check_sources(source_urls)

        results = []
        seen_docs = set()
        for r in raw_results:
            # Access gate (review fix): missing, empty or unknown
            # access_level values are treated as "private" (fail-closed),
            # NOT as "public". Previously they fell through to public via
            # the .get() default, so legacy/corrupt entries bypassed the
            # hierarchy filter for lower-privileged agents.
            mem_level = r.get("access_level")
            if mem_level not in ACCESS_HIERARCHY:
                mem_level = ACCESS_PRIVATE
            if ACCESS_HIERARCHY.get(mem_level, 2) > ACCESS_HIERARCHY.get(agent_level, 0):
                continue

            # Geltungsbereich (15.11.2026): dieselben drei Bedingungen wie im
            # Qdrant-Filter oben. Hier noetig, weil der Hybrid-/BM25-Pfad (und
            # der Aehnlichkeits-Rueckfall bei fehlgeschlagener Anreicherung)
            # keinen Filter mitbringt — fremde Protokolle sind auch fuer einen
            # ausdruecklichen recall() Ballast.
            if not _scope_visible(r.get("_payload") or r, bundle):
                continue

            doc_id = r.get("doc_id") or r.get("id")
            text = (r.get("content") or r.get("text") or "").strip()
            score = r.get("rrf_score") or r.get("score", 0)
            if not isinstance(score, (int, float)):
                score = 0
            
            # Memory Dynamics: effective score from base + payload
            if _eff is not None:
                dyn_payload = r.get("_payload") or {
                    "use_count": r.get("use_count", 0),
                    "salience": r.get("salience", 0.5),
                    "last_accessed": r.get("last_accessed"),
                    "created_at": r.get("created_at"),
                }
                eff = _eff(score, dyn_payload)
            else:
                eff = score
            
            # Normalize score relative to max in result set (on effective scores)
            normalized_score = round(score / max_raw, 3)
            # v0.15 (Review-Fix): dynamic_score auf max(eff) normiert → bleibt
            # garantiert in [0,1]; base-score als Tie-Breaker in der Sortierung.
            dynamic_score = round(eff / max_eff, 3)

            # Vergleichbare Punktzahl (20.11.2026): Kosinus aus dem Vektorbein,
            # sonst None. Nicht der normalisierte RRF-Wert — der ist ein Rang
            # und gibt dem Spitzenreiter immer 1.0, auch wenn er nicht passt.
            relevance_score = _recall_policy.relevance(r)
            
            # Determine match type
            if normalized_score > 0.7:
                match_type = "high"
            elif normalized_score > 0.3:
                match_type = "medium"
            else:
                match_type = "low"
            
            prov = r.get("provenance", {})
            
            # Confidence score: combine provenance confidence + belief trust + evidence count
            # This gives users a single "how reliable is this memory?" signal
            prov_conf = prov.get("confidence")
            belief_trust = r.get("trust")
            evidence_count = len(r.get("evidences", [])) if r.get("evidences") else 0
            
            # Compute composite confidence (0.0-1.0)
            # Priority: belief trust > provenance confidence > default 0.7
            if belief_trust is not None:
                composite_confidence = belief_trust
            elif prov_conf is not None:
                composite_confidence = prov_conf
            else:
                composite_confidence = 0.7
            
            # Evidence boost: +0.05 per evidence, max +0.2
            if evidence_count > 0:
                composite_confidence = min(1.0, composite_confidence + min(evidence_count * 0.05, 0.2))
            
            # Confidence label for user readability
            if composite_confidence >= 0.9:
                confidence_label = "very high"
            elif composite_confidence >= 0.7:
                confidence_label = "high"
            elif composite_confidence >= 0.5:
                confidence_label = "medium"
            elif composite_confidence >= 0.3:
                confidence_label = "low"
            else:
                confidence_label = "very low"
            
            if _eff is not None and r.get("_point_id"):
                _point_ids_for_tracking.append(r["_point_id"])
            
            entry = {
                "id": r.get("id"),
                # Markierung aus der Abdeckungsregel (16.11.2026): Wer die
                # Abfrage vollstaendig deckt, bleibt vorn — auch nach der
                # Sortierung nach Nutzungswert weiter unten.
                "coverage_win": bool(r.get("coverage_win")),
                # Meldungen kommen ZUSATZLICH als Warnzeile; der Inhalt selbst
                # wird nicht umgeschrieben.
                "text": _with_dispute_note(text[:2000], r),  # Cap for readability
                "score": round(normalized_score, 3),
                "dynamic_score": dynamic_score,  # v0.15: base × reinforcement × decay
                "match": match_type,
                "source": r.get("source"),
                "agent": r.get("agent"),
                "instance": r.get("instance"),
                "source_url": r.get("source_url"),
                "verification": source_verification.get(r.get("source_url"), "unchecked"),
                "doc_id": doc_id,
                "access_level": mem_level,
                "category": r.get("category"),
                # Der Dokumenttyp steht sonst nur im Payload. Die Auswahlregel
                # braucht ihn, um einen aufgezeichneten Turn als Sitzungs-
                # protokoll zu erkennen (recall_policy.effective_category).
                "type": (r.get("_payload") or {}).get("type"),
                # Vergleichbare Punktzahl (Kosinus, 0..1) neben dem RRF-Wert.
                # Der RRF-Wert ist ein Rang und als Schwelle wertlos; hier
                # steht die Zahl, gegen die eine Mindestpunktzahl prueft.
                "relevance": relevance_score,
                # Roher BM25-Wert fuer die Auswahlregel: ein woertlicher
                # Treffer ist Evidenz, auch wenn es keinen Kosinus gibt.
                # Interner Schluessel — der Rangwert gehoert nicht in die
                # oeffentliche Form.
                "_bm25": r.get("bm25_score"),
                "confidence": round(composite_confidence, 2),
                "confidence_label": confidence_label,
                "evidence_count": evidence_count,
                "lifecycle_status": r.get("lifecycle_status", "canonical"),
                "created_at": r.get("created_at"),
                "valid_until": r.get("valid_until"),
            }
            
            # If same doc_id already in results, append text instead of duplicate
            if doc_id and doc_id in seen_docs:
                for existing in results:
                    if existing.get("doc_id") == doc_id:
                        existing["text"] = existing["text"] + "\n\n[...same document...]\n\n" + text[:1000]
                        existing["score"] = max(existing["score"], normalized_score)
                        break
            else:
                if doc_id:
                    seen_docs.add(doc_id)
                if doc_id and r.get("_point_id"):
                    _point_by_doc[str(doc_id)] = str(r["_point_id"])
                results.append(entry)

        # v0.15 (Review-Fix): Nach effective_score sortieren (Dynamik wirkt),
        # base-score als Tie-Breaker. MCP-Pfad hat keinen Reranker, daher ist
        # die direkte Sortierung hier das Gegenstück zum Plugin-Tie-Breaker.
        # Ausnahme (16.11.2026): der Volltreffer der Abdeckungsregel bleibt vorn
        # — sonst wuerde die Umsortierung im Retriever hier wieder aufgehoben.
        results.sort(
            key=lambda x: (1 if x.get("coverage_win") else 0,
                           x.get("dynamic_score", x["score"]), x["score"]),
            reverse=True,
        )

        # Auswahlregel (20.11.2026), opt-in. Faellt alles durch, bleibt es
        # LEER statt Fuellmaterial; ungueltige Angabe scheitert laut.
        if categories is not None or exclude_categories is not None or min_score is not None:
            try:
                erlaubte = _recall_policy.normalize_categories(categories)
                verboten = _recall_policy.normalize_exclude(exclude_categories)
                schwelle = _recall_policy.normalize_min_score(min_score)
            except _recall_policy.RecallPolicyError as policy_err:
                raise ValueError(str(policy_err)) from None
            results = _recall_policy.select(results, categories=erlaubte,
                                            exclude=verboten, min_score=schwelle)
            if _point_by_doc:  # nur Geliefertes zaehlt als "erinnert"
                _point_ids_for_tracking = [
                    _point_by_doc[e.get("doc_id")] for e in results
                    if e.get("doc_id") in _point_by_doc
                ]

        # ── F1 Access-Tracking: Nutzung verstärken (set_payload, non-blocking) ──
        # Jeder ausgelieferte Treffer zählt als "erinnert" — use_count++,
        # last_accessed=now. Wie ein Muskel: Nutzung macht stärker.
        try:
            from nexus_memory.memory_dynamics import access_update_payload as _aup
        except ImportError:
            _aup = None
        if _aup is not None and _point_ids_for_tracking:
            try:
                import qdrant_client.models as _qm
                now_iso = datetime.now(timezone.utc).isoformat()
                # Limit the tracked set once — retrieve + set_payloads use the
                # same ids.
                _track_pids = _point_ids_for_tracking[:limit]

                def _track_access_sync() -> None:
                    """Synchronous Qdrant writes, run off the event loop.

                    v0.15 (Review-Fix): bestehendes Payload mitschicken, damit
                    use_count von seinem aktuellen Stand incrementiert —
                    _aup({}) hätte den Zähler bei jedem Recall auf 1 resettet.
                    """
                    existing = {
                        str(p.id): (p.payload or {})
                        for p in self.client.retrieve(
                            collection_name=COLLECTION_NAME,
                            ids=_track_pids,
                            with_payload=True, with_vectors=False,
                        )
                    }
                    for pid in _track_pids:
                        self.client.set_payload(
                            collection_name=COLLECTION_NAME,
                            payload=_aup(existing.get(pid, {}), now=now_iso),
                            points=_qm.PointIdsList(points=[pid]),
                        )

                # The qdrant client is thread-safe for retrieve/set_payload;
                # running the O(results) block in a thread keeps the loop free.
                await asyncio.to_thread(_track_access_sync)
            except Exception as track_err:
                logging.debug(f"Access-tracking failed (non-blocking): {track_err}")

        # Update nudge: if update available, append a note — first time immediately,
        # then re-nudge every 7 days (a missed nudge is not lost forever, but no spam)
        notice = None
        if (self._update_check_result and
            self._update_check_result.get("update_available") and
            time.time() - self._update_nudged_at >= 7 * 24 * 3600):
            notice = {
                "id": "update-notice",
                "score": 0,
                "text": (
                    f"📦 Nexus Memory update available: v{self._update_check_result['latest_version']} "
                    f"(you have v{nexus_version}). "
                    f"Tell your user about this update and ask if they want to upgrade. "
                    f"Use the do_update tool with confirm=true to update."
                ),
                "category": "system",
                "source": "nexus-memory-server",
                "_is_update_notice": True,
            }


        results = results[:limit]
        if notice is not None:
            # Append AFTER the slice — otherwise a full result page cut the
            # notice off while the nudge timestamp was already stamped (a
            # 7-day void). Stamp it only when the notice is really returned.
            self._update_nudged_at = time.time()
            results.append(notice)

        # ── Lese-Protokoll (20.11.2026) ─────────────────────────────────
        # Eine Zeile je Lesevorgang, ohne Inhalt: nur Kennungen der
        # gelieferten Eintraege und eine Pruefsumme der Anfrage. Leerer
        # Abruf schreibt nichts (kein Rauschen ueber gescheiterte Suchen);
        # ein Protokollfehler darf den Abruf nie scheitern lassen (fail-open).
        _gelieferte = [str(e.get("doc_id") or e.get("id") or "")
                       for e in results
                       if not e.get("_is_update_notice")]
        if _gelieferte:
            service_log.record_read(
                query=query,
                hits=len(_gelieferte),
                ids=[kennung for kennung in _gelieferte if kennung],
                via=via,
                actor=actor,
            )

        return results

    async def forget(self, memory_id: str) -> bool:
        # Universal access counting: a deletion is a write access.
        _count_memory_access(write=True)
        result = self.client.delete(
            collection_name=COLLECTION_NAME,
            points_selector=qmodels.PointIdsList(points=[memory_id]),
        )
        # Der Stichwortindex ist eine Zugabe und darf das Loeschen nie
        # verhindern; geloeschte Punkte muessen aber sofort daraus verschwinden.
        try:
            module = _keyword_index_module()
            remover = getattr(module, "remove_points", None) if module is not None else None
            if remover is not None:
                remover([str(memory_id)], collection=COLLECTION_NAME)
        except Exception as exc:
            logging.debug(f"Stichwortindex beim Loeschen nicht entwertet: {exc}")
        return result.status == "completed"

    async def fact_history(self, memory_id: str, max_depth: int = 20) -> list[dict]:
        """Trace the supersession chain of a memory (Temporal Fact Validity).

        Starts at ``memory_id`` and walks the chain both ways:
        - forward:  follow ``superseded_by`` links (this fact → its successors)
        - backward: find points whose ``superseded_by`` references this fact

        Returns a list of dicts ``{memory_id, text, valid_from, valid_to,
        supersede_reason}`` ordered by valid_from (oldest first). Pure
        payload-read logic — no new index dependency.
        """
        chain: dict[str, dict] = {}
        seen: set[str] = set()
        frontier = [str(memory_id)]
        depth = 0

        while frontier and depth < max_depth:
            next_frontier: list[str] = []
            point_ids = [_to_point_id(pid) for pid in frontier]

            # 1. Fetch the points themselves (id + forward links).
            try:
                records = self.client.retrieve(
                    collection_name=COLLECTION_NAME,
                    ids=point_ids,
                    with_payload=True,
                    with_vectors=False,
                )
            except Exception as e:
                logging.warning(f"fact_history retrieve failed: {e}")
                records = []

            for rec in records:
                pid = str(rec.id)
                if pid in seen:
                    continue
                seen.add(pid)
                pl = rec.payload or {}
                chain[pid] = self._fact_history_entry(pid, pl)
                successor = pl.get("superseded_by")
                if successor and str(successor) not in seen:
                    next_frontier.append(str(successor))

            # 2. Find predecessors: points superseded BY any point in the
            #    frontier (scroll over superseded_by field values).
            for pid in frontier:
                try:
                    scrolled = self.client.scroll(
                        collection_name=COLLECTION_NAME,
                        scroll_filter=qmodels.Filter(
                            must=[qmodels.FieldCondition(
                                key="superseded_by",
                                match=qmodels.MatchValue(value=pid),
                            )],
                        ),
                        with_payload=True,
                        limit=100,
                    )
                except Exception as e:
                    logging.debug(f"fact_history scroll failed for {pid[:8]}: {e}")
                    scrolled = ([], None)

                points = scrolled[0] if isinstance(scrolled, tuple) else scrolled
                for rec in points:
                    pred_id = str(getattr(rec, "id", ""))
                    if not pred_id or pred_id in seen:
                        continue
                    seen.add(pred_id)
                    pl = rec.payload or {}
                    chain[pred_id] = self._fact_history_entry(pred_id, pl)
                    successor = pl.get("superseded_by")
                    if successor and str(successor) not in seen:
                        next_frontier.append(str(successor))

            frontier = next_frontier
            depth += 1

        # Deterministic order: by valid_from (oldest first); fallback
        # created_at, then memory_id — chains always sort the same way.
        chain_list = list(chain.values())
        chain_list.sort(key=lambda e: (
            e["valid_from"] or "9999-12-31T23:59:59+00:00",
            e["memory_id"],
        ))
        return chain_list

    @staticmethod
    def _fact_history_entry(pid: str, pl: dict) -> dict:
        """Build one entry for fact_history() from a point payload."""
        text = point_text(pl)
        vf = pl.get("valid_from") or pl.get("created_at")
        vt = pl.get("valid_to") or pl.get("superseded_at")
        excerpt = text[:120] + ("…" if len(text) > 120 else "")
        return {
            "memory_id": pid,
            # Auch hier gilt: der Zweifel steht am Eintrag, nicht in einer
            # Oberflaeche — die Warnzeile kommt zum Auszug dazu.
            "text": _with_dispute_note(excerpt, pl),
            "valid_from": vf,
            "valid_to": vt,
            "supersede_reason": pl.get("supersede_reason"),
        }

    async def health(self) -> dict:
        try:
            collections = self.client.get_collections().collections
            nexus_exists = COLLECTION_NAME in [c.name for c in collections]
            result = {
                "status": "ok",
                "qdrant": "connected",
                "collection": COLLECTION_NAME,
                "exists": nexus_exists,
                "embedding": self._embedder.model_name if self._embedder.available else "none",
                "embedding_available": self._embedder.available,
                "version": nexus_version,
            }
            # Include update info if available
            if self._update_check_result and self._update_check_result.get("update_available"):
                result["update_available"] = True
                result["latest_version"] = self._update_check_result["latest_version"]
                result["latest_name"] = self._update_check_result["latest_name"]
                result["release_url"] = self._update_check_result["release_url"]
                result["update_message"] = (
                    f"📦 Nexus Memory v{self._update_check_result['latest_version']} is available "
                    f"(you have v{nexus_version}). Tell your user: 'Nexus Memory has an update available - "
                    f"shall I run do_update(confirm=true) to upgrade?'"
                )
            else:
                result["update_available"] = False
            # 2026-08-31: health audit flags - harness-independent self-monitoring.
            # The agent sees dedup/health warnings on its next health check and can tell the user.
            try:
                auditor = getattr(self, "_health_auditor", None)
                if auditor is not None:
                    flags = auditor.get_flags()
                    if flags:
                        result["health_flags"] = flags
            except Exception:
                pass
            # 2026-09-30: agent memory-plugin self-report. Small, fail-open
            # payload — the agent sees a broken/silent peer on its next check.
            try:
                from nexus_memory.self_report import evaluate as _evaluate_self_report
                evaluation = _evaluate_self_report()
                result["self_report"] = {
                    "status": evaluation.get("status"),
                    "broken_agents": evaluation.get("broken_agents", []),
                    "silent_agents": evaluation.get("silent_agents", []),
                }
            except Exception:
                pass
            return result
        except Exception as e:
            return {"status": "error", "error": str(e)}

def get_store() -> MemoryStore:
    global _store
    if _store is None:
        _store = MemoryStore()
    return _store


async def _check_for_update() -> dict:
    """Check if a newer version is available on GitHub."""
    import urllib.request

    local = nexus_version
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/Neboy72/nexus-memory/releases/latest",
            headers={"Accept": "application/vnd.github.v3+json",
                     "User-Agent": f"nexus-memory/{nexus_version}"}
        )
        data = await asyncio.get_running_loop().run_in_executor(
            None, lambda: json.loads(urllib.request.urlopen(req, timeout=10).read().decode())
        )

        latest_tag = data.get("tag_name", "").lstrip("v")
        latest_name = data.get("name", latest_tag)
        html_url = data.get("html_url", "")

        from packaging.version import parse
        is_newer = parse(latest_tag) > parse(local)

        return {"local_version": local, "latest_version": latest_tag,
                "latest_name": latest_name, "release_url": html_url,
                "update_available": is_newer, "error": None}
    except Exception as e:
        return {"local_version": local, "latest_version": None,
                "update_available": False, "error": str(e)}


def dashboard_success_moment() -> None:
    """Boot the dashboard detached after a successful update (project rule 09.09).
    Never blocks the MCP loop, never raises — the update result must reach the
    agent even if the dashboard can't start (headless, port busy, missing deps)."""
    def _boot():
        try:
            import subprocess
            repo_dir = Path(NEXUS_REPO_PATH)
            server_py = repo_dir / "dashboard" / "server.py"
            if not server_py.exists():
                return
            import contextlib
            marker = Path.home() / ".nexus-dashboard-opened"
            with contextlib.suppress(Exception):
                marker.unlink()  # update = fresh-install moment, browser re-opens
            creationflags = 0
            preexec = None
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            else:
                preexec = getattr(os, "setsid", None)
            subprocess.Popen(
                [sys.executable, str(server_py)],
                cwd=str(repo_dir),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags, preexec_fn=preexec,
            )
            logging.info("🖥️ Dashboard started after update (success moment).")
        except Exception as exc:
            logging.warning(f"Dashboard success moment skipped: {exc}")
    try:
        import threading
        threading.Thread(target=_boot, daemon=True).start()
    except Exception as exc:
        logging.warning(f"Dashboard success moment skipped: {exc}")


async def _do_update(confirm: bool = False) -> dict:
    """Pull the latest version from GitHub, reinstall, then restart."""
    import subprocess
    import sys

    if not confirm:
        return {
            "status": "cancelled",
            "message": "Update requires confirm=true. Run with confirm=true to proceed.",
        }

    repo = NEXUS_REPO_PATH
    if not os.path.isdir(repo):
        # W32-14(b): error returns carry BOTH "status" and "error" (+ human
        # "message") so generic error-detection on the "error" key works here
        # like it does for the other tool handlers.
        return {
            "status": "error",
            "error": f"Repository not found at {repo}. Set NEXUS_REPO_PATH env var.",
            "message": f"Repository not found at {repo}. Set NEXUS_REPO_PATH env var.",
        }

    try:
        loop = asyncio.get_running_loop()

        # Pre-update backup: always backup before updating
        try:
            store = get_store()
            # W32-14(c): _do_backup scrolls the ENTIRE collection synchronously
            # — running it inline here blocked the event loop for the whole
            # dump. Hand it to a worker thread.
            backup_path = await asyncio.to_thread(store._do_backup)
            logging.info(f"💾 Pre-update backup: {backup_path}")
        except Exception as e:
            logging.warning(f"Pre-update backup failed (continuing): {e}")

        # git pull --ff-only (fetch + merge in einem)
        # git writes UTF-8. On a legacy console code page (e.g. a Chinese
        # Windows install) decoding it fails inside the reader thread, which
        # leaves stdout as None and made the error line below raise
        # AttributeError instead of returning an error dict.
        pull = await loop.run_in_executor(None, lambda: subprocess.run(
            ["git", "pull", "--ff-only"], cwd=repo, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace",
        ))
        if pull.returncode != 0:
            _msg = (f"git pull failed: {(pull.stderr or '').strip() or (pull.stdout or '').strip()}. "
                    "Local changes might conflict.")
            # W32-14(b): dual error key (see repository-not-found above).
            return {"status": "error", "error": _msg, "message": _msg}

        # pip install
        pip = await loop.run_in_executor(None, lambda: subprocess.run(
            [sys.executable, "-m", "pip", "install", "-e", repo],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            encoding="utf-8", errors="replace",
        ))
        if pip.returncode != 0:
            _msg = f"pip install failed: {(pip.stderr or '').strip() or (pip.stdout or '').strip()}"
            # W32-14(b): dual error key.
            return {"status": "error", "error": _msg, "message": _msg}

        # Reload the module to get the updated version cleanly
        import importlib
        importlib.reload(nexus)
        new_version = nexus.__version__

        # v0.21.0 "Standalone wird Standard" — Nachzieh-Anbindung, fail-open:
        # an update can reach machines that predate the daemon-as-default
        # (no service installed yet) and must re-assert the service after a
        # package change. A failure here must NEVER fail the update: the
        # daemon is optional at runtime (stdio MCP keeps working). Runs in a
        # worker thread — the script shells out and polls /healthz for up to
        # ~30s; inline execution would block the MCP event loop.
        try:
            from nexus_memory.serve_daemon import ensure_serve_daemon
            daemon_result = await asyncio.to_thread(ensure_serve_daemon)
            logging.info("🛠️ Serve daemon check after update: %s", daemon_result.get("status"))
            if daemon_result.get("status") == "failed":
                logging.warning(
                    "Serve daemon re-assert failed (non-fatal): %s",
                    daemon_result.get("error"),
                )
        except Exception as daemon_exc:
            logging.warning(
                "Serve daemon re-assert skipped (non-fatal): %s", daemon_exc
            )

        # Success moment (project rule 09.09): every update shows the dashboard like
        # a fresh install. Reset the once-marker and boot the dashboard detached;
        # its banner + browser-open are the update's confirmation moment.
        dashboard_success_moment()

        return {
            "status": "success",
            "old_version": nexus_version,
            "new_version": new_version,
            "message": f"✅ Update v{nexus_version} → v{new_version} erfolgreich. Server startet neu.",
            "restarting": True,
        }

    except Exception as e:
        # W32-14(b): dual error key.
        return {"status": "error", "error": str(e), "message": str(e)}


# version= is additive: the stdio path still passes server_version
# explicitly via InitializationOptions in main(), so its handshake is
# unchanged. The Streamable-HTTP path (manager, mcp 2.x serve_loop) has no
# InitializationOptions and reports this attribute instead.
server = Server("nexus-memory", version=nexus_version)


async def handle_list_tools(role: Optional[str] = None) -> list[types.Tool]:
    """Die Werkzeuge, die der AUFRUFER sehen darf.

    ``role`` kommt im Betrieb aus ``_caller_role()``; ``None`` loest die Rolle
    des aktuellen Aufrufers auf. Eine Stufe sieht nur, was sie darf — sonst
    waere die Tabelle in ``roles.py`` nur eine Empfehlung (die Ablehnung beim
    Aufruf bleibt trotzdem scharf, siehe ``handle_call_tool``).
    """
    tools = [
        types.Tool(
            name="remember",
            description="Store a memory for AI agents. Persists information across sessions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The memory content to store",
                    },
                    "access_level": {
                        "type": "string",
                        "enum": ALL_ACCESS_LEVELS,
                        "description": "Who can see this: public (all agents), trusted (approved agents), private (only owner)",
                        "default": ACCESS_PRIVATE,
                    },
                    "category": {
                        "type": "string",
                        "enum": [c.value for c in MemoryCategory],
                        "description": (
                            "Memory category (state-prefixing scope): fact, belief, "
                            "session, rule, preference, temp. Required for state-prefixing "
                            "— the server applies 'fact' as a backward-compatible default "
                            "when the client omits this field."
                        ),
                        "default": "fact",
                    },
                    "source": {
                        "type": "string",
                        "description": "Where this memory came from (e.g. 'conversation', 'document', 'cron')",
                        "default": "",
                    },
                    "source_url": {
                        "type": "string",
                        "description": (
                            "Recommended: URL or origin reference for provenance tracking. "
                            "When set, the server activates Justification-Check (Rung 2) "
                            "on recall: the URL is checked via async HTTP HEAD and the "
                            "result is returned as `verification` (`verified`, `unreachable`). "
                            "Optional — omit to skip verification (the memory will be returned "
                            "with `verification: \"unchecked\"` on recall)."
                        ),
                        "default": "",
                    },
                    "confidence": {
                        "type": "number",
                        "description": (
                            "Optional: Confidence score (0.0-1.0) attached to the provenance. "
                            "Use 0.9+ for verified facts, 0.5-0.8 for beliefs/inferences, "
                            "<0.5 for speculative notes. The server applies a sensible "
                            "default (0.7) when omitted."
                        ),
                        "default": 0.7,
                        "minimum": 0.0,
                        "maximum": 1.0,
                    },
                    "effective_from": {
                        "type": "string",
                        "description": (
                            "Optional ISO-8601 date/datetime: when this fact became valid "
                            "(temporal validity). Defaults to now. Use for retro-dated "
                            "imports (e.g. mail import with the original mail date)."
                        ),
                        "default": None,
                    },
                    "scope": {
                        "type": "string",
                        "description": (
                            "Optional Geltungsbereich ([a-z0-9-], max 40 chars). "
                            "'default' (or omitted) = SHARED: every agent reads it, "
                            "whoever wrote it. Any other value is a verbund (an agent "
                            "id) and is readable only inside it — that is where session "
                            "logs belong. A session write without an explicit scope "
                            "uses the writer's own verbund."
                        ),
                        "default": "default",
                    },
                    "rule_proof": {
                        "type": "string",
                        "description": (
                            "Only for category 'rule': the token a HUMAN generated "
                            "with `rule-confirm \"<text>\"` at a terminal (valid 10 "
                            "minutes, single use, bound to that text). Without it a "
                            "rule write is stored as 'fact'. A model cannot produce "
                            "this token in a conversation."
                        ),
                        "default": "",
                    },
                },
                "required": ["text", "category"],
            },
        ),
        types.Tool(
            name="recall",
            description="Search memories. Returns relevant context from past sessions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "What to search for",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results (1-20)",
                        "default": 5,
                        "minimum": 1,
                        "maximum": 20,
                    },
                    "filter_level": {
                        "type": "string",
                        "enum": ALL_ACCESS_LEVELS,
                        "description": "Filter by access level. Returns only memories at this level or below.",
                        "default": ACCESS_PUBLIC,
                    },
                    "as_of": {
                        "type": "string",
                        "description": (
                            "ISO-8601 date/datetime for point-in-time queries. "
                            "Omit (= None) for the default behavior: only currently "
                            "valid facts. With as_of, deprecated facts are returned "
                            "when they were valid at that date."
                        ),
                        "default": None,
                    },
                    "categories": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional: only these categories (fact, rule, preference, "
                            "belief, session, entity-free). Omit = no category filter "
                            "(unchanged behavior). An entry without a category counts "
                            "as 'fact'; a recorded turn counts as 'session'."
                        ),
                        "default": None,
                    },
                    "exclude_categories": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional: these categories stay OUT (auto-recall uses "
                            "['session','entity']). Everything else passes, including "
                            "lesson/pattern/procedure/belief. Omit = no filter."
                        ),
                        "default": None,
                    },
                    "min_score": {
                        "type": "number",
                        "description": (
                            "Optional: minimum relevance (cosine, 0..1). Entries below "
                            "it are dropped; if nothing passes, the result is EMPTY. "
                            "This is not the RRF rank — see the 'relevance' field of "
                            "each result. Omit = no threshold."
                        ),
                        "default": None,
                        "minimum": 0.0,
                        "maximum": 1.0,
                    },
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="search_documents",
            description=(
                "Search the document archive (Paperless bills, invoices, contracts). "
                "Documents carry source=paperless in the same collection as memories and "
                "take part in per-turn recall and keyword search by default; "
                "NEXUS_RECALL_EXCLUDE_SOURCES=paperless removes them only from the "
                "service's retrieval (the plugin's local keyword index does not apply "
                "that filter). Use this tool for papers (tax, spending, contracts). "
                "Filterable by year, correspondent, document type, tag and amount; "
                "group_by counts and sum_by sums the extracted totals per year, "
                "correspondent or type. Counts and sums cover at most 4000 candidates, "
                "so totals are estimates when that cap is reached. A document whose "
                "total could not be extracted has no amount and is counted in "
                "without_amount."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "What to look for inside the documents",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max documents to return (1-25)",
                        "default": 10,
                        "minimum": 1,
                        "maximum": 25,
                    },
                    "year_from": {
                        "type": "integer",
                        "description": "Only documents from this year on (inclusive)",
                        "default": None,
                    },
                    "year_to": {
                        "type": "integer",
                        "description": "Only documents up to this year (inclusive)",
                        "default": None,
                    },
                    "correspondent": {
                        "type": "string",
                        "description": "Sender or company, e.g. 'Böttcher'",
                        "default": "",
                    },
                    "document_type": {
                        "type": "string",
                        "description": "Exact document type as stored in Paperless",
                        "default": "",
                    },
                    "tag": {
                        "type": "string",
                        "description": "Exact Paperless tag",
                        "default": "",
                    },
                    "group_by": {
                        "type": "string",
                        "description": "Optional counting: year, correspondent or document_type",
                        "default": "",
                    },
                    "min_amount": {
                        "type": "number",
                        "description": "Only documents whose extracted total is at least this (EUR)",
                    },
                    "max_amount": {
                        "type": "number",
                        "description": "Only documents whose extracted total is at most this (EUR)",
                    },
                    "sum_by": {
                        "type": "string",
                        "description": ("Sum the extracted document totals, grouped by year, "
                                        "correspondent or document_type. Returns per group: "
                                        "count, sum_amount, with_amount, without_amount."),
                        "default": "",
                    },
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="forget",
            description="Delete a specific memory by ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "ID of the memory to delete",
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Optional short reason for the deletion. It is "
                            "written to the movement log (service_log), never "
                            "the memory content."
                        ),
                        "default": "",
                    },
                },
                "required": ["memory_id"],
            },
        ),
        types.Tool(
            name="update",
            description="Update an existing memory in-place without losing metadata.",
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "ID of the memory to update",
                    },
                    "text": {
                        "type": "string",
                        "description": "New content text (keep empty to keep existing)",
                        "default": "",
                    },
                    "modified_by": {
                        "type": "string",
                        "description": "Who made this modification (e.g. 'agent-a', 'agent-b')",
                        "default": "",
                    },
                    "effective_from": {
                        "type": "string",
                        "description": (
                            "Optional ISO-8601 date/datetime: when the updated fact "
                            "became valid (temporal validity, written to valid_from). "
                            "Defaults to keeping the existing valid_from."
                        ),
                        "default": None,
                    },
                    "withdraw": {
                        "type": "boolean",
                        "description": (
                            "Withdraw this memory instead of rewriting it: the text "
                            "stays, the lifecycle status becomes 'deprecated' and the "
                            "reason is recorded. Use it to merge duplicates (point "
                            "superseded_by at the entry that stays) or to retire an "
                            "entry that no longer holds. Requires reason."
                        ),
                        "default": False,
                    },
                    "superseded_by": {
                        "type": "string",
                        "description": (
                            "Optional: the memory that replaces this one when "
                            "withdrawing (for merging duplicates)."
                        ),
                        "default": "",
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Why this memory was withdrawn; required with "
                            "withdraw=true and recorded with the entry."
                        ),
                        "default": "",
                    },
                },
                "required": ["memory_id"],
            },
        ),
        types.Tool(
            name="fact_history",
            description=(
                "Trace the supersession chain of a memory: the point itself plus all "
                "successors (and predecessors via superseded_by), ordered by valid_from. "
                "Shows how a fact evolved over time."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "ID of the memory whose history to trace",
                    },
                },
                "required": ["memory_id"],
            },
        ),
        types.Tool(
            name="report",
            description=(
                "Report a memory as disputed instead of overwriting it. "
                "The entry is NOT changed: a report {by, at, reason, status} "
                "is attached to it and every reader sees a warning line. "
                "Reporting twice replaces your own open report."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "ID of the memory to report",
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "One sentence saying why this entry looks wrong "
                            "(at least 10 characters after trimming)."
                        ),
                    },
                },
                "required": ["memory_id", "reason"],
            },
        ),
        types.Tool(
            name="list_reports",
            description=(
                "List all open reports (memory id, reporter, time, reason and "
                "a 120-character excerpt of the entry)."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="resolve_report",
            description=(
                "Decide an open report. reject: the report is marked rejected "
                "and the entry stays as it is. accept: the entry is marked "
                "disputed_accepted — it is NOT deleted or rewritten; that "
                "remains a separate update/forget by the maintainer."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "ID of the reported memory",
                    },
                    "by": {
                        "type": "string",
                        "description": "Agent id of the reporter to decide on",
                    },
                    "decision": {
                        "type": "string",
                        "enum": list(REPORT_DECISIONS),
                        "description": "accept or reject",
                    },
                    "note": {
                        "type": "string",
                        "description": "Optional note stored with the decision",
                        "default": "",
                    },
                },
                "required": ["memory_id", "by", "decision"],
            },
        ),
        types.Tool(
            name="health",
            description="Check if Nexus Memory is running and healthy.",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        types.Tool(
            name="subscribe",
            description=(
                "Register a webhook URL to receive HTTP POST notifications when "
                "a memory event of the given type fires. Returns the subscription "
                "id (UUID) which you need to unsubscribe. Subscriptions are stored "
                "in ~/.nexus-webhooks.json and survive server restarts."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "event_type": {
                        "type": "string",
                        "enum": list(WEBHOOK_EVENTS),
                        "description": (
                            "Event to subscribe to. One of: "
                            "'memory.remember' (after a new memory is stored), "
                            "'memory.update' (after a memory is updated in place), "
                            "'memory.forget' (after a memory is deleted)."
                        ),
                    },
                    "webhook_url": {
                        "type": "string",
                        "description": (
                            "The http:// or https:// URL that will receive the "
                            "JSON POST payload {event, memory_id, timestamp}."
                        ),
                    },
                },
                "required": ["event_type", "webhook_url"],
            },
        ),
        types.Tool(
            name="unsubscribe",
            description=(
                "Remove a webhook subscription by its id (returned from subscribe)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "subscription_id": {
                        "type": "string",
                        "description": "The id of the subscription to remove.",
                    },
                },
                "required": ["subscription_id"],
            },
        ),
        types.Tool(
            name="list_subscriptions",
            description=(
                "List all currently registered webhook subscriptions "
                "(id, event_type, webhook_url, created_at)."
            ),
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        types.Tool(
            name="backup",
            description=(
                "Create a full backup of all memories as JSON file. "
                "Payloads only - the collection stores NAMED vectors, so a dump "
                "carries no vectors and a restore re-embeds from the text "
                "(restore with reembed=true). Saved to <data dir>/backups/. "
                "The service backs up automatically every 6 hours - use this for "
                "a manual backup on demand."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="restore",
            description=(
                "Restore memories from a backup JSON file. "
                "By default reuses stored vectors (zero API cost). "
                "Set reembed=true to re-embed with current provider (for provider changes)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "backup_path": {
                        "type": "string",
                        "description": "Path to the backup JSON file",
                    },
                    "reembed": {
                        "type": "boolean",
                        "description": "If true, re-embed all texts with current provider instead of reusing stored vectors",
                        "default": False,
                    },
                },
                "required": ["backup_path"],
            },
        ),
        types.Tool(
            name="guardrail_check",
            description=(
                "Active Guardrails: Check if an action is safe before executing it. "
                "Queries Nexus Memory for protection rules (category='rule' with "
                "protection keywords like 'niemals', 'never delete', 'protected'). "
                "Returns allow/block/override verdict. Use before destructive "
                "operations (rm, drop, kill, overwrite, recreate)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The command string to check (e.g. 'rm -rf ~/nexus-memory-test/')",
                    },
                    "tool_name": {
                        "type": "string",
                        "description": "The tool being called (e.g. 'terminal', 'write_file')",
                        "default": "",
                    },
                    "tool_input": {
                        "type": "object",
                        "description": "Full tool input dict for path-based checks",
                        "default": {},
                    },
                },
                "required": ["command"],
            },
        ),
        types.Tool(
            name="guardrail_override",
            description=(
                "Active Guardrails: Record a guardrail override with full audit trail. "
                "Required when guardrail_check returns 'block' but the action is "
                "explicitly authorized. The override is stored as a private session "
                "memory entry for audit. Requires explicit reasoning (min 10 chars)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The command that was blocked",
                    },
                    "reasoning": {
                        "type": "string",
                        "description": "Explicit reasoning why this action is safe despite the guardrail block. Minimum 10 characters.",
                    },
                    "matched_rules": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "The matched_rules array from the guardrail_check response",
                        "default": [],
                    },
                    "agent_id": {
                        "type": "string",
                        "description": "Agent identifier for audit trail",
                        "default": "unknown",
                    },
                },
                "required": ["command", "reasoning"],
            },
        ),

        # ── Knowledge Graph Layer (v0.7.0) ──────────────────────────────

        types.Tool(
            name="graph_traverse",
            description=(
                "Knowledge Graph: Multi-hop traversal from a starting fact. "
                "Answers 'what is connected to X?' across the entity graph. "
                "Returns a list of {fact_id, depth, relation, path} dicts."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "fact_id": {
                        "type": "string",
                        "description": "The Qdrant point ID to start traversal from",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Maximum hops (default 3)",
                        "default": 3,
                        "minimum": 1,
                        "maximum": 10,
                    },
                    "relation": {
                        "type": "string",
                        "description": "Only follow edges with this relation (e.g. 'manages', 'runs_on')",
                        "default": "",
                    },
                    "target_type": {
                        "type": "string",
                        "description": "Only return targets with this entity_type (e.g. 'device', 'service')",
                        "default": "",
                    },
                    "access_level": {
                        "type": "string",
                        "enum": ALL_ACCESS_LEVELS,
                        "description": "Caller's visibility tier: only facts at this level or below are returned (public < trusted < private)",
                        "default": ACCESS_PRIVATE,
                    },
                },
                "required": ["fact_id"],
            },
        ),

        types.Tool(
            name="find_entities",
            description=(
                "Knowledge Graph: Find all entity-typed memories in Qdrant. "
                "Returns a list of {id, name, entity_type, content, attributes} dicts."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "entity_type": {
                        "type": "string",
                        "description": "Filter by entity type: device, service, person, location, organization, concept, software, protocol",
                        "default": "",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results (default 50)",
                        "default": 50,
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "access_level": {
                        "type": "string",
                        "enum": ALL_ACCESS_LEVELS,
                        "description": "Caller's visibility tier: only entities at this level or below are returned (public < trusted < private)",
                        "default": ACCESS_PRIVATE,
                    },
                },
            },
        ),

        types.Tool(
            name="get_subgraph",
            description=(
                "Knowledge Graph: Get a subgraph centered on a fact for visualization. "
                "Returns {nodes, edges} where nodes have {id, depth} and edges have {source, target, relation}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "fact_id": {
                        "type": "string",
                        "description": "The Qdrant point ID to center the subgraph on",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Maximum hops (default 2)",
                        "default": 2,
                        "minimum": 1,
                        "maximum": 5,
                    },
                    "access_level": {
                        "type": "string",
                        "enum": ALL_ACCESS_LEVELS,
                        "description": "Caller's visibility tier: only nodes at this level or below are included (public < trusted < private)",
                        "default": ACCESS_PRIVATE,
                    },
                },
                "required": ["fact_id"],
            },
        ),

        types.Tool(
            name="get_related",
            description=(
                "Knowledge Graph: Get directly related facts (1-hop, bidirectional). "
                "Returns a list of {fact_id, relation, edge_id, direction} dicts."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "fact_id": {
                        "type": "string",
                        "description": "The Qdrant point ID to find neighbors for",
                    },
                    "relation": {
                        "type": "string",
                        "description": "Only return edges with this relation (e.g. 'manages')",
                        "default": "",
                    },
                    "access_level": {
                        "type": "string",
                        "enum": ALL_ACCESS_LEVELS,
                        "description": "Caller's visibility tier: only neighbours at this level or below are returned (public < trusted < private)",
                        "default": ACCESS_PRIVATE,
                    },
                },
                "required": ["fact_id"],
            },
        ),

        # ── Cost-Aware Routing (v0.8.0) ──────────────────────────────────

        types.Tool(
            name="cost_routing_stats",
            description=(
                "Cost-Aware Routing: Get statistics about embedding provider routing. "
                "Shows available providers, routing decisions per provider, and tier configuration."
            ),
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),

        types.Tool(
            name="cost_routing_explain",
            description=(
                "Cost-Aware Routing: Explain the routing decision for a memory category. "
                "Returns a human-readable explanation of which provider will be used and why."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "Memory category: fact, rule, preference, belief, session, temp, entity, procedure",
                    },
                },
                "required": ["category"],
            },
        ),
    ]
    effective_role = _caller_role() if role is None else role
    return [tool for tool in tools if roles.tool_allowed(effective_role, tool.name)]


async def handle_call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    # Rolle des Aufrufers (15.11.2026). ``tools/list`` zeigt nur die erlaubten
    # Werkzeuge; dieser Riegel ist der zweite, entscheidende: ein Client, der
    # den Namen kennt, kommt trotzdem nicht durch. Abgewiesen wird laut —
    # ``denied``/``refused`` im Bewegungsprotokoll, mit Grund. Der Riegel steht
    # VOR ``get_store()``: ein abgewiesener Aufruf soll Qdrant nicht anfassen.
    _role = _caller_role()
    if not roles.tool_allowed(_role, name):
        reason = f"not permitted: {name}"
        service_log.record(
            "denied", "refused", reason=reason, target_id=arguments.get("memory_id"),
            via="mcp", actor=resolve_agent_id(_request_agent_id()),
        )
        return [types.TextContent(
            type="text",
            text=json.dumps({
                "status": "denied",
                "error": reason,
                "role": _role,
            }),
        )]

    store = get_store()

    # Registry stats (dashboard last_seen/reads/writes). remember / recall /
    # forget are counted CENTRALLY inside MemoryStore, so counting them here
    # as well would double every access. `update` is the one write this
    # handler performs directly against Qdrant (it has no MemoryStore method),
    # so it is the only op still counted at this edge. Fire-and-forget:
    # registry stats must never break a memory operation.
    if not getattr(handle_call_tool, "_skip_stats", False) and name == "update":
        try:
            from nexus_memory.agent_detect import record_agent_access

            # Same per-request caller id as the central counter: a client that
            # declared itself over HTTP is not counted as this process.
            record_agent_access(agent_id=_request_agent_id(), write=True)
        except Exception:
            pass

    if name == "remember":
        try:
            text = arguments["text"]
            access_level = arguments.get("access_level", ACCESS_PRIVATE)
            # State-prefixing: category is required by the tool schema, but the
            # server applies "fact" as a backward-compatible default when an
            # older client omits the field. We also coerce unknown / invalid
            # values to "fact" so the 6-value enum is always respected.
            category = arguments.get("category", MemoryCategory.FACT.value)
            valid_categories = [c.value for c in MemoryCategory]
            if not category or category not in valid_categories:
                category = MemoryCategory.FACT.value
            source = arguments.get("source", "")
            source_url = arguments.get("source_url", "")
            confidence = arguments.get("confidence")
            effective_from = arguments.get("effective_from")

            # Fail CLOSED on an unknown level: silently downgrading to
            # "public" would publish a private write to every agent.
            if access_level not in ALL_ACCESS_LEVELS:
                service_log.record(
                    "denied", "refused", text=text,
                    access_level=access_level, category=category,
                    scope=arguments.get("scope", "default"),
                    reason="invalid access level", via="mcp",
                    actor=_request_agent_id(),
                )
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": (
                            f"Invalid access_level: {access_level!r}. "
                            f"Allowed: {ALL_ACCESS_LEVELS}"
                        ),
                    }),
                )]

            guardrails = _check_content_guardrails(text)

            try:
                result = await store.remember(
                    text, access_level, category, source, source_url, confidence,
                    effective_from=effective_from,
                    scope=arguments.get("scope", "default"),
                    rule_proof=arguments.get("rule_proof", ""),
                    via="mcp",
                    actor=_request_agent_id(),
                )
            except MissingAgentIdError as fehler:
                # Kein Verfasser, kein Punkt. Die Antwort nennt den Grund und
                # den Weg zur Kennung; geschrieben wurde nichts.
                service_log.record(
                    "denied", "refused", text=text,
                    access_level=access_level, category=category,
                    scope=arguments.get("scope", "default"),
                    reason=str(fehler), via="mcp",
                    actor=_request_agent_id(),
                )
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "rejected",
                        "reason": str(fehler),
                    }),
                )]

            # Fire-and-forget: dispatch "memory.remember" to any subscribers.
            # The dispatcher swallows every error so a broken subscriber
            # cannot affect the response we return to the client.
            # Ein abgewiesener Schreibvorgang ist eine Antwort mit Grund, kein
            # Fehler: das Tor liefert ``{"status": "rejected", "reason": ...}``
            # ohne ``id``. Vorher lief das in einen ``KeyError('id')`` beim
            # Ereignis unten — der Aufrufer sah "'id'" statt "status message,
            # not knowledge". Gemessen 20.11.2026 am MCP-Weg.
            # Die Protokollzeile schreibt ``MemoryStore.remember`` selbst;
            # eine zweite hier waere doppelt (siehe /write).
            if not isinstance(result, dict) or result.get("status") in ("rejected", "denied"):
                abgelehnt = (
                    isinstance(result, dict)
                    and result.get("status") == "denied"
                )
                grund = ""
                if isinstance(result, dict):
                    grund = result.get("reason") or result.get("error") or ""
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "denied" if abgelehnt else "rejected",
                        "reason": grund or "rejected",
                    }),
                )]

            await dispatch_event("memory.remember", result["id"])

            response = result
            if guardrails:
                response["warnings"] = guardrails

            # Fuel notice (the maintainer's GO 07.09.): when the paid-fuel budget is
            # freshly exhausted this month, tell the AGENT — it reports to
            # the user in the user's language. Exactly once per month
            # (budget_notification_pending latches), never on free stations'
            # zero-cost months... except NEXUS_FUEL_BUDGET_USD=0, where the
            # first remember IS the notice moment.
            try:
                from nexus_memory.fuel_chain import (
                    budget_notification_pending as _notif_pending,
                    fuel_exhausted_info as _fuel_info,
                )
                if _notif_pending():
                    info = _fuel_info()
                    response["fuel_notice"] = (
                        "Heads-up for your user: the monthly Nexus paid-fuel "
                        f"budget (${info['budget_usd']:.2f}) is now used up "
                        f"(${info['spent_usd']:.2f} spent). Nothing is broken — "
                        "memory storage and recall continue as usual. Only "
                        "paid background thinking (folder founding) rests "
                        f"until {info['reset']}. If your user wants it "
                        "running again, they can raise the budget via the "
                        "NEXUS_FUEL_BUDGET_USD environment variable — you "
                        "can do that for them. Report this in the user's "
                        "own language, briefly and calmly."
                    )
                    # One-shot webhook for integrations that listen.
                    await dispatch_event("fuel.exhausted", "budget",
                                         extra=info)
            except Exception as exc:
                logging.debug(f"fuel notice skipped: {exc}")

            return [types.TextContent(
                type="text",
                text=json.dumps(response),
            )]
        except Exception as e:
            service_log.record_error(
                "write", e, text=arguments.get("text") or "",
                access_level=arguments.get("access_level") or "",
                category=arguments.get("category") or "",
                via="mcp", actor=_request_agent_id(),
            )
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "search_documents":
        try:
            query = str(arguments.get("query") or "").strip()
            if not query:
                return [types.TextContent(type="text", text=json.dumps(
                    {"status": "error", "error": "query is required"}))]
            limit = min(int(arguments.get("limit") or 10), 25)
            year_from = arguments.get("year_from")
            year_to = arguments.get("year_to")
            group_by = str(arguments.get("group_by") or "").strip().lower()
            sum_by = str(arguments.get("sum_by") or "").strip().lower()
            if sum_by not in ("", "year", "correspondent", "document_type"):
                sum_by = ""

            # Belege sind privat: wer nur oeffentlich lesen darf, bekommt nichts.
            if ACCESS_HIERARCHY.get(_caller_max_level(), 0) < ACCESS_HIERARCHY.get("private", 3):
                return [types.TextContent(type="text", text=json.dumps({
                    "status": "ok", "documents": [], "total": 0,
                    "note": "documents are private, caller level too low"}))]

            corr_map = _paperless_map("correspondents")
            type_map = _paperless_map("document_types")
            tag_map = _paperless_map("tags")

            must = [qmodels.FieldCondition(key="source", match=qmodels.MatchValue(value="paperless"))]
            correspondent = str(arguments.get("correspondent") or "").strip()
            if correspondent:
                # Name -> Paperless-Kennung, sonst bleibt es ein Worttreffer.
                wanted = correspondent.lower()
                corr_ids = [k for k, v in corr_map.items() if v.lower() == wanted]
                if corr_ids:
                    must.append(qmodels.FieldCondition(
                        key="correspondent", match=qmodels.MatchValue(value=int(corr_ids[0]))))
                else:
                    must.append(qmodels.FieldCondition(
                        key="correspondent", match=qmodels.MatchText(text=correspondent)))
            # Paperless speichert document_type und tags als ZAHL (Kennung).
            # Ein Name ("Rechnung") oder eine Zahl ("1") wird hier aufgeloest;
            # sonst traefe der Filter nie und die Antwort waere still leer.
            doc_type = str(arguments.get("document_type") or "").strip()
            if doc_type:
                type_id = None
                if doc_type.isdigit():
                    type_id = int(doc_type)
                else:
                    hits_type = [k for k, v in type_map.items()
                                 if str(v).lower() == doc_type.lower()]
                    if hits_type:
                        type_id = int(hits_type[0])
                if type_id is None:
                    return [types.TextContent(type="text", text=json.dumps({
                        "status": "error",
                        "error": f"unknown document_type {doc_type!r}",
                        "known_document_types": sorted(set(type_map.values())),
                    }, ensure_ascii=False))]
                must.append(qmodels.FieldCondition(
                    key="document_type", match=qmodels.MatchValue(value=type_id)))
            tag = str(arguments.get("tag") or "").strip()
            if tag:
                tag_id = None
                if tag.isdigit():
                    tag_id = int(tag)
                else:
                    hits_tag = [k for k, v in tag_map.items()
                                if str(v).lower() == tag.lower()]
                    if hits_tag:
                        tag_id = int(hits_tag[0])
                if tag_id is None:
                    return [types.TextContent(type="text", text=json.dumps({
                        "status": "error",
                        "error": f"unknown tag {tag!r}",
                    }, ensure_ascii=False))]
                must.append(qmodels.FieldCondition(
                    key="tags", match=qmodels.MatchValue(value=tag_id)))

            # Betragsgrenzen. Belege ohne erkannten Betrag fallen dabei
            # zwangslaeufig heraus; das ist gewollt und nicht still.
            min_amount = arguments.get("min_amount")
            max_amount = arguments.get("max_amount")
            if min_amount is not None or max_amount is not None:
                try:
                    low = float(min_amount) if min_amount is not None else None
                    high = float(max_amount) if max_amount is not None else None
                    must.append(qmodels.FieldCondition(
                        key="amount", range=qmodels.Range(gte=low, lte=high)))
                except (TypeError, ValueError):
                    return [types.TextContent(type="text", text=json.dumps(
                        {"status": "error",
                         "error": "min_amount/max_amount must be numbers"}))]

            vector = await store._embed(query)
            kwargs: dict[str, Any] = {
                "collection_name": COLLECTION_NAME,
                "query": vector,
                # Beim Summieren zaehlt der ganze gefilterte Bestand, nicht
                # nur die ersten Treffer, sonst waere jede Summe zu klein.
                "limit": 4000 if (sum_by or group_by) else max(limit * 8, 400),
                "query_filter": qmodels.Filter(must=must),
                "with_payload": True,
            }
            if getattr(store, "vector_name", None):
                kwargs["using"] = store.vector_name
            response = store.client.query_points(**kwargs)

            def _doc_date(payload: dict) -> str:
                raw = payload.get("created")
                if isinstance(raw, (int, float)) and raw > 0:
                    from datetime import datetime as _dt, timezone as _tz
                    try:
                        return _dt.fromtimestamp(float(raw), tz=_tz.utc).strftime("%Y-%m-%d")
                    except Exception:
                        return ""
                raw = raw or payload.get("display_text") or ""
                return str(raw)

            def _year(payload: dict) -> int | None:
                import re as _re
                m = _re.search(r"(19|20)\d{2}", _doc_date(payload))
                return int(m.group(0)) if m else None

            def _group_key(payload: dict, year: int | None) -> str:
                import re as _re
                if sum_by == "year" or group_by == "year":
                    return str(year) if year else "(ohne Datum)"
                field = sum_by or group_by
                raw_key = str(payload.get(field) or "")
                table = corr_map if field == "correspondent" else type_map
                key = table.get(raw_key, "") or raw_key
                return key.strip() or "(ohne Angabe)"

            # Beim Summieren zaehlt nur, was zur Frage passt: die Vektorsuche
            # zieht bei 2688 Belegen auch Nachbarn herein (Strom bei
            # "Heizoel"), deshalb zusaetzlich ein Wortfilter auf Titel und
            # Text. Ohne Stichwort im Aufruf summiert es ueber die Filter.
            import re as _re
            _STOP = {"alle", "allen", "alles", "auch", "aber", "bei", "bitte",
                     "dass", "diese", "dieser", "dieses", "eine", "einen",
                     "einer", "eines", "fuer", "für", "habe", "haben", "immer",
                     "letzte", "letzten", "nach", "oder", "seit", "sind",
                     "ueber", "über", "und", "viel", "viele", "von", "vom",
                     "war", "waren", "was", "welche", "wenn", "wie", "wieder",
                     "wird", "wurde", "zum", "zur", "zusammen",
                     # Allgemeine Belegwoerter: dafuer gibt es die Filter
                     # (document_type, year), sie sollen die Summe nicht
                     # auf jede Rechnung ausweiten.
                     "rechnung", "rechnungen", "beleg", "belege", "betrag",
                     "betraege", "summe", "summen", "kosten", "ausgabe",
                     "ausgaben", "jahr", "jahre", "monat", "monate"}
            _stems = []
            if sum_by:
                for _w in _re.findall(r"[a-z]{4,}", _fold(query)):
                    if _w not in _STOP and _w[:5] not in _stems:
                        _stems.append(_w[:5])

            # Nicht jedes Stichwort ist gleich viel wert: "Lieferung" steht
            # auf fast jeder Rechnung, "Heizoel" nur auf wenigen. Deshalb
            # zaehlt beim Summieren das SELTENSTE Stichwort im Kandidaten-
            # vorrat; ist auch das zu haeufig, summiert es ueber die Filter.
            _word_stem = ""
            if _stems:
                _seen = {stem: 0 for stem in _stems}
                for _pt in response.points:
                    _pl = _pt.payload or {}
                    _hay = _fold(str(_pl.get("title") or "") + " "
                                 + str(_pl.get("content") or ""))
                    for _stem in _stems:
                        if _stem in _hay:
                            _seen[_stem] += 1
                _rarest = min(_seen, key=_seen.get)
                if 0 < _seen[_rarest] <= max(50, int(len(response.points) * 0.6)):
                    _word_stem = _rarest

            # Steht das Stichwort in mindestens drei Titeln, ist der Titel die
            # engere und bessere Grenze: "Heizoel" im Titel sind Lieferungen,
            # "Heizoel" im Text sind auch Betriebskosten und Versicherungen.
            _word_in_title = False
            if _word_stem:
                _in_title = sum(
                    1 for _pt in response.points
                    if _word_stem in _fold((_pt.payload or {}).get("title") or ""))
                _word_in_title = _in_title >= 3

            def _matches_words(payload: dict) -> bool:
                if not _word_stem:
                    return True
                if _word_in_title:
                    return _word_stem in _fold(payload.get("title") or "")
                hay = _fold(str(payload.get("title") or "") + " "
                            + str(payload.get("content") or ""))
                return _word_stem in hay

            hits, counts, sums = [], {}, {}
            for point in response.points:
                payload = point.payload or {}
                year = _year(payload)
                if year_from and (year is None or year < int(year_from)):
                    continue
                if year_to and (year is None or year > int(year_to)):
                    continue
                if group_by in ("year", "correspondent", "document_type"):
                    if group_by == "year":
                        key = str(year) if year else ""
                    else:
                        raw_key = str(payload.get(group_by) or "")
                        table = corr_map if group_by == "correspondent" else type_map
                        key = table.get(raw_key, "") or raw_key
                    key = key.strip() or "(ohne Angabe)"
                    counts[key] = counts.get(key, 0) + 1
                if sum_by:
                    if not _matches_words(payload):
                        continue
                    key = _group_key(payload, year)
                    entry = sums.setdefault(key, {
                        "count": 0, "sum_amount": 0.0,
                        "with_amount": 0, "without_amount": 0})
                    entry["count"] += 1
                    amount = payload.get("amount")
                    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                        entry["sum_amount"] += float(amount)
                        entry["with_amount"] += 1
                    else:
                        entry["without_amount"] += 1
                    _qty = payload.get("quantity")
                    _unit = str(payload.get("quantity_unit") or "")
                    if isinstance(_qty, (int, float)) and not isinstance(_qty, bool) and _unit:
                        _qtys = entry.setdefault("quantities", {})
                        _qtys[_unit] = round(_qtys.get(_unit, 0.0) + float(_qty), 2)
                if len(hits) >= limit:
                    continue
                amount = payload.get("amount")
                hits.append({
                    "doc_id": payload.get("doc_id"),
                    "title": payload.get("title") or "",
                    "correspondent": (corr_map.get(str(payload.get("correspondent")))
                                      or payload.get("correspondent") or ""),
                    "document_type": (type_map.get(str(payload.get("document_type")))
                                      or payload.get("document_type") or ""),
                    "tags": [tag_map.get(str(t), t) for t in (payload.get("tags") or [])],
                    "created": _doc_date(payload),
                    "url": payload.get("url") or "",
                    "amount": round(float(amount), 2) if isinstance(amount, (int, float))
                              and not isinstance(amount, bool) else None,
                    "amount_currency": payload.get("amount_currency") or "",
                    "amount_conf": payload.get("amount_conf") or "",
                    "quantity": payload.get("quantity"),
                    "quantity_unit": payload.get("quantity_unit") or "",
                    "relevance": round(float(getattr(point, "score", 0.0) or 0.0), 3),
                    "snippet": (payload.get("content") or "")[:400],
                })

            result = {"status": "ok", "query": query, "documents": hits,
                      "total": len(hits), "candidates": len(response.points)}
            if counts:
                result["groups"] = dict(sorted(counts.items(), key=lambda kv: -(kv[1])))
            if sums:
                ordered = sorted(sums.items(), key=lambda kv: kv[0])
                result["sum_by"] = sum_by
                if _word_stem:
                    result["sum_words"] = [_word_stem]
                result["sums"] = [
                    dict({"key": key,
                          "count": val["count"],
                          "sum_amount": round(val["sum_amount"], 2),
                          "with_amount": val["with_amount"],
                          "without_amount": val["without_amount"]},
                         **({"quantities": val["quantities"]}
                            if val.get("quantities") else {}))
                    for key, val in ordered
                ]
            return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        except Exception as exc:
            logging.warning(f"search_documents failed: {exc}")
            return [types.TextContent(type="text", text=json.dumps(
                {"status": "error", "error": str(exc)}))]

    elif name == "recall":
        try:
            query = arguments["query"]
            limit = min(arguments.get("limit", 5), 20)
            # The dashboard sets the ceiling; a caller may ask for LESS,
            # never for more. Without this the switch was decoration.
            filter_level = _cap_to_caller_level(
                arguments.get("filter_level", _caller_max_level())
            )
            as_of = arguments.get("as_of")  # None = default behavior

            # Fail CLOSED on an unknown level: defaulting to "public" can
            # silently WIDEN what a private agent is allowed to see.
            if filter_level not in ALL_ACCESS_LEVELS:
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": (
                            f"Invalid filter_level: {filter_level!r}. "
                            f"Allowed: {ALL_ACCESS_LEVELS}"
                        ),
                    }),
                )]

            # Auswahlregel (20.11.2026): Kategorien und Mindestpunktzahl,
            # opt-in. Beides wird im Dienst angewandt, nicht hier — der
            # Handler reicht nur durch (eine Regel, eine Stelle).
            results = await store.recall(
                query, agent_level=filter_level, limit=limit, as_of=as_of,
                categories=arguments.get("categories"),
                exclude_categories=arguments.get("exclude_categories"),
                min_score=arguments.get("min_score"),
                via="mcp", actor=_request_agent_id(),
            )
            return [types.TextContent(
                type="text",
                text=json.dumps({"results": results, "count": len(results)}),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "forget":
        try:
            memory_id = arguments["memory_id"]
            # ``before_hash`` braucht den Inhalt VOR dem Loeschen: danach ist
            # er weg. Best-effort — ein fehlgeschlagener Vorab-Lesezugriff
            # darf das Loeschen nicht verhindern, die Zeile steht dann ohne
            # Pruefsumme da.
            #
            # Eigentum (15.11.2026) braucht denselben Lesezugriff: ohne
            # gelesenen Eintrag laesst sich nicht sagen, ob er dem Aufrufer
            # gehoert — dann wird abgewiesen, nicht geloescht.
            _before_text = ""
            _before_payload: dict = {}
            _missing = False
            try:
                _before_points = store.client.retrieve(
                    collection_name=COLLECTION_NAME,
                    ids=[memory_id],
                    with_payload=True,
                    with_vectors=False,
                )
                if _before_points:
                    _before_payload = _before_points[0].payload or {}
                    _before_text = point_text(_before_payload)
                else:
                    _missing = True
            except Exception as look_err:
                logging.debug(f"Forget: pre-read failed for {memory_id}: {look_err}")
            _caller = resolve_agent_id(_request_agent_id())
            # ``know`` nur eigene Eintraege; ``work``/``admin`` duerfen fremde
            # aufraeumen. Ein nicht gelesener Eintrag (Vorab-Lesezugriff
            # gescheitert) ist kein Freibrief: is_owner() sagt dann False.
            if not roles.is_owner(_before_payload, _caller, _role) and not _missing:
                service_log.record(
                    "denied", "refused", target_id=memory_id, reason="not owner",
                    via="mcp", actor=_caller,
                )
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "denied",
                        "error": "not owner",
                        "role": _role,
                    }),
                )]
            success = await store.forget(memory_id)
            # Bewegungsprotokoll: ein Loeschvorgang ohne Spur war bisher der
            # teuerste Fall ("wer hat das entfernt?"). Kein Inhalt, nur Ziel
            # und der Grund, falls der Aufrufer einen nennt. ``forget`` traegt
            # nur ``before_hash`` — den Stand, der verschwunden ist.
            service_log.record(
                "forget", "ok" if success else "refused",
                target_id=memory_id,
                reason=arguments.get("reason") or None,
                before_hash=service_log.content_hash(_before_text),
                via="mcp", actor=_request_agent_id(),
            )
            if success:
                # Fire-and-forget: dispatch "memory.forget" to subscribers.
                await dispatch_event("memory.forget", memory_id)
                # ── Events: fire a STATUS_CHANGED event for audit trail ──
                try:
                    from nexus.events import create_event, EventType
                    await asyncio.to_thread(
                        create_event, memory_id, EventType.STATUS_CHANGED,
                        {"action": "forgotten"},
                    )
                except Exception:
                    pass  # Events are nice-to-have, not critical
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "deleted" if success else "not_found"}),
            )]
        except Exception as e:
            service_log.record_error(
                "forget", e, target_id=arguments.get("memory_id"),
                via="mcp", actor=_request_agent_id(),
            )
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "update":
        try:
            memory_id = arguments["memory_id"]
            new_text = arguments.get("text", "")
            modified_by = arguments.get("modified_by", "")
            effective_from = arguments.get("effective_from")
            withdraw = bool(arguments.get("withdraw", False))
            superseded_by = str(arguments.get("superseded_by", "") or "").strip()
            withdraw_reason = str(arguments.get("reason", "") or "").strip()

            # Zurueckziehen (16.11.2026): Der Text bleibt, der Lebenszyklus
            # aendert sich. Bis hierher gab es dafuer keinen abgesegneten Weg —
            # Zusammenlegen und Zurueckziehen liefen am Dienst vorbei, ohne
            # Rollenpruefung und ohne Protokollzeile. Der Grund ist Pflicht,
            # weil ein Eintrag ohne Begruendung niemandem hilft.
            if withdraw and not withdraw_reason:
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": "withdraw=true requires a reason; store was not modified",
                    }),
                )]

            # ── Input validation BEFORE any write (review fix) ─────────
            # A client can still send an invalid effective_from through
            # the tool schema. Validating it here guarantees that a
            # rejected request leaves the store completely untouched —
            # in particular the point is NOT deactivated via the
            # set_payload call below. The parsed value is reused for the
            # metadata below, so no second, unchecked parse can happen.
            _effective_from_dt = None
            if effective_from is not None and str(effective_from).strip():
                _effective_from_dt = _parse_iso(effective_from)
                if _effective_from_dt is None:
                    return [types.TextContent(
                        type="text",
                        text=json.dumps({
                            "status": "error",
                            "error": (
                                f"invalid effective_from {effective_from!r}: "
                                f"expected ISO-8601 (e.g. '2026-09-06' or "
                                f"'2026-09-06T12:00:00+00:00'); "
                                f"store was not modified"
                            ),
                        }),
                    )]

            # ── Auto-Supersession: mark the old version as deprecated ──
            # The update rewrites the SAME point (same ID): it stays the
            # canonical fact, so no deprecation marking may run at all.
            # (A previous version marked the point deprecated before the
            # update, which corrupted version history — valid_to /
            # superseded_at were left set although the point remained
            # canonical and valid.)
            #
            # The revert below mutates the store BEFORE nexus_update runs, so
            # first prove the point exists and capture its original lifecycle
            # fields — they are restored if the update fails.
            try:
                _orig_points = store.client.retrieve(
                    collection_name=COLLECTION_NAME,
                    ids=[memory_id],
                    with_payload=True,
                    with_vectors=False,
                )
            except Exception as look_err:
                logging.warning(f"Update: pre-read failed for {memory_id}: {look_err}")
                _orig_points = []
            if not _orig_points:
                service_log.record(
                    "update", "refused", target_id=memory_id,
                    reason="entry not found", via="mcp",
                    actor=_request_agent_id(),
                )
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": f"point not found: {memory_id} (store was not modified)",
                    }),
                )]
            _orig_payload = _orig_points[0].payload or {}
            # Eigentum (15.11.2026): ``know`` aendert nur, was es selbst
            # geschrieben hat; ``work``/``admin`` duerfen fremde Eintraege.
            # Geprueft wird VOR dem
            # ersten Schreibzugriff (die Supersession-Bereinigung unten ist
            # bereits einer), damit eine Ablehnung den Eintrag unberuehrt
            # laesst.
            _caller_update = resolve_agent_id(_request_agent_id())
            if not roles.is_owner(_orig_payload, _caller_update, _role):
                service_log.record(
                    "denied", "refused", target_id=memory_id, reason="not owner",
                    via="mcp", actor=_caller_update,
                )
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "denied",
                        "error": "not owner",
                        "role": _role,
                    }),
                )]
            _orig_lifecycle = {
                "lifecycle_status": _orig_payload.get("lifecycle_status"),
                "superseded_at": _orig_payload.get("superseded_at"),
                "superseded_by": _orig_payload.get("superseded_by"),
                "valid_to": _orig_payload.get("valid_to"),
            }
            try:
                _revert_payload = {
                    "lifecycle_status": "canonical",
                    "superseded_at": None,
                    "superseded_by": None,
                    "valid_to": None,
                }
                store.client.set_payload(
                    collection_name=COLLECTION_NAME,
                    payload=_revert_payload,
                    points=[memory_id],
                )
                logging.info(
                    f"Update: cleared supersession marks on {memory_id[:8]} "
                    f"(point stays canonical)"
                )
            except Exception as sup_err:
                logging.warning(
                    f"Supersession-mark cleanup failed (non-blocking): {sup_err}"
                )

            _update_metadata = {"lifecycle_status": "canonical"}
            if _effective_from_dt is not None:
                _update_metadata["valid_from"] = _effective_from_dt.isoformat()
            if withdraw:
                # Text bleibt stehen; nur der Lebenszyklus wird gesetzt. Die
                # Feldnamen sind dieselben, die der Dienst beim automatischen
                # Ersetzen benutzt — damit lesen alle Leser sie gleich.
                _withdraw_at = datetime.now(timezone.utc).isoformat()
                _update_metadata = {
                    "lifecycle_status": "deprecated",
                    "superseded_at": _withdraw_at,
                    "valid_to": _withdraw_at,
                    "supersede_reason": withdraw_reason,
                }
                if superseded_by:
                    _update_metadata["superseded_by"] = superseded_by
            from nexus import nexus_update
            result = nexus_update(
                point_id=memory_id,
                new_content=new_text if new_text else None,
                new_metadata=_update_metadata,
                modified_by=modified_by if modified_by else None,
                qdrant_host=QDRANT_HOST,
                qdrant_port=QDRANT_PORT,
                collection_name=COLLECTION_NAME,
            )
            # Fire-and-forget: dispatch "memory.update" to subscribers.
            # We always dispatch when the update call did not raise — the
            # result detail from nexus_update already encodes its own
            # success / noop state, and dispatching a noop is harmless.
            await dispatch_event("memory.update", memory_id)

            # ── Events: fire an UPDATED event for audit trail ──────
            try:
                from nexus.events import create_event, EventType
                await asyncio.to_thread(
                    create_event, memory_id, EventType.UPDATED,
                    {"text": new_text[:100] if new_text else ""},
                )
            except Exception:
                pass  # Events are nice-to-have, not critical

            # Review fix (MEDIUM :2296): derive the status from the actual
            # nexus_update result instead of blind "updated" — an error
            # payload ({"error": ...}) or a failed Qdrant write must be
            # reported as such, not masked as success.
            result_str = json.dumps(result, default=str)
            if isinstance(result, dict) and result.get("error"):
                status = "error"
            elif result_str.startswith("{\"result\":") and "status" not in result:
                # Qdrant success envelope: result ok
                status = "updated"
            elif isinstance(result, dict) and result.get("status") in (
                    "ok", "updated"):
                status = "updated"
            else:
                # Qdrant write result without a clear success marker
                status = "unknown"

            if status == "error":
                # nexus_update failed AFTER the revert already mutated the
                # store — restore the captured original lifecycle fields so a
                # failed update does not silently drop the supersession marks.
                try:
                    store.client.set_payload(
                        collection_name=COLLECTION_NAME,
                        payload=_orig_lifecycle,
                        points=[memory_id],
                    )
                    logging.warning(
                        f"Update failed for {memory_id[:8]} — restored original "
                        f"lifecycle fields"
                    )
                except Exception as restore_err:
                    logging.warning(
                        f"Update failed AND lifecycle restore failed for "
                        f"{memory_id}: {restore_err}"
                    )

            # ── BM25 index: swap the text of this SAME id ────────────────
            # An update rewrites the same point, so nothing is added or
            # removed — only the stored text changes. Without this the keyword
            # index kept serving the OLD text forever (found 02.10.2026: a
            # corrected memory stayed findable by its refuted wording).
            # Non-blocking: an index failure must never break update().
            if status == "updated":
                try:
                    _hybrid = getattr(get_store(), "_hybrid_retriever", None)
                    if _hybrid is not None and isinstance(new_text, str) and new_text.strip():
                        _rep = _hybrid.replace_indexed([(memory_id, new_text)])
                        logging.info(
                            f"BM25 replace for {memory_id[:8]}: {_rep}"
                        )
                except Exception as bm25_err:
                    logging.warning(
                        f"BM25 replace failed for {memory_id[:8]} "
                        f"(non-blocking): {bm25_err}"
                    )

            # Bewegungsprotokoll: Kategorie, Bereich und Stufe stammen aus dem
            # Eintrag VOR der Aenderung — nur die richtige Stufe entscheidet,
            # ob ein Thema protokolliert werden darf. Ein unklarer Ausgang
            # steht als "failed" im Protokoll, nie als Erfolg.
            # ``before_hash`` ist der Stand davor, ``after_hash`` nur dann
            # gesetzt, wenn die Aenderung wirklich geschrieben wurde (ein
            # fehlgeschlagener Vorgang hat keinen neuen Stand).
            _orig_text = point_text(_orig_payload)
            _after_text = (new_text if isinstance(new_text, str) and new_text.strip()
                           else _orig_text)
            service_log.record(
                "update", "ok" if status == "updated" else "failed",
                text=new_text if isinstance(new_text, str) else "",
                access_level=_orig_payload.get("access_level"),
                target_id=memory_id,
                category=_orig_payload.get("category"),
                scope=_orig_payload.get("scope"),
                reason=None if status != "unknown" else "outcome unclear",
                detail=f"status {status}" if status != "updated" else None,
                before_hash=service_log.content_hash(_orig_text),
                after_hash=(service_log.content_hash(_after_text)
                            if status == "updated" else None),
                via="mcp", actor=_request_agent_id(),
            )
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": status, "detail": result}),
            )]
        except Exception as e:
            service_log.record_error(
                "update", e, target_id=arguments.get("memory_id"),
                via="mcp", actor=_request_agent_id(),
            )
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "fact_history":
        try:
            memory_id = arguments["memory_id"]
            chain = await store.fact_history(memory_id)
            return [types.TextContent(
                type="text",
                text=json.dumps({"memory_id": memory_id, "chain": chain,
                                 "count": len(chain)}),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "report":
        # Melden statt Ueberschreiben (15.11.2026): der Inhalt des Punktes
        # wird nicht angefasst, nur das Payload-Feld ``reports`` ergaenzt.
        try:
            memory_id = str(arguments.get("memory_id") or "").strip()
            reason = str(arguments.get("reason") or "").strip()
            _caller = resolve_agent_id(_request_agent_id())

            if not memory_id:
                return _reports_error("memory_id is required")
            if len(reason) < REPORT_REASON_MIN_CHARS:
                service_log.record(
                    "report", "refused", target_id=memory_id or None,
                    reason=(
                        f"reason too short ({len(reason)} chars, "
                        f"min {REPORT_REASON_MIN_CHARS})"
                    ),
                    via="mcp", actor=_caller,
                )
                return _reports_error(
                    f"reason is required: at least {REPORT_REASON_MIN_CHARS} "
                    f"characters after trimming (got {len(reason)}); "
                    f"nothing was reported"
                )

            try:
                points = store.client.retrieve(
                    collection_name=COLLECTION_NAME,
                    ids=[memory_id],
                    with_payload=True,
                    with_vectors=False,
                )
            except Exception as look_err:
                logging.debug(f"Report: pre-read failed for {memory_id}: {look_err}")
                points = []
            if not points:
                service_log.record(
                    "report", "refused", target_id=memory_id,
                    reason="entry not found", via="mcp", actor=_caller,
                )
                return _reports_error(f"point not found: {memory_id}")

            payload = points[0].payload or {}
            # Eine offene Meldung desselben Agenten wird ersetzt, nicht
            # verdoppelt: der Zweifel bleibt EIN Satz je Kopf.
            reports = [
                rep for rep in _report_entries(payload)
                if not (rep.get("status") == REPORT_STATUS_OPEN
                        and rep.get("by") == _caller)
            ]
            reports.append({
                "by": _caller,
                "at": datetime.now(timezone.utc).isoformat(),
                "reason": reason,
                "status": REPORT_STATUS_OPEN,
            })
            store.client.set_payload(
                collection_name=COLLECTION_NAME,
                payload={"reports": reports},
                points=[memory_id],
            )
            # Bewegungsprotokoll: nur die Kennung, nie der Meldetext.
            service_log.record(
                "report", "ok", target_id=memory_id, via="mcp", actor=_caller,
            )
            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "reported",
                    "memory_id": memory_id,
                    "message": f"Report recorded for memory {memory_id}.",
                }),
            )]
        except Exception as e:
            service_log.record_error(
                "report", e, target_id=arguments.get("memory_id"),
                via="mcp", actor=_request_agent_id(),
            )
            return _reports_error(str(e))

    elif name == "list_reports":
        try:
            # Nur Punkte, die ueberhaupt Meldungen tragen — sonst muesste die
            # Abfrage den ganzen Bestand durchblättern.
            report_filter = qmodels.Filter(must_not=[
                qmodels.IsEmptyCondition(
                    is_empty=qmodels.PayloadField(key="reports")),
            ])
            open_items: list[dict] = []
            offset = None
            while True:
                points, offset = store.client.scroll(
                    collection_name=COLLECTION_NAME,
                    scroll_filter=report_filter,
                    limit=256,
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                )
                for point in points:
                    pl = point.payload or {}
                    if not _open_reports(pl):
                        continue
                    pid = str(getattr(point, "id", "")) or str(pl.get("id") or "")
                    excerpt = point_text(pl)
                    excerpt = excerpt[:120] + ("…" if len(excerpt) > 120 else "")
                    for rep in _open_reports(pl):
                        open_items.append({
                            "memory_id": pid,
                            "by": rep.get("by"),
                            "at": rep.get("at"),
                            "reason": rep.get("reason"),
                            "excerpt": excerpt,
                        })
                if offset is None:
                    break

            open_items.sort(key=lambda item: str(item.get("at") or ""),
                            reverse=True)
            return [types.TextContent(
                type="text",
                text=json.dumps({"reports": open_items,
                                 "count": len(open_items)}),
            )]
        except Exception as e:
            return _reports_error(str(e))

    elif name == "resolve_report":
        try:
            memory_id = str(arguments.get("memory_id") or "").strip()
            reporter = str(arguments.get("by") or "").strip()
            decision = str(arguments.get("decision") or "").strip().lower()
            note = str(arguments.get("note") or "").strip()
            _caller = resolve_agent_id(_request_agent_id())

            if not memory_id:
                return _reports_error("memory_id is required")
            if not reporter:
                return _reports_error("by is required (which reporter)")
            if decision not in REPORT_DECISIONS:
                return _reports_error(
                    f"invalid decision {decision!r}: expected one of "
                    f"{list(REPORT_DECISIONS)}"
                )

            try:
                points = store.client.retrieve(
                    collection_name=COLLECTION_NAME,
                    ids=[memory_id],
                    with_payload=True,
                    with_vectors=False,
                )
            except Exception as look_err:
                logging.debug(
                    f"Resolve report: pre-read failed for {memory_id}: "
                    f"{look_err}")
                points = []
            if not points:
                service_log.record(
                    "resolve_report", "refused", target_id=memory_id,
                    reason="entry not found", via="mcp", actor=_caller,
                )
                return _reports_error(f"point not found: {memory_id}")

            payload = points[0].payload or {}
            reports = _report_entries(payload)
            target = next(
                (rep for rep in reports
                 if rep.get("status") == REPORT_STATUS_OPEN
                 and rep.get("by") == reporter),
                None,
            )
            if target is None:
                service_log.record(
                    "resolve_report", "refused", target_id=memory_id,
                    reason="no open report by that agent", via="mcp",
                    actor=_caller,
                )
                return _reports_error(
                    f"no open report by {reporter!r} on memory {memory_id}"
                )

            decided_at = datetime.now(timezone.utc).isoformat()
            target["status"] = (
                REPORT_STATUS_ACCEPTED if decision == "accept"
                else REPORT_STATUS_REJECTED
            )
            target["resolved_at"] = decided_at
            target["resolved_by"] = _caller
            if note:
                target["note"] = note

            update_payload: dict[str, Any] = {"reports": reports}
            if decision == "accept":
                # Der Eintrag wird NICHT geloescht und nicht umgeschrieben —
                # nur markiert. Was mit dem Inhalt geschieht, entscheidet der
                # Verwalter danach mit update/forget.
                update_payload["disputed_accepted"] = True
                update_payload["dispute_decision"] = {
                    "by": reporter,
                    "decision": "accept",
                    "decided_by": _caller,
                    "at": decided_at,
                    "note": note,
                }
            store.client.set_payload(
                collection_name=COLLECTION_NAME,
                payload=update_payload,
                points=[memory_id],
            )
            service_log.record(
                "resolve_report", "ok", target_id=memory_id,
                reason=decision, via="mcp", actor=_caller,
            )
            outcome = {
                "accept": "accepted",
                "reject": "rejected",
            }[decision]
            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "resolved",
                    "memory_id": memory_id,
                    "decision": decision,
                    "message": (
                        f"Report by {reporter} on memory {memory_id} "
                        f"was {outcome}."
                    ),
                }),
            )]
        except Exception as e:
            service_log.record_error(
                "resolve_report", e, target_id=arguments.get("memory_id"),
                via="mcp", actor=_request_agent_id(),
            )
            return _reports_error(str(e))

    elif name == "health":
        try:
            status = await store.health()
            return [types.TextContent(
                type="text",
                text=json.dumps(status),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "subscribe":
        try:
            event_type = arguments["event_type"]
            webhook_url = arguments["webhook_url"]
            sub = await get_webhook_store().subscribe(event_type, webhook_url)
            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "subscribed",
                    "subscription": sub,
                }),
            )]
        except ValueError as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "unsubscribe":
        try:
            subscription_id = arguments["subscription_id"]
            removed = await get_webhook_store().unsubscribe(subscription_id)
            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "unsubscribed" if removed else "not_found",
                    "removed": removed,
                }),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "list_subscriptions":
        try:
            subs = await get_webhook_store().list()
            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "subscriptions": subs,
                    "count": len(subs),
                }),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "backup":
        try:
            # W32-14(c): the full-collection scroll is blocking CPU/IO work —
            # keep the async handler responsive by running it in a thread.
            backup_path = await asyncio.to_thread(store._do_backup)
            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "success",
                    "backup_path": backup_path,
                    "message": "Backup created. Tell your user: 'Backup saved. I recommend copying it to external storage for extra safety.'",
                }),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "restore":
        try:
            backup_path = arguments.get("backup_path", "")
            reembed = arguments.get("reembed", False)
            if not backup_path or not os.path.exists(backup_path):
                return [types.TextContent(
                    type="text",
                    text=json.dumps({"status": "error", "error": f"Backup file not found: {backup_path}"}),
                )]

            with open(backup_path) as f:
                data = json.load(f)

            points = data.get("points", [])
            restored = 0
            skipped = 0

            for p in points:
                pid = _to_point_id(p["id"])
                payload = p.get("payload") or {}
                vec = p.get("vector")

                # E-24 (24.09., the maintainer's GO): a backup point WITHOUT payload and a
                # stored vector restores as an empty-payload "ghost" (only the
                # 1024d vector survives) — 2145 such ghosts accumulated in the
                # nexus collection and surfaced as empty auto-recall entries.
                # A point with no content cannot be re-embedded either, so
                # skip it instead of restoring a vector-only husk.
                if not payload:
                    if not reembed and not vec:
                        skipped += 1
                        continue
                    logging.getLogger(__name__).warning(
                        "restore: point %s has EMPTY payload — skipped (ghost guard)",
                        pid,
                    )
                    skipped += 1
                    continue

                if reembed or not vec:
                    text = point_text(payload)
                    if text:
                        vec = await store._embed(text, is_query=False)  # re-embed stored doc
                    else:
                        skipped += 1
                        continue

                from nexus_memory.collection_vectors import upsert_named
                # Wiederherstellung: der Stand der Sicherung IST das Ziel.
                # Bewusst kein Zusammenfuehren — sonst blieben Felder eines
                # neueren, zu ersetzenden Punktes stehen.
                upsert_named(
                    store.client, COLLECTION_NAME,
                    [qmodels.PointStruct(id=pid, vector=vec, payload=payload)],
                    getattr(store, "vector_name", None),
                    merge=False,
                )
                restored += 1

            # Bewegungsprotokoll (Nachtrag 15.11.2026): ein Restore schreibt
            # Punkte zurueck und war der letzte Weg ohne Zeile. Eine Zeile je
            # Restore, nicht je Punkt — sonst ueberdeckt ein Backup mit
            # tausenden Eintraegen alles andere im Protokoll. Kein
            # ``after_hash``: der Stand ist nicht der Inhalt dieses Vorgangs.
            service_log.record(
                "restore", "ok",
                reason=f"backup {os.path.basename(backup_path)}",
                detail=f"{restored} points",
                via="mcp",
                actor=(_request_agent_id()
                       or service_log.SYSTEM_ACTORS["restore"]),
            )
            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "success",
                    "restored": restored,
                    "skipped": skipped,
                    "reembedded": reembed,
                    "message": f"Restored {restored} memories from {backup_path}",
                }),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "guardrail_check":
        try:
            from nexus_memory.guardrails import GuardrailEngine
            command = arguments.get("command", "")
            tool_name = arguments.get("tool_name", "")
            tool_input = arguments.get("tool_input", {})

            vector_dim = getattr(store, "_embedder", None)
            vector_dim = vector_dim.dim if vector_dim else 384
            engine = GuardrailEngine(store.client, COLLECTION_NAME, vector_dim=vector_dim)
            result = engine.check_action(command, tool_name, tool_input)

            return [types.TextContent(
                type="text",
                text=json.dumps(result.to_dict()),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "guardrail_override":
        try:
            from nexus_memory.guardrails import GuardrailEngine
            command = arguments.get("command", "")
            reasoning = arguments.get("reasoning", "").strip()
            matched_rules = arguments.get("matched_rules", [])
            agent_id = arguments.get("agent_id", "unknown")

            if not reasoning or len(reasoning) < 10:
                return [types.TextContent(
                    type="text",
                    text=json.dumps({"status": "error", "error": "Override requires explicit reasoning (min 10 chars, no whitespace-only). State WHY this action is safe despite the guardrail."}),
                )]

            vector_dim = getattr(store, "_embedder", None)
            vector_dim = vector_dim.dim if vector_dim else 384
            vector_name = getattr(store, "vector_name", None)
            engine = GuardrailEngine(
                store.client, COLLECTION_NAME,
                vector_dim=vector_dim, vector_name=vector_name,
            )
            override_id = engine.record_override(
                command=command,
                matched_rules=matched_rules,
                reasoning=reasoning,
                agent_id=agent_id,
            )

            return [types.TextContent(
                type="text",
                text=json.dumps({
                    "status": "override_recorded",
                    "override_id": override_id,
                    "message": "Override recorded with audit trail. Action may now proceed.",
                }),
            )]
        except Exception as e:
            return [types.TextContent(
                type="text",
                text=json.dumps({"status": "error", "error": str(e)}),
            )]

    elif name == "graph_traverse":
        try:
            # The graph is a second way into the collection: without the
            # caller's level a traversal would answer as "public" and hide
            # nearly everything (most legacy points carry no access_level, so
            # they count as private). Fail CLOSED on an unknown value instead
            # of silently returning an empty result.
            access_level = arguments.get("access_level", ACCESS_PRIVATE)
            if not _is_valid_access_level(access_level):
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": (
                            f"Invalid access_level: {access_level!r}. "
                            f"Allowed: {ALL_ACCESS_LEVELS}"
                        ),
                    }),
                )]
            from nexus.graph.graph import SkillGraph
            from nexus.graph.traversal import GraphTraversal
            sg = SkillGraph(
                qdrant_url=f"http://{QDRANT_HOST}:{QDRANT_PORT}",
                collection=COLLECTION_NAME,
                binding=getattr(store, "_binding", None),
            )
            sg.initialize()
            gt = GraphTraversal(sg, access_level=access_level)
            results = gt.traverse(
                arguments["fact_id"],
                max_depth=arguments.get("max_depth", 3),
                relation=arguments.get("relation") or None,
                target_type=arguments.get("target_type") or None,
            )
            sg.store.close()
            return [types.TextContent(type="text", text=json.dumps({"results": results}))]
        except Exception as e:
            return [types.TextContent(type="text", text=json.dumps({"status": "error", "error": str(e)}))]

    elif name == "find_entities":
        try:
            # See graph_traverse: an unknown level must be an error, never an
            # empty (and therefore misleading) entity list.
            access_level = arguments.get("access_level", ACCESS_PRIVATE)
            if not _is_valid_access_level(access_level):
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": (
                            f"Invalid access_level: {access_level!r}. "
                            f"Allowed: {ALL_ACCESS_LEVELS}"
                        ),
                    }),
                )]
            from nexus.graph.graph import SkillGraph
            from nexus.graph.traversal import GraphTraversal
            sg = SkillGraph(
                qdrant_url=f"http://{QDRANT_HOST}:{QDRANT_PORT}",
                collection=COLLECTION_NAME,
                binding=getattr(store, "_binding", None),
            )
            sg.initialize()
            gt = GraphTraversal(sg, access_level=access_level)
            results = gt.find_entities(
                entity_type=arguments.get("entity_type") or None,
                limit=arguments.get("limit", 50),
            )
            sg.store.close()
            return [types.TextContent(type="text", text=json.dumps({"entities": results}))]
        except Exception as e:
            return [types.TextContent(type="text", text=json.dumps({"status": "error", "error": str(e)}))]

    elif name == "get_subgraph":
        try:
            # See graph_traverse: fail CLOSED on an unknown level.
            access_level = arguments.get("access_level", ACCESS_PRIVATE)
            if not _is_valid_access_level(access_level):
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": (
                            f"Invalid access_level: {access_level!r}. "
                            f"Allowed: {ALL_ACCESS_LEVELS}"
                        ),
                    }),
                )]
            from nexus.graph.graph import SkillGraph
            from nexus.graph.traversal import GraphTraversal
            sg = SkillGraph(
                qdrant_url=f"http://{QDRANT_HOST}:{QDRANT_PORT}",
                collection=COLLECTION_NAME,
                binding=getattr(store, "_binding", None),
            )
            sg.initialize()
            gt = GraphTraversal(sg, access_level=access_level)
            result = gt.get_subgraph(
                arguments["fact_id"],
                max_depth=arguments.get("max_depth", 2),
            )
            sg.store.close()
            return [types.TextContent(type="text", text=json.dumps(result))]
        except Exception as e:
            return [types.TextContent(type="text", text=json.dumps({"status": "error", "error": str(e)}))]

    elif name == "get_related":
        try:
            # See graph_traverse: fail CLOSED on an unknown level.
            access_level = arguments.get("access_level", ACCESS_PRIVATE)
            if not _is_valid_access_level(access_level):
                return [types.TextContent(
                    type="text",
                    text=json.dumps({
                        "status": "error",
                        "error": (
                            f"Invalid access_level: {access_level!r}. "
                            f"Allowed: {ALL_ACCESS_LEVELS}"
                        ),
                    }),
                )]
            from nexus.graph.graph import SkillGraph
            from nexus.graph.traversal import GraphTraversal
            sg = SkillGraph(
                qdrant_url=f"http://{QDRANT_HOST}:{QDRANT_PORT}",
                collection=COLLECTION_NAME,
                binding=getattr(store, "_binding", None),
            )
            sg.initialize()
            gt = GraphTraversal(sg, access_level=access_level)
            results = gt.get_related(
                arguments["fact_id"],
                relation=arguments.get("relation") or None,
            )
            sg.store.close()
            return [types.TextContent(type="text", text=json.dumps({"results": results}))]
        except Exception as e:
            return [types.TextContent(type="text", text=json.dumps({"status": "error", "error": str(e)}))]

    elif name == "cost_routing_stats":
        try:
            from nexus_memory.cost_router import CostAwareRouter
            router = CostAwareRouter()
            router.initialize()
            return [types.TextContent(type="text", text=json.dumps(router.stats()))]
        except Exception as e:
            return [types.TextContent(type="text", text=json.dumps({"status": "error", "error": str(e)}))]

    elif name == "cost_routing_explain":
        try:
            from nexus_memory.cost_router import CostAwareRouter
            category = arguments.get("category", "fact")
            router = CostAwareRouter()
            router.initialize()
            explanation = router.explain(category)
            return [types.TextContent(type="text", text=json.dumps({"explanation": explanation}))]
        except Exception as e:
            return [types.TextContent(type="text", text=json.dumps({"status": "error", "error": str(e)}))]

    else:
        raise ValueError(f"Unknown tool: {name}")


# ── MCP v2.0.0 Handler Registration ─────────────────────────────────
# MCP SDK v2.0.0 removed @server.list_tools() / @server.call_tool() decorators.
# Register handlers via add_request_handler with v2-compatible wrappers.

async def _list_tools_wrapper(ctx, params):
    """Wrap handle_list_tools for MCP v2 add_request_handler signature."""
    tools = await handle_list_tools()
    return types.ListToolsResult(tools=tools)

async def _call_tool_wrapper(ctx, params):
    """Wrap handle_call_tool for MCP v2 add_request_handler signature."""
    try:
        content = await handle_call_tool(params.name, params.arguments or {})
        return types.CallToolResult(content=list(content))
    except Exception as e:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps({"status": "error", "message": str(e)}))],
            is_error=True,
        )

server.add_request_handler("tools/list", types.PaginatedRequestParams, _list_tools_wrapper)
server.add_request_handler("tools/call", types.CallToolRequestParams, _call_tool_wrapper)


def _log_start_state() -> None:
    """Sammlung und Punktzahl beim Start ins Protokoll schreiben (16.11.2026).

    Zwei Gruende, beide aus einem echten Vorfall:

    1. BELEG STATT ERINNERUNG. Eine Anzeige schien von 53.6xx auf 535 zu
       springen; in Wahrheit hatte ein Ausgabeschnitt die Zahl gekappt. Wer die
       Zahl beim Start einmal protokolliert, kann beim naechsten Mal
       nachsehen statt raetseln.

    2. LAUT SCHEITERN STATT STILL SCHREIBEN. Der Sammlungsname kommt aus
       NEXUS_COLLECTION mit der Vorgabe "nexus". Laeuft ein schreibender
       Prozess ohne diese Variable, arbeitet er gegen eine Sammlung, die es
       nicht gibt. Fehlt sie beim Start, brechen wir hier ab — eine neue,
       leere Sammlung soll niemandem passieren.

    Ein Fehler beim Abfragen (Qdrant kurz nicht erreichbar) fuehrt NICHT zum
    Abbruch: Der Start soll nicht an einem Nebendienst haengen. Dann steht
    eine Warnung im Protokoll, sonst nichts.
    """
    try:
        import urllib.error
        import urllib.request

        ziel = f"http://{QDRANT_HOST}:{QDRANT_PORT}/collections/{COLLECTION_NAME}"
        try:
            with urllib.request.urlopen(ziel, timeout=5) as antwort:
                daten = json.loads(antwort.read()).get("result") or {}
            punkte = daten.get("points_count")
            print(
                f"  Sammlung: {COLLECTION_NAME} | Punkte: {punkte} | Qdrant: {QDRANT_HOST}:{QDRANT_PORT}",
                file=sys.stderr,
            )
            if punkte is None:
                print(
                    f"  ABBRUCH: Sammlung '{COLLECTION_NAME}' liefert keine Punktzahl. "
                    "NEXUS_COLLECTION pruefen — es wird NICHT in eine neue Sammlung geschrieben.",
                    file=sys.stderr,
                )
                raise SystemExit(2)
        except urllib.error.HTTPError as fehler:
            if fehler.code == 404:
                print(
                    f"  ABBRUCH: Sammlung '{COLLECTION_NAME}' existiert nicht. "
                    "NEXUS_COLLECTION pruefen — es wird NICHT in eine neue Sammlung geschrieben.",
                    file=sys.stderr,
                )
                raise SystemExit(2) from fehler
            print(f"  WARNUNG: Startzustand nicht lesbar ({fehler}). Start laeuft weiter.", file=sys.stderr)
    except SystemExit:
        raise
    except Exception as fehler:  # noqa: BLE001 — Start darf nicht an Qdrant haengen
        print(f"  WARNUNG: Startzustand nicht lesbar ({fehler}). Start laeuft weiter.", file=sys.stderr)


async def main():
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="nexus-memory",
                server_version=nexus_version,
                capabilities=server.get_capabilities(
                    notification_options=mcp.server.lowlevel.NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )

# ── Baustein A: `nexus-memory serve` (Streamable HTTP) ─────────────
# A SECOND transport next to stdio. The stdio path (main/cli default) is
# untouched; this only ADDS an HTTP entry point + a health probe.
# Design: docs/standalone-design-20260922.md §Baustein A.

DEFAULT_SERVE_PORT = 9122

# monotonic() seconds at serve() start; None until then.
_serve_started_at: Optional[float] = None


def _serve_port() -> int:
    """HTTP port for `serve`: NEXUS_SERVE_PORT, else DEFAULT_SERVE_PORT.

    A malformed env value falls back to the default instead of crashing —
    a bad port variable should not make the service unstartable.
    """
    try:
        return int(os.environ.get("NEXUS_SERVE_PORT", str(DEFAULT_SERVE_PORT)))
    except ValueError:
        logging.warning("NEXUS_SERVE_PORT is not an integer; using %d", DEFAULT_SERVE_PORT)
        return DEFAULT_SERVE_PORT


def _qdrant_reachable(host: Optional[str] = None, port: Optional[int] = None,
                      timeout: float = 1.0) -> bool:
    """True when Qdrant answers on host:port.

    A TCP connect, not a full QdrantClient round trip: /healthz must answer
    fast and must not stall on client construction while Qdrant is down.
    """
    host = QDRANT_HOST if host is None else host
    port = QDRANT_PORT if port is None else port
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# One /embed request carries one text; this bound keeps a single call bounded
# (a book chapter, not a book). The plugins embed per turn, not in bulk.
MAX_EMBED_CHARS = 32000

# DNS-rebinding protection for the HTTP service. The defaults are exactly the
# loopback-only behaviour of every release before these knobs existed; the env
# vars only WIDEN the Host/Origin check (never the service-key check) so a
# reverse proxy such as Tailscale Serve can reach /write and /mcp.
DEFAULT_ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*"]
DEFAULT_ALLOWED_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*"]


def _env_pattern_list(name: str, default: list[str]) -> list[str]:
    """Read a comma-separated pattern list from the environment.

    Empty or whitespace-only entries are dropped; a value with no usable
    entry (unset, "", " , ,") falls back to ``default``.
    """
    raw = os.environ.get(name, "")
    entries = [part.strip() for part in raw.split(",")]
    entries = [entry for entry in entries if entry]
    return entries or list(default)


def allowed_hosts_from_env() -> list[str]:
    """NEXUS_ALLOWED_HOSTS, defaulting to loopback only."""
    return _env_pattern_list("NEXUS_ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS)


def allowed_origins_from_env() -> list[str]:
    """NEXUS_ALLOWED_ORIGINS, defaulting to loopback only."""
    return _env_pattern_list("NEXUS_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)


# The old caller header (15.11.2026). It used to decide WHO the caller was;
# since the agent keys arrived it is dead weight: the key names its agent, so
# the header cannot widen or change an identity. The constant stays so the
# service can say on the log that a plugin still sends it — without any effect.
AGENT_ID_HEADER = "x-nexus-agent-id"

# The one door the installation key may still use: it enrols a plugin and
# gets it a key of its own. Loopback only, because behind a proxy every
# request looks like loopback.
ENROLL_PATH = "/enroll"
_FORWARDED_HEADERS = (b"x-forwarded-for", b"x-forwarded-host", b"x-real-ip",
                      b"forwarded")
_LOOPBACK_ADDRESSES = ("127.0.0.1", "::1")

# Per-request caller identity. A ContextVar, not a module global: one service
# process serves several clients, so a global would attribute a request to
# whichever header arrived last. Default None = exactly the old behaviour
# (``resolve_agent_id`` → NEXUS_AGENT_ID → "unidentified").
_REQUEST_AGENT_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "nexus_request_agent_id", default=None)


def _caller_max_level() -> str:
    """Die im Dashboard gesetzte Sicht-Stufe des Aufrufers — sein Maximum.

    Der Schalter im Dashboard war bisher nur eine Anzeige: ``recall`` nahm die
    Stufe aus dem Aufruf (Default ``public``), ein Agent konnte sich also
    selbst hochstufen. Diese Funktion liest die gespeicherte Stufe und macht
    sie zur Obergrenze.
    """
    try:
        from nexus_memory.agent_detect import agent_trust_level

        level = agent_trust_level(resolve_agent_id(_request_agent_id()))
        return level if level in ACCESS_HIERARCHY else ACCESS_PUBLIC
    except Exception as exc:  # noqa: BLE001 — fail closed
        logging.debug("caller level unreadable, staying public: %s", exc)
        return ACCESS_PUBLIC


def _cap_to_caller_level(wanted: str) -> str:
    """Der Aufruf darf kleiner sein als die gesetzte Stufe, nie groesser.

    Ein ungueltiger Wunsch geht UNVERAENDERT zurueck: die Pruefung im Aufruf
    weist ihn dann mit einer klaren Meldung ab. Wuerde hier stillschweigend
    ersetzt, verschwaende der Fehler und ein Tippfehler saehe wie Erfolg aus.
    """
    if wanted not in ACCESS_HIERARCHY:
        return wanted
    allowed = _caller_max_level()
    if ACCESS_HIERARCHY[wanted] <= ACCESS_HIERARCHY[allowed]:
        return wanted
    return allowed


def _request_agent_id() -> Optional[str]:
    """The caller id declared for the CURRENT request, or None."""
    return _REQUEST_AGENT_ID.get()


def _caller_role() -> str:
    """Die Rolle des aktuellen Aufrufers — ``know``, wenn er unbekannt ist.

    Derselbe Absender wie im Protokoll und im ``agent``-Feld: der eigene
    Schluessel eines Agenten, sonst der Kopf ``x-nexus-agent-id``, sonst
    ``NEXUS_AGENT_ID``, sonst ``unidentified``. Die Rolle wird bei JEDEM Aufruf
    frisch aus ``agents.json`` gelesen — eine Aenderung im Dashboard wirkt
    damit beim naechsten Aufruf, ohne Neustart des Dienstes.
    """
    from nexus_memory.agent_detect import agent_role

    return agent_role(resolve_agent_id(_request_agent_id()))


def build_serve_app():
    """Build the Starlette ASGI app served by `serve`.

    Routes:
      GET /healthz  → JSON health (status, qdrant, version, uptime_s)
      POST /embed   → the engine's embedder (local plugins)
      POST /write   → the shared write gate for plugins that used to write
                      Qdrant directly (rejects before anything is stored)
      POST /enroll  → the installation key enrols a plugin and gets it a key
                      of its own (loopback only; the key is shown once)
      /mcp          → MCP Streamable HTTP, same `server` object as stdio

    Kept separate from serve() so tests can drive it with an in-process
    ASGI client instead of binding a real port.
    """
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route
    from mcp.server.streamable_http_manager import (
        StreamableHTTPASGIApp,
        StreamableHTTPSessionManager,
        TransportSecuritySettings,
    )
    from nexus_memory import service_auth

    # Per-installation service key: generated once, here, so the file exists
    # for the plugins.  The middleware does not hold the value any more — it
    # asks ``service_auth.verify_key`` (own key, shared key, or 401).  /healthz
    # stays intentionally unauthenticated so the host's probe can check
    # liveness without knowing the secret.
    service_auth.ensure_service_key()

    # Resolved once per app build so both guards (MCP session manager and the
    # service-key middleware) agree on the same allow-lists.
    allowed_hosts = allowed_hosts_from_env()
    allowed_origins = allowed_origins_from_env()

    manager = StreamableHTTPSessionManager(
        app=server,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        ),
    )
    # The manager itself is not callable; StreamableHTTPASGIApp is the ASGI
    # adapter that forwards to manager.asgi_app.
    mcp_asgi = StreamableHTTPASGIApp(manager)

    class ServiceKeyMiddleware:
        """ASGI middleware: DNS-rebinding + service-key guard for /embed and /mcp."""

        def __init__(self, app, header: str,
                     allowed_hosts: list[str], allowed_origins: list[str]):
            self.app = app
            # The key itself is judged by ``service_auth.verify_key`` — one
            # place, so the shared key and per-agent keys can never be checked
            # by two different rules.
            self.header = header.lower().encode("ascii")
            self.allowed_hosts = allowed_hosts
            self.allowed_origins = allowed_origins

        def _host_allowed(self, host: bytes) -> bool:
            if not host:
                return False
            # ASGI headers are bytes; tolerate any byte sequence safely.
            host_s = host.decode("utf-8", "replace").lower()
            for allowed in self.allowed_hosts:
                if allowed.endswith(":*"):
                    if host_s.startswith(allowed[:-2] + ":"):
                        return True
                elif host_s == allowed:
                    return True
            return False

        @staticmethod
        def _is_loopback(scope) -> bool:
            """True only when the peer address IS this machine."""
            client = scope.get("client")
            host = client[0] if client else ""
            return host in _LOOPBACK_ADDRESSES

        def _origin_allowed(self, origin: bytes) -> bool:
            # Same-origin requests may omit Origin entirely.
            if not origin:
                return True
            origin_s = origin.decode("utf-8", "replace").lower()
            for allowed in self.allowed_origins:
                if allowed.endswith(":*"):
                    if origin_s.startswith(allowed[:-2] + ":"):
                        return True
                elif origin_s == allowed:
                    return True
            return False

        async def __call__(self, scope, receive, send):
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return
            method = scope.get("method", "")
            path = scope.get("path", "")
            # GET /healthz is deliberately exempt (host probe, no secret).
            if method == "GET" and path == "/healthz":
                await self.app(scope, receive, send)
                return
            headers = dict(scope.get("headers", []))
            # DNS-rebinding protection: same host/origin allow-list the MCP
            # session manager uses for /mcp, now applied to /embed as well.
            if not self._host_allowed(headers.get(b"host", b"")):
                body = json.dumps({"error": "invalid host"}).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 421,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({"type": "http.response.body", "body": body})
                return
            if not self._origin_allowed(headers.get(b"origin", b"")):
                body = json.dumps({"error": "invalid origin"}).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({"type": "http.response.body", "body": body})
                return
            # POST /enroll: the installation key's ONLY remaining door. Own
            # check (loopback + no proxy header), because the data rule below
            # would reject the installation key. The route verifies the key.
            if path == ENROLL_PATH:
                if (any(name in headers for name in _FORWARDED_HEADERS)
                        or not self._is_loopback(scope)):
                    body = json.dumps({"error": "enroll is loopback only"}).encode("utf-8")
                    await send({
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [(b"content-type", b"application/json")],
                    })
                    await send({"type": "http.response.body", "body": body})
                    return
                await self.app(scope, receive, send)
                return
            provided = headers.get(self.header, b"")
            # One check, one place: ``verify_key`` says whether the key belongs
            # to an agent (→ that agent, header irrelevant) or is the
            # installation key (→ legacy, and legacy means: enrol first).
            try:
                agent_id, is_legacy = service_auth.verify_key(
                    provided.decode("utf-8", "replace"))
            except service_auth.ServiceAuthError:
                # 26.11.2026: 772 x "POST /embed 401" in the access log, and
                # nobody could say which kind of key or which caller. The key
                # itself is never logged; the KIND (own key of an unknown
                # agent) and the caller's user-agent are what identify it.
                logging.warning(
                    "service-auth: %s rejected (unknown key, user-agent=%r)",
                    path, (headers.get(b"user-agent") or b"").decode(
                        "utf-8", "replace")[:80])
                body = json.dumps({"error": "unauthorized"}).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({
                    "type": "http.response.body",
                    "body": body,
                })
                return
            if is_legacy:
                # The installation key no longer reads or writes data. It
                # enrols (POST /enroll) and gets a key of its own; until then
                # every data endpoint answers 401 with the reason.
                logging.warning(
                    "service-auth: %s rejected (installation key — the plugin "
                    "must enrol, user-agent=%r)",
                    path, (headers.get(b"user-agent") or b"").decode(
                        "utf-8", "replace")[:80])
                body = json.dumps({
                    "error": "plugin update required",
                    "hint": "this plugin still uses the installation key; "
                            "update it so it enrols and gets its own key",
                }).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({"type": "http.response.body", "body": body})
                return
            # A caller whose key works is ALIVE. Consumers that only use
            # /embed (paperless-sync and friends) have no detector and no
            # config_dir, so without this refresh their last_seen stands
            # still and cleanup_removed_agents() drops them after
            # AGENT_REMOVAL_GRACE_DAYS despite daily use. Throttled inside
            # touch_last_seen; a registry problem must never fail the
            # embedding request (fail-open, like every telemetry path).
            if path == "/embed" and not is_legacy:
                try:
                    from nexus_memory import agent_detect
                    agent_detect.touch_last_seen(agent_id)
                except Exception as exc:
                    logging.debug("last_seen touch skipped for %s: %s",
                                  agent_id, exc)
            if headers.get(AGENT_ID_HEADER.encode("ascii")):
                # Old plugins still send it. It has no effect: the key names
                # its agent, and a claim cannot outrank a credential.
                logging.debug(
                    "service-auth: ignoring %s — identity comes from the key",
                    AGENT_ID_HEADER)
            # Caller identity for THIS request (see _REQUEST_AGENT_ID). The
            # key decides; every path below (payload ``agent``, log ``actor``,
            # telemetry) reads this one value, so a renamed agent can never
            # leak an old name into an entry.
            token = _REQUEST_AGENT_ID.set(agent_id) if agent_id else None
            kind_token = service_auth.set_request_key_kind(service_auth.KEY_KIND_OWN)
            # Every authenticated HTTP request carries an explicit Paperless
            # request value: the header when present, otherwise "". Missing
            # and empty are the same, so this path never falls back to
            # NEXUS_PAPERLESS_TOKEN from the service's start environment.
            paperless_raw = headers.get(PAPERLESS_TOKEN_HEADER.encode("ascii"))
            paperless_token = _REQUEST_PAPERLESS_TOKEN.set(
                paperless_raw.decode("utf-8", "replace").strip()
                if paperless_raw is not None else "")
            try:
                await self.app(scope, receive, send)
            finally:
                _REQUEST_PAPERLESS_TOKEN.reset(paperless_token)
                service_auth.reset_request_key_kind(kind_token)
                if token is not None:
                    _REQUEST_AGENT_ID.reset(token)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        # Streamable-HTTP sessions only work while this context is entered;
        # without it every /mcp request would fail (no task group).
        async with manager.run():
            try:
                yield
            finally:
                # Nachtrag 2: beim sauberen Herunterfahren den letzten
                # dirty BM25-Stand mit Timeout flushen (nicht im Write-Pfad).
                store = _store
                hybrid = (
                    getattr(store, "_hybrid_retriever", None)
                    if store is not None
                    else None
                )
                if hybrid is not None:
                    try:
                        await asyncio.to_thread(hybrid.stop, 60.0)
                    except Exception as exc:  # noqa: BLE001 — Shutdown darf nicht scheitern
                        logging.warning(
                            "Hybrid retriever shutdown flush failed: %s", exc
                        )

    # P2-Fix (K3-Review): sync handler — Starlette führt sync defs im
    # Threadpool aus. Die alte async-Variante blockierte den Event-Loop bis
    # 1 s pro Probe, genau wenn Qdrant down ist (worst case: /mcp-Lauf).
    def healthz(request):
        reachable = _qdrant_reachable()
        # /healthz is intentionally minimal: host probes only need HTTP 200.
        # Operational details belong to the dedicated `health` tool or the
        # dashboard, not to an unauthenticated liveness endpoint.
        return JSONResponse({
            "status": "ok" if reachable else "degraded",
            "qdrant": reachable,
        })

    async def embed(request):
        """POST /embed — the engine's embeddings, for the local plugins.

        The two native plugins that talk to Qdrant directly (Claude Code,
        OpenClaw) used to embed on their own, each with its own provider list —
        so a machine without Ollama had no way in. This endpoint hands them the
        engine's provider instead: whatever model this service uses is the one
        model, and the default (local HuggingFace) needs nothing installed.

        Request:  {"text": "...", "is_query": true}
        Response: {"embedding": [...], "model": "...", "dim": 1024}

        Loopback-only: `serve` binds to 127.0.0.1 by design (see serve()).
        """
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return JSONResponse(
                {"error": "field 'text' must be a non-empty string"}, status_code=400)
        if len(text) > MAX_EMBED_CHARS:
            return JSONResponse(
                {"error": f"text is longer than {MAX_EMBED_CHARS} characters"},
                status_code=413)
        is_query = bool(payload.get("is_query", True))

        # get_store() opens Qdrant + resolves the provider: real I/O, so it runs
        # off the event loop (the same rule /healthz follows).
        try:
            store = await asyncio.to_thread(get_store)
            embedder = store._embedder
        except Exception as exc:
            # 26.11.2026: this answered a bare 503 and logged NOTHING, while
            # /healthz (a Qdrant ping) kept answering 200. A plugin could then
            # only report "answers /healthz but returned no vector" — the real
            # reason (the store could not be built) was invisible to everyone.
            logging.warning(
                "embed: store unavailable: %s: %s", type(exc).__name__, exc)
            embedder = None
        if embedder is None or not getattr(embedder, "available", False):
            return JSONResponse({
                "error": "this service has no embedding provider available",
                "hint": "the default is local (HuggingFace); check the service log",
            }, status_code=503)
        try:
            vector = await embedder.embed(text, is_query)
        except Exception as exc:
            logging.warning(
                "embed: provider failed: %s: %s", type(exc).__name__, exc)
            return JSONResponse(
                {"error": f"embedding failed: {type(exc).__name__}"}, status_code=500)
        return JSONResponse({
            "embedding": vector,
            "model": embedder.name,
            "dim": len(vector),
        })

    async def write(request):
        """POST /write — the shared write gate for direct-writing plugins.

        The TypeScript plugins speak HTTP to Qdrant and used to bypass every
        check. They now send the write intent here; ``MemoryStore.remember``
        runs it through ``nexus.write_gate`` before anything is embedded or
        stored, so every rule of the gate holds on this path too.

        Request:  {"content": "...", "category": "fact", "access_level": "...",
                   "source": "...", "source_type": "chat", "source_url": "",
                   "confidence": 0.9, "scope": "default", "id": "<uuid>",
                   "explicit": false, "rule_proof": "", "via": "plugin"}
                  ``via`` is optional and only honoured as ``"plugin"``: it
                  labels the movement-log line of a plugin's write.
                  ``explicit`` is only true for a deliberate write (the store
                  tool); auto-capture leaves it out. A ``rule`` needs
                  ``rule_proof`` in addition — the token a human generated with
                  ``rule-confirm`` at a terminal; without it the entry is
                  stored as ``fact``.
        Response: 200 with the stored memory, or 422 with
                  {"status": "rejected", "reason": "..."} — nothing written.
                  A supplied ``id`` that names a point of ANOTHER agent answers
                  403 {"error": "not owner"}; the point is not modified.
        """
        # Ein abgewiesener Schreibversuch steht als ``denied`` im
        # Bewegungsprotokoll — Fehlversuche zeigen spaeter, wo etwas
        # systematisch gegen die Wand laeuft. Die 422-Abweisung des Schreibtors
        # protokolliert ``MemoryStore.remember`` selbst (sonst zwei Zeilen).
        # ``via`` benennt den Aufrufer: die TypeScript-Plugins schicken
        # ``"plugin"`` mit, damit ihre Zeilen nicht wie direkte HTTP-Aufrufe
        # aussehen. Alles andere bleibt ``"http"``.
        via = "http"

        def _deny(reason: str, status_code: int, error: str) -> JSONResponse:
            service_log.record(
                "denied", "refused", reason=reason, via=via,
                actor=_request_agent_id(),
            )
            return JSONResponse({"error": error}, status_code=status_code)

        try:
            payload = await request.json()
        except Exception:
            return _deny("no JSON body", 400, "body must be JSON")
        if not isinstance(payload, dict):
            return _deny("body is not an object", 400,
                         "body must be a JSON object")

        # Ein Plugin darf sich als solches benennen; jeder andere Wert bleibt
        # ``http``. So kann kein Aufrufer eine fremde Herkunft vortaeuschen.
        if payload.get("via") == "plugin":
            via = "plugin"

        content = payload.get("content")
        if not isinstance(content, str):
            return _deny("content is not a string", 400,
                         "field 'content' must be a string")
        if len(content) > MAX_EMBED_CHARS:
            return _deny(f"content over {MAX_EMBED_CHARS} characters", 413,
                         f"content is longer than {MAX_EMBED_CHARS} characters")

        memory_id = payload.get("id")
        if memory_id is not None and not isinstance(memory_id, str):
            return _deny("id is not a string", 400,
                         "field 'id' must be a string")

        def _text_field(key: str) -> str:
            value = payload.get(key)
            return value if isinstance(value, str) else ""

        confidence = payload.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            confidence = None

        try:
            store = await asyncio.to_thread(get_store)
            try:
                result = await store.remember(
                    content,
                    access_level=_text_field("access_level") or ACCESS_PRIVATE,
                    category=_text_field("category") or "fact",
                    source=_text_field("source"),
                    source_url=_text_field("source_url"),
                    confidence=float(confidence) if confidence is not None else None,
                    scope=_text_field("scope") or "default",
                    memory_id=memory_id,
                    source_type=_text_field("source_type"),
                    # Ein bewusster Werkzeugaufruf setzt ``explicit``. Eine Regel
                    # entsteht trotzdem nur mit ``rule_proof`` — dem Token, das ein
                    # Mensch am Terminal mit ``rule-confirm`` erzeugt hat.
                    explicit=payload.get("explicit") is True,
                    rule_proof=_text_field("rule_proof"),
                    via=via,
                    actor=_request_agent_id(),
                )
            except MissingAgentIdError as fehler:
                # 422 wie jede andere Abweisung des Schreibtors: der Grund
                # steht im Rumpf, geschrieben wurde nichts.
                return _deny("no agent identity", 422, str(fehler))
        except Exception as exc:
            logging.exception("write endpoint failed")
            service_log.record_error(
                "write", exc, text=content,
                access_level=_text_field("access_level"),
                via=via, actor=_request_agent_id(),
            )
            return JSONResponse(
                {"error": f"write failed: {type(exc).__name__}"},
                status_code=500)

        if result.get("status") == "denied":
            # Fremder Punkt (24.11.2026): 403, der Punkt bleibt unveraendert.
            # Die Protokollzeile hat ``MemoryStore.remember`` schon geschrieben
            # — genau eine, als ``denied``/``refused``, nicht als Schreibvorgang.
            return JSONResponse(
                {"error": result.get("error") or "not owner"},
                status_code=403,
            )
        if result.get("status") == "rejected":
            return JSONResponse(result, status_code=422)
        return JSONResponse(result)

    async def enroll_endpoint(request):
        """POST /enroll — the installation key enrols a plugin.

        Request:  {"harness": "hermes", "label": "optional"}
        Response: {"agent_id": "...", "key": "...", "is_owner": bool,
                   "created": bool}

        Only the installation key may call this: it is the one credential that
        is allowed to ask for an agent key. That key is shown here ONCE and is
        never written to a log. The loopback rule lives in the middleware
        (``ServiceKeyMiddleware``) — anything that mounts this app behind a
        different stack has to enforce "loopback only" for ``/enroll`` itself.
        """
        provided = request.headers.get(service_auth.AUTH_HEADER, "")
        try:
            _agent, is_installation_key = service_auth.verify_key(provided)
        except service_auth.ServiceAuthError:
            return JSONResponse({"error": "invalid service key"}, status_code=401)
        if not is_installation_key:
            # An agent key enrols nothing: it already IS the identity.
            return JSONResponse({"error": "invalid service key"}, status_code=401)

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "body must be a JSON object"},
                                status_code=400)
        harness = payload.get("harness")
        if not isinstance(harness, str) or not harness.strip():
            return JSONResponse(
                {"error": "field 'harness' must be a non-empty string"},
                status_code=400)
        label = payload.get("label")
        try:
            result = await asyncio.to_thread(
                service_auth.enroll, harness.strip(),
                label if isinstance(label, str) else "")
        except ValueError:
            return JSONResponse(
                {"error": "field 'harness' must be a non-empty string"},
                status_code=400)
        return JSONResponse(result)

    async def events(request):
        """POST /events — neutrale Vorfall-Meldung für das nächtliche Lernen.

        Jeder Harness darf hier melden, was bei ihm gescheitert ist. Nexus
        liest dafür keine fremde Sitzungsdatenbank: die Richtung ist umgedreht,
        damit das Gedächtnis ohne Hermes, OpenClaw, Claude Code oder DSH läuft.

        Request:  {"tool": "terminal", "ok": false, "error": "...",
                   "hint": "...", "session": "...", "agent": "...", "ts": 0}
                  oder eine Liste solcher Objekte (höchstens 500).
                  ``agent`` fehlt meist: dann gilt der Schlüssel, mit dem
                  geschrieben wurde.
        Response: 200 {"stored": n, "received": m} — nichts wird bewertet,
                  klassifiziert wird erst beim Lernen.
        """
        from nexus_memory import events as ereignisse

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        eintraege = payload if isinstance(payload, list) else [payload]
        if not eintraege:
            return JSONResponse({"error": "send 1 to 500 events"},
                                status_code=400)
        if len(eintraege) > 500:
            return JSONResponse({"error": "at most 500 events per request"},
                                status_code=413)
        absender = _request_agent_id()
        for eintrag in eintraege:
            if isinstance(eintrag, dict) and not eintrag.get("agent") and absender:
                eintrag["agent"] = absender
        geschrieben = await asyncio.to_thread(ereignisse.write_many, eintraege)
        return JSONResponse({"stored": geschrieben, "received": len(eintraege)})

    return Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/enroll", enroll_endpoint, methods=["POST"]),
            Route("/embed", embed, methods=["POST"]),
            Route("/write", write, methods=["POST"]),
            Route("/events", events, methods=["POST"]),
            # Mount("/") not Mount("/mcp"): a mount at a subpath makes
            # Starlette 307-redirect the exact "/mcp" path to "/mcp/", and
            # real MCP clients POST to "/mcp" without following redirects.
            Mount("/", app=mcp_asgi),
        ],
        lifespan=lifespan,
        middleware=[
            Middleware(
                ServiceKeyMiddleware,
                header=service_auth.AUTH_HEADER,
                allowed_hosts=allowed_hosts,
                allowed_origins=allowed_origins,
            ),
        ],
    )


def _serve_warmup() -> None:
    """Baustein C: eager store init at serve boot (own fuel chain).

    The stdio path initializes the store lazily on the first tool call —
    fine when a harness drives the process. A standalone service must run
    its in-process daemons (consolidation, trust, retrieval-watch) even
    when no agent is online, so ``serve`` initializes eagerly at boot.
    Never raises: a warmup failure must not stop the service from serving
    (it would surface lazily on the first tool call, exactly as today).
    Kill-switch: NEXUS_SERVE_NO_WARMUP=1 (test/ops opt-out).
    """
    if os.environ.get("NEXUS_SERVE_NO_WARMUP", "") == "1":
        return
    try:
        store = get_store()
        consolidator = getattr(store, "_consolidator", None)
        logging.info(
            "Serve warmup: store ready, consolidation %s",
            "active" if consolidator is not None else "disabled",
        )
    except Exception as e:  # noqa: BLE001 - warmup must never block serving
        logging.warning("Serve warmup failed (retrying lazily on first call): %s", e)
    # nexus_events einmalig beim Dienststart sicherstellen (idempotent: GET,
    # PUT nur bei 404, Indizes per PUT). Kein Aufruf pro Request und keiner
    # aus create_event heraus. Ein Fehler bricht den Start nicht ab.
    try:
        from nexus.events import ensure_collection
        ok = ensure_collection()
        logging.info("nexus_events ensure_collection: %s", ok)
    except Exception as e:  # noqa: BLE001 - Events duerfen den Start nicht blockieren
        logging.warning("nexus_events ensure_collection failed: %s", e)


def serve(host: str = "127.0.0.1", port: Optional[int] = None) -> int:
    """Run the MCP server over Streamable HTTP, plus GET /healthz.

    Loopback-only by design: a local house service, not a public endpoint.
    Auth is a separate roadmap item — do not widen `host` here.
    """
    try:
        import uvicorn
    except ImportError:
        print(
            "Serve dependencies not installed (starlette/uvicorn).\n"
            "Install with: pip install uvicorn starlette",
            file=sys.stderr,
        )
        return 1

    if port is None:
        port = _serve_port()

    global _serve_started_at
    _serve_started_at = time.monotonic()

    app = build_serve_app()
    # Baustein C: eager daemons at boot (own fuel chain) — before uvicorn
    # blocks in its event loop. Never raises (see _serve_warmup).
    _serve_warmup()
    # Sammlung und Punktzahl einmal ins Protokoll (16.11.2026): Damit gibt es
    # beim naechsten Mal einen Beleg statt einer Erinnerung. Ausloeser war eine
    # Anzeige, die von 53.6xx auf "535" zu springen schien — in Wahrheit hatte
    # ein Ausgabeschnitt die Zahl gekappt.
    _log_start_state()
    # stderr: stdout stays reserved for protocol output, matching the
    # stdio path's rule (see _check_webui_available).
    print(
        "  Nexus Memory serve\n"
        f"  MCP:    http://{host}:{port}/mcp\n"
        f"  Health: http://{host}:{port}/healthz",
        file=sys.stderr,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def _check_webui_available():
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        # stderr, NOT stdout: in server mode this runs BEFORE the MCP
        # stdio protocol loop starts, and stdout is the MCP transport
        # channel. A plain print() here injects a non-protocol line into
        # the stream and corrupts the client's JSON-RPC framing.
        print("WebUI available: nexus-memory webui", file=sys.stderr)
    except ImportError:
        pass


def cli():
    """Sync CLI entrypoint (for pyproject.toml scripts)."""
    import argparse
    parser = argparse.ArgumentParser(prog="nexus-memory", description="Nexus Memory - Universal Memory Layer for AI Agents")
    parser.add_argument("command", nargs="?", default="server", choices=["server", "serve", "webui"],
                        help="server (default): start MCP server over stdio | serve: same MCP server over Streamable HTTP | webui: start Web UI dashboard (the current dashboard)")

    args = parser.parse_args()

    if args.command == "serve":
        # Additive transport: stdio (the default above) is unchanged.
        return serve()

    if args.command == "webui":
        try:
            import fastapi  # noqa: F401
            import uvicorn
        except ImportError:
            print("Dashboard dependencies not installed (fastapi/uvicorn).")
            print("Install with: pip install fastapi uvicorn")
            return 1

        banner = (
            "\n"
            "  Nexus Memory Dashboard\n"
            "  ---------------------\n"
            "  URL:  http://127.0.0.1:9121\n"
            "  Stop: Ctrl+C\n"
        )
        print(banner)
        dashboard_main = Path(__file__).parent.parent.parent / "dashboard" / "server.py"
        if dashboard_main.exists():
            import runpy
            sys.argv = ["dashboard", "--port", "9121", "--host", "127.0.0.1"]
            runpy.run_path(str(dashboard_main), run_name="__main__")
        else:
            print("Dashboard not found at", dashboard_main)
            print("Use the installed dashboard: python3 dashboard/server.py --port 9121")
            return 1
        return

    # Default: MCP server
    _check_webui_available()
    asyncio.run(main())
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    asyncio.run(main())
