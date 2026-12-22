/**
 * Room state: is this chat readable by anyone besides its owner?
 *
 * Why this exists (09.11.2026): the previous gate decided purely on
 * `ctx.groupId` — ANY present group id capped the turn to "public". That is
 * safe but wrong in the other direction: the owner's own Discord channel is
 * `groupId`-bearing and stayed artificially narrow, so private memories never
 * surfaced there.
 *
 * The rule (mirrors the Hermes plugin's room rule — same observation, not a
 * channel list): a room counts as SHARED once a human other than the owner has
 * written in it, and stays shared for the rest of the process. Bots and the
 * owner's own messages never mark a room. Nothing is configured per channel.
 *
 * Since 14.11.2026 (ClawHub audit MCP07-2) this observation NO LONGER grants
 * private access on its own. "No stranger has written here yet" was never
 * evidence of a private audience: silent readers, members who joined later,
 * foreign bots and threads are all invisible to it. A group turn therefore
 * reads "public" unless its room is explicitly released in `privateRooms`
 * (`isRoomApproved` below).
 *
 * Since 0.22.101 (ClawHub finding 1) even a direct chat reads "public" without
 * a FRESH, SENDER-BOUND owner observation of the SAME provider-qualified room:
 * `getFreshOwnerObservation` requires shared=false, lastAuthorIsOwner=true,
 * the same sender hash and an observation younger than
 * ROOM_OBSERVATION_TTL_MS. The observation now also gates reads above
 * "public" (a shared or stale room never does), and room keys are
 * provider/account-qualified (`roomKeyOf`).
 *
 * Where the observations come from (OpenClaw SDK, dist/plugin-sdk/hook-types):
 *   - `message_received` carries the sender — `event.senderId`, plus a bot
 *     flag only when the channel supplies one.
 *   - `before_prompt_build` carries NO sender (PluginHookAgentContext has
 *     sessionKey/chatId/channelId, but no author of the inbound message), so the
 *     decision cannot be made there — it is looked up.
 *
 * Identifiers (see README + the assignment's mapping question):
 *   - `ctx.groupId` on the agent hook context is the SDK's CONVERSATION id
 *     (`OriginatingTo ?? To ?? From`), set only when the inbound message had a
 *     group subject/channel (`src/hooks/message-hook-mappers.ts`,
 *     `deriveInboundMessageHookContext`). It is NOT the guild/space id (that is
 *     `guildId` ← `GroupSpace`) and NOT the thread id.
 *   - `ctx.sessionKey` is declared on BOTH hook contexts (PluginHookAgentContext
 *     and PluginHookMessageContext), but in OpenClaw it names the AGENT's
 *     session, not the chat: a Telegram direct message arrived as
 *     `agent:main:main` (observed live, 18:43:48). Keying rooms by it collapses
 *     every chat of one agent into a single room, so one stranger anywhere
 *     locks all of them. It is the FALLBACK, never the first choice.
 *   - The chat-scoped ids therefore come first: the conversation/chat id, which
 *     both sides derive from the same originating target (`OriginatingTo ?? To
 *     ?? From` on the message hook, `chatId` on the agent hook). There is no
 *     thread fallback: the reading side never passes a thread id, so a room keyed
 *     by one would be stored but never found when reading. Every key is
 *     namespaced, so a chat never collides with a session key.
 *
 * The state is per process and in memory only: nothing is written to disk, so
 * there is no state file to protect. Only a truncated SHA-256 of an author id
 * is kept — never a name, never the raw id.
 */

import { createHash } from "node:crypto"

export type RoomState = {
  /** True once a stranger has spoken here; never goes back to false. */
  shared: boolean
  /** Why this verdict was recorded ("foreign-author", "owner", "bot", …). */
  reason: string
  /** Epoch ms of the first observation in this process. */
  firstSeen: number
  /** Hash of the last observed author — diagnostic only, never the id. */
  lastAuthorHash: string
  /** Epoch ms of the most recent observation (freshness gate, never raw time of day). */
  lastSeen: number
  /** True only when the last observed author was recognized as this platform's owner. */
  lastAuthorIsOwner: boolean
}

/** Upper bound on remembered rooms so a long-lived gateway cannot grow forever. */
export const MAX_ROOM_ENTRIES = 1000

/**
 * How long a room observation may authorize reads above "public"
 * (ClawHub 0.22.101). Same 120 s horizon as the turn marker; a stale
 * observation, a restart or an evicted entry means "public".
 */
export const ROOM_OBSERVATION_TTL_MS = 120_000

const rooms = new Map<string, RoomState>()

/**
 * A trimmed string identity, or "" when the host gave nothing usable.
 *
 * Containers are rejected rather than stringified: `String({})` would invent
 * the room/user "[object Object]" and silently merge unrelated chats into one.
 */
export function normalizeId(raw: unknown): string {
  if (raw === null || raw === undefined) return ""
  if (typeof raw === "object" || typeof raw === "function") return ""
  return String(raw).trim()
}

