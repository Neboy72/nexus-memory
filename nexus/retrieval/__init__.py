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
import gzip, hashlib, json, logging, os, re, shutil, threading, time, uuid
from contextlib import contextmanager

from nexus.config import is_success
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Optional

from nexus.config import get_collection

log = logging.getLogger("nexus.retrieval")


class _ReadWriteLock:
    """Leser-Schreiber-Sperre fuer den atomaren Tausch des BM25-Snapshots.

    Leser (search/search_bm25 und Hilfsmethoden) teilen sich die Sperre und
    duerfen im selben Thread verschachteln; der Worker tauscht den fertigen
    Snapshot unter der Schreibsperre, sobald keine Abfrage mehr laeuft.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0
        self._local = threading.local()

    @contextmanager
    def read(self) -> Iterator[None]:
        depth = getattr(self._local, "depth", 0)
        if depth == 0:
            with self._cond:
                # Kein Vorrang wartender Schreiber: eine laufende Hybride-Suche
                # (z.B. mit Rerank) darf neue Leser nicht aufhalten; der
                # Schreiber bekommt den Tausch, sobald die Leser kurz bei 0 sind.
                while self._writer:
                    self._cond.wait()
                self._readers += 1
        depth += 1
        self._local.depth = depth
        try:
            yield
        finally:
            depth -= 1
            self._local.depth = depth
            if depth == 0:
                with self._cond:
                    self._readers -= 1
                    if self._readers == 0:
                        self._cond.notify_all()

    @contextmanager
    def write(self) -> Iterator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


_META_INIT_LOCK = threading.Lock()


class _SnapshotBundle(dict):
    """Unveraenderliches Bundle-Dict mit zusaetzlichem Attributzugriff."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _TokenCache:
    """Token-Cache je Dokument-ID (Stufe 2a, 0.22.98).

    ``vocab`` ist die Token-ID -> Token-Liste (stabil ueber Generationen),
    ``doc_tokens`` sind die Token-ID-Listen je Dokument in Korpusreihenfolge,
    ``doc_hashes`` die SHA-256-Hashes der kleingeschriebenen Texte. Die Listen
    werden nach dem Bau als unveraenderlich behandelt und im Snapshot geteilt.
    """

    __slots__ = ("vocab", "doc_tokens", "doc_hashes")

    def __init__(self, vocab: list[str], doc_tokens: list[list[int]],
                 doc_hashes: list[str]) -> None:
        self.vocab = vocab
        self.doc_tokens = doc_tokens
        self.doc_hashes = doc_hashes


class _DocCache:
    """Dokument-Cache fuer die Hilfsindizes (Coverage-Begriffe + Entities).

    Gleiche Schluessel wie der Token-Cache: Dokument-ID plus SHA-256 des
    kleingeschriebenen Textes und des Originaltextes (Entities sind bei
    PERSON case-sensitiv). Unveraenderte Dokumente werden beim aux-Bau nicht
    erneut durch die Regexe geschickt.
    """

    __slots__ = ("doc_hashes", "raw_hashes", "coverage_terms", "entities")

    def __init__(self, doc_hashes: list[str], raw_hashes: list[str],
                 coverage_terms: list[Any], entities: list[Any]) -> None:
        self.doc_hashes = doc_hashes
        self.raw_hashes = raw_hashes
        self.coverage_terms = coverage_terms
        self.entities = entities


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(lo, min(hi, float(str(raw).strip())))
    except (TypeError, ValueError):
        return default

if TYPE_CHECKING:
    from nexus.graph.graph import SkillGraph

try:
    import bm25s
    from bm25s.tokenization import Tokenized as _BM25Tokenized
    HAS_BM25 = True
except ImportError:
    HAS_BM25 = False
    _BM25Tokenized = None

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


_IS_WINDOWS = os.name == "nt"


