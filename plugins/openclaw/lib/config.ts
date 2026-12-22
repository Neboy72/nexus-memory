import { localEmbeddingProvider, providerApiKeyFromEnv, type EmbeddingProvider } from "./embedding-env.ts"
import { normalizeRoomKey } from "./room-state.ts"
import { normalizeOwnerMap, warnLegacyOwnerConfigOnce } from "./owner.ts"
import { validateConfigScope } from "./scope-auto.ts"
import { log } from "../logger.ts"

export type AccessLevel = "public" | "trusted" | "private"

export type EmbeddingConfig = {
  provider: EmbeddingProvider | undefined
  model: string | undefined
  apiKey: string | undefined
  baseUrl: string | undefined
  dimensions: number | undefined
}

export type PlanGateConfig = {
  /** Level-3 switch (plan coercion + lock mechanics). Default false.
   *  Level 1 (destructive-command guardrails) is NEVER affected by this. */
  enabled: boolean
  /** Optional override. Default: <os tmpdir>/nexus-plan-gate.lock — portable,
   *  per-user on every platform (no developer-home literal). */
  lockPath?: string
  /** Lock validity in seconds. Default 300 (5 minutes). */
  maxAgeSeconds: number
}

/**
 * The local Nexus service that owns the shared write gate.
 *
 * Both values are required: the address is where `POST /write` lives, the
 * key is the per-installation secret (same header as /embed and /mcp). There
 * is deliberately no default — a missing block makes every write fail loudly
 * instead of silently writing unvalidated points to Qdrant.
 */
export type WriteGateConfig = {
  url: string
  key: string
}

export type CronFormGateConfig = {
  /** Master switch. Default false: an unconfigured deployment must never block. */
  enabled: boolean
  /** Exact allowed first-line titles. enabled + empty list => gate stays OFF. */
  titles: string[]
  maxLines: number
  maxChars: number
}

export type NexusConfig = {
  qdrantUrl: string
  collection: string
  embedding: EmbeddingConfig
  autoRecall: boolean
  autoCapture: boolean
  /** Report sanitized failed-tool metadata to an explicitly configured
   *  Nexus service (/events) so the nightly learner sees recurring error
   *  classes. Default false (opt-in, 0.22.106); raw error output, secrets
   *  and session identifiers are never sent. */
  reportIncidents: boolean
  thoughtFilter: boolean
  maxRecallResults: number
  /** Kategorien, die die Auto-Recall-Auswahl DRAUSSEN laesst (20.11.2026).
   *  Vorgabe: session, entity. Leer = kein Filter. */
  recallExcludeCategories: string[]
  /** Mindestpunktzahl der Auto-Recall-Auswahl (Kosinus, 0..1).
   *  Vorgabe 0 = aus: unter 0.45 filtert sie nichts, darueber kostet sie Treffer. */
  recallMinScore: number
  /** Zeichenbudget des eingespeisten Memory-Blocks. Vorgabe 800. */
  recallBudgetChars: number
  /** OCR-6 (maintainability low, L655): minimum similarity score the forget
   *  tool requires before deleting a query match (deployment-tunable).
   *  Default 0.8. */
  forgetMinScore: number
  accessLevel: AccessLevel
  /** Der VERBUND dieses Agenten (Sichtbarkeitsregel 15.11.2026): jeder
   *  Leseweg liefert nur `scope: "default"`, `scope: <dieser Wert>` und
   *  Punkte ohne `scope`-Feld. Leer = Vorgabe `openclaw` (nicht "kein
   *  Filter"). Zusaetzlich steuert der Wert die Bereichs-Drossel der
   *  Auto-Recall-Vorauswahl (scope_auto). */
  scope: string
  /** Shared write gate (Nexus service). Required for every write: without it
   *  the plugin refuses to write rather than bypass the checks. */
  writeGate: WriteGateConfig | undefined
  /** Cron-Form-Gate (Astra-R6): unattended (cron/heartbeat) sends must match one
   *  exact title. Ships neutral (enabled: false) — deployments opt in. */
  cronFormGate: CronFormGateConfig
  /** Plan-Gate level 3 (the plan lock). Default off; the level-1 guardrails
   *  stay active regardless of this switch. */
  planGate: PlanGateConfig
  /** Owner identities (since 0.22.101, ClawHub finding 2): an explicit
   *  provider→id map, e.g. {"telegram":"123","discord":"456"} (same shape as
   *  owner.json v2). Only the id of the CURRENT authenticated platform is used
   *  — never a union across platforms. The legacy flat array is ignored with
   *  one migration warning (fail-closed).
   *
   *  This map and an already existing `<stateDir>/nexus/owner.json` are the
   *  ONLY sources of an owner. The plugin never claims an owner itself. With
   *  neither, the owner is unknown and reads stay "public". */
  ownerUserIds: Record<string, string>
  /** Rooms explicitly released for PRIVATE delivery (provider-qualified since
   *  0.22.101), e.g. "telegram:chat:-100123" or
   *  "telegram:session:agent:main:main". Legacy unqualified entries match
   *  nothing (fail-closed). A group turn still needs a fresh owner observation
   *  in addition to this release. Default empty: every group turn reads
   *  "public". */
  privateRooms: string[]
  debug: boolean
}

