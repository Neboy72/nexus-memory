/**
 * Capture-Retry-Queue (Astra-R6 P1, 08.09.2026; bounded 0.22.103, CWE-400)
 *
 * Wenn Qdrant/Embedder kurz weg ist, darf keine Erinnerung verloren gehen:
 * fehlgeschlagene Captures landen in einer Datei-Queue (~/.openclaw/workspace/data/
 * capture-retry-queue.jsonl) und werden beim nächsten Capture-Versuch mitgeschickt.
 * Fire-and-forget-Flush: kein Timer, keine Extra-Cron — der nächste Capture-Versuch
 * zieht die Warteschlange nach (Drain).
 *
 * Resource bounds (ClawHub 0.22.102, CWE-400):
 *   - MAX_QUEUE entries and MAX_QUEUE_BYTES bytes total, enforced before every
 *     append and on every rewrite. Overflow drops the OLDEST entries (ring
 *     policy); a single capture above MAX_ENTRY_BYTES is rejected, never
 *     truncated.
 *   - QUEUE_TTL_MS retention: older entries are never restored; they are
 *     removed on read/rewrite.
 *   - Streaming async file reads (bounded ring + bounded line size), never a
 *     synchronous read of the whole backlog.
 *   - Drain processes at most MAX_DRAIN_ENTRIES / MAX_DRAIN_BYTES per call,
 *     with DRAIN_TIME_BUDGET_MS and exponential backoff after failures.
 *   - All mutations are serialized by an in-process promise queue plus a
 *     cross-process lock file (`<queue>.lock`); atomic temp-file + rename
 *     writes keep readers from seeing half-written files.
 */
import { createReadStream, type Stats } from "node:fs"
import { appendFile, mkdir, open, rename, stat, unlink, writeFile } from "node:fs/promises"
import { Buffer } from "node:buffer"
import { homedir } from "node:os"
import { dirname, join } from "node:path"
import { log } from "../logger.ts"

const QUEUE_FILE = join(
  homedir(), ".openclaw", "workspace", "data", "capture-retry-queue.jsonl"
)

/**
 * W27: test/CI override — resolved at call time so tests can point
 * the queue at a temp dir via env BEFORE any enqueue/read call.
 */
export function queueFile(): string {
  return process.env.NEXUS_CAPTURE_QUEUE_FILE || QUEUE_FILE
}

/** Hard maximum number of queued captures (newest win, oldest dropped). */
export const MAX_QUEUE = 200
/** Hard maximum total queue file size in bytes (including newlines). */
export const MAX_QUEUE_BYTES = 2 * 1024 * 1024
/** Hard maximum serialized size of one queue entry (JSON bytes, without newline). */
export const MAX_ENTRY_BYTES = 64 * 1024
/** Captures older than this are expired and never restored. */
export const QUEUE_TTL_MS = 7 * 24 * 60 * 60 * 1000
/** Per-drain limits (one capture invocation restores at most this batch). */
export const MAX_DRAIN_ENTRIES = 20
export const MAX_DRAIN_BYTES = 256 * 1024
export const DRAIN_TIME_BUDGET_MS = 1500
/** Exponential backoff after failed drain attempts. */
export const DRAIN_BACKOFF_BASE_MS = 1000
export const DRAIN_BACKOFF_MAX_MS = 5 * 60 * 1000

const LOCK_TIMEOUT_MS = 5000
const LOCK_STALE_MS = 30_000

export interface QueuedCapture {
  id: string
  text: string
  payload: Record<string, unknown>
  /** Epoch ms when the capture entered the queue (added by enqueue/write). */
  queuedAt?: number
}

type StoredCapture = QueuedCapture & { queuedAt: number }

interface QueueSnapshot {
  entries: StoredCapture[]
  existed: boolean
  fileBytes: number
  mtimeMs: number
  bytes: number
  expired: number
  corrupt: number
  oversized: number
  droppedForLimit: number
  needsRewrite: boolean
}

interface BoundedRing<T> {
  items: Array<{ value: T; bytes: number }>
  start: number
  bytes: number
  maxCount: number
  maxBytes: number
}

