# memspine

## What This Is

`memspine` is an open-source, event-sourced memory engine for AI agents: one `Engine` API over a write
pipeline, search with a graph, and background learning. It is the engine, not a product. Nine memory
types sit on an append-only event log; every other store can be rebuilt from it. Pre-alpha, Python 3.13.

## Core Value

An agent remembers what is true now, knows what was true before, and forgets what it is told to forget: on the user's own machine, with every store and model replaceable by configuration.

## Current Milestone: v0.4 Core Memory

**Goal:** the core of memory is reliable: privacy, changing facts, what counts as a fact, time, and
finding the answer, with generic solutions.

**Target features:**
- A clean base with a small local decision model switched on
- Forgetting, erasing and secrets that work as people expect
- One method for every kind of fact change
- The right facts about the right person, with the right dates
- Complete answers, and a clear "not in memory"

## Requirements

### Validated

Checked against the code on 2026-12-26 ([audit](audit-2026-12-26/README.md)):

- ✓ Event log, rebuildable stores, layered configuration, clear failures (CORE) - v0.1
- ✓ Nine memory types write and read through the real pipeline (MEM) - v0.1
- ✓ Hybrid search, reranking, token budget, graph (RET, ADR-081, ADR-092, ADR-093)
- ✓ Memory firewall, hard erase with proof (GOV, ADR-095), with the gaps in PRIV-01 to PRIV-06
- ✓ Replaceable stores and models behind one configuration block each (ADR-081, ADR-082)
- ✓ Both dates and the time zone on facts (ADR-102)
- ✓ A stated move or job change ends the old one (ADR-099, ADR-103)
- ✓ Hosted Jev as an optional decider, tested on a fake server only (ADR-104)

### Active

See [REQUIREMENTS.md](REQUIREMENTS.md): 47 requirements, BASE to REL.

### Out of Scope

See the table in [REQUIREMENTS.md](REQUIREMENTS.md).

## Context

- **Sources of truth:** decisions in `docs/adr/` and the register in `docs/memspine-structure-plan.md`;
  task status in `docs/PROVIDER_TODO.md`; plan and order of work in `.planning/ROADMAP.md`. If a plan
  and a decision disagree, the decision wins.
- **History:** The code was restructured several times, last on 2026-12-25.
- **Code layout:** `ingest / derive / read / compose / store / trust / runtime / api / memories /
  semantics / services / providers`; `derive` is split into information, knowledge, wisdom and run.
- **Known limits:** live databases and real GLiNER models were not part of the 2026-12-26 check.

## Constraints

- **Generic solutions**: no tuning to a benchmark, and no held-out question is read or tuned on.
- **Local first**: rules, then small local models on a normal CPU. No paid calls without approval.
- **Slim core**: torch and transformers never enter the core install.
- **One claim, many labels**: a fact is stored once (ADR-100).
- **If unsure, keep both and flag** (ADR-101); privacy, permission and deletion are never decided by a model.
- **Separate local commits**; other branches and pushes follow the owner's standing rules.

## Key Decisions

Every owner decision of 2026-12-25 and 2026-12-26. A new decision gets a row here and, if it changes
a contract, a record in `docs/adr/`.

