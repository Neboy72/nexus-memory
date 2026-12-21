#!/usr/bin/env python3
"""consolidation.py — in-process ingestion consolidation for Nexus Memory.

Moves the heavy work from RETRIEVAL time to INGESTION time (an internal benchmark
findings 2026-09-05, LongMemEval phase-1/2): raw turn dumps ("User: ...\n
Assistant: ...", category=session) get distilled into atomic, self-contained
facts with resolved references (pronouns -> names, relative times -> absolute
dates), and contradictions are resolved at write time via the established
supersede pattern (lifecycle_status='deprecated', NEVER delete).

Runs as an in-process daemon thread inside the MCP server
(HealthAuditor/TrustService pattern, harness-independent: no external cron,
works after plain `pip install` on any host).

Design rules (agreed with the maintainer 2026-09-05):
  - Kill-switch: NEXUS_CONSOLIDATION=0 disables the daemon (default ON).
  - Every per-memory exception is logged and skipped; the daemon never dies.
  - No deletes, EVER — superseded facts stay in Qdrant with lifecycle fields
    (audit trail preserved, recall skips them via existing filters).
  - LLM access is optional: if Ollama is unreachable the per-point work is
    skipped and retried on the next tick (fail-safe, no crash loop).
"""
import json
import logging
import os
import re
import threading
import time
import uuid
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("nexus.consolidation")

# Nr 285: floor at 60s — 0/negative would tight-loop the daemon
CONSOLIDATION_INTERVAL_SECONDS = max(60, int(os.environ.get("NEXUS_CONSOLIDATION_INTERVAL", 3600)))
CONSOLIDATION_START_DELAY_SECONDS = int(os.environ.get("NEXUS_CONSOLIDATION_START_DELAY", 120))
CONSOLIDATION_BATCH = int(os.environ.get("NEXUS_CONSOLIDATION_BATCH", 10))
CONSOLIDATION_ENABLED = os.environ.get("NEXUS_CONSOLIDATION", "1") == "1"
OLLAMA_BASE = os.environ.get("NEXUS_OLLAMA_BASE", "http://127.0.0.1:11434")
_CONFLICT_SIM_THRESHOLD = float(os.environ.get("NEXUS_CONSOLIDATION_SIM", "0.75"))
# Consolidation resolves RELATIVE time expressions ("yesterday", "next
# week") against the date the SOURCE SESSION was created — not the date
# of the consolidation run. A session dumped 2026-08-10 saying "I
# switched to the Mac Mini yesterday" means 2026-08-09; resolving
# against the run date (2026-09-06) would bake a wrong date into a
# permanent fact. Derived from the source point's created_at
# (fallback: today when missing/unparseable).
_CONSOLIDATED_BY = "consolidation-v1"
_MAX_CONV_CHARS = 8000

# ── Auto-Scope folder creation (the maintainer's GO 07.09., Startlücken-Fix) ──────
# When a distilled fact-cluster forms a CLEAR new topic that fits NO
# existing scope, the distill-LLM may found a new folder itself. The
# ride-along fuel chain provides the LLM for every user type (Ollama =
# free). Guards: min cluster size, strict name format, daily cap,
# fail-open to 'default' on ANY error.
_SCOPE_CREATE_MIN_FACTS = int(os.environ.get("NEXUS_SCOPE_AUTO_CREATE_MIN", "3"))
_SCOPE_CREATE_MAX_PER_DAY = int(os.environ.get("NEXUS_SCOPE_AUTO_CREATE_MAX", "2"))
_SCOPE_CREATE_ENABLED = os.environ.get("NEXUS_SCOPE_AUTO_CREATE", "1") == "1"
_SCOPE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

SCOPE_FOUND_PROMPT = """You organize an AI agent's long-term memory into named topic folders (scopes).

Existing folders: {existing}
This batch of {n} facts was just distilled from a conversation. NONE of them clearly fits an existing folder.

Facts:
{facts}

Question: Do these facts form ONE clear, coherent new topic that deserves its own folder?

Rules:
- Only if the facts share ONE clear subject (e.g. all about a specific project, hobby, or system).
- Name: lowercase letters/digits/hyphens only, max 40 chars, descriptive (e.g. "voice-pipeline").
- If the facts are unrelated to each other or too thin for a folder: refuse.

Return ONLY one of:
{{"scope": "folder-name"}}   — a clear new topic deserves its own folder
{{"scope": null}}            — no clear topic, refuse"""


def _source_date(payload: Any) -> str:
    """Date of the source point (YYYY-MM-DD) for relative-time resolution.

    Reads created_at from the source payload (ISO-ish or unix seconds/
    milliseconds); falls back to the current date when missing, empty
    or unparseable — never raises, never returns an empty string.
    """
    if not isinstance(payload, dict):
        return time.strftime("%Y-%m-%d")
    raw = payload.get("created_at")
    if isinstance(raw, (int, float)) and raw > 0:
        try:
            return time.strftime("%Y-%m-%d", time.gmtime(float(raw)))
        except Exception:
            pass
    txt = str(raw or "").strip()
    if txt:
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", txt)
        if m:
            try:
                return time.strftime(
                    "%Y-%m-%d", time.struct_time(
                        (int(m.group(1)), int(m.group(2)), int(m.group(3)),
                         0, 0, 0, 0, 1, 0)))
            except Exception:
                pass
    return time.strftime("%Y-%m-%d")


class _SkipPointError(Exception):
    """Raised when a point must be excluded from consolidation entirely."""


class _DuplicateFactError(Exception):
    """Raised when a distilled fact's fixed ID already exists in the collection."""


def _consolidation_fact_key(text: str) -> str:
    """Stable key for a distilled fact's ID.

    Same normalization as ``_fact_dedup_text`` in the Hermes plugin: backticks
    removed, whitespace collapsed, lowercase, edge punctuation stripped. Two
    runs distilling the same fact must hit the same point.
    """
    klar = text or ""
    for zeichen in ("`",):
        klar = klar.replace(zeichen, "")
    klar = " ".join(klar.split()).strip().lower()
    klar = klar.strip(" .,;:!?\"'")
    return "nexus-consolidation:" + klar

# Valid access levels + which candidate levels a fact may conflict with.
# Conflict resolution must not cross visibility domains: a public fact
# must never suppress/supersede a private memory (and vice versa).
_ACCESS_LEVELS = ("public", "trusted", "private")
_ACCESS_CONFLICT_SCOPE = {
    "public": frozenset({"public"}),
    "trusted": frozenset({"trusted", "public"}),
    "private": frozenset({"private"}),
}

