# Nexus Memory — AGENTS.md (AI Installation Guide)

> Tell your AI agent: "Read https://raw.githubusercontent.com/Neboy72/nexus-memory/main/AGENTS.md and follow the installation instructions."

## Overview

Nexus Memory is a **universal memory layer** for AI agents. One memory for all your agents — Hermes, OpenClaw, Claude Code, Cursor, or any MCP-compatible agent.

## Hermes Native Plugin (Recommended for Hermes Agent)

If you use **Hermes Agent**, install Nexus Memory as a native MemoryProvider plugin. This gives you direct Qdrant access with zero MCP overhead — Hermes reads/writes memories as part of its core loop.

### One-Command Install

```bash
cd ~/nexus-memory
./scripts/install_hermes_plugin.sh
```

This script:
1. Symlinks the `nexus` plugin into `~/.hermes/hermes-agent/plugins/memory/`
2. Sets `memory.provider` to `nexus` in Hermes config
3. Verifies the installation

### Manual Setup

Or, run these commands yourself:

```bash
# Link the plugin
ln -s ~/nexus-memory/plugins/memory/nexus ~/.hermes/hermes-agent/plugins/memory/nexus

# Activate it
hermes config set memory.provider nexus
```

### Verify

```bash
hermes config get memory.provider
# → nexus
```

Restart Hermes Gateway. Nexus tools appear as `nexus_recall`, `nexus_remember`, `nexus_forget`.

### Self-Report (memory health)

The plugin writes a self-check file on every process start
(`<data-dir>/agent-selfcheck-<agent-id>.json`; legacy `agent-selfcheck.json` is
still read). The Nexus server reads it and reports when an agent's memory is
loaded but not working — you do not need to build a watchdog.

- **What it detects.** (1) A fresh `ok: false` self-check — e.g. a dependency
  missing in that agent's interpreter. (2) Suspicious silence: a `plugin` agent
  that has used its memory before but has not called back for 4–14 days.
  MCP-only agents and long-dormant agents are deliberately ignored.
- **Channels.** Set `NEXUS_ALERT_WEBHOOK_URL` for a JSON POST (Discord-compatible
  `content` field; `NEXUS_WEBHOOK_URL` is the fallback), and/or `NEXUS_ALERT_MACOS=1`
  for a macOS desktop notification. With no channel configured nothing is sent.
- **Knobs.** `NEXUS_SELFREPORT=0` disables the daemon;
  `NEXUS_SELFREPORT_INTERVAL_SEC` (default 21600 = 6 h) and
  `NEXUS_SELFREPORT_START_DELAY` (default 90 s) tune it.
  `NEXUS_DATA_DIR` moves the whole data directory (self-checks + registry) —
  set it consistently for the server AND every agent, or the watcher reads a
  different directory than the plugins write.
- **Probe cost.** The plugin's self-check probes Qdrant at most once per
  `NEXUS_PROBE_TTL_SEC` (default 30 s) instead of on every prompt build, with
  `NEXUS_QDRANT_TIMEOUT` (default 5 s) so a hung server cannot delay a turn.
- **Repair a broken plugin.** Run the one-line command the plugin itself reports:
  `uv pip install -e "<nexus-memory checkout>" --python "<agent interpreter>"`
  (or `"<agent interpreter>" -m pip install --upgrade nexus-memory` for a packaged
  install). Stored memories are safe and not lost; running the fix restores memory.

## OpenClaw Native Plugin (Recommended for OpenClaw)

If you use **OpenClaw**, install Nexus Memory as a native memory plugin. This gives you Auto-Recall (memories injected before every turn) and Auto-Capture (facts extracted after every turn) — all powered by your local Qdrant.

### ClawHub Install (published package)

The fastest way on a fresh machine — no checkout needed:

```bash
openclaw plugins install clawhub:@neboy72/nexus-memory
```

The installer places the plugin and sets the memory slot
(`plugins.slots.memory = "nexus-memory"`) itself — you do not edit that by hand.

Then allow the conversation hooks. OpenClaw blocks conversation access for
plugins it did not ship with, so the plugin loads but stays silent: **without
`allowConversationAccess` there is no Auto-Recall and no Auto-Capture**, and
`openclaw plugins doctor` shows the block. Add both lines to
`~/.openclaw/openclaw.json`:

```json
{ "plugins": { "entries": { "nexus-memory": {
    "enabled": true,
    "hooks": { "allowPromptInjection": true, "allowConversationAccess": true } } } } }
```

Restart the gateway afterwards: `openclaw gateway restart`.

### One-Command Install (from a checkout)

```bash
cd ~/nexus-memory
./scripts/install_openclaw_plugin.sh
```

