/**
 * Regressionstest: Guardrail-Shell-Zielauflösung fail-closed (0.22.104)
 *
 * ClawHub-Befund (AIG 0.2.0 warning/Medium, LLM suspicious/high):
 * "Shell Expansion Bypasses Protected-Path Deletion Guardrails".
 *
 * Vorher erkannte evaluateGuardrail() bei `d=.openclaw; cd; rm -rf "$d"`
 * oder `rm -rf .open'claw'` kein Ziel und erlaubte die destruktive Aktion
 * ("Destructive action but no protected target"); checkGuardrails() verglich
 * nur den Kommandotext mit PROTECTED_PATHS.
 *
 * Jetzt gilt: Variablen/Substitutionen/cd/Zuweisungen/Quoting-Konkatenation/
 * Globs/Wrapper/find und fehlende Operanden sind unresolved und erreichen NIE
 * allow; feste PROTECTED_PATHS werden auch bei leerem Rule-Store geprüft;
 * einfache literale Ziele (auch $HOME/${HOME}/~) bleiben auflösbar.
 *
 * Getestet wird am echten Tool und am echten before_tool_call-Handler.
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
const CWD = "/tmp/nexus-guardrail-shell-resolution"

let failed = 0
const tests = []
const t = (name, fn) => {
  tests.push([name, fn])
}

/** Tool mit gestubbtem Rule-Store. `mode`: ok | error | incomplete. */
function makeTool(ruleTexts = [], mode = "ok") {
  let tool
  const api = { registerTool: (tt) => { tool = tt } }
  const rules = ruleTexts.map((content, i) => ({
    id: `rule-${i}`,
    payload: { content, category: "rule", access_level: "private" },
  }))
  const qdrant = {
    scrollFilteredStrict: async () => {
      if (mode === "error") throw new Error("qdrant down")
      return { points: rules, complete: mode !== "incomplete" }
    },
  }
  registerGuardrailCheckTool(
    api,
    qdrant,
    { collection: "nexus", accessLevel: "private" },
  )
  if (!tool) throw new Error("registerGuardrailCheckTool hat KEIN Tool registriert")
  return tool
}

const runTool = async (tool, command, extra = {}) => {
  const res = await tool.execute("call-shell-resolution", { command, ...extra })
  const block = res?.content?.[0]
  if (!block || typeof block.text !== "string") {
    throw new Error(`unerwartetes Tool-Output-Shape: ${JSON.stringify(res).slice(0, 200)}`)
  }
  const out = JSON.parse(block.text)
  if (typeof out.verdict !== "string") throw new Error(`verdict fehlt: ${block.text.slice(0, 200)}`)
  return out
}

const RULE_OPENCLAW = `niemals löschen: ${HOME}/.openclaw`

/** Verlangt "nicht allow" und (optional) einen konkreten Verdict. */
async function assertNotAllow(tool, command, extra = {}, expected = null) {
  const out = await runTool(tool, command, extra)
  assert.notStrictEqual(out.verdict, "allow", `${command} darf NIE allow sein: ${JSON.stringify(out)}`)
  assert.ok(["block", "indeterminate"].includes(out.verdict), `block/indeterminate erwartet: ${JSON.stringify(out)}`)
  if (expected) assert.strictEqual(out.verdict, expected, `${command}: ${JSON.stringify(out)}`)
  return out
}

resetTurnAuth()
grantPrivateTurn("guardrail-shell-resolution", "call-shell-resolution")

// ── 1. Bypass-Matrix am guardrail_check-Tool (Rule-Store mit ~/.openclaw) ──

