"""BM25-Entkopplung (0.22.97, Nachtrag 2): Snapshot, Op-Log, Debounce-Worker,
Tombstones, Generationen-Cache mit Symlink/Manifest und Tests 1-6.

Deckt ab:
- Test 1: 20 Writes -> genau 1 Rebuild (tokenize/BM25.index-Callcount);
  Variante 20 Writes ueber 5 s (Debounce greift, weiterhin 1 Bau) und
  Dauerstrom 35 s (Cap greift, >= 1 Bau); zusaetzlich echter Worker-Lauf.
- Test 2: Golden-Set (50 feste Queries, Top-10 als (id, round(score, 6),
  rank)) synchroner Altpfad vs. Worker-Pfad byte-gleich; auch index_memories().
- Test 3: ID-Mapping unter Nebenlaeufigkeit (10.000 Doks, 500 Ops, Reader).
- Test 4: Tombstone: Entfernen ist sofort unsichtbar, ohne auf Publish zu warten.
- Test 5: p95-Embed/Event-Loop-Lag bei 72k-Rebuild -> auf K16 zu messen,
  offline bewusst uebersprungen (eigener Skip-Test).
- Test 6: Cache-Atomik: Temp-Generation, abgebrochener current-Tausch,
  Manifest-Hash-Mismatch mit Rueckfall auf die vorige Generation.
"""
from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from pathlib import Path

import pytest

import nexus.retrieval as retrieval
from nexus.retrieval import HybridRetriever

pytest.importorskip("bm25s")

WORDS = [
    "kessel", "buderus", "vitocal", "waermepumpe", "heizung", "heizoel",
    "lieferant", "nordlicht", "verteiler", "kellertuer", "sicherung",
    "stromkreis", "photovoltaik", "speicher", "notebook", "backup",
    "restic", "festplatte", "server", "postfach", "rspamd", "kalender",
    "rechnung", "zahlung", "netzwerk", "switch", "antenne", "dach",
]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXUS_BM25_WORKER", "0")
    monkeypatch.setenv("NEXUS_BM25_DEBOUNCE_S", "2.0")
    monkeypatch.setenv("NEXUS_BM25_MAX_DEBOUNCE_S", "30.0")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(
        HybridRetriever, "_refresh_suppressed_ids",
        lambda self: setattr(self, "_suppressed_ids", set()),
    )
    yield


def _retriever(tmp_path: Path, name: str = "cache") -> HybridRetriever:
    r = HybridRetriever(collection_name="testcoll")
    r._index_dir = tmp_path / name
    return r


def _corpus(n: int, seed: int = 7):
    rng = random.Random(seed)
    ids = [f"doc-{i:04d}" for i in range(n)]
    texts = []
    for i in range(n):
        words = [rng.choice(WORDS) for _ in range(8)]
        texts.append(f"notiz {i} " + " ".join(words))
    return ids, texts


def _golden_queries():
    rng = random.Random(99)
    queries = [
        "buderus kessel",
        "notiz 42 kessel",
        "neuer eintrag speicher",
    ]
    while len(queries) < 50:
        k = rng.choice([1, 2, 3])
        q = " ".join(rng.choice(WORDS) for _ in range(k))
        if q not in queries:
            queries.append(q)
    return queries


def _serialise_hits(hits):
    return [
        (h["id"], round(float(h["score"]), 6), int(h["rank"]))
        for h in hits[:10]
    ]


# ── Test 1: 20 Writes -> 1 Rebuild, Debounce, Cap ────────────────────────────

