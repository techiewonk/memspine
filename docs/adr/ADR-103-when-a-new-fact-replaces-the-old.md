# ADR-103: When a new home or job replaces the old one

**Status:** accepted (owner 2026-12-25, option A). Extends ADR-099, ADR-101 and ADR-102.

## Context

"I moved to Lisbon" left Porto current, because only "from Porto to Lisbon" named a home that
ended. "I live in Lisbon" does not say what became of Porto. Both were kept, without a sign.

## Decision

1. **The words first.** "I moved to Y", "I left X for Y" and "no longer live in X" end the one
   known home or job. "Also", "too" and "second home" keep both.
2. **Then dates.** The newest by when it happened is current. An older move becomes history when
   the known home has a stated start; otherwise the two do not fit and the case is unclear.
3. **Then a small model**, only for unclear cases: slot `model.decider.change`, off by default,
   one yes/no question (`replaces`). An answer below `min_confidence` (0.6) is not used.
4. **Else keep both and flag them** (`disputed`). The flag goes when one value is left.
5. A move that could end more than one known home ends none and is flagged.
6. The choice, who made it and how sure it was are stored on the new fact (`claim_change`).
7. `read` never drops one of two current homes or jobs because of a lower score.

Only `resides_in` and `employed_by` are covered. Erasing the move restores the old home.
A model never decides about privacy or deletion.

## Evidence

OpenDecider-nano (q8, CPU, about 0.5 s a question) on 22 sentence pairs written for this test:
no wrong decision at 0.6; it decided 2 of 8 real changes, 7 of 8 second homes or jobs, and left
all 6 unclear pairs open. On 22 further pairs, written after the floor was fixed: again no wrong
decision, 5 of 8 changes and 7 of 8 second homes or jobs decided, 4 of 6 unclear pairs left open.
The other 2 were called "both", which keeps both facts but drops the flag. The sets are small and
self-written, so the slot stays off by default.

## Consequences

- The `onnx` backend of `opendecider` needs onnxruntime and tokenizers only, not torch.
- Two statements inside one message are not compared with each other.
- English wording only (RM-188). Jev can later serve the same slot.
