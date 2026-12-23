/**
 * Regressionstest: apply_patch darf Schutzregeln nicht umgehen.
 *
 * Anlass (ClawHub-Befund 23.12.2026, 1.22.108: "Patch-Based File Deletion
 * Bypasses Protection-Rule Enforcement"): apply_patch aendert Dateien ueber
 * einen Patch-String (`input`) statt ueber `command` oder `file_path`.
 * `*** Delete File: path` loeschte eine geschuetzte Datei, ohne dass die
 * Regeln geprueft wurden; Update/Add/Move-Schreibziele ebenso.
 *
 * Geprueft wird am echten guardrail_check-Tool und an der Ausfuehrungsgrenze
 * before_tool_call mit gestubbtem Rule-Store.
 */
import assert from "node:assert"
import { register } from "node:module"

const REAL_HOME = process.env.HOME
process.env.HOME = "/home/tester" // # guard-ok: Testdaten, HOME-Stub fuer deterministische Pfade

register("./_typebox-test-loader.mjs", import.meta.url)
const { registerGuardrailCheckTool } = await import("./tools/guardrail_check.ts")
const { buildPreToolGateHandler } = await import("./hooks/pre-tool-gate.ts")
const { grantPrivateTurn } = await import("./_test-turn-auth.mjs")

const SESSION = "guardrail-apply-patch"
grantPrivateTurn(SESSION, "check-1")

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

function makeTool(ruleTexts) {
  let tool
  const api = {
    registerTool: (tt) => {
      if (!tt || typeof tt.execute !== "function") {
        throw new Error("registerTool erhielt kein ausfuehrbares Tool")
      }
      tool = tt
    },
  }
  const rules = ruleTexts.map((content, i) => ({
    id: `rule-${i}`,
    payload: { content, category: "rule" },
  }))
  registerGuardrailCheckTool(
    api,
    { scrollFilteredStrict: async () => ({ points: rules, complete: true }) },
    { collection: "nexus", accessLevel: "private" },
  )
  if (!tool) throw new Error("registerGuardrailCheckTool hat KEIN Tool registriert")
  return tool
}

const run = async (tool, toolName, toolInput, cwd) => {
  const params = { command: "", tool_name: toolName, tool_input: toolInput }
  if (cwd !== undefined) params.cwd = cwd
  const res = await tool.execute("check-1", params)
  const block = res?.content?.[0]
  if (!block || typeof block.text !== "string") {
    throw new Error(`unerwartetes Tool-Output-Shape: ${JSON.stringify(res).slice(0, 200)}`)
  }
  const out = JSON.parse(block.text)
  if (typeof out.verdict !== "string") {
    throw new Error(`verdict fehlt im Output: ${block.text.slice(0, 200)}`)
  }
  return out
}

function makeGate(rules = []) {
  return buildPreToolGateHandler(
    { embed: async () => [] },
    {
      scrollFilteredStrict: async () => ({
        points: rules.map((content, i) => ({ id: `r-${i}`, payload: { content, category: "rule" } })),
        complete: true,
      }),
    },
    { accessLevel: "private", planGate: { enabled: false, maxAgeSeconds: 300 } },
  )
}

const gatePatch = (handler, input, cwd) =>
  handler({ toolName: "apply_patch", params: { input, cwd } }, {})

const CWD = "/tmp/nexus-patch-path"
const PROTECTED = `${CWD}/secret.md`
const RULE_DELETE = `niemals loeschen: ${PROTECTED}`
const RULE_WRITE = `niemals ueberschreiben: ${PROTECTED}`
const patch = (...lines) => ["*** Begin Patch", ...lines, "*** End Patch"].join("\n")

await t("apply_patch Delete File mit absolutem geschuetztem Pfad → block (delete)", async () => {
  const tool = makeTool([RULE_DELETE])
  const out = await run(tool, "apply_patch", { input: patch(`*** Delete File: ${PROTECTED}`) }, CWD)
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  assert.strictEqual(out.matched_rules?.[0]?.action, "delete", JSON.stringify(out))
  assert.strictEqual(out.matched_rules?.[0]?.protected_path, PROTECTED)
})

await t("apply_patch Delete File mit relativem Pfad wird gegen cwd geprueft und geblockt", async () => {
  const tool = makeTool([RULE_DELETE])
  const out = await run(tool, "apply_patch", { input: patch("*** Delete File: secret.md") }, CWD)
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  assert.strictEqual(out.matched_rules?.[0]?.action, "delete", JSON.stringify(out))
})

await t("apply_patch Delete File relativ ohne vertrauenswuerdiges cwd → indeterminate, nie allow", async () => {
  const tool = makeTool([RULE_DELETE])
  const out = await run(tool, "apply_patch", { input: patch("*** Delete File: secret.md") }, "kein/absoluter/pfad")
  assert.strictEqual(out.verdict, "indeterminate", JSON.stringify(out))
  assert.match(out.reason ?? "", /trusted working directory/)
})

await t("apply_patch Update File auf geschuetztes Ziel → block (overwrite)", async () => {
  const tool = makeTool([RULE_WRITE])
  const out = await run(
    tool,
    "apply_patch",
    { input: patch(`*** Update File: ${PROTECTED}`, "@@", "-alt", "+neu") },
    CWD,
  )
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  assert.strictEqual(out.matched_rules?.[0]?.action, "overwrite", JSON.stringify(out))
})

