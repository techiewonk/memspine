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
**Current focus:** Phase 19, Privacy and Forgetting

## Current Position

Phase: 19 of 24 (Privacy and Forgetting)
Plan: 5 of 5 built and committed locally
Status: Last fixes in a separate check
Last activity: 2026-12-26 - full check at 9448303c: 14,211 passed, 499 skipped, 0 failed (5 perf tests not run)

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

Last session: 2026-12-26
Stopped at: Phase 19 built; narrow separate check of the last fixes, then Phase 20
Resume file: None
