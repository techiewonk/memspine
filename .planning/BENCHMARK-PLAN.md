# Benchmark plan: check the scenarios on real data

Owner decisions of 2026-12-27: use real benchmarks, use caches wherever possible, all four development
sets, a baseline now, memory first and answers second, and a phase stays open while a loss is not
explained or fixed. Requirement REL-08. Which category belongs to which scenario and phase is in
[BENCHMARK-MAP](BENCHMARK-MAP.md); status is only in the [tracker](../docs/PROVIDER_TODO.md) (RM-219).

## Data

| Set | Used for development | Never read before the release | Tests mostly |
|---|---|---|---|
| LoCoMo | conv-26, 30, 41, 42 (frozen split) | the other conversations | several facts, time, never said |
| OP-Bench | its frozen development personas | the other personas | unrelated questions, false agreement |
| BEAM (100K part, 20 conversations) | 6 conversations, frozen in step 1 | the other 14 | updates, contradictions, order, time |
| HaluMem (Medium) | 4 users, frozen in step 1 | the other users | updates, conflicts, never mentioned |
| MemoryAgentBench, ConvoMem, PrefEval, StateMemBench | nothing | all of it | once, at the release (REL-07) |

- A new split is made by a fixed hash of the ids, before any question is read.
- Data stays outside the repository and is never published. HaluMem may not be changed or shared; BEAM
  copies keep its licence. Only ids, hashes, counts and our own words about a failure are committed.
- LongMemEval is excluded by the owner.

## What is measured

**Step A, memory (often, no answer model).** Was the right memory stored, found, and marked correctly?

| Measure | Sets |
|---|---|
| The messages with the evidence are among the results | LoCoMo, BEAM |
| The current value ranks above the old one | BEAM updates |
| Both sides of a contradiction are found, and flagged | BEAM contradictions |
| Unrelated or invented memories are not returned | OP-Bench |
| Stored facts against the listed facts: found, missing, wrong, outdated but still current | HaluMem (needs a small new check) |

**Step B, answers (once per phase).** `gemma4:12b` answers and `qwen3.5:9b` scores, so no model scores
itself; both through Ollama, temperature 0, fixed versions. A sample of the scores is checked by hand.
These numbers compare our own versions. They are not comparable with published scores, which use other
models.

## Caches

| Cache | Key | Reused when | Exists |
|---|---|---|---|
| Embeddings and small-model results | model, version, exact text | always, also between versions | for model servers; not added for the models inside memspine: they take about 1 of 16 seconds |
| Built memories | data hash, settings, and a hash of the code that writes memory | only reading or ranking code changed | yes, `--store-cache`; 199 questions gave the same results with and without it, 75 s became 24 s |
| Replies of the local LLM, answers and scores | model version, full prompt, options | the same prompt again | yes |
| Finished questions | version, set, question | a run that was interrupted | yes, by item |

- A cache may change the time, never the result. In each run one conversation is also done without
  any cache; a difference stops the run.
- A change in the writing code always builds the memories again. An old build is never used for new code.
- Every report shows hits, misses and the time without the cached parts.
- Caches live outside the repository, are removed with the data, and have a size limit.
- A reused memory is always opened in the same folder, because the engine refuses a store that was moved.
- Sets run side by side on the CPU; only one job uses the GPU at a time.

## Steps

| # | Step | Done when |
|---|---|---|
| 1 | Freeze the BEAM and HaluMem development parts | ids and hashes are committed; the loader refuses the others |
| 2 | Check the tool on the current code with one conversation per set | the four sets load and run; a repeated run gives the same result |
| 3 | Caches: add the missing keys, prove cached = not cached | tests for a changed text, setting, model and writing code |
| 4 | Stored-facts check for HaluMem; labels from BENCHMARK-MAP on every question | each result line names its scenario |
| 5 | Baseline: the last commit before Phase 20, and the commit of today | step A on all four sets for both; step B for both |
| 6 | Sort the failures by scenario and by place: not stored, stored wrongly, not found, shown wrongly, answered wrongly, faulty question | a list per scenario with counts, most frequent first |
| 7 | Use it: fix what belongs to Phase 20 in a generic way; send the rest to its phase | each fix has our own invented tests first, then step A again |
| 8 | Close the phase: step A and B again, before and after | no loss that is not explained or fixed |

State on 2026-12-28: steps 1 to 3 are done. Step 5 is done for step A only (memory; numbers in
`tests/verification-results/rel08-baseline-20261227/`); the step B baseline (answers of a local
model) has not been run. Of step 4 the stored-facts check for HaluMem is built and in the
baseline (`evals/memspine_evals/stored_facts.py`). Step 6 was done as far as the order of work in
20-CONTEXT; steps 7 and 8 are open for Phase 20.

Steps 5 to 8 repeat for Phases 21 to 24. Step A also runs before each larger commit on one conversation
per set.

## Rules

- A failure shows *what* is missing. The solution must work for other people, places, topics and
  wordings, and gets our own tests; no rule quotes a benchmark's wording or name.
- Small sets give small differences: a change counts only with the number of questions won and lost and
  a sign test, not by the average alone.
- "Unsure, both flagged" is an owner rule. If a benchmark expects a guess, that is explained, not changed.
- No paid API. No memory text leaves this PC.
- Evidence goes to `tests/verification-results/` without benchmark text.