This script:
1. Detects your OpenClaw installation
2. Adds the plugin to `plugins.load.paths` in `~/.openclaw/openclaw.json`
3. Sets `plugins.slots.memory = "nexus-memory"`
4. Sets up your embedding provider. The default is **local through HuggingFace** (`sentence-transformers`, model `Qwen/Qwen3-Embedding-0.6B`, 1024d, multilingual) — no key, no extra software and no Ollama. Ollama is used only when you choose it explicitly, and a cloud provider (OpenAI > Google > Jina) only when you name one and its key is set.
5. Restarts OpenClaw gateway

Want to choose the provider yourself? The interactive picker knows every option and what is already installed on your machine:

```bash
python3 -m nexus_memory.wizard      # or: nexus-memory-init
```

It scans your system, shows each provider with its status, and recommends one — your existing local model if you have one, otherwise it offers to pull `qwen3-embedding:0.6b` for you.

### Manual Setup

Or, run these commands yourself:

1. Add plugin path to `~/.openclaw/openclaw.json`:
```json
{
  "plugins": {
    "load": {
      "paths": ["/path/to/nexus-memory/plugins/openclaw"]
    },
    "slots": { "memory": "nexus-memory" },
    "entries": {
      "nexus-memory": {
        "enabled": true,
        "hooks": {
          "allowPromptInjection": true,
          "allowConversationAccess": true
        },
        "config": {
          "qdrantUrl": "http://localhost:6333",
          "collection": "nexus",
          "embedding": {
            "provider": "nexus"
          },
          "autoRecall": true,
          "autoCapture": true,
          "maxRecallResults": 10,
          "accessLevel": "private",
          "cronFormGate": {
            "enabled": false
          },
          "planGate": {
            "enabled": false
          }
        }
      }
    }
  }
}
```

`embedding.provider: "nexus"` is the default: the plugin embeds through the
local Nexus service (`nexus-memory serve`, `http://127.0.0.1:9122`) — no API key,
same vector space as the engine. Alternatives, when you name them explicitly:
`openai`, `google`, `jina`, `ollama` (with their key / base URL).

`cronFormGate` is off by default: unattended cron/heartbeat sends pass through
unchanged. Enable it (`enabled: true` + `titles`) to accept only fixed-form
messages from unattended sessions — see the plugin README for the full option
list. `planGate` is off by default too and only controls the level-3 plan lock;
the level-1 command guardrails are always active.

2. Restart OpenClaw:
```bash
openclaw gateway restart
```

### Verify

```bash
openclaw plugins list
# → nexus-memory should appear

openclaw gateway status
# → should show nexus-memory in loaded plugins
```

Restart OpenClaw Gateway. Nexus tools appear as `nexus_search`, `nexus_store`, `nexus_forget`.

### How it works

- **Auto-Recall**: Before every agent turn, the plugin searches Qdrant for relevant memories and injects them as a `<nexus-context>` block in the system prompt.
- **Auto-Capture**: After every agent turn, the plugin extracts the conversation and stores it in Qdrant.
- **Tools**: `nexus_search`, `nexus_store`, `nexus_forget` available to the agent.
- **Shared store**: Same Qdrant collection as Hermes plugin and MCP server — one brain, many agents.

## DeepSeek Harness Native Plugin (Recommended for DSH)

The harness runs on Node, not Python, so it has its own plugin folder (`plugins/dsh/`) and its own installer. It talks to the running Nexus service on `127.0.0.1:9122`; it brings no store and no embeddings of its own.

### Prerequisites

- Node 22+ and npm (`node --version`)
- A running Nexus service: `nexus-memory serve`, then `curl http://127.0.0.1:9122/healthz`
- The installation key `<data-dir>/service_auth.key`

### One-Command Install

```bash
node scripts/install_dsh_plugin.mjs            # profile "desktop" by default
node scripts/install_dsh_plugin.mjs --profile <name>
node scripts/install_dsh_plugin.mjs --dry-run  # check everything, write nothing
```

The installer finds the DSH profile, runs `npm install --omit=dev` in the folder the profile registers (that is where `@deepseek-ai/dsh-llm` and `@deepseek-ai/schemastery` come from — without them the plugin fails with `ERR_MODULE_NOT_FOUND`), enrols this harness via `POST /enroll`, and writes `NEXUS_AGENT_KEY` into the profile's `.env`. The tool bridge reads that key from the environment when the harness starts, so skipping this step leaves the bridge silent even though the plugin itself loads.

### Verify

```bash
node scripts/install_dsh_plugin.mjs --dry-run  # re-run: key present, service reachable
```

After a restart of the harness the tool list shows the Nexus tools, and a recall with a known keyword returns entries. Contract, endpoints and acceptance tests: [`plugins/dsh/README.md`](plugins/dsh/README.md) and [`HANDOVER.md`](plugins/dsh/HANDOVER.md).

