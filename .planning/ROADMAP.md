# Roadmap: memspine

## Overview

The engine, its nine memory types and its replaceable stores are built and were checked again on 2026-12-26
([audit](audit-2026-12-26/README.md)). The weak part is the behaviour people notice: of 44 memory
scenarios, 3 work fully. v0.4 finishes the base and makes the core of memory reliable (28 scenarios);
v0.5 covers the other 16.

Benchmark categories, sub-categories and the phase that solves each: [BENCHMARK-MAP](BENCHMARK-MAP.md).
How each phase is checked on them, and the caches: [BENCHMARK-PLAN](BENCHMARK-PLAN.md).

## Milestones

- ✅ **v0.1 Engine, Stores and Release Hardening** - Phases 1-17 (closed; [history](archive/before-v0.4/ROADMAP.md))
- 🚧 **v0.4 Core Memory** - Phases 18-24 (in progress)
- 📋 **v0.5 Wider Memory** - planned after v0.4

v0.2 and v0.3 were plan names, not releases; their open items were checked and moved here or dropped.

## How Every Phase Runs

1. **Agree:** the owner chooses the expected behaviour from examples (`/gsd-discuss-phase`).
2. **Today:** what exists, what is switched off, what is missing (start from the audit).
3. **Plan:** exact files in the current structure (`/gsd-plan-phase`).
4. **Build:** rules, then a small local model, else keep both and flag. A language model is optional.
   A model never decides privacy, permission or deletion.
5. **Prove:** invented examples in several wordings, including cases where memory must not change;
   the full check with 0 new failures; a separate review; one local commit per step.

## Phases

### 🚧 v0.4 Core Memory (In Progress)

- [x] **Phase 18: Finish the Base** - The base is clean: the local model is finished, examples work, no setting is silently ignored, and one check covers everything.
- [x] **Phase 19: Privacy and Forgetting** - A request to forget works, erasing a person is complete, secrets stay hidden and users are kept apart.
- [ ] **Phase 20: One Method for Changing Facts** - The method that works for homes and jobs works for every kind of fact.
- [ ] **Phase 21: What Counts as a Fact** - The right facts are stored about the right person, in many wordings.
- [ ] **Phase 22: Time** - Dates, order, duration and earlier states are answered correctly.
- [ ] **Phase 23: Finding the Answer** - The right memories come back, complete, and memspine says when it does not know.
- [ ] **Phase 24: Release Check** - v0.4 is proven on real services and measured once.

## Phase Details

### Phase 18: Finish the Base
**Goal**: The base is clean: the local model is finished, examples work, no setting is silently ignored, and one check covers everything.
**Depends on**: Nothing
**Requirements**: BASE-01, BASE-02, BASE-03, BASE-04, BASE-05
**Scenarios**: none
**Code**: `config/`, `runtime/`, `providers/`, `docs/`, `tests/integration/`
**Success Criteria** (what must be TRUE):
  1. In a default setup, 'I live in Lisbon now' after 'I live in Porto' is decided by the local model, or both facts stay flagged
  2. The README quickstart runs as written in a fresh folder
  3. A setting that has no effect is rejected with a message that says why
  4. The full check, including the integration folder, ends with 0 failures
**Plans**: 5 plans (refined when the phase is planned)

Plans:
- [x] 18-01: Finish, test, document and commit the local model (ADR-105)
- [x] 18-02: Fix the README quickstart and guide examples, with a test that runs them
- [x] 18-03: Connect or reject settings and helpers that do nothing
- [x] 18-04: Repair the storage contract test, formatting and skip review; add the integration folder to the full check
- [x] 18-05: Split the remaining large modules and remove the import exception

