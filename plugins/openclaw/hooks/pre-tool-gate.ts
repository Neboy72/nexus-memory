/**
 * Pre-Tool Gate — Vorbereitung vor Aktionen (adaptiert von Hermess nexus-gate.py)
 *
 * Zwei Ebenen, in dieser Reihenfolge:
 *
 * 1. GUARDRAILS — Config/Kill/Delete ohne GO = sofort BLOCK (plus Schutzregeln
 *    an der Ausführungsgrenze).
 * 2. PLAN-ZWANG — System-Kommandos ohne Plan-Lock = BLOCK.
 *
 * Sicherheits-Gate-Antworten sind DETERMINISTISCH (ClawHub 0.22.101, finding 3):
 * blockReason enthält nur die Gate-Regel selbst — keine abgerufenen Memories,
 * keine Anweisung, sie zu befolgen. Der normale Recall läuft weiterhin über
 * `before_prompt_build` (hooks/recall.ts).
 *
 * Read-only Tools (read, web_search, web_fetch, image, pdf, etc.) brauchen keinen Plan.
 *
 * Der Plan-Lock ist eine Datei die der Agent schreiben muss bevor er nicht-triviale
 * Aktionen ausführt. Sie ist 5 Minuten gültig. Das zwingt ihn zu denken bevor er handelt.
 */

import { lstatSync, readFileSync, realpathSync, unlinkSync } from "node:fs"
import { join } from "node:path"
import os from "node:os"
import type { Embedder } from "../lib/embedder.ts"
import type { QdrantClient } from "../lib/qdrant-client.ts"
import type { NexusConfig } from "../lib/config.ts"
import {
  bindToolSession,
  toolCallAccessLevel,
  type TurnIdentity,
} from "../lib/turn-context.ts"
import {
  analyzeShellCommand,
  baseToolName,
  classifyAction,
  evaluateGuardrail,
  guardrailResponse,
  isDirectPathTool,
  isPatchTool,
  matchesFixedProtectedTarget,
  pathMatches,
  trustedCwd,
} from "../tools/guardrail_check.ts"
import { normalizeId, normalizePlatform } from "../lib/room-state.ts"
import { log } from "../logger.ts"

// ── Configuration ────────────────────────────────────────────────

/** Generic default lock location: portable, per-user, exists on every platform
 *  (a developer-home literal in a universal repo locked out every other user). */
export const DEFAULT_PLAN_LOCK_PATH = join(os.tmpdir(), "nexus-plan-gate.lock")
const DEFAULT_PLAN_MAX_AGE_MS = 5 * 60 * 1000 // 5 minutes

export function resolvePlanLockPath(planGate?: { lockPath?: string }): string {
  const p = planGate?.lockPath
  return typeof p === "string" && p.trim() ? p.trim() : DEFAULT_PLAN_LOCK_PATH
}
export function resolvePlanMaxAgeMs(planGate?: { maxAgeSeconds?: number }): number {
  const s = planGate?.maxAgeSeconds
  return typeof s === "number" && Number.isFinite(s) && s > 0
    ? s * 1000
    : DEFAULT_PLAN_MAX_AGE_MS
}

// Terminal-Kommandos die Plan-Zwang erfordern (destruktive Eingriffe only)
// 27.08.2026: verengt nach a maintainer request — Routine-Installs (brew/pip/npm/npx)
// und nicht-destruktive git-ops (checkout/stash) sind jetzt plan-frei.
const PLAN_REQUIRED_COMMANDS = new Set([
  "launchctl load", "launchctl unload", "launchctl bootstrap", "launchctl kickstart",
  "kill", "pkill", "killall",
  "shutdown", "reboot",
  "rm -rf", "rm -r",
  "git push", "git reset --hard",
  "defaults write",
  "openclaw gateway restart", "openclaw gateway stop",
  "openclaw update", "openclaw plugins install",
])

