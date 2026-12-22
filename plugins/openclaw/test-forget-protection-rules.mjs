/**
 * Regressionstest: forget darf Schutzregeln (payload.category === "rule")
 * weder per ID noch per Suche loeschen (ClawHub-Scan 0.22.100, Befund 2).
 *
 * Schutzstatus haengt ausschliesslich an category === "rule", nicht an den
 * Schutz-Keywords. Bei Ablehnung: isError, kein delete, keine Queue-Bereinigung.
 */
import assert from "node:assert"
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { register } from "node:module"

register("./_typebox-test-loader.mjs", import.meta.url)

const SANDBOX = mkdtempSync(join(tmpdir(), "nexus-forget-rules-"))
const QUEUE = join(SANDBOX, "capture-retry-queue.jsonl")
process.env.NEXUS_CAPTURE_QUEUE_FILE = QUEUE
process.env.NEXUS_AGENT_SELFTEST = "1"
writeFileSync(QUEUE, "", "utf8")

const { registerForgetTool } = await import("./tools/forget.ts")
const { setTurnContext, resetTurnContext, bindToolSession } = await import("./lib/turn-context.ts")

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

function makeTool({
  points = {},
  results = [],
  cfg = {},
} = {}) {
  resetTurnContext()
  const SESSION = "forget-rules"
  setTurnContext(false, SESSION)
  bindToolSession("id", SESSION)
  let tool
  const deleted = []
  const lookups = []
  const api = { registerTool: (tt) => { tool = tt } }
  registerForgetTool(
    api,
    { embed: async () => [0.1, 0.2] },
    {
      scrollPointStrict: async (id) => {
        lookups.push(id)
        const p = points[id]
        return p === undefined ? null : { id, payload: p }
      },
      searchByVector: async () => results,
      delete: async (id) => { deleted.push(id) },
    },
    { accessLevel: "private", scope: "meinbereich", forgetMinScore: 0.5, ...cfg },
  )
  if (!tool) throw new Error("registerForgetTool hat KEIN Tool registriert")
  return { tool, deleted, lookups }
}

function seedQueue(textValue, id = "mem-1") {
  writeFileSync(
    QUEUE,
    JSON.stringify({ id, payload: { text: textValue, category: "fact" } }) + "\n",
    "utf8",
  )
}

await t("by ID: Regel (category=rule) wird abgelehnt, nichts geloescht/Queue bleibt", async () => {
  const ruleText = "Bitte diese Datei nicht anfassen"
  seedQueue(ruleText, "rule-1")
  const { tool, deleted } = makeTool({
    points: {
      "rule-1": {
        text: ruleText,
        access_level: "private",
        category: "rule",
        scope: "meinbereich",
      },
    },
  })
  const res = await tool.execute("id", { memoryId: "rule-1" })
  assert.strictEqual(res?.isError, true, JSON.stringify(res))
  assert.match(text(res), /protection rules cannot be forgotten/i)
  assert.deepStrictEqual(deleted, [], "Schutzregel darf nicht geloescht werden")
  assert.match(readFileSync(QUEUE, "utf8"), /rule-1/, "Queue darf nicht bereinigt werden")
})

await t("by ID: Regel ohne Schutz-Keyword bleibt Regel (nur category zaehlt)", async () => {
  const { tool, deleted } = makeTool({
    points: {
      "rule-2": { text: "harmloser Regeltext", access_level: "private", category: "rule", scope: "meinbereich" },
    },
  })
  const res = await tool.execute("id", { memoryId: "rule-2" })
  assert.strictEqual(res?.isError, true)
  assert.match(text(res), /protection rules cannot be forgotten/i)
  assert.deepStrictEqual(deleted, [])
})

await t("by ID: Whitespace-ID wird normalisiert und Regel abgelehnt", async () => {
  const { tool, deleted, lookups } = makeTool({
    points: {
      "rule-3": { text: "Regel", access_level: "private", category: "rule", scope: "meinbereich" },
    },
  })
  const res = await tool.execute("id", { memoryId: "  rule-3  " })
  assert.strictEqual(res?.isError, true)
  assert.deepStrictEqual(lookups, ["rule-3"])
  assert.deepStrictEqual(deleted, [])
})