### Phase 19: Privacy and Forgetting
**Goal**: A request to forget works, erasing a person is complete, secrets stay hidden and users are kept apart.
**Depends on**: Phase 18
**Requirements**: PRIV-01, PRIV-02, PRIV-03, PRIV-04, PRIV-05, PRIV-06
**Scenarios**: 11, 21, 38, 44
**Code**: `trust/`, `workers/windows/forget.py`, `ingest/`, `api/engine/erasure.py`, `api/engine/writing.py`, `read/pipeline/scope_guard.py`
**Success Criteria** (what must be TRUE):
  1. After 'Forget that I live in X' and a hard forget, no store returns X
  2. After erasing a person, no message, fact, summary or search hit from them is left
  3. A spoken password is not readable in any read result
  4. One user's private message is not returned to another user of the same space
  5. A fact corrected by hand is replaced by a later move
**Plans**: 5 plans (refined when the phase is planned)

Plans:
- [x] 19-01: Expected behaviour as tests, and the decision record ([detailed plan](phases/19-privacy-and-forgetting/19-CONTEXT.md))
- [x] 19-02: Forget requests
- [x] 19-03: Erasing a person
- [x] 19-04: Secrets and hostile text
- [x] 19-05: Users in one space; view, correct, remove

### Phase 20: One Method for Changing Facts
**Goal**: The method that works for homes and jobs works for every kind of fact.
**Depends on**: Phase 19
**Requirements**: CHG-01, CHG-02, CHG-03, CHG-04, CHG-05, CHG-06, CHG-07, CHG-08, CHG-09; REL-08 at the end of this and every later phase
**Scenarios**: 1, 2, 3, 9, 33
**Code**: `derive/knowledge/`, `semantics/`, `store/`, `trust/claim_disputes.py`, `workers/windows/resolve.py`
**Success Criteria** (what must be TRUE):
  1. 'I no longer like chess' ends the like and does not leave both
  2. 'I started a new job at X' replaces the old job
  3. Late or edited messages give the same memory as messages in order
  4. Unclear changes keep both facts, flagged, for every kind of fact
**Plans**: 5 plans (refined when the phase is planned)

Plans ([detailed plan and order](phases/20-one-method-for-changing-facts/20-CONTEXT.md)):
- [ ] 20-01: Review the stored contract of one claim with many labels (ADR-100)
- [ ] 20-02: Build it, with replay, erase and rebuild proven
- [ ] 20-03: Give each kind of fact its change rule in the vocabulary, read by one resolver; own method and settings per memory type (rule and resolver built; the local model for unclear cases is not)
- [ ] 20-04: Endings and corrections (built by rules, in review; open cases in the detailed plan)
- [ ] 20-05: Late, edited and conflicting messages (edits, removals, private changes and moves out of order built; two people who disagree is not, RM-199)

### Phase 21: What Counts as a Fact
**Goal**: The right facts are stored about the right person, in many wordings.
**Depends on**: Phase 20
**Requirements**: FACT-01, FACT-02, FACT-03, FACT-04, FACT-05, FACT-06, FACT-07, FACT-08, FACT-09
**Scenarios**: 4, 5, 6, 7, 10, 12, 13, 43
**Code**: `derive/information/`, `services/decider/`, `memories/associative/entity_index/`
**Success Criteria** (what must be TRUE):
  1. Jokes, plans and guesses are not returned as facts
  2. 'My sister lives in Oslo' is stored about the sister
  3. A reworded fact does not appear twice
  4. 'Yes, exactly' confirms what the assistant said
**Plans**: 5 plans (refined when the phase is planned)

Plans:
- [ ] 21-01: Compare small local models for reading messages on our own examples
- [ ] 21-02: The local model adds facts in the background, each with its quote; fact or not, clear goals only, and who it is about
- [ ] 21-03: Same person, same fact, agreement
- [ ] 21-04: Habits, preferences and sensitivity
- [ ] 21-05: References across messages

### Phase 22: Time
**Goal**: Dates, order, duration and earlier states are answered correctly.
**Depends on**: Phase 21
**Requirements**: TIME-01, TIME-02, TIME-03
**Scenarios**: 8, 25, 36
**Code**: `ingest/`, `derive/information/`, `read/pipeline/timeview.py`, `read/legs/temporal.py`
**Success Criteria** (what must be TRUE):
  1. A visit mentioned as 'last weekend' has a date
  2. 'How long between A and B?' returns the gap
  3. 'Where did I live in 2020?' returns the home of that time
