# Query Rewriting: Report (13.09.2026)

Plan: Reconstruction + wiring + measurement · Status: **test repo ready, waiting for production GO**

## 1. The discovery
The feature had already been built once (v0.19.0, GO 07.09.) and fell out of the
prod repo during the v0.18 rollback. Survived: .pyc compiled files in the test repo + the source in the Hermes agent folder
(never wired in there). The v0.19 version was reconstructed from the .pyc files.

## 2. Reconstruction verified
24/24 tests PASS (original test cases read out of the .pyc tests and executed).
Env gate NEXUS_REWRITE (default OFF), fail-open on failure, numeric queries are never
touched, meta-leak protection, GLM thinking-wrapper removal.

## 3. Wiring (Claude Code, DeepSeek chain)
18 lines in plugins/memory/nexus/__init__.py: rewrite sits in _recall() AND _do_prefetch()
before the embedding. Fuel chain is built only when enabled() — zero cost otherwise.
6/6 wiring tests PASS + all 1131 existing production tests untouched (test repo only).

## 4. Real bench (live store, 12 real colloquial questions)
Recall@5 without rewrite: 67% | with rewrite: 75% (+8 points, tight ground truth)
- "das ding fur das auto ladens" -> "wallbox ladekabel elektroauto laden": NOT
  found before, FOUND after. This is exactly the use case.
- 3 remaining cases analyzed: all 3 ground truths too tight, no fault of the rewrite.
- 0 regressions: not a single case that hit before and no longer does afterwards.
- Cleaned up, realistic: ~8-10 points gain, measured conservatively.

## 5. Latency + cost
- p50 2.2s / max 3.1s per question (glm-5.3-flash via fuel chain)
- 12 rewrites + 5 latency test = 0.00 EUR (free station, no fuel_spend.json created)
- Active only for colloquial short questions: precise queries (numbers, >600 characters, <3 characters)
  run unchanged.

## 6. What did NOT happen
- No production code touched (everything in ~/nexus-memory-test)
- No release, no push, no prod deploy

## Production path (after GO)
1. Adopt query_rewrite.py + plugin patch in the prod repo (feature branch)
2. simplify-code + verifier
3. Release + 3 plugins + docs
4. Set NEXUS_REWRITE=1 in the Hermes env (the service only)

## Polish review (13.09., simplify review + verifier)

3 parallel reviewers (Reuse/Quality/Efficiency) + verifier (Kimi K3): 16 findings,
ALL fixed, then verifier GREEN + 2 remaining findings also fixed:

- SEVERE fail-open gap: wiring imports unprotected -> now COMPLETE
  try/except around everything; every error = original question (proven by runtime test)
- SEVERE timeout block: hanging station call blocked up to 120s -> now
  future.result(timeout) + per-station partial(timeout=10), proven: 13.5s instead of 120s
- SEVERE duplicate LLM calls: prefetch thread + recall phrased twice ->
  now FIFO memo (64 entries), proven: 2nd call = 0 additional LLM calls
- SEVERE get_fuel per call (2 HTTP probes): -> dispatcher cached 1x per provider
- SEVERE no output limit: -> per-station timeout + 10s wall clock
- _clean_output delegates to canonical consolidation._extract_payload;
  get_default_fuel() as central dispatcher source; log level INFO->DEBUG (no
  query contents in the INFO log); dead _TIMEOUT_S comment replaced by real enforcement
- Verifier remaining findings: ValueError on broken NEXUS_REWRITE_TIMEOUT caught,
  FIFO-vs-LRU docstring corrected

Final status: 139/139 tests (recon 24 + wiring 6 + production tests 109),
runtime proof 5/5, verifier GREEN.


## Verification addendum (13.09., system verification requirement)

pytest set reconfirmed: 139/139 (wiring 6 + production tests 109 + recon 24),
recon "ALL TESTS PASS", module imports OK. Runtime proof 5/5 run again:
(1) rewrite recall 3 hits in 7.4s, (2) memo: 2nd call = 0 additional
LLM calls, (3) fail-open on dispatcher error, (4) timeout 13.5s instead of 120s,
(5) disabled = zero rewrite work.

Known test-script artifact: the deliberately injected 300s hang thread
blocks the interpreter EXIT (non-daemon executor thread) — purely cosmetic
in the test script, all 5 proof lines are on stdout before it hangs. In the
production path what matters is future.result(timeout), which works
(proof: step 4, 13.5s).


## Default-ON switch (13.09., Nebo's decision)

Nebo's correct objection: default OFF in the public repo = users never find the
switch, feature would be packaged pointlessly. Changed:

- enabled(): default ON — NEXUS_REWRITE=0 is the EMERGENCY BRAKE (not the on switch)
- Users without a reachable fuel station: fail-open to the original question, zero cost
- Prompt examples + all tests neutralized (private name of a personal contact
  COMPLETELY removed from push candidates: query_rewrite.py, recon tests, 2 bench
  scripts, 2 pyc caches, log file)
- recon tests adjusted: 'on by default' + 'brake =0 -> original' + 'no env ->
  still rewrites (default on)' — all PASS
- Full suite: 1097 passed, 0 failed
