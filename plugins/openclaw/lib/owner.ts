/**
 * Owner identity: who is "you" for the room rule.
 *
 * The room rule (lib/room-state.ts) can only tell the owner apart from a
 * stranger if it knows the owner. This module is the single place that answers
 * "who is the owner", from TWO sources only:
 *
 *   1. configuration — `ownerUserIds`, a provider→id map (0.22.101);
 *   2. an owner file that already exists on disk —
 *      `<stateDir>/nexus/owner.json`, shape `{"version":2,"owners":{…}}`.
 *
 * There used to be a third source: the first HUMAN who wrote to the agent was
 * claimed as the owner, per platform, in any chat. ClawHub's audit of 1.22.3
 * (14.11.2026, MCP07-1) rejected that outright — "first admitted human message
 * can persistently claim platform ownership". The assumption behind it was
 * that OpenClaw's admission rules (`allowFrom`, DM policy, guild allow-lists)
 * already keep strangers away; that assumption is not the plugin's to make,
 * and a stranger who got through once owned the private memories forever.
 *
 * Since 14.11.2026 the plugin therefore never writes this file. It still
 * READS one that exists, so a running installation keeps its owner state
 * instead of silently losing access after an update. Getting an owner is an
 * explicit act: list it in `ownerUserIds`, or place the file yourself. Both
 * are documented in the plugin README, together with the reset (delete the
 * file). The file is never extended, rewritten or repaired by this module.
 *
 * PER PLATFORM: one person has a different id on every platform — the same
 * human is `1234567890` on Telegram and `111222333444555666` on Discord. A
 * single global id taught the room rule that the owner of one platform is a
 * stranger everywhere else, so the file is a map `platform → id`:
 *
 *     {"version":2,"owners":{"telegram":"1234567890","discord":"111222333444555666"}}
 *
 * The platform key is the `channelId` of the hook context (`telegram`,
 * `discord`, …). A `version: 1` file (`ownerUserId`, no platform) cannot be
 * attributed to a platform, so it is discarded and noted once in the log;
 * applying it globally is exactly the bug that change removed.
 *
 * Since 0.22.101 (ClawHub finding "Owner Authorization Discards Messaging-
 * Platform Identity") the configuration uses the SAME provider→id map shape
 * as owner.json v2:
 *
 *     {"telegram":"1234567890","discord":"111222333444555666"}
 *
 * The old flat array is ignored and warned about once (fail-closed): a flat
 * set let an owner id of one platform match an unrelated sender with the same
 * raw id on another platform. Resolution uses ONLY the current valid platform;
 * a missing/invalid platform or no id for that platform yields "no owner".
 *
 * Precedence: configuration always wins over the file.
 *
 * Fail-closed everywhere else: no configuration and no readable file means
 * "owner unknown" — every human message then marks its room shared, and reads
 * stay at "public".
 */

import { readFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { log } from "../logger.ts"
import { normalizeId, normalizePlatform } from "./room-state.ts"

/**
 * A direct chat in a session key: a `direct`/`dm` segment, at the start or
 * after a colon.
 *
 * Diagnostic only since 18:43:48 — see the module header. OpenClaw's session
 * keys for direct chats do not carry the segment (a Telegram DM is
 * `agent:main:main`), so nothing may hinge on this answer.
 *
 * Anchored on the segment so a platform or a group NAME that
 * happens to contain "dm" ("admin:", "dm-archive:group:1") cannot match.
 * Case-insensitive: the SDK lowercases these keys, a foreign host may not.
 */
const DIRECT_SESSION_KEY_PATTERN = /(^|:)(direct|dm):/i

/** Anything carrying the config's owner map — the hook passes NexusConfig. */
export type OwnerConfigLike = { ownerUserIds?: unknown } | null | undefined

/** Shape of `<stateDir>/nexus/owner.json` (version 2). */
export type OwnerRecord = {
  version: 2
  /** Platform (`channelId`) → the owner's id on that platform. */
  owners: Record<string, string>
  learnedAt: number
  reason: string
}

/**
 * True when the session key names a one-to-one chat.
 *
 * Diagnostic only: it is kept for tests and log lines. An absent, empty or
 * non-scalar session key yields false.
 */
export function isDirectSessionKey(sessionKey: unknown): boolean {
  const key = normalizeId(sessionKey)
  return key !== "" && DIRECT_SESSION_KEY_PATTERN.test(key)
}

export { normalizePlatform }

/**
 * A provider→owner-id map from configuration, cleaned: valid platform keys
 * and scalar ids (string or finite number) only. Arrays — the legacy flat
 * `ownerUserIds: ["123"]` config — and all other shapes yield {} (fail-closed).
 */
export function normalizeOwnerMap(raw: unknown): Record<string, string> {
  const map: Record<string, string> = {}
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return map
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    const platform = normalizePlatform(key)
    let id = ""
    if (typeof value === "string") id = value.trim()
    else if (typeof value === "number" && Number.isFinite(value)) id = String(value)
    if (platform && id) map[platform] = id
  }
  return map
}