**Plans**: 3 plans (refined when the phase is planned)

Plans:
- [ ] 22-01: Dates on every kind of fact
- [ ] 22-02: Order and duration
- [ ] 22-03: Questions about an earlier date

### Phase 23: Finding the Answer
**Goal**: The right memories come back, complete, and memspine says when it does not know.
**Depends on**: Phase 22
**Requirements**: ANS-01, ANS-02, ANS-03, ANS-04, ANS-05, ANS-06, ANS-07, ANS-08, ANS-09, ANS-10
**Scenarios**: 16, 17, 18, 23, 24, 26, 29, 30
**Code**: `read/`, `compose/`, `services/decider/`
**Success Criteria** (what must be TRUE):
  1. A question whose answer was never said returns a clear 'not in memory'
  2. 'Which cities did I visit?' returns all of them or says the list is incomplete
  3. A question that needs two sessions returns both facts
  4. The documented default search settings are the ones in the default template
  5. A question that has nothing to do with the user gets no personal memories
  6. 'As I told you, I live in Rome' does not become true when memory says Porto; the result marks the conflict
**Plans**: 5 plans (refined when the phase is planned)

Plans:
- [ ] 23-01: Kind of question, and rewriting or splitting it
- [ ] 23-02: Enough evidence, 'not in memory', no irrelevant memories, and false claims about the past
- [ ] 23-03: Complete lists and joining sessions
- [ ] 23-04: Conclusions marked as concluded
- [ ] 23-05: Measure and choose the default search settings

### Phase 24: Release Check
**Goal**: v0.4 is proven on real services and measured once.
**Depends on**: Phase 23
**Requirements**: REL-04, REL-05, REL-06, REL-07, REL-08
**Scenarios**: none
**Code**: `tests/integration/`, `evals/`, `docs/provider_verification/`
**Success Criteria** (what must be TRUE):
  1. All live-service tests pass and are recorded
  2. A clean commit has a recorded full run with 0 failures
  3. Speed, memory use and benchmark results are written down with their limits
**Plans**: 3 plans (refined when the phase is planned)

Plans:
- [ ] 24-01: Live services
- [ ] 24-02: Recorded full run and separate review
- [ ] 24-03: Speed, memory and benchmark measurement

### 📋 v0.5 Wider Memory (Planned)

Phases are numbered when v0.4 closes.

- **Using memory well**: RM-193 preferences in advice (with strength and end date); RM-194 standing instructions; RM-197 do not repeat a topic; RM-198 what the assistant said earlier
- **Memory over time**: RM-180 session summary; RM-181 update derived memory when facts change (redo only affected facts); RM-185 context budget (works today); RM-186 fading (works today); RM-200 long summary; RM-201 long or noisy history
- **Wider coverage**: RM-188 other languages; RM-203 repeated false claims; RM-205 goals and reminders; RM-206 learned skills; RM-207 images and documents; RM-208 crash and retry (works on SQLite today)
- **Restructuring messages**: RM-220 incoming messages become clear, complete sentences; the original is kept
- **More scenarios**: RM-221 beyond the 44
- **After the brain**: RM-222 prompt optimisation

## Progress

**Execution Order:** 18 → 19 → 20 → 21 → 22 → 23 → 24

| Phase | Milestone | Plans Complete | Status | Completed |
|-------|-----------|----------------|--------|-----------|
| 18. Finish the Base | v0.4 | 5/5 | Closed; RM-212 (four mixed modules) left open | 2026-12-26 |
| 19. Privacy and Forgetting | v0.4 | 5/5 | Closed; RM-223 (LadybugDB leftovers) left open | 2026-12-27 |
| 20. One Method for Changing Facts | v0.4 | 0/5 (3 partly built) | In progress | - |
| 21. What Counts as a Fact | v0.4 | 0/5 | Not started | - |
| 22. Time | v0.4 | 0/3 | Not started | - |
| 23. Finding the Answer | v0.4 | 0/5 | Not started | - |
| 24. Release Check | v0.4 | 0/3 | Not started | - |