DISTILL_PROMPT = """Extract atomic, self-contained facts from this AI agent conversation turn. Return JSON only.

Rules:
- 0-10 facts. Each fact must be understandable WITHOUT the conversation.
- Resolve pronouns to names/context and relative times ("yesterday", "next week") to the absolute date given below.
- Skip greetings, task progress, tool output, chit-chat.
- Each fact under 250 chars. Language: same as the conversation.
- Only facts worth remembering weeks from now.

Memory-worthiness filter (Fable-calibration, 2026-09-13) - reject candidates that fail ANY of these:
- STATED RULE: only what the USER actually said counts as a durable fact
  about them. Assistant conclusions and research findings about the user
  are not durable user facts. (Assistant statements about SYSTEMS,
  services and technical setups are fine.)
- HORIZON RULE: task state that will be DONE within a conversation or
  two ("give me the video when ready", "I will test tomorrow") fails
  the horizon test - store only the stable remainder.

Retention-priority hint: when you must choose between candidate facts,
rank USER-stated rules, corrections and repeated requests ABOVE one-off
research findings and assistant-derived context. Never drop a user rule
in favor of a research detail.

Today's date (resolve relative times against this): {date}

Conversation:
{conv}

Return ONLY: {{"facts": ["fact 1", "fact 2", ...]}}
If nothing durable: return {{"facts": []}}"""

CLASSIFY_PROMPT = """Two memory records about the same topic. Classify their relationship. Return JSON only.

Existing memory: "{old}"
New fact:        "{new}"

Return ONLY one of:
{{"verdict": "duplicate"}}      — same information, no conflict
{{"verdict": "supersede"}}     — new fact contradicts/updates the old one
{{"verdict": "unrelated"}}     — similar wording but about different things
"""


# No built-in model name lives in this module. The daemon calls the model the
# user configured; with nothing configured it stays idle rather than calling a
# model the user does not have (same failure family as the reranker default,
# 24.10.2026).
_NO_MODEL_LOGGED = False


def _own_consolidation_model() -> str:
    """Modell aus der eigenen Konfiguration — Nexus Memory steht fuer sich.

    ``NEXUS_CONFIG`` oder ``~/.nexus-memory/config.json``; akzeptiert
    ``consolidation_model`` flach oder ``consolidation.model``. Fehlt die
    Datei oder ist sie kaputt, gibt es hier nichts — der Aufrufer faellt auf
    die weiteren Quellen zurueck. Nie werfen, nie still abschalten.
    """
    try:
        explicit = (os.environ.get("NEXUS_CONFIG") or "").strip()
        path = os.path.expanduser(explicit) if explicit else os.path.expanduser(
            os.path.join("~", ".nexus-memory", "config.json"))
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            return ""
        flat = cfg.get("consolidation_model")
        if isinstance(flat, str) and flat.strip():
            return flat.strip()
        block = cfg.get("consolidation")
        if isinstance(block, dict):
            name = block.get("model")
            if isinstance(name, str) and name.strip():
                return name.strip()
    except Exception as exc:
        log.debug("consolidation: own config unreadable: %s", type(exc).__name__)
    return ""


def _no_model_configured() -> None:
    """Warn exactly once per process that no consolidation model is set."""
    global _NO_MODEL_LOGGED
    if not _NO_MODEL_LOGGED:
        log.warning(
            "consolidation: no model configured (NEXUS_CONSOLIDATION_MODEL, "
            "~/.nexus-memory/config.json, nexus-memory.consolidation_model or "
            "model.default in ~/.hermes/config.yaml) - consolidation stays idle")
        _NO_MODEL_LOGGED = True


def resolve_consolidation_model(config_path: Optional[str] = None) -> str:
    """Model name the consolidation run may call, resolved at CALL time.

    Priority:
    1. ``NEXUS_CONSOLIDATION_MODEL`` (unchanged).
    2. Eigene Konfiguration ``~/.nexus-memory/config.json`` (``NEXUS_CONFIG``):
       ``consolidation_model`` oder ``consolidation.model``.
    3. ``~/.hermes/config.yaml`` (or *config_path*) — eine moegliche weitere
       Quelle, nie Voraussetzung: ``nexus-memory.consolidation_model``, dann
       ``model.default``.

    Returns "" when nothing is configured — there is deliberately no built-in
    fallback model. The caller must then skip the run instead of calling a
    model the user does not have. Never raises: an unreadable or broken config
    counts as "not configured".
    """
    env_model = (os.environ.get("NEXUS_CONSOLIDATION_MODEL") or "").strip()
    if env_model:
        return env_model

    own = _own_consolidation_model()
    if own:
        return own

    path = config_path or os.path.expanduser(
        os.path.join("~", ".hermes", "config.yaml"))
    try:
        import yaml
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
        if not isinstance(cfg, dict):
            return ""
        block = cfg.get("nexus-memory") or {}
        if isinstance(block, dict):
            name = block.get("consolidation_model")
            if isinstance(name, str) and name.strip():
                return name.strip()
        model_cfg = cfg.get("model") or {}
        if isinstance(model_cfg, dict):
            name = model_cfg.get("default")
            if isinstance(name, str) and name.strip():
                return name.strip()
    except Exception as exc:
        log.debug("consolidation: model config %s unreadable: %s", path, exc)
    return ""


