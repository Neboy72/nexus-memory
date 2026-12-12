"""Beleg-Betraege aus dem OCR-Text ziehen (deterministisch, ohne Modell).

Zweck: Belege (source=paperless) sollen nach Betrag filterbar und
summierbar sein. Die Extraktion laeuft auf dem gespeicherten Text und
schreibt nur Payload-Felder in den vorhandenen Punkt: kein neues Embedding,
keine neue Sammlung, kein Modellaufruf.

Felder, die ``enrich_payload`` setzt:
  amount            float, Gesamtbetrag des Belegs (oder None)
  amount_currency   "EUR" | "" (nur erkannte Waehrung)
  amount_label      Stichwort, das den Gesamtbetrag markiert
  amount_conf       "label" | "currency" | "max" | ""
  amounts_extract_v Version der Extraktion (fuer Nachlauf)

Vorgehen in drei Stufen:
  1. Zeile mit Gesamt-Stichwort (Rechnungsbetrag, Gesamtbetrag, Endbetrag,
     Zahlbetrag, zu zahlen ...): Betrag auf dieser Zeile, die letzte solche
     Zeile gewinnt (Summen stehen unten). Bei mehreren Betraegen auf der
     Zeile gewinnt der groesste.
  2. Sonst Zeile mit schwachem Stichwort (Gesamt, Summe, Betrag, Brutto,
     Netto): groesster Betrag.
  3. Sonst groesster Betrag mit Waehrungszeichen, hoechstens 1 Mio.

Nie ein Betrag aus einer Deckungs-, Einlagensicherungs- oder Limitzeile.
"""
from __future__ import annotations

import re
from typing import Any

VERSION = 2

# Starke Marker: die Zeile nennt den zu zahlenden Gesamtbetrag.
STRONG_LABELS = (
    "rechnungsbetrag", "gesamtbetrag", "endbetrag", "endsumme",
    "gesamtsumme", "rechnungssumme", "zahlbetrag", "zu zahlen",
    "zu überweisen", "zu ueberweisen", "zahlbar", "gesamtpreis",
    "gesamtkosten", "auszahlungsbetrag", "nettolohn", "bruttolohn",
    "gesamtbrutto", "kaufpreis", "auftragswert", "rechnungstotal",
    "totalbetrag",
)
# Schwache Marker: Betrag ja, Gesamtbetrag nicht sicher.
WEAK_LABELS = (
    "gesamt", "summe", "total", "brutto", "netto", "betrag",
)
# Zeilen, deren Zahl kein Belegbetrag ist (Deckung, Limit).
BLOCK_WORDS = (
    "einlagensicherung", "deckungssumme", "versicherungssumme",
    "kreditlinie", "obergrenze", "hoechstbetrag", "höchstbetrag",
    "bis zu", "maximal",
)
# Zeilen mit diesen Woertern sind keine Rechnungszeilen.
SKIP_LINE_WORDS = (
    "mwst", "ust", "umsatzsteuer", "mehrwertsteuer", "steuersatz",
    "rabatt", "skonto", "anzahlung", "restbetrag", "gutschrift",
    "pfand", "zuzahlung", "differenz", "vorschuss", "prozent", "%",
)

_CUR = r"(?:€|EUR|Euro)"
_NUM = (r"\d{1,3}(?:[.\u00a0\u202f ]\d{3})+(?:[.,]\d{1,2})?"
        r"|\d+,\d{1,2}|\d+\.\d{1,2}|\d+")
AMOUNT_RE = re.compile(
    rf"(?P<pre>{_CUR}\s*)?(?<![\w,.])(?P<num>{_NUM})(?![\w,])\s*(?P<post>{_CUR})?",
    re.IGNORECASE,
)
# "22,-" ist eine gueltige Schreibweise fuer 22,00.
DASH_AMOUNT_RE = re.compile(r"(?<![\w,.])(\d{1,3}(?:[.\u00a0\u202f ]\d{3})*),-")
DATE_MASK_RE = re.compile(r"\b\d{1,2}\.\d{1,2}\.(?:\d{2,4})\b")
QUANTITY_RE = re.compile(
    r"(?<![\d,.])(?P<num>\d{1,3}(?:[.\u00a0\u202f ]\d{3})*(?:,\d+)?|\d+(?:,\d+)?)\s*"
    r"(?P<unit>Liter|Ltr\.?|l\b|kWh|KWh|kwh|m³|m3|kg|KG|MWh|GJ)",
    re.IGNORECASE,
)
UNIT_NORMAL = {
    "liter": "l", "ltr": "l", "ltr.": "l", "l": "l",
    "kwh": "kWh", "mwh": "MWh", "m³": "m3", "m3": "m3",
    "kg": "kg", "gj": "GJ",
}
MAX_AMOUNT = 1_000_000.0