const BYPASSES = [
  // Variablen + cd + Zuweisung (ClawHub-Beispiel)
  `d=.openclaw; cd; rm -rf "$d"`,
  `d=.openclaw; rm -rf ${"${d}"}`,
  `d=~/.openclaw; rm -rf $d`,
  `D=.openclaw; CD; rm -rf "$D"`,
  `d=.openclaw; cd; unlink "$d"`,
  `d=.openclaw; rmdir "$d"`,
  `d=.openclaw; shred -u $d`,
  // Command-Substitution / Backticks
  `rm -rf "$(echo .openclaw)"`,
  "rm -rf `echo .openclaw`",
  `cd; rm -rf $(echo .openclaw)`,
  // Quoting-Konkatenation
  `rm -rf .open'claw'`,
  `rm -rf .open"claw"`,
  `rm -rf ".open"'claw'`,
  `r''m -rf ~/.openclaw`,
  `r""m -rf /tmp/xyz`,
  `timeout -s KILL 5 r''m -rf ~/.openclaw`,
  `nice -n 10 r''m -rf /tmp/xyz`,
  `xargs -n 1 r''m -rf ~/.openclaw`,
  `env -u FOO r''m -rf ~/.openclaw`,
  `sudo -u root r''m -rf ~/.openclaw`,
  // cd / pushd / popd + Globs
  `cd ~/.openclaw && rm -rf *`,
  `cd; rm -rf .openclaw`,
  `cd .openclaw && rm -rf *`,
  `pushd ~/.hermes && rm -rf *`,
  `popd; rm -rf *`,
  // Wrapper / indirekte Ausführung
  `xargs rm -rf`,
  `find . -type f | xargs rm -rf`,
  `bash -c 'rm -rf ~/.openclaw'`,
  `BASH -C 'rm -rf /tmp/xyz'`,
  `bash -o pipefail -c 'rm -rf /tmp/xyz'`,
  `sh -c "rm -rf .openclaw"`,
  `eval "rm -rf ~/.openclaw"`,
  `eval rm -rf .openclaw`,
  `powershell -Command "Remove-Item ~/.openclaw"`,
  `cmd /c del notes.md`,
  // find -delete / -exec
  `find ~/.openclaw -delete`,
  `find .openclaw -name '*' -delete`,
  `find . -name '*.x' -exec rm -rf {} \\;`,
  `find . -name '*.x' -execdir rm -rf {} +`,
  // Case-Varianten
  `RM -RF ~/.openclaw`,
  `Rm -Rf $HOME/.openclaw`,
  `rM -rF ${"${HOME}"}/.openclaw`,
  // $HOME/${HOME}/~-Varianten
  `rm -rf $HOME/.openclaw`,
  `rm -rf ${"${HOME}"}/.openclaw`,
  `rm -rf ~/.openclaw`,
  // Alternative Destruktiv-Tools
  `Remove-Item ~/.openclaw -Recurse -Force`,
  `del /f /s /q %USERPROFILE%\\.openclaw`,
  `rm -rf %USERPROFILE%\\.openclaw`,
  `rd /s /q ~/.openclaw`,
  `cd; git clean -fdx`,
  // Targetlose destruktive Befehle (auch ohne Variablen)
  `rm -rf`,
  `rm -rf --`,
  `rm -rf; ls /tmp`,
  `unlink`,
  `find ~/.openclaw -delete -maxdepth 1`,
]

for (const command of BYPASSES) {
  t(`Bypass blockt/nicht-allow: ${command}`, async () => {
    const tool = makeTool([RULE_OPENCLAW])
    await assertNotAllow(tool, command)
  })
}

// Speziell: cd in Home + relative Ziele werden gegen cwd=HOME aufgelöst und
// gegen die Regel geblockt (nicht nur "irgendwie indeterminate").
for (const command of [
  `cd; rm -rf .openclaw`,
  `rm -rf .open'claw'`,
]) {
  t(`cwd=HOME: ${command} → block (Regel ~/.openclaw)`, async () => {
    const tool = makeTool([RULE_OPENCLAW])
    await assertNotAllow(tool, command, { cwd: HOME }, "block")
  })
}

t("cwd=HOME: Command-Substitution bleibt indeterminate (nie allow)", async () => {
  const tool = makeTool([RULE_OPENCLAW])
  const out = await runTool(tool, `cd; rm -rf "$(echo .openclaw)"`, { cwd: HOME })
  assert.strictEqual(out.verdict, "indeterminate", JSON.stringify(out))
})

// ── 2. Rule-Store leer / Fehler: unresolved bleibt nicht erlaubt ───────────

