import { randomUUID } from "node:crypto"
import { Type } from "@sinclair/typebox"
import type { OpenClawPluginApi } from "openclaw/plugin-sdk"
import { ACCESS_LEVEL_ORDER, pointText, type QdrantClient } from "../lib/qdrant-client.ts"
import type { MemoryWriter } from "../lib/write-gate.ts"
import type { NexusConfig } from "../lib/config.ts"
import { toolCallAccessLevel } from "../lib/turn-context.ts"
import { log } from "../logger.ts"

// Destructive command patterns. Delete is recognized by the command verb
// alone; flags do not change whether it counts as destructive (only the
// severity/explanation may differ). Anchoring at a command boundary keeps
// words like "form", "confirm" and `grep rm notes.md` harmless.
const CMD_BOUNDARY = String.raw`(?:^\s*|[;&|(\n]\s*)`
const ENV_ASSIGN_RE = String.raw`[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|"[^"]*"|\S*)\s+`
const SHELL_C_WRAPPER_RE = String.raw`(?:bash|sh|zsh|dash)(?:\.exe)?\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*c\s+["']?`
const EVAL_WRAPPER_RE = String.raw`eval\s+["']?`
const CMD_WRAPPER_RE = String.raw`cmd(?:\.exe)?\s+\/[ck]\s+["']?`
const POWERSHELL_WRAPPER_RE = String.raw`powershell(?:\.exe)?\s+(?:-command|-c)\s+["']?`
const SUDO_WRAPPER_RE = String.raw`sudo(?:\s+-[a-zA-Z-]+(?:=\S+)?(?:\s+\S+)?)*\s+`
const ENV_WRAPPER_RE = String.raw`env(?:\s+-[a-zA-Z-]+(?:=\S+)?)*\s+`
const SIMPLE_WRAPPER_RE = String.raw`(?:command|exec|nohup|time)\s+(?:-\S+\s+)*`
const NICE_WRAPPER_RE = String.raw`nice(?:\s+-n\s*\d+|\s+-\d+)?\s+`
const TIMEOUT_WRAPPER_RE = String.raw`timeout\s+(?:(?:-[a-zA-Z-]+(?:=\S+)?|-[a-zA-Z]+\s+\S+)\s+)*\S+\s+`
const COMMAND_PREFIX =
  `(?:${[
    ENV_ASSIGN_RE, SHELL_C_WRAPPER_RE, EVAL_WRAPPER_RE, CMD_WRAPPER_RE,
    POWERSHELL_WRAPPER_RE, SUDO_WRAPPER_RE, ENV_WRAPPER_RE, SIMPLE_WRAPPER_RE,
    NICE_WRAPPER_RE, TIMEOUT_WRAPPER_RE,
  ].join("|")})*`
const DELETE_VERB_TOKEN = String.raw`(?:\S*[\\/])?\\?(?:rm|del|erase|rd|rmdir|unlink|shred|deltree)(?=\s|$)`
const POWERSHELL_REMOVE_TOKEN = String.raw`(?:\S*[\\/])?\\?(?:remove-item|ri)(?=\s|$)`
const ANY_DELETE_VERB_TOKEN = String.raw`(?:\S*[\\/])?\\?(?:rm|del|erase|rd|rmdir|unlink|shred|deltree|remove-item|ri)(?=\s|$)`
const DELETE_VERB_RE = new RegExp(`${CMD_BOUNDARY}${COMMAND_PREFIX}${DELETE_VERB_TOKEN}`, "i")
const POWERSHELL_REMOVE_RE = new RegExp(`${CMD_BOUNDARY}${COMMAND_PREFIX}${POWERSHELL_REMOVE_TOKEN}`, "i")
const XARGS_RM_RE = new RegExp(`${CMD_BOUNDARY}${COMMAND_PREFIX}xargs\\b[^;&|\\n]*?${ANY_DELETE_VERB_TOKEN}`, "i")
const FIND_EXEC_RM_RE = /\bfind\b[^;&|\n]*-exec(?:dir)?\b[^;&|\n]*\brm\b/i
const GIT_OPTION_RE = String.raw`(?:-C\s+\S+|-c\s+\S+|--(?:git-dir|work-tree|namespace|exec-path|config-env)(?:=|\s+)\S+|--?[a-zA-Z-]+(?:=\S+)?)`
const GIT_CLEAN_RE = new RegExp(`${CMD_BOUNDARY}${COMMAND_PREFIX}git(?:\\s+${GIT_OPTION_RE})*\\s+clean\\b`, "i")
const GIT_RM_RE = new RegExp(`${CMD_BOUNDARY}${COMMAND_PREFIX}git(?:\\s+${GIT_OPTION_RE})*\\s+rm\\b`, "i")

