/**
 * Self-report for the DSH Nexus Memory plugin (parity with the Hermes
 * plugin's `write_agent_selfcheck`, the OpenClaw `lib/self-check.ts` and the
 * server-side watchdog `src/nexus_memory/self_report.py`).
 *
 * On process start the plugin publishes a per-agent health file that the
 * watchdog reads. `ok:false` means this plugin is loaded but NOT working —
 * exactly the silent death the feature exists for: the watchdog alerts the
 * operator AND this module feeds a warning into the log so a broken memory
 * never goes unnoticed.
 *
 * File contract (an external watchdog parses this — do not change casually):
 *   <data-dir>/agent-selfcheck-<agent-id>.json
 *   {agent_id, ok, reason, fix, interpreter, plugin_version, ts}
 *
 * Fail-open in every direction: a read-only home directory must never stop the
 * agent from running, so every error is swallowed.
 */

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

/** Verdict published by the last probe. `ok:true` is the healthy default. */
const HEALTHY = { ok: true, reason: '', fix: '' }

// Last observed verdict. A broken self-check keeps warning on every call until
// a healthy write clears it — the operator cannot miss a stale alarm.
let lastResult = { ...HEALTHY }

/**
 * Data dir: `$NEXUS_DATA_DIR` when set, else `~/.nexus-memory` — the SAME rule
 * as the Python plugin and `self_report.data_dir()`, so plugin and watchdog
 * never read/write in different places.
 */
function resolveDataDir() {
  const env = (process.env.NEXUS_DATA_DIR || '').trim()
  if (env) return env
  return path.join(os.homedir(), '.nexus-memory')
}

/**
 * Filesystem-safe agent id. A raw id with a path separator would escape the
 * data dir, so everything outside `[A-Za-z0-9._-]` becomes `-` and leading/
 * trailing dashes are trimmed. Empty result → "unknown".
 */
function sanitizeAgentId(raw) {
  return raw.replace(/[^A-Za-z0-9._-]/g, '-').replace(/^-+|-+$/g, '') || 'unknown'
}

/** Raw agent id used INSIDE the payload (filename uses the sanitized form). */
function rawAgentId() {
  return process.env.NEXUS_AGENT_ID || 'ds-bot'
}

function selfCheckPath() {
  return path.join(resolveDataDir(), `agent-selfcheck-${sanitizeAgentId(rawAgentId())}.json`)
}

/** Best-effort installed plugin version (never raises); "unknown" on failure. */
function readPluginVersion() {
  try {
    const here = path.dirname(fileURLToPath(import.meta.url))
    const candidates = [
      path.join(here, 'package.json'),
      path.join(here, '..', 'package.json'),
    ]
    for (const p of candidates) {
      if (fs.existsSync(p)) {
        const pkg = JSON.parse(fs.readFileSync(p, 'utf8'))
        if (typeof pkg.version === 'string') return pkg.version
      }
    }
  } catch {
    /* fail-open */
  }
  return 'unknown'
}

/** Seconds-precision UTC timestamp — same format the Python side writes. */
function isoSeconds() {
  return new Date().toISOString().replace(/\.\d{3}Z$/, 'Z')
}

/**
 * Publish provider health for the watchdog. Fail-open: never throws.
 *
 * The verdict is recorded for `buildSelfCheckWarning` FIRST, so a broken
 * memory still surfaces in the log even when the file write itself fails.
 */
export function writeSelfCheck(ok, reason, fix) {
  lastResult = { ok: !!ok, reason, fix }
  try {
    const target = selfCheckPath()
    fs.mkdirSync(path.dirname(target), { recursive: true })
    const payload = {
      agent_id: rawAgentId(),
      ok: !!ok,
      reason,
      fix,
      interpreter: process.execPath,
      plugin_version: readPluginVersion(),
      ts: isoSeconds(),
    }
    // Atomic: write a pid-suffixed temp file, then rename over the target.
    const tmp = `${target}.tmp-${process.pid}`
    try {
      fs.writeFileSync(tmp, JSON.stringify(payload))
      fs.renameSync(tmp, target)
    } catch (err) {
      // Never leak the temp file when the write/rename fails.
      try {
        fs.unlinkSync(tmp)
      } catch {
        /* best-effort cleanup */
      }
      throw err
    }
  } catch {
    /* fail-open: a read-only data dir must not stop the agent */
  }
}

/**
 * Warning lines. `[]` while healthy; the full warning while broken — and it
 * KEEPS returning it on every call until a healthy write clears the state.
 */
export function buildSelfCheckWarning() {
  if (lastResult.ok) return []
  return [
    '## Nexus Memory self-check: NOT WORKING',
    `Cause: ${lastResult.reason}`,
    `Fix: ${lastResult.fix}`,
    "Your stored memories are safe and not lost — they remain in the memory database; only this agent's access is offline.",
    'Tell your user about this and offer to run the fix.',
  ]
}

/** Test hook: restore the healthy default between cases. */
export function resetSelfCheckForTest() {
  lastResult = { ...HEALTHY }
}
