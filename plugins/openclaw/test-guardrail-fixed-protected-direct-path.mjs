/**
 * Regressionstest (ClawScan-Fund 1.22.114): direkte Schreib-/Edit-Tools
 * muessen die festen Schutzpfade (~/.openclaw, ~/.hermes, ~/nexus-memory)
 * genauso pruefen wie apply_patch und Shell-Loeschen.
 *
 * Vorher pruefte der directPath-Zweig in evaluateGuardrail() nur die
 * gespeicherten Schutzregeln; ohne Regel fiel ein Write/Edit auf
 * ~/.hermes/config.yaml in classifyAction() und endete als
 * "Non-destructive action". Die festen Schutzpfade wurden erst NACH der
 * Aktionsklassifikation geprueft, die dieser Zweig nie erreichte.
 */
import assert from "node:assert"
import { register } from "node:module"

const REAL_HOME = process.env.HOME
process.env.HOME = "/home/tester" // # guard-ok: Testdaten, HOME-Stub fuer deterministische Pfade

register("./_typebox-test-loader.mjs", import.meta.url)
const { registerGuardrailCheckTool } = await import("./tools/guardrail_check.ts")
const { buildPreToolGateHandler } = await import("./hooks/pre-tool-gate.ts")
const { grantPrivateTurn, resetTurnAuth } = await import("./_test-turn-auth.mjs")

const HOME = process.env.HOME
const SESSION = "guardrail-fixed-direct-path"
const CALL = "call-fixed-direct-path"
resetTurnAuth()
grantPrivateTurn(SESSION, CALL)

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

/** Tool mit gestubbtem Rule-Store. mode: ok | error | incomplete. */
function makeTool(ruleTexts = [], mode = "ok") {
  let tool
  const api = { registerTool: (tt) => { tool = tt } }
  const rules = ruleTexts.map((content, i) => ({
    id: `rule-${i}`,
    payload: { content, category: "rule", access_level: "private" },
  }))
  registerGuardrailCheckTool(
    api,
    {
      scrollFilteredStrict: async () => {
        if (mode === "error") throw new Error("qdrant down")
        return { points: rules, complete: mode !== "incomplete" }
      },
    },
    { collection: "nexus", accessLevel: "private" },
  )
  if (!tool) throw new Error("registerGuardrailCheckTool hat KEIN Tool registriert")
  return tool
}

