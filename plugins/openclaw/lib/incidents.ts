/**
 * Incident reporting for the nightly learner (0.22.62, hardened 0.22.106).
 *
 * Nexus learns from what agents report, not from reading their session
 * stores. This module is the OpenClaw side of that: one failed tool call
 * becomes one line in the service's journal (`POST /events`).
 *
 * Rules it keeps:
 *
 * 1. It never guesses. Only the host's own failure marks count
 *    (`error` on the event, `isError`, or a non-zero `exitCode`). Which
 *    error class that is, and whether it deserves a place in the memory,
 *    is decided in Nexus — one place, one language, one set of rules.
 * 2. It never blocks. A missing incident costs nothing; a turn waiting on
 *    a reporting HTTP call costs the user time. Failures are logged at
 *    debug level and dropped.
 * 3. It never sends raw failed-tool output (ClawHub 0.22.105 finding,
 *    fixed 0.22.106). Opt-in only (`reportIncidents` defaults to false), an
 *    explicit service endpoint only (no localhost fallback), and metadata
 *    only: tool name, exit code / HTTP status / structured error class. The
 *    JSON body contains no raw output/content/message/error text, no hint,
 *    no session id or sessionId, no agent identity and no agent key. The key
 *    travels solely in the required `x-nexus-service-key` auth header.
 */
import type { NexusConfig } from "./config.ts"
import { NEXUS_HARNESS, ensureNexusAgentKey, fetchWithTimeout } from "./embedder.ts"
import { log } from "../logger.ts"

/** One safe report line, as `POST /events` takes it. */
export type ToolIncident = {
  tool: string
  ok: false
  /** Bounded metadata label only: `Exit N`, `HTTP Error N`, `ErrorClass X` or `ToolError`. */
  error: string
  hint: ""
}

/** The part of the host's `after_tool_call` event this module reads. */
export type ToolCallOutcome = {
  toolName?: string
  result?: unknown
  error?: unknown
}

const MAX_TOOL_CHARS = 64
const MAX_ERROR_CHARS = 80
/** Hard cap for the serialized JSON body; a larger payload is never sent. */
export const MAX_INCIDENT_BYTES = 512
const REPORT_TIMEOUT_MS = 4000

const SAFE_ERROR_PART =
  /^(?:ToolError|Exit -?\d{1,6}|HTTP Error \d{3}|ErrorClass [A-Z][A-Za-z0-9_]{1,31})$/

/**
 * Structured error names/codes we are willing to forward. Anything outside
 * this allowlist is ignored (the neutral `ToolError` label is used) so even a
 * hostile object such as `{ error: { code: "<secret>" } }` cannot smuggle
 * arbitrary text into the payload.
 */
const KNOWN_ERROR_NAMES = new Set([
  "Error",
  "TypeError",
  "RangeError",
  "SyntaxError",
  "ReferenceError",
  "EvalError",
  "URIError",
  "AggregateError",
  "DOMException",
  "AbortError",
  "TimeoutError",
  "FetchError",
  "SystemError",
  "ValidationError",
  "NetworkError",
  "SecurityError",
  "NotAllowedError",
  "PermissionError",
  "FileNotFoundError",
  "ModuleNotFoundError",
  "ImportError",
  "ValueError",
  "KeyError",
  "OSError",
  "RuntimeError",
  "ConnectionError",
  "JSONDecodeError",
])

const KNOWN_ERROR_CODES = new Set([
  "EACCES",
  "EAGAIN",
  "EBADF",
  "EBUSY",
  "ECONNREFUSED",
  "ECONNRESET",
  "EEXIST",
  "EHOSTUNREACH",
  "EINVAL",
  "EISDIR",
  "ELOOP",
  "EMFILE",
  "ENETUNREACH",
  "ENFILE",
  "ENOENT",
  "ENOSPC",
  "ENOTDIR",
  "ENOTEMPTY",
  "ENOTFOUND",
  "EPERM",
  "EPIPE",
  "EROFS",
  "ETIMEDOUT",
  "EAI_AGAIN",
  "ERR_INVALID_ARG_TYPE",
  "ERR_INVALID_ARG_VALUE",
  "ERR_MODULE_NOT_FOUND",
  "ERR_SOCKET_TIMEOUT",
  "ERR_TLS_CERT_ALTNAME_INVALID",
  "ERR_HTTP2_ERROR",
])

function collapse(text: unknown): string {
  try {
    return String(text ?? "")
      .replace(/\s+/g, " ")
      .trim()
  } catch {
    return ""
  }
}