/** True when the raw value is the legacy flat owner list. */
export function isLegacyOwnerArray(raw: unknown): boolean {
  return Array.isArray(raw)
}

/**
 * The state directory: explicit argument, then `OPENCLAW_STATE_DIR`, then
 * `~/.openclaw` — the same seat the install script uses.
 */
export function resolveOwnerStateDir(stateDir?: unknown): string {
  const explicit = normalizeId(stateDir)
  if (explicit) return explicit
  const fromEnv = (process.env.OPENCLAW_STATE_DIR ?? "").trim()
  if (fromEnv) return fromEnv
  return join(homedir(), ".openclaw")
}

/** Absolute path of the learned-owner file. */
export function ownerFilePath(stateDir?: unknown): string {
  return join(resolveOwnerStateDir(stateDir), "nexus", "owner.json")
}

/** Paths already warned about — one warning per file per process, not per message. */
const warnedPaths = new Set<string>()

function warnOnce(file: string, err: unknown): void {
  if (warnedPaths.has(file)) return
  warnedPaths.add(file)
  log.warn(
    `owner: could not read ${file} — no owner learned from it, rooms stay capped (${(err as Error)?.message ?? String(err)})`,
  )
}

/** Paths already told about a discarded version-1 record — also once per process. */
const notedPaths = new Set<string>()

/** One migration warning per process for the legacy flat ownerUserIds array. */
let warnedLegacyOwnerArray = false

export function warnLegacyOwnerConfigOnce(): void {
  if (warnedLegacyOwnerArray) return
  warnedLegacyOwnerArray = true
  log.warn(
    'owner: ownerUserIds as a flat array is ignored — use a provider map, e.g. {"telegram":"123","discord":"456"}; until migrated no owner is configured, so reads stay public',
  )
}

function noteDiscardedV1Once(file: string): void {
  if (notedPaths.has(file)) return
  notedPaths.add(file)
  // The id itself is never repeated — the operator only needs to know WHY the
  // file was dropped and what to do instead (there is no automatic re-learning).
  log.warn(
    `owner: ${file} holds a version-1 owner (no platform) and is ignored — set ownerUserIds or rewrite the file as {"version":2,"owners":{"<platform>":"<id>"}}, otherwise reads stay public`,
  )
}

/** The `owners` map of a parsed record, cleaned: platform keys, scalar ids. */
function readOwners(raw: unknown): Record<string, string> {
  const owners: Record<string, string> = {}
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return owners
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    const platform = normalizePlatform(key)
    const id = normalizeId(value)
    if (platform && id) owners[platform] = id
  }
  return owners
}

/**
 * Read the learned owners, or null.
 *
 * A missing file is the normal first-run case (no warning). A version-1 file
 * is discarded with one log line (module header). A file that exists but
 * cannot be read or parsed is reported exactly once and then treated like a
 * missing one — never a throw, never a half-trusted value.
 */
