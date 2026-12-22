/**
 * Turn context marker, SESSION-BOUND (ClawHub audit 14.11.2026, MCP07-3;
 * hardened 0.22.101 for "Unknown Direct-Chat Contexts Inherit Private-Memory
 * Access").
 *
 * Why this exists: a plugin HOOK receives the inbound context (`ctx.groupId`,
 * `ctx.channelId`, `ctx.senderId`, …), but a registered TOOL does not. The
 * marker records ONE turn's authorization decision per session, and a tool
 * call is bound to its session by `before_tool_call`.
 *
 * Fail-closed contract (0.22.101):
 *
 *   - no marker for THIS session            -> "public"
 *   - marker older than 120 s               -> "public"
 *   - unknown / never-observed room         -> "public"
 *   - room observed as shared               -> "public"
 *   - no fresh owner observation            -> "public"
 *   - current sender not that platform's owner -> "public"
 *   - missing/invalid platform/room/sender  -> "public"
 *   - group turn, room NOT released         -> "public"
 *   - otherwise                             -> the configured level
 *
 * A direct chat with an unknown room (`roomShared === null`) NO LONGER gets
 * the configured level just because some owner is configured somewhere. Above
 * "public" requires a FRESH, SENDER-BOUND owner observation of the SAME room
 * on the SAME platform (and account, when the host reports one):
 * `lib/room-state.ts` must hold an observation newer than
 * ROOM_OBSERVATION_TTL_MS (120 s) that is not shared and whose last author is
 * this platform's owner AND the current sender (hash + owner id match). A
 * process restart starts with an empty observation map, so reads are "public"
 * until the owner writes again.
 *
 * Group turns additionally still need the explicit `privateRooms` release; it
 * never replaces the fresh observation.
 *
 * The state is in memory only. Room state keeps only a truncated author hash,
 * booleans and timestamps — never a raw sender id or name.
 */

import {
  getFreshOwnerObservation,
  isRoomApproved,
  isRoomFreshlyOwned,
  isRoomShared,
  normalizeId,
  normalizePlatform,
  roomKeyOf,
} from "./room-state.ts"
import { resolveOwnerIds, resolveOwnerStateDir } from "./owner.ts"

/** How long a turn marker may be used after it was recorded. */
export const TURN_MARKER_TTL_MS = 120_000

/** Upper bound on remembered sessions, so a long-lived gateway cannot grow forever. */
export const MAX_TURN_ENTRIES = 1000

export type TurnMarker = {
  isGroup: boolean
  /**
   * Room verdict from `lib/room-state.ts` at the time of the turn:
   * true = a stranger has written here, false = observed and private,
   * null = never observed (unknown).
   */
  shared: boolean | null
  /** True when this room is explicitly released in `privateRooms`. */
  approved: boolean
  /**
   * True only when the turn had a fresh, sender-bound owner observation of
   * the same room/platform/account. Re-verified at read time; never assumed.
   */
  ownerVerified: boolean
  /** Provider-qualified room key, or null when platform/room was missing. */
  roomKey: string | null
  /** Normalized platform slug of the turn (`channelId`/`channel`). */
  channelId: string
  /** Normalized channel account/tenant (possibly ""). */
  accountId: string
  /** Normalized sender id of the turn (possibly ""). */
  senderId: string
  /** Epoch ms of the `before_prompt_build` call that recorded this marker. */
  at: number
}

export type TurnMarkerInput = {
  isGroup: boolean
  sessionKey?: unknown
  at?: number
  shared?: boolean | null
  approved?: boolean
  ownerVerified?: boolean
  roomKey?: string | null
  channelId?: unknown
  accountId?: unknown
  senderId?: unknown
}

export type TurnIdentity = {
  channelId?: unknown
  accountId?: unknown
  senderId?: unknown
}

/** Session key → that session's marker. Never a single process-global slot. */
const markers = new Map<string, TurnMarker>()

/** Tool-call id → the session (and requester identity) the call belongs to. */
const toolSessions = new Map<
  string,
  {
    sessionKey: string
    at: number
    channelId: string
    accountId: string
    senderId: string
  }
>()

/** A trimmed, non-empty key, or "" when the host gave nothing usable. */
function normalizeKey(raw: unknown): string {
  if (typeof raw !== "string") return ""
  return raw.trim()
}

