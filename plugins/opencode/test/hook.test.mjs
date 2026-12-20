// The prompt must never pay for the capture. A real Nexus write takes seconds
// (6 s measured on loopback), so the hook starts it and moves on.

import test from "node:test"
import assert from "node:assert/strict"
import { join } from "node:path"
import { tmpdir } from "node:os"

const json = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: { get: (name) => (name.toLowerCase() === "content-type" ? "application/json" : null) },
  text: async () => JSON.stringify(body),
})

const sse = () => ({
  ok: true,
  status: 200,
  headers: { get: (name) => (name.toLowerCase() === "content-type" ? "text/event-stream" : null) },
  text: async () => "",
})

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

async function loadPlugin(fetchImpl) {
  globalThis.fetch = fetchImpl
  const module = await import("../index.js")
  return module.default
}

function fakeContext(options, messages) {
  const hooks = {}
  const entries = []
  const ctx = {
    options: { selfCheckFile: join(tmpdir(), "nexus-selfcheck-hook-test.json"), ...options },
    session: {
      hook: async (name, fn) => {
        hooks[name] = fn
      },
      context: async () => messages,
      instructions: {
        entry: {
          put: async (entry) => {
            entries.push({ op: "put", ...entry })
          },
          remove: async (entry) => {
            entries.push({ op: "remove", ...entry })
          },
        },
      },
    },
    event: {
      subscribe: async function* () {},
    },
  }
  return { ctx, hooks, entries }
}

const previousTurn = [
  { type: "user", text: "wie sichert der server seine daten jede nacht" },
  { type: "assistant", text: "mit restic auf die Synology" },
]

test("the prompt does not wait for a slow capture", async () => {
  const writes = []
  const plugin = await loadPlugin(async (url) => {
    const target = String(url)
    if (target.endsWith("/healthz")) return json({ status: "ok" })
    if (target.endsWith("/write")) {
      writes.push(target)
      await sleep(400)
      return json({ status: "ok", id: "w1" })
    }
    return sse()
  })

  const { ctx, hooks } = fakeContext(
    { apiKey: "k", baseUrl: "http://fake", captureTimeoutMs: 5000 },
    previousTurn,
  )
  await plugin.setup(ctx)

  const started = Date.now()
  await hooks.prompt({
    sessionID: "s1",
    prompt: { text: "und wie lange dauert so eine sicherung im regelfall" },
  })
  const elapsed = Date.now() - started

  assert.ok(elapsed < 200, `the prompt waited ${elapsed} ms for the capture`)
  await sleep(600)
  assert.equal(writes.length, 1, "the capture must still happen in the background")
})

test("a write that never answers does not hold the prompt either", async () => {
  const plugin = await loadPlugin(async (url) => {
    const target = String(url)
    if (target.endsWith("/healthz")) return json({ status: "ok" })
    if (target.endsWith("/write")) return new Promise(() => {})
    return sse()
  })

  const { ctx, hooks } = fakeContext(
    { apiKey: "k", baseUrl: "http://fake", captureTimeoutMs: 300 },
    previousTurn,
  )
  await plugin.setup(ctx)

  const started = Date.now()
  await hooks.prompt({
    sessionID: "s2",
    prompt: { text: "noch eine frage mit genug substanz fuer den hook" },
  })
  const elapsed = Date.now() - started

  assert.ok(elapsed < 200, `the prompt waited ${elapsed} ms on a hanging write`)
})

test("a stale memory block is removed when recall is empty or fails", async () => {
  const state = {
    mode: "ok",
    results: [{ text: "The nightly backup goes to the Synology.", category: "fact", created_at: "2026-11-02T10:00:00Z" }],
  }
  const fetchImpl = async (url, init = {}) => {
    const target = String(url)
    if (target.endsWith("/healthz")) return json({ status: "ok" })
    if (target.endsWith("/write")) return json({ status: "ok", id: "w1" })
    const body = JSON.parse(init.body || "{}")
    if (body.method === "initialize") {
      return {
        ok: true,
        status: 200,
        headers: { get: (name) => (name.toLowerCase() === "mcp-session-id" ? "s1" : "text/event-stream") },
        text: async () => `event: message\ndata: ${JSON.stringify({ jsonrpc: "2.0", id: 1, result: {} })}\n\n`,
      }
    }
    if (body.method === "notifications/initialized") {
      return { ok: true, status: 202, headers: { get: () => null }, text: async () => "" }
    }
    if (state.mode === "error") return json({ error: "boom" }, 500)
    const results = state.mode === "empty" ? [] : state.results
    return {
      ok: true,
      status: 200,
      headers: { get: (name) => (name.toLowerCase() === "content-type" ? "text/event-stream" : null) },
      text: async () =>
        `event: message\ndata: ${JSON.stringify({
          jsonrpc: "2.0",
          id: 2,
          result: { content: [{ type: "text", text: JSON.stringify({ results }) }] },
        })}\n\n`,
    }
  }

  const plugin = await loadPlugin(fetchImpl)
  const { ctx, hooks, entries } = fakeContext(
    { apiKey: "k", baseUrl: "http://fake", contextFallback: true },
    previousTurn,
  )
  await plugin.setup(ctx)

  await hooks.prompt({
    sessionID: "s3",
    prompt: { text: "wo landet die naechtliche sicherung der agentendaten" },
  })
  const puts = entries.filter((entry) => entry.op === "put")
  assert.equal(puts.length, 1)
  assert.ok(puts[0].value.includes("nightly backup"))
  assert.equal(puts[0].key, "nexus-memory")

  state.mode = "empty"
  await hooks.prompt({
    sessionID: "s3",
    prompt: { text: "und wo liegen die alten sicherungen vom letzten monat" },
  })
  let removes = entries.filter((entry) => entry.op === "remove")
  assert.equal(removes.length, 1)
  assert.equal(removes[0].sessionID, "s3")
  assert.equal(removes[0].key, "nexus-memory")

  const system = []
  await hooks.context({ sessionID: "s3", system })
  assert.equal(system.length, 0, "the fallback must not inject the old block")

  state.mode = "error"
  await hooks.prompt({
    sessionID: "s3",
    prompt: { text: "noch eine lange frage an den erinnerungsdienst im fehlerfall" },
  })
  removes = entries.filter((entry) => entry.op === "remove")
  assert.equal(removes.length, 2)
  await sleep(50)
})
