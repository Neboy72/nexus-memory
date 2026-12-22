/**
 * Regressionstest: Loeschen nur durch frisch verifizierten, sendergebundenen
 * Owner (ClawHub-Scan 0.22.101/0.22.102, CWE-862: "Public memory visibility
 * also authorizes deletion in multi-user gateways").
 *
 * Gepinnt wird:
 *  - frischer Owner darf per ID und per Query loeschen, auch wenn die
 *    Lesestufe des Aufrufs nur "public" ist (Trennung von Sichtbarkeit und
 *    Loeschberechtigung);
 *  - jeder nicht verifizierte Aufruf wird mit isError abgewiesen, BEVOR ein
 *    Qdrant-Lookup, eine Suche, ein Embed, ein Delete oder ein Queue-Zugriff
 *    stattfindet:
 *      fehlende/leere callId, ungebundene callId, abgelaufene Bindung,
 *      fehlender/abgelaufener Marker, Identitaets-Mismatch
 *      (channel/account/sender), ownerVerified=false, veraltete Beobachtung
 *      (> 120 s), geteilter Raum, fehlender roomKey, fehlender senderId;
 *  - zusaetzliche Gates bleiben: private Erinnerung ausserhalb der
 *    Sichtbarkeitsstufe wird trotz Owner abgewiesen, Schutzregeln
 *    (category === "rule") bleiben unloeschbar.
 */
import assert from "node:assert"
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { register } from "node:module"

register("./_typebox-test-loader.mjs", import.meta.url)

const SANDBOX = mkdtempSync(join(tmpdir(), "nexus-forget-owner-"))
const QUEUE = join(SANDBOX, "capture-retry-queue.jsonl")
process.env.NEXUS_CAPTURE_QUEUE_FILE = QUEUE
process.env.NEXUS_AGENT_SELFTEST = "1"
writeFileSync(QUEUE, "", "utf8")

const { registerForgetTool } = await import("./tools/forget.ts")
const {
  TURN_MARKER_TTL_MS,
  bindToolSession,
  setTurnContext,
} = await import("./lib/turn-context.ts")
const { observeAuthor } = await import("./lib/room-state.ts")
const {
  TEST_OWNER,
  grantPrivateTurn,
  resetTurnAuth,
} = await import("./_test-turn-auth.mjs")

let failed = 0
const t = async (name, fn) => {
  try {
    await Promise.race([
      Promise.resolve().then(fn),
      new Promise((_, rej) => setTimeout(() => rej(new Error("timeout: test hing 10s")), 10000)),
    ])
    console.log("PASS ", name)
  } catch (e) {
    failed++
    console.log("FAIL ", name, "—", (e && e.stack) || String(e))
  }
}

const text = (res) => res?.content?.[0]?.text ?? ""

function seedQueue(textValue, id) {
  writeFileSync(
    QUEUE,
    JSON.stringify({ id, payload: { text: textValue, category: "fact" } }) + "\n",
    "utf8",
  )
}

function readQueue() {
  return readFileSync(QUEUE, "utf8")
}

function makeTool({
  points = {},
  results = [],
  cfg = {},
} = {}) {
  let tool
  const calls = { embed: [], lookup: [], search: [], delete: [] }
  const api = { registerTool: (tt) => { tool = tt } }
  registerForgetTool(
    api,
    {
      embed: async (query) => {
        calls.embed.push(query)
        return [0.1, 0.2]
      },
    },
    {
      scrollPointStrict: async (id) => {
        calls.lookup.push(id)
        const p = points[id]
        return p === undefined ? null : { id, payload: p }
      },
      searchByVector: async (vector, limit, accessLevel) => {
        calls.search.push({ vector, limit, accessLevel })
        return results
      },
      delete: async (id) => {
        calls.delete.push(id)
      },
    },
    { accessLevel: "public", scope: "default", forgetMinScore: 0.5, ...cfg },
  )
  if (!tool) throw new Error("registerForgetTool hat KEIN Tool registriert")
  return { tool, calls }
}