/** Drop stale entries; called on every write so the maps stay bounded. */
function prune(now: number): void {
  for (const [key, value] of markers) {
    if (!(now - value.at < TURN_MARKER_TTL_MS)) markers.delete(key)
  }
  for (const [key, value] of toolSessions) {
    if (!(now - value.at < TURN_MARKER_TTL_MS)) toolSessions.delete(key)
  }
  // Hard cap: the oldest insertion goes first. A forgotten session falls back to
  // "unknown" = public on the next turn, which is the fail-closed direction.
  while (markers.size > MAX_TURN_ENTRIES) {
    const oldest = markers.keys().next()
    if (oldest.done) break
    markers.delete(oldest.value)
  }
  while (toolSessions.size > MAX_TURN_ENTRIES) {
    const oldest = toolSessions.keys().next()
    if (oldest.done) break
    toolSessions.delete(oldest.value)
  }
}

/**
 * Record the turn context for ONE session. Called once per
 * `before_prompt_build` turn.
 *
 * A missing or empty session key records NOTHING: a marker no reader can be
 * bound to is exactly the process-global marker this replaced. Those turns are
 * "public" for every tool.
 *
 * `ownerVerified` must be the result of a fresh, sender-bound owner
 * observation of `roomKey` on `channelId`/`accountId` by `senderId` — see
 * `evaluateTurnContext`, which is the single derivation used by recall and
 * pre-tool-gate. Omitting it means false → "public".
 */
export function setTurnContext(input: TurnMarkerInput): void {
  const key = normalizeKey(input.sessionKey)
  if (!key) return
  const at = input.at ?? Date.now()
  const marker: TurnMarker = {
    isGroup: input.isGroup === true,
    shared: input.shared === true ? true : input.shared === false ? false : null,
    approved: input.approved === true,
    ownerVerified: input.ownerVerified === true,
    roomKey: normalizeId(input.roomKey) || null,
    channelId: normalizePlatform(input.channelId),
    accountId: normalizeId(input.accountId),
    senderId: normalizeId(input.senderId),
    at,
  }
  markers.set(key, marker)
  prune(at)
}

/**
 * The marker of ONE session, or null when there is none, the key is missing,
 * or the entry is stale.
 *
 * A non-finite timestamp (corrupt marker) yields `now - at = NaN`, the
 * comparison is false and the marker is discarded — fail-closed like the
 * absent case.
 */
export function getTurnContext(
  sessionKey?: string,
  now: number = Date.now(),
): TurnMarker | null {
  const key = normalizeKey(sessionKey)
  if (!key) return null
  const marker = markers.get(key)
  if (!marker) return null
  if (!(now - marker.at < TURN_MARKER_TTL_MS)) {
    markers.delete(key)
    return null
  }
  return marker
}

/**
 * Tie one tool call to the session (and requester identity) it runs in.
 * Called by `before_tool_call`, which is the only place that knows both the
 * call id and the session key; the requester's platform/account/sender come
 * from the verified host fields (`ctx.requester.*`, fallback `ctx.channelId`).
 *
 * A missing call id or session key records nothing — the call then reads
 * "public". A binding whose identity does not match the session marker also
 * reads "public".
 */
export function bindToolSession(
  toolCallId: unknown,
  sessionKey: unknown,
  identity?: TurnIdentity,
  now: number = Date.now(),
): void {
  const callId = normalizeKey(toolCallId)
  const session = normalizeKey(sessionKey)
  if (!callId || !session) return
  toolSessions.set(callId, {
    sessionKey: session,
    at: now,
    channelId: normalizePlatform(identity?.channelId),
    accountId: normalizeId(identity?.accountId),
    senderId: normalizeId(identity?.senderId),
  })
  prune(now)
}

/** The session a tool call was bound to, or undefined (fail-closed). */
export function sessionKeyForToolCall(
  toolCallId: unknown,
  now: number = Date.now(),
): string | undefined {
  const callId = normalizeKey(toolCallId)
  if (!callId) return undefined
  const binding = toolSessions.get(callId)
  if (!binding) return undefined
  if (!(now - binding.at < TURN_MARKER_TTL_MS)) {
    toolSessions.delete(callId)
    return undefined
  }
  return binding.sessionKey
}

/**
 * The ONE rule that maps (group turn, room verdict, room release, fresh owner
 * observation) to a level. Used by hooks and tools so the two can never drift.
 *
 *   no fresh owner observation       -> "public"
 *   room not observed as private     -> "public"  (null/unknown counts as not private)
 *   group turn, room NOT released   -> "public"  (unknown counts as not released)
 *   otherwise                        -> the configured level
 */
export function resolveReadLevel(
  isGroupTurn: boolean,
  roomShared: boolean | null,
  cfgAccessLevel: string,
  roomApproved: boolean = false,
  ownerVerifiedFresh: boolean = false,
): string {
  if (ownerVerifiedFresh !== true) return "public"
  if (roomShared !== false) return "public"
  if (isGroupTurn && roomApproved !== true) return "public"
  return cfgAccessLevel
}

