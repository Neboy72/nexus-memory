"""
Nexus Memory Staging — Pending Area + Promote/Deprecate/Rollback.

New facts land in staging (status=pending).  From there they can be:
  - **Promoted** → canonical (live, queryable)
  - **Deprecated** → rejected/outdated (historical)
  - **Rolled back** → reverted to previous canonical

All operations are append-only.  History is never rewritten.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

import requests
from nexus.config import get_collection, is_success

from nexus.lifecycle import (
    FactStatus,
    FactVersion,
    CanonicalView,
    DecisionEvent,
    DECISION_PROMOTE,
    DECISION_DEPRECATE,
    DECISION_ROLLBACK,
)

_logger = logging.getLogger(__name__)

# ── Embedding helper (lightweight, avoids importing src/ package) ──────────
#
# The staging module lives in the ``nexus/`` core package while the full
# ``EmbeddingProvider`` is in ``src/nexus_memory/embeddings.py``.  To avoid a
# cross-package import we implement a minimal embedding function here that
# mirrors the same provider priority: sentence-transformers → Ollama → cloud (when named explicitly).

_EMBED_DIM_CACHE: Optional[int] = None
_EMBED_PROVIDER: Optional[str] = None
_CLOUD_CLIENT: Any = None
_ST_MODEL: Any = None
_OLLAMA_MODEL: Optional[str] = None


def _detect_vector_size() -> int:
    """Auto-detect embedding dimension from available provider.

    Respects user's preferred provider (same logic as EmbeddingProvider):
      1. NEXUS_EMBEDDING_PROVIDER env var
      2. ~/.nexus-memory/config.json or $HERMES_HOME/nexus/config.json
      3. Auto-detect: local (sentence-transformers / Ollama) only; cloud providers must be named explicitly.

    Defaults to 1024 when no provider is available, matching the
    main ``nexus`` collection dimension.
    """
    global _EMBED_DIM_CACHE, _EMBED_PROVIDER, _CLOUD_CLIENT, _ST_MODEL

    if _EMBED_DIM_CACHE is not None:
        return _EMBED_DIM_CACHE

    # 0. Check user preference first (same logic as EmbeddingProvider)
    preferred = _read_preferred_provider()

    # Provider dimension map
    PROVIDER_DIMS = {
        "openai": 1536,
        "google": 768,
        "jina": 1024,
        "ollama": 768,
        "sentence-transformers": 384,
        "sentence_transformers": 384,
    }

    def _dim_for(provider: str) -> int:
        """Resolve the vector dimension for a successfully-init'ed provider.

        Ollama models vary (bge-m3/qwen3-embedding = 1024d, nomic = 768d), so
        the map value is only a fallback — the real dimension is measured with
        a probe embedding. Mirrors src/nexus_memory/embeddings.py:_try_ollama.
        """
        if provider == "ollama":
            probed = _probe_ollama_dim()
            if probed:
                return probed
            _logger.warning(
                "Staging: Ollama dim probe failed — falling back to map value %dd",
                PROVIDER_DIMS[provider],
            )
        return PROVIDER_DIMS[provider]

    if preferred and preferred in PROVIDER_DIMS:
        # Try to init the preferred provider
        if _try_init_provider(preferred):
            _EMBED_DIM_CACHE = _dim_for(preferred)
            _logger.info("Staging embeddings: %s (%dd) [user-selected]", preferred, _EMBED_DIM_CACHE)
            return _EMBED_DIM_CACHE

    # Auto-detect fallback (same priority as EmbeddingProvider)
    for provider in ["openai", "google", "jina", "ollama", "sentence-transformers"]:
        if _try_init_provider(provider):
            _EMBED_DIM_CACHE = _dim_for(provider)
            _logger.info("Staging embeddings: %s (%dd) [auto-detected]", provider, _EMBED_DIM_CACHE)
            return _EMBED_DIM_CACHE

    # No provider found — default to 1024 to match main collection
    _EMBED_PROVIDER = "none"
    _EMBED_DIM_CACHE = 1024
    _logger.warning(
        "No embedding provider detected for staging — using 1024d zero vectors. "
        "Install sentence-transformers or start Ollama for real embeddings."
    )
    return _EMBED_DIM_CACHE


def _read_preferred_provider() -> str:
    """Read preferred embedding provider (mirrors EmbeddingProvider logic)."""
    # 1. Environment variable
    provider = os.environ.get("NEXUS_EMBEDDING_PROVIDER", "")
    if provider:
        return provider.strip().lower()

    # 2. Config files
    for config_path in [
        os.path.join(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")), "nexus", "config.json"),
        os.path.expanduser("~/.nexus-memory/config.json"),
    ]:
        try:
            if os.path.exists(config_path):
                import json as _json
                with open(config_path) as f:
                    cfg = _json.load(f)
                p = cfg.get("embedding_provider", cfg.get("provider", ""))
                if p:
                    return p.strip().lower()
        except Exception:
            pass

    return ""


def _try_init_provider(provider: str) -> bool:
    """Try to initialize a specific embedding provider. Returns True on success."""
    global _EMBED_PROVIDER, _CLOUD_CLIENT, _ST_MODEL, _OLLAMA_MODEL

    if provider == "openai":
        openai_key = os.environ.get("OPENAI_API_KEY", "")
        if openai_key and openai_key.startswith("sk-"):
            try:
                from openai import OpenAI
                _CLOUD_CLIENT = OpenAI(api_key=openai_key)
                _EMBED_PROVIDER = "openai"
                return True
            except Exception:
                pass

    elif provider == "google":
        google_key = os.environ.get("GOOGLE_API_KEY", os.environ.get("GEMINI_API_KEY", ""))
        if google_key and google_key.startswith("AIza"):
            try:
                import google.generativeai as genai
                genai.configure(api_key=google_key)
                _CLOUD_CLIENT = genai
                _EMBED_PROVIDER = "google"
                return True
            except Exception:
                pass

    elif provider == "jina":
        jina_key = os.environ.get("JINA_API_KEY", "")
        if jina_key:
            _EMBED_PROVIDER = "jina"
            return True

    elif provider == "ollama":
        try:
            r = requests.get("http://localhost:11434/api/tags", timeout=2)
            if r.status_code < 400:
                models = [m["name"] for m in r.json().get("models", [])]
                emb_model = next((m for m in models if "embed" in m.lower()), None)
                if emb_model:
                    _EMBED_PROVIDER = "ollama"
                    _OLLAMA_MODEL = emb_model
                    return True
        except Exception:
            pass

    elif provider in ("sentence-transformers", "sentence_transformers"):
        try:
            from sentence_transformers import SentenceTransformer
            _ST_MODEL = SentenceTransformer("all-MiniLM-L6-v2")
            _EMBED_PROVIDER = "sentence-transformers"
            return True
        except Exception:
            pass

    return False


def _probe_ollama_dim() -> Optional[int]:
    """Measure the Ollama embedding dimension with a tiny probe call.

    Mirrors src/nexus_memory/embeddings.py:_probe_ollama_dim (but uses this
    module's own HTTP calls instead of importing that class). Returns None
    when the probe fails so the caller falls back to the map value.
    """
    model = _OLLAMA_MODEL
    if not model:
        return None
    try:
        r = requests.post(
            "http://localhost:11434/api/embed",
            json={"model": model, "input": "dim probe"},
            timeout=30,
        )
        vec = r.json().get("embeddings", [[None]])[0]
        if vec and isinstance(vec[0], (int, float)):
            return len(vec)
        # Legacy fallback: older /api/embeddings endpoint with prompt=
        r2 = requests.post(
            "http://localhost:11434/api/embeddings",
            json={"model": model, "prompt": "dim probe"},
            timeout=30,
        )
        vec2 = r2.json().get("embedding")
        return len(vec2) if vec2 else None
    except Exception:
        return None


def _embed_content(text: str) -> list[float]:
    """Generate a real embedding vector for the given text.

    Uses the detected provider from ``_detect_vector_size()``.  Only a
    deliberately provider-less config (``_EMBED_PROVIDER == 'none'``) still
    returns zero vectors; any real provider failure raises.
    """
    dim = _detect_vector_size()

    if _EMBED_PROVIDER == "none":
        return [0.0] * dim

    try:
        if _EMBED_PROVIDER == "openai":
            result = _CLOUD_CLIENT.embeddings.create(model="text-embedding-3-small", input=[text])
            return result.data[0].embedding
        elif _EMBED_PROVIDER == "google":
            result = _CLOUD_CLIENT.embed_content(model="text-embedding-004", content=text)
            return result["embedding"]
        elif _EMBED_PROVIDER == "jina":
            jina_key = os.environ.get("JINA_API_KEY", "")
            from nexus_memory.safe_http import requests_post as _safe_post
            r = _safe_post(
                "https://api.jina.ai/v1/embeddings",
                json={"model": "jina-embeddings-v3", "input": [text]},
                headers={"Authorization": f"Bearer {jina_key}"},
                timeout=30,
            )
            r.raise_for_status()  # Nr 269: don't index error bodies as embeddings
            return r.json()["data"][0]["embedding"]
        elif _EMBED_PROVIDER == "ollama":
            r = requests.post(
                "http://localhost:11434/api/embeddings",
                json={"model": _OLLAMA_MODEL or "nomic-embed-text", "prompt": text},
                timeout=30,
            )
            r.raise_for_status()  # Nr 269: don't index error bodies as embeddings
            return r.json()["embedding"]
        elif _EMBED_PROVIDER == "sentence-transformers":
            vector = _ST_MODEL.encode(text)
            return vector.tolist()
    except Exception as exc:
        # Nr 269: a zero vector is silent, permanent data corruption (unretrievable
        # under Cosine but still "canonical"). Fail the write loudly instead.
        _logger.error("Embedding failed (%s): %s — failing the write", _EMBED_PROVIDER, exc)
        raise

# ── Collection Layout (v1.8.0+) ────────────────────────────────────────────
#
# We use TWO Qdrant collections:
#
#   nexus          — All versions (append-only, full history)
#   nexus-canonical — Canonical-only view (fast queries)
#
# Every write goes to nexus.  Canonical promotions are ALSO written
# to nexus-canonical for fast lookups.
#
# The canonical view is rebuilt from nexus on DriftDetector runs.
#
# Collection: nexus (v1.8+, consolidated)
#   payload schema:
#     fact_id: str           # UUID, stable across versions
#     version_id: str        # UUID, unique per revision
#     content: dict           # Payload (text + metadata)
#     content_hash: str       # SHA-256 of content
#     status: str             # pending | canonical | deprecated | rolled_back
#     supersedes: Optional[str]  # version_id
#     decision_event: Optional[dict]
#     ttl: Optional[int]
#     created_at: str
#     updated_at: str


# ── Lazy collection resolution ──────────────────────────────────────────────
# Module-level constants would crash at import time if no default collection is
# configured (DEFAULT_COLLECTION = None). Instead we resolve lazily on first use.
_COLLECTION_ALL_CACHE: Optional[str] = None
_COLLECTION_CANONICAL_CACHE: Optional[str] = None


def _collection_all() -> str:
    global _COLLECTION_ALL_CACHE
    if _COLLECTION_ALL_CACHE is None:
        _COLLECTION_ALL_CACHE = get_collection()
    return _COLLECTION_ALL_CACHE


def _collection_canonical() -> str:
    global _COLLECTION_CANONICAL_CACHE
    if _COLLECTION_CANONICAL_CACHE is None:
        _COLLECTION_CANONICAL_CACHE = _collection_all() + "-canonical"
    return _COLLECTION_CANONICAL_CACHE


# ── Collection Bootstrap (lazy, called on first write) ─────────────────────
_collections_ensured: bool = False


def ensure_collections(
    host: str = "localhost",
    port: int = 6333,
    vector_size: Optional[int] = None,
    distance: str = "Cosine",
) -> dict[str, bool]:
    """Ensure required Qdrant collections exist.

    Creates them if missing.  Safe to call repeatedly
    (idempotent — Qdrant returns 200 if already there).

    Must be called at least once before promote() or any
    canonical-collection write.  Auto-called on first create_pending()
    and promote() via ``_auto_ensure_collections()``.

    When ``vector_size`` is None (default), auto-detects from the
    available embedding provider (1536 for OpenAI, 768 for Google/Ollama,
    384 for sentence-transformers).  Defaults to 1024 when no provider is detected.
    """
    if vector_size is None:
        vector_size = _detect_vector_size()

    results: dict[str, bool] = {}
    for name in (_collection_all(), _collection_canonical()):
        # Check if already exists
        url = f"{_qdrant_url(host, port, name)}"
        try:
            r = requests.get(url, timeout=10)
            if is_success(r.status_code):
                # Nr 272: an existing collection must be dimension-compatible
                try:
                    cfg = r.json().get("result", {}).get("config", {}).get("params", {}).get("vectors", {})
                    existing_size = cfg.get("size") if isinstance(cfg, dict) else None
                except Exception:
                    existing_size = None
                if existing_size and existing_size != vector_size:
                    _logger.error(
                        "Collection %s exists with %dD vectors but embeddings are %dD — refusing",
                        name, existing_size, vector_size,
                    )
                    results[name] = False
                    continue
                results[name] = True
                continue
        except requests.RequestException:
            pass

        # Create collection with correct dimension
        create_url = f"http://{host}:{port}/collections/{name}"
        create_data: dict[str, Any] = {
            "vectors": {
                "size": vector_size,
                "distance": distance,
            }
        }
        try:
            r = requests.put(create_url, json=create_data, timeout=30)
            if r.status_code in (200, 201):
                _logger.info("Created Qdrant collection: %s (%dD, %s)", name, vector_size, distance)
                results[name] = True
            else:
                _logger.error(
                    "Failed to create collection %s: %d %s",
                    name, r.status_code, r.text,
                )
                results[name] = False
        except requests.RequestException as exc:
            _logger.error("Failed to create collection %s: %s", name, exc)
            results[name] = False

    return results


def _auto_ensure_collections(
    host: str = "localhost",
    port: int = 6333,
) -> None:
    """Lazy one-shot collection bootstrap.

    Called automatically on first create_pending() / promote().
    Subsequent calls are no-ops.
    """
    global _collections_ensured
    if _collections_ensured:
        return
    results = ensure_collections(host, port)
    if not all(results.values()):
        missing = [k for k, v in results.items() if not v]
        raise RuntimeError(
            f"Failed to ensure Qdrant collections: {missing}. "
            f"Check Qdrant is running on {host}:{port}."
        )
    _collections_ensured = True


def _qdrant_url(host: str, port: int, collection: str) -> str:
    return f"http://{host}:{port}/collections/{collection}"


def _log_staging_write(version: FactVersion, target_id: str) -> None:
    """Eine Protokollzeile je geschriebenem Punkt (Nachtrag 15.11.2026).

    Staging legte Punkte in zwei Sammlungen an (Verlauf und Kanonik) und
    hinterliess in keiner eine Spur. ``reason`` nennt den Status
    (``pending``/``canonical`` …) und damit den Weg, der geschrieben hat;
    Inhalt und Stufe stehen NICHT drin — das Thema bleibt leer, weil ein
    Staging-Payload in aller Regel keine Zugriffsstufe traegt. Fail-open:
    ``record`` schluckt jeden Fehler, der Vorgang laeuft weiter.
    """
    content = version.content.get("content", "") if isinstance(version.content, dict) else str(version.content)
    category = version.content.get("category") if isinstance(version.content, dict) else None
    from nexus_memory import service_log
    service_log.record(
        "write", "ok", text=content, target_id=target_id,
        category=category if isinstance(category, str) else None,
        reason=version.status,
        after_hash=service_log.content_hash(content), via="staging",
        actor=service_log.SYSTEM_ACTORS["staging"],
    )


def _upsert_point(
    version: FactVersion,
    host: str = "localhost",
    port: int = 6333,
) -> str:
    """Write a FactVersion to the append-only collection (nexus).

    Returns the version_id.
    """
    url = f"{_qdrant_url(host, port, _collection_all())}/points?wait=true"
    payload = version.to_dict()
    # Generate real embedding from the content text field
    content_text = version.content.get("content", "") if isinstance(version.content, dict) else str(version.content)
    vector = _embed_content(content_text)
    data = {
        "points": [{
            "id": version.version_id,
            "vector": vector,
            "payload": payload,
        }]
    }
    r = requests.put(url, json=data, timeout=10)
    r.raise_for_status()
    _log_staging_write(version, version.version_id)
    return version.version_id


def _write_canonical(
    version: FactVersion,
    host: str = "localhost",
    port: int = 6333,
) -> None:
    """Write/overwrite a canonical version in the fast-lookup collection.

    This is a point UPSERT — if the fact_id already exists in the
    canonical collection, it gets overwritten with the new canonical
    version.  This is the ONLY mutable operation in the entire system.
    """
    url = f"{_qdrant_url(host, port, _collection_canonical())}/points?wait=true"
    payload = version.to_dict()
    # Generate real embedding from the content text field
    content_text = version.content.get("content", "") if isinstance(version.content, dict) else str(version.content)
    vector = _embed_content(content_text)
    data = {
        "points": [{
            "id": version.fact_id,
            "vector": vector,
            "payload": payload,
        }]
    }
    r = requests.put(url, json=data, timeout=10)
    r.raise_for_status()
    _log_staging_write(version, version.fact_id)


def _remove_from_canonical(
    fact_id: str,
    host: str = "localhost",
    port: int = 6333,
) -> None:
    """Remove a fact from the canonical collection (during deprecate/rollback)."""
    url = f"{_qdrant_url(host, port, _collection_canonical())}/points/delete"
    data = {
        "filter": {
            "must": [{"key": "fact_id", "match": {"value": fact_id}}]
        }
    }
    r = requests.post(url, json=data, timeout=10)
    r.raise_for_status()


# ── Public API ─────────────────────────────────────────────────────────────


def create_pending(
    content: dict[str, Any],
    fact_id: Optional[str] = None,
    supersedes: Optional[str] = None,
    ttl: Optional[int] = None,
    host: str = "localhost",
    port: int = 6333,
) -> FactVersion:
    """Create a new pending fact in staging.

    The fact is NOT queryable until promoted.  Use ``promote()``
    to move it to canonical.

    Args:
        content: The payload — must contain at least ``content`` key
            (the text) and may include ``category``, ``metadata``, etc.
        fact_id: Stable identity for this fact.  If omitted, auto-generated.
        supersedes: version_id this new version replaces (if any).
        ttl: Time-to-live in days (only relevant after promote).
        host: Qdrant host.
        port: Qdrant port.

    Returns:
        The created FactVersion (with pending status).
    """
    # Auto-ensure collections exist (lazy one-shot)
    _auto_ensure_collections(host, port)

    version = FactVersion.new_pending(
        content=content,
        fact_id=fact_id,
        supersedes=supersedes,
        ttl=ttl,
    )
    version_id = _upsert_point(version, host, port)
    _logger.info("Created pending fact %s (version %s)", version.fact_id, version_id)
    return version


def promote(
    pending: FactVersion,
    reason: str = "Verified and promoted to canonical",
    triggered_by: str = "manual",
    host: str = "localhost",
    port: int = 6333,
) -> FactVersion:
    """Promote a pending fact to canonical (live, queryable).

    Also writes to the canonical-fast-lookup collection.
    The pending version stays in nexus as-is (append-only).

    Args:
        pending: The PENDING FactVersion to promote.
        reason: Why this promotion happened.
        triggered_by: Source of the decision (manual | drift_detector).
        host: Qdrant host.
        port: Qdrant port.

    Returns:
        The new canonical FactVersion.
    """
    # Auto-ensure collections exist (lazy one-shot)
    _auto_ensure_collections(host, port)

    # Fetch current canonical for this fact_id to set supersedes chain
    current_canonical = _get_current_canonical(pending.fact_id, host, port)

    # ── Concurrency Guard ──────────────────────────────────────────────────
    # If pending was built as an UPDATE (has supersedes), verify the
    # canonical hasn't changed since staging.  If it's a NEW fact, verify
    # no canonical exists yet.  This prevents lost-update / fork scenarios.
    if pending.supersedes:
        # This is an update to an existing fact
        if current_canonical is None:
            raise ValueError(
                f"Cannot promote update for fact {pending.fact_id}: "
                f"pending supersedes {pending.supersedes} but no canonical exists"
            )
        if pending.supersedes != current_canonical.version_id:
            raise ValueError(
                f"Concurrency conflict promoting fact {pending.fact_id}: "
                f"pending was built against canonical {pending.supersedes}, "
                f"but current canonical is {current_canonical.version_id}. "
                f"Rebase the pending version on the current canonical and retry."
            )
    else:
        # This is a new fact
        if current_canonical is not None:
            raise ValueError(
                f"Concurrency conflict promoting fact {pending.fact_id}: "
                f"a canonical version already exists ({current_canonical.version_id}). "
                f"Create the pending as an update with supersedes instead."
            )

    canonical = FactVersion.promote(
        pending_version=pending,
        reason=reason,
        triggered_by=triggered_by,
        supersedes=current_canonical.version_id if current_canonical else pending.version_id,
    )

    # Write to both collections
    _upsert_point(canonical, host, port)
    _write_canonical(canonical, host, port)

    _logger.info(
        "Promoted fact %s: %s → canonical (version %s)",
        pending.fact_id, pending.version_id, canonical.version_id,
    )
    return canonical


def deprecate(
    fact_id: str,
    reason: str = "Fact is no longer accurate",
    triggered_by: str = "manual",
    host: str = "localhost",
    port: int = 6333,
) -> Optional[FactVersion]:
    """Deprecate the current canonical version of a fact.

    The deprecated version stays in the full-history collection.
    It is removed from the canonical-fast-lookup collection.
    A new DEPRECATED version is appended to nexus.

    Args:
        fact_id: The fact to deprecate.
        reason: Why this fact is deprecated.
        triggered_by: Source of the decision.
        host: Qdrant host.
        port: Qdrant port.

    Returns:
        The new deprecated FactVersion, or None if fact not found/not canonical.
    """
    current = _get_current_canonical(fact_id, host, port)
    if current is None:
        _logger.warning("Cannot deprecate fact %s: not found or not canonical", fact_id)
        return None

    deprecated_version = FactVersion.deprecate(
        previous_version=current,
        reason=reason,
        triggered_by=triggered_by,
    )

    _upsert_point(deprecated_version, host, port)
    _remove_from_canonical(fact_id, host, port)

    _logger.info("Deprecated fact %s: %s → deprecated", fact_id, current.version_id)
    return deprecated_version


def rollback(
    fact_id: str,
    reason: str = "Rolled back due to erroneous content",
    triggered_by: str = "manual",
    host: str = "localhost",
    port: int = 6333,
) -> Optional[tuple[FactVersion, FactVersion]]:
    """Rollback a fact to its previous canonical version.

    Creates a rolled_back version for the bad fact and promotes the
    previous version back to canonical.

    Args:
        fact_id: The fact to rollback.
        reason: Why the rollback happened.
        triggered_by: Source of the decision.
        host: Qdrant host.
        port: Qdrant port.

    Returns:
        (rolled_back_version, restored_canonical_version) tuple,
        or None if rollback is not possible.
    """
    # Get current canonical (the "bad" version)
    bad_version = _get_current_canonical(fact_id, host, port)
    if bad_version is None:
        _logger.warning("Cannot rollback fact %s: not canonical", fact_id)
        return None

    # Get the previous canonical by following supersedes chain
    previous_version = _get_version(
        bad_version.supersedes, host, port
    ) if bad_version.supersedes else None

    if previous_version is None:
        _logger.warning(
            "Cannot rollback fact %s: no previous version (supersedes=%s)",
            fact_id, bad_version.supersedes,
        )
        return None

    # Find the last canonical version from the chain
    try:
        restore_target = _find_last_canonical(previous_version, host, port)
    except ValueError as exc:
        raise ValueError(f"Rollback aborted: {exc}") from exc

    rolled_back, restored = FactVersion.rollback(
        bad_version=bad_version,
        restore_version=restore_target,
        reason=reason,
        triggered_by=triggered_by,
    )

    # Write all three: rolled_back marker, restored canonical (both collections)
    _upsert_point(rolled_back, host, port)
    _upsert_point(restored, host, port)
    _write_canonical(restored, host, port)

    _logger.info(
        "Rolled back fact %s: %s → rolled_back, restored to version %s",
        fact_id, bad_version.version_id, restored.version_id,
    )
    return rolled_back, restored


# ── Query Helpers ──────────────────────────────────────────────────────────


def _get_current_canonical(
    fact_id: str,
    host: str = "localhost",
    port: int = 6333,
) -> Optional[FactVersion]:
    """Get the latest CANONICAL version of a fact from the fast-lookup collection."""
    url = f"{_qdrant_url(host, port, _collection_canonical())}/points/{fact_id}"
    try:
        r = requests.get(url, timeout=10)
    except requests.RequestException as exc:
        # Nr 271: a transport error is NOT "no canonical exists" — fail loudly
        raise RuntimeError(
            f"Qdrant unreachable while reading canonical fact {fact_id}: {exc}"
        ) from exc
    if r.status_code == 404:
        return None
    if not is_success(r.status_code):
        # W27: any other non-2xx (e.g. transient 5xx) is NOT "no canonical
        # exists" — fail loudly so promote()'s fork guard stays honest.
        raise RuntimeError(
            f"Qdrant returned HTTP {r.status_code} while reading canonical "
            f"fact {fact_id} — cannot decide promote safety"
        )
    result = r.json().get("result")
    if result:
        payload = result.get("payload", {})
        if payload.get("status") == FactStatus.CANONICAL.value:
            return FactVersion.from_dict(payload)
    return None


def _get_version(
    version_id: str,
    host: str = "localhost",
    port: int = 6333,
) -> Optional[FactVersion]:
    """Get a specific version by ID from the full-history collection.

    W30-9: transport/HTTP failures are NOT "version does not exist" — same
    fail-loud contract as ``_get_current_canonical`` (W27). A swallowed outage
    made ``rollback()`` abort with "no previous version" instead of reporting
    the Qdrant failure.
    """
    url = f"{_qdrant_url(host, port, _collection_all())}/points/{version_id}"
    try:
        r = requests.get(url, timeout=10)
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Qdrant unreachable while reading version {version_id}: {exc}"
        ) from exc
    if r.status_code == 404:
        return None  # regular: this version id does not exist
    if not is_success(r.status_code):
        raise RuntimeError(
            f"Qdrant returned HTTP {r.status_code} while reading version {version_id}"
        )
    result = r.json().get("result")
    if result:
        payload = result.get("payload", {})
        return FactVersion.from_dict(payload)
    return None


def _find_last_canonical(
    start: FactVersion,
    host: str = "localhost",
    port: int = 6333,
) -> FactVersion:
    """Walk the supersedes chain backwards to find the last CANONICAL version."""
    current = start
    max_depth = 50
    depth = 0
    while current.status != FactStatus.CANONICAL.value and current.supersedes and depth < max_depth:
        next_version = _get_version(current.supersedes, host, port)
        if next_version is None:
            break
        current = next_version
        depth += 1
    if current.status != FactStatus.CANONICAL.value:
        # W27: the chain ended on a never-reviewed version (e.g. the
        # PENDING staging draft) — returning it would let rollback()
        # promote an unreviewed draft into nexus-canonical.
        raise ValueError(
            f"No canonical version found in supersedes chain of "
            f"{start.version_id} (stopped at {current.version_id}, "
            f"status={current.status})"
        )
    return current


# ── Pending / Staging Queries ──────────────────────────────────────────────


def _get_canonical_supersedes_set(
    host: str = "localhost",
    port: int = 6333,
) -> set[str]:
    """Build a set of version_ids that are superseded by a canonical version.

    Any pending whose version_id appears in this set has already been
    promoted and should be excluded from pending-review queries.
    """
    url = f"{_qdrant_url(host, port, _collection_all())}/points/scroll"
    superseded: set[str] = set()
    offset = None
    try:
        while True:
            payload = {
                "limit": 1000,
                "with_payload": True,
                "filter": {
                    "must": [{"key": "status", "match": {"value": FactStatus.CANONICAL.value}}]
                },
            }
            if offset:
                payload["offset"] = offset
            r = requests.post(url, json=payload, timeout=30)
            r.raise_for_status()
            result = r.json().get("result", {})
            points = result.get("points", [])
            for p in points:
                pl = p.get("payload", {})
                # NEW-promotions record the staging draft in ``supersedes``;
                # UPDATE-promotions point ``supersedes`` at the previous canonical
                # and record the draft in ``promoted_from``. Union both so
                # list_pending() drops already-promoted drafts in either case.
                supersedes = pl.get("supersedes")
                if supersedes:
                    superseded.add(supersedes)
                promoted_from = pl.get("promoted_from")
                if promoted_from:
                    superseded.add(promoted_from)
            offset = result.get("next_page_offset")
            if offset is None:
                break
    except Exception as exc:
        # Nr 270: fail closed — an empty set would resurface promoted drafts
        _logger.error("Failed to build canonical supersedes set: %s", exc)
        raise
    return superseded


def list_pending(
    host: str = "localhost",
    port: int = 6333,
    limit: int = 50,
) -> list[FactVersion]:
    """List all pending facts awaiting review.

    Returns only the LATEST pending version per fact_id.
    Already-promoted pending entries (those whose version_id is
    superseded by a canonical version) are excluded.

    Update-drafts (pending versions WITH a supersedes field) ARE
    included — they represent replacement candidates that need review.
    """
    url = f"{_qdrant_url(host, port, _collection_all())}/points/scroll"
    payload = {
        "limit": limit * 3,  # Fetch extra for dedup
        "with_payload": True,
        "filter": {
            "must": [{"key": "status", "match": {"value": FactStatus.PENDING.value}}]
        },
    }
    r = requests.post(url, json=payload, timeout=10)
    results = r.json().get("result", {}).get("points", [])

    # Get the set of version_ids that have been superseded by a canonical
    already_promoted = _get_canonical_supersedes_set(host, port)

    # Dedup: keep only the LATEST pending version per fact_id
    latest_pending: dict[str, FactVersion] = {}
    for p in results:
        pl = p.get("payload", {})
        fid = pl.get("fact_id", "")
        ver_id = pl.get("version_id", "")
        if not fid or not ver_id:
            continue

        # Skip if this pending has ALREADY been promoted (canonical points to it)
        if ver_id in already_promoted:
            continue

        version = FactVersion.from_dict(pl)
        existing = latest_pending.get(fid)
        if existing is None or version.created_at > existing.created_at:
            latest_pending[fid] = version

    return list(latest_pending.values())


def list_deprecated(
    host: str = "localhost",
    port: int = 6333,
    limit: int = 50,
) -> list[FactVersion]:
    """List all deprecated facts."""
    url = f"{_qdrant_url(host, port, _collection_all())}/points/scroll"
    payload = {
        "limit": limit,
        "with_payload": True,
        "filter": {
            "must": [{"key": "status", "match": {"value": FactStatus.DEPRECATED.value}}]
        },
    }
    r = requests.post(url, json=payload, timeout=10)
    results = r.json().get("result", {}).get("points", [])
    return [FactVersion.from_dict(p["payload"]) for p in results]


def get_fact_history(
    fact_id: str,
    host: str = "localhost",
    port: int = 6333,
    limit: int = 20,
) -> list[FactVersion]:
    """Get all versions of a fact, ordered by recency (newest first)."""
    url = f"{_qdrant_url(host, port, _collection_all())}/points/scroll"
    payload = {
        "limit": limit,
        "with_payload": True,
        "filter": {
            "must": [{"key": "fact_id", "match": {"value": fact_id}}]
        },
    }
    r = requests.post(url, json=payload, timeout=10)
    results = r.json().get("result", {}).get("points", [])
    versions = [FactVersion.from_dict(p["payload"]) for p in results]
    versions.sort(key=lambda v: v.updated_at, reverse=True)
    return versions
