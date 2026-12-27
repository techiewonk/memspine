# ADR-108: A change told in private leaves the facts of a wider group as they are

**Status:** accepted (owner 2026-12-27). Replaces the line on audiences in ADR-107 ("A fact kept once
per audience ends in every copy") and the known limit at the end of ADR-106.

## Context

Ravi says "I live in Porto" in the group and later, in private, "I moved to Lisbon". Until now the
group's Porto got an end date on the day of the private message. The group did not learn why, but it
could see that something had changed.

## Decision

1. **A message changes only facts whose readers can all see that message.** This holds for moves,
   endings, corrections, cancellations and messages that arrive late. Nobody else's copy gets an
   end date, a new version or a flag.
2. **The private fact notes which wider facts it replaces.** The note is a tag on the private fact
   (`replaces_for_readers:<id>`, or `corrects_for_readers:<id>` when the wider fact never held).
3. **A read for a person leaves a noted fact out when that person may see the private one.** So Ravi
   gets Lisbon and the group gets Porto. A question about a time before the change still finds Porto.
4. **The note goes with the private fact.** When the message is erased, hidden or edited away, Porto
   is back for Ravi. When the message is shared, everybody gets Lisbon; when that is taken back, the
   others get Porto again. The group's fact is never written in any of these cases.
5. **Said in the group, the ordinary change applies:** the group's fact ends, and so do the facts the
   speaker told to fewer people.
6. **Nothing told to fewer people shows in the group's facts.** What a message means for the people it
   was told to is decided only from facts all of them can see. So the group's facts are the same, to
   the letter, as if the private messages did not exist. This also holds when the private message came
   first ("I moved to Faro" to the assistant, then to the group).
7. **Nobody sure (`disputed`):** a fact is flagged only because of a fact that all its readers can
   see. The private one is flagged, the group's is not. When the old value is said again to the group
   after the private change, nobody knows which holds: the person gets both and the private one is
   flagged.
8. **A reader never sees the notes.** They name facts that another group may know of.

## How

- `store/visibility_policy.py`: `viewers()` and `all_see()`, the one audience rule.
- `workers/windows/audiences.py` first looks at a message with only the facts that everybody it was
  told to can see. Then it looks once for each other audience, with only that audience's facts. Such a
  look may end or flag those facts, or note them; it never changes what the first look found. An ending
  that names no value ("I quit my job") told to a wider audience about a job only fewer people know is
  private because of that job: it takes the job's audience through `ClaimTarget.seen_via` and
  `write_derived(visibility_parents=...)`, so it is private, while its lineage parent stays the message
  alone — remove the message and the ending goes and the job is current again. When all facts have the
  same readers, there is one look, as before.
- `trust/claim_disputes.py`: a write flags only the pairs it introduces — `written` and the facts it
  disputes — and a fact is flagged only when the rival is visible to everybody who sees it, so a change
  told to fewer people never flags a wider group's facts, and two values that already stood together are
  left alone.
- `read/pipeline/readers.py` gives the facts that no longer hold for a reader. `search`, `read`,
  `assemble`, `brief`, `retrieve`, `session_memories` and `shared_search` use it. It reads only the new
  part of the event log, so what another process wrote counts too; an ephemeral log (which keeps
  nothing) is read in full each time instead.
- The random test in `tests/scenarios/test_scenario_private_changes.py` compares the group's facts with
  the same conversation without its private messages.

## Consequences

- A read without a viewer (the app itself) gets both facts, as it does for everything private.
- `list_records`, `get_record` and `timeline` show what is stored, so Ravi finds both there.
- The message "I live in Porto" itself is still found by Ravi, as the message of an ended fact is.
- Summaries and profiles made before are not rewritten.
- A search about an earlier time uses the notes that still hold today. If the private fact itself ended
  since, the person gets both facts for the time in between.
- After an unsure private fact is shared, only that one is flagged, not the older one.
- The id of an erased group fact stays in the tag of the private fact; it says nothing about the text.
- **Known limit (finding 3, being tracked):** when a message is removed or edited, the person who saw a
  private change may keep a stale or flagged extra fact — a private move noted only the group home that
  was current when it arrived, so removing a *newer* group message brings back an *older* home the note
  never covered. The group's own view is always right, and the state is the same after a rebuild. Seen
  in 8 shapes (home and job, 30 remove/hide/edit cases). The fix (re-evaluate private notes when a group
  fact comes back after a removal) is a follow-up.
