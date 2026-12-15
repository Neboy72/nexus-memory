"""Tests fuer das gemeinsame Schreibtor (``nexus/write_gate.py``).

Jede Regel einzeln, dazu ein Durchlauf durch den echten Schreibweg des
Hermes-Plugins (``_upsert``): leerer Inhalt muss dort abgewiesen werden, ohne
dass ein Punkt in die Sammlung geht, und eine Regel ohne menschlichen Nachweis
kommt als ``fact`` an. Zum Schluss der Stichwortindex: ein nachgezogener Punkt
muss auffindbar sein, und ein Indexfehler darf das Schreiben nicht verhindern.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from nexus.write_gate import last_reason, prepare

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

_PLUGIN_PATH = REPO / "plugins" / "memory" / "nexus" / "__init__.py"
_spec = importlib.util.spec_from_file_location("nexus_plugin_under_gate_test", _PLUGIN_PATH)
assert _spec is not None
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

LANGE_QUELLE = "Eine Quelle mit ausreichend Text fuer das Schreibtor"
FAKT = "Der Verteiler liegt im Flur neben der Kellertuer"  # 47 Zeichen


# ── 1. Leerer Inhalt ─────────────────────────────────────────────────


class TestLeererInhalt:
    def test_leerer_text_wird_abgewiesen(self):
        assert prepare("") is None
        assert "empty" in last_reason()

    def test_nur_leerzeichen_werden_abgewiesen(self):
        assert prepare("   \n\t ") is None
        assert "empty" in last_reason()

    def test_none_wird_abgewiesen(self):
        assert prepare(None) is None


# ── 2. Etikett statt Fakt (Etikettenerkennung, keine Laengengrenze) ──


class TestEtikettenerkennung:
    """Nicht die Laenge entscheidet, sondern die Form: ``wort: wert`` ohne
    Satzzeichen und ohne Verb ist ein Etikett. Ein kurzer Fakt mit Zahl oder
    Kennung geht durch — die alte Laengengrenze hat echte Fakten verloren."""

    @pytest.mark.parametrize("text", [
        "Farbe: blau",
        "Kategorie: Werkzeug",
        "Standort: Keller",
        "concept: Heizoel",
        "software: Skill.md",
    ])
    def test_etikett_wird_abgewiesen(self, text):
        assert prepare(text, category="fact") is None
        assert "label" in last_reason()

    @pytest.mark.parametrize("text", [
        "Tuer-Code: 4711",
        "Blutgruppe: A+",
        "PIN: 1234",
        "Seriennummer: AB-12",
    ])
    def test_kurzer_fakt_mit_zahl_oder_kennung_geht_durch(self, text):
        prepared = prepare(text, category="fact")
        assert prepared is not None, last_reason()
        assert prepared["content"] == text

    def test_satz_mit_doppelpunkt_ist_kein_etikett(self):
        assert prepare("Status: Der Verteiler steht im Flur", category="fact") is not None

    def test_satz_ohne_doppelpunkt_ist_kein_etikett(self):
        assert prepare("Kurz", category="fact") is not None

    @pytest.mark.parametrize("kategorie", ["temp", "session", "belief", "entity"])
    def test_etikett_in_anderer_kategorie_bleibt_erlaubt(self, kategorie):
        """Etiketten sind nur bei ``fact`` ein Problem; Entities heissen so."""
        assert prepare("Farbe: blau", category=kategorie) is not None

    def test_die_grenze_haengt_nicht_an_der_umgebung(self, monkeypatch):
        """Der Schwellwert steht in der Bibliothek, nicht beim Aufrufer."""
        monkeypatch.setenv("NEXUS_WRITE_GATE_MIN_FACT_CHARS", "0")
        assert prepare("Farbe: blau", category="fact") is None


# ── 2b. Gespraechsrest, Frage, Zustandsmeldung (20.11.2026) ───────────
#
# Befund aus der Bestandsdurchsicht: 303 belegte Muell-Eintraege — 157 ein
# abgeschnittener Gespraechsrest, 99 reine Zustandsmeldungen, 25 als Regel
# gespeicherte Rohsaetze. Die Beispiele unten sind echte Eintraege aus der
# Sammlung, keine erfundenen.


class TestGespraechsrest:
    """``User:``/``Assistant:`` heisst: ein Modell hat den letzten Satz des
    Gespraechs mitgeschrieben. Bei einer Entitaet bleibt der Kopf stehen."""

    def test_fakt_mit_gespraechsrest_wird_abgewiesen(self):
        assert prepare("User: Das Problem ist das Netzteil", category="fact") is None
        assert "conversation rest" in last_reason()

    def test_assistant_rest_wird_abgewiesen(self):
        assert prepare("Assistant: Der Verteiler steht im Flur", category="fact") is None
        assert "conversation rest" in last_reason()

    def test_rollenmarke_wird_erkannt(self):
        assert prepare("[role: user] und dann ging es los", category="fact") is None

    def test_entitaet_behaelt_den_kopf_und_verliert_den_schwanz(self):
        """Der Kopf traegt das Wissen (Rolle, Pfad, Preis), der Schwanz ist
        der letzte Satz eines Gespraechs."""
        prepared = prepare(
            "concept: helper (role=Monitoring-Agent) — User: das Problem "
            "ist, wenn ich den Router mit Strom gebe, dann startet er neu",
            category="entity",
        )
        assert prepared is not None, last_reason()
        assert prepared["content"] == "concept: helper (role=Monitoring-Agent)"

    def test_entitaet_ohne_kopf_wird_abgewiesen(self):
        assert prepare("User: hallo", category="entity") is None
        assert "conversation rest" in last_reason()

    def test_sitzung_darf_ein_transkript_sein(self):
        """Bei ``session`` ist der Verlauf die Sache selbst."""
        prepared = prepare("User: was ist das?\nAssistant: der Verteiler",
                           category="session")
        assert prepared is not None, last_reason()

    def test_satz_ueber_einen_benutzer_ist_kein_rest(self):
        assert prepare("Der Benutzer:innen-Kreis trifft sich am Donnerstag",
                       category="fact") is not None

    def test_datenbank_benutzer_ist_kein_rest(self):
        """``DB-User:`` ist ein Benutzername, keine Rollenmarke.

        Gemessen 20.11.2026: zwei Paperless-Eintraege wurden abgewiesen, weil
        die erste Fassung den Bindestrich als Trenner vor ``User:`` erlaubte.
        """
        text = ("Paperless-ngx runs on ZimaOS (root@192.0.2.220) with media "
                "files at /DATA/AppData/Paperless-ngx/nebo/paperless/media/ "
                "(DB-User: paperless)")
        assert prepare(text, category="fact") is not None
        # "DB-User: paperless" allein ist ein Etikett (Regel 2), aber kein
        # Gespraechsrest — der Grund muss der Etikettengrund sein.
        assert prepare("DB-User: paperless", category="fact") is None
        assert "label" in last_reason()

    @pytest.mark.parametrize("text", [
        # OAuth-Scope, kein Rollenwechsel
        "Der Bot braucht den Scope `assistant:write` fuer Threads",
        # Beispiel fuer ein Praefix, kleingeschrieben
        "ADK nutzt `user:`, `app:`, `temp:` Prefixe fuer den Bereich",
        # Datenbankbenutzer in Klammern
        "PostgreSQL-Container broker-db-1 (User: paperless, DB: paperless)",
        # Kontozeile in einem Dokument
        "- **User:** das Konto sieht 2.416 Dokumente",
    ])
    def test_kein_falscher_rollenwechsel(self, text):
        """Sechs Fehlalarme im Altbestand am 20.11.2026 — die Regel greift
        nur am Textanfang oder hinter einem Gedankenstrich.

        Ein Etikett darf dabei weiterhin an Regel 2 scheitern; es darf nur
        nicht als Gespraechsrest gelesen werden."""
        prepare(text, category="fact")
        assert "conversation rest" not in last_reason(), last_reason()


class TestFrage:
    """Eine Frage ist kein Wissen."""

    @pytest.mark.parametrize("text", [
        "Was muss ich machen",
        "muss ich jetzt was machen oder machst du weiter",
        "Wo muss ich denn da hin, um das einzutragen?",
        "Kannst du das nochmal erklaeren",
        "Wie kann ich das zuruecksetzen?",
    ])
    def test_frage_als_fakt_wird_abgewiesen(self, text):
        assert prepare(text, category="fact") is None
        assert "question" in last_reason()

    def test_frage_als_regel_wird_abgewiesen(self):
        """Eine Regel wirkt bei jedem Turn — ein Rohsatz darf keine werden."""
        assert prepare("Okay, was muss ich jetzt machen", category="rule") is None
        assert "rule" in last_reason() or "question" in last_reason() or "fragment" in last_reason()

    def test_frage_als_praeferenz_wird_abgewiesen(self):
        assert prepare("Soll ich das wirklich so machen", category="preference") is None

    def test_regel_von_hand_muss_nicht_fragen(self):
        """Eine formulierte Regel scheitert nicht an einer Wendung mitten im
        Satz: sie kommt ohne Nachweis als ``fact`` an, aber sie faellt nicht."""
        assert prepare("Wenn etwas fehlt, soll ich nachfragen",
                       category="rule") is not None

    def test_protokoll_mit_frage_am_ende_ist_keine_frage(self):
        text = ("Der Austausch lief ruhig. Wir haben den Verteiler geprueft. "
                "Offen bleibt: passt der Platz an der Kellertuer?")
        assert prepare(text, category="session") is not None

    def test_langer_fakt_mit_frage_am_ende_geht_durch(self):
        text = ("Der Verteiler wurde am Dienstag umgeklemmt und laeuft seither "
                "ohne Unterbrechung. Wer das gemacht hat, ist nicht notiert. "
                "Soll das nachgetragen werden?")
        assert prepare(text, category="fact") is not None

    def test_sitzung_darf_eine_frage_enthalten(self):
        assert prepare("Was muss ich machen", category="session") is not None


class TestFragmente:
    """Gruss, Zustimmung und Flickwort statt einer Aussage."""

    @pytest.mark.parametrize("text", [
        "Ok",
        "Okay, ich verstehe nur Bahnhof",
        "Ja, da hast du recht, das ist Arbeitventurator.",
        "Danke, das hat geklappt",
        "Hallo zusammen",
        "Alles klar",
    ])
    def test_kurzes_fragment_wird_abgewiesen(self, text):
        assert prepare(text, category="fact") is None
        assert "fragment" in last_reason()

    def test_eine_aussage_mit_ja_am_anfang_ist_zu_lang_fuer_ein_fragment(self):
        text = ("Ja, der Verteiler steht im Flur neben der Kellertuer und ist "
                "seit dem Umbau am Dienstag wieder angeschlossen")
        assert len(text) > 80
        assert prepare(text, category="fact") is not None


class TestZustandsmeldung:
    """``laeuft noch``, ``neu gestartet``, ``fertig`` sagt, wie etwas gerade
    steht — nach dem naechsten Start ist es falsch. In ``temp`` (7 Tage) ist
    es richtig aufgehoben, als ``fact`` nie."""

    @pytest.mark.parametrize("text", [
        "app neu gestartet",
        "läuft noch",
        "fertig",
        "erledigt",
        "Der Dienst ist neu gestartet",
    ])
    def test_kurze_zustandsmeldung_wird_abgewiesen(self, text):
        assert prepare(text, category="fact") is None
        assert "status" in last_reason()

    def test_zustandsmeldung_als_entitaet_wird_abgewiesen(self):
        assert prepare("software: browser-use Daemon (status=neu gestartet)",
                       category="entity") is None
        assert "status" in last_reason()

    def test_in_temp_ist_die_meldung_erlaubt(self):
        prepared = prepare("app neu gestartet", category="temp")
        assert prepared is not None, last_reason()
        assert prepared["category"] == "temp"

    def test_langer_text_ist_keine_meldung(self):
        text = ("Der Dienst wurde neu gestartet und der Verteiler steht wieder. "
                * 8)
        assert len(text) > 140
        assert prepare(text, category="fact") is not None

    def test_wissen_ueber_einen_start_bleibt_erlaubt(self):
        """Ein Fakt ueber das Startverhalten ist Wissen, keine Meldung."""
        assert prepare("Der Dienst startet nach einem Neustart von selbst",
                       category="fact") is not None


# ── 3. Herkunft nie leer ─────────────────────────────────────────────


class TestHerkunft:
    def test_ohne_angaben_wird_die_herkunft_gebaut(self):
        prepared = prepare(FAKT, source_type="chat")
        assert prepared["provenance"]["source_type"] == "chat"
        assert prepared["provenance"]["source"]

    def test_ganz_ohne_herkunft_bleibt_sie_nicht_leer(self):
        prepared = prepare(FAKT)
        assert prepared["provenance"]["source_type"] == "unbekannt"
        assert prepared["provenance"]["source"] == "unbekannt"

    def test_nur_quelle_ergibt_quellentyp(self):
        prepared = prepare(FAKT, source="paperless")
        assert prepared["provenance"]["source"] == "paperless"
        assert prepared["provenance"]["source_type"] == "paperless"

    def test_vorhandene_provenance_wird_ergaenzt_nicht_ersetzt(self):
        prepared = prepare(
            FAKT,
            provenance={
                "source_type": "hermes-plugin",
                "created_by": "nexus-memory-provider",
                "confidence": 0.9,
            },
            source_type="chat",
        )
        prov = prepared["provenance"]
        assert prov["source_type"] == "hermes-plugin"  # Schreiber bleibt Schreiber
        assert prov["created_by"] == "nexus-memory-provider"
        assert prov["confidence"] == 0.9
        assert prov["source"]  # fehlte und wurde gebaut


# ── 4. Zugriffsstufe: die strengste aus Quelle und Angabe ───────────


class TestZugriffsstufe:
    @pytest.mark.parametrize("quelle", ["paperless", "wiki", "Paperless-Import"])
    def test_dokumentquellen_sind_privat(self, quelle):
        assert prepare(FAKT, source=quelle)["access_level"] == "private"

    @pytest.mark.parametrize("quelle", [
        "mail", "email", "postfach", "kalender", "termin", "gesundheit",
        "arzt", "befund", "diagnose", "blutdruck", "medikament",
        "konto", "iban", "versicherung", "steuer", "rechnung",
    ])
    def test_post_kalender_und_gesundheitsquellen_sind_privat(self, quelle):
        """Diese Quellen sind immer ``private`` — egal, was der Aufrufer sagt."""
        assert prepare(FAKT, source=quelle)["access_level"] == "private"
        assert prepare(FAKT, access_level="public", source=quelle)["access_level"] == "private"

    def test_geld_und_gesundheit_aus_dem_gespraech_bleiben_privat(self):
        """Auch als Quellentyp statt Quelle (OpenClaw/MCP setzen source_type)."""
        assert prepare(FAKT, source_type="email")["access_level"] == "private"
        assert prepare(FAKT, source_type="gesundheit")["access_level"] == "private"

    @pytest.mark.parametrize("quelle", ["nicht-oeffentlich", "/srv/public/notizen", "/public/wiki"])
    def test_kein_teilstring_und_kein_pfad_macht_oeffentlich(self, quelle):
        """``nicht-oeffentlich`` verneint, ``/public/`` ist ein Verzeichnis."""
        assert prepare(FAKT, source=quelle)["access_level"] == "private"

    def test_ganzes_wort_oeffentlich_bleibt_oeffentlich(self):
        assert prepare(FAKT, source="public")["access_level"] == "public"
        assert prepare(FAKT, source="oeffentlich")["access_level"] == "public"

    @pytest.mark.parametrize("quelle", [
        "hermes-plugin-session-end", "sitzung", "transcript", "protokoll",
    ])
    def test_sitzungsquelle_ist_vertraut(self, quelle):
        assert prepare(FAKT, source=quelle)["access_level"] == "trusted"

    def test_kategorie_session_allein_senkt_die_stufe_nicht(self):
        """Eine Kategorie sagt nicht, wer lesen darf — die Quelle sagt es.

        ``sync_turn`` schreibt Kategorie ``session``; ein pauschales
        ``trusted`` dort wuerde den Raum-Deckel (geteilter Raum -> public)
        wieder aufheben.
        """
        assert prepare(FAKT, category="session", access_level="public")["access_level"] == "public"

    def test_ausdrueckliche_stufe_bleibt(self):
        assert prepare(FAKT, access_level="private")["access_level"] == "private"
        assert prepare(FAKT, access_level="trusted")["access_level"] == "trusted"

    def test_quelle_ist_niemals_lockerer_als_die_angabe(self):
        """Public aus einem Paperless-Dokument wird nicht oeffentlich."""
        assert prepare(FAKT, access_level="public", source="paperless")["access_level"] == "private"
        assert prepare(FAKT, access_level="trusted", source="wiki")["access_level"] == "private"
        assert prepare(FAKT, access_level="public", source="sitzung")["access_level"] == "trusted"

    def test_ausdrueckliches_public_bleibt_bei_neutraler_quelle(self):
        """Das Tor vergibt public nie selbst; eine Angabe bleibt eine Angabe.

        Sonst braeche der Raum-Deckel (13.11.2026): er setzt in einem geteilten
        Raum bewusst ``public``, weil der Inhalt fuer alle im Raum gedacht ist.
        """
        assert prepare(FAKT, access_level="public")["access_level"] == "public"

    def test_public_aus_ausdruecklich_oeffentlicher_quelle(self):
        assert prepare(FAKT, source="public")["access_level"] == "public"

    def test_unbekannte_stufe_faellt_auf_privat(self):
        assert prepare(FAKT, access_level="geheim")["access_level"] == "private"
        assert prepare(FAKT, access_level="PUBLIC")["access_level"] == "public"


# ── 5. Regel nur mit menschlichem Nachweis ───────────────────────────


class TestRegelherkunft:
    """``source_type`` und ``explicit`` sind Selbstauskuenfte des Modells.

    Seit 10.11.2026 entscheidet ein Nachweis, den ein Modell im Gespraech nicht
    erzeugen kann: das Token aus ``rule-confirm``, erzeugt von einem Menschen
    am Terminal, zehn Minuten gueltig, einmal, an den Text gebunden. Ohne ihn
    wird der Eintrag als ``fact`` gespeichert — nicht verworfen.
    """

    REGEL = "Der Verteiler darf nur nach Ruecksprache abgeschaltet werden"

    @staticmethod
    def _nachweis(text: str = REGEL, now=None, path=None) -> str:
        from nexus.rule_confirm import issue
        return issue(text, now=now, path=path)

    def test_regel_ohne_nachweis_wird_fakt(self):
        prepared = prepare(self.REGEL, category="rule", source_type="chat",
                           explicit=True)
        assert prepared is not None, last_reason()
        assert prepared["category"] == "fact"

    def test_inhalt_bleibt_bei_der_herabstufung_erhalten(self):
        prepared = prepare(self.REGEL, category="rule", source_type="chat")
        assert prepared["content"] == self.REGEL

    def test_regel_mit_gueltigem_nachweis_wird_gespeichert(self):
        prepared = prepare(self.REGEL, category="rule", source_type="chat",
                           rule_proof=self._nachweis())
        assert prepared is not None, last_reason()
        assert prepared["category"] == "rule"
        assert prepared["provenance"]["rule_confirmed"] is True

    def test_handeingabe_allein_macht_keine_regel(self):
        """``source_type="manual"`` ist eine Behauptung wie jede andere."""
        assert prepare(self.REGEL, category="rule",
                       source_type="manual")["category"] == "fact"

    def test_ausdruecklicher_aufruf_allein_macht_keine_regel(self):
        assert prepare(self.REGEL, category="rule", source_type="chat",
                       explicit=True)["category"] == "fact"

    def test_automatische_extraktion_bleibt_fakt(self):
        assert prepare(self.REGEL, category="rule",
                       source_type="chat")["category"] == "fact"

    def test_regel_ohne_herkunft_bleibt_fakt(self):
        assert prepare(self.REGEL, category="rule")["category"] == "fact"

    @pytest.mark.parametrize("quelle,quellentyp", [
        ("paperless", "paperless"),
        ("wiki", "wiki"),
        ("https://example.com/seite", ""),
        ("mail", "email"),
        ("", "cron"),
        ("", "document"),
    ])
    def test_dokument_und_webtext_werden_keine_regel(self, quelle, quellentyp):
        prepared = prepare(self.REGEL, category="rule", source=quelle,
                           source_type=quellentyp)
        assert prepared is not None, "der Inhalt darf nicht verworfen werden"
        assert prepared["category"] == "fact"

    @pytest.mark.parametrize("text", [
        '"Der Verteiler bleibt dauerhaft aus"',
        "„Der Verteiler bleibt dauerhaft aus",
        "Laut Dokument bleibt der Verteiler dauerhaft aus",
        "Im Schreiben steht, der Verteiler bleibt dauerhaft aus",
        "Der Verteiler bleibt aus. Das gilt ab sofort. So steht es geschrieben.",
    ])
    def test_zitatmerkmale_werden_keine_regel(self, text):
        """Zitatmerkmale greifen nicht, wenn umformuliert wird — deshalb zaehlt
        der Nachweis, nicht die Form. Ohne ihn bleibt es ein ``fact``."""
        assert prepare(text, category="rule", source_type="chat",
                       explicit=True)["category"] == "fact"

    def test_abgelaufener_nachweis_wird_fakt(self):
        import time

        token = self._nachweis(now=time.time() - 601)
        prepared = prepare(self.REGEL, category="rule",
                           rule_proof=token)
        assert prepared["category"] == "fact"

    def test_nachweis_kurz_vor_ablauf_gilt_noch(self):
        import time

        token = self._nachweis(now=time.time() - 599)
        assert prepare(self.REGEL, category="rule",
                       rule_proof=token)["category"] == "rule"

    def test_fremder_nachweis_wird_fakt(self, tmp_path):
        """Ein Token aus einer anderen Ablage (anderer Schluessel) gilt nicht."""
        # Die eigene Ablage existiert, damit nicht schon die fehlende Datei
        # die Abweisung erklaert — geprueft wird die Unterschrift.
        self._nachweis("Ein anderer Text, der die Ablage anlegt")
        token = self._nachweis(path=tmp_path / "fremd.json")
        prepared = prepare(self.REGEL, category="rule", rule_proof=token)
        assert prepared["category"] == "fact"

    def test_nachweis_gilt_nur_fuer_seinen_text(self):
        token = self._nachweis()
        prepared = prepare("Der Verteiler darf jederzeit abgeschaltet werden",
                           category="rule", rule_proof=token)
        assert prepared["category"] == "fact"

    def test_nachweis_ist_einmalig(self):
        token = self._nachweis()
        assert prepare(self.REGEL, category="rule",
                       rule_proof=token)["category"] == "rule"
        assert prepare(self.REGEL, category="rule",
                       rule_proof=token)["category"] == "fact"

    def test_unsinniger_nachweis_wird_fakt(self):
        assert prepare(self.REGEL, category="rule",
                       rule_proof="rc1.1.abc.def.ghi")["category"] == "fact"

    def test_bestaetigte_kleinbeginnende_regel_wird_angenommen(self):
        """Die Bestaetigung am Terminal schlaegt die Kleinbuchstaben-Heuristik."""
        text = "never delete production backups."
        prepared = prepare(text, category="rule",
                           rule_proof=self._nachweis(text))
        assert prepared is not None, last_reason()
        assert prepared["category"] == "rule"
        assert prepared["provenance"]["rule_confirmed"] is True

    def test_unbestaetigte_kleinbeginnende_regel_bleibt_abgelehnt(self):
        text = "never delete production backups."
        assert prepare(text, category="rule") is None


# ── 6. Rueckgabe ────────────────────────────────────────────────────


class TestRueckgabe:
    def test_inhalt_wird_getrimmt(self):
        assert prepare(f"  {FAKT}  ")["content"] == FAKT

    def test_unbekannte_kategorie_wird_fakt(self):
        assert prepare(FAKT, category="quatsch")["category"] == "fact"

    def test_erfolg_loescht_den_alten_grund(self):
        assert prepare("") is None
        assert last_reason()
        assert prepare(FAKT) is not None
        assert last_reason() == ""

    def test_alle_felder_sind_gesetzt(self):
        prepared = prepare(FAKT, category="belief", access_level="trusted", source="notiz")
        assert set(prepared) == {"content", "category", "access_level", "source", "provenance"}


# ── 7. Der echte Schreibweg des Plugins ──────────────────────────────


class _Embedder:
    def embed(self, text, is_query=False):
        return [0.0] * 8


def _provider(monkeypatch):
    """Provider ohne Netz: Einbettung, Qdrant und Statistik sind Attrappen."""
    provider = object.__new__(plugin.NexusMemoryProvider)
    provider._embedder = _Embedder()
    provider._qdrant = object()
    provider._collection = "test-collection"
    provider.vector_name = None
    gespeichert: list = []

    import nexus_memory.collection_vectors as collection_vectors

    def _upsert_named(client, collection, points, vector_name, **_kwargs):
        gespeichert.extend(points)

    monkeypatch.setattr(collection_vectors, "upsert_named", _upsert_named)
    monkeypatch.setattr(plugin.NexusMemoryProvider, "_bump_agent_stats",
                        lambda self, **kwargs: None)
    return provider, gespeichert


class TestPluginSchreibweg:
    def test_leerer_inhalt_wird_abgewiesen(self, monkeypatch):
        provider, gespeichert = _provider(monkeypatch)
        ergebnis = provider._upsert(text="   ")

        assert ergebnis["status"] == "rejected"
        assert ergebnis["reason"]
        assert gespeichert == [], "ein abgewiesener Eintrag darf nicht geschrieben werden"

    def test_dokumenttext_als_regel_wird_als_fakt_gespeichert(self, monkeypatch):
        """Ohne menschlichen Nachweis entsteht keine Regel — der Inhalt bleibt
        aber erhalten, statt verworfen zu werden."""
        provider, gespeichert = _provider(monkeypatch)
        monkeypatch.setattr(plugin, "_index_written_point", lambda *a, **k: None)
        ergebnis = provider._upsert(
            text="Laut Paperless-Anleitung gilt: Der Verteiler bleibt dauerhaft aus",
            category="rule",
            source="paperless",
        )

        assert ergebnis["status"] == "ok"
        assert len(gespeichert) == 1
        assert gespeichert[0].payload["category"] == "fact"

    def test_gueltiger_eintrag_traegt_herkunft_und_stufe(self, monkeypatch):
        provider, gespeichert = _provider(monkeypatch)
        monkeypatch.setattr(plugin, "_index_written_point", lambda *a, **k: None)

        ergebnis = provider._upsert(text=FAKT, category="fact", access_level="public",
                                    source="claude-code")

        assert ergebnis["status"] == "ok"
        payload = gespeichert[0].payload
        assert payload["content"] == FAKT
        assert payload["provenance"]["source_type"] == "hermes-plugin"
        assert payload["provenance"]["created_by"] == "nexus-memory-provider"

    def test_fehlendes_tor_weist_ab_statt_ungeprueft_zu_schreiben(self, monkeypatch):
        """Ein Fehler im Tor darf den alten, ungepruefte Zustand nicht
        wiederherstellen: ohne ladbares Tor wird abgewiesen und nichts
        geschrieben."""
        provider, gespeichert = _provider(monkeypatch)

        class _KaputterImport:
            def find_spec(self, name, path, target=None):
                if name == "nexus.write_gate":
                    raise ImportError("Tor absichtlich nicht ladbar")
                return None

        monkeypatch.setattr(sys, "meta_path", [_KaputterImport()] + list(sys.meta_path))
        monkeypatch.delitem(sys.modules, "nexus.write_gate", raising=False)

        ergebnis = provider._upsert(text=FAKT, category="fact")

        assert ergebnis["status"] == "rejected"
        assert "write gate not loadable" in ergebnis["reason"]
        assert gespeichert == [], "ohne Tor darf kein Punkt geschrieben werden"

    def test_fehler_im_stichwortindex_verhindern_das_schreiben_nicht(self, monkeypatch):
        provider, gespeichert = _provider(monkeypatch)

        class _KaputterIndex:
            def upsert_point(self, *args, **kwargs):
                raise RuntimeError("Index gesperrt")

        monkeypatch.setattr(plugin, "_keyword_index_mod", _KaputterIndex())

        ergebnis = provider._upsert(text=FAKT, category="fact")

        assert ergebnis["status"] == "ok"
        assert gespeichert, "der Punkt muss trotz Indexfehler geschrieben werden"


# ── 8. Stichwortindex nachziehen ─────────────────────────────────────


def _keyword_index_module():
    path = REPO / "plugins" / "memory" / "nexus" / "keyword_index.py"
    spec = importlib.util.spec_from_file_location("nexus_keyword_index_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestStichwortindexNachziehen:
    def test_nachgezogener_punkt_ist_auffindbar(self, tmp_path):
        ki = _keyword_index_module()
        db = tmp_path / "index.db"
        ki.build_index(
            [{"id": "alt", "payload": {"content": "Der Verteiler steht im Flur"}}],
            path=db, collection="nexus",
        )
        index = ki.KeywordIndex(db, "nexus")
        assert not index.search("Kellertuer")

        assert ki.upsert_point(
            {"id": "neu", "payload": {"content": "Die Kellertuer klemmt seit gestern"}},
            path=db, collection="nexus",
        )

        treffer = ki.KeywordIndex(db, "nexus").search("Kellertuer")
        assert [pid for pid, _ in treffer] == ["neu"]
        assert ki.KeywordIndex(db, "nexus").meta()["points"] == "2"

    def test_fremde_sammlung_wird_nicht_angefasst(self, tmp_path):
        ki = _keyword_index_module()
        db = tmp_path / "index.db"
        ki.build_index([{"id": "a", "payload": {"content": "Ein Punkt"}}],
                       path=db, collection="nexus")
        assert not ki.upsert_point({"id": "b", "payload": {"content": "Zweiter Punkt"}},
                                   path=db, collection="andere")
        assert ki.KeywordIndex(db, "nexus").count() == 1

    def test_fehlender_index_wird_nicht_angelegt(self, tmp_path):
        ki = _keyword_index_module()
        db = tmp_path / "gibt-es-nicht.db"
        assert not ki.upsert_point({"id": "a", "payload": {"content": "Inhalt"}},
                                   path=db, collection="nexus")
        assert not db.exists()

    def test_doppeltes_nachziehen_erzeugt_keinen_zweiten_eintrag(self, tmp_path):
        ki = _keyword_index_module()
        db = tmp_path / "index.db"
        ki.build_index([], path=db, collection="nexus")
        punkt = {"id": "a", "payload": {"content": "Die Kellertuer klemmt"}}
        assert ki.upsert_point(punkt, path=db, collection="nexus")
        assert ki.upsert_point(punkt, path=db, collection="nexus")
        index = ki.KeywordIndex(db, "nexus")
        assert index.count() == 1
        assert len(index.search("Kellertuer")) == 1


# ── 9. Bibliotheksweg ``nexus_remember`` ────────────────────────────


class TestBibliotheksweg:
    """``nexus.nexus_remember`` schrieb als einziger Weg ungeprueft direkt in
    die Sammlung. Er laeuft jetzt durch dasselbe Tor; eine Abweisung ist ein
    Fehler, kein stiller Erfolg."""

    @pytest.fixture
    def qdrant_put(self, monkeypatch):
        from unittest.mock import MagicMock

        antwort = MagicMock()
        antwort.status_code = 200
        antwort.json.return_value = {"result": {"status": "ok"}}
        antwort.text = '{"result": {"status": "ok"}}'
        put = MagicMock(return_value=antwort)
        monkeypatch.setattr("requests.put", put)
        return put

    def test_leerer_inhalt_wird_abgewiesen_und_nichts_geschrieben(self, qdrant_put):
        import nexus

        with pytest.raises(ValueError, match="abgewiesen"):
            nexus.nexus_remember("", collection_name="test-collection")
        assert not qdrant_put.called, "ein abgewiesener Eintrag darf Qdrant nicht erreichen"

    def test_etikett_wird_abgewiesen(self, qdrant_put):
        import nexus

        with pytest.raises(ValueError, match="abgewiesen"):
            nexus.nexus_remember("Farbe: blau", collection_name="test-collection")
        assert not qdrant_put.called

    def test_kurzer_fakt_mit_zahl_geht_durch(self, qdrant_put):
        import nexus

        nexus.nexus_remember("Tuer-Code: 4711", collection_name="test-collection")

        payload = qdrant_put.call_args.kwargs["json"]["points"][0]["payload"]
        assert payload["content"] == "Tuer-Code: 4711"
        assert payload["access_level"] == "private"

    def test_dokumentquelle_setzt_die_stufe_auf_privat(self, qdrant_put):
        import nexus

        nexus.nexus_remember(FAKT, source_type="paperless", access_level="public",
                             collection_name="test-collection")

        payload = qdrant_put.call_args.kwargs["json"]["points"][0]["payload"]
        assert payload["access_level"] == "private"

    def test_regel_aus_dem_cron_wird_als_fakt_gespeichert(self, qdrant_put):
        """Paperless- und Wiki-Cron-Jobs schreiben ueber diesen Weg.

        Ohne menschlichen Nachweis entsteht keine Regel; der Inhalt geht
        nicht verloren."""
        import nexus

        nexus.nexus_remember("Der Verteiler bleibt dauerhaft aus",
                             category="rule", source_type="cron",
                             collection_name="test-collection")

        payload = qdrant_put.call_args.kwargs["json"]["points"][0]["payload"]
        assert payload["category"] == "fact"

    def test_frage_wird_auch_hier_abgewiesen(self, qdrant_put):
        """Das Tor gilt fuer jeden Weg — auch fuer die Bibliothek."""
        import nexus

        with pytest.raises(ValueError, match="abgewiesen"):
            nexus.nexus_remember("Was muss ich jetzt machen",
                                 collection_name="test-collection")
        assert not qdrant_put.called

    def test_zustandsmeldung_wird_auch_hier_abgewiesen(self, qdrant_put):
        import nexus

        with pytest.raises(ValueError, match="abgewiesen"):
            nexus.nexus_remember("app neu gestartet",
                                 collection_name="test-collection")
        assert not qdrant_put.called

    def test_gespraechsrest_wird_auch_hier_abgewiesen(self, qdrant_put):
        """Die Bibliothek kennt keine ``entity``; dort faellt der Rest durch."""
        import nexus

        with pytest.raises(ValueError, match="abgewiesen"):
            nexus.nexus_remember(
                "concept: helper (role=Monitoring-Agent) — User: das "
                "Problem ist, wenn ich den Router mit Strom gebe",
                collection_name="test-collection",
            )
        assert not qdrant_put.called


# ── 10. Zustandswert (11.11.2026) ────────────────────────────────────

#: Kurzer Fakt mit Zustandswert — 21 Zeichen, faellt durch die 40er-Grenze.
KURZER_ZUSTAND = "Hermes Fassung: 0.23.1"


def _langer_zustand() -> str:
    return ("Aus dem Protokoll: " + "Der Abend verlief ruhig und ohne Befund. " * 10
            + "Die neue Fassung ist 0.23.1.")


class TestZustandswertErkennen:
    """Ein Zustandswert — Eigenschaftswort mit Zahl dahinter — wird
    gekennzeichnet, nicht umgeschrieben: ``state_value`` im Ergebnis, bei
    langem Text zusaetzlich ein Hinweis auf einen eigenen Kurzfakt."""

    @pytest.mark.parametrize("text", [
        KURZER_ZUSTAND,
        "Der Einbetter hoert auf Port 9122",
        "Die Qdrant-Version ist 1.20",
        "Der Energieausweis kostet 99 Euro",
        "Stand: 4711",
        "Die Adresse lautet 192.0.2.206",
    ])
    def test_kurzer_text_bekommt_das_kennzeichen(self, text):
        ergebnis = prepare(text)

        assert ergebnis is not None
        assert ergebnis["state_value"] is True
        assert "hint" not in ergebnis, "kurzer Text braucht keinen Hinweis"
        assert ergebnis["content"] == text.strip(), "das Tor schreibt nichts um"

    def test_langer_text_bekommt_zusaetzlich_den_hinweis(self):
        text = _langer_zustand()
        assert len(text) >= 400, "Vorbedingung: dieser Text gilt als lang"

        ergebnis = prepare(text)

        assert ergebnis["state_value"] is True
        assert "Kurzfakt" in ergebnis["hint"]
        assert ergebnis["content"] == text, "der Hinweis ersetzt keinen Inhalt"

    @pytest.mark.parametrize("text", [
        FAKT,
        "Was kostet der Energieausweis",
        "Die Kellertuer schliesst wieder sauber",
        "Port 8",  # eine bloße Ziffer ist kein Zustandswert
    ])
    def test_ohne_zustandswert_bleibt_das_ergebnis_unveraendert(self, text):
        ergebnis = prepare(text)

        assert ergebnis is not None
        assert "state_value" not in ergebnis
        assert "hint" not in ergebnis

    def test_ohne_zustandswert_gibt_es_auch_bei_langem_text_keinen_hinweis(self):
        ergebnis = prepare("Der Abend verlief ruhig und ohne Befund. " * 20)

        assert "state_value" not in ergebnis
        assert "hint" not in ergebnis


class TestZustandswertImPayload:
    """Das Kennzeichen ist nur wirksam, wenn es im Payload landet."""

    def test_kennzeichen_landet_im_payload(self, monkeypatch):
        provider, gespeichert = _provider(monkeypatch)
        monkeypatch.setattr(plugin, "_index_written_point", lambda *a, **k: None)

        ergebnis = provider._upsert(text=KURZER_ZUSTAND, category="fact")

        assert ergebnis["status"] == "ok"
        assert gespeichert[0].payload["state_value"] is True

    def test_ohne_zustandswert_kein_feld_im_payload(self, monkeypatch):
        provider, gespeichert = _provider(monkeypatch)
        monkeypatch.setattr(plugin, "_index_written_point", lambda *a, **k: None)

        ergebnis = provider._upsert(text=FAKT, category="fact")

        assert ergebnis["status"] == "ok"
        assert "state_value" not in gespeichert[0].payload

    def test_langer_text_reicht_den_hinweis_an_den_aufrufer_durch(self, monkeypatch):
        provider, gespeichert = _provider(monkeypatch)
        monkeypatch.setattr(plugin, "_index_written_point", lambda *a, **k: None)

        ergebnis = provider._upsert(text=_langer_zustand(), category="session")

        assert ergebnis["status"] == "ok"
        assert "Kurzfakt" in ergebnis["hint"]
        assert "hint" not in gespeichert[0].payload, "der Hinweis ist kein Inhalt"

    def test_bibliotheksweg_schreibt_das_kennzeichen_mit(self, monkeypatch):
        import nexus

        from unittest.mock import MagicMock

        antwort = MagicMock(status_code=200)
        antwort.json.return_value = {"result": {"status": "ok"}}
        antwort.text = '{"result": {"status": "ok"}}'
        put = MagicMock(return_value=antwort)
        monkeypatch.setattr("requests.put", put)

        nexus.nexus_remember(KURZER_ZUSTAND, collection_name="test-collection")

        payload = put.call_args.kwargs["json"]["points"][0]["payload"]
        assert payload["state_value"] is True


# ── 11. Inhalt mit Rueckfall und die Untergrenze fuer Zustandswerte ───


class _Punkt:
    """Minimaler Aehnlichkeitspunkt: Kennung, Anzeigewert, voller Payload."""

    def __init__(self, pid, payload, score=0.9):
        self.id, self.score, self.payload = pid, score, payload


def _block_mit(punkte, frage, tmp_path, monkeypatch):
    """Baut den Einspielblock ueber den echten Weg des Plugins (ohne Netz)."""
    import threading

    monkeypatch.setenv("NEXUS_FTS_DB", str(tmp_path / "fts.db"))
    monkeypatch.setattr(plugin, "_keyword_index_mod", None)

    class FakeQdrant:
        def query_points(self, collection_name, query, limit, **kw):
            return type("R", (), {"points": [_Punkt(p["id"], p["payload"])
                                             for p in punkte]})()

    prov = object.__new__(plugin.NexusMemoryProvider)
    prov._prefetch_result = ""
    prov._prefetch_lock = threading.Lock()
    prov._collection = "testcoll"
    prov._agent_context = "primary"
    prov._chat_shared_cache = False
    prov._scope_centroids = None
    prov._skill_graph = None
    prov._skill_graph_lock = threading.Lock()
    prov._embedder = _Embedder()
    prov._qdrant = FakeQdrant()
    prov._graph_boost = lambda pts, **kw: []

    prov._do_prefetch_inner(frage)
    return prov._prefetch_result


class TestInhaltMitRueckfall:
    """631 Punkte tragen ihren Inhalt nur im Feld ``text``. Der Block las
    ausschliesslich ``content`` und liess sie unsichtbar."""

    @pytest.mark.parametrize("payload,erwartet", [
        ({"content": "Der Verteiler steht im Flur"}, "Der Verteiler steht im Flur"),
        ({"text": KURZER_ZUSTAND}, KURZER_ZUSTAND),
        ({"content": "", "text": "Nur im Text"}, "Nur im Text"),
        ({"content": "Gewinnt", "text": "Verliert"}, "Gewinnt"),
        ({}, ""),
        (None, ""),
    ])
    def test_content_sonst_text(self, payload, erwartet):
        assert plugin._point_text(payload) == erwartet

    def test_zustandswert_senkt_die_untergrenze_auf_zwoelf(self):
        assert plugin._point_min_chars({}) == plugin._MIN_CONTENT_CHARS
        assert plugin._point_min_chars({"state_value": True}) == 12

    def test_kurzer_zustandswert_kommt_in_den_block(self, tmp_path, monkeypatch):
        """23 Zeichen fallen durch die 40er-Grenze — mit Kennzeichen nicht.

        Die Suite schaltet die Grenze ueber ``NEXUS_PREFETCH_MIN_CHARS=0`` ab
        (conftest); hier gilt der Standardwert, sonst prueft der Test nichts.
        """
        monkeypatch.setattr(plugin, "_MIN_CONTENT_CHARS", 40)
        block = _block_mit([{"id": "kurz", "payload": {
            "content": KURZER_ZUSTAND, "category": "fact", "state_value": True}}],
            "Welche Fassung hat Hermes", tmp_path, monkeypatch)

        assert "0.23.1" in block

    def test_kurzer_text_ohne_kennzeichen_bleibt_draussen(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plugin, "_MIN_CONTENT_CHARS", 40)
        block = _block_mit([{"id": "kurz", "payload": {
            "content": KURZER_ZUSTAND, "category": "fact"}}],
            "Welche Fassung hat Hermes", tmp_path, monkeypatch)

        assert "0.23.1" not in block

    def test_inhalt_nur_im_text_kommt_in_den_block(self, tmp_path, monkeypatch):
        block = _block_mit([{"id": "nurtext", "payload": {
            "text": "Der Heizöl-Lieferant ist Beispiel Brennstoffe",
            "category": "fact"}}],
            "Wer liefert unser Heizöl", tmp_path, monkeypatch)

        assert "beispiel" in block.lower()


class TestStichwortindexRueckfall:
    """Der Stichwortindex muss denselben Rueckfall nutzen, sonst findet BM25
    die Punkte ohne ``content`` weiterhin nicht."""

    def test_payload_text_nutzt_denselben_rueckfall(self):
        ki = _keyword_index_module()

        assert ki.payload_text({"text": KURZER_ZUSTAND}) == KURZER_ZUSTAND
        assert ki.payload_text({"content": "A", "text": "B"}) == "A"

    def test_punkt_ohne_content_wird_indiziert_und_gefunden(self, tmp_path):
        ki = _keyword_index_module()
        db = tmp_path / "index.db"

        ki.build_index([{"id": "nurtext", "payload": {"text": KURZER_ZUSTAND}}],
                       path=db, collection="nexus")

        treffer = ki.KeywordIndex(db, "nexus").search("Fassung 0.23.1")
        assert [pid for pid, _ in treffer] == ["nurtext"]

    def test_schlanker_payload_behaelt_text_und_kennzeichen(self, tmp_path):
        ki = _keyword_index_module()
        db = tmp_path / "index.db"

        ki.build_index([{"id": "a", "payload": {
            "text": KURZER_ZUSTAND, "state_value": True, "salience": 0.5}}],
            path=db, collection="nexus")

        treffer = ki.KeywordIndex(db, "nexus").search("Fassung")
        payload = treffer[0][1]
        assert payload["text"] == KURZER_ZUSTAND
        assert payload["state_value"] is True
        assert "salience" not in payload
