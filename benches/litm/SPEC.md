# Bench Spec: Lost-in-the-Middle (LitM) Adaptation

As of: 13.09.2026 · Status: build in progress (GO given)
Repo: ~/nexus-memory-test (test repo, NO production code)
Plan: ~/.hermes/plans/memory-adaption-litm.md

## 1. What is measured

The auto-recall block (prefetch) injects memories as a text block into the prompt.
When the decisive info is in the MIDDLE of the block, models overlook it more often
("Lost in the Middle"). This bench measures how often that happens and checks whether
reordering the block increases the hit rate.

## 2. Bench design

### 2.1 Test data (synthetic, NO real data)

- 45 sessions, 8 fake memories each (= 360 injection blocks)
- Each session has exactly 1 "needle" (targeted fact line with a unique ID
  such as N-0042), placed by rotation: beginning / middle / end
  (15x per position, rotated across sessions)
- Needles come from 3 topic areas (15 each): home infrastructure, voice, projects —
  same distribution across positions
- Distractor memories: plausible-sounding fake facts (naming scheme
  DIST-<n>), thematically close but without the needle info
- Fixtures file: benches/litm/fixtures.jsonl (one record per session)

### 2.2 Prompt format

Each question is asked ALONE with the injection block (no further
system context), exactly in the plugin format:

    [category] score=0.87: Text ...

Block header as in the plugin: "Nexus Memory active. Relevant memories are
automatically injected." — followed by the items, budget 2400 characters
(NEXUS_PREFETCH_CHARS default in production).

### 2.3 Models (chain, NEVER training tier)

- Main measurement: glm-5.3-flash:cloud (production main, both variants)
- Cross-check: kimi-k3:cloud (verifier model, only sample of ~15 questions)
- Cost: ~450 cloud calls main measurement + ~15 cross-check, cent range,
  budget cap 2.00 EUR total, checkpoint resume after every chunk of 10

### 2.4 Metrics

| Metric | Definition |
|--------|-----------|
| hit | needle ID correctly named in the answer |
| position_hit | hit rate per placement (beginning/middle/end) |
| litm_gap | hit(beginning) minus hit(middle) — the damage |
| tokens | measured block size per variant |
| latency | p50/p95 per variant (call duration) |

## 3. Variants

| ID | Name | Arrangement | Change |
|----|------|-----------|----------|
| BASE | Baseline | score order as in production (top score first, graph items at the back) | none |
| B1 | Edge Placement | best 2 items at block START + block END, rest in the middle, graph items stay at the back | item order in the finished block |
| B2 | Summary Layer | 1-line summary per item as preview, full text only for top 2 | item content |

B1 = pure reordering in the _do_prefetch output (order only, no
code logic in the plugin changed — variants are reordered in the bench harness).
B2 = summaries come from the fixtures (prebuilt, no LLM cost
in the bench), full-text truncation as in production.

## 4. Procedure

1. **A — Build bench:** generate fixtures.jsonl (haus-betrieb), harness
   (benches/litm/run_bench.py, Claude Code), cross-check baseline FIXTURES
2. **B — Measurement:** measure BASE (checkpoint every 10 questions), measure B1,
   if litm_gap(BASE) >= 5 points: also measure B2; otherwise B2 is dropped
3. **C — Evaluation:** results.json + bericht.md, verifier checks the numbers
   (Kimi K3), the agent summarizes

## 5. Success criteria (HARD, for production)

- hit(middle) B1 vs BASE: at least +10 percentage points
- hit(overall) B1: not worse than BASE (tolerance -1 point)
- tokens: B1 same as BASE (reordering changes nothing), B2 smaller
- latency p95: at most +10 percent
- Below +5 points = honestly report as "not production ready"
  (lesson from reranking bench: +3.2 was too weak)

## 6. Roles

1. haus-betrieb: fixtures.jsonl (45x8 fake memories + needles + questions)
2. Claude Code (coder, DeepSeek chain): run_bench.py + variants + checkpoint
3. Start, monitor, and evaluate the measurement
4. verifier (Kimi K3): cross-check the numbers
5. Report + GO question for production

## 7. Guardrails

- Only fake data (naming scheme N-/DIST-), no family, financial,
  or user data
- NEVER training-tier models; only glm-5.3-flash + kimi-k3
- Mac mini load: bench runs checkpoint-based, stop immediately when Nebo is working
- Production code (plugins/) is touched ONLY after a new GO decision
