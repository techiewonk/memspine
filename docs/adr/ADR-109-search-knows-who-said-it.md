# ADR-109: Search knows who said a message

**Status:** accepted (2026-12-27). D-133.

## Context

An app sends the text of a message and its sender as separate data. Search compared a question only
with the text. "What does Ana like?" could not prefer what Ana said, because "Ana" is not in "I like
tea". On the LoCoMo development part 40.7% of the questions had all their evidence in the results.
With the name written into the text by hand it was 61.3%.

## Decision

1. **The search indexes read "Ana: I like tea"** (`write.index_sender`; on in the `assistant`
   template, off elsewhere). The text is made from the stored message at the moment it is indexed.
   Nothing more is stored, and the message itself stays as it was.
2. **The sorting step (reranker) reads the same text,** in every template.
3. **The name is the sender's name, else the id.** "user", "assistant" and the like are no names.
4. **A question finds its speaker by id, by the whole name, or by the first name** when only one
   person has it.
5. **Nothing of another message goes into this text.** `write.index_view` can copy words of the message
   before; that would keep words of a private or erased message, so it stays off.
6. **Erasing a person takes the name out of the indexes too:** their messages go, and the others are
   indexed again from the changed record.

## Tried and left out

- The date in the search text: 57.4% instead of 58.2% on LoCoMo, and 2 won and 4 lost on BEAM.
- The search text alone or the sorting step alone: 45.2% (with the date) and 48.8%. Both are needed.

## Results (development parts only)

Measured off against on, name only, no date. The "final" arm is this change.

| Benchmark | off | on | change | what it measures |
|-----------|-----|-----|--------|------------------|
| LoCoMo | 40.7% | **58.2%** | **+17.5** (104 won, 2 lost) | does an answer match the gold answer |
| BEAM | 39.4% | 39.4% | none | — |
| HaluMem | 32.7% | 32.7% | none | — |
| OP-Bench (official overall) | 0.233 | 0.188 | **-0.046** | adversarial robustness (sycophancy, irrelevance, diversity) |

The LoCoMo gain is the point of the change: a question about a person now reaches what that person
said. Of the two it lost, both are questions about a thing, not a speaker; writing the name into the
text moved the ranking enough to drop the one result that held the answer.

OP-Bench is the same mechanism seen from the other side. The same ranking change that helps a
speaker question slightly hurts the adversarial probes: near-duplicate messages, now all tagged with
the same speaker, crowd the top of the results, so the retrieved set is a little less varied (the
"diversity" sub-score falls the most). It is the understood cost of the mechanism, not a defect, and
the development part of OP-Bench is only four conversations, so the figure is small and noisy. The
change is off in `base` and `simple`; it is on only in `assistant`, whose questions are the ones the
LoCoMo gain is about. The owner accepted this trade on 2026-12-27.

## Consequences

- A store written before has the old search texts until `Engine.rebuild()`.
- A person who changes their name keeps the old one in the search text of older messages.
- Adversarial robustness (OP-Bench) is a little lower where the change is on; see Results.