/** Non-reversible author reference — the state never holds a name or raw id. */
export function authorHash(authorId: string): string {
  return createHash("sha256").update(authorId, "utf8").digest("hex").slice(0, 16)
}

/**
 * A platform key: lowercase slug as the host reports it in `channelId`
 * ("telegram", "discord", "slack"). Anything else — a path, a chat id, an
 * object — is not a platform and never keys an owner or a room (fail-closed).
 */
const PLATFORM_PATTERN = /^[a-z0-9][a-z0-9._-]*$/

export function normalizePlatform(raw: unknown): string {
  const value = normalizeId(raw).toLowerCase()
  return PLATFORM_PATTERN.test(value) ? value : ""
}

/**
 * Owner ids (the resolved set for THIS platform) → the set compared against.
 *
 * The caller resolves WHAT counts as the owner — `lib/owner.ts` returns only
 * the current platform's owner id (provider map config, else owner.json v2),
 * never a union across platforms. This module never reads config or disk
 * itself; it just compares the ids it is handed.
 */
export function normalizeOwnerIds(raw: unknown): Set<string> {
  const values = Array.isArray(raw) ? raw : raw === null || raw === undefined ? [] : [raw]
  const owners = new Set<string>()
  for (const value of values) {
    const id = normalizeId(value)
    if (id) owners.add(id)
  }
  return owners
}

export type RoomKeyFields = {
  /** Provider/platform slug (OpenClaw ctx `channelId`; agent ctx also `channel`). */
  channelId?: unknown
  /** Optional channel account/tenant (OpenClaw ctx `accountId`). */
  accountId?: unknown
  /** `message_received` ctx: the conversation the message arrived in. */
  conversationId?: unknown
  /** Agent hook ctx: resolved conversation target (mirrors conversationId). */
  chatId?: unknown
  /** Fallback: the group id (itself the conversation id). */
  groupId?: unknown
  /** Canonical session key — AGENT-wide, so only a fallback (see header). */
  sessionKey?: unknown
}

/**
 * Name the room an observation belongs to.
 *
 * Order: the conversation/chat id first (chat-scoped), then the session key
 * (AGENT-scoped in OpenClaw — see the header). No identifier at all means no
 * room, and reads on that turn stay capped to the public level.
 *
 * Prefixed by identifier space on purpose: the same number can be a chat id on
 * one platform and a session key on another, and treating those as the same room
 * would let a stranger in one chat mark an unrelated one (or fail to mark it).
 *
 * Since 0.22.101 the key is PROVIDER-QUALIFIED: `telegram:chat:<id>`,
 * `telegram:session:<sessionKey>`, and with a channel account
 * `telegram@<account>:chat:<id>`. The same chat/session id on two platforms
 * (or two accounts of one platform) is never the same room. Without a valid
 * platform there is no room key at all (fail-closed → public).
 */
export function roomKeyOf(fields: RoomKeyFields): string | null {
  const platform = normalizePlatform(fields.channelId)
  if (!platform) return null
  const account = normalizeId(fields.accountId)
  const prefix = account ? `${platform}@${encodeURIComponent(account)}` : platform

  const conversation =
    normalizeId(fields.conversationId) ||
    normalizeId(fields.chatId) ||
    normalizeId(fields.groupId)
  if (conversation) return `${prefix}:chat:${conversation}`

  const sessionKey = normalizeId(fields.sessionKey)
  if (sessionKey) return `${prefix}:session:${sessionKey}`

  return null
}

