/**
 * Regressionstest: Gruppen-Gates und Eigentuemer-Kennungen
 *
 * Die Kanal-Freigabe (`privateGroupIds`) ist am 07.11.2026 verworfen worden —
 * die Autoren-Erkennung (lib/room-state.ts + `ownerUserIds`) ersetzt sie.
 * Dieser Test haelt fest, was davon bleibt:
 *
 *   f) `ownerUserIds`: Strings und Nummern, getrimmt, Blanks/Duplikate raus.
 *   f2) Default leer; Nicht-Array (Config-Tippfehler) → leer.
 *   f4) Schema (Manifest UND nexusConfigSchema) deklariert ownerUserIds als Array.
 *   a) Gruppen-Turn ohne Beobachtung → "public" (fail-closed).
 *   b) Gruppen-Turn → Werkzeug-Merkmal isGroup=true.
 *   c) Ohne (frisches) Merkmal bleibt es "public" — fail-closed.
 *   d4) Einzelchat → cfg.accessLevel wie bisher.
 *   e) CAPTURE bleibt in JEDEM Gruppen-Turn gesperrt.
 *
 * Kein Qdrant, kein Netz: Clients sind Stubs.
 */
import assert from "node:assert"
import { register } from "node:module"
import { mkdtempSync, readFileSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"

register("./_typebox-test-loader.mjs", import.meta.url)

// Sandbox VOR jedem Modul-Import: Capture-Queue, Self-Check-Datenverzeichnis und
// der Update-Check-Cache (HOME) duerfen nie im echten Home landen.
const SANDBOX = mkdtempSync(join(tmpdir(), "nexus-private-groups-"))
process.env.NEXUS_CAPTURE_QUEUE_FILE = join(SANDBOX, "capture-retry-queue.jsonl")
process.env.NEXUS_AGENT_SELFTEST = "1"
const REAL_HOME = process.env.HOME
process.env.HOME = SANDBOX

const { parseConfig, nexusConfigSchema } = await import("./lib/config.ts")
const { resetTurnContext, getTurnContext, toolAccessLevel } = await import(
  "./lib/turn-context.ts"
)
const { buildRecallHandler } = await import("./hooks/recall.ts")
const { buildMessageReceivedHandler } = await import("./hooks/room-observer.ts")
const { buildCaptureHandler } = await import("./hooks/capture.ts")
const { registerSearchTool } = await import("./tools/search.ts")
const { initLogger } = await import("./logger.ts")
const { resetOwnerWarnings } = await import("./lib/owner.ts")

const warns = []
initLogger(
  { info() {}, warn: (msg) => warns.push(String(msg)), error() {}, debug() {} },
  false,
)

let failed = 0
const t = (name, fn) =>
  Promise.resolve()
    .then(fn)
    .then(() => console.log("PASS ", name))
    .catch((e) => {
      failed++
      console.log("FAIL ", name, "—", e?.message ?? String(e))
    })

/** Synthetische IDs — echte Deploy-IDs gehoeren nicht ins Repo. */
const GROUP = "777001"
const OTHER = "777002"

const cfgFor = (over = {}) => ({
  accessLevel: "private",
  maxRecallResults: 5,
  scope: "",
  ...over,
})

/** Recall-Handler mit Stub-Client: zeichnet auf, mit WELCHER Stufe gesucht wird. */
async function recallLevels(cfg, ctx, prompt = "was weiss ich ueber das projekt") {
  const levels = []
  const handler = buildRecallHandler(
    { embed: async () => [0.1] },
    {
      search: async (_vector, _limit, level) => {
        levels.push(level)
        return []
      },
    },
    cfg,
  )
  await handler({ prompt }, ctx)
  return levels
}

// ── f) Normalisierung ──────────────────────────────────────────────────────

await t("f) ownerUserIds: Provider-Map, Nummern/Strings getrimmt, Ungueltiges raus", () => {
  const ids = parseConfig({
    ownerUserIds: {
      telegram: 777001,
      " Discord ": " 777002 ",
      "bad key": "777003",
      slack: "  ",
      matrix: null,
      signal: true,
      irc: {},
    },
  }).ownerUserIds
  assert.deepStrictEqual(ids, { telegram: "777001", discord: "777002" })
})

await t("f2) ownerUserIds: Default {}, Nicht-Objekt → {} (Eigentuemer unbekannt)", () => {
  assert.deepStrictEqual(parseConfig({}).ownerUserIds, {})
  assert.deepStrictEqual(parseConfig({ ownerUserIds: "777001" }).ownerUserIds, {})
  assert.deepStrictEqual(parseConfig({ ownerUserIds: 777001 }).ownerUserIds, {})
})

await t("f3) Legacy-Array ownerUserIds → ignoriert, einmalige Warnung, fail-closed", () => {
  resetOwnerWarnings()
  warns.length = 0
  const cfg = parseConfig({ ownerUserIds: ["777001", "777002"] })
  assert.deepStrictEqual(cfg.ownerUserIds, {}, "flache Liste darf nicht global gelten")
  assert.strictEqual(warns.length, 1, "genau eine Migrationswarnung")
  assert.match(warns[0], /provider map/i)
  parseConfig({ ownerUserIds: ["777003"] })
  assert.strictEqual(warns.length, 1, "Warnung nur einmal pro Prozess")
})

// ── f4) Schema ─────────────────────────────────────────────────────────────

await t("f4) Schema deklariert ownerUserIds als Provider-Objekt (Code UND Manifest)", () => {
  const props = nexusConfigSchema?.jsonSchema?.properties
  assert.ok(props?.ownerUserIds, "properties.ownerUserIds fehlt")
  assert.strictEqual(props.ownerUserIds.type, "object")
  assert.ok(props.ownerUserIds.additionalProperties, "additionalProperties (IDs) fehlt")

  const manifest = JSON.parse(
    readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"),
  )
  const declared = manifest?.configSchema?.properties?.ownerUserIds
  assert.ok(declared, "configSchema.properties.ownerUserIds fehlt")
  assert.strictEqual(declared.type, "object")
})

// ── a) Gruppen-Turn ohne Beobachtung → public ──────────────────────────────

await t("a) Gruppen-Turn ohne Beobachtung → Recall fragt 'public'", async () => {
  for (const groupId of [GROUP, Number(GROUP), `  ${GROUP}  `]) {
    resetTurnContext()
    const levels = await recallLevels(cfgFor(), { trigger: "user", groupId })
    assert.deepStrictEqual(
      levels,
      ["public"],
      `groupId=${JSON.stringify(groupId)} muss gecappt bleiben`,
    )
  }
})

// ── b) Gruppen-Turn wirkt auf die Werkzeuge (Turn-Merkmal) ─────────────────

await t("b) Gruppen-Turn → Werkzeug-Merkmal isGroup=true", async () => {
  resetTurnContext()
  await recallLevels(cfgFor(), { trigger: "user", groupId: GROUP, sessionKey: "grp-1" })
  // Seit 1.22.4 ist das Merkmal sitzungsgebunden (ClawHub-Audit MCP07-3).
  const marker = getTurnContext("grp-1")
  assert.ok(marker, "Merkmal muss gesetzt sein")
  assert.strictEqual(marker.isGroup, true, "Gruppen-Turn bleibt eine Gruppe")
  assert.strictEqual(toolAccessLevel("private", "grp-1"), "public", "Werkzeug sieht nur 'public'")
  assert.strictEqual(getTurnContext("andere-sitzung"), null, "fremde Sitzung sieht kein Merkmal")
})

await t("b2) Gruppen-Turn → nexus_search fragt wirklich 'public'", async () => {
  resetTurnContext()
  await recallLevels(cfgFor(), { trigger: "user", groupId: GROUP })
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
    cfgFor(),
  )
  assert.ok(tool, "nexus_search muss registriert sein")
  const res = await tool.execute("t", { query: "irgendetwas" })
  assert.ok(!res.isError, "Suche darf nicht fehlschlagen")
  assert.deepStrictEqual(seen, ["public"], `Werkzeug muss cappen, war: ${seen[0]}`)
})