const PUBLIC_POINT = {
  text: "oeffentliche Erinnerung",
  access_level: "public",
  category: "fact",
  scope: "default",
}
const PUBLIC_RESULT = {
  id: "mem-public",
  text: "oeffentliche Erinnerung",
  score: 0.99,
  category: "fact",
  access_level: "public",
  scope: "default",
}

function assertRefused(label, res, calls, queueBefore) {
  assert.strictEqual(
    res?.isError,
    true,
    `${label}: isError erwartet, bekam ${JSON.stringify(res)?.slice(0, 240)}`,
  )
  assert.match(
    text(res),
    /Delete refused: only the verified owner can forget memories\./i,
    `${label}: falsche Absage: ${text(res)}`,
  )
  assert.deepStrictEqual(calls.embed, [], `${label}: kein embed`)
  assert.deepStrictEqual(calls.lookup, [], `${label}: kein scrollPointStrict`)
  assert.deepStrictEqual(calls.search, [], `${label}: kein searchByVector`)
  assert.deepStrictEqual(calls.delete, [], `${label}: kein delete`)
  assert.strictEqual(readQueue(), queueBefore, `${label}: Queue darf nicht angefasst werden`)
}

const SESSION = "forget-owner"

// ── Erlaubt: frischer Owner, auch bei cfg.accessLevel "public" ─────────────

await t("Owner by ID (cfg=public, oeffentlicher Eintrag) → loescht und raeumt Queue", async () => {
  resetTurnAuth()
  seedQueue("Owner memory", "mem-owner-id")
  grantPrivateTurn(SESSION, "call-owner-id")
  const { tool, calls } = makeTool({
    points: { "mem-owner-id": { ...PUBLIC_POINT, text: "Owner memory" } },
    cfg: { accessLevel: "public" },
  })
  const res = await tool.execute("call-owner-id", { memoryId: "mem-owner-id" })
  assert.notStrictEqual(res?.isError, true, text(res))
  assert.match(text(res), /Memory forgotten/i)
  assert.deepStrictEqual(calls.lookup, ["mem-owner-id"])
  assert.deepStrictEqual(calls.delete, ["mem-owner-id"])
  assert.ok(!readQueue().includes("mem-owner-id"), "Queue-Eintrag muss entfernt sein")
})

await t("Owner by query (cfg=public) → sucht mit public, loescht und raeumt Queue", async () => {
  resetTurnAuth()
  seedQueue("Owner query memory", "mem-owner-query")
  grantPrivateTurn(SESSION, "call-owner-query")
  const { tool, calls } = makeTool({
    points: {
      "mem-owner-query": { ...PUBLIC_POINT, text: "Owner query memory" },
    },
    results: [{ ...PUBLIC_RESULT, id: "mem-owner-query", text: "Owner query memory" }],
    cfg: { accessLevel: "public" },
  })
  const res = await tool.execute("call-owner-query", { query: "Owner query memory" })
  assert.notStrictEqual(res?.isError, true, text(res))
  assert.match(text(res), /Forgot:/i)
  assert.deepStrictEqual(calls.embed, ["Owner query memory"])
  assert.strictEqual(calls.search.length, 1)
  assert.strictEqual(calls.search[0].accessLevel, "public", "cfg.accessLevel public muss durchgereicht werden")
  assert.deepStrictEqual(calls.lookup, ["mem-owner-query"])
  assert.deepStrictEqual(calls.delete, ["mem-owner-query"])
  assert.ok(!readQueue().includes("mem-owner-query"), "Queue-Eintrag muss entfernt sein")
})

// ── Abgewiesen: Bindung / Marker / Identitaet / Beobachtung ────────────────

await t("fehlende oder leere callId → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  grantPrivateTurn(SESSION, "call-bound")
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  for (const callId of ["", "   "]) {
    seedQueue("public queue", "mem-queue")
    const before = readQueue()
    const res = await tool.execute(callId, { memoryId: "mem-public" })
    assertRefused(`callId=${JSON.stringify(callId)}`, res, calls, before)
  }
})

