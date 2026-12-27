# Benchmark categories: where each one is solved

Which benchmark categories exist, which memory scenario covers them, and which phase builds it.
Worked out on 2026-12-25 from the public labels and counts, papers and our October development runs.

**Rules.** Categories show *what* memory must handle; they never decide *how*. Solutions are generic and
are built on our own invented examples. LoCoMo, OP-Bench, BEAM and HaluMem may be studied in
their development part only ([BENCHMARK-PLAN](BENCHMARK-PLAN.md)).
MemoryAgentBench, ConvoMem, PrefEval and StateMemBench stay blind and are scored once (REL-07).
LongMemEval is excluded by the owner. No benchmark data goes into this repository.

Scenario N is tracker row RM-(166+N) in [PROVIDER_TODO](../docs/PROVIDER_TODO.md), the only place for status.

## Skills

| Label | Skill | Scenarios | Phase |
|---|---|---|---|
| **F** | Forgetting | 21, 44 | 19 |
| **X** | Attacks and secrets | 11 (37 repeated false claims) | 19 (37: v0.5) |
| **U** | Update changed facts | 1, 2, 3, 9, 33 (15 derived totals) | 20 (15: v0.5) |
| **S** | Save the right facts | 4, 7, 10, 12, 13, 43 | 21 |
| **W** | Whose fact it is | 5, 6 (38 users kept apart) | 21 (38: 19) |
| **T** | Time and order | 8, 25, 36 | 22 |
| **R** | Find and join facts | 16, 17, 23, 26 (32 what the assistant said; 35 long history) | 23 (32, 35: v0.5) |
| **C** | Complete lists, counts, summaries | 24 (14, 34 summaries) | 23 (14, 34: v0.5) |
| **N** | Not known, or not relevant | 18, 29 (irrelevant), 30 (false claims about the past) (31 repetition) | 23 (31: v0.5) |
| **P** | Personal use | 27, 28, 39, 40 | v0.5 |
| none | No benchmark label | 19, 20, 22, 41, 42 | v0.5 |

## Main benchmarks

| Benchmark | Category | Sub-category | Scenarios | Phase |
|---|---|---|---|---|
| LoCoMo (development) | Single-hop | One fact, one place | 5, 16 | 21, 23 |
| | Temporal | When; how long | 8, 25 | 22 |
| | Multi-hop | Joining facts; lists; counts | 23, 24 | 23 |
| | Open-domain | Likely or implied answers | 26 | 23 |
| | Adversarial | Wrong person; never said | 5, 18, 30 | 21, 23 |
| OP-Bench (development) | Irrelevant | Easy: unrelated question | 29 | 23 |
| | | Hard: wrong person, interest, context, behaviour | 5, 29 | 21, 23 |
| | False agreement | Fact, value, detailed or vague false memory | 30 | 23 |
| | Diversity | Same topic keeps coming back | 31 | v0.5 |
| MemoryAgentBench (blind) | Changed facts | One step, at 4 history lengths | 1, 35 | 20, v0.5 |
| | | Several steps, at 4 history lengths | 1, 23 | 20, 23 |
| ConvoMem (blind) | Assistant facts | 1-6 pieces of evidence | 32 | v0.5 |
| | Changing facts | 2-6 pieces | 1, 2, 3 | 20 |
| | User facts | 1-6 pieces | 16, 23 | 23 |
| | Not answerable | 1-3 pieces | 18 | 23 |
| | Preferences | 1-2 pieces | 27 | v0.5 |
| | Implied connection | 1-3 pieces | 26 | 23 |
| PrefEval (blind) | Stated directly | 20 topics | 27 | v0.5 |
| | Shown by a choice; mentioned in passing | 20 topics each | 13, 27 | 21, v0.5 |
| StateMemBench (blind) | Status | Old value used after a change or change back | 1, 2, 3 | 20 |
| | Sequence | A total is not recalculated | 15 | v0.5 |
| | Salience | A repeated old value beats the correct one | 1, 37 | 20, v0.5 |
| | Anti-trap | A value that should stay is changed | 1, 4 | 20, 21 |
| | Mixed | Several at once | 1, 2, 3, 4, 15 | 20, 21, v0.5 |

## Other benchmarks (ideas and extra checks)

| Benchmark | Categories | Scenarios | Phase |
|---|---|---|---|
| BEAM | Not known; contradiction; order; time; updates; facts; several sessions | 1, 8, 16, 18, 23, 24, 25, 33 | 20, 22, 23 |
| | Instructions; preferences; summary | 27, 28, 34 | v0.5 |
| HaluMem | Extraction; updates; conflict; several steps; never mentioned | 1, 4, 5, 18, 23, 26, 33 | 20, 21, 23 |
| | False premise; applying a fact | 27, 30 | 23, v0.5 |
| LoCoMo-Plus | Hidden cause, state, goal, value | 26, 39 | 23, v0.5 |
| PersonaBench | Basic; social; subjective; outdated preference; 4 noise levels | 1, 5, 27, 35 | 20, 21, v0.5 |
| PerLTQA | Profile; relationships; events; dialogues | 5, 16 | 21, 23 |
| EverMemBench | Group recall; duration; rules; conflicts; updates | 1, 5, 23, 25, 28, 33 | 20, 21, 22, 23, v0.5 |
| PersonaMem | Latest preference; recommend; apply elsewhere | 1, 27 | 20, v0.5 |
| MemTrace, Ground Truth First | Now, earlier, missing, contradicted; expired facts; injection | 1, 3, 11, 18, 33, 36 | 19, 20, 22, 23 |
| MemDerive | Time; rules; chains; totals | 15, 24, 25 | 22, 23, v0.5 |
| MemForm, ASB, CPB | Poisoned content; attacks; repeated false claims | 11, 37 | 19, v0.5 |
| TOFU, MUSE | Is deleted information gone (ideas only: they test models) | 21 | 19 |
| LaMP, MemoryCD | Guess a tag or rating from history | 13 | 21 |

## Categories with no full scenario yet

Candidates for RM-221; the owner agrees the list before any is built.

| Category | Seen in |
|---|---|
| Fill in a tool's inputs from memory | Mem2ActBench |
| Why something changed, and how it developed | PersonaMem, MemTrace |
| A group member's style, skill or role | EverMemBench |
| Learn a sorting rule from examples | MemoryAgentBench |
| Known pitfalls and workflows of an environment | LongMemEval-V2 |

## Weakest results so far (October development runs, not measured again since)

| Label | Result | Planned |
|---|---|---|
| **N** | OP-Bench: 72 of 80 irrelevant questions and 38 of 40 false-memory questions failed | Phase 23 |
| **W** | LoCoMo: 39 of 154 failures used the wrong person's fact | Phase 21 |
| **R** | LoCoMo: 26 never found, 14 found and then cut | Phase 23 |
| **C, T** | LoCoMo: 10 incomplete lists or counts, 6 wrong dates | Phases 23, 22 |

A further 20 of the 154 were judge or dataset errors.
