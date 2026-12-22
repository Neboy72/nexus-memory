/**
 * Regressionstest: Capture-Retry-Queue ist ressourcenbegrenzt (ClawHub 0.22.102,
 * CWE-400) — Anzahl, Bytes, Einzelgroesse, Retention, Drain-Budget/Backoff,
 * Serialisierung, Rate-Limit, Fehlertoleranz und Logs ohne Gespraechsinhalt.
 */
import assert from "node:assert"
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { register } from "node:module"

register("./_typebox-test-loader.mjs", import.meta.url)

const SANDBOX = mkdtempSync(join(tmpdir(), "nexus-queue-limits-"))
const QUEUE = join(SANDBOX, "capture-retry-queue.jsonl")
process.env.NEXUS_CAPTURE_QUEUE_FILE = QUEUE
process.env.NEXUS_AGENT_SELFTEST = "1"
process.env.NEXUS_DATA_DIR = join(SANDBOX, "nexus-data")

const logs = []
function captureLog(msg, ...args) {
  const line = `${msg} ${args
    .map((a) => (a instanceof Error ? a.message : String(a)))
    .join(" ")}`
  logs.push(line)
}
const { initLogger } = await import("./logger.ts")
initLogger(
  {
    info: captureLog,
    warn: captureLog,
    error: captureLog,
    debug: () => {},
  },
  false,
)

const {
  enqueueCapture,
  readQueue,
  writeQueue,
  trimQueue,
  drainQueue,
  queueSize,
  removeQueuedCaptures,
  resetQueueRuntimeState,
  MAX_QUEUE,
  MAX_QUEUE_BYTES,
  MAX_ENTRY_BYTES,
  QUEUE_TTL_MS,
  MAX_DRAIN_ENTRIES,
  MAX_DRAIN_BYTES,
  DRAIN_TIME_BUDGET_MS,
  DRAIN_BACKOFF_BASE_MS,
} = await import("./hooks/capture-retry-queue.ts")
const { buildCaptureHandler, CHANNEL_RETRY_LIMIT } = await import("./hooks/capture.ts")
const { buildMessageReceivedHandler } = await import("./hooks/room-observer.ts")

let failed = 0
const t = async (name, fn, timeoutMs = 30000) => {
  try {
    await Promise.race([
      Promise.resolve().then(fn),
      new Promise((_, rej) => setTimeout(() => rej(new Error(`timeout: test hing ${timeoutMs}ms`)), timeoutMs)),
    ])
    console.log("PASS ", name)
  } catch (e) {
    failed++
    console.log("FAIL ", name, "—", (e && e.stack) || String(e))
  }
}

const clearLogs = () => { logs.length = 0 }
const allLogs = () => logs.join("\n")

// 0.22.105: Capture im Direktchat verlangt einen frisch verifizierten Owner im
// selben provider-/account-qualifizierten Raum. Die Handler-Tests beobachten
// deshalb zuerst eine Owner-Nachricht wie der echte message_received-Hook.
const OWNER = "owner-1"
function ownerCtx(channel, chatId, senderId = OWNER) {
  return {
    trigger: "user",
    messageProvider: channel,
    channelId: channel,
    accountId: "",
    chatId,
    sessionKey: `session-${channel}-${chatId}`,
    senderId,
    groupId: null,
  }
}
function observeOwner(cfg, ctx, senderId = ctx.senderId) {
  buildMessageReceivedHandler(cfg)(
    { senderId, from: `${ctx.channelId}:${senderId}` },
    {
      channelId: ctx.channelId,
      accountId: ctx.accountId,
      chatId: ctx.chatId,
      sessionKey: ctx.sessionKey,
      groupId: ctx.groupId,
      senderId,
    },
  )
}

function rawLines() {
  try {
    return readFileSync(QUEUE, "utf8").split("\n").filter((l) => l !== "")
  } catch (err) {
    if (err?.code === "ENOENT") return []
    throw err
  }
}

function writeRawLines(lines) {
  writeFileSync(QUEUE, lines.join("\n") + (lines.length ? "\n" : ""), "utf8")
}

function lineOf(id, text = id, extra = {}) {
  return JSON.stringify({
    id,
    text,
    payload: { text, scope: "default", category: "session" },
    ...extra,
  })
}

const setDefaultQueue = () => { process.env.NEXUS_CAPTURE_QUEUE_FILE = QUEUE }

// ── 1) Anzahl- und Byte-Limit vor jedem Append (anhaltender Ausfall) ───────