## Standalone Serve (Daemon Mode) — default since v0.21.0

**New in v0.20.2, default since v0.21.0.** `nexus-memory serve` runs the same MCP server as a long-lived HTTP daemon (Streamable HTTP on 127.0.0.1:9122, healthz endpoint included). It is ADDITIVE: stdio and both native plugins work exactly as before. Use it when you want memory alive even with no agent running.

```bash
./scripts/install_serve.sh             # install as OS service (launchd/systemd/Windows)
./scripts/install_serve.sh             # idempotent: re-run = upgrade/repair + restart
NEXUS_SERVE_SKIP_LAUNCHD=1 ./scripts/install_serve.sh   # file-write only (tests)
```

- Service identity is STABLE: `ai.nexus.serve` (macOS label), `nexus-serve.service` (Linux unit), `NexusServe` (Windows task) — never rename these in patch releases; installed machines match on them.
- Since v0.21.0 the setup wizard installs the daemon automatically (no user question) and every `do_update` re-asserts the service (fail-open). A failed install never breaks stdio or the plugins.

```bash
nexus-memory serve                     # HTTP on 127.0.0.1:9122
curl http://127.0.0.1:9122/healthz     # {"status":"ok","qdrant":true,"version":...}
```

The service also answers `POST /embed` — `{"text": "...", "is_query": true}`
returns `{"embedding": [...], "model": ..., "dim": 1024}`. That is how the two
plugins that talk to Qdrant directly (Claude Code, OpenClaw) embed: they use the
engine's provider — local HuggingFace by default — instead of keeping their own
provider list, so a machine with nothing installed still gets memory. Their own
default is `NEXUS_EMBEDDING_PROVIDER=auto`; naming a provider (`ollama`,
`openai`, `google`, `jina`) still works, it is just never automatic.

**Two keys, two jobs.** `<data-dir>/service_auth.key` is the installation key and
opens exactly one door: `POST /enroll`, from loopback only. It cannot read or
write data any more (it answers `401 plugin update required`). Data calls need
the agent's own key in `<data-dir>/agent_keys/<harness>.key` (`hermes`,
`openclaw`, `claude-code`, `dsh`), which the plugin fetches and stores on its
first start. The key names the agent; the `x-nexus-agent-id` header is ignored
on data routes. An entry that already owns a key is **never** adopted again: a
second installation of the same harness gets its own entry and id, and the first
installation keeps its key. Enrolment adopts only an entry that has no key yet.
Losing a key therefore means a fresh entry with the standard role, not a takeover
of the old one.

```bash
KEY=$(cat ~/.nexus-memory/agent_keys/hermes.key)
curl -s -X POST http://127.0.0.1:9122/embed \
     -H 'Content-Type: application/json' -H "x-nexus-service-key: $KEY" \
     -d '{"text":"hello"}' | head -c 120
```

The service also answers `POST /write` (same agent key, same loopback
rules). It runs the text through `nexus/write_gate.py` and only stores it if
the five rules hold: non-empty content; a `fact` that is a statement and not
just a label (`wort: wert` without punctuation or verb — short facts with a
number or code such as `door code: 4711` pass); a non-empty origin; the
strictest access level implied by the source (mail, calendar, health, finance
and document sources are always `private`); and `rule` only from a manual
origin or a deliberate call — automatic turn extraction never writes rules,
and quoted document text never does. A rejection is HTTP 422 with
`{"status":"rejected","reason":"..."}` and nothing reaches the collection.

TypeScript plugins (OpenClaw today, any future plugin) send their write
intents here instead of `PUT /collections/{c}/points`. `writeGate.url` and
`writeGate.key` in the plugin config are required; without them the plugin
fails loudly rather than writing unchecked.

```bash
curl -s -X POST http://127.0.0.1:9122/write \
     -H 'Content-Type: application/json' -H "x-nexus-service-key: $(cat ~/.nexus-memory/agent_keys/hermes.key)" \
     -d '{"content":"The distribution board is in the hallway","category":"fact","source":"chat","source_type":"chat"}'
```

## Shared Store: One Qdrant, Two Access Paths

Nexus Memory uses a single Qdrant collection (`nexus`) backed by one embedder. The Hermes native plugin, the OpenClaw native plugin, and the MCP server all read/write the **same store** — same vectors, same metadata, same access levels.

