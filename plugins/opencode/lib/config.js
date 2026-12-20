// Configuration for the Nexus Memory OpenCode plugin.
//
// Rule from the four existing plugins: never fall back to another harness's key
// and never guess a scope. Without a usable key the plugin stays off and says so.

import { readFileSync, existsSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

export const DEFAULT_HARNESS = "opencode"

function expandHome(path) {
  if (!path) return path
  return path.startsWith("~/") ? join(homedir(), path.slice(2)) : path
}

function envOr(value, envName) {
  if (value !== undefined && value !== null && value !== "") return value
  const env = process.env[envName]
  return env !== undefined && env !== "" ? env : undefined
}

/**
 * Resolve the configuration. `raw` is what the user put in opencode.json(c),
 * everything else comes from the environment or a default.
 */
export function resolveConfig(raw = {}) {
  const harness = envOr(raw.harness, "NEXUS_AGENT_HARNESS") || DEFAULT_HARNESS
  const baseUrl = (envOr(raw.baseUrl, "NEXUS_BASE_URL") || "http://127.0.0.1:9122").replace(/\/+$/, "")
  const keyFile =
    envOr(raw.keyFile, "NEXUS_KEY_FILE") || join(homedir(), ".nexus-memory", "agent_keys", `${harness}.key`)

  const config = {
    harness,
    baseUrl,
    keyFile,
    agentKey: envOr(raw.apiKey, "NEXUS_AGENT_KEY") || "",
    accessLevel: envOr(raw.accessLevel, "NEXUS_ACCESS_LEVEL") || "private",
    autoRecall: raw.autoRecall !== false,
    autoCapture: raw.autoCapture !== false,
    recallLimit: Number(envOr(raw.recallLimit, "NEXUS_RECALL_LIMIT") ?? 3),
    recallBudgetChars: Number(envOr(raw.recallBudgetChars, "NEXUS_RECALL_BUDGET") ?? 800),
    recallTimeoutMs: Number(envOr(raw.recallTimeoutMs, "NEXUS_RECALL_TIMEOUT_MS") ?? 4000),
    recallExclude: Array.isArray(raw.recallExclude) ? raw.recallExclude : ["session", "entity"],
    minQueryChars: Number(raw.minQueryChars ?? 30),
    minQueryWords: Number(raw.minQueryWords ?? 1),
    captureCategory: raw.captureCategory || "session",
    captureSource: raw.captureSource || "opencode-plugin",
    // Empty means "no scope field". The service puts a session entry into the
    // caller's own bundle, which is its agent id. A guessed value such as the
    // harness name is invisible to everyone, including the writer.
    captureScope: raw.captureScope ? String(raw.captureScope) : "",
    // The write is not awaited, so this is only an upper bound on a hung
    // request. A real Nexus write takes ~6 s even on loopback (fixed step in
    // the write path, not the embedding), so 8 s was a coin toss.
    captureTimeoutMs: Number(envOr(raw.captureTimeoutMs, "NEXUS_CAPTURE_TIMEOUT_MS") ?? 30000),
    contextTimeoutMs: Number(envOr(raw.contextTimeoutMs, "NEXUS_CONTEXT_TIMEOUT_MS") ?? 3000),
    captureMinChars: Number(raw.captureMinChars ?? 12),
    breakerTurns: Number(raw.breakerTurns ?? 5),
    healthTimeoutMs: Number(raw.healthTimeoutMs ?? 1000),
    // Off by default: on an engine that renders session instructions the block
    // would appear twice. Turn it on only where the instructions are ignored.
    contextFallback: raw.contextFallback === true,
    selfCheckFile: expandHome(raw.selfCheckFile || join(homedir(), ".nexus-memory", `agent-selfcheck-${harness}.json`)),
  }

  if (!config.agentKey) {
    config.agentKey = readKeyFile(config.keyFile)
  }
  config.keySource = config.agentKey ? (raw.apiKey || process.env.NEXUS_AGENT_KEY ? "config" : "file") : "none"
  config.usable = Boolean(config.agentKey)
  return config
}

export function readKeyFile(path) {
  try {
    const file = expandHome(path)
    if (!file || !existsSync(file)) return ""
    return readFileSync(file, "utf8").trim()
  } catch {
    return ""
  }
}

/** The reason the plugin is off, or "" when it is usable. */
export function configProblem(config) {
  if (config.usable) return ""
  return `no agent key for harness "${config.harness}" (looked in ${config.keyFile}); recall and capture stay off`
}
