/**
 * Regressionstest: Turn-Kontext ist SITZUNGSGEBUNDEN
 * (ClawHub-Audit 14.11.2026, MCP07-3; 0.22.101: frische Owner-Beobachtung)
 *
 * Befund: Die Autorisierung eines Turns lag prozessglobal in einer einzigen
 * Variablen. Bei parallelen oder verschachtelten Laeufen (zwei Chats, ein
 * Cron-Lauf neben einem Gespraech) ueberschrieben sich die Merkmale, und ein
 * Werkzeugaufruf in Sitzung A konnte nach der Stufe von Sitzung B beurteilt
 * werden.
 *
 * Regel seit 1.22.4: Das Merkmal liegt in einer Map nach Sitzungsschluessel.
 * `before_tool_call` bindet jeden Werkzeugaufruf an seine Sitzung UND
 * Requester-Identitaet (`bindToolSession`), das Werkzeug liest ausschliesslich
 * das Merkmal DIESER Sitzung. Seit 0.22.101 gilt zusaetzlich: "private" nur
 * mit frischer, sendergebundener Owner-Beobachtung desselben Raums; fehlende
 * oder abweichende Identitaet, ungebundene Aufrufe und abgelaufene Merkmale
 * ergeben "public".
 *
 * Geprueft wird:
 *   a) zwei parallele Sitzungen mit unterschiedlicher Stufe stoeren sich nicht
 *   b) ein ungebundener Aufruf erbt NICHTS von einer privaten Sitzung
 *   c) ein abgelaufenes Merkmal kappt nur seine eigene Sitzung
 *   d) ohne Sitzungsschluessel wird kein Merkmal gespeichert
 *   e) Ende-zu-Ende: nexus_search fragt je Aufruf die Stufe SEINER Sitzung ab
 *   f) die Regel selbst
 */
