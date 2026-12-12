"""
Hybrid Retrieval — BM25 + Vector + Reciprocal Rank Fusion.

Defense against RAG poisoning: BM25 catches keyword-exact matches,
vector search catches semantics, RRF merges both with source-tier boosting.

Based on: "I Compared 5 RAG Poisoning Defenses — Only 2 Actually Work"

Usage:
    from nexus.retrieval import HybridRetriever

    retriever = HybridRetriever(qdrant_host="localhost", qdrant_port=6333)
    retriever.index_memories()                         # build BM25 index
    results = retriever.search("fallback routing")     # hybrid search

Requirements: bm25s (pip install bm25s)
"""

from __future__ import annotations
import json, logging, os, re

from nexus.config import is_success
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from nexus.config import get_collection

log = logging.getLogger("nexus.retrieval")

if TYPE_CHECKING:
    from nexus.graph.graph import SkillGraph

try:
    import bm25s
    HAS_BM25 = True
except ImportError:
    HAS_BM25 = False

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

try:
    from sentence_transformers import CrossEncoder
    HAS_CROSS_ENCODER = True
except ImportError:
    HAS_CROSS_ENCODER = False

# Lazy-loaded global Cross-Encoder model (load once, reuse across queries)
_CROSS_ENCODER_MODEL = None

def _get_cross_encoder() -> "CrossEncoder | None":
    """Load the Cross-Encoder model once globally and return it."""
    global _CROSS_ENCODER_MODEL
    if _CROSS_ENCODER_MODEL is None and HAS_CROSS_ENCODER:
        try:
            _CROSS_ENCODER_MODEL = CrossEncoder(
                "cross-encoder/ms-marco-MiniLM-L-12-v2"
            )
        except Exception:
            _CROSS_ENCODER_MODEL = False  # Sentinel: don't retry
    return _CROSS_ENCODER_MODEL if _CROSS_ENCODER_MODEL else None


# ── Source Tiers (Poisoning Defense) ────────────────────────────────────────

SOURCE_TIERS = {
    "tier1": {  # Highest trust — agent itself, user, config, official docs
        "keywords": ["agent", "user", "hermes-config", "official", "skill"],
        "boost": 1.2,
        "emoji": "🟢",
    },
    "tier2": {  # Medium trust — curated sources
        "keywords": ["medium", "arxiv", "hacker-news", "github", "youtube"],
        "boost": 1.0,
        "emoji": "🟡",
    },
    "tier3": {  # Low trust — uncurated sources
        "keywords": ["reddit", "twitter", "forum", "unknown"],
        "boost": 0.8,
        "emoji": "🔴",
    },
}

def _resolve_tier(content: str, metadata: dict | None = None) -> tuple[str, float]:
    """Resolve source tier from metadata (preferred) or content keywords (fallback).

    If a ``source_tier`` field is present in metadata (e.g. "tier1"), use it directly.
    Otherwise fall back to keyword matching in the content string.
    """
    if metadata and "source_tier" in metadata:
        tier_name = metadata["source_tier"]
        if tier_name in SOURCE_TIERS:
            return tier_name, SOURCE_TIERS[tier_name]["boost"]
    # Fallback: keyword matching.
    # Wortgrenzen statt Substring (Review-Fund 10.10.2026): die Keywords waren
    # früher die Eigennamen eines einzelnen Deployments und trafen als Substring
    # praktisch nie versehentlich. Die generischen Begriffe "agent"/"user"
    # dagegen stecken in häufigen Wörtern — "user_agent" oder "TODO agent
    # Remember" hätten jede beliebige Notiz auf tier1 (Boost 1.2, grünes
    # Vertrauens-Label) gehoben und damit die Poisoning-Abwehr verwässert.
    # `\b` verlangt das Wort als Ganzes.
    text = content.lower()
    for tier_name, cfg in SOURCE_TIERS.items():
        if any(re.search(rf"\b{re.escape(kw)}\b", text) for kw in cfg["keywords"]):
            return tier_name, cfg["boost"]
    return "tier3", SOURCE_TIERS["tier3"]["boost"]

RRF_K = 60  # Reciprocal Rank Fusion constant

# Untergrenze fuer den Kandidatenpool (16.11.2026). Ohne sie haengt die
# Grundgesamtheit an der Ausgabegrenze: Bei top_k=5 wurden nur 10 Kandidaten
# geholt, und die waren oft fuer den Aufrufer unsichtbar (fremde Sitzungs-
# protokolle) — nach dem Aussieben blieb nichts. Mit Boden ist das Ergebnis
# fuer eine kleine Grenze der Anfang des Ergebnisses fuer eine grosse.
POOL_FLOOR = 100

# Abdeckungsregel (16.11.2026, nach Beratung): Wer den Text eines Eintrags
# woertlich abfragt, soll ihn oben finden — auch wenn ein anderer Eintrag in
# beiden Trefferlisten steht und die Rangfusion gewinnt. Die Regel ist ein
# AUSLOESER, kein Gewicht: Deckt genau ein Eintrag alle Terme der Abfrage ab,
# rueckt er auf Platz 1. Sonst bleibt die Reihenfolge unveraendert, damit
# umformulierte Fragen nicht schlechter werden.
#
# Schwelle statt Stoppwortliste: Die Regel feuert nur, wenn die Abfrage
# mindestens zwei TERME MIT HOHER AUSSAGEKRAFT enthaelt — definiert ueber den
# eigenen Bestand (ein Term, der in hoechstens 5 Prozent der Eintraege
# vorkommt). Damit fallen "du", "den", "ist" und "the" von selbst heraus,
# ohne sprachabhaengige Wortlisten, und eine Abfrage aus lauter Fuellwoertern
# loest die Regel nicht aus.
COVERAGE_RARE_DF_RATIO = 0.05
COVERAGE_MIN_RARE_TERMS = 2


def _coverage_normalize(text: str) -> str:
    """Schreibvarianten aufeinander abbilden — keine Tippfehler-Toleranz.

    Deterministisch dieselbe Abbildung fuer Abfrage und Eintraege: Unicode
    normalisieren, Kleinschreibung, Eszett zu ss, Umlaute zu ae/oe/ue,
    Satzzeichen zu Leerzeichen. "scheiss" und "scheiß" sind damit derselbe
    Term; ein echter Tippfehler bleibt es und wird NICHT geglaettet.
    """
    import unicodedata

    klar = unicodedata.normalize("NFKC", text or "").lower()
    klar = klar.replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    for zeichen in ",.;:!?()[]{}\"'`´„“”‚‘’<>|/\\-_=+*&%$#@~^°":
        klar = klar.replace(zeichen, " ")
    return " ".join(klar.split())


def _coverage_terms(text: str) -> list[str]:
    return _coverage_normalize(text).split()
# Wie stark die woertliche Liste zaehlt, wenn ihr Spitzenreiter deutlich vor
# dem Zweiten liegt (seltene Woerter, Kennung, Zitat). Sonst gilt 1.0 fuer
# beide Seiten. Gemessen 16.11.2026: ein wortgleicher Treffer verlor gegen
# einen inhaltlich aehnlichen, weil beide exakt denselben Fusionswert hatten.
LEXICAL_WEIGHT_STRONG = 1.5
LEXICAL_CLEAR_RATIO = 2.0

# Kennungs-Abfragen (16.11.2026): Eine nackte Zahl oder Adresse hat keine
# Bedeutung, die man suchen koennte — die Vektorsuche liefert trotzdem einen
# Ersten, und der bekam denselben Fusionswert wie der richtige woertliche
# Treffer. Bei "9122" stand deshalb ein Eintrag ohne die Zahl vorn.
IDENTIFIER_MAX_WORDS = 3
IDENTIFIER_PATTERN = re.compile(
    r"(\d{4,}"                      # vier und mehr Ziffern
    r"|[0-9a-f]{8,}"                # Hex-Gruppen wie 5a44b1c2
    r"|[\w.-]*[.:][\w.:/-]*\d"      # Adresse oder Pfad mit Ziffer
    r"|\w+(?:[.:]\w+){2,})",        # Punkt-/Doppelpunkt-Name ohne Ziffer, z.B. ai.nexus.serve
    re.IGNORECASE,
)


