"""Entity Extractor — extract entities and relationships from text.

Two-tier extraction (same pattern as extractor.py):
1. LLM extraction (preferred): uses the configured model to identify entities
2. Heuristic extraction (fallback): pattern-based, always works

Entities are stored as Qdrant points with category="entity" and a new
entity_type field (device, service, person, location, organization, concept).
Relationships between entities use new EdgeRelations (installed_at, connected_to,
manages, runs_on, part_of, owns, located_at).

Example:
    Input: "Wallbox ABL eMH3 an IP 192.0.2.235, Backend Reev (OCPP 1.6)"
    Output: [
        Entity(name="Wallbox ABL eMH3", type="device", attrs={"ip": "192.0.2.235"}),
        Entity(name="Reev", type="service", attrs={"protocol": "OCPP 1.6"}),
        Relationship(source="Wallbox ABL eMH3", target="Reev", relation="connected_to"),
    ]
"""

from __future__ import annotations

import json
import logging
import re
import socket
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# ─── Data Models ──────────────────────────────────────────────────────────────

ENTITY_TYPES = {
    "device", "service", "person", "location",
    "organization", "concept", "software", "protocol",
}

RELATION_TYPES = {
    "installed_at", "connected_to", "manages", "runs_on",
    "part_of", "owns", "located_at", "depends_on_service",
    "uses", "provides", "controls",
}


class Entity:
    """An extracted entity (device, service, person, etc.)."""

    __slots__ = ("name", "entity_type", "attributes", "confidence", "evidence")

    def __init__(
        self,
        name: str,
        entity_type: str,
        attributes: Optional[Dict[str, Any]] = None,
        confidence: float = 0.8,
        evidence: str = "",
    ):
        self.name = name.strip()[:200]
        self.entity_type = entity_type if entity_type in ENTITY_TYPES else "concept"
        self.attributes = attributes or {}
        self.confidence = max(0.0, min(1.0, confidence))
        # Der Satz aus dem Quelltext, in dem der Name vorkommt. Ohne ihn bleibt
        # beim Speichern nur ein Etikett uebrig ("concept: Heizöl"), und ein
        # Etikett beantwortet keine Frage (gemessen 10.11.2026: 97 Prozent der
        # Entity-Punkte waren reine Etiketten).
        self.evidence = (evidence or "").strip()[:400]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "entity_type": self.entity_type,
            "attributes": self.attributes,
            "confidence": self.confidence,
            "evidence": self.evidence,
        }

    def __repr__(self) -> str:
        return f"Entity({self.name!r}, {self.entity_type})"


class Relationship:
    """A typed relationship between two entities."""

    __slots__ = ("source", "target", "relation", "confidence")

    def __init__(
        self,
        source: str,
        target: str,
        relation: str,
        confidence: float = 0.7,
    ):
        self.source = source.strip()
        self.target = target.strip()
        # W33-1(a): type-check BEFORE the membership test — `relation in
        # RELATION_TYPES` on an unhashable value (dict/list from the LLM)
        # raises TypeError, which used to abort the whole parse. Non-str
        # values degrade to the default relation instead.
        if not isinstance(relation, str) or relation not in RELATION_TYPES:
            relation = "connected_to"
        self.relation = relation
        self.confidence = max(0.0, min(1.0, confidence))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "confidence": self.confidence,
        }

    def __repr__(self) -> str:
        return f"Rel({self.source} --[{self.relation}]--> {self.target})"


class ExtractionResult:
    """Result of entity + relationship extraction."""

    __slots__ = ("entities", "relationships")

    def __init__(
        self,
        entities: List[Entity],
        relationships: List[Relationship],
    ):
        self.entities = entities
        self.relationships = relationships

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entities": [e.to_dict() for e in self.entities],
            "relationships": [r.to_dict() for r in self.relationships],
        }

    def is_empty(self) -> bool:
        return not self.entities and not self.relationships


