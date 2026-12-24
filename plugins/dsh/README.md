# Nexus Memory — native plugin for the DeepSeek Harness

Auto-recall and auto-capture against an **existing** Nexus Memory installation.
The plugin is a client: it brings no own store, no own
embeddings and no second Qdrant. It attaches the harness to the same
collection `nexus` that Hermes, OpenClaw and the MCP server already use.

- Handover to the agent who maintains the Nexus installation: **[HANDOVER.md](HANDOVER.md)**
- Contract, endpoints, acceptance tests: there, sections 1 and 5

## What it does

**Auto-Recall.** Before the first step of a turn, the last human
message goes to the service (`recall`, `filter_level` = `accessLevel`). The best
hits are appended to the step as one persistent, source-attributed user message:

```
Nexus Memory — 3 relevant entries from earlier sessions:
- [fact · 2026-11-02] …
Use these as background context when relevant; prefer newer evidence when entries disagree.
```

The message carries `source.kind = "nexus-memory"` and is therefore visibly in the
session log (forkable, compactable, traceable) — no silent
prompt manipulation.

**Auto-Capture.** At the end of a turn, the human message and the
last assistant reply are written back as one episodic memory
(`category: session`) via `POST /write` — through the same
write gate as all other clients. Subagent turns and very short turns are
skipped.

Both are **fail-open**: recall has a hard timeout (default 4 s), capture
runs after `turn/end` as fire-and-forget. If the service is down, the turn
continues normally and the log contains a warning.

## Transports

| `transport` | Path | Requirement |
|---|---|---|
| `http` (default) | MCP-over-HTTP `/mcp` + `/write` | a running `nexus-memory serve` |
| `stdio` | `nexus_bridge.py` imports `nexus_memory` | Python with the package installed |

`http` is the normal mode: no Python on the harness side, the same
hybrid search (BM25 + vector + RRF, graph boost, verification) as for all
other agents. `stdio` is the fallback for machines without a service; it
uses `MemoryStore.remember()` / `.recall()` directly.

## Configuration

Everything optional is in `cordis.patch.yml` in the bundle — the only place that
needs adapting on another machine.

| Field | Default | Meaning |
|---|---|---|
| `transport` | `http` | `http` or `stdio` |
| `baseUrl` | `http://127.0.0.1:9122` | Address of the serve daemon |
| `serviceKey` | — | Set the installation key directly (overrides `keyFile`) |
| `keyFile` | `<dataDir>/service_auth.key` or `~/.nexus-memory/service_auth.key` | Installation key: opens **only** `POST /enroll` |
| `agentHarness` | `dsh` | Harness name at enrolment and namesake of its own key; allowed are `[a-z0-9._-]` (1–64 characters) |
| `agentLabel` | `DeepSeek Harness` | Display name that the plugin enters at enrolment |
| `agentKeyFile` | `<dataDir>/agent_keys/<agentHarness>.key` | the harness's own key; the plugin fetches and writes it itself on first start |
| `accessLevel` | `private` | Visibility on read **and** storage level on write |
| `captureCategory` | `session` | Category of auto-captures |
| `recall` / `capture` | `true` | the two halves can be disabled separately |
| `recallLimit` | `3` | maximum hits per turn (previously 5) |
| `recallBudgetChars` | `800` | character budget of the injected block (previously 1600) |
| `recallFilter` | `true` | selection rule on/off; `false` removes categories **and** minimum score |
| `recallExcludeCategories` | `session, entity` | these categories stay out; everything else (including `lesson`, `pattern`, `procedure`, `belief`) passes; empty list = no filter |
| `recallMinScore` | off | minimum similarity score (cosine 0..1); below `0.45` without effect, above it it costs hits |
| `recallTimeoutMs` | `4000` | after that continues without memory |
| `recallMinChars` | `30` | no injection if the last human message is shorter |
| `recallMinWords` | `4` | no injection if it has fewer words |
| `captureMinChars` / `captureMaxChars` | `12` / `1600` | capture limits |
| `captureSubagents` | `false` | also capture turns of subagents |
| `reportIncidents` | `true` | report failed tool calls to `POST /events` so that nightly learning sees them (HTTP transport only) |
| `reportMaxChars` | `2000` | limit of the error text per report |
| `reportPerSessionMax` | `50` | maximum number of reports per session |

The selection itself is made by the **service** (`src/nexus_memory/recall_policy.py`):
category exclusion and minimum score are tools of the same
`recall` call that MCP clients use as well. The plugin decides nothing
itself and only passes the switches through.