const ALLOWED_KEYS = [
  "qdrantUrl",
  "collection",
  "embedding",
  "autoRecall",
  "autoCapture",
  "reportIncidents",
  "thoughtFilter",
  "maxRecallResults",
  "recallExcludeCategories",
  "recallMinScore",
  "recallBudgetChars",
  "forgetMinScore",
  "accessLevel",
  "scope",
  "writeGate",
  "cronFormGate",
  "planGate",
  "ownerUserIds",
  "privateRooms",
  "debug",
]

const ALLOWED_EMBEDDING_KEYS = [
  "provider",
  "model",
  "apiKey",
  "baseUrl",
  "dimensions",
]

const VALID_ACCESS_LEVELS: AccessLevel[] = ["public", "trusted", "private"]

const VALID_PROVIDERS: EmbeddingProvider[] = ["nexus", "openai", "ollama", "google", "jina"]

const ALLOWED_GATE_KEYS = ["enabled", "titles", "maxLines", "maxChars"]

const ALLOWED_WRITE_GATE_KEYS = ["url", "key"]

/**
 * Parse the write-gate block.
 *
 * Absent/empty means "not configured": writes fail loudly at call time.
 * HALF a block is a configuration error and throws here — a url without a key
 * (or the reverse) must not look usable and then fail opaquely per write.
 */
function parseWriteGate(value: unknown): WriteGateConfig | undefined {
  if (value === undefined || value === null) return undefined
  if (typeof value !== "object" || Array.isArray(value)) {
    throw new Error("nexus-memory writeGate config must be an object")
  }
  const raw = value as Record<string, unknown>
  assertAllowedKeys(raw, ALLOWED_WRITE_GATE_KEYS, "nexus-memory writeGate config")

  const urlRaw = typeof raw.url === "string" ? raw.url.trim() : ""
  const keyRaw = typeof raw.key === "string" ? raw.key.trim() : ""
  if (!urlRaw && !keyRaw) return undefined
  if (!urlRaw || !keyRaw) {
    throw new Error(
      "nexus-memory writeGate config requires both url and key " +
        "(one side missing would let writes look configured but fail)",
    )
  }

  const url = resolveEnvVars(urlRaw, "writeGate.url").replace(/\/+$/, "")
  const key = resolveEnvVars(keyRaw, "writeGate.key")
  if (!/^https?:\/\//i.test(url)) {
    throw new Error(
      `Invalid writeGate.url "${url}". Expected an http:// or https:// URL.`,
    )
  }
  return { url, key }
}

const ALLOWED_PLAN_GATE_KEYS = ["enabled", "lockPath", "maxAgeSeconds"]

/** Default validity of the plan lock (seconds). */
export const DEFAULT_PLAN_MAX_AGE_SECONDS = 300

/**
 * Parse the plan-gate block (level 3: plan coercion + lock mechanics).
 *
 * Neutral default = disabled. A deployment that never used the plan lock must
 * not be forced into writing one after an update. Level 1 (the destructive
 * command guardrails) is a separate, unconditional code path — this switch
 * never touches it.
 */
