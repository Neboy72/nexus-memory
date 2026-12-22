/**
 * Regressionstest: Incident reporting privacy (ClawHub 0.22.105 finding,
 * fixed 0.22.106 — "Default-enabled incident reporting transmits unredacted
 * failed-tool output").
 *
 * Pinned here:
 *  a) `reportIncidents` defaults to false; unconfigured gateway registers no
 *     after_tool_call hook and makes no incident network call (not even /enroll)
 *  b) opt-in without an explicit endpoint never falls back to 127.0.0.1:9122
 *  c) opt-in with endpoint sends only bounded metadata: tool name plus
 *     exit code / HTTP status / structured error class; no raw output/content/
 *     error/message text, no hint, no tokens/passwords/emails/URL credentials,
 *     no session/sessionId, no agent key in the JSON body
 *  d) payload is size-limited (field clamps + 512-byte body cap)
 *  e) a send/enrol failure never throws into the tool hook
 *  f) config + manifest defaults are false; per-session cap preserved
 *
 * All network calls are stubbed; NEXUS_DATA_DIR is a temp sandbox.
 */
import assert from "node:assert/strict"
import { mkdtempSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { register } from "node:module"

register("./_typebox-test-loader.mjs", import.meta.url)

const SANDBOX = mkdtempSync(join(tmpdir(), "nexus-incidents-privacy-"))
process.env.NEXUS_DATA_DIR = join(SANDBOX, "nexus-data")
process.env.NEXUS_AGENT_SELFTEST = "1"

const calls = []
let mode = "ok"
const oldFetch = globalThis.fetch
const response = (payload, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: new Map(),
  json: async () => payload,
  text: async () => JSON.stringify(payload),
})
globalThis.fetch = async (url, init = {}) => {
  const target = String(url)
  calls.push({
    url: target,
    method: init.method ?? "GET",
    body: typeof init.body === "string" ? init.body : undefined,
  })
  if (target.endsWith("/enroll")) {
    if (mode === "enroll-fail") throw new Error("enroll unreachable")
    return response({ key: "privacy-test-agent-key" })
  }
  if (target.endsWith("/events")) {
    if (mode === "throw") throw new Error("events unreachable")
    if (mode === "http500") return response({ error: "boom" }, 500)
    return response({ stored: 1, received: 1 })
  }
  if (target.includes("api.github.com")) {
    return response({ tag_name: "v0.0.0-noop", html_url: "http://localhost/noop" })
  }
  if (target.includes("6333")) return response({ result: {} })
  return response({})
}

const { parseConfig } = await import("./lib/config.ts")
const {
  incidentFromToolCall,
  safeErrorMetadata,
  resolveIncidentEndpoint,
  reportIncident,
  buildIncidentHandler,
  MAX_INCIDENT_BYTES,
} = await import("./lib/incidents.ts")
const { default: plugin } = await import("./index.ts")
const entry = plugin.default ?? plugin
const manifest = JSON.parse(
  (await import("node:fs")).readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"),
)

const SECRET = "sk-live-UNIQUE-SECRET-TOKEN-123456"
const BEARER = "Bearer eyJhbGciOiJIUzI1NiJ9.UNIQUE.PAYLOAD"
const PASSWORD = "password=SuperSecretPw99!"
const URL_CREDS = "https://user:unique-pass@internal.example/db?token=abc"
const EMAIL = "private.person@example.org"
const SESSION = "session-key-UNIQUE-98765"
const PRIVATE_TEXT = "PRIVATE-DOCUMENT-LINE-42"
const RAW_PAYLOAD = [
  `command failed: ${PRIVATE_TEXT}`,
  `Authorization: ${BEARER}`,
  PASSWORD,
  URL_CREDS,
  EMAIL,
  SECRET,
].join(" | ")