// ── c) ohne Merkmal bleibt es fail-closed ──────────────────────────────────

await t("c) kein Merkmal → 'public'", async () => {
  resetTurnContext()
  assert.strictEqual(toolAccessLevel("private"), "public")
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
    cfgFor(),
  )
  await tool.execute("t", { query: "irgendetwas" })
  assert.deepStrictEqual(seen, ["public"], "ohne Merkmal darf nichts durch")
})

// ── d) Einzelchat ──────────────────────────────────────────────────────────

await t("d4) Einzelchat mit frischer Owner-Beobachtung → cfg-Stufe", async () => {
  resetTurnContext()
  const cfg = cfgFor({ ownerUserIds: { telegram: GROUP } })
  buildMessageReceivedHandler(cfg)(
    { senderId: GROUP, from: `telegram:${GROUP}`, content: "hallo" },
    { channelId: "telegram", conversationId: "dm-chat-4", sessionKey: "dm-4", senderId: GROUP },
  )
  const levels = await recallLevels(cfg, {
    trigger: "user",
    groupId: null,
    chatId: "dm-chat-4",
    channelId: "telegram",
    senderId: GROUP,
    sessionKey: "dm-4",
  })
  assert.deepStrictEqual(levels, ["private"])
  assert.strictEqual(getTurnContext("dm-4")?.isGroup, false)
})