/** The configuration fields needed to evaluate one turn. */
export type TurnAccessConfig = {
  accessLevel: string
  privateRooms?: unknown
  ownerUserIds?: unknown
}

export type TurnEvaluation = {
  level: string
  isGroup: boolean
  roomKey: string | null
  roomShared: boolean | null
  roomApproved: boolean
  ownerVerified: boolean
  channelId: string
  accountId: string
  senderId: string
}

function readCtxString(source: Record<string, unknown> | undefined, key: string): string {
  if (!source) return ""
  const value = source[key]
  if (typeof value === "string") return value.trim()
  if (typeof value === "number" && Number.isFinite(value)) return String(value)
  return ""
}

/**
 * Evaluate one `before_prompt_build` turn. THE single derivation used by
 * recall and (through the session marker) by pre-tool-gate and the tools.
 *
 * Verified OpenClaw hook fields (dist/plugin-sdk types, 2026.12.8):
 * `ctx.channelId` (provider slug; agent ctx also `ctx.channel`),
 * `ctx.accountId`, `ctx.chatId`/`ctx.groupId`/`ctx.conversationId`,
 * `ctx.sessionKey`, `ctx.senderId`. Missing or invalid platform, room or
 * sender id simply yields ownerVerified=false → "public".
 */
export function evaluateTurnContext(
  cfg: TurnAccessConfig,
  ctx: Record<string, unknown> | undefined,
  now: number = Date.now(),
  stateDir?: unknown,
): TurnEvaluation {
  const rawGroupId = ctx?.groupId
  const isGroup = rawGroupId !== null && rawGroupId !== undefined
  const channelId = normalizePlatform(
    readCtxString(ctx, "channelId") || readCtxString(ctx, "channel"),
  )
  const accountId = normalizeId(ctx?.accountId)
  const senderId = normalizeId(ctx?.senderId)
  const roomKey = channelId
    ? roomKeyOf({
        channelId,
        accountId,
        conversationId: ctx?.conversationId,
        chatId: ctx?.chatId,
        groupId: rawGroupId,
        sessionKey: ctx?.sessionKey,
      })
    : null
  const roomShared = roomKey ? isRoomShared(roomKey) : null
  const roomApproved = isRoomApproved(cfg.privateRooms, roomKey)

  let ownerVerified = false
  if (roomKey && channelId && senderId) {
    const owners = resolveOwnerIds(cfg, channelId, resolveOwnerStateDir(stateDir))
    if (owners.includes(senderId)) {
      ownerVerified = getFreshOwnerObservation(roomKey, now, senderId) !== null
    }
  }

  const level = resolveReadLevel(
    isGroup,
    roomShared,
    cfg.accessLevel,
    roomApproved,
    ownerVerified,
  )

  return {
    level,
    isGroup,
    roomKey,
    roomShared,
    roomApproved,
    ownerVerified,
    channelId,
    accountId,
    senderId,
  }
}

/**
 * The room's access level for READING via the session marker (tools and
 * pre-tool gate). The fresh observation is re-checked at read time against
 * the live room state: a stranger writing after the prompt, a stale
 * observation, or a missing/evicted room drops the answer to "public".
 */
function markerReadLevel(turn: TurnMarker, cfgAccessLevel: string, now: number): string {
  const fresh =
    turn.ownerVerified === true &&
    turn.roomKey !== null &&
    isRoomFreshlyOwned(turn.roomKey, now, turn.senderId)
  const currentShared = turn.roomKey ? isRoomShared(turn.roomKey) : turn.shared
  return resolveReadLevel(turn.isGroup, currentShared, cfgAccessLevel, turn.approved, fresh)
}

/**
 * The room's access level for READING in THIS session.
 *
 * Without a session key, without a marker for it, with a stale/failed owner
 * verification, or in a group turn whose room is not released, this is always
 * "public": too little is better than a leak.
 */
export function toolAccessLevel(
  cfgAccessLevel: string,
  sessionKey?: string,
  now: number = Date.now(),
): string {
  const turn = getTurnContext(sessionKey, now)
  if (turn === null) return "public"
  return markerReadLevel(turn, cfgAccessLevel, now)
}

function identityMatches(
  binding: { channelId: string; accountId: string; senderId: string },
  turn: TurnMarker,
): boolean {
  return (
    turn.channelId !== "" &&
    turn.senderId !== "" &&
    binding.channelId === turn.channelId &&
    binding.accountId === turn.accountId &&
    binding.senderId === turn.senderId
  )
}