// Destructive command patterns
const DESTRUCTIVE_PATTERNS: Array<{ action: string; patterns: RegExp[] }> = [
  { action: "delete", patterns: [DELETE_VERB_RE, POWERSHELL_REMOVE_RE, XARGS_RM_RE, FIND_EXEC_RM_RE, GIT_CLEAN_RE, GIT_RM_RE, /\bdrop\b/i, /\btruncate\b/i, /\buninstall\b/i, /\bfind\b.*-delete/i, /\bdd\b.*\bof\b/i] },
  { action: "kill", patterns: [/\bkill\b.*-9/i, /\bpkill\b/i, /\bkillall\b/i, /\btaskkill\b/i] },
  { action: "overwrite", patterns: [/\bwrite_file\b/i, /(?:^|[\s;&|])\s*>{1,2}\s*[^\s'"&|<>;]*([\/.~][^\s'"&|<>;]*|\.[a-z0-9]{1,6}\b)/i] },
  { action: "recreate", patterns: [/\brecreate_collection\b/i, /DELETE.*collection/i, /\bdrop\b.*collection/i] },
]

const PROTECTION_KEYWORDS = ["never delete", "never remove", "do not delete", "do not remove",
  "protected", "niemals", "verboten", "forbidden", "tabu", "sacred"]

/**
 * W29-2: destructive tools that carry their target in a dedicated path field
 * instead of `command`. The TS mirror of the Python PATH_CARRYING_TOOLS map.
 */
export const PATH_CARRYING_TOOLS: Record<string, string> = {
  Write: "file_path",
  Edit: "file_path",
  MultiEdit: "file_path",
  NotebookEdit: "notebook_path",
  // The host's own tool names are lowercase and carry the target in `path`.
  write: "path",
  edit: "path",
  multiedit: "path",
  notebookedit: "notebook_path",
}

/** Strip an OpenClaw namespace prefix (`memory__write` -> `write`). */
export function baseToolName(toolName: string): string {
  const trimmed = String(toolName || "").trim()
  const separator = trimmed.lastIndexOf("__")
  return separator >= 0 ? trimmed.slice(separator + 2) : trimmed
}

/** Direct target field for a path-carrying write/edit tool, namespaces included. */
export function directPathFieldFor(toolName: string): string | undefined {
  const trimmed = String(toolName || "").trim()
  if (!trimmed) return undefined
  for (const candidate of [trimmed, baseToolName(trimmed)]) {
    if (PATH_CARRYING_TOOLS[candidate]) return PATH_CARRYING_TOOLS[candidate]
    const lower = candidate.toLowerCase()
    if (PATH_CARRYING_TOOLS[lower]) return PATH_CARRYING_TOOLS[lower]
  }
  return undefined
}

/** True when the tool names a file target in a dedicated path field. */
export function isDirectPathTool(toolName: string): boolean {
  return directPathFieldFor(toolName) !== undefined
}

const DIRECT_PATH_INPUT_FIELDS = ["file_path", "path", "notebook_path"]

/**
 * Target of a direct write/edit tool. The field mapped for the alias comes
 * first; the other known path fields are checked as a fallback so a host that
 * sends `path` for `Write` (or `file_path` for `write`) cannot slip past the
 * fixed protected paths through a field-name mismatch.
 */
export function directPathFromInput(
  toolName: string,
  toolInput: Record<string, unknown>,
): string {
  const preferred = directPathFieldFor(toolName)
  if (!preferred) return ""
  for (const field of [preferred, ...DIRECT_PATH_INPUT_FIELDS.filter((f) => f !== preferred)]) {
    const value = toolInput[field]
    if (typeof value === "string" && value.trim()) return value.trim()
  }
  return ""
}

/**
 * 0.22.109 (ClawHub: "Patch-Based File Deletion Bypasses Protection-Rule
 * Enforcement"): the host's apply_patch tool changes files through a single
 * patch string instead of `command` or `file_path`. `*** Delete File: path`
 * removes a file, `*** Update File: path` followed by `*** Move to: dest`
 * removes the source and writes the destination, and `Update File` / `Add File`
 * overwrite their target. Every operation must go through the same rules as
 * shell deletes and direct-path writes.
 */
export type PatchOperation = { path: string; action: "delete" | "overwrite" }

export function isPatchTool(toolName: string): boolean {
  return /^apply_?patch$/i.test(baseToolName(toolName))
}

function patchTextOf(toolInput: Record<string, unknown>, command: string): string {
  for (const field of ["input", "patch", "command"]) {
    const value = toolInput[field]
    if (typeof value === "string" && value.trim()) return value
  }
  return typeof command === "string" ? command : ""
}

/** Parse the file operations of an apply_patch payload (OpenClaw patch format). */
export function parsePatchOperations(patch: string): PatchOperation[] {
  const ops: PatchOperation[] = []
  let pendingUpdate: PatchOperation | null = null
  for (const line of patch.split(/\r?\n/)) {
    const match = /^\s*\*\*\*\s+(Delete File|Update File|Add File|Move to):\s*(.*?)\s*$/i.exec(line)
    if (!match) continue
    const kind = match[1].toLowerCase()
    const path = match[2].replace(/^['"]|['"]$/g, "").trim()
    if (!path) continue
    if (kind === "delete file") {
      ops.push({ path, action: "delete" })
      pendingUpdate = null
    } else if (kind === "update file") {
      pendingUpdate = { path, action: "overwrite" }
      ops.push(pendingUpdate)
    } else if (kind === "move to") {
      // The move removes the file named by the preceding Update File header.
      if (pendingUpdate) pendingUpdate.action = "delete"
      ops.push({ path, action: "overwrite" })
      pendingUpdate = null
    } else {
      ops.push({ path, action: "overwrite" })
      pendingUpdate = null
    }
  }
  return ops
}

/**
 * Path-ish tokens inside a command or rule text.
 *
 * H124: the bare classic targets `~`, `/` and `.` are matched explicitly.
 * They are exactly the catastrophic ones (`rm -rf /`, `rm -rf ~`) and the
 * previous caller-side `length > 2` guard silently dropped them, so those
 * commands produced zero targets and were allowed.
 */
const PATH_PATTERNS = [
  /\w:[\\/][\w\\./-]+/g, // C:\path or C:/path
  /~(?:\/[\w./-]+)?/g, // ~ or ~/foo/bar
  /(?:^|\s)\/(?=\s|$)/g, // bare / (filesystem root)
  /\/[\w./-]+/g, // /abs/path
  /(?:^|\s)\.(?=\s|$)/g, // bare . (current directory)
]

export /**
 * Relative path tokens inside RULE text: `.hermes`, `./build`, `../shared`.
 *
 * A protection rule often names a path relative to the project it lives in;
 * the absolute-only patterns above never saw those, so such a rule was inert
 * (and a relative command target looked "unprotected"). It is resolved against
 * the trusted working directory, exactly like a relative command target.
 */
const RELATIVE_RULE_PATH_PATTERN = /(?:^|\s)(\.{1,2}\/[\w./-]+|\.[A-Za-z_][\w.-]*)/g

function classifyActionAtDepth(command: string, depth: number): string | null {
  for (const { action, patterns } of DESTRUCTIVE_PATTERNS) {
    for (const pattern of patterns) {
      if (pattern.test(command)) return action
    }
  }
  // 0.22.104: a destructive command hidden inside `$(...)`, backticks or
  // process substitution is still destructive at the shell boundary.
  if (depth < 8) {
    const subRe = /\$\(([^()]*)\)|`([^`]*)`|[<>]\(([^()]*)\)/g
    let match: RegExpExecArray | null
    let checked = 0
    while ((match = subRe.exec(command)) !== null && checked < 32) {
      checked++
      const inner = match[1] ?? match[2] ?? match[3] ?? ""
      if (inner.trim()) {
        const nested = classifyActionAtDepth(inner, depth + 1)
        if (nested) return nested
      }
    }
    // Shell wrapper payloads (`bash -o pipefail -c '...'`, `cmd /c ...`,
    // `powershell -Command "..."`, `eval ...`), including upper-case flags.
    const wrapperMatch =
      /(?:^|[;&|(\n]\s*)(?:bash|sh|zsh|dash|cmd|powershell)(?:\.exe)?\b[^\n;|&]*?\s(?:\/[ck]|-(?:[A-Za-z]*c|command))\b\s*([\s\S]+)$/i.exec(
        command,
      )
    if (wrapperMatch) {
      let payload = wrapperMatch[1].trim()
      if (payload.length >= 2 && (payload[0] === "'" || payload[0] === '"')) {
        const quote = payload[0]
        const end = payload.indexOf(quote, 1)
        if (end > 0) payload = payload.slice(1, end)
      }
      if (payload.trim()) {
        const nested = classifyActionAtDepth(payload, depth + 1)
        if (nested) return nested
      }
    }
    const evalMatch = /(?:^|[;&|(\n]\s*)eval\s+([\s\S]+)$/i.exec(command)
    if (evalMatch) {
      let payload = evalMatch[1].trim()
      if (payload.length >= 2 && (payload[0] === "'" || payload[0] === '"')) {
        const quote = payload[0]
        const end = payload.indexOf(quote, 1)
        if (end > 0) payload = payload.slice(1, end)
      }
      if (payload.trim()) {
        const nested = classifyActionAtDepth(payload, depth + 1)
        if (nested) return nested
      }
    }

    // Quoting/escape-obfuscated command verbs (`r''m`, `\rm`) are resolved
    // from shell word values instead of the raw text regex.
    const scanned = scanShellTokens(command)
    let segmentWords: ShellToken[] = []
    const segments: ShellToken[][] = []
    for (const tok of scanned.tokens) {
      if (
        tok.kind === "op" &&
        [";", "&&", "||", "|", "&", "\n", "(", ")", "<("].includes(tok.raw)
      ) {
        if (segmentWords.length > 0) segments.push(segmentWords)
        segmentWords = []
      } else if (tok.kind === "word") {
        segmentWords.push(tok)
      }
    }
    if (segmentWords.length > 0) segments.push(segmentWords)
    const prefixWords = new Set([
      "sudo", "env", "command", "exec", "nohup", "time", "nice", "timeout",
      "xargs", "eval", "builtin", "if", "then", "elif", "else", "do", "while",
      "until", "for",
    ])
    for (const words of segments) {
      let wi = 0
      while (wi < words.length) {
        const word = words[wi]
        const val = word.value
        if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(word.raw)) {
          wi++
          continue
        }
        const base = val.replace(/^.*[\\/]/, "").toLowerCase()
        if (prefixWords.has(base)) {
          if (base === "timeout") {
            wi++
            while (wi < words.length) {
              const a = words[wi].value
              if (a.startsWith("-")) {
                wi += ["-s", "--signal", "-k", "--kill-after"].includes(a) ? 2 : 1
                continue
              }
              wi++ // duration
              break
            }
            continue
          }
          if (base === "nice") {
            wi++
            while (wi < words.length && words[wi].value.startsWith("-")) {
              wi += words[wi].value === "-n" ? 2 : 1
            }
            continue
          }
          if (base === "xargs") {
            wi++
            while (wi < words.length && words[wi].value.startsWith("-")) {
              wi += ["-n", "-P", "-I", "-d", "-L", "-s", "-E", "-a",
                "--max-args", "--max-procs", "--replace", "--delimiter"].includes(words[wi].value)
                ? 2
                : 1
            }
            continue
          }
          if (base === "sudo") {
            wi++
            while (wi < words.length && words[wi].value.startsWith("-")) {
              wi += ["-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt"].includes(words[wi].value)
                ? 2
                : 1
            }
            continue
          }
          if (base === "env") {
            wi++
            while (wi < words.length && words[wi].value.startsWith("-")) {
              wi += ["-u", "--unset", "-C", "--chdir", "-S"].includes(words[wi].value) ? 2 : 1
            }
            continue
          }
          wi++
          continue
        }
        if (val.startsWith("-") || /^\d+(?:\.\d+)?s?$/.test(val)) {
          wi++
          continue
        }
        if (deleteVerbOf(base) !== null) return "delete"
        break
      }
    }
  }
  return null
}

export function classifyAction(command: string): string | null {
  return classifyActionAtDepth(command, 0)
}

/** Expand a leading `~` (bare or `~/...`) to the home directory. */
function expandHome(path: string): string {
  if (path === "~" || path.startsWith("~/")) {
    return path.replace(/^~/, process.env.HOME || "~")
  }
  return path
}

/**
 * 0.22.104: expand the shell's `$HOME` / `${HOME}` tokens for target
 * COMPARISON only (never for execution). `$HOMEfoo` is a different variable
 * and is deliberately not expanded. Other variables/substitutions are handled
 * fail-closed by the shell analyzer below.
 */
function expandShellHomeText(text: string): string {
  return text.replace(/\$\{HOME\}|\$HOME(?![A-Za-z0-9_])/gi, () => process.env.HOME || "~")
}

/**
 * Extract candidate destructive targets from a command string.
 *
 * H124: NO length/classic-path guard any more — `~`, `/`, `.` and one-char
 * paths are kept. 0.22.104: `$HOME` / `${HOME}` are expanded for comparison,
 * and an empty target list is NO longer an allow branch (see
 * analyzeShellCommand / evaluateGuardrail — missing targets fail closed).
 *
 * Case is preserved (file systems are case-sensitive); `~` is expanded here so
 * the comparison against rule paths happens on concrete paths.
 */
function extractTargets(command: string): string[] {
  const expanded = expandShellHomeText(command)
  const targets: string[] = []
  for (const pattern of PATH_PATTERNS) {
    const globalPattern = new RegExp(pattern.source, pattern.flags)
    let match: RegExpExecArray | null
    while ((match = globalPattern.exec(expanded)) !== null) {
      // The bare `/` and `.` patterns capture a leading space via `(?:^|\s)`.
      const target = match[0].trim().replace(/^['"]|['"]$/g, "")
      if (!target) continue
      targets.push(expandHome(target))
    }
  }
  return targets
}

const DELETE_VERBS = new Set([
  "rm", "del", "erase", "rd", "rmdir", "unlink", "shred", "deltree",
  "remove-item", "ri",
])

function deleteVerbOf(token: string): string | null {
  const unquoted = token.replace(/^['"]+|['"]+$/g, "")
  const base = unquoted.replace(/^.*[\\/]/, "").replace(/^\\+/, "").toLowerCase()
  return DELETE_VERBS.has(base) ? base : null
}

/**
 * Relative operands of a delete-style command: `rm -rf build/x` → ["build/x"].
 *
 * Absolute, `~` and bare `.` operands are already covered by extractTargets;
 * this fills the gap the audit named (finding 2 #5): `rm -rf .hermes` used to
 * produce NO target at all and was therefore reported as "unprotected".
 * Everything that is not a concrete operand (flags, redirects, expansions,
 * globs) is skipped — a guessable pattern must not become a "target".
 */
function extractRelativeTargets(command: string): string[] {
  const out: string[] = []
  for (const segment of command.split(/[;&|\n]+/)) {
    const tokens = segment.trim().split(/\s+/).filter(Boolean)
    if (GIT_CLEAN_RE.test(segment)) {
      // `git clean` wirkt auf das aktuelle Arbeitsverzeichnis.
      out.push(".")
    }
    const at = tokens.findIndex((token) => deleteVerbOf(token) !== null)
    if (at < 0) continue
    for (const token of tokens.slice(at + 1)) {
      const raw = token.replace(/^['"]+|['"]+$/g, "").replace(/^of=/, "")
      if (!raw || raw.startsWith("-")) continue
      if (isAbsolutePath(raw) || raw === "~" || raw.startsWith("~/") || raw === ".") continue
      if (/[<>$*?]/.test(raw)) continue
      if (raw === "{}" || raw === "\\") continue
      out.push(raw)
    }
  }
  return out
}

/**
 * 0.22.104 (ClawHub: "Shell Expansion Bypasses Protected-Path Deletion
 * Guardrails"): shell-aware tokenization for destructive commands.
 *
 * A regex over the raw command text is not enough: shell variables,
 * command/backtick substitution, `cd`, assignments, quoting concatenation
 * (`.open'claw'`), globs, wrappers (`bash -c`, `eval`, `xargs`) and `find`
 * change or hide the effective filesystem target. This tokenizer keeps the
 * literal value AND the suspicious construct flags; anything it cannot prove
 * to be a plain literal target is marked `unresolved` (fail-closed).
 */
interface ShellToken {
  kind: "word" | "op"
  raw: string
  value: string
  hasVariable: boolean
  hasCommandSubstitution: boolean
  hasBacktick: boolean
  hasGlob: boolean
  hasBrace: boolean
  hasEscape: boolean
  mixedQuoting: boolean
  unterminated: boolean
}

interface DollarExpansion {
  text: string
  next: number
  variable: boolean
  substitution: boolean
  unterminated?: boolean
}

function emptyShellToken(kind: "word" | "op", raw: string, value: string): ShellToken {
  return {
    kind,
    raw,
    value,
    hasVariable: false,
    hasCommandSubstitution: false,
    hasBacktick: false,
    hasGlob: false,
    hasBrace: false,
    hasEscape: false,
    mixedQuoting: false,
    unterminated: false,
  }
}

function consumeDollar(command: string, start: number): DollarExpansion {
  const nextChar = command[start + 1] ?? ""
  if (nextChar === "(") {
    // Command substitution `$(...)` or arithmetic `$((...))`: consume the
    // balanced group so its characters do not leak into a literal target.
    let depth = 0
    let i = start + 1
    let closed = false
    while (i < command.length) {
      const ch = command[i]
      if (ch === "\\") {
        i += 2
        continue
      }
      if (ch === "'") {
        i++
        while (i < command.length && command[i] !== "'") i++
        i++
        continue
      }
      if (ch === '"') {
        i++
        while (i < command.length) {
          if (command[i] === "\\") {
            i += 2
            continue
          }
          if (command[i] === '"') {
            i++
            break
          }
          i++
        }
        continue
      }
      if (ch === "(") depth++
      else if (ch === ")") {
        depth--
        if (depth === 0) {
          i++
          closed = true
          break
        }
      }
      i++
    }
    return {
      text: "",
      next: i,
      variable: true,
      substitution: true,
      unterminated: !closed,
    }
  }
  if (nextChar === "{") {
    const close = command.indexOf("}", start + 2)
    if (close === -1) {
      return { text: "", next: command.length, variable: true, substitution: false, unterminated: true }
    }
    const name = command.slice(start + 2, close)
    if (/^HOME$/i.test(name)) {
      return { text: process.env.HOME || "~", next: close + 1, variable: false, substitution: false }
    }
    return { text: "", next: close + 1, variable: true, substitution: false }
  }
  if (/[A-Za-z_]/.test(nextChar)) {
    let i = start + 1
    while (i < command.length && /[A-Za-z0-9_]/.test(command[i])) i++
    const name = command.slice(start + 1, i)
    if (/^HOME$/i.test(name)) {
      return { text: process.env.HOME || "~", next: i, variable: false, substitution: false }
    }
    return { text: "", next: i, variable: true, substitution: false }
  }
  if (/[0-9?$!#@*-]/.test(nextChar)) {
    return { text: "", next: start + 2, variable: true, substitution: false }
  }
  return { text: "$", next: start + 1, variable: false, substitution: false }
}

function readShellWord(
  command: string,
  start: number,
): { token: ShellToken; next: number; processSubstitution: boolean } {
  let i = start
  let value = ""
  let sawQuote = false
  let sawUnquoted = false
  let quoteSegments = 0
  let hasVariable = false
  let hasCommandSubstitution = false
  let hasBacktick = false
  let hasGlob = false
  let hasBrace = false
  let hasEscape = false
  let unterminated = false
  let processSubstitution = false

  const consumeDoubleQuoted = (): void => {
    // i currently points just after the opening `"`.
    while (i < command.length) {
      const ch = command[i]
      if (ch === '"') {
        i++
        return
      }
      if (ch === "\\") {
        hasEscape = true
        const esc = command[i + 1]
        if (esc !== undefined) {
          value += esc
          i += 2
        } else {
          i++
        }
        continue
      }
      if (ch === "$") {
        const d = consumeDollar(command, i)
        value += d.text
        if (d.variable) hasVariable = true
        if (d.substitution) hasCommandSubstitution = true
        if (d.unterminated) unterminated = true
        i = d.next
        continue
      }
      if (ch === "`") {
        hasBacktick = true
        i++
        while (i < command.length) {
          if (command[i] === "\\") {
            i += 2
            continue
          }
          if (command[i] === "`") {
            i++
            break
          }
          i++
        }
        continue
      }
      value += ch
      i++
    }
    unterminated = true
  }

  while (i < command.length) {
    const ch = command[i]
    if (ch === " " || ch === "\t" || ch === "\r" || ch === "\n" || ";|&<>()".includes(ch)) break
    if (ch === "'") {
      sawQuote = true
      quoteSegments++
      i++
      let closed = false
      while (i < command.length) {
        const c = command[i]
        if (c === "'") {
          i++
          closed = true
          break
        }
        // Single quotes are literal in a shell, but a `$`/backtick inside a
        // destructive operand is still suspicious for a guardrail: mark it
        // unresolved instead of treating it as a clean literal path.
        if (c === "$") hasVariable = true
        if (c === "`") hasBacktick = true
        value += c
        i++
      }
      if (!closed) unterminated = true
      continue
    }
    if (ch === '"') {
      sawQuote = true
      quoteSegments++
      i++
      consumeDoubleQuoted()
      continue
    }
    if (ch === "\\") {
      sawUnquoted = true
      hasEscape = true
      const esc = command[i + 1]
      if (esc !== undefined) {
        value += esc
        i += 2
      } else {
        i++
      }
      continue
    }
    if (ch === "$") {
      sawUnquoted = true
      const d = consumeDollar(command, i)
      value += d.text
      if (d.variable) hasVariable = true
      if (d.substitution) hasCommandSubstitution = true
      if (d.unterminated) unterminated = true
      i = d.next
      continue
    }
    if (ch === "`") {
      sawUnquoted = true
      hasBacktick = true
      i++
      while (i < command.length) {
        if (command[i] === "\\") {
          i += 2
          continue
        }
        if (command[i] === "`") {
          i++
          break
        }
        i++
      }
      continue
    }
    if (ch === "(" && i + 1 < command.length && command[i + 1] === "(") {
      // Arithmetic expansion `$((...))` is consumed by `$`; a bare `((` is
      // grouping and ends the word through the operator split.
      sawUnquoted = true
      value += ch
      i++
      continue
    }
    if (ch === "<" || ch === ">") {
      // Process substitution `<(...)` / `>(...)` is recognized by the outer
      // scanner; it ends the word here.
      sawUnquoted = true
      value += ch
      i++
      continue
    }
    if (ch === "*" || ch === "?") {
      sawUnquoted = true
      hasGlob = true
      value += ch
      i++
      continue
    }
    if (ch === "{") {
      sawUnquoted = true
      hasBrace = true
      value += ch
      i++
      continue
    }
    if (ch === "%") {
      const m = /^%[A-Za-z_][A-Za-z0-9_]*%/.exec(command.slice(i))
      if (m) {
        sawUnquoted = true
        hasVariable = true
        value += m[0]
        i += m[0].length
        continue
      }
    }
    if (ch === "(" || ch === ")") break
    sawUnquoted = true
    value += ch
    i++
  }

  const mixedQuoting = (sawQuote && sawUnquoted) || quoteSegments > 1
  const token = emptyShellToken("word", command.slice(start, i), value)
  token.hasVariable = hasVariable
  token.hasCommandSubstitution = hasCommandSubstitution
  token.hasBacktick = hasBacktick
  token.hasGlob = hasGlob
  token.hasBrace = hasBrace
  token.hasEscape = hasEscape
  token.mixedQuoting = mixedQuoting
  token.unterminated = unterminated
  return { token, next: i, processSubstitution }
}

function scanShellTokens(command: string): { tokens: ShellToken[]; processSubstitution: boolean } {
  const tokens: ShellToken[] = []
  let processSubstitution = false
  let i = 0
  while (i < command.length) {
    const ch = command[i]
    if (ch === " " || ch === "\t" || ch === "\r") {
      i++
      continue
    }
    if (ch === "\n") {
      tokens.push(emptyShellToken("op", "\n", "\n"))
      i++
      continue
    }
    if ((ch === "<" || ch === ">") && command[i + 1] === "(") {
      processSubstitution = true
      tokens.push(emptyShellToken("op", command.slice(i, i + 2), "<("))
      i += 2
      continue
    }
    if (";|&<>()".includes(ch)) {
      let op = ch
      if (ch === "<" || ch === ">") {
        if (command[i + 1] === ch) op = ch + ch
        else if (command[i + 1] === "&") op = ch + "&"
      } else if (ch === "&" && command[i + 1] === ">") {
        op = "&>"
      } else if ((ch === "&" || ch === "|" || ch === ";") && command[i + 1] === ch) {
        op = ch + ch
      }
      tokens.push(emptyShellToken("op", op, op))
      i += op.length
      continue
    }
    const read = readShellWord(command, i)
    tokens.push(read.token)
    if (read.processSubstitution) processSubstitution = true
    if (read.next <= i) {
      // Defensive: never loop forever on an unexpected character.
      tokens.push(emptyShellToken("op", ch, ch))
      i++
    } else {
      i = read.next
    }
  }
  return { tokens, processSubstitution }
}

export interface ShellCommandAnalysis {
  /** Comparison-form targets (home expanded, normalized against `base`). */
  targets: string[]
  /** True when a shell construct or missing operand prevents a proof of safety. */
  unresolved: boolean
  /** Stable internal reason codes — never command content. */
  reasons: string[]
}

/**
 * Analyze a shell command's effective destructive targets (0.22.104).
 *
 * Exported so `hooks/pre-tool-gate.ts` can use the exact same fail-closed
 * resolution for the fixed PROTECTED_PATHS check as the central
 * `evaluateGuardrail`.
 */
export function analyzeShellCommand(command: string, base: string | null): ShellCommandAnalysis {
  const targets: string[] = []
  const seenTargets = new Set<string>()
  const reasons = new Set<string>()

  const addTargetPath = (raw: string): void => {
    const comp = comparisonPath(raw, base)
    if (seenTargets.has(comp)) return
    seenTargets.add(comp)
    targets.push(comp)
  }

  // Baseline absolute/tilde targets from the whole text (home-expanded).
  for (const raw of extractTargets(command)) addTargetPath(raw)

  const collect = (initialTokens: ShellToken[], processSubstitution: boolean, depth: number): void => {
    if (processSubstitution) reasons.add("process-substitution")

    for (const tok of initialTokens) {
      if (tok.kind !== "word") continue
      if (tok.hasVariable) reasons.add("shell-variable")
      if (tok.hasCommandSubstitution) reasons.add("command-substitution")
      if (tok.hasBacktick) reasons.add("backtick-substitution")
      if (tok.hasGlob) reasons.add("shell-glob")
      if (tok.hasBrace) reasons.add("brace-expansion")
      if (tok.hasEscape) reasons.add("shell-escape")
      if (tok.mixedQuoting) reasons.add("quote-concatenation")
      if (tok.unterminated) reasons.add("unterminated-quote")
      if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(tok.raw)) reasons.add("shell-assignment")
      const lower = tok.value.toLowerCase()
      if (lower === "cd" || lower === "pushd" || lower === "popd") reasons.add("cd-state")
    }

    const segments: ShellToken[][] = []
    let current: ShellToken[] = []
    for (const tok of initialTokens) {
      const isSegmentBreak =
        tok.kind === "op" &&
        [";", "&&", "||", "|", "&", "\n", "(", ")", "<("].includes(tok.raw)
      if (isSegmentBreak) {
        if (current.length > 0) segments.push(current)
        current = []
      } else {
        current.push(tok)
      }
    }
    if (current.length > 0) segments.push(current)

    const collectPayload = (payload: string): void => {
      if (!payload.trim()) return
      if (depth >= 4) {
        reasons.add("wrapper-depth")
        return
      }
      const nested = scanShellTokens(payload)
      collect(nested.tokens, nested.processSubstitution, depth + 1)
    }

    for (const seg of segments) {
      // Wrappers / stateful indirection and find -delete/-exec.
      for (let idx = 0; idx < seg.length; idx++) {
        const tok = seg[idx]
        if (tok.kind !== "word") continue
        const baseName = tok.value.replace(/^.*[\\/]/, "").toLowerCase()
        if (baseName === "xargs") reasons.add("shell-wrapper")
        if (baseName === "eval") {
          reasons.add("shell-wrapper")
          const rest = seg
            .slice(idx + 1)
            .filter((t) => t.kind === "word")
            .map((t) => t.value)
            .join(" ")
          collectPayload(rest)
          continue
        }
        if (["bash", "sh", "zsh", "dash"].includes(baseName)) {
          for (let k = idx + 1; k < seg.length; k++) {
            const flag = seg[k]
            if (flag.kind !== "word") continue
            if (/^-[A-Za-z]*c[A-Za-z]*$/i.test(flag.value) || flag.value.toLowerCase() === "--command") {
              reasons.add("shell-wrapper")
              const payload = seg[k + 1]?.kind === "word" ? seg[k + 1].value : ""
              collectPayload(payload)
              break
            }
          }
          continue
        }
        if (baseName === "cmd" || baseName === "cmd.exe") {
          for (let k = idx + 1; k < seg.length; k++) {
            const flag = seg[k]
            if (flag.kind !== "word") break
            if (/^\/[ck]$/i.test(flag.value)) {
              reasons.add("shell-wrapper")
              const payload = seg[k + 1]?.kind === "word" ? seg[k + 1].value : ""
              collectPayload(payload)
              break
            }
            if (!flag.value.startsWith("/")) break
          }
          continue
        }
        if (baseName === "powershell" || baseName === "powershell.exe") {
          for (let k = idx + 1; k < seg.length; k++) {
            const flag = seg[k]
            if (flag.kind !== "word") break
            if (/^-(?:command|c)$/i.test(flag.value)) {
              reasons.add("shell-wrapper")
              const payload = seg[k + 1]?.kind === "word" ? seg[k + 1].value : ""
              collectPayload(payload)
              break
            }
            if (!flag.value.startsWith("-")) break
          }
          continue
        }
        if (baseName === "find") {
          for (let k = idx + 1; k < seg.length; k++) {
            const arg = seg[k]
            if (arg.kind !== "word") continue
            if (/^-(?:delete|exec|execdir)$/i.test(arg.value)) {
              reasons.add("find-exec")
              break
            }
          }
        }
      }

      const wordValues = seg.filter((t) => t.kind === "word").map((t) => t.value.toLowerCase())
      if (wordValues.includes("git") && wordValues.includes("clean")) {
        // `git clean` deletes in the working directory (implicit target).
        if (base === null) reasons.add("relative-without-cwd")
        else addTargetPath(".")
      }

      const evaluateOperand = (o: ShellToken): void => {
        if (o.hasVariable || o.hasCommandSubstitution || o.hasBacktick || o.unterminated) return
        if (o.hasGlob || o.hasBrace) return
        const value = o.value
        if (!value || value === "{}" || value === ";" || value === "\\") return
        if (value.startsWith("-")) return
        if (value.startsWith("~") || isAbsolutePath(value)) {
          // Plain absolute/tilde targets are already in `extractTargets`.
          // With quoting/escape obfuscation extractTargets may have seen only
          // a prefix, so add the unquoted value explicitly (the construct is
          // already marked unresolved, and the match still blocks).
          if (o.mixedQuoting || o.hasEscape) addTargetPath(value)
          return
        }
        if (value === ".") return // bare "." is covered by extractTargets
        if (base === null) {
          reasons.add("relative-without-cwd")
          return
        }
        addTargetPath(value)
      }

      for (let idx = 0; idx < seg.length; idx++) {
        const tok = seg[idx]
        if (tok.kind !== "word") continue
        if (deleteVerbOf(tok.value) === null) continue

        let operands = 0
        let j = idx + 1
        while (j < seg.length) {
          const o = seg[j]
          if (o.kind === "op") {
            if (o.raw === ">" || o.raw === ">>" || o.raw === "<" || o.raw === ">&" || o.raw === "<&" || o.raw === "&>") {
              j += 2 // skip the redirection target
              continue
            }
            j++
            continue
          }
          if (/^\d+$/.test(o.value) && j + 1 < seg.length && seg[j + 1].kind === "op" && /^[<>]/.test(seg[j + 1].raw)) {
            j++
            continue
          }
          if (o.value.startsWith("-")) {
            j++
            continue
          }
          operands++
          evaluateOperand(o)
          j++
        }
        if (operands === 0) reasons.add("missing-operand")
      }
    }
  }

  const scanned = scanShellTokens(command)
  collect(scanned.tokens, scanned.processSubstitution, 0)

  return { targets, unresolved: reasons.size > 0, reasons: [...reasons].sort() }
}

/**
 * All comparison-form targets of a text, plus whether a relative target could
 * NOT be resolved for lack of a trusted working directory.
 */
function resolveTargets(
  text: string,
  base: string | null,
): { targets: string[]; unresolved: boolean; reasons: string[] } {
  const resolved = extractTargets(text).map((target) => comparisonPath(target, base))
  const relative = extractRelativeTargets(text)
  if (relative.length > 0 && base === null) {
    return { targets: resolved, unresolved: true, reasons: ["relative-without-cwd"] }
  }
  for (const target of relative) resolved.push(comparisonPath(target, base))
  // 0.22.104: variable/substitution operands skipped by the legacy relative
  // extractor are NOT silently "no target" — they are unresolved. `$HOME` /
  // `${HOME}` are literal expansions and stay resolvable.
  const reasons: string[] = []
  const residual = expandShellHomeText(text)
  if (/\$[A-Za-z_{(]|`/.test(residual)) reasons.push("shell-variable")
  return { targets: resolved, unresolved: reasons.length > 0, reasons }
}

/**
 * True for a POSIX absolute path and for a Windows drive path (`C:\x`, `C:/x`).
 */
function isAbsolutePath(path: string): boolean {
  return path.startsWith("/") || /^[A-Za-z]:[\\/]/.test(path)
}

/**
 * Normalize a path for comparison.
 *
 * H124: (a) NO lowercasing — macOS/Linux file systems are case-sensitive, so
 * `rm -rf /Data` must not be treated as `rm -rf /data`; (b) `.` and `..`
 * segments are resolved textually (no fs access), so `~/a/../b` and `~/./b`
 * compare equal to `~/b`; (c) the filesystem root `/` is preserved.
 */
function normalizePath(path: string): string {
  const raw = path.replace(/\\/g, "/")
  const isAbsolute = raw.startsWith("/")
  const segments: string[] = []
  for (const segment of raw.split("/")) {
    if (segment === "" || segment === ".") continue
    if (segment === "..") {
      segments.pop()
      continue
    }
    segments.push(segment)
  }
  const joined = segments.join("/")
  if (isAbsolute) return `/${joined}` // "/" + "" === "/" (root survives)
  return joined === "" ? "." : joined
}

/**
 * The comparison form of a path: `~` expanded, `.`/`..` resolved textually.
 *
 * Relative paths are resolved against `base` (the trusted working directory)
 * when one is known. Without a base they stay relative, which can never equal
 * an absolute protected path — the caller reports "indeterminate" instead of
 * allowing (ClawHub audit 14.11.2026, finding 2 #5).
 */
function comparisonPath(raw: string, base: string | null): string {
  const expanded = expandHome(raw)
  if (isAbsolutePath(expanded) || base === null) return normalizePath(expanded)
  return normalizePath(`${normalizePath(base)}/${expanded}`)
}

/**
 * The working directory relative targets are resolved against, or null when
 * there is none that can be trusted.
 *
 * An EXPLICIT value is trusted only when it is absolute (a relative "cwd" is
 * itself ambiguous, so it is refused rather than guessed). Without one, the
 * plugin process's own working directory is used — it is a real directory of
 * this agent, and resolving against it can only ADD matches, never remove one.
 */
export function trustedCwd(explicit?: unknown): string | null {
  if (explicit !== undefined) {
    if (typeof explicit !== "string") return null
    const trimmed = explicit.trim()
    return isAbsolutePath(trimmed) ? trimmed : null
  }
  try {
    const cwd = process.cwd()
    return isAbsolutePath(cwd) ? cwd : null
  } catch {
    return null
  }
}

/** True when `child` lies strictly below `parent` at a path-segment boundary. */
function isPathInside(child: string, parent: string): boolean {
  if (parent === "/") return child !== "/" // everything else is inside root
  return child.startsWith(`${parent}/`)
}

/**
 * Does a destructive `target` touch the `protectedPath`?
 *
 * H124 — four documented rules:
 *  1. same path;
 *  2. the protected path is INSIDE the target → parent deletion (`rm -rf
 *     ~/proj` against a protected `~/proj/secret`, or `rm -rf /`);
 *  3. the target is inside the protected path → child deletion, SEGMENT
 *     BOUNDARY only, so `~/projekt-alt` does NOT match a protected `~/proj`;
 *  4. an explicit `*` suffix on the protected path is a wildcard: any target
 *     sharing the prefix matches. `*` is deliberate, so prefix matching is the
 *     documented intent here (unlike rule 3, which stays boundary-exact).
 */
export function pathMatches(target: string, protectedPath: string): boolean {
  const t = normalizePath(target)
  const p = normalizePath(protectedPath)

  if (t === p) return true // rule 1
  // rule 2 (parent deletion) — W29-1: this IS the reverse-containment check
  // the Python mirror (path_matches) was missing. `isPathInside(p, t)` is
  // exactly `p.startsWith(t + "/")`, including the bare-root case (`t === "/"`
  // matches every protected path). Kept as the TS-side W29-1 implementation.
  if (isPathInside(p, t)) return true // rule 2 (parent deletion / ancestor wipe)
  if (isPathInside(t, p)) return true // rule 3 (child deletion, segment-exact)

  if (p.endsWith("*")) {
    // rule 4
    const prefix = normalizePath(p.slice(0, -1))
    if (t === prefix || t.startsWith(prefix)) return true
  }
  return false
}

interface ProtectionRule {
  /** Comparison form of the protected path (expanded, normalized). */
  path: string
  ruleText: string
  sourceId: string
  /** Access level of the rule memory; a missing level counts as `private`. */
  accessLevel: string
}

/** One rule hit — the INTERNAL shape, including the rule's access level. */
type RuleMatch = {
  target: string
  protectedPath: string
  ruleText: string
  sourceId: string
  accessLevel: string
  action: string
}

/** What an evaluation concluded, independently of who asked. */
export type GuardrailEvaluation = {
  verdict: "allow" | "block" | "indeterminate"
  reason: string
  /** EVERY rule hit — disclosure is decided later, not here. */
  matches: RuleMatch[]
}

/** A stored rule whose level is unknown counts as private (fail-closed). */
function ruleRank(level: unknown): number {
  return ACCESS_LEVEL_ORDER[String(level)] ?? ACCESS_LEVEL_ORDER.private
}

/** A CALLER whose level is unknown counts as public (fail-closed). */
function viewerRank(level: unknown): number {
  return ACCESS_LEVEL_ORDER[String(level)] ?? ACCESS_LEVEL_ORDER.public
}

/**
 * Build the internal rule-hit entries.
 *
 * Shared by the normal destructive path and the W29-2 direct path check so
 * both produce the identical match shape. Carries the access level so that
 * DISCLOSURE can be decided per hit (see `guardrailResponse`); the level
 * itself never appears in an answer.
 */
function collectMatches(targets: string[], rules: ProtectionRule[], action: string): RuleMatch[] {
  const matched: RuleMatch[] = []
  for (const target of targets) {
    for (const rule of rules) {
      if (pathMatches(target, rule.path)) {
        matched.push({
          target,
          protectedPath: rule.path,
          ruleText: rule.ruleText,
          sourceId: rule.sourceId,
          accessLevel: rule.accessLevel,
          action,
        })
      }
    }
  }
  return matched
}

/** The disclosed shape of one rule hit. */
function ruleMatchResponse(match: RuleMatch): Record<string, unknown> {
  return {
    target: match.target,
    protected_path: match.protectedPath,
    rule_text: match.ruleText,
    source_memory_id: match.sourceId,
    action: match.action,
  }
}

/** Rules per scroll page — large on purpose: the page size is not a data limit. */
const RULE_PAGE_SIZE = 1000

/**
 * Load protection rules from Qdrant.
 *
 * Returns the (possibly empty) rule list only when the walk was COMPLETE, or
 * `null` when it was not. `null` means "protection rules unavailable", and the
 * caller must fail closed for destructive actions — a confirmed empty list is
 * the only state that may pass.
 *
 * ClawHub audit 14.11.2026 (finding 2): the old version read the best-effort
 * scroll result as the complete set, so a later-page error or the fixed
 * 200×5 ceiling produced a HALF rule set that looked exactly like a full one.
 * It now uses the strict scroll (all-or-error, complete/truncated
 * distinguishable) with pages far beyond any real rule count. The per-path
 * `length > 2` limit is gone too: it dropped rules protecting `/`, `~` and
 * `.` — exactly the targets a wipe hits first.
 */
async function loadProtectionRules(
  qdrantClient: QdrantClient,
  baseCwd: string | null,
): Promise<ProtectionRule[] | null> {
  try {
    const { points, complete } = await qdrantClient.scrollFilteredStrict(
      { must: [{ key: "category", match: { value: "rule" } }] },
      RULE_PAGE_SIZE,
    )
    if (!complete) {
      // Fail-closed: a cut-off walk is NOT "these are all the rules".
      log.warn("Guardrail: protection rule set is incomplete (page cap reached) — fail-closed")
      return null
    }

    const rules: ProtectionRule[] = []
    for (const point of points) {
      const payload = (point.payload || {}) as Record<string, unknown>
      const text = pointText(payload)
      const textLower = text.toLowerCase()
      if (!PROTECTION_KEYWORDS.some((kw) => textLower.includes(kw))) continue
      const accessLevel =
        typeof payload.access_level === "string" && payload.access_level
          ? payload.access_level
          : "private"

      // Extract paths from the rule text — normalized exactly like the targets.
      const seen = new Set<string>()
      for (const pattern of [...PATH_PATTERNS, RELATIVE_RULE_PATH_PATTERN]) {
        const globalPattern = new RegExp(pattern.source, pattern.flags)
        let match: RegExpExecArray | null
        while ((match = globalPattern.exec(text)) !== null) {
          const path = match[0].trim()
          if (!path) continue
          const resolved = comparisonPath(path, baseCwd)
          if (seen.has(resolved)) continue
          seen.add(resolved)
          // Full rule text on purpose: an override must cite it byte for byte,
          // so a truncation here would break that verification.
          rules.push({ path: resolved, ruleText: text, sourceId: String(point.id), accessLevel })
        }
      }
    }
    return rules
  } catch (exc) {
    // Fail-closed: signal that the rule store is unavailable instead of
    // pretending there are no protection rules. The caller blocks
    // destructive actions when rules are missing (never fail open).
    log.warn(`Guardrail: Failed to load protection rules (fail-closed): ${exc}`)
    return null
  }
}

/** Reason for a relative target we could not resolve — never rule content. */
const INDETERMINATE_REASON =
  "Destructive action with a relative target and no trusted working directory — cannot prove the target is unprotected"

/** Reason for unresolved shell constructs / missing operands — fail-closed. */
const UNRESOLVED_SHELL_REASON =
  "Destructive action with unresolved shell target — cannot prove the target is unprotected"

/** Fixed protected paths (mirrors PROTECTED_PATHS in hooks/pre-tool-gate.ts). */
const FIXED_PROTECTED_RELATIVE = ["~/.openclaw", "~/.hermes", "~/nexus-memory"]

function fixedProtectedPaths(): string[] {
  const home = process.env.HOME || "~"
  const out = new Set<string>()
  for (const p of FIXED_PROTECTED_RELATIVE) {
    out.add(comparisonPath(p.replace(/^~/, home), null))
    out.add(comparisonPath(p, null))
  }
  return [...out]
}

/** True when a comparison-form target touches a fixed protected path. */
export function matchesFixedProtectedTarget(target: string): boolean {
  const lower = target.toLowerCase()
  return fixedProtectedPaths().some((p) => pathMatches(lower, p.toLowerCase()))
}

/**
 * Core guardrail evaluation, shared by `nexus_guardrail_check`, the override
 * re-check (H140) and the execution boundary (`hooks/pre-tool-gate.ts`).
 *
 * ENFORCEMENT IS VIEWER-INDEPENDENT: it always checks against every rule,
 * private ones included. Only the ANSWER is filtered, by `guardrailResponse`.
 * Never throws — a failing rule store yields the fail-closed block.
 */
export async function evaluateGuardrail(
  qdrantClient: QdrantClient,
  _cfg: NexusConfig,
  checkedToolName: string,
  command: string,
  toolInput: Record<string, unknown>,
  explicitCwd?: unknown,
): Promise<GuardrailEvaluation> {
  const base = trustedCwd(explicitCwd)

  // W29-2: path-carrying tools (Write/Edit/MultiEdit/NotebookEdit) name their
  // target in file_path/notebook_path, NOT in `command`. Check that path
  // directly against the protection rules BEFORE the empty-command shortcut —
  // otherwise an empty `command` returns "allow" and the write slips through.
  const directPath = directPathFromInput(checkedToolName, toolInput)

  // 0.22.109: apply_patch deletes/moves/updates files without a `command` and
  // without a single `file_path`. Resolve every patch operation before the
  // empty-command shortcut and before generic destructive-text classification,
  // which did not recognize `*** Delete File: path`.
  if (isPatchTool(checkedToolName)) {
    const patchText = patchTextOf(toolInput, command)
    if (!patchText.trim()) {
      return { verdict: "allow", reason: "Empty command", matches: [] }
    }
    const patchOps = parsePatchOperations(patchText)
    if (patchOps.length === 0) {
      return {
        verdict: "indeterminate",
        reason:
          "Destructive action (apply_patch) with unrecognized patch target — cannot prove the target is unprotected",
        matches: [],
      }
    }
    const patchTargets: PatchOperation[] = []
    for (const op of patchOps) {
      if (!isAbsolutePath(expandHome(op.path)) && base === null) {
        return { verdict: "indeterminate", reason: INDETERMINATE_REASON, matches: [] }
      }
      patchTargets.push({ path: comparisonPath(op.path, base), action: op.action })
    }
    const rules = await loadProtectionRules(qdrantClient, base)
    if (rules === null) {
      return {
        verdict: "block",
        reason: "Destructive action (patch) but protection rules unavailable — fail-closed",
        matches: [],
      }
    }
    const matched: RuleMatch[] = []
    for (const target of patchTargets) {
      matched.push(...collectMatches([target.path], rules, target.action))
    }
    if (matched.length > 0) {
      const actions = [...new Set(patchTargets.map((t) => t.action))].join("/")
      return {
        verdict: "block",
        reason: `Destructive action (${actions}) on protected target`,
        matches: matched,
      }
    }
    if (patchTargets.some((t) => matchesFixedProtectedTarget(t.path))) {
      return {
        verdict: "block",
        reason: "Destructive action (patch) on protected target",
        matches: [],
      }
    }
    return { verdict: "allow", reason: "Patch targets are unprotected", matches: [] }
  }

  if (!command && !directPath) {
    return { verdict: "allow", reason: "Empty command", matches: [] }
  }

  if (directPath) {
    // ClawHub audit 20.11.2026 (MCP07): a dedicated path argument is a LITERAL
    // target, not command text. It used to go through extractTargets(), which
    // only recognises paths with `/`, `~` or a leading `.` — so a bare relative
    // name like `notes.md` produced NO target, the block was skipped and the
    // write fell through to "Non-destructive action". Write/Edit/MultiEdit/
    // NotebookEdit modify the named file by definition, so their path decides
    // on its own: resolved against the trusted cwd, or "indeterminate" when
    // there is none (fail-closed, never allow).
    const relativeTarget = !isAbsolutePath(expandHome(directPath))
    if (relativeTarget && base === null) {
      return { verdict: "indeterminate", reason: INDETERMINATE_REASON, matches: [] }
    }
    const directTargets = [comparisonPath(directPath, base)]
    const rules = await loadProtectionRules(qdrantClient, base)
    if (rules === null) {
      // Fail-closed: rule store unavailable, cannot prove safety.
      return {
        verdict: "block",
        reason: "Destructive action (overwrite) but protection rules unavailable — fail-closed",
        matches: [],
      }
    }
    const matched = collectMatches(directTargets, rules, "overwrite")
    if (matched.length > 0) {
      return {
        verdict: "block",
        reason: "Destructive action (overwrite) on protected target",
        matches: matched,
      }
    }
    // Fixed protected directories are enforced even with an empty rule store —
    // exactly like the apply_patch branch above and shell deletions below.
    if (directTargets.some((t) => matchesFixedProtectedTarget(t))) {
      return {
        verdict: "block",
        reason: "Destructive action (overwrite) on protected target",
        matches: [],
      }
    }
  }

  const fullInput = `${checkedToolName} ${command} ${JSON.stringify(toolInput)}`
  const action = classifyAction(fullInput) || classifyAction(command)

  if (!action) {
    return { verdict: "allow", reason: "Non-destructive action", matches: [] }
  }

  const resolvedInput = resolveTargets(fullInput, base)
  const shellAnalysis =
    command.length > 0
      ? analyzeShellCommand(command, base)
      : { targets: [], unresolved: false, reasons: [] as string[] }
  const targetSet = new Set<string>([...resolvedInput.targets, ...shellAnalysis.targets])
  const unresolvedReasons = new Set<string>([...resolvedInput.reasons, ...shellAnalysis.reasons])
  // Also check tool_input values for paths
  if (toolInput && typeof toolInput === "object") {
    for (const v of Object.values(toolInput)) {
      if (typeof v === "string" && (v.includes("/") || v.includes("~"))) {
        const extra = resolveTargets(v, base)
        for (const target of extra.targets) targetSet.add(target)
        for (const reason of extra.reasons) unresolvedReasons.add(reason)
      }
    }
  }
  const targets = [...targetSet]

  // 0.22.104: a destructive command with no recognizable target is NEVER an
  // automatic allow (bare `rm -rf`, `kill -9 name`, unresolved expansion...).
  if (targets.length === 0 && unresolvedReasons.size === 0) unresolvedReasons.add("no-target")
  const unresolved = unresolvedReasons.size > 0

  const rules = await loadProtectionRules(qdrantClient, base)
  if (rules === null) {
    // Rules could not be loaded — we cannot prove the target is
    // unprotected, so block the destructive action (fail-closed).
    return {
      verdict: "block",
      reason: `Destructive action (${action}) but protection rules unavailable — fail-closed`,
      matches: [],
    }
  }

  const matched = collectMatches(targets, rules, action)

  if (matched.length > 0) {
    return {
      verdict: "block",
      reason: `Destructive action (${action}) on protected target`,
      matches: matched,
    }
  }

  // Fixed protected paths are enforced even when the rule store is empty.
  if (targets.some((t) => matchesFixedProtectedTarget(t))) {
    return {
      verdict: "block",
      reason: `Destructive action (${action}) on protected target`,
      matches: [],
    }
  }

  // A target we could not resolve must never be reported as unprotected —
  // not even when the rule store is confirmed empty.
  if (unresolved) {
    const onlyRelative =
      unresolvedReasons.size === 1 && unresolvedReasons.has("relative-without-cwd")
    return {
      verdict: "indeterminate",
      reason: onlyRelative ? INDETERMINATE_REASON : UNRESOLVED_SHELL_REASON,
      matches: [],
    }
  }
  if (rules.length === 0) {
    return { verdict: "allow", reason: `Destructive action (${action}) but no protection rules`, matches: [] }
  }
  return { verdict: "allow", reason: `Destructive action (${action}) on unprotected target`, matches: [] }
}

/**
 * Shape an evaluation for a caller at `viewerLevel`.
 *
 * ClawHub audit 14.11.2026 (MCP07): enforcement and disclosure are separated
 * here. The verdict is unchanged for every caller — a private rule still
 * blocks a public session — but a caller below the rule's access level gets a
 * GENERIC answer: no `rule_text`, no `protected_path`, no `source_memory_id`.
 * Only the number of withheld rules is reported, which names nothing.
 */
export function guardrailResponse(
  evaluation: GuardrailEvaluation,
  viewerLevel: string,
): Record<string, unknown> {
  const viewer = viewerRank(viewerLevel)
  const visible = evaluation.matches.filter((match) => viewer >= ruleRank(match.accessLevel))
  const withheld = evaluation.matches.length - visible.length
  const out: Record<string, unknown> = { verdict: evaluation.verdict, reason: evaluation.reason }
  if (evaluation.verdict !== "block") return out
  out.matched_rules = visible.map(ruleMatchResponse)
  if (withheld > 0) {
    out.withheld_rules = withheld
    out.reason =
      "Destructive action blocked by a protection rule. Rule details are withheld: " +
      "the rule's access level is above this session's."
  }
  return out
}

export function registerGuardrailCheckTool(
  api: OpenClawPluginApi,
  qdrantClient: QdrantClient,
  cfg: NexusConfig,
  toolName = "nexus_guardrail_check",
): void {
  api.registerTool({
    name: toolName,
    label: "Nexus Guardrail Check",
    description:
      "Active Guardrails: Check if an action is safe before executing it. Queries Nexus Memory for protection rules. Use before destructive operations (rm, drop, kill, overwrite).",
    parameters: Type.Object({
      command: Type.String({ description: "The command string to check (e.g. 'rm -rf ~/project/')" }),
      tool_name: Type.Optional(Type.String({ description: "The tool being called", default: "" })),
      tool_input: Type.Optional(Type.Record(Type.String(), Type.Unknown())),
      cwd: Type.Optional(
        Type.String({
          description:
            "Absolute working directory relative targets are resolved against. Omit to use the plugin process's own working directory.",
        }),
      ),
    }),
    async execute(
      toolCallId: string,
      params: {
        command: string
        tool_name?: string
        tool_input?: Record<string, unknown>
        cwd?: string
      },
    ) {
      const { command, tool_name: checkedToolName = "", tool_input: toolInput = {}, cwd } = params

      // The EFFECTIVE level of this call, never the configured one: an
      // unbound, expired or group-bound call reads `public` and may not be
      // shown protection-rule content (ClawHub audit 14.11.2026, MCP07).
      const viewerLevel = toolCallAccessLevel(cfg.accessLevel, toolCallId)
      const evaluation = await evaluateGuardrail(
        qdrantClient,
        cfg,
        checkedToolName,
        command,
        toolInput,
        cwd,
      )

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(guardrailResponse(evaluation, viewerLevel)) },
        ],
      }
    },
  })
}

/** Shape an override must cite from a real guardrail_check block. */
type CitedRule = {
  protected_path: string
  rule_text: string
  source_memory_id: string
}

export function registerGuardrailOverrideTool(
  api: OpenClawPluginApi,
  qdrantClient: QdrantClient,
  cfg: NexusConfig,
  embedder: { embed: (text: string) => Promise<number[]> },
  writer: MemoryWriter,
  toolName = "nexus_guardrail_override",
): void {
  api.registerTool({
    name: toolName,
    label: "Nexus Guardrail Override",
    description:
      "Active Guardrails: Record a guardrail override with full audit trail. Required when guardrail_check returns 'block' but the action is explicitly authorized. The command is re-checked against the current protection rules; only a still-blocking command with matching rules is recorded.",
    parameters: Type.Object({
      command: Type.String({ description: "The command that was blocked" }),
      reasoning: Type.String({ description: "Explicit reasoning why this action is safe despite the guardrail block. Minimum 30 characters." }),
      matched_rules: Type.Optional(
        Type.Array(Type.Record(Type.String(), Type.Unknown()), {
          description:
            "The matched_rules array from the guardrail_check block result. At least one entry, each with string protected_path, rule_text and source_memory_id.",
        }),
      ),
      agent_id: Type.Optional(
        Type.String({
          description:
            "The real agent id taking responsibility. Must be a non-empty id — \"unknown\" is rejected.",
        }),
      ),
    }),
    async execute(
      toolCallId: string,
      params: { command: string; reasoning: string; matched_rules?: unknown[]; agent_id?: string },
    ) {
      const { command, reasoning, matched_rules: matchedRules = [], agent_id: agentId = "unknown" } = params

      const fail = (error: string) => ({
        isError: true,
        content: [{ type: "text" as const, text: JSON.stringify({ status: "error", error }) }],
      })

      // H140 (1): a longer, non-gameable reasoning bar (no word list — that
      // would only invite keyword stuffing). Raised 10 → 30 chars.
      const trimmedReasoning = reasoning.trim()
      if (!trimmedReasoning || trimmedReasoning.length < 30) {
        return fail("Override requires explicit reasoning (min 30 chars).")
      }

      // H140 (2): the override must cite a real block. `matched_rules` was
      // optional and stored verbatim, so an override could be "proven" with
      // an empty or fabricated list — the audit chain did not hold.
      if (!Array.isArray(matchedRules) || matchedRules.length === 0) {
        return fail(
          "override rejected: matched_rules must list at least one rule from a guardrail_check block.",
        )
      }
      const cited: CitedRule[] = []
      for (const entry of matchedRules) {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
          return fail(
            "override rejected: every matched_rules entry must be an object with string protected_path, rule_text and source_memory_id.",
          )
        }
        const o = entry as Record<string, unknown>
        if (
          typeof o.protected_path !== "string" ||
          typeof o.rule_text !== "string" ||
          typeof o.source_memory_id !== "string"
        ) {
          return fail(
            "override rejected: every matched_rules entry must have string protected_path, rule_text and source_memory_id.",
          )
        }
        cited.push({
          protected_path: o.protected_path,
          rule_text: o.rule_text,
          source_memory_id: o.source_memory_id,
        })
      }

      // H140 (3): an anonymous override is not auditable.
      const trimmedAgentId = typeof agentId === "string" ? agentId.trim() : ""
      if (trimmedAgentId === "" || trimmedAgentId.toLowerCase() === "unknown") {
        return fail(
          'override rejected: agent_id must be a real, non-empty agent id (not "unknown").',
        )
      }

      try {
        // H140 (4): re-check the command against the CURRENT protection rules
        // with the same matching logic the check tool uses. An override is only
        // meaningful if the command would still be blocked right now.
        const recheck = await evaluateGuardrail(qdrantClient, cfg, "", command, {})
        // W34-Fund: the caller-supplied payload was previously confirmed by
        // protected_path alone — a fabricated matched_rules entry (real path,
        // invented source_memory_id/rule_text) was indistinguishable from a
        // server-verified rule. Confirm by ID (and rule_text) against the
        // re-check's own matches, not the caller's word.
        const recheckByIdText = new Map(
          recheck.matches.map((m) => [
            `${normalizePath(m.protectedPath)}\u0000${m.sourceId}\u0000${m.ruleText}`,
            m,
          ]),
        )
        const confirmedEntries = cited
          .map((c) =>
            recheckByIdText.get(
              `${normalizePath(c.protected_path)}\u0000${c.source_memory_id}\u0000${c.rule_text}`,
            ),
          )
          .filter((m): m is RuleMatch => m !== undefined)

        if (recheck.verdict !== "block" || confirmedEntries.length === 0) {
          return fail(
            "override rejected: command does not match a current guardrail block " +
              `(re-check produced ${String(recheck.verdict)} / different rules).`,
          )
        }

        // ClawHub audit 14.11.2026 (MCP07): a caller may only override a rule
        // it is allowed to SEE. Otherwise guessing a private rule's text would
        // confirm — and thereby disclose — it.
        const viewer = viewerRank(toolCallAccessLevel(cfg.accessLevel, toolCallId))
        const confirmed = confirmedEntries.filter(
          (match) => viewer >= ruleRank(match.accessLevel),
        )
        if (confirmed.length === 0) {
          return fail(
            "override rejected: the blocking rule is above this session's access level — "
              + "the owner has to record the override.",
          )
        }

        const overrideId = randomUUID()
        const auditText = `GUARDRAIL OVERRIDE: ${command} | Reasoning: ${trimmedReasoning} | Agent: ${trimmedAgentId}`
        const vector = await embedder.embed(auditText)

        // The audit record is a memory write too: it goes through the same
        // gate as every other point (lib/write-gate.ts).
        await writer.upsert(overrideId, vector, {
          content: auditText,
          category: "session",
          access_level: "private",
          guardrail_override: true,
          overridden_command: command,
          reasoning: trimmedReasoning,
          agent_id: trimmedAgentId,
          // Only rules the re-check confirmed right now, in the disclosed shape.
          matched_rules: confirmed.map(ruleMatchResponse),
          recheck_verdict: recheck.verdict,
          verified_at: new Date().toISOString(),
          timestamp: new Date().toISOString(),
        })

        return {
          content: [{ type: "text" as const, text: JSON.stringify({ status: "override_recorded", override_id: overrideId }) }],
        }
      } catch (exc) {
        log.warn(`Guardrail override failed: ${exc}`)
        return fail(String(exc))
      }
    },
  })
}