await t("d4b) Einzelchat ohne Beobachtung → 'public' (0.22.101, auch mit Owner)", async () => {
  resetTurnContext()
  const levels = await recallLevels(cfgFor({ ownerUserIds: { telegram: GROUP } }), {
    trigger: "user",
    groupId: null,
    sessionKey: "dm-4b",
    channelId: "telegram",
    senderId: GROUP,
    chatId: "dm-chat-4b",
  })
  assert.deepStrictEqual(levels, ["public"], "ohne frische Beobachtung bleibt ein DM public")
})

await t("d4c) Einzelchat ohne bekannten Eigentuemer → 'public' (Audit MCP07-1)", async () => {
  // Ohne ownerUserIds und ohne owner.json kann das Plugin seinen Besitzer nicht
  // von einem Fremden unterscheiden — dann wird nirgends etwas Privates geliefert.
  resetTurnContext()
  const levels = await recallLevels(cfgFor(), {
    trigger: "user",
    groupId: null,
    sessionKey: "dm-4c",
    channelId: "telegram",
    senderId: GROUP,
    chatId: "dm-chat-4c",
  })
  assert.deepStrictEqual(levels, ["public"], "ohne Eigentuemer bleibt alles public")
})

await t("d5) leere Gruppen-ID → Gruppe (fail-closed)", async () => {
  resetTurnContext()
  const levels = await recallLevels(cfgFor(), {
    trigger: "user",
    groupId: "",
    sessionKey: "leer-5",
  })
  assert.deepStrictEqual(levels, ["public"])
  assert.strictEqual(getTurnContext("leer-5")?.isGroup, true)
})

// ── e) Capture bleibt gesperrt ─────────────────────────────────────────────

function captureHandler(cfg) {
  const upserts = []
  const handler = buildCaptureHandler(
    { embed: async () => [0.1] },
    {
      upsert: async (id, _vector, payload) => {
        upserts.push({ id, payload })
      },
    },
    cfg,
  )
  return { handler, upserts }
}

const captureEvent = (text) => ({
  success: true,
  messages: [{ role: "user", content: text }],
})

await t("e) Gruppen-Turn → Capture bleibt gesperrt (Regression)", async () => {
  const { handler, upserts } = captureHandler(cfgFor({ ownerUserIds: { telegram: GROUP } }))
  await handler(captureEvent("Kanalinhalt mit Agenten-Geruell, gehoert nicht ins Gedaechtnis"), {
    trigger: "user",
    messageProvider: "telegram",
    groupId: GROUP,
  })
  assert.strictEqual(upserts.length, 0, "ein Gruppen-Turn darf NICHT gecaptured werden")
})

await t("e2) fremder Kanal → Capture gesperrt (unveraendert)", async () => {
  const { handler, upserts } = captureHandler(cfgFor())
  await handler(captureEvent("Fremder Gruppeninhalt, darf nie ins private Gedaechtnis"), {
    trigger: "user",
    messageProvider: "telegram",
    groupId: OTHER,
  })
  assert.strictEqual(upserts.length, 0)
})

await t("e3) Einzelchat mit frisch verifiziertem Owner → Capture speichert private (0.22.105)", async () => {
  const cfg = cfgFor({ ownerUserIds: { telegram: GROUP } })
  const dmFields = {
    channelId: "telegram",
    accountId: "",
    chatId: "dm-chat-e3",
    sessionKey: "dm-e3",
    senderId: GROUP,
    groupId: null,
  }
  buildMessageReceivedHandler(cfg)(
    { senderId: GROUP, from: `telegram:${GROUP}`, content: "hallo" },
    { ...dmFields },
  )
  const { handler, upserts } = captureHandler(cfg)
  await handler(captureEvent("DM-Nachricht fuer das private Gedaechtnis des Eigentuemers"), {
    trigger: "user",
    messageProvider: "telegram",
    ...dmFields,
  })
  assert.strictEqual(upserts.length, 1, "verifizierter Owner-DM muss weiterhin gespeichert werden")
  assert.strictEqual(upserts[0].payload.access_level, "private")
})

process.env.HOME = REAL_HOME
rmSync(SANDBOX, { recursive: true, force: true })
process.exitCode = failed ? 1 : 0
