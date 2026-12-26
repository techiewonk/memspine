---
gsd_state_version: 1.0
milestone: v0.4
milestone_name: Core Memory
status: planning
last_updated: "2026-12-26T04:09:07.169Z"
last_activity: 2026-12-26
progress:
  total_phases: 0
  completed_phases: 0
  total_plans: 0
  completed_plans: 0
  percent: 0
---

# Project State

## Project Reference

See: .planning/PROJECT.md (updated 2026-12-26)

**Core value:** An agent remembers what is true now, knows what was true before, and forgets what it is told to forget: on the user's own machine, with every store and model replaceable by configuration.
**Current focus:** Phase 20, One Method for Changing Facts

## Current Position

Phase: 20 of 24 (One Method for Changing Facts)
Plan: endings (part of 20-04) built, being checked
Status: Phases 18 and 19 closed, with two open remainders (RM-212 module split, RM-223 LadybugDB)
Last activity: 2026-12-27 - full check at 306c97a2: 14,239 passed, 499 skipped, 0 failed (5 perf tests not run)

Progress: [░░░░░░░░░░] 0%

## Accumulated Context

### Decisions

Decisions are in PROJECT.md (Key Decisions) and `docs/adr/`. Owner choices of 2026-12-26: archive old plans;
privacy first after the base; rules plus small local models by default; core in v0.4 and the rest in
v0.5; agree the behaviour of each phase, then build without stopping unless something is unclear.

### Pending Todos

None yet.

### Blockers/Concerns

- Live database tests need Docker running (Phase 24).
- Status is kept only in `docs/PROVIDER_TODO.md`; this file only says where work stopped.

## Session Continuity

Last session: 2026-12-27
Stopped at: Phase 20, step 1 (endings)
Resume file: None
