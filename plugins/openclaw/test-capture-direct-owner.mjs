/**
 * Regressionstest: Auto-Capture in Direktchats nur fuer frisch verifizierte
 * Owner in nicht geteilten Raeumen (0.22.105).
 *
 * ClawHub-Befund (CWE-863/CWE-200): "Automatic Capture Publishes Non-Owner
 * Direct Messages as Public Memories". Der Capture-Hook stufte einen als
 * geteilt erkannten DM-Raum auf access_level "public" hoch und speicherte
 * damit Gespraechstext eines Nicht-Owners oeffentlich durchsuchbar.
 *
 * Geprueft wird am echten Capture-/Recall-/Search-/Queue-Code:
 *  - Nicht-Owner-DM / geteilter Raum -> kein Capture, kein upsert, kein embed,
 *    kein Queue-Eintrag, kein public
 *  - unbekannter Raum, fehlende Owner-Konfiguration, Legacy-Array, fehlende
 *    senderId/channelId, abgelaufene Owner-Beobachtung -> skip (fail-closed)
 *  - verifizierter Owner in nicht geteiltem DM: cfg.accessLevel unveraendert
 *    (private bleibt private; explizit konfiguriertes public bleibt public)
 *  - Provider-/Account-Bindung des Raums
 *  - Gruppen-/leere groupId bleiben skip
 *  - zweiter Nutzerkontext kann den privaten Eintrag nicht ueber Search lesen
 *  - Drain alter public-Session-Eintraege warnt nur, loescht/aendert nichts
 */
import assert from "node:assert"
import { mkdtempSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { register } from "node:module"

const SANDBOX = mkdtempSync(join(tmpdir(), "nexus-capture-owner-"))
process.env.OPENCLAW_STATE_DIR = join(SANDBOX, "openclaw-state")
process.env.NEXUS_CAPTURE_QUEUE_FILE = join(SANDBOX, "capture-retry-queue.jsonl")
process.env.NEXUS_DATA_DIR = join(SANDBOX, "nexus-data")
process.env.NEXUS_AGENT_SELFTEST = "1"

register("./_typebox-test-loader.mjs", import.meta.url)
const { initLogger } = await import("./logger.ts")
const logs = []
initLogger(
  {
    info: (msg) => logs.push(String(msg)),
    warn: (msg) => logs.push(String(msg)),
    error: (msg) => logs.push(String(msg)),
    debug: () => {},
  },
  false,
)
const { buildCaptureHandler } = await import("./hooks/capture.ts")
const { buildMessageReceivedHandler } = await import("./hooks/room-observer.ts")
const { resetRoomState, getRoomState, roomKeyOf } = await import("./lib/room-state.ts")
const { resetTurnContext, bindToolSession } = await import("./lib/turn-context.ts")
const { buildRecallHandler } = await import("./hooks/recall.ts")
const { registerSearchTool } = await import("./tools/search.ts")
const {
  writeQueue,
  queueSize,
  enqueueCapture,
  drainQueue,
  resetQueueRuntimeState,
} = await import("./hooks/capture-retry-queue.ts")

const OWNER = "owner-105"
const STRANGER = "stranger-105"
const SECRET = "VERTRAULICH-105: private Owner-DM darf nicht public werden"
const SECRET2 = "VERTRAULICH-105: zweiter Nutzerkontext darf das nicht lesen"

let failed = 0
const t = (name, fn) =>
  Promise.resolve()
    .then(fn)
    .then(() => console.log("PASS ", name))
    .catch((e) => {
      failed++
      console.log("FAIL ", name, "—", e?.stack ?? String(e))
    })

const clearLogs = () => { logs.length = 0 }
const allLogs = () => logs.join("\n")

async function resetAll() {
  resetRoomState()
  resetTurnContext()
  resetQueueRuntimeState()
  await writeQueue([])
  clearLogs()
}

function fields(chatId, senderId = OWNER, over = {}) {
  return {
    channelId: "telegram",
    accountId: "",
    chatId,
    sessionKey: `session-${chatId}-${senderId}`,
    senderId,
    groupId: null,
    ...over,
  }
}

function captureCtx(f) {
  return {
    trigger: "user",
    messageProvider: f.channelId || "telegram",
    ...f,
  }
}

function observeOwner(cfg, f, senderId = f.senderId, now = Date.now()) {
  buildMessageReceivedHandler(cfg, { now: () => now })(
    { senderId, from: `${f.channelId}:${senderId}` },
    {
      channelId: f.channelId,
      accountId: f.accountId,
      chatId: f.chatId,
      sessionKey: f.sessionKey,
      groupId: f.groupId,
      senderId,
    },
  )
}

function makeCapture(cfg) {
  const upserts = []
  const embeds = []
  const handler = buildCaptureHandler(
    {
      embed: async (text) => {
        embeds.push(text)
        return [0.1, 0.2, 0.3]
      },
    },
    {
      upsert: async (id, _vector, payload) => {
        upserts.push({ id, payload })
        return undefined
      },
    },
    cfg,
  )
  return { handler, upserts, embeds }
}

const captureEvent = (text = SECRET) => ({
  success: true,
  messages: [{ role: "user", content: text }],
})

async function assertSkipped(cfg, ctx, text = SECRET) {
  const { handler, upserts, embeds } = makeCapture(cfg)
  await handler(captureEvent(text), ctx)
  assert.strictEqual(upserts.length, 0, "kein writer.upsert im skip-Pfad")
  assert.strictEqual(embeds.length, 0, "kein embed im skip-Pfad")
  assert.strictEqual(await queueSize(), 0, "kein Queue-Eintrag im skip-Pfad")
  assert.ok(!allLogs().includes(text), "kein Gespraechsinhalt in den Logs")
}

const OWNER_CFG = (accessLevel = "private") => ({
  accessLevel,
  ownerUserIds: { telegram: OWNER },
})

// ── 1. Nicht-Owner-DM / geteilter Raum ─────────────────────────────────────

await t("Nicht-Owner-DM (geteilter Raum) → skip, kein upsert/embed/enqueue/public", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  const f = fields("dm-stranger", STRANGER)
  observeOwner(cfg, f, STRANGER)
  const roomKey = roomKeyOf({ channelId: f.channelId, accountId: f.accountId, chatId: f.chatId, sessionKey: f.sessionKey })
  assert.ok(roomKey)
  assert.strictEqual(getRoomState(roomKey)?.shared, true, "Fremder im DM markiert den Raum als geteilt")
  await assertSkipped(cfg, captureCtx(f))
})

