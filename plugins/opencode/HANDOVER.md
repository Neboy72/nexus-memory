# Handover: OpenCode ↔ Nexus Memory

This plugin connects OpenCode to an **existing** Nexus Memory service. It brings
no store, no embeddings and no second Qdrant. It hangs the harness onto the same
collection every other client writes into.

OpenCode is the only requirement on the client side. There is no npm package to
install and no build step: the plugin is a plain file tree.

- Contract and acceptance: sections 1 and 4 here.
- User-facing description and every option: [README.md](README.md).

## 1. The contract

Everything runs against `baseUrl` (default `http://127.0.0.1:9122`). The agent
key travels in `x-nexus-service-key`. Three routes are used, nothing else.

### 1.1 Recall (JSON-RPC over streamable HTTP)

Sequence per client process, then cached:

```
POST /mcp   {"jsonrpc":"2.0","id":1,"method":"initialize",
             "params":{"protocolVersion":"2025-06-18","capabilities":{},
                       "clientInfo":{"name":"opencode-nexus-memory","version":"0.1.0"}}}
            → answer carries the mcp-session-id header
POST /mcp   {"jsonrpc":"2.0","method":"notifications/initialized"}
POST /mcp   {"jsonrpc":"2.0","id":2,"method":"tools/call",
             "params":{"name":"recall",
                       "arguments":{"query":"…","limit":3,
                                    "filter_level":"private",
                                    "exclude_categories":["session","entity"]}}}
```

The answer may come as `text/event-stream` or as plain JSON; both are parsed. The
tool result is read out of `result.content[0].text` and parsed as JSON, so the
shapes `{results: […]}` and `{memories: […]}` both work.

### 1.2 Capture (`POST /write`)

```json
{
  "content": "User: …\n\nAssistant: …",
  "category": "session",
  "access_level": "private",
  "source": "opencode-plugin",
  "source_type": "chat"
}
```

Only the last human message and the last assistant text go in; tool calls, tool
output and reasoning are dropped. A turn shorter than 12 characters in the human
part is skipped. The same turn is never sent twice: a sha256 over both texts is
noted only **after** the service accepted it, so a failed write is retried on the
next turn with the same payload.

No `scope` is sent by default, and that is deliberate. The visibility bundle is
the caller's **agent id**, not the harness name: `_caller_bundle()` in
`mcp_server.py` is `resolve_agent_id`, and a session write without an explicit
scope lands in that bundle. A guessed value such as `"opencode"` matches none of
the three visible conditions (`default`, the caller's bundle, empty) and would be
invisible to everyone, including the writer.

### 1.3 Error pictures

| Answer | Meaning for the plugin |
|---|---|
| `200` | done (`202` acknowledges the initialize notification) |
| `422` | a verdict from the write gate. Logged, **never retried**, not resent under a second id |
| `401` with `plugin update required` | the key is an enrollment key, not a data key. Reported as such, not as "wrong key" |
| `401` without that text | unauthorized. Reported, plugin stays idle |
| `5xx`, timeout, refused connection | recall: turn continues without memory, and recall pauses for the next 5 turns (breaker), which shows nothing rather than the last block. capture: retried on the next turn, same payload |

Two of the calls are bounded even when the other side never answers: the write
(`captureTimeoutMs`, 30 s) and the engine's own message read (`contextTimeoutMs`,
3 s). Neither is awaited by the prompt: a hung call is a failed capture, not a
hung prompt.

The service stamps `source_type` as `mcp` for HTTP clients regardless of what is
sent. That is expected and affects every non-MCP-native client.

## 2. What the Nexus installation side must do

1. Take the agent entry that belongs to this client, or create one: harness
   `opencode`, visibility `private`, role work, type plugin.
2. Hand out its data key. On the service host, from loopback:
   `POST /enroll {"harness":"opencode"}`. The enrollment key is only for `/enroll`.
3. Put the key file where the plugin looks: `~/.nexus-memory/agent_keys/opencode.key`,
   mode `600`. Never reuse another client's key; the plugin does not borrow one.
4. Nothing else. No collection, no index, no schema change.

## 3. Installation on the OpenCode side

From the Nexus repository root:

```bash
mkdir -p ~/.config/opencode/plugins/nexus-memory
cp -r plugins/opencode/index.js plugins/opencode/lib plugins/opencode/package.json \
  plugins/opencode/README.md plugins/opencode/HANDOVER.md plugins/opencode/OPENBOT.md \
  ~/.config/opencode/plugins/nexus-memory/
```

Register it in `opencode.json(c)`:

```jsonc
{
  "plugins": [
    { "package": "./plugins/nexus-memory", "options": { "baseUrl": "http://127.0.0.1:9122" } }
  ]
}
```

Restart OpenCode. For a first look, set `NEXUS_DEBUG=/tmp/nexus-debug.log` and
watch the `prompt-event` line: it shows the shape the engine actually delivers.

## 4. Acceptance

```bash
# a) service alive
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/healthz"

# b) the key is a data key, not an enrollment key
curl -s -X POST "$BASE/write" -H "x-nexus-service-key: $(cat ~/.nexus-memory/agent_keys/opencode.key)" \
  -H 'content-type: application/json' \
  -d '{"content":"acceptance probe","category":"session","access_level":"private","source":"acceptance"}'
# → 200 with an id. A 401 "plugin update required" means an enrollment key was used.
```

Then, in a real session:

1. Ask a question longer than 30 characters that earlier sessions can answer.
2. The block `<Nexus Memory>` shows up as a session instruction with the key
   `nexus-memory`, and in `~/.nexus-memory/agent-selfcheck-opencode.json` the
   recall counter goes up.
3. Answer the turn, end it, and check that a `session` entry appeared with source
   `opencode-plugin` and no guessed bundle: its `scope` is the caller's agent id
   (or the field is empty), never the harness name.
4. Stop the service, ask again: the turn must run normally, the self-check must
   say `service unreachable`, and the next 5 turns must not wait on the timeout.
   The turn after that must show no `<Nexus Memory>` block, not the old one.
5. Point `baseUrl` at a port that accepts connections but never answers, and ask
   again: the prompt must come back at once, because the write is not awaited.
6. `node --test` in the plugin directory: 31 tests.

## 5. What it deliberately does not do

- No block in the text the user typed. It goes to the session instructions, so a
  capture never reads it back, a query never searches it, and a fork does not
  replay it as the user's own words.
- No score threshold and no score or source in a line: measured on 25 real
  questions, a threshold dropped the fitting hits first.
- No extraction, no summaries, no LLM call. A captured turn is stored as written.
- No retry of a rejected write, no failover to another key, no silent second store.
- No memory tool. The agent still has `nexus_*` tools only if its own MCP setup
  provides them; this plugin only adds recall and capture.

## 6. Tuning

`recallLimit` and `recallBudgetChars` are the two dials that matter. 3 and 800 are
the measured default. Raising the limit adds hits without relation before it adds
good ones; lowering the budget below ~600 starts cutting entries mid-sentence.
`breakerTurns` trades responsiveness for latency when the service is down; 5 is
the default, 0 disables the breaker. Many options also read an environment
variable; the list is in the README.