| Area | Decision | State | In the plan |
|------|----------|-------|-------------|
| Structure | Folders follow the steps: information, knowledge, wisdom, run; crowded files split; skeleton first, then the brain | Built; the largest files remain | BASE-05 |
| Structure | A fact is stored once; memory type, layer and tags are labels on it (ADR-100) | Direction accepted, not built | CHG-01 |
| Structure | Each memory type and layer has its own method and settings | Partly | CHG-09 |
| Brain | Order of deciding: configuration, rules, small model, language model only if allowed, else keep both and flag (ADR-101) | Built for homes and jobs | CHG-02 |
| Brain | Local model first and on by default; it may download itself when enabled (ADR-105) | Built | BASE-01 |
| Brain | Jev is supported directly, off for now; the key only from the environment; a live call needs approval (ADR-104) | Built, tested on a fake server | - |
| Brain | A model never decides privacy, permission or deletion | Rule for every phase | PRIV, CHG |
| Brain | Understand messages with rules and small local models by default; a language model is optional | Not built | FACT-01 to FACT-09 |
| Change | Every kind of fact has its change rule in the vocabulary (one at a time, several, never changes), read by one resolver; endings and corrections follow it (ADR-107) | Owner chose 2026-12-26; endings, corrections and the rule built; the local model for unclear cases is not | CHG-02 to CHG-05 |
| Facts | A stated move or job change ends the old one; a plain restatement goes to the model; unsure keeps both, flagged (ADR-099, ADR-103) | Built for homes and jobs | CHG-02, CHG-03 |
| Facts | The newest by when it happened is current; the older stays as history (ADR-102) | Built for homes and jobs | CHG-03, TIME-03 |
| Time | Both dates are kept: when it happened and when it was said (ADR-102) | Built; visits and other events have gaps | TIME-01 |
| Time | Time zones are kept: the sender's if given or found, else the default 00 (UTC) | Built | TIME-01 |
| Forgetting | A summary that used a deleted message is rewritten without it during sleep | Built | PRIV-01 |
| Forgetting | Privacy and forgetting come first after the base | Done (Phase 19) | PRIV-01 to PRIV-06 |
| Forgetting | 'Forget that ...' hides the matching memories at once, gives the app the list, and deletes them for good after a confirmation; it never counts as support | Owner chose 2026-12-26; Phase 19 | PRIV-01 |
| Secrets | Passwords, keys and card numbers are masked before saving; the value is never stored, so it cannot be told back | Owner chose 2026-12-26; Phase 19 | PRIV-03 |
| Sharing | In one memory space a user's messages and facts are private to them until they or the app mark them as shared | Owner chose 2026-12-26; Phase 19 | PRIV-05 |
| Sharing | Only its author may unshare, correct or delete a memory that others can see; the app itself always can | Owner chose 2026-12-26; built (ADR-106) | PRIV-05, PRIV-06 |
| Forgetting | Erasing a person removes their own messages and every fact about them; what others said stays with the name replaced by '[removed person]', and no fact about them is made from it again | Owner chose 2026-12-26; Phase 19 | PRIV-02 |
| Method | Features that are off are switched on one at a time: agree the behaviour, test on our own examples, keep it only if it helps and breaks nothing | Owner chose 2026-12-26 | Phases 20 to 24 |
| Brain | A local language model (Ollama) reads messages, finds facts and writes summaries when it is available; otherwise rules and small models do the work. It never decides privacy, permission or deletion | Owner chose 2026-12-26; not built | CHG, FACT |
| Brain | Three or four local models are compared on our own examples (correct, wrong changes, speed) before one becomes the default | Owner chose 2026-12-26; downloads approved | 21-01, moved before 20-03 |
| Order | Changing facts (Phase 20) comes next, then the other switched-off areas | Owner chose 2026-12-26; in progress | CHG |
| Change | A fact that ends without a new value is no longer current and stays as history with its end date; no opposite fact is made | Owner chose 2026-12-26; Phase 20 | CHG-05 |
| Change | Only clear words, or a model that is sure and passes the rule check, may end a fact; otherwise both stay, flagged | Owner chose 2026-12-26; Phase 20 | CHG-02, CHG-07 |
| Change | An edited message is read again: facts of the old text are closed as wrong, the old text stays as history until it is forgotten | Owner chose 2026-12-26; Phase 20 | CHG-06 |
| Change | Two people who disagree: both statements stay, flagged and returned with the speaker; about themselves a person's own word counts more | Owner chose 2026-12-26; Phase 20 | CHG-07 |
| Privacy | A change told in private leaves the facts of a wider group as they are: the group keeps the old home until its owner says or shares the new one there | Owner chose 2026-12-27; built in Phase 20 (ADR-108), in review; replaces the ending in every copy | CHG-05, PRIV-05 |
| Change | Removing a message (forget, hard erase or edit) heals the changed-fact group: an ending with no source left is archived, a reader note follows the now-current fact, a stale dispute clears — so it reads as if the message was never said, and a rebuild matches (ADR-110) | Owner chose 2026-12-28; built in Phase 20 (Finding 3 follow-up); 38 scenario cases + repros green | RM-226 |
| Change | Moves told out of order form one chain: the place a move left links it to the move that went there, so "from Porto to Lisbon" and "from Lisbon to Braga" leave only Braga current in any arrival order; the date rule stays for a home stated later (ADR-111) | Owner chose 2026-12-28 (dates + from→to links); built in Phase 20 | RM-227 |
| Search | The search reads a message as "Ana: ..." so a question about a person reaches what that person said; name taken at index time, nothing extra stored (ADR-109). On in the `assistant` template, off elsewhere | Owner chose 2026-12-27; built. LoCoMo 40.7%→58.2%; BEAM/HaluMem unchanged; OP-Bench 0.233→0.188 (accepted cost) | RM-219 |
| Questions | A question is restructured (rewritten or split) before the search; the original is searched too | Splitting exists, off by default; rewriting not built | ANS-08 |
| Messages | Incoming messages are restructured into clear, complete sentences; the original is always kept as the evidence | Future, v0.5 | RM-220 |
| Scenarios | All 44 scenarios are tracked one by one; more are added after them | 28 in v0.4, 16 in v0.5; 29 and 30 moved forward 2026-12-26 because they had the weakest results | RM-167 to RM-210, RM-221 |
| Scenarios | Solutions are generic; no benchmark name, category or held-out question is used to tune | Rule for every phase | REL-07 |
| Scenarios | Every benchmark category and sub-category is linked to a scenario and a phase; categories without a scenario are listed | Mapped | [BENCHMARK-MAP](BENCHMARK-MAP.md), RM-221 |
| Scenarios | Real benchmarks also check the scenarios, at the end of each phase and not only at the release: only the development part is read, on local models; blind and held-out parts stay unread | Owner asked 2026-12-27; from Phase 20 on | REL-08 |
| Scenarios | Development sets: LoCoMo, OP-Bench, BEAM and HaluMem; first run now as a baseline; memory is measured first, answers of a local model second; a phase stays open while a loss is not explained or fixed | Owner chose 2026-12-27 | [BENCHMARK-PLAN](BENCHMARK-PLAN.md), REL-08 |
| Facts | Order after the baseline: first a private change leaves the group's fact alone, then the sender's name in search, then the local model finds facts in messages, then two people who disagree | Owner chose 2026-12-27 | 20-CONTEXT, Phase 21 |
| Facts | Rules store clear facts at once; the local model reads the same messages in the background and adds the rest; every fact quotes the words it comes from; without a model the rules still work | Owner chose 2026-12-27; not built | Phase 21 (21-01, 21-02) |
| Facts | A goal is stored only when it says something specific that lasts; the message itself is always kept | Owner chose 2026-12-27; not built | Phase 21 (FACT-01, FACT-07) |
| Work | Caches are used wherever they cannot change a result | Owner asked 2026-12-27 | [BENCHMARK-PLAN](BENCHMARK-PLAN.md) |
| Later | Prompt optimisation comes after the brain has decisions to measure; `prompts/optimize.py` is kept | Future | RM-222 |
| Work | One new plan; old plans are archived; status only in the tracker | Done | - |
| Work | Core in v0.4, the rest in v0.5; for each phase agree the behaviour, then build | In use | - |
| Work | A separate local commit for each step, only without new test failures; other branches need approval | In use | - |
| Left out | Renaming fields and layers, one single read/write verb, parallel safety checks, separate storage for documents | Kept as a note with the reason | REQUIREMENTS.md, Out of Scope |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase:** move proven requirements to Validated, move dropped ones to Out of Scope with the
reason, log decisions, and correct "What This Is" if it drifted.

**After each milestone:** review every section, the core value and the out-of-scope reasons.

---
*Last updated: 2026-12-28, during Phase 20*