function newRing<T>(maxCount: number, maxBytes: number): BoundedRing<T> {
  return { items: [], start: 0, bytes: 0, maxCount, maxBytes }
}

/** Push keeping the NEWEST maxCount entries and at most maxBytes. Returns true if anything was dropped. */
function ringPush<T>(ring: BoundedRing<T>, value: T, bytes: number): boolean {
  ring.items.push({ value, bytes })
  ring.bytes += bytes
  let dropped = false
  while (
    ring.items.length - ring.start > ring.maxCount ||
    (ring.bytes > ring.maxBytes && ring.items.length - ring.start > 1)
  ) {
    const removed = ring.items[ring.start++]
    ring.bytes -= removed.bytes
    dropped = true
  }
  if (ring.start > ring.maxCount * 2) {
    ring.items = ring.items.slice(ring.start)
    ring.start = 0
  }
  return dropped
}

function ringValues<T>(ring: BoundedRing<T>): T[] {
  return ring.items.slice(ring.start).map((slot) => slot.value)
}

function entryLineBytes(entry: StoredCapture): number {
  return Buffer.byteLength(JSON.stringify(entry), "utf8") + 1
}

function totalEntryBytes(entries: StoredCapture[]): number {
  let total = 0
  for (const entry of entries) total += entryLineBytes(entry)
  return total
}

function resolveQueuedAt(raw: Record<string, unknown>, fallback: number): number {
  const direct = raw.queuedAt
  if (typeof direct === "number" && Number.isFinite(direct) && direct > 0) return direct
  const payload = raw.payload
  if (payload && typeof payload === "object" && !Array.isArray(payload)) {
    const createdAt = (payload as Record<string, unknown>).created_at
    if (typeof createdAt === "string") {
      const parsed = Date.parse(createdAt)
      if (Number.isFinite(parsed)) return parsed
    }
  }
  // Legacy entry without any timestamp: use the queue file's mtime as the
  // conservative fallback so old files still expire eventually.
  return fallback
}

/**
 * Async line streamer with a hard per-line byte cap. Never allocates more
 * than maxLineBytes for a line and yields to the event loop between chunks.
 * `onLine(null)` means one line exceeded the cap (dropped/oversized).
 */
async function forEachLine(
  file: string,
  maxLineBytes: number,
  onLine: (line: string | null) => void,
): Promise<void> {
  const stream = createReadStream(file, { encoding: "utf8", highWaterMark: 16 * 1024 })
  let carry = ""
  let carryBytes = 0
  let overlong = false
  const emit = (tail: string): void => {
    const tailBytes = Buffer.byteLength(tail, "utf8")
    if (overlong || carryBytes + tailBytes > maxLineBytes) {
      overlong = false
      carry = ""
      carryBytes = 0
      onLine(null)
      return
    }
    carry += tail
    let line = carry
    carry = ""
    carryBytes = 0
    if (line.endsWith("\r")) line = line.slice(0, -1)
    onLine(line)
  }
  try {
    for await (const chunk of stream) {
      const text = typeof chunk === "string" ? chunk : String(chunk)
      let start = 0
      for (let i = 0; i < text.length; i++) {
        if (text.charCodeAt(i) === 10) {
          emit(text.slice(start, i))
          start = i + 1
        }
      }
      if (start < text.length) {
        const tail = text.slice(start)
        const tailBytes = Buffer.byteLength(tail, "utf8")
        if (overlong || carryBytes + tailBytes > maxLineBytes) {
          overlong = true
          carry = ""
          carryBytes = maxLineBytes + 1
        } else {
          carry += tail
          carryBytes += tailBytes
        }
      }
    }
    if (overlong) onLine(null)
    else if (carryBytes > 0) emit("")
  } finally {
    stream.destroy()
  }
}

// ── Serialization: in-process promise queue + cross-process lock file ──────