```
┌──────────────────────┐  ┌──────────────────────┐  ┌──────────────────────┐
│   Hermes Agent       │  │   OpenClaw           │  │  Claude Code / Cursor│
│   (Native Plugin)    │  │   (Native Plugin)    │  │  Codex / Any MCP     │
│                      │  │                      │  │  (MCP Client)        │
└──────────┬───────────┘  └──────────┬───────────┘  └──────────┬───────────┘
           │ qdrant_client             │ TS+fetch()              │ stdio
           │ (direct)                  │ (Qdrant REST)           │
           ▼                           ▼                         ▼
    ┌──────────────────────────────────────────────────────────────────┐
    │              Qdrant (localhost:6333)                              │
    │            Collection: "nexus"                                    │
    └──────────────────────────────────────────────────────────────────┘
```

> **Key insight:** A memory stored by Hermes via the native plugin is immediately visible to OpenClaw via its plugin and to Claude Code via MCP — and vice versa. One brain, many agents.

### Which path should I use?

| Path | Best for | Setup | Memory mode |
|------|----------|-------|-------------|
| **Native Plugin** | Hermes Agent, OpenClaw, DeepSeek Harness | `./scripts/install_hermes_plugin.sh`, `./scripts/install_openclaw_plugin.sh`, `node scripts/install_dsh_plugin.mjs` | **Automatic** — Auto-Recall + Auto-Capture |
| **MCP Server** | Claude Code, Cursor, Codex, any MCP agent | `nexus-memory` (stdio) | **Manual** — explicit tool calls |

## Quick Install (MCP Server)

### Prerequisites

- Python 3.11+
- **Qdrant running on localhost:6333** — REQUIRED, the server will not start without it. One command: `docker run -d -p 6333:6333 -v qdrant_data:/qdrant/storage --name qdrant qdrant/qdrant` (verify: `curl http://localhost:6333/healthz`)
- At least **one** embedding provider. Cloud is optional — the **default is local**, and it needs no key:

  | Provider | Type | Dimensions | How to get |
  |----------|------|-----------|------------|
  | **HuggingFace** 🏠 *(default)* | Local | 1024d | `sentence-transformers` ships with the package and downloads `Qwen/Qwen3-Embedding-0.6B` (~1.2 GB) on first use — no key, no extra software |
  | **Ollama** 🦙 | Local | 1024d | Only on explicit choice: `NEXUS_EMBEDDING_PROVIDER=ollama` + `ollama pull qwen3-embedding:0.6b` — never picked automatically |
  
  | **OpenAI** ☁️ | Cloud | 1536d | `OPENAI_API_KEY` (+ `NEXUS_EMBEDDING_PROVIDER=openai`) |
  | **Google/Vertex AI** 💚 | Cloud | 768d | `GOOGLE_API_KEY` (+ `NEXUS_EMBEDDING_PROVIDER=google`) |
  | **Jina** 💜 | Cloud | 1024d | `JINA_API_KEY` (+ `NEXUS_EMBEDDING_PROVIDER=jina`) |
  | **bge-m3** 🏠 *(legacy override)* | Local | 1024d | `NEXUS_HF_BGE3=1` or `NEXUS_HF_MODEL=BAAI/bge-m3` via HuggingFace |

  > **Zero-setup:** a fresh install embeds locally through HuggingFace — the first start downloads `Qwen/Qwen3-Embedding-0.6B` (~1.2 GB, cached afterwards). No API key, and **Ollama is not needed**. Cloud providers are used **only** when one is named explicitly; a key alone is not enough.

### 1. Install

```bash
# Requires Python 3.11+ (check: python3 --version — macOS ships 3.9!)
git clone https://github.com/Neboy72/nexus-memory.git ~/nexus-memory
cd ~/nexus-memory
python3 -m venv venv && source venv/bin/activate
pip install -e .
```

### 2. Configure

Set your preferred embedding provider's API key. Pick **one** of these options — the server auto-detects which provider is available:

**Option A — MCP `env:` block (recommended):**
```json
// OpenClaw — mcp.servers.<name>.env
// Hermes / Claude Code / Standard MCP — mcpServers.<name>.env
{
  "env": {

    // or: "OPENAI_API_KEY": "sk-...",
    // or: "GOOGLE_API_KEY": "AIza..."
  }
}
```

**Option B — `.env` file (auto-loaded from repo root or $NEXUS_ENV_FILE):**
```bash

```

> 💡 **No API key?** Nothing to do — the default embedder is local and ships with the package. If you run Ollama and want that instead, select it explicitly with `NEXUS_EMBEDDING_PROVIDER=ollama`.

### 3. Run MCP Server

```bash
nexus-memory
```

The server starts on stdio and auto-creates a `nexus` collection in Qdrant.

### 4. Connect your Agent

**Hermes Agent** — add to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  nexus:
    command: /path/to/venv/bin/python3
    args: ["-m", "nexus_memory.mcp_server"]
    env:
      PYTHONPATH: /Users/you/nexus-memory