await t(
  "1000 fehlgeschlagene Captures: höchstens MAX_QUEUE Einträge, neueste bleiben, Bytes begrenzt",
  async () => {
    setDefaultQueue()
    await writeQueue([])
    for (let i = 0; i < 1000; i++) {
      const ok = await enqueueCapture({
        id: `cap-${i}`,
        text: `memory ${i}`,
        payload: { scope: "default", category: "session" },
      })
      assert.strictEqual(ok, true, `enqueue ${i} muss angenommen werden`)
    }
    const lines = rawLines()
    assert.strictEqual(lines.length, MAX_QUEUE, `Datei muss genau MAX_QUEUE=${MAX_QUEUE} Zeilen haben`)
    assert.ok(statSync(QUEUE).size <= MAX_QUEUE_BYTES, `Datei ${statSync(QUEUE).size} > ${MAX_QUEUE_BYTES}`)
    const q = await readQueue()
    assert.strictEqual(q.length, MAX_QUEUE)
    assert.strictEqual(q[0].id, `cap-${1000 - MAX_QUEUE}`, "älteste Einträge fallen zuerst raus")
    assert.strictEqual(q[q.length - 1].id, "cap-999", "neuester Eintrag bleibt")
    assert.ok(q.every((e) => typeof e.queuedAt === "number"), "queuedAt muss gestempelt sein")
    assert.ok(allLogs().includes("queue limit enforced"), "Überlauf muss geloggt werden")
  },
  120000,
)

await t("Byte-Limit vor Append: große Einzel-Captures halten die Datei unter MAX_QUEUE_BYTES", async () => {
  setDefaultQueue()
  await writeQueue([])
  for (let i = 0; i < 80; i++) {
    const ok = await enqueueCapture({
      id: `big-${i}`,
      text: "A".repeat(40_000) + i,
      payload: { scope: "default" },
    })
    assert.strictEqual(ok, true)
  }
  const size = statSync(QUEUE).size
  assert.ok(size <= MAX_QUEUE_BYTES, `Dateigröße ${size} > ${MAX_QUEUE_BYTES}`)
  const q = await readQueue()
  assert.ok(q.length > 0 && q.length < 80, `Byte-Limit muss greifen, waren ${q.length} Einträge`)
  assert.ok(q.length <= MAX_QUEUE)
  assert.strictEqual(q[q.length - 1].id, "big-79", "neuester Eintrag bleibt")
  assert.ok(!q.some((e) => e.id === "big-0"), "ältester Eintrag wurde verdrängt")
})

await t("übergroßer Einzel-Capture wird abgelehnt (nicht gekürzt), auch im Capture-Handler", async () => {
  setDefaultQueue()
  await writeQueue([])
  clearLogs()
  const ok = await enqueueCapture({
    id: "too-big",
    text: "B".repeat(MAX_ENTRY_BYTES),
    payload: { scope: "default" },
  })
  assert.strictEqual(ok, false, "übergroßer Eintrag muss abgelehnt werden")
  assert.strictEqual(await queueSize(), 0)
  assert.ok(allLogs().includes("entry too large"))
  assert.ok(allLogs().includes(`maxBytes=${MAX_ENTRY_BYTES}`))

  const bigCfg = { accessLevel: "private", ownerUserIds: { telegram: OWNER } }
  const bigCtx = ownerCtx("telegram", "dm-too-big")
  observeOwner(bigCfg, bigCtx)
  clearLogs()
  const handler = buildCaptureHandler(
    { embed: async () => { throw new Error("outage") } },
    { upsert: async () => {} },
    bigCfg,
  )
  await handler(
    {
      success: true,
      messages: [{ role: "user", content: "C".repeat(MAX_ENTRY_BYTES) }],
    },
    bigCtx,
  )
  assert.strictEqual(await queueSize(), 0, "übergroßer Capture darf nicht in der Queue landen")
  assert.ok(allLogs().includes("entry too large"), "der Handler muss den übergroßen Eintrag abgelehnt haben")
})

// ── 2) Retention / trimQueue ───────────────────────────────────────────────