const inProcessTails = new Map<string, Promise<void>>()
const drainBackoff = new Map<string, { failures: number; nextAttemptAt: number }>()

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function withQueueLock<T>(fn: () => Promise<T>): Promise<T> {
  const file = queueFile()
  const prev = inProcessTails.get(file) ?? Promise.resolve()
  let release!: () => void
  const gate = new Promise<void>((resolve) => { release = resolve })
  const tail = prev.catch(() => {}).then(() => gate)
  inProcessTails.set(file, tail)
  await prev.catch(() => {})
  let unlockFile: (() => Promise<void>) | null = null
  try {
    await mkdir(dirname(file), { recursive: true, mode: 0o700 })
    const lockPath = `${file}.lock`
    const started = Date.now()
    for (;;) {
      try {
        const handle = await open(lockPath, "wx", 0o600)
        try {
          await handle.writeFile(`${process.pid} ${Date.now()}\n`)
        } catch {
          // best effort metadata; the exclusive creation is the lock
        }
        try { await handle.close() } catch {}
        unlockFile = async () => {
          try { await unlink(lockPath) } catch {}
        }
        break
      } catch (err) {
        if ((err as { code?: string })?.code !== "EEXIST") throw err
        try {
          const st = await stat(lockPath)
          if (Date.now() - st.mtimeMs > LOCK_STALE_MS) {
            try { await unlink(lockPath) } catch {}
            continue
          }
        } catch {
          // lock vanished between open and stat: retry immediately
        }
        if (Date.now() - started > LOCK_TIMEOUT_MS) {
          throw new Error("capture-retry: queue lock timeout")
        }
        await sleep(10 + Math.floor(Math.random() * 15))
      }
    }
    return await fn()
  } finally {
    if (unlockFile) await unlockFile()
    release()
    if (inProcessTails.get(file) === tail) inProcessTails.delete(file)
  }
}

// ── Atomic writes ───────────────────────────────────────────────────────────

async function atomicWriteRawLines(file: string, lines: string[]): Promise<void> {
  await mkdir(dirname(file), { recursive: true, mode: 0o700 })
  let mode = 0o600
  try {
    mode = (await stat(file)).mode & 0o777
  } catch {
    // new file or vanished: queue default 0600
  }
  const tmp = `${file}.${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2)}.tmp`
  const content = lines.join("\n") + (lines.length ? "\n" : "")
  try {
    await writeFile(tmp, content, { encoding: "utf8", mode })
    await rename(tmp, file)
  } catch (err) {
    try { await unlink(tmp) } catch {}
    throw err
  }
}

async function atomicWriteEntries(entries: StoredCapture[]): Promise<void> {
  const lines = entries.map((entry) => JSON.stringify(entry))
  await atomicWriteRawLines(queueFile(), lines)
}

// ── Bounded snapshot / limit enforcement ───────────────────────────────────

async function snapshotQueue(now: number): Promise<QueueSnapshot> {
  const file = queueFile()
  let st: Stats
  try {
    st = await stat(file)
  } catch (err) {
    if ((err as { code?: string })?.code === "ENOENT") {
      return {
        entries: [],
        existed: false,
        fileBytes: 0,
        mtimeMs: now,
        bytes: 0,
        expired: 0,
        corrupt: 0,
        oversized: 0,
        droppedForLimit: 0,
        needsRewrite: false,
      }
    }
    throw err
  }
  const fallbackMtime = Number.isFinite(st.mtimeMs) ? st.mtimeMs : now
  const ring = newRing<StoredCapture>(MAX_QUEUE, MAX_QUEUE_BYTES)
  let expired = 0
  let corrupt = 0
  let oversized = 0
  let droppedForLimit = 0
  await forEachLine(file, MAX_ENTRY_BYTES, (line) => {
    if (line === null) {
      oversized++
      return
    }
    if (line === "") return
    let parsed: unknown
    try {
      parsed = JSON.parse(line)
    } catch {
      corrupt++
      return
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      corrupt++
      return
    }
    const raw = parsed as Record<string, unknown>
    const queuedAt = resolveQueuedAt(raw, fallbackMtime)
    if (now - queuedAt >= QUEUE_TTL_MS) {
      expired++
      return
    }
    const entry: StoredCapture = { ...(parsed as QueuedCapture), queuedAt }
    if (ringPush(ring, entry, entryLineBytes(entry))) droppedForLimit++
  })
  const entries = ringValues(ring)
  const bytes = totalEntryBytes(entries)
  const needsRewrite =
    expired > 0 ||
    corrupt > 0 ||
    oversized > 0 ||
    droppedForLimit > 0 ||
    st.size > MAX_QUEUE_BYTES
  return {
    entries,
    existed: true,
    fileBytes: st.size || 0,
    mtimeMs: fallbackMtime,
    bytes,
    expired,
    corrupt,
    oversized,
    droppedForLimit,
    needsRewrite,
  }
}