def test_20_writes_in_under_2s_yield_exactly_one_rebuild(tmp_path, monkeypatch):
    ids, texts = _corpus(150)
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)

    tokenize_calls = []
    index_calls = []
    original_tokenize = retrieval.bm25s.tokenize
    original_bm25 = retrieval.bm25s.BM25

    def spy_tokenize(*args, **kwargs):
        tokenize_calls.append(1)
        return original_tokenize(*args, **kwargs)

    class SpyBM25(original_bm25):
        def index(self, *args, **kwargs):
            index_calls.append(1)
            return super().index(*args, **kwargs)

    cache_writes = []
    original_cache = r._write_bm25_cache_atomic

    def spy_cache(pub):
        cache_writes.append(1)
        return original_cache(pub)

    monkeypatch.setattr(retrieval.bm25s, "tokenize", spy_tokenize)
    monkeypatch.setattr(retrieval.bm25s, "BM25", SpyBM25)
    monkeypatch.setattr(r, "_write_bm25_cache_atomic", spy_cache)

    t0 = time.monotonic()
    outs = [
        r.update_index([(f"neu-{i:02d}", f"frischer eintrag zzmarke{i:02d} kessel")])
        for i in range(20)
    ]
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0, f"20 Writes brauchten {elapsed:.2f}s"
    assert all(o["pending"] is True for o in outs)
    assert outs[-1]["added"] == 1 and outs[-1]["total_ids"] == 170
    assert tokenize_calls == [], "kein Vollneubau pro Write"
    assert index_calls == []
    assert cache_writes == []
    assert r._dirty is True and r._bm25_dirty is True

    dirty_at = r._bm25_dirty_at
    # Vor der Ruhefrist (2 s) passiert nichts.
    assert r._bm25_tick_for_test(now=dirty_at + 1.9) is False
    assert tokenize_calls == []
    # Nach der Ruhefrist genau ein Vollneubau auf der Kopie.
    assert r._bm25_tick_for_test(now=dirty_at + 2.01) is True
    assert len(tokenize_calls) == 1
    assert len(index_calls) == 1
    assert len(cache_writes) == 1
    assert r._dirty is False and r._bm25_dirty is False
    assert r.builds_total == 1
    snap = r._get_snapshot()
    assert isinstance(snap["ids"], tuple)
    assert len(snap["ids"]) == 170
    assert snap["generation"] >= 1 and snap["built_at"] > 0
    assert snap["build_seconds"] >= 0

    for _ in range(5):
        assert r._bm25_tick_for_test(now=dirty_at + 10.0) is False
    assert len(tokenize_calls) == 1
    assert len(cache_writes) == 1
    for i in range(20):
        hits = r.search_bm25(f"zzmarke{i:02d}", top_k=5)
        assert hits and hits[0]["id"] == f"neu-{i:02d}"


def test_20_writes_over_5s_debounce_still_one_build(tmp_path, monkeypatch):
    """20 Writes im Abstand von 0.25 s: Generation aendert sich staendig,
    die 2-s-Ruhefrist beginnt jedes Mal neu -> weiterhin genau ein Bau."""
    ids, texts = _corpus(100)
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)
    tokenize_calls = []
    original_tokenize = retrieval.bm25s.tokenize

    def spy_tokenize(*args, **kwargs):
        tokenize_calls.append(1)
        return original_tokenize(*args, **kwargs)

    monkeypatch.setattr(retrieval.bm25s, "tokenize", spy_tokenize)
    for i in range(20):
        r.update_index([(f"neu-{i:02d}", f"zzmarke{i:02d} kessel")])
        # 0.25 s nach dem letzten Write: 1.9 s < 2 s Ruhefrist, kein Bau.
        assert r._bm25_tick_for_test(now=r._bm25_dirty_at + 1.9) is False
    assert tokenize_calls == []
    assert r._bm25_tick_for_test(now=r._bm25_dirty_at + 2.01) is True
    assert len(tokenize_calls) == 1
    assert len(r._get_snapshot()["ids"]) == 120


def test_continuous_stream_35s_cap_triggers_build_despite_debounce(tmp_path, monkeypatch):
    """Dauerstrom: letzter Write ist frisch (< 2 s), aber 30-s-Cap erreicht."""
    ids, texts = _corpus(100)
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)
    tokenize_calls = []
    original_tokenize = retrieval.bm25s.tokenize

    def spy_tokenize(*args, **kwargs):
        tokenize_calls.append(1)
        return original_tokenize(*args, **kwargs)

    monkeypatch.setattr(retrieval.bm25s, "tokenize", spy_tokenize)
    r.update_index([("neu-0", "frischer eintrag zzcap kessel")])
    # Dauerstrom simulieren: dirty_since liegt 35 s zurueck, letzter Write
    # gerade eben (Debounce wuerde noch 1.9 s warten; Cap sticht).
    with r._condition:
        r._dirty_since = r._dirty_at - 35.0
    assert r._bm25_tick_for_test(now=r._bm25_dirty_at + 0.1) is True
    assert len(tokenize_calls) == 1
    assert r._dirty is False


