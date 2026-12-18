"""Tests fuer den Wettlauf-Schutz beim Stichwortindex-Bau.

Im Betrieb kam waehrend des Scrolls ein Punkt dazu: len(records) war eins
kleiner als die danach gezaehlte Sammlung, der Index wurde nie getauscht und
jeder Folgeaufruf begann von vorn. build_from_qdrant soll den Durchlauf bis zu
dreimal wiederholen und nur bei Gleichstand tauschen.
"""

import logging

from plugins.memory.nexus import keyword_index as fts
from plugins.memory.nexus.keyword_index import KeywordIndex, build_index

STOPP = frozenset({"der", "die", "das", "ist", "ein", "eine"})


class _RaceFakeQdrant:
    """Fake-qdrant, dessen count() je Aufruf einen anderen Wert liefert.

    Der letzte Wert bleibt stehen, wenn oefter gezaehlt wird als Werte da sind.
    """

    def __init__(self, counts, records=None):
        self._counts = list(counts)
        self._records = records or []
        self.count_calls = 0
        self.scroll_calls = 0

    def count(self, collection_name, exact=True):
        idx = min(self.count_calls, len(self._counts) - 1)
        value = self._counts[idx]
        self.count_calls += 1
        return type("R", (), {"count": value})()

    def scroll(self, collection_name=None, limit=10, offset=None, **_kwargs):
        self.scroll_calls += 1
        start = 0 if offset is None else int(offset)
        seite = self._records[start:start + limit]
        naechste = start + len(seite)
        return seite, (None if naechste >= len(self._records) else naechste)


def _punkte(n, praefix="p"):
    return [{"id": f"{praefix}{i}", "payload": {"content": f"notiz {i}"}}
            for i in range(n)]


def test_race_zweiter_versuch_tauscht_den_index(tmp_path, monkeypatch):
    pfad = tmp_path / "fts.db"
    monkeypatch.setenv("NEXUS_FTS_DB", str(pfad))
    anzahl = 3
    fake = _RaceFakeQdrant(counts=[anzahl + 1, anzahl],
                           records=_punkte(anzahl))

    assert fts.build_from_qdrant(fake, "testcoll", pfad) == anzahl

    index = KeywordIndex(pfad, "testcoll")
    assert pfad.exists()
    assert index.meta()["complete"] == "1"
    assert index.meta()["points"] == str(anzahl)
    assert index.count() == anzahl
    assert index.is_current(anzahl)
    assert fake.count_calls == 2
    assert fake.scroll_calls == 2


def test_race_dauerhaft_abweichend_tauscht_nicht(tmp_path, monkeypatch, caplog):
    pfad = tmp_path / "fts.db"
    monkeypatch.setenv("NEXUS_FTS_DB", str(pfad))
    alt = [{"id": f"alt{i}", "payload": {"content": f"altbestand {i}"}}
           for i in range(4)]
    build_index(alt, pfad, "testcoll")

    anzahl = 3
    fake = _RaceFakeQdrant(counts=[anzahl + 1],
                           records=_punkte(anzahl, "neu"))

    with caplog.at_level(logging.ERROR,
                         logger="nexus.hermes_plugin.keyword_index"):
        ergebnis = fts.build_from_qdrant(fake, "testcoll", pfad)

    assert ergebnis == anzahl
    index = KeywordIndex(pfad, "testcoll")
    # Die alte Fassung bleibt inhaltlich im Dienst.
    assert index.meta()["points"] == str(len(alt))
    assert index.count() == len(alt)
    assert index.search("altbestand", stopwords=STOPP)
    assert index.search("notiz") == []
    assert fake.count_calls == 3
    assert fake.scroll_calls == 3
    assert "unvollstaendig" in caplog.text