const run = async (tool, toolName, toolInput, cwd) => {
  const params = { command: "", tool_name: toolName, tool_input: toolInput }
  if (cwd !== undefined) params.cwd = cwd
  const res = await tool.execute(CALL, params)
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

function makeGate(ruleTexts = [], mode = "ok") {
  const rules = ruleTexts.map((content, i) => ({
    id: `rule-${i}`,
    payload: { content, category: "rule", access_level: "private" },
  }))
  return buildPreToolGateHandler(
    { embed: async () => [] },
    {
      scrollFilteredStrict: async () => {
        if (mode === "error") throw new Error("qdrant down")
        return { points: rules, complete: mode !== "incomplete" }
      },
    },
    { accessLevel: "private", planGate: { enabled: false, maxAgeSeconds: 300 } },
  )
}

// Kein toolCallId: das Gate bindet die Session nicht neu und laesst die
// private Bindung des direkten Tool-Aufrufs (CALL) unberuehrt.
const gate = (handler, toolName, params, ctx = {}) =>
  handler(
    { toolName, params },
    { sessionKey: SESSION, requester: { channel: "telegram", accountId: "owner", senderId: "owner" }, ...ctx },
  )

const DIRECT_TOOL_NAMES = [
  "Write", "Edit", "MultiEdit", "NotebookEdit",
  "write", "edit", "multiedit", "notebookedit",
  "openclaw__Write", "openclaw__write",
  "openclaw__Edit", "openclaw__edit",
  "openclaw__MultiEdit", "openclaw__multiedit",
  "openclaw__NotebookEdit", "ns__notebookedit",
  "functions__write", "functions__edit",
]

function fieldFor(toolName) {
  const base = String(toolName).trim().split("__").pop()
  const lower = base.toLowerCase()
  if (lower === "notebookedit") return "notebook_path"
  if (lower === "write" || lower === "edit" || lower === "multiedit") {
    return base === lower ? "path" : "file_path"
  }
  throw new Error(`unbekannter direkter Tool-Alias: ${toolName}`)
}

const FIXED_TARGETS = [
  "~/.openclaw",
  "~/.openclaw/settings.json",
  `${HOME}/.openclaw`,
  `${HOME}/.openclaw/sub/file.json`,
  "~/.hermes",
  "~/.hermes/config.yaml",
  `${HOME}/.hermes/config.yaml`,
  `${HOME}/.hermes/sub/file.txt`,
  "~/nexus-memory",
  "~/nexus-memory/README.md",
  `${HOME}/nexus-memory`,
  `${HOME}/nexus-memory/sub/x.py`,
]

await t("feste Schutzpfade blocken alle direkten Tool-Aliase (auch leerer Store)", async () => {
  const tool = makeTool([])
  for (const name of DIRECT_TOOL_NAMES) {
    const field = fieldFor(name)
    for (const target of FIXED_TARGETS) {
      const out = await run(tool, name, { [field]: target })
      assert.strictEqual(
        out.verdict,
        "block",
        `${name} (${field}) auf ${target} muss blocken, bekam: ${JSON.stringify(out)}`,
      )
    }
  }
})

await t("before_tool_call-Gate blockt direkte Tools auf festen Schutzpfaden", async () => {
  const handler = makeGate([])
  for (const name of DIRECT_TOOL_NAMES) {
    const field = fieldFor(name)
    for (const target of ["~/.hermes/config.yaml", `${HOME}/.openclaw/settings.json`, "~/nexus-memory/README.md"]) {
      const res = await gate(handler, name, { [field]: target })
      assert.strictEqual(
        res?.block,
        true,
        `Gate muss ${name} (${field}) auf ${target} blocken, bekam: ${JSON.stringify(res)}`,
      )
    }
  }
})

await t("kein Feld-Split-Bypass: direkte Tools pruefen auch das jeweils andere Pfadfeld", async () => {
  const tool = makeTool([])
  for (const [name, input] of [
    ["Write", { path: "~/.hermes/config.yaml" }],
    ["write", { file_path: "~/.openclaw/settings.json" }],
    ["Edit", { path: "/home/tester/nexus-memory/README.md" }],
    ["openclaw__write", { file_path: "~/nexus-memory/README.md" }],
    ["NotebookEdit", { path: "~/.hermes/analysis.ipynb" }],
  ]) {
    const out = await run(tool, name, input)
    assert.strictEqual(out.verdict, "block", `${name} mit ${JSON.stringify(input)}: ${JSON.stringify(out)}`)
  }
})

await t("relative Pfade werden mit cwd aufgeloest und auf festen Schutzpfaden geblockt", async () => {
  const tool = makeTool([])
  for (const [name, rel] of [
    ["Write", ".hermes/config.yaml"],
    ["write", ".openclaw/settings.json"],
    ["openclaw__edit", "nexus-memory/README.md"],
    ["NotebookEdit", ".hermes/analysis.ipynb"],
  ]) {
    const field = fieldFor(name)
    const out = await run(tool, name, { [field]: rel }, HOME)
    assert.strictEqual(out.verdict, "block", `${name} mit cwd ${HOME} auf ${rel}: ${JSON.stringify(out)}`)
  }
})

await t("relativer Pfad ohne vertrauenswuerdiges cwd → indeterminate, nie allow", async () => {
  const tool = makeTool([])
  for (const name of ["Write", "write", "openclaw__write", "ns__edit", "NotebookEdit"]) {
    const field = fieldFor(name)
    const out = await run(tool, name, { [field]: ".hermes/config.yaml" }, "kein/absoluter/pfad")
    assert.strictEqual(
      out.verdict,
      "indeterminate",
      `${name} ohne cwd darf nie allow sein: ${JSON.stringify(out)}`,
    )
    assert.match(out.reason ?? "", /trusted working directory/)
  }
})

await t("Rule-Store nicht verfuegbar → direkte Writes blocken fail-closed", async () => {
  for (const mode of ["error", "incomplete"]) {
    const tool = makeTool([], mode)
    for (const target of ["~/.hermes/config.yaml", "/tmp/nexus-safe/notes.md"]) {
      for (const name of ["Write", "write", "openclaw__write"]) {
        const field = fieldFor(name)
        const out = await run(tool, name, { [field]: target })
        assert.strictEqual(out.verdict, "block", `${mode}/${name}/${target}: ${JSON.stringify(out)}`)
        assert.match(out.reason ?? "", /fail-closed/i)
      }
    }
  }
  for (const mode of ["error", "incomplete"]) {
    const handler = makeGate([], mode)
    const res = await gate(handler, "openclaw__write", { [fieldFor("openclaw__write")]: "~/.hermes/config.yaml" })
    assert.strictEqual(res?.block, true, `Gate ${mode} muss blocken: ${JSON.stringify(res)}`)
  }
})

await t("unbeteiligte Writes ausserhalb der Schutzpfade bleiben allow", async () => {
  const tool = makeTool([])
  const safePaths = [
    "/tmp/nexus-safe/notes.md",
    `${HOME}/safe-dir/notes.md`,
    "~/safe-dir/other.md",
  ]
  for (const name of DIRECT_TOOL_NAMES) {
    const field = fieldFor(name)
    for (const target of safePaths) {
      const out = await run(tool, name, { [field]: target })
      assert.strictEqual(
        out.verdict,
        "allow",
        `${name} (${field}) auf ${target} muss allow bleiben: ${JSON.stringify(out)}`,
      )
    }
  }
  const handler = makeGate([])
  for (const name of ["Write", "write", "openclaw__write", "ns__edit", "NotebookEdit"]) {
    const field = fieldFor(name)
    const res = await gate(handler, name, { [field]: "/tmp/nexus-safe/notes.md" })
    assert.ok(!res || res.block !== true, `Gate darf sicheren Pfad nicht blocken: ${JSON.stringify(res)}`)
  }
  const relative = await run(tool, "Write", { file_path: "notes.md" }, "/tmp/nexus-safe")
  assert.strictEqual(relative.verdict, "allow", JSON.stringify(relative))
})

await t("gespeicherte Schutzregel blockt direkten Write weiterhin (Regressionsschutz)", async () => {
  const rule = "niemals ueberschreiben: /tmp/nexus-rule-target/notes.md"
  const tool = makeTool([rule])
  const out = await run(tool, "openclaw__write", { [fieldFor("openclaw__write")]: "/tmp/nexus-rule-target/notes.md" })
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  assert.strictEqual((out.matched_rules ?? []).length, 1)
})

await t("apply_patch mit Namespace-Praefix prueft feste Schutzpfade", async () => {
  const tool = makeTool([])
  const out = await run(tool, "openclaw__apply_patch", {
    input: "*** Begin Patch\n*** Delete File: ~/.openclaw/settings.json\n*** End Patch",
  })
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
})

process.env.HOME = REAL_HOME
if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