/** Tool names are metadata, but still constrained to a plain ASCII label. */
function sanitizeToolName(value: unknown): string {
  return collapse(value)
    .replace(/[^A-Za-z0-9_.:-]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, MAX_TOOL_CHARS)
}

function numericCode(value: unknown): number | undefined {
  if (typeof value === "number" && Number.isFinite(value)) return Math.trunc(value)
  if (typeof value === "string" && /^-?\d{1,6}$/.test(value.trim())) {
    return Number(value.trim())
  }
  return undefined
}

function errorClassToken(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined
  const token = value.trim()
  // Only known error names / Node-OS codes; never arbitrary field content.
  if (KNOWN_ERROR_NAMES.has(token) || KNOWN_ERROR_CODES.has(token)) {
    return token.slice(0, 32)
  }
  return undefined
}

/**
 * Build a bounded metadata label from structured failure fields only.
 *
 * The raw error/output/message strings are deliberately never inspected or
 * copied: they can contain credentials, URLs with credentials, paths, emails
 * or private conversation/document text, and no regex redaction can guarantee
 * their removal. If no structured class/status/exit code exists, the neutral
 * label `ToolError` is sent instead of free text.
 */
export function safeErrorMetadata(result: unknown, error: unknown): string {
  const resultRec =
    result && typeof result === "object" ? (result as Record<string, unknown>) : undefined
  const errorRec =
    error && typeof error === "object" ? (error as Record<string, unknown>) : undefined
  const resultErrorRec =
    resultRec?.error && typeof resultRec.error === "object"
      ? (resultRec.error as Record<string, unknown>)
      : undefined

  let exitCode: number | undefined
  if (resultRec) {
    const raw = numericCode(resultRec.exitCode) ?? numericCode(resultRec.exit_code)
    if (raw !== undefined && raw !== 0) exitCode = raw
  }

  let statusCode: number | undefined
  for (const record of [resultRec, resultErrorRec, errorRec]) {
    if (!record) continue
    for (const key of ["statusCode", "status_code", "status"]) {
      const code = numericCode(record[key])
      if (code !== undefined && code >= 100 && code <= 599) {
        statusCode = code
        break
      }
    }
    if (statusCode !== undefined) break
  }

  let errorClass: string | undefined
  for (const record of [errorRec, resultErrorRec]) {
    if (!record) continue
    for (const key of ["name", "code"]) {
      const token = errorClassToken(record[key])
      if (token) {
        errorClass = token
        break
      }
    }
    if (errorClass) break
  }

  const parts: string[] = []
  if (exitCode !== undefined) parts.push(`Exit ${exitCode}`)
  if (statusCode !== undefined) parts.push(`HTTP Error ${statusCode}`)
  if (errorClass && errorClass !== "Error") parts.push(`ErrorClass ${errorClass}`)
  if (parts.length === 0) return "ToolError"
  return parts.join("; ").slice(0, MAX_ERROR_CHARS)
}

/** Accept only our own bounded metadata labels; anything else becomes neutral. */
function sanitizeErrorLabel(value: unknown): string {
  const text = typeof value === "string" ? value.trim() : ""
  if (!text) return "ToolError"
  const parts = text.split("; ").slice(0, 4)
  if (parts.length > 0 && parts.every((part) => SAFE_ERROR_PART.test(part))) {
    return parts.join("; ").slice(0, MAX_ERROR_CHARS)
  }
  return "ToolError"
}

/** Did the host mark this call as failed? */
function isFailure(result: unknown, error: unknown): boolean {
  if (typeof error === "string" && error.trim()) return true
  if (error !== undefined && error !== null && typeof error !== "string") return true
  if (result && typeof result === "object") {
    const record = result as Record<string, unknown>
    if (record.isError === true || record.is_error === true) return true
    for (const key of ["exitCode", "exit_code"]) {
      const code = record[key]
      if (typeof code === "number" && code !== 0) return true
    }
    if (typeof record.error === "string" && record.error.trim()) return true
  }
  return false
}

/**
 * One incident, or null when the call did not fail (or has no name).
 *
 * `agent` and `session` are deliberately absent: the service names the agent
 * from the key that writes, and no session identifier leaves the gateway.
 */
export function incidentFromToolCall(outcome: ToolCallOutcome): ToolIncident | null {
  const tool = sanitizeToolName(outcome.toolName)
  if (!tool) return null
  if (!isFailure(outcome.result, outcome.error)) return null
  return {
    tool,
    ok: false,
    error: safeErrorMetadata(outcome.result, outcome.error),
    hint: "",
  }
}

