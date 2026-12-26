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
**Current focus:** Phase 18, Finish the Base

## Current Position

Phase: 18 of 24 (Finish the Base)
Plan: Not started
Status: Ready to plan
Last activity: 2026-12-26 - old plans checked and archived, v0.4 roadmap written

Progress: [░░░░░░░░░░] 0%

## Accumulated Context

### Decisions

Decisions are in PROJECT.md (Key Decisions) and `docs/adr/`. Owner choices of 2026-12-26: archive old plans;
privacy first after the base; rules plus small local models by default; core in v0.4 and the rest in
v0.5; agree the behaviour of each phase, then build without stopping unless something is unclear.

### Pending Todos

None yet.

### Blockers/Concerns

- The local model code for 18-01 is in the work tree, not committed: 3 tests expect the old settings, and docs and the full check are open.
- Live database tests need Docker running (Phase 24).
- Status is kept only in `docs/PROVIDER_TODO.md`; this file only says where work stopped.

## Session Continuity

Last session: 2026-12-26
Stopped at: v0.4 plan written
Resume file: None