await t("ungebundene callId → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  grantPrivateTurn(SESSION, "call-bound")
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-unbound", { memoryId: "mem-public" })
  assertRefused("ungebunden", res, calls, before)
})

await t("abgelaufene Bindung (>120 s) → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  const now = Date.now()
  grantPrivateTurn(SESSION, "call-expired-bind", {
    now,
    bindAt: now - TURN_MARKER_TTL_MS - 1000,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-expired-bind", { query: "oeffentliche Erinnerung" })
  assertRefused("abgelaufene Bindung", res, calls, before)
})

await t("fehlender Marker → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  bindToolSession("call-no-marker", "session-ohne-marker", {
    channelId: "telegram",
    accountId: "",
    senderId: TEST_OWNER,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({
    points: { "mem-public": PUBLIC_POINT },
    results: [PUBLIC_RESULT],
  })
  const res = await tool.execute("call-no-marker", { query: "oeffentliche Erinnerung" })
  assertRefused("fehlender Marker", res, calls, before)
})

await t("abgelaufener Marker (>120 s) → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  const info = grantPrivateTurn(SESSION, "call-expired-marker")
  // Marker kuenstlich altern, Bindung bleibt frisch.
  setTurnContext({
    isGroup: false,
    sessionKey: SESSION,
    at: info.now - TURN_MARKER_TTL_MS - 1000,
    shared: false,
    approved: false,
    ownerVerified: true,
    roomKey: info.roomKey,
    channelId: info.channelId,
    accountId: info.accountId,
    senderId: info.senderId,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-expired-marker", { memoryId: "mem-public" })
  assertRefused("abgelaufener Marker", res, calls, before)
})

await t("Identitaets-Mismatch channel → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  grantPrivateTurn(SESSION, undefined, {
    channelId: "telegram",
    accountId: "acct-a",
    senderId: TEST_OWNER,
    chatId: "room-id",
  })
  bindToolSession("call-wrong-channel", SESSION, {
    channelId: "discord",
    accountId: "acct-a",
    senderId: TEST_OWNER,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-wrong-channel", { memoryId: "mem-public" })
  assertRefused("channel mismatch", res, calls, before)
})

await t("Identitaets-Mismatch account → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  grantPrivateTurn(SESSION, undefined, {
    channelId: "telegram",
    accountId: "acct-a",
    senderId: TEST_OWNER,
    chatId: "room-id",
  })
  bindToolSession("call-wrong-account", SESSION, {
    channelId: "telegram",
    accountId: "acct-b",
    senderId: TEST_OWNER,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-wrong-account", { memoryId: "mem-public" })
  assertRefused("account mismatch", res, calls, before)
})

await t("Identitaets-Mismatch sender → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  grantPrivateTurn(SESSION, undefined, {
    channelId: "telegram",
    accountId: "acct-a",
    senderId: TEST_OWNER,
    chatId: "room-id",
  })
  bindToolSession("call-wrong-sender", SESSION, {
    channelId: "telegram",
    accountId: "acct-a",
    senderId: "intruder",
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-wrong-sender", { memoryId: "mem-public" })
  assertRefused("sender mismatch", res, calls, before)
})