/**
 * Explicitly configured Nexus service endpoint for incident reports.
 *
 * Order: the write gate URL (it names the Nexus service), then the embedding
 * base URL when the provider IS `nexus` and the URL was configured. There is
 * deliberately NO localhost fallback: an unconfigured endpoint means no
 * reporting and no network call (not even /enroll).
 */
export function resolveIncidentEndpoint(cfg: NexusConfig): string | undefined {
  const candidates: unknown[] = [cfg.writeGate?.url]
  const embedding = cfg.embedding
  if (embedding?.provider === "nexus") candidates.push(embedding.baseUrl)
  for (const raw of candidates) {
    if (typeof raw !== "string") continue
    const trimmed = raw.trim()
    if (!trimmed || !/^https?:\/\//i.test(trimmed)) continue
    return trimmed.replace(/\/+$/, "")
  }
  return undefined
}

/**
 * Send one incident. Returns whether the service took it; never throws.
 *
 * Uses the agent key (self-enrolling from the installation key when needed),
 * so the journal names this harness and not "unknown". The key is only sent
 * in the auth header, never in the JSON body.
 */
export async function reportIncident(
  cfg: NexusConfig,
  incident: ToolIncident,
): Promise<boolean> {
  try {
    if (cfg.reportIncidents !== true) {
      log.debug("nexus-incidents: reporting disabled (reportIncidents=false) — incident not reported")
      return false
    }
    const base = resolveIncidentEndpoint(cfg)
    if (!base) {
      log.debug("nexus-incidents: no explicit service endpoint — incident not reported")
      return false
    }
    // Rebuild the payload from allowlisted metadata even if a caller passes
    // an expanded object. Never serialize the caller's object as-is.
    const tool = sanitizeToolName(incident?.tool)
    if (!tool) return false
    const safe: ToolIncident = {
      tool,
      ok: false,
      error: sanitizeErrorLabel(incident?.error),
      hint: "",
    }
    const body = JSON.stringify(safe)
    if (body.length > MAX_INCIDENT_BYTES) {
      log.debug("nexus-incidents: payload exceeds %d bytes — incident not reported", MAX_INCIDENT_BYTES)
      return false
    }
    const key = await ensureNexusAgentKey(base, cfg.writeGate?.key)
    if (!key) {
      log.debug("nexus-incidents: no agent key — incident not reported")
      return false
    }
    const response = await fetchWithTimeout(
      `${base}/events`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "x-nexus-service-key": key,
        },
        body,
      },
      REPORT_TIMEOUT_MS,
    )
    if (!response.ok) {
      log.debug("nexus-incidents: /events answered %s", response.status)
      return false
    }
    return true
  } catch (error) {
    const reason = error instanceof Error ? error.name : "unknown"
    log.debug("nexus-incidents: /events request failed (%s)", reason)
    return false
  }
}

/** Only used in logs and tests; keeps the harness name in one place. */
export const INCIDENT_HARNESS = NEXUS_HARNESS

/** Per-session cap: a broken tool in a loop must not flood the journal. */
const DEFAULT_MAX_PER_SESSION = 50

/**
 * Build the `after_tool_call` handler.
 *
 * The host calls it for every tool; this returns a promise that settles even
 * when the service is unreachable, so a hook timeout can never cost a turn.
 * The session key is used solely for the local per-session cap and is never
 * placed in the report payload.
 */
export function buildIncidentHandler(
  cfg: NexusConfig,
  options: { maxPerSession?: number } = {},
) {
  const maxPerSession = options.maxPerSession ?? DEFAULT_MAX_PER_SESSION
  const counts = new Map<string, number>()
  return async (event: unknown, ctx?: unknown): Promise<void> => {
    try {
      const e = (event ?? {}) as ToolCallOutcome
      const context = (ctx ?? {}) as {
        toolName?: string
        sessionKey?: string
        sessionId?: string
        agentId?: string
      }
      const session = collapse(
        context.sessionKey ?? context.sessionId ?? context.agentId ?? "",
      )
      const incident = incidentFromToolCall({
        toolName: e.toolName ?? context.toolName,
        result: e.result,
        error: e.error,
      })
      if (!incident) return
      const count = (counts.get(session) ?? 0) + 1
      if (count > maxPerSession) return
      counts.set(session, count)
      await reportIncident(cfg, incident)
    } catch (error) {
      const reason = error instanceof Error ? error.name : "unknown"
      log.debug("nexus-incidents: handler failed (%s)", reason)
    }
  }
}
