// Per-session bookkeeping: what to capture, what was already captured, and how
// long to stay quiet after a failure.
//
// Both rules come from the four existing plugins: capture only the last human
// turn with the last assistant text, skip a repeat by hash (session.idle fires
// per turn), and after a failed recall stay off for a few turns instead of
// paying the timeout on every single turn.

import { createHash } from "node:crypto"

export function hashTurn(user, assistant) {
  return createHash("sha256").update(`${user}\u0000${assistant}`).digest("hex")
}

/** Keep only visible text, never tool calls, tool output or reasoning. */
export function textOfParts(parts) {
  if (!Array.isArray(parts)) return ""
  return parts
    .filter((part) => part && (part.type === "text" || part.kind === "text") && typeof part.text === "string")
    .map((part) => part.text)
    .join("\n")
    .trim()
}

/** One message carries its text either flat (`text`) or in parts (`content`). */
export function textOfMessage(message) {
  if (!message) return ""
  if (typeof message.text === "string" && message.text.trim()) return message.text.trim()
  return textOfParts(message.content || message.parts)
}

function messagesOf(context) {
  if (!context) return []
  if (Array.isArray(context)) return context
  for (const key of ["messages", "context", "items"]) {
    if (Array.isArray(context[key])) return context[key]
  }
  return []
}

function roleOf(message) {
  if (!message) return ""
  for (const candidate of [message.type, message.role, message.author]) {
    if (typeof candidate === "string") return candidate
    if (candidate && typeof candidate === "object") {
      const inner = candidate.role || candidate.type
      if (typeof inner === "string") return inner
    }
  }
  return ""
}

const HUMAN = new Set(["user", "ROLE_USER", "human"])
const AGENT = new Set(["assistant", "ROLE_AGENT", "agent", "model"])

/**
 * The last human message and the last assistant answer, as plain text.
 * Synthetic and tool roles are ignored: they are not something a person said.
 */
export function lastTurn(context) {
  const messages = messagesOf(context)
  let user = ""
  let assistant = ""
  let lastHuman = -1
  messages.forEach((message, index) => {
    if (HUMAN.has(roleOf(message)) && textOfMessage(message)) lastHuman = index
  })
  if (lastHuman < 0) return { user: "", assistant: "" }

  user = textOfMessage(messages[lastHuman])
  const answers = []
  for (const message of messages.slice(lastHuman + 1)) {
    if (!AGENT.has(roleOf(message))) continue
    const text = textOfMessage(message)
    if (text) answers.push(text)
  }
  assistant = answers.join("\n\n").trim()
  return { user, assistant }
}

/** Format a capture. The transcript shape is only accepted in the session category. */
export function captureText({ user, assistant }) {
  return [`User: ${user}`, `Assistant: ${assistant}`].join("\n\n").trim()
}

export class TurnMemory {
  constructor({ breakerTurns = 5 } = {}) {
    this.sessions = new Map()
    this.breakerTurns = breakerTurns
  }

  state(sessionID) {
    const key = sessionID || "default"
    if (!this.sessions.has(key)) {
      this.sessions.set(key, { lastHash: "", skipRecall: 0 })
    }
    return this.sessions.get(key)
  }

  shouldSkipRecall(sessionID) {
    const state = this.state(sessionID)
    if (state.skipRecall > 0) {
      state.skipRecall -= 1
      return true
    }
    return false
  }

  noteRecallFailure(sessionID) {
    this.state(sessionID).skipRecall = this.breakerTurns
  }

  noteRecallSuccess(sessionID) {
    this.state(sessionID).skipRecall = 0
  }

  /** True when this turn is new and long enough to be worth storing. */
  hashIfNew(sessionID, turn, minChars) {
    if (!turn.user || !turn.assistant) return ""
    if (turn.user.trim().length < minChars) return ""
    const hash = hashTurn(turn.user, turn.assistant)
    return hash === this.state(sessionID).lastHash ? "" : hash
  }

  /**
   * Remember a turn only after the service took it. Setting the hash before the
   * write would swallow the turn for good when the write fails, and the promise
   * is that a transport error is retried on the next turn.
   */
  noteCaptured(sessionID, hash) {
    if (!hash) return
    this.state(sessionID).lastHash = hash
  }
}