await t("Retention: abgelaufene Einträge werden nicht wiederhergestellt (queuedAt + created_at)", async () => {
  setDefaultQueue()
  const now = Date.now()
  writeRawLines([
    lineOf("expired-direct", "GEHEIM-EXPIRED", { queuedAt: now - QUEUE_TTL_MS - 5000 }),
    JSON.stringify({
      id: "expired-legacy",
      text: "GEHEIM-LEGACY",
      payload: { text: "GEHEIM-LEGACY", scope: "default", created_at: new Date(now - QUEUE_TTL_MS - 5000).toISOString() },
    }),
    lineOf("fresh-1", "frisch", { queuedAt: now - 1000 }),
  ])
  const read = await readQueue()
  assert.deepStrictEqual(read.map((e) => e.id), ["fresh-1"], "nur frischer Eintrag sichtbar")
  const restored = []
  const n = await drainQueue(
    async (id) => { restored.push(id) },
    async () => [0.1],
  )
  assert.strictEqual(n, 1)
  assert.deepStrictEqual(restored, ["fresh-1"], "abgelaufene Einträge dürfen nicht restored werden")
  assert.strictEqual(await queueSize(), 0)
  const raw = readFileSync(QUEUE, "utf8")
  assert.ok(!raw.includes("expired-direct") && !raw.includes("expired-legacy"))
})

await t("trimQueue kürzt genau auf MAX_QUEUE (nicht Hälfte)", async () => {
  setDefaultQueue()
  const now = Date.now()
  const lines = []
  for (let i = 0; i < 260; i++) lines.push(lineOf(`e-${i}`, `x${i}`, { queuedAt: now }));
  writeRawLines(lines)
  await trimQueue()
  const kept = rawLines()
  assert.strictEqual(kept.length, MAX_QUEUE, `exakt ${MAX_QUEUE} Zeilen erwartet, waren ${kept.length}`)
  assert.ok(kept.length !== Math.floor(260 / 2), "nicht auf die Hälfte kürzen")
  const q = await readQueue()
  assert.strictEqual(q.length, MAX_QUEUE)
  assert.strictEqual(q[0].id, "e-60")
  assert.strictEqual(q[q.length - 1].id, "e-259")
  assert.ok(statSync(QUEUE).size <= MAX_QUEUE_BYTES)
})

await t("überlange/korrupte Bestandszeilen werden gestreamt übersprungen und beim Trim entfernt", async () => {
  setDefaultQueue()
  const now = Date.now()
  writeRawLines([
    "{kaputt",
    "{" + "x".repeat(MAX_ENTRY_BYTES + 100),
    lineOf("valid-1", "ok", { queuedAt: now }),
  ])
  const q = await readQueue()
  assert.deepStrictEqual(q.map((e) => e.id), ["valid-1"])
  await trimQueue()
  const kept = rawLines()
  assert.strictEqual(kept.length, 1, "korrupte/überlange Zeilen müssen entfernt sein")
  assert.strictEqual(JSON.parse(kept[0]).id, "valid-1")
})

// ── 3) Drain-Budget / Backoff / großer Backlog ─────────────────────────────

await t("Drain begrenzt pro Aufruf auf MAX_DRAIN_ENTRIES (großer Backlog nicht in einem Rutsch)", async () => {
  setDefaultQueue()
  resetQueueRuntimeState()
  await writeQueue([])
  for (let i = 0; i < 60; i++) {
    await enqueueCapture({ id: `d-${i}`, text: `drain ${i}`, payload: { scope: "default" } })
  }
  const restored = []
  const embedCalls = []
  const n = await drainQueue(
    async (id) => { restored.push(id) },
    async (text) => { embedCalls.push(text); return [0.1] },
  )
  assert.strictEqual(n, MAX_DRAIN_ENTRIES, `genau ${MAX_DRAIN_ENTRIES} pro Aufruf erwartet, war ${n}`)
  assert.strictEqual(restored.length, MAX_DRAIN_ENTRIES)
  assert.strictEqual(await queueSize(), 60 - MAX_DRAIN_ENTRIES, "Rest bleibt für den nächsten Aufruf")
  assert.strictEqual(embedCalls.length, MAX_DRAIN_ENTRIES)
})

await t("Drain begrenzt pro Aufruf auf MAX_DRAIN_BYTES", async () => {
  setDefaultQueue()
  resetQueueRuntimeState()
  await writeQueue([])
  for (let i = 0; i < 10; i++) {
    await enqueueCapture({
      id: `b-${i}`,
      text: "D".repeat(45_000) + i,
      payload: { scope: "default" },
    })
  }
  const restored = []
  const n = await drainQueue(
    async (id) => { restored.push(id) },
    async () => [0.1],
  )
  assert.ok(n >= 1 && n < 10, `Byte-Budget muss Batch begrenzen, restored=${n}`)
  assert.ok(n <= Math.floor(MAX_DRAIN_BYTES / 45_000), `zu viele Bytes in einem Batch: restored=${n}`)
  assert.strictEqual(await queueSize(), 10 - n)
})

