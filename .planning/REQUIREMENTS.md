# Requirements: memspine v0.4 Core Memory

**Defined:** 2026-12-26
**Core Value:** An agent remembers what is true now, knows what was true before, and forgets what it is told to forget: on the user's own machine, with every store and model replaceable by configuration.

Task status lives only in [docs/PROVIDER_TODO.md](../docs/PROVIDER_TODO.md); the boxes here are ticked when a phase is verified.
Finished v0.1 requirements: [archive](archive/before-v0.4/REQUIREMENTS.md), checked again in [audit](audit-2026-12-26/README.md).

## v1 Requirements

### Base

- [x] **BASE-01**: The small local model decides unclear home and job changes in the default template; it downloads by itself on first use, from pinned and checksum-verified files (RM-166)
- [x] **BASE-02**: A new user can copy the README quickstart and the guide examples and they run (RM-215)
- [x] **BASE-03**: Every accepted setting does something: unused ones are connected or rejected with a clear message (`namespaces.<ns>.policies`, `read.graph_leg_k`, usage limits, unused cache keys and helpers) (RM-216)
- [x] **BASE-04**: The full check covers the integration folder, the stale storage contract test passes, formatting is clean and every skipped test has a current reason (RM-217)
- [ ] **BASE-05**: No crowded module mixes several jobs, and the import rules hold without an exception (RM-212)

### Privacy and Forgetting

- [x] **PRIV-01**: A request to forget something never counts as support for it; the matching memories are found and offered or removed (RM-187)
- [ ] **PRIV-02**: Erasing a person removes their own messages as well as the facts about them, in every store (RM-187); the graph file holds no leftover memory of the program (RM-223)
- [x] **PRIV-03**: Passwords, keys and card numbers are not kept or shown as plain text by default (RM-177)
- [x] **PRIV-04**: Text that tries to give memspine orders is isolated and never becomes a fact or an instruction (RM-177)
- [x] **PRIV-05**: Two users who share a memory space do not see each other's private messages (RM-204)
- [x] **PRIV-06**: A user can view, correct or remove a memory, and a corrected fact still takes part in later changes (RM-210)

### Changing Facts

- [ ] **CHG-01**: A claim is stored once; memory types, layers and tags are labels on it (RM-213)
- [ ] **CHG-02**: One method decides every kind of fact change: words, then dates, then the small local model, else keep both and flag (RM-166)
- [ ] **CHG-03**: A new value replaces the old one for every single-valued kind of fact, in many wordings; the old value stays as history (RM-167)
- [ ] **CHG-04**: A correction ('Actually X', 'Correction: X') closes the wrong value (RM-168)
- [ ] **CHG-05**: A fact can end without a new value ('I no longer live in X', 'I quit my job', 'I no longer like X') (RM-169)
- [ ] **CHG-06**: Late, repeated and edited messages lead to the same result as messages in order (RM-175)
- [ ] **CHG-07**: Two statements that conflict are both kept and flagged, for every kind of fact and between speakers (RM-199)
- [ ] **CHG-08**: The step that reads a new message is shown the related facts already known (RM-166)
- [ ] **CHG-09**: Each memory type and layer has its own method and settings, chosen by configuration, then rules, then a decision model, and the choice made can be seen (RM-166)

### What Counts as a Fact

- [ ] **FACT-01**: Plans, wishes, guesses and jokes are not stored as facts (RM-170)
- [ ] **FACT-02**: A fact is stored about the right person: the speaker, a relative, a group or 'we' (RM-171)
- [ ] **FACT-03**: Two people with one name stay apart; nicknames of one person are joined (RM-172)
- [ ] **FACT-04**: The same fact said in other words is stored once (RM-173)
- [ ] **FACT-05**: 'Yes, exactly' turns what the assistant said into the user's fact; without agreement it does not (RM-176)
- [ ] **FACT-06**: Small talk is not kept as a fact, and sensitive facts are labelled (RM-178)
- [ ] **FACT-07**: One-off events, habits and lasting preferences are told apart (RM-179)
- [ ] **FACT-08**: 'They', 'it' and 'there' point to the right person, thing or place, across messages (RM-209)
- [ ] **FACT-09**: Fact types that are defined in the vocabulary are really picked up from messages, or removed from it (RM-216)

