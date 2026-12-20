# Nexus Memory for OpenBot

OpenBot agents can use Nexus Memory as a shared, local, self-hosted memory.
This guide shows the two ways to connect them:

- **Automatic (recommended):** the Nexus Memory plugin for OpenCode gives an
  OpenBot agent automatic recall before each turn and automatic capture after
  it. Use this when the OpenBot agent runs on the **OpenCode engine**.
- **Manual tools (optional):** OpenBot's MCP connector adds explicit `recall`
  and `remember` tools to the agent. It works next to the plugin, or as the
  fallback for OpenBot agents on another engine.

Both paths use the same Nexus Memory service and the same collection. A fact
stored by an OpenBot agent is visible to every other Nexus client, and the
other way around. Nothing leaves your machine unless you chose a cloud
embedding provider in Nexus yourself.

> **Scope:** the automatic path is an OpenCode plugin (checked with OpenCode
> 2.6.6 on an OpenBot server on Linux). OpenBot can also run agents on other
> engines; those do not load this plugin. Use the MCP connector there, or the native Nexus plugin for that
> engine if one exists (Claude Code, Hermes, OpenClaw, DeepSeek Harness).

## 1. Run Nexus Memory

Install Nexus Memory and start the HTTP service (`nexus-memory serve`). It
listens on `127.0.0.1:9122` by default. Check it from the machine that runs
OpenBot:

```bash
curl -s http://127.0.0.1:9122/healthz
# {"status":"ok","qdrant":true}
```

If OpenBot runs in a container, `127.0.0.1` inside the container is the
container itself, not the host. Use an address OpenBot can reach (a host or
Tailscale address) and allow that host in the Nexus service environment before
restarting it:

```bash
NEXUS_ALLOWED_HOSTS=<nexus-host>:9122
NEXUS_ALLOWED_ORIGINS=http://<nexus-host>:9122
```

`127.0.0.1` and `localhost` are always allowed. The agent key is still
required on every data route.

## 2. Enrol an agent key for OpenCode

Each client gets its own key. On the Nexus host, from loopback:

```bash
curl -s -X POST http://127.0.0.1:9122/enroll \
  -H "x-nexus-service-key: $(cat ~/.nexus-memory/service_auth.key)" \
  -H 'Content-Type: application/json' \
  -d '{"harness":"opencode","label":"OpenBot"}'
```

The answer contains `agent_id` and `key`. The key is shown once. Put it into
the key file of the OpenBot user:

```bash
mkdir -p ~/.nexus-memory/agent_keys
chmod 700 ~/.nexus-memory/agent_keys
[ -f ~/.nexus-memory/agent_keys/opencode.key ] || install -m 600 /dev/null ~/.nexus-memory/agent_keys/opencode.key
# paste the key into that file (one line, no quotes)
```

The key file is created only if it does not exist yet, so repeating these
commands never empties an existing key.

Use the home directory of the operating-system user that runs OpenBot, not
your own if they differ. A server install often runs OpenBot as its own user;
in a container put the file where that container can read it. Never reuse
another client's key and never put a key into OpenBot's or OpenCode's
configuration file.

## 3. Install the OpenCode plugin

Copy this directory (`plugins/opencode/` in the Nexus repository) into the
OpenCode plugins directory that OpenBot uses. On a standard OpenCode setup
that is `~/.config/opencode/plugins/`. From the Nexus repository root:

```bash
mkdir -p ~/.config/opencode/plugins/nexus-memory
cp -r plugins/opencode/index.js plugins/opencode/lib plugins/opencode/package.json \
  plugins/opencode/README.md plugins/opencode/HANDOVER.md plugins/opencode/OPENBOT.md \
  ~/.config/opencode/plugins/nexus-memory/
```

Only the runtime files are copied; the repository's `test/` folder is not
needed in the plugins directory.

Register the plugin in `~/.config/opencode/opencode.json` (or
`opencode.jsonc`). If the file already exists, add the entry to its existing
`plugins` array and keep everything else:

```jsonc
{
  "plugins": [
    {
      "package": "./plugins/nexus-memory",
      "options": { "baseUrl": "http://127.0.0.1:9122" }
    }
  ]
}
```

Set `baseUrl` to the address OpenBot can reach (for example the host or
Tailscale address from step 1). There is no npm install and no build step; the
plugin is a plain file tree and needs Node 22+ (which OpenCode already uses).
The default `keyFile` is
`~/.nexus-memory/agent_keys/opencode.key` for the user running OpenBot.

Restart OpenBot, then start a fresh agent session. The plugin loads with
OpenCode; no other OpenBot setting is needed.

## 4. Optional: give the agent explicit memory tools over MCP

The plugin only injects remembered context and stores finished turns. It does
not add `recall` or `remember` tools. If the agent should also search or save
facts deliberately, add Nexus Memory as an HTTP MCP server in OpenBot:

```text
URL:    http://<nexus-host>:9122/mcp
Header: x-nexus-service-key: <the agent key from step 2>
```

Save it as an MCP server and assign it to the agent under
**Marketplace → Apps** in OpenBot. Then the agent can call `recall` to look
something up and `remember` to store a durable fact with a source. Both the
plugin and the MCP tools write to the same store.

## 5. Check that it works

1. In a new session, ask the agent a question that earlier sessions can
   answer (more than 30 characters). Open the self-check file of the OpenBot
   user:

   ```bash
   cat ~/.nexus-memory/agent-selfcheck-opencode.json
   ```

   It should report `"health": "ok"`, and `recalls` should go up with
   `"detail": "injected"` or `"no relevant entries"`. On a successful recall
   the model also receives one `<Nexus Memory>` block as a session instruction
   with the key `nexus-memory`; your own message stays untouched.

2. Finish a turn and check the file again: `captures` goes up and `detail`
   shows `stored <id>`. The turn is stored as a `session` entry with source
   `opencode-plugin` in the agent's own bundle.

3. Optional direct check of the key (from a machine that can reach Nexus):

   ```bash
   curl -s -X POST http://127.0.0.1:9122/write \
     -H "x-nexus-service-key: $(cat ~/.nexus-memory/agent_keys/opencode.key)" \
     -H 'Content-Type: application/json' \
     -d '{"content":"acceptance probe","category":"session","access_level":"private","source":"acceptance"}'
   ```

   `200` with an id means the key is a data key. `401` with
   `plugin update required` means the enrollment key was saved by mistake:
   repeat step 2 and store the returned `key`, not the installation key.

If the plugin is not loaded, OpenBot is using another engine or looks in a
different OpenCode config directory. If recall finds nothing, check that the
agent key works and that Nexus already holds facts for this agent or the
chosen access level (`accessLevel`, default `private`).

## 6. Limits and privacy

- The plugin captures only the last human message and the last assistant
  answer as a `session` episode. Tool calls, tool output and reasoning are not
  stored.
- Recall and capture fail open: when Nexus is down or slow, OpenBot continues
  without memory instead of hanging the turn.
- Access level defaults to `private`. A write without an explicit scope lands
  in the caller's own bundle (its agent id), not in a guessed harness bundle.
- Nexus Memory is external to OpenBot's built-in agent memory. Its facts are
  not shown in OpenBot's Memories panel; inspect them with `recall`, the Nexus
  CLI or its web dashboard.
- To uninstall, remove the plugin folder, delete the plugin entry from
  `opencode.json` and remove the agent key from the Nexus installation if you
  no longer want this client to connect.

More details: [README.md](README.md) lists every option and default, and
[HANDOVER.md](HANDOVER.md) has the HTTP contract and acceptance tests.