interface PreparedEntries {
  entries: StoredCapture[]
  droppedOversized: number
  droppedExpired: number
  droppedByLimit: number
}

function prepareEntries(entries: QueuedCapture[], now: number): PreparedEntries {
  const accepted: StoredCapture[] = []
  let droppedOversized = 0
  let droppedExpired = 0
  for (const raw of entries) {
    if (!raw || typeof raw !== "object") continue
    const queuedAt =
      typeof raw.queuedAt === "number" && Number.isFinite(raw.queuedAt) && raw.queuedAt > 0
        ? raw.queuedAt
        : now
    const entry: StoredCapture = { ...raw, queuedAt }
    let line: string
    try {
      line = JSON.stringify(entry)
    } catch {
      droppedOversized++
      continue
    }
    if (Buffer.byteLength(line, "utf8") > MAX_ENTRY_BYTES) {
      droppedOversized++
      continue
    }
    if (now - queuedAt >= QUEUE_TTL_MS) {
      droppedExpired++
      continue
    }
    accepted.push(entry)
  }
  let droppedByLimit = 0
  while (accepted.length > MAX_QUEUE) {
    accepted.shift()
    droppedByLimit++
  }
  let bytes = totalEntryBytes(accepted)
  while (bytes > MAX_QUEUE_BYTES && accepted.length > 1) {
    const removed = accepted.shift()
    if (!removed) break
    bytes -= entryLineBytes(removed)
    droppedByLimit++
  }
  return { entries: accepted, droppedOversized, droppedExpired, droppedByLimit }
}

interface QueueHealth {
  count: number
  bytes: number
  oldestAgeMs: number
}

function queueHealth(entries: StoredCapture[], now: number): QueueHealth {
  let bytes = 0
  let oldestAgeMs = 0
  for (const entry of entries) {
    bytes += entryLineBytes(entry)
    if (Number.isFinite(entry.queuedAt)) {
      const age = Math.max(0, now - entry.queuedAt)
      if (age > oldestAgeMs) oldestAgeMs = age
    }
  }
  return { count: entries.length, bytes, oldestAgeMs }
}

function logQueueHealth(entries: StoredCapture[], now: number, context: string): void {
  const h = queueHealth(entries, now)
  log.info(
    `capture-retry: queue status (${context}) count=${h.count}/${MAX_QUEUE} bytes=${h.bytes}/${MAX_QUEUE_BYTES} oldestAgeMs=${h.oldestAgeMs}`,
  )
  if (
    h.count >= Math.ceil(MAX_QUEUE * 0.8) ||
    h.bytes >= Math.floor(MAX_QUEUE_BYTES * 0.8) ||
    h.oldestAgeMs >= Math.floor(QUEUE_TTL_MS / 2)
  ) {
    log.warn(
      `capture-retry: queue health (${context}) count=${h.count}/${MAX_QUEUE} bytes=${h.bytes}/${MAX_QUEUE_BYTES} oldestAgeMs=${h.oldestAgeMs}`,
    )
  }
}

// ── Public queue API ───────────────────────────────────────────────────────

/**
 * Enqueue one failed capture. Policy:
 *   - serialized entry > MAX_ENTRY_BYTES → reject (false), never truncate;
 *   - expired/corrupt/oversized legacy lines are cleaned on rewrite;
 *   - count > MAX_QUEUE or bytes > MAX_QUEUE_BYTES → drop the OLDEST entries
 *     until both limits hold, then write/append atomically under the lock.
 * Returns true when the capture is in the queue, false when rejected/failed.
 */
