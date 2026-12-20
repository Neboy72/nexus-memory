import test from "node:test"
import assert from "node:assert/strict"
import { NexusClient, parseSse } from "../lib/client.js"
import { resolveConfig, configProblem } from "../lib/config.js"

function fakeFetch(handler) {
  const calls = []
  const impl = async (url, init = {}) => {
    calls.push({ url, init })
    return handler(url, init)
  }
  impl.calls = calls
  return impl
}

const json = (body, status = 200, headers = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: { get: (name) => headers[name.toLowerCase()] || (name.toLowerCase() === "content-type" ? "application/json" : null) },
  text: async () => JSON.stringify(body),
})

const sse = (frames, headers = {}) => ({
  ok: true,
  status: 200,
  headers: { get: (name) => headers[name.toLowerCase()] || (name.toLowerCase() === "content-type" ? "text/event-stream" : null) },
  text: async () => frames.map((frame) => `event: message\ndata: ${JSON.stringify(frame)}\n\n`).join(""),
})

test("recall does the MCP handshake and parses the tool answer", async () => {
  let step = 0
  const fetchImpl = fakeFetch((url) => {
    step += 1
    if (step === 1) {
      assert.equal(url, "http://127.0.0.1:9122/mcp")
      return sse([{ jsonrpc: "2.0", id: 1, result: { protocolVersion: "2025-06-18" } }], { "mcp-session-id": "abc" })
    }
    if (step === 2) {
      return { ok: true, status: 202, headers: { get: () => null }, text: async () => "" }
    }
    return sse([{ jsonrpc: "2.0", id: 2, result: { content: [{ type: "text", text: JSON.stringify({ results: [{ text: "treffer" }] }) }] } }])
  })

  const config = resolveConfig({ apiKey: "test-key", baseUrl: "http://127.0.0.1:9122" })
  const client = new NexusClient(config, fetchImpl)
  const result = await client.recall("wo liegt das backup?", { limit: 3, excludeCategories: ["session"], accessLevel: "private" })

  assert.equal(result.results[0].text, "treffer")
  assert.equal(fetchImpl.calls.length, 3)
  assert.equal(fetchImpl.calls[0].init.headers["x-nexus-service-key"], "test-key")
  assert.equal(fetchImpl.calls[2].init.headers["mcp-session-id"], "abc")
  const body = JSON.parse(fetchImpl.calls[2].init.body)
  assert.equal(body.params.name, "recall")
  assert.deepEqual(body.params.arguments.exclude_categories, ["session"])
  assert.equal("exclude" in body.params.arguments, false)
})

test("a rejected capture is a verdict, not an error", async () => {
  const config = resolveConfig({ apiKey: "k", baseUrl: "http://x" })
  const client = new NexusClient(config, fakeFetch(() => json({ status: "rejected", reason: "question" }, 422)))
  const result = await client.write({ content: "was?", category: "session", accessLevel: "private", source: "opencode-plugin" })
  assert.equal(result.rejected, true)
  assert.equal(result.reason, "question")
})

test("a transport error on write rejects so the caller can retry later", async () => {
  const config = resolveConfig({ apiKey: "k", baseUrl: "http://x" })
  const client = new NexusClient(config, fakeFetch(() => json({}, 503)))
  await assert.rejects(() => client.write({ content: "text", category: "session", accessLevel: "private", source: "opencode-plugin" }))
})

test("capture sends no scope unless one is configured", async () => {
  const seen = []
  const config = resolveConfig({ apiKey: "k", baseUrl: "http://x" })
  const client = new NexusClient(config, fakeFetch((url, init) => {
    seen.push(JSON.parse(init.body))
    return json({ id: "entry-1" })
  }))
  await client.write({ content: "t", category: "session", accessLevel: "private", source: "s", scope: "" })
  assert.equal("scope" in seen[0], false)
  await client.write({ content: "t", category: "session", accessLevel: "private", source: "s", scope: "abc123" })
  assert.equal(seen[1].scope, "abc123")
})

