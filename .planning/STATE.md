---
gsd_state_version: 1.0
milestone: v0.4
milestone_name: Core Memory
status: executing
last_updated: "2026-12-28T00:00:00.000Z"
last_activity: 2026-12-28
progress:
  total_phases: 7
  completed_phases: 2
  total_plans: 31
  completed_plans: 10
  percent: 32
---

# Project State

## Project Reference

See: .planning/PROJECT.md (updated 2026-12-28)

**Core value:** An agent remembers what is true now, knows what was true before, and forgets what it is told to forget: on the user's own machine, with every store and model replaceable by configuration.
**Current focus:** Phase 20, One Method for Changing Facts

## Current Position

Phase: 20 of 24 (One Method for Changing Facts)
Plan: 20-03, 20-04 and 20-05 partly built; last step: moves told out of order form one chain (ADR-111, RM-227), in review
Status: Phases 18 and 19 closed, with two open remainders (RM-212 module split, RM-223 LadybugDB)
Last activity: 2026-12-28 - full check at 7c1cc19f: 14,690 passed, 500 skipped, 0 failed (5 perf tests not run)

Progress: [███░░░░░░░] 32% (10 of 31 plans; phases 18 and 19 closed)

## Accumulated Context

### Decisions

Decisions are in PROJECT.md (Key Decisions) and `docs/adr/`. Owner choices of 2026-12-26: archive old plans;
privacy first after the base; rules plus small local models by default; core in v0.4 and the rest in
v0.5; agree the behaviour of each phase, then build without stopping unless something is unclear.

### Pending Todos

- Phase 20: separate review of ADR-111; two people who disagree (RM-199); the local model for unclear
  cases (step 5); one claim with many labels (20-01, 20-02); the open cases in 20-CONTEXT.
- Phase 21 plans 21-01 and 21-02 come before RM-199 (owner, 2026-12-27).
- The end-of-phase benchmark check (REL-08).

### Blockers/Concerns

- Live database tests need Docker running (Phase 24).
- Status is kept only in `docs/PROVIDER_TODO.md`; this file only says where work stopped.

## Session Continuity

Last session: 2026-12-28
Stopped at: Phase 20, step 4 (late and edited messages): order chain built
Resume file: phases/20-one-method-for-changing-facts/20-CONTEXT.md