The filter is an **exclusion**, not an allowlist: `session`
(session logs) and `entity` (labels like “software: x.com”) stay
out, everything else is knowledge and passes. An allowlist
(`fact`, `rule`, `preference`) silently excluded `lesson`, `pattern`, `procedure` and
`belief` as well — measured on 20.11.2026 this cost three matching
hits in 25 questions.

The minimum score checks **similarity** (cosine, field `relevance`),
not the RRF rank: the normalised rank always gives the top hit `1.0` —
even if it does not match the question. It is **off by default**: in the
measurement it filtered nothing below `0.45` and above that first lost the
matching entries. If nothing remains, **nothing** is injected instead of
filler.

Two installations on the same service need **no** different names: an
entry that already has its own key is never taken over — the second
installation automatically gets its own entry with its own identifier, even
if both are called `dsh`. A separate name (`agentHarness`) is only a
free extra if you want to tell them apart in the dashboard.

Only for `stdio`: `python`, `bridge`, `pythonPath`, `nexusHome`, `dataDir`,
`qdrantHost`, `qdrantPort`, `qdrantExe`, `qdrantStorage`, `ollamaExe`,
`embeddingProvider`, `agentId`, `logDir`.

## Installation

One command sets up everything, the same on macOS, Linux and Windows:

```bash
node scripts/install_dsh_plugin.mjs                  # profile "desktop", harness "dsh"
node scripts/install_dsh_plugin.mjs --harness dsh-win --base-url http://127.0.0.1:9122
```

The script first installs the plugin's packages (`npm install --omit=dev` in the
folder that the profile registers) — without `@deepseek-ai/dsh-llm` and
`@deepseek-ai/schemastery` the harness aborts on load with
`ERR_MODULE_NOT_FOUND`, and the plugin still looks installed.
Prerequisite is Node 22+ and npm.

Then it checks the service, on the first run fetches its own key
(`POST /enroll`), stores it under `<datenverzeichnis>/agent_keys/<harness>.key`
and writes `NEXUS_AGENT_KEY` into `<profil>/.env`. If the existing key is
still valid, nothing is replaced (`--force-enroll` forces it).

After that, restart the harness — bundle lists are only read at startup.

The tools come with the plugin, without an extra step: `recall`, `remember`,
`forget`, `update`, `fact_history`, `report`, `health`, `guardrail_check`
(role `know`). In the harness they are called `mcp__nexus__recall` and so on. If
`NEXUS_AGENT_KEY` is missing, the harness still starts — then only without tools.

Manually, without script:

```powershell
dsh plugin --profile desktop add <absoluter-pfad>/nexus-memory
# restart the harness — bundle lists are only read at startup
```

Check whether the service is reachable and its own key matches:

```bash
curl -s http://127.0.0.1:9122/healthz
KEY=$(cat ~/.nexus-memory/agent_keys/dsh.key)   # installation key opens no data
curl -s -X POST http://127.0.0.1:9122/write -H 'content-type: application/json' \
  -H "x-nexus-service-key: $KEY" \
  -d '{"content":"Probe: DSH writes through the serve daemon.","category":"session","source":"dsh-check","source_type":"session"}'
```

The `stdio` path can be tested without a harness:

```powershell
python plugins/nexus-memory/smoke-test.py
```

## Limits and deliberate decisions

- **No LLM extractor.** Capture stores the turn as an episode; distillation
  into facts is done by the installation's consolidation daemon.
- **Episodic means redundant.** Every turn lands in the store and is subject to
  `session` retention (`SICA_RETENTION_SESSION`, default 7 days).
- **Recall costs time.** Depending on store size, a hybrid recall takes a few
  hundred milliseconds up to ~2 s. Hence the hard limit: better to answer
  without memory than to hang the turn.
- **One access level for both directions.** `private` writes privately and sees
  privately; another agent with `public` does not see these entries.
- **Two keys, two jobs.** The installation key
  (`service_auth.key`) opens only `POST /enroll` and only from loopback.
  Reading and writing work exclusively with the own key in
  `<dataDir>/agent_keys/dsh.key`; the plugin fetches and writes it itself on first
  start. An agent cannot enrol itself again with its own key.

## Uninstallation

```powershell
dsh plugin --profile desktop remove @local/dsh-nexus-memory
```

Then remove the entry from `dsh.profile.bundles` and restart. This changes
nothing in the store — the memories stay where they are.