export function readLearnedOwner(stateDir?: unknown): OwnerRecord | null {
  const file = ownerFilePath(stateDir)
  let raw: string
  try {
    raw = readFileSync(file, "utf8")
  } catch (err) {
    // ENOENT = never learned. Anything else (EACCES, EISDIR, …) is a real
    // failure the operator should see once.
    if ((err as NodeJS.ErrnoException)?.code !== "ENOENT") warnOnce(file, err)
    return null
  }

  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch (err) {
    warnOnce(file, err)
    return null
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    warnOnce(file, new Error("expected an object"))
    return null
  }

  const record = parsed as Record<string, unknown>
  if (record.version === 1 || (record.version === undefined && "ownerUserId" in record)) {
    // No platform → cannot be attributed. Dropped on purpose (module header).
    noteDiscardedV1Once(file)
    return null
  }

  const owners = readOwners(record.owners)
  if (record.version !== 2 || Object.keys(owners).length === 0) {
    warnOnce(file, new Error('expected {"version":2,"owners":{"<platform>":"…"}}'))
    return null
  }

  return {
    version: 2,
    owners,
    learnedAt:
      typeof record.learnedAt === "number" && Number.isFinite(record.learnedAt)
        ? record.learnedAt
        : 0,
    reason: typeof record.reason === "string" ? record.reason : "",
  }
}

/**
 * True when the configuration names an owner for the given platform (or at
 * least one platform when `channelId` is omitted). Config wins over the file.
 */
export function hasConfiguredOwner(cfg: OwnerConfigLike, channelId?: unknown): boolean {
  const configured = normalizeOwnerMap(cfg?.ownerUserIds)
  if (channelId === undefined) return Object.keys(configured).length > 0
  const platform = normalizePlatform(channelId)
  return platform !== "" && configured[platform] !== undefined
}

/**
 * True when the owner of THIS platform is known — from configuration or from
 * an existing owner file. Missing/invalid platform → false (fail-closed).
 * This is only a configuration probe; reads additionally require a fresh,
 * sender-bound room observation (lib/turn-context.ts).
 */
export function hasKnownOwner(
  cfg: OwnerConfigLike,
  channelId?: unknown,
  stateDir?: unknown,
): boolean {
  const platform = normalizePlatform(channelId)
  if (!platform) return false
  const configured = normalizeOwnerMap(cfg?.ownerUserIds)
  if (Object.keys(configured).length > 0) return configured[platform] !== undefined
  const learned = readLearnedOwner(stateDir)
  return learned !== null && learned.owners[platform] !== undefined
}

/**
 * The owner ids that apply on the CURRENT authenticated platform only.
 *
 * Configuration (`ownerUserIds` provider map) wins over owner.json v2; both
 * are keyed by platform. There is never a union of other platforms' ids: the
 * same raw sender id on another platform is not the owner here. Missing or
 * invalid `channelId` → [] (fail-closed, every human is a stranger).
 */
export function resolveOwnerIds(
  cfg: OwnerConfigLike,
  channelId?: unknown,
  stateDir?: unknown,
): string[] {
  const platform = normalizePlatform(channelId)
  if (!platform) return []

  const configured = normalizeOwnerMap(cfg?.ownerUserIds)
  if (Object.keys(configured).length > 0) {
    const id = configured[platform]
    return id ? [id] : []
  }

  const learned = readLearnedOwner(stateDir)
  const id = learned?.owners[platform] ?? ""
  return id ? [id] : []
}

/** The primary owner id (first of `resolveOwnerIds`), or null when unknown. */
export function resolveOwnerId(
  cfg: OwnerConfigLike,
  channelId?: unknown,
  stateDir?: unknown,
): string | null {
  return resolveOwnerIds(cfg, channelId, stateDir)[0] ?? null
}

/** Test seam: forget which paths were already warned about or noted. */
export function resetOwnerWarnings(): void {
  warnedPaths.clear()
  notedPaths.clear()
  warnedLegacyOwnerArray = false
}
