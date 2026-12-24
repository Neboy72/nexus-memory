# Nexus Memory — Roadmap

> Learnings from external systems that we can adapt or use as a benchmark.
> Every entry: source, what should be adopted, why, status.

---

## 1. TencentDB Agent Memory — Layer Distillation (L0→L3)

- **Source:** https://github.com/TencentCloud/TencentDB-Agent-Memory (27,038 stars as of 20.09.2026, MIT, last commit 20.09.2026, stable v2.0.1)
- **What:** Four-stage distillation pipeline: L0 raw conversation → L1 atomic facts → L2 scenario blocks → L3 persona, via asynchronous LLM extraction with vector deduplication on write. L2/L3 are injected into the system prompt, L1/L0 as tools on-demand (KV-cache-friendly).
- **Why for Nexus:** Nexus' auto-capture stores turns linearly; a true layer distillation with automatic persona synthesis (L3) is missing. The L1 extraction prompts and the vector dedup logic can be benchmarked directly against our remember pipeline.
- **Status:** Open — not yet started.
- **Next step:** Evaluation deployment on the Mac Mini (SQLite backend + local embeddings, ports 8125/8420/8421), benchmark L1 extraction prompts against Nexus auto-capture.

## 2. Proxy Injection instead of Plugin Mandate (MemoryProxy)

- **Source:** as above — transparent reverse proxy on :8421/:8096 that forwards OpenAI and Anthropic protocols unchanged and hooks in memory injection + write-back.
- **What:** Zero-code integration of arbitrary agents via a base URL change — no plugin, no MCP needed.
- **Why for Nexus:** Complements Nexus' vision of a "universal memory layer for ALL agents": agents without a plugin/MCP path (e.g. third-party coding tools) would still get memory. Could exist as an optional second path alongside the Hermes/OpenClaw plugin and MCP server. Turning L0/L1 into tools in a KV-cache-friendly way is a strong detail compared to our prefetch model.
- **Status:** Open.

## 3. Skill Assets with Review Workflow + Web Panel Governance

- **Source:** MemoryPanel (web UI) + skill asset type with versions, trigger boundaries, execution steps, validation rules.
- **What:** Human governance layer: review assets, share them, manage versions/ownership/usage counts.
- **Why for Nexus:** Nexus only has pure API access; a review panel as a UX benchmark for our (planned) team/governance features.
- **Status:** Open.

## 4. Local Embedding Fallback Strategy

- **Source:** Tencent runs completely locally by default (node-llama-cpp, embeddinggemma-300m GGUF) with an auto-fallback chain.
- **Why for Nexus:** In auto mode, Nexus is currently local-first (HuggingFace `sentence-transformers`; Ollama only on explicit choice); the cloud chain (Voyage → OpenAI → Google → Jina) runs only on explicit choice. Still open: document the quality rating per local tier.
- **Status:** Open.

## Not to adopt (keep differentiation)

These Nexus features Tencent does not have (as of 20.09.2026) — this remains our lead:

- Typed knowledge graph with multi-hop traversal (device/service/person/...)
- Fact history with supersession chain
- Active guardrails (check destructive actions before execution)
- SICA self-improvement with drift/stale detection
- Memory categories with decay and salience
- Source tier boost in RRF ranking
- Webhook subscriptions

## 5. Nexus in the Hermes Plugin Catalog (GO granted 20.09., execution waits for Nebo's go-ahead)

- **Source:** `hermes plugins` system (catalog + install path) in Hermes v0.21.3; plugin passes `hermes plugins validate` completely green (checked 20.09.).
- **What:** Packaging, no rebuild: (1) test install via `hermes plugins install neboy72/nexus-memory` and adjust the repo layout if necessary, (2) write catalog YAML entry (pinned to the exact 40-character commit, category `memory`), (3) add logo from raw.githubusercontent.com, (4) PR to NousResearch/hermes-agent.
- **Effort:** 2-4 hours on our side; then review by Nous (days to weeks, outside our control). Before catalog inclusion, repo shorthand install already works.
- **Status:** GO granted, start as soon as requested (tomorrow/day after) — fresh session for that.

## 6. Dashboard Access: First Start, Change, Reset (set 24.10., execution open)

- **Source:** Finding from 24.10.: read protection is built, the interface around it is not.
- **Finding (measured on the code, `dashboard/server.py`):** (a) If `~/.nexus-memory/dashboard.pass` is missing, `_basic_auth_ok()` removes authentication completely — so a fresh start is open without anyone noticing; (b) the username has a hard-coded default (`NEXUS_DASHBOARD_USER`); (c) no password change while logged in; (d) no "forgot password" — only deleting the file in the terminal.
- **What:** (1) First-start page: no setup present → username + password + repeat, stored only as checksum (0600), everything else locked until then (not open). (2) Change password in the dashboard against the old password. (3) `nexus-memory dashboard-reset` in the console → first-start page returns; the same action must be executable by an agent via terminal. (4) Take over the existing plaintext password file on first start and delete it afterwards (no lockout). (5) Tests: first start, wrong password, reset, legacy state.
- **Additional question:** `dashboard/` is not in the wheel (repo checkout only, see `pyproject.toml` comment) — should it go into the package so that every installation has it at all?
- **Status:** At request (24.10.) NOT today — parked here.
- **Next step:** Prove the fallback path first (legacy password takeover), then first start + change + reset in one go with tests.

## 7. Plugin for DSH (DeepSeek Harness) — automatic injection instead of MCP query (set 03.11., execution open)

- **Source:** `plastic-labs/dsh-honcho` (Honcho ships a ready-made memory plugin for DSH, docs `honcho.dev/docs/v3/guides/integrations/deepseek-harness`); alongside it `kingcharleslzy-ai/dsh-honcho-memory`. Both repos queried on 04.11. and present; a GitHub search for DSH memory plugins returns around two dozen more. There is thus already a small market of DSH memory plugins.
- **What:** A package for DSH that **automatically** injects Nexus' memory into the run and writes turns back, instead of the agent having to query it itself via MCP. DSH is explicitly "everything is a plugin" (Cordis): package with `name`, `inject`, `Config`, `apply(ctx, config)`; tools and hooks are registered there.
- **Why for Nexus:** Nexus would then have four integrations (Hermes plugin, OpenClaw plugin, Claude Code plugin, DSH plugin) and thus cover the second major terminal shell alongside Claude Code. The difference is qualitative: MCP requires the agent to query on its own; a plugin always injects. That was exactly Nebo's point on 03.11.
- **Effort (estimate, unverified):** 1 to 2 focused days including tests, provided the Cordis interface holds what the docs promise. Before any number: read the plugin docs (`deepseek-harness.github.io/deepseek-harness/en/develop/`) and `dsh-honcho`.
- **Honesty:** A DSH plugin is a publication for strangers. The GitHub rule applies: only what is covered by code and tests goes public.
- **Status:** Parked at Nebo's request (03.11.2026), not started.
- **Next step:** Read the interface and the Honcho plugin, present a solid effort estimate, then GO or rejection by Nebo.

## Review Rules for Adaptation Candidates

- Updates to Nexus ONLY after tests on `~/nexus-memory-test/` (HARD rule, see Memory).
- Backups sacred, portability priority.
- No family/financial data in public artifacts.
