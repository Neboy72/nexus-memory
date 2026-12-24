# Yardstick: retrieval with many questions instead of one

As of 17.11.2026, Nexus 0.22.56. Invocation:

    env -u PYTHONPATH .venv/bin/python benchmarks/messlatte.py

The questions are drawn ONCE and recorded in `messlatte-faelle.json` (local, not in the
repo — they contain verbatim text from the corpus). After that, every comparison runs on the same
questions, and an intervention is measurable pairwise. Without this step no before/after was
possible: the number of identifier cases fluctuated between 8 and 36.

## Result (128 fixed questions)

| Type | Cases | Rank 1 | Top 5 | not included |
|---|---|---|---|---|
| Quote (text verbatim) | 40 | 38 (95 %) | 38 | 0 |
| Keyword (2-4 words) | 40 | 31 (78 %) | 35 | 4 |
| Paraphrase (reworded) | 40 | 16 (40 %) | 27 | 6 |
| Identifier (address, hex, domain) | 8 | 1 (13 %) | 4 | 2 |
| **total** | **128** | **86 (67 %)** | **104 (81 %)** | **12** |

## What 0.22.56 contributed (same 128 questions, with and without the change)

| Type | Rank 1 before | Rank 1 after | Top 5 before | Top 5 after |
|---|---|---|---|---|
| Quote | 37 | 38 | 38 | 38 |
| Keyword | 29 | 31 | 31 | 36 |
| Paraphrase | 13 | 16 | 22 | 29 |
| Identifier | 1 | 1 | 1 | 6 |
| **total** | **80** | **86** | **92** | **109** |

Not found: 20 before, 11 after. No category worse.
(The after-run following the release yielded 104 instead of 109 in the Top 5 — the difference is
usage drift between two runs, not a regression: every retrieval counts as an access and
slightly changes the ranking.)

## What the numbers say

**Quotes are solved.** 95 percent at rank 1, no case without a hit. That is the
coverage rule from 0.22.55, and it holds across more than forty different entries.

**Keywords are usable.** Three quarters at rank 1.

**Paraphrases are the open area.** One quarter to two fifths at rank 1, two thirds
in the Top 5. The finding of the staged diagnosis: BM25 has 31 of 40 paraphrases at rank 1, the
vector only 6 — semantic search is weaker here than the wording, and fusion pulls the
result down from 31 to 18.

**Identifiers remain thin.** Eight cases carry a real identifier; one at rank 1. Too little
for a verdict — targeted cases are needed here instead of chance.

## Two suspects, tested and discarded

Both would have become expensive if I had built them:

1. **Qwen3 instruction prefix on the question side.** Missing in the sentence-transformers branch, is
   set only in the Ollama branch. Measured on 25 cases: with prefix 9 worse, 3 better.
   So not the cause.
2. **The final sorting in the service by usage value.** Three variants measured (usage
   first, relevance first, relevance with usage bonus): identical numbers. So not the
   cause.

## Three measurement errors in earlier runs

All three were in the measurement, not in the product:

1. **Retracted entries were checked too**, although retrieval deliberately hides them.
   The first run counted 8 of 40 quotes as "not included" that are SUPPOSED to be invisible.
2. **"Identifier" was defined too broadly** — every number, including "2026" and "1.1.0". Now only addresses with
   port, hex from eight characters, domains, paths.
3. **The sample was not stable**, so no before/after was possible. Now recorded.

## What could be measured further with

- Paraphrases: `benchmarks/fragen_bauen.py` has a model build questions and reports, per question, the
  share of verbatim words. Sixty of them are in `paraphrase-faelle.json` (local).
- Identifiers: twenty cases by hand, otherwise the number remains meaningless.
- The same list before and after every intervention — otherwise one measures chance.

## Privacy

Sample from the search corpus, items with `doc_id` (scanned invoices, medical letters)
excluded. The generated case files are in `.gitignore` because they contain verbatim text from the
private corpus. Outputs show only short text queries.

## Paraphrases with real rewordings (17.11.2026)

The paraphrase row of the yardstick was built weakly so far: "was steht zu <drei Woerter aus dem
Eintrag> im bestand" repeats the wording and measures nothing. `benchmarks/fragen_bauen.py` therefore has
a model formulate one question each that wants to know the same thing, and reports per question the
share of verbatim words. 60 questions, of which 51 are under 50 percent verbatim.

Result via the service, after excluding cases whose target entry the caller may not see
(25 of 60 carry a private entry — that is not a search error, that is an
access boundary):

| Metric | Value |
|---|---|
| Cases (fair, public target) | 35 |
| Rank 1 | 12 (34 %) |
| Top 5 | 22 (63 %) |
| not found | 8 (23 %) |

Before the exclusion the same questions looked like 8 of 60 (13 % rank 1, 55 % not found).
This number was wrong: it measured the access boundary, not the search. Therefore the yardstick,
since this run, checks the payloads of the targets beforehand and excludes what the caller may not see
— retracted, private, foreign scope.

This honestly quantifies paraphrase performance: around one third at the top, two thirds in the
Top 5, one fifth not at all. The staged diagnosis also says why: of 40 paraphrases BM25 has
31 at rank 1, the vector only 6.

## The reranker: measured and discarded (17.11.2026)

The obvious next step was a cross-encoder that re-sorts the candidates. The
model is available locally (`BAAI/bge-reranker-v2-m3`, multilingual), the code exists in the project
(`src/nexus_memory/reranker.py`), so no new build was needed — only a measurement.

Setup: candidate union from BM25 top 40 and vector top 40 (around 78 pairs per query), then
the cross-encoder over all pairs, rank of the target before and after compared. 83 of the 128
fixed questions are fair (the remaining 45 carry an entry that a public caller may not
see). Device: GPU, after it was noticed that sentence-transformers chooses the CPU
when the device is not specified.

| Metric | without reranker | with reranker |
|---|---|---|
| Rank 1 | 61 of 83 (73 %) | 56 of 83 (67 %) |
| Top 5 | 77 of 83 (93 %) | 74 of 83 (89 %) |
| improved / worsened | — | 12 / 16 |
| runtime per query | — | 1838 ms |

Per question type: quote 24 → 23 first places, keyword 19 → 16, paraphrase 17 → 16, identifier 1 → 1.
The reranker loses everywhere except for real rewordings, where in an earlier
measurement (35 model paraphrases) it helped from 12 to 21 first places — this gain does not outweigh the
losses in the other three types.

**The reason is in the same measurement:** The fusion rank of the correct hits has median 1,
and 90 percent are among the first four. There is nothing to save; the reranker can only
destroy. Rank fusion is better than its reputation — the weak numbers of the paraphrase row
come from the fact that for some questions the correct entry is not in the candidate pool at all,
not from it being sorted incorrectly.

**The proposed condition** (only re-sort when BM25 and the vector disagree on rank 1,
instead of inventing a threshold read off the data): Of the 83 fair questions, both
lists agree in 38 cases, and of those the hit is correct in 35 cases. The condition thus saves
runtime in just under half of the cases — but it does not rescue the losses in the other
half, as the overall numbers show.

**Decision: not built.** Whoever considers this rebuild again later should
read these numbers first. The lever is not in the sorting.

What was measured instead, and where the candidates are really missing: The recall curve on the
35 fair model paraphrases shows how many targets are in the Top k of the respective list —
BM25 15/17/21/25, vector 26/29/31/32, union 17/21/25/33 for k = 10/20/50/100. With 100
candidates per list, 33 of 35 are reachable, with 40 significantly fewer. The pool, not the
order, is the limit.