export async function enqueueCapture(entry: QueuedCapture): Promise<boolean> {
  const now = Date.now()
  const normalized: StoredCapture = { ...entry, queuedAt: now }
  let line: string
  try {
    line = JSON.stringify(normalized)
  } catch (err) {
    log.error("capture-retry: enqueue fehlgeschlagen", err)
    return false
  }
  const jsonBytes = Buffer.byteLength(line, "utf8")
  if (jsonBytes > MAX_ENTRY_BYTES) {
    log.warn(
      `capture-retry: capture rejected — entry too large (id=${entry?.id ?? "-"}, bytes=${jsonBytes}, maxBytes=${MAX_ENTRY_BYTES})`,
    )
    return false
  }
  try {
    return await withQueueLock(async () => {
      const at = Date.now()
      const current: StoredCapture = { ...entry, queuedAt: at }
      const currentLine = JSON.stringify(current)
      const currentBytes = Buffer.byteLength(currentLine, "utf8")
      if (currentBytes > MAX_ENTRY_BYTES) {
        log.warn(
          `capture-retry: capture rejected — entry too large (id=${entry?.id ?? "-"}, bytes=${currentBytes}, maxBytes=${MAX_ENTRY_BYTES})`,
        )
        return false
      }
      const currentLineBytes = currentBytes + 1
      const snap = await snapshotQueue(at)
      const canAppend =
        !snap.needsRewrite &&
        snap.entries.length + 1 <= MAX_QUEUE &&
        snap.fileBytes + currentLineBytes <= MAX_QUEUE_BYTES
      if (canAppend) {
        const file = queueFile()
        await mkdir(dirname(file), { recursive: true, mode: 0o700 })
        await appendFile(file, currentLine + "\n", { encoding: "utf8", mode: 0o600 })
        const nextEntries = [...snap.entries, current]
        log.warn(`capture-retry: queued (id=${entry.id})`)
        logQueueHealth(nextEntries, at, "enqueue")
        return true
      }
      const next = [...snap.entries, current]
      let total = totalEntryBytes(next)
      let dropped = 0
      while ((next.length > MAX_QUEUE || total > MAX_QUEUE_BYTES) && next.length > 1) {
        const removed = next.shift()
        if (!removed) break
        total -= entryLineBytes(removed)
        dropped++
      }
      if (next.length === 0 || next[next.length - 1] !== current) {
        log.warn(
          `capture-retry: new capture rejected — queue byte limit reached (id=${entry.id}, bytes=${currentLineBytes}, maxBytes=${MAX_QUEUE_BYTES})`,
        )
        return false
      }
      await atomicWriteEntries(next)
      if (dropped > 0) {
        log.warn(
          `capture-retry: queue limit enforced — dropped ${dropped} oldest entries (count=${next.length}/${MAX_QUEUE}, bytes=${total}/${MAX_QUEUE_BYTES})`,
        )
      }
      if (snap.expired > 0) {
        log.warn(`capture-retry: ${snap.expired} expired entries removed (ttlMs=${QUEUE_TTL_MS})`)
      }
      if (snap.oversized > 0) {
        log.warn(`capture-retry: ${snap.oversized} oversized queue lines removed (maxBytes=${MAX_ENTRY_BYTES})`)
      }
      log.warn(`capture-retry: queued (id=${entry.id})`)
      logQueueHealth(next, at, "enqueue")
      return true
    })
  } catch (err) {
    log.error("capture-retry: enqueue fehlgeschlagen", err)
    return false
  }
}

/** Read valid, unexpired queue entries (newest MAX_QUEUE / MAX_QUEUE_BYTES). */
export async function readQueue(): Promise<QueuedCapture[]> {
  try {
    const snapshot = await snapshotQueue(Date.now())
    return snapshot.entries
  } catch (err) {
    log.warn("capture-retry: Queue nicht lesbar", err)
    return []
  }
}

/**
 * Trim the queue to its exact limits (MAX_QUEUE entries and MAX_QUEUE_BYTES
 * bytes, expired/corrupt/oversized lines removed). Keeps the newest entries.
 */