await t("geteilter DM-Raum: auch der Owner danach → skip (kein public-Umweg)", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  const stranger = fields("dm-shared-owner", STRANGER)
  observeOwner(cfg, stranger, STRANGER)
  const owner = { ...stranger, senderId: OWNER, sessionKey: "session-owner-shared" }
  observeOwner(cfg, owner, OWNER)
  const roomKey = roomKeyOf({ channelId: owner.channelId, accountId: owner.accountId, chatId: owner.chatId, sessionKey: owner.sessionKey })
  assert.strictEqual(getRoomState(roomKey)?.shared, true, "geteilter Raum bleibt geteilt")
  await assertSkipped(cfg, captureCtx(owner))
})

// ── 2. Unbekannter Raum / fehlende Konfiguration / fehlende Identitaet ─────

await t("unbekannter Raum (nie beobachtet) → skip", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  await assertSkipped(cfg, captureCtx(fields("dm-never-observed", OWNER)))
})

await t("Nicht-Owner-DM draint auch keine bestehende Retry-Queue", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  await enqueueCapture({
    id: "queued-before-skip-105",
    text: "ALTER-QUEUE-INHALT",
    payload: {
      content: "ALTER-QUEUE-INHALT",
      text: "ALTER-QUEUE-INHALT",
      access_level: "private",
      category: "session",
      source: "openclaw",
      scope: "openclaw",
    },
  })
  const f = fields("dm-stranger-with-queue", STRANGER)
  observeOwner(cfg, f, STRANGER)
  const { handler, upserts, embeds } = makeCapture(cfg)
  await handler(captureEvent(SECRET), captureCtx(f))
  assert.strictEqual(upserts.length, 0, "kein Drain-writer.upsert im skip-Pfad")
  assert.strictEqual(embeds.length, 0, "kein Drain-embed im skip-Pfad")
  assert.strictEqual(await queueSize(), 1, "bestehender Queue-Eintrag bleibt unangetastet")
})

await t("fehlende Owner-Konfiguration → skip (kein Fallback auf ersten Schreiber)", async () => {
  await resetAll()
  const cfg = { accessLevel: "private" }
  const f = fields("dm-no-owner", OWNER)
  observeOwner(cfg, f, OWNER)
  const roomKey = roomKeyOf({ channelId: f.channelId, accountId: f.accountId, chatId: f.chatId, sessionKey: f.sessionKey })
  assert.strictEqual(getRoomState(roomKey)?.shared, true, "ohne Owner zaehlt jeder Mensch als Fremder")
  await assertSkipped(cfg, captureCtx(f))
})

await t("Legacy-Array ownerUserIds → ignoriert und skip (Provider-Map Pflicht)", async () => {
  await resetAll()
  const cfg = { accessLevel: "private", ownerUserIds: [OWNER] }
  const f = fields("dm-legacy-owner-array", OWNER)
  observeOwner(cfg, f, OWNER)
  await assertSkipped(cfg, captureCtx(f))
})