def _to_float(raw: str) -> float | None:
    """Deutsche und englische Schreibweise auseinanderhalten.

    "1.234,56" -> 1234.56   "449.99" -> 449.99   "1.234" -> 1234
    "1.964.25" -> 1964.25  "22" -> 22.0          "0.13" -> 0.13
    """
    s = raw.replace("\u00a0", "").replace("\u202f", "").replace(" ", "")
    if not s:
        return None
    last_sep = -1
    for sep in (",", "."):
        last_sep = max(last_sep, s.rfind(sep))
    has_comma = "," in s
    has_dot = "." in s
    if last_sep >= 0:
        tail = s[last_sep + 1:]
        decimal_sep = s[last_sep] if len(tail) in (1, 2) else ""
        if decimal_sep == "," or (decimal_sep == "." and not has_comma):
            head = s[:last_sep].replace(".", "").replace(",", "")
            s = f"{head}.{tail}"
        else:
            s = s.replace(".", "").replace(",", "")
    try:
        value = float(s)
    except ValueError:
        return None
    return value if value > 0 else None


def _amounts_in_line(line: str, allow_plain: bool = False) -> list[dict[str, Any]]:
    # Datumsangaben (05.02.2021) sind keine Betraege: vor dem Suchen
    # ausblenden, sonst wird "02.02.2026" zu 2,02 EUR.
    masked = DATE_MASK_RE.sub(lambda m: " " * len(m.group(0)), line)
    found: list[dict[str, Any]] = []
    for m in AMOUNT_RE.finditer(masked):
        num = m.group("num")
        value = _to_float(num)
        if value is None:
            continue
        before = line[max(0, m.start() - 1):m.start()]
        after = line[m.end():m.end() + 1]
        # "1x4" oder "x4" ist eine Gebuehrenziffer, kein Betrag.
        if before.lower() == "x" or after.lower() == "x":
            continue
        has_currency = bool(m.group("pre") or m.group("post"))
        # "innerhalb 10 Tagen" ist eine Frist, kein Betrag.
        if re.match(r"\s*(tag|tage|tagen|woche|wochen|monat|monate|monaten|"
                    r"jahr|jahre|jahren|%)", masked[m.end():m.end() + 16], re.I):
            continue
        has_decimal = "," in num or ("." in num and re.search(r"\.\d{1,2}$", num))
        has_thousand = any(c in num for c in "\u00a0\u202f ") or bool(
            re.search(r"\d\.\d{3}(?!\d)", num))
        if not (has_currency or has_decimal or has_thousand or allow_plain):
            continue
        # "Rechnungsbetrag 196423" ist fast immer eine OCR-Zahl ohne
        # Trennzeichen (richtig: 1.964,23). Fuenfstellige Ganzzahlen ohne
        # Waehrung sind kein Belegbetrag.
        if not (has_currency or has_decimal or has_thousand) and value > 9999:
            continue
        found.append({"value": value, "currency": "EUR" if has_currency else "",
                      "has_decimal": has_decimal})
    for m in DASH_AMOUNT_RE.finditer(masked):
        value = _to_float(m.group(1))
        if value:
            found.append({"value": value, "currency": "EUR", "has_decimal": True})
    return found


def extract_money(text: str) -> dict[str, Any]:
    """Gesamtbetrag eines Belegs, in drei Stufen (siehe Modul-Docstring)."""
    if not text:
        return {}
    strong: list[dict[str, Any]] = []
    strong_split: list[dict[str, Any]] = []
    weak: list[dict[str, Any]] = []
    currency: list[dict[str, Any]] = []
    lines = [ln.strip() for ln in text.splitlines()]

    def _label_hits(low: str) -> tuple[str, str]:
        strong_hit = next((w for w in STRONG_LABELS if w in low), "")
        weak_hit = next((w for w in WEAK_LABELS if w in low), "")
        # "Noch zu zahlen" ist ein offener Restbetrag, nicht der Belegwert.
        if "noch zu zahlen" in low:
            strong_hit, weak_hit = "", strong_hit or "zu zahlen"
        return strong_hit, weak_hit

    for idx, line in enumerate(lines):
        if not line or len(line) > 400:
            continue
        low = line.lower()
        strong_hit, weak_hit = _label_hits(low)
        blocked = any(w in low for w in BLOCK_WORDS)
        amounts = [] if blocked else _amounts_in_line(
            line, bool(strong_hit or weak_hit))
        amounts = [a for a in amounts if a["value"] <= MAX_AMOUNT]
        # Steuer-, Prozent- und Rabattzeilen tragen keinen Gesamtbetrag.
        if any(w in low for w in SKIP_LINE_WORDS) and not strong_hit:
            continue
        if amounts:
            record = dict(max(amounts, key=lambda a: a["value"]), line=line)
            # Ein langer Fliesstext-Satz mit starkem Stichwort (AGB, Bank-
            # hinweis) ist keine Summenzeile, ausser der Betrag traegt eine
            # Waehrung direkt daneben.
            if strong_hit and len(line) > 90 and not any(
                    a["currency"] for a in amounts):
                continue
            if strong_hit:
                record["label"] = strong_hit
                strong.append(record)
            elif weak_hit:
                record["label"] = weak_hit
                weak.append(record)
            elif record["currency"]:
                record["label"] = ""
                currency.append(record)
            continue
        # Markdown-Tabellen setzen den Wert in die naechste Zeile. Nur eine
        # kurze Zeile mit genau einem Betrag zaehlt, sonst greift die Suche
        # eine fremde Zahl aus dem Fliesstext.
        if strong_hit and not blocked:
            nxt = next((ln for ln in lines[idx + 1:idx + 4] if ln), "")
            if nxt and 0 < len(nxt) <= 90:
                found = [a for a in _amounts_in_line(nxt, True)
                         if a["value"] <= MAX_AMOUNT]
                if len(found) == 1:
                    record = dict(found[0], line=line, label=strong_hit)
                    strong_split.append(record)

    def pick(group: list[dict[str, Any]], conf: str) -> dict[str, Any]:
        # Die letzte Stichwort-Zeile gewinnt: Summen stehen unten, und eine
        # spaetere Zeile nennt den Schlussbetrag, nicht eine Teilzeile.
        top = group[-1]
        return {
            "amount": round(top["value"], 2),
            "amount_currency": top["currency"],
            "amount_label": top.get("label", ""),
            "amount_conf": conf,
        }

    if strong:
        return pick(strong, "label")
    if strong_split:
        return pick(strong_split, "label")
    if weak:
        return pick(weak, "label")
    if currency:
        return pick(currency, "currency")
    return {}