await t("ownerVerified=false (Nicht-Owner trotz cfg=public) → abgewiesen", async () => {
  resetTurnAuth()
  const info = grantPrivateTurn(SESSION, "call-not-owner")
  setTurnContext({
    isGroup: false,
    sessionKey: SESSION,
    at: info.now,
    shared: false,
    approved: false,
    ownerVerified: false,
    roomKey: info.roomKey,
    channelId: info.channelId,
    accountId: info.accountId,
    senderId: info.senderId,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({
    points: { "mem-public": PUBLIC_POINT },
    results: [PUBLIC_RESULT],
    cfg: { accessLevel: "public" },
  })
  const res = await tool.execute("call-not-owner", { query: "oeffentliche Erinnerung" })
  assertRefused("ownerVerified=false", res, calls, before)
})

await t("veraltete Beobachtung (>120 s), Marker/Bindung frisch → abgewiesen", async () => {
  resetTurnAuth()
  const now = Date.now()
  grantPrivateTurn(SESSION, "call-stale-obs", {
    now: now - TURN_MARKER_TTL_MS - 10_000,
    markerAt: now,
    bindAt: now,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-stale-obs", { memoryId: "mem-public" })
  assertRefused("veraltete Beobachtung", res, calls, before)
})

await t("geteilter Raum (Fremder hat geschrieben) → abgewiesen", async () => {
  resetTurnAuth()
  const info = grantPrivateTurn(SESSION, "call-shared-room")
  // Ein Fremder schreibt in denselben Raum: der Raum bleibt dauerhaft geteilt.
  observeAuthor(info.roomKey, "stranger-1", false, [TEST_OWNER], info.now)
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-shared-room", { memoryId: "mem-public" })
  assertRefused("geteilter Raum", res, calls, before)
})

await t("fehlender roomKey im Marker → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  const info = grantPrivateTurn(SESSION, "call-no-room")
  setTurnContext({
    isGroup: false,
    sessionKey: SESSION,
    at: info.now,
    shared: false,
    approved: false,
    ownerVerified: true,
    roomKey: null,
    channelId: info.channelId,
    accountId: info.accountId,
    senderId: info.senderId,
  })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-no-room", { memoryId: "mem-public" })
  assertRefused("fehlender roomKey", res, calls, before)
})

await t("Host ohne senderId → abgewiesen, kein Qdrant/Queue-Zugriff", async () => {
  resetTurnAuth()
  grantPrivateTurn(SESSION, "call-no-sender", { senderId: "" })
  seedQueue("public queue", "mem-queue")
  const before = readQueue()
  const { tool, calls } = makeTool({ points: { "mem-public": PUBLIC_POINT } })
  const res = await tool.execute("call-no-sender", { memoryId: "mem-public" })
  assertRefused("fehlender senderId", res, calls, before)
})

// ── Zusaetzliche Gates bleiben trotz Owner ─────────────────────────────────

await t("Owner, aber private Erinnerung ausserhalb der Sichtbarkeitsstufe → verweigert", async () => {
  resetTurnAuth()
  seedQueue("privater Inhalt", "mem-private")
  grantPrivateTurn(SESSION, "call-private-outside")
  const { tool, calls } = makeTool({
    points: { "mem-private": { text: "privater Inhalt", access_level: "private", category: "fact", scope: "default" } },
    cfg: { accessLevel: "public" },
  })
  const res = await tool.execute("call-private-outside", { memoryId: "mem-private" })
  assert.strictEqual(res?.isError, true, JSON.stringify(res)?.slice(0, 200))
  assert.match(text(res), /outside your access level/i)
  assert.deepStrictEqual(calls.lookup, ["mem-private"], "Existenz/Stufe wird geprueft, aber nicht geloescht")
  assert.deepStrictEqual(calls.delete, [], "private Erinnerung darf nicht geloescht werden")
  assert.ok(readQueue().includes("mem-private"), "Queue bleibt unveraendert")
})

await t("Owner, aber Schutzregel (category=rule) → verweigert", async () => {
  resetTurnAuth()
  seedQueue("Regeltext", "rule-owner")
  grantPrivateTurn(SESSION, "call-rule-owner")
  const { tool, calls } = makeTool({
    points: { "rule-owner": { text: "Regeltext", access_level: "private", category: "rule", scope: "default" } },
    results: [
      { id: "rule-owner", text: "Regeltext", score: 0.99, category: "rule", access_level: "private", scope: "default" },
    ],
    cfg: { accessLevel: "private" },
  })
  const res = await tool.execute("call-rule-owner", { memoryId: "rule-owner" })
  assert.strictEqual(res?.isError, true, JSON.stringify(res)?.slice(0, 200))
  assert.match(text(res), /protection rules cannot be forgotten/i)
  assert.deepStrictEqual(calls.delete, [], "Schutzregel darf nicht geloescht werden")
  assert.ok(readQueue().includes("rule-owner"), "Queue bleibt unveraendert")
})

rmSync(SANDBOX, { recursive: true, force: true })

if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