import assert from "node:assert"
import { register } from "node:module"
import { mkdtempSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"

register("./_typebox-test-loader.mjs", import.meta.url)

const SANDBOX = mkdtempSync(join(tmpdir(), "nexus-turn-sessions-"))
process.env.NEXUS_AGENT_SELFTEST = "1"
process.env.NEXUS_CAPTURE_QUEUE_FILE = join(SANDBOX, "capture-retry-queue.jsonl")

const {
  setTurnContext,
  getTurnContext,
  resetTurnContext,
  bindToolSession,
  sessionKeyForToolCall,
  toolAccessLevel,
  toolCallAccessLevel,
  resolveReadLevel,
  TURN_MARKER_TTL_MS,
} = await import("./lib/turn-context.ts")
const { resetRoomState } = await import("./lib/room-state.ts")
const { registerSearchTool } = await import("./tools/search.ts")
const { grantPrivateTurn, resetTurnAuth } = await import("./_test-turn-auth.mjs")

let failed = 0
const t = (name, fn) =>
  Promise.resolve()
    .then(fn)
    .then(() => console.log("PASS ", name))
    .catch((e) => {
      failed++
      console.log("FAIL ", name, "—", e?.message ?? String(e))
    })

// ── a) zwei parallele Sitzungen ───────────────────────────────────────────

await t("a) zwei Sitzungen mit unterschiedlicher Stufe stoeren sich nicht", () => {
  resetTurnAuth()

  // Sitzung A: Gruppen-Turn, Raum NICHT freigegeben → public.
  grantPrivateTurn("session-a", "call-a", { isGroup: true, approved: false })
  // Sitzung B: Direktchat mit frischer Owner-Beobachtung → cfg-Stufe.
  grantPrivateTurn("session-b", "call-b")

  assert.strictEqual(toolCallAccessLevel("private", "call-a"), "public", "A bleibt public")
  assert.strictEqual(toolCallAccessLevel("private", "call-b"), "private", "B behaelt die cfg-Stufe")

  // Und in der Gegenprobe: A zuerst gesetzt, B danach — A darf sich nicht
  // veraendert haben (genau das war der prozessglobale Fehler).
  assert.strictEqual(toolCallAccessLevel("private", "call-a"), "public")
  assert.strictEqual(getTurnContext("session-a")?.isGroup, true)
  assert.strictEqual(getTurnContext("session-b")?.isGroup, false)
})

// ── b) ungebundener Aufruf ────────────────────────────────────────────────

await t("b) ungebundener Aufruf erbt nichts von einer privaten Sitzung", () => {
  resetTurnAuth()
  grantPrivateTurn("privat", "call-privat")

  assert.strictEqual(toolCallAccessLevel("private", "call-privat"), "private")
  assert.strictEqual(
    toolCallAccessLevel("private", "call-unbekannt"),
    "public",
    "ohne Bindung kein Zugriff auf die zuletzt gesehene Stufe",
  )
  assert.strictEqual(toolCallAccessLevel("private", ""), "public")
  assert.strictEqual(toolCallAccessLevel("private", undefined), "public")
  assert.strictEqual(sessionKeyForToolCall("call-unbekannt"), undefined)
})

// ── b2) falsche Identitaet an der Tool-Grenze ─────────────────────────────

await t("b2) Bindung mit abweichendem Sender/Plattform → public", () => {
  resetTurnAuth()
  grantPrivateTurn("session-id", undefined)

  bindToolSession("call-falscher-sender", "session-id", {
    channelId: "telegram",
    accountId: "",
    senderId: "fremder",
  })
  assert.strictEqual(toolCallAccessLevel("private", "call-falscher-sender"), "public")

  bindToolSession("call-falsche-plattform", "session-id", {
    channelId: "discord",
    accountId: "",
    senderId: "owner-1",
  })
  assert.strictEqual(toolCallAccessLevel("private", "call-falsche-plattform"), "public")

  bindToolSession("call-ohne-identitaet", "session-id")
  assert.strictEqual(toolCallAccessLevel("private", "call-ohne-identitaet"), "public")

  bindToolSession("call-passend", "session-id", {
    channelId: "telegram",
    accountId: "",
    senderId: "owner-1",
  })
  assert.strictEqual(toolCallAccessLevel("private", "call-passend"), "private")
})

// ── c) abgelaufenes Merkmal ───────────────────────────────────────────────

await t("c) abgelaufenes Merkmal kappt nur seine eigene Sitzung", () => {
  resetTurnAuth()
  const alt = Date.now() - TURN_MARKER_TTL_MS
  grantPrivateTurn("alt", "call-alt", { markerAt: alt })
  grantPrivateTurn("frisch", "call-frisch")

  assert.strictEqual(toolCallAccessLevel("private", "call-alt"), "public")
  assert.strictEqual(toolCallAccessLevel("private", "call-frisch"), "private")
  assert.strictEqual(getTurnContext("alt"), null, "abgelaufenes Merkmal ist weg")
  assert.strictEqual(getTurnContext("frisch")?.isGroup, false)
})

// ── d) ohne Sitzungsschluessel ────────────────────────────────────────────

await t("d) ohne Sitzungsschluessel wird kein Merkmal gespeichert", () => {
  resetTurnContext()
  setTurnContext({ isGroup: false, sessionKey: undefined })
  setTurnContext({ isGroup: false, sessionKey: "   " })
  assert.strictEqual(getTurnContext(undefined), null)
  assert.strictEqual(getTurnContext(""), null)
  assert.strictEqual(toolAccessLevel("private"), "public", "ohne Sitzung public")
  assert.strictEqual(toolAccessLevel("private", "   "), "public")
})

// ── e) Ende-zu-Ende mit dem echten Werkzeug ───────────────────────────────

await t("e) nexus_search fragt je Aufruf die Stufe SEINER Sitzung ab", async () => {
  resetTurnAuth()

  const seen = []
  let tool = null
  registerSearchTool(
    { registerTool: (tt) => { tool = tt } },
    { embed: async () => [0.1] },
    {
      search: async (_vector, _limit, level) => {
        seen.push(level)
        return []
      },
    },
    { accessLevel: "private" },
  )
  assert.ok(tool, "nexus_search muss registriert sein")

  // Gruppe (nicht freigegeben) und Direktchat mit Owner-Beobachtung parallel.
  grantPrivateTurn("gruppe", "aufruf-gruppe", { isGroup: true, approved: false })
  grantPrivateTurn("direkt", "aufruf-direkt")

  await tool.execute("aufruf-gruppe", { query: "irgendetwas" })
  await tool.execute("aufruf-direkt", { query: "irgendetwas" })
  await tool.execute("aufruf-ohne-bindung", { query: "irgendetwas" })

  assert.deepStrictEqual(
    seen,
    ["public", "private", "public"],
    `jeder Aufruf muss seine eigene Stufe sehen, war: ${seen.join(" | ")}`,
  )
})

// ── f) die Regel selbst ───────────────────────────────────────────────────

await t("f) resolveReadLevel: ohne frische Owner-Beobachtung immer public", () => {
  assert.strictEqual(resolveReadLevel(true, null, "private", true, false), "public")
  assert.strictEqual(resolveReadLevel(false, null, "private", false, true), "public", "unbekannter Raum")
  assert.strictEqual(resolveReadLevel(false, false, "private", false, false), "public", "keine Owner-Beobachtung")
  assert.strictEqual(resolveReadLevel(false, false, "private", false, true), "private")
  assert.strictEqual(resolveReadLevel(true, false, "private", false, true), "public", "Gruppe nicht freigegeben")
  assert.strictEqual(resolveReadLevel(true, false, "private", true, true), "private")
  assert.strictEqual(resolveReadLevel(true, true, "private", true, true), "public")
})

resetRoomState()
rmSync(SANDBOX, { recursive: true, force: true })
process.exitCode = failed ? 1 : 0