function parsePlanGate(value: unknown): PlanGateConfig {
  const raw =
    value && typeof value === "object" && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {}
  if (Object.keys(raw).length > 0) {
    assertAllowedKeys(raw, ALLOWED_PLAN_GATE_KEYS, "nexus-memory planGate config")
  }
  const lockPath =
    typeof raw.lockPath === "string" && raw.lockPath.trim()
      ? raw.lockPath.trim()
      : undefined
  return {
    enabled: toBool(raw.enabled, false),
    lockPath,
    maxAgeSeconds: toClampedInt(
      raw.maxAgeSeconds,
      DEFAULT_PLAN_MAX_AGE_SECONDS,
      30,
      3600,
    ),
  }
}

/** Voreinstellung der Auto-Recall-Auswahl (20.11.2026) — wie im Dienst.
 *  Ausschluss statt Erlaubnisliste: Protokolle und Etiketten raus, alles
 *  andere (auch lesson/pattern/procedure/belief) rein. Schwelle aus. */
export const DEFAULT_RECALL_MIN_SCORE = 0
export const DEFAULT_RECALL_EXCLUDE_CATEGORIES = ["session", "entity"]

/**
 * Kategorienliste aus der Konfiguration. Nicht gesetzt -> Vorgabe;
 * ausdruecklich leer -> kein Filter (der Schalter zum Abschalten).
 */
function toCategoryList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [...DEFAULT_RECALL_EXCLUDE_CATEGORIES]
  return raw
    .map((teil) => (typeof teil === "string" ? teil.trim().toLowerCase() : ""))
    .filter((teil) => teil.length > 0)
}

/** Defaults for the cron-form-gate limits (used when not configured). */
export const DEFAULT_GATE_MAX_LINES = 6
export const DEFAULT_GATE_MAX_CHARS = 900

/**
 * Parse the cron-form-gate block.
 *
 * Decision (27.09.2026): neutral default = disabled. `enabled: true` with an
 * EMPTY title list also stays off (the handler logs a warning) — a broken
 * configuration must not silently turn into a block-everything mode that
 * swallows a deployment's cron messages.
 */
function parseCronFormGate(value: unknown): CronFormGateConfig {
  const raw =
    value && typeof value === "object" && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {}
  if (Object.keys(raw).length > 0) {
    assertAllowedKeys(raw, ALLOWED_GATE_KEYS, "nexus-memory cronFormGate config")
  }
  const titles = Array.isArray(raw.titles)
    ? raw.titles
        .filter((t): t is string => typeof t === "string" && t.trim().length > 0)
        .map((t) => t.trim())
    : []
  return {
    enabled: toBool(raw.enabled, false),
    titles,
    maxLines: toClampedInt(raw.maxLines, DEFAULT_GATE_MAX_LINES, 1, 50),
    maxChars: toClampedInt(raw.maxChars, DEFAULT_GATE_MAX_CHARS, 50, 5000),
  }
}

/**
 * Normalize one group/channel id to its comparable form: strings and finite
 * numbers only, trimmed. Everything else — including a JSON `null` entry and a
 * string that trims to "" — yields "". A blank id is a group turn whose id
 * failed to resolve (see the fail-closed gates), never a channel to release.
 */
export function normalizeGroupId(value: unknown): string {
  if (typeof value === "string") return value.trim()
  if (typeof value === "number" && Number.isFinite(value)) return String(value)
  return ""
}

/**
 * Parse `ownerUserIds` — the provider→owner-id map (0.22.101).
 *
 * Only an explicit provider map is accepted; keys are normalized platform
 * slugs, values scalar ids (string/number, trimmed). Blanks, containers and
 * invalid platforms drop out. The legacy flat array is ignored and logs one
 * migration warning per process (fail-closed: no owner, reads stay public).
 * Any other shape yields {} as well.
 */
function parseOwnerUserIds(value: unknown): Record<string, string> {
  if (Array.isArray(value)) {
    warnLegacyOwnerConfigOnce()
    return {}
  }
  return normalizeOwnerMap(value)
}