/**
 * `toolAccessLevel` for a TOOL call: resolves the session AND requester
 * identity from the binding `before_tool_call` recorded for this very call
 * id, requires them to match the turn marker's platform/account/sender, then
 * applies the same rule. An unbound call, missing identity or mismatch reads
 * "public".
 */
export function toolCallAccessLevel(
  cfgAccessLevel: string,
  toolCallId: unknown,
  now: number = Date.now(),
): string {
  const callId = normalizeKey(toolCallId)
  if (!callId) return "public"
  const binding = toolSessions.get(callId)
  if (!binding) return "public"
  if (!(now - binding.at < TURN_MARKER_TTL_MS)) {
    toolSessions.delete(callId)
    return "public"
  }
  const turn = getTurnContext(binding.sessionKey, now)
  if (turn === null) return "public"
  if (!identityMatches(binding, turn)) return "public"
  return markerReadLevel(turn, cfgAccessLevel, now)
}

/**
 * Owner verification for a destructive TOOL call, independent of the read
 * level (ClawHub 0.22.102, CWE-862: public visibility must never authorize
 * deletion). True only when ALL of these hold at call time:
 *
 *   - the call id is bound to a session and the binding is fresh
 *     (< TURN_MARKER_TTL_MS; an expired binding is deleted);
 *   - the session marker is fresh and its platform/account/sender match the
 *     bound requester identity (`identityMatches`);
 *   - the marker was owner-verified, has a provider-qualified room key, and
 *     that room still has a FRESH, SENDER-BOUND owner observation of the same
 *     sender (`isRoomFreshlyOwned` re-checks shared === false, the author hash
 *     and the 120 s observation TTL at call time).
 *
 * There is no fallback to cfg.accessLevel and no "public" pass-through: an
 * unbound/pure MCP call, a stale binding/marker/observation, a mismatched
 * identity or an unverified owner all return false (fail-closed).
 */
export function toolCallOwnerVerified(
  toolCallId: unknown,
  now: number = Date.now(),
): boolean {
  const callId = normalizeKey(toolCallId)
  if (!callId) return false
  const binding = toolSessions.get(callId)
  if (!binding) return false
  if (!(now - binding.at < TURN_MARKER_TTL_MS)) {
    toolSessions.delete(callId)
    return false
  }
  const turn = getTurnContext(binding.sessionKey, now)
  if (turn === null) return false
  if (!identityMatches(binding, turn)) return false
  return (
    turn.ownerVerified === true &&
    turn.roomKey !== null &&
    isRoomFreshlyOwned(turn.roomKey, now, turn.senderId) === true
  )
}

/**
 * The write-side room verdict for THIS session — three answers, not two.
 *
 * A write above "public" needs a fresh, sender-bound owner observation of the
 * room (same rule as reads). "none" stays the pure MCP caller without a room
 * context; a session with a missing/stale/unverified marker is "unknown" and
 * must be rejected for private writes; a shared room is "shared".
 */
export type WriteRoomVerdict = "none" | "unknown" | "private" | "shared"

function markerWriteVerdict(turn: TurnMarker, now: number): WriteRoomVerdict {
  if (turn.shared === true) return "shared"
  if (turn.roomKey && isRoomShared(turn.roomKey) === true) return "shared"
  const fresh =
    turn.ownerVerified === true &&
    turn.roomKey !== null &&
    isRoomFreshlyOwned(turn.roomKey, now, turn.senderId)
  return fresh ? "private" : "unknown"
}

export function writeRoomVerdict(sessionKey?: string, now: number = Date.now()): WriteRoomVerdict {
  const key = normalizeKey(sessionKey)
  if (!key) return "none"
  const turn = getTurnContext(key, now)
  if (turn === null) return "unknown"
  return markerWriteVerdict(turn, now)
}

/**
 * `writeRoomVerdict` for a TOOL call, bound through its call id. An unbound
 * call id means "no room" (pure MCP caller, stays allowed). An expired binding
 * or an identity mismatch is never "no room": it counts as "unknown" and must
 * not slip through.
 */
export function writeRoomVerdictForToolCall(
  toolCallId: unknown,
  now: number = Date.now(),
): WriteRoomVerdict {
  const callId = normalizeKey(toolCallId)
  if (!callId) return "none"
  const binding = toolSessions.get(callId)
  if (!binding) return "none"
  if (!(now - binding.at < TURN_MARKER_TTL_MS)) return "unknown"
  const turn = getTurnContext(binding.sessionKey, now)
  if (turn === null) return "unknown"
  if (!identityMatches(binding, turn)) return "unknown"
  return markerWriteVerdict(turn, now)
}

/** Test seam: drop every recorded marker and tool binding. */
export function resetTurnContext(): void {
  markers.clear()
  toolSessions.clear()
}