await t("by ID: Regel in fremdem Scope bleibt abgewiesen (Scope-Pruefung unveraendert)", async () => {
  const { tool, deleted } = makeTool({
    points: {
      "rule-fremd": { text: "Regel", access_level: "private", category: "rule", scope: "fremd" },
    },
  })
  const res = await tool.execute("id", { memoryId: "rule-fremd" })
  assert.strictEqual(res?.isError, true)
  assert.match(text(res), /outside your scope/i)
  assert.deepStrictEqual(deleted, [])
})

await t("by query: nur ein Regel-Treffer -> abgelehnt, nichts geloescht/Queue bleibt", async () => {
  const ruleText = "Never delete /protected/file"
  seedQueue(ruleText, "rule-q")
  const { tool, deleted, lookups } = makeTool({
    points: {
      "rule-q": { text: ruleText, access_level: "private", category: "rule", scope: "meinbereich" },
    },
    results: [
      { id: "rule-q", text: ruleText, score: 0.99, category: "rule", access_level: "private", scope: "meinbereich" },
    ],
  })
  const res = await tool.execute("id", { query: "protected file" })
  assert.strictEqual(res?.isError, true, JSON.stringify(res))
  assert.match(text(res), /protection rules cannot be forgotten/i)
  assert.deepStrictEqual(deleted, [])
  assert.deepStrictEqual(lookups, [])
  assert.match(readFileSync(QUEUE, "utf8"), /rule-q/, "Queue darf nicht bereinigt werden")
})

await t("by query: Tausch zwischen Suche und Delete (Payload rule) -> abgelehnt", async () => {
  const { tool, deleted } = makeTool({
    points: {
      "mem-swap": { text: "Regel", access_level: "private", category: "rule", scope: "meinbereich" },
    },
    results: [
      { id: "mem-swap", text: "normale Erinnerung", score: 0.99, category: "fact", access_level: "private", scope: "meinbereich" },
    ],
  })
  const res = await tool.execute("id", { query: "normale Erinnerung" })
  assert.strictEqual(res?.isError, true, JSON.stringify(res))
  assert.match(text(res), /protection rules cannot be forgotten/i)
  assert.deepStrictEqual(deleted, [], "Re-Check muss Tausch vor Delete abfangen")
})

await t("normale Erinnerung by ID bleibt loeschbar (category=fact)", async () => {
  const { tool, deleted } = makeTool({
    points: {
      "mem-1": { text: "normale Erinnerung", access_level: "private", category: "fact", scope: "meinbereich" },
    },
  })
  const res = await tool.execute("id", { memoryId: "mem-1" })
  assert.notStrictEqual(res?.isError, true, text(res))
  assert.deepStrictEqual(deleted, ["mem-1"])
})

await t("normale Erinnerung by query bleibt loeschbar (category=fact)", async () => {
  const { tool, deleted } = makeTool({
    points: {
      "mem-2": { text: "normale Erinnerung", access_level: "private", category: "fact", scope: "meinbereich" },
    },
    results: [
      { id: "mem-2", text: "normale Erinnerung", score: 0.99, category: "fact", access_level: "private", scope: "meinbereich" },
    ],
  })
  const res = await tool.execute("id", { query: "normale Erinnerung" })
  assert.notStrictEqual(res?.isError, true, text(res))
  assert.deepStrictEqual(deleted, ["mem-2"])
})

await t("Legacy-Punkt ohne category bleibt loeschbar (dokumentierter Randfall)", async () => {
  const { tool, deleted } = makeTool({
    points: {
      "mem-legacy": { text: "alte Erinnerung", access_level: "private", scope: "meinbereich" },
    },
  })
  const res = await tool.execute("id", { memoryId: "mem-legacy" })
  assert.notStrictEqual(res?.isError, true, text(res))
  assert.deepStrictEqual(deleted, ["mem-legacy"])
})

if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