await t("großer Alt-Backlog (500 Einträge) wird beim Drain begrenzt bereinigt und stückweise verarbeitet", async () => {
  setDefaultQueue()
  resetQueueRuntimeState()
  const now = Date.now()
  const lines = []
  for (let i = 0; i < 500; i++) lines.push(lineOf(`alt-${i}`, `alt ${i}`, { queuedAt: now }));
  writeRawLines(lines)
  const restored = []
  const n = await drainQueue(
    async (id) => { restored.push(id) },
    async () => [0.1],
  )
  assert.strictEqual(n, MAX_DRAIN_ENTRIES, "nur das Drain-Kontingent, nicht der ganze Backlog")
  assert.strictEqual(restored.length, MAX_DRAIN_ENTRIES)
  const after = rawLines()
  assert.ok(after.length <= MAX_QUEUE, `Datei muss auf <= MAX_QUEUE begrenzt sein, waren ${after.length}`)
  assert.ok(statSync(QUEUE).size <= MAX_QUEUE_BYTES)
  assert.strictEqual(await queueSize(), MAX_QUEUE - MAX_DRAIN_ENTRIES)
})

await t("Drain-Zeitbudget stoppt weitere Einträge", async () => {
  setDefaultQueue()
  resetQueueRuntimeState()
  const base = Date.now()
  const lines = []
  for (let i = 0; i < 10; i++) lines.push(lineOf(`time-${i}`, `time ${i}`, { queuedAt: base }));
  writeRawLines(lines)
  let now = base
  let embedCalls = 0
  clearLogs()
  const n = await drainQueue(
    async () => {},
    async () => {
      embedCalls++
      now += 1000
      return [0.1]
    },
    undefined,
    { now: () => now },
  )
  assert.ok(n >= 1 && n < 10, `Zeitbudget muss stoppen, restored=${n}`)
  assert.strictEqual(embedCalls, n)
  assert.strictEqual(await queueSize(), 10 - n)
  assert.ok(DRAIN_TIME_BUDGET_MS < 2000, "Testannahme: Budget passt zu den 1000ms-Schritten")
  assert.ok(allLogs().includes("time budget reached"), "Zeitbudget-Stopp muss geloggt werden")
})

await t("Drain-Backoff exponentiell nach Ausfällen und Reset nach Erfolg", async () => {
  setDefaultQueue()
  resetQueueRuntimeState()
  const base = Date.now()
  const lines = []
  for (let i = 0; i < 5; i++) {
    lines.push(lineOf(`fail-${i}`, `GEHEIM-FAIL-${i}`, { queuedAt: base }))
  }
  writeRawLines(lines)
  let now = base
  let embedCalls = 0
  let failing = true
  const embed = async () => { embedCalls++; return [0.1] }
  const upsert = async () => {
    if (failing) throw new Error("storage down")
  }
  const run = () => drainQueue(upsert, embed, undefined, { now: () => now })
  clearLogs()

  const first = await run()
  assert.strictEqual(first, 0)
  assert.strictEqual(embedCalls, 5, "erster Versuch darf das Batch (5) abarbeiten")
  assert.strictEqual(await queueSize(), 5, "fehlgeschlagene Einträge bleiben")
  assert.ok(allLogs().includes("drain incomplete — failures=1"), "Ausfall 1 muss geloggt werden")

  assert.strictEqual(await run(), 0)
  assert.strictEqual(embedCalls, 5, "innerhalb des Backoffs kein neuer Versuch")

  now += DRAIN_BACKOFF_BASE_MS - 1
  assert.strictEqual(await run(), 0)
  assert.strictEqual(embedCalls, 5, "1ms vor Ablauf noch kein Versuch")

  now += 1
  assert.strictEqual(await run(), 0)
  assert.strictEqual(embedCalls, 10, "nach Backoff Versuch 2")
  assert.ok(allLogs().includes("drain incomplete — failures=2"))

  now += DRAIN_BACKOFF_BASE_MS * 2 - 1
  assert.strictEqual(await run(), 0)
  assert.strictEqual(embedCalls, 10, "verdoppelter Backoff noch aktiv")

  now += 1
  failing = false
  const restored = await run()
  assert.strictEqual(restored, 5, "nach Backoff-Ablauf werden alle 5 wiederhergestellt")
  assert.strictEqual(await queueSize(), 0)
  assert.strictEqual(embedCalls, 15)

  // Erfolg resettet den Backoff: sofortiger neuer Drain läuft wieder.
  await enqueueCapture({ id: "after-reset", text: "reset", payload: { scope: "default" } })
  const again = await run()
  assert.strictEqual(again, 1, "Erfolg muss den Backoff zurücksetzen")
  assert.strictEqual(await queueSize(), 0)
  assert.ok(!allLogs().includes("GEHEIM-FAIL"), "keine Gesprächsinhalte in Logs")
})

