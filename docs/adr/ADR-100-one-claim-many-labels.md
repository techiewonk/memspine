# ADR-100: One claim, many labels

**Status:** Accepted direction; not implemented. The stored contract needs its own review before code.
**Date:** 2026-12-25
**Decider:** Repository owner
**Register:** D-124. Extends ADR-088 (`SemanticEnvelope` is the one canonical claim).

## Context

One message, "I moved from Lisbon to Porto", is stored as one raw record and three fact records.
The same details are held three times: record fields, the claim envelope and string tags. They can
disagree. Each memory type except `semantic` is also fixed to one layer, so a claim that matters to
several types or layers has to be copied or linked.

## Decision

- A claim is stored once, with its evidence, speaker, subject, time and history.
- Memory type and layer become labels on the claim. A claim may carry several.
- Typed fields are the truth. Tags are generated from them and are never read back as a second source.
- Graph, profile, summaries' indexes and search remain rebuildable views.
- Links are kept only for real relations, lineage ("came from") and replacement ("replaced by").
- The raw message (L0) stays a separate record: it is the evidence, not a copy of the claim.
- A derived text (summary, pattern, standing answer) is its own record with parents. It says
  something new, so it is not a label.

## Must hold

- Erasing a source removes every label and view that depended only on it.
- Privacy, trust and quarantine belong to the claim. A label can never widen who may see it.
- Replay of the event log gives the same labels.
- Distinct statements stay distinct: "left Lisbon" and "lives in Porto" are two claims with one source.

## Open before implementation

1. The label field, its event for adding or removing a label, and the index.
2. Which of the three move facts are separate claims and which are only labels.
3. Which code reads tags today and moves to typed fields.
