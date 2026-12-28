"""Stichwortindex mit Seltenheitsgewichtung (BM25) fuer die Einspielung.

Warum ein eigener Index: Die Aehnlichkeitssuche findet eine Notiz nur, wenn sie
aehnlich formuliert ist wie die Frage. Ein Fakt, der ein seltenes Wort der Frage
woertlich traegt, geht dabei unter, weil kurze Etiketten ("concept: ...") naeher
liegen. Ein BM25-Index gewichtet genau dieses seltene Wort hoch und liefert die
Kandidaten, die die Aehnlichkeit verpasst.

Der Index liegt in einer eigenen SQLite-Datei (FTS5) und wird aus einem
vollstaendigen, seitenweisen Lesen der Sammlung gebaut. Er ist unabhaengig von
Qdrant: Schreiben in die Sammlung findet hier nicht statt. Ist die Datei kaputt
oder fehlt sie, faellt der Aufrufer auf die reine Aehnlichkeitssuche zurueck.

Oeffentliche Schnittstelle:
    tokenize            Wortmarken einer Zeile (Umlaute gefaltet, Versionen ganz)
    build_index         Index aus einer Punktliste bauen (atomar)
    build_from_qdrant   Index aus der Sammlung bauen (nur lesend)
    upsert_point        einen Punkt nach einem Schreiben nachziehen
    upsert_points       einen Batch (bis zu 200) in einer Transaktion nachziehen
    remove_points       geloeschte Punkte sofort entfernen und Index entwerten
    mark_dirty          Schreibhinweis ohne I/O (Worker baut/zieht nach)
    KeywordIndex        Lesen/Suchen, mit Eignungspruefung
    ensure_index        Index liefern, ohne Netz; Worker prueft/aktualisiert
    rrf_fuse            Verschmelzung zweier Ranglisten (Reciprocal Rank Fusion)
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

try:  # POSIX; unter Windows bleibt der prozessuebergreifende Lock aus.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("nexus.hermes_plugin.keyword_index")

# Umlaute werden gefaltet, damit "Heizöl" und "Heizoel" dasselbe Wort sind.
_UMLAUT_FOLD = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss",
    "Ä": "ae", "Ö": "oe", "Ü": "ue",
})

# Wortmarke: Buchstaben/Ziffern, Punkte nur zwischen Ziffernbloecken. Dadurch
# bleibt "0.23.1" ein Token, waehrend "Heizöl-Lieferant" an der Fuge zerfaellt.
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*")

# FTS5 (unicode61) behandelt den Unterstrich als Wortzeichen. Punktierte
# Versionen werden deshalb intern auf Unterstriche abgebildet; andernfalls
# zerlegt der Tokenizer "0.23.1" in "0", "23", "1" und die Frage trifft nie.
_VERSION_DOT = "_"

_FTS_TOKENIZER = "unicode61 remove_diacritics 0"

# Ab dieser Zeilenzahl wird in Bloecken geschrieben (Speicher schonen).
_INSERT_BATCH = 1000

# Obergrenze der Warteschlange schlanker Payloads je Indexdatei. Laeuft sie
# ueber, bleibt nur das Dirty-Flag stehen; der naechste Vollaufbau holt alles.
_QUEUE_CAP = 500

# Ein Upsert-Batch des Workers (eine Transaktion).
_UPSERT_BATCH = 200

# Modulweiter Zustand je Indexdatei und der eine Hintergrund-Worker.
_STATE_LOCK = threading.RLock()
_STATES: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_RW_LOCKS: Dict[str, "_ReadWriteLock"] = {}
_WORKER_LOCK = threading.Lock()
_WORKER: Optional[threading.Thread] = None
# Profil-Home fuer Worker-Threads und verschachtelte Aufrufe ohne Wirts-Kontext.
_SCOPE_HOME: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "nexus_fts_scope_home", default=None)


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """Ganzzahl aus der Umgebung, begrenzt; ein kaputter Wert faellt zurueck."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(lo, min(hi, int(str(raw).strip())))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    """Gleitkommazahl aus der Umgebung, begrenzt; kaputter Wert faellt zurueck."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(lo, min(hi, float(str(raw).strip())))
    except (TypeError, ValueError):
        return default


def _active_hermes_home() -> str:
    """Aktives Hermes-Profil-Home: Kontext-Override des Wirts, sonst Startwert.

    In einem Hermes-Prozess mit mehreren Profilen liefert
    ``hermes_constants.get_hermes_home()`` das gerade geroutete Profil; der
    prozessweite ``HERMES_HOME``-Startwert ist nur der Rueckfall ausserhalb
    von Hermes. Das Plugin reicht sein in ``initialize()`` gebundenes
    ``hermes_home`` ohnehin ausdruecklich durch.
    """
    # Kein Importversuch auf dem heissen Schreibpfad: ein fehlschlagender
    # Import von hermes_constants kostete unter Windows Millisekunden je
    # mark_dirty. In Hermes ist das Modul bereits geladen; sonst gilt der
    # HERMES_HOME-Startwert (der Provider reicht sein Profil ohnehin durch).
    host = sys.modules.get("hermes_constants")
    getter = getattr(host, "get_hermes_home", None)
    if getter is not None:
        try:
            return str(getter())
        except Exception:
            pass
    home = os.environ.get("HERMES_HOME", "").strip() or "~/.hermes"
    return os.path.expanduser(home)


def _profile_home(hermes_home: Optional[Any] = None) -> str:
    """Rohes Profil-Home fuer diesen Aufruf (explizit, Kontext oder aktiv)."""
    if hermes_home is not None and str(hermes_home).strip():
        return str(hermes_home).strip()
    ctx = _SCOPE_HOME.get()
    if ctx:
        return str(ctx).strip()
    return _active_hermes_home()


def _normalize_profile_key(home: str) -> str:
    """Normalisierter Pfad eines bereits bestimmten Profil-Homes."""
    raw = os.path.expanduser(home)
    return os.path.normpath(os.path.abspath(raw))


def _profile_key(hermes_home: Optional[Any] = None) -> str:
    """Stabiler Schluessel des besitzenden Profils (normalisierter Pfad)."""
    return _normalize_profile_key(_profile_home(hermes_home))


@contextmanager
def _bound_profile(hermes_home: Optional[str]) -> Iterator[None]:
    """Setzt das Profil-Home fuer Aufrufe im Worker-Thread (ohne Wirt-Kontext)."""
    token = _SCOPE_HOME.set(str(hermes_home) if hermes_home else None)
    try:
        yield
    finally:
        _SCOPE_HOME.reset(token)


