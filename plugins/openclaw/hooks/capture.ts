import { createHash, randomUUID } from "node:crypto"
import { Embedder } from "../lib/embedder.ts"
import { WriteGateRejected, type MemoryWriter } from "../lib/write-gate.ts"
import type { NexusConfig } from "../lib/config.ts"
import { ScopeCentroidCache } from "../lib/scope-auto.ts"
import { scopeBundle } from "../lib/qdrant-client.ts"
import { neutralizeContextClose, stripNexusContextBlock } from "../lib/prompt-safety.ts"
import { evaluateTurnContext } from "../lib/turn-context.ts"
import { log } from "../logger.ts"
import { isInteractiveTrigger } from "./trigger.ts"
import { enqueueCapture, drainQueue } from "./capture-retry-queue.ts"

const SKIPPED_PROVIDERS = ["exec-event", "cron-event", "heartbeat"]

/**
 * Per-channel retry-enqueue rate limit (ClawHub 0.22.102, CWE-400):
 * during a dependency outage one channel must not flood the retry queue.
 * At most CHANNEL_RETRY_LIMIT failed captures per channel are queued per
 * CHANNEL_RETRY_WINDOW_MS; further failures are dropped with a warning.
 * In-memory only (bounded to MAX_TRACKED_CHANNELS entries), no content logged.
 */
export const CHANNEL_RETRY_LIMIT = 30
export const CHANNEL_RETRY_WINDOW_MS = 60_000
const MAX_TRACKED_CHANNELS = 500

function channelKeyOf(ctx: Record<string, unknown>): string {
  const raw = ctx.channelId ?? ctx.channel ?? "unknown"
  const key = String(raw).trim().toLowerCase()
  return key || "unknown"
}

function channelTag(key: string): string {
  return createHash("sha256").update(key).digest("hex").slice(0, 8)
}

function makeChannelRetryLimiter() {
  const seen = new Map<string, number[]>()
  return (channel: string, now: number = Date.now()): boolean => {
    let hits = seen.get(channel)
    if (!hits) {
      if (seen.size >= MAX_TRACKED_CHANNELS) {
        const oldest = seen.keys().next()
        if (!oldest.done) seen.delete(oldest.value)
      }
      hits = []
      seen.set(channel, hits)
    }
    const cutoff = now - CHANNEL_RETRY_WINDOW_MS
    while (hits.length > 0 && hits[0] <= cutoff) hits.shift()
    if (hits.length >= CHANNEL_RETRY_LIMIT) return false
    hits.push(now)
    return true
  }
}

function getLastTurn(messages: unknown[]): unknown[] {
  let lastUserIdx = -1
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i]
    if (
      msg &&
      typeof msg === "object" &&
      (msg as Record<string, unknown>).role === "user"
    ) {
      lastUserIdx = i
      break
    }
  }
  return lastUserIdx >= 0 ? messages.slice(lastUserIdx) : messages
}

