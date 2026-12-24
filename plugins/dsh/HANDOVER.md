# Handover: DeepSeek Harness ↔ Nexus Memory

This document is written for the agent who maintains the **existing**
Nexus Memory installation (Hermes). Goal: attach the DeepSeek Harness as
another client to *the same* store — auto-recall before the turn,
auto-capture after the turn.

**Important:** The plugin brings no own store. It is a client.
Qdrant, embeddings, categories, access levels and maintenance stay where they
already are.

---

## 1. The contract

The plugin talks exclusively HTTP with a running
`nexus-memory serve` (default `http://127.0.0.1:9122`). It needs **no**
access to Qdrant, **no** embedding provider credentials and **no** Python.

Three endpoints, all loopback-only:

| Endpoint | Purpose | Auth |
|---|---|---|
| `GET /healthz` | Is the service alive? | none |
| `POST /mcp` | MCP over Streamable HTTP — `recall` | agent key (`<data-dir>/agent_keys/dsh.key`) |
| `POST /write` | write path with write gate — capture | agent key (`<data-dir>/agent_keys/dsh.key`) |
| `POST /enroll` | fetch its own key once | installation key, loopback only |

Two keys, two jobs. The **installation key** is in
`<data-dir>/service_auth.key` (mode 0600), is generated on first start of the daemon
and can be overridden via `NEXUS_SERVICE_AUTH_KEY`. It opens
only `POST /enroll`; on `/embed`, `/write` and `/mcp` it answers with
`401 plugin update required`. The **agent key** is in
`<data-dir>/agent_keys/dsh.key`, is fetched on first start of the plugin and
names the agent. `<data-dir>` is `NEXUS_DATA_DIR` or `~/.nexus-memory`.
The `x-nexus-agent-id` header has no effect on data routes anymore.

### 1.1 Recall (JSON-RPC over SSE)

`POST /mcp`, headers:

```
content-type: application/json
accept: application/json, text/event-stream
x-nexus-service-key: <key>
```

Step 1 — handshake:

```json
{"jsonrpc":"2.0","id":1,"method":"initialize",
 "params":{"protocolVersion":"2025-06-18","capabilities":{},
           "clientInfo":{"name":"dsh-nexus-memory","version":"0.3.0"}}}
```

Response: `200`, `content-type: text/event-stream`, header `mcp-session-id`,
body as SSE frame:

```
event: message

data: {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{}},"serverInfo":{"name":"nexus-memory","version":"0.22.48"}}}
```

Step 2 — acknowledgement (response `202`, no body):

```json
{"jsonrpc":"2.0","method":"notifications/initialized"}
```

From now on `mcp-session-id` belongs in **every** further request.

Step 3 — recall:

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call",
 "params":{"name":"recall",
           "arguments":{"query":"…","limit":5,"filter_level":"private"}}}
```

Response (SSE again):

```json
{"jsonrpc":"2.0","id":2,"result":{"content":[
  {"type":"text","text":"{\"results\":[…],\"count\":3}"}],"isError":false}}
```

**Pitfall:** `result.content[0].text` is a *string* that must be parsed
first. Each hit has among others `text`, `score`, `category`, `source`,
`access_level`, `created_at`, `verification`, `id`.

`filter_level` is the caller's access level: `private` sees everything,
`public` sees only public entries.

### 1.2 Capture (`POST /write`)

```json
{"content":"<text>","category":"session","access_level":"private",
 "source":"dsh-plugin","source_type":"session"}
```

Response `200`:

```json
{"status":"ok","id":"<uuid>","access_level":"private","category":"session","scope":"default","superseded":null}
```

Response `422` (write gate rejected — nothing was written):

```json
{"status":"rejected","reason":"…"}
```

The gate applies here just as for all other clients: non-empty content,
`fact` must be a statement, origin (`source`) non-empty, access level
matching the source, `rule` only with `rule_proof`.

### 1.3 Error patterns

| Symptom | Cause |
|---|---|
| `401 {"error":"unauthorized"}` | key missing or wrong |
| `401 {"error":"plugin update required"}` | installation key used on a data route — plugin must fetch its own key via `/enroll` |
| `400 {"code":-32600,"message":"Bad Request: Missing session ID"}` | `initialize` missing or `mcp-session-id` not sent along |
| `503` on `/embed` | no embedding provider available in the service |
| connection refused | daemon not running (or different port) |

---

## 2. What Hermes must do

1. **Check daemon.** `curl -s http://127.0.0.1:9122/healthz` →
   `{"status":"ok","qdrant":true}`. If it is not running: `./scripts/install_serve.sh`
   (installs it as an OS service; idempotent). Without a daemon only the
   fallback from section 4 works.
2. **Determine keys.** Two files, two jobs:
   `<data-dir>/service_auth.key` is the installation key (only `POST /enroll`,
   loopback), `<data-dir>/agent_keys/dsh.key` is the harness's own key
   (data access) and is created on first start of the plugin. If it is missing, enrol once
   with the installation key: `POST /enroll` with `{"harness":"dsh"}`.
   The agent key must be readable for the DSH user.