# ─── LLM Extraction ──────────────────────────────────────────────────────────

_ENTITY_EXTRACTION_PROMPT = """Extract entities and their relationships from this text. Return JSON only.

Rules:
- Extract named entities: devices, services, software, protocols, people, organizations, locations
- Entity types: device, service, person, location, organization, concept, software, protocol
- Relationships: installed_at, connected_to, manages, runs_on, part_of, owns, located_at, depends_on_service, uses, provides, controls
- Include key attributes (IP, port, version, URL, etc.) as key-value pairs
- Confidence: 0.9+ for explicit mentions, 0.7-0.8 for inferred
- Language: same as the input text
- Only extract clear, named entities — skip generic nouns
- Max 10 entities, max 8 relationships

Return: {"entities": [{"name": "...", "type": "device", "attributes": {"ip": "..."}, "confidence": 0.9}], "relationships": [{"source": "...", "target": "...", "relation": "connected_to", "confidence": 0.8}]}
If no entities: return {"entities": [], "relationships": []}

Text:
"""

_MAX_TEXT_CHARS = 4000


def _quick_health_check(base_url: str, timeout: float = 1.0) -> bool:
    """TCP probe the LLM endpoint. Returns True if reachable within timeout."""
    try:
        parsed = urlparse(base_url)
        host = parsed.hostname or "localhost"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.close()
        return True
    except Exception:
        return False


def _load_llm_config(hermes_home: str) -> Dict[str, str]:
    """Read model config from Hermes config.yaml and .env.

    Delegates to the shared, key/endpoint-safe resolver — see
    `nexus_memory.llm_endpoint_config` for why one implementation owns this.
    """
    from nexus_memory.llm_endpoint_config import resolve_llm_config
    return resolve_llm_config(hermes_home)


def _ollama_native_base(base_url: str) -> str:
    """Liefert die Basis fuer Ollama's /api/chat, wenn dort ``think: false`` greift.

    Zwei Faelle: der lokale Dienst (Port 11434) UND die Cloud unter ollama.com. In der
    Cloud-Schiene ueber /v1 wurde das Denken nicht abgeschaltet (``think`` wird dort nicht
    durchgereicht), die Antwort kam leer zurueck und jede Extraktion fiel auf die Heuristik
    zurueck — gemessen am 18.11.2026 um 14:43. Auf /api/chat liefert dasselbe Modell mit
    ``think: false`` sofort Inhalt und null Denk-Token.
    """
    try:
        p = urlparse(base_url)
        host = (p.hostname or "").lower()
        if p.port == 11434 or host == "ollama.com" or host.endswith(".ollama.com"):
            return f"{p.scheme}://{p.netloc}"
    except Exception:
        pass
    return ""


def _ollama_chat(base_url: str, model: str, prompt: str, api_key: str = "") -> str:
    """Eine Extraktion ueber Ollama's /api/chat (dort greift think: false).

    Die Cloud (ollama.com) verlangt denselben Bearer-Schluessel wie /v1; der lokale Dienst
    ignoriert den Kopf. Ohne ihn antwortet die Cloud mit 401.
    """
    import urllib.request

    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        "options": {"temperature": 0.3, "num_predict": 4000},
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/chat",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
    )
    from nexus_memory.safe_http import open_url as _safe_open
    with _safe_open(req, timeout=120) as r:
        resp = json.loads(r.read().decode("utf-8"))
    msg = resp.get("message") or {}
    return msg.get("content") or ""