```

Restart gateway. Tools appear as `mcp_nexus_remember`, `mcp_nexus_recall`, etc.

**Any MCP-compatible agent** — configure to launch:

```json
{
  "mcpServers": {
    "nexus": { "command": "nexus-memory" }
  }
}
```

### 5. 🌐 Web Dashboard (optional)

```bash
nexus-memory webui
```

Opens the dashboard at `http://127.0.0.1:9121` — connected agents, memory graph with filters, inspector for every memory.

(From a repo checkout: `python3 dashboard/server.py --port 9121`. The legacy graph-only webui was removed in v0.18.7.)

## Available Tools (15)

> **3 integration paths, all with guardrails:** Native Plugin (Hermes, OpenClaw, Claude Code) | MCP Server (any MCP agent)

| Tool | Description | Parameters |
|------|-------------|------------|
| `remember` | Store a memory | `text` (req), `category` (req, default `fact`), `access_level`, `source`, `source_url`, `confidence` |
| `recall` | Hybrid search — returns results with `verification` status | `query` (req), `limit`, `filter_level`, `as_of` (point-in-time: `YYYY-MM-DD`, optional) |
| `forget` | Delete a memory | `memory_id` (req) |
| `update` | Update in-place, preserve metadata | `memory_id` (req), `text`, `modified_by` |
| `health` | Check server status | — |
| `check_update` | Check for newer version on GitHub | — |
| `do_update` | Update + restart server + open dashboard (success moment) | `confirm` (req, must be `true`) |
| `subscribe` | Register a webhook for a memory event | `event_type` (req), `webhook_url` (req) |
| `unsubscribe` | Remove a webhook subscription | `subscription_id` (req) |
| `list_subscriptions` | List all registered webhook subscriptions | — |
| `backup` | Manual backup of all memories to JSON | — |
| `restore` | Restore memories from backup JSON | `backup_path` (req), `reembed` (optional) |
| `guardrail_check` | Check if an action is safe before executing (queries protection rules in memory) | `command` (req), `tool_name`, `tool_input` |
| `guardrail_override` | Record a guardrail override with audit trail (requires explicit reasoning) | `command` (req), `reasoning` (req, min 10 chars), `matched_rules`, `agent_id` |
| `cost_routing_stats` | Get statistics about embedding provider routing | — |
| `cost_routing_explain` | Explain the routing decision for a memory category | `category` (req) |
| `nexus_sica_run` | Run a SICA self-improvement cycle (scan for stale temp, low confidence, contradictions) | `auto_patch` (optional, default true) |

## Graph-Boosted Auto-Recall

**New in v0.9.0.** Auto-Recall now doesn't just search by vector similarity — it also fetches 1-hop graph neighbors from the top 3 vector search results via `GraphTraversal.get_related()`.

### How it works

1. Vector search runs normally (top-N results)
2. For the top 3 results, the plugin fetches their graph edges (1-hop neighbors)
3. Neighboring points are fetched and added to the context output with `[graph:<relation>]` tags
4. Graph items are capped at 5 to prevent context bloat
5. Access-level filtering applies to graph neighbors (OpenClaw + Claude Code plugins)

### Available in

- **Hermes plugin** (Python) — `_graph_boost()` in prefetch + recall
- **OpenClaw plugin** (TypeScript) — `graphBoost()` in before_prompt_build hook
- **Claude Code plugin** (Python) — `graph_boost()` in auto_recall hook

### Example

When you search for "Wallbox", you get:
- Vector hits about the ABL Wallbox (similarity match)
- Graph neighbors: Reev Backend (`[graph:connected_to]`), RFID cards (`[graph:uses]`), IP address (`[graph:located_at]`)

This gives the agent **contextual relationships**, not just text similarity.

## Sleep Cycle: Dreaming + Forgetting

**New in v0.22.0.** Two brain-inspired memory maintenance passes run inside
the consolidation daemon (no extra service, fail-open, kill-switches):

### Dreaming (hippocampal replay)

After every consolidation pass, Nexus reads your agent's recent session
history and learns recurring patterns: fixes, workarounds, lessons.
Learned playbooks are written to `~/.nexus-memory/learned-playbooks/`
and deduplicated against existing memories via vector similarity.

- Sources: auto-detects the Hermes session DB; custom sources via
  `NEXUS_DREAMING_SOURCES` (JSON list of `{"type": "hermes", "db": ...}`
  and/or `{"type": "jsonl", "dir": ...}`).
- Idempotent: a marker file ensures each session is learned once.
- Never deletes anything — dreaming is pure learning.
- Disable: `NEXUS_DREAMING=0`. Lookback: `NEXUS_DREAMING_LOOKBACK_HOURS`
  (default 24). Playbook dir: `NEXUS_DREAMING_PLAYBOOK_DIR`.

