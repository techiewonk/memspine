# ADR-107: How facts change, for every kind of fact

**Status:** accepted (owner 2026-12-26). Extends ADR-099, ADR-101 and ADR-103 (homes and jobs).
Built (2026-12-28): endings and corrections (points 1 and 2 by rules, plan 20-04), the change rule
per kind of fact (plan 20-03) and edited messages (point 3, plan 20-05). Not built: two people who
disagree (point 4, RM-199) and the local model for unclear cases (point 5). Later decisions on the
same ground: ADR-108 (a change told in private), ADR-110 (after a removal), ADR-111 (moves told
out of order).

## Decision

1. **A fact can end without a new value.** "I quit my job", "I no longer live in Porto", "I no
   longer like chess": the known fact is closed at the time of the message, stays in history, and
   no opposite fact is written. What was said is kept as its own claim ("Ravi no longer likes
   chess"), which ends the old one, so erasing that message restores it.
2. **Only clear words, or a sure model whose answer passes the rule check, may end a fact.** In
   every other case both facts stay and are flagged `disputed`.
3. **An edited message:** the new text wins and is read again; facts that came only from the old
   text are closed as wrong, not as past.
4. **Two people who disagree:** both statements stay, each with who said it. About themselves a
   person's own word counts more.
5. A local model (Ollama) may be used where it is available. It never decides privacy, permission
   or deletion.

## Endings in detail

- A wrong ending hides a true fact, so the whole sentence must be a plain statement by the speaker.
  Plans, conditions, questions, stories, jokes, text passed on (a pasted chat, a mail to write) and
  statements about somebody else end nothing. "I left Porto" may be a trip and "I left my job
  today" the end of a working day, so they end nothing either.
- The rest of the message counts too: only a greeting or another ending may stand before it, and
  what follows must be the speaker's own "I ..." and must not take it back. Real endings inside a
  longer message are therefore missed by the rules and left to the local model.
- Erasing the message restores every fact it ended, each copy for its own people.
- "I quit my job" ends the one known job. With several known jobs none is guessed; the message is
  kept as an unresolved note (`ambiguous_ending`).
- The ending's own date counts: "I was laid off in 2015" does not end the job of today. A date
  still to come ends nothing.
- A fact said before its ending but received later is stored as history, and so is an ending
  older than the last time the fact was said. A fact stated again after its ending is current again.
- A fact kept once per audience ends only in the copies whose readers can all see the message
  (ADR-108, owner 2026-12-27).
- "I don't like X" without "any more" stays a dislike.

## What a second value means

Each kind of fact carries a `change` rule in the vocabulary (`semantics/catalog.json`), read by one
resolver:

| `change` | Kinds | A second value |
|---|---|---|
| `one` | home, workplace, employer, spouse, partner, where something is, due date | clear words replace the known one; otherwise both stay, flagged |
| `fixed` | birthplace | both stay, flagged: a conflict |
| `many` | everything else that lasts: likes, goals, friends, belongings, health | both hold; each ends only when it is said |
| `once` | events | never replaced |

- `likes` and `dislikes` are opposites: the newer one ends the older for the same thing only, and
  only when it is said as plainly as an ending. "Sometimes I hate chess" or a text to translate
  leaves both.
- A partner is read only from a plain "my wife is called Ana". "My wife, Ana, died" or "my
  girlfriend, Mia, moved to Rome" says nothing certain about today, so nothing is stored.
- Where somebody grew up and their home country may have several true values ("Porto", "Portugal"),
  so they are not flagged. Workplace and place have the same problem until places can be compared.
- The model of ADR-105 was checked on homes and jobs, so it is asked about those only. For other
  kinds an unclear change is flagged.
- An allergy, illness or medicine ends only on clear words, never by a model.

## Corrections in detail

A correction says the known fact was wrong, not that it is over. The wrong fact is kept, but the
time in which it held is empty, so no date and no "used to" reads it as true (RM-168).

| Words | What happens |
|---|---|
| "Actually / Sorry / No, I live in Lisbon, not Porto." | Porto was wrong, Lisbon holds; also for jobs and partners. More than a day after Porto it is a change, so Porto becomes past |
| "Correction: I live in Lisbon." | The same, however long after, when exactly one home is known; also for jobs; with several, nothing is guessed and they are flagged |
| "Sorry, it's Lisbon, not Porto." | The same when it replies to the message that says Porto, or comes right after it, within ten minutes. Only an assistant's turn that asks nothing and does not name Porto may stand between: "it" may be the meeting |
| "I meant Lisbon, not Porto." | The same, without the ten minutes |
| "Actually, I live in Lisbon." | Not a correction: it may be new. It is judged like any second value |

The sentence check is the one used for endings: the whole sentence, the speaker's own message, no
quote, joke, question or text to translate. A corrected home also takes back the move to it, and a
fact that arrives after its own correction is stored as if it had come first. Erasing the correction brings
the earlier fact back, or gives it its true end when a later move is what ended it. Hiding a message
(a soft forget) and confirming a request to forget it do the same as erasing it. When another message
still names the new value, both facts stay and are flagged, unless that message says it was a change.

Limit: the corrected value holds from the day of the correction, not from the day of the mistake.

## Edited messages in detail

`edit_message(message_id, new_text)` gives a stored message a new text (RM-175).

- The new text is a new record with the sender, conversation, day and audience of the message. The
  message id moves to it, so replies find it and the same text again changes nothing.
- A fact only the old text stated was wrong; one that another message still states stays. A replaced
  text supports nothing, so a fact ends when every message that stated it was edited or removed. What the
  old text closed comes back. The new text is screened and read like any message.
- Only the author may edit; the application always can. `correct()` on a message does the same.
- A message sent again under a known id with another text stays refused, so an id reused by mistake
  rewrites nothing. The refusal names `edit_message`.
- A new text the firewall holds back leaves the message as it was. When it is approved, the later of
  the two texts wins.
- Forgetting the message takes every text of it. An edit into a request to forget is refused.

A fact told late ends with the first change after it, not the last one. A change told late moves the
end of the fact it ended forward to its own day; erasing it puts the earlier end back. When the message that ended
a fact is erased, the fact ends with the next change that still stands.

## Consequences

- Endings cover home, employer, partner, likes, dislikes and goals. The change rule covers every
  kind in the vocabulary, but the rules only read those six from a message; the rest needs the
  local model.
- English wordings only (RM-188). Unusual wordings are for the local model (point 2).