let warnedLegacyPrivateRooms = false

/**
 * Parse `privateRooms` — the rooms explicitly released for private delivery.
 *
 * Default is the empty list, and that is the whole point of the ClawHub audit
 * MCP07-2 fix: a room nobody named stays "public". Entries are normalized with
 * `normalizeRoomKey` — the same function that builds the room key — so a bare
 * chat id and its `chat:`-prefixed form mean the same room. Blanks, containers
 * and duplicates drop out; a non-array (config typo) yields [] — never a
 * wildcard.
 */
function parsePrivateRooms(value: unknown): string[] {
  const values = Array.isArray(value) ? value : []
  const rooms: string[] = []
  for (const entry of values) {
    // Only scalars: a typo must not become a room.
    const id = normalizeGroupId(entry)
    if (id === "") continue
    const key = normalizeRoomKey(id)
    if (key === "") {
      if (!warnedLegacyPrivateRooms) {
        warnedLegacyPrivateRooms = true
        log.warn(
          'config: privateRooms entry ignored — entries must be provider-qualified (e.g. "telegram:chat:-100123" or "telegram:session:agent:main:main"); unqualified legacy entries no longer grant private reads',
        )
      }
      continue
    }
    if (!rooms.includes(key)) rooms.push(key)
  }
  return rooms
}

function assertAllowedKeys(
  value: Record<string, unknown>,
  allowed: string[],
  label: string,
): void {
  const unknown = Object.keys(value).filter((k) => !allowed.includes(k))
  if (unknown.length > 0) {
    throw new Error(`${label} has unknown keys: ${unknown.join(", ")}`)
  }
}

/**
 * Expand ${ENV_VAR} references. Fail-closed: a missing — or intentionally
 * empty — variable is NOT silently resolved to undefined/"" (an empty API
 * key or a bogus Qdrant URL must break the load, not the first request).
 * `purpose` names the field so the caller can report which one it was.
 */
function resolveEnvVars(value: string, purpose?: string): string {
  return value.replace(/\$\{([^}]+)\}/g, (_, envVar: string) => {
    const envValue = process.env[envVar]
    if (!envValue) {
      throw new Error(
        `env var ${envVar} is not set (required for ${purpose ?? "config value"})`,
      )
    }
    return envValue
  })
}

/**
 * Coerce a config value to boolean.
 *
 * The old `(v as boolean) ?? dflt` cast left string values ("false", "0")
 * truthy. Accepted: real booleans; numbers (0 → false, non-zero → true);
 * and the usual string spellings case-insensitively. Anything else → dflt.
 */
function toBool(v: unknown, dflt: boolean): boolean {
  if (v === true || v === false) return v
  if (typeof v === "number") return Number.isFinite(v) ? v !== 0 : dflt
  if (typeof v === "string") {
    const s = v.trim().toLowerCase()
    if (s === "true" || s === "1" || s === "yes" || s === "on") return true
    if (s === "false" || s === "0" || s === "no" || s === "off" || s === "") return false
  }
  return dflt
}

/**
 * Coerce a config value to an integer clamped to [min, max].
 *
 * Decision: CLAMP (not reject). A non-numeric/NaN value → dflt; a numeric
 * value outside the range is clamped to the nearest bound so an over-large
 * limit still yields a usable, bounded result instead of silently resetting.
 * Fractions are truncated toward zero.
 */
function toClampedInt(v: unknown, dflt: number, min: number, max: number): number {
  const n = typeof v === "number" ? v : Number(v)
  if (!Number.isFinite(n)) return dflt
  return Math.min(max, Math.max(min, Math.trunc(n)))
}

export const DEFAULT_QDRANT_URL = "http://localhost:6333"
export const DEFAULT_COLLECTION = "nexus"