test("a hanging service gives up instead of holding the prompt", async () => {
  const config = resolveConfig({ apiKey: "k", baseUrl: "http://x", captureTimeoutMs: 30 })
  const client = new NexusClient(
    config,
    (url, init) =>
      new Promise((_, reject) => {
        init.signal.addEventListener("abort", () =>
          reject(Object.assign(new Error("aborted"), { name: "AbortError" })),
        )
      }),
  )
  const started = Date.now()
  await assert.rejects(
    () => client.write({ content: "t", category: "session", accessLevel: "private", source: "s" }),
    /timeout after 30 ms/,
  )
  assert.ok(Date.now() - started < 2000)
})

test("a failed call drops the MCP session for a fresh handshake", async () => {
  let initialized = 0
  const fetchImpl = fakeFetch((url, init) => {
    const body = JSON.parse(init.body || "{}")
    if (body.method === "initialize") {
      initialized += 1
      return sse([{ jsonrpc: "2.0", id: 1, result: {} }], { "mcp-session-id": `s${initialized}` })
    }
    if (body.method === "notifications/initialized") {
      return { ok: true, status: 202, headers: { get: () => null }, text: async () => "" }
    }
    if (initialized === 1) return json({ error: "boom" }, 500)
    return sse([{ jsonrpc: "2.0", id: 2, result: { content: [{ type: "text", text: JSON.stringify({ results: [] }) }] } }])
  })
  const config = resolveConfig({ apiKey: "k", baseUrl: "http://x" })
  const client = new NexusClient(config, fetchImpl)
  await assert.rejects(() => client.recall("a question with enough substance", { limit: 3, accessLevel: "private" }))
  assert.equal(client.sessionId, "")
  await client.recall("a question with enough substance", { limit: 3, accessLevel: "private" })
  assert.equal(initialized, 2)
})

test("the fallback does not stack a block the engine already has", async () => {
  const { carriesBlock } = await import("../index.js")
  assert.equal(carriesBlock([{ text: "<Nexus Memory>\nx\n</Nexus Memory>" }]), true)
  assert.equal(carriesBlock([{ metadata: { experimental: { instructions: [{ key: "nexus-memory" }] } } }]), true)
  assert.equal(carriesBlock([{ key: "nexus-memory", value: "…" }]), true)
  assert.equal(carriesBlock([{ text: "unrelated" }]), false)
  assert.equal(carriesBlock([]), false)
  assert.equal(carriesBlock(null), false)
})

test("an engine call that never answers is cut off", async () => {
  const { withTimeout } = await import("../index.js")
  await assert.rejects(() => withTimeout(new Promise(() => {}), 20, "context"), /context: timeout after 20 ms/)
  assert.equal(await withTimeout(Promise.resolve("ok"), 200, "context"), "ok")
})

test("an enrollment key on a data route is named as such", async () => {
  const config = resolveConfig({ apiKey: "k", baseUrl: "http://x" })
  const client = new NexusClient(config, fakeFetch(() => json({ error: "plugin update required" }, 401)))
  await assert.rejects(() => client.recall("frage mit genug substanz hier", { limit: 3, accessLevel: "private" }), /enroll/)
})

test("health reports false when the service is unreachable", async () => {
  const config = resolveConfig({ apiKey: "k", baseUrl: "http://x" })
  const client = new NexusClient(config, fakeFetch(() => Promise.reject(new Error("ECONNREFUSED"))))
  assert.equal(await client.health(50), false)
})

test("configuration defaults belong to this harness, not a neighbour", () => {
  const config = resolveConfig({ keyFile: "/nonexistent/nexus/agent_keys/opencode.key" })
  assert.equal(config.harness, "opencode")
  assert.ok(config.keyFile.endsWith("/agent_keys/opencode.key"))
  assert.equal(config.recallLimit, 3)
  assert.equal(config.recallBudgetChars, 800)
  // No guessed bundle: an empty scope lets the service use the caller's own.
  assert.equal(config.captureScope, "")
  assert.equal(config.captureTimeoutMs, 30000)
  assert.equal(config.contextFallback, false)
  assert.equal(config.usable, false)
  assert.match(configProblem(config), /no agent key for harness "opencode"/)
})

test("the parser tolerates a plain JSON answer as well", () => {
  assert.deepEqual(parseSse('{"a":1}'), [])
})