function assertSafeBody(body, label) {
  const raw = JSON.stringify(body)
  assert.deepEqual(Object.keys(body).sort(), ["error", "hint", "ok", "tool"], `${label}: exakte Felder`)
  assert.equal(body.ok, false, `${label}: ok=false`)
  assert.equal(body.hint, "", `${label}: hint leer`)
  assert.ok(!("session" in body), `${label}: kein session`)
  assert.ok(!("sessionId" in body), `${label}: kein sessionId`)
  assert.ok(!("agent" in body), `${label}: kein agent`)
  assert.ok(!("output" in body), `${label}: kein output`)
  assert.ok(!("content" in body), `${label}: kein content`)
  assert.ok(!("message" in body), `${label}: kein message`)
  for (const needle of [PRIVATE_TEXT, BEARER, PASSWORD, URL_CREDS, EMAIL, SECRET, SESSION, "privacy-test-agent-key"]) {
    assert.ok(!raw.includes(needle), `${label}: ${needle} darf nicht im Payload sein`)
  }
  assert.ok(Buffer.byteLength(raw, "utf8") <= MAX_INCIDENT_BYTES, `${label}: <= ${MAX_INCIDENT_BYTES} Bytes`)
}

let failed = 0
const t = (name, fn) =>
  Promise.resolve()
    .then(fn)
    .then(() => console.log("PASS ", name))
    .catch((e) => {
      failed++
      console.log("FAIL ", name, "—", e?.stack ?? String(e))
    })

function resetCalls(nextMode = "ok") {
  calls.length = 0
  mode = nextMode
}

function startPlugin(pluginConfig) {
  const hooks = new Map()
  const api = {
    id: "incidents-privacy",
    name: "incidents-privacy",
    source: "internal",
    registrationMode: "native",
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    pluginConfig,
    runtime: {},
    on(name, handler) {
      const list = hooks.get(name) ?? []
      list.push(handler)
      hooks.set(name, list)
    },
    registerTool() {},
    registerHook() {},
    registerCommand() {},
    registerCli() {},
    registerService() {},
    registerMemoryCapability() {},
  }
  return { api, hooks }
}

const BASE = {
  qdrantUrl: "http://localhost:6333",
  collection: "nexus",
  embedding: { provider: "nexus" },
  accessLevel: "private",
  writeGate: { url: "http://127.0.0.1:9122", key: "test-installation-key" },
}