// Tools die immer Plan-frei sind (read-only / low-risk)
const ALWAYS_ALLOW_TOOLS = new Set([
  "read", "web_search", "web_fetch", "image", "pdf",
  "tavily_search", "tavily_extract", "session_status",
  "sessions_list", "sessions_history", "subagents",
  "nexus_search", "nexus_recall", "nexus-memory__recall",
  "nexus-memory__health", "nexus-memory__check_update",
  "nexus-memory__cost_routing_stats", "nexus-memory__cost_routing_explain",
  "nexus-memory__list_subscriptions", "nexus-memory__find_entities",
  "nexus-memory__get_related", "nexus-memory__get_subgraph",
  "nexus-memory__graph_traverse",
  "agents_list", "nodes",
  "message", // sending messages is Yellow Zone, handled by GO discipline
])

// Critical paths that should never be rm -rf'd
// (tilde entries are expanded below; absolute entries are portable via os.homedir())
const PROTECTED_PATHS = [
  "~/.openclaw",
  "~/.hermes",
  "~/nexus-memory",
]
// W25 Nr-491-adjacent: developer-home absolute paths are not portable —
// resolve from the runtime user's home instead of hardcoding one machine.
for (const p of ["~/.openclaw", "~/.hermes", "~/nexus-memory"]) {
  PROTECTED_PATHS.push(p.replace("~", os.homedir()))
}

// ── Helpers ──────────────────────────────────────────────────────

/**
 * W29-3: `rm` with recursive+force flags, tolerant of flag order and the long
 * forms. The old `command.includes("rm") && command.includes("-rf")` check
 * missed `rm -fr`, `rm -Rf`, `rm --recursive --force`.
 */