def test_real_worker_debounces_20_writes_to_one_build(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_BM25_WORKER", "1")
    monkeypatch.setenv("NEXUS_BM25_DEBOUNCE_S", "0.15")
    monkeypatch.setenv("NEXUS_BM25_MAX_DEBOUNCE_S", "5.0")
    ids, texts = _corpus(100)
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)
    tokenize_calls = []
    original_tokenize = retrieval.bm25s.tokenize

    def spy_tokenize(*args, **kwargs):
        tokenize_calls.append(1)
        return original_tokenize(*args, **kwargs)

    monkeypatch.setattr(retrieval.bm25s, "tokenize", spy_tokenize)
    for i in range(20):
        r.update_index([(f"neu-{i:02d}", f"zzmarke{i:02d} kessel")])
        time.sleep(0.003)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with r._condition:
            # _dirty wird schon beim Kopieren geloescht; erst builds_total
            # (und _bm25_building == False) belegen den abgeschlossenen Publish.
            if r.builds_total >= 1 and not r._dirty and not r._bm25_building:
                break
        time.sleep(0.02)
    with r._condition:
        assert r.builds_total == 1, "Worker hat nicht oder mehrfach gebaut"
        assert r._dirty is False, "Worker hat nicht gebaut"
        assert r._bm25_building is False, "Worker baut noch"
    assert len(tokenize_calls) == 1
    assert any(h["id"] == "neu-19" for h in r.search_bm25("zzmarke19", top_k=3))
    r.stop(timeout=5.0)


# ── Test 2: Golden-Set identisch (auch index_memories) ──────────────────────

def test_golden_scores_ids_and_order_identical_to_full_rebuild(tmp_path):
    ids, texts = _corpus(300)
    new_ids = [f"neu-{i:02d}" for i in range(20)]
    new_texts = [f"neuer eintrag {i} kessel waermepumpe speicher" for i in range(20)]
    remove_ids = ids[10:20]
    replacements = [
        (ids[0], "ersetzt: buderus kessel heizoel nordlicht"),
        (ids[5], "ersetzt: photovoltaik speicher backup"),
        (ids[50], "ersetzt: kellertuer verteiler sicherung"),
    ]

    # Referenz: voller synchroner Aufbau des Endkorpus.
    final_ids = [pid for pid in ids if pid not in set(remove_ids)] + new_ids
    final_texts = [t for pid, t in zip(ids, texts) if pid not in set(remove_ids)] + new_texts
    rep_map = dict(replacements)
    final_texts = [rep_map.get(pid, t) for pid, t in zip(final_ids, final_texts)]

    ref = _retriever(tmp_path, "ref")
    ref.index_from_texts(final_texts, final_ids)

    r = _retriever(tmp_path, "worker")
    r.index_from_texts(texts, ids)
    r.update_index(memories_to_add=list(zip(new_ids, new_texts)))
    r.replace_indexed(replacements)
    r.update_index(memories_to_remove=remove_ids)
    assert r._flush_bm25() is True

    queries = _golden_queries()
    assert len(queries) == 50
    for query in queries:
        a = _serialise_hits(ref.search_bm25(query, top_k=10))
        b = _serialise_hits(r.search_bm25(query, top_k=10))
        assert json.dumps(a, ensure_ascii=False) == json.dumps(b, ensure_ascii=False), (
            f"Golden-Set nicht identisch fuer {query!r}: {a} vs {b}"
        )

    # index_memories()-Pfad gegen dasselbe Golden-Set (points/id_session laufen mit).
    class _Resp:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    points = [
        {"id": pid, "payload": {"content": text, "type": "memory", "session_id": "s1"}}
        for pid, text in zip(final_ids, final_texts)
    ]

    def fake_post(url, json=None, timeout=None):
        return _Resp({"result": {"points": points, "next_page_offset": None}})

    monkeypatch_requests = type("R", (), {"post": staticmethod(fake_post)})()
    import nexus.retrieval as retrieval_mod
    old_requests = retrieval_mod.requests
    retrieval_mod.requests = monkeypatch_requests
    try:
        by_im = _retriever(tmp_path, "im")
        out = by_im.index_memories()
        assert out["indexed"] == len(final_ids)
        for query in queries:
            a = _serialise_hits(ref.search_bm25(query, top_k=10))
            c = _serialise_hits(by_im.search_bm25(query, top_k=10))
            assert json.dumps(a, ensure_ascii=False) == json.dumps(c, ensure_ascii=False), (
                f"index_memories nicht golden fuer {query!r}: {a} vs {c}"
            )
    finally:
        retrieval_mod.requests = old_requests


# ── Test 3: ID-Mapping unter Nebenlaeufigkeit ───────────────────────────────