def _ollama_generate(prompt: str, timeout: int = 120) -> str:
    """POST /api/generate, stream=False. Raises on failure (caller catches).

    Raises BEFORE any HTTP call when no model is configured: an empty model
    name must never reach the station."""
    model = resolve_consolidation_model()
    if not model:
        _no_model_configured()
        raise RuntimeError("no consolidation model configured")
    body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                       "options": {"temperature": 0.1}}).encode()
    req = urllib.request.Request(OLLAMA_BASE + "/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read()).get("response", "")


def get_default_fuel(timeout: Optional[int] = None):
    """Shared default fuel dispatcher — consolidation daemon AND query_rewrite
    (v0.19.0) resolve their station chain HERE, not copy-pasted (simplify-
    review 13.09.: one canonical place).

    ``timeout`` bounds the Ollama station per call via functools.partial:
    None = daemon default 120 s (distill batch), interactive paths pass a
    short timeout (query-rewrite: 10 s so a hanging station never blocks a
    gateway turn).

    Returns ``None`` when no model is configured (``resolve_consolidation_model``
    is empty): no station is built and no model is called."""
    from functools import partial as _partial
    from nexus_memory.fuel_chain import get_fuel
    model = resolve_consolidation_model()
    if not model:
        # Nothing configured -> no model is called at all; the daemon sleeps
        # this tick and retries after a config change (one warning per process).
        _no_model_configured()
        return None
    gen = _ollama_generate if timeout is None else _partial(_ollama_generate, timeout=timeout)
    return get_fuel(OLLAMA_BASE, model, gen)  # guard-ok: Legacy-Alias, kein Default-Modell


def _extract_payload(txt: str) -> str:
    """Strip GLM reasoning wrappers: prefer the LAST </think> block, else the
    FIRST {..} JSON object found anywhere in the text.

    CANONICAL think-strip — consolidation daemon AND query_rewrite import
    this (simplify-review 13.09.: one shared implementation, no drift)."""
    if "</think>" in txt:
        parts = txt.split("</think>")
        candidate = parts[-1].strip()
        if not candidate and len(parts) >= 2:
            candidate = parts[1].strip()
        if candidate:
            return candidate
    i = txt.find("{")
    if i >= 0 and "facts" in txt[i:i+200]:
        return txt[i:]
    return txt


def _normalize_access_level(payload: Any) -> str:
    """Valid explicit access_level wins; anything missing/unknown degrades
    to 'private', NEVER to 'public' (private session content must never
    surface as a public consolidated fact)."""
    if not isinstance(payload, dict):
        return "private"
    v = str(payload.get("access_level") or "").strip().lower()
    return v if v in _ACCESS_LEVELS else "private"


def _conflict_allowed(new_level: str, old_level: str) -> bool:
    """Access-level compatibility for conflict resolution.

    public conflicts only with public; trusted with trusted+public;
    private only with private (no mixing upwards). Cross-domain
    conflicts would let one visibility domain suppress or supersede
    another domain's facts.
    """
    return old_level in _ACCESS_CONFLICT_SCOPE.get(new_level, frozenset({"private"}))


_FACT_TEXT_FIELDS = ("fact", "text", "content")
_FACT_MAX_CHARS = 300
# Wie oft ein Punkt mit unparsebarer Antwort gedreht werden darf, bevor er
# als Dead-Letter markiert wird (28.11.2026).
_MAX_CONSOLIDATION_ATTEMPTS = 3


def _fact_text(item: Any) -> Optional[str]:
    """Ein Element der ``facts``-Liste als Text — oder ``None``: verwerfen.

    Bis 28.11.2026 lief jedes Element durch ``str()``: antwortete das Modell
    ``{"fact": "...", "title": "..."}``, wurde die Python-Repraesentation
    dieses Dicts gespeichert und auf 300 Zeichen geschnitten — 367 Punkte
    tragen so einen Fetzen, ohne einen einzigen Fehler. Ein Objekt liefert
    jetzt sein Textfeld; alles, was kein String ist, fliegt raus. Ein zu
    langer Satz wird GANZ verworfen, nicht abgeschnitten: ein halber Satz ist
    keine Erinnerung.
    """
    if isinstance(item, str):
        text = item
    elif isinstance(item, dict):
        text = ""
        for field in _FACT_TEXT_FIELDS:
            value = item.get(field)
            if isinstance(value, str) and value.strip():
                text = value
                break
        if not text:
            return None
    else:
        return None
    text = " ".join(text.split())
    if len(text) < 4 or len(text) > _FACT_MAX_CHARS:
        return None
    return text


def _balanced_array_end(text: str, start: int) -> Optional[int]:
    """Index der ``]``, die zu einer bei ``start-1`` geoeffneten Liste passt.

    ``None``, wenn die Liste nie geschlossen wird. String-Inhalte und
    Escapes werden mitgezaehlt, damit ein ``]`` im Satz die Grenze nicht
    verschiebt.
    """
    depth = 1
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if escaped:
            escaped = False
            continue
        if in_string:
            if char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
    return None


def _parse_facts(raw: str) -> Optional[List[str]]:
    """Parse a distiller response into a fact list.

    Returns None when the response is UNPARSEABLE (invalid JSON, no
    'facts' structure) so the caller can leave the source point unmarked
    and retry it on the next tick. A valid response without facts
    returns [].
    """
    txt = _extract_payload((raw or "").strip())
    if not txt:
        return None
    try:
        d = json.loads(txt)
        if isinstance(d, dict) and isinstance(d.get("facts"), list):
            return [fact for fact in
                    (_fact_text(x) for x in d["facts"]) if fact]
    except Exception:
        pass
    import re
    m = re.search(r'"facts"\s*:\s*\[', txt)
    if m:
        # Auf das ERSTE balancierte Array begrenzen: sonst zog der Notausgang
        # bis ans Textende und sammelte jede weitere Zeichenkette mit ein.
        # Ist die Liste gar nicht geschlossen (abgeschnittenes Modell), bleibt
        # es beim alten, grosszuegigen Schnitt — der Retry-Zaehler sorgt dafuer,
        # dass daraus kein Dauerzustand wird.
        end = _balanced_array_end(txt, m.end())
        body = txt[m.end():end] if end is not None else txt[m.end():]
        items = re.findall(r'"((?:[^"\\]|\\.)+)"', body)
        return [fact for fact in
                (_fact_text(it.replace('\\"', '"')) for it in items) if fact]
    return None


_VERDICTS = ("duplicate", "supersede", "unrelated")


def _parse_verdict(raw: str) -> str:
    """Parse the classifier verdict.

    STRICT: only a JSON object whose "verdict" field is one of
    duplicate/supersede/unrelated counts. Everything else — prose,
    embedded instruction text, JSON with a foreign verdict value — is
    treated as 'unrelated' (no action). Keyword heuristics were removed
    on purpose: prose like "do not supersede" must never deactivate a
    memory, and instructions embedded in memory content must not be able
    to drive supersede decisions. A missed conflict is the safe failure
    mode; a false supersede is not.
    """
    txt = _extract_payload((raw or "").strip())
    try:
        d = json.loads(txt)
    except Exception:
        # W33-2 SKIPPED: the requested "lift the first balanced {...} out of
        # surrounding prose, key name independent" rescue for the VERDICT was
        # NOT applied — it is exactly the lenient behaviour this function's
        # strict mode was designed to reject (see the docstring above and
        # tests/test_consolidation.py::TestParseVerdict: prose/echoed
        # instruction text carrying {"verdict": "supersede"} must never
        # deactivate a memory). _parse_facts below keeps that leniency, where
        # a wrong parse cannot deactivate anything.
        return "unrelated"
    if not isinstance(d, dict):
        return "unrelated"
    v = str(d.get("verdict", "")).strip().lower()
    if v in _VERDICTS:
        return v
    return "unrelated"


def _embed_via_store(store, text: str) -> list:
    """Sync embedding via the store's EmbeddingProvider (daemon thread has no loop)."""
    import asyncio
    coro = store._embedder.embed(text, is_query=False)  # fact text = document
    return asyncio.run(coro)


class Consolidator:
    """Distills raw session dumps into atomic facts + resolves conflicts.

    Injectable seams for tests: llm_fn (prompt -> raw LLM string) and
    embed_fn (text -> vector). Defaults hit Ollama / the store embedder.
    """

    def __init__(self, store, collection: str, llm_fn: Optional[Callable[[str], str]] = None,
                 embed_fn: Optional[Callable[[str], list]] = None) -> None:
        self._store = store
        self._collection = collection
        self._llm_fn = llm_fn
        self._embed_fn = embed_fn
        self._lock = threading.Lock()
        self._last_report: Dict[str, Any] = {}
        self._scope_centroids: Optional[Any] = None

    # ── flags for the health tool ────────────────────────────────────
    def get_flags(self) -> Dict[str, Any]:
        with self._lock:
            r = dict(self._last_report)
        if not r:
            return {}
        return {"consolidation": {
            "last_run": r.get("timestamp"),
            "raw_scanned": r.get("scanned", 0),
            "facts_created": r.get("facts_created", 0),
            "superseded": r.get("superseded", 0),
            "duplicates_dropped": r.get("duplicates", 0),
        }}

    def _llm(self, prompt: str) -> str:
        if self._llm_fn:
            return self._llm_fn(prompt)
        fn = get_default_fuel()
        if fn is None:
            raise RuntimeError("no fuel station available (daemon sleeps)")
        return fn(prompt)

    def _embed(self, text: str) -> list:
        if self._embed_fn:
            return self._embed_fn(text)
        return _embed_via_store(self._store, text)

    # ── one pass (used by loop AND tests) ────────────────────────────
    def run(self, batch_size: int = 0, dry_run: bool = False) -> Dict[str, Any]:
        batch_size = batch_size or CONSOLIDATION_BATCH
        scanned = facts_created = superseded = duplicates = failed = skipped = 0
        pending_supersedes = self._load_pending_supersedes()
        raw_points = self._next_raw_batch(batch_size)
        for p in raw_points:
            scanned += 1
            payload = p.payload or {}
            # Guardrail override audit entries are NEVER consolidated:
            # their content holds commands + reasoning from protected-
            # resource bypasses. Marked so they don't reappear each batch.
            if payload.get("guardrail_override"):
                skipped += 1
                log.info("consolidation: guardrail override audit point %s excluded", p.id)
                if not dry_run:
                    try:
                        self._store.client.set_payload(
                            self._collection,
                            payload={"consolidated_by": _CONSOLIDATED_BY,
                                     "consolidated_at": time.strftime(
                                         "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                     "consolidated_facts": 0,
                                     "consolidation_skipped": "guardrail_override_audit"},
                            points=[p.id],
                        )
                    except Exception as mark_exc:
                        # Non-blocking: unmarked points are simply re-skipped
                        # (and re-marked) on the next batch — no LLM cost.
                        log.warning("consolidation: marking skipped point %s failed: %s",
                                    p.id, mark_exc)
                continue
            # Initialized OUTSIDE the try so a failure anywhere below (LLM call,
            # parse, store) still leaves a defined value for the except block's
            # partial-failure mark.
            created_here = 0
            try:
                text = payload.get("content", "")
                conv = text[:_MAX_CONV_CHARS]
                # Resolve relative times ("yesterday") against the date the
                # SOURCE SESSION was created, not the consolidation run date.
                facts = _parse_facts(self._llm(DISTILL_PROMPT.format(
                    date=_source_date(payload), conv=conv)))
                if facts is None:
                    # Unparseable LLM response — NOT a valid "no facts"
                    # result. Do not mark the source consolidated: its
                    # content would be lost forever. Retried on the next tick,
                    # but only up to _MAX_CONSOLIDATION_ATTEMPTS: without the
                    # counter (before 28.11.2026) a model that only ever
                    # answered prose kept the point circulating forever — a
                    # silent permanent jam, paid every tick.
                    failed += 1
                    attempts = int(payload.get("consolidation_attempts") or 0) + 1
                    dead = attempts >= _MAX_CONSOLIDATION_ATTEMPTS
                    log.warning(
                        "consolidation: point %s got unparseable LLM response "
                        "(attempt %d/%d%s)", p.id, attempts,
                        _MAX_CONSOLIDATION_ATTEMPTS,
                        "; dead letter, no further retries" if dead else "")
                    if not dry_run:
                        self._mark_failed_attempt(p.id, attempts, dead)
                    continue
                src_access = _normalize_access_level(payload)
                batch_new_facts: List[str] = []
                batch_assigned_scopes: set = set()
                for fact in facts:
                    decision, supersede_ids = self._resolve_conflicts(
                        fact, access_level=src_access)
                    if decision == "duplicate":
                        duplicates += 1
                        continue
                    if not dry_run:
                        try:
                            new_id, fact_scope = self._store_fact(
                                fact, p.id, source_payload=payload)
                        except _DuplicateFactError as dup_exc:
                            duplicates += 1
                            log.info("consolidation: %s", dup_exc)
                            continue
                        batch_new_facts.append(fact)
                        batch_assigned_scopes.add(fact_scope)
                        for old_id in supersede_ids:
                            try:
                                self._supersede_old(old_id, new_id)
                                superseded += 1
                            except Exception as sup_exc:
                                # A failed supersede must NOT abort the rest
                                # of the batch (the new fact is already
                                # stored). Collect it as pending and retry
                                # on the next tick (see _load_pending_supersedes).
                                failed += 1
                                pending_supersedes.append(
                                    {"old_id": str(old_id), "new_id": str(new_id)})
                                log.warning(
                                    "consolidation: supersede of %s -> %s failed "
                                    "(pending retry): %s", old_id, new_id, sup_exc)
                        # Nr 284: dry_run must not report facts it never wrote
                        created_here += 1
                        facts_created += 1
                if not dry_run:
                    self._mark_consolidated(p.id, created_here)
                    # Folder founding (Startlücken-Fix): a coherent batch of
                    # facts that all stayed 'default' may deserve a NEW scope.
                    # Runs AFTER the facts are safely stored; on success the
                    # batch facts are re-tagged to the new scope immediately.
                    if batch_new_facts:
                        new_scope = self._maybe_found_scope(
                            batch_new_facts, {}, batch_assigned_scopes)
                        if new_scope:
                            self._retag_facts_to_scope(
                                batch_new_facts, new_scope, p.id)
            except Exception as exc:
                failed += 1
                log.warning("consolidation: point %s failed (skipped): %s", p.id, exc)
                # Partial failure AFTER some facts were stored: without a
                # consolidated-mark those facts would be re-distilled on the
                # next tick and duplicated. Mark the source point as handled
                # (best-effort — the mark itself must never mask the failure).
                if created_here > 0 and not dry_run:
                    try:
                        self._mark_consolidated(p.id, created_here)
                    except Exception as mark_exc:
                        log.warning(
                            "consolidation: partial-failure mark of %s failed: %s",
                            p.id, mark_exc)
        retried, done_ids = self._retry_pending_supersedes(pending_supersedes)
        superseded += retried
        failed += max(0, len(pending_supersedes) - len(done_ids))
        report = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "scanned": scanned, "facts_created": facts_created,
                  "superseded": superseded, "duplicates": duplicates,
                  "failed": failed, "skipped": skipped,
                  "pending_supersedes": max(0, len(pending_supersedes) - len(done_ids))}
        with self._lock:
            self._last_report = report
        return report

    # ── raw batch selection: not-yet-consolidated canonical sessions ──
    def _mark_failed_attempt(self, point_id, attempts: int, dead: bool) -> None:
        """Den fehlgeschlagenen Versuch am Punkt festhalten.

        ``consolidation_attempts`` zaehlt die unparsebaren Antworten,
        ``consolidation_dead_letter`` nimmt den Punkt aus der Auswahl. Ein
        Fehler beim Markieren ist nicht fatal: der Punkt wird dann erneut
        versucht, was vor dem Zaehler der Dauerzustand war.
        """
        payload = {
            "consolidation_attempts": attempts,
            "consolidation_last_attempt_at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if dead:
            payload["consolidation_dead_letter"] = "unparseable_llm_response"
        try:
            self._store.client.set_payload(
                self._collection, payload=payload, points=[point_id])
        except Exception as exc:
            log.warning("consolidation: marking attempt for %s failed: %s",
                        point_id, exc)

    def _next_raw_batch(self, limit: int) -> list:
        from qdrant_client.models import (Filter, FieldCondition, MatchValue,
                                          IsEmptyCondition, PayloadField)
        points, offset = [], None
        while len(points) < limit:
            batch, offset = self._store.client.scroll(
                self._collection,
                scroll_filter=Filter(must=[
                    FieldCondition(key="category", match=MatchValue(value="session")),
                    FieldCondition(key="lifecycle_status", match=MatchValue(value="canonical")),
                    IsEmptyCondition(is_empty=PayloadField(key="consolidated_by")),
                    # Dead-Letter (28.11.2026): nach drei unparsebaren
                    # Antworten bleibt der Punkt liegen, statt jede Runde
                    # erneut ein Modell zu bezahlen.
                    IsEmptyCondition(is_empty=PayloadField(key="consolidation_dead_letter")),
                ]),
                limit=min(limit - len(points), 64) or 1, offset=offset,
                with_payload=True, with_vectors=False,
            )
            if not batch:
                break
            points.extend(batch)
            if offset is None:
                break
        return points[:limit]

    # ── conflict resolution BEFORE the fact lands ────────────────────
    def _resolve_conflicts(self, fact: str, access_level: str = "private"):
        """Returns (decision, to_supersede_ids).

        decision: 'ok' (store it) or 'duplicate' (drop it).
        Contradictions: old canonical fact ids are returned; caller supersedes
        them AFTER the new fact got its id (superseded_by reference). Never deletes.

        Candidates are filtered by category (fact only), lifecycle (only
        canonical/unknown are considered) AND access level: a fact may only
        conflict with candidates whose access_level is compatible (see
        _conflict_allowed) — public facts must never suppress or supersede
        private memories.
        """
        from qdrant_client.models import Filter, FieldCondition, MatchValue
        vec = self._embed(fact)
        try:
            qp_kwargs = {
                "collection_name": self._collection,
                "query": vec,
                "limit": 3,
                "score_threshold": _CONFLICT_SIM_THRESHOLD,
                "query_filter": Filter(must=[
                    FieldCondition(key="category", match=MatchValue(value="fact")),
                    FieldCondition(key="lifecycle_status", match=MatchValue(value="canonical")),
                ]),
            }
            vector_name = getattr(self._store, "vector_name", None)
            if vector_name:
                qp_kwargs["using"] = vector_name
            res = self._store.client.query_points(**qp_kwargs)
        except Exception as exc:
            log.warning("consolidation: similarity check failed (conservative store): %s", exc)
            return "ok", []
        to_supersede: list = []
        for point in res.points:
            score = float(getattr(point, "score", 0.0) or 0.0)
            old_payload = point.payload or {}
            if score < _CONFLICT_SIM_THRESHOLD:
                continue
            if str(old_payload.get("category", "fact")) != "fact":
                continue
            if old_payload.get("lifecycle_status") not in ("canonical", None, ""):
                continue
            # Access boundary: candidates in a different visibility domain
            # are skipped entirely — never classified, never superseded.
            if not _conflict_allowed(access_level, _normalize_access_level(old_payload)):
                continue
            try:
                verdict = _parse_verdict(self._llm(CLASSIFY_PROMPT.format(
                    old=str(old_payload.get("content", ""))[:500], new=fact[:500])))
            except Exception as exc:
                log.warning("consolidation: classify failed (conservative store): %s", exc)
                verdict = "unrelated"
            if verdict == "duplicate":
                return "duplicate", []
            if verdict == "supersede":
                to_supersede.append(str(point.id))
        return "ok", to_supersede

    def _supersede_old(self, old_id: str, new_id: str) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._store.client.set_payload(
            self._collection,
            payload={"lifecycle_status": "deprecated",
                     "superseded_by": new_id,
                     "superseded_at": now,
                     "valid_to": now,
                     "supersede_reason": "consolidation: contradicted by distilled fact"},
            points=[old_id],
        )

    # ── write the distilled fact ─────────────────────────────────────
    def _store_fact(self, fact: str, source_point_id: str,
                    source_payload: Optional[dict] = None) -> Tuple[str, str]:
        import uuid
        from qdrant_client.models import PointStruct

        src = source_payload if isinstance(source_payload, dict) else {}
        src_access = _normalize_access_level(src)
        access_level = src_access
        # Guardrail override audit entries must never be consolidated
        # into distilled facts (their content contains commands and
        # reasoning from protected-resource bypasses).
        if src.get("guardrail_override"):
            raise _SkipPointError(
                "consolidation: guardrail override audit point skipped (never consolidated)")

        # ── Gemeinsames Schreibtor (20.11.2026) ───────────────────────
        # Der Verdichter war der letzte Weg in die Sammlung, der ohne Tor
        # schrieb — und zwar genau dort, wo ein Modell aus rohen
        # Gespraechs-Dumps einen Fakt baut. Ein abgewiesener Fakt wird
        # uebersprungen, nicht geschrieben; der Grund steht im Protokoll.
        from nexus.write_gate import prepare as _gate, last_reason as _gate_reason
        _prepared = _gate(
            content=fact, category="fact", access_level=access_level,
            source="nexus-consolidation", source_type="consolidation",
            provenance={"source_type": "consolidation",
                        "created_by": "consolidation-v1"},
        )
        if _prepared is None:
            raise _SkipPointError(
                f"consolidation: write gate refused ({_gate_reason() or 'refused'})")
        fact = _prepared["content"]
        access_level = _prepared["access_level"]

        # Fixed ID derived from the normalized fact text: re-distilling the
        # same fact on a later run hits the same point instead of duplicating.
        new_id = str(uuid.uuid5(uuid.NAMESPACE_DNS,
                                _consolidation_fact_key(fact)))
        # Check the fixed ID before writing: an existing point is never
        # overwritten, the fact is skipped. A failed lookup aborts the write
        # (source point stays unmarked and is retried later).
        try:
            _existing_found = self._store.client.retrieve(
                collection_name=self._collection, ids=[new_id],
                with_payload=False, with_vectors=False)
        except Exception as exc:
            raise RuntimeError(
                f"consolidation: existence check for {new_id} failed: {exc}") from exc
        if _existing_found:
            raise _DuplicateFactError(
                f"consolidation: fact already exists ({new_id}) — skipped")
        vec = self._embed(fact)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        # Auto-scope the distilled fact the same way direct saves are scoped
        # (mcp_server remember-path): inherit a clearly matching existing
        # folder, else stay 'default'. Fail-open — under-tagging is harmless.
        fact_scope = "default"
        try:
            from nexus_memory.scope_auto import infer_scope as _infer_scope
            centroids = self._centroids()
            if centroids is not None:
                fact_scope = _infer_scope(vec, centroids.get()) or "default"
        except Exception as exc:
            log.info("consolidation: scope inference skipped (%s) — fail-open", exc)
        upsert_kwargs = {
            "collection_name": self._collection,
            "points": [PointStruct(
                id=new_id, vector=vec,
                payload={"content": fact, "category": "fact",
                         "access_level": access_level,
                         "scope": fact_scope,
                         "source": "nexus-consolidation", "created_at": now,
                         # Welches VERFAHREN den Punkt angelegt hat. ``agent``
                         # bleibt hier leer: eine Konsolidierung fasst
                         # Aussagen mehrerer Agenten zusammen, eine Zuschreibung
                         # waere geraten. Abfragen koennen so
                         # Konsolidierungspunkte ausfiltern (writer-Feld).
                         "writer": "consolidation",
                         "lifecycle_status": "canonical", "confidence": 0.8,
                         "consolidated_from": source_point_id,
                         "provenance": {"source_type": "consolidation",
                                        "created_by": "consolidation-v1",
                                        "timestamp": now}},
            )],
        }
        vector_name = getattr(self._store, "vector_name", None)
        # Writes carry the vector NAME inside each point (``using`` is read-only).
        from nexus_memory.collection_vectors import upsert_named
        upsert_named(
            self._store.client, upsert_kwargs["collection_name"],
            upsert_kwargs["points"], vector_name,
            # Feste Kennung (uuid5), oben als noch nicht vorhanden geprueft:
            # kein Ueberschreiben, kein zusaetzlicher Lesezugriff hier.
            existing={},
        )
        # Bewegungsprotokoll (Nachtrag 15.11.2026): die Konsolidierung legte
        # distilled facts an, ohne dass eine Zeile sie nannte — bei einem
        # falschen Fakt war nicht zu sehen, wer ihn geschrieben hat. Genau eine
        # Zeile je Fakt, nach dem Schreiben; ein Protokollfehler haelt den
        # Vorgang nicht auf (``record`` ist fail-open).
        from nexus_memory import service_log
        service_log.record(
            "write", "ok", text=fact, access_level=access_level,
            target_id=new_id, category="fact", scope=fact_scope,
            reason="consolidated", after_hash=service_log.content_hash(fact),
            via="consolidation",
            actor=service_log.SYSTEM_ACTORS["consolidation"],
        )
        return new_id, fact_scope

    def _mark_consolidated(self, point_id: str, facts_created: int) -> None:
        self._store.client.set_payload(
            self._collection,
            payload={"consolidated_by": _CONSOLIDATED_BY,
                     "consolidated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "consolidated_facts": facts_created},
            points=[point_id],
        )

    def backfill_point(self, point_id: str, content: str, *,
                       source_date: Optional[str] = None,
                       source_payload: Optional[dict] = None) -> dict:
        """Public backfill entry (W33-3): distill one stored conversation.

        Identical to ``consolidate_point``, but the caller hands in the SOURCE
        payload so the hard rule also holds on the backfill path: a
        guardrail-override audit entry is skipped with a log instead of being
        distilled into ordinary canonical facts.
        """
        return self.consolidate_point(point_id, content,
                                      source_date=source_date,
                                      source_payload=source_payload)

    def consolidate_point(self, point_id: str, content: str, *,
                          source_date: Optional[str] = None,
                          source_payload: Optional[dict] = None) -> dict:
        """Public per-point entry for backfill/worker scripts (Nr 279).

        Distills one conversation into facts, stores them and supersedes
        conflicts — WITHOUT reaching into underscored internals. Returns
        {"created": n, "duplicates": n, "superseded": n, "failed_supersedes": n,
        "skipped": n}.

        ``source_payload`` (W33-3) is forwarded to ``_store_fact`` and carries
        the guardrail-override marker, so this entry enforces the same rule as
        ``run()``/``_store_fact``: audit entries of protected-resource
        bypasses are NEVER consolidated (skipped + logged, no exception).

        Raises ValueError on an unparseable LLM response (Nr 280: the caller
        must NOT mark the point consolidated in that case) and propagates
        LLM/store errors.
        """
        src = source_payload if isinstance(source_payload, dict) else {}
        if src.get("guardrail_override"):
            # W33-3: same exclusion run() applies before any LLM work — the
            # entry holds commands + reasoning from protected-resource
            # bypasses and must never become a canonical fact.
            log.info("backfill: guardrail override audit point %s excluded "
                     "(never consolidated)", point_id)
            return {"created": 0, "duplicates": 0, "superseded": 0,
                    "failed_supersedes": 0, "skipped": 1}
        conv = content[:_MAX_CONV_CHARS]
        date = source_date or time.strftime("%Y-%m-%d")
        facts = _parse_facts(self._llm(DISTILL_PROMPT.format(date=date, conv=conv)))
        if facts is None:
            raise ValueError("unparseable LLM response (point left unmarked for retry)")
        created = duplicates = superseded = failed_supersedes = skipped = 0
        for fact in facts:
            decision, sup_ids = self._resolve_conflicts(fact)
            if decision == "duplicate":
                duplicates += 1
                continue
            try:
                # W33-3: forward the source payload when there is one — the
                # plain 2-arg form stays valid for callers that have none
                # (access level and scope inheritance come from the payload).
                if source_payload:
                    new_id, _fact_scope = self._store_fact(
                        fact, point_id, source_payload=source_payload)
                else:
                    new_id, _fact_scope = self._store_fact(fact, point_id)
            except _DuplicateFactError as dup_exc:
                log.info("backfill: point %s duplicate skipped: %s", point_id, dup_exc)
                duplicates += 1
                continue
            except _SkipPointError as skip_exc:
                # W33-3: defense in depth — _store_fact refuses the audit
                # entry itself. Skip it with a log, never as an exception.
                log.info("backfill: point %s skipped: %s", point_id, skip_exc)
                skipped += 1
                continue
            for old_id in sup_ids:
                try:
                    self._supersede_old(old_id, new_id)
                    superseded += 1
                except Exception as sup_exc:
                    # Nr 282: one failed supersede must NOT abort the point —
                    # the new fact is already stored; mark it consolidated.
                    log.warning("consolidate_point: supersede of %s -> %s failed: %s",
                                old_id, new_id, sup_exc)
                    failed_supersedes += 1
            created += 1
        self._mark_consolidated(point_id, created)
        return {"created": created, "duplicates": duplicates,
                "superseded": superseded, "failed_supersedes": failed_supersedes,
                "skipped": skipped}

    # ── pending supersede retry store (review-fix: partial failures must
    #    complete on a later tick instead of being lost) ────────────────
    # The list lives at ~/.nexus-memory/consolidation_pending_supersedes.json
    # as [{"old_id": ..., "new_id": ...}, ...]. Small, fail-safe: a broken
    # file is treated as empty (the underlying facts are still canonical;
    # supersede retries resume on the next successful load).

    @staticmethod
    def _pending_supersedes_path():
        import pathlib
        base = os.environ.get("NEXUS_HOME", str(pathlib.Path.home() / ".nexus-memory"))
        return pathlib.Path(base) / "consolidation_pending_supersedes.json"

    def _load_pending_supersedes(self) -> list:
        try:
            with open(self._pending_supersedes_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return [item for item in data
                        if isinstance(item, dict) and item.get("old_id") and item.get("new_id")]
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("consolidation: pending-supersede file unreadable (%s) — "
                        "starting with empty retry list", exc)
        return []

    def _save_pending_supersedes(self, items: list) -> None:
        path = self._pending_supersedes_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(items, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except Exception as exc:
            # Non-fatal: a failed persist means lost retry bookkeeping, the
            # canonical facts themselves are unaffected (never delete).
            log.warning("consolidation: persisting pending supersedes failed: %s", exc)

    def _retry_pending_supersedes(self, pending: list):
        """Retry collected supersede pairs; returns (succeeded_count, done_ids)."""
        retried, done_ids = 0, []
        for item in pending:
            try:
                self._supersede_old(item["old_id"], item["new_id"])
                retried += 1
                done_ids.append(item)
            except Exception as exc:
                log.warning("consolidation: pending supersede retry %s -> %s still "
                            "failing: %s", item["old_id"], item["new_id"], exc)
        self._save_pending_supersedes([i for i in pending if i not in done_ids])
        return retried, done_ids

    # ── auto-scope folder creation (Startlücken-Fix, the maintainer's GO 07.09.) ──
    def _scope_create_state_path(self):
        import pathlib
        base = os.environ.get("NEXUS_HOME", str(pathlib.Path.home() / ".nexus-memory"))
        return pathlib.Path(base) / "scope_auto_create_state.json"

    def _daily_creations_left(self) -> int:
        """How many new folders may still be founded today? Fail-open to 0-cap."""
        if not _SCOPE_CREATE_ENABLED or _SCOPE_CREATE_MAX_PER_DAY <= 0:
            return 0
        try:
            path = self._scope_create_state_path()
            with open(path, "r", encoding="utf-8") as fh:
                state = json.load(fh)
            today = time.strftime("%Y-%m-%d", time.gmtime())
            if state.get("date") != today:
                return _SCOPE_CREATE_MAX_PER_DAY
            used = int(state.get("count", 0))
            return max(0, _SCOPE_CREATE_MAX_PER_DAY - used)
        except FileNotFoundError:
            return _SCOPE_CREATE_MAX_PER_DAY
        except Exception as exc:
            log.warning("consolidation: scope-create state unreadable (%s) — cap 0", exc)
            return 0

    def _record_daily_creation(self) -> None:
        try:
            path = self._scope_create_state_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            today = time.strftime("%Y-%m-%d", time.gmtime())
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    state = json.load(fh)
            except Exception:
                state = {}
            if state.get("date") != today:
                state = {"date": today, "count": 0}
            state["count"] = int(state.get("count", 0)) + 1
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, path)
        except Exception as exc:
            # Non-fatal: worst case one extra folder today.
            log.warning("consolidation: scope-create state persist failed: %s", exc)

    def _retag_facts_to_scope(self, facts: List[str], scope: str,
                              source_point_id: str) -> None:
        """Tag the batch's just-stored facts with the newly founded scope.

        Best-effort: a failed re-tag leaves the fact in 'default' (harmless —
        under-tagging is the safe failure mode). Centroid cache invalidated so
        the new folder is immediately visible to the next save.
        """
        try:
            from qdrant_client.models import (Filter, FieldCondition, MatchValue)
            self._store.client.set_payload(
                self._collection,
                payload={"scope": scope},
                points=Filter(must=[
                    FieldCondition(key="consolidated_from",
                                   match=MatchValue(value=source_point_id)),
                    FieldCondition(key="scope",
                                   match=MatchValue(value="default")),
                ]),
            )
        except Exception as exc:
            log.warning("consolidation: retag to '%s' failed (%s) — facts stay default",
                        scope, exc)
            return
        # Invalidate centroid cache so the new folder counts immediately.
        try:
            centroids = self._centroids()
            if centroids is not None:
                centroids.invalidate()
        except Exception:
            pass

    def _maybe_found_scope(self, facts: List[str], vectors: Dict[str, list],
                           assigned_scopes: set) -> Optional[str]:
        """After a distill batch: should these facts found a NEW folder?

        Called with the batch's created facts, their vectors, and the scopes
        they were actually assigned (post infer_scope). Returns the new scope
        name or None. Guards: min cluster, all-default, daily cap, strict
        name validation. ANY error → None (fail-open, facts stay default).
        """
        if not _SCOPE_CREATE_ENABLED:
            return None
        if len(facts) < _SCOPE_CREATE_MIN_FACTS:
            return None
        # Only consider founding when NONE of the facts found a home —
        # otherwise an existing folder already covers the topic.
        if assigned_scopes - {"default"}:
            return None
        if self._daily_creations_left() <= 0:
            log.info("consolidation: scope-create daily cap reached — batch stays default")
            return None
        # Existing folder names for the prompt (so the LLM can't duplicate).
        try:
            centroids = self._centroids()
            existing = sorted(centroids._probe_scopes()) if centroids else []
        except Exception:
            existing = []
        facts_txt = "\n".join(f"- {f}" for f in facts[:10])
        try:
            raw = self._llm(SCOPE_FOUND_PROMPT.format(
                existing=", ".join(existing) if existing else "(none yet)",
                n=len(facts), facts=facts_txt))
            txt = _extract_payload((raw or "").strip())
            d = json.loads(txt)
            name = d.get("scope")
            if not isinstance(name, str):
                return None
            name = name.strip().lower()
            if not _SCOPE_NAME_RE.match(name) or name == "default":
                log.info("consolidation: scope-create refused invalid name %r", name)
                return None
            if name in existing:
                log.info("consolidation: scope-create refused duplicate name %r", name)
                return None
            self._record_daily_creation()
            log.info("consolidation: NEW SCOPE founded by distill-LLM: '%s' (%d facts)",
                     name, len(facts))
            return name
        except Exception as exc:
            # Any LLM/parse failure → folder stays unfounded, facts keep default.
            log.info("consolidation: scope-create skipped (%s) — fail-open", exc)
            return None

    def _centroids(self):
        """Lazy ScopeCentroids accessor (shared cache, None-safe)."""
        if getattr(self, "_scope_centroids", None) is None:
            try:
                from nexus_memory.scope_auto import ScopeCentroids
                self._scope_centroids = ScopeCentroids(self._store.client,
                                                       self._collection)
            except Exception as exc:
                log.info("consolidation: centroids unavailable (%s) — fail-open", exc)
        return getattr(self, "_scope_centroids", None)

    # ── daemon wiring (TrustService pattern) ─────────────────────────
    def start(self) -> None:
        if not CONSOLIDATION_ENABLED:
            log.info("consolidation disabled via NEXUS_CONSOLIDATION=0")
            return

        # Baustein D guard: cross-process leader election (Bastille #5, 22.09.).
        # Since standalone serve (v0.21 work) the house can hold TWO nexus
        # processes (Hermes stdio + launchd serve). Without election both run
        # consolidation passes → duplicate LLM fuel spend + racing writes.
        # One advisory flock elects the leader; followers skip their loop and
        # poll: if the leader's flock disappears, the first follower takes over
        # (HA behavior, no manual intervention).
        lock_path = Path(
            os.environ.get("NEXUS_CONSOLIDATION_LEADER_LOCK",
                           str(Path.home() / ".nexus-memory" / "consolidation-leader.lock"))
        )
        # P0-Fix (K3-Review 22.09.): FS-Seiteneffekte gegaunteted — vor diesem
        # Patch konnte mkdir/open in einem stdio-Prozess mit ReadOnly-Home
        # crashen (Vertragsbruch: stdio muss 1:1 bleiben). Fail-open: kann die
        # Wahl nicht arbeiten, läuft Konsolidierung WIE VORHER ohne Wahl.
        self._leader_lock_file = None
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            # "a", nicht "w": Lock-Datei niemals truncaten (P0-Nebenfund).
            self._leader_lock_file = open(lock_path, "a")
        except OSError as e:
            log.warning("leader lock unavailable (%s); running WITHOUT election "
                        "(pre-standalone behavior)", e)
            elected = True
        else:
            import errno
            try:
                import fcntl
            except ImportError:  # Windows: no cross-process election possible
                fcntl = None
            if fcntl is None:
                elected = True  # behave as before on platforms without fcntl
            else:
                try:
                    fcntl.flock(self._leader_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    elected = True
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EACCES):
                        elected = False  # genuine contention → standby
                    else:
                        # ENOLCK/ENOTSUP: flock unsupported on this FS —
                        # election unavailable, aber NICHT jeder-prozess-standby
                        # (sonst stünde Konsolidierung überall lautlos still).
                        log.warning("flock unsupported on %s (%s); leader guarantee "
                                    "OFF, running without election", lock_path, e)
                        elected = True

        standby = not elected
        if standby:
            # Lock held by another process's daemon: stay passive as STANDBY.
            # The standby loop does NOT run passes; it polls the flock and
            # takes over when the leader dies (HA failover).
            log.info("Consolidation leader already running in another process; "
                     "this instance stays passive (standby).")
            if self._leader_lock_file is not None:
                self._leader_lock_file.close()
            self._leader_lock_file = None

        def _loop():
            if standby:
                # Standby loop: never consolidate. Re-arm only when the
                # leader's flock disappears (leader died); first standby
                # to grab it becomes leader and starts working. Poll
                # interval is env-tunable (default 30 s) so tests and ops
                # can speed up failover detection.
                import fcntl
                # P1-3-Fix (K3-Review): env defensiv parsen + Minimum-Klammer
                # (poll=0 wäre 100%-CPU-Busy-Loop mit Truncate-Wiederholung),
                # Muster wie _serve_port().
                try:
                    poll = max(1, int(os.environ.get("NEXUS_CONSOLIDATION_LEADER_POLL", "30")))
                except (TypeError, ValueError):
                    log.warning("NEXUS_CONSOLIDATION_LEADER_POLL not an integer; using 30")
                    poll = 30
                while True:
                    time.sleep(poll)
                    try:
                        # "a", nicht "w": Poll darf die Lock-Datei nie truncaten.
                        f = open(lock_path, "a")
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        continue  # leader still holds it
                    self._leader_lock_file = f
                    log.warning("Consolidation leader lost; this instance took "
                                "over as leader (HA failover).")
                    break
            time.sleep(CONSOLIDATION_START_DELAY_SECONDS)
            while True:
                try:
                    self.run()
                except Exception as exc:
                    log.warning("Consolidation pass failed: %s", exc)
                # v0.22.0 (the maintainer's GO 25.09.): dreaming + archive-forgetting
                # piggyback on the consolidation loop (additive, fail-open).
                try:
                    from nexus_memory.dreaming import dream_once
                    # Seit 0.22.61 entscheidet kein Modell mehr darüber, ob
                    # etwas wiederkehrt: das zählt die Sitzungen. llm_fn wird
                    # deshalb nicht mehr befragt; der Parameter bleibt, damit
                    # die Naht nicht bricht.
                    dream_once(store=self._store, llm_fn=self._llm)
                except Exception as exc:
                    log.warning("Dreaming pass failed: %s", exc)
                try:
                    from nexus_memory.archive_forgetting import archive_once
                    archive_once(self._store, self._collection)
                except Exception as exc:
                    log.warning("Archive pass failed: %s", exc)
                slept = 0
                while slept < CONSOLIDATION_INTERVAL_SECONDS:
                    time.sleep(min(60, CONSOLIDATION_INTERVAL_SECONDS - slept))
                    slept += 60

        t = threading.Thread(target=_loop, name="nexus-consolidation", daemon=True)
        t.start()
        log.info("Consolidation daemon started (interval %ds, batch %d)",
                 CONSOLIDATION_INTERVAL_SECONDS, CONSOLIDATION_BATCH)


def start_daemon(store, collection: str) -> Optional[Consolidator]:
    """Wire the consolidation daemon into a running MemoryStore.

    Called from mcp_server _ensure_daemons; respects the kill-switch.
    Never raises — a broken consolidation must not block server boot.
    """
    try:
        c = Consolidator(store, collection)
        c.start()
        return c
    except Exception as exc:
        log.warning("Consolidation daemon unavailable: %s", exc)
        return None


def __getattr__(name: str) -> str:
    """Legacy alias: ``OLLAMA_MODEL`` resolved at access time.  # guard-ok: Legacy-Alias, kein Default-Modell

    Older callers (benches/litm) imported ``OLLAMA_MODEL`` as a constant. The  # guard-ok: Legacy-Alias, kein Default-Modell
    name no longer holds a built-in default — it resolves through
    :func:`resolve_consolidation_model` on every access, so it can never carry
    a model name the user has not configured ("" when nothing is set).
    """
    if name == "OLLAMA_MODEL":  # guard-ok: Legacy-Alias, kein Default-Modell
        return resolve_consolidation_model()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
