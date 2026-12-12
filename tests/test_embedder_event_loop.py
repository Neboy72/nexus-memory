"""Regressionstest: Der Einbetter muss AUCH aus einem laufenden Event-Loop funktionieren.

Fund 10.10.2026: ``_Embedder.embed`` rief ``asyncio.run`` auf. Das bricht sofort mit
RuntimeError ab, wenn bereits ein Loop laeuft — und genau so ruft Hermes einen
Memory-Provider auf. Folge: nexus_remember UND nexus_recall schlugen fehl.

Der Fehler war unsichtbar, weil Tests ueblicherweise ohne laufenden Loop ausgefuehrt
werden. Dieser Test deckt beide Aufrufkontexte ab.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import sys

import pytest

WURZEL = pathlib.Path(__file__).resolve().parents[1]
PLUGIN = WURZEL / "plugins" / "memory" / "nexus" / "__init__.py"


class _EinbetterAttrappe:
    """Einbetter im Wirtsprozess — ohne Modell.

    Die vier Tests hier pruefen die asyncio-Verpackung in ``_Embedder.embed``
    (kein ``asyncio.run`` aus einem laufenden Loop), nicht die Rechenqualitaet
    eines Modells. Ein echtes Modell im Testprozess ist deshalb nicht nur
    unnoetig, sondern gefaehrlich: der Windows-Runner brach den ganzen Lauf mit
    ``fatal exception: code 0xc000001d`` ab, sobald dieser Test dort zum ersten
    Mal ueberhaupt lief (12.12.2026, Lauf zu 4a6feeb).
    """

    dim = 8
    model_name = "test-attrappe"

    async def embed(self, text: str, is_query: bool = True):
        return [0.5] * self.dim


@pytest.fixture(scope="module")
def embedder():
    """Der Wirts-Pfad von ``_Embedder.embed``, mit einer Attrappe als Einbetter.

    Gebaut mit ``__new__`` statt ``__init__``: der Konstruktor entscheidet
    selbst, ob er ein Modell laedt oder den lokalen Dienst startet — beides
    gehoert nicht in einen Test. Gesetzt werden genau die Attribute, die
    ``embed`` und ``dim`` lesen.

    Die Plattform-Regel selbst (der Wirt laedt auf Apple Silicon kein Modell)
    deckt ``plugins/memory/nexus/test_embed_host_never_loads_model.py`` ab.
    """
    if not PLUGIN.exists():
        pytest.skip("Nexus-Plugin nicht vorhanden")
    spec = importlib.util.spec_from_file_location("_nexus_plugin_under_test", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    e = mod._Embedder.__new__(mod._Embedder)
    e._impl = _EinbetterAttrappe()
    e._service_ok = False
    e._service_model = ""
    e._service_dim = 0
    e._service_process = None
    e._local_error = ""
    yield e


def test_embed_ohne_laufenden_loop(embedder):
    """Der einfache Fall: kein Loop aktiv (Skripte, Cron, Tests)."""
    vektor = embedder.embed("Testtext ohne laufenden Event-Loop")
    assert isinstance(vektor, list)
    assert len(vektor) == embedder.dim


def test_embed_MIT_laufendem_loop(embedder):
    """Der Fehlerfall: Hermes ruft den Provider aus seinem eigenen Loop auf.

    Ohne den Fix wirft dieser Aufruf
    ``RuntimeError: asyncio.run() cannot be called from a running event loop``.
    """
    ergebnis: dict = {}

    async def aufruf():
        ergebnis["vektor"] = embedder.embed("Testtext aus laufendem Event-Loop")

    asyncio.run(aufruf())

    assert "vektor" in ergebnis, "embed() hat aus dem laufenden Loop nicht geantwortet"
    assert isinstance(ergebnis["vektor"], list)
    assert len(ergebnis["vektor"]) == embedder.dim


def test_beide_wege_liefern_gleiche_laenge(embedder):
    """Beide Aufrufkontexte muessen denselben Vektorraum liefern, sonst
    schreibt der eine Pfad Vektoren, die der andere nicht findet."""
    a = embedder.embed("gleicher Text", is_query=True)
    b: dict = {}

    async def aufruf():
        b["v"] = embedder.embed("gleicher Text", is_query=True)

    asyncio.run(aufruf())
    assert len(a) == len(b["v"]) == embedder.dim


def test_embed_aus_worker_thread_mit_eigenem_loop(embedder):
    """Symmetrie-Fall (Review-Fund): der Aufruf kommt aus einem Worker-Thread,
    der SELBST einen Loop fuehrt. ``get_running_loop()`` findet Loops nur im
    AKTUELLEN Thread — hier muss also ebenfalls der Thread-Pfad greifen."""
    import concurrent.futures

    def im_worker():
        async def innen():
            return embedder.embed("Text aus Worker-Thread mit eigenem Loop")
        return asyncio.run(innen())

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        vektor = pool.submit(im_worker).result()

    assert isinstance(vektor, list)
    assert len(vektor) == embedder.dim
