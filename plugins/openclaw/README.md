# Nexus Memory — OpenClaw Plugin

Long-term memory for [OpenClaw](https://openclaw.ai), powered by [Qdrant](https://qdrant.tech). Automatically recalls relevant context before every AI turn and captures conversations after each turn — all through Qdrant's vector search, with no Python dependency. Self-hosted and private by default: embeddings run locally through the Nexus service, and nothing leaves your machine unless you add a cloud key. OpenClaw shares the same store with Hermes Agent, Claude Code, OpenCode / OpenBot and the DeepSeek Harness, each agent with its own key; any other MCP-capable agent can connect over the Nexus MCP server. Every stored memory names its author, writes without one are refused, and typical secrets are redacted before storage.

> **Thin TypeScript plugin** that reads from Qdrant REST directly and writes
> through the local Nexus service's shared write gate (`POST /write`).
> Embeddings default to the local Nexus service (local HuggingFace, no extra
> software, no Ollama required). OpenAI, Ollama, Google, and Jina can be
> selected explicitly — all over HTTP.

## Install

### From ClawHub (published package)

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

### One-command install

```bash
cd ~/nexus-memory/plugins/openclaw
./scripts/install_openclaw_plugin.sh
openclaw gateway restart
```

The install script symlinks the plugin into `~/.openclaw/plugins/nexus-memory/` and prints configuration instructions.

### Manual install

```bash
# Symlink the plugin
ln -s ~/nexus-memory/plugins/openclaw ~/.openclaw/plugins/nexus-memory

# Or copy it
cp -r ~/nexus-memory/plugins/openclaw ~/.openclaw/plugins/nexus-memory
```

## Prerequisites

1. **Qdrant** running on `localhost:6333`

   ```bash
   docker run -d -p 6333:6333 qdrant/qdrant
   ```

2. **The local Nexus service** — required for writes and the default embedding
   path. Install it from the repository:

   ```bash
   # Install from the repository — NOT from PyPI (see note below).
   git clone https://github.com/Neboy72/nexus-memory.git ~/nexus-memory
   pip install -e ~/nexus-memory
   nexus-memory serve   # http://127.0.0.1:9122
   ```

   **Embeddings work locally with no extra software and no Ollama.** On first
   use, Nexus embeds through HuggingFace: `sentence-transformers` ships as a
   normal dependency and downloads `Qwen/Qwen3-Embedding-0.6B` (~1.2 GB, cached
   after the first use) — 1024 dimensions, multilingual. Nothing leaves the
   machine, no account or API key is needed. The plugin defaults to the local
   Nexus service (`embedding.provider: "nexus"`) and asks it for vectors via
   `POST /embed`, so it shares the same vector space as every other agent.

   > **The PyPI package named `nexus-memory` is not this project.** PyPI serves
   > version 1.0.2 with the note "DEPRECATED: renamed to smriti-memcore", so
   > `pip install nexus-memory` installs someone else's package. Install from
   > the repository (clone above, or
   > `pip install "git+https://github.com/Neboy72/nexus-memory.git"` if your pip
   > may install from Git).

   The plugin does not ship that service; point it elsewhere with
   `embedding.baseUrl` or `writeGate.url` if it runs on another address. The
   service picks its own embedding backend through the engine's
   `NEXUS_EMBEDDING_PROVIDER`.

3. **Optional embedding providers** — only when you deliberately choose one;
   Ollama is never required and never selected automatically:

   - **Ollama (explicit local choice)** — only if you already run Ollama:

     ```bash
     ollama pull qwen3-embedding:0.6b
     ```

     Then name the provider in the plugin config (see
     [Configuration](#configuration)): `"embedding": { "provider": "ollama" }`.
     Default model `qwen3-embedding:0.6b`, 1024 dimensions. Exporting
     `OLLAMA_HOST` or `OLLAMA_BASE_URL` also selects Ollama — and that endpoint —
     when the config names no provider.

   - **A cloud provider with your own key** — name the provider in the config
     (`"provider": "openai"` etc.) and export its key:

     | Provider | Env Var | Default Model | Dimensions |
     |----------|---------|---------------|------------|
     | **OpenAI** | `OPENAI_API_KEY` | `text-embedding-3-small` | 1536 |
     | **Google** | `GOOGLE_API_KEY` | `text-embedding-004` | 768 |
     | **Jina** | `JINA_API_KEY` | `jina-embeddings-v3` | 1024 |

     ```bash
     export OPENAI_API_KEY="<your-api-key>"
     ```

   > **Without a reachable embedding source** the plugin still loads, but there
   > is no Recall and no Capture. `openclaw plugins doctor` and the plugin's
   > self-report show it.

4. **Writes go through the shared gate** — since 10.11.2026 every write goes to
   `POST /write` on `writeGate.url`, where the shared write gate checks it
   before anything reaches Qdrant. Run the local service with
   `nexus-memory serve` (http://127.0.0.1:9122) and put the installation key
   (`~/.nexus-memory/service_auth.key`) in `writeGate.key`. That key does one
   thing only: it enrolls the agent (`POST /enroll`), and the plugin then keeps
   its own key in `<data-dir>/agent_keys/openclaw.key` and writes with it. Reads
   still talk to Qdrant directly; without this service the plugin **refuses to
   write** rather than bypassing the gate.

## Configuration

Add to `~/.openclaw/openclaw.json`:

```json
{
  "plugins": {
    "slots": {
      "memory": "nexus-memory"
    },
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
          "writeGate": {
            "url": "http://127.0.0.1:9122",
            "key": "${NEXUS_SERVICE_AUTH_KEY}"
          },
          "autoRecall": true,
          "autoCapture": true,
          "maxRecallResults": 10,
          "accessLevel": "private",
          "debug": false,
          "cronFormGate": {
            "enabled": false
          }
        }
      }
    }
  }
}
```

### Options

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `qdrantUrl` | `string` | `http://localhost:6333` | Qdrant REST API endpoint (reads) |
| `collection` | `string` | `nexus` | Qdrant collection name |
| `writeGate.url` | `string` | — (required) | Nexus service base URL; writes go to `POST /write` there, never straight to Qdrant |
| `writeGate.key` | `string` | — (required) | Installation key (`<data-dir>/service_auth.key`): enrolls once, data calls then use `<data-dir>/agent_keys/openclaw.key`; supports `${ENV_VAR}` |
| `embedding.provider` | `string` | `nexus` (local service; `ollama` only if `OLLAMA_HOST` or `OLLAMA_BASE_URL` is exported) | `nexus`, `openai`, `ollama`, `google`, or `jina` |
| `embedding.model` | `string` | provider default | Embedding model name |
| `embedding.apiKey` | `string` | env var | API key (supports `${ENV_VAR}` interpolation) |
| `embedding.baseUrl` | `string` | provider default | Base URL (local Nexus service or Ollama) |
| `embedding.dimensions` | `number` | provider default | Vector dimensions |
| `autoRecall` | `boolean` | `true` | Inject relevant memories before every AI turn |
| `autoCapture` | `boolean` | `true` | Store conversation turns to Qdrant after each AI turn |
| `reportIncidents` | `boolean` | `false` | Opt-in: report sanitized failed-tool metadata (`POST /events`) to an explicitly configured Nexus endpoint. Off by default; no raw error text, secrets or session id are ever sent (see "Incident reporting") |
| `maxRecallResults` | `number` | `10` | Max memories injected per turn (1–20) |
| `accessLevel` | `string` | `private` | Agent access level: `public`, `trusted`, or `private` |
| `ownerUserIds` | `object` (provider→id) | `{}` | Owner identities as an explicit provider map, e.g. `{"telegram":"123","discord":"456"}`. Only the current platform's id is used; the legacy flat array is ignored with one warning. The only owner source besides an already existing `owner.json`; empty and no file = owner unknown, reads stay `public` (see "Owner") |
| `privateRooms` | `string[]` | `[]` | Provider-qualified rooms explicitly released for memories above `public`, e.g. `telegram:chat:-100123` or `telegram:session:agent:main:main`. Empty = every group/channel turn reads `public`. A release never replaces the fresh owner observation (see "Released rooms") |
| `debug` | `boolean` | `false` | Verbose debug logs |
| `cronFormGate.enabled` | `boolean` | `false` | Master switch for the unattended-send gate (cron/heartbeat sessions) |
| `cronFormGate.titles` | `string[]` | `[]` | Exact allowed first-line titles; `enabled` with an empty list keeps the gate off |
| `cronFormGate.maxLines` | `number` | `6` | Max lines of an accepted form (1–50) |
| `cronFormGate.maxChars` | `number` | `900` | Max characters of an accepted form (50–5000) |
| `planGate.enabled` | `boolean` | `false` | Level-3 plan lock: non-trivial commands require a plan lock file. Level-1 guardrails stay active either way |
| `planGate.lockPath` | `string` | `<os tmpdir>/nexus-plan-gate.lock` | Where the plan lock is expected (portable per-user default) |
| `planGate.maxAgeSeconds` | `number` | `300` | Lock validity in seconds (30–3600) |

> **Writes require `writeGate`.** Since 10.11.2026 the plugin does not write
> to Qdrant directly. Every store/capture/guardrail-override sends the text to
> the Nexus service, which runs it through the shared write gate (empty content,
> `fact` labels without a statement, missing provenance, access level from the
> source, and `rule` only from a manual origin or a deliberate call — the store
> tool sets `explicit: true`, auto-capture never may, and quoted document text
> is refused either way). Without `writeGate.url` and `writeGate.key` the write
> fails loudly instead of bypassing the checks. A rejection (HTTP 4xx) is final:
> it is never put into the capture retry queue and never retried.
> Reads (recall/search/scroll) still talk to Qdrant directly.

### Unattended send gate (`cronFormGate`)

Off by default. When enabled, messages from unattended sessions (`:cron:`,
`:heartbeat`) are delivered only if they match a fixed form: an exact
first-line title from `titles`, at most `maxLines` lines / `maxChars`
characters, and no reasoning traces. Anything else is cancelled and recorded
as one line in the workspace daily note. Interactive sessions (DMs, groups)
are never affected. This is what lets a cron job alert you without opening a
free-text channel for unattended runs.

> **Titles are deployment-specific data, not code.** Every installation picks
> its own titles in its local config; the repo ships none, and the test-suite
> enforces that (see `test-deploy-literals.ts`-style contract in
> `test-cron-form-gate.mjs`). Never add your deployment's real titles to this
> repository — a foreign user's cron sends must never be shaped by literals
> that only make sense in one deployment.

```json
"cronFormGate": {
  "enabled": true,
  "titles": ["⚠️ Alert", "🚀 Release"]
}
```

### Plan gate (`planGate`)

Level 1 (the destructive-command guardrails: recursive deletes on protected
paths, killing the embedding runtime, full config replaces) is **always
active** and cannot be switched off — it is a documented safety feature.
`planGate.*` controls **level 3 only**: the plan coercion that makes
non-trivial actions require a plan lock file first.

Off by default. When enabled, an allowed action must be preceded by a lock
file whose content starts with `plan:` (an exact prefix — a `# Plan:` heading
does **not** count), written to `planGate.lockPath` (default:
`<os tmpdir>/nexus-plan-gate.lock`) and not older than `maxAgeSeconds`.
Invalid or expired locks are deleted. Without a valid lock the call is blocked
with a message naming the path, the contract and the validity.

```json
"planGate": {
  "enabled": true
}
```

> Migration: if you relied on the plan lock before this release, set
> `planGate.enabled: true` — the default is off so no existing deployment is
> suddenly blocked. The lock path moved from a hard-coded developer path to
> the portable OS temp dir; a previous `lockPath` override is honoured as-is.

### Guardrail shell target resolution (0.22.104)

Destructive shell commands no longer allow just because the raw command text
contains no recognizable protected path (ClawHub finding "Shell Expansion
Bypasses Protected-Path Deletion Guardrails"). Both `nexus_guardrail_check`
and the `before_tool_call` gate now analyze the effective shell target
fail-closed:

- **Unresolved means not allow:** variables (`$x`, `${x}`), command
  substitution (`$(...)`, backticks), `cd`/`pushd`/`popd`, shell assignments,
  quoting concatenation (`.open'claw'`), globs, `xargs`, `eval`, `bash -c`
  / `sh -c`, `find -delete` / `-exec` and similar wrappers mark the target
  unresolved (`indeterminate` or `block`, never `allow`).
- **No target is not allow:** a destructive command without a recognizable
  target (bare `rm -rf`, bare `unlink`, `kill` without a filesystem target)
  fails closed, even when the protection rule list is empty.
- **Fixed protected paths still apply:** `~/.openclaw`, `~/.hermes` and
  `~/nexus-memory` are enforced for recursive/destructive commands and
  resolved targets, including `cd` into a protected directory and `rm -rf *`.
  Rule-store errors or incomplete rule loads continue to block destructive
  actions.
- **Literal targets stay usable:** simple relative/absolute paths, `~` and
  `$HOME`/`${HOME}` still resolve, so `rm -rf /tmp/xyz` or `rm -rf node_modules`
  remain allowed when no rule protects them. Structured path arguments
  (`Write`/`Edit` with `file_path`/`notebook_path`) are still checked directly;
  authorization is enforced at the execution boundary, not left to the model.

Tests: `test-guardrail-shell-resolution.mjs` covers the bypass matrix
(variables, `cd`, quoting, substitution, wrappers, `find`, case variants,
`$HOME`/`~`, alternative delete tools, rule-store errors) plus positive literal
targets; see also the existing guardrail, pre-tool-gate and forget-owner tests.

### Guardrail coverage for `apply_patch` (0.22.109)

The host's `apply_patch` tool changes files through a single patch string
instead of a shell command or `file_path`. ClawHub flagged that
`*** Delete File: path` could remove a protected file without the protection
rules being checked. Both `nexus_guardrail_check` and the `before_tool_call`
gate now parse every patch operation and check its concrete target fail-closed:

- `*** Delete File: path` is checked as **delete**; relative paths resolve
  against the trusted working directory and become `indeterminate` when none
  is available.
- `*** Update File: path` and `*** Add File: path` are checked as
  **overwrite**.
- `*** Move to: dest` checks the destination as **overwrite** and the
  preceding `Update File` source as **delete** (the move removes it).
- Fixed protected paths (`~/.openclaw`, `~/.hermes`, `~/nexus-memory`) still
  block even with an empty rule store; an unreadable or unrecognized patch
  payload is never allowed.

Tests: `test-guardrail-apply-patch.mjs` covers the tool and the execution
boundary with protected/unprotected targets, relative/absolute paths, missing
cwd, move/add/update/delete, fixed protected paths and rule-store failure.

### Guardrail coverage for direct write/edit tools (1.22.115)

ClawScan found in 1.22.114 that ordinary direct writes (`Write`, `Edit`,
`MultiEdit`, `NotebookEdit`, their lowercase host aliases and namespace-
prefixed tool names) could bypass the fixed protected directories when no
stored protection rule matched. Both `nexus_guardrail_check` and the
`before_tool_call` gate now check every direct path against:

- the stored protection rules, and
- the fixed protected paths `~/.openclaw`, `~/.hermes` and `~/nexus-memory`
  (directory itself and every subpath, `~` and absolute form).

Relative paths resolve against the trusted working directory and become
`indeterminate` without one; an unavailable or incomplete rule store fails
closed (`block`). Ordinary writes outside those paths stay allowed.

Tests: `test-guardrail-fixed-protected-direct-path.mjs` covers all aliases
(including namespace prefixes), both path forms, directory and subpaths,
relative/absolute paths, missing cwd, rule-store failure and positive
unprotected writes.

### Access Levels

Nexus Memory supports three access levels with hierarchical filtering:

- **`public`** — agent sees only `public` memories
- **`trusted`** — agent sees `public` + `trusted` memories
- **`private`** — agent sees all memories (`public` + `trusted` + `private`)

This lets you run multiple agents with different trust levels against the same Qdrant collection.

The level is enforced everywhere the plugin reads: semantic search, delete
(by ID and by query) **and the graph tools** (`nexus_find_entities`,
`nexus_graph_traverse`, `nexus_get_subgraph`, `nexus_get_related`). In the
graph, a memory outside the agent's level is not just hidden itself — its
neighbours are hidden too, and a traversal does not pass *through* it. Asking
for a hidden fact by ID answers exactly like asking for one that does not
exist.

A stored point without an `access_level` counts as `private` (fail-closed), so
legacy or foreign writers can never accidentally publish data. Auto-Capture
writes a new memory at the configured `accessLevel` (default `private`) only in
a direct chat with a fresh verified owner (0.22.105, see below).

### Owner (`ownerUserIds`)

The plugin never decides on its own who its owner is. There are exactly two
sources — configuration, or an owner file that already exists:

```json
"ownerUserIds": {
  "telegram": "1234567890",
  "discord": "111222333444555666"
}
```

The key is the platform (`channelId` of the hook context: `telegram`, `discord`,
…), the value is the owner's channel-scoped sender ID on that platform. A
non-empty map always wins and the file is then not read. **Only the owner ID of
the current authenticated platform is used** — there is no union across
platforms. A sender ID on Discord that happens to equal the Telegram owner ID
is still a stranger on Discord. A missing or invalid platform yields no owner,
so every human there counts as a stranger and reads stay `public`.

> **Migration from the old flat list.** `"ownerUserIds": ["123456789", "987654321"]`
> is ignored with one warning in the log (it is not silently reused globally).
> Convert it to the provider map above, assigning each ID to the platform it
> belongs to:
>
> ```json
> // old (ignored)
> "ownerUserIds": ["123456789", "987654321"]
> // new (provider → ID)
> "ownerUserIds": {"telegram": "123456789", "discord": "987654321"}
> ```

Without a configured map, the plugin reads
`<OPENCLAW_STATE_DIR>/nexus/owner.json` (default `~/.openclaw`), if that file
exists:

```json
{"version":2,"owners":{"telegram":"1234567890","discord":"111222333444555666"}}
```

Only `owners[<current platform>]` is used; the other entries are never compared.
The same provider map is accepted in `ownerUserIds`.

**The plugin never writes this file.** Up to 1.22.3 it did: the first human who
wrote on a platform became that platform's owner, which meant that a stranger
who wrote first owned the private memories — ClawHub's audit raised this as
MCP07-1, and since 1.22.4 the automatic claim is gone. A file left over from
those versions keeps working, so an existing installation does not lose its
state after the update; it is simply never extended or rewritten.

To set an owner, do one of these and restart the gateway:

- put the provider map in `ownerUserIds` (preferred — no file to protect), or
- place the file above yourself (mode `0600`).

To reset the owner, delete the file — reads fall back to `public` at once,
because nothing is cached:

```bash
rm ~/.openclaw/nexus/owner.json    # or $OPENCLAW_STATE_DIR/nexus/owner.json
```

A `version: 1` file holds a single id without a platform, so it cannot be
attributed to one; it is ignored (not deleted) with one log line, and reads stay
`public` until you set an owner the current way. A corrupt file is reported once
and treated as absent.

#### Fresh, sender-bound observation required (0.22.101)

Knowing an owner is not enough. Since 0.22.101 a direct chat with an unknown or
unobserved room stays `public` just like a group. Reads above `public` are
granted only when ALL of these hold:

- the platform (`channelId`), the room (chat/conversation or session key) and
  the current sender (`senderId`) are present and valid;
- the same provider-qualified room (including `accountId` when the host reports
  one) was observed in the last 120 seconds by `message_received`;
- that observation is not marked shared (the last human author was not a
  stranger);
- the last observed author is the owner of that platform **and** the current
  sender is that same owner (`ownerUserIds[<platform>]` or `owner.json`).

No observation, a stale observation, an observation error, a process restart
until the owner writes again, an unknown room, a shared room, or a missing /
invalid platform, room or sender ID all yield `public`. The observation state
stays in memory and keeps only a truncated SHA-256 of the author — never a raw
name or sender ID.

**With no known owner every read is `public`** — direct chats included, not
only groups: the plugin cannot tell its owner's chat from a stranger's, so it
delivers nothing above `public` anywhere. That is the fail-closed direction on
purpose. Auto-Capture stays blocked in every group regardless.

### Released rooms (`privateRooms`)

Group and channel turns are `public` unless the room is explicitly released
**and** has a fresh owner observation (the release alone is not enough):

```json
"privateRooms": [
  "telegram:chat:-1001234567890",
  "telegram:session:agent:main:main"
]
```

Default: empty — every group turn reads `public`. Entries are
provider-qualified: `<platform>:chat:<chatId>`,
`<platform>:session:<sessionKey>`, or `<platform>@<accountId>:…` when the host
reports an account. Only these rooms may see memories above `public`, and only
while the fresh, sender-bound owner observation above holds (a stranger writing
there, or a stale/unknown observation, still caps to `public`).

> **Migration.** Old unqualified entries like `"-1001234567890"`
> (formerly `chat:<id>`) or `"session:agent:main:discord:channel:42"` match
> nothing any more — fail-closed. Prefix them with the platform (and account,
> if you use one):
>
> ```json
> // old (ignored)
> "privateRooms": ["-1001234567890", "session:agent:main:discord:channel:42"]
> // new
> "privateRooms": ["telegram:chat:-1001234567890", "discord:session:agent:main:discord:channel:42"]
> ```

This list exists because the plugin used to infer privacy from silence: a room
counted as private as long as no stranger had written in it. Silent readers,
members who joined later, foreign bots and threads are all invisible to that
observation, so "nobody foreign has spoken" was never evidence of a private
audience — ClawHub's audit raised this as MCP07-2. The plugin still *observes*
who writes where, but that observation can now only tighten the verdict: a room
a stranger has written in is `public` even when it is released.

Auto-Capture stays blocked in every group regardless.

A turn counts as a group turn when the hook payload carries a `groupId`, including an
empty one. The `message_received` payload has no explicit "is this a DM" flag; it may
carry bot indicators under several field names (`isBot`, `senderIsBot`, `fromBot`, …),
which the plugin checks when present, and no indicator simply means "treat as human".

The room key is provider-qualified and taken from the first room identifier that
is present, in this order: `conversationId`, `chatId`, `groupId`, then
`sessionKey`, prefixed with `<channelId>` (and `@<accountId>` when present). The
observer and the agent hooks use the verified OpenClaw context fields: on
`message_received`, `ctx.channelId`, `ctx.accountId`, `ctx.conversationId`,
`ctx.sessionKey`, `ctx.senderId` (event: `senderId`, `from`, `sessionKey`); on
`before_prompt_build`, `ctx.channelId`/`ctx.channel`, `ctx.accountId`,
`ctx.chatId`/`ctx.groupId`, `ctx.sessionKey`, `ctx.senderId`. The same chat ID
on two platforms (or two accounts) is never the same room. A turn that carries
no valid platform or no room identifier has no room, and reads stay `public`.

Auto-Capture is skipped whenever the payload carries a `groupId`, including an empty
one; only a payload without a `groupId` can be captured.

### Tool level is bound per session

The AI tools (`nexus_search`, `nexus_forget`, the graph tools, `nexus_store`) get
no turn context from the host, so the plugin records the turn's decision when it
builds the prompt and hands it to the call: `before_tool_call` ties each tool call
to the session AND requester identity it runs in (`ctx.requester.channel`,
`accountId`, `senderId`, platform fallback `ctx.channelId`, plus `ctx.sessionKey`),
and the tool reads the level of *that* session only. The marker's fresh owner
observation is re-checked at tool time against the live room state, and the
requester's platform/account/sender must match the marker's. A call that cannot
be tied to a session, has a missing/mismatched identity, an expired entry (older
than 120 s), or never went through `before_tool_call` reads `public`. It never
inherits "the level that was seen last", which is what made two parallel
conversations able to mix up their permissions (ClawHub audit MCP07-3).

### Forgetting requires a verified owner (0.22.102)

`nexus_forget` is restricted to the owner, independent of the read level. A
memory being visible (`public`, `trusted`, `private`) never authorizes deleting
it: before any Qdrant lookup, search or delete and before any capture-queue
cleanup, the tool requires a fresh (max. 120 s), sender-bound, verified owner
observation of the same provider-/account-qualified, non-shared room. The
request must be bound to a fresh session marker via `before_tool_call` and the
requester identity (platform, account, sender) must match that marker.

Fail-closed refusals (`isError: true`, nothing read or deleted) include:

- non-owners and hosts without `senderId` or without a configured owner;
- group turns with strangers, shared rooms, or a missing room key;
- unbound, missing, expired or identity-mismatched tool calls;
- missing or stale owner observations (> 120 s).

Visibility (`access_level`), scope, protection rules (`category: "rule"`) and
queue cleanup remain additional gates after the owner check. To enable
deletion, configure `ownerUserIds` as a provider map (e.g.
`{"telegram": "123456789"}`) and make sure the host supplies `senderId` on the
message and tool-call hooks (`ctx.senderId` / `ctx.requester.senderId`).

## How it works

Once installed and configured, the plugin works automatically:

- **Auto-Recall** (`before_prompt_build` event) — Before every AI turn, the user's message is embedded and used to search Qdrant for semantically similar memories. Results are injected as context wrapped in `<nexus-context>` tags. Memories are filtered by the agent's access level.

- **Auto-Capture** (`agent_end` event) — After every successful AI turn, the last conversation turn (user + assistant messages) is embedded and stored in Qdrant. Automated triggers (exec-event, cron-event, heartbeat) are skipped. Previously injected context tags are cleaned from the capture.

### Capture in direct chats requires verified owner (0.22.105)

Auto-Capture now skips a direct chat unless the sending context is a fresh,
sender-bound, provider-/account-bound verified owner of that room **and** the
room is observed as not shared. The check uses the same `evaluateTurnContext`
derivation as recall (`ownerUserIds` provider map or existing `owner.json` v2,
fresh owner observation younger than 120 s, matching platform/account/sender
and room key). Fail-closed skip (before content processing, embedding, write
or retry enqueue) applies to:

- shared rooms (`roomShared === true`), including DMs where a non-owner wrote;
- unknown/never-observed rooms, missing or expired owner observations;
- missing `senderId`, missing/invalid platform or room, missing owner
  configuration, or a legacy flat-array `ownerUserIds`;
- group turns and blank `groupId` (unchanged: groups are never captured).

A restrictive room verdict is never converted into a `public` write anymore.
For a verified owner in a non-shared direct chat the configured `accessLevel`
applies unchanged: `private` stays `private`; `public` is written only when the
owner configured it explicitly.

**Hygiene note (existing data):** Auto-Capture entries created before 0.22.105
with `category: "session"`, `source: "openclaw"` and `access_level: "public"`
may have come from the old shared-DM promotion. The plugin no longer creates
them; the operator should review those existing public session memories in
Qdrant (for example by `access_level`/`source`/`category`) and delete or
reclassify them if they contain non-owner conversation text. Old public
session entries already in the capture retry queue are **not** deleted: the
drain restores them unchanged and logs a warning for operator review.

Tests: `test-capture-direct-owner.mjs` covers the matrix (non-owner/shared DM,
unknown room, missing owner/sender, expired observation, verified owner
private/public, account/provider binding, group/blank groupId, second-user
read attempt, legacy queue drain warning).

### Capture retry queue limits (0.22.103)

Failed Auto-Captures wait in `~/.openclaw/workspace/data/capture-retry-queue.jsonl`
and are drained on the next successful capture. The queue is hard-bounded
(ClawHub 0.22.102, CWE-400):

- **Count and bytes:** at most `200` entries and `2 MiB` total (`MAX_QUEUE`,
  `MAX_QUEUE_BYTES`), enforced before every append and on every rewrite. On
  overflow the **oldest** entries are dropped (ring policy); the newest capture
  is kept.
- **Single capture:** a serialized entry larger than `64 KiB` (`MAX_ENTRY_BYTES`)
  is rejected (never truncated) with a warning; no conversation content is logged.
- **Retention:** entries older than **7 days** (`QUEUE_TTL_MS`, stored as
  `queuedAt`) are expired and removed; they are never restored.
- **Streaming and serialization:** reads are asynchronous and streamed with a
  bounded line size and a newest-wins ring (never a synchronous read of the whole
  backlog). All mutations (`enqueue`, `drain`, `trim`, `removeQueuedCaptures`,
  `writeQueue`) are serialized by an in-process mutex plus a cross-process lock
  file (`capture-retry-queue.jsonl.lock`) and atomic temp-file + rename writes.
  Concurrent enqueues during a drain survive; the drain re-reads under the lock
  and removes only restored/rejected ids.
- **Drain budget:** one drain call restores at most `20` entries / `256 KiB` per
  call and stops starting new entries after a `1.5 s` time budget. Permanent
  write-gate rejections (4xx) leave the queue; transient failures keep the entry
  and trigger exponential backoff (`1 s`, doubling, capped at `5 min`) until a
  successful drain resets it.
- **Per-channel rate limit:** during an outage a channel may enqueue at most `30`
  failed captures per `60 s`; further failures are dropped with a warning (no
  content in logs). Health warnings report queue count, bytes, oldest-entry age
  and repeated drain failures.

Tests: `test-capture-queue-limits.mjs` (limits, oversized captures, retention,
exact trim, drain budget/backoff, concurrency, rate limit, disk errors, logs),
`test-capture-retry-queue.mjs` (end-to-end capture/drain), and
`test-forget-queue-cleanup.mjs` (deleted memories do not reappear).

### Incident reporting (`reportIncidents`, opt-in, 0.22.106)

**Default: off.** With `reportIncidents` unset (or `false`) the plugin registers
no `after_tool_call` hook and makes no incident network call, not even
`POST /enroll`. A gateway that never opts in sends nothing.

To opt in, set `reportIncidents: true` **and** configure an explicit Nexus
endpoint: either `writeGate.url` or `embedding.baseUrl` together with
`embedding.provider: "nexus"`. There is no fallback to `http://127.0.0.1:9122`
and no implicit provider default URL: if neither endpoint is configured, the
hook is not registered and nothing is sent.

When enabled and sent, the payload is limited to these fields:

- `tool` — sanitized tool name (`A-Za-z0-9_.:-`, max 64 chars);
- `ok` — always `false`;
- `error` — a bounded metadata label only: `Exit <code>`, `HTTP Error <code>`,
  `ErrorClass <code>` (structured error name/code), or the neutral `ToolError`;
  max 80 chars;
- `hint` — always empty (`""`).

The serialized JSON body is capped at 512 bytes and rebuilt from allowlisted
metadata even if a caller passes a larger object. **Never sent:** raw
`output`/`content`/`message`/error text, environment hints, prompts or memory
content, session or session ID, agent identity, or the agent key in the JSON
body (the key is used only in the required `x-nexus-service-key` header for
`POST /events`). Because no free text is transmitted, there is no regex
redaction to bypass: tokens, passwords, API keys, URL credentials, emails,
paths and private excerpts cannot appear in the payload.

A failed enrolment or HTTP request, a timeout, or a malformed event never
throws into the tool call; it is logged at debug level and dropped. The
per-session cap of 50 reports still applies (the session key is used only as
an in-memory bucket key, never sent). Tests: `_test_incidents.mjs` and
`test-incidents-privacy.mjs`.

## AI Tools

The AI uses these tools autonomously:

| Tool | Description | Parameters |
|------|-------------|------------|
| `nexus_store` | Save information to memory | `text` (req), `category`, `access_level` |
| `nexus_search` | Search memories by semantic query | `query` (req), `limit` |
| `nexus_forget` | Delete a memory by ID or query | `memoryId` or `query` |

## Shared Store

This plugin reads/writes the **same Qdrant collection** as the Nexus Memory MCP server and the Hermes native plugin. A memory stored by OpenClaw is immediately visible to Hermes, Claude Code, Cursor, or any MCP-compatible agent — and vice versa. One brain, many agents.

```
┌─────────────┐   ┌──────────────┐   ┌─────────────────┐
│   OpenClaw  │   │ Hermes Agent │   │ Claude Code /   │
│  (this plugin)│  │ (native plugin)│  │  Cursor (MCP)  │
└──────┬──────┘   └──────┬───────┘   └──────┬──────────┘
       │ Qdrant REST     │ qdrant_client     │ stdio
       └────────┬────────┴───────────────────┘
                ▼
        ┌──────────────────┐
        │  Qdrant :6333    │
        │  Collection: nexus│
        └──────────────────┘
```

## Development

```bash
# Install dev dependencies
cd ~/nexus-memory/plugins/openclaw
npm install

# Type-check
npm run check-types

# Build (esbuild → dist/index.js)
npm run build
```

## Architecture

```
plugins/openclaw/
├── openclaw.plugin.json   # Plugin manifest
├── package.json           # npm metadata
├── tsconfig.json          # TypeScript config
├── index.ts               # Entry point — register(api)
├── logger.ts              # Logger (prefixes "nexus:")
├── runtime.ts             # Memory runtime + prompt section builder
├── types/
│   └── openclaw.d.ts      # OpenClaw SDK type declarations
├── lib/
│   ├── config.ts          # Config parser + schema
│   ├── embedder.ts        # Embedding provider (Nexus service/OpenAI/Ollama/Google/Jina)
│   └── qdrant-client.ts   # Qdrant REST API client
├── hooks/
│   ├── trigger.ts         # isInteractiveTrigger helper
│   ├── recall.ts          # Auto-Recall (before_prompt_build)
│   └── capture.ts         # Auto-Capture (agent_end)
├── tools/
│   ├── store.ts           # nexus_store tool
│   ├── search.ts          # nexus_search tool
│   └── forget.ts          # nexus_forget tool
├── scripts/
│   └── install_openclaw_plugin.sh
└── README.md
```

## License

MIT