def default_db_path(hermes_home: Optional[Any] = None) -> Path:
    """Ablage des Index: ``NEXUS_FTS_DB``, sonst ``<Profil-Home>/state/nexus-fts.db``.

    Das Profil-Home kommt ausdruecklich vom aufrufenden Provider
    (``hermes_home``), aus dem aktiven Hermes-Profilkontext oder erst als
    Rueckfall aus dem prozessweiten ``HERMES_HOME``. Ein gesetztes
    ``NEXUS_FTS_DB`` bleibt als ausdruecklicher Einzeldateipfad vorrangig.
    """
    env = os.environ.get("NEXUS_FTS_DB", "").strip()
    if env:
        return Path(os.path.expanduser(env))
    home = _profile_home(hermes_home)
    return Path(os.path.expanduser(home)) / "state" / "nexus-fts.db"


def _fold(text: str) -> str:
    """Kleinschreibung und Umlautfaltung in einem Schritt."""
    return (text or "").translate(_UMLAUT_FOLD).lower()


def tokenize(text: str, min_len: int = 1,
             stopwords: Optional[Iterable[str]] = None) -> List[str]:
    """Wortmarken eines Textes.

    ``min_len`` gilt fuer die gefaltete Marke; ``stopwords`` werden verworfen.
    Versionen wie ``0.23.1`` bleiben eine Marke (Punkt wird zu Unterstrich).
    """
    stop = stopwords if stopwords is not None else ()
    out: List[str] = []
    for raw in _TOKEN_RE.findall(_fold(text)):
        if len(raw) < min_len:
            continue
        if raw in stop:
            continue
        out.append(raw.replace(".", _VERSION_DOT) if "." in raw else raw)
    return out


def index_body(content: Any, search_terms: Any = "") -> str:
    """FTS-Text eines Punktes: Inhalt plus beim Schreiben erzeugte Suchvarianten.

    Die Varianten tragen Wortteile, die im Inhalt fehlen ("Oellieferant" ->
    "lieferant"); ohne sie findet die Frage "Heizöl-Lieferant" den Eintrag nicht.
    """
    return " ".join(tokenize(str(content or "")) + tokenize(str(search_terms or "")))


def query_expression(query: str, min_len: int = 2,
                     stopwords: Optional[Iterable[str]] = None) -> Optional[str]:
    """FTS5-Ausdruck aus einer Frage (ODER-Verknuepfung der Wortmarken).

    Kein Ausdruck, wenn nach Stoppwoertern und Mindestlaenge nichts uebrig
    bleibt; der Aufrufer faellt dann auf die Aehnlichkeitssuche zurueck.
    """
    terms = list(dict.fromkeys(tokenize(query, min_len=min_len, stopwords=stopwords)))
    if not terms:
        return None
    # Marken bestehen nur aus [a-z0-9_.]; Anfuehrungszeichen sind daher sicher.
    return " OR ".join(f'"{t}"' for t in terms)


def rrf_fuse(ranked_id_lists: Sequence[Sequence[Any]], k: int = 60) -> List[str]:
    """Reciprocal Rank Fusion: Ranglisten zu einer Reihenfolge verschmelzen.

    Jede Liste traegt bei Rang ``r`` (nullbasiert) den Beitrag ``1/(k+r+1)``
    bei. Seltene Stichworttreffer und aehnliche Punkte wiegen damit gleich;
    ein Punkt, der in beiden Listen steht, sammelt beide Beitraege. Bei
    Gleichstand bleibt die zuerst gesehene Kennung vorn (stabile Ausgabe).
    """
    scores: Dict[str, float] = {}
    first_seen: Dict[str, int] = {}
    for ids in ranked_id_lists:
        for rank, pid in enumerate(ids):
            key = str(pid)
            if key not in first_seen:
                first_seen[key] = len(first_seen)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
    return sorted(first_seen, key=lambda key: (-scores[key], first_seen[key]))


def payload_text(payload: Optional[Dict[str, Any]]) -> str:
    """Inhalt eines Punktes: ``content``, sonst ``text``.

    Dieselbe Regel wie in der Einspielung. Ohne den Rueckfall indizierte der
    Stichwortindex 631 Punkte mit leerem Text — sie waren ueber BM25 nicht
    auffindbar, obwohl ihr Inhalt im Payload steht.
    """
    src = payload or {}
    return str(src.get("content") or src.get("text") or "")