def _note_health(hermes_home: str, *, ok: bool, n_ent: int = 0, n_rel: int = 0, grund: str = "") -> None:
    """Schreibt einen sichtbaren Zaehler fuer die Extraktion (Zustandsdatei).

    WARUM: Vom 01.10. bis 11.10.2026 fielen 313 Extraktionen still auf die Heuristik
    zurueck — die liefert laut eigenem Zaehler 0 BEZIEHUNGEN, also keine Kanten. Unbemerkt
    blieb das, weil nur eine Logzeile entstand. Diese Datei macht Erfolg und Rueckfall
    zaehlbar, damit eine Wache den Ausfall sieht, statt ihn zu erraten.

    Bewusst best effort: ein Fehler hier darf das Speichern einer Erinnerung NIE stoppen.
    """
    try:
        from pathlib import Path
        import time

        p = Path(hermes_home) / "state" / "entity-extractor-health.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                d = {}
        except Exception:
            d = {}
        if ok:
            d["llm_ok_total"] = int(d.get("llm_ok_total") or 0) + 1
            d["llm_letzte_entitaeten"] = int(n_ent)
            d["llm_letzte_beziehungen"] = int(n_rel)
            d["llm_letzte_zeit"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            d["fallback_total"] = int(d.get("fallback_total") or 0) + 1
            d["fallback_letzter_grund"] = str(grund)[:200]
            d["fallback_letzte_zeit"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        p.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _llm_extract_entities(
    text: str,
    hermes_home: str,
) -> ExtractionResult:
    """Use LLM to extract entities. Returns empty result on failure."""
    config = _load_llm_config(hermes_home)
    if not config["model"]:
        # Also counted: a missing model has the same effect as a broken call
        # (no entities, no relationships) and used to be silent.
        _note_health(hermes_home, ok=False, grund="kein Modell konfiguriert")
        return ExtractionResult([], [])

    if not _quick_health_check(config["base_url"]):
        # 11.10.2026: this early return was silent (debug log). It is the same
        # failure family as the 313 counted ones — an extraction that produces
        # nothing and leaves no trace — so it is counted and named too.
        _note_health(hermes_home, ok=False,
                     grund=f"Endpunkt nicht erreichbar: {config['base_url']}")
        logger.warning(
            "EntityExtractor: FALLBACK auf Heuristik (LLM-Endpunkt nicht "
            "erreichbar, 0 Beziehungen): %s", config["base_url"],
        )
        return ExtractionResult([], [])

    prompt = _ENTITY_EXTRACTION_PROMPT + text[:_MAX_TEXT_CHARS]

    try:
        raw = ""
        native_base = _ollama_native_base(config["base_url"])
        if native_base:
            # Lokaler Ollama: ueber /api/chat, weil dort think:false greift (siehe oben).
            raw = _ollama_chat(native_base, config["model"], prompt, config.get("api_key", ""))
        else:
            from openai import OpenAI
            client = OpenAI(
                base_url=config["base_url"],
                api_key=config["api_key"],
                timeout=10,
            )
            response = client.chat.completions.create(
                model=config["model"],
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                # max_tokens includes the hidden reasoning field: glm-5.3-flash "thinks"
                # even with think:false (reasoning moved to separate field, but tokens
                # still count). 800 was exhausted by reasoning alone on long texts ->
                # empty content -> JSON parse fail. 4000 verified 29.08 (worst-case
                # reasoning beobachtet). Unused budget costs nothing.
                max_tokens=4000,
                extra_body={"think": False},
                timeout=30,
            )
            if response.choices:
                raw = response.choices[0].message.content or ""

        raw = raw.strip()
        if "```" in raw:
            match = re.search(r"```(?:json|JSON)?\s*(.*?)```", raw, re.DOTALL)
            if match:
                raw = match.group(1).strip()

        data = json.loads(raw)

        # The model can return any JSON shape (a list, a string, null, ...).
        # Only a dict has the "entities"/"relationships" keys — anything else
        # must be treated as an empty extraction, not crash on .get().
        if not isinstance(data, dict):
            logger.warning(
                "EntityExtractor: LLM returned %s, not a JSON object - ignoring",
                type(data).__name__,
            )
            return ExtractionResult([], [])

        entities = []
        raw_entities = data.get("entities")
        if not isinstance(raw_entities, list):
            raw_entities = []
        # W33-1(b): every entry is parsed on its OWN. The single outer
        # `except Exception` around the whole parse/normalise block meant one
        # malformed entry discarded ALL already-successfully parsed entities
        # and relationships — now only the failing entry is logged + skipped.
        for e in raw_entities:
            try:
                if not isinstance(e, dict):
                    continue
                name_raw = e.get("name")
                name = name_raw.strip() if isinstance(name_raw, str) else ""
                if not name:
                    continue
                # Untrusted field types: fall back to safe defaults instead of
                # letting a non-str type / non-dict attributes / out-of-range
                # confidence propagate into Entity (whose own clamping would
                # raise TypeError on a string).
                entity_type = e.get("type", "concept")
                if not isinstance(entity_type, str) or not entity_type.strip():
                    entity_type = "concept"
                attrs = e.get("attributes", {})
                if not isinstance(attrs, dict):
                    attrs = {}
                conf = e.get("confidence", 0.8)
                if not isinstance(conf, (int, float)) or isinstance(conf, bool):
                    conf = 0.8
                conf = max(0.0, min(1.0, float(conf)))
                entities.append(Entity(
                    name=name[:200],
                    entity_type=entity_type,
                    attributes=attrs,
                    confidence=conf,
                ))
            except Exception as entry_exc:
                # W33-1(b): only THIS entry is lost, the already parsed ones
                # survive (an entry dict is attacker/model controlled, so any
                # field type can blow up the Entity constructor).
                logger.warning(
                    "EntityExtractor: skipping malformed entity entry: %s",
                    entry_exc,
                )

        relationships = []
        entity_names = {e.name.lower() for e in entities}
        raw_relationships = data.get("relationships")
        if not isinstance(raw_relationships, list):
            raw_relationships = []
        for r in raw_relationships:
            try:
                if not isinstance(r, dict):
                    continue
                source_raw = r.get("source")
                target_raw = r.get("target")
                if not isinstance(source_raw, str) or not isinstance(target_raw, str):
                    continue
                source = source_raw.strip()
                target = target_raw.strip()
                if not source or not target:
                    continue
                # Only keep relationships between extracted entities
                if source.lower() not in entity_names or target.lower() not in entity_names:
                    continue
                relation = r.get("relation", "connected_to")
                # W33-1(a): type-check before the RELATION_TYPES membership
                # test — an unhashable relation (dict/list) raises TypeError
                # there and used to kill the whole parse.
                if not isinstance(relation, str) or relation not in RELATION_TYPES:
                    continue
                conf = r.get("confidence", 0.7)
                if not isinstance(conf, (int, float)) or isinstance(conf, bool):
                    conf = 0.7
                conf = max(0.0, min(1.0, float(conf)))
                relationships.append(Relationship(
                    source=source[:200],
                    target=target[:200],
                    relation=relation,
                    confidence=conf,
                ))
            except Exception as entry_exc:
                # W33-1(b): per-entry isolation — one broken relationship must
                # not discard the entities/relationships already parsed.
                logger.warning(
                    "EntityExtractor: skipping malformed relationship entry: %s",
                    entry_exc,
                )

        # Same cap + pairwise endpoint consistency as the heuristic path:
        # dedupe by name (case-insensitive), cap entities at 10, then keep at
        # most 8 relationships whose BOTH endpoints survived the entity cap.
        deduped: List[Entity] = []
        seen_entity_names: set = set()
        for e in entities:
            key = e.name.lower()
            if key in seen_entity_names:
                continue
            seen_entity_names.add(key)
            deduped.append(e)
            if len(deduped) >= 10:
                break
        kept_names = {e.name.lower() for e in deduped}
        entities = deduped
        relationships = [
            r for r in relationships
            if r.source.lower() in kept_names and r.target.lower() in kept_names
        ][:8]

        logger.info(
            "EntityExtractor: LLM extracted %d entities, %d relationships",
            len(entities), len(relationships),
        )
        _note_health(hermes_home, ok=True, n_ent=len(entities), n_rel=len(relationships))
        return ExtractionResult(entities, relationships)

    except Exception as exc:
        _note_health(hermes_home, ok=False, grund=str(exc))
        logger.warning(
            "EntityExtractor: FALLBACK auf Heuristik (LLM-Extraktion fehlgeschlagen, "
            "0 Beziehungen): %s", exc,
        )
        return ExtractionResult([], [])


# ─── Heuristic Extraction (fallback, always works) ──────────────────────────

# Pattern-based entity extraction
_IP_PATTERN = re.compile(
    r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?::\d+)?)\b"
)
_URL_PATTERN = re.compile(
    r"\b(https?://[^\s<>\"]+\S)"
)
_VERSION_PATTERN = re.compile(
    r"\b(v?\d+\.\d+(?:\.\d+)?)\b"
)
# Device patterns: known device keywords
_DEVICE_KEYWORDS = re.compile(
    r"\b(?:Wallbox|Thermostat|Sensor|Switch|Camera|Lock|Speaker|TV|Dongle|Hub|"
    r"Raspberry|Mac Mini|Server|NAS|Router|Modem|Printer|Dock|Display)\b",
    re.IGNORECASE,
)
# Service patterns: known service keywords
_SERVICE_KEYWORDS = re.compile(
    r"\b(?:Home Assistant|Qdrant|Ollama|OpenClaw|Hermes|Nexus|Telegram|Discord|"
    r"Spotify|Docker|PostgreSQL|Redis|Nginx|Caddy|Vault|Paperless|ZimaOS|"
    r"Reev|Tuya|Shelly|Tado|Blink|Matter)\b",
    re.IGNORECASE,
)
# Protocol patterns
_PROTOCOL_KEYWORDS = re.compile(
    r"\b(?:OCPP\s*\d\.\d|Matter|Zigbee|Z-Wave|WiFi|Bluetooth|Thread|"
    r"MQTT|HTTP|HTTPS|WebSocket|gRPC|REST|SOAP)\b",
    re.IGNORECASE,
)
# Location patterns
_LOCATION_KEYWORDS = re.compile(
    r"\b(?:Musterstadt|Wohnung|Haus|Keller|Garage|Garten|Schlafzimmer|"
    r"Wohnzimmer|Kueche|Buero|Badezimmer|Dachboden)\b",
    re.IGNORECASE,
)