// ── 4) Serialisierung / Nebenläufigkeit ────────────────────────────────────

await t("gleichzeitige Enqueues: kein Verlust, Limit nicht umgangen", async () => {
  setDefaultQueue()
  await writeQueue([])
  await Promise.all(
    Array.from({ length: 100 }, (_, i) =>
      enqueueCapture({ id: `conc-${i}`, text: `concurrent ${i}`, payload: { scope: "default" } }),
    ),
  )
  assert.strictEqual(await queueSize(), 100, "alle 100 gleichzeitigen Captures müssen da sein")
  const ids = new Set((await readQueue()).map((e) => e.id))
  assert.ok(ids.has("conc-0") && ids.has("conc-99") && ids.size === 100)

  await writeQueue([])
  await Promise.all(
    Array.from({ length: 250 }, (_, i) =>
      enqueueCapture({ id: `over-${i}`, text: `over ${i}`, payload: { scope: "default" } }),
    ),
  )
  assert.strictEqual(await queueSize(), MAX_QUEUE, "auch nebenläufig exakt MAX_QUEUE")
  assert.strictEqual(rawLines().length, MAX_QUEUE)
  assert.ok(statSync(QUEUE).size <= MAX_QUEUE_BYTES)
  assert.strictEqual(existsSync(`${QUEUE}.lock`), false, "Lock-Datei muss nach dem Lauf weg sein")
})

await t("Append während eines laufenden Drains bleibt erhalten (kein Verlust)", async () => {
  setDefaultQueue()
  resetQueueRuntimeState()
  await writeQueue([])
  for (let i = 0; i < 30; i++) {
    await enqueueCapture({ id: `seed-${i}`, text: `seed ${i}`, payload: { scope: "default" } })
  }
  let appended = false
  const restored = []
  const n = await drainQueue(
    async (id) => {
      restored.push(id)
      if (!appended) {
        appended = true
        for (let j = 0; j < 5; j++) {
          const ok = await enqueueCapture({
            id: `during-${j}`,
            text: `during ${j}`,
            payload: { scope: "default" },
          })
          assert.strictEqual(ok, true)
        }
      }
    },
    async () => [0.1],
  )
  assert.strictEqual(n, MAX_DRAIN_ENTRIES)
  assert.strictEqual(restored.length, MAX_DRAIN_ENTRIES)
  const q = await readQueue()
  assert.strictEqual(q.length, 30 - MAX_DRAIN_ENTRIES + 5, "10 alte + 5 während Drain angehängte")
  const ids = new Set(q.map((e) => e.id))
  for (let j = 0; j < 5; j++) assert.ok(ids.has(`during-${j}`), `during-${j} fehlt`)
  assert.ok(ids.has("seed-20") && ids.has("seed-29"), "nicht verarbeitete Seeds müssen bleiben")
  assert.ok(!ids.has("seed-0"), "verarbeiteter Seed wurde entfernt")
  assert.strictEqual(rawLines().length, 15)
})

// ── 5) Rate-Limit pro Kanal + Logs ohne Inhalte ────────────────────────────

await t("Rate-Limit pro Kanal im Capture-Handler; Warnung ohne Gesprächsinhalt", async () => {
  setDefaultQueue()
  resetQueueRuntimeState()
  await writeQueue([])
  clearLogs()
  const rateCfg = { accessLevel: "private", ownerUserIds: { telegram: OWNER, discord: OWNER } }
  const tgCtx = ownerCtx("telegram", "dm-rate-telegram")
  const dcCtx = ownerCtx("discord", "dm-rate-discord")
  observeOwner(rateCfg, tgCtx)
  observeOwner(rateCfg, dcCtx)
  const handler = buildCaptureHandler(
    { embed: async () => { throw new Error("outage") } },
    { upsert: async () => {} },
    rateCfg,
  )
  for (let i = 0; i < CHANNEL_RETRY_LIMIT + 5; i++) {
    await handler(
      { success: true, messages: [{ role: "user", content: `GEHEIMER-INHALT-${i}-vertraulich` }] },
      tgCtx,
    )
  }
  assert.strictEqual(await queueSize(), CHANNEL_RETRY_LIMIT, "Rate-Limit muss pro Kanal greifen")
  assert.ok(allLogs().includes("per-channel retry rate limit reached"))
  assert.ok(!allLogs().includes("GEHEIMER-INHALT"), "keine Gesprächsinhalte in Logs")

  await handler(
    { success: true, messages: [{ role: "user", content: "ANDERER-KANAL-vertraulich" }] },
    dcCtx,
  )
  assert.strictEqual(await queueSize(), CHANNEL_RETRY_LIMIT + 1, "anderer Kanal hat eigenes Kontingent")
})