3. **Change nothing in the store.** No new collection name, no new
   embedding configuration, no second Qdrant. The harness writes into
   the same collection `nexus` and becomes visible as its own agent
   (`source: dsh-plugin`).
4. **Optional: check retention for `session`.** The captured turns are
   episodic (`category: session`). `SICA_RETENTION_SESSION` (default 7 days)
   determines how long they appear in recall. If you want longer memory,
   raise the value or let the consolidation daemon condense them into facts.
5. **Install plugin in the DSH profile** (see section 3) and restart the harness
   — bundle lists are only read at startup.

## 3. Installation on the DSH side

The bundle is present as folder `nexus-memory/` (this directory). On the
harness machine, **one step** (same on macOS, Linux, Windows):

```bash
node scripts/install_dsh_plugin.mjs --profile desktop --harness dsh
# then restart the harness
```

The script checks the service (`/healthz`), checks an already existing key
against `/embed` and enrols only if none is valid or it is rejected. It creates
`<datenverzeichnis>/agent_keys/<harness>.key` and sets `NEXUS_AGENT_KEY` in
`<profil>/.env` — from there the included tool binding reads its
key on startup.

Manually, without script:

```powershell
# 1. place folder, e.g. under <workspace>\plugins\nexus-memory
# 2. register as profile bundle (writes dependency + bundles list):
dsh plugin --profile desktop add <absoluter-pfad>/nexus-memory

# 3. restart harness
```

Alternatively manually in `~/.dsh/profiles/<profil>/package.json`:

```json
{
  "dependencies": { "@local/dsh-nexus-memory": "link:<absoluter-pfad>/nexus-memory" },
  "dsh": { "profile": { "bundles": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web-app", "@local/dsh-nexus-memory"] } }
}
```

Then in `cordis.patch.yml` (in the bundle) or directly in the profile patch file:

```yaml
- insert:
    - id: nexus-memory
      name: '@local/dsh-nexus-memory'
      config:
        transport: http
        baseUrl: 'http://127.0.0.1:9122'
        keyFile: '~/.nexus-memory/service_auth.key'   # installation key, only for /enroll
        accessLevel: private
```

If the daemon runs on another port/host, only change `baseUrl`.

## 4. Fallback without daemon: `transport: stdio`

If no service should run on the harness machine, but the Python package is
installed (`pip install -e <checkout>` or `pip install nexus-memory`),
`nexus_bridge.py` imports the store directly:

```yaml
config:
  transport: stdio
  python: 'C:\…\python.exe'          # interpreter that can import nexus_memory
  nexusHome: 'C:\…\nexus-memory'      # optional, prepended to PYTHONPATH
  pythonPath: '…\nexus-memory\src;…\pylibs'
  qdrantHost: 127.0.0.1
  qdrantPort: 6333
```

This path uses `MemoryStore.remember()` / `.recall()` — the same
functions as the MCP server, therefore the same collection and the same rules,
but **without** write-gate HTTP round trip. It is the fallback, not the
normal mode.

## 5. Acceptance

```bash
# a) service is alive
curl -s http://127.0.0.1:9122/healthz

# b) own agent key works
KEY=$(cat ~/.nexus-memory/agent_keys/dsh.key)
curl -s -X POST http://127.0.0.1:9122/write \
  -H 'content-type: application/json' -H "x-nexus-service-key: $KEY" \
  -d '{"content":"Acceptance probe: DSH writes through the serve daemon.","category":"session","source":"dsh-handover","source_type":"session"}'
# → {"status":"ok","id":"…"}
# Counter-check: the installation key must return 401 "plugin update required" here

# c) recall finds it
#    (same initialize/tools/call sequence as in 1.1, filter_level: private)
```

In the harness:

1. Restart, then ask a question that matches a stored memory.
2. In the session log, before the answer, a user message appears with
   `source.kind = "nexus-memory"` and the block
   `Nexus Memory — N relevant entries …`.
3. After the turn, a new item is in the store (dashboard or `recall`).

**Negative test:** stop the daemon, run a turn. The turn completes normally, the
log contains a warning `auto-recall skipped`, nothing blocks. That is intentional
— memory must never prevent work.

## 6. What the plugin deliberately does not do

- **No own store, no own embeddings.** It calls the service that already has the
  vectors anyway.
- **No LLM extractor in capture.** The turn is stored as an episode;
  distillation into facts is done by the consolidation daemon (dreaming/SICA)
  that is already running.
- **No writing into the system prompt.** The memories are a
  source-attributed user message in the session log: visible, forkable,
  traceable.
- **No retry storm.** Recall has a hard timeout (default 4 s), capture
  runs fire-and-forget after `turn/end`.

## 7. Everyday tuning

| Field | Default | Effect |
|---|---|---|
| `recallLimit` | 5 | hits per turn |
| `recallBudgetChars` | 1600 | character budget of the injected block |
| `recallTimeoutMs` | 4000 | after that continues without memory |
| `accessLevel` | private | determines visibility **and** storage level |
| `captureCategory` | session | category of auto-captures |
| `captureMinChars` | 12 | shorter turns are not stored |
| `captureSubagents` | false | do not record subagent turns |

The full list is in `README.md` in the bundle.