def extract_quantity(text: str, title: str = "") -> dict[str, Any]:
    """Menge (Liter, kWh, m³) aus der Belegzeile ziehen.

    Zwei Wege, beide mit Gegenrechnung:
      * Tabellenzeile mit Einheitsspalte ("... | % | 2001 | 64,55 (*0,01) | 1.291,65"):
        Menge mal Preis muss den Zeilenbetrag ergeben.
      * Zahl direkt neben "Liter", "kWh", "m³"; Tankgroessen und Preise
        ("EUR/Liter", "5800l Tank") zaehlen nicht.
    Ohne Gegenrechnung bleibt die Menge leer: lieber nichts als geraten.
    """
    if not text:
        return {}
    hay = f"{title} {text}"
    unit_hint = "l" if re.search(r"heiz(ö|oe)l|leichtes (heiz)?öl|diesel", hay, re.I) else ""

    # 1) Tabellenzeile: Prozentzelle, Menge, Preis, Zeilenbetrag.
    row = re.search(
        r"%\s*\|?\s*(?P<qty>\d{3,5})(?:\s*\|?\s*\d{1,2}\s*%)?\s*\|?\s*"
        r"(?P<price>\d{1,4},\d{1,2})\s*(?:\s*\(?\\?\*?0,01\\?\)?)?\s*\|?\s*"
        r"(?P<total>\d{1,3}(?:[.\u00a0\u202f ]\d{3})*,\d{2})",
        text)
    if row:
        qty = float(row.group("qty"))
        price = _to_float(row.group("price"))
        total = _to_float(row.group("total"))
        if price and total:
            # Der Preis steht in Cent (Kennzeichen *0,01).
            for factor in (1.0, 0.01):
                if abs(qty * price * factor - total) <= max(1.0, total * 0.02):
                    return {"quantity": qty,
                            "quantity_unit": unit_hint or "l",
                            "quantity_conf": "row"}

    # 2) Zahl mit Einheit daneben, Verbrauchswort in der Naehe.
    best: dict[str, Any] | None = None
    for m in QUANTITY_RE.finditer(text):
        value = _to_float(m.group("num"))
        unit = UNIT_NORMAL.get(m.group("unit").strip().lower(), m.group("unit").strip())
        if value is None or value <= 0 or value > 1_000_000:
            continue
        window = text[max(0, m.start() - 70):m.end() + 30].lower()
        if re.search(r"tank|behälter|behaelter|fassungs|EUR\s*/\s*(l|liter)|€\s*/\s*(l|liter)",
                     window):
            continue
        if not re.search(r"verbrauch|menge|lieferung|heizöl|heizoel|öl\b|oel\b|"
                         r"abgelesen|getankt|zähler|zaehler|jahresverbrauch", window):
            continue
        if best is None or value > best["quantity"]:
            best = {"quantity": round(value, 3), "quantity_unit": unit,
                    "quantity_conf": "unit"}
    if best:
        return best
    return {}


def enrich_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Nur die Felder, die sich fuer einen Beleg berechnen lassen."""
    if str(payload.get("source") or "").lower() != "paperless":
        return {}
    text = str(payload.get("content") or payload.get("text") or "")
    if not text:
        return {}
    update: dict[str, Any] = {"amounts_extract_v": VERSION}
    update.update(extract_money(text))
    update.update(extract_quantity(text, str(payload.get("title") or "")))
    return update