export function parseConfig(raw: unknown): NexusConfig {
  const cfg =
    raw && typeof raw === "object" && !Array.isArray(raw)
      ? (raw as Record<string, unknown>)
      : {}

  if (Object.keys(cfg).length > 0) {
    assertAllowedKeys(cfg, ALLOWED_KEYS, "nexus-memory config")
  }

  // Parse embedding sub-config
  let embedding: EmbeddingConfig = {
    provider: undefined,
    model: undefined,
    apiKey: undefined,
    baseUrl: undefined,
    dimensions: undefined,
  }

  if (cfg.embedding && typeof cfg.embedding === "object" && !Array.isArray(cfg.embedding)) {
    const emb = cfg.embedding as Record<string, unknown>
    assertAllowedKeys(emb, ALLOWED_EMBEDDING_KEYS, "nexus-memory embedding config")

    let provider: EmbeddingProvider | undefined
    if (typeof emb.provider === "string") {
      if (!VALID_PROVIDERS.includes(emb.provider as EmbeddingProvider)) {
        throw new Error(
          `Invalid embedding provider "${emb.provider}". Valid: ${VALID_PROVIDERS.join(", ")}`,
        )
      }
      provider = emb.provider as EmbeddingProvider
    }

    let apiKey: string | undefined
    if (typeof emb.apiKey === "string" && emb.apiKey.length > 0) {
      // Fail-closed: an unresolvable ${VAR} must surface, not become an
      // undefined key that silently disables the embedder.
      apiKey = resolveEnvVars(emb.apiKey, "embedding.apiKey")
    }

    embedding = {
      provider,
      model: typeof emb.model === "string" ? emb.model : undefined,
      apiKey,
      baseUrl: typeof emb.baseUrl === "string" ? emb.baseUrl : undefined,
      dimensions: typeof emb.dimensions === "number" ? emb.dimensions : undefined,
    }
  }

  // If provider not set in config, resolve the local backend. The read itself
  // happens in lib/embedding-env.ts, which imports nothing; this module calls
  // into it and never names an embedding environment variable.
  if (!embedding.provider) {
    embedding.provider = localEmbeddingProvider()
  }

  // No API key in the config: resolve the provider's environment variable here,
  // in the config layer. The embedder receives the value and never reads the
  // environment itself (see lib/embedder.ts).
  if (embedding.provider && !embedding.apiKey) {
    embedding.apiKey = providerApiKeyFromEnv(embedding.provider)
  }

  // Parse access level. Default closed (2026-10-10): README and manifest
  // promise "private", the parser said "public". With autoCapture on, an
  // omitted config could therefore store captured conversations as public
  // memories in the shared store. ClawHub's verifier flagged exactly this
  // mismatch as a privacy concern.
  let accessLevel: AccessLevel = "private"
  if (typeof cfg.accessLevel === "string") {
    if (!VALID_ACCESS_LEVELS.includes(cfg.accessLevel as AccessLevel)) {
      throw new Error(
        `Invalid access level "${cfg.accessLevel}". Valid: ${VALID_ACCESS_LEVELS.join(", ")}`,
      )
    }
    accessLevel = cfg.accessLevel as AccessLevel
  }

  // Parse qdrantUrl with env var resolution. Fail-closed: an unresolvable
  // ${VAR} surfaces with the variable name instead of silently pointing at
  // the default URL (which would query the wrong store).
  let qdrantUrl = DEFAULT_QDRANT_URL
  if (typeof cfg.qdrantUrl === "string" && cfg.qdrantUrl.trim()) {
    qdrantUrl = resolveEnvVars(cfg.qdrantUrl.trim(), "qdrantUrl")
  }
  // Also check NEXUS_QDRANT_URL env var
  if (qdrantUrl === DEFAULT_QDRANT_URL && process.env.NEXUS_QDRANT_URL) {
    qdrantUrl = process.env.NEXUS_QDRANT_URL
  }

  // Parse scope (project/agent area label, unreleased).
  // Fail-open: empty/invalid → "" (no gating, old behavior).
  let scope = validateConfigScope(cfg.scope)
  if (!scope) {
    scope = validateConfigScope(process.env.NEXUS_SCOPE)
  }

  return {
    qdrantUrl,
    collection: typeof cfg.collection === "string" && cfg.collection.trim()
      ? cfg.collection.trim()
      : DEFAULT_COLLECTION,
    embedding,
    autoRecall: toBool(cfg.autoRecall, true),
    autoCapture: toBool(cfg.autoCapture, true),
    reportIncidents: toBool(cfg.reportIncidents, false),
    thoughtFilter: toBool(cfg.thoughtFilter, true),
    maxRecallResults: toClampedInt(cfg.maxRecallResults, 3, 1, 20),
    // Auswahlregel (20.11.2026): Vorgabe wie im Dienst — drei Eintraege aus
    // fact/rule/preference ueber der Kosinus-Schwelle. `autoRecallCategories:
    // []` schaltet den Kategorienfilter ab, `recallMinScore: 0` die Schwelle.
    recallExcludeCategories: toCategoryList(cfg.recallExcludeCategories),
    recallMinScore:
      typeof cfg.recallMinScore === "number" && Number.isFinite(cfg.recallMinScore)
        ? Math.min(1, Math.max(0, cfg.recallMinScore))
        : DEFAULT_RECALL_MIN_SCORE,
    recallBudgetChars: toClampedInt(cfg.recallBudgetChars, 800, 120, 12000),
    // OCR-6 (maintainability low, L655): forget-tool confidence threshold is
    // deployment-tunable — clamped into [0, 1] like the contract below.
    forgetMinScore:
      typeof cfg.forgetMinScore === "number" && Number.isFinite(cfg.forgetMinScore)
        ? Math.min(1, Math.max(0, cfg.forgetMinScore))
        : 0.8,
    accessLevel,
    scope,
    writeGate: parseWriteGate(cfg.writeGate),
    cronFormGate: parseCronFormGate(cfg.cronFormGate),
    planGate: parsePlanGate(cfg.planGate),
    ownerUserIds: parseOwnerUserIds(cfg.ownerUserIds),
    privateRooms: parsePrivateRooms(cfg.privateRooms),
    debug: toBool(cfg.debug, false),
  }
}