### Time

- [ ] **TIME-01**: Every fact and event keeps when it happened and when it was said, including visits and trips (RM-174)
- [ ] **TIME-02**: Order of events and the time between them are answered correctly (RM-191)
- [ ] **TIME-03**: A question about an earlier date gets what was true then, without the caller passing a date (RM-202)

### Finding the Answer

- [ ] **ANS-01**: The kind of question (one fact, list, time, several steps) is recognised (RM-182)
- [ ] **ANS-02**: Only memories that help are returned, and memspine knows when there is not enough (RM-183)
- [ ] **ANS-03**: When the answer is not in memory, the result says so clearly (RM-184)
- [ ] **ANS-04**: Facts from several sessions are joined to answer one question (RM-189)
- [ ] **ANS-05**: Lists and counts are complete, or marked as incomplete (RM-190)
- [ ] **ANS-06**: Conclusions that follow from memory but were never said can be reached and are marked as concluded (RM-192)
- [ ] **ANS-07**: The default search settings are chosen by measurement on development data, and the docs name the real default (RM-219)
- [ ] **ANS-08**: A question is restructured (rewritten or split) when that helps it match how memories are stored; the original question is always searched too (RM-182)
- [ ] **ANS-09**: Personal memories stay out of an answer they do not help, including tempting near matches (RM-195)
- [ ] **ANS-10**: A false claim about the past is not accepted: the result shows what memory holds and marks the conflict (RM-196)

### Release

- [ ] **REL-04**: The same tests pass on live Postgres, MongoDB, Neo4j, Redis and Temporal (RM-49, RM-152, RM-165)
- [ ] **REL-05**: One full recorded run on a clean commit has no failures (RM-15)
- [ ] **REL-06**: Speed and memory use are measured on the defaults and the owner approves the limits (PA-053 in the tracker)
- [ ] **REL-07**: Benchmarks are measured once with the final code, on local models, without tuning on held-out questions (RM-219)
- [ ] **REL-08**: At the end of each phase from 20 on, its scenarios are checked on the development part of real benchmarks, before and after, on local models; a loss is explained or fixed (RM-219)

## v2 Requirements

Milestone v0.5, planned after v0.4.

### Using memory well

- RM-193 preferences in advice (with strength and end date)
- RM-194 standing instructions
- RM-197 do not repeat a topic
- RM-198 what the assistant said earlier

### Memory over time

- RM-180 session summary
- RM-181 update derived memory when facts change (redo only affected facts)
- RM-185 context budget (works today)
- RM-186 fading (works today)
- RM-200 long summary
- RM-201 long or noisy history

### Wider coverage

- RM-188 other languages
- RM-203 repeated false claims
- RM-205 goals and reminders
- RM-206 learned skills
- RM-207 images and documents
- RM-208 crash and retry (works on SQLite today)

### Restructuring messages (future)

- RM-220 an incoming message is restructured into clear, complete sentences (who, what, where, when); the original stays unchanged as the evidence, and a fact is never supported by the restructured text alone

### More scenarios

- RM-221 scenarios beyond the 44, each labelled with its benchmark category and sub-category

### Later ideas

- RM-222 prompt optimisation, once the brain has decisions to measure (`prompts/optimize.py`, `ingest/timeparse.py` and `store/export_view.py` are kept for later work)
- Prompt `diff`, `set` and `rollback` commands
- Storage, queue and rate limits per user (`runtime/quotas.py` is built, not connected; no setting offers it)
- WebSocket and gRPC

## Out of Scope