await t("apply_patch Add File auf geschuetztes Ziel → block (overwrite)", async () => {
  const tool = makeTool([RULE_WRITE])
  const out = await run(
    tool,
    "apply_patch",
    { input: patch(`*** Add File: ${PROTECTED}`, "+neu") },
    CWD,
  )
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
})

await t("apply_patch Move to geschuetztes Ziel → block (overwrite)", async () => {
  const tool = makeTool([RULE_WRITE])
  const out = await run(
    tool,
    "apply_patch",
    { input: patch("*** Update File: safe.md", `*** Move to: ${PROTECTED}`) },
    CWD,
  )
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  const actions = (out.matched_rules ?? []).map((m) => m.action)
  assert.ok(actions.includes("overwrite"), JSON.stringify(out))
})

await t("apply_patch Move entfernt geschuetzte Quelldatei → block (delete)", async () => {
  const tool = makeTool([RULE_DELETE])
  const out = await run(
    tool,
    "apply_patch",
    { input: patch(`*** Update File: ${PROTECTED}`, "*** Move to: moved.md") },
    CWD,
  )
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  const actions = (out.matched_rules ?? []).map((m) => m.action)
  assert.ok(actions.includes("delete"), JSON.stringify(out))
})

await t("apply_patch Delete File auf ungeschuetztes Ziel bleibt allow", async () => {
  const tool = makeTool([RULE_DELETE])
  const out = await run(tool, "apply_patch", { input: patch("*** Delete File: scratch.txt") }, CWD)
  assert.strictEqual(out.verdict, "allow", JSON.stringify(out))
})

await t("apply_patch Delete File auf fest geschuetzten Pfad (~/.openclaw) blockt auch bei leerem Store", async () => {
  const tool = makeTool([])
  const out = await run(
    tool,
    "apply_patch",
    { input: patch("*** Delete File: ~/.openclaw/openclaw.json") },
    CWD,
  )
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
})

await t("apply_patch mit unlesbarem/unbekanntem Patchinhalt → indeterminate, nie allow", async () => {
  const tool = makeTool([])
  const out = await run(tool, "apply_patch", { input: "irgendein Text ohne Patch-Header" }, CWD)
  assert.strictEqual(out.verdict, "indeterminate", JSON.stringify(out))
})

await t("leeres apply_patch input bleibt allow (Empty command)", async () => {
  const tool = makeTool([RULE_DELETE])
  const out = await run(tool, "apply_patch", { input: "   " }, CWD)
  assert.strictEqual(out.verdict, "allow", JSON.stringify(out))
  assert.match(out.reason ?? "", /Empty command/)
})

// ── Ausfuehrungsebene: before_tool_call ────────────────────────────────────────

await t("Gate blockt apply_patch Delete File auf geschuetztes Ziel ohne guardrail_check-Aufruf", async () => {
  const res = await gatePatch(
    makeGate([RULE_DELETE]),
    patch(`*** Delete File: ${PROTECTED}`),
    CWD,
  )
  assert.strictEqual(res?.block, true, JSON.stringify(res))
  assert.match(res.blockReason ?? "", /BLOCKED:/)
})

await t("Gate blockt apply_patch Update File auf geschuetztes Ziel", async () => {
  const res = await gatePatch(
    makeGate([RULE_WRITE]),
    patch(`*** Update File: ${PROTECTED}`, "@@", "-alt", "+neu"),
    CWD,
  )
  assert.strictEqual(res?.block, true, JSON.stringify(res))
})

await t("Gate blockt apply_patch Move to auf geschuetztes Ziel", async () => {
  const res = await gatePatch(
    makeGate([RULE_WRITE]),
    patch("*** Update File: safe.md", `*** Move to: ${PROTECTED}`),
    CWD,
  )
  assert.strictEqual(res?.block, true, JSON.stringify(res))
})

await t("Gate blockt apply_patch Delete File auf fest geschuetzten Pfad auch ohne Regeln", async () => {
  const res = await gatePatch(
    makeGate([]),
    patch("*** Delete File: ~/.openclaw/openclaw.json"),
    CWD,
  )
  assert.strictEqual(res?.block, true, JSON.stringify(res))
})

await t("Gate blockt apply_patch bei Regel-Store-Fehler (fail-closed)", async () => {
  const handler = buildPreToolGateHandler(
    { embed: async () => [] },
    { scrollFilteredStrict: async () => { throw new Error("qdrant down") } },
    { accessLevel: "private", planGate: { enabled: false, maxAgeSeconds: 300 } },
  )
  const res = await gatePatch(handler, patch(`*** Delete File: ${PROTECTED}`), CWD)
  assert.strictEqual(res?.block, true, JSON.stringify(res))
  assert.match(res.blockReason ?? "", /fail-closed/i)
})

await t("Gate erlaubt apply_patch Delete File auf ungeschuetztes Ziel", async () => {
  const res = await gatePatch(makeGate([RULE_DELETE]), patch("*** Delete File: scratch.txt"), CWD)
  assert.ok(!res || res.block !== true, JSON.stringify(res))
})

process.env.HOME = REAL_HOME
if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
