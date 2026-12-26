# ADR-107: How facts change, for every kind of fact

**Status:** accepted (owner 2026-12-26). Extends ADR-099, ADR-101 and ADR-103 (homes and jobs).
Built so far: endings (point 1, plan 20-04). The other points are decided, not built.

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
- A fact kept once per audience ends in every copy, also when the ending was said in private: the
  others then no longer find it, and are not told why.
- "I don't like X" without "any more" stays a dislike.

## Consequences

- Kinds of facts covered: home, employer, likes, dislikes, goals. Other kinds follow with their
  change rule in the vocabulary (plan 20-03).
- English wordings only (RM-188). Unusual wordings are for the local model (point 2).
