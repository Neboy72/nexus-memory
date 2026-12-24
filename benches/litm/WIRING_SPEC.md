# Wiring Spec: hooking in query_rewrite (test repo, env-gated)

Task: hook the reconstructed file src/nexus_memory/query_rewrite.py (ready, 24/24 tests PASS in tests/test_query_rewrite_recon.py) into the plugin's recall path.

## Where
1. plugins/memory/nexus/__init__.py — _recall() (line ~506): rewrite the query BEFORE the embedding.
2. plugins/memory/nexus/__init__.py — _do_prefetch() (line ~374): same rewrite for the auto-prefetch query.

## How (surgical)
- Lazy import in the function body: from nexus_memory.query_rewrite import rewrite_query
- generate_fn: from nexus_memory.fuel_chain import get_fuel; fn = get_fuel(OLLAMA_BASE, OLLAMA_MODEL, _ollama_generate) — OLLAMA_BASE/MODEL as in consolidation.py (env NEXUS_OLLAMA_BASE, NEXUS_CONSOLIDATION_MODEL). get_fuel(None chain) -> None -> rewrite_query returns the original (fail-open).
- Build generate_fn ONLY when query_rewrite.enabled() (otherwise NO fuel-chain call, zero cost).
- rewrite_query(query, fn) replaces query in both cases. as_of remains unchanged.
- NO further changes, NO new dependency, no logging spam (rewrite logs itself via nexus.query_rewrite logger).

## Test
- New tests/test_query_rewrite_wiring.py: 6 cases (recall rewrite via monkeypatched rewrite_query, prefetch rewrite, disabled passthrough, fuel fail-open, as_of intact, no call when disabled via counter).
- pytest tests/test_query_rewrite_recon.py tests/test_query_rewrite_wiring.py must be GREEN.

## Forbidden
- Do not touch anything in the prod repo ~/nexus-memory. No network call in tests (generate_fn always mocked). No change to query_rewrite.py itself.