def _slim_payload(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Nur die Felder, die die Einspielung zum Filtern und Anzeigen braucht."""
    src = payload or {}
    keep = ("content", "text", "category", "lifecycle_status", "access_level",
            "scope", "search_terms", "state_value")
    return {key: src[key] for key in keep if key in src}


def _point_parts(point: Any) -> Tuple[str, Dict[str, Any]]:
    """Kennung und Payload eines Punktes (Objekt oder Dict)."""
    if isinstance(point, dict):
        pid = point.get("id")
        payload = point.get("payload") or {}
    else:
        pid = getattr(point, "id", None)
        payload = getattr(point, "payload", None) or {}
    return str(pid), _slim_payload(payload)


def _utc_now() -> str:
    """Zeitstempel fuer ``built_at`` (ISO 8601, UTC)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Lesesperre je Indexdatei (shared readers, exklusiver Schreiber)
# ---------------------------------------------------------------------------

class _ReadWriteLock:
    """Kleine Leser-Schreiber-Sperre mit Vorrang wartender Schreiber.

    Leser duerfen sich im selben Thread verschachteln (search ruft count/meta),
    Schreiber warten auf laufende Abfragen und blockieren neue Leser, bis sie
    durch sind. Damit wartet ein Tausch nachweislich auf einen laufenden Leser,
    und eine Abfrage sieht nie einen halb ersetzten Index.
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
                while self._writer or self._waiting_writers:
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


def _rw_lock(path: Path) -> _ReadWriteLock:
    key = str(path)
    with _STATE_LOCK:
        lock = _RW_LOCKS.get(key)
        if lock is None:
            lock = _ReadWriteLock()
            _RW_LOCKS[key] = lock
        return lock


def _read_lock(path: Path):
    return _rw_lock(path).read()


def _write_lock(path: Path):
    return _rw_lock(path).write()


def _state_for(path: Path, collection: Optional[str] = None,
               hermes_home: Optional[str] = None,
               profile: Optional[str] = None,
               profile_home: Optional[str] = None) -> Dict[str, Any]:
    db_path = Path(path)
    key_path = str(db_path)
    with _STATE_LOCK:
        if collection is None:
            # Rueckwaertskompatibler Test-/Altaufruf ohne Sammlung: der eine
            # Zustand dieses Pfads, sonst ein neutraler.
            matches = [st for (p, _c, _pr), st in _STATES.items()
                       if p == key_path]
            if len(matches) == 1:
                return matches[0]
            if matches:
                for (p, c, _pr), st in _STATES.items():
                    if p == key_path and c == "":
                        return st
                return matches[0]
            collection = ""
        coll = str(collection or "")
        if profile_home is None:
            profile_home = _profile_home(hermes_home)
        if profile is None:
            profile = _normalize_profile_key(profile_home)
        key = (key_path, coll, profile)
        state = _STATES.get(key)
        if state is None:
            state = {
                "dirty": False,
                "building": False,
                "overflow": False,
                "queue": deque(),
                "next_build_at": None,
                "next_verify_at": 0.0,
                "qdrant": None,
                "collection": coll,
                "profile": profile,
                "hermes_home": profile_home,
                "attempts": 0,
                "last_error": "",
                "expected": None,
                "tick_lock": threading.Lock(),
            }
            _STATES[key] = state
        elif hermes_home is not None and str(hermes_home).strip():
            state["hermes_home"] = str(hermes_home).strip()
        return state


def _reset_states_for_tests() -> None:
    """Nur fuer Tests: Zustand und Temp-Locks leeren (Worker bleibt Daemon)."""
    with _STATE_LOCK:
        _STATES.clear()
        _RW_LOCKS.clear()


# ---------------------------------------------------------------------------
# Datei-Helfer: fsync, atomarer Tausch, Orphan-Aufraeumen
# ---------------------------------------------------------------------------

def _fsync_file(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(str(path), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _swap_file(tmp_path: Path, db_path: Path) -> None:
    """Ersetzt die dienende Datei unter der Schreibsperre (atomar per rename)."""
    with _write_lock(db_path):
        os.replace(tmp_path, db_path)
        _fsync_dir(db_path.parent)


def _temp_path(db_path: Path) -> Path:
    """Eindeutiger Temp-Name neben der dienenden Datei."""
    return db_path.with_name(
        f"{db_path.name}.new.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _cleanup_orphans(db_path: Path) -> List[str]:
    """Entfernt Temp-Dateien toter Prozesse oder aelter als 1 Stunde.

    Die dienende Datei selbst wird nie angefasst.
    """
    parent = db_path.parent
    if not parent.is_dir():
        return []
    now = time.time()
    removed: List[str] = []
    new_prefix = db_path.name + ".new."
    old_tmp = db_path.name + ".tmp"
    try:
        entries = list(parent.iterdir())
    except OSError:
        return removed
    for entry in entries:
        name = entry.name
        try:
            if name.startswith(new_prefix):
                rest = name[len(new_prefix):]
                first = rest.split(".", 1)[0]
                pid = int(first) if first.isdigit() else None
                age = now - entry.stat().st_mtime
                dead = pid is None or not _pid_alive(pid)
                if dead or age > 3600:
                    entry.unlink()
                    removed.append(name)
            elif name == old_tmp:
                age = now - entry.stat().st_mtime
                if age > 3600:
                    entry.unlink()
                    removed.append(name)
        except (OSError, ValueError):
            continue
    return removed


def _mark_incomplete(db_path: Path, collection: str) -> None:
    """Vermerkt in der dienenden Datei, dass ihr Inhalt unvollstaendig ist.

    Laeuft unter der Schreibsperre, damit kein Leser mitten im UPDATE liest.
    Nur ein kleiner Eintrag in der meta-Tabelle, kein Neuaufbau: die Datei
    bleibt lesbar und liefert bis zum naechsten gelungenen Aufbau weiter
    Treffer. Fehlt die Datei, gehoert sie einer anderen Sammlung oder ist sie
    gesperrt, bleibt sie unangetastet.
    """
    db_path = Path(db_path)
    if not db_path.exists():
        return
    with _write_lock(db_path):
        if not db_path.exists():
            return
        try:
            con = sqlite3.connect(str(db_path), timeout=2.0)
        except sqlite3.Error as exc:
            logger.warning("Stichwortindex nicht markierbar: %s", exc)
            return
        try:
            with con:
                has_meta = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                if not has_meta:
                    return
                row = con.execute(
                    "SELECT value FROM meta WHERE key = 'collection'"
                ).fetchone()
                if collection and row is not None and str(row[0]) != str(collection):
                    # Der Index gehoert einer anderen Sammlung; nicht vergiften.
                    return
                con.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('complete', '0')"
                )
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Stichwortindex nicht markierbar: %s", exc)
        finally:
            con.close()


def _write_index_file(points: Iterable[Any], tmp_path: Path,
                      collection: str, expected: Optional[int],
                      profile: str = "") -> int:
    """Schreibt einen vollstaendigen FTS5-Index in ``tmp_path`` (ohne Tausch)."""
    started = time.monotonic()
    wanted = int(expected) if expected is not None else None
    con = sqlite3.connect(str(tmp_path))
    count = 0
    try:
        # Der Aufbau ist einmalig und darf schnell sein; Haltbarkeit kommt
        # beim Tausch (fsync + rename).
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # Besitzendes Profil getrennt von meta fuehren, damit meta() schlank bleibt.
        con.execute("CREATE TABLE scope (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute("CREATE TABLE docs (doc_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        con.execute(
            "CREATE VIRTUAL TABLE docs_fts USING fts5("
            f"doc_id UNINDEXED, body, tokenize='{_FTS_TOKENIZER}')"
        )
        docs_batch: List[Tuple[str, str]] = []
        fts_batch: List[Tuple[str, str]] = []
        for point in points:
            pid, payload = _point_parts(point)
            body = index_body(payload_text(payload), payload.get("search_terms"))
            docs_batch.append((pid, json.dumps(payload, ensure_ascii=False)))
            fts_batch.append((pid, body))
            count += 1
            if len(docs_batch) >= _INSERT_BATCH:
                con.executemany("INSERT OR REPLACE INTO docs VALUES (?, ?)", docs_batch)
                con.executemany("INSERT INTO docs_fts (doc_id, body) VALUES (?, ?)", fts_batch)
                docs_batch.clear()
                fts_batch.clear()
        if docs_batch:
            con.executemany("INSERT OR REPLACE INTO docs VALUES (?, ?)", docs_batch)
            con.executemany("INSERT INTO docs_fts (doc_id, body) VALUES (?, ?)", fts_batch)
        rows = [("collection", str(collection or "")), ("points", str(count))]
        if wanted is not None:
            rows.append(("complete", "1" if count == wanted else "0"))
            if count == wanted:
                rows.append(("built_at", _utc_now()))
        con.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", rows)
        con.execute(
            "INSERT OR REPLACE INTO scope (key, value) VALUES ('profile', ?)",
            (str(profile or ""),),
        )
        con.commit()
    except Exception:
        con.close()
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    con.close()
    _fsync_file(tmp_path)
    return count


def build_index(points: Iterable[Any], path: Optional[os.PathLike] = None,
                collection: str = "", expected: Optional[int] = None,
                hermes_home: Optional[Any] = None) -> int:
    """Baut den Index aus einer Punktliste und ersetzt die Datei atomar.

    Geschrieben wird in eine eindeutige Nachbardatei
    ``nexus-fts.db.new.<pid>.<uuid8>`` und erst nach erfolgreichem Schluss
    unter der Schreibsperre umbenannt; ein abgebrochener Aufbau hinterlaesst so
    nie einen halben Index.

    Ist ``expected`` bekannt (Punktzahl der Sammlung), wird der neue Index nur
    getauscht, wenn er genau so viele Punkte traegt; dann wird er als
    vollstaendig (``complete=1``, ``built_at``) vermerkt. Bei einer Abweichung
    bleibt die dienende Datei im Dienst und wird unter der Schreibsperre als
    unvollstaendig markiert — ein kurzer Aufbau faellt so laut auf, statt still
    einen blinden Index auszuliefern.

    Rueckgabe: Anzahl der aufgenommenen Punkte.
    """
    db_path = Path(path) if path is not None else default_db_path(hermes_home)
    profile = _profile_key(hermes_home)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _temp_path(db_path)
    started = time.monotonic()
    count = _write_index_file(points, tmp_path, collection, expected,
                              profile=profile)
    if expected is not None and count != int(expected):
        # Keine Gegenprobe bestanden: die bisherige Fassung bleibt im Dienst.
        try:
            tmp_path.unlink()
        except OSError:
            pass
        _mark_incomplete(db_path, collection)
        logger.error(
            "Stichwortindex unvollstaendig: %d von %d Punkten geschrieben; "
            "die vorherige Fassung bleibt im Dienst", count, int(expected))
        return count
    _swap_file(tmp_path, db_path)
    return count


def build_from_qdrant(qdrant: Any, collection: str,
                      path: Optional[os.PathLike] = None,
                      hermes_home: Optional[Any] = None) -> int:
    """Liest die Sammlung vollstaendig (seitenweise) und baut daraus den Index.

    Gemessen am 28.11.2026 an ``nexus_hf``: 68869 Punkte, Seiten der Groesse NEXUS_FTS_LIMIT (Vorgabe 5000),
    68869 eindeutige Kennungen — der Seitenzeiger laeuft nicht im Kreis. Der
    frueher benutzte Gesamtdeckel (``NEXUS_FTS_LIMIT`` = 60000) liess dagegen
    8869 Punkte (12.9 %) unauffindbar, ohne dass der Index krank aussah.

    ``NEXUS_FTS_LIMIT`` ist deshalb die Seitengroesse (Standard 5000), keine
    Obergrenze: gelesen wird, bis ``next_page_offset`` None ist. Getauscht
    wird nur, wenn die Punktzahl mit der Sammlung uebereinstimmt; faellt die
    Gegenprobe aus (``collection_count`` liefert None), gar nicht.
    """
    page = _env_int("NEXUS_FTS_LIMIT", 5000, 1, 1_000_000)
    records: List[Any] = []
    expected: Optional[int] = None
    for _attempt in range(3):
        records = []
        offset: Any = None
        while True:
            kwargs: Dict[str, Any] = {
                "collection_name": collection, "limit": page,
                "with_payload": True, "with_vectors": False,
            }
            if offset is not None:
                kwargs["offset"] = offset
            batch, offset = qdrant.scroll(**kwargs)
            records.extend(batch or [])
            if offset is None:
                break
        expected = collection_count(qdrant, collection)
        if expected is None or len(records) == expected:
            break
    if expected is None:
        logger.error(
            "Stichwortindex nicht getauscht: Punktzahl der Sammlung %r nicht "
            "ermittelbar", collection)
        return 0
    return build_index(records, path=path, collection=collection,
                       expected=expected, hermes_home=hermes_home)


class KeywordIndex:
    """Lesender Zugriff auf den FTS5-Index einer Sammlung."""

    def __init__(self, path: Optional[os.PathLike] = None, collection: str = "",
                 hermes_home: Optional[Any] = None) -> None:
        self.path = Path(path) if path is not None else default_db_path(hermes_home)
        self.collection = str(collection or "")
        self.profile = _profile_key(hermes_home)

    def _connect(self) -> sqlite3.Connection:
        # Nur lesen: ein fehlender Index wird nicht versehentlich angelegt.
        uri = f"file:{self.path}?mode=ro"
        return sqlite3.connect(uri, uri=True)

    def _stored_profile(self) -> str:
        """Im Index vermerktes Profil (leer, wenn alt/fehlend/kaputt)."""
        with _read_lock(self.path):
            try:
                con = self._connect()
                try:
                    row = con.execute(
                        "SELECT value FROM scope WHERE key = 'profile'"
                    ).fetchone()
                finally:
                    con.close()
                return str(row[0]) if row else ""
            except (sqlite3.Error, OSError):
                return ""

    def meta(self) -> Dict[str, str]:
        """Gespeicherte Kopfdaten (Sammlung, Zeilenzahl); leer bei Fehlern."""
        with _read_lock(self.path):
            try:
                con = self._connect()
                try:
                    rows = con.execute("SELECT key, value FROM meta").fetchall()
                finally:
                    con.close()
                return {str(k): str(v) for k, v in rows}
            except (sqlite3.Error, OSError):
                return {}

    def count(self) -> int:
        """Zeilenzahl des Index, -1 wenn er nicht lesbar ist."""
        with _read_lock(self.path):
            try:
                con = self._connect()
                try:
                    return int(con.execute("SELECT count(*) FROM docs").fetchone()[0])
                finally:
                    con.close()
            except (sqlite3.Error, OSError, TypeError, IndexError):
                return -1

    def is_current(self, expected_count: Optional[int] = None) -> bool:
        """Passt der Index zur Sammlung (Name, Vollstaendigkeit, Zeilenzahl)?

        Ein als unvollstaendig markierter Index ist NIE aktuell — unabhaengig
        davon, ob die Punktzahl der Sammlung bekannt ist. Der frueher hier
        stehende fruehe Ausstieg bei ``expected_count is None`` liess genau
        diesen Fall durch: faellt ``collection_count()`` aus, kaeme ein halber
        Index als aktuell durch und es startete kein Neuaufbau. Ohne bekannte
        Punktzahl genuegt sonst der Sammlungsname.
        """
        info = self.meta()
        if info.get("collection") != self.collection:
            return False
        if self._stored_profile() != self.profile:
            return False
        if info.get("complete") == "0":
            return False
        if expected_count is None:
            return True
        try:
            stored = int(info.get("points", "-1"))
        except (TypeError, ValueError):
            return False
        return stored == int(expected_count)

    def search(self, query: str, limit: int = 32, min_len: int = 2,
               stopwords: Optional[Iterable[str]] = None
               ) -> List[Tuple[str, Dict[str, Any]]]:
        """BM25-Suche; seltene Woerter wiegen mehr als haeufige.

        Die Lesesperre gilt fuer die Dauer dieser einen Abfrage; ein Tausch
        wartet, bis sie fertig ist, und liefert danach den neuen Index.
        Rueckgabe: ``(kennung, payload)`` in Rangfolge, bester Treffer zuerst.
        """
        expr = query_expression(query, min_len=min_len, stopwords=stopwords)
        if not expr:
            return []
        with _read_lock(self.path):
            try:
                con = self._connect()
                try:
                    scope_row = con.execute(
                        "SELECT value FROM scope WHERE key = 'profile'"
                    ).fetchone()
                    if (str(scope_row[0]) if scope_row else "") != self.profile:
                        return []
                    if self.collection:
                        coll_row = con.execute(
                            "SELECT value FROM meta WHERE key = 'collection'"
                        ).fetchone()
                        if coll_row is None or str(coll_row[0]) != self.collection:
                            return []
                    rows = con.execute(
                        "SELECT d.doc_id, d.payload, bm25(docs_fts) AS score "
                        "FROM docs_fts JOIN docs d ON d.doc_id = docs_fts.doc_id "
                        "WHERE docs_fts MATCH ? ORDER BY score LIMIT ?",
                        (expr, max(1, int(limit))),
                    ).fetchall()
                finally:
                    con.close()
            except (sqlite3.Error, OSError) as exc:
                logger.debug("Stichwortsuche nicht moeglich: %s", exc)
                return []
        hits: List[Tuple[str, Dict[str, Any]]] = []
        for doc_id, payload_text, _score in rows:
            try:
                payload = json.loads(payload_text or "{}")
            except (TypeError, ValueError):
                payload = {}
            hits.append((str(doc_id), payload if isinstance(payload, dict) else {}))
        return hits


def upsert_points(points: Iterable[Any], path: Optional[os.PathLike] = None,
                  collection: str = "",
                  hermes_home: Optional[Any] = None) -> int:
    """Zieht einen Batch Punkte in einer Transaktion in den Index nach.

    Schreibt nur in eine vorhandene, lesbare, vollstaendige Indexdatei derselben
    Sammlung; sonst bleibt der Index unveraendert (Rueckgabe 0). Laeuft unter
    der Schreibsperre, damit kein Leser mitten im Schreiben liest.
    """
    db_path = Path(path) if path is not None else default_db_path(hermes_home)
    profile = _profile_key(hermes_home)
    items = list(points)
    if not items or not db_path.exists():
        return 0
    applied = 0
    with _write_lock(db_path):
        if not db_path.exists():
            return 0
        try:
            con = sqlite3.connect(str(db_path), timeout=2.0)
        except sqlite3.Error as exc:
            logger.debug("Stichwortindex nicht schreibbar: %s", exc)
            return 0
        try:
            row = con.execute(
                "SELECT value FROM meta WHERE key = 'collection'"
            ).fetchone()
            stored_collection = str(row[0]) if row else ""
            if collection and stored_collection != collection:
                return 0
            srow = con.execute(
                "SELECT value FROM scope WHERE key = 'profile'"
            ).fetchone()
            stored_profile = str(srow[0]) if srow else ""
            if stored_profile != profile:
                return 0
            crow = con.execute(
                "SELECT value FROM meta WHERE key = 'complete'"
            ).fetchone()
            if crow is not None and str(crow[0]) == "0":
                # Unvollstaendige Datei nicht weiter beschreiben; der Worker
                # baut sie vollstaendig neu auf.
                return 0
            with con:
                for point in items:
                    pid, payload = _point_parts(point)
                    body = index_body(payload_text(payload), payload.get("search_terms"))
                    # Alte Zeile zuerst entfernen: ein FTS5-Eintrag wird nicht
                    # durch INSERT OR REPLACE ersetzt, sondern ein zweites Mal
                    # angelegt.
                    con.execute("DELETE FROM docs_fts WHERE doc_id = ?", (pid,))
                    con.execute(
                        "INSERT OR REPLACE INTO docs VALUES (?, ?)",
                        (pid, json.dumps(payload, ensure_ascii=False)),
                    )
                    con.execute(
                        "INSERT INTO docs_fts (doc_id, body) VALUES (?, ?)", (pid, body)
                    )
                    applied += 1
                total = con.execute("SELECT count(*) FROM docs").fetchone()
                con.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('points', ?)",
                    (str(int(total[0])),),
                )
            return applied
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            logger.debug("Stichwortindex nicht nachgezogen: %s", exc)
            return 0
        finally:
            con.close()


def upsert_point(point: Any, path: Optional[os.PathLike] = None,
                 collection: str = "",
                 hermes_home: Optional[Any] = None) -> bool:
    """Zieht einen Punkt nach einem erfolgreichen Schreiben in den Index nach.

    Der Index wird sonst nur aus einem vollstaendigen Lesen der Sammlung
    gebaut; ein frisch geschriebener Punkt fehlte darin bis zum naechsten
    Aufbau und war damit ueber seltene Stichwoerter nicht auffindbar.

    Geschrieben wird nur in eine vorhandene, lesbare Indexdatei derselben
    Sammlung. Fehlt sie, gehoert sie zu einer anderen Sammlung oder ist sie
    gesperrt, bleibt der Index unveraendert (Rueckgabe ``False``). Der Aufrufer
    darf das Schreiben davon nicht abhaengig machen: der Index ist eine Zugabe,
    sonst faellt die Einspielung auf die Aehnlichkeitssuche zurueck.
    """
    return upsert_points([point], path=path, collection=collection,
                         hermes_home=hermes_home) == 1


def remove_points(point_ids: Iterable[Any], path: Optional[os.PathLike] = None,
                  collection: str = "",
                  hermes_home: Optional[Any] = None,
                  qdrant: Any = None) -> int:
    """Entfernt geloeschte Punkte sofort aus dem Index und markiert ihn dirty.

    Ein vergessener Punkt darf auch bis zum naechsten Worker-Aufbau nicht
    ueber den Stichwortindex wieder auftauchen. Deshalb werden seine Zeilen
    in ``docs`` und ``docs_fts`` unter der Schreibsperre entfernt, passende
    noch wartende Schreibvorgaenge aus der Warteschlange gestrichen und der
    Index fuer den Besitzer (Profil und Sammlung) als dirty vermerkt. Gehoert
    die Datei einer anderen Sammlung oder einem anderen Profil, bleibt sie
    unangetastet. Rueckgabe: Anzahl entfernter Indexzeilen.
    """
    ids = [str(pid) for pid in point_ids if pid is not None and str(pid)]
    if not ids:
        return 0
    db_path = Path(path) if path is not None else default_db_path(hermes_home)
    coll = str(collection or "")
    profile = _profile_key(hermes_home)
    state = _state_for(db_path, coll, hermes_home)
    now = time.monotonic()
    debounce = _env_float("NEXUS_FTS_DEBOUNCE", 2.0, 0.0, 3600.0)
    with _STATE_LOCK:
        if qdrant is not None:
            state["qdrant"] = qdrant
        state["queue"] = deque(
            item for item in state["queue"]
            if not (str(item.get("id", "")) in ids
                    and str(item.get("collection", coll)) == coll
                    and str(item.get("profile", profile)) == profile)
        )
        state["dirty"] = True
        state["next_build_at"] = now + debounce
        if state["next_verify_at"] > now:
            state["next_verify_at"] = now
    removed = 0
    cleanup_failed = False
    if db_path.exists():
        with _write_lock(db_path):
            if db_path.exists():
                con = None
                try:
                    con = sqlite3.connect(str(db_path), timeout=2.0)
                    row = con.execute(
                        "SELECT value FROM meta WHERE key = 'collection'"
                    ).fetchone()
                    stored_collection = str(row[0]) if row else ""
                    srow = con.execute(
                        "SELECT value FROM scope WHERE key = 'profile'"
                    ).fetchone()
                    stored_profile = str(srow[0]) if srow else ""
                    owns = ((not coll or stored_collection == coll)
                            and stored_profile == profile)
                    if owns:
                        with con:
                            for pid in ids:
                                con.execute(
                                    "DELETE FROM docs_fts WHERE doc_id = ?", (pid,)
                                )
                                cur = con.execute(
                                    "DELETE FROM docs WHERE doc_id = ?", (pid,)
                                )
                                if cur.rowcount and cur.rowcount > 0:
                                    removed += int(cur.rowcount)
                            total = con.execute(
                                "SELECT count(*) FROM docs"
                            ).fetchone()
                            con.execute(
                                "INSERT OR REPLACE INTO meta (key, value) "
                                "VALUES ('points', ?)",
                                (str(int(total[0])),),
                            )
                except (sqlite3.Error, OSError, TypeError,
                        ValueError, IndexError) as exc:
                    cleanup_failed = True
                    logger.warning(
                        "Stichwortindex beim Loeschen nicht bereinigt: %s", exc
                    )
                finally:
                    if con is not None:
                        con.close()
    if cleanup_failed:
        _mark_incomplete(db_path, coll)
    _maybe_start_worker()
    return removed


def collection_count(qdrant: Any, collection: str) -> Optional[int]:
    """Punktzahl der Sammlung; ``None``, wenn sie sich nicht ermitteln laesst."""
    try:
        result = qdrant.count(collection_name=collection, exact=True)
        value = getattr(result, "count", result)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Entkoppelter Schreibpfad und Hintergrund-Worker
# ---------------------------------------------------------------------------

def _maybe_start_worker() -> None:
    """Startet den einen Daemon-Worker beim ersten Bedarf (env-abschaltbar)."""
    if os.environ.get("NEXUS_FTS_WORKER", "1").strip() == "0":
        return
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(
            target=_worker_loop, name="nexus-fts-worker", daemon=True
        )
        _WORKER.start()


def _worker_loop() -> None:
    # Orphan-Aufraeumen beim Worker-Start fuer alle bekannten Indexdateien.
    try:
        with _STATE_LOCK:
            known = list({Path(p) for (p, _c, _pr) in _STATES.keys()})
        for path in known:
            _cleanup_orphans(path)
    except Exception as exc:  # noqa: BLE001 — Aufraeumen darf nie den Worker kippen
        logger.debug("Stichwortindex-Orphan-Aufraeumen: %s", exc)
    while True:
        if os.environ.get("NEXUS_FTS_WORKER", "1").strip() == "0":
            return
        interval = _env_float("NEXUS_FTS_CHECK_INTERVAL", 2.0, 0.05, 3600.0)
        time.sleep(interval)
        try:
            _tick_all()
        except Exception as exc:  # noqa: BLE001 — Worker laeuft weiter
            logger.debug("Stichwortindex-Worker-Takt: %s", exc)


def mark_dirty(collection: str, payload: Optional[Dict[str, Any]] = None,
               path: Optional[os.PathLike] = None,
               hermes_home: Optional[Any] = None) -> None:
    """Meldet einen geschriebenen Punkt — ohne I/O, ohne Qdrant, < 1 ms.

    Setzt das Dirty-Flag, haengt den schlanken Payload an die Warteschlange
    (gedeckelt) und schiebt die Ruhefrist (Debounce) nach vorn. Den Rest macht
    der eine Worker: Upsert-Batch oder nach der Ruhefrist ein Vollaufbau.
    Warteschlange und Zustand gehoeren zu Profil und Sammlung des Aufrufs;
    jeder Eintrag traegt beides mit, damit spaetere Aufrufe fuer andere
    Sammlungen ihn nicht umlenken koennen.
    """
    profile_home = _profile_home(hermes_home)
    profile = _normalize_profile_key(profile_home)
    if path is not None:
        db_path = Path(path)
    else:
        env_db = os.environ.get("NEXUS_FTS_DB", "").strip()
        db_path = (Path(os.path.expanduser(env_db)) if env_db else
                   Path(os.path.expanduser(profile_home)) / "state" / "nexus-fts.db")
    coll = str(collection or "")
    state = _state_for(db_path, coll, hermes_home=hermes_home,
                       profile=profile, profile_home=profile_home)
    now = time.monotonic()
    debounce = _env_float("NEXUS_FTS_DEBOUNCE", 2.0, 0.0, 3600.0)
    with _STATE_LOCK:
        state["collection"] = coll
        state["profile"] = profile
        state["dirty"] = True
        if payload is not None and len(state["queue"]) >= _QUEUE_CAP:
            # Ueberlauf: nur dirty bleibt, kein Queue-Wachstum. Der Worker
            # merkt sich das und baut nach dem Leeren vollstaendig neu auf.
            state["overflow"] = True
        elif payload is not None:
            if isinstance(payload, dict):
                if "payload" in payload and isinstance(payload.get("payload"), dict) \
                        and "content" not in payload:
                    pid = payload.get("id")
                    slim = _slim_payload(payload.get("payload"))
                else:
                    pid = payload.get("id")
                    slim = _slim_payload(payload)
            else:
                pid = getattr(payload, "id", None)
                slim = _slim_payload(getattr(payload, "payload", None) or {})
            state["queue"].append({
                "id": str(pid) if pid is not None else "",
                "payload": slim,
                "collection": coll,
                "profile": profile,
            })
        # Ruhefrist: erst nach der letzten Meldung + Debounce bauen.
        state["next_build_at"] = now + debounce
        if state["next_verify_at"] > now:
            state["next_verify_at"] = now
    _maybe_start_worker()


def _recompute_dirty_after_upsert(state: Dict[str, Any], db_path: Path,
                                  applied: int, requested: int) -> None:
    """Nach einem Upsert-Batch: ist der Index noch vollstaendig und aktuell?"""
    if applied < requested:
        state["dirty"] = True
        return
    if state["queue"]:
        state["dirty"] = True
        return
    if state.get("overflow"):
        # Verlorene Payloads holt nur ein vollstaendiger Neuaufbau nach.
        state["dirty"] = True
        return
    index = KeywordIndex(db_path, state.get("collection", ""))
    info = index.meta()
    collection_ok = info.get("collection") == state.get("collection", "")
    profile_ok = index._stored_profile() == state.get("profile", "")
    complete_ok = bool(info) and info.get("complete") != "0"
    if collection_ok and profile_ok and complete_ok:
        state["dirty"] = False
    else:
        state["dirty"] = True


def _build_lock_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".build.lock")


def _acquire_build_lock(db_path: Path):
    """Prozessuebergreifender Build-Lock (flock LOCK_EX|LOCK_NB); fd oder None."""
    if fcntl is None:
        return -1  # kein flock verfuegbar: in-process Single-Flight genuegt
    lock_path = _build_lock_path(db_path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        logger.debug("Stichwortindex-Build-Lock nicht oeffenbar: %s", exc)
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_build_lock(fd: Optional[int]) -> None:
    if fd is None or fd == -1:
        return
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _tick_state(db_path: Path, state: Dict[str, Any], now: float) -> None:
    if not state["tick_lock"].acquire(blocking=False):
        return
    try:
        with _bound_profile(state.get("hermes_home")):
            _tick_state_inner(db_path, state, now)
    finally:
        state["tick_lock"].release()


def _tick_state_inner(db_path: Path, state: Dict[str, Any], now: float) -> None:
    debounce = _env_float("NEXUS_FTS_DEBOUNCE", 2.0, 0.0, 3600.0)
    verify_interval = _env_float("NEXUS_FTS_VERIFY_INTERVAL", 300.0, 0.1, 86400.0)

    # 1. Queue abarbeiten, wenn nicht gebaut wird: ein Upsert-Batch.
    if not state["building"] and state["queue"]:
        with _STATE_LOCK:
            batch = []
            while state["queue"] and len(batch) < _UPSERT_BATCH:
                batch.append(state["queue"].popleft())
            collection = state["collection"]
        applied = 0
        if batch and db_path.exists():
            # Jeder Eintrag behaelt die Sammlung, die ihn abgeschickt hat.
            groups: Dict[str, List[Dict[str, Any]]] = {}
            for item in batch:
                item_coll = str(item.get("collection", collection) or collection)
                groups.setdefault(item_coll, []).append(item)
            for item_coll, items in groups.items():
                applied += upsert_points(items, path=db_path,
                                         collection=item_coll)
        elif batch:
            # Keine dienende Datei: der naechste Vollaufbau bringt die
            # Punkte ohnehin mit; Warteschlange leeren, dirty bleibt.
            applied = 0
        if batch:
            _recompute_dirty_after_upsert(state, db_path, applied, len(batch))

    # 2. Gegenprobe gegen die Sammlung (Netz nur hier und im Build).
    qdrant = state.get("qdrant")
    collection = state.get("collection", "")
    if (not state["building"] and qdrant is not None and collection
            and (state["dirty"] or now >= float(state["next_verify_at"] or 0.0))):
        expected = collection_count(qdrant, collection)
        state["next_verify_at"] = now + verify_interval
        if expected is None:
            state["last_error"] = "Punktzahl der Sammlung nicht ermittelbar"
        else:
            index = KeywordIndex(db_path, collection)
            info = index.meta()
            current = (
                info.get("collection") == collection
                and info.get("complete") != "0"
                and info.get("points") == str(expected)
                and index._stored_profile() == state.get("profile", "")
            )
            if current:
                state["dirty"] = False
                state["expected"] = expected
            elif expected == 0 and not db_path.exists():
                # Leere Sammlung legt keine Datei an (alte Semantik).
                state["dirty"] = False
                state["expected"] = 0
            else:
                was_dirty = state["dirty"]
                state["dirty"] = True
                state["expected"] = expected
                if not was_dirty or state["next_build_at"] is None:
                    state["next_build_at"] = now + debounce

    # 3. Genau ein Build, wenn faellig und niemand sonst baut.
    if (state["dirty"] and not state["building"]
            and state.get("qdrant") is not None and collection):
        if state["next_build_at"] is None:
            state["next_build_at"] = now + debounce
        if now >= float(state["next_build_at"]):
            fd = _acquire_build_lock(db_path)
            if fd is None:
                # Anderer Prozess baut bereits: nur Retry-Zeit setzen.
                state["next_build_at"] = now + max(debounce, 0.05)
            else:
                state["building"] = True
                state["dirty"] = False
                build_started = time.monotonic()
                count: Optional[int] = None
                complete = False
                try:
                    qdrant_obj = state["qdrant"]
                    count = build_from_qdrant(qdrant_obj, collection, path=db_path)
                    built_index = KeywordIndex(db_path, collection)
                    info = built_index.meta()
                    complete = (
                        info.get("collection") == collection
                        and info.get("complete") == "1"
                        and info.get("points") == str(count)
                        and built_index._stored_profile() == state.get("profile", "")
                    )
                    if complete:
                        state["attempts"] = 0
                        state["last_error"] = ""
                        state["overflow"] = False
                        if state["queue"]:
                            state["dirty"] = True
                            state["next_build_at"] = time.monotonic() + debounce
                        else:
                            state["dirty"] = False
                        if state["dirty"]:
                            state["next_build_at"] = time.monotonic() + debounce
                    else:
                        state["dirty"] = True
                        state["attempts"] = int(state["attempts"]) + 1
                        state["last_error"] = (
                            f"unvollstaendig: {count} von {state.get('expected')} Punkten"
                        )
                        backoff = min(30 * state["attempts"], 300)
                        state["next_build_at"] = time.monotonic() + backoff
                        logger.error(
                            "Stichwortindex unvollstaendig: %d von %s Punkten "
                            "geschrieben (Versuch %d, naechster in %d s); die "
                            "vorherige Fassung bleibt im Dienst",
                            count, state.get("expected"), state["attempts"], backoff,
                        )
                except Exception as exc:  # noqa: BLE001 — Worker meldet, baut spaeter neu
                    state["dirty"] = True
                    state["attempts"] = int(state["attempts"]) + 1
                    state["last_error"] = str(exc)
                    backoff = min(30 * state["attempts"], 300)
                    state["next_build_at"] = time.monotonic() + backoff
                    logger.error(
                        "Stichwortindex-Aufbau fehlgeschlagen (Versuch %d, "
                        "naechster in %d s): %s",
                        state["attempts"], backoff, exc,
                    )
                finally:
                    state["building"] = False
                    _release_build_lock(fd)
                    try:
                        _cleanup_orphans(db_path)
                    except Exception:  # noqa: BLE001
                        pass
                    if count is not None and complete:
                        logger.info(
                            "Stichwortindex gebaut: %d Punkte in %.1f s "
                            "(rebuild_started=%d)",
                            count, time.monotonic() - build_started,
                            int(state.get("rebuild_started", 0)) + 1,
                        )
                        state["rebuild_started"] = (
                            int(state.get("rebuild_started", 0)) + 1
                        )


def _tick_all(now: Optional[float] = None) -> None:
    ts = time.monotonic() if now is None else float(now)
    with _STATE_LOCK:
        items = [(Path(p), st) for (p, _c, _pr), st in _STATES.items()]
    for path, state in items:
        try:
            _tick_state(path, state, ts)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Stichwortindex-Takt fuer %s: %s", path, exc)


def _tick_for_test(now: Optional[float] = None) -> None:
    """Testhaken: fuehrt einen Worker-Takt synchron aus (NEXUS_FTS_WORKER=0)."""
    _tick_all(now)


def _rebuild_in_background(qdrant: Any, collection: str, path: Path,
                           hermes_home: Optional[Any] = None) -> None:
    """Kompatibilitaets-Wrapper (alte Aufrufer/Tests): meldet Bedarf an."""
    db_path = Path(path)
    state = _state_for(db_path, collection, hermes_home)
    with _STATE_LOCK:
        state["qdrant"] = qdrant
        state["collection"] = str(collection or state.get("collection", ""))
        state["dirty"] = True
        if state["next_build_at"] is None:
            state["next_build_at"] = time.monotonic() + _env_float(
                "NEXUS_FTS_DEBOUNCE", 2.0, 0.0, 3600.0
            )
    _maybe_start_worker()


def ensure_index(qdrant: Any, collection: str,
                 path: Optional[os.PathLike] = None,
                 hermes_home: Optional[Any] = None
                 ) -> Optional[KeywordIndex]:
    """Liefert einen nutzbaren Index — ohne Netz und ohne Aufbau.

    Der Aufruf merkt sich ``qdrant``/``collection`` fuer den Worker und prueft
    nur die lokale Datei: passt Sammlung und ist sie nicht als unvollstaendig
    markiert, wird der Index zurueckgegeben; sonst ``None``. Ob und wann neu
    gebaut wird, entscheidet ausschliesslich der Worker (eine Pruefung pro
    ``NEXUS_FTS_VERIFY_INTERVAL`` oder nach einem Schreibhinweis).
    """
    db_path = Path(path) if path is not None else default_db_path(hermes_home)
    state = _state_for(db_path, collection, hermes_home)
    now = time.monotonic()
    with _STATE_LOCK:
        if qdrant is not None:
            state["qdrant"] = qdrant
        state["collection"] = str(collection or "")
        if state["next_verify_at"] is None or state["next_verify_at"] == 0.0:
            state["next_verify_at"] = now
    _maybe_start_worker()
    index = KeywordIndex(db_path, collection, hermes_home=hermes_home)
    try:
        info = index.meta()
        if not info:
            return None
        if info.get("collection") != str(collection):
            # Eine andere Sammlung teilt sich die Datei nicht; nicht ueberschreiben.
            return None
        if index._stored_profile() != index.profile:
            # Ein anderes Profil besitzt diese Datei; nicht mitbenutzen.
            return None
        if info.get("complete") == "0":
            return None
        # Veralteter, aber lesbarer Index: diese Runde noch verwenden.
        return index
    except Exception as exc:
        logger.debug("Stichwortindex nicht verfuegbar: %s", exc)
        return None