def _swap_current_link(tmp_link: Path, current: Path) -> None:
    """Setzt den Generation-Zeiger ``current`` auf den vorbereiteten Temp-Link.

    Unter POSIX ist das ein atomarer ``os.replace``. Windows kann einen
    existierenden Symlink auf ein Verzeichnis so nicht ersetzen (WinError 5,
    Access denied): Dort wird der alte Link zuerst entfernt und der neue
    danach umbenannt. In der kurzen Luecke findet der Loader die neueste
    vollstaendige Generation ueber die ``gen-*``-Ordner. Schlaegt das
    Umbenennen nach dem Entfernen fehl, wird der alte Link wiederhergestellt.
    Andere Fehler werden unveraendert weitergereicht.
    """
    try:
        os.replace(tmp_link, current)
        return
    except PermissionError:
        if not (_IS_WINDOWS and current.is_symlink()):
            raise
    old_target = os.readlink(current)
    try:
        os.unlink(current)
    except OSError:
        # Je nach Python-/Windows-Version laesst sich ein Verzeichnis-Symlink
        # nur per rmdir entfernen. Niemals einen echten Ordner anfassen.
        if not (_IS_WINDOWS and current.is_symlink()):
            raise
        os.rmdir(current)
    try:
        os.replace(tmp_link, current)
    except OSError:
        try:
            os.symlink(old_target, current)
        except OSError:
            pass
        raise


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
        # ``_compute_aux`` so ``_entity_boost`` is O(results) instead of
        # O(results × entities) (H233).
        self._entity_index_reverse: dict[str, set[str]] = {}
        self._bm25 = None
        # Dokumenthaeufigkeit fuer die Abdeckungsregel (16.11.2026) — gefuellt
        # in _compute_aux(), leer heisst: Regel feuert nicht.
        self._df = None
        self._doc_count = 0
        # Zurueckgezogene Eintraege (deprecated/rolled_back) — sie bleiben im
        # Index, damit die Zeitpunkt-Abfrage (as_of) sie findet, zaehlen aber
        # bei der Abdeckungsregel nicht als sichtbarer Volltreffer.
        self._suppressed_ids: set[str] = set()

        self._index_dir = Path.home() / ".hermes" / "nexus-bm25"
        self._ensure_state()
        self._load_bm25_cache()

    # ── Async-Zustand / Snapshot (Nachtrag 2) ───────────────────────────────
    #
    # Arbeitskorpus: ``_ids``, ``_texts``, ``_texts_raw`` + ``_oplog``. Die
    # Listen werden nach dem Bootstrap nur noch vom Worker veraendert.
    # Leser lesen ausschliesslich ``_snapshot`` (eine Referenz unter Lock,
    # danach lock-frei). Der Write-Pfad haengt nur Ops an und setzt dirty.

    def _ensure_state(self) -> None:
        """Legt Sperren und leere Felder an (auch fuer __new__-Tests)."""
        if getattr(self, "_lock", None) is not None:
            return
        with _META_INIT_LOCK:
            if getattr(self, "_lock", None) is not None:
                return
            self._lock = threading.RLock()
            self._condition = threading.Condition(self._lock)
            self._build_lock = threading.Lock()
            self._snap_local = threading.local()

            ids = getattr(self, "_ids", None)
            ids = list(ids) if ids is not None else []
            texts = getattr(self, "_texts", None)
            texts = list(texts) if texts is not None else []
            raw = getattr(self, "_texts_raw", None)
            raw = list(raw) if raw is not None else []
            n = len(ids)
            if len(texts) < n:
                texts = texts + [""] * (n - len(texts))
            elif len(texts) > n:
                texts = texts[:n]
            if len(raw) < n:
                raw = raw + [""] * (n - len(raw))
            elif len(raw) > n:
                raw = raw[:n]
            self._ids = ids
            self._texts = texts
            self._texts_raw = raw

            if not isinstance(getattr(self, "_chunk_graph", None), dict):
                self._chunk_graph = {}
            if not isinstance(getattr(self, "_chunk_text_lookup", None), dict):
                self._chunk_text_lookup = {}
            if not isinstance(getattr(self, "_entity_index", None), dict):
                self._entity_index = {}
            if not isinstance(getattr(self, "_entity_index_reverse", None), dict):
                self._entity_index_reverse = {}
            if not hasattr(self, "_bm25"):
                self._bm25 = None
            if not hasattr(self, "_df"):
                self._df = None
            if not hasattr(self, "_doc_count"):
                self._doc_count = 0
            sup = getattr(self, "_suppressed_ids", None)
            if not isinstance(sup, set):
                self._suppressed_ids = set(sup or ())
            if not getattr(self, "_index_dir", None):
                self._index_dir = Path.home() / ".hermes" / "nexus-bm25"

            now = time.monotonic()
            self._oplog: list[tuple[Any, ...]] = list(getattr(self, "_oplog", None) or [])
            self._generation = int(
                getattr(self, "_generation", getattr(self, "_bm25_generation", 0)) or 0
            )
            self._bm25_generation = self._generation
            tombstones = getattr(self, "_tombstones", None)
            self._tombstones: set[str] = set(tombstones or ())
            known = getattr(self, "_known_ids", None)
            self._known_ids: set[str] = set(known) if known is not None else set(ids)
            self._bm25_dirty = bool(getattr(self, "_bm25_dirty", False))
            self._dirty = bool(getattr(self, "_dirty", self._bm25_dirty))
            old_dirty_at = float(getattr(self, "_bm25_dirty_at", 0.0) or 0.0)
            self._bm25_dirty_at = old_dirty_at
            self._dirty_at = float(getattr(self, "_dirty_at", old_dirty_at) or old_dirty_at or now)
            self._dirty_since = float(
                getattr(self, "_dirty_since", self._dirty_at) or self._dirty_at
            )
            self._builds_total = int(
                getattr(self, "builds_total", getattr(self, "_builds_total", 0)) or 0
            )
            self.builds_total = self._builds_total
            self.last_build_seconds = float(
                getattr(self, "last_build_seconds", 0.0) or 0.0
            )
            self._bm25_building = False
            self._stop_requested = bool(getattr(self, "_stop_requested", False))
            self._bm25_worker = getattr(self, "_bm25_worker", None)
            if getattr(self, "_snapshot", None) is None:
                self._snapshot = self._snapshot_from_attrs()

    @staticmethod
    def _make_bundle(
        ids,
        texts,
        texts_raw,
        aux: dict[str, Any],
        bm25: Any,
        generation: int,
        built_at: float,
        build_seconds: float,
        token_cache: _TokenCache | None = None,
        tokenized_docs: int = 0,
        reused_token_docs: int = 0,
    ) -> dict[str, Any]:
        """Unveraenderliches Snapshot-Bundle: alle Felder aus einem Build."""
        return _SnapshotBundle({
            "ids": tuple(ids),
            "texts": tuple(texts),
            "texts_raw": tuple(texts_raw),
            "token_cache": token_cache,
            "doc_cache": aux.get("doc_cache"),
            "tokenized_docs": int(tokenized_docs),
            "reused_token_docs": int(reused_token_docs),
            "bm25": bm25,
            "df": aux.get("df"),
            "doc_count": int(aux.get("doc_count") or 0),
            "entity_index": aux.get("entity_index") or {},
            "entity_index_reverse": aux.get("entity_index_reverse") or {},
            "chunk_text_lookup": aux.get("chunk_text_lookup") or {},
            "chunk_graph": aux.get("chunk_graph") or {},
            "suppressed_ids": frozenset(aux.get("suppressed_ids") or ()),
            "generation": int(generation),
            "built_at": built_at,
            "build_seconds": float(build_seconds),
        })

    def _snapshot_from_attrs(self) -> dict[str, Any]:
        ids = tuple(getattr(self, "_ids", None) or ())
        texts = tuple(getattr(self, "_texts", None) or ())
        raw_obj = getattr(self, "_texts_raw", None)
        raw = tuple(raw_obj) if isinstance(raw_obj, (list, tuple)) else ()
        n = len(ids)
        if len(texts) < n:
            texts = texts + ("",) * (n - len(texts))
        elif len(texts) > n:
            texts = texts[:n]
        if len(raw) < n:
            raw = raw + ("",) * (n - len(raw))
        elif len(raw) > n:
            raw = raw[:n]
        aux = {
            "chunk_graph": getattr(self, "_chunk_graph", None) or {},
            "chunk_text_lookup": getattr(self, "_chunk_text_lookup", None) or {},
            "entity_index": getattr(self, "_entity_index", None) or {},
            "entity_index_reverse": getattr(self, "_entity_index_reverse", None) or {},
            "df": getattr(self, "_df", None),
            "doc_count": getattr(self, "_doc_count", 0) or 0,
            "suppressed_ids": set(getattr(self, "_suppressed_ids", None) or ()),
        }
        return self._make_bundle(
            ids,
            texts,
            raw,
            aux,
            getattr(self, "_bm25", None),
            int(getattr(self, "_generation", 0) or 0),
            float(getattr(self, "built_at", 0.0) or 0.0),
            float(getattr(self, "last_build_seconds", 0.0) or 0.0),
        )

    def _get_published(self) -> dict[str, Any]:
        """Kompatibilitaetsname fuer den veroeffentlichten Snapshot."""
        return self._get_snapshot()

    def _get_snapshot(self) -> dict[str, Any]:
        self._ensure_state()
        with self._lock:
            snap = getattr(self, "_snapshot", None)
            if snap is None:
                snap = self._snapshot_from_attrs()
                self._snapshot = snap
            return snap

    def _get_tombstones(self) -> frozenset[str]:
        self._ensure_state()
        with self._lock:
            return frozenset(self._tombstones)

    def _get_snapshot_and_tombstones(self) -> tuple[dict[str, Any], frozenset[str]]:
        self._ensure_state()
        with self._lock:
            snap = getattr(self, "_snapshot", None)
            if snap is None:
                snap = self._snapshot_from_attrs()
                self._snapshot = snap
            return snap, frozenset(self._tombstones)

    def _apply_mirrors_locked(self, pub: dict[str, Any]) -> None:
        """Spiegel-Attribute fuer bestehende Leser/Tests (nur unter Lock)."""
        self._bm25 = pub.get("bm25")
        self._chunk_graph = pub.get("chunk_graph") or {}
        self._chunk_text_lookup = pub.get("chunk_text_lookup") or {}
        self._entity_index = pub.get("entity_index") or {}
        self._entity_index_reverse = pub.get("entity_index_reverse") or {}
        self._df = pub.get("df")
        self._doc_count = int(pub.get("doc_count") or 0)
        self._suppressed_ids = set(pub.get("suppressed_ids") or ())
        gen = int(pub.get("generation") or self._generation or 0)
        self._bm25_generation = gen

    def _publish_snapshot(self, pub: dict[str, Any]) -> None:
        self._ensure_state()
        with self._condition:
            self._snapshot = pub
            self._apply_mirrors_locked(pub)
            self._condition.notify_all()

    def _publish_current(self) -> None:
        self._ensure_state()
        with self._condition:
            ids = list(self._ids)
            texts = list(self._texts)
            raw = list(self._texts_raw)
            prev_snap = getattr(self, "_snapshot", None) or {}
            prev_cache = prev_snap.get("token_cache") if isinstance(prev_snap, dict) else None
            prev_ids = prev_snap.get("ids") if isinstance(prev_snap, dict) else None
            prev_doc_cache = prev_snap.get("doc_cache") if isinstance(prev_snap, dict) else None
        aux = self._compute_aux(
            ids,
            texts,
            raw,
            base_suppressed_ids=set(self._suppressed_ids),
            prev_ids=prev_ids,
            prev_doc_cache=prev_doc_cache,
        )
        pub = self._make_bundle(
            ids,
            texts,
            raw,
            aux,
            self._bm25,
            self._generation,
            float(getattr(self, "built_at", 0.0) or 0.0),
            float(getattr(self, "last_build_seconds", 0.0) or 0.0),
            token_cache=prev_cache,
        )
        self._publish_snapshot(pub)

    # ── Token-Cache (Stufe 2a, 0.22.98) ──────────────────────────────────────

    @staticmethod
    def _text_hash(text: str) -> str:
        """SHA-256 des kleingeschriebenen Textes (Cache-Schluessel je ID)."""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _tokenize_cached(
        self,
        ids: list[str] | tuple[str, ...],
        texts: list[str] | tuple[str, ...],
        prev_ids: list[str] | tuple[str, ...] | None,
        prev_cache: _TokenCache | None,
    ) -> tuple[Any, _TokenCache, int, int]:
        """Tokenisiert nur neue/geaenderte Dokumente, reuse ueber Text-Hash.

        Unveraenderte Dokumente liefern ihre Token-ID-Liste aus ``prev_cache``;
        neue/geaenderte werden als ein Batch mit ``bm25s.tokenize`` (Defaults:
        lower=True, token_pattern, stopwords="english", return_ids=True)
        tokenisiert. Neue Tokens werden an die stabile Vokabelliste angehaengt;
        Token-IDs bleiben ueber Generationen stabil, sodass die BM25-Scores
        identisch zur Volltokenisierung bleiben.
        """
        ids_list = [str(x) for x in ids]
        lower_texts = [str(t) for t in texts]
        if not ids_list:
            return _BM25Tokenized(ids=[], vocab={}), _TokenCache([], [], []), 0, 0
        hashes = [self._text_hash(t) for t in lower_texts]
        prev_map: dict[str, tuple[list[int], str]] = {}
        vocab: list[str] = []
        if prev_cache is not None and prev_ids is not None:
            try:
                if (
                    len(prev_cache.doc_tokens) == len(prev_ids)
                    and len(prev_cache.doc_hashes) == len(prev_ids)
                    and all(isinstance(tok, str) for tok in prev_cache.vocab)
                ):
                    vocab = list(prev_cache.vocab)
                    for j, pid in enumerate(prev_ids):
                        prev_map[str(pid)] = (
                            prev_cache.doc_tokens[j],
                            prev_cache.doc_hashes[j],
                        )
            except Exception:  # noqa: BLE001 — defekter Cache -> Volltokenisierung
                prev_map = {}
                vocab = []
        token_to_gid = {tok: i for i, tok in enumerate(vocab)}
        if len(token_to_gid) != len(vocab):
            prev_map = {}
            vocab = []
            token_to_gid = {}

        full_tokens: list[Any] = [None] * len(ids_list)
        dirty_positions: list[int] = []
        reused = 0
        n_vocab_prev = len(vocab)
        for i, (pid, h) in enumerate(zip(ids_list, hashes)):
            old = prev_map.get(pid)
            if old is not None and old[1] == h:
                toks = old[0]
                if isinstance(toks, list) and all(
                    isinstance(x, int) and 0 <= x < n_vocab_prev for x in toks
                ):
                    full_tokens[i] = toks
                    reused += 1
                    continue
            dirty_positions.append(i)

        tokenized_docs = len(dirty_positions)
        if tokenized_docs:
            dirty_texts = [lower_texts[i] for i in dirty_positions]
            # Defaults von bm25s.tokenize beibehalten (nur Fortschrittsbalken aus).
            dirty_tok = bm25s.tokenize(dirty_texts, show_progress=False)
            local_to_global: dict[int, int] = {}
            for token, local_id in dirty_tok.vocab.items():
                gid = token_to_gid.get(token)
                if gid is None:
                    gid = len(vocab)
                    vocab.append(token)
                    token_to_gid[token] = gid
                local_to_global[int(local_id)] = gid
            for pos, doc_ids in zip(dirty_positions, dirty_tok.ids):
                full_tokens[pos] = [local_to_global[int(t)] for t in doc_ids]

        corpus_tokens = _BM25Tokenized(ids=full_tokens, vocab=token_to_gid)
        cache = _TokenCache(
            vocab=vocab,
            doc_tokens=full_tokens,
            doc_hashes=hashes,
        )
        return corpus_tokens, cache, tokenized_docs, reused

    @contextmanager
    def _read_lock(self) -> Iterator[None]:
        """Kompatibilitaetskontext: sperrt kurz die Snapshot-Referenz."""
        self._ensure_state()
        with self._lock:
            yield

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

        Der Vollaufbau arbeitet auf lokalen Listen und veroeffentlicht erst am
        Ende einen vollstaendigen Snapshot; der Cache wird als neue Generation
        atomar geschrieben.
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

        self._ensure_state()
        with self._build_lock:
            ids: list[str] = []
            texts: list[str] = []
            raw: list[str] = []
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
                        ids.append(chunk_id)
                        texts.append(chunk_text.lower())
                        raw.append(chunk_text)
                        id_session[chunk_id] = f"session:{sid}"
                    else:
                        for start in range(0, n - window_size + 1):
                            window_texts = turn_texts[start:start + window_size]
                            chunk_text = "\n".join(window_texts)
                            chunk_id = f"chunk::{sid}::{start}-{start+window_size-1}::turns"
                            ids.append(chunk_id)
                            texts.append(chunk_text.lower())
                            raw.append(chunk_text)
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
                    ids.append(pid_str)
                    texts.append(text.lower())
                    raw.append(text)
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
                    ids.append(pid_str)
                    texts.append(text.lower())
                    raw.append(text)
                    # W31-6: real session_id keeps its shared bucket; no session →
                    # its own per-point bucket (never the blanket `type` fallback).
                    id_session[pid_str] = _session_bucket(payload, pid_str)

            with self._condition:
                prev_snap = self._snapshot or {}
                prev_ids = prev_snap.get("ids") if isinstance(prev_snap, dict) else None
                prev_cache = prev_snap.get("token_cache") if isinstance(prev_snap, dict) else None
                prev_doc_cache = prev_snap.get("doc_cache") if isinstance(prev_snap, dict) else None
            aux = self._compute_aux(
                ids, texts, raw, points=points, id_session=id_session,
                prev_ids=prev_ids, prev_doc_cache=prev_doc_cache,
            )
            bm25_obj = None
            corpus_tokens = None
            token_cache = None
            tokenized_docs = reused_token_docs = 0
            started = time.monotonic()
            if texts:
                corpus_tokens, token_cache, tokenized_docs, reused_token_docs = (
                    self._tokenize_cached(ids, texts, prev_ids, prev_cache)
                )
                bm25_obj = bm25s.BM25()
                bm25_obj.index(corpus_tokens)
            build_seconds = time.monotonic() - started
            built_at = time.time()
            with self._condition:
                generation = int(self._generation or 0) + 1
            pub = self._make_bundle(
                ids, texts, raw, aux, bm25_obj, generation, built_at, build_seconds,
                token_cache=token_cache,
                tokenized_docs=tokenized_docs,
                reused_token_docs=reused_token_docs,
            )
            if bm25_obj is not None:
                self._write_bm25_cache_atomic(pub)
            with self._condition:
                self._ids = list(ids)
                self._texts = list(texts)
                self._texts_raw = list(raw)
                self._snapshot = pub
                self._known_ids = set(ids)
                self._oplog.clear()
                self._tombstones.clear()
                self._generation = generation
                self._bm25_generation = generation
                self._bm25_dirty = False
                self._dirty = False
                self._bm25_building = False
                self._apply_mirrors_locked(pub)
                self._condition.notify_all()

        return {
            "indexed": len(ids),
            "bm25_built": bm25_obj is not None,
            "collection": self.collection,
        }

    def _compute_aux(
        self,
        ids: list[str] | tuple[str, ...],
        texts: list[str] | tuple[str, ...],
        texts_raw: list[str] | tuple[str, ...],
        points: list[dict[str, Any]] | None = None,
        id_session: dict[str, str] | None = None,
        base_suppressed_ids: set[str] | None = None,
        prev_ids: list[str] | tuple[str, ...] | None = None,
        prev_doc_cache: _DocCache | None = None,
    ) -> dict[str, Any]:
        """Berechnet die Hilfsindizes auf einer Kopie (ohne self zu aendern).

        Gleiche Regeln wie bisher: chunk_id -> text, Dokumenthaeufigkeit je
        Term fuer die Abdeckungsregel, zurueckgezogene Eintraege, Session-Graph
        und Entity-Index (mit Reverse-Lookup). ``base_suppressed_ids`` traegt
        beim inkrementellen Bau die bereits bekannten zurueckgezogenen IDs
        weiter (Nachtrag-2-Nebenbefund). ``prev_doc_cache`` liefert fuer
        unveraenderte IDs die bereits berechneten Coverage-Begriffe und
        Entities; nur neue/geaenderte Dokumente laufen durch die Regexe."""
        chunk_text_lookup = {
            str(pid): txt for pid, txt in zip(ids, texts)
        }

        from collections import Counter as _Counter

        prev_map: dict[str, tuple[Any, Any, Any, Any]] = {}
        if prev_doc_cache is not None and prev_ids is not None:
            try:
                if (
                    len(prev_doc_cache.coverage_terms) == len(prev_ids)
                    and len(prev_doc_cache.entities) == len(prev_ids)
                    and len(prev_doc_cache.doc_hashes) == len(prev_ids)
                    and len(prev_doc_cache.raw_hashes) == len(prev_ids)
                ):
                    for j, pid in enumerate(prev_ids):
                        prev_map[str(pid)] = (
                            prev_doc_cache.doc_hashes[j],
                            prev_doc_cache.raw_hashes[j],
                            prev_doc_cache.coverage_terms[j],
                            prev_doc_cache.entities[j],
                        )
            except Exception:  # noqa: BLE001 — defekter Cache -> Vollberechnung
                prev_map = {}

        df = _Counter()
        doc_count = 0
        doc_hashes: list[str] = []
        raw_hashes: list[str] = []
        coverage_terms: list[Any] = []
        entities_out: list[Any] = []
        entity_index: dict[str, set[str]] = {}
        raw_aligned = len(texts_raw) == len(ids)
        for i, cid in enumerate(ids):
            txt = texts[i] if i < len(texts) else ""
            raw_txt = texts_raw[i] if raw_aligned else txt
            th = self._text_hash(str(txt))
            rh = self._text_hash(str(raw_txt))
            old = prev_map.get(str(cid))
            if old is not None and old[0] == th and old[1] == rh:
                terms = old[2]
                ents = old[3]
            else:
                # Deterministische Reihenfolge: reproduzierbare Hashes der
                # Generation auch ueber Prozesse/Neustarts hinweg.
                terms = tuple(sorted(set(_coverage_terms(str(txt)))))
                ents = tuple(sorted(self._extract_entities(str(raw_txt))))
            doc_hashes.append(th)
            raw_hashes.append(rh)
            coverage_terms.append(terms)
            entities_out.append(ents)
            if terms:
                doc_count += 1
                df.update(terms)
            for e in ents:
                entity_index.setdefault(e, set()).add(cid)

        suppressed_ids: set[str] = set()
        if points is None:
            suppressed_ids = set(base_suppressed_ids or ())
        else:
            for _p in points:
                _pl = _p.get("payload") or {}
                if _pl.get("lifecycle_status") in ("deprecated", "rolled_back"):
                    _pid = str(_p.get("id") or "")
                    if _pid:
                        suppressed_ids.add(_pid)
                        suppressed_ids.add(f"chunk::{_pid}")

        chunk_graph: dict[str, set[str]] = {}
        session_groups: dict[str, list[str]] = {}
        if id_session is not None:
            for cid in ids:
                sid = id_session.get(cid)
                if sid is None:
                    continue
                session_groups.setdefault(sid, []).append(cid)
        elif points:
            for p in points:
                payload = p.get("payload", {})
                sid = _session_bucket(payload, str(p.get("id", "")))
                session_groups.setdefault(sid, []).append(str(p.get("id", "")))
        for sid, pids in session_groups.items():
            if len(pids) < 2:
                continue
            pset = set(pids)
            for pid in pids:
                chunk_graph[pid] = pset - {pid}

        entity_index_reverse: dict[str, set[str]] = {}
        for entity_key, cids in entity_index.items():
            for cid in cids:
                entity_index_reverse.setdefault(cid, set()).add(entity_key)

        return {
            "chunk_text_lookup": chunk_text_lookup,
            "df": df,
            "doc_count": doc_count,
            "suppressed_ids": suppressed_ids,
            "chunk_graph": chunk_graph,
            "entity_index": entity_index,
            "entity_index_reverse": entity_index_reverse,
            "doc_cache": _DocCache(
                doc_hashes=doc_hashes,
                raw_hashes=raw_hashes,
                coverage_terms=coverage_terms,
                entities=entities_out,
            ),
        }

    def _rebuild_aux_indexes(
        self,
        points: list[dict[str, Any]] | None = None,
        id_session: dict[str, str] | None = None,
    ) -> None:
        """Rebuild the auxiliary indexes from the current local corpus.

        Synchroner Pfad fuer Tests und ausdrueckliche Aufrufer; der Worker
        nutzt ``_compute_aux`` auf einer Kopie und tauscht erst danach den
        veroeffentlichten Snapshot.
        """
        self._ensure_state()
        with self._lock:
            ids = list(self._ids)
            texts = list(self._texts)
            raw = list(self._texts_raw)
            if len(raw) != len(ids) or len(texts) != len(ids):
                n = len(ids)
                texts = (texts + [""] * n)[:n]
                raw = [
                    raw[i] if i < len(raw) else (texts[i] if i < len(texts) else "")
                    for i in range(n)
                ]
                self._texts = texts
                self._texts_raw = raw
            bm25_obj = self._bm25
            generation = self._generation
            built_at = float(getattr(self, "built_at", 0.0) or 0.0)
            build_seconds = float(getattr(self, "last_build_seconds", 0.0) or 0.0)
            base_suppressed = (
                set(self._suppressed_ids)
                if points is None and id_session is None
                else None
            )
            prev_snap = self._snapshot or {}
            prev_cache = prev_snap.get("token_cache") if isinstance(prev_snap, dict) else None
            prev_ids = prev_snap.get("ids") if isinstance(prev_snap, dict) else None
            prev_doc_cache = prev_snap.get("doc_cache") if isinstance(prev_snap, dict) else None
        aux = self._compute_aux(
            ids,
            texts,
            raw,
            points=points,
            id_session=id_session,
            base_suppressed_ids=base_suppressed,
            prev_ids=prev_ids,
            prev_doc_cache=prev_doc_cache,
        )
        pub = self._make_bundle(
            ids, texts, raw, aux, bm25_obj, generation, built_at, build_seconds,
            token_cache=prev_cache,
        )
        with self._condition:
            self._snapshot = pub
            self._known_ids = set(ids)
            self._bm25_dirty = False
            self._dirty = False
            self._apply_mirrors_locked(pub)
            self._condition.notify_all()

    def index_from_texts(self, texts: list[str], ids: list[str]) -> dict:
        """Build BM25 index from a list of texts (no Qdrant needed).

        Useful for testing or offline use. Dieser ausdrueckliche Vollaufbau
        ist synchron, arbeitet auf Kopien und veroeffentlicht erst am Ende
        einen vollstaendigen Snapshot.
        """
        if not HAS_BM25:
            raise ImportError("bm25s is required: pip install bm25s")
        self._ensure_state()
        ids_list = list(ids)
        texts_lower = [t.lower() for t in texts]
        texts_raw = list(texts)
        n = len(ids_list)
        if len(texts_lower) < n:
            texts_lower += [""] * (n - len(texts_lower))
            texts_raw += [""] * (n - len(texts_raw))
        elif len(texts_lower) > n:
            texts_lower = texts_lower[:n]
            texts_raw = texts_raw[:n]
        with self._build_lock:
            with self._condition:
                prev_snap = self._snapshot or {}
                prev_ids = prev_snap.get("ids") if isinstance(prev_snap, dict) else None
                prev_cache = prev_snap.get("token_cache") if isinstance(prev_snap, dict) else None
                prev_doc_cache = prev_snap.get("doc_cache") if isinstance(prev_snap, dict) else None
            aux = self._compute_aux(
                ids_list, texts_lower, texts_raw,
                prev_ids=prev_ids, prev_doc_cache=prev_doc_cache,
            )
            bm25_obj = None
            corpus_tokens = None
            token_cache = None
            tokenized_docs = reused_token_docs = 0
            started = time.monotonic()
            if texts_lower:
                corpus_tokens, token_cache, tokenized_docs, reused_token_docs = (
                    self._tokenize_cached(ids_list, texts_lower, prev_ids, prev_cache)
                )
                bm25_obj = bm25s.BM25()
                bm25_obj.index(corpus_tokens)
            build_seconds = time.monotonic() - started
            built_at = time.time()
            with self._condition:
                generation = int(self._generation or 0) + 1
            pub = self._make_bundle(
                ids_list,
                texts_lower,
                texts_raw,
                aux,
                bm25_obj,
                generation,
                built_at,
                build_seconds,
                token_cache=token_cache,
                tokenized_docs=tokenized_docs,
                reused_token_docs=reused_token_docs,
            )
            with self._condition:
                self._ids = list(ids_list)
                self._texts = list(texts_lower)
                self._texts_raw = list(texts_raw)
                self._snapshot = pub
                self._known_ids = set(ids_list)
                self._oplog.clear()
                self._tombstones.clear()
                self._generation = generation
                self._bm25_generation = generation
                self._bm25_dirty = False
                self._dirty = False
                self._bm25_building = False
                self._apply_mirrors_locked(pub)
                self._condition.notify_all()
        return {"indexed": len(ids_list), "bm25_built": bm25_obj is not None}

    # ── Entkoppelter BM25-Worker (Nachtrag 2) ──────────────────────────────

    @staticmethod
    def _debounce_seconds() -> float:
        return _env_float(
            "NEXUS_BM25_DEBOUNCE_S",
            _env_float("NEXUS_BM25_DEBOUNCE", 2.0, 0.0, 3600.0),
            0.0,
            3600.0,
        )

    @staticmethod
    def _max_debounce_seconds() -> float:
        return _env_float("NEXUS_BM25_MAX_DEBOUNCE_S", 30.0, 0.0, 86400.0)

    def _ensure_bm25_worker(self) -> None:
        """Startet den einen Daemon-Worker je Retriever beim ersten Bedarf."""
        if os.environ.get("NEXUS_BM25_WORKER", "1").strip() == "0":
            return
        self._ensure_state()
        with _META_INIT_LOCK:
            worker = getattr(self, "_bm25_worker", None)
            if worker is not None and worker.is_alive():
                return
            worker = threading.Thread(
                target=self._bm25_worker_loop,
                name="nexus-bm25-builder",
                daemon=True,
            )
            self._bm25_worker = worker
            worker.start()

    def _bm25_worker_loop(self) -> None:
        self._ensure_state()
        while True:
            with self._condition:
                while not self._stop_requested and not self._dirty:
                    self._condition.wait()
                if self._stop_requested:
                    return
                while not self._stop_requested:
                    if not self._dirty:
                        break
                    now = time.monotonic()
                    last_change = self._dirty_at
                    since = self._dirty_since or last_change
                    deadline = min(
                        last_change + self._debounce_seconds(),
                        since + self._max_debounce_seconds(),
                    )
                    if now >= deadline:
                        break
                    self._condition.wait(timeout=max(0.01, deadline - now))
                if self._stop_requested:
                    return
            try:
                built = self._build_once(force=False)
                if not built:
                    with self._condition:
                        self._condition.wait(timeout=0.05)
            except Exception as exc:  # noqa: BLE001 — Worker laeuft weiter
                log.warning("BM25 background rebuild failed: %s", exc)

    def _apply_ops_locked(self) -> tuple[set[str], set[str]]:
        """Wendet den Op-Log auf den Arbeitskorpus an (nur unter ``_lock``).

        Liefert (entfernte IDs, neu hinzugefuegte IDs) dieses Builds.
        """
        ids = self._ids
        texts = self._texts
        raw = self._texts_raw
        if len(texts) != len(ids) or len(raw) != len(ids):
            n = len(ids)
            if len(texts) < n:
                texts.extend([""] * (n - len(texts)))
            elif len(texts) > n:
                del texts[n:]
            if len(raw) < n:
                raw.extend(texts[len(raw):n])
            elif len(raw) > n:
                del raw[n:]
        if not self._oplog:
            return set(), set()
        pos = None
        built_removed: set[str] = set()
        added_ids: set[str] = set()
        for op in self._oplog:
            kind = op[0]
            if kind == "add":
                _, pid, lower, raw_text = op
                if pos is None:
                    pos = {p: i for i, p in enumerate(ids)}
                if pid in pos:
                    continue
                pos[pid] = len(ids)
                ids.append(pid)
                texts.append(lower)
                raw.append(raw_text)
                added_ids.add(pid)
            elif kind == "replace":
                _, pid, lower, raw_text = op
                if pos is None:
                    pos = {p: i for i, p in enumerate(ids)}
                i = pos.get(pid)
                if i is None:
                    continue
                if i < len(texts):
                    texts[i] = lower
                else:
                    while len(texts) <= i:
                        texts.append("")
                    texts[i] = lower
                while len(raw) <= i:
                    raw.append("")
                raw[i] = raw_text
            elif kind == "remove":
                _, rem_ids = op
                if not rem_ids:
                    continue
                remove_set = set(rem_ids)
                keep = [i for i, p in enumerate(ids) if p not in remove_set]
                if len(keep) != len(ids):
                    old_ids, old_texts, old_raw = ids, texts, raw
                    ids = [old_ids[i] for i in keep]
                    texts = [old_texts[i] if i < len(old_texts) else "" for i in keep]
                    raw = [old_raw[i] if i < len(old_raw) else "" for i in keep]
                    self._ids, self._texts, self._texts_raw = ids, texts, raw
                    pos = None
                built_removed.update(remove_set)
        self._oplog.clear()
        # Listen sicher ausrichten (nie IndexError bei einem halben Stand).
        n = len(ids)
        if len(texts) < n:
            texts.extend([""] * (n - len(texts)))
        elif len(texts) > n:
            del texts[n:]
        if len(raw) < n:
            raw.extend([""] * (n - len(raw)))
        elif len(raw) > n:
            del raw[n:]
        return built_removed, added_ids

    def _build_once(
        self,
        force: bool = False,
        timeout: float | None = None,
        wait: bool = False,
    ) -> bool:
        """Ein einzelner Single-Flight-Bau (Worker oder flush)."""
        self._ensure_state()
        if not HAS_BM25:
            return False
        if wait:
            if timeout is not None:
                acquired = self._build_lock.acquire(timeout=max(0.0, timeout))
            else:
                acquired = self._build_lock.acquire()
        else:
            acquired = self._build_lock.acquire(blocking=False)
        if not acquired:
            return False
        try:
            return self._build_locked(force=force)
        finally:
            self._build_lock.release()

    def _build_locked(self, force: bool = False) -> bool:
        """Baut den anstehenden Stand; der Aufrufer haelt ``_build_lock``."""
        with self._condition:
            if not self._dirty:
                return False
            if not force:
                now = time.monotonic()
                last_change = self._dirty_at
                since = self._dirty_since or last_change
                deadline = min(
                    last_change + self._debounce_seconds(),
                    since + self._max_debounce_seconds(),
                )
                if now < deadline:
                    return False
            built_removed, added_ids = self._apply_ops_locked()
            ids = tuple(self._ids)
            texts = tuple(self._texts)
            raw = tuple(self._texts_raw)
            generation = int(self._generation or 0)
            prev_snap = self._snapshot or {}
            prev_ids = prev_snap.get("ids") if isinstance(prev_snap, dict) else None
            prev_cache = prev_snap.get("token_cache") if isinstance(prev_snap, dict) else None
            prev_doc_cache = prev_snap.get("doc_cache") if isinstance(prev_snap, dict) else None
            suppressed_base = set(self._snapshot.get("suppressed_ids") or ())
            suppressed_base.update(built_removed)
            suppressed_base.difference_update(added_ids)
            built_at = time.time()
            self._dirty = False
            self._bm25_dirty = False
            self._bm25_building = True
        started = time.monotonic()
        try:
            aux = self._compute_aux(
                list(ids),
                list(texts),
                list(raw),
                base_suppressed_ids=suppressed_base,
                prev_ids=prev_ids,
                prev_doc_cache=prev_doc_cache,
            )
            bm25_obj = None
            token_cache = None
            tokenized_docs = reused_token_docs = 0
            if texts:
                corpus_tokens, token_cache, tokenized_docs, reused_token_docs = (
                    self._tokenize_cached(
                        list(ids), list(texts), prev_ids, prev_cache
                    )
                )
                bm25_obj = bm25s.BM25()
                bm25_obj.index(corpus_tokens)
            build_seconds = time.monotonic() - started
            pub = self._make_bundle(
                ids, texts, raw, aux, bm25_obj, generation, built_at, build_seconds,
                token_cache=token_cache,
                tokenized_docs=tokenized_docs,
                reused_token_docs=reused_token_docs,
            )
            if bm25_obj is not None:
                try:
                    self._write_bm25_cache_atomic(pub)
                except Exception as exc:  # noqa: BLE001 — Snapshot gilt trotzdem
                    log.warning("BM25 cache save failed (%s): %s", self._index_dir, exc)
            with self._condition:
                self._snapshot = pub
                self._tombstones.difference_update(built_removed)
                self._builds_total += 1
                self.builds_total = self._builds_total
                self.last_build_seconds = build_seconds
                self._bm25_building = False
                self._apply_mirrors_locked(pub)
                self._condition.notify_all()
            return True
        except Exception as exc:  # noqa: BLE001 — alter Index bleibt dienend
            with self._condition:
                self._bm25_building = False
                self._dirty = True
                self._bm25_dirty = True
                now = time.monotonic()
                self._dirty_at = now
                self._bm25_dirty_at = now
                self._dirty_since = now
                self._condition.notify_all()
            log.warning("BM25 background rebuild failed: %s", exc)
            return False

    def _bm25_tick_for_test(
        self, now: float | None = None, force: bool = False
    ) -> bool:
        """Testhaken: prueft die Ruhefrist zu ``now`` und baut synchron."""
        self._ensure_state()
        with self._condition:
            if not self._dirty:
                return False
            if not force:
                last_change = self._dirty_at
                since = self._dirty_since or last_change
                deadline = min(
                    last_change + self._debounce_seconds(),
                    since + self._max_debounce_seconds(),
                )
                if now is not None and float(now) < deadline:
                    return False
        return self._build_once(force=True, wait=True)

    def _flush_bm25(self, timeout: float | None = None) -> bool:
        """Baut einen anstehenden BM25-Stand sofort (fuer Tests/Aufrufer)."""
        return self.flush(timeout=timeout)

    def flush(self, timeout: float | None = None) -> bool:
        """Baut dirty sofort und wartet bis zum Publish (nicht im Write-Pfad)."""
        self._ensure_state()
        if not HAS_BM25:
            return False
        acquired = (
            self._build_lock.acquire(timeout=max(0.0, timeout))
            if timeout is not None
            else self._build_lock.acquire()
        )
        if not acquired:
            log.warning("BM25 flush timed out waiting for build lock")
            return False
        try:
            return self._build_locked(force=True)
        finally:
            self._build_lock.release()

    def stop(self, timeout: float = 60.0) -> bool:
        """Sauberes Herunterfahren: letzter flush() mit Timeout, Worker endet."""
        self._ensure_state()
        with self._condition:
            self._stop_requested = True
            worker = self._bm25_worker
            self._condition.notify_all()
        built = False
        try:
            if self._bm25_dirty:
                built = self.flush(timeout=timeout)
        finally:
            if (
                worker is not None
                and worker.is_alive()
                and worker is not threading.current_thread()
            ):
                worker.join(timeout=min(5.0, max(0.1, timeout)))
        return built

    def update_index(
        self,
        memories_to_add: list[tuple[str, str]] | None = None,
        memories_to_remove: list[str] | None = None,
    ) -> dict:
        """Incrementally update the BM25 index without a full Qdrant scroll.

        Der Write-Pfad ist O(1): unter kurzer Sperre werden nur Ops an den
        Op-Log angehaengt (``add``/``replace``/``remove``), ``_generation``
        erhoeht, ``dirty`` gesetzt und entfernte IDs in ``_tombstones``
        eingetragen. Kein Tokenize, kein Rebuild, kein Disk-I/O. Der einzelne
        Worker baut nach ~2 s Ruhe (Cap 30 s) auf einer Kopie und tauscht den
        Snapshot unter kurzer Sperre.

        Returns:
            dict mit ``added``, ``removed`` (angenommene Ops), ``total_ids``
            (Schätzung: Stand des Snapshots plus ausstehender Saldo),
            ``bm25_built`` und ``pending``.
        """
        if not HAS_BM25:
            raise ImportError("bm25s is required: pip install bm25s")

        self._ensure_state()
        to_add = memories_to_add or []
        to_remove = memories_to_remove or []
        added = 0
        removed = 0
        changed = False
        with self._condition:
            if to_remove:
                rem_ids: list[str] = []
                seen_rem: set[str] = set()
                for pid in to_remove:
                    if not isinstance(pid, str):
                        continue
                    if pid in self._known_ids:
                        self._known_ids.discard(pid)
                        removed += 1
                        if pid not in seen_rem:
                            seen_rem.add(pid)
                            rem_ids.append(pid)
                        self._tombstones.add(pid)
                if rem_ids:
                    self._oplog.append(("remove", tuple(rem_ids)))
                    changed = True

            if to_add:
                for pid, text in to_add:
                    if not isinstance(pid, str) or not isinstance(text, str):
                        continue
                    if pid in self._known_ids:
                        continue
                    self._known_ids.add(pid)
                    self._oplog.append(("add", pid, text.lower(), text))
                    self._tombstones.discard(pid)
                    added += 1
                    changed = True

            if changed:
                self._generation += 1
                was_dirty = self._dirty
                now = time.monotonic()
                self._dirty = True
                self._bm25_dirty = True
                self._dirty_at = now
                self._bm25_dirty_at = now
                if not was_dirty:
                    self._dirty_since = now
                self._condition.notify_all()
            total_ids = len(self._known_ids)
            snap = self._snapshot

        if changed:
            self._ensure_bm25_worker()
        return {
            "added": added,
            "removed": removed,
            "total_ids": total_ids,
            "bm25_built": snap.get("bm25") is not None,
            "pending": True,
        }

    def replace_indexed(
        self,
        replacements: list[tuple[str, str]] | None = None,
    ) -> dict:
        """Replace the indexed text of EXISTING ids (BM25 + raw sidecar).

        Der alte Text bleibt bis zum Publish (Debounce + Baudauer) auffindbar;
        danach ist der Stand konsistent. Der Write-Pfad haengt nur Replace-Ops
        an den Op-Log an.

        Returns: {replaced, missing, total_ids, bm25_built, pending}
        """
        if not HAS_BM25:
            raise ImportError("bm25s is required: pip install bm25s")
        self._ensure_state()
        pairs = [
            (pid, text)
            for pid, text in (replacements or [])
            if isinstance(pid, str) and isinstance(text, str)
        ]
        replaced = 0
        missing = 0
        changed = False
        with self._condition:
            if pairs:
                for pid, text in pairs:
                    if pid not in self._known_ids:
                        missing += 1
                        continue
                    self._oplog.append(("replace", pid, text.lower(), text))
                    replaced += 1
                    changed = True
            if changed:
                self._generation += 1
                was_dirty = self._dirty
                now = time.monotonic()
                self._dirty = True
                self._bm25_dirty = True
                self._dirty_at = now
                self._bm25_dirty_at = now
                if not was_dirty:
                    self._dirty_since = now
                self._condition.notify_all()
            total_ids = len(self._known_ids)
            snap = self._snapshot

        if changed:
            self._ensure_bm25_worker()
        return {
            "replaced": replaced,
            "missing": missing,
            "total_ids": total_ids,
            "bm25_built": snap.get("bm25") is not None,
            "pending": True,
        }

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

    # ── BM25 Cache (Generationen + Symlink + Manifest, Nachtrag 2) ──────────

    @contextmanager
    def _cache_write_lock(self) -> Iterator[None]:
        """Optionales prozessweites flock um das Schreiben der Generation."""
        lock_file = None
        locked = False
        try:
            lock_path = self._index_dir / "build.lock"
            lock_file = open(lock_path, "a+")
            try:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                locked = True
            except Exception:
                locked = False
            yield
        finally:
            if lock_file is not None:
                try:
                    if locked:
                        import fcntl

                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    lock_file.close()
                except Exception:
                    pass

    def _load_bm25_cache(self) -> bool:
        """Load persisted BM25 index from disk. Returns True if loaded.

        Aufloesung: ``current``-Symlink -> Generation; Manifest pruefen
        (count, Hashes, optional collection). Bei Fehler wird die naechste
        Generation versucht (Rueckfall auf die vorige). Existiert kein
        ``current``, wird das alte Layout (``bm25/`` + ``ids.json`` direkt im
        Basisordner bzw. ein ``CURRENT``-Zeiger) gelesen.
        """
        self._ensure_state()
        base = self._index_dir

        def _try_gen(gen_dir: Path, legacy_direct: bool = False) -> dict[str, Any]:
            manifest = None
            manifest_path = gen_dir / "manifest.json"
            manifest_bytes = None
            if not legacy_direct and manifest_path.exists():
                manifest_bytes = manifest_path.read_bytes()
                try:
                    manifest = json.loads(manifest_bytes.decode("utf-8"))
                except Exception as exc:
                    raise ValueError(f"manifest unlesbar: {exc}") from exc
                if not isinstance(manifest, dict):
                    raise ValueError("manifest ist kein Objekt")
            ids_file = gen_dir / "ids.json"
            texts_file = gen_dir / "texts.json"
            raw_file = gen_dir / "texts_raw.json"
            bm25_dir = gen_dir / "bm25"
            if not (bm25_dir.is_dir() and ids_file.exists() and texts_file.exists()):
                raise FileNotFoundError(f"unvollstaendige Generation: {gen_dir}")
            ids_bytes = ids_file.read_bytes()
            texts_bytes = texts_file.read_bytes()
            try:
                ids_obj = json.loads(ids_bytes.decode("utf-8"))
                texts_obj = json.loads(texts_bytes.decode("utf-8"))
            except Exception as exc:
                raise ValueError(f"JSON unlesbar: {exc}") from exc
            if not isinstance(ids_obj, list) or not isinstance(texts_obj, list):
                raise ValueError("ids/texts sind keine Listen")
            if len(texts_obj) != len(ids_obj):
                raise ValueError(
                    f"BM25 cache misaligned: {len(ids_obj)} ids vs "
                    f"{len(texts_obj)} texts ({base})"
                )
            raw_bytes = b""
            raw_obj: list[str] = []
            if raw_file.exists():
                raw_bytes = raw_file.read_bytes()
                raw_parsed = json.loads(raw_bytes.decode("utf-8"))
                if isinstance(raw_parsed, list) and len(raw_parsed) == len(ids_obj):
                    raw_obj = raw_parsed
                elif manifest is not None:
                    raise ValueError("texts_raw.json passt nicht zu ids")
                else:
                    raw_bytes = b""
            elif manifest is not None:
                # Manifest verlangt auch den Hash der Roh-Texte.
                raw_bytes = b""
            if manifest is not None:
                if manifest.get("version") not in (2, None):
                    raise ValueError(f"unbekannte Manifest-Version {manifest.get('version')}")
                coll = manifest.get("collection")
                if coll and getattr(self, "collection", None) and coll != self.collection:
                    raise ValueError(
                        f"Manifest-Collection {coll!r} passt nicht zu {self.collection!r}"
                    )
                if manifest.get("count") != len(ids_obj):
                    raise ValueError(
                        f"Manifest count {manifest.get('count')} != {len(ids_obj)}"
                    )
                checks = {
                    "sha256_ids": ids_bytes,
                    "sha256_texts": texts_bytes,
                    "sha256_texts_raw": raw_bytes,
                }
                for key, data in checks.items():
                    expected = manifest.get(key)
                    actual = hashlib.sha256(data).hexdigest()
                    if not expected or expected != actual:
                        raise ValueError(
                            f"Manifest {key} mismatch (hash mismatch) in {gen_dir.name}"
                        )
            # Token-Cache (Stufe 2a): fehlend/kaputt/alt -> Warnung + beim
            # naechsten Bau Volltokenisierung, Generation selbst bleibt gueltig.
            token_cache: _TokenCache | None = None
            manifest_dict = manifest or {}
            tokens_sha = manifest_dict.get("sha256_tokens")
            tokens_name = manifest_dict.get("tokens_file") or "tokens.json.gz"
            tokens_file = gen_dir / tokens_name
            if not tokens_sha:
                log.warning(
                    "BM25 token cache missing (%s, legacy generation without tokens): "
                    "full tokenization on next rebuild",
                    gen_dir.name if not legacy_direct else gen_dir,
                )
            else:
                try:
                    tokens_version = manifest_dict.get("tokens_version")
                    if tokens_version != 1:
                        raise ValueError(
                            f"unsupported tokens_version {tokens_version!r}"
                        )
                    if not tokens_file.exists():
                        raise FileNotFoundError(f"tokens file missing: {tokens_name}")
                    token_bytes = tokens_file.read_bytes()
                    if hashlib.sha256(token_bytes).hexdigest() != tokens_sha:
                        raise ValueError("tokens sha256 mismatch (hash mismatch)")
                    token_data = json.loads(gzip.decompress(token_bytes).decode("utf-8"))
                    if not isinstance(token_data, dict):
                        raise ValueError("tokens payload is not an object")
                    vocab = token_data.get("vocab")
                    doc_tokens = token_data.get("tokens")
                    doc_hashes = token_data.get("hashes")
                    if not isinstance(vocab, list) or not all(
                        isinstance(tok, str) for tok in vocab
                    ):
                        raise ValueError("tokens vocab invalid")
                    if len(set(vocab)) != len(vocab):
                        raise ValueError("tokens vocab has duplicates")
                    if not isinstance(doc_tokens, list) or not isinstance(doc_hashes, list):
                        raise ValueError("tokens/hashes are not lists")
                    if len(doc_tokens) != len(ids_obj) or len(doc_hashes) != len(ids_obj):
                        raise ValueError(
                            f"tokens count mismatch: tokens={len(doc_tokens)} "
                            f"hashes={len(doc_hashes)} ids={len(ids_obj)}"
                        )
                    n_vocab = len(vocab)
                    for i, doc in enumerate(doc_tokens):
                        if not isinstance(doc, list) or any(
                            not isinstance(x, int) or x < 0 or x >= n_vocab
                            for x in doc
                        ):
                            raise ValueError(f"tokens ids invalid in doc {i}")
                        if doc_hashes[i] != self._text_hash(str(texts_obj[i])):
                            raise ValueError(f"tokens text hash mismatch in doc {i}")
                    token_cache = _TokenCache(
                        vocab=list(vocab),
                        doc_tokens=[list(d) for d in doc_tokens],
                        doc_hashes=list(doc_hashes),
                    )
                except Exception as tok_exc:  # noqa: BLE001 — Index bleibt gueltig
                    log.warning(
                        "BM25 token cache invalid (%s): %s — full tokenization on next rebuild",
                        gen_dir,
                        tok_exc,
                    )
                    token_cache = None
            # Dokument-Cache fuer Coverage-Begriffe + Entities (Stufe 2a):
            # fehlend/kaputt/alt -> Warnung + beim naechsten Bau Vollberechnung.
            doc_cache: _DocCache | None = None
            manifest_dict = manifest or {}
            doc_aux_sha = manifest_dict.get("sha256_doc_aux")
            doc_aux_name = manifest_dict.get("doc_aux_file") or "doc_aux.json.gz"
            doc_aux_file = gen_dir / doc_aux_name
            if not doc_aux_sha:
                log.warning(
                    "BM25 doc aux cache missing (%s, legacy generation without doc aux): "
                    "full aux on next rebuild",
                    gen_dir.name if not legacy_direct else gen_dir,
                )
            else:
                try:
                    doc_aux_version = manifest_dict.get("doc_aux_version")
                    if doc_aux_version != 1:
                        raise ValueError(
                            f"unsupported doc_aux_version {doc_aux_version!r}"
                        )
                    if not doc_aux_file.exists():
                        raise FileNotFoundError(f"doc aux file missing: {doc_aux_name}")
                    doc_aux_bytes = doc_aux_file.read_bytes()
                    if hashlib.sha256(doc_aux_bytes).hexdigest() != doc_aux_sha:
                        raise ValueError("doc aux sha256 mismatch (hash mismatch)")
                    doc_aux_data = json.loads(
                        gzip.decompress(doc_aux_bytes).decode("utf-8")
                    )
                    if not isinstance(doc_aux_data, dict):
                        raise ValueError("doc aux payload is not an object")
                    d_text_hashes = doc_aux_data.get("text_hashes")
                    d_raw_hashes = doc_aux_data.get("raw_hashes")
                    d_coverage = doc_aux_data.get("coverage")
                    d_entities = doc_aux_data.get("entities")
                    if not (
                        isinstance(d_text_hashes, list)
                        and isinstance(d_raw_hashes, list)
                        and isinstance(d_coverage, list)
                        and isinstance(d_entities, list)
                    ):
                        raise ValueError("doc aux fields are not lists")
                    n_docs = len(ids_obj)
                    if not (
                        len(d_text_hashes) == n_docs
                        and len(d_raw_hashes) == n_docs
                        and len(d_coverage) == n_docs
                        and len(d_entities) == n_docs
                    ):
                        raise ValueError(
                            f"doc aux count mismatch: text={len(d_text_hashes)} "
                            f"raw={len(d_raw_hashes)} coverage={len(d_coverage)} "
                            f"entities={len(d_entities)} ids={n_docs}"
                        )
                    cov_out: list[tuple[str, ...]] = []
                    ent_out: list[tuple[str, ...]] = []
                    for i in range(n_docs):
                        if d_text_hashes[i] != self._text_hash(str(texts_obj[i])):
                            raise ValueError(f"doc aux text hash mismatch in doc {i}")
                        if d_raw_hashes[i] != self._text_hash(str(raw_obj[i])):
                            raise ValueError(f"doc aux raw hash mismatch in doc {i}")
                        terms = d_coverage[i]
                        ents = d_entities[i]
                        if not isinstance(terms, list) or not all(
                            isinstance(x, str) for x in terms
                        ):
                            raise ValueError(f"doc aux coverage invalid in doc {i}")
                        if not isinstance(ents, list) or not all(
                            isinstance(x, str) for x in ents
                        ):
                            raise ValueError(f"doc aux entities invalid in doc {i}")
                        cov_out.append(tuple(terms))
                        ent_out.append(tuple(ents))
                    doc_cache = _DocCache(
                        doc_hashes=list(d_text_hashes),
                        raw_hashes=list(d_raw_hashes),
                        coverage_terms=cov_out,
                        entities=ent_out,
                    )
                except Exception as aux_exc:  # noqa: BLE001 — Index bleibt gueltig
                    log.warning(
                        "BM25 doc aux cache invalid (%s): %s — full aux on next rebuild",
                        gen_dir,
                        aux_exc,
                    )
                    doc_cache = None
            bm25_obj = bm25s.BM25.load(bm25_dir)
            return {
                "ids": list(ids_obj),
                "texts": list(texts_obj),
                "texts_raw": list(raw_obj),
                "bm25": bm25_obj,
                "manifest": manifest or {},
                "legacy": manifest is None,
                "token_cache": token_cache,
                "doc_cache": doc_cache,
            }

        candidates: list[tuple[Path, bool]] = []
        warnings_seen: list[str] = []

        def _add_candidate(path: Path, legacy: bool = False) -> None:
            try:
                rp = path.resolve()
            except OSError:
                rp = path
            for p, _ in candidates:
                try:
                    if p.resolve() == rp:
                        return
                except OSError:
                    if p == path:
                        return
            candidates.append((path, legacy))

        current_link = base / "current"
        if current_link.is_symlink() or current_link.exists():
            try:
                target = os.readlink(current_link)
                target_path = Path(target)
                if not target_path.is_absolute():
                    target_path = base / target_path
                if target_path.exists():
                    _add_candidate(target_path)
                else:
                    warnings_seen.append(f"current zeigt auf fehlendes Ziel {target!r}")
            except OSError as exc:
                warnings_seen.append(f"current nicht lesbar: {exc}")

        legacy_pointer = base / "CURRENT"
        if legacy_pointer.is_file():
            try:
                gen = legacy_pointer.read_text(encoding="utf-8").strip()
                if gen and "/" not in gen and "\\" not in gen and gen not in (".", ".."):
                    _add_candidate(base / gen)
            except OSError as exc:
                warnings_seen.append(f"CURRENT nicht lesbar: {exc}")

        try:
            if base.is_dir():
                for child in sorted(
                    base.iterdir(),
                    key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                    reverse=True,
                ):
                    if (
                        child.is_dir()
                        and child.name.startswith("gen-")
                        and ".tmp-" not in child.name
                    ):
                        _add_candidate(child)
        except OSError:
            pass

        # Altes Layout direkt im Basisordner (Vor-Generationen-Layout).
        if (base / "bm25").is_dir() and (base / "ids.json").exists():
            _add_candidate(base, legacy=True)

        last_error: Exception | None = None
        for path, legacy in candidates:
            try:
                loaded = _try_gen(path, legacy_direct=legacy)
                ids = loaded["ids"]
                texts = loaded["texts"]
                raw = loaded["texts_raw"]
                manifest = loaded["manifest"]
                loaded_doc_cache = loaded.get("doc_cache")
                aux = self._compute_aux(
                    ids, texts, raw,
                    prev_ids=ids, prev_doc_cache=loaded_doc_cache,
                )
                self._refresh_suppressed_ids()
                aux["suppressed_ids"] = set(self._suppressed_ids or ())
                generation = int(manifest.get("generation") or 0)
                built_at = float(manifest.get("built_at") or 0.0)
                build_seconds = float(manifest.get("build_seconds") or 0.0)
                loaded_cache = loaded.get("token_cache")
                pub = self._make_bundle(
                    ids,
                    texts,
                    raw,
                    aux,
                    loaded["bm25"],
                    generation,
                    built_at,
                    build_seconds,
                    token_cache=loaded_cache,
                    tokenized_docs=0,
                    reused_token_docs=len(ids) if loaded_cache is not None else 0,
                )
                with self._condition:
                    self._ids = list(ids)
                    self._texts = list(texts)
                    self._texts_raw = list(raw)
                    self._snapshot = pub
                    self._known_ids = set(ids)
                    self._oplog.clear()
                    self._tombstones.clear()
                    self._generation = generation
                    self._bm25_generation = generation
                    self._bm25_dirty = False
                    self._dirty = False
                    self._bm25_building = False
                    self._apply_mirrors_locked(pub)
                    self._condition.notify_all()
                return True
            except Exception as exc:
                last_error = exc
                log.warning("BM25 cache load failed (%s): %s", path, exc)

        for w in warnings_seen:
            log.warning("BM25 cache load warning (%s): %s", base, w)
        if candidates and last_error is not None:
            log.warning("BM25 cache load failed (%s): %s", base, last_error)
        empty_aux = {
            "chunk_text_lookup": {},
            "df": None,
            "doc_count": 0,
            "suppressed_ids": set(),
            "chunk_graph": {},
            "entity_index": {},
            "entity_index_reverse": {},
        }
        with self._condition:
            self._ids = []
            self._texts = []
            self._texts_raw = []
            self._snapshot = self._make_bundle(
                [], [], [], empty_aux, None, self._generation, 0.0, 0.0
            )
            self._known_ids = set()
            self._oplog.clear()
            self._tombstones.clear()
            self._bm25_dirty = False
            self._dirty = False
            self._apply_mirrors_locked(self._snapshot)
            self._condition.notify_all()
        return False

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        try:
            fd = os.open(str(path), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    def _write_bm25_cache_atomic(self, pub: dict[str, Any]) -> bool:
        """Schreibt eine neue Generation + Manifest und tauscht ``current``.

        Layout: ``gen-<n>/`` mit ``bm25/``, ``ids.json``, ``texts.json``,
        ``texts_raw.json``, ``tokens.json.gz`` (Token-Cache, Stufe 2a) und
        ``manifest.json``; ``current`` ist ein Symlink auf die neue Generation
        und wird per os.replace auf einem Temp-Symlink atomar gesetzt. Alte
        Generationen werden auf die letzten 2 gepruned.
        """
        if pub.get("bm25") is None:
            return False
        tmp_dir: Path | None = None
        tmp_link: Path | None = None
        final_dir: Path | None = None
        try:
            self._index_dir.mkdir(parents=True, exist_ok=True)
            with self._cache_write_lock():
                generation = int(pub.get("generation") or 0)
                uniq = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
                gen_name = f"gen-{generation}"
                if (self._index_dir / gen_name).exists():
                    # Kollision (z. B. zweiter Prozess mit gleicher Generation):
                    # eindeutiger Name, Manifest behaelt die Generation.
                    gen_name = f"gen-{generation}-{uniq}"
                tmp_dir = self._index_dir / f"gen-{generation}.tmp-{uniq}"
                tmp_dir.mkdir(parents=True, exist_ok=False)
                ids_list = list(pub.get("ids") or ())
                texts_list = list(pub.get("texts") or ())
                raw_list = list(pub.get("texts_raw") or ())
                ids_bytes = json.dumps(ids_list, ensure_ascii=False).encode("utf-8")
                texts_bytes = json.dumps(texts_list, ensure_ascii=False).encode("utf-8")
                raw_bytes = json.dumps(raw_list, ensure_ascii=False).encode("utf-8")

                token_cache = pub.get("token_cache")
                tokens_bytes = None
                if (
                    token_cache is not None
                    and len(getattr(token_cache, "doc_tokens", []) or []) == len(ids_list)
                    and len(getattr(token_cache, "doc_hashes", []) or []) == len(ids_list)
                ):
                    token_payload = {
                        "version": 1,
                        "algorithm": "sha256",
                        "vocab": list(token_cache.vocab),
                        "tokens": token_cache.doc_tokens,
                        "hashes": token_cache.doc_hashes,
                    }
                    raw_tokens = json.dumps(
                        token_payload, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    tokens_bytes = gzip.compress(raw_tokens, compresslevel=1)

                doc_cache = pub.get("doc_cache")
                doc_aux_bytes = None
                if (
                    doc_cache is not None
                    and len(getattr(doc_cache, "coverage_terms", []) or []) == len(ids_list)
                    and len(getattr(doc_cache, "entities", []) or []) == len(ids_list)
                    and len(getattr(doc_cache, "doc_hashes", []) or []) == len(ids_list)
                    and len(getattr(doc_cache, "raw_hashes", []) or []) == len(ids_list)
                ):
                    doc_aux_payload = {
                        "version": 1,
                        "algorithm": "sha256",
                        "text_hashes": doc_cache.doc_hashes,
                        "raw_hashes": doc_cache.raw_hashes,
                        "coverage": [list(t) for t in doc_cache.coverage_terms],
                        "entities": [list(e) for e in doc_cache.entities],
                    }
                    raw_doc_aux = json.dumps(
                        doc_aux_payload, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    doc_aux_bytes = gzip.compress(raw_doc_aux, compresslevel=1)

                bm25_dir = tmp_dir / "bm25"
                pub["bm25"].save(bm25_dir, show_progress=False)
                files_to_write = [
                    ("ids.json", ids_bytes),
                    ("texts.json", texts_bytes),
                    ("texts_raw.json", raw_bytes),
                ]
                if tokens_bytes is not None:
                    files_to_write.append(("tokens.json.gz", tokens_bytes))
                if doc_aux_bytes is not None:
                    files_to_write.append(("doc_aux.json.gz", doc_aux_bytes))
                for name, data in files_to_write:
                    with open(tmp_dir / name, "wb") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                manifest = {
                    "version": 2,
                    "generation": generation,
                    "collection": self.collection,
                    "count": len(ids_list),
                    "sha256_ids": hashlib.sha256(ids_bytes).hexdigest(),
                    "sha256_texts": hashlib.sha256(texts_bytes).hexdigest(),
                    "sha256_texts_raw": hashlib.sha256(raw_bytes).hexdigest(),
                    "built_at": pub.get("built_at", time.time()),
                    "build_seconds": float(pub.get("build_seconds") or 0.0),
                    "tokenized_docs": int(pub.get("tokenized_docs") or 0),
                    "reused_token_docs": int(pub.get("reused_token_docs") or 0),
                }
                # Regel: Jede Aenderung an Tokenisierungsparametern, an
                # _coverage_terms oder an _extract_entities erhoeht die
                # jeweilige Cache-Version; der Loader akzeptiert nur == 1.
                if tokens_bytes is not None:
                    manifest["sha256_tokens"] = hashlib.sha256(tokens_bytes).hexdigest()
                    manifest["tokens_file"] = "tokens.json.gz"
                    manifest["tokens_version"] = 1
                if doc_aux_bytes is not None:
                    manifest["sha256_doc_aux"] = hashlib.sha256(doc_aux_bytes).hexdigest()
                    manifest["doc_aux_file"] = "doc_aux.json.gz"
                    manifest["doc_aux_version"] = 1
                with open(tmp_dir / "manifest.json", "wb") as f:
                    f.write(json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
                    f.flush()
                    os.fsync(f.fileno())
                # auch die von bm25s geschriebenen Dateien sichern
                for root, _dirs, files in os.walk(tmp_dir):
                    for fname in files:
                        try:
                            fd = os.open(os.path.join(root, fname), os.O_RDONLY)
                            try:
                                os.fsync(fd)
                            finally:
                                os.close(fd)
                        except OSError:
                            pass
                    self._fsync_dir(Path(root))

                final_dir = self._index_dir / gen_name
                os.rename(tmp_dir, final_dir)
                tmp_dir = None
                self._fsync_dir(self._index_dir)

                tmp_link = self._index_dir / f".current.tmp-{uniq}"
                os.symlink(gen_name, tmp_link)
                _swap_current_link(tmp_link, self._index_dir / "current")
                tmp_link = None
                self._fsync_dir(self._index_dir)

                # Alte Generationen auf die letzten 2 pruefen.
                gen_dirs = [
                    d
                    for d in self._index_dir.iterdir()
                    if d.is_dir()
                    and d.name.startswith("gen-")
                    and ".tmp-" not in d.name
                ]
                gen_dirs.sort(
                    key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                    reverse=True,
                )
                keep = [final_dir]
                for d in gen_dirs:
                    if d.name != final_dir.name and len(keep) < 2:
                        keep.append(d)
                keep_names = {d.name for d in keep}
                for d in gen_dirs:
                    if d.name not in keep_names:
                        shutil.rmtree(d, ignore_errors=True)
            return True
        except Exception as exc:
            if tmp_link is not None:
                try:
                    os.unlink(tmp_link)
                except OSError:
                    pass
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            # Eine bereits umbenannte, aber nicht als current gesetzte
            # Generation ist ein harmloser Waisenordner; der Loader faellt
            # auf current zurueck. Nichts Loeschen ausserhalb des Caches.
            try:
                if getattr(self, "_index_dir", None):
                    self._index_dir.mkdir(parents=True, exist_ok=True)
                    log.warning("BM25 cache save failed (%s): %s", self._index_dir, exc)
            except Exception:
                pass
            return False

    def _save_bm25_cache(self) -> bool:
        """Persist current BM25 snapshot to disk. Returns True on success."""
        self._ensure_state()
        pub = self._get_snapshot()
        if pub.get("bm25") is None:
            return False
        return self._write_bm25_cache_atomic(pub)

    # ── Search ──────────────────────────────────────────────────────────────

    def search_bm25(self, query: str, top_k: int = 10) -> list[dict]:
        """Keyword search via BM25.

        Liest einmal den veroeffentlichten Snapshot (IDs, Texte und BM25 aus
        derselben Generation) und filtert Tombstones heraus. Waehrend eines
        Rebuilds liefert die Suche weiter den alten vollstaendigen Index.
        """
        local_snap = getattr(getattr(self, "_snap_local", None), "snap", None)
        if local_snap is not None:
            snap = local_snap
            tombstones = getattr(self._snap_local, "tombstones", frozenset())
        else:
            snap, tombstones = self._get_snapshot_and_tombstones()
        bm25_obj = snap.get("bm25")
        ids = snap.get("ids") or ()
        texts = snap.get("texts") or ()
        if bm25_obj is None or not ids:
            return []
        query_tokens = bm25s.tokenize(query.lower(), show_progress=False)
        results = bm25_obj.retrieve(
            query_tokens, k=min(top_k, len(ids)), show_progress=False
        )

        hits = []
        for rank, doc_idx in enumerate(results.documents[0]):
            score = float(results.scores[0][rank])
            idx = int(doc_idx)
            if idx < len(ids):
                doc_id = ids[idx]
                if doc_id in tombstones:
                    continue
                hits.append({
                    "id": doc_id,
                    "score": score,
                    "rank": rank + 1,
                    "method": "bm25",
                    "text": (texts[idx] if idx < len(texts) else "")[:200],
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
        """Full hybrid search ueber genau einen veroeffentlichten Snapshot."""
        snap, tombstones = self._get_snapshot_and_tombstones()
        local = self._snap_local
        prev_snap = getattr(local, "snap", None)
        prev_tomb = getattr(local, "tombstones", frozenset())
        local.snap = snap
        local.tombstones = tombstones
        try:
            return self._search_hybrid_locked(
                query=query,
                query_vector=query_vector,
                top_k=top_k,
                graph_boost=graph_boost,
                rerank=rerank,
                reranker=reranker,
                stepback_query=stepback_query,
                stepback_weight=stepback_weight,
                graph_expand=graph_expand,
                entity_boost=entity_boost,
                _snap=snap,
                _tombstones=tombstones,
            )
        finally:
            local.snap = prev_snap
            local.tombstones = prev_tomb

    def _search_hybrid_locked(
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
        _snap: dict[str, Any] | None = None,
        _tombstones: frozenset[str] | None = None,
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
        if _snap is None or _tombstones is None:
            snap, tombstones = self._get_snapshot_and_tombstones()
            if _snap is None:
                _snap = snap
            if _tombstones is None:
                _tombstones = tombstones
        snap = _snap
        tombstones = _tombstones or frozenset()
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
        if tombstones:
            fused = [r for r in fused if r.get("id") not in tombstones]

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
            fused = self._graph_expand(fused, top_k, _snap=snap)

        # Entity Boost: promote results matching query entities
        if entity_boost and fused:
            fused = self._entity_boost(fused, query, _snap=snap)
            fused.sort(key=lambda x: x.get("rrf_score", 0), reverse=True)

        # Abdeckungsregel (16.11.2026): Deckt genau ein Eintrag die Abfrage
        # vollstaendig ab, gehoert er nach vorn. Steht bewusst GANZ AM ENDE,
        # unmittelbar vor dem Schnitt: Graph-Boost, Rerank, Step-Back und
        # Entity-Boost sortieren danach noch um (Step-Back und Entity-Boost
        # rufen sogar sort()), und ein frueherer Einschub wurde davon wieder
        # aufgehoben — gemessen am 16.11.2026: isoliert wirkte die Regel, im
        # Dienst nicht.
        fused = self._apply_coverage(
            fused, query, _snap=snap, _tombstones=tombstones
        )
        if tombstones:
            fused = [r for r in fused if r.get("id") not in tombstones]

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

    def _graph_expand(
        self,
        ranked: list[dict],
        top_k: int,
        _snap: dict[str, Any] | None = None,
    ) -> list[dict]:
        """Expand results with graph neighbors from the same session.

        Liest Session-Graph und Text-Lookup aus demselben veroeffentlichten
        Snapshot, nie aus einem halb getauschten Stand.
        """
        pub = _snap if _snap is not None else self._get_snapshot()
        chunk_graph = pub.get("chunk_graph") or {}
        chunk_text_lookup = pub.get("chunk_text_lookup") or {}
        if not chunk_graph:
            return ranked[:top_k]

        seen_ids = {r.get("id", "") for r in ranked}
        expanded = list(ranked)

        for r in ranked:
            cid = r.get("id", "")
            neighbors = chunk_graph.get(cid, set())
            for nid in neighbors:
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    neighbor_text = chunk_text_lookup.get(nid, "")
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

    def _entity_boost(
        self,
        ranked: list[dict],
        query: str,
        _snap: dict[str, Any] | None = None,
    ) -> list[dict]:
        """Boost results that contain entities matching the query.

        Nutzt den Entity-Index und den Reverse-Lookup aus demselben
        veroeffentlichten Snapshot.
        """
        pub = _snap if _snap is not None else self._get_snapshot()
        entity_index = pub.get("entity_index") or {}
        entity_index_reverse = pub.get("entity_index_reverse") or {}
        if not entity_index:
            return ranked
        query_entities = self._extract_entities(query)
        if not query_entities:
            return ranked
        if not entity_index_reverse:
            entity_index_reverse = {}
            for entity_key, cids in entity_index.items():
                for cid in cids:
                    entity_index_reverse.setdefault(cid, set()).add(entity_key)
        for item in ranked:
            cid = item.get("id", "")
            if not cid:
                continue
            chunk_ents = entity_index_reverse.get(cid, set())
            matches = chunk_ents & query_entities
            if matches:
                boost = 1.0 + min(len(matches), 3) * 0.1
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

    def _rare_query_terms(
        self,
        query: str,
        _snap: dict[str, Any] | None = None,
    ) -> list[str]:
        """Terme der Abfrage, die im eigenen Bestand selten sind (16.11.2026)."""
        pub = _snap if _snap is not None else self._get_snapshot()
        df = pub.get("df")
        doc_count = pub.get("doc_count") or 0
        if not df or not doc_count:
            return []
        gesehen: list[str] = []
        for term in _coverage_terms(query):
            if term in gesehen:
                continue
            if df.get(term, 0) / doc_count <= COVERAGE_RARE_DF_RATIO:
                gesehen.append(term)
        return gesehen

    def _apply_coverage(
        self,
        ranked: list[dict],
        query: str,
        _snap: dict[str, Any] | None = None,
        _tombstones: frozenset[str] | None = None,
    ) -> list[dict]:
        """Der einzige Volltreffer kommt nach vorn (16.11.2026)."""
        if len(ranked) < 2:
            return ranked
        pub = _snap if _snap is not None else self._get_snapshot()
        _selten = self._rare_query_terms(query, _snap=pub)
        if len(_selten) < COVERAGE_MIN_RARE_TERMS:
            return ranked
        suppressed_ids = set(pub.get("suppressed_ids") or ())
        if _tombstones:
            suppressed_ids.update(_tombstones)

        gesucht = _coverage_terms(query)
        volltreffer = []
        for treffer in ranked:
            if str(treffer.get("id") or "") in suppressed_ids:
                continue  # zurueckgezogen — nicht sichtbar, darf nicht zaehlen
            vorhanden = set(_coverage_terms(treffer.get("text") or ""))
            if all(term in vorhanden for term in gesucht):
                volltreffer.append(treffer)

        if len(volltreffer) != 1:
            return ranked
        sieger = volltreffer[0]
        sieger = dict(sieger)
        sieger["coverage_win"] = True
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

        # Text lookup (aus demselben veroeffentlichten Snapshot wie BM25)
        id_to_text = {}
        with self._read_lock():
            pub = self._get_published()
            pub_ids = pub.get("ids") or []
            pub_texts = pub.get("texts") or []
        if pub_ids and pub_texts:
            for i, did in enumerate(pub_ids):
                if i < len(pub_texts):
                    id_to_text[did] = pub_texts[i][:200]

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