def test_id_mapping_under_concurrent_reads_and_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_BM25_WORKER", "1")
    monkeypatch.setenv("NEXUS_BM25_DEBOUNCE_S", "0.03")
    monkeypatch.setenv("NEXUS_BM25_MAX_DEBOUNCE_S", "0.3")
    n = 10_000
    ids = [f"doc-{i:05d}" for i in range(n)]
    texts = [f"tok{i} inhalt notiz nummer {i}" for i in range(n)]
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)
    assert len(r._get_snapshot()["ids"]) == n

    stop = threading.Event()
    errors: list[BaseException] = []
    queries = [0]

    def reader():
        rng = random.Random(1234)
        try:
            while not stop.is_set():
                i = rng.randrange(0, 5000)
                hits = r.search_bm25(f"tok{i}", top_k=3)
                queries[0] += 1
                for h in hits:
                    if h["score"] > 0:
                        assert h["id"] == ids[i], (
                            f"verschobenes ID-Mapping: tok{i} -> {h['id']}"
                        )
                        assert f"tok{i}" in h["text"]
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def writer():
        try:
            for k in range(500):
                if k % 5 == 0:
                    r.update_index([(f"new-a{k}", f"toknewa{k} zusatz")])
                elif k % 5 == 1:
                    r.replace_indexed(
                        [(f"doc-{9000 + (k % 500):05d}", f"ersetzt tokrep{k}")]
                    )
                elif k % 5 == 2:
                    r.update_index(
                        memories_to_remove=[f"doc-{8000 + (k % 500):05d}"]
                    )
                elif k % 5 == 3:
                    r.update_index([(f"new-b{k}", f"toknewb{k} zusatz")])
                else:
                    r.replace_indexed(
                        [(f"doc-{8500 + (k % 500):05d}", f"ersetzt tokrep2 {k}")]
                    )
                if k % 10 == 0:
                    time.sleep(0.004)
            assert r._flush_bm25(timeout=10.0) is True
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    rt = threading.Thread(target=reader, name="bm25-reader")
    wt = threading.Thread(target=writer, name="bm25-writer")
    rt.start()
    wt.start()
    wt.join(timeout=20.0)
    stop.set()
    rt.join(timeout=5.0)
    assert not wt.is_alive(), "Writer haengt"
    assert not errors, errors
    assert queries[0] > 0, "Reader hat nie gefragt"
    # Nach dem letzten Publish: Token der unangetasteten Doks weiter korrekt.
    for i in (0, 1, 2, 123, 4999):
        hits = r.search_bm25(f"tok{i}", top_k=3)
        assert hits and hits[0]["id"] == ids[i] and hits[0]["score"] > 0
    r.stop(timeout=5.0)


# ── Test 4: Tombstone sofort unsichtbar ─────────────────────────────────────

def test_tombstone_hides_removed_id_immediately_before_publish(tmp_path):
    ids = ["a", "b", "c"]
    texts = ["alter kessel buderus", "zweiter eintrag heizung", "dritter eintrag strom"]
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)

    out = r.update_index(memories_to_remove=["a"])
    assert out["removed"] == 1 and out["total_ids"] == 2
    snap = r._get_snapshot()
    assert "a" in snap["ids"], "physisch erst nach Publish weg"
    assert all(h["id"] != "a" for h in r.search_bm25("buderus", top_k=5))
    assert all(h["id"] != "a" for h in r.search_hybrid("buderus", top_k=5))

    assert r._flush_bm25() is True
    snap = r._get_snapshot()
    assert "a" not in snap["ids"]
    assert len(snap["ids"]) == 2
    assert all(h["id"] != "a" for h in r.search_bm25("buderus", top_k=5))

    # Replace: alter Text bleibt bis Publish auffindbar, danach neuer Text.
    r.replace_indexed([("b", "neuer text zzqwerty waermepumpe")])
    assert all(h["score"] == 0.0 for h in r.search_bm25("zzqwerty", top_k=5))
    old_hits = r.search_bm25("heizung", top_k=5)
    assert old_hits and old_hits[0]["id"] == "b"
    assert r._flush_bm25() is True
    hits_new = r.search_bm25("zzqwerty", top_k=5)
    assert hits_new and hits_new[0]["id"] == "b" and hits_new[0]["score"] > 0
    assert all(h["id"] in set(r._get_snapshot()["ids"]) for h in hits_new)


# ── Test 5: p95-Benchmark (nur K16, offline nicht messbar) ──────────────────