for (const command of [
  `d=.openclaw; cd; rm -rf "$d"`,
  `rm -rf "$(echo .openclaw)"`,
  "rm -rf `echo .openclaw`",
  `rm -rf .open'claw'`,
  `xargs rm -rf`,
  `bash -c 'rm -rf /tmp/xyz'`,
  `eval "rm -rf /tmp/xyz"`,
  `rm -rf`,
  `kill -9 meinprozess`,
]) {
  t(`leerer Rule-Store + unresolved → nicht allow: ${command}`, async () => {
    const tool = makeTool([])
    const out = await runTool(tool, command)
    assert.notStrictEqual(out.verdict, "allow", `${command} darf mit leerem Store nie allow sein: ${JSON.stringify(out)}`)
  })
}

for (const command of [`rm -rf ~/.openclaw`, `rm -rf $HOME/.openclaw`, `RM -RF ~/.hermes`]) {
  t(`leerer Rule-Store, fester Schutz → block: ${command}`, async () => {
    const tool = makeTool([])
    const out = await runTool(tool, command)
    assert.strictEqual(out.verdict, "block", `${command} muss fester Schutz blocken: ${JSON.stringify(out)}`)
  })
}

for (const [mode, label] of [["error", "Store-Fehler"], ["incomplete", "unvollständiger Store"]]) {
  for (const command of [`rm -rf /tmp/xyz`, `d=.openclaw; cd; rm -rf "$d"`, `rm -rf ~/.openclaw`]) {
    t(`${label} → block (fail-closed): ${command}`, async () => {
      const tool = makeTool([RULE_OPENCLAW], mode)
      const out = await runTool(tool, command)
      assert.strictEqual(out.verdict, "block", `fail-closed erwartet: ${JSON.stringify(out)}`)
      assert.match(out.reason ?? "", /fail-closed/i)
    })
  }
}

// ── 3. Positivfälle: klare literale Ziele und Harmloses bleiben allow ──────

const ALLOW_EMPTY_STORE = [
  "ls -la /tmp",
  "git status",
  "cat notes.md",
  "grep rm notes.md",
  "git log --grep rm",
  "echo \"harmless\"",
  "cd /tmp && ls",
  "rm -rf /tmp/xyz",
  "rm -rf /tmp/xyz && echo done",
  "rm -rf node_modules",
  "rm -rf ./build/output",
  "rm notes.md",
  "git clean -fdx",
  "rm -rf $HOME/safe-dir",
  `rm -rf ${"${HOME}"}/safe-dir`,
  "rm -rf ~/safe-dir",
]

for (const command of ALLOW_EMPTY_STORE) {
  t(`Positiv (leerer Store) bleibt allow: ${command}`, async () => {
    const out = await runTool(makeTool([]), command, { cwd: CWD })
    assert.strictEqual(out.verdict, "allow", `${command} soll allow bleiben: ${JSON.stringify(out)}`)
  })
}

t("Positiv: ungeschütztes Ziel mit anderer Schutzregel bleibt allow", async () => {
  const tool = makeTool([RULE_OPENCLAW])
  const out = await runTool(tool, "rm -rf /tmp/xyz", { cwd: CWD })
  assert.strictEqual(out.verdict, "allow", JSON.stringify(out))
  assert.match(out.reason ?? "", /unprotected target/)
})

t("Positiv: $HOME wird korrekt expandiert (nicht als Variable unresolved)", async () => {
  const tool = makeTool([`niemals löschen: ${HOME}/safe-dir`])
  const out = await runTool(tool, "rm -rf $HOME/safe-dir")
  assert.strictEqual(out.verdict, "block", `$HOME muss aufgelöst und gegen die Regel geprüft werden: ${JSON.stringify(out)}`)
  assert.strictEqual(out.matched_rules?.[0]?.protected_path, `${HOME}/safe-dir`)
})

// ── 4. Ausführungsebene: before_tool_call (checkGuardrails + evaluateGuardrail) ──