const ROOM_KEY_PATTERN = /^([a-z0-9][a-z0-9._-]*)(?:@([A-Za-z0-9._~%!*'()-]+))?:(chat|session):(.+)$/

/**
 * A configured room entry, normalized to the key `roomKeyOf` produces.
 *
 * Only provider-qualified keys are accepted: `<platform>:chat:<id>`,
 * `<platform>:session:<key>` or `<platform>@<account>:…`. Legacy unqualified
 * entries (`"-100123"`, `chat:<id>`) no longer match anything — fail-closed;
 * the README shows the migration. Blank, container and malformed entries yield
 * "" (dropped by the caller), never a wildcard.
 */
export function normalizeRoomKey(raw: unknown): string {
  const value = normalizeId(raw).trim()
  if (!value) return ""
  const match = ROOM_KEY_PATTERN.exec(value)
  if (!match) return ""
  const platform = normalizePlatform(match[1])
  if (!platform) return ""
  const account = match[2] ?? ""
  const kind = match[3]
  const rest = match[4].trim()
  if (!rest) return ""
  return `${platform}${account ? `@${account}` : ""}:${kind}:${rest}`
}

/**
 * Is this room explicitly released for private delivery?
 *
 * The ONLY door to a private read in a group turn since 14.11.2026 (ClawHub
 * audit MCP07-2). Default is "not released": a room that nobody named is
 * public, however quiet it has been so far. A missing room key is never
 * approved.
 */
export function isRoomApproved(approved: unknown, roomKey: string | null | undefined): boolean {
  const key = normalizeId(roomKey)
  if (!key) return false
  const values = Array.isArray(approved) ? approved : []
  for (const entry of values) {
    if (normalizeRoomKey(entry) === key) return true
  }
  return false
}

function remember(
  roomKey: string,
  shared: boolean,
  reason: string,
  authorId: string,
  isOwner: boolean,
  now: number,
): RoomState {
  const existing = rooms.get(roomKey)
  // A shared room stays shared: the owner writing there later (or a bot) is
  // not evidence that the strangers went away.
  if (existing) {
    // Once shared, always shared; otherwise the latest observation is the
    // current verdict (reason follows the last author).
    if (!existing.shared) {
      existing.shared = shared
      existing.reason = reason
    }
    existing.lastAuthorHash = authorHash(authorId)
    existing.lastSeen = now
    existing.lastAuthorIsOwner = isOwner
    return existing
  }
  const state: RoomState = {
    shared,
    reason,
    firstSeen: now,
    lastAuthorHash: authorHash(authorId),
    lastSeen: now,
    lastAuthorIsOwner: isOwner,
  }
  if (rooms.size >= MAX_ROOM_ENTRIES) {
    // Drop the oldest entry: bounded memory beats unbounded bookkeeping. A
    // forgotten room falls back to "unknown" = public on the next turn, which
    // is the fail-closed direction.
    const oldest = rooms.keys().next()
    if (!oldest.done) rooms.delete(oldest.value)
  }
  rooms.set(roomKey, state)
  return state
}

/**
 * Record one observed author in one room.
 *
 * - empty `authorId`          → nothing to learn, nothing recorded
 * - `isBot === true`          → a bot is no foreign reader
 * - author in the owner set   → that is the owner
 * - anything else             → a stranger has spoken: the room is shared
 *
 * `ownerUserIds` is the owner set as RESOLVED by the caller (config, else the
 * learned owner from lib/owner.ts). With NO owner known every human author is
 * a stranger (fail-closed) — see the README section on `ownerUserIds`.
 *
 * Returns the room state, or null when the call carried nothing to record.
 */
export function observeAuthor(
  roomKey: string | null | undefined,
  authorId: unknown,
  isBot?: boolean | null,
  ownerUserIds?: unknown,
  now: number = Date.now(),
): RoomState | null {
  const key = normalizeId(roomKey)
  if (!key) return null
  const author = normalizeId(authorId)
  if (!author) return null

  if (isBot === true) return remember(key, false, "bot", author, false, now)

  const owners = normalizeOwnerIds(ownerUserIds)
  if (owners.has(author)) return remember(key, false, "owner", author, true, now)

  return remember(
    key,
    true,
    owners.size > 0 ? "foreign-author" : "unknown-owner",
    author,
    false,
    now,
  )
}

/**
 * The verdict for a room: true = shared, false = observed and not shared,
 * null = never observed (unknown → the caller falls back to "public").
 */
export function isRoomShared(roomKey: string | null | undefined): boolean | null {
  const key = normalizeId(roomKey)
  if (!key) return null
  const state = rooms.get(key)
  return state ? state.shared : null
}

/**
 * The room's fresh, sender-bound owner observation, or null (ClawHub 0.22.101).
 *
 * Reads above "public" require ALL of: the room was observed (not shared) on
 * THIS platform/account, the last observed author was recognized as that
 * platform's owner, the caller presents the same sender id, and the
 * observation is younger than ROOM_OBSERVATION_TTL_MS. Anything else — never
 * observed, shared, bot/stranger last, stale, evicted, restart — is null, and
 * the caller must fall back to "public".
 */
export function getFreshOwnerObservation(
  roomKey: string | null | undefined,
  now: number = Date.now(),
  senderId?: unknown,
  maxAgeMs: number = ROOM_OBSERVATION_TTL_MS,
): RoomState | null {
  const key = normalizeId(roomKey)
  if (!key) return null
  const state = rooms.get(key)
  if (!state) return null
  if (state.shared !== false || state.lastAuthorIsOwner !== true) return null
  const sender = normalizeId(senderId)
  if (!sender || state.lastAuthorHash !== authorHash(sender)) return null
  const age = now - state.lastSeen
  if (!Number.isFinite(age) || age < 0 || age >= maxAgeMs) return null
  return state
}

export function isRoomFreshlyOwned(
  roomKey: string | null | undefined,
  now: number = Date.now(),
  senderId?: unknown,
  maxAgeMs: number = ROOM_OBSERVATION_TTL_MS,
): boolean {
  return getFreshOwnerObservation(roomKey, now, senderId, maxAgeMs) !== null
}

/** Diagnostic view of one room. */
export function getRoomState(roomKey: string | null | undefined): RoomState | null {
  const key = normalizeId(roomKey)
  return key ? rooms.get(key) ?? null : null
}

/** Test seam: forget every observed room. */
export function resetRoomState(): void {
  rooms.clear()
}
