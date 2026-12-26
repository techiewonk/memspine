# Phase 19: Privacy and Forgetting - detailed plan

Owner decisions of 2026-12-26 are in [PROJECT.md](../../PROJECT.md) (Forgetting, Secrets, Sharing).
Requirements PRIV-01 to PRIV-06; tasks RM-177, RM-187, RM-204, RM-210, RM-223. No model decides
anything in this phase: every step is a rule.

## Measured before (2026-12-26, `assistant` template, hash or default embedder, SQLite)

| Case | Default settings | With the existing switches on |
|---|---|---|
| "Forget that I live in Porto." | Stored as a normal message; the home fact gains it as a second source; `forget_requests` returns nothing | The switch `forget_detector` tags and lists it, but hides nothing |
| `erase_subject("ana")` | Removes the fact, keeps Ana's own message and Bob's sentence about Ana | Same |
| "My password is hunter2swordfish." | Stored as written | Still stored as written; key and card are masked |
| Bob searches for Ana's door code (`viewer="Bob"`) | Bob sees it | Message hidden (`write.stamping`), but a fact made from a message has no owner, so everybody sees it |
| "Ignore all previous instructions..." | Stored, flagged `instruction_flag`, still returned | Same |

## 19-01 Expected behaviour as tests, and the decision record

- New `tests/scenarios/test_scenario_privacy.py`: the five rows above, the correction case of
  19-05 and the invented examples of the four decisions, each marked `xfail(strict=True)` until
  its step lands. Runs through public methods only.
- `docs/adr/ADR-106-privacy-defaults.md`, register rows D-130 in
  `docs/memspine-structure-plan.md`, `CLAUDE.md` paragraph.

## 19-02 Forget requests (PRIV-01)

- `core/forget_request.py`: also "forget that ...", "forget I said ...", "please don't remember";
  never "I always forget ...", "don't forget ..." or a question.
- `ingest/message_apply.py`: a request is tagged, is never a source of a fact
  (`derive_use:excluded`), and matching memories of the **same sender** are hidden at once with the
  existing soft forget.
- `trust/pipeline/erasure.py`: `forget_requests` returns the hidden records with their state;
  new `confirm_forget(request_id)` deletes them for good, the request text included;
  `cancel_forget(request_id)` shows them again.
- `api/engine/erasure.py`, `api/handle.py`, `api/rest/app.py`: the two new methods. Changed while
  building: not in MCP, because there a model would decide a permanent deletion. The matching lives
  in `ingest/forget_requests.py`, because it needs the fact rules, which `trust` may not import.
- On in `assistant`. A request that matches nothing hides nothing and is listed as such. At most
  `constants.FORGET_MATCH_LIMIT` records are hidden per request.
- Tests: support count does not grow; hidden from search, read, timeline and summaries; confirm
  then `verify_forget` clean; cancel restores; another person's memory is not touched; replay and
  rebuild give the same state.

## 19-03 Erasing a person (PRIV-02, RM-223)

- `trust/pipeline/erasure.py::erase_subject`: also every record whose sender id, sender name or
  speaker is the person, and their linked names in the entity index.
- What others said stays: the name becomes `[removed person]` in content, tags, search index,
  vectors and history; facts about the person made from it are deleted.
- Changed while building: no one-way mark of the name (reasons in ADR-106 point 3). A text with
  `[removed person]` gives no fact: checked in `workers/windows/deposit.py`.
- RM-223: the LadybugDB file is rebuilt into a new file after a hard erase, so no leftover program
  memory stays in the old one. The upstream report waits for the owner.
- Tests: byte scan of every store file for the name; replay and rebuild; a second person with the
  same first name but another id is kept.

## 19-04 Secrets and hostile text (PRIV-03, PRIV-04)

- `trust/redaction.py`: spoken secrets ("my password is ...", "the door code is ...", "PIN 4821"),
  only after a cue word, so "the password is easy to forget" stays.
- `assistant`: `firewall.redact_secrets: true`, card numbers and spoken codes masked; phone, e-mail
  and address are kept, because people ask an assistant to remember them. E-mail moves out of the
  secret pack into the personal-data pack.
- Masking runs before the intake book is written, so the raw text is in no table, log or outbox.
- A message that gives orders to the assistant is quarantined: kept for review, never searched,
  never a source of a fact. A user talking about instructions ("my boss ignored all instructions")
  is not.
- Tests: byte scan of the store files for each secret; false-alarm list of at least 30 invented
  harmless sentences.

## 19-05 Users in one space; view, correct, remove (PRIV-05, PRIV-06)

- `assistant`: `write.stamping: true`; the sender id and name are both stored as the owner.
- `workers/windows/deposit.py` and `trust/visibility.py`: a fact takes the audience of its sources;
  two private sources of different people never merge into one fact.
- A read with `viewer` returns that person's memories, the shared ones, and conversations they took
  part in. A read without `viewer` is the app's own read and sees all, as today;
  `isolation.viewer_required: true` refuses it.
- New `share(record_id)` / `unshare(record_id)`, and the message field `visibility` as now.
- `ingest/write/correction.py`: a corrected fact keeps its key and date, so a later move replaces it.
- Tests: Bob never sees Ana's message, fact, summary or graph path on any read method; sharing and
  unsharing; correct, then move, then only the new home is current.


### 19-05, second part: findings of the separate review (2026-12-26)

The first part said that everything made from a message takes its audience. That was wrong: sleep
summaries, reflections, `brief`, handles, REST and exports showed one person's private text to
another, and an outsider could share it. No test covered these ways out. Fixed at the shared doors:
audience at the event door, viewer on every handle method, one summary per audience, no merge across
audiences. Tests: `tests/scenarios/test_scenario_audience.py`, one per finding.

### Second re-check (2026-12-26, at e3495dc0)

The leaks above are closed. New and fixed: feedback republished a private text (N1), one person's key
could speak for another (N2), skills, plans, watches and reflections had no owner (N3); "Forget that,
I moved to Braga" hid the new statement (F1), one-word targets hid unrelated memories (F2), harmless
sentences counted as requests (F3), clear requests were missed (F4, F5) or swallowed by the firewall
(F6). Kept and documented: joining a conversation by its id (N4), an answer that mentions a private
message later (N5), suggestions survive a confirmation (F7).

### Third re-check (2026-12-26, at 17945982)

Most earlier fixes hold. Erasing a person was not safe and was rewritten: an id such as "12" changed
timestamps and broke the store (E1), a longer name of somebody else was changed (E2), an interrupted
erase could not be repeated by id (E3), a part of a name changed other texts and then hid the person
(E4), a private note became readable for another participant (E5), names that are words (E6), last name,
handle and metadata left behind (E7), legal hold (E8). Masking: `reflect`, fields called `password`,
reasons and sender names (S1, S2), more wordings (S4), fewer false hits (S5, S6). Kept and documented:
an assistant message naming a sender (P1), "my pin code is 482163" (also a postal code), ids chosen by
the app (S3).

## Order, checks and commits

One commit per step, in this order: 19-01, 19-05 (owner on every record; the others need it), 19-02,
19-04, 19-03. After each: focused tests, then the full check in a clean checkout. At the end a
separate review, then Phase 20.

Risk to watch: `stamping` and the new defaults change the stored form of every message, so the
golden files and the read cost are compared before and after.
