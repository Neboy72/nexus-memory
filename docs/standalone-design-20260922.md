# Design Sheet: Full Standalone Independence (v0.21 candidate)

As of: 22.09.2026, 20:10 · Status: AWAITING REVIEW
Baseline: ae37787 · OpenClaw 26/26 green · Pytest 1945 passed / 3 skipped / 0 failed

---

## Plain Terms (this section counts)

**What changes for you: NOTHING.** The butler (auto-injection) works exactly as today.
Nexus additionally gets a life of its own: it will run as its own service in the house,
starts on power-up by itself and lives even when no bot is awake right now.

**The two supreme laws (22.09.):**

1. **Nothing changes with the plugin.** Everything stays as before. At most it gets better.
   If even ONE thing gets worse: project abort. No workaround.
2. **The old install path keeps working.** Anyone who tells a bot "install Nexus"
   gets the same working path as today, without standalone infrastructure.

---

## Technical Plan

### What exists today (facts from the code)

- The plugins (Hermes, OpenClaw) talk DIRECTLY to Qdrant (localhost:6333), not via the
  MCP server. Their core value auto-injection depends on Qdrant, not on the server.
- The MCP server (`nexus-memory`, 15 tools) is the stdio path for Claude Code, Cursor
  and any MCP client.
- Qdrant runs as a Docker container. Embeddings: local HuggingFace model (Qwen3-Embedding) or explicitly named cloud provider (keys in .env).

### Component A: `nexus serve` (HTTP service)

- New mode in the existing server: `nexus-memory serve` starts MCP over Streamable HTTP
  instead of only stdio. Port **9122** (checked free; 9119 to 9121 are Hermes).
- stdio remains unchanged as a second path. Nothing is replaced.
- Health endpoint on 9122/healthz: reports Qdrant reachability, embedder status, version.

### Component B: launchd unit (service in the house)

- `ai.nexus.serve.plist` in ~/Library/LaunchAgents/ (pattern like ai.hermes.*).
- RunAtLoad + KeepAlive: starts at boot, comes back by itself after a crash.
- Log to ~/nexus-memory/logs/serve.log (rotation, max 5 MB).

### Component C: Own Fuel Chain (the fattest part)

- The consolidation daemon will run from the service itself, no longer from inside an
  agent. Multi-fuel (Ollama → OpenRouter → OpenAI-compatible) remains logically
  identical, only the starting location changes.
- The service reads the same .env as today. No new keys, no new config source.

### Component D: Plugin Contract (no rebuild!)

- Hermes and OpenClaw plugins stay AS THEY ARE: direct Qdrant access, unchanged.
- Their configuration gets at most ONE new optional field (health-check display),
  off by default. Behavior-wise: 1 to 1, proven by the test baseline.

### What will NOT be built

- No transport mandate: MCP stdio install (the old path) remains first-class documented
  and tested.
- No Qdrant migration, no collection change, no schema break.
- No auth build (that is Roadmap #2, comes separately afterwards).

### Proof Chain (acceptance, in this order)

1. Plugin regression: full suite (1945) + OpenClaw (26) green AFTER the rebuild, plus
   live counter-check: auto-injection in a real Hermes turn and OpenClaw turn, compared
   before/after. ONE regression = abort (law 1).
2. Old path: fresh test environment, bot-say install per AGENTS.md, works without
   the service. (law 2)
3. Kill test: stop the service → KeepAlive brings it back → health reports green again.
4. Acceptance: "Does Nexus run without Hermes touching it?" (ear test)

### Rollback

- The service is an ADDITION. Off = unload launchd unit, everything is as today.
- Before every step: git tag + Qdrant backup (sacred, as always).

### Who Builds

- Claude Code Workers (DeepSeek V4.1 Flash, localhost:11434) build components A to C
  each with a source requirement (decision-gate remains active). The agent reviews each
  component, replica container counter-check before every push.

### Time (estimate, no promise)

- A: 1 to 2 evenings · B: 1 evening · C: 1 to 2 evenings · proof chain: 1 to 2 evenings.
- A risk report comes from component C as soon as known, not at the end.