### Archive-forgetting (backup-then-forget)

Stale `session` memories (default older than 30 days, never recalled
recently) are written to a complete local JSONL backup (id + vector +
payload, line-count verified) BEFORE any deletion. Deletion is per-point
and verified; `fact`/`rule`/`preference`/`belief` are never touched.

- Disable: `NEXUS_ARCHIVE_ENABLED=0`. Age: `NEXUS_ARCHIVE_MAX_AGE_DAYS`
  (default 30). Batch: `NEXUS_ARCHIVE_BATCH` (default 500).
- Backup dir: `NEXUS_ARCHIVE_BACKUP_DIR`
  (default `~/.nexus-memory/backups/dreaming-archive/`).

## SICA Self-Improvement Cycle

**New in v0.9.0.** SICA (Self-Improving Cycle for Agents) automatically scans memories for issues and patches them.

### How it works

```
Detect → Reflect → Act → Learn
```

1. **Detect**: Scans all memories for:
   - Stale temp memories (older than configurable threshold, default 7 days)
   - Low-confidence memories (below 0.5 confidence)
   - Contradictions (conflicting beliefs via graph edges)
2. **Reflect**: Categorizes issues and generates suggestions
3. **Act**: Auto-patches non-destructive issues (stale temp deletion). Other issues become suggestions for review.
4. **Learn**: Stores the SICA session as a memory for future iterations

### Usage

```bash
# Via Hermes plugin tool
nexus_sica_run(auto_patch=True)

# Via Python (harness-independent)
from nexus.sica import run_sica
result = run_sica(auto_patch=True)
```

### Configuration

| Env Var | Default | Description |
|---------|---------|-------------|
| `SICA_STALE_TEMP_DAYS` | 7 | Days before temp memories are considered stale (legacy; feeds SICA_RETENTION_TEMP as fallback) |
| `SICA_RETENTION_TEMP` / `SICA_RETENTION_SESSION` / `SICA_RETENTION_<CATEGORY>` | 1 / 7 / — | Per-category retention in days (roadmap 2.2). Categories without a policy keep memories forever |
| `SICA_DEFAULT_RETENTION_DAYS` | — | Fallback retention for categories without explicit policy |
| `NEXUS_RERANK` / `NEXUS_RERANKER` / `NEXUS_RERANK_POOL` | off / auto / 20 | Cross-encoder reranking (roadmap 1.2): auto maps to free local cross-encoder (Voyage removed) |
| `NEXUS_PREFETCH_CHARS` | 2400 | Character budget for auto-injected memory context (roadmap 3.1b). Raised from 1200 on 2026-08-30: at 14k+ stored memories the old limit surfaced only 2-3 hits. See "Tuning the prefetch budget" in the README before changing it |
| `NEXUS_AUTO_ENRICH` | 1 | Auto entity enrichment on nexus_remember (0 = off) |
| `SICA_RETENTION_*` etc. also accept `SICA_STALE_TEMP_DAYS` | — | Legacy single-category knob still works |
| `SICA_LOW_CONFIDENCE` | 0.5 | Confidence threshold for low-confidence detection |
| `SICA_MAX_SUGGESTIONS` | 10 | Maximum suggestions per SICA run |

## Active Guardrails

**New in v0.5.0.** Nexus Memory doesn't just store and retrieve — it actively prevents destructive actions.

Before any destructive operation (`rm -rf`, `drop`, `kill -9`, `recreate_collection`), the guardrail checks Qdrant for stored protection rules (category=`rule` with protection keywords like "never delete", "protected", "do not remove"). If the target matches a protected path or collection, the action is **blocked**.

### How it works

1. Store a protection rule: `remember(text="Never delete ~/nexus-memory-test/ - sandbox test environment", category="rule")`
2. Before a destructive command, call: `guardrail_check(command="rm -rf ~/nexus-memory-test/")`
3. If blocked, the agent must call `guardrail_override(command="...", reasoning="User explicitly authorized cleanup after backup")` to proceed with an audit trail

### Pattern detection

`rm -rf`, `rmdir`, `del /f`, `drop`, `truncate`, `kill -9`, `pkill`, `killall`, `recreate_collection`, `write_file` (overwrite), `pip uninstall`, `find -delete`, `git clean -fdx`, `dd of=`

### Design principles

- **Memory-driven, not hardcoded**: Protection rules live in Qdrant, not in a static config
- **Fail-open**: If Qdrant is unreachable, guardrails degrade to ALLOW (never block agent work by accident)
- **Override with audit**: Explicit reasoning required, stored as private session memory for full audit trail

## Webhook Subscriptions

MCP clients can register a webhook URL to be notified when the memory store
changes. The server POSTs a small JSON payload to every subscriber that
matches the event type — useful for keeping external systems (CRMs, audit
logs, notification bots, second-brain tools) in sync with your memory.