function looksLikeRecursiveRm(command: string): boolean {
  return /(?:^|[\s;&(])rm\s+(?:-{1,2}[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|--recursive(?:\s+(?:-{1,2}force)?)?|--force\s+--recursive)\b/i.test(
    command,
  )
}

/**
 * W29-3: resolve `$HOME` / `${HOME}` / `~/` literals for the path COMPARISON
 * only (never for execution). `isProtectedPath` is a substring check, so an
 * unexpanded `$HOME/.openclaw` never matched the concrete home-anchored
 * entries in PROTECTED_PATHS.
 */
function expandHomeLiterals(command: string): string {
  const home = os.homedir()
  return command
    .replace(/\$\{?HOME\}?/gi, home)
    .replace(/(^|[\s;&(=])~(?=\/|$)/g, (_m, prefix: string) => `${prefix}${home}`)
}

/**
 * W29-4: commands do not only arrive in `params.command`. Exec-style tools
 * also pass `input`/`script`/`patch`/`cmd`; concatenate every present string
 * field (fixed order, join " ") so needsPlan and checkGuardrails see the same
 * text.
 */
function firstCommand(params: Record<string, unknown>): string {
  const parts: string[] = []
  for (const field of ["command", "input", "script", "patch", "cmd"]) {
    const val = params[field]
    if (typeof val === "string" && val) parts.push(val)
  }
  return parts.join(" ")
}

function hasValidPlan(lockPath: string, maxAgeMs: number): boolean {
  try {
    // Fix 27.08.2026: direkter node:fs-Import statt Deno/require-Shim.
    // Der alte Shim ((globalThis as any).Deno?.statSync ?? (globalThis as any).require?.("fs")?.statSync)
    // resolvierte im OpenClaw-Gateway (Node, ESM) zu undefined —
    // hasValidPlan() war dadurch IMMER false, der Plan-Lock wurde nie erkannt.
    //
    // W29-5: the old check was mtime-only, so an empty/touched file passed and
    // a symlink swap between stat and unlink was possible. Hardened:
    //  - lstatSync: a symlink (or non-regular file) is invalid — never follow
    //    it, just drop the link and reject;
    //  - the lock is a CONTRACT (written by the agent via write_file): its
    //    content MUST start with `plan:`;
    //  - unlink only after the realpath comparison shows the file we read is
    //    still the one at the path (no TOCTOU delete of a swapped file).
    const lst = lstatSync(lockPath) // wirft, wenn Datei fehlt
    if (lst.isSymbolicLink() || !lst.isFile()) {
      try {
        unlinkSync(lockPath)
      } catch {}
      return false
    }

    const realPathBefore = realpathSync(lockPath)
    const content = readFileSync(lockPath, "utf8")
    const realPathAfter = realpathSync(lockPath)
    if (realPathBefore !== realPathAfter) {
      // TOCTOU: the file we read is not the one currently at the path.
      return false
    }

    if (!content.startsWith("plan:")) {
      try {
        unlinkSync(realPathAfter)
      } catch {}
      return false
    }

    const age = Date.now() - lst.mtimeMs
    if (age > maxAgeMs) {
      // Plan expired — clean up
      try {
        unlinkSync(realPathAfter)
      } catch {}
      return false
    }
    return true
  } catch {
    return false
  }
}

function needsPlan(toolName: string, params: Record<string, unknown>): boolean {
  // Read-only tools: always free
  if (ALWAYS_ALLOW_TOOLS.has(toolName)) return false

  // Terminal/exec commands: check for system-level commands
  // W29-4: concatenate all command-carrying fields (command/input/script/...).
  const command = firstCommand(params).toLowerCase()
  for (const trigger of PLAN_REQUIRED_COMMANDS) {
    if (command.includes(trigger)) return true
  }

  // W29-3: PLAN_REQUIRED_COMMANDS matches literally ("rm -r"), so the
  // flag-order variants (`rm -fr`, `rm --recursive --force`) slipped through.
  if (looksLikeRecursiveRm(command)) return true

  // Write/edit to config files
  const path = String(params.path ?? "")
  if (path && (path.includes("openclaw.json") || path.includes("config.yaml"))) {
    return true
  }

  // Gateway config changes
  const action = String(params.action ?? "")
  if (toolName === "gateway" && ["config.patch", "config.apply", "restart"].includes(action)) {
    return true
  }

  return false
}

function isProtectedPath(path: string): boolean {
  // PROTECTED_PATHS mixes tilde and absolute forms — compare lowercased on
  // both sides so the match does not depend on the caller's case.
  const p = path.toLowerCase()
  return PROTECTED_PATHS.some(pp => p.includes(pp.toLowerCase()))
}

/**
 * 0.22.104: resolved shell targets are compared with the same parent/child/
 * wildcard semantics as the rule check (and case-insensitively like the
 * fixed legacy PROTECTED_PATHS check).
 */
function targetHitsFixedProtected(target: string): boolean {
  if (isProtectedPath(target) || matchesFixedProtectedTarget(target)) return true
  const lowerTarget = target.toLowerCase()
  return PROTECTED_PATHS.some((pp) =>
    pathMatches(lowerTarget, expandHomeLiterals(pp).toLowerCase()),
  )
}

// ── Guardrail Checks ─────────────────────────────────────────────

interface GuardrailResult {
  block: boolean
  reason?: string
}

function checkGuardrails(toolName: string, params: Record<string, unknown>): GuardrailResult {
  // Block rm -rf on protected paths
  if (toolName === "exec") {
    // Normalize case: the keyword checks below are lowercase, so `RM -RF /x`
    // or `KILL ollama` must be lowercased here too — otherwise uppercase
    // commands bypass the guardrail entirely.
    // W29-4: read all command-carrying fields, not only params.command.
    const rawCommand = firstCommand(params)
    const command = rawCommand.toLowerCase()
    if (looksLikeRecursiveRm(command)) {
      // W29-3: expand $HOME/${HOME}/~/ literals for the path COMPARISON so
      // `rm -rf $HOME/.openclaw` resolves to the real protected path. The raw
      // `command` stays as the cheap literal fast-path (isProtectedPath is a
      // substring check on the concrete PROTECTED_PATHS entries).
      const expanded = expandHomeLiterals(command)
      if (isProtectedPath(command) || isProtectedPath(expanded)) {
        return {
          block: true,
          reason: "BLOCKED: rm -rf auf einen geschützten Pfad ist verboten. Nie kritische Pfade löschen.",
        }
      }
    }

    // Block kill/pkill on ollama.
    // Wortgrenzen statt Substring: 'skill'/'grill'/'killfile' und Pfade wie
    // ~/ollama-notes dürfen NICHT als kill-auf-ollama fehlklassifiziert werden
    // (case-insensitive wie oben — command ist bereits lowercased).
    if (/\b(?:kill|pkill|killall)\b/i.test(command) && /\bollama\b/i.test(command)) {
      return {
        block: true,
        reason: "BLOCKED: Ollama killen = alle Agenten tot. Erst Nexus Memory lesen, Config-Chain prüfen, the maintainer's GO holen.",
      }
    }

    // 0.22.104 (ClawHub: "Shell Expansion Bypasses Protected-Path Deletion
    // Guardrails"): a literal text comparison misses variables, assignments,
    // `cd`, substitutions, quoting concatenation, globs and wrappers. Use the
    // same shell target analysis as evaluateGuardrail and fail closed on
    // unresolved/missing targets or a resolved fixed protected path.
    const action = classifyAction(rawCommand)
    if (action) {
      const base = trustedCwd(params.cwd)
      const analysis = analyzeShellCommand(rawCommand, base)
      if (analysis.targets.some(targetHitsFixedProtected)) {
        return {
          block: true,
          reason: looksLikeRecursiveRm(command)
            ? "BLOCKED: rm -rf auf einen geschützten Pfad ist verboten. Nie kritische Pfade löschen."
            : "BLOCKED: destruktive Aktion auf einen geschützten Pfad ist verboten. Nie kritische Pfade löschen.",
        }
      }
      if (analysis.unresolved || analysis.targets.length === 0) {
        return {
          block: true,
          reason:
            "BLOCKED: destruktive Aktion mit unaufgelöstem oder fehlendem Shell-Ziel ist verboten (fail-closed).",
        }
      }
    }
  }

  // Block write/edit on openclaw.json without plan
  const baseTool = baseToolName(toolName)
  if (baseTool === "write" || baseTool === "edit" || baseTool === "apply_patch") {
    const path = String(params.path ?? params.file_path ?? "")
    if (path.includes("openclaw.json")) {
      // We don't block outright — plan-zwang handles this
      // But we do block full overwrites (write) vs patches (edit/apply_patch)
      if (baseTool === "write") {
        return {
          block: true,
          reason: "BLOCKED: openclaw.json darf nicht mit write() überschrieben werden. edit() oder gateway config.patch nutzen.",
        }
      }
    }
  }

  // Block gateway config.apply (full replace is dangerous)
  if (toolName === "gateway" && String(params.action ?? "") === "config.apply") {
    return {
      block: true,
      reason: "BLOCKED: config.apply (full replace) ist gefährlich. config.patch (merge) nutzen.",
    }
  }

  return { block: false }
}

// ── Main Hook Handler ────────────────────────────────────────────

/**
 * Requester identity from the verified OpenClaw PluginHookToolContext fields:
 * `ctx.requester.channel/accountId/senderId`, platform fallback `ctx.channelId`.
 * Anything missing stays empty and fails closed in `toolCallAccessLevel`.
 */
function toolIdentityOf(ctx: Record<string, unknown> | undefined): TurnIdentity {
  const rawRequester = ctx?.requester
  const requester =
    rawRequester !== null && typeof rawRequester === "object" && !Array.isArray(rawRequester)
      ? (rawRequester as Record<string, unknown>)
      : {}
  const channel = requester.channel || ctx?.channelId
  return {
    channelId: normalizePlatform(channel),
    accountId: normalizeId(requester.accountId),
    senderId: normalizeId(requester.senderId),
  }
}

export function buildPreToolGateHandler(
  _embedder: Embedder,
  qdrantClient: QdrantClient,
  cfg: NexusConfig,
) {
  return async (
    event: Record<string, unknown>,
    ctx?: Record<string, unknown>,
  ) => {
    const toolName = String(event.toolName ?? "")
    const params = (event.params ?? {}) as Record<string, unknown>

    log.info(`nexus-gate: before_tool_call — tool=${toolName}`)

    // ── 0. SESSION BINDING (ClawHub audit 1.22.4, MCP07-3) ──
    // This hook is the only place that sees BOTH the call id and the session
    // key. Recording the pair here lets the tool resolve its own session in
    // `execute()` (which the host gives no context at all): the tool presents
    // its call id, `lib/turn-context.ts` returns that session's marker. Without
    // a call id or a session key nothing is recorded, and the tool reads
    // "public" — never the turn that happened to run last in another session.
    bindToolSession(event.toolCallId, ctx?.sessionKey, toolIdentityOf(ctx))

    // ── 1. GUARDRAILS (erst blocken, dann informieren) ──
    const guardrail = checkGuardrails(toolName, params)
    if (guardrail.block) {
      log.warn(`nexus-gate: BLOCKED — ${guardrail.reason}`)
      return {
        block: true,
        blockReason: guardrail.reason,
      }
    }

    // ── Level of THIS turn: the same session marker rule the tools use ──
    // `before_tool_call` carries no group/chat room of its own; the marker
    // recorded by `before_prompt_build` (via evaluateTurnContext) plus the
    // bound requester identity is the one derivation. Unbound, mismatched,
    // stale or unverified → "public".
    const turnLevel = (): string =>
      toolCallAccessLevel(cfg.accessLevel, event.toolCallId)

    // ── 1b. PROTECTION RULES AT THE EXECUTION BOUNDARY ──
    // ClawHub audit 14.11.2026 (finding 2 #7): `nexus_guardrail_check` is
    // ADVICE — the model may simply not call it. The block that protects the
    // store therefore also lives here, where every tool call passes. Only
    // destructive text (or a path-carrying tool) pays for a store round-trip;
    // an unavailable or incomplete rule set BLOCKS (fail-closed), and a caller
    // below a rule's level gets the generic reason without rule content.
    const command = firstCommand(params)
    // Writing the plan lock stays exempt (otherwise the plan gate deadlocks —
    // see step 3), everything else destructive is checked against the rules.
    const isPlanLockWrite =
      toolName === "write" && String(params.path ?? "") === resolvePlanLockPath(cfg.planGate)
    if (
      !isPlanLockWrite &&
      (command || isDirectPathTool(toolName) || isPatchTool(toolName))
    ) {
      const evaluation = await evaluateGuardrail(
        qdrantClient,
        cfg,
        toolName,
        command,
        params,
        params.cwd,
      )
      if (evaluation.verdict !== "allow") {
        const answer = guardrailResponse(evaluation, turnLevel())
        const withheld = Number(answer.withheld_rules ?? 0)
        const paths = ((answer.matched_rules as Array<Record<string, unknown>> | undefined) ?? [])
          .map((m) => String(m.protected_path ?? ""))
          .filter(Boolean)
        let reason = `BLOCKED: ${String(answer.reason)}`
        if (withheld === 0 && paths.length > 0) reason += ` — protected: ${paths.join(", ")}`
        log.warn(`nexus-gate: BLOCKED (protection rule) — tool=${toolName}`)
        return { block: true, blockReason: reason }
      }
    }

    // ── 2. PLAN-ZWANG (Ebene 3 — schaltbar, Default aus) ──
    // Ebene 1 (Guardrails, oben) ist von diesem Schalter NICHT betroffen.
    const lockPath = resolvePlanLockPath(cfg.planGate)
    const maxAgeMs = resolvePlanMaxAgeMs(cfg.planGate)
    const planGateOn = cfg.planGate?.enabled === true

    // Plan-Lock schreiben ist immer erlaubt (sonst Deadlock)
    if (toolName === "write" && String(params.path ?? "") === lockPath) {
      return {} // allow
    }

    if (planGateOn && needsPlan(toolName, params) && !hasValidPlan(lockPath, maxAgeMs)) {
      const maxAgeSeconds = Math.round(maxAgeMs / 1000)
      const reason = [
        "PLAN GATE: this non-trivial action needs a plan lock.",
        "",
        `Write your plan to: ${lockPath} (write tool).`,
        `Contract: the content must START with "plan:" — a "# Plan:" heading does NOT count.`,
        `Validity: ${maxAgeSeconds} seconds. An invalid or expired lock is deleted.`,
        "",
        `DE: Plan nach ${lockPath} schreiben; Inhalt muss mit plan: beginnen (nicht # Plan:); gültig ${maxAgeSeconds} Sekunden.`,
      ].join("\n")

      log.warn(`nexus-gate: BLOCKED (no plan) — tool=${toolName}`)
      return {
        block: true,
        blockReason: reason,
      }
    }

    // ── 3. ALLOW ──
    // H135: before_tool_call has exactly two valid return shapes — `{}` (allow)
    // and `{ block, blockReason }` (deny). Gate responses are deterministic
    // and never include recalled memories (ClawHub 0.22.101, finding 3).
    return {}
  }
}