export function buildCaptureHandler(
  embedder: Embedder,
  writer: MemoryWriter,
  cfg: NexusConfig,
  centroidCache?: ScopeCentroidCache,
) {
  const allowRetryEnqueue = makeChannelRetryLimiter()
  return async (
    event: Record<string, unknown>,
    ctx: Record<string, unknown>,
  ) => {
    const trigger = ctx.trigger as string | undefined
    if (!isInteractiveTrigger(trigger)) {
      return
    }

    // Group-context privacy gate (Astra-R2 critical finding, 08.09.2026):
    // group/channel turns MUST NOT flow into the private memory store.
    // groupId is set for group chats, null/undefined for DMs.
    // Fail-closed: ANY present groupId — including "" and whitespace-only —
    // skips capture entirely. Only a truly ABSENT group (null/undefined)
    // leaves private capture allowed; a blank groupId is a group turn whose
    // id failed to resolve, never a DM.
    //
    // The room rule (lib/room-state.ts) is NOT an exemption here: even a room where
    // only the owner and bots have written stays uncaptured. That verdict is
    // about who may READ along, never about what gets WRITTEN — capture is the
    // one thing a group turn must not do, so no observation can open it.
    const rawGroupId = ctx.groupId
    if (rawGroupId !== null && rawGroupId !== undefined) {
      if (String(rawGroupId).trim() === "") {
        log.warn(
          "nexus: capture skipped — group context with empty groupId (fail-closed)",
        )
      } else {
        log.info("nexus: capture skipped — group context (privacy gate)")
      }
      return
    }

    log.info(
      `agent_end fired: provider="${ctx.messageProvider}" success=${event.success}`,
    )
    const provider = ctx.messageProvider as string

    if (SKIPPED_PROVIDERS.includes(provider)) {
      return
    }

    if (
      !event.success ||
      !Array.isArray(event.messages) ||
      event.messages.length === 0
    )
      return

    // 0.22.105 (ClawHub: "Automatic Capture Publishes Non-Owner Direct
    // Messages as Public Memories", CWE-863/CWE-200):
    // Auto-capture into a direct chat is allowed ONLY when THIS sending
    // context has a FRESH, sender/provider/account-bound owner observation
    // and the room is observed as NOT shared. Shared, unknown or unverified
    // rooms and missing sender/platform/owner configuration skip entirely
    // BEFORE any content processing, embedding, write or retry enqueue.
    //
    // The previous code turned `roomShared === true` into `access_level:
    // "public"` — a restrictive room verdict must never become a publication
    // decision. With a verified owner the configured level is used unchanged
    // (private stays private; public only when the owner configured it).
    const evaluation = evaluateTurnContext(cfg, ctx, Date.now())
    if (
      evaluation.isGroup ||
      evaluation.ownerVerified !== true ||
      evaluation.roomShared !== false ||
      evaluation.roomKey === null
    ) {
      log.info(
        `nexus: capture skipped — direct chat requires a fresh verified owner and a non-shared room (ownerVerified=${evaluation.ownerVerified}, roomShared=${String(evaluation.roomShared)})`,
      )
      return
    }

    const lastTurn = getLastTurn(event.messages)

    const texts: string[] = []
    for (const msg of lastTurn) {
      if (!msg || typeof msg !== "object") continue
      const msgObj = msg as Record<string, unknown>
      const role = msgObj.role
      if (role !== "user" && role !== "assistant") continue

      const content = msgObj.content

      const parts: string[] = []

      if (typeof content === "string") {
        parts.push(content)
      } else if (Array.isArray(content)) {
        for (const block of content) {
          if (!block || typeof block !== "object") continue
          const b = block as Record<string, unknown>
          if (b.type === "text" && typeof b.text === "string") {
            parts.push(b.text)
          }
        }
      }

      if (parts.length > 0) {
        const joined = parts.join("\n")
        // Strip any injected wrapper, then neutralize stray closing tags so
        // the STORED text can never break a future <nexus-context> block.
        const cleaned = neutralizeContextClose(stripNexusContextBlock(joined))
        // Threshold on the RAW text: the wrapped "[role: ...]" form is always
        // >10 chars, so a post-wrap filter could never fire. Very short raw
        // texts are intentionally not captured — that is the fix.
        if (cleaned.length >= 10) {
          texts.push(`[role: ${role}]\n${cleaned}\n[${role}:end]`)
        }
      }
    }

    const captured = texts

    if (captured.length === 0) return

    const content = captured.join("\n\n")

    log.debug(`capturing ${captured.length} texts (${content.length} chars)`)

    // ID und Payload VOR dem try: der Retry-Requeue (catch) muss exakt dieselbe
    // ID und denselben Scope wiederverwenden — sonst kann
    // derselbe Text unter 2 IDs doppelt im Store landen.

    // 0.22.105: the direct-chat owner/room gate above already decided this
    // turn. Do NOT downgrade a shared room to "public" and do NOT publish a
    // non-owner DM: the configured level applies unchanged to verified owners.
    const id = randomUUID()
    // Scope of a capture — exactly two targets (15.11.2026). Auto-capture only
    // writes `category: "session"`, and a session log belongs to this agent's
    // own bundle (`scopeBundle`: a configured `scope`, else `openclaw`). It is
    // never inferred from the centroids: a *guessed* topic area is not a
    // bundle, so the point would be invisible to everyone — the writer
    // included. Fail-open: an invalid configuration yields the default bundle.
    // Set here (not after embedding) so the retry queue carries the same value.
    const payload: Record<string, unknown> = {
      // `content` ist das fuehrende Feld und wird von jedem Leser gelesen;
      // `text` bleibt zusaetzlich stehen (Altbestaende, Abwaertskompatibilitaet).
      // Ohne `content` entstanden Punkte, die nur ein Feld trugen (628 Stueck,
      // gemessen 15.11.2026) und in jedem `content`-Leser unsichtbar waren.
      content,
      text: content,
      access_level: cfg.accessLevel,
      category: "session",
      // fetchCentroids() (lib/scope-auto.ts) scrolls with a
      // lifecycle_status == "canonical" filter; a point without the field is
      // invisible to the centroid computation, which would break the
      // self-organizing feedback loop for OpenClaw captures. Set the canonical
      // status explicitly at capture time.
      lifecycle_status: "canonical",
      source: "openclaw",
      source_url: "",
      confidence: 0.7,
      created_at: new Date().toISOString(),
      scope: scopeBundle(cfg),
    }

    try {
      // Embed the captured content
      const vector = await embedder.embed(content)

      // Shared gate (lib/write-gate.ts): a captured session is not written
      // unchecked either — the service enforces content, provenance, access
      // level and the rule-origin rules.
      await writer.upsert(id, vector, payload)

      log.debug(`capture stored (id=${id})`)

      // Drain: nachholen, was bei früherem Storage-Ausfall angestanden hat
      try {
        const restored = await drainQueue(
          async (rid, rvec, rpayload) => {
            await writer.upsert(rid, rvec, rpayload)
          },
          (rtext) => embedder.embed(rtext),
          (err) => err instanceof WriteGateRejected,
        )
        if (restored > 0) log.info(`capture-retry: ${restored} nachgeholt`)
      } catch {
        // Drain-Fehler darf frisches Capture nicht torpedieren
      }
    } catch (err) {
      // Eine Abweisung des Tors ist ein Urteil ueber genau diesen Text, kein
      // Ausfall: dieselbe Zeile wuerde bei jedem Versuch erneut abgewiesen.
      // Deshalb NICHT in die Warteschlange (10.11.2026).
      if (err instanceof WriteGateRejected) {
        log.warn(`capture rejected by write gate — not retried: ${err.message}`)
        return
      }
      log.error("capture failed", err)
      // Retry-Queue (Astra-R6 P1): nichts geht verloren — dieselbe ID + Payload
      // (mit demselben Scope) in die Warteschlange, Drain beim nächsten Versuch.
      // 0.22.103: per-channel rate limit + bounded async enqueue (CWE-400).
      const channelKey = channelKeyOf(ctx)
      if (!allowRetryEnqueue(channelKey)) {
        log.warn(
          `capture-retry: per-channel retry rate limit reached — capture not queued (channel=${channelTag(channelKey)}, limit=${CHANNEL_RETRY_LIMIT}/${CHANNEL_RETRY_WINDOW_MS}ms)`,
        )
        return
      }
      const queued = await enqueueCapture({ id, text: content, payload })
      if (!queued) {
        log.warn(`capture-retry: capture not queued (id=${id})`)
      }
    }
  }
}
