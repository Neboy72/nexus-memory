#!/usr/bin/env python3
"""Zwei Arme, eine Frage: bringen MEHR Kandidaten etwas, wenn jeder nur kurz ist?

Arm A (heute): die besten 3 Kandidaten als Volltext, je 400 Zeichen.
Arm B (neu):   die besten 15 Kandidaten als Kurztext, je hoechstens 80 Zeichen.

Beide Arme bekommen dieselbe Frage und eine nummerierte Liste; das Modell
antwortet mit einer Nummer (oder "keine"). Gemessen wird, ob es den Eintrag
waehlt, der die Frage beantwortet.

Kandidaten kommen aus `nexus_hf_master` ueber die Vektorbahn (Modus `vektor`,
exakt, Kosinus) — dieselbe Mechanik wie der eingefrorene Stand, damit die
Mengen reproduzierbar sind. Es wird NICHTS geschrieben und nichts am Dienst
geaendert.

Aufruf:
    python3 tools/title_ab.py --out /tmp/titel-ab.json
    python3 tools/title_ab.py --out /tmp/titel-ab-2.json --gegen /tmp/titel-ab.json

Das Modell laeuft ueber die lokale Ollama-Route (OpenAI-kompatibel),
temperature 0, keine Werkzeuge.

Zum Titeldeckel, gemessen an der echten Route am 2026-11-28: Das Modell denkt
zuerst und schreibt danach. Mit `max_tokens: 40` kommt `content: ''` zurueck,
`finish_reason: "length"`, der Denktext steht in `reasoning` — der Deckel ist
beim Denken verbraucht. Mit 600 Token kommt ein sauberer Titel (gemessen 236
bis 536 Ausgabe-Token fuer 4 bis 8 Woerter). `"think": false` wirkt in diesem
Weg nicht. Deshalb: TITLE_MAX_TOKENS = 600, Frist je Aufruf, eine Wiederholung
bei leerer Antwort, danach Rueckfall auf den Kurztext — und alles gezaehlt.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from nexus_memory.safe_http import open_url as _safe_open  # noqa: E402

DEFAULT_SERVICE = os.environ.get("NEXUS_SERVICE_URL", "http://127.0.0.1:9133")
DEFAULT_QDRANT = os.environ.get("NEXUS_QDRANT_URL", "http://127.0.0.1:6333")
DEFAULT_COLLECTION = os.environ.get("NEXUS_COLLECTION_MASTER", "nexus_hf_master")
DEFAULT_GOLDSET = str(Path.home() / "DeepSeek Bot" / "work" / "goldset-flach.json")
DEFAULT_OLLAMA = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
DEFAULT_MODEL = os.environ.get("NEXUS_AB_MODEL", "deepseek-v4.1-flash:1017-cloud")
PROMPT = ("Welcher dieser Einträge beantwortet die Frage? Antworte mit der Nummer. "
          "Wenn keiner passt, antworte 'keine'.")
TITLE_PROMPT = ("Aus dem folgenden Eintrag einen Titel von 3 bis 8 Wörtern, "
                "höchstens 80 Zeichen, in der Sprache des Eintrags. Erfinde keine "
                "Zahlen und keine Eigennamen.")
TITLE_SOURCE_CHARS = 600   # so viel Eintrag sieht das Modell fuer den Titel
FULL_CHARS = 400          # Arm A: so viel Volltext wie der Merkblock heute
SHORT_CHARS = 80          # Arm B: der kostenlose Kurztext
# Das Modell denkt vor dem Titel; bei zu kleinem Deckel kommt eine leere
# Antwort mit finish_reason "length" (gemessen: 40 Token -> leer, 600 -> Titel,
# 236 bis 536 Ausgabe-Token je Titel). Darunter ist der Deckel wieder zu knapp.
# Nachgemessen am 2026-11-28 an der echten Route: mit 600 kamen 16 von 39
# Aufrufen leer zurueck; die Nachmessung mit 2000 zeigt fuer genau diese
# Eintraege 436 bis 888 Ausgabe-Token, alle mit finish_reason "stop". Der
# Deckel kostet nur, wenn er gerissen wird — deshalb 2000 statt 600.
TITLE_MAX_TOKENS = 2000
# Frist je Modellaufruf. urllib.timeout allein reicht nicht: ein offener, aber
# stummer Socket blockierte den Lauf 20 Minuten bei 1,4 s Rechenzeit.
CALL_TIMEOUT_S = 90.0
TITLE_VERSUCHE = 2        # leer/Zeitueberschreitung -> genau eine Wiederholung
# Die vier Arme: (Name, Kandidatenzahl, Darstellung). A und B sind der
# Ausgangsvergleich, C trennt "mehr Kandidaten" von "kuerzere Texte", D ist die
# Gegenprobe zu A.
ARME = (
    ("A", 3, "voll"),
    ("B", 15, "kurz"),
    ("C", 15, "voll"),
    ("D", 3, "kurz"),
    ("E", 15, "ki"),
)
ALLE_ARME = tuple(name for name, _n, _d in ARME)
ARM_A_N = 3
ARM_B_N = 15


def _post(url: str, body: dict, headers: dict | None = None, timeout: float = 60.0):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", **(headers or {})})
    with _safe_open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _get(url: str, timeout: float = 60.0):
    with _safe_open(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class Zeitueberschreitung(Exception):
    """Der Aufruf hat die Frist gerissen und wird nicht mehr abgewartet."""


def _post_frist(url: str, body: dict, headers: dict | None = None,
                frist: float = CALL_TIMEOUT_S):
    """POST mit harter Frist: der Aufruf laeuft in einem Daemon-Faden.

    `timeout=` in urllib wirkt nur auf einzelne Socket-Operationen; haengt die
    Verbindung vor dem ersten Byte, kommt der Aufruf nie zurueck. Der Faden wird
    nach `frist` Sekunden verlassen, sein Ergebnis verworfen und die Messung
    laeuft weiter.
    """
    ergebnis: dict = {}

    def _lauf():
        try:
            ergebnis["wert"] = _post(url, body, headers, timeout=frist)
        except BaseException as exc:          # auch TimeoutError des Sockets
            ergebnis["fehler"] = exc

    faden = threading.Thread(target=_lauf, daemon=True, name="nexus-ab-call")
    faden.start()
    faden.join(frist)
    if faden.is_alive():
        raise Zeitueberschreitung("keine Antwort nach %.0f s" % frist)
    if "fehler" in ergebnis:
        raise ergebnis["fehler"]
    return ergebnis["wert"]


def agent_key() -> str:
    explicit = os.environ.get("NEXUS_AGENT_KEY", "").strip()
    if explicit:
        return explicit
    name = os.environ.get("NEXUS_AGENT_HARNESS") or "ds-bot"
    data_dir = Path(os.environ.get("NEXUS_DATA_DIR") or os.path.expanduser("~/.nexus-memory"))
    try:
        return (data_dir / "agent_keys" / ("%s.key" % name)).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def embed(service: str, key: str, text: str) -> list:
    answer = _post(service.rstrip("/") + "/embed",
                   {"text": text, "is_query": True},
                   {"x-nexus-service-key": key}, timeout=120)
    return answer["embedding"]


def vector_name(qdrant: str, collection: str) -> str | None:
    info = _get("%s/collections/%s" % (qdrant.rstrip("/"), collection))
    vectors = (((info.get("result") or {}).get("config") or {})
               .get("params", {}).get("vectors") or {})
    named = [n for n, cfg in vectors.items() if isinstance(cfg, dict) and "size" in cfg]
    return named[0] if len(named) == 1 else None


def search(qdrant: str, collection: str, vector: list, limit: int,
           using: str | None) -> list:
    body = {"query": vector, "limit": limit, "with_payload": True,
            "params": {"exact": True}}
    if using:
        body["using"] = using
    answer = _post("%s/collections/%s/points/query" % (qdrant.rstrip("/"), collection),
                   body, timeout=180)
    return answer["result"]["points"]


def ask_model(ollama: str, model: str, question: str, kandidaten: list,
              zaehler: dict | None = None) -> str:
    """Eine Anfrage, temperature 0, keine Werkzeuge. Antwort als Rohtext."""
    liste = "\n".join("%d. %s" % (i, text) for i, (_pid, text) in enumerate(kandidaten, 1))
    user = "Frage: %s\n\n%s\n\n%s" % (question, liste, PROMPT)
    try:
        answer = _post_frist(
            ollama.rstrip("/") + "/v1/chat/completions",
            {"model": model, "temperature": 0, "stream": False,
             "messages": [{"role": "user", "content": user}]},
            frist=CALL_TIMEOUT_S)
    except Zeitueberschreitung:
        if zaehler is not None:
            zaehler["antwort_frist"] = zaehler.get("antwort_frist", 0) + 1
        return ""
    except (urllib.error.URLError, OSError, ValueError):
        if zaehler is not None:
            zaehler["antwort_fehler"] = zaehler.get("antwort_fehler", 0) + 1
        return ""
    if zaehler is not None:
        zaehler["antwort_ausgabe_token"] = (
            zaehler.get("antwort_ausgabe_token", 0)
            + int(((answer.get("usage") or {}).get("completion_tokens") or 0)))
    try:
        return str(answer["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        return ""


def parse_choice(answer: str, anzahl: int):
    """Nummer oder 'keine' aus der Antwort lesen."""
    text = (answer or "").strip().lower()
    if not text:
        return None, False
    if "keine" in text:
        return None, True
    ziffern = ""
    for char in text:
        if char.isdigit():
            ziffern += char
        elif ziffern:
            break
    if not ziffern:
        return None, False
    nummer = int(ziffern)
    if 1 <= nummer <= anzahl:
        return nummer, False
    return None, False


def _title_gueltig(titel: str, quelle: str):
    """(ok, grund): 3-8 Woerter, <=80 Zeichen, keine erfundenen Zahlen/Namen.

    28.11.2026 korrigiert: die alte Fassung hielt JEDES grossgeschriebene Wort
    fuer einen Eigennamen — im Deutschen ist jedes Nomen gross, deshalb fielen
    194 von 690 Titeln ("HTTP 409 Conflict" -> "Konflikt", "gemergt" ->
    "Mergen") zu Unrecht durch. Drei Regeln statt einer:

    1. Zahl: jede Zahl im Titel muss im Quelltext vorkommen (hart).
    2. Eigenname: ein Wort ist nur dann einer, wenn es im Quelltext genau so
       grossgeschrieben steht; steht es dort klein, ist es ein normales Nomen
       (Deutsch) und kein Verdacht.
    3. Erfindung: Woerter, die im Quelltext gar nicht vorkommen (auch nicht als
       Wortbestandteil), zaehlen als Verdacht — verworfen wird erst ab mehr als
       zwei solchen Woertern.
    """
    text = " ".join((titel or "").split())
    if not text:
        return False, "leer"
    if len(text) > SHORT_CHARS:
        return False, "zu lang"
    woerter = [w for w in text.split() if w]
    if not 3 <= len(woerter) <= 8:
        return False, "wortzahl"
    for zahl in re.findall(r"\d+", text):
        if zahl not in quelle:
            return False, "zahl %s nicht im Text" % zahl

    klein = quelle.lower()
    erfunden = []
    for wort in woerter:
        kern = wort.strip(".,;:!?()[]\"'").lower()
        if len(kern) < 4:
            continue
        if kern in klein:
            continue                     # steht im Text
        if kern[:6] in klein:
            continue                     # Wortbestandteil im Text (Beugung)
        erfunden.append(kern)
    if len(erfunden) > 2:
        return False, "erfunden: %s" % ", ".join(erfunden[:3])
    return True, ""


def ki_titel(pid: str, quelle: str, cache: dict, ollama: str, model: str,
             zaehler: dict) -> str:
    """Titel aus dem Cache oder vom Modell — je Kennung genau einmal."""
    eintrag = cache.get(pid)
    if eintrag is not None:
        # Ein Cache-Eintrag traegt das Urteil der ALTEN Pruefung. Es wird hier
        # neu bewertet, sonst bliebe der falsche Verwerf-Grund aus der alten
        # Fassung fuer immer im Cache stehen.
        ok, grund = _title_gueltig(eintrag.get("titel") or "", quelle)
        eintrag = {**eintrag, "ok": ok, "grund": grund}
        cache[pid] = eintrag
    if eintrag is None:
        antwort = ask_title_raw(ollama, model,
                                "Eintrag:\n%s\n\n%s" % (quelle[:TITLE_SOURCE_CHARS], TITLE_PROMPT),
                                zaehler)
        titel = " ".join((antwort or "").strip().split('"')[0].splitlines()[0].split()).strip() \
            if (antwort or "").strip() else ""
        ok, grund = _title_gueltig(titel, quelle)
        eintrag = {"titel": titel, "ok": ok, "grund": grund}
        cache[pid] = eintrag
        zaehler["erzeugt"] += 1
    else:
        zaehler["aus_cache"] += 1
    if eintrag.get("ok"):
        zaehler["bestanden"] += 1
    else:
        zaehler["verworfen"] += 1
    return eintrag["titel"] if eintrag.get("ok") else ""


def ask_title_raw(ollama: str, model: str, user: str, zaehler: dict,
                  max_tokens: int = TITLE_MAX_TOKENS) -> str:
    """Titelanfrage mit Deckel, Frist und genau einer Wiederholung.

    Leer (oder nur Whitespace) heisst: der Deckel ist beim Denken verbraucht.
    Dann einmal wiederholen; bleibt es leer, gibt der Aufrufer den Kurztext
    zurueck und `rueckfall` zaehlt es.
    """
    for versuch in range(1, TITLE_VERSUCHE + 1):
        zaehler["aufrufe"] += 1
        try:
            antwort = _post_frist(
                ollama.rstrip("/") + "/v1/chat/completions",
                {"model": model, "temperature": 0, "stream": False,
                 "max_tokens": max_tokens,
                 "messages": [{"role": "user", "content": user}]},
                frist=CALL_TIMEOUT_S)
        except Zeitueberschreitung:
            zaehler["frist"] += 1
            continue
        except (urllib.error.URLError, OSError, ValueError) as exc:
            zaehler["fehler"] += 1
            print("WARNUNG: Titelaufruf fehlgeschlagen (%s)" % exc, file=sys.stderr)
            continue
        zaehler["ausgabe_token"] += int(
            ((antwort.get("usage") or {}).get("completion_tokens") or 0))
        try:
            text = str(antwort["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError):
            text = ""
        if text.strip():
            return text
        zaehler["leer"] += 1
        if versuch < TITLE_VERSUCHE:
            print("  leerer Titel (finish_reason=%s), eine Wiederholung"
                  % (((antwort.get("choices") or [{}])[0] or {}).get("finish_reason")),
                  file=sys.stderr)
    return ""


def shuffle_candidates(kandidaten: list, seed_material: str) -> list:
    """Deterministisch mischen — sonst wird der Platz-Effekt gemessen."""
    seed = int(hashlib.sha256(seed_material.encode()).hexdigest()[:16], 16)
    gemischt = list(kandidaten)
    random.Random(seed).shuffle(gemischt)
    return gemischt


def build_arm(punkte: list, anzahl: int, darstellung: str,
              titel_cache: dict | None = None, ollama: str = "", model: str = "",
              zaehler: dict | None = None) -> list:
    """Die ersten `anzahl` Kandidaten — Volltext, Kurztext oder KI-Titel.

    KI-Titel fallen auf den Kurztext zurueck, wenn der Titel die Pruefung
    (3-8 Woerter, <=80 Zeichen, keine erfundenen Zahlen/Namen) nicht besteht.
    """
    from plugins.memory.nexus import _point_text, _short_title

    out = []
    for punkt in punkte[:anzahl]:
        payload = punkt.get("payload") or {}
        if darstellung == "kurz":
            text = _short_title(payload)
        elif darstellung == "ki":
            quelle = _point_text(payload)
            text = ""
            if titel_cache is not None and quelle:
                text = ki_titel(str(punkt.get("id") or ""), quelle, titel_cache,
                                ollama, model, zaehler if zaehler is not None else {})
            if not text:
                text = _short_title(payload)
                if zaehler is not None and quelle:
                    zaehler["rueckfall"] += 1
        else:
            text = _point_text(payload)[:FULL_CHARS]
        out.append((str(punkt.get("id") or ""), text))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Titel-A/B-Messung (3 Volltexte gegen 15 Kurztexte).")
    ap.add_argument("--questions", default=DEFAULT_GOLDSET)
    ap.add_argument("--out", required=True)
    ap.add_argument("--service", default=DEFAULT_SERVICE)
    ap.add_argument("--qdrant", default=DEFAULT_QDRANT)
    ap.add_argument("--collection", default=DEFAULT_COLLECTION)
    ap.add_argument("--ollama", default=DEFAULT_OLLAMA)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--limit", type=int, default=ARM_B_N)
    ap.add_argument("--gegen", default="", help="frueheren Lauf vergleichen")
    ap.add_argument("--arme", default=",".join(ALLE_ARME),
                    help="welche Arme (Komma), Vorgabe alle")
    ap.add_argument("--titel-cache", default=str(Path.home() / "DeepSeek Bot" / "work" /
                                                 "titel-cache.json"),
                    help="Titel je Kennung, damit derselbe Eintrag nicht mehrfach "
                         "bezahlt wird")
    args = ap.parse_args(argv)

    key = agent_key()
    if not key:
        print("FEHLER: kein Agentenschluessel (NEXUS_AGENT_KEY oder "
              "~/.nexus-memory/agent_keys/<harness>.key).", file=sys.stderr)
        return 2
    goldset = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    fragen = goldset.get("questions") if isinstance(goldset, dict) else goldset
    if not fragen:
        print("FEHLER: keine Fragen in %s." % args.questions, file=sys.stderr)
        return 2

    using = vector_name(args.qdrant, args.collection)
    gewaehlt = [a.strip().upper() for a in args.arme.split(",") if a.strip()]
    unbekannt = [a for a in gewaehlt if a not in ALLE_ARME]
    if unbekannt:
        print("FEHLER: unbekannte Arme: %s (bekannt: %s)"
              % (", ".join(unbekannt), ", ".join(ALLE_ARME)), file=sys.stderr)
        return 2
    arme = [eintrag for eintrag in ARME if eintrag[0] in gewaehlt]
    cache_pfad = Path(args.titel_cache)
    try:
        titel_cache = json.loads(cache_pfad.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        titel_cache = {}
    titel_zaehler = {"erzeugt": 0, "bestanden": 0, "verworfen": 0, "aufrufe": 0,
                     "rueckfall": 0, "aus_cache": 0, "leer": 0, "frist": 0,
                     "fehler": 0, "ausgabe_token": 0, "antwort_frist": 0,
                     "antwort_fehler": 0, "antwort_ausgabe_token": 0,
                     "cache_vorher": len(titel_cache)}

    def _cache_sichern():
        try:
            cache_pfad.parent.mkdir(parents=True, exist_ok=True)
            cache_pfad.write_text(json.dumps(titel_cache, ensure_ascii=False,
                                             indent=1, sort_keys=True),
                                  encoding="utf-8")
            return True
        except OSError as exc:
            print("WARNUNG: Titel-Cache nicht schreibbar: %s" % exc, file=sys.stderr)
            return False

    gesichert = 0
    rows = []
    for nummer, eintrag in enumerate(fragen, start=1):
        frage = eintrag["question"]
        ziel = str(eintrag.get("target") or "")
        vector = embed(args.service, key, frage)
        punkte = search(args.qdrant, args.collection, vector, max(args.limit, ARM_B_N), using)
        zeile = {"nr": eintrag.get("nr", nummer), "question": frage, "target": ziel}
        for arm, anzahl, darstellung in arme:
            kandidaten = build_arm(punkte, anzahl, darstellung, titel_cache,
                                   args.ollama, args.model, titel_zaehler)
            # Mischung nur aus der Frage abgeleitet: fuer alle Arme dieselbe
            # Regel, kein Platz-Effekt.
            gemischt = shuffle_candidates(kandidaten, "%s|%s" % (ziel or frage, frage))
            ids = [pid for pid, _t in gemischt]
            antwort = ask_model(args.ollama, args.model, frage, gemischt, titel_zaehler)
            gewaehlt, keine = parse_choice(antwort, len(gemischt))
            zeile[arm] = {
                "kandidaten": len(gemischt),
                "ziel_im_kreis": ziel in ids,
                "gewaehlt": gewaehlt,
                "gewaehlte_id": ids[gewaehlt - 1] if gewaehlt else "",
                "richtig": bool(gewaehlt) and ids[gewaehlt - 1] == ziel,
                "keine": bool(keine),
                "zeichen": sum(len(t) for _p, t in gemischt),
                "antwort": antwort.strip()[:80],
            }
        rows.append(zeile)
        # Titel sofort sichern: ein Abbruch in Frage 40 darf die Titel aus
        # Frage 1 bis 39 nicht mitnehmen.
        if titel_zaehler["erzeugt"] != gesichert:
            if _cache_sichern():
                gesichert = titel_zaehler["erzeugt"]
        print("[%d/%d] %-44s %s  titel=%d cache=%d" % (
            nummer, len(fragen), frage[:44],
            "  ".join("%s=%s" % (arm, "R" if zeile[arm]["richtig"]
                                 else ("k" if zeile[arm]["keine"] else "-"))
                      for arm, _n, _d in arme),
            titel_zaehler["erzeugt"], titel_zaehler["aus_cache"]), flush=True)

    _cache_sichern()

    bilanz = {}
    for arm, _anzahl, _darstellung in arme:
        werte = [r[arm] for r in rows]
        bilanz[arm] = {
            "fragen": len(werte),
            "richtig": sum(1 for w in werte if w["richtig"]),
            "quote": round(sum(1 for w in werte if w["richtig"]) / len(werte), 3),
            "keine": sum(1 for w in werte if w["keine"]),
            "keine_quote": round(sum(1 for w in werte if w["keine"]) / len(werte), 3),
            "ziel_im_kreis": sum(1 for w in werte if w["ziel_im_kreis"]),
            "ziel_quote": round(sum(1 for w in werte if w["ziel_im_kreis"]) / len(werte), 3),
            "mittlere_zeichen": round(sum(w["zeichen"] for w in werte) / len(werte), 1),
            "treffer_im_kreis": sum(1 for w in werte if w["ziel_im_kreis"] and w["richtig"]),
            "quote_im_kreis": round(
                sum(1 for w in werte if w["ziel_im_kreis"] and w["richtig"])
                / max(1, sum(1 for w in werte if w["ziel_im_kreis"])), 3),
        }
    dokument = {"config": {"service": args.service, "qdrant": args.qdrant,
                           "collection": args.collection, "model": args.model,
                           "prompt": PROMPT,
                           "arme": {name: {"n": n, "darstellung": d}
                                    for name, n, d in arme},
                           "titel_prompt": TITLE_PROMPT,
                           "titel_max_tokens": TITLE_MAX_TOKENS,
                           "call_timeout_s": CALL_TIMEOUT_S,
                           "chars_voll": FULL_CHARS, "chars_kurz": SHORT_CHARS,
                           "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                "bilanz": bilanz, "results": rows,
                "titel": titel_zaehler}
    Path(args.out).write_text(json.dumps(dokument, ensure_ascii=False, indent=2,
                                         sort_keys=True), encoding="utf-8")

    print("\nArm  Darstellung        richtig   keine  Ziel im Kreis  Zeichen/Frage")
    for arm, anzahl, darstellung in arme:
        b = bilanz[arm]
        print(" %s   %-2d x %-12s  %2d/%-2d     %2d     %2d/%-2d (%.2f)   %.0f"
              % (arm, anzahl, darstellung, b["richtig"], b["fragen"], b["keine"],
                 b["ziel_im_kreis"], b["fragen"], b["ziel_quote"], b["mittlere_zeichen"]))
    print("\nWenn das Ziel im Kreis ist (ehrlicher Wert, zeigt die Decke des Arms):")
    for arm, anzahl, darstellung in arme:
        b = bilanz[arm]
        print(" %s   %-2d x %-12s  %2d von %-2d  (%.0f%%)"
              % (arm, anzahl, darstellung, b["treffer_im_kreis"],
                 b["ziel_im_kreis"], 100 * b["quote_im_kreis"]))

    if any(d == "ki" for _n, _a, d in arme):
        print("\nKI-Titel (Deckel %d Token, Frist %.0f s, %d Versuche):"
              % (TITLE_MAX_TOKENS, CALL_TIMEOUT_S, TITLE_VERSUCHE))
        print("  erzeugt:            %d (Cache hatte vorher %d)"
              % (titel_zaehler["erzeugt"], titel_zaehler["cache_vorher"]))
        print("  bestanden (Zahl/Name): %d" % titel_zaehler["bestanden"])
        print("  verworfen:          %d" % titel_zaehler["verworfen"])
        print("  Rueckfall Kurztext: %d" % titel_zaehler["rueckfall"])
        print("  aus dem Cache:      %d" % titel_zaehler["aus_cache"])
        print("  Modellaufrufe:      %d (davon leer: %d, Frist gerissen: %d, Fehler: %d)"
              % (titel_zaehler["aufrufe"], titel_zaehler["leer"],
                 titel_zaehler["frist"], titel_zaehler["fehler"]))
        print("  Ausgabe-Token Titel: %d (Schnitt %.0f je Aufruf)"
              % (titel_zaehler["ausgabe_token"],
                 titel_zaehler["ausgabe_token"] / max(1, titel_zaehler["aufrufe"])))
        print("  Ausgabe-Token Antworten: %d (Frist gerissen: %d, Fehler: %d)"
              % (titel_zaehler["antwort_ausgabe_token"],
                 titel_zaehler["antwort_frist"], titel_zaehler["antwort_fehler"]))

    if args.gegen:
        alt = json.loads(Path(args.gegen).read_text(encoding="utf-8"))
        abweichungen = 0
        for neu, alt_row in zip(rows, alt.get("results") or []):
            for arm, _n, _d in arme:
                if (neu[arm]["gewaehlt"] != alt_row[arm]["gewaehlt"]
                        or neu[arm]["keine"] != alt_row[arm]["keine"]):
                    abweichungen += 1
        print("\nZweiter Lauf gegen den ersten: %d von %d Arm-Antworten abweichend."
              % (abweichungen, len(arme) * len(rows)))
        return 0 if abweichungen == 0 else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
