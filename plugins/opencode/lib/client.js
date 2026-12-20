// HTTP client for a running `nexus-memory serve`.
//
// Three routes, from plugins/dsh/HANDOVER.md:
//   GET  /healthz  liveness
//   POST /mcp      JSON-RPC: initialize, notifications/initialized, tools/call recall
//   POST /write    capture through the write gate
// Loopback or a tailnet address; the agent key goes in x-nexus-service-key.

/** Split an SSE body into the JSON payloads it carries. */
export function parseSse(text) {
  const out = []
  for (const block of String(text).split(/\r?\n\r?\n/)) {
    const data = block
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trim())
      .filter(Boolean)
      .join("\n")
    if (!data) continue
    try {
      out.push(JSON.parse(data))
    } catch {
      // A heartbeat or a fragment: not our answer.
    }
  }
  return out
}

export class NexusClient {
  constructor(config, fetchImpl = globalThis.fetch) {
    this.config = config
    this.fetch = fetchImpl
    this.sessionId = ""
  }

  headers(extra = {}) {
    return {
      "content-type": "application/json",
      "x-nexus-service-key": this.config.agentKey,
      ...extra,
    }
  }

  async health(timeoutMs = this.config.healthTimeoutMs) {
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      const response = await this.fetch(`${this.config.baseUrl}/healthz`, { signal: controller.signal })
      return response.ok
    } catch {
      return false
    } finally {
      clearTimeout(timer)
    }
  }

  /** One MCP call over streamable HTTP. Returns the tool's parsed JSON. */
  async mcpCall(name, args, timeoutMs) {
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      if (!this.sessionId) {
        const init = await this.post("/mcp", {
          jsonrpc: "2.0",
          id: 1,
          method: "initialize",
          params: {
            protocolVersion: "2025-06-18",
            capabilities: {},
            clientInfo: { name: "opencode-nexus-memory", version: "0.1.0" },
          },
        }, controller.signal)
        const session = init.response.headers.get("mcp-session-id")
        if (!session) throw new Error("mcp: no session id")
        this.sessionId = session
        await this.post("/mcp", { jsonrpc: "2.0", method: "notifications/initialized" }, controller.signal, {
          "mcp-session-id": session,
        })
      }

      const { payloads } = await this.post(
        "/mcp",
        { jsonrpc: "2.0", id: 2, method: "tools/call", params: { name, arguments: args } },
        controller.signal,
        { "mcp-session-id": this.sessionId },
      )
      const answer = payloads.find((p) => p && p.id === 2)
      if (!answer) throw new Error(`mcp: no answer for ${name}`)
      if (answer.error) throw new Error(`mcp: ${answer.error.message || "error"}`)
      const content = answer.result && answer.result.content
      const text = Array.isArray(content) && content[0] && content[0].text
      if (typeof text !== "string") return answer.result
      try {
        return JSON.parse(text)
      } catch {
        return text
      }
    } catch (error) {
      // A restarted service forgets the session. Drop it so the next call does a
      // fresh handshake instead of failing until the editor is restarted.
      this.sessionId = ""
      throw error
    } finally {
      clearTimeout(timer)
    }
  }

  async post(path, body, signal, extraHeaders = {}) {
    const response = await this.fetch(`${this.config.baseUrl}${path}`, {
      method: "POST",
      headers: this.headers({ accept: "application/json, text/event-stream", ...extraHeaders }),
      body: JSON.stringify(body),
      signal,
    })
    const text = await response.text()
    if (response.status === 401) {
      // Keep the two cases apart: a wrong key is not a key that needs enrolling.
      throw new Error(text.includes("plugin update required") ? "mcp: enroll with the installation key first" : "mcp: unauthorized")
    }
    if (!response.ok && response.status !== 202) {
      throw new Error(`mcp: HTTP ${response.status}`)
    }
    const contentType = response.headers.get("content-type") || ""
    const payloads = contentType.includes("text/event-stream") ? parseSse(text) : safeJson(text)
    return { response, payloads }
  }

  /** Recall. Returns the raw result; formatting happens in lib/format.js. */
  async recall(query, { limit, excludeCategories, accessLevel }) {
    const args = { query, limit, filter_level: accessLevel }
    // The service tool reads `exclude_categories`; `exclude` is silently ignored.
    if (Array.isArray(excludeCategories) && excludeCategories.length > 0) {
      args.exclude_categories = excludeCategories
    }
    return this.mcpCall("recall", args, this.config.recallTimeoutMs)
  }

  /**
   * Capture. A 422 is a verdict: the promise resolves with { rejected: true }
   * and the caller must never retry it. Transport errors and a hanging service
   * reject, so the caller can retry the same turn later.
   */
  async write({ content, category, accessLevel, source, scope, sourceType }, timeoutMs = this.config.captureTimeoutMs) {
    const body = {
      content,
      category,
      access_level: accessLevel,
      source,
      source_type: sourceType || "chat",
    }
    if (scope) body.scope = scope

    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      const response = await this.fetch(`${this.config.baseUrl}/write`, {
        method: "POST",
        headers: this.headers(),
        body: JSON.stringify(body),
        signal: controller.signal,
      })
      const text = await response.text()
      if (response.status === 422) {
        let reason = ""
        try {
          reason = JSON.parse(text).reason || ""
        } catch {
          reason = text.slice(0, 200)
        }
        return { rejected: true, reason }
      }
      if (!response.ok) throw new Error(`write: HTTP ${response.status}`)
      try {
        return JSON.parse(text)
      } catch {
        return { status: "ok" }
      }
    } catch (error) {
      if (error && error.name === "AbortError") throw new Error(`write: timeout after ${timeoutMs} ms`)
      throw error
    } finally {
      clearTimeout(timer)
    }
  }
}

function safeJson(text) {
  try {
    return [JSON.parse(text)]
  } catch {
    return []
  }
}