await t("Logs für Queue-Größe, Alter und abgelaufene Einträge nennen keine Inhalte", async () => {
  setDefaultQueue()
  await writeQueue([])
  clearLogs()
  const now = Date.now()
  const oldText = "GEHEIM-ALT-INHALT-XYZ"
  writeRawLines([
    lineOf("old-1", oldText, { queuedAt: now - Math.floor(QUEUE_TTL_MS * 0.6) }),
  ])
  await enqueueCapture({ id: "new-1", text: "GEHEIM-NEU-INHALT-ABC", payload: { scope: "default" } })
  assert.ok(allLogs().includes("queue health"), "Alter/Größe muss geloggt werden")
  assert.ok(allLogs().includes("oldestAgeMs="), "Alter des ältesten Eintrags muss im Log stehen")
  assert.ok(allLogs().includes(`count=2/${MAX_QUEUE}`), "Queue-Größe muss im Log stehen")
  assert.ok(!allLogs().includes("GEHEIM-ALT-INHALT") && !allLogs().includes("GEHEIM-NEU-INHALT"))

  clearLogs()
  writeRawLines([
    lineOf("exp-1", "GEHEIM-EXPIRED-SECRET", { queuedAt: now - QUEUE_TTL_MS - 1000 }),
    lineOf("keep-1", "sichtbar", { queuedAt: now }),
  ])
  await trimQueue()
  assert.ok(allLogs().includes("expired=1"), "abgelaufene Anzahl muss geloggt werden")
  assert.ok(!allLogs().includes("GEHEIM-EXPIRED-SECRET"))
})

// ── 6) Volle/fehlende Platte bzw. unlesbare Queue: kein Wurf ───────────────

await t("fehlende/unbeschreibbare Queue: enqueue/drain/trim/remove werfen nicht", async () => {
  resetQueueRuntimeState()
  const blocker = join(SANDBOX, "blocker-file")
  writeFileSync(blocker, "not a directory", "utf8")
  process.env.NEXUS_CAPTURE_QUEUE_FILE = join(blocker, "queue.jsonl")
  clearLogs()
  assert.strictEqual(
    await enqueueCapture({ id: "no-disk", text: "GEHEIM-NO-DISK", payload: { scope: "default" } }),
    false,
  )
  assert.deepStrictEqual(await readQueue(), [])
  assert.strictEqual(await queueSize(), 0)
  assert.strictEqual(await drainQueue(async () => {}, async () => [0.1]), 0)
  await trimQueue()
  assert.strictEqual(await removeQueuedCaptures("no-disk"), 0)
  assert.ok(!allLogs().includes("GEHEIM-NO-DISK"))

  // Unbeschreibliches Verzeichnis (ENOSPC/EACCES-Pfad): bestehende Datei bleibt.
  const roDir = join(SANDBOX, "readonly")
  mkdirSync(roDir, { recursive: true, mode: 0o700 })
  const roQueue = join(roDir, "queue.jsonl")
  const existing = lineOf("ro-1", "bestehend", { queuedAt: Date.now() }) + "\n"
  writeFileSync(roQueue, existing, "utf8")
  process.env.NEXUS_CAPTURE_QUEUE_FILE = roQueue
  chmodSync(roDir, 0o500)
  try {
    assert.strictEqual(
      await enqueueCapture({ id: "ro-new", text: "wird nicht geschrieben", payload: { scope: "default" } }),
      false,
    )
    assert.strictEqual(readFileSync(roQueue, "utf8"), existing, "bestehende Queue unverändert")
    assert.strictEqual(await drainQueue(async () => {}, async () => [0.1]), 0)
    await trimQueue()
    assert.strictEqual(await removeQueuedCaptures("ro-1"), 0)
  } finally {
    chmodSync(roDir, 0o700)
    setDefaultQueue()
  }
})

rmSync(SANDBOX, { recursive: true, force: true })

if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
