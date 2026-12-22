"""Raum-Deckel fuer SCHREIBVorgaenge (13.11.2026, verschaerft 24.11.2026).

Die Regel in einem Satz: kommt ein Lesevorgang aus einem GETEILTEN Raum, ist die
hoechste erlaubte Stufe ``public``. Fuer einen SCHREIBvorgang gilt seit
24.11.2026: verlangt er in einem nachweislich geteilten Raum mehr als
``public``, wird er ABGELEHNT — die Stufe wird nicht mehr still gesenkt. Ist der
Raum nicht geteilt (Einzelchat, eigener Kanal ohne Fremde, Cron, CLI, Subagent),
bleibt alles exakt wie vorher.

Warum die Verschaerfung: bis 0.22.68 schrieb der Store-Weg die gesenkte Stufe
und antwortete trotzdem "Stored: …". Der Aufrufer bekam damit einen
oeffentlicheren Eintrag, als er verlangt hatte, und erfuhr es nicht — ClawHub
las das als Absenkung der Vertraulichkeit. Ein Schreibvorgang, der offener
landet als verlangt, ist eine Offenlegung, die niemand freigegeben hat; deshalb
jetzt Absage mit ``isError: true`` statt stiller Aenderung.

Der Unterschied zwischen Lesen und Schreiben (0.22.101, ClawHub-Findings):
- Lesen ist fail-closed: ohne frische, sendergebundene Owner-Beobachtung des
  provider-/account-qualifizierten Raums gibt es nur ``public``. Die eine
  Ableitung ist ``evaluateTurnContext`` in ``lib/turn-context.ts``; das Gate
  liest die Stufe ueber ``toolCallAccessLevel`` aus dem an die Aufruf-ID
  gebundenen Sitzungs-Marker.
- Sicherheits-Gate-Antworten sind deterministisch: kein Pre-Action-Recall mehr,
  ``blockReason`` traegt nur die Gate-Regel, der Allow-Pfad ist ``{}``.
- Schreiben: ``writeRoomVerdict`` liefert ``none`` (keine Sitzung), ``unknown``
  (fehlender/alter Marker oder keine frische Owner-Beobachtung), ``shared``
  (geteilter Raum) oder ``private`` nur bei frischer, sendergebundener
  Owner-Beobachtung — nie ``public``.

Geprueft wird (statische Quellpruefung, wie in ``test_wave26_fixes.py``; kein
Qdrant, kein Netz, kein Embedder):

1. ``plugins/openclaw/hooks/pre-tool-gate.ts`` — kein Pre-Action-Recall, keine
   eigene Stufen-Ableitung; die Stufe kommt aus ``toolCallAccessLevel`` und
   ``blockReason`` enthaelt nur die Gate-Regel.
2. ``plugins/openclaw/tools/store.ts`` lehnt ab, statt zu senken;
   ``hooks/capture.ts`` schreibt in Direktchats seit 0.22.105 nur bei frisch
   verifiziertem Owner im nicht geteilten Raum und uebernimmt dann
   ``cfg.accessLevel`` unveraendert (kein public-Downgrade, sonst skip).
3. ``plugins/memory/nexus/__init__.py`` — ``nexus_remember`` lehnt eine zu hohe
   Stufe im geteilten Raum ab (gleiche Kennung und Felder wie der TS-Weg), und
   ``sync_turn`` schreibt in einem geteilten Raum gar kein Sitzungsprotokoll
   mehr, statt es auf ``public`` zu senken.
4. Der Lesedeckel und der Capture-Skip werfen nicht und lehnen nicht ab; der
   Store-Weg lehnt ab, bevor etwas eingebettet oder geschrieben wird.

Die Tests pruefen Quelltext, weil alle Stellen TS-Hooks bzw. ein Hermes-Plugin
sind: ein echter Aufruf braeuchte Gateway, Qdrant und Embedder. Das Verhalten
des Store-Wegs prueft ``plugins/openclaw/test-store-room-rejection.mjs`` mit
einem echten Aufruf.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PRE_TOOL_GATE = "plugins/openclaw/hooks/pre-tool-gate.ts"
RECALL = "plugins/openclaw/hooks/recall.ts"
STORE = "plugins/openclaw/tools/store.ts"
CAPTURE = "plugins/openclaw/hooks/capture.ts"
HERMES = "plugins/memory/nexus/__init__.py"


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def _slice(src: str, start: str, end: str, *, rel: str = "") -> str:
    """Der Abschnitt von (einschliesslich) ``start`` bis (ausschliesslich) ``end``.

    Schlaegt mit einer lesbaren Meldung fehl, wenn eine der Marken fehlt — dann
    hat jemand die Stelle umbenannt und die Pruefung zeigt ins Leere.
    """
    begin = src.find(start)
    assert begin != -1, f"{rel}: Marke nicht gefunden: {start!r}"
    stop = src.find(end, begin)
    assert stop != -1, f"{rel}: Endmarke nicht gefunden: {end!r} (nach {start!r})"
    return src[begin:stop]


class TestReadPathUsesTheRoomLevel:
    """1. pre-tool-gate.ts: keine Vorab-Erinnerung, Stufe aus der einen Ableitung."""

    def test_the_search_call_has_no_configured_level_any_more(self):
        src = _read(PRE_TOOL_GATE)

        # ClawHub 0.22.101, finding 3: der Pre-Action-Recall ist entfernt.
        # Sicherheits-Gate-Antworten sind deterministisch und tragen keine
        # abgerufenen Memories und keine Folge-Anweisung.
        for forbidden in ("preActionRecall",
                          "recallContext",
                          "extractRecallQuery",
                          "RECALL_KEYWORDS",
                          "NEXUS_QUERY_LIMIT",
                          "NUTZE diesen Kontext",
                          "VORBEREITUNG-GATE"):
            assert forbidden not in src, (
                f"pre-tool-gate.ts darf {forbidden!r} nicht mehr enthalten: "
                "kein Pre-Action-Recall mehr in Sicherheits-Gate-Antworten."
            )
        assert "qdrantClient.search(" not in src and "embedder.embed(" not in src, (
            "das Gate darf weder suchen noch einbetten — keine Memory-Treffer in "
            "blockReason."
        )

        # Plan-Block: blockReason traegt ausschliesslich die Plan-Regel.
        plan = _slice(src, "// ── 2. PLAN-ZWANG", "// ── 3. ALLOW",
                      rel=PRE_TOOL_GATE)
        assert "block: true" in plan and "blockReason: reason" in plan, (
            "der Plan-Block muss deterministisch mit block/blockReason antworten."
        )
        assert "PLAN GATE: this non-trivial action needs a plan lock." in plan, (
            "blockReason muss die Plan-Regel selbst tragen."
        )
        assert "NUTZE" not in plan and "VORBEREITUNG" not in plan, (
            "der Plan-Block darf keine Anweisung aus abgerufenen Memories tragen."
        )

        # Allow-Pfad bleibt exakt {}
        allow = src[src.index("// ── 3. ALLOW"):]
        assert "return {}" in allow, "der Allow-Pfad muss {} zurueckgeben."
        assert "blockReason:" not in allow and "block: true" not in allow, (
            "der Allow-Pfad darf weder block noch blockReason tragen."
        )

    def test_the_level_is_resolved_with_the_same_rule_as_recall(self):
        src = _read(PRE_TOOL_GATE)
        block = _slice(src, "// ── Level of THIS turn", "// ── 1b. PROTECTION RULES",
                       rel=PRE_TOOL_GATE)

        # Die Bindung an die Aufruf-ID traegt Session und Requester-Identitaet.
        assert "bindToolSession(event.toolCallId, ctx?.sessionKey, toolIdentityOf(ctx))" in src, (
            "das Gate muss die Aufruf-ID an Session und Requester-Identitaet "
            "binden, bevor es die Stufe liest."
        )
        # Die Stufe kommt aus dem an die Aufruf-ID gebundenen Marker; keine
        # eigene resolveReadLevel-Ableitung mehr im Gate.
        assert "toolCallAccessLevel(cfg.accessLevel, event.toolCallId)" in block, (
            "turnLevel muss toolCallAccessLevel(cfg.accessLevel, event.toolCallId) "
            "nutzen — dieselbe Regel wie die Tools, gebunden an diese Aufruf-ID."
        )
        for own_derivation in ("resolveReadLevel(",
                               "roomKeyOf(",
                               "isRoomShared(",
                               "isRoomApproved(",
                               "hasKnownOwner(",
                               "evaluateTurnContext("):
            assert own_derivation not in src, (
                f"pre-tool-gate.ts darf keine eigene Stufen-Ableitung mehr "
                f"haben — gefunden: {own_derivation!r}. Die eine Ableitung ist "
                "evaluateTurnContext in lib/turn-context.ts."
            )
        assert "from \"../lib/turn-context.ts\"" in src, (
            "das Gate muss die Regel aus lib/turn-context.ts importieren."
        )
        for imported in ("bindToolSession", "toolCallAccessLevel"):
            assert imported in src, f"Import fehlt: {imported}"

    def test_recall_resolves_the_level_with_all_five_arguments(self):
        """Das Gegenstueck in ``hooks/recall.ts`` und die Regel selbst.

        ``evaluateTurnContext`` ist die eine Ableitung; ``recall.ts`` ruft sie
        auf und schreibt das Ergebnis in den Marker. Die Regel verlangt eine
        frische Owner-Beobachtung und einen nicht geteilten Raum, Gruppen
        zusaetzlich die Freigabe. Fehlt eine Bedingung, wird ``public``
        zurueckgegeben; die Owner-Pruefung darf nicht umgangen werden.
        """
        src = _read(RECALL)
        block = _slice(src, "const at = now()", "// Turn marker for the TOOLS",
                       rel=RECALL)

        assert "const evaluation = evaluateTurnContext(cfg, ctx, at)" in block, (
            "recall.ts muss die Stufe ueber evaluateTurnContext(cfg, ctx, at) "
            "aus lib/turn-context.ts ableiten — die eine Regel, kein zweiter "
            "Rechenweg."
        )
        assert "const effectiveAccessLevel = evaluation.level" in block, (
            "die wirksame Stufe muss aus evaluation.level kommen."
        )
        assert "resolveReadLevel(" not in src, (
            "recall.ts darf resolveReadLevel nicht selbst aufrufen; die "
            "Ableitung gehoert in evaluateTurnContext."
        )
        # cfg.accessLevel darf nicht direkt an die Suche gehen.
        assert "cfg.accessLevel" not in src, (
            "recall.ts darf cfg.accessLevel nicht direkt lesen oder an search "
            "geben: das wuerde die Raum-/Owner-Pruefung umgehen."
        )
        search = _slice(src, "const results = await qdrantClient.search(", "\n      )",
                        rel=RECALL)
        assert "effectiveAccessLevel" in search, (
            "die Suche muss die gepruefte effectiveAccessLevel bekommen."
        )
        # Der Marker traegt die Beobachtung, damit Tools/Gate sie erneut pruefen.
        marker = _slice(src, "setTurnContext({", "})", rel=RECALL)
        for field in ("ownerVerified: evaluation.ownerVerified",
                      "roomKey: evaluation.roomKey",
                      "channelId: evaluation.channelId",
                      "accountId: evaluation.accountId",
                      "senderId: evaluation.senderId"):
            assert field in marker, (
                f"setTurnContext muss {field!r} tragen — sonst fehlt den Tools "
                "die Identitaets-/Beobachtungsbindung."
            )

        # Die Regel selbst: frische Owner-Beobachtung + nicht geteilter Raum;
        # Gruppen zusaetzlich mit Freigabe.
        turn = _read("plugins/openclaw/lib/turn-context.ts")
        rule = _slice(turn, "export function resolveReadLevel(", "/** The configuration fields",
                      rel="lib/turn-context.ts")
        checks = [
            'if (ownerVerifiedFresh !== true) return "public"',
            'if (roomShared !== false) return "public"',
            'if (isGroupTurn && roomApproved !== true) return "public"',
            "return cfgAccessLevel",
        ]
        positions = []
        for check in checks:
            assert check in rule, f"resolveReadLevel-Regel fehlt: {check!r}"
            positions.append(rule.index(check))
        assert positions == sorted(positions), (
            "die Fail-closed-Pruefungen muessen vor der Rueckgabe von "
            "cfgAccessLevel stehen."
        )
        # evaluateTurnContext darf die Owner-Pruefung nicht umgehen.
        evaluate = _slice(turn, "export function evaluateTurnContext(",
                          "/**\n * The room's access level for READING via the session marker",
                          rel="lib/turn-context.ts")
        assert "getFreshOwnerObservation(roomKey, now, senderId) !== null" in evaluate, (
            "ownerVerified muss aus einer frischen, sendergebundenen "
            "Beobachtung kommen."
        )
        assert "resolveOwnerIds(cfg, channelId, resolveOwnerStateDir(stateDir))" in evaluate, (
            "die Owner-IDs muessen plattformbezogen aufgeloest werden."
        )
        assert "resolveReadLevel(\n    isGroup," in evaluate and "ownerVerified," in evaluate, (
            "evaluateTurnContext muss die frische Owner-Beobachtung an "
            "resolveReadLevel uebergeben."
        )


class TestWritePathRejectsInASharedRoom:
    """2. store.ts lehnt ab; capture.ts ueberspringt nicht-verifizierte DMs."""

    def test_the_store_tool_rejects_a_requested_level_above_public(self):
        src = _read(STORE)

        assert "const requestedLevel = (params.access_level ?? cfg.accessLevel) as string" in src, (
            "store.ts muss die angeforderte Stufe weiterhin aus dem Aufruf lesen "
            "(dann aber pruefen, nicht ungeprueft schreiben)."
        )

        rule = _slice(src, "// Write-side room rule", "// Scope normalization", rel=STORE)
        assert "writeRoomVerdictForToolCall(toolCallId)" in rule, (
            "store.ts hat keinen ctx: das Raumurteil kommt aus der Markierung in "
            "lib/turn-context.ts — ueber writeRoomVerdictForToolCall, gebunden an "
            "die call-id dieses Aufrufs."
        )
        assert 'roomVerdict === "shared" || roomVerdict === "unknown"' in rule, (
            "abgelehnt wird nicht nur bei nachweislich geteiltem Raum, sondern "
            "auch bei unklarem Raum (Fail-open geschlossen, 25.11.2026)."
        )
        assert "toolAccessLevel(" not in rule, (
            "store.ts darf fuer Schreibvorgaenge nicht toolAccessLevel nutzen: das "
            "liefert ohne frischen Marker 'public' und wuerde einen privaten "
            "Eintrag oeffentlich schreiben, sobald der Turn aelter als die TTL "
            "ist (langer Arbeitsturn, Cron, Werkzeugkette)."
        )
        # Die Absage, nicht die Senkung: isError traegt den Fehlervertrag der
        # Datei, und die Stufe wird unveraendert weitergereicht.
        assert "isError: true" in rule, (
            "der Schreibweg muss in einem geteilten Raum ablehnen (isError: true), "
            "nicht still eine niedrigere Stufe speichern."
        )
        assert "const accessLevel = requestedLevel" in rule, (
            "die angeforderte Stufe darf nicht mehr auf ein Raum-Level "
            "heruntergezogen werden; abgelehnt wird ganz, sonst gilt die Anfrage."
        )
        assert "indexOf(requestedLevel) > levelOrder.indexOf(roomLevel)" not in src, (
            "die stille Absenkung (min(angefordert, Raum)) muss weg sein."
        )
        assert "room_unknown" in rule, (
            "der unklare Raum braucht seinen eigenen, maschinenlesbaren Grund."
        )
        assert rule.index("writeRoomVerdictForToolCall(toolCallId)") < rule.index("const accessLevel ="), (
            "das Raumurteil muss vor der Stufe feststehen."
        )

        # Geschrieben wird die angeforderte Stufe — nur wenn der Raum sie zulaesst.
        payload = _slice(src, "const payload = {", "await writer.upsert", rel=STORE)
        assert "access_level: accessLevel," in payload, (
            "der Payload muss die geprüfte Stufe tragen."
        )
        assert "access_level: requestedLevel" not in src, (
            "die ungeprueft angeforderte Stufe darf nicht in den Payload."
        )
        # Die Absage kommt VOR Einbettung und Schreibvorgang: nichts wird
        # vorbereitet, was dann doch nicht gespeichert wird.
        assert src.index("shared-room-write-rejected") < src.index("await embedder.embed("), (
            "die Absage muss vor der Einbettung stehen (kein Schreibvorgang, "
            "nicht einmal Vorarbeit)."
        )

    def test_capture_requires_fresh_owner_and_keeps_configured_level(self):
        # 0.22.105 (ClawHub "Automatic Capture Publishes Non-Owner Direct
        # Messages as Public Memories"): capture.ts darf einen geteilten oder
        # unverifizierten DM nicht mehr auf public hochstufen, sondern muss
        # vor Embed/Write/Queue ueberspringen; fuer den verifizierten Owner gilt
        # cfg.accessLevel unveraendert.
        src = _read(CAPTURE)
        cap = _slice(src, "// 0.22.105 (ClawHub", "try {", rel=CAPTURE)

        assert "evaluateTurnContext(cfg, ctx, Date.now())" in cap, (
            "capture.ts muss die frische Owner-/Raum-Ableitung aus "
            "lib/turn-context.ts verwenden."
        )
        assert "evaluation.ownerVerified !== true" in cap, (
            "ohne frische Owner-Verifikation darf kein Capture stattfinden."
        )
        assert "evaluation.roomShared !== false" in cap, (
            "ein geteilter oder unbekannter Raum muss den Capture ueberspringen."
        )
        assert "evaluation.roomKey === null" in cap, (
            "ohne provider-/account-qualifizierten Raum kein Capture."
        )
        assert "return" in cap, "der Skip-Zweig muss vor der weiteren Verarbeitung zurueckkehren."
        assert 'access_level: cfg.accessLevel,' in cap, (
            "fuer den verifizierten Owner gilt cfg.accessLevel unveraendert."
        )
        assert 'roomShared === true ? "public"' not in src, (
            "die alte Hochstufung roomShared -> public muss verschwunden sein."
        )
        assert "isRoomShared(" not in src and "roomKeyOf({" not in src, (
            "capture.ts darf keine eigene Raum-/Stufen-Ableitung mehr haben."
        )
        assert src.index("evaluation.ownerVerified !== true") < src.index("await embedder.embed("), (
            "Skip muss VOR dem Embed stehen (keine Embed-Kosten)."
        )
        assert src.index("evaluation.ownerVerified !== true") < src.index("await writer.upsert("), (
            "Skip muss VOR dem Schreiben stehen."
        )
        assert src.index("evaluation.ownerVerified !== true") < src.index("enqueueCapture({"), (
            "Skip muss VOR dem Retry-Enqueue stehen."
        )

    def test_only_a_proven_shared_room_rejects(self):
        """Store lehnt bei shared/unknown ab; Capture ueberspringt shared/unknown."""
        for rel, marker in ((STORE, "writeRoomVerdictForToolCall(toolCallId)"),
                            (CAPTURE, "evaluation.roomShared !== false")):
            src = _read(rel)
            assert marker in src, f"{rel}: Raumurteil nicht gefunden"

        cap = _read(CAPTURE)
        assert "evaluation.ownerVerified !== true" in cap
        assert 'access_level: roomShared === true ? "public" : cfg.accessLevel,' not in cap, (
            "geteilter DM darf nie als public gespeichert werden."
        )
        # store.ts: toolCallWriteRoomShared ist die eine Schreibregel aus
        # lib/turn-context.ts (nur ein nachweislich geteilter Raum lehnt ab).
        turn = _read("plugins/openclaw/lib/turn-context.ts")
        assert 'if (turn === null) return "unknown"' in turn
        assert 'if (!binding) return "none"' in turn

    def test_a_write_without_a_fresh_marker_is_rejected_unless_there_is_no_room(self):
        """Schreiben ist fail-closed: ``private`` nur mit frischer Owner-Beobachtung.

        ``writeRoomVerdict`` liefert vier Antworten, nie ``public``:
        - ohne Sitzungsschluessel: ``none`` (reiner MCP-Aufrufer, bleibt erlaubt);
        - mit Sitzung, aber fehlendem/altem Marker: ``unknown`` (Absage);
        - geteilter Raum: ``shared``;
        - ``private`` nur bei ``ownerVerified === true``, vorhandenem ``roomKey``
          und ``isRoomFreshlyOwned(turn.roomKey, now, turn.senderId)``.
        """
        turn = _read("plugins/openclaw/lib/turn-context.ts")
        body = _slice(turn, "export function writeRoomVerdict(", "/** Test seam", rel="lib/turn-context.ts")

        # (a) kein Sitzungsschluessel -> "none" (reiner MCP-Aufrufer, bleibt erlaubt)
        assert 'if (!key) return "none"' in body, (
            "ohne Sitzungsschluessel gibt es keinen Raum — dieser Fall darf "
            "nicht abgewiesen werden."
        )
        # (b) Schluessel da, Marker fehlt/alt -> "unknown" (Absage)
        assert "const turn = getTurnContext(key, now)" in body, (
            "writeRoomVerdict muss denselben Marker lesen wie die Leseregel."
        )
        assert 'if (turn === null) return "unknown"' in body, (
            "ein Raumkontext ohne frisches Urteil muss als unknown gelten."
        )
        assert '"public"' not in body, (
            "die Funktion darf keine Stufe zurueckgeben oder setzen; sie "
            "beantwortet nur, was der Raum ist."
        )
        # (b) getTurnContext verwirft alte Marker — damit greift (a) auch fuer
        #     einen Turn, der laenger als die TTL zurueckliegt.
        getter = _slice(turn, "const marker = markers.get(key)", "return marker",
                        rel="lib/turn-context.ts")
        assert "if (!(now - marker.at < TURN_MARKER_TTL_MS)) {" in getter, (
            "ein Marker aelter als TURN_MARKER_TTL_MS muss als fehlend gelten."
        )
        assert "markers.delete(key)" in getter and "return null" in getter, (
            "der abgelaufene Marker muss verworfen werden und als fehlend gelten."
        )
        # (c) das Raumurteil selbst
        verdict = _slice(turn, "function markerWriteVerdict(", "export function writeRoomVerdict(",
                         rel="lib/turn-context.ts")
        assert 'if (turn.shared === true) return "shared"' in verdict, (
            "der beobachtete geteilte Raum muss shared bleiben."
        )
        assert 'if (turn.roomKey && isRoomShared(turn.roomKey) === true) return "shared"' in verdict, (
            "auch der aktuelle Raumzustand muss geteilte Raeume als shared melden."
        )
        assert "turn.ownerVerified === true" in verdict, (
            "private verlangt ownerVerified === true."
        )
        assert "turn.roomKey !== null" in verdict, (
            "private verlangt einen vorhandenen qualifizierten roomKey."
        )
        assert "isRoomFreshlyOwned(turn.roomKey, now, turn.senderId)" in verdict, (
            "private verlangt eine frische, sendergebundene Owner-Beobachtung."
        )
        assert 'return fresh ? "private" : "unknown"' in verdict, (
            "ohne frische Beobachtung bleibt es unknown, nie private."
        )
        assert '"public"' not in verdict, (
            "writeRoomVerdict darf nie public zurueckgeben."
        )
        assert 'if (turn.shared === false) return "private"' not in turn, (
            "die alte Marker-only-Pruefung (shared === false => private) muss "
            "weg sein: sie umging die frische Owner-Beobachtung."
        )


class TestHermesPluginRejectsInASharedRoom:
    """3. Hermes-Plugin: nexus_remember und sync_turn lehnen im geteilten Raum ab.

    Beide Schreibwege muessen dieselbe Antwort geben wie der OpenClaw-Weg
    (``plugins/openclaw/tools/store.ts``), sonst bekommen Hermes-Nutzer weiter
    die stille Absenkung, die ClawHub beanstandet.
    """

    def test_nexus_remember_rejects_in_a_shared_room(self):
        src = _read(HERMES)
        branch = _slice(src, 'elif tool_name == "nexus_remember":',
                        'elif tool_name == "nexus_forget":', rel=HERMES)

        assert "_level_above_public(_requested_level) and (_room_shared is True or _room_unknown)" in branch, (
            "die Absage muss bei geteiltem UND bei unklarem Raum greifen; ein "
            "eigener Raum bleibt unveraendert, ein Aufruf ohne Raum ebenso."
        )
        assert "_has_room_context()" in branch, (
            "der unklare Raum muss als Raumkontext erkannt werden — sonst "
            "bleibt der Fail-open offen."
        )
        assert "result = _shared_room_rejection(_requested_level, _reason)" in branch, (
            "im geteilten Raum muss nexus_remember die Absage zurueckgeben, "
            "nicht eine gesenkte Stufe schreiben."
        )
        assert "access_level=_requested_level" in branch, (
            "sonst (kein geteilter Raum) geht die verlangte Stufe unveraendert "
            "an _upsert."
        )
        assert '_write_level = "public"' not in branch, (
            "die stille Absenkung auf public muss aus nexus_remember weg sein."
        )
        # Abgelehnt heisst: kein Schreibvorgang und keine zweite Ablage. Die
        # Anreicherung darf nur im Schreibzweig stehen, nicht danach fuer beide.
        write_branch = branch[branch.index("else:"):]
        before_else = branch[:branch.index("else:")]
        assert "_upsert(" in write_branch, "der Schreibvorgang gehoert in den else-Zweig."
        assert "_upsert(" not in before_else, (
            "im Absage-Zweig darf _upsert nicht vorkommen — sonst wird trotz "
            "Absage geschrieben."
        )
        assert "_enqueue_entity_extraction(" in write_branch, (
            "die Anreicherung darf nur nach einem Schreibvorgang laufen; nach "
            "einer Absage wuerde sie eine zweite Ablage erzeugen."
        )

    def test_sync_turn_does_not_write_in_a_shared_room(self):
        src = _read(HERMES)
        body = _slice(src, "def sync_turn(", "def _write_loop(", rel=HERMES)

        assert "_sync_room is True or (_sync_room is None and self._has_room_context())" in body, (
            "geteilter ODER unklarer Raum muss vor dem Einreihen erkannt werden."
        )
        assert '"access_level": "private",' in body, (
            "Turn-Eintraege tragen ausserhalb eines geteilten Raums weiter "
            "private."
        )
        assert '_turn_level = "public"' not in body, (
            "die stille Absenkung des Sitzungsprotokolls auf public muss weg sein."
        )
        assert '"access_level": _turn_level' not in body
        assert "shared-room-write-rejected" in body, (
            "die Absage muss dieselbe Kennung nennen wie der TS-Weg."
        )

    def test_both_harnesses_say_the_same_thing(self):
        """Beide Schreibwege: gleiche Kennung, gleiche Felder, keine Senkung."""
        store = _read(STORE)
        hermes = _read(HERMES)

        for name, src in (("store.ts", store), ("__init__.py", hermes)):
            assert "shared-room-write-rejected" in src, (
                f"{name}: die Kennung fehlt — beide Harnesse muessen dieselbe nennen."
            )
            assert "shared_room" in src and "room_unknown" in src, (
                f"{name}: die beiden Gruende shared_room und room_unknown fehlen."
            )
            assert "max_level" in src and "public" in src, (
                f"{name}: die Obergrenze muss in der Antwort stehen."
            )
            assert "requested_level" in src, (
                f"{name}: die angeforderte Stufe muss in der Antwort stehen."
            )

        # Und keine der beiden Stellen senkt mehr still.
        for name, marker in (("store.ts", "levelOrder.indexOf(requestedLevel) > levelOrder.indexOf(roomLevel)"),
                             ("__init__.py", '_write_level = "public"'),
                             ("__init__.py", '_turn_level = "public"')):
            assert marker not in (store if name == "store.ts" else hermes), (
                f"{name}: stille Absenkung gefunden: {marker!r}"
            )

    def test_shared_room_rejection_names_room_ceiling_and_way_out(self):
        src = _read(HERMES)
        helper = _slice(src, "def _shared_room_rejection(", "def _log_movement(", rel=HERMES)

        assert "shared room" in helper, "die Absage muss den Raum als Grund nennen."
        assert 'max_level: public' in helper, "die Obergrenze muss im Text stehen."
        assert "nothing was written" in helper, "die Absage muss sagen, dass nichts gespeichert wurde."
        assert "write it in your own chat" in helper, "der Ausweg muss genannt sein."
        assert '"status": "rejected"' in helper and '"is_error": True' in helper, (
            "die Absage traegt den Fehlervertrag dieses Plugins."
        )


class TestReadCapsAndCaptureDoNotReject:
    """4. Lesedeckel und Capture-Deckel senken nur; beide Schreibwege lehnen ab."""

    def test_the_read_cap_has_no_block_or_throw(self):
        src = _read(PRE_TOOL_GATE)
        cap = _slice(src, "// ── Level of THIS turn", "// ── 1b. PROTECTION RULES",
                     rel=PRE_TOOL_GATE)

        assert "toolCallAccessLevel(cfg.accessLevel, event.toolCallId)" in cap, (
            "der Lesepfad liest die Stufe nur ueber toolCallAccessLevel."
        )
        assert "throw" not in cap
        assert "block: true" not in cap
        assert "isError" not in cap

    def test_the_store_rejects_but_the_capture_skips_without_error(self):
        store_rule = _slice(_read(STORE), "// Write-side room rule", "// Scope normalization",
                            rel=STORE)
        capture_gate = _slice(_read(CAPTURE), "// 0.22.105 (ClawHub",
                              "const lastTurn = getLastTurn", rel=CAPTURE)

        # Der Store-Weg lehnt ab — mit dem Fehlervertrag der Datei, vor jeder
        # Vorarbeit.
        assert "isError: true" in store_rule, "store.ts muss ablehnen, nicht senken."
        assert "throw" not in store_rule, "die Absage ist eine Antwort, kein Wurf."

        # Der Capture-Weg ueberspringt still (return), ohne Wurf und ohne
        # Fehlerantwort; der Text wird weder eingebettet noch geschrieben.
        for name, cap in (("capture.ts", capture_gate),):
            assert "throw" not in cap, f"{name}: der Skip darf nicht werfen."
            assert "isError" not in cap, f"{name}: der Skip ist keine Fehlerantwort."
            assert "return {" not in cap, f"{name}: der Skip ist keine Fehlerantwort."
            assert "return" in cap, f"{name}: der Skip muss vor der Verarbeitung zurueckkehren."

    def test_the_hermes_rejection_is_an_answer_not_an_exception(self):
        """Die Absage im Hermes-Weg ist ein Ergebnis, kein Wurf."""
        src = _read(HERMES)
        helper = _slice(src, "def _shared_room_rejection(", "def _log_movement(", rel=HERMES)

        assert "raise" not in helper, "die Absage darf nicht werfen."
        assert "return {" in helper, "die Absage ist eine Ergebnisantwort."