await t("fehlende senderId → skip (auch wenn der Raum frisch owner-beobachtet ist)", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  const f = fields("dm-no-sender", OWNER)
  observeOwner(cfg, f, OWNER)
  await assertSkipped(cfg, captureCtx({ ...f, senderId: "" }))
  const { senderId: _drop, ...withoutSender } = f
  await assertSkipped(cfg, captureCtx(withoutSender))
})

await t("fehlende channelId/channel → skip (kein Raum, keine Owner-Bindung)", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  const f = fields("dm-no-channel", OWNER)
  observeOwner(cfg, f, OWNER)
  const { channelId: _drop, ...withoutChannel } = f
  await assertSkipped(cfg, captureCtx(withoutChannel))
})

await t("abgelaufene Owner-Beobachtung (>120 s) → skip", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  const f = fields("dm-expired-observation", OWNER)
  observeOwner(cfg, f, OWNER, Date.now() - 125_000)
  await assertSkipped(cfg, captureCtx(f))
})

// ── 3. Verifizierter Owner: cfg.accessLevel gilt unveraendert ─────────────

await t("verifizierter Owner, accessLevel private → gespeichert als private, nicht public", async () => {
  await resetAll()
  const cfg = OWNER_CFG("private")
  const f = fields("dm-owner-private", OWNER)
  observeOwner(cfg, f, OWNER)
  const { handler, upserts, embeds } = makeCapture(cfg)
  await handler(captureEvent(SECRET), captureCtx(f))
  assert.strictEqual(embeds.length, 1, "ein Embed fuer den zugelassenen Owner-Capture")
  assert.strictEqual(upserts.length, 1, "genau ein upsert")
  assert.strictEqual(upserts[0].payload.access_level, "private", "private bleibt private (kein public-Downgrade)")
  assert.notStrictEqual(upserts[0].payload.access_level, "public")
  assert.ok(String(upserts[0].payload.content).includes(SECRET))
  assert.strictEqual(upserts[0].payload.category, "session")
  assert.strictEqual(upserts[0].payload.source, "openclaw")
  assert.strictEqual(await queueSize(), 0)
})

await t("verifizierter Owner, accessLevel public (explizit) → gespeichert als public", async () => {
  await resetAll()
  const cfg = OWNER_CFG("public")
  const f = fields("dm-owner-public", OWNER)
  observeOwner(cfg, f, OWNER)
  const { handler, upserts } = makeCapture(cfg)
  await handler(captureEvent("Oeffentlich konfigurierter Owner-DM-Capture"), captureCtx(f))
  assert.strictEqual(upserts.length, 1)
  assert.strictEqual(upserts[0].payload.access_level, "public", "explizites public des Owners bleibt erlaubt")
})

await t("Account-Bindung: gleicher Chat/Sender in anderem accountId → skip", async () => {
  await resetAll()
  const cfg = { accessLevel: "private", ownerUserIds: { telegram: OWNER } }
  const fA = fields("dm-account-bound", OWNER, { accountId: "acct-a" })
  observeOwner(cfg, fA, OWNER)
  const a = makeCapture(cfg)
  await a.handler(captureEvent(SECRET), captureCtx(fA))
  assert.strictEqual(a.upserts.length, 1)
  const fB = { ...fA, accountId: "acct-b", sessionKey: "session-acct-b" }
  const b = makeCapture(cfg)
  await b.handler(captureEvent(SECRET), captureCtx(fB))
  assert.strictEqual(b.upserts.length, 0, "anderer Account ist ein anderer Raum")
  assert.strictEqual(b.embeds.length, 0)
})

await t("Provider-Bindung: gleicher senderId/chatId auf discord ohne discord-Owner → skip", async () => {
  await resetAll()
  const cfg = { accessLevel: "private", ownerUserIds: { telegram: OWNER } }
  const fTg = fields("dm-provider-bound", OWNER, { channelId: "telegram" })
  observeOwner(cfg, fTg, OWNER)
  const discord = { ...fTg, channelId: "discord", sessionKey: "session-discord" }
  await assertSkipped(cfg, captureCtx(discord))
})

// ── 4. Gruppen-/leere groupId bleiben skip ─────────────────────────────────

await t("Gruppen-Turn (groupId gesetzt) → skip trotz Owner-Konfiguration", async () => {
  await resetAll()
  const cfg = { accessLevel: "private", ownerUserIds: { telegram: OWNER } }
  const f = fields("group-105", OWNER, { groupId: "-1001234" })
  observeOwner(cfg, f, OWNER)
  await assertSkipped(cfg, captureCtx(f))
})