@pytest.mark.skip(
    reason="Test 5 (p95-Embed, Event-Loop-Lag, 72k-Rebuild) braucht die "
           "K16-Dienstumgebung mit Embedding/Qdrant; offline nicht messbar"
)
def test_p95_embed_and_loop_lag_during_72k_rebuild():
    raise AssertionError("nur auf K16 mit NEXUS_BM25_BENCH=1 ausfuehren")


# ── Test 6: Cache-Atomik, Generationen, Manifest, Rueckfall ─────────────────

def test_cache_generations_manifest_hash_mismatch_fallback(tmp_path, caplog):
    r = _retriever(tmp_path, "cache")
    ids, texts = _corpus(80)
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True

    base = tmp_path / "cache"
    link = base / "current"
    assert link.is_symlink()
    gen1 = os.readlink(link)
    assert gen1.startswith("gen-")
    manifest = json.loads((base / gen1 / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 2
    assert manifest["count"] == len(ids)
    assert manifest["collection"] == "testcoll"
    for key in ("sha256_ids", "sha256_texts", "sha256_texts_raw",
                "generation", "built_at", "build_seconds"):
        assert key in manifest

    r.update_index([("neu-0", "ganz frischer eintrag zzneu kessel")])
    assert r._flush_bm25(timeout=5.0) is True
    gen2 = os.readlink(link)
    assert gen2 != gen1
    gens = sorted(
        p.name for p in base.iterdir()
        if p.is_dir() and p.name.startswith("gen-") and ".tmp-" not in p.name
    )
    assert len(gens) <= 2 and gen1 in gens and gen2 in gens

    # Halb geschriebene Temp-Generation darf nicht stoeren.
    partial = base / f"{gen2}.tmp-tot"
    partial.mkdir()
    (partial / "ids.json").write_text("[", encoding="utf-8")

    # Manifest-Hash-Mismatch der aktuellen Generation -> Warnung + Rueckfall
    # auf die vorherige vollstaendige Generation.
    ids_file = base / gen2 / "ids.json"
    ids_file.write_text(ids_file.read_text(encoding="utf-8") + " ", encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="nexus.retrieval"):
        r2 = _retriever(tmp_path, "cache")
        assert r2._load_bm25_cache() is True
    assert "neu-0" not in r2._ids
    assert r2._ids == ids
    assert r2.search_bm25("kessel heizung", top_k=5)
    assert any("hash" in rec.getMessage().lower() for rec in caplog.records), (
        [rec.getMessage() for rec in caplog.records]
    )


def test_windows_current_swap_fallback_replaces_existing_symlink(tmp_path, monkeypatch):
    """Windows: os.replace scheitert am existierenden Verzeichnis-Symlink.

    Dann muss der alte Link entfernt und der neue umbenannt werden, damit die
    zweite Generation wirklich als ``current`` aktiv wird (WinError 5).
    """
    r = _retriever(tmp_path, "cache")
    ids, texts = _corpus(20)
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True

    base = tmp_path / "cache"
    gen1 = os.readlink(base / "current")
    monkeypatch.setattr(retrieval, "_IS_WINDOWS", True)
    orig_replace = os.replace

    def windows_replace(src, dst, *args, **kwargs):
        if Path(dst).name == "current" and Path(dst).is_symlink():
            raise PermissionError(13, "Access is denied", str(dst))
        return orig_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", windows_replace)
    r.update_index([("wneu-1", "warmwasser speicher neu")])
    assert r._flush_bm25(timeout=5.0) is True
    monkeypatch.setattr(os, "replace", orig_replace)

    gen2 = os.readlink(base / "current")
    assert gen2 != gen1
    assert (base / "current").is_symlink()
    r2 = _retriever(tmp_path, "cache")
    assert r2._load_bm25_cache() is True
    assert "wneu-1" in r2._ids
    hits = r2.search_bm25("warmwasser speicher", top_k=3)
    assert hits and hits[0]["id"] == "wneu-1"


def test_windows_current_swap_failure_restores_previous_symlink(tmp_path, monkeypatch):
    """Scheitert auch das Umbenennen nach dem Entfernen, bleibt der alte Link."""
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(["a kessel buderus"], ["a"])
    assert r._save_bm25_cache() is True
    base = tmp_path / "cache"
    gen1 = os.readlink(base / "current")
    monkeypatch.setattr(retrieval, "_IS_WINDOWS", True)
    orig_replace = os.replace

    def windows_replace_then_fail(src, dst, *args, **kwargs):
        if Path(dst).name == "current":
            if Path(dst).is_symlink():
                raise PermissionError(13, "Access is denied", str(dst))
            raise OSError("simulierter Abbruch nach dem Entfernen")
        return orig_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", windows_replace_then_fail)
    r.update_index([("b", "b waermepumpe nordlicht")])
    assert r._save_bm25_cache() is False
    monkeypatch.setattr(os, "replace", orig_replace)

    assert (base / "current").is_symlink()
    assert os.readlink(base / "current") == gen1
    r2 = _retriever(tmp_path, "cache")
    assert r2._load_bm25_cache() is True
    assert r2._ids == ["a"]


def test_interrupted_current_swap_keeps_previous_generation(tmp_path, monkeypatch):
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(["a kessel buderus"], ["a"])
    assert r._save_bm25_cache() is True
    base = tmp_path / "cache"
    gen1 = os.readlink(base / "current")

    r.update_index([("b", "b zweiter eintrag waermepumpe")])
    orig_replace = os.replace

    def fail_current(src, dst, *args, **kwargs):
        if Path(dst).name == "current":
            raise OSError("simulierter Stromausfall beim Symlink-Tausch")
        return orig_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_current)
    assert r._flush_bm25(timeout=5.0) is True  # Speicher-Snapshot gilt trotzdem
    monkeypatch.setattr(os, "replace", orig_replace)

    assert os.readlink(base / "current") == gen1
    r2 = _retriever(tmp_path, "cache")
    assert r2._load_bm25_cache() is True
    assert r2._ids == ["a"]
    assert "b" not in r2._ids
    assert r2.search_bm25("kessel", top_k=3)[0]["id"] == "a"


def test_legacy_direct_layout_still_loads(tmp_path):
    r = _retriever(tmp_path, "legacy")
    r.index_from_texts(["alter text kessel"], ["old-1"])
    base = tmp_path / "legacy"
    base.mkdir(parents=True, exist_ok=True)
    r._get_snapshot()["bm25"].save(base / "bm25", show_progress=False)
    (base / "ids.json").write_text(json.dumps(["old-1"]), encoding="utf-8")
    (base / "texts.json").write_text(json.dumps(["alter text kessel"]), encoding="utf-8")
    (base / "texts_raw.json").write_text(json.dumps(["alter text kessel"]), encoding="utf-8")

    r2 = _retriever(tmp_path, "legacy")
    assert r2._load_bm25_cache() is True
    assert r2._ids == ["old-1"]
    assert r2.search_bm25("kessel", top_k=3)[0]["id"] == "old-1"


# ── Zusatz: Shutdown-Flush + suppressed_ids-Nebenbefund ─────────────────────

def test_stop_flushes_dirty_state_to_cache(tmp_path):
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(["a kessel"], ["a"])
    r.update_index([("b", "b buderus heizung")])
    assert r._dirty is True
    assert r.stop(timeout=5.0) is True
    assert r._dirty is False
    assert (tmp_path / "cache" / "current").is_symlink()

    r2 = _retriever(tmp_path, "cache")
    assert r2._load_bm25_cache() is True
    assert "b" in r2._ids
    assert r2.search_bm25("buderus", top_k=3)[0]["id"] == "b"


def test_suppressed_ids_survive_incremental_build(tmp_path):
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(["alpha kessel", "beta buderus", "gamma strom"], ["a", "b", "c"])
    with r._condition:
        pub = dict(r._snapshot)
        pub["suppressed_ids"] = frozenset({"a"})
        r._snapshot = pub
        r._suppressed_ids = {"a"}
    r.update_index([("d", "delta speicher")])
    assert r._flush_bm25(timeout=5.0) is True
    snap = r._get_snapshot()
    assert "a" in snap["suppressed_ids"], "alte suppressed_ids gingen verloren"

    r.update_index(memories_to_remove=["b"])
    assert r._flush_bm25(timeout=5.0) is True
    snap = r._get_snapshot()
    assert "a" in snap["suppressed_ids"]
    assert "b" in snap["suppressed_ids"], "neue Tombstones fehlen in suppressed_ids"

    # Wieder hinzugefuegt -> nicht mehr unterdrueckt.
    r.update_index([("b", "beta wieder da buderus")])
    assert r._flush_bm25(timeout=5.0) is True
    snap = r._get_snapshot()
    assert "b" not in snap["suppressed_ids"]
