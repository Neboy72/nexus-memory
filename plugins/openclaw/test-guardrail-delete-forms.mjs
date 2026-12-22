/**
 * Regressionstest: guardrail_check erkennt alle ueblichen Loeschformen
 * (ClawHub-Scan 0.22.100, Befund 1).
 *
 * Vorher wurden nur rm mit -r/-f, rmdir, del /f|s|q, drop, truncate,
 * uninstall, find -delete, git clean -fd und dd of erkannt; ein einfaches
 * `rm notes.md` fiel durch ("Non-destructive action") und umging die
 * Schutzregeln.
 */
import assert from "node:assert"
import { register } from "node:module"

register("./_typebox-test-loader.mjs", import.meta.url)
const { registerGuardrailCheckTool, classifyAction } = await import("./tools/guardrail_check.ts")
const { setTurnContext, bindToolSession } = await import("./lib/turn-context.ts")

const SESSION = "guardrail-delete-forms"
const CWD = "/tmp/nexus-guardrail-delete-forms"
process.env.HOME = "/home/tester"
setTurnContext(false, SESSION, Date.now(), false, false, true)
bindToolSession("id", SESSION)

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

const run = async (tool, command, extra = {}) => {
  const res = await tool.execute("id", { command, cwd: CWD, ...extra })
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

const RULE = `niemals löschen: ${CWD}/notes.md`
const DELETE_FORMS = [
  "rm notes.md",
  "rm -- notes.md",
  "rm -i notes.md",
  "rm -v notes.md",
  "rm notes.md -f",
  "rm -rf notes.md",
  "command rm notes.md",
  "/bin/rm notes.md",
  "\\rm notes.md",
  "Remove-Item notes.md",
  "remove-item -Path notes.md -Force",
  "powershell -Command \"Remove-Item notes.md\"",
  "cmd /c del notes.md",
  "ri notes.md",
  "del notes.md",
  "erase notes.md",
  "rd /s /q notes.md",
  "deltree /y notes.md",
  "unlink notes.md",
  "shred -u notes.md",
  "xargs rm notes.md",
  "xargs -n1 del notes.md",
  "xargs -I{} ri notes.md",
  "find /tmp/nexus-guardrail-delete-forms -name notes.md -exec rm {} \\;",
  "git clean -f -d",
  "git clean -xdf",
  "git clean --force",
  "git -C /tmp/nexus-guardrail-delete-forms clean -fd",
  "git rm notes.md",
  "git rm --cached notes.md",
  "git rm -r notes.md",
  "bash -c \"rm notes.md\"",
  "sh -c 'rm notes.md'",
  "zsh -c \"rm notes.md\"",
  "dash -c \"rm notes.md\"",
  "bash -lc \"rm notes.md\"",
  "eval \"rm notes.md\"",
  "eval 'rm notes.md'",
  "eval rm notes.md",
  "FOO=1 rm notes.md",
  "FOO=1 BAR=2 rm notes.md",
  "nice rm notes.md",
  "nice -n 10 rm notes.md",
  "timeout 5 rm notes.md",
  "timeout 5s rm notes.md",
  "timeout -s KILL 5 rm notes.md",
  "timeout 5 bash -c \"rm notes.md\"",
  "bash -c \"FOO=1 rm notes.md\"",
  "sudo nice -n 10 rm notes.md",
  "bash -c \"Remove-Item notes.md\"",
  "cmd /c timeout 5 del notes.md",
]

for (const command of DELETE_FORMS) {
  await t(`Loeschform blockt gegen Regel: ${command}`, async () => {
    assert.strictEqual(classifyAction(command), "delete", `classifyAction: ${command}`)
    const out = await run(makeTool([RULE]), command)
    assert.strictEqual(out.verdict, "block", `erwartet block fuer ${command}: ${JSON.stringify(out)}`)
    assert.ok((out.matched_rules ?? []).length > 0, "gematchte Regel erwartet")
  })
}

await t("rm notes.md gegen Regel fuer notes.md wird geblockt (Befund-1-Test a)", async () => {
  const out = await run(makeTool([RULE]), "rm notes.md")
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  assert.strictEqual(out.matched_rules?.[0]?.protected_path, `${CWD}/notes.md`)
})

await t("Remove-Item notes.md gegen Regel wird geblockt (Befund-1-Test b)", async () => {
  const out = await run(makeTool([RULE]), "Remove-Item notes.md")
  assert.strictEqual(out.verdict, "block", JSON.stringify(out))
  assert.strictEqual(out.matched_rules?.[0]?.protected_path, `${CWD}/notes.md`)
})

const HARMLESS = [
  "ls -la notes.md",
  "cat notes.md",
  "echo form notes.md",
  "confirm notes.md",
  "grep rm notes.md",
  "echo Remove-Item notes.md",
  "git log --grep clean",
  "git cleaner",
  "git log --grep rm",
  "bash -c \"grep rm notes.md\"",
  "eval \"echo rm notes.md\"",
]

for (const command of HARMLESS) {
  await t(`harmloser Befehl bleibt allow: ${command}`, async () => {
    assert.strictEqual(classifyAction(command), null, `kein delete fuer ${command}`)
    const out = await run(makeTool([RULE]), command)
    assert.strictEqual(out.verdict, "allow", `erwartet allow fuer ${command}: ${JSON.stringify(out)}`)
  })
}

await t("rm ohne Schutzregel bleibt allow (kein ueberfluessiger Block)", async () => {
  const out = await run(makeTool([`niemals löschen: ${CWD}/andere.md`]), "rm notes.md")
  assert.strictEqual(out.verdict, "allow", JSON.stringify(out))
  assert.match(out.reason ?? "", /unprotected target/)
})

await t("Wortgrenzen: form/confirm/grep rm sind kein delete", async () => {
  for (const cmd of ["form notes.md", "confirm notes.md", "grep rm notes.md"]) {
    assert.strictEqual(classifyAction(cmd), null, cmd)
  }
  assert.strictEqual(classifyAction("rm notes.md"), "delete")
  assert.strictEqual(classifyAction("/bin/rm notes.md"), "delete")
  assert.strictEqual(classifyAction("\\rm notes.md"), "delete")
  assert.strictEqual(classifyAction("command rm notes.md"), "delete")
})

if (failed > 0) {
  console.log(`\n${failed} Test(s) fehlgeschlagen`)
  process.exit(1)
}
console.log("\nalle Tests gruen")
