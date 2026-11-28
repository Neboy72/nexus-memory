"""Der kostenlose Titel: hoechstens 80 Zeichen, ganze Woerter, ohne Muell.

Zwei Stellen fuehren dieselbe Regel — das Nexus-Plugin und die
Claude-Code-Hooks —, weil die Hooks nichts importieren duerfen, was im Editor
fehlt. Beide werden hier geprueft, damit sie nicht auseinanderlaufen.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 80


def _load_claude_code():
    path = ROOT / "plugins" / "claude-code" / "scripts" / "_point_text.py"
    spec = importlib.util.spec_from_file_location("_point_text_cc", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cc = _load_claude_code()


def _nexus():
    sys.path.insert(0, str(ROOT))
    import plugins.memory.nexus as nx

    return nx


@pytest.fixture(params=["claude-code", "nexus"])
def short(request):
    if request.param == "claude-code":
        return cc.short_title
    return _nexus()._short_title


VERSCHACHTELT = """---
title: Alte Notiz
tags: [x]
created: 2026-01-01
---
## Lieferung vom Montag

- [14 Oct][fact] Der Lieferant liefert am Montag die RFID-Karten nach Regensburg.
- https://example.com/sehr/langer/link/der/weg/muss
```
def kaputt():
    pass
```
"""


def test_strips_frontmatter_markdown_urls_and_code(short):
    titel = short({"content": VERSCHACHTELT})
    assert not titel.startswith("---")
    assert "tags:" not in titel and "title:" not in titel
    assert "https://" not in titel
    assert "def kaputt" not in titel
    assert titel.startswith("Lieferung vom Montag"), titel
    assert "[14 Oct][fact]" not in titel, titel


def test_never_longer_than_the_limit(short):
    lang = "Der Lieferant liefert am Montag die RFID-Karten nach Regensburg und " \
           "bestaetigt danach noch den Termin fuer die naechste Woche."
    titel = short({"content": lang})
    assert 0 < len(titel) <= LIMIT, (len(titel), titel)


def test_cuts_at_a_word_boundary(short):
    text = "wort " * 40
    titel = short({"content": text})
    assert len(titel) <= LIMIT
    assert not titel.endswith("wor"), titel
    assert text.startswith(titel), titel
    assert titel.split()[-1] == "wort"


def test_exactly_at_the_limit_is_kept(short):
    text = ("a" * 76) + " bcde"          # 81 Zeichen
    titel = short({"content": text})
    assert len(titel) <= LIMIT


def test_short_text_is_unchanged(short):
    assert short({"content": "Kurzer Satz."}) == "Kurzer Satz."


def test_empty_and_missing_fields(short):
    assert short({}) == ""
    assert short(None) == ""
    assert short({"text": "  "}) == ""


def test_text_field_is_used_when_content_is_missing(short):
    assert short({"text": "Nur im text-Feld."}) == "Nur im text-Feld."


def test_numbers_and_objects_do_not_crash(short):
    assert short({"content": 42}) == "42"
    assert isinstance(short({"content": {"a": 1}}), str)


def test_one_long_word_is_cut_at_the_hard_limit(short):
    """Ausnahme, bewusst: ohne Leerzeichen gibt es keine Wortgrenze."""
    titel = short({"content": "Donaudampfschifffahrtsgesellschaftskapitaenswitwe" * 3})
    assert len(titel) == LIMIT


def test_both_implementations_agree():
    beispiele = [VERSCHACHTELT, "wort " * 40, "Kurzer Satz.", "", "x" * 200]
    for text in beispiele:
        links = cc.short_title({"content": text})
        rechts = _nexus()._short_title({"content": text})
        assert links == rechts, (text[:40], links, rechts)
