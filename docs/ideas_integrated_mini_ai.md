# IDEA: Built-in Mini AI for Consolidation (Nexus-brain)

As of: 09.09.2026 — Status: COLLECTION OF IDEAS, NOT built. To be decided together.

## The Vision (Nebo's picture)
Nexus Memory brings its own small brain. Sorting/condensing works
COMPLETELY self-contained — whether or not the user has cloud keys. No "piggybacking" on
external models needed for the basic function.

## What consolidation technically needs
- Detect duplicates (2 memories = same content?)
- Write a summary (several lines → 1 line)
- Conflict judgment (new info replaces old? supplements it?)
→ short texts, clear task = SIMPLEST category of AI tasks

## Option A: Bundle (possibly with installer)
+ 100% self-contained from installation, $0 cost, 0 data outflow, Fable's opt-in criticism
  resolves itself (nothing goes out)
+ Uniform experience for ALL users ("it just works")
- 2-4 GB download at setup (installation size grows significantly)
- Quality: weaker than GPT-6/Fable class on nitpicking
  (consequence: more conservative = occasionally leaves a memory unsorted,
   NO data loss)
- Maintenance: we bind a specific model (e.g. Qwen2.5-3B / Llama-3.2-3B /
  Phi-3-mini) that ages over time → update obligation
- RAM: needs 2-4 GB in the background when daemon runs (8GB machines tight,
  16GB okay — MAC MINI M4 16GB = okay, Windows 32GB = okay)

## Option B: Piggyback on user Ollama (ALREADY THE CASE TODAY — fuel_chain level 1)
+ 0 MB extra, $0, private
- Prerequisite: user must HAVE Ollama (not everyone does)
- Nebo's point: "Whoever uses AI already has one" — partly true (Claude Desktop
  users without Ollama are real)

## Option C: Hybrid Levels (recommendation for discussion)
Level 1: built-in mini model (Option A) = DEFAULT, self-contained
Level 2: if user Ollama present → use that (often better than mini)
Level 3: if user cloud keys present + dashboard switch ON → cloud boost (cap $5)
→ Every user has a GUARANTEE of sorting (level 1), boost optional.

## Open Questions for Discussion
1. Is 2-4 GB installation size acceptable for our target audience?
2. Bundle into the installation package (pip size!) or download later on first start?
3. Which model (license! Qwen/Llama/Phi differ)?
4. Mac Mini M4 16GB as reference: mini model + Qdrant + agent simultaneously = RAM check
5. Re-embedding story analogously (bge-m3 "free in minutes") — same UX for the brain?

## Related (already built)
- fuel_chain.py: level logic Ollama→OpenRouter→OpenAI/Nous already exists
- NEXUS_FUEL_BUDGET_USD = $5.00/month default (file lock, fail-closed)
- Dashboard toggles exist (MCP toggle pattern from the agent card UI)
