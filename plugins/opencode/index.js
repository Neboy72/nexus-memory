// Nexus Memory plugin for OpenCode.
//
// Two jobs, both fail-open: recall before a turn, capture after it. A memory
// outage must never stop work, and a capture the service rejects is never resent.
//
// Loading: OpenCode reads this directory from ~/.config/opencode/plugins/. The
// plugin needs no npm dependency, so it stays a plain file tree.

import { NexusClient } from "./lib/client.js"
import { configProblem, resolveConfig } from "./lib/config.js"
import { formatBlock, hasSubstance, neutralizeCloseTag } from "./lib/format.js"
import { SelfCheck } from "./lib/selfcheck.js"
import { TurnMemory, captureText, lastTurn } from "./lib/turn.js"
import { appendFileSync } from "node:fs"

const ID = "nexus-memory"
const ENTRY_KEY = "nexus-memory"

function log(message) {
  console.error(`[nexus-memory] ${message}`)
  try {
    if (process.env.NEXUS_DEBUG) appendFileSync(process.env.NEXUS_DEBUG, `${new Date().toISOString()} ${message}\n`)
  } catch {}
}

function debug(kind, value) {
  try {
    if (!process.env.NEXUS_DEBUG) return
    appendFileSync(process.env.NEXUS_DEBUG, `${new Date().toISOString()} ${kind} ${JSON.stringify(value)}\n`)
  } catch {}
}

function sessionIdOf(event) {
  if (!event) return ""
  return (
    event.sessionID ||
    event.sessionId ||
    (event.properties && (event.properties.sessionID || event.properties.sessionId)) ||
    (event.message && event.message.sessionID) ||
    ""
  )
}

function queryOf(event) {
  const prompt = event && event.prompt
  if (!prompt) return ""
  if (typeof prompt.text === "string") return prompt.text
  if (typeof prompt === "string") return prompt
  return ""
}

/**
 * True when the system array already carries our block. On an engine that
 * renders the session instructions, the fallback must not add it a second time.
 */
export function carriesBlock(system) {
  if (!Array.isArray(system)) return false
  return system.some((item) => {
    if (!item || typeof item !== "object") return false
    if (item.key === ENTRY_KEY) return true
    const instructions = item.metadata && item.metadata.experimental && item.metadata.experimental.instructions
    if (Array.isArray(instructions) && instructions.some((entry) => entry && entry.key === ENTRY_KEY)) return true
    return typeof item.text === "string" && item.text.startsWith("<Nexus Memory>")
  })
}

/**
 * Reject after `ms` instead of waiting for an engine call that never returns.
 * The timer is cleared in both cases so a finished call leaves no handle behind.
 */
export function withTimeout(promise, ms, label) {
  let timer
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`${label}: timeout after ${ms} ms`)), ms)
  })
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer))
}