def _timestamp_sort_key(point: dict) -> str:
    """Uniform sort key for points that may carry an ISO timestamp.

    W31-5: the previous key was ``payload.get("timestamp", 0)`` — an ISO
    *string* on some points and the *int* 0 on others. As soon as a bucket
    mixed both, ``list.sort`` compared str with int and raised TypeError.
    Everything normalizes to a string here; a missing/unusable timestamp
    becomes "" (a floor that sorts deterministically before real ISO values).
    """
    payload = point.get("payload")
    ts = payload.get("timestamp") if isinstance(payload, dict) else None
    return ts if isinstance(ts, str) and ts else ""


def _session_bucket(payload: dict, point_id: str) -> str:
    """Session-graph bucket key for one corpus id.

    W31-6: a missing ``session_id`` used to fall back to the payload ``type``
    ("memory"/"turn"), so every session-less memory collapsed into ONE bucket
    and the session graph glued unrelated memories together. A genuinely set
    session_id keeps its shared bucket; anything else gets a per-point bucket
    and stays standalone.
    """
    sid = payload.get("session_id") if isinstance(payload, dict) else None
    if isinstance(sid, str) and sid:
        return f"session:{sid}"
    return f"point:{point_id}"


def _excluded_sources() -> set[str]:
    """Herkunftsklassen, die nur auf Zuruf gesucht werden (Belege, nicht Gedaechtnis).

    Konfiguration: NEXUS_RECALL_EXCLUDE_SOURCES als Komma-Liste, Vorgabe leer.
    Belege (Paperless) sollen weder im Wortindex noch im Vektorvorrat des
    Gedaechtnisses stehen: Sie belegen sonst Plaetze im 20er-Fenster, fuer das
    sie nicht gedacht sind, und verdraengen die wenigen Fakten, die zaehlen.
    """
    raw = os.environ.get("NEXUS_RECALL_EXCLUDE_SOURCES", "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _memory_filter() -> dict:
    """Nur Gedaechtnis-Punkte: type=memory, ohne konfigurierte Beleg-Quellen."""
    condition: dict = {"must": [{"key": "type", "match": {"value": "memory"}}]}
    excluded = _excluded_sources()
    if excluded:
        condition["must_not"] = [{"key": "source", "match": {"value": s}} for s in sorted(excluded)]
    return condition


class HybridRetriever:
    """Hybrid BM25 + Vector search with RRF and source-tier boosting."""

    # Entity extraction patterns: (regex, type_label)
    # Used for entity-aware retrieval boosting (v2.5.0)
    _ENTITY_STOPWORDS: set[str] = {
        "the", "a", "an", "in", "on", "at", "to", "for", "of", "with",
        "and", "or", "but", "not", "this", "that", "was", "were", "had",
        "been", "have", "has", "did", "got", "get", "went", "gone",
        "going", "come", "came", "coming", "said", "tell", "told",
        "like", "just", "also", "very", "then", "than", "now", "some",
        "from", "about", "into", "over", "after", "before",
        "called", "named", "known", "asked",
        "recommended", "suggested", "mentioned",
        "goes", "go",
        "think", "thought", "know", "knew", "want", "wanted",
        "need", "needed", "use", "used", "using",
    }

    _ENTITY_PATTERNS: list[tuple[str, str]] = [
        # Dates and temporal markers
        (r'\b(?:yesterday|today|tomorrow|tonight|last\s+\w+|next\s+\w+)\b', 'DATE'),
        (r'\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b', 'DATE'),
        (r'\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\b', 'DATE'),
        (r'\b\d{4}-\d{2}-\d{2}\b', 'DATE'),  # ISO dates
        # Names: two consecutive capitalized words (common in conversations)
        (r'\b[A-Z][a-z]+\s+[A-Z][a-z]+\b', 'PERSON'),
        # Technical terms / brands (common in LoCoMo conversations)
        (r'\b(?:iPhone|Android|Windows|MacOS|Linux|Python|JavaScript|React|Node|Docker|AWS|Google|Apple|Microsoft|Amazon|Netflix|Spotify|Tesla)\b', 'PRODUCT'),
        # Location patterns
        (r'\b(?:New York|Los Angeles|San Francisco|London|Paris|Berlin|Tokyo|Sydney|Chicago|Boston|Seattle|Austin)\b', 'LOCATION'),
    ]

    # Entity types whose pattern relies on capitalization. Matching these with
    # re.IGNORECASE neutralizes the constraint (e.g. "quick brown" becomes a
    # PERSON) and floods _entity_index with spurious entities (H235).
    _CASE_SENSITIVE_ENTITY_TYPES: set[str] = {"PERSON"}

    def __init__(
        self,
        qdrant_host: str = "localhost",
        qdrant_port: int = 6333,
        collection_name: Optional[str] = None,
        skillgraph: "SkillGraph | None" = None,
        vector_name: Optional[str] = None,
    ) -> None:
        collection_name = get_collection(collection_name)
        if not HAS_BM25:
            raise ImportError("bm25s is required: pip install bm25s")

        self.qdrant_url = f"http://{qdrant_host}:{qdrant_port}"
        self.collection = collection_name
        self._vector_name = vector_name
        self._skillgraph = skillgraph  # Optional for graph_boost
        self._ids = []
        self._texts = []
        # Original-cased texts, parallel to ``_texts`` (which is lowercased for
        # BM25). Entity extraction needs the real capitalization: PERSON
        # matching is case-sensitive (H235).
        self._texts_raw: list[str] = []
        self._chunk_graph: dict[str, set[str]] = {}  # chunk_id → set of session-neighbor ids
        self._chunk_text_lookup: dict[str, str] = {}  # chunk_id → text (for graph expansion)
        self._entity_index: dict[str, set[str]] = {}  # entity_key → set of chunk_ids
        # Reverse lookup chunk_id → set[entity_key], built once in
        # ``_rebuild_aux_indexes`` so ``_entity_boost`` is O(results) instead of
        # O(results × entities) (H233).
        self._entity_index_reverse: dict[str, set[str]] = {}
        self._bm25 = None
        # Dokumenthaeufigkeit fuer die Abdeckungsregel (16.11.2026) — gefuellt
        # in _rebuild_aux_indexes(), leer heisst: Regel feuert nicht.
        self._df = None
        self._doc_count = 0
        # Zurueckgezogene Eintraege (deprecated/rolled_back) — sie bleiben im
        # Index, damit die Zeitpunkt-Abfrage (as_of) sie findet, zaehlen aber
        # bei der Abdeckungsregel nicht als sichtbarer Volltreffer.
        self._suppressed_ids: set[str] = set()

        # Try to load cached BM25 index
        self._index_dir = Path.home() / ".hermes" / "nexus-bm25"
        self._load_bm25_cache()

    # ── Indexing ────────────────────────────────────────────────────────────

    def search(self, query: str, query_vector=None, top_k: int = 10, **kwargs):
        """Compatibility shim — delegates to search_hybrid.
        
        The MCP server calls .search() — this bridges to the actual impl.
        """
        return self.search_hybrid(query, query_vector=query_vector, top_k=top_k, **kwargs)

    def index_memories(
        self,
        window_size: int = 3,
        chunk_turns: bool = True,
    ) -> dict:
        """Pull all memories from Qdrant and build BM25 index (full rebuild).

        Supports conversation-aware chunking: consecutive ``type=turn`` points
        from the same session are grouped into sliding windows of ``window_size``
        turns (1-turn overlap). This improves Recall by +4-5% on conversational
        data vs treating each turn as an independent document.

        Args:
            window_size: Number of consecutive turns per chunk (default 3).
            chunk_turns: If True, group consecutive turn points into windows.

        Returns:
            dict with stats: {indexed, bm25_built, collection}
        """
        if not HAS_REQUESTS:
            raise ImportError("requests is required: pip install requests")

        # Scroll all points from Qdrant
        points = []
        offset = None
        while True:
            body = {"limit": 100, "with_payload": True}
            # next_page_offset is a point ID, not a page counter: for a
            # collection with integer IDs a legitimate offset of 0 is falsy
            # and would truncate the index. Compare against None instead.
            if offset is not None:
                body["offset"] = offset
            r = requests.post(
                f"{self.qdrant_url}/collections/{self.collection}/points/scroll",
                json=body, timeout=10,
            )
            r.raise_for_status()
            data = r.json().get("result", {})
            batch = data.get("points", [])
            if not batch:
                break
            points.extend(batch)
            offset = data.get("next_page_offset")
            if offset is None:
                break

        excluded = _excluded_sources()
        if excluded:
            points = [
                p for p in points
                if str(((p.get("payload") or {}).get("source") or "")).strip().lower() not in excluded
            ]

        self._ids = []
        self._texts = []
        self._texts_raw = []
        # Maps every corpus id (chunk:: id or raw point id) to its session.
        # The session graph is built on THESE ids so graph expansion matches
        # the ids that actually end up in results (H234).
        id_session: dict[str, str] = {}

        if chunk_turns and window_size > 1:
            # Conversation-aware chunking: group consecutive turn-points
            # by session into sliding windows, keep memory-points as-is
            turn_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
            memory_points = []

            for p in points:
                payload = p.get("payload", {})
                ptype = payload.get("type", "")
                if ptype == "turn":
                    sid = str(payload.get("session_id", f"turn_{p.get('id', '')}"))
                    turn_buckets[sid].append(p)
                else:
                    memory_points.append(p)

            # Process turn buckets into chunks
            for sid, turn_points in turn_buckets.items():
                # W31-5: uniform key — see _timestamp_sort_key.
                turn_points.sort(key=_timestamp_sort_key)

                # Extract texts
                turn_texts = []
                turn_ids = []
                for p in turn_points:
                    payload = p.get("payload", {})
                    text = f"{payload.get('user_content', '')} → {payload.get('assistant_content', '')}"
                    if text.strip(" →"):
                        turn_texts.append(text)
                        turn_ids.append(str(p.get("id", "")))

                # Sliding window: window_size turns, 1-turn overlap
                n = len(turn_texts)
                if n <= window_size and turn_texts:
                    chunk_text = "\n".join(turn_texts)
                    chunk_id = f"chunk::{sid}::0-{n-1}::turns"
                    self._ids.append(chunk_id)
                    self._texts.append(chunk_text.lower())
                    self._texts_raw.append(chunk_text)
                    id_session[chunk_id] = f"session:{sid}"
                else:
                    for start in range(0, n - window_size + 1):
                        window_texts = turn_texts[start:start + window_size]
                        window_ids = turn_ids[start:start + window_size]
                        chunk_text = "\n".join(window_texts)
                        chunk_id = f"chunk::{sid}::{start}-{start+window_size-1}::turns"
                        self._ids.append(chunk_id)
                        self._texts.append(chunk_text.lower())
                        self._texts_raw.append(chunk_text)
                        id_session[chunk_id] = f"session:{sid}"

            # Memory points stay as-is
            for p in memory_points:
                pid = p.get("id", "")
                payload = p.get("payload", {})
                text = payload.get("content", "")
                if not isinstance(text, str):
                    text = str(text) if text else ""
                if not text:
                    text = f"{payload.get('user_content', '')} → {payload.get('assistant_content', '')}"
                pid_str = str(pid)
                self._ids.append(pid_str)
                self._texts.append(text.lower())
                self._texts_raw.append(text)
                # W31-6: real session_id keeps its shared bucket; no session →
                # its own per-point bucket (never the blanket `type` fallback).
                id_session[pid_str] = _session_bucket(payload, pid_str)
        else:
            # Original behavior: each point = one document
            for p in points:
                pid = p.get("id", "")
                payload = p.get("payload", {})
                text = payload.get("content", "")
                if not isinstance(text, str):
                    text = str(text) if text else ""
                if not text:
                    text = f"{payload.get('user_content', '')} → {payload.get('assistant_content', '')}"
                pid_str = str(pid)
                self._ids.append(pid_str)
                self._texts.append(text.lower())
                self._texts_raw.append(text)
                # W31-6: real session_id keeps its shared bucket; no session →
                # its own per-point bucket (never the blanket `type` fallback).
                id_session[pid_str] = _session_bucket(payload, pid_str)

        # Build auxiliary indexes (chunk text lookup, session chunk graph,
        # entity index) from the freshly built corpus.
        self._rebuild_aux_indexes(points=points, id_session=id_session)

        # Build BM25 index
        if self._texts:
            corpus_tokens = bm25s.tokenize(self._texts)
            self._bm25 = bm25s.BM25()
            self._bm25.index(corpus_tokens)
            self._save_bm25_cache()

        return {
            "indexed": len(self._ids),
            "bm25_built": self._bm25 is not None,
            "collection": self.collection,
        }

    def _rebuild_aux_indexes(
        self,
        points: list[dict[str, Any]] | None = None,
        id_session: dict[str, str] | None = None,
    ) -> None:
        """Rebuild the auxiliary indexes from the current local corpus.

        Rebuilds ``_chunk_text_lookup``, ``_entity_index`` and its reverse map
        from ``self._ids``/``self._texts`` and the session ``_chunk_graph``.

        Args:
            points: Qdrant points including payloads. Only available in the
                full ``index_memories()`` path. In the incremental/cache paths
                this is ``None`` — the session graph cannot be derived without
                session metadata, so ``_chunk_graph`` is left empty (honest
                state: ``graph_expand`` skips) rather than serving stale data.
            id_session: Optional ``corpus_id → session`` map built alongside the
                corpus in ``index_memories()``. Preferred over ``points``: it
                keys the graph on the SAME ids that land in ``self._ids``
                (chunk:: ids when conversation-aware chunking is on) instead of
                raw Qdrant point ids, which results never match (H234).
        """
        # chunk_id → text (always derivable from the local corpus)
        self._chunk_text_lookup = {
            str(pid): txt for pid, txt in zip(self._ids, self._texts)
        }

        # Dokumenthaeufigkeit je Term (16.11.2026) — Grundlage der
        # Abdeckungsregel. Gezaehlt wird je Dokument EINMAL (nicht jedes
        # Vorkommen), mit derselben Normalisierung wie die Abfrage, sonst
        # zaehlt der Bestand andere Woerter als die Frage. Kosten: einmal pro
        # Indexaufbau, nicht pro Abfrage.
        from collections import Counter as _Counter

        self._df = _Counter()
        self._doc_count = 0
        for _txt in self._texts:
            _terme = set(_coverage_terms(_txt))
            if not _terme:
                continue
            self._doc_count += 1
            for _t in _terme:
                self._df[_t] += 1

        # Zurueckgezogene Eintraege sammeln (16.11.2026): Sie bleiben im Index
        # (die Zeitpunkt-Abfrage braucht sie), zaehlen aber nicht als
        # sichtbarer Volltreffer. Ohne diesen Schritt findet die
        # Abdeckungsregel bei einem Text mit zurueckgezogenem Zwilling immer
        # ZWEI Volltreffer und feuert nie — gemessen am 16.11.2026.
        self._suppressed_ids = set()
        for _p in (points or []):
            _pl = _p.get("payload") or {}
            if _pl.get("lifecycle_status") in ("deprecated", "rolled_back"):
                _pid = str(_p.get("id") or "")
                if _pid:
                    self._suppressed_ids.add(_pid)
                    self._suppressed_ids.add(f"chunk::{_pid}")

        # Session chunk graph — keyed on the corpus ids (H234).
        self._chunk_graph = {}
        session_groups: dict[str, list[str]] = {}
        if id_session is not None:
            for cid in self._ids:
                sid = id_session.get(cid)
                if sid is None:
                    continue
                session_groups.setdefault(sid, []).append(cid)
        elif points:
            # Legacy path: derive groups from raw point payloads. Only used by
            # callers that supply points without an id_session map.
            for p in points:
                payload = p.get("payload", {})
                # W31-6: same bucket contract as the index_memories path.
                sid = _session_bucket(payload, str(p.get("id", "")))
                session_groups.setdefault(sid, []).append(str(p.get("id", "")))
        for sid, pids in session_groups.items():
            if len(pids) < 2:
                continue
            pset = set(pids)
            for pid in pids:
                self._chunk_graph[pid] = pset - {pid}

        # entity_key → set of chunk_ids, extracted from the local corpus.
        # Uses the retriever's own pattern extractor so the keys match the
        # query-side entities in ``_entity_boost``. Prefer the original-cased
        # text so the case-sensitive PERSON pattern can fire (H235).
        self._entity_index = {}
        raw_aligned = len(self._texts_raw) == len(self._ids)
        for i, cid in enumerate(self._ids):
            if raw_aligned:
                text = self._texts_raw[i]
            elif i < len(self._texts):
                text = self._texts[i]
            else:
                continue
            for e in self._extract_entities(text):
                self._entity_index.setdefault(e, set()).add(cid)

        # Reverse lookup so ``_entity_boost`` does not rebuild the
        # entity → chunk map for every ranked result (H233).
        self._entity_index_reverse = {}
        for entity_key, cids in self._entity_index.items():
            for cid in cids:
                self._entity_index_reverse.setdefault(cid, set()).add(entity_key)

    def index_from_texts(self, texts: list[str], ids: list[str]) -> dict:
        """Build BM25 index from a list of texts (no Qdrant needed).

        Useful for testing or offline use.
        """
        self._ids = ids
        self._texts = [t.lower() for t in texts]
        self._texts_raw = list(texts)

        # Rebuild the auxiliary indexes from the new corpus: without this,
        # _chunk_text_lookup/_entity_index/_chunk_graph keep pointing at the
        # previously loaded corpus, so graph_expand serves stale text and
        # entity_boost boosts ids that are no longer indexed.
        self._rebuild_aux_indexes()

        if self._texts:
            corpus_tokens = bm25s.tokenize(self._texts)
            self._bm25 = bm25s.BM25()
            self._bm25.index(corpus_tokens)

        return {"indexed": len(self._ids), "bm25_built": self._bm25 is not None}

    def update_index(
        self,
        memories_to_add: list[tuple[str, str]] | None = None,
        memories_to_remove: list[str] | None = None,
    ) -> dict:
        """Incrementally update the BM25 index without a full Qdrant scroll.

        Adds new memories and/or removes specified entries. BM25 is rebuilt
        from the updated internal corpus (no Qdrant round-trip). This is
        significantly faster than ``index_memories()`` which scrolls every
        point from Qdrant.

        Args:
            memories_to_add: List of ``(id, text)`` tuples to insert.
            memories_to_remove: List of IDs to remove from the index.

        Returns:
            dict with stats: {added, removed, total_ids, bm25_built}

        Raises:
            ImportError: If bm25s is not installed.
        """
        if not HAS_BM25:
            raise ImportError("bm25s is required: pip install bm25s")

        added = 0
        removed = 0
        to_add = memories_to_add or []
        to_remove = memories_to_remove or []

        # --- Handle removals: filter out removed IDs ---
        raw_aligned = len(self._texts_raw) == len(self._ids)
        if to_remove and self._ids:
            remove_set = set(to_remove)
            surviving_ids = []
            surviving_texts = []
            surviving_raw = []
            for i, pid in enumerate(self._ids):
                if pid not in remove_set:
                    surviving_ids.append(pid)
                    surviving_texts.append(self._texts[i] if i < len(self._texts) else "")
                    if raw_aligned:
                        surviving_raw.append(self._texts_raw[i])
            removed = len(self._ids) - len(surviving_ids)
            self._ids = surviving_ids
            self._texts = surviving_texts
            # If the sidecar had already drifted, drop it rather than keep a
            # misaligned copy (entity extraction falls back to the lowercased
            # corpus in that case).
            self._texts_raw = surviving_raw if raw_aligned else []

        # --- Handle additions ---
        if to_add:
            new_ids = []
            new_texts = []
            new_raw = []
            # Idempotenz: eine bereits indexierte ID darf NICHT ein zweites Mal
            # angehaengt werden. Vorher war das ein reines extend(), was jeden
            # Aufruf mit derselben ID zum Duplikat machte. Das blockierte auch
            # jeden UPDATE-Pfad (geaenderter Text, gleiche ID): der Aufruf konnte
            # gar nicht angerufen werden, ohne den Index zu verdoppeln.
            existing = set(self._ids)
            dup_added = 0
            for pid, text in to_add:
                if isinstance(pid, str) and isinstance(text, str):
                    if pid in existing:
                        dup_added += 1
                        continue
                    existing.add(pid)
                    new_ids.append(pid)
                    new_texts.append(text.lower())
                    new_raw.append(text)
                    added += 1

            if new_ids:
                raw_was_aligned = len(self._texts_raw) == len(self._ids)
                self._ids.extend(new_ids)
                self._texts.extend(new_texts)
                if raw_was_aligned:
                    self._texts_raw.extend(new_raw)
                else:
                    self._texts_raw = []

        # Keep the auxiliary indexes in sync with the mutated corpus —
        # otherwise graph_expand/entity_boost would serve stale or empty data
        # after add/remove.
        if added > 0 or removed > 0:
            self._rebuild_aux_indexes()

        # Rebuild BM25 from the updated corpus (only if something changed)
        if (added > 0 or removed > 0) and self._texts:
            corpus_tokens = bm25s.tokenize(self._texts)
            self._bm25 = bm25s.BM25()
            self._bm25.index(corpus_tokens)
            # Persist the incremental update — otherwise the next process start
            # reloads the stale ids.json/texts.json from disk and the new
            # memories silently fall out of keyword search.
            self._save_bm25_cache()
        elif not self._texts:
            # Corpus fully emptied — invalidate so search_bm25 returns [].
            self._bm25 = None

        return {
            "added": added,
            "removed": removed,
            "total_ids": len(self._ids),
            "bm25_built": self._bm25 is not None,
        }

    # ── BM25 Cache ───────────────────────────────────────────────────────────

    def replace_indexed(
        self,
        replacements: list[tuple[str, str]] | None = None,
    ) -> dict:
        """Replace the indexed text of EXISTING ids (BM25 + raw sidecar).

        The update path (``nexus_update`` / the Hermes plugin's in-place edit)
        rewrites the same point id, so there is nothing to add or remove — only
        the stored text to swap. ``update_index`` cannot express that: it only
        appends new ids and drops removed ones, which is why corrected memories
        kept their OLD text in the keyword index (found 02.10.2026).

        Unknown ids are ignored (nothing to replace), and the BM25 corpus is
        rebuilt from the mutated text so the very next search sees the new text.

        Returns: {replaced, missing, total_ids, bm25_built}
        """
        if not HAS_BM25:
            raise ImportError("bm25s is required: pip install bm25s")
        pairs = [(pid, text) for pid, text in (replacements or [])
                 if isinstance(pid, str) and isinstance(text, str)]
        if not pairs or not self._ids:
            return {"replaced": 0, "missing": len(pairs), "total_ids": len(self._ids),
                    "bm25_built": self._bm25 is not None}

        pos = {pid: i for i, pid in enumerate(self._ids)}
        raw_aligned = len(self._texts_raw) == len(self._ids)
        replaced = 0
        missing = 0
        for pid, text in pairs:
            i = pos.get(pid)
            if i is None:
                missing += 1
                continue
            self._texts[i] = text.lower()
            if raw_aligned:
                self._texts_raw[i] = text
            replaced += 1

        if replaced:
            self._rebuild_aux_indexes()
            if self._texts:
                corpus_tokens = bm25s.tokenize(self._texts)
                self._bm25 = bm25s.BM25()
                self._bm25.index(corpus_tokens)
                self._save_bm25_cache()
        return {"replaced": replaced, "missing": missing,
                "total_ids": len(self._ids), "bm25_built": self._bm25 is not None}

    def _refresh_suppressed_ids(self) -> None:
        """Zurueckgezogene Eintraege aus Qdrant holen (16.11.2026).

        Nur fuer den Weg noetig, der aus dem BM25-Cache startet: Dort liegen
        keine Payloads vor, also kennt der Retriever die zurueckgezogenen
        Eintraege nicht und die Abdeckungsregel findet bei einem Text mit
        zurueckgezogenem Zwilling zwei Volltreffer — sie feuert dann nie.
        Gemessen am 16.11.2026: 0 statt 12358 Eintraege.

        Ein Fehler hier ist nicht toedlich: Dann bleibt die Menge leer und die
        Regel schweigt, statt falsch zu entscheiden.
        """
        self._suppressed_ids = set()
        if not HAS_REQUESTS:
            return
        try:
            offset = None
            while True:
                body = {
                    "limit": 10000,
                    "with_payload": ["lifecycle_status"],
                    "with_vector": False,
                    "filter": {
                        "should": [
                            {"key": "lifecycle_status", "match": {"value": "deprecated"}},
                            {"key": "lifecycle_status", "match": {"value": "rolled_back"}},
                        ]
                    },
                }
                if offset is not None:
                    body["offset"] = offset
                antwort = requests.post(
                    f"{self.qdrant_url}/collections/{self.collection}/points/scroll",
                    json=body, timeout=15,
                )
                antwort.raise_for_status()
                daten = antwort.json().get("result", {})
                for punkt in daten.get("points", []):
                    pid = str(punkt.get("id") or "")
                    if pid:
                        self._suppressed_ids.add(pid)
                        self._suppressed_ids.add(f"chunk::{pid}")
                offset = daten.get("next_page_offset")
                if offset is None:
                    break
        except Exception as fehler:  # noqa: BLE001 — Regel schweigt lieber als falsch
            log.warning("Zurueckgezogene Eintraege nicht lesbar: %s", fehler)
            self._suppressed_ids = set()

    def _load_bm25_cache(self) -> bool:
        """Load persisted BM25 index from disk. Returns True if loaded."""
        idx_dir = self._index_dir / "bm25"
        ids_file = self._index_dir / "ids.json"
        texts_file = self._index_dir / "texts.json"
        raw_texts_file = self._index_dir / "texts_raw.json"

        if not (idx_dir.is_dir() and ids_file.exists() and texts_file.exists()):
            return False

        try:
            self._bm25 = bm25s.BM25.load(idx_dir)
            with open(ids_file) as f:
                self._ids = json.load(f)
            with open(texts_file) as f:
                self._texts = json.load(f)
            # ids/texts are written to two independent files: a save that was
            # interrupted between them (or an externally edited cache) leaves
            # the lists misaligned, which later raises IndexError on
            # self._texts[idx]. Reject the cache instead of serving it.
            if len(self._texts) != len(self._ids):
                raise ValueError(
                    f"BM25 cache misaligned: {len(self._ids)} ids vs "
                    f"{len(self._texts)} texts ({self._index_dir})"
                )
            # Original-cased texts (optional sidecar, H235). Absent in caches
            # written by older versions → entity extraction falls back to the
            # lowercased corpus.
            self._texts_raw = []
            if raw_texts_file.exists():
                with open(raw_texts_file) as f:
                    raw = json.load(f)
                if isinstance(raw, list) and len(raw) == len(self._ids):
                    self._texts_raw = raw
            # Restore the auxiliary indexes from the reloaded corpus —
            # they are not persisted, so without this they'd stay empty
            # after a restart and graph_expand/entity_boost would no-op.
            self._rebuild_aux_indexes()
            # Aus dem Cache kommen keine Payloads mit — die zurueckgezogenen
            # Eintraege fehlen dann, und die Abdeckungsregel wuerde bei einem
            # Text mit Zwilling zwei Volltreffer finden und nie feuern.
            self._refresh_suppressed_ids()
            return True
        except Exception as exc:
            # A corrupt/partial cache must not look identical to "no cache" —
            # log it so index-loading failures are diagnosable.
            log.warning("BM25 cache load failed (%s): %s", self._index_dir, exc)
            self._bm25 = None
            self._ids = []
            self._texts = []
            self._texts_raw = []
            return False

    def _save_bm25_cache(self) -> bool:
        """Persist current BM25 index to disk. Returns True on success."""
        if self._bm25 is None:
            return False
        try:
            idx_dir = self._index_dir / "bm25"
            idx_dir.mkdir(parents=True, exist_ok=True)
            self._bm25.save(idx_dir)
            with open(self._index_dir / "ids.json", "w") as f:
                json.dump(self._ids, f)
            with open(self._index_dir / "texts.json", "w") as f:
                json.dump(self._texts, f)
            # Original-cased corpus (H235), only when it is aligned with ids.
            if len(self._texts_raw) == len(self._ids):
                with open(self._index_dir / "texts_raw.json", "w") as f:
                    json.dump(self._texts_raw, f)
            return True
        except Exception as exc:
            # A failed/partial persistence is otherwise invisible: callers
            # report success and the next startup silently rebuilds from Qdrant.
            log.warning("BM25 cache save failed (%s): %s", self._index_dir, exc)
            return False

    # ── Search ──────────────────────────────────────────────────────────────

    def search_bm25(self, query: str, top_k: int = 10) -> list[dict]:
        """Keyword search via BM25."""
        if self._bm25 is None:
            return []
        query_tokens = bm25s.tokenize(query.lower(), show_progress=False)
        results = self._bm25.retrieve(query_tokens, k=min(top_k, len(self._ids)), show_progress=False)

        hits = []
        for rank, doc_idx in enumerate(results.documents[0]):
            score = float(results.scores[0][rank])
            idx = int(doc_idx)
            if idx < len(self._ids):
                hits.append({
                    "id": self._ids[idx],
                    "score": score,
                    "rank": rank + 1,
                    "method": "bm25",
                    "text": self._texts[idx][:200],
                })
        return hits

    def search_vector(self, query_vector: list[float], top_k: int = 10) -> list[dict]:
        """Vector search via Qdrant (you provide the embedding).

        For production use, pass the query embedding from your provider.
        Only returns entries with ``type: "memory"`` to filter out session turns.
        """
        if not HAS_REQUESTS:
            return []

        # Dimension guard: an embedding from the wrong provider (e.g. Ollama
        # 768d) against a 1024d collection gets rejected by Qdrant with an
        # HTTP error — which callers then swallow into empty results. Fail
        # loudly instead so the mismatch is diagnosable.
        # The collection dimension is effectively immutable, so resolve it once
        # and cache it: the guard used to cost a blocking GET on every query
        # (doubled when stepback_query is set).
        r_dim = getattr(self, "_collection_dim", None)
        if r_dim is None:
            try:
                r_dim_resp = requests.get(
                    f"{self.qdrant_url}/collections/{self.collection}",
                    timeout=5,
                )
                r_dim_resp.raise_for_status()
                _vectors = (
                    r_dim_resp.json()["result"]["config"]["params"]["vectors"]
                )
                # Regel B: a named collection nests the size one level deeper
                # ({"<fingerprint>": {"size": N}}). Reading only the flat
                # ["size"] raised a KeyError that the except below swallowed —
                # silently DISABLING the dimension guard for exactly the
                # collections this feature introduced.
                if "size" in _vectors:
                    r_dim = _vectors["size"]
                else:
                    r_dim = next(
                        (v["size"] for v in _vectors.values()
                         if isinstance(v, dict) and "size" in v),
                        None,
                    )
                self._collection_dim = r_dim
            except Exception:
                r_dim = None  # Qdrant unreachable — let the search attempt decide
        if r_dim is not None and query_vector and len(query_vector) != r_dim:
            raise ValueError(
                f"Embedding dimension mismatch: query vector is "
                f"{len(query_vector)}d but collection '{self.collection}' "
                f"is {r_dim}d — wrong embedding provider (fix NEXUS_EMBEDDING_PROVIDER)"
            )

        body: dict[str, Any] = {
            # Named-vector collections: the name travels INSIDE the vector object.
            # A top-level "using" is not a valid HTTP body field for this endpoint
            # (400 "Not existing vector name") — verified against Qdrant 1.17.
            "vector": (
                {"name": self._vector_name, "vector": query_vector}
                if getattr(self, "_vector_name", None)
                else query_vector
            ),
            "limit": top_k,
            "with_payload": True,
            "filter": _memory_filter(),
        }
        r = requests.post(
            f"{self.qdrant_url}/collections/{self.collection}/points/search",
            json=body,
            timeout=10,
        )
        r.raise_for_status()
        hits = []
        # Inhalt eines Punktes: ``content``, sonst ``text``. Ein Punkt, der nur
        # ``text`` traegt, kam hier bisher als leerer Treffer an und fiel in
        # der Ausgabe weg.
        from nexus_memory.collection_vectors import point_text
        for rank, point in enumerate(r.json().get("result", [])):
            payload = point.get("payload", {})
            # Memory entries have "content", turn entries have user/assistant_content
            text = point_text(payload)
            if not text:
                uc = payload.get("user_content", "")
                ac = payload.get("assistant_content", "")
                text = (str(uc) if uc else "") + ("\n" + str(ac) if ac else "")
            hits.append({
                "id": str(point.get("id", "")),
                "score": point.get("score", 0.0),
                "rank": rank + 1,
                "method": "vector",
                "text": text[:500],
                # Carry the payload through so _rrf can propagate source_tier
                # (tier boost) and created_at/timestamp (time decay) — both
                # were unreachable before because fused items dropped them
                # (H236).
                "payload": payload,
            })
        return hits

    def search_hybrid(
        self,
        query: str,
        query_vector: list[float] | None = None,
        top_k: int = 10,
        graph_boost: bool = False,
        rerank: bool = False,
        reranker: str = "cross-encoder",
        stepback_query: str | None = None,
        stepback_weight: float = 0.9,
        graph_expand: bool = False,
        entity_boost: bool = False,
    ) -> list[dict]:
        """Full hybrid search: BM25 + (optional) vector + RRF + tier + graph + rerank + stepback + expansion.

        Args:
            query: Search query string.
            query_vector: Optional pre-computed embedding for vector search.
            top_k: Number of results to return.
            graph_boost: If True, boost results by graph connectivity (SkillGraph).
            rerank: If True, enable cross-encoder reranking.
            reranker: Which reranker to use — "cross-encoder" (default, local) or "off" (no rerank).
            stepback_query: Optional broader query for step-back retrieval.
            stepback_weight: Score multiplier for step-back results (default 0.9).
            graph_expand: If True, expand results with graph neighbors from
                          the same session (uses chunk graph built in index_memories()).

        Returns:
            List of dicts with id, rrf_score, tier, methods, text, (rerank_score).
        """
        # Cross-encoder rerank needs a larger pool — search 5x top_k
        # Der Pool hat eine Untergrenze (16.11.2026): Sonst haengt die
        # Grundgesamtheit an top_k, und dann ist das Ergebnis fuer eine kleine
        # Grenze nicht der Anfang des Ergebnisses fuer eine grosse — die
        # Rangfolge verschiebt sich mit der Ausgabegrenze. Mit festem Boden
        # gilt die Praefix-Invariante (Test: test_recall_limit_controls_output_only).
        pool_k = max(POOL_FLOOR, top_k * 5 if rerank else top_k * 2)
        
        bm25_hits = self.search_bm25(query, top_k=pool_k)

        vector_hits = []
        # Bei einer Kennung entscheidet der Wortlaut, nicht die Bedeutung
        # (16.11.2026). Nur wenn woertlich nichts zu finden ist, wird die
        # Vektorsuche als Rueckfall benutzt — sonst waere das Ergebnis leer.
        identifier_query = self._is_identifier_query(query)
        if query_vector and not identifier_query:
            vector_hits = self.search_vector(query_vector, top_k=pool_k)
        elif query_vector and identifier_query and not bm25_hits:
            vector_hits = self.search_vector(query_vector, top_k=pool_k)

        # Reciprocal Rank Fusion
        fused = self._rrf(bm25_hits, vector_hits)

        # Tier boost
        fused = self._tier_boost(fused)

        # Time decay (v0.4.0) - recent memories get slight boost, old ones fade
        fused = self._time_decay(fused)

        # Graph boost (v2.1.0)
        if graph_boost:
            fused = self._graph_boost(fused)

        # Cross-encoder rerank
        if rerank and fused:
            if reranker == "cross-encoder":
                fused = self._rerank_cross_encoder(fused, query, top_k)


        # Step-Back: secondary search with broader query → fuse
        if stepback_query and fused:
            sb_pool_k = top_k * 3
            sb_bm25 = self.search_bm25(stepback_query, top_k=sb_pool_k)
            sb_vector = []
            if query_vector:
                sb_vector = self.search_vector(query_vector, top_k=sb_pool_k)
            sb_fused = self._rrf(sb_bm25, sb_vector)
            sb_fused = self._tier_boost(sb_fused)

            if rerank and sb_fused:
                if reranker == "cross-encoder":
                    sb_fused = self._rerank_cross_encoder(sb_fused, stepback_query, top_k)


            # Fusion: primary keeps score, stepback gets weighted
            seen_ids = {r.get("id", "") for r in fused}
            for sb in sb_fused:
                sid = sb.get("id", "")
                if sid not in seen_ids:
                    seen_ids.add(sid)
                    sb["rrf_score"] = sb.get("rrf_score", 0) * stepback_weight
                    sb["methods"] = list(set(sb.get("methods", []) + ["stepback"]))
                    fused.append(sb)

            fused.sort(key=lambda x: x.get("rrf_score", 0), reverse=True)

        # Graph Expansion: add session-neighbors to results
        if graph_expand and fused:
            fused = self._graph_expand(fused, top_k)

        # Entity Boost: promote results matching query entities
        if entity_boost and fused:
            fused = self._entity_boost(fused, query)
            fused.sort(key=lambda x: x.get("rrf_score", 0), reverse=True)

        # Abdeckungsregel (16.11.2026): Deckt genau ein Eintrag die Abfrage
        # vollstaendig ab, gehoert er nach vorn. Steht bewusst GANZ AM ENDE,
        # unmittelbar vor dem Schnitt: Graph-Boost, Rerank, Step-Back und
        # Entity-Boost sortieren danach noch um (Step-Back und Entity-Boost
        # rufen sogar sort()), und ein frueherer Einschub wurde davon wieder
        # aufgehoben — gemessen am 16.11.2026: isoliert wirkte die Regel, im
        # Dienst nicht.
        fused = self._apply_coverage(fused, query)

        return fused[:top_k]


    def _rerank_cross_encoder(self, results: list[dict], query: str, top_k: int) -> list[dict]:
        """Re-rank results via local Cross-Encoder model (sentence-transformers).

        Uses ``cross-encoder/ms-marco-MiniLM-L-12-v2`` — loaded once globally.
        Runs on CPU, ~50ms per 50 documents.
        """
        ce = _get_cross_encoder()
        if ce is None:
            return results

        docs = [r.get('text', '')[:1000] for r in results]
        try:
            pairs = [(query, d) for d in docs]
            scores = ce.predict(pairs)

            # Sort by score descending
            indexed = list(enumerate(results))
            indexed.sort(key=lambda x: float(scores[x[0]]), reverse=True)

            reranked = []
            for rank, (idx, item) in enumerate(indexed[:top_k]):
                r = dict(item)
                r['rerank_score'] = float(scores[idx])
                methods = list(r.get('methods', []))
                if 'rerank' not in methods:
                    methods.append('rerank')
                r['methods'] = methods
                r['rank'] = rank + 1
                reranked.append(r)
            return reranked
        except Exception:
            return results

    # ── Graph Expansion ────────────────────────────────────────────────────────

    def _graph_expand(self, ranked: list[dict], top_k: int) -> list[dict]:
        """Expand results with graph neighbors from the same session.

        For each result in ``ranked``, finds all other chunks from the same
        session (via ``self._chunk_graph``) and adds them to the pool with a
        0.8x score multiplier. Deduplicates by ID.

        This improves Multi-hop and Temporal recall by surfacing adjacent
        conversation turns that the primary search might have missed.

        Returns:
            Expanded list, sorted by score, truncated to ``top_k``.
        """
        if not self._chunk_graph:
            return ranked[:top_k]

        seen_ids = {r.get("id", "") for r in ranked}
        expanded = list(ranked)

        for r in ranked:
            cid = r.get("id", "")
            neighbors = self._chunk_graph.get(cid, set())
            for nid in neighbors:
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    neighbor_text = self._chunk_text_lookup.get(nid, "")
                    expanded.append({
                        "id": nid,
                        "rrf_score": r.get("rrf_score", 0) * 0.8,
                        "text": neighbor_text[:500],
                        "methods": ["graph"],
                        "tier": "tier3",
                        "graph_expanded": True,
                    })

        expanded.sort(key=lambda x: x.get("rrf_score", 0), reverse=True)
        return expanded[:top_k]

    # ── Entity Extraction ─────────────────────────────────────────────────────

    def _extract_entities(self, text: str) -> set[str]:
        """Extract named entities from text using regex patterns.

        Returns set of ``type:value`` strings, e.g. ``{"PERSON:john smith", "DATE:monday"}``.
        All values are lowercased for matching.

        H235: PERSON patterns are matched CASE-SENSITIVELY (no IGNORECASE),
        because they encode capitalization as the signal. The other types
        (DATE/PRODUCT/LOCATION) stay case-insensitive. Callers must therefore
        pass the *original-cased* text for PERSON to work.
        """
        entities: set[str] = set()
        for pattern, etype in self._ENTITY_PATTERNS:
            flags = 0 if etype in self._CASE_SENSITIVE_ENTITY_TYPES else re.IGNORECASE
            for match in re.finditer(pattern, text, flags):
                value = match.group(0).strip().lower()
                # Filter stopwords from PERSON matches
                if etype == "PERSON":
                    words = value.split()
                    if any(w in self._ENTITY_STOPWORDS for w in words):
                        continue
                entities.add(f"{etype}:{value}")
        return entities

    def _entity_boost(self, ranked: list[dict], query: str) -> list[dict]:
        """Boost results that contain entities matching the query.

        For each result, checks if any of its stored entities appear in the
        query's entity set. Matching results get a 1.2x boost.

        No-op if no entity index was built (no texts indexed).
        """
        if not self._entity_index:
            return ranked

        query_entities = self._extract_entities(query)
        if not query_entities:
            return ranked

        # O(1) reverse lookup (H233). Built once in _rebuild_aux_indexes; fall
        # back to an on-demand build only if the index was populated directly
        # (e.g. by an external caller) without a rebuild.
        if not self._entity_index_reverse:
            self._entity_index_reverse = {}
            for entity_key, cids in self._entity_index.items():
                for cid in cids:
                    self._entity_index_reverse.setdefault(cid, set()).add(entity_key)

        for item in ranked:
            cid = item.get("id", "")
            if not cid:
                continue
            # Check if any chunk entity matches any query entity
            chunk_ents = self._entity_index_reverse.get(cid, set())
            matches = chunk_ents & query_entities
            if matches:
                boost = 1.0 + min(len(matches), 3) * 0.1  # +0.1 per match, max +0.3
                item["rrf_score"] *= boost
                item["entity_boost"] = round(boost, 3)
                item["entity_matches"] = list(matches)[:5]

        return ranked

    # ── Internal ────────────────────────────────────────────────────────────

    @staticmethod
    def _is_identifier_query(query: str) -> bool:
        """Besteht die Abfrage praktisch nur aus einer Kennung?

        Eine Zahl, eine Hex-Gruppe, eine Adresse mit Punkt oder Doppelpunkt —
        und hoechstens ein paar Woerter drumherum. Dort traegt die
        Bedeutungssuche nichts bei, sie kann nur stoeren.
        """
        text = (query or "").strip()
        if not text or len(text.split()) > IDENTIFIER_MAX_WORDS:
            return False
        return bool(IDENTIFIER_PATTERN.search(text))

    def _rare_query_terms(self, query: str) -> list[str]:
        """Terme der Abfrage, die im eigenen Bestand selten sind (16.11.2026).

        Ein Term gilt als aussagekraeftig, wenn er in hoechstens
        COVERAGE_RARE_DF_RATIO der Eintraege vorkommt. Damit fallen "du",
        "den", "ist", "the" von selbst heraus, ohne Stoppwortliste — und eine
        Abfrage aus lauter Fuellwoertern hat weniger als zwei solche Terme,
        loest die Abdeckungsregel also nicht aus.
        """
        if not self._df or not self._doc_count:
            return []
        gesehen: list[str] = []
        for term in _coverage_terms(query):
            if term in gesehen:
                continue
            if self._df.get(term, 0) / self._doc_count <= COVERAGE_RARE_DF_RATIO:
                gesehen.append(term)
        return gesehen

    def _apply_coverage(self, ranked: list[dict], query: str) -> list[dict]:
        """Der einzige Volltreffer kommt nach vorn (16.11.2026).

        Ausloeser, kein Gewicht: Nur wenn die Abfrage genug aussagekraeftige
        Terme hat UND genau EIN Eintrag sie alle enthaelt, rueckt dieser auf
        Platz 1. Deckt keiner oder mehr als einer ab, bleibt die Reihenfolge
        unveraendert — deshalb werden umformulierte Fragen nicht schlechter.

        Schreibvarianten sind vorher geglaettet ("scheiss" und "scheiß" sind
        derselbe Term); ein echter Tippfehler zaehlt nicht als Deckung.
        """
        if len(ranked) < 2:
            return ranked
        _selten = self._rare_query_terms(query)
        if len(_selten) < COVERAGE_MIN_RARE_TERMS:
            return ranked

        gesucht = _coverage_terms(query)
        volltreffer = []
        for treffer in ranked:
            if str(treffer.get("id") or "") in self._suppressed_ids:
                continue  # zurueckgezogen — nicht sichtbar, darf nicht zaehlen
            vorhanden = set(_coverage_terms(treffer.get("text") or ""))
            if all(term in vorhanden for term in gesucht):
                volltreffer.append(treffer)

        if len(volltreffer) != 1:
            return ranked
        sieger = volltreffer[0]
        # Markierung fuer den Aufrufer (16.11.2026): Der Dienst sortiert die
        # Treffer am Ende neu (nach Nutzungswert). Ohne diese Spur waere die
        # Umsortierung hier wirkungslos — gemessen: der Retriever setzte den
        # Volltreffer auf Platz 1, die Antwort zeigte ihn auf Platz 2.
        sieger = dict(sieger)
        sieger["coverage_win"] = True
        # Nach Kennung filtern, nicht nach Objektidentitaet: `sieger` ist eine
        # Kopie, das Original steckt noch in `ranked` — sonst stuende der
        # Eintrag zweimal in der Liste (vom Test gefangen).
        _sid = str(sieger.get("id"))
        return [sieger] + [t for t in ranked if str(t.get("id")) != _sid]

    def _lexical_weight(self, bm25_hits: list[dict]) -> float:
        """Wie stark soll die woertliche Liste zaehlen?

        Gemessen am 16.11.2026: Bei einer wortgleichen Frage stand der gesuchte
        Eintrag woertlich auf Platz 1 (36.4 gegen 12.5 fuer den Zweiten), im
        Vektor aber nicht unter den ersten zwanzig. Der Konkurrent war
        Vektor-Platz 1 und woertlich weit hinten — beide bekamen dadurch exakt
        denselben Fusionswert, und im Gleichstand entschied die Reihenfolge,
        nicht die Qualitaet.

        Ein grosser Abstand an der Spitze heisst: seltene Woerter, Kennung oder
        Zitat. Dann bekommt die woertliche Seite mehr Gewicht. Liegen die
        Treffer dicht beieinander, bleibt es bei gleich stark.
        """
        scores = [self._hit_score(h) for h in bm25_hits[:2]]
        if not scores or scores[0] <= 0:
            return 1.0
        if len(scores) < 2 or scores[1] <= 0:
            return LEXICAL_WEIGHT_STRONG
        return (LEXICAL_WEIGHT_STRONG
                if scores[0] / scores[1] >= LEXICAL_CLEAR_RATIO else 1.0)

    @staticmethod
    def _hit_score(hit: dict) -> float:
        for key in ("bm25_score", "score"):
            value = hit.get(key)
            if isinstance(value, (int, float)):
                return float(value)
        return 0.0

    def _rrf(self, bm25_hits: list[dict], vector_hits: list[dict]) -> list[dict]:
        """Reciprocal Rank Fusion.

        H236: the fused items also carry the ``metadata`` payload and a
        ``timestamp`` when the underlying hit has one. Vector hits are built
        from the full Qdrant payload; BM25 hits come from the local corpus and
        carry no payload, so BM25-only results have neither — their tier is
        resolved from keywords and they get no time decay (documented, not a
        silent promise).
        """
        scores = defaultdict(float)
        methods = defaultdict(set)
        # doc_id → Qdrant payload (first hit that has one wins)
        hit_payloads: dict[str, dict] = {}
        # doc_id → the hit's own text, used as a fallback when the id is not in
        # the local BM25 corpus (vector-only hits, stale/partial cache).
        hit_texts: dict[str, str] = {}

        lex_weight = self._lexical_weight(bm25_hits)
        lex_scores: dict[str, float] = {}
        # Roh-Punktzahlen der beiden Beine, getrennt vom Fusionswert
        # (20.11.2026). Der RRF-Wert ist ein Rang und taugt nicht als
        # Aehnlichkeitsschwelle; die Kosinus-Zahl des Vektorbeins ist ueber
        # Fragen hinweg vergleichbar und wird deshalb mitgefuehrt, statt in
        # der Fusion zu verschwinden. Die Auswahlregel (recall_policy) liest
        # sie dort, wo sie entschieden wird.
        vector_scores: dict[str, float] = {}

        for hit in bm25_hits + vector_hits:
            doc_id = hit["id"]
            rank = hit["rank"]
            weight = lex_weight if hit.get("method") == "bm25" else 1.0
            scores[doc_id] += weight / (RRF_K + rank)
            if hit.get("method") == "bm25":
                lex_scores[doc_id] = max(lex_scores.get(doc_id, 0.0), self._hit_score(hit))
            else:
                _vorher = vector_scores.get(doc_id)
                _wert = self._hit_score(hit)
                vector_scores[doc_id] = _wert if _vorher is None else max(_vorher, _wert)
            methods[doc_id].add(hit["method"])
            payload = hit.get("payload")
            if isinstance(payload, dict) and doc_id not in hit_payloads:
                hit_payloads[doc_id] = payload
            hit_text = hit.get("text")
            if isinstance(hit_text, str) and hit_text and doc_id not in hit_texts:
                hit_texts[doc_id] = hit_text

        # Text lookup
        id_to_text = {}
        if self._ids and self._texts:
            for i, did in enumerate(self._ids):
                if i < len(self._texts):
                    id_to_text[did] = self._texts[i][:200]

        # Bei gleichem Fusionswert entscheidet der staerkere woertliche Beleg,
        # nicht die Reihenfolge der Listen (16.11.2026).
        ranked = sorted(scores.items(),
                        key=lambda x: (x[1], lex_scores.get(x[0], 0.0)),
                        reverse=True)
        items = []
        for doc_id, score in ranked:
            item = {
                "id": doc_id,
                "rrf_score": score,
                "methods": sorted(methods[doc_id]),
                # Local corpus text is truncated to 200 chars; a vector-only
                # hit falls back to its own text so downstream rerankers
                # (r.get('text','')) and snippets are not empty.
                "text": id_to_text.get(doc_id) or hit_texts.get(doc_id, ""),
            }
            payload = hit_payloads.get(doc_id)
            if payload is not None:
                item["metadata"] = payload
                ts = payload.get("created_at") or payload.get("timestamp")
                if ts:
                    item["timestamp"] = ts
            # Roh-Evidenz je Bein (siehe oben): Kosinus bleibt Kosinus, BM25
            # bleibt BM25 — keine Umrechnung, keine Schein-Aehnlichkeit.
            if doc_id in vector_scores:
                item["vector_score"] = vector_scores[doc_id]
            if doc_id in lex_scores:
                item["bm25_score"] = lex_scores[doc_id]
            items.append(item)
        return items

    def _tier_boost(self, ranked: list[dict]) -> list[dict]:
        """Quellen-Vertrauen entscheidet bei Gleichstand, nicht ueber die Relevanz.

        Vorher wurde der Fusionswert mit dem Boost der Quelle MULTIPLIZIERT
        (tier1 bis 1.2, tier3 1.0). Gemessen am 17.11.2026 an 40 Faellen
        (Paraphrase und Stichwort): mit Multiplikator 7 auf Platz 1 und 17 in
        den Top 5, ohne 20 und 32. Der Boost kostete also 13 von 40
        Platz-1-Treffern — mehr als jede Aenderung an der Fusion je gebracht
        hat.

        Der Zweck bleibt erhalten: Bei EXAKT gleichem Fusionswert gewinnt
        weiterhin die vertrauenswuerdigere Quelle. Nur ueberstimmt sie die
        Relevanz nicht mehr. Gemessen: Als reiner Gleichstands-Entscheider
        dieselben 20 und 32 wie ohne Boost.
        """
        for item in ranked:
            text = item.get("text", "")
            metadata = item.get("metadata")  # May be None for BM25-only hits
            tier, boost = _resolve_tier(text, metadata)
            item["tier"] = tier
            item["tier_boost"] = boost

        return sorted(
            ranked,
            key=lambda x: (round(x.get("rrf_score", 0), 6), x.get("tier_boost", 1.0)),
            reverse=True,
        )

    def _time_decay(self, ranked: list[dict]) -> list[dict]:
        """Apply Gauss-shaped time decay to ranked results (v0.4.0).

        Recent memories get a slight boost, old memories fade.
        Formula: score *= exp(-0.5 * ((age_days - offset) / scale)^2)

        Defaults (conservative, from Atlas Memory paper):
        - offset = 30 days (no penalty for first month)
        - scale = 365 days (half-life at ~1 year)
        - decay = 0.5 at scale distance

        Entries without a timestamp are not penalized (backwards compat).
        """
        import math
        from datetime import datetime, timezone

        offset_days = 30
        scale_days = 365
        now = datetime.now(timezone.utc)

        for item in ranked:
            # Try to find a timestamp in the item
            ts_str = (
                item.get("created_at")
                or item.get("timestamp")
                or (item.get("metadata") or {}).get("created_at")
                or (item.get("metadata") or {}).get("timestamp")
            )
            if not ts_str:
                continue  # No timestamp = no penalty

            try:
                # Parse ISO timestamp (handle Z suffix and timezone offsets).
                # created_at/timestamp are heterogeneous in this repo (epoch
                # int/float OR an ISO string): coerce to str first, otherwise a
                # numeric value raises AttributeError inside .replace(), which
                # is not in the caught tuple below and would abort search_hybrid.
                ts = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)

                age_days = (now - ts).total_seconds() / 86400
                if age_days < 0:
                    age_days = 0  # Future timestamps (clock skew)

                # Gauss decay
                decay = math.exp(-0.5 * ((age_days - offset_days) / scale_days) ** 2)
                item["rrf_score"] *= decay
                item["age_days"] = round(age_days, 1)
            except (ValueError, TypeError, AttributeError, OverflowError):
                continue  # Unparseable timestamp = no penalty

        return sorted(ranked, key=lambda x: x["rrf_score"], reverse=True)

    def _graph_boost(self, ranked: list[dict]) -> list[dict]:
        """Apply graph connectivity boost to ranked results.

        Boost formula: ``1.0 + (in_degree + out_degree) * 0.05``

        A fact with 10 edges gets 1.5x boost. An isolated fact stays at 1.0x.
        No-op if no SkillGraph was provided in constructor.

        Requires ``skillgraph`` parameter in constructor.
        """
        if self._skillgraph is None:
            return ranked

        for item in ranked:
            fact_id = item.get("id", "")
            if not fact_id:
                continue

            if not self._skillgraph.has_node(fact_id):
                continue

            neighbors = self._skillgraph.neighbors(fact_id)
            degree = len(neighbors)
            boost = 1.0 + degree * 0.05
            item["rrf_score"] *= boost
            item["graph_boost"] = round(boost, 3)

        return sorted(ranked, key=lambda x: x["rrf_score"], reverse=True)