export async function trimQueue(): Promise<void> {
  try {
    await withQueueLock(async () => {
      const now = Date.now()
      const snap = await snapshotQueue(now)
      if (!snap.needsRewrite) return
      const prepared = prepareEntries(snap.entries, now)
      await atomicWriteEntries(prepared.entries)
      const bytes = totalEntryBytes(prepared.entries)
      log.warn(
        `capture-retry: Queue gekürzt auf ${prepared.entries.length} Einträge / ${bytes} Bytes (expired=${snap.expired + prepared.droppedExpired}, corrupt=${snap.corrupt}, oversized=${snap.oversized + prepared.droppedOversized}, limitDropped=${snap.droppedForLimit + prepared.droppedByLimit})`,
      )
      logQueueHealth(prepared.entries, now, "trim")
    })
  } catch (err) {
    log.error("capture-retry: trim fehlgeschlagen", err)
  }
}

/** Replace the whole queue (limits + retention enforced). */
export async function writeQueue(entries: QueuedCapture[]): Promise<void> {
  await withQueueLock(async () => {
    const now = Date.now()
    const prepared = prepareEntries(entries, now)
    await atomicWriteEntries(prepared.entries)
    if (prepared.droppedOversized > 0) {
      log.warn(`capture-retry: ${prepared.droppedOversized} entry/entries above maxEntryBytes dropped`)
    }
    if (prepared.droppedExpired > 0) {
      log.warn(`capture-retry: ${prepared.droppedExpired} expired entries dropped`)
    }
    if (prepared.droppedByLimit > 0) {
      log.warn(
        `capture-retry: ${prepared.droppedByLimit} oldest entries dropped to enforce limits (count=${prepared.entries.length}/${MAX_QUEUE}, bytes=${totalEntryBytes(prepared.entries)}/${MAX_QUEUE_BYTES})`,
      )
    }
    logQueueHealth(prepared.entries, now, "writeQueue")
  })
}

export async function queueSize(): Promise<number> {
  try {
    const snapshot = await snapshotQueue(Date.now())
    return snapshot.entries.length
  } catch {
    return 0
  }
}

/**
 * Does one queued entry belong to the memory that was just deleted?
 *
 * ID first: `enqueueCapture` always writes the memory id, so an id match is
 * proof. The TEXT fallback exists only for entries that carry no id of their
 * own (older/hand-written lines) — an entry with a DIFFERENT id belongs to
 * another memory even when the text repeats, so it is left alone.
 */
function matchesDeleted(entry: unknown, id: string, text: string): boolean {
  if (!entry || typeof entry !== "object") return false
  const e = entry as Record<string, unknown>
  const entryId = typeof e.id === "string" ? e.id.trim() : ""
  if (entryId !== "") return entryId === id
  if (text === "") return false
  const payload =
    e.payload && typeof e.payload === "object"
      ? (e.payload as Record<string, unknown>)
      : {}
  return e.text === text || payload.text === text
}

/**
 * Remove the queued captures of a DELETED memory (ClawHub audit 1.22.0).
 *
 * Streaming, bounded and serialized under the queue lock: concurrent
 * enqueues/drains cannot append between read and rename. Corrupt lines are
 * carried over verbatim (bounded to the queue cap); an unreadable queue is a
 * warning and returns 0 (the Qdrant delete still counts as successful).
 */
export async function removeQueuedCaptures(memoryId: string, text?: string): Promise<number> {
  const id = typeof memoryId === "string" ? memoryId.trim() : ""
  const body = typeof text === "string" ? text : ""
  if (id === "" && body === "") return 0
  try {
    return await withQueueLock(async () => {
      const file = queueFile()
      let removed = 0
      const ring = newRing<string>(MAX_QUEUE, MAX_QUEUE_BYTES)
      try {
        await forEachLine(file, MAX_ENTRY_BYTES, (line) => {
          if (line === null) {
            log.warn(`capture-retry: überlange Queue-Zeile übersprungen (maxBytes=${MAX_ENTRY_BYTES})`)
            return
          }
          if (line === "") return
          let entry: unknown
          try {
            entry = JSON.parse(line)
          } catch {
            ringPush(ring, line, Buffer.byteLength(line, "utf8") + 1)
            return
          }
          if (matchesDeleted(entry, id, body)) {
            removed++
            return
          }
          ringPush(ring, line, Buffer.byteLength(line, "utf8") + 1)
        })
      } catch (err) {
        if ((err as { code?: string })?.code === "ENOENT") return 0
        log.warn(
          "capture-retry: Queue nicht lesbar — Eintrag bleibt stehen (Loeschen im Store bleibt erfolgreich)",
          err,
        )
        return 0
      }
      if (removed === 0) return 0
      const kept = ringValues(ring)
      try {
        await atomicWriteRawLines(file, kept)
      } catch (err) {
        log.warn(
          "capture-retry: Queue konnte nach dem Loeschen nicht neu geschrieben werden — Eintrag bleibt stehen",
          err,
        )
        return 0
      }
      log.info(
        `capture-retry: ${removed} Eintrag/Eintraege der geloeschten Erinnerung entfernt (id=${id || "-"})`,
      )
      return removed
    })
  } catch (err) {
    log.warn(
      "capture-retry: Queue konnte nach dem Loeschen nicht neu geschrieben werden — Eintrag bleibt stehen",
      err,
    )
    return 0
  }
}

