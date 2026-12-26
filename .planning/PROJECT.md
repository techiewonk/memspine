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

See [REQUIREMENTS.md](REQUIREMENTS.md): 44 requirements, BASE to REL.

### Out of Scope

See the table in [REQUIREMENTS.md](REQUIREMENTS.md).

## Context

- **Sources of truth:** decisions in `docs/adr/` and the register in `docs/memspine-structure-plan.md`;
  task status in `docs/PROVIDER_TODO.md`; plan and order of work in `.planning/ROADMAP.md`. If a plan
  and a decision disagree, the decision wins.
- **History:** 102 decision records. The code was restructured several times, last on 2026-12-25.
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

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Archive old plans, one new plan (owner 2026-12-26) | About 12 plans described code that has changed | ✓ Done |
| Privacy and forgetting come first (owner 2026-12-26) | A forget request strengthened the fact | - Pending |
| Rules and small local models by default (owner 2026-12-26) | Private, free, runs on a CPU | - Pending |
| Core first, the rest in v0.5 (owner 2026-12-26) | A finished version sooner | - Pending |
| An enabled model may download itself (owner 2026-12-26) | Enabling it in settings is the consent | - Pending |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase:** move proven requirements to Validated, move dropped ones to Out of Scope with the
reason, log decisions, and correct "What This Is" if it drifted.

**After each milestone:** review every section, the core value and the out-of-scope reasons.

---
*Last updated: 2026-12-26 at the start of v0.4*
