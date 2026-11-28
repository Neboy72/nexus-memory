"""Der Inhalt eines Punktes — eine Regel, ein Ort.

``content`` ist das fuehrende Feld der Sammlung. ``text`` bleibt lesbar, weil
628 Punkte (15.11.2026 gemessen) ihren Inhalt nur dort trugen und an jeder
Stelle durchfielen, die ausschliesslich ``content`` las. Liegen beide Felder
vor, gewinnt ``content``.

Kein Import aus ``nexus_memory``: diese Hooks werden mit dem ``python3`` des
Editors gestartet, und das Paket ist dort nicht zwingend installiert. Die
Datei hat deshalb keine Abhaengigkeiten.
"""
from __future__ import annotations

from typing import Any


def point_text(payload: Any) -> str:
    """``content``, sonst ``text``, sonst ``""`` — immer ein ``str``."""
    pl = payload if isinstance(payload, dict) else {}
    value = pl.get("content") or pl.get("text") or ""
    return value if isinstance(value, str) else str(value)

# ── Kurztext fuer Titel (28.11.2026) ────────────────────────────────────────
# Dieselbe Regel wie im Nexus-Plugin: hoechstens 80 Zeichen, an einer
# Wortgrenze, ohne Frontmatter/Code-Fences/URLs/Markdown-Zeichen. Bewusst als
# eigene Kopie: diese Datei darf nichts importieren, was im Editor fehlt.
TITLE_LIMIT = 80


def _title_source(text: str) -> str:
    import re

    value = text or ""
    value = re.sub(r"```.*?```", " ", value, flags=re.S)
    value = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", value, flags=re.S)
    value = re.sub(r"https?://\S+", " ", value)
    zeilen = []
    for line in value.splitlines():
        # Zwei Durchgaenge: "- ## [14 Oct][fact] …" hat drei Praefixe
        # uebereinander, und ein einzelner Durchgang laesst das dritte stehen.
        for _ in range(2):
            line = re.sub(r"^\s*#{1,6}\s*", "", line)
            line = re.sub(r"^\s*[-*+]\s+", "", line)
            line = re.sub(r"^\s*(\[[^\]]{0,24}\]\s*)+", "", line)
        zeilen.append(line)
    return " ".join(" ".join(zeilen).split())


def short_title(payload: Any, limit: int = TITLE_LIMIT) -> str:
    """Kurztext eines Punktes: hoechstens ``limit`` Zeichen, ganze Woerter."""
    text = _title_source(point_text(payload))
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    schnitt = text.rfind(" ", 0, limit + 1)
    if schnitt <= 0:
        return text[:limit]
    return text[:schnitt].rstrip(" ,;:-–—")