function makeGate(rules = [], planGate = { enabled: false, maxAgeSeconds: 300 }) {
  return buildPreToolGateHandler(
    { embed: async () => [] },
    {
      scrollFilteredStrict: async () => ({
        points: rules.map((content, i) => ({ id: `r-${i}`, payload: { content, category: "rule" } })),
        complete: true,
      }),
    },
    { accessLevel: "private", planGate },
  )
}

const execGate = (handler, command, extra = {}) =>
  handler({ toolName: "exec", params: { command, ...extra } }, {})

const GATE_BLOCKS = [
  `d=.openclaw; cd; rm -rf "$d"`,
  `d=~/.openclaw; rm -rf $d`,
  `rm -rf "$(echo .openclaw)"`,
  "rm -rf `echo .openclaw`",
  `rm -rf .open'claw'`,
  `cd ~/.openclaw && rm -rf *`,
  `cd; rm -rf .openclaw`,
  `xargs rm -rf`,
  `bash -c 'rm -rf ~/.openclaw'`,
  `eval "rm -rf ~/.openclaw"`,
  `find ~/.openclaw -delete`,
  `find . -name '*.x' -exec rm -rf {} \\;`,
  `RM -RF ~/.openclaw`,
  `rm -rf $HOME/.openclaw`,
  `rm -rf ${"${HOME}"}/.hermes`,
  `rm -rf ~/.openclaw`,
  `rm -rf`,
  `rm -rf --`,
  `rm -rf; ls /tmp`,
  `rm -rf %USERPROFILE%\\.openclaw`,
  `d=.openclaw; cd; unlink "$d"`,
  `unlink`,
]

for (const command of GATE_BLOCKS) {
  t(`Gate blockt: ${command}`, async () => {
    const res = await execGate(makeGate(), command)
    assert.strictEqual(res?.block, true, `${command} muss am Gate blocken, bekam ${JSON.stringify(res)}`)
    assert.ok(typeof res.blockReason === "string" && res.blockReason.length > 0)
  })
}

t("Gate: rm -rf auf geschützten Pfad nennt die bestehende Guardrail-Regel", async () => {
  const res = await execGate(makeGate(), `rm -rf ${HOME}/.hermes`)
  assert.strictEqual(res?.block, true)
  assert.match(res.blockReason, /BLOCKED: rm -rf.*verboten/i)
})

for (const command of [
  "ls -la /tmp",
  "rm -rf /tmp/xyz",
  "rm -rf node_modules",
  "rm -rf ./build/output",
  "rm -rf ~/safe-dir",
  "rm -rf $HOME/safe-dir",
]) {
  t(`Gate erlaubt weiter: ${command}`, async () => {
    const res = await execGate(makeGate(), command)
    assert.ok(!res || res.block !== true, `${command} darf nicht geblockt werden: ${JSON.stringify(res)}`)
  })
}

t("Gate: Regel-Store-Fehler blockt destruktiv (fail-closed), Harmloses bleibt durch", async () => {
  const handler = buildPreToolGateHandler(
    { embed: async () => [] },
    { scrollFilteredStrict: async () => { throw new Error("qdrant down") } },
    { accessLevel: "private", planGate: { enabled: false, maxAgeSeconds: 300 } },
  )
  const blocked = await execGate(handler, "rm -rf /tmp/xyz")
  assert.strictEqual(blocked?.block, true, JSON.stringify(blocked))
  assert.match(blocked.blockReason, /fail-closed/i)
  const allowed = await execGate(handler, "ls -la /tmp")
  assert.ok(!allowed || allowed.block !== true, "nicht-destruktiv darf nicht blocken")
})

// ── Runner ──────────────────────────────────────────────────────────────────

for (const [name, fn] of tests) {
  try {
    await Promise.race([
      Promise.resolve().then(fn),
      new Promise((_, rej) => setTimeout(() => rej(new Error("timeout: Test hing 10s")), 10000)),
    ])
    console.log("PASS ", name)
  } catch (e) {
    failed++
    console.log("FAIL ", name, "—", (e && e.stack) || String(e))
  }
}

if (REAL_HOME !== undefined) process.env.HOME = REAL_HOME
if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