# Relationship indicators
_CONNECTS_PATTERN = re.compile(
    r"(?:connect(?:ed)?(?:_to|s_to|s)?|verbunden|verbindet|an\b|auf)\s+",
    re.IGNORECASE,
)
_RUNS_ON_PATTERN = re.compile(
    r"(?:lauft|laeuft|runs?|hosted|deployed|installed?)\s+(?:auf|on|im|in|bei)\s+",
    re.IGNORECASE,
)
_MANAGES_PATTERN = re.compile(
    r"(?:managed?|verwaltet|controls?|steuert)\s+",
    re.IGNORECASE,
)


def _heuristic_extract_entities(text: str) -> ExtractionResult:
    """Pattern-based entity extraction. Always works, no external deps."""
    entities: List[Entity] = []
    relationships: List[Relationship] = []
    seen_names: set = set()

    # Extract devices
    for m in _DEVICE_KEYWORDS.finditer(text):
        name = m.group()
        key = name.lower()
        if key not in seen_names:
            # Try to get context around the match for a fuller name
            start = max(0, m.start() - 20)
            end = min(len(text), m.end() + 30)
            context = text[start:end]
            # Extract IP if nearby
            attrs: Dict[str, Any] = {}
            nearby_ips = _IP_PATTERN.findall(context)
            if nearby_ips:
                attrs["ip"] = nearby_ips[0]
            entities.append(Entity(name=name, entity_type="device", attributes=attrs))
            seen_names.add(key)

    # Extract services
    for m in _SERVICE_KEYWORDS.finditer(text):
        name = m.group()
        key = name.lower()
        if key not in seen_names:
            entities.append(Entity(name=name, entity_type="service"))
            seen_names.add(key)

    # Extract protocols
    for m in _PROTOCOL_KEYWORDS.finditer(text):
        name = m.group()
        key = name.lower()
        if key not in seen_names:
            entities.append(Entity(name=name, entity_type="protocol"))
            seen_names.add(key)

    # Extract locations
    for m in _LOCATION_KEYWORDS.finditer(text):
        name = m.group()
        key = name.lower()
        if key not in seen_names:
            entities.append(Entity(name=name, entity_type="location"))
            seen_names.add(key)

    # Infer relationships from patterns
    entity_names = {e.name.lower(): e for e in entities}

    # Wire URL / version attributes (Nr 456): _URL_PATTERN and _VERSION_PATTERN
    # were compiled but never applied, so a fact like "Home Assistant laeuft auf
    # http://ha.local:8123 (2024.6)" lost its URL/version. Each hit is attached
    # to the nearest entity as an attribute — same before/after window and
    # ``_find_nearest_entity`` helper the relationship inference below uses
    # (before wins when both sides have one). A hit with no nearby entity is
    # DROPPED: this heuristic returns entities, not standalone facts, so there
    # is nowhere else to put it. Version matches inside an IP are skipped —
    # "192.168.1" must not become the version of a device whose real address
    # is "192.168.x.x" (the IP is captured separately as "ip").
    ip_spans = [m.span() for m in _IP_PATTERN.finditer(text)]
    for pattern, attr in ((_URL_PATTERN, "url"), (_VERSION_PATTERN, "version")):
        for m in pattern.finditer(text):
            if attr == "version" and any(
                start <= m.start() and m.end() <= end for start, end in ip_spans
            ):
                continue
            before = text[max(0, m.start() - 50):m.start()]
            after = text[m.end():m.end() + 50]
            owner = _find_nearest_entity(before, entity_names, reverse=True) \
                or _find_nearest_entity(after, entity_names)
            if owner:
                entity_names[owner.lower()].attributes.setdefault(attr, m.group(1))

    # "X runs on Y" / "X laeuft auf Y"
    for m in _RUNS_ON_PATTERN.finditer(text):
        # Find entity before and after the pattern
        before = text[max(0, m.start() - 50):m.start()].strip()
        after = text[m.end():m.end() + 50].strip()
        before_entity = _find_nearest_entity(before, entity_names, reverse=True)
        after_entity = _find_nearest_entity(after, entity_names)
        if before_entity and after_entity:
            relationships.append(Relationship(
                source=before_entity, target=after_entity,
                relation="runs_on", confidence=0.6,
            ))

    # "X manages Y" / "X verwaltet Y"
    for m in _MANAGES_PATTERN.finditer(text):
        before = text[max(0, m.start() - 50):m.start()].strip()
        after = text[m.end():m.end() + 50].strip()
        before_entity = _find_nearest_entity(before, entity_names, reverse=True)
        after_entity = _find_nearest_entity(after, entity_names)
        if before_entity and after_entity:
            relationships.append(Relationship(
                source=before_entity, target=after_entity,
                relation="manages", confidence=0.6,
            ))

    # "X connected to Y" / "X verbunden mit Y"
    for m in _CONNECTS_PATTERN.finditer(text):
        before = text[max(0, m.start() - 50):m.start()].strip()
        after = text[m.end():m.end() + 50].strip()
        before_entity = _find_nearest_entity(before, entity_names, reverse=True)
        after_entity = _find_nearest_entity(after, entity_names)
        if before_entity and after_entity and before_entity != after_entity:
            relationships.append(Relationship(
                source=before_entity, target=after_entity,
                relation="connected_to", confidence=0.5,
            ))

    # Cap results — PAIRWISE CONSISTENT (review fix MEDIUM :490): drop
    # relationships whose endpoints did not survive the entity cap, and
    # drop whole relationships (never half-refs) when the relationship cap
    # trims. Every returned relationship always points at returned entities.
    entities = entities[:10]
    kept_names = {e.name for e in entities}
    relationships = [
        r for r in relationships
        if r.source in kept_names and r.target in kept_names
    ][:8]

    if entities:
        logger.info(
            "EntityExtractor: heuristic extracted %d entities, %d relationships",
            len(entities), len(relationships),
        )

    return ExtractionResult(entities, relationships)


