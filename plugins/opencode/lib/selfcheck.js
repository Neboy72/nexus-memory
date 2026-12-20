// The shared failure of all four existing plugins was silence: nothing said that
// recall had stopped working. This writes one small file the watcher can read.

import { writeFileSync, mkdirSync } from "node:fs"
import { dirname } from "node:path"

// A turn touches this file twice (recall and capture). Writing the same state
// again within this window adds nothing for a watcher and costs a sync write.
const THROTTLE_MS = 15000

export class SelfCheck {
  constructor(config, { throttleMs = THROTTLE_MS } = {}) {
    this.config = config
    this.throttleMs = throttleMs
    this.last = null
    this.lastKey = ""
    this.lastWriteAt = 0
    this.failures = 0
    this.recalls = 0
    this.captures = 0
  }

  noteRecall(ok, detail = "") {
    this.recalls += 1
    if (!ok) this.failures += 1
    this.write(ok ? "ok" : "recall-failed", detail)
  }

  noteCapture(ok, detail = "") {
    this.captures += 1
    if (!ok) this.failures += 1
    this.write(ok ? "ok" : "capture-failed", detail)
  }

  write(health, detail, { force = false } = {}) {
    const key = `${health}|${detail}`
    const now = Date.now()
    if (!force && key === this.lastKey && now - this.lastWriteAt < this.throttleMs) return
    const record = {
      harness: this.config.harness,
      baseUrl: this.config.baseUrl,
      health,
      detail,
      recalls: this.recalls,
      captures: this.captures,
      failures: this.failures,
      checkedAt: new Date(now).toISOString(),
    }
    this.last = record
    this.lastKey = key
    this.lastWriteAt = now
    try {
      mkdirSync(dirname(this.config.selfCheckFile), { recursive: true })
      writeFileSync(this.config.selfCheckFile, `${JSON.stringify(record, null, 2)}\n`, { mode: 0o600 })
    } catch {
      // A failed self-report must never break a turn.
    }
  }
}
