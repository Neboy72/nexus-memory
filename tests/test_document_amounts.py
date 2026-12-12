"""Belege: Betraege und Mengen ohne Modell, und Belege draussen aus dem Gedaechtnis.

Entschieden 12.12.2026: Ein Gedaechtnis, intern ueber die Herkunft getrennt.
Belege tragen ``source=paperless`` und werden **nie** vorgeladen — sie wuerden
im Kandidatenfenster die Plaetze fuer Fakten belegen (gemessen: 20 Kandidaten,
davon die Mehrheit Belege). Gesucht werden sie nur ueber ``search_documents``.

Die Betragsextraktion laeuft deterministisch auf dem OCR-Text. Sie raet nicht:
ohne Stichwort oder Waehrung bleibt der Betrag leer, und eine Menge wird nur
genommen, wenn Menge x Einzelpreis den Zeilenbetrag ergibt.
"""
from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from nexus_memory.document_amounts import (  # noqa: E402
    VERSION,
    enrich_payload,
    extract_money,
    extract_quantity,
)


# ── Betraege ────────────────────────────────────────────────────────────────

def test_german_thousands_and_currency():
    out = extract_money("Rechnungsbetrag 1.964,25 EUR")
    assert out["amount"] == 1964.25
    assert out["amount_currency"] == "EUR"
    assert out["amount_conf"] == "label"


def test_english_decimal_point():
    out = extract_money("Total 449.99")
    assert out["amount"] == 449.99


def test_dash_amount_is_full_euro():
    out = extract_money("Summe 22,-")
    assert out["amount"] == 22.0


def test_date_is_not_an_amount():
    assert extract_money("Rechnungsbetrag vom 02.02.2026") == {}


def test_last_label_wins():
    out = extract_money("Zwischensumme 100,00\nGesamtbetrag 119,00")
    assert out["amount"] == 119.0


def test_coverage_sum_is_not_an_invoice_total():
    assert extract_money("Deckungssumme 500.000,00") == {}


def test_tax_line_is_skipped():
    assert extract_money("MwSt 19% 31,00") == {}


def test_five_digit_ocr_number_without_separator_is_not_taken():
    assert extract_money("Rechnungsbetrag 196423") == {}


def test_open_rest_is_not_the_invoice_total():
    # "noch zu zahlen" ist ein offener Restbetrag, keine Belegsumme.
    out = extract_money("Rechnungsbetrag 500,00\nNoch zu zahlen 200,00")
    assert out["amount"] == 500.0


# ── Mengen ──────────────────────────────────────────────────────────────────

def test_quantity_from_table_row_with_counter_check():
    out = extract_quantity("19 % | 2001 | 64,55 (*0,01) | 1.291,65", "Heizoel")
    assert out["quantity"] == 2001
    assert out["quantity_unit"] == "l"
    assert out["quantity_conf"] == "row"


def test_tank_size_is_not_a_delivery():
    assert extract_quantity("Tank 3000 Liter Heizöl") == {}


def test_consumption_with_unit():
    out = extract_quantity("Jahresverbrauch 5.000 kWh")
    assert out["quantity"] == 5000.0
    assert out["quantity_unit"] == "kWh"


# ── Nur Belege bekommen Felder ──────────────────────────────────────────────

def test_enrich_ignores_non_document_points():
    assert enrich_payload({"source": "memory", "content": "Rechnungsbetrag 10,00"}) == {}


def test_enrich_sets_version_and_amount():
    out = enrich_payload({"source": "paperless", "content": "Rechnungsbetrag 10,00"})
    assert out["amounts_extract_v"] == VERSION
    assert out["amount"] == 10.0


# ── Belege draussen aus dem Recall ──────────────────────────────────────────

def test_recall_filter_excludes_document_sources(monkeypatch):
    monkeypatch.setenv("NEXUS_RECALL_EXCLUDE_SOURCES", "paperless, scan")
    from nexus_memory import mcp_server

    flt = mcp_server._scope_filter("default")

    assert flt.should, "die Sichtbarkeit muss erhalten bleiben"
    assert {c.key for c in flt.must_not} == {"source"}
    assert {c.match.value for c in flt.must_not} == {"paperless", "scan"}


def test_recall_filter_without_exclusions(monkeypatch):
    monkeypatch.delenv("NEXUS_RECALL_EXCLUDE_SOURCES", raising=False)
    from nexus_memory import mcp_server

    assert not mcp_server._scope_filter("default").must_not


def test_fulltext_path_skips_documents_too(monkeypatch):
    """Der Volltextpfad filtert in Python: er darf Belege nicht durchlassen,
    auch wenn ein Reindex sie wieder in den Wortindex gelegt hat."""
    monkeypatch.setenv("NEXUS_RECALL_EXCLUDE_SOURCES", "paperless")
    from nexus_memory import mcp_server

    assert mcp_server._scope_visible(
        {"source": "paperless", "scope": "default"}, "default") is False
    assert mcp_server._scope_visible(
        {"source": "memory", "scope": "default"}, "default") is True

# ── Wortindex: Belege auch dort draussen ─────────────────────────────────────

def test_word_index_filter_excludes_documents(monkeypatch):
    """Der Hybrid-Pfad baut seinen Index aus denselben Punkten: ohne diese
    Bedingung kaeme ein Beleg ueber den Wortindex zurueck."""
    import sys as _sys
    from pathlib import Path as _P
    root = _P(__file__).resolve().parents[1]
    pkg = root / "nexus"
    if str(pkg) not in _sys.path:
        _sys.path.insert(0, str(pkg))

    from retrieval import _memory_filter

    monkeypatch.setenv("NEXUS_RECALL_EXCLUDE_SOURCES", "paperless")
    flt = _memory_filter()
    assert {"key": "type", "match": {"value": "memory"}} in flt["must"]
    assert flt["must_not"] == [{"key": "source", "match": {"value": "paperless"}}]

    monkeypatch.delenv("NEXUS_RECALL_EXCLUDE_SOURCES", raising=False)
    assert "must_not" not in _memory_filter()