def _find_nearest_entity(
    text: str,
    entity_names: Dict[str, Entity],
    reverse: bool = False,
) -> Optional[str]:
    """Find the nearest entity name in the given text.

    Whole-word matching only (word boundaries, case-insensitive) — no
    substring matches. A bare word like "Main" must not match the entity
    "Main Street": substring matching created relationships to entities
    that were never actually mentioned.
    """
    if not text or not entity_names:
        return None
    best_name: Optional[str] = None
    best_pos: Optional[int] = None
    for name, entity in entity_names.items():
        if not name:
            continue
        # (?<!\w) / (?!\w) enforce whole-word boundaries; re.IGNORECASE
        # makes the match case-insensitive.
        pattern = r"(?<!\w)" + re.escape(name) + r"(?!\w)"
        for m in re.finditer(pattern, text, re.IGNORECASE):
            if best_pos is None:
                closer = True
            elif reverse:
                # "before"-window: nearest entity is closest to the window end
                closer = m.start() > best_pos
            else:
                # "after"-window: nearest entity is closest to the start
                closer = m.start() < best_pos
            if closer:
                best_pos = m.start()
                best_name = entity.name
    return best_name


# ─── Public API ──────────────────────────────────────────────────────────────

def evidence_sentence(text: str, name: str, max_chars: int = 280) -> str:
    """Der Satz aus dem Quelltext, in dem der Name vorkommt.

    Ein Etikett ("concept: Heizöl") beantwortet keine Frage; der Satz, aus dem
    es stammt, schon. Ohne dieses Feld warfen Extraktion und Speicherung genau
    die Information weg, die den Treffer nuetzlich macht.
    """
    needle = (name or "").strip().lower()
    if not needle or not text:
        return ""
    for chunk in re.split(r"(?<=[.!?])\s+|\n+", text):
        flat = " ".join(chunk.split())
        if needle in flat.lower():
            if len(flat) <= max_chars:
                return flat
            at = flat.lower().find(needle)
            start = max(0, at - max_chars // 3)
            window = flat[start:start + max_chars].strip()
            return ("…" if start else "") + window + "…"
    return ""


def attach_evidence(result: "ExtractionResult", text: str) -> "ExtractionResult":
    """Fuellt ``evidence`` fuer jede Entitaet, die es noch nicht hat."""
    for entity in getattr(result, "entities", []) or []:
        if not getattr(entity, "evidence", ""):
            try:
                entity.evidence = evidence_sentence(text, entity.name)
            except Exception:  # fail-open: Beweis ist eine Zugabe, kein Muss
                pass
    return result


def extract_entities(
    text: str,
    hermes_home: str = "",
) -> ExtractionResult:
    """Extract entities and relationships from text.

    Tries LLM extraction first, falls back to heuristic.
    Returns an ExtractionResult with entities and relationships.
    """
    if not text or not text.strip():
        return ExtractionResult([], [])

    # Try LLM first
    if hermes_home:
        try:
            result = _llm_extract_entities(text, hermes_home)
            if not result.is_empty():
                return attach_evidence(result, text)
        except Exception as exc:
            logger.warning("EntityExtractor: LLM path failed: %s", exc)

    # Fallback to heuristic
    return attach_evidence(_heuristic_extract_entities(text), text)