function registerDrainFailure(file: string, now: number): { failures: number; nextAttemptAt: number } {
  const failures = (drainBackoff.get(file)?.failures ?? 0) + 1
  const exponent = Math.min(failures - 1, 20)
  const delay = Math.min(DRAIN_BACKOFF_BASE_MS * Math.pow(2, exponent), DRAIN_BACKOFF_MAX_MS)
  const state = { failures, nextAttemptAt: now + delay }
  drainBackoff.set(file, state)
  return state
}

function registerDrainSuccess(file: string): void {
  drainBackoff.delete(file)
}

/** Test seam: clear in-memory drain backoff counters (does not touch the queue file). */
export function resetQueueRuntimeState(): void {
  drainBackoff.clear()
}

export type DrainOptions = {
  /** Injectable clock for deterministic time-budget/backoff tests. */
  now?: () => number
}

/**
 * Restore queued captures, bounded per call.
 *
 * - at most MAX_DRAIN_ENTRIES / MAX_DRAIN_BYTES entries are attempted per call;
 * - stops starting new entries once DRAIN_TIME_BUDGET_MS is exceeded;
 * - transient failures keep the entry and trigger exponential backoff
 *   (BASE_MS * 2^(failures-1), capped at MAX_MS); calls inside the backoff
 *   window return 0 without reading/embedding;
 * - enqueues that happen while the slow embed/upsert loop runs are preserved:
 *   the rewrite re-reads under the queue lock and removes only restored/dropped
 *   ids, then enforces count/byte/retention limits.
 * Returns the number of restored captures.
 */
