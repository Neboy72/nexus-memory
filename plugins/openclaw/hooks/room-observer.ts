import type { NexusConfig } from "../lib/config.ts"
import { log } from "../logger.ts"
import { isRoomShared, observeAuthor, roomKeyOf } from "../lib/room-state.ts"
import { resolveOwnerIds, resolveOwnerStateDir } from "../lib/owner.ts"

/**
 * `message_received` — remember who writes in which room.
 *
 * Why this hook: `message_received` carries the sender and the inbound
 * conversation (`event.senderId`, `event.from`, `ctx.senderId`,
 * `ctx.conversationId`, `ctx.channelId`, `ctx.accountId`). The observation is
 * made here and read back later by `hooks/recall.ts` and the tools via
 * `lib/turn-context.ts`; since 0.22.101 it must be fresh (120 s),
 * provider/account-qualified and sender-bound (sender id matches the last
 * observed owner author) to allow anything above "public".
 *
 * Bot detection: the SDK's PluginHookMessageReceivedEvent has no bot flag
 * today (only `before_agent_run` exposes `senderIsOwner`). Every field that a
 * channel or a future SDK might use is read defensively — when none is
 * present the author counts as human, which is the fail-closed direction: an
 * unrecognised author marks the room shared (public).
 *
 * Owner (lib/owner.ts): this hook no longer claims one. Until 1.22.4 the first
 * human who wrote was persisted as the owner of that platform — ClawHub's
 * audit (14.11.2026, MCP07-1) showed that whoever writes first becomes the
 * owner, including a stranger. The owner now comes from configuration
 * (`ownerUserIds`) or from an owner file that already exists; this handler
 * only READS that answer. No configuration and no file means no owner, so
 * every human author counts as a stranger and the room is marked shared —
 * the fail-closed direction.
 *
 * The handler never throws and never blocks: it returns void, and the host is
 * free to ignore it.
 */

function readString(source: Record<string, unknown> | undefined, key: string): string {
  if (!source) return ""
  const value = source[key]
  if (typeof value === "string") return value.trim()
  if (typeof value === "number" && Number.isFinite(value)) return String(value)
  return ""
}

/** Any truthy-ish bot signal the host or channel may attach — never guessed. */
function readBotFlag(event: Record<string, unknown>): boolean | undefined {
  const metadata = (event.metadata ?? {}) as Record<string, unknown>
  const sender = (event.sender ?? {}) as Record<string, unknown>
  const metadataSender = (metadata.sender ?? {}) as Record<string, unknown>

  for (const value of [
    event.isBot,
    event.senderIsBot,
    event.fromBot,
    sender.isBot,
    metadata.isBot,
    metadata.senderIsBot,
    metadata.fromBot,
    metadataSender.isBot,
  ]) {
    if (typeof value === "boolean") return value
    if (typeof value === "number" && Number.isFinite(value)) return value !== 0
    if (typeof value === "string") {
      const text = value.trim().toLowerCase()
      if (text === "true" || text === "1" || text === "yes") return true
      if (text === "false" || text === "0" || text === "no") return false
    }
  }
  return undefined
}

/**
 * The author of an inbound message from verified OpenClaw fields:
 * `event.senderId` / `ctx.senderId` (both declared) and `event.from`
 * (the required inbound origin field).
 */
function readAuthorId(
  event: Record<string, unknown>,
  ctx: Record<string, unknown> | undefined,
): string {
  return (
    readString(event, "senderId") ||
    readString(ctx, "senderId") ||
    readString(event, "from")
  )
}

/**
 * `message_received` handler (ClawHub 0.22.101).
 *
 * Verified fields: ctx.channelId (required platform slug), ctx.accountId
 * (optional), ctx.conversationId / ctx.sessionKey / ctx.senderId;
 * event.senderId / event.from / event.sessionKey. The room key is
 * provider-qualified and requires a valid platform, room AND sender id —
 * anything missing/invalid records NO observation, so reads stay "public".
 */
export function buildMessageReceivedHandler(
  cfg: NexusConfig,
  deps: { now?: () => number } = {},
) {
  const nowFn = deps.now ?? (() => Date.now())
  return (event: Record<string, unknown>, ctx?: Record<string, unknown>) => {
    try {
      // The platform of this message: `channelId` is the provider slug
      // ("telegram", "discord"), NOT a chat id (see lib/room-state.ts).
      const channelId = readString(ctx, "channelId")
      const accountId = readString(ctx, "accountId")
      const roomKey = roomKeyOf({
        channelId,
        accountId,
        conversationId: ctx?.conversationId,
        chatId: ctx?.chatId,
        groupId: ctx?.groupId,
        sessionKey: ctx?.sessionKey ?? event.sessionKey,
      })
      if (!roomKey) return

      const authorId = readAuthorId(event, ctx)
      if (!authorId) return
      const isBot = readBotFlag(event)

      // The owner id(s) of THIS platform only: provider map config, else the
      // provider entry of an existing owner.json, else empty (owner unknown →
      // any human marks the room shared). Nothing is ever written here.
      const ownerIds = resolveOwnerIds(cfg, channelId, resolveOwnerStateDir())

      const before = isRoomShared(roomKey)
      const state = observeAuthor(roomKey, authorId, isBot, ownerIds, nowFn())
      if (state && before !== true && state.shared) {
        log.info(
          `room-state: ${roomKey} marked shared (${state.reason}) — reads there are capped to public`,
        )
      }
    } catch (err) {
      // Fail-open for the turn, fail-closed for privacy: a room we could not
      // observe stays "unknown", and unknown already reads as public.
      log.warn("room-state: observation failed — room stays unknown (public)", err)
    }
  }
}