await t("leere groupId (fail-closed Gruppe) → skip", async () => {
  await resetAll()
  const cfg = { accessLevel: "private", ownerUserIds: { telegram: OWNER } }
  const f = fields("blank-group-105", OWNER, { groupId: "" })
  observeOwner(cfg, f, OWNER)
  await assertSkipped(cfg, captureCtx(f))
})

// ── 5. Zweiter Nutzerkontext kann privaten Eintrag nicht lesen ────────────

await t("Abruf: Owner-Kontext liest privat, zweiter Nutzerkontext sieht public/leer", async () => {
  await resetAll()
  const cfg = {
    accessLevel: "private",
    maxRecallResults: 5,
    scope: "",
    privateRooms: [],
    ownerUserIds: { telegram: OWNER },
  }
  const ownerFields = fields("dm-read-isolation", OWNER)
  observeOwner(cfg, ownerFields, OWNER)

  // Der Recall-Hook setzt den Sitzungs-Marker aus der frischen Owner-Beobachtung.
  await buildRecallHandler(
    { embed: async () => [0.1] },
    { search: async () => [] },
    cfg,
  )({ prompt: "was weiss ich ueber das projekt" }, captureCtx(ownerFields))

  const seenLevels = []
  let searchTool = null
  registerSearchTool(
    { registerTool: (tt) => { searchTool = tt } },
    { embed: async () => [0.1, 0.2] },
    {
      // Simuliert die serverseitige Stufenfilterung: private nur bei private.
      search: async (_vector, _limit, level) => {
        seenLevels.push(level)
        if (level !== "private") return []
        return [{
          id: "mem-private-105",
          text: SECRET2,
          score: 0.9,
          category: "session",
          access_level: "private",
        }]
      },
    },
    cfg,
  )
  assert.ok(searchTool)

  bindToolSession("call-owner-read", ownerFields.sessionKey, {
    channelId: ownerFields.channelId,
    accountId: ownerFields.accountId,
    senderId: OWNER,
  })
  const ownerRes = await searchTool.execute("call-owner-read", { query: "geheim" })
  assert.ok(ownerRes.content[0].text.includes(SECRET2), "Owner-Kontext darf den privaten Eintrag lesen")
  assert.strictEqual(seenLevels[seenLevels.length - 1], "private")

  // Zweiter Nutzerkontext schreibt im selben Raum (Raum wird geteilt) und
  // bekommt einen eigenen, oeffentlichen Turn-Marker.
  const strangerFields = {
    ...ownerFields,
    senderId: STRANGER,
    sessionKey: "session-stranger-read",
  }
  observeOwner(cfg, strangerFields, STRANGER)
  await buildRecallHandler(
    { embed: async () => [0.1] },
    { search: async () => [] },
    cfg,
  )({ prompt: "was weiss ich ueber das projekt" }, captureCtx(strangerFields))
  bindToolSession("call-stranger-read", strangerFields.sessionKey, {
    channelId: strangerFields.channelId,
    accountId: strangerFields.accountId,
    senderId: STRANGER,
  })
  const strangerRes = await searchTool.execute("call-stranger-read", { query: "geheim" })
  assert.ok(!strangerRes.content[0].text.includes(SECRET2), "zweiter Nutzerkontext darf privat nicht lesen")
  assert.strictEqual(seenLevels[seenLevels.length - 1], "public")

  const unboundRes = await searchTool.execute("call-unbound-read", { query: "geheim" })
  assert.ok(!unboundRes.content[0].text.includes(SECRET2), "ungebundener Kontext darf privat nicht lesen")
  assert.strictEqual(seenLevels[seenLevels.length - 1], "public")
})

// ── 6. Bestehende Queue: alte public-Session nur warnen, nicht loeschen ───

await t("Drain alter public-openclaw-session: Warnung ohne Inhalt, Eintrag bleibt unveraendert", async () => {
  await resetAll()
  await enqueueCapture({
    id: "legacy-public-105",
    text: SECRET2,
    payload: {
      text: SECRET2,
      content: SECRET2,
      access_level: "public",
      category: "session",
      source: "openclaw",
      scope: "openclaw",
    },
  })
  clearLogs()
  const restored = []
  const n = await drainQueue(
    async (id, _vec, payload) => { restored.push({ id, payload }) },
    async () => [0.1, 0.2],
  )
  assert.strictEqual(n, 1, "alter Eintrag wird wiederhergestellt, nicht still geloescht")
  assert.strictEqual(restored[0].id, "legacy-public-105")
  assert.strictEqual(restored[0].payload.access_level, "public", "Payload bleibt unveraendert")
  assert.ok(allLogs().includes("legacy public openclaw session entry"), "Warnung fuer Alt-eintrag muss erscheinen")
  assert.ok(!allLogs().includes(SECRET2), "Warnung darf keinen Gespraechsinhalt loggen")
})

rmSync(SANDBOX, { recursive: true, force: true })
if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
