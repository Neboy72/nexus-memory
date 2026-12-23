"""Geheimnis-Pruefung fuer Texte vor dem Einbetten und Speichern.

Eigenstaendig und nur mit der Standardbibliothek gebaut: keine neue
Abhaengigkeit, keine Muster aus fremden Bibliotheken. ``redact_secrets``
bekommt einen Text und liefert ``(bereinigter Text, Warnungsliste)``.

Ersetzt werden typische Schluessel und Zugangsdaten durch Marken der Form
``[REDACTED:<typ>]``. Die Warnungen nennen nur Typ und Anzahl, nie den
geheimen Wert und nie einen Ausschnitt davon. Die Funktion ist idempotent:
ein zweiter Lauf aendert den Text nicht und liefert keine neuen Warnungen.

Bewusst NICHT erkannt werden reine Hex-Strings, UUIDs, Git-Hashes oder
Telefonnummern ohne Kontext. Diese Regeln greifen nur bei bekannten
Schluesselformaten, Auth-Kontext oder einer Schluessel/Wert-Zuordnung.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

_MARKER_TEMPLATE = "[REDACTED:{kind}]"


def _marker(kind: str) -> str:
    return _MARKER_TEMPLATE.format(kind=kind)


# ── Einzelne Muster ───────────────────────────────────────────────────

# Mehrzeilige PEM-Privatschluessel. Ein abgeschnittener Block ohne END wird
# bis zum Textende geschwaerzt, damit kein Schluesselteil stehen bleibt.
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|[\s\S]*\Z)"
)

_AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}\b")

_GITHUB_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,})\b"
)

_SLACK_RE = re.compile(
    r"\b(?:xox[a-z]-[A-Za-z0-9-]{6,}|xapp-[A-Za-z0-9-]{6,})\b"
)

_OPENAI_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b")

_TELEGRAM_RE = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")

_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"
)

# Authorization-Header: ganzer Wert bis Zeilenende, egal welches Verfahren.
_AUTH_HEADER_RE = re.compile(
    r"\b((?:proxy-)?authorization[ \t]*:[ \t]*)"
    r"(?!\s*\[REDACTED:)([^\r\n]+)",
    re.IGNORECASE,
)

# Nackte Bearer-/Basic-Zeilen ausserhalb eines Authorization-Headers.
_BEARER_RE = re.compile(
    r"\b(bearer[ \t]+)([A-Za-z0-9._~+/=-]{4,})",
    re.IGNORECASE,
)
_BASIC_RE = re.compile(
    r"\b(basic[ \t]+)([A-Za-z0-9+/=]{4,})",
    re.IGNORECASE,
)

# Schluessel/Wert-Zuordnung. Wert darf in Anfuehrungszeichen stehen; ohne
# Anfuehrungszeichen endet er an Leerraum. Mindestens 16 Zeichen, damit
# kurze harmlose Angaben nicht anschlagen. Ein bereits gesetzter Marker wird
# nie erneut als Wert erkannt (Idempotenz).
_VALUE_PATTERN = (
    r"(?:"
    r"(?P<q>[\"'])(?P<val_q>(?!\[REDACTED:)[^\"'\r\n]{16,}?)(?P=q)"
    r"|"
    r"(?P<val_u>(?!\[REDACTED:)[^\s\"'`]{16,})"
    r")"
)

_AWS_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<kq>[\"']?)"
    r"(?P<key>aws[_-]?secret(?:[_-]?access)?[_-]?key|aws[_-]?secret)"
    r"(?![A-Za-z0-9])"
    r"(?P=kq)"
    r"(?P<sep>\s*(?:=|:)\s*)"
    + _VALUE_PATTERN,
    re.IGNORECASE,
)

_GENERIC_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<kq>[\"']?)"
    r"(?P<key>(?:[A-Za-z0-9]+[_-])*"
    r"(?:api[_-]?key|secret|token|password|passwort)"
    r"(?:[_-][A-Za-z0-9]+)*)"
    r"(?![A-Za-z0-9])"
    r"(?P=kq)"
    r"(?P<sep>\s*(?:=|:)\s*)"
    + _VALUE_PATTERN,
    re.IGNORECASE,
)


# ── Hilfen ────────────────────────────────────────────────────────────


def _count_warning(counts: Dict[str, int], kind: str) -> None:
    counts[kind] = counts.get(kind, 0) + 1


def _redact_whole(pattern: re.Pattern, kind: str, text: str,
                  counts: Dict[str, int]) -> str:
    def repl(match: re.Match) -> str:
        _count_warning(counts, kind)
        return _marker(kind)

    return pattern.sub(repl, text)


def _redact_assignment(match: re.Match, kind: str,
                       counts: Dict[str, int]) -> str:
    # Ein Marker als Wert ist bereits bereinigt: unveraendert lassen und
    # keine neue Warnung erzeugen.
    quote = match.group("q") or ""
    value = match.group("val_q")
    if value is None:
        value = match.group("val_u")
    if value is None or value.startswith("[REDACTED:"):
        return match.group(0)
    _count_warning(counts, kind)
    return (
        match.group("kq")
        + match.group("key")
        + match.group("kq")
        + match.group("sep")
        + quote
        + _marker(kind)
        + quote
    )


def _redact_authorization(match: re.Match, counts: Dict[str, int]) -> str:
    value = match.group(2)
    if value.lstrip().startswith("[REDACTED:"):
        return match.group(0)
    _count_warning(counts, "authorization")
    return match.group(1) + _marker("authorization")


def _looks_like_credential(token: str) -> bool:
    """Unterscheidet ein Token von einem gewoehnlichen Wort der Prosa."""
    if len(token) < 4 or token.startswith("[REDACTED:"):
        return False
    if any(ch.isdigit() for ch in token):
        return True
    if any(ch in ".+=/_~-" for ch in token):
        return True
    uppers = sum(1 for ch in token if ch.isupper())
    lowers = sum(1 for ch in token if ch.islower())
    return uppers >= 2 and lowers >= 2


def _redact_auth_scheme(match: re.Match, kind: str,
                        counts: Dict[str, int]) -> str:
    token = match.group(2)
    if not _looks_like_credential(token):
        return match.group(0)
    _count_warning(counts, kind)
    return match.group(1) + _marker(kind)


# ── Oeffentliche Funktion ─────────────────────────────────────────────


def redact_secrets(text: Any) -> Tuple[str, List[str]]:
    """Ersetzt bekannte Geheimnisse im Text und meldet nur Typ und Anzahl.

    Rueckgabe: ``(bereinigter_text, warnungen)``. Eine leere Warnungsliste
    heisst: nichts gefunden oder der Text war bereits bereinigt.
    """
    if text is None:
        return "", []
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text, []

    counts: Dict[str, int] = {}

    # Reihenfolge: zusammenhaengende Bloecke und Header zuerst, danach
    # spezifische Token-Formate, zuletzt die generische Zuordnung.
    text = _redact_whole(_PEM_RE, "pem_private_key", text, counts)
    text = _AUTH_HEADER_RE.sub(
        lambda m: _redact_authorization(m, counts), text)
    text = _BEARER_RE.sub(
        lambda m: _redact_auth_scheme(m, "bearer_token", counts), text)
    text = _BASIC_RE.sub(
        lambda m: _redact_auth_scheme(m, "basic_auth", counts), text)

    text = _redact_whole(_AWS_ACCESS_KEY_RE, "aws_access_key", text, counts)
    text = _AWS_SECRET_RE.sub(
        lambda m: _redact_assignment(m, "aws_secret", counts), text)
    text = _redact_whole(_GITHUB_RE, "github_token", text, counts)
    text = _redact_whole(_SLACK_RE, "slack_token", text, counts)
    text = _redact_whole(_OPENAI_RE, "openai_key", text, counts)
    text = _redact_whole(_TELEGRAM_RE, "telegram_bot_token", text, counts)
    text = _redact_whole(_JWT_RE, "jwt", text, counts)
    text = _GENERIC_RE.sub(
        lambda m: _redact_assignment(m, "generic_secret", counts), text)

    warnings = [
        f"redacted {kind} ({count})" for kind, count in counts.items()
    ]
    return text, warnings
