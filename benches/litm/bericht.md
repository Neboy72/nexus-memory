# LitM Bench: Report (13.09.2026)

Plan: ~/.hermes/plans/memory-adaption-litm.md · Spec: benches/litm/SPEC.md

## Question
Did the model find the important info less often when it was in the middle of the block
(Lost in the Middle)? Is rebuilding the memory block worthwhile?

## Numbers (measurement A through C complete)

Main measurement, 45 sessions x 8 entries, glm-5.3-flash:cloud:
- base: 45/45 hits, beginning 15/15, middle 15/15, end 15/15, litm_gap = 0.0
- b1 (reordering): also 45/45
- b2 (preview layer): also 45/45

Staged runs with larger blocks (distractors denser):
- 16 entries (1262 characters): base 100% at all positions
- 24 entries (1861 characters): base 15/15 beginning, 15/15 middle, 15/15 end;
  b1 13/15 beginning (2 misses ONLY in b1)
- 32 entries (2460 characters, real block size): base 15/15 at all
  positions; b1 14/15 beginning

Cross-check kimi-k3:cloud (sample of 15 questions, 24 entries): all cells 5/5.

Tokens: b2 saves only with existing summaries (8-item fixtures:
662 vs 757 characters). Staged fixtures have no summaries; there
b2 is identical to base (noted honestly).

## Conclusion (per spec criteria)

- litm_gap(BASE) = 0.0. The success criterion "hit(middle) +10 points" is
  unreachable from 100% and unnecessary.
- Cause: GLM-5.3-Flash thinks before every answer (reasoning step) and reads
  the block completely in the process. Kimi-K3 confirms the pattern.
- Decision: production rebuild B1/B2 NOT needed. Plugin untouched.

## Effort + cost

Around 750 cloud calls total (main measurement 135, staged runs 270, cross-check 30,
rest self-test/debug). Cent range, 2-EUR cap respected. Mac mini load:
runtimes p95 under 2 seconds per call, checkpoint-based.

## Open
- Cron sorting (21 active, deletion list as a proposal) from the old handoff.