| Feature | Reason |
|---------|--------|
| Renaming `group_id` to `thread_id`, or a layer to "Chronicle" | Names only; no benefit to users |
| One single read verb and one write verb | Breaks callers without adding an ability |
| Safety checks running beside the write | Checking before storing is safer |
| Separate storage types for documents and their parts | Labels on one claim (CHG-01) cover it |
| Deciding privacy, permission or deletion with a model | Owner rule: always deterministic |
| Tuning on held-out or blind benchmark questions | Solutions stay generic |

## Traceability

| Requirement | Phase | Status |
|-------------|-------|--------|
| BASE-01 | Phase 18 | Complete |
| BASE-02 | Phase 18 | Complete; separate review open (RM-215) |
| BASE-03 | Phase 18 | Complete; separate review open (RM-216) |
| BASE-04 | Phase 18 | Complete; separate review open (RM-217) |
| BASE-05 | Phase 18 | Partly: import rules hold; four mixed modules left (RM-212) |
| PRIV-01 | Phase 19 | Complete |
| PRIV-02 | Phase 19 | Partly: erasing works in the default stores; LadybugDB can keep leftover program memory, which is reported but not removed (RM-223) |
| PRIV-03 | Phase 19 | Complete |
| PRIV-04 | Phase 19 | Complete |
| PRIV-05 | Phase 19 | Complete |
| PRIV-06 | Phase 19 | Complete |
| CHG-01 | Phase 20 | Pending |
| CHG-02 | Phase 20 | Partly: a change rule per kind of fact, read by one resolver (ADR-107); the local model for unclear cases is not built |
| CHG-03 | Phase 20 | Partly: built by rules; wordings only the local model can read are open |
| CHG-04 | Phase 20 | Partly: built by rules; a late or far-away correction is open |
| CHG-05 | Phase 20 | Partly: built by rules, private changes included (ADR-108); some wordings open |
| CHG-06 | Phase 20 | Partly: edits, removals (ADR-110) and moves out of order (ADR-111) built; late arrivals without a from→to link open |
| CHG-07 | Phase 20 | Partly: one person's conflicting statements are kept and flagged; two people who disagree not built (RM-199) |
| CHG-08 | Phase 20 | Pending |
| CHG-09 | Phase 20 | Pending |
| FACT-01 | Phase 21 | Pending |
| FACT-02 | Phase 21 | Pending |
| FACT-03 | Phase 21 | Pending |
| FACT-04 | Phase 21 | Pending |
| FACT-05 | Phase 21 | Pending |
| FACT-06 | Phase 21 | Pending |
| FACT-07 | Phase 21 | Pending |
| FACT-08 | Phase 21 | Pending |
| FACT-09 | Phase 21 | Pending |
| TIME-01 | Phase 22 | Pending |
| TIME-02 | Phase 22 | Pending |
| TIME-03 | Phase 22 | Pending |
| ANS-01 | Phase 23 | Pending |
| ANS-02 | Phase 23 | Pending |
| ANS-03 | Phase 23 | Pending |
| ANS-04 | Phase 23 | Pending |
| ANS-05 | Phase 23 | Pending |
| ANS-06 | Phase 23 | Pending |
| ANS-07 | Phase 23 | Pending |
| ANS-08 | Phase 23 | Pending |
| ANS-09 | Phase 23 | Pending |
| ANS-10 | Phase 23 | Pending |
| REL-04 | Phase 24 | Pending |
| REL-05 | Phase 24 | Pending |
| REL-06 | Phase 24 | Pending |
| REL-07 | Phase 24 | Pending |
| REL-08 | Phases 20-24 | Partly: memory baseline (step A) measured 2026-12-27; the answer baseline (step B) and the check at the end of Phase 20 are open |

**Coverage:**
- v1 requirements: 47 total
- Mapped to phases: 47
- Unmapped: 0

---
*Requirements defined: 2026-12-26, after the full check of old plans and code. Statuses checked against the tracker 2026-12-28.*
