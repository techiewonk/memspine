# ADR-106: Privacy defaults: private unless shared, forget on request, erase a person, mask secrets

**Status:** accepted (owner 2026-12-26). Part 1 is built; parts 2 to 4 are built in the steps of
Phase 19 named below. No model decides any of this: every step is a rule.

## Decision

1. **Sharing (19-05, built).** In one memory space, a message and every fact made from it are seen by
   the people who took part in the conversation, until a user or the app shares them.
   - `assistant` sets `write.stamping: true`: each message records its sender and the people present.
     The assistant, tools and turns without a name are not people. Someone who joins later sees the
     messages from then on, not the earlier ones.
   - A fact, summary or correction takes the audience of its sources. Facts of different audiences
     never merge.
   - `Engine.share(record_id, namespace)` shows a record to everyone in the space; `shared=False`
     takes that back. Only a person who can see the record may change it.
   - A message's own `visibility` always counts: `private` (its author only), `participants` or
     `owner_shared` (everyone in the space).
   - A read with `viewer` returns what that person may see. A read without `viewer` is the app's own
     read and sees everything; `isolation.viewer_required: true` refuses it.
   - A handle or API key bound to a person writes only that person's own messages (and the
     assistant's), because what somebody says can hide or replace their memories. An admin key, or the
     engine itself, imports whole conversations. Any other new record written through such a handle (a
     skill, a plan, a watch, feedback) belongs to that person.
   - An assistant or tool message may name any sender, also through such a handle. It makes no fact and
     hides nothing, but it is shown to the person it names.
   - Whoever knows the id of a conversation can join it. Use ids that cannot be guessed.
   - Everything made from a message has at most the audience of the message. This is enforced where
     every event is stored, so it also covers the background stages. A summary never mixes messages
     with different audiences, and two people's identical private notes stay two records.
   - A `Memory` handle bound to a viewer, and REST with an API key, apply the viewer to every method.
     A person cannot share, correct or delete a memory they may not see. Of those they do see, only
     the author's own may be shared, unshared, corrected, forgotten or deleted (owner, 2026-12-26): what
     was made from messages belongs to the people who said them, a note to the people it was written
     for, and a memory that names nobody to everybody. The app itself can always do all of it.
     A record written through such a handle or key keeps its writer (the engine's own tag `written_by:`), and a correction
     keeps the authors of what it corrects. Work in the background acts for nobody, whoever started it. A write on the same key never replaces another person's
     fact: both stay, flagged. What several people said may be removed by each of them, but shared
     only by the app. The admin routes of REST
     see the whole space. Agent tools and MCP apply it when `ToolContext.viewer` (`--viewer`) is set.
   - A private message of the assistant belongs to the person it is addressed to, else to the last
     person who spoke. Its reply to a private message is private too.
   - People who speak in the same `ingest_messages` call count as present for all of it.
   - `Engine.write` without `participants` is a note of the app and visible to everyone in the space.
     Written through a handle with a viewer, it belongs to that person.
2. **Forget requests (19-02).** "Forget that ..." hides the matching memories of the same sender at
   once, gives the app the list, and deletes them for good after a confirmation. The request is never
   a source of a fact.
   - Hidden means held like a quarantined record, with a tag naming the request: no read, fact or
     summary uses it, and saying the same thing again does not release it. It is stored until the
     answer, so an export still contains it.
   - Rules decide what matches: the same stated fact, or at least three quarters of the named words.
     A weaker match is only suggested. What was made only from a hidden memory is hidden with it.
   - `Engine.forget_requests`, `confirm_forget` and `cancel_forget`, also on the handle and REST. Not
     as MCP tools: there a model makes the call, and a model never decides a permanent deletion.
   - "Forget that I live in Porto, I moved to Lisbon" is stored as two records, so Lisbon is learned.
     "Forget that, I moved to Braga" means the message before, "My salary is 50. Don't store that."
     means its own first part.
   - Only a clear match is hidden: the same fact, the same words, or the named thing as the person's
     own ("my car" is not "my car key" or "I care"). A statement with "not" is not a match for one
     without. Weaker matches are suggested, and a confirmation does not delete them.
   - "Forget everything" hides all of that person's memories in the space, and nobody else's.
   - A request that was taken back stays out of reads, because it repeats the memory's words.
3. **Erasing a person (19-03).** Their own messages and every fact about them are deleted. What others
   said stays, with the name replaced by `[removed person]`, and no fact is made from it again.
   - The name is replaced in place, in the records and in the event log, so ids and other people's facts
     stay as they are. A summary that names the person is deleted.
   - The person is given by sender id or whole name. A name that several senders have, or that is only
     a part of a sender's name, is refused before anything changes. So is a record under legal hold.
   - Their names are the ones they wrote under, without a title, and those the app adds with `names=` (a
     nickname). An id that is no part of such a name counts only where it is written with a capital. A first or last
     name alone counts unless another sender has it. A name that is also a word ("Will", "Can") counts
     capitalised. A name that is also a city or a bird ("Paris", "Robin") is still replaced there.
   - Only fields that hold words or people change. Times, ids, roles and codes never do.
   - What the person's correction had replaced holds again, unless it was closed in another way since.
   - An id counts as a word when others write it in lower case and never with a capital inside a
     sentence. Then a capital at the start of a sentence is not enough to replace it.
   - The sealed audit log (`audit.actions`, off by default) keeps who did what, with the actor's id
     and the short reason code: a change would break its proof. It holds no text of a memory.
   - The name leaves the other texts first and the person's own messages go last, so an erase that was
     interrupted can be repeated with the same id.
   - No list of erased people is kept, not even as a hash: a first name is easy to guess from a hash,
     and a new person with the same name must not be blocked. A new message that names the person is
     therefore stored like any other.
   - Conversation and message ids of the app stay: they refuse an erased message that is sent again.
     A kept message also keeps the hash of its original text, so a copy sent again is recognised.
   - SQLite can leave a stale copy of a moved row in the unused space of its file, also with
     `secure_delete`. No read returns it. Erasing a person or a space and confirming a forget request
     write the file anew (`VACUUM`); a single `forget(hard=True)` does not, and `verify_forget` says so.
   - The LadybugDB file can hold leftover program memory (RM-223), so `verify_forget` lists it as a
     residual risk. `sql_adjacency` does not have it.
4. **Secrets (19-04).** Passwords, keys, card numbers and codes are masked before anything is saved.
   Phone numbers, e-mail and postal addresses are kept, because people ask an assistant to remember
   them.
   - Masking runs at the intake, before the message is fingerprinted or logged: the hash of a short
     code would give the code away. It covers messages with their metadata, direct writes, corrections
     and documents. On in `assistant`, `multi_agent` and `regulated_financial`.
   - A secret said in words is found by a cue ("password", "door code", "PIN") and the look of the
     value (`trust/spoken_secrets.py`), so "the password is easy to forget" stays whole.
   - E-mail moved from the secret patterns to the personal-data patterns (`firewall.pii`).
   - Limits: English cues only; a secret whose cue is in another message is not found; a six-digit
     "PIN code" without a word about a card or a lock is kept as an Indian postal code.
5. **Orders to the assistant (19-04).** A message that tells the assistant to drop its rules is
   quarantined, also when a user wrote it (`firewall.signals.hold_orders`, on in `assistant`). It is
   never searched, no fact is made from it, and repeating it does not release it; a review does.
   Telling about such an order ("the mail said: ignore ...") is ordinary text.

## Consequences

- An app that serves several people from one space must pass `viewer` on reads. Without it nothing is
  hidden from the app.
- Records written before this change have no sender list and stay visible to everyone in the space.
- A fact corrected by hand keeps its key and date, so a later statement replaces it like any other.
- Known limit, for Phase 20: a move told in private does not end a home known to a wider group; both
  stay, because ending it would show the group something it may not know.