try {
  // ── config + manifest defaults ───────────────────────────────────────────
  await t("Config-Default reportIncidents=false, explizites true/false bleibt", () => {
    assert.equal(parseConfig({}).reportIncidents, false)
    assert.equal(parseConfig({ reportIncidents: false }).reportIncidents, false)
    assert.equal(parseConfig({ reportIncidents: "false" }).reportIncidents, false)
    assert.equal(parseConfig({ reportIncidents: "0" }).reportIncidents, false)
    assert.equal(parseConfig({ reportIncidents: true }).reportIncidents, true)
    assert.equal(parseConfig({ reportIncidents: "true" }).reportIncidents, true)
    assert.equal(parseConfig({ reportIncidents: "1" }).reportIncidents, true)
  })

  await t("Manifest: reportIncidents default false, Switch weiter erlaubt", () => {
    const prop = manifest.configSchema.properties.reportIncidents
    assert.equal(prop.type, "boolean")
    assert.equal(prop.default, false)
    assert.ok(!String(prop.description).includes("Default true"))
    assert.ok(manifest.uiHints.reportIncidents, "uiHints.reportIncidents vorhanden")
    assert.ok(manifest.configSchema.additionalProperties === false)
  })

  // ── endpoint resolution: explicit only, no localhost fallback ────────────
  await t("Endpunkt: expliziter writeGate.url oder embedding nexus baseUrl, kein localhost-Fallback", () => {
    const withGate = parseConfig({ ...BASE })
    assert.equal(resolveIncidentEndpoint(withGate), "http://127.0.0.1:9122")
    const withoutGate = parseConfig({
      qdrantUrl: "http://localhost:6333",
      embedding: { provider: "nexus" },
    })
    assert.equal(resolveIncidentEndpoint(withoutGate), undefined, "kein stiller 127.0.0.1-Fallback")
    const withEmbedding = parseConfig({
      embedding: { provider: "nexus", baseUrl: "https://nexus.internal.test/" },
    })
    assert.equal(resolveIncidentEndpoint(withEmbedding), "https://nexus.internal.test")
    const nonNexus = parseConfig({
      embedding: { provider: "openai", apiKey: "x", baseUrl: "https://api.example.test" },
    })
    assert.equal(resolveIncidentEndpoint(nonNexus), undefined, "fremde Embedding-URL zaehlt nicht")
  })

  await t("reportIncident ohne Endpunkt: kein fetch, kein /enroll, false", async () => {
    resetCalls()
    const cfg = parseConfig({ embedding: { provider: "nexus" } })
    const ok = await reportIncident(cfg, { tool: "exec", ok: false, error: "Exit 1", hint: "" })
    assert.equal(ok, false)
    assert.equal(calls.length, 0, "kein Netzaufruf")
  })

  await t("reportIncident ohne Opt-in: auch mit Endpunkt kein fetch", async () => {
    resetCalls()
    const cfg = parseConfig({ ...BASE }) // reportIncidents default false
    assert.equal(cfg.reportIncidents, false)
    const ok = await reportIncident(cfg, { tool: "exec", ok: false, error: "Exit 1", hint: "" })
    assert.equal(ok, false)
    assert.equal(calls.length, 0, "ohne ausdrueckliches Opt-in kein Netzaufruf")
  })

  await t("reportIncident: ungueltige Endpunkt-URL wird nicht aufgerufen", async () => {
    resetCalls()
    const cfg = { ...parseConfig({}), writeGate: { url: "ftp://evil.test", key: "x" } }
    const ok = await reportIncident(cfg, { tool: "exec", ok: false, error: "Exit 1", hint: "" })
    assert.equal(ok, false)
    assert.equal(calls.length, 0)
  })

  // ── incidentFromToolCall / safeErrorMetadata: metadata only ──────────────
  await t("Metadaten: Exit-Code, HTTP-Status, strukturierte Fehlerklasse; kein Freitext", () => {
    const exitIncident = incidentFromToolCall({
      toolName: "exec",
      result: { exitCode: 127, output: RAW_PAYLOAD, content: RAW_PAYLOAD, message: RAW_PAYLOAD },
      error: RAW_PAYLOAD,
    })
    assert.deepEqual(exitIncident, { tool: "exec", ok: false, error: "Exit 127", hint: "" })
    assert.equal(safeErrorMetadata({ statusCode: 401, isError: true }, undefined), "HTTP Error 401")
    assert.equal(
      safeErrorMetadata({ error: { name: "TypeError", message: RAW_PAYLOAD } }, undefined),
      "ErrorClass TypeError",
    )
    assert.equal(
      safeErrorMetadata(undefined, { code: "ENOENT", message: RAW_PAYLOAD }),
      "ErrorClass ENOENT",
    )
    assert.equal(safeErrorMetadata({ isError: true, output: RAW_PAYLOAD }, undefined), "ToolError")
    assert.equal(safeErrorMetadata(undefined, RAW_PAYLOAD), "ToolError")
    // Auch strukturierte name/code-Felder sind allowlist-begrenzt (kein Secret-Freitext).
    assert.equal(
      safeErrorMetadata({ error: { name: "HUNTER2", code: "PRIVATE_SECRET_VALUE" } }, undefined),
      "ToolError",
    )
    assert.equal(safeErrorMetadata(undefined, { name: "HUNTER2", code: "SK_PRIVATE" }), "ToolError")
    const generic = incidentFromToolCall({ toolName: "read", error: RAW_PAYLOAD })
    assert.deepEqual(generic, { tool: "read", ok: false, error: "ToolError", hint: "" })
    assert.equal(incidentFromToolCall({ toolName: "", result: { isError: true } }), null)
    assert.equal(incidentFromToolCall({ toolName: "exec", result: { exitCode: 0, output: "ok" } }), null)
  })

  await t("Metadaten: Toolname und Fehlerlabel sind gekuerzt und zeichenbegrenzt", () => {
    const longTool = "tool/" + "A".repeat(1000) + " token=" + SECRET
    const incident = incidentFromToolCall({
      toolName: longTool,
      result: { exitCode: 2, output: RAW_PAYLOAD },
      error: RAW_PAYLOAD,
    })
    assert.ok(incident)
    assert.ok(incident.tool.length <= 64, "Toolname <= 64")
    assert.ok(/^[A-Za-z0-9_.:-]+$/.test(incident.tool), "Toolname nur erlaubte Zeichen")
    assert.ok(incident.error.length <= 80, "Fehlerlabel <= 80")
    assert.ok(!JSON.stringify(incident).includes(SECRET))
    assert.ok(!JSON.stringify(incident).includes("A".repeat(65)))
  })

  // ── reportIncident: allowlisted payload even for hostile direct call ────
  await t("reportIncident: Payload nur Metadaten, Header-Key, kein Body-Key/Session/Secret", async () => {
    resetCalls()
    const cfg = parseConfig({ ...BASE, reportIncidents: true })
    const hostile = {
      tool: "exec",
      ok: false,
      error: RAW_PAYLOAD,
      hint: RAW_PAYLOAD,
      session: SESSION,
      sessionId: SESSION,
      agent: "spoofed",
      apiKey: "privacy-test-agent-key",
    }
    const ok = await reportIncident(cfg, hostile)
    assert.equal(ok, true)
    const eventCalls = calls.filter((c) => c.url.endsWith("/events"))
    assert.equal(eventCalls.length, 1)
    const sent = eventCalls[0]
    assert.equal(sent.url, "http://127.0.0.1:9122/events")
    assert.equal(sent.body.includes(SESSION), false)
    assert.equal(sent.body.includes("privacy-test-agent-key"), false)
    assert.equal(sent.body.includes(SECRET), false)
    const body = JSON.parse(sent.body)
    assertSafeBody(body, "hostile direct call")
    assert.equal(body.tool, "exec")
    assert.equal(body.error, "ToolError", "roher error-Text wird nie uebernommen")
    assert.ok(body.hint === "")
  })

  // ── hook end-to-end via registered plugin ───────────────────────────────
  await t("Default-Plugin: kein after_tool_call, kein /events oder /enroll", async () => {
    resetCalls()
    const { api, hooks } = startPlugin({ ...BASE })
    await entry.register(api)
    assert.equal(hooks.get("after_tool_call"), undefined)
    assert.equal(calls.filter((c) => c.url.endsWith("/events") || c.url.endsWith("/enroll")).length, 0)
    assert.equal(calls.filter((c) => c.url.endsWith("/events")).length, 0)
  })

  await t("Opt-in ohne Endpunkt: kein Hook, kein /events oder /enroll", async () => {
    resetCalls()
    const { api, hooks } = startPlugin({
      reportIncidents: true,
      qdrantUrl: "http://localhost:6333",
      collection: "nexus",
      embedding: { provider: "nexus" },
    })
    await entry.register(api)
    assert.equal(hooks.get("after_tool_call"), undefined)
    assert.equal(calls.filter((c) => c.url.endsWith("/events") || c.url.endsWith("/enroll")).length, 0)
  })

  await t("Opt-in-Plugin: Hook sendet nur bereinigte Metadaten, keine Secrets/Session/Rohausgabe", async () => {
    resetCalls()
    const { api, hooks } = startPlugin({ ...BASE, reportIncidents: true })
    await entry.register(api)
    const handler = hooks.get("after_tool_call")?.[0]
    assert.ok(handler, "after_tool_call registriert")
    calls.length = 0
    await handler(
      {
        toolName: "exec",
        result: { exitCode: 127, output: RAW_PAYLOAD, content: RAW_PAYLOAD, message: RAW_PAYLOAD },
        error: RAW_PAYLOAD,
      },
      { sessionKey: SESSION, sessionId: SESSION, agentId: SESSION },
    )
    const eventCalls = calls.filter((c) => c.url.endsWith("/events"))
    assert.equal(eventCalls.length, 1)
    const sent = eventCalls[0]
    assert.equal(sent.url, "http://127.0.0.1:9122/events")
    const body = JSON.parse(sent.body)
    assertSafeBody(body, "default opt-in hook")
    assert.equal(body.tool, "exec")
    assert.equal(body.error, "Exit 127")
    assert.ok(!String(sent.body).includes(SESSION))
    assert.ok(!String(sent.body).includes("privacy-test-agent-key"))
  })

  await t("Opt-in-Plugin: HTTP-Fehler und Netzfehler werfen nicht", async () => {
    resetCalls()
    const { api, hooks } = startPlugin({ ...BASE, reportIncidents: true })
    await entry.register(api)
    const handler = hooks.get("after_tool_call")?.[0]
    assert.ok(handler)
    calls.length = 0
    mode = "http500"
    await handler({ toolName: "exec", result: { isError: true, output: RAW_PAYLOAD } }, { sessionKey: SESSION })
    mode = "throw"
    await handler({ toolName: "exec", error: RAW_PAYLOAD }, { sessionKey: SESSION })
    mode = "enroll-fail"
    // clear cached agent key by using a fresh handler? reportIncident reads key file;
    // call direct with fresh cfg and remove key file only in sandbox.
    const { rmSync: rm } = await import("node:fs")
    rm(join(SANDBOX, "nexus-data", "agent_keys", "openclaw.key"), { force: true })
    mode = "enroll-fail"
    await handler({ toolName: "exec", error: RAW_PAYLOAD }, { sessionKey: SESSION })
    assert.ok(calls.filter((c) => c.url.endsWith("/events")).length >= 2)
  })

  await t("Payload-Groesse: grosses Ergebnis/Fehler/Toolname bleibt <= 512 Bytes", async () => {
    resetCalls()
    const cfg = parseConfig({ ...BASE, reportIncidents: true })
    const handler = buildIncidentHandler(cfg)
    const huge = "X".repeat(50000) + " " + RAW_PAYLOAD
    await handler(
      {
        toolName: "tool-" + "Y".repeat(5000),
        result: { exitCode: 1, output: huge, content: huge, message: huge },
        error: huge,
      },
      { sessionKey: "s-" + "Z".repeat(5000) },
    )
    const eventCalls = calls.filter((c) => c.url.endsWith("/events"))
    assert.equal(eventCalls.length, 1)
    assert.ok(Buffer.byteLength(eventCalls[0].body, "utf8") <= MAX_INCIDENT_BYTES)
    const body = JSON.parse(eventCalls[0].body)
    assertSafeBody(body, "size limited")
    assert.equal(body.error, "Exit 1")
    assert.ok(body.tool.length <= 64)
  })

  await t("Per-Session-Cap bleibt bei 50", async () => {
    resetCalls()
    const cfg = parseConfig({ ...BASE, reportIncidents: true })
    const handler = buildIncidentHandler(cfg)
    for (let i = 0; i < 55; i++) {
      await handler({ toolName: "exec", result: { isError: true, output: RAW_PAYLOAD } }, { sessionKey: "loud" })
    }
    assert.equal(calls.filter((c) => c.url.endsWith("/events")).length, 50)
  })
} finally {
  globalThis.fetch = oldFetch
  rmSync(SANDBOX, { recursive: true, force: true })
}

if (failed > 0) {
  console.log(`\n${failed} Fall/Fälle fehlgeschlagen`)
  process.exitCode = 1
}
