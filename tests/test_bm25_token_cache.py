"""BM25-Token-Cache je Dokument-ID (Stufe 2a, 0.22.98).

Deckt die Auftragstests (a)-(f) ab:
- (a) Add von 1 Dokument bei 1000 Doks tokenisiert genau 1 Text.
- (b) Replace desselben Textes -> 0 Tokenisierungen, geaenderter Text -> 1,
      Remove -> 0.
- (c) Neustart/Reload aus Generation; erster Write tokenisiert nur Dirty-Dok.
- (d) fehlende/kaputte Tokens oder alte Generation -> Warnung + sauberer
      Fallback auf Volltokenisierung, Index bleibt geladen.
- (e) Golden-Gleichheit alt (voller bm25s.tokenize) vs. Token-Cache-Pfad fuer
      Add/Replace/Remove inklusive Session-Chunk-Punkten.
- (f) Manifest/Hash/Atomik/Persistenz der Token-Datei.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import random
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


def _spy_tokenize(monkeypatch):
    calls = []
    original = retrieval.bm25s.tokenize

    def spy(texts, *args, **kwargs):
        if isinstance(texts, str):
            items = [texts]
        else:
            items = list(texts)
        calls.append({"n": len(items), "texts": items})
        return original(texts, *args, **kwargs)

    monkeypatch.setattr(retrieval.bm25s, "tokenize", spy)
    return calls


def _old_full_bm25(lower_texts):
    """Alter 0.22.97-Pfad: ein voller bm25s.tokenize + BM25.index."""
    tokenized = retrieval.bm25s.tokenize(lower_texts, show_progress=False)
    bm = retrieval.bm25s.BM25()
    bm.index(tokenized, show_progress=False)
    return bm


def _old_hits(bm, ids, query, top_k=10):
    qt = retrieval.bm25s.tokenize(query.lower(), show_progress=False)
    res = bm.retrieve(qt, k=min(top_k, len(ids)), show_progress=False)
    return [
        (ids[int(doc_idx)], float(score), rank + 1)
        for rank, (doc_idx, score) in enumerate(
            zip(res.documents[0], res.scores[0])
        )
    ]


# ── (a) nur neue/geaenderte Texte tokenisieren ──────────────────────────────

def test_add_one_doc_at_1000_tokenizes_only_one_text(tmp_path, monkeypatch):
    ids, texts = _corpus(1000)
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)
    calls = _spy_tokenize(monkeypatch)

    r.update_index([("neu-1", "frischer eintrag zzunique kessel")])
    assert r._flush_bm25() is True

    assert len(calls) == 1, calls
    assert calls[0]["n"] == 1, calls
    assert calls[0]["texts"] == ["frischer eintrag zzunique kessel"]
    snap = r._get_snapshot()
    assert snap["tokenized_docs"] == 1
    assert snap["reused_token_docs"] == 1000
    assert snap["token_cache"] is not None
    assert len(snap["token_cache"].doc_tokens) == 1001
    assert r.search_bm25("zzunique", top_k=3)[0]["id"] == "neu-1"


def test_index_memories_reuses_loaded_tokens(tmp_path, monkeypatch):
    ids, texts = _corpus(60)
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True

    r2 = _retriever(tmp_path, "cache")
    assert r2._load_bm25_cache() is True
    calls = _spy_tokenize(monkeypatch)

    points = [
        {"id": pid, "payload": {"content": text, "type": "memory", "session_id": "s1"}}
        for pid, text in zip(ids, texts)
    ]

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"result": {"points": points, "next_page_offset": None}}

    import types
    old_requests = retrieval.requests
    retrieval.requests = types.SimpleNamespace(
        post=lambda url, json=None, timeout=None: _Resp()
    )
    try:
        out = r2.index_memories()
    finally:
        retrieval.requests = old_requests
    assert out["indexed"] == len(ids)
    assert calls == [], "unveraenderte geladene Doks duerfen nicht neu tokenisiert werden"
    snap = r2._get_snapshot()
    assert snap["tokenized_docs"] == 0
    assert snap["reused_token_docs"] == len(ids)


# ── (b) Replace gleich/geaendert und Remove ─────────────────────────────────

def test_replace_same_text_zero_changed_one_remove_zero(tmp_path, monkeypatch):
    ids = ["a", "b", "c"]
    texts = ["kessel heizung", "buderus speicher", "strom sicherung"]
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)
    calls = _spy_tokenize(monkeypatch)

    # Gleicher Text (nur andere Schreibweise) -> Hash des kleingeschriebenen
    # Textes gleich -> 0 Tokenisierungen.
    r.replace_indexed([("a", "Kessel Heizung")])
    assert r._flush_bm25() is True
    assert calls == []
    assert r._get_snapshot()["tokenized_docs"] == 0

    r.replace_indexed([("a", "Kessel Waermepumpe")])
    assert r._flush_bm25() is True
    assert len(calls) == 1 and calls[0]["n"] == 1
    assert calls[0]["texts"] == ["kessel waermepumpe"]
    assert r._get_snapshot()["tokenized_docs"] == 1

    calls.clear()
    r.update_index(memories_to_remove=["b"])
    assert r._flush_bm25() is True
    assert calls == []
    snap = r._get_snapshot()
    assert snap["tokenized_docs"] == 0
    assert set(snap["ids"]) == {"a", "c"}
    assert r.search_bm25("buderus", top_k=3) and all(
        h["score"] == 0.0 for h in r.search_bm25("buderus", top_k=3)
    )


# ── (c) Reload aus Generation ───────────────────────────────────────────────

def test_reload_reuses_tokens_and_first_write_tokenizes_only_dirty(tmp_path, monkeypatch):
    ids, texts = _corpus(200)
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True

    base = tmp_path / "cache"
    gen = os.readlink(base / "current")
    manifest = json.loads((base / gen / "manifest.json").read_text(encoding="utf-8"))
    assert manifest.get("tokens_file") == "tokens.json.gz"
    assert manifest.get("sha256_tokens")
    assert (base / gen / "tokens.json.gz").exists()

    r2 = _retriever(tmp_path, "cache")
    assert r2._load_bm25_cache() is True
    snap = r2._get_snapshot()
    assert snap["token_cache"] is not None
    assert len(snap["token_cache"].doc_tokens) == len(ids)

    calls = _spy_tokenize(monkeypatch)
    r2.update_index([("neu-x", "frischer eintrag zzreload kessel")])
    assert r2._flush_bm25() is True
    assert len(calls) == 1 and calls[0]["n"] == 1, calls
    snap2 = r2._get_snapshot()
    assert snap2["tokenized_docs"] == 1
    assert snap2["reused_token_docs"] == 200
    assert r2.search_bm25("zzreload", top_k=3)[0]["id"] == "neu-x"


# ── (d) Fallback: kaputt / fehlend / alte Generation ───────────────────────

def test_corrupt_tokens_fallback_warns_and_full_tokenizes(tmp_path, monkeypatch, caplog):
    ids, texts = _corpus(50)
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True
    base = tmp_path / "cache"
    gen = os.readlink(base / "current")
    (base / gen / "tokens.json.gz").write_bytes(b"kaputte-tokens")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="nexus.retrieval"):
        r2 = _retriever(tmp_path, "cache")
        assert r2._load_bm25_cache() is True
    assert r2._get_snapshot()["token_cache"] is None
    assert r2.search_bm25("kessel heizung", top_k=5)
    assert any("token cache" in rec.getMessage().lower() for rec in caplog.records)

    calls = _spy_tokenize(monkeypatch)
    r2.update_index([("neu-y", "zzfallback kessel")])
    assert r2._flush_bm25() is True
    assert sum(c["n"] for c in calls) == len(ids) + 1, calls
    assert r2.search_bm25("zzfallback", top_k=3)[0]["id"] == "neu-y"


def test_missing_tokens_fallback_warns(tmp_path, caplog):
    ids, texts = _corpus(30)
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True
    base = tmp_path / "cache"
    gen = os.readlink(base / "current")
    (base / gen / "tokens.json.gz").unlink()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="nexus.retrieval"):
        r2 = _retriever(tmp_path, "cache")
        assert r2._load_bm25_cache() is True
    assert r2._get_snapshot()["token_cache"] is None
    assert any("token cache invalid" in rec.getMessage().lower() for rec in caplog.records)
    assert r2.search_bm25("kessel", top_k=3)


def test_old_generation_without_tokens_warns_and_loads(tmp_path, monkeypatch, caplog):
    ids, texts = _corpus(30)
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(texts, ids)
    snap = r._get_snapshot()
    base = tmp_path / "cache"
    gen = base / "gen-old-02297"
    (gen / "bm25").mkdir(parents=True)
    snap["bm25"].save(gen / "bm25", show_progress=False)
    ids_bytes = json.dumps(list(ids), ensure_ascii=False).encode("utf-8")
    texts_list = [t.lower() for t in texts]
    texts_bytes = json.dumps(texts_list, ensure_ascii=False).encode("utf-8")
    raw_bytes = json.dumps(texts, ensure_ascii=False).encode("utf-8")
    (gen / "ids.json").write_bytes(ids_bytes)
    (gen / "texts.json").write_bytes(texts_bytes)
    (gen / "texts_raw.json").write_bytes(raw_bytes)
    manifest = {
        "version": 2,
        "generation": 7,
        "collection": "testcoll",
        "count": len(ids),
        "sha256_ids": hashlib.sha256(ids_bytes).hexdigest(),
        "sha256_texts": hashlib.sha256(texts_bytes).hexdigest(),
        "sha256_texts_raw": hashlib.sha256(raw_bytes).hexdigest(),
        "built_at": 1.0,
        "build_seconds": 1.0,
    }
    (gen / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    os.symlink(gen.name, base / "current")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="nexus.retrieval"):
        r2 = _retriever(tmp_path, "cache")
        assert r2._load_bm25_cache() is True
    assert r2._get_snapshot()["token_cache"] is None
    assert any("token cache missing" in rec.getMessage().lower() for rec in caplog.records)
    assert r2.search_bm25("kessel", top_k=3)

    calls = _spy_tokenize(monkeypatch)
    r2.update_index([("neu-z", "zzoldfallback kessel")])
    assert r2._flush_bm25() is True
    assert sum(c["n"] for c in calls) == len(ids) + 1, calls


# ── (e) Golden: alt (0.22.97) vs. Token-Cache-Pfad ──────────────────────────

def test_golden_old_full_tokenize_vs_token_cache_after_ops(tmp_path):
    ids, texts = _corpus(300)
    r = _retriever(tmp_path)
    r.index_from_texts(texts, ids)
    new_ids = [f"neu-{i:02d}" for i in range(20)]
    new_texts = [f"neuer eintrag {i} kessel waermepumpe speicher" for i in range(20)]
    r.update_index(memories_to_add=list(zip(new_ids, new_texts)))
    r.replace_indexed([
        (ids[0], "ersetzt: buderus kessel heizoel nordlicht"),
        (ids[5], "ersetzt: photovoltaik speicher backup"),
    ])
    r.update_index(memories_to_remove=ids[10:20])
    assert r._flush_bm25() is True
    snap = r._get_snapshot()
    final_ids = list(snap["ids"])
    final_texts = list(snap["texts"])
    assert snap["tokenized_docs"] == 22  # 20 Adds + 2 echte Textaenderungen
    ref = _old_full_bm25(final_texts)

    queries = [
        "buderus kessel", "notiz 42 kessel", "neuer eintrag speicher",
        "ersetzt photovoltaik backup", "restic backup", "verteiler kellertuer",
        "kessel kessel buderus", "notiz 123 waermepumpe", "rechnung zahlung kessel",
        "postfach rspamd server",
    ]
    for query in queries:
        old = _old_hits(ref, final_ids, query, top_k=10)
        new = [
            (h["id"], float(h["score"]), int(h["rank"]))
            for h in r.search_bm25(query, top_k=10)
        ]
        assert old == new, f"Golden nicht bitgenau fuer {query!r}: {old} vs {new}"


def test_golden_session_chunk_points_old_vs_token_cache(tmp_path):
    points = []
    for s in range(3):
        for t in range(6):
            points.append({
                "id": f"turn-{s}-{t}",
                "payload": {
                    "type": "turn",
                    "session_id": f"sess-{s}",
                    "timestamp": f"2026-12-2{t}T10:00:00",
                    "user_content": f"frage {s} {t} kessel {WORDS[(s * 6 + t) % len(WORDS)]}",
                    "assistant_content": f"antwort {t} buderus {WORDS[(s + t) % len(WORDS)]}",
                },
            })

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"result": {"points": points, "next_page_offset": None}}

    import types
    old_requests = retrieval.requests
    retrieval.requests = types.SimpleNamespace(
        post=lambda url, json=None, timeout=None: _Resp()
    )
    try:
        r = _retriever(tmp_path, "chunks")
        out = r.index_memories()
        assert out["indexed"] > 0
        snap0 = r._get_snapshot()
        assert any(str(pid).startswith("chunk::") for pid in snap0["ids"])
        # Add/Replace/Remove auf Chunk-IDs
        add_id = "neu-chunk-1"
        r.update_index([(add_id, "neuer chunk text zzchunk kessel speicher")])
        first_chunk = str(snap0["ids"][0])
        r.replace_indexed([(first_chunk, "ersetzter chunk text buderus waermepumpe")])
        r.update_index(memories_to_remove=[str(snap0["ids"][1])])
        assert r._flush_bm25() is True
        snap = r._get_snapshot()
    finally:
        retrieval.requests = old_requests

    final_ids = list(snap["ids"])
    final_texts = list(snap["texts"])
    ref = _old_full_bm25(final_texts)
    for query in ["kessel buderus", "neuer chunk speicher", "ersetzter chunk", "antwort frage"]:
        old = _old_hits(ref, final_ids, query, top_k=10)
        new = [
            (h["id"], float(h["score"]), int(h["rank"]))
            for h in r.search_bm25(query, top_k=10)
        ]
        assert old == new, f"Chunk-Golden nicht bitgenau fuer {query!r}: {old} vs {new}"


# ── (f) Manifest / Token-Datei in Generation ────────────────────────────────

def test_manifest_lists_tokens_and_prunes_old_generations(tmp_path):
    ids, texts = _corpus(40)
    r = _retriever(tmp_path, "cache")
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True
    base = tmp_path / "cache"
    gen1 = os.readlink(base / "current")
    m1 = json.loads((base / gen1 / "manifest.json").read_text(encoding="utf-8"))
    assert m1["tokens_version"] == 1
    assert m1["tokenized_docs"] == len(ids) and m1["reused_token_docs"] == 0
    # Token-Datei ist gzip-JSON und hashbar
    raw = gzip.decompress((base / gen1 / "tokens.json.gz").read_bytes())
    data = json.loads(raw.decode("utf-8"))
    assert data["algorithm"] == "sha256"
    assert len(data["tokens"]) == len(ids) == len(data["hashes"])

    r.update_index([("neu-0", "zzneu kessel")])
    assert r._flush_bm25() is True
    gen2 = os.readlink(base / "current")
    assert gen2 != gen1
    r.update_index([("neu-1", "zzneu2 buderus")])
    assert r._flush_bm25() is True
    gens = sorted(
        p.name for p in base.iterdir()
        if p.is_dir() and p.name.startswith("gen-") and ".tmp-" not in p.name
    )
    assert len(gens) <= 2


# ── (g) Dokument-Cache fuer Coverage-Begriffe und Entities ──────────────────

def _spy_aux(monkeypatch):
    calls = {"entities": 0, "coverage": 0}
    orig_ent = HybridRetriever._extract_entities
    orig_cov = retrieval._coverage_terms

    def ent(self, text):
        calls["entities"] += 1
        return orig_ent(self, text)

    def cov(text):
        calls["coverage"] += 1
        return orig_cov(text)

    monkeypatch.setattr(HybridRetriever, "_extract_entities", ent)
    monkeypatch.setattr(retrieval, "_coverage_terms", cov)
    return calls


def test_doc_aux_cache_reuses_coverage_and_entities(tmp_path, monkeypatch):
    ids, texts = _corpus(300)
    r = _retriever(tmp_path, "auxcache")
    r.index_from_texts(texts, ids)
    calls = _spy_aux(monkeypatch)
    r.update_index([("neu-1", "frischer eintrag zzunique kessel")])
    assert r._flush_bm25() is True
    assert calls == {"entities": 1, "coverage": 1}
    snap = r._get_snapshot()
    assert snap["doc_cache"] is not None
    assert len(snap["doc_cache"].coverage_terms) == len(ids) + 1
    assert len(snap["doc_cache"].entities) == len(ids) + 1

    base = tmp_path / "auxcache"
    gen = os.readlink(base / "current")
    manifest = json.loads((base / gen / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["doc_aux_version"] == 1
    assert manifest["doc_aux_file"] == "doc_aux.json.gz"
    assert manifest["sha256_doc_aux"]
    aux_data = json.loads(
        gzip.decompress((base / gen / "doc_aux.json.gz").read_bytes()).decode("utf-8")
    )
    assert len(aux_data["coverage"]) == len(aux_data["entities"]) == len(ids) + 1
    assert len(aux_data["text_hashes"]) == len(aux_data["raw_hashes"]) == len(ids) + 1

    r2 = _retriever(tmp_path, "auxcache")
    assert r2._load_bm25_cache() is True
    calls["entities"] = 0
    calls["coverage"] = 0
    r2.update_index([("neu-2", "zweiter eintrag zznew buderus")])
    assert r2._flush_bm25() is True
    assert calls == {"entities": 1, "coverage": 1}
    assert r2.search_bm25("zznew", top_k=3)[0]["id"] == "neu-2"


def test_corrupt_doc_aux_falls_back_warns_and_recomputes(tmp_path, monkeypatch, caplog):
    ids, texts = _corpus(30)
    r = _retriever(tmp_path, "auxbad")
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True
    base = tmp_path / "auxbad"
    gen = os.readlink(base / "current")
    (base / gen / "doc_aux.json.gz").write_bytes(b"kaputt")
    with caplog.at_level(logging.WARNING):
        r2 = _retriever(tmp_path, "auxbad")
        assert r2._load_bm25_cache() is True
    assert any("doc aux" in rec.getMessage().lower() for rec in caplog.records)
    # Beim Laden wird der kaputte Cache verworfen und frisch berechnet; danach
    # ist der Dokument-Cache wieder da und der naechste Add braucht nur 1 Dok.
    assert r2._get_snapshot()["doc_cache"] is not None
    calls = _spy_aux(monkeypatch)
    r2.update_index([("neu-1", "frischer eintrag zzfallback kessel")])
    assert r2._flush_bm25() is True
    assert calls == {"entities": 1, "coverage": 1}
    new_gen = os.readlink(base / "current")
    assert new_gen != gen
    assert (base / new_gen / "doc_aux.json.gz").stat().st_size > 0
    assert r2.search_bm25("zzfallback", top_k=3)[0]["id"] == "neu-1"


def test_unsupported_cache_versions_fall_back_with_warning(tmp_path, caplog):
    ids, texts = _corpus(20)
    r = _retriever(tmp_path, "versbad")
    r.index_from_texts(texts, ids)
    assert r._save_bm25_cache() is True
    base = tmp_path / "versbad"
    gen = os.readlink(base / "current")
    mpath = base / gen / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    manifest["tokens_version"] = 2
    manifest["doc_aux_version"] = 2
    mpath.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        r2 = _retriever(tmp_path, "versbad")
        assert r2._load_bm25_cache() is True
    msgs = "\n".join(rec.getMessage().lower() for rec in caplog.records)
    assert "unsupported tokens_version 2" in msgs
    assert "unsupported doc_aux_version 2" in msgs
    assert r2._get_snapshot()["token_cache"] is None
    assert r2._get_snapshot()["doc_cache"] is not None
    assert r2.search_bm25("kessel heizung", top_k=3)
