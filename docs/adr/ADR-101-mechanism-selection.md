# ADR-101: How a layer chooses its mechanism

**Status:** Accepted direction; not implemented (RM-166)
**Date:** 2026-12-25
**Decider:** Repository owner
**Register:** D-125. Uses the `model.decider.<consumer>` slots of ADR-082.

## Decision

Each layer chooses in this order:

1. Configuration sets what is allowed.
2. Rules decide the clear cases.
3. A decision model decides the unclear ones: a local model, or Jev when configured.
4. An LLM is asked only if configuration allows it.
5. If still unsure, use the safe default: keep both facts and flag the conflict.

A model answers one small question. Code checks dates, speaker and evidence, then applies the change
and keeps history. Privacy, permission and deletion are never decided by a model. Every choice is
logged with the option taken and who chose it. No rule may use a benchmark name, category or gold answer.

## Consequences

- With no model configured, behaviour is rules plus the safe default.
- Jev is hosted, so using it sends memory text outside the machine. It stays off unless configured,
  and live calls during development need separate approval.
