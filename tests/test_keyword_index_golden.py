"""Test 4 (0.22.97): Golden-Set des Stichwortindex, build_index vs. Worker.

Fixture: 400 Punkte als JSONL. Index A entsteht synchron mit build_index,
Index B ueber den Worker (ensure_index + _tick_for_test). 20 feste Fragen
muessen exakt dieselben (doc_id, score)-Folgen liefern: IDs, Reihenfolge und
Score |delta| < 1e-9.
"""
from __future__ import annotations

import json
import time

import pytest

from plugins.memory.nexus import keyword_index as fts

WORDS = [
    "kessel", "buderus", "vitocal", "waermepumpe", "heizung", "heizoel",
    "lieferant", "nordlicht", "verteiler", "kellertuer", "stromkreis",
    "sicherung", "photovoltaik", "speicher", "notebook", "ideapad",
    "backup", "restic", "festplatte", "server", "mailwaechter", "postfach",
    "rspamd", "spam", "kalender", "termin", "rechnung", "zahlung",
]
TOPICS = ["haus", "technik", "buero", "netzwerk", "finanzen"]


class _FakeQdrant:
    def __init__(self, records):
        self.records = records

    def count(self, collection_name, exact=True):
        return type("R", (), {"count": len(self.records)})()

    def scroll(self, collection_name=None, limit=10, offset=None, **_kwargs):
        start = 0 if offset is None else int(offset)
        page = self.records[start:start + limit]
        nxt = start + len(page)
        return page, (None if nxt >= len(self.records) else nxt)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("NEXUS_FTS_WORKER", "0")
    fts._reset_states_for_tests()
    yield
    fts._reset_states_for_tests()


def _punkte():
    import random

    rng = random.Random(20261222)
    points = []
    for i in range(400):
        words = [rng.choice(WORDS) for _ in range(7)]
        points.append({
            "id": f"doc-{i:04d}",
            "payload": {
                "content": f"Notiz {i}: " + " ".join(words),
                "category": "fact",
                "scope": rng.choice(TOPICS),
                "search_terms": rng.choice(WORDS),
            },
        })
    return points


QUERIES = [
    "Buderus Kessel", "Vitocal Waermepumpe", "Heizoel Lieferant Nordlicht",
    "Verteiler Kellertuer", "Sicherung Stromkreis", "Photovoltaik Speicher",
    "Ideapad Notebook", "Restic Backup Festplatte", "Server Mailwaechter",
    "Rspamd Spam Postfach", "Kalender Termin", "Rechnung Zahlung",
    "Heizung Haus Technik", "Netzwerk Buero", "Finanzen Rechnung",
    "Kessel Kessel Kessel", "Notiz 123", "Speicher Server Backup",
    "Lieferant Waermepumpe", "Postfach Spam Rspamd",
]


def test_golden_keyword_index_build_index_vs_worker(tmp_path):
    points = _punkte()
    fixture = tmp_path / "golden.jsonl"
    fixture.write_text(
        "\n".join(json.dumps(p, ensure_ascii=False) for p in points) + "\n",
        encoding="utf-8",
    )
    loaded = [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(loaded) == 400

    path_a = tmp_path / "a.db"
    path_b = tmp_path / "b.db"
    fts.build_index(loaded, path_a, "golden", expected=len(loaded))

    fake = _FakeQdrant(loaded)
    assert fts.ensure_index(fake, "golden", path_b) is None
    t0 = time.monotonic()
    fts._tick_for_test(now=t0)
    fts._tick_for_test(now=t0 + 2.01)
    state = fts._state_for(path_b)
    assert path_b.exists()
    assert state["dirty"] is False

    idx_a = fts.KeywordIndex(path_a, "golden")
    idx_b = fts.KeywordIndex(path_b, "golden")
    assert idx_a.meta()["complete"] == "1"
    assert idx_b.meta()["complete"] == "1"

    for query in QUERIES:
        res_a = idx_a.search(query)
        res_b = idx_b.search(query)
        ids_a = [str(pid) for pid, _ in res_a]
        ids_b = [str(pid) for pid, _ in res_b]
        assert ids_a == ids_b, f"IDs weichen ab fuer {query!r}"
        assert len(res_a) == len(res_b)

    # Scores direkt aus FTS5 vergleichen (search gibt sie nicht mit heraus).
    import sqlite3

    def scores(path, expr):
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return con.execute(
                "SELECT doc_id, bm25(docs_fts) FROM docs_fts WHERE docs_fts MATCH ? "
                "ORDER BY bm25(docs_fts)", (expr,)
            ).fetchall()
        finally:
            con.close()

    for query in QUERIES:
        expr = fts.query_expression(query)
        if not expr:
            continue
        sa = scores(path_a, expr)
        sb = scores(path_b, expr)
        assert len(sa) == len(sb)
        for (ida, sca), (idb, scb) in zip(sa, sb):
            assert ida == idb, f"Reihenfolge weicht ab fuer {query!r}"
            assert abs(sca - scb) < 1e-9, f"Score weicht ab fuer {query!r}: {sca} vs {scb}"