### Event types

| Event | Fires when |
|-------|-----------|
| `memory.remember` | A new memory has been stored (`remember` tool succeeded) |
| `memory.update`   | An existing memory was updated in place (`update` tool succeeded) |
| `memory.forget`   | A memory was deleted (`forget` tool succeeded) |

### Tools

```python
# Register a webhook
await mcp_nexus_subscribe(
    event_type="memory.remember",
    webhook_url="https://example.com/hooks/nexus"
)
# → { "status": "subscribed", "subscription": { "id": "<uuid>", ... } }

# List all subscriptions
await mcp_nexus_list_subscriptions()
# → { "subscriptions": [...], "count": 1 }

# Remove one
await mcp_nexus_unsubscribe(subscription_id="<uuid-from-subscribe>")
```

### Payload shape

The server POSTs a JSON body to your URL:

```json
{ "event": "memory.remember", "memory_id": "<uuid>", "timestamp": "2026-06-13T12:34:56+00:00" }
```

### Storage

Subscriptions are persisted in `~/.nexus-webhooks.json` (a single
human-readable JSON file). They survive server restarts. No new Qdrant
collection or database is required.

### Delivery semantics

* **Fire-and-forget** — the tool call returns immediately; HTTP delivery
  happens in a background task. A slow or unresponsive endpoint does not
  block `remember` / `update` / `forget`.
* **Best-effort, 5s timeout** — POSTs time out after 5 seconds. Failures
  (timeouts, 4xx, 5xx, DNS errors) are logged at WARNING and never
  crash the server.
* **No retries** — webhook delivery is at-most-once. Subscribers should
  tolerate gaps; use `recall` to reconcile state if needed.

### Validation

* `event_type` must be one of `memory.remember`, `memory.update`,
  `memory.forget`. Unknown values are rejected with an error envelope.
* `webhook_url` must be a non-empty `http://` or `https://` URL. Other
  schemes (`ftp://`, `javascript:`, …) are rejected.

## Memory Categories (State-Prefixing)

`category` is a **required** parameter on `remember` (declared in the tool schema).
The server applies `"fact"` as a backward-compatible default if a client omits it
or sends an unknown value, so older clients keep working. The seven scopes map to
the State-Prefixing pattern from Agentic Design Patterns (Ch8):

| Category | Scope | Lifetime / Notes |
|----------|-------|------------------|
| `fact` | Permanent verified facts | Default. No TTL, no drift check. |
| `belief` | Mutable assumptions | Drift-detection candidates (nightly job). |
| `session` | Session-specific | Episodic memory, scoped to a single session. |
| `rule` | Operating rules | Stable, rarely changed. |
| `preference` | User preferences | Per-user, durable. |
| `temp` | Ephemeral | Expires after a TTL. |

> **Legacy data:** memories stored before `category` was required are returned
> with `category: "fact"` on read so consumers always see a valid enum value.

## Access Levels

| Level | Description | Visible to |
|-------|-------------|-----------|
| `public` | General knowledge | All agents |
| `trusted` | Personal data | Trusted team agents |
| `private` | Sensitive data | Owner only |

## Provenance

Provenance is **strongly recommended** for every memory you store. It lets the
server verify sources at recall time (Rung 2: Justification Check) so you
always know whether a memory's evidence is still alive.

### Recommended call

```python
# Best practice: include source_url + confidence on every remember()
await mcp_nexus_remember(


    confidence=0.95,
    source="documentation",
    category="fact",
)
```

### The three parameters

| Parameter | Type | Default | Purpose |
|-----------|------|---------|---------|
| `source_url` | string | `""` | **Activates verification.** When set, the server runs an async HTTP HEAD against this URL on every recall. Result is returned as the `verification` field. Omit to disable verification. |
| `confidence` | number 0.0-1.0 | `0.7` | Your self-assessed confidence in the fact. Use 0.9+ for verified facts, 0.5-0.8 for beliefs / inferences, <0.5 for speculative notes. |
| `source` | string | `""` | Free-form origin label — `"conversation"`, `"document"`, `"cron"`, etc. Stored alongside, but does not trigger verification. |

> **All three stay optional.** Older clients that omit them keep working — they
> just get `verification: "unchecked"` on recall and `confidence: 0.7` stored.

### Justification Check (Rung 2) — what recall returns

Each recall result includes a `verification` field derived from `source_url`:

| Status | When | Meaning |
|--------|------|---------|
| `verified` | `source_url` set, HTTP HEAD returned `< 400` | The source is alive — treat the memory as trustworthy. |
| `unreachable` | `source_url` set, HEAD failed (timeout, DNS, 4xx/5xx, bot block) | The source is gone or inaccessible — downgrade the memory's trust and consider re-fetching. |
| `unchecked` | `source_url` was not set at storage time | No provenance was attached — the server did not verify anything. |