export const nexusConfigSchema = {
  jsonSchema: {
    type: "object",
    additionalProperties: false,
    properties: {
      qdrantUrl: { type: "string" },
      collection: { type: "string" },
      embedding: {
        type: "object",
        properties: {
          provider: { type: "string", enum: VALID_PROVIDERS },
          model: { type: "string" },
          apiKey: { type: "string" },
          baseUrl: { type: "string" },
          dimensions: { type: "number" },
        },
      },
      autoRecall: { type: "boolean" },
      autoCapture: { type: "boolean" },
      reportIncidents: { type: "boolean" },
      thoughtFilter: { type: "boolean" },
      maxRecallResults: { type: "number", minimum: 1, maximum: 20 },
      recallExcludeCategories: { type: "array", items: { type: "string" } },
      recallMinScore: { type: "number", minimum: 0, maximum: 1 },
      recallBudgetChars: { type: "number", minimum: 120, maximum: 12000 },
      forgetMinScore: { type: "number", minimum: 0, maximum: 1 },
      accessLevel: { type: "string", enum: VALID_ACCESS_LEVELS },
      scope: { type: "string" },
      writeGate: {
        type: "object",
        additionalProperties: false,
        properties: {
          url: { type: "string" },
          key: { type: "string" },
        },
        required: ["url", "key"],
      },
      cronFormGate: {
        type: "object",
        additionalProperties: false,
        properties: {
          enabled: { type: "boolean" },
          titles: { type: "array", items: { type: "string" } },
          maxLines: { type: "number", minimum: 1, maximum: 50 },
          maxChars: { type: "number", minimum: 50, maximum: 5000 },
        },
      },
      planGate: {
        type: "object",
        additionalProperties: false,
        properties: {
          enabled: { type: "boolean" },
          lockPath: { type: "string" },
          maxAgeSeconds: { type: "number", minimum: 30, maximum: 3600 },
        },
      },
      ownerUserIds: {
        type: "object",
        additionalProperties: { type: ["string", "number"] },
      },
      privateRooms: {
        type: "array",
        items: { type: ["string", "number"] },
      },
      debug: { type: "boolean" },
    },
  },
  parse: parseConfig,
}