async function definePlugin() {
  const definition = {
    id: ID,
    async setup(ctx) {
      const config = resolveConfig(ctx.options || {})
      const problem = configProblem(config)
      if (problem) {
        log(`${problem}. The plugin stays loaded and idle.`)
        new SelfCheck(config).write("no-key", problem, { force: true })
        return
      }

      const client = new NexusClient(config)
      const memory = new TurnMemory({ breakerTurns: config.breakerTurns })
      const selfCheck = new SelfCheck(config)
      const blocks = new Map()
      // One capture per turn even when the prompt hook and the idle event race:
      // the guard is taken before the first await, not after it.
      const pending = new Set()

      // A turn without a fresh block must not keep showing the previous one:
      // drop the fallback copy and remove the durable session instruction.
      const clearBlock = async (sessionID) => {
        if (!sessionID) return
        blocks.delete(sessionID)
        const entry = ctx.session && ctx.session.instructions && ctx.session.instructions.entry
        if (!entry || typeof entry.remove !== "function") return
        try {
          await entry.remove({ sessionID, key: ENTRY_KEY })
        } catch (error) {
          log(`instructions entry removal unavailable: ${error && error.message ? error.message : error}`)
        }
      }

      const recallFor = async (sessionID, query) => {
        if (!config.autoRecall) return ""
        if (!hasSubstance(query, { minChars: config.minQueryChars, minWords: config.minQueryWords })) return ""
        // During a breaker pause the turn runs without memory. Handing out the
        // last block again would show stale context as if it were current.
        if (memory.shouldSkipRecall(sessionID)) return ""

        if (!(await client.health())) {
          memory.noteRecallFailure(sessionID)
          selfCheck.noteRecall(false, "service unreachable, turn continues without memory")
          return ""
        }

        try {
          const result = await client.recall(query, {
            limit: config.recallLimit,
            excludeCategories: config.recallExclude,
            accessLevel: config.accessLevel,
          })
          const block = formatBlock(result, {
            budgetChars: config.recallBudgetChars,
            limit: config.recallLimit,
          })
          memory.noteRecallSuccess(sessionID)
          selfCheck.noteRecall(true, block ? "injected" : "no relevant entries")
          return block
        } catch (error) {
          memory.noteRecallFailure(sessionID)
          selfCheck.noteRecall(false, String(error && error.message ? error.message : error))
          return ""
        }
      }

      const capture = async (sessionID) => {
        if (!config.autoCapture || !sessionID) return
        if (!(await client.health())) return
        try {
          const context = await withTimeout(
            ctx.session.context({ sessionID }),
            config.contextTimeoutMs,
            "context",
          )
          const turn = lastTurn(context)
          debug("capture-context", {
            sessionID,
            count: Array.isArray(context) ? context.length : 0,
            userLength: turn.user.length,
            assistantLength: turn.assistant.length,
          })
          if (!turn.user || !turn.assistant) return
          const hash = memory.hashIfNew(sessionID, turn, config.captureMinChars)
          if (!hash) return
          // Keyed by session as well: two sessions may carry the same texts.
          const key = `${sessionID}\u0000${hash}`
          if (pending.has(key)) return
          pending.add(key)
          try {
            const result = await client.write({
              content: captureText(turn),
              category: config.captureCategory,
              accessLevel: config.accessLevel,
              source: config.captureSource,
              sourceType: "chat",
              scope: config.captureScope,
            })
            if (result && result.rejected) {
              memory.noteCaptured(sessionID, hash)
              selfCheck.noteCapture(false, `rejected: ${result.reason}`)
              log(`capture rejected, not retried: ${result.reason}`)
            } else {
              // Only now: a failed write keeps the turn pending for the next one.
              memory.noteCaptured(sessionID, hash)
              selfCheck.noteCapture(true, `stored ${result && result.id ? result.id : ""}`.trim())
            }
          } finally {
            pending.delete(key)
          }
        } catch (error) {
          selfCheck.noteCapture(false, String(error && error.message ? error.message : error))
        }
      }

      // One handler per hook name: the engine may hold only one, so capture and
      // recall share the prompt hook, capture first. It runs before the new
      // message is admitted, so the last stored turn is still the one that just
      // ended. That is the reliable path: a CLI run can end before session.idle.
      try {
        await ctx.session.hook("prompt", async (event) => {
          const sessionID = sessionIdOf(event)
          debug("prompt-event", { sessionID, keys: Object.keys(event || {}) })

          const query = queryOf(event)
          const block = query ? await recallFor(sessionID, neutralizeCloseTag(query)) : ""
          if (block) {
            blocks.set(sessionID, block)
            try {
              await ctx.session.instructions.entry.put({ sessionID, key: ENTRY_KEY, value: block })
            } catch (error) {
              log(`instructions entry unavailable: ${error && error.message ? error.message : error}`)
            }
          } else {
            await clearBlock(sessionID)
          }

          // Started last and not awaited: a write takes seconds on a real
          // service (6 s measured on loopback) and the turn must not pay it.
          // Last, not first, because a write in flight slows the recall query
          // down on the same service: measured 4.2 s and a lost block when
          // both ran at once. A long-lived session (ACP, OpenBot) finishes it
          // while the model answers; a one-shot CLI drops it and the pending
          // retry stores it on the next prompt.
          void capture(sessionID)
        })
      } catch (error) {
        log(`prompt hook unavailable: ${error && error.message ? error.message : error}`)
      }

      // Opt-in fallback for engines that ignore the session instructions. It
      // never stacks: the block is pushed only when the system array lacks it.
      try {
        await ctx.session.hook("context", (event) => {
          if (!config.contextFallback) return
          const sessionID = sessionIdOf(event)
          debug("context-event", {
            sessionID,
            keys: Object.keys(event || {}),
            systemLength: Array.isArray(event && event.system) ? event.system.length : null,
          })
          const block = blocks.get(sessionID)
          if (!block) return
          if (!event || !event.system || typeof event.system.push !== "function") return
          if (carriesBlock(event.system)) return
          event.system.push({
            type: "text",
            text: block,
            metadata: { experimental: { instructions: [{ key: ENTRY_KEY, text: block }] } },
          })
        })
      } catch (error) {
        log(`context hook unavailable: ${error && error.message ? error.message : error}`)
      }

      // Second capture path: a running session ends the turn without another
      // prompt. The hash guard keeps both paths from storing the same turn.
      if (config.autoCapture) {
        try {
          const controller = new AbortController()
          void (async () => {
            try {
              for await (const event of ctx.event.subscribe({ types: ["session.idle"], signal: controller.signal })) {
                const sessionID = sessionIdOf(event)
                blocks.delete(sessionID)
                void capture(sessionID)
              }
            } catch (error) {
              log(`event stream ended: ${error && error.message ? error.message : error}`)
            }
          })()
        } catch (error) {
          log(`event subscription unavailable: ${error && error.message ? error.message : error}`)
        }
      }

      selfCheck.write("ok", "plugin loaded", { force: true })
      log(
        `ready: ${config.baseUrl}, harness ${config.harness}, recall ${config.recallLimit}/${config.recallBudgetChars}` +
          `, capture scope ${config.captureScope || "server default"}`,
      )
    },
  }

  try {
    const { Plugin } = await import("@opencode/plugin")
    return Plugin && Plugin.define ? Plugin.define(definition) : definition
  } catch {
    return definition
  }
}

export default await definePlugin()