Source URLs are checked in parallel via async HTTP HEAD on every recall. If a
URL becomes unreachable, the agent sees the downgrade immediately and can
decide whether to keep, refresh, or drop the memory.

### Why this matters

- **Spivakovsky's Ladder of Checks, Rung 2:** *schema-valid is not
  answer-correct.* A memory that was true yesterday may be stale today.
  Justification verification keeps evidence alive without re-running the
  original ingest.
- **Trust degrades visibly:** a fact with `verification: "unreachable"` is a
  signal to the agent to either re-check the source or treat the claim as
  provisional.
- **Zero-config default:** when you cannot supply a `source_url`, omit it —
  no error, no warning, just `verification: "unchecked"`.

## Architecture

```
MCP Client ← stdio → nexus-memory (MCP Server)
                           │
                    ┌──────┴──────┐
                    │   Qdrant    │
                    │ localhost:6333 │
                    └──────┬──────┘
                           │
              ┌────────────┼────────────┐
              │            │            │
           OpenAI       Google      Jina
           (1024d)      (1536d)     (768d)
              │            │            │
            Jina        Ollama     sentence-
           (1024d)     (1024d)    transformer
                                    (1024d)
```

> **Auto-detection (`auto`, the default):** local-first. **sentence-transformers
> (HuggingFace) is tried first** — it ships as a normal dependency, and its
> default model is `Qwen/Qwen3-Embedding-0.6B` (1024d, fetched on first use).
> **Ollama is not part of the automatic path**: it is extra software that not
> every machine has, so `auto` never depends on it — choosing it is explicit
> (`NEXUS_EMBEDDING_PROVIDER=ollama`). Cloud providers (OpenAI → Google →
> Jina) are **never** picked in `auto` mode — they require an explicit choice
> (`NEXUS_EMBEDDING_PROVIDER` or a configured preference).

### Key Components

- **nexus/** — core library (MemoryCategory, HybridRetriever, DriftDetector, Provenance, Lifecycle, Graph, Discovery, Export, ...)
- **src/nexus_memory/mcp_server.py** — MCP server (5 tools, guardrails, access control)
- **tests/** — 2083 tests (pytest)

## Testing

```bash
cd ~/nexus-memory
pip install pytest
pytest tests/ -v
```

## Data

All memories live in a single Qdrant collection called **`nexus`**:

- **Memories, beliefs, events, documents** — all in one collection
- **Hybrid search** — BM25 full-text + vector similarity + RRF re-ranking
- **Access levels** — public / trusted / private (enforced by MCP tools)
- **Categories** — fact, belief, session, rule, preference, procedure, temp

> **Migration complete.** Old collections (`hermes-memory`, `openclaw-memory`, `nexus_beliefs`) have been consolidated into `nexus`. If you're migrating from a previous version, your data is already there — simply point your MCP client at the `nexus` collection.

## Release

Releases are cut from `main` in one pass and published from the tag afterwards.
Nothing is uploaded to PyPI.

1. **Bump the version everywhere it is carried.** `pyproject.toml`,
   `plugins/memory/nexus/pyproject.toml`, the `__version__` fallback in
   `nexus/__init__.py`, the README version badge and the README footer line, and
   a new entry at the top of `CHANGELOG.md`.
2. **Run the tests**, at minimum
   `pytest tests/test_review_findings_20261010.py`.
   `test_readme_and_fallback_versions_are_current` compares the README footer and
   the `__version__` fallback against `pyproject.toml`; a footer left on the old
   version is what turns an audit red.
3. **Commit the version bump.**
4. **Pin the plugin to that version commit.** `plugins/memory/nexus/pyproject.toml`
   and `plugins/memory/nexus/__init__.py` both carry the full 40-character commit
   id of the version commit, because a commit cannot contain its own id. A moving
   reference such as a branch or tag name is rejected by a test.
5. **Tag the pin commit** `vX.Y.Z` and push `main` and the tag together.
   `scripts/release_gate.sh` compares the version field against the newest tag, so
   a gap between the two commits reads as a red gate even though nothing is
   broken.
6. **Wait for both CI jobs** (`audit` and `audit-windows`) to pass on the tagged
   commit, then create the GitHub release for that tag with `draft=false` and
   `prerelease=false`.
7. **Re-pin the catalog entry** in `plugin-catalog/nexus.yaml` of the Hermes
   repository: `sha` is the pin commit id, `version` is the new version, and the
   `docs_url` and `image` links move with it. The catalog is what users install
   from, so it follows a release and never leads one.