export async function drainQueue(
  upsert: (id: string, vector: number[], payload: Record<string, unknown>) => Promise<void>,
  embed: (text: string) => Promise<number[]>,
  isPermanentRejection?: (err: unknown) => boolean,
  options: DrainOptions = {},
): Promise<number> {
  const clock = options.now ?? Date.now
  const file = queueFile()
  const startedAt = clock()
  const backoff = drainBackoff.get(file)
  if (backoff && startedAt < backoff.nextAttemptAt) {
    log.debug(
      `capture-retry: drain skipped (backoff remainingMs=${backoff.nextAttemptAt - startedAt})`,
    )
    return 0
  }

  let entries: StoredCapture[]
  try {
    entries = await withQueueLock(async () => {
      const now = clock()
      const snap = await snapshotQueue(now)
      if (snap.needsRewrite) {
        const prepared = prepareEntries(snap.entries, now)
        await atomicWriteEntries(prepared.entries)
        if (snap.expired + prepared.droppedExpired > 0) {
          log.warn(
            `capture-retry: ${snap.expired + prepared.droppedExpired} expired entries removed before drain (ttlMs=${QUEUE_TTL_MS})`,
          )
        }
        if (snap.droppedForLimit + prepared.droppedByLimit > 0) {
          log.warn(
            `capture-retry: queue trimmed before drain (expired=${snap.expired + prepared.droppedExpired}, corrupt=${snap.corrupt}, oversized=${snap.oversized + prepared.droppedOversized}, limitDropped=${snap.droppedForLimit + prepared.droppedByLimit}, count=${prepared.entries.length}/${MAX_QUEUE}, bytes=${totalEntryBytes(prepared.entries)}/${MAX_QUEUE_BYTES})`,
          )
        }
        return prepared.entries
      }
      return snap.entries
    })
  } catch (err) {
    log.warn("capture-retry: Queue nicht lesbar für drain", err)
    return 0
  }

  if (entries.length === 0) {
    registerDrainSuccess(file)
    return 0
  }

  // Batch selection: bounded count AND bytes (first entry always fits since
  // MAX_ENTRY_BYTES < MAX_DRAIN_BYTES).
  const batch: StoredCapture[] = []
  let batchBytes = 0
  for (const entry of entries) {
    if (batch.length >= MAX_DRAIN_ENTRIES) break
    const bytes = entryLineBytes(entry)
    if (batch.length > 0 && batchBytes + bytes > MAX_DRAIN_BYTES) break
    batch.push(entry)
    batchBytes += bytes
  }

  const restoredIds = new Set<string>()
  // Permanently rejected entries (write gate 4xx) leave the queue instead of
  // being retried forever; they do not count as restored.
  const droppedIds = new Set<string>()
  let transientFailures = 0
  let attempted = 0
  for (const entry of batch) {
    if (clock() - startedAt >= DRAIN_TIME_BUDGET_MS) {
      log.warn(
        `capture-retry: drain time budget reached (processed=${attempted}, remaining=${entries.length - attempted}, budgetMs=${DRAIN_TIME_BUDGET_MS})`,
      )
      break
    }
    attempted++
    try {
      const legacyPublicSession =
        entry.payload?.category === "session" &&
        entry.payload?.source === "openclaw" &&
        entry.payload?.access_level === "public"
      const vector = await embed(entry.text)
      await upsert(entry.id, vector, entry.payload)
      restoredIds.add(entry.id)
      log.info(`capture-retry: restored (id=${entry.id})`)
      if (legacyPublicSession) {
        // 0.22.105: old captures from before the direct-owner gate could be
        // queued as public session entries. Do NOT delete them silently; warn
        // so the operator can review the legacy public session data.
        log.warn(
          `capture-retry: restored legacy public openclaw session entry (id=${entry.id}) — not deleted; review legacy public captures`,
        )
      }
    } catch (err) {
      if (isPermanentRejection?.(err)) {
        droppedIds.add(entry.id)
        log.warn(`capture-retry: abgewiesen, nicht erneut versucht (id=${entry.id})`, err)
        continue
      }
      transientFailures++
      // Storage still down: entry stays in the queue.
    }
  }

  const restored = restoredIds.size
  let backoffState: { failures: number; nextAttemptAt: number } | null = null
  try {
    await withQueueLock(async () => {
      const now = clock()
      const fresh = await snapshotQueue(now)
      const processed = restoredIds.size > 0 || droppedIds.size > 0
      const remaining = fresh.entries.filter(
        (entry) => !restoredIds.has(entry.id) && !droppedIds.has(entry.id),
      )
      const prepared = prepareEntries(remaining, now)
      if (processed || fresh.needsRewrite || prepared.entries.length !== fresh.entries.length) {
        await atomicWriteEntries(prepared.entries)
      }
      const finalEntries = prepared.entries
      logQueueHealth(finalEntries, now, transientFailures > 0 ? "drain-failed" : "drain")
      log.info(
        `capture-retry: drain batch done (restored=${restoredIds.size}, dropped=${droppedIds.size}, failures=${transientFailures}, remaining=${finalEntries.length}, oldestAgeMs=${queueHealth(finalEntries, now).oldestAgeMs})`,
      )
      if (transientFailures > 0) {
        backoffState = registerDrainFailure(file, now)
      } else {
        registerDrainSuccess(file)
      }
    })
  } catch (err) {
    log.warn("capture-retry: drain konnte Queue nicht zurückschreiben", err)
    if (transientFailures > 0) {
      backoffState = registerDrainFailure(file, clock())
    } else {
      registerDrainSuccess(file)
    }
  }
  if (transientFailures > 0) {
    const state = backoffState ?? drainBackoff.get(file)
    log.warn(
      `capture-retry: drain incomplete — failures=${state?.failures ?? transientFailures}, nextRetryInMs=${state ? Math.max(0, state.nextAttemptAt - clock()) : 0}`,
    )
  }
  return restored
}
