"""Resolve: moves, reply links and pending references between a window's facts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from memspine.config import constants
from memspine.derive.information.check import role_filter
from memspine.observability import tap
from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.schemas.durable.temporal import TemporalRef
from memspine.store.records import MemoryRecord, RecordStatus
from memspine.store.visibility_policy import replaced_by_note
from memspine.workers.windows.sources import _evidence_sources
from memspine.workers.windows.state import WindowState

if TYPE_CHECKING:
    from memspine.derive.knowledge.claim_change import Stated

#: "It's Lisbon, not Porto" is about something said this shortly before (RM-168)
_JUST_SAID = timedelta(minutes=10)
#: "Actually, I live in Lisbon, not Porto" this long after Porto is a change, not a mistake
_STILL_A_SLIP = timedelta(days=1)

#: the claims that the present look at a message may use; None: all of them
_ALLOWED: ContextVar[frozenset[str] | None] = ContextVar("memspine_claims_allowed", default=None)


class ResolvePart(WindowState):
    """Resolve: moves, reply links and pending references between a window's facts."""

    async def _claims(self, ns: str) -> list[MemoryRecord]:
        """The live claims the present look at a message may use (ADR-108)."""
        assert self._list_claims is not None
        claims = await self._list_claims(ns)
        allowed = _ALLOWED.get()
        return claims if allowed is None else [c for c in claims if c.record_id in allowed]

    async def _resolve_known(
        self,
        ns: str,
        record: MemoryRecord,
        records: Sequence[MemoryRecord],
        scope: OwnerScope,
        result: Any,
        window: Sequence[SemanticEnvelope],
        targets: Mapping[str, Any],
    ) -> tuple[Any, list[MemoryRecord]]:
        """Every way in which the facts of ``record`` may change a known one, in order. Returns
        them with their targets, and the sources they cite besides ``record``."""
        result, cited = await self._resolve_pending(ns, record, result)
        result = await self._resolve_corrections(ns, record, scope, result, window, targets)
        if self._non_generative_extractor is None:
            bound, parent = await self._reply_move_origin(ns, record, scope)
            if bound is not None and parent is not None:
                result = result.model_copy(update={"facts": (*result.facts, bound)})
                cited.append(parent)
        result = await self._resolve_moves(ns, records, result, window)
        result = await self._resolve_endings(ns, record, scope, result, window, targets)
        result = await self._resolve_changes(ns, record, scope, result, window, targets)
        return result, cited

    async def _reply_move_origin(
        self, ns: str, reply: MemoryRecord, scope: OwnerScope
    ) -> tuple[Any | None, MemoryRecord | None]:
        """Load only the canonical parent of a live explicit reply for the F5 rule."""
        from memspine.derive.information.extract.discourse_rules import reply_move_origin
        from memspine.derive.information.extract.non_generative_facts import (
            assertion_owner,
            document_owner,
        )

        message = reply.source.message
        if not isinstance(message, dict) or reply.namespace != ns:
            return None, None
        reply_id = message.get("reply_to")
        if not isinstance(reply_id, str) or not reply_id:
            return None, None
        parent_tags = [
            tag[len(constants.REPLY_TO_PREFIX) :]
            for tag in reply.tags
            if tag.startswith(constants.REPLY_TO_PREFIX)
        ]
        if len(parent_tags) != 1:
            return None, None
        parent = await self._get(parent_tags[0])
        if (
            parent is None
            or parent.namespace != ns
            or parent.status is not RecordStatus.ACTIVATED
            or parent.quarantined
            or parent.instruction_flag
            or parent.source.role != "user"
            or reply.source.role != "user"
            or document_owner(parent) is not None
            or document_owner(reply) is not None
            or role_filter.block_reason(parent.tags) is not None
            or parent.recorded_at > reply.recorded_at
            or (
                parent.source_at is not None
                and reply.source_at is not None
                and parent.source_at.utcoffset() is not None
                and reply.source_at.utcoffset() is not None
                and parent.source_at > reply.source_at
            )
        ):
            return None, None
        old_message = parent.source.message
        if not isinstance(old_message, dict) or old_message.get("message_id") != reply_id:
            return None, None
        owner = assertion_owner(reply)
        if owner is None or owner != assertion_owner(parent):
            return None, None
        return reply_move_origin(reply, parent, scope, owner), parent

    async def _resolve_moves(
        self, ns: str, records: Sequence[MemoryRecord], result: Any, window: Sequence[Any]
    ) -> Any:
        """RM-167: give each stated move of ``result`` the known home of the same sender it
        ends, among the stored claims and the claims of this window's earlier turns."""
        if not any(fact.predicate == "move_destination" for fact in result.facts):
            return result
        from memspine.derive.information.extract.discourse_rules import resolve_move

        claims = await self._claims(ns) if self._list_claims is not None else []
        # a fact corrected by hand cites itself, not a message
        sources = {claim.record_id: claim for claim in claims if not claim.source.parents}
        sources |= {record.record_id: record for record in records}
        for source_id in {sid for claim in claims for sid in claim.source.parents} - set(sources):
            found = await self._get(source_id)
            if found is not None:
                sources[source_id] = found
        facts, unresolved = resolve_move(result.facts, claims, window=window, records=sources)
        self._counts["rule_moves_resolved"] += sum(
            fact.target is not None and fact.target.action == "end" for fact in facts
        )
        return result.model_copy(
            update={"facts": tuple(facts), "unresolved": (*result.unresolved, *unresolved)}
        )

    async def _known_facts(
        self,
        ns: str,
        record: MemoryRecord,
        owner: str,
        window: Sequence[SemanticEnvelope],
        targets: Mapping[str, Any],
    ) -> tuple[
        list[tuple[dict[str, str], SemanticEnvelope, Stated | None]],
        dict[str, MemoryRecord | None],
    ]:
        """What ``owner`` said about themselves and still stands, stored or earlier in this
        window, with the messages it cites."""
        from memspine.derive.information.extract.non_generative_facts import OBJECT_TYPES
        from memspine.derive.knowledge import claim_change as change

        assert self._list_claims is not None
        closed = {t.record_id or t.window_write_id for t in targets.values() if t.action == "end"}
        closed |= {key for t in targets.values() for key in t.also}
        closed |= {write_id for write_id, t in targets.items() if t.action == "history"}
        known: list[tuple[dict[str, str], SemanticEnvelope]] = []
        for claim in await self._claims(ns):
            try:
                env = SemanticEnvelope.model_validate(claim.fingerprint.envelope)
            except ValueError:
                continue
            known.append(({"record_id": claim.record_id}, env))
        known += [({"window_write_id": env.write_id}, env) for env in window]
        known = [
            (ref, env)
            for ref, env in known
            if next(iter(ref.values())) not in closed
            and env.registry is not None
            and env.registry.predicate in OBJECT_TYPES
            and env.status == "active"
            and env.assessment.modality in ("asserted", "negated", "planned")
            and env.provenance.principal == owner
            and env.subject is not None
            and env.subject.surface.casefold() == owner.casefold()
            and env.object is not None
        ]

        sources: dict[str, MemoryRecord | None] = {record.record_id: record}
        for _, env in known:
            for item in env.evidence:
                if item.turn is not None and item.turn.source_id not in sources:
                    sources[item.turn.source_id] = await self._get(item.turn.source_id)

        def said(source_id: str) -> datetime | None:
            source = sources.get(source_id)
            return (source.source_at or source.valid_from) if source is not None else None

        return [(ref, env, change.stated_of(env, said)) for ref, env in known], sources

    async def _just_said(
        self,
        ns: str,
        record: MemoryRecord,
        cited: set[str],
        value: str,
        within: timedelta | None,
    ) -> bool:
        """Whether ``record`` answers one of ``cited``: it replies to it, or comes right after it
        in the conversation. Only an assistant's turn that asks nothing and does not name ``value``
        may stand between; anything else may be what "it" is."""
        message = record.source.message if isinstance(record.source.message, dict) else {}
        if (reply_to := message.get("reply_to")) is not None:
            for source in [await self._get(source_id) for source_id in cited]:
                its = source.source.message if source is not None else None
                if isinstance(its, dict) and its.get("message_id") == reply_to:
                    return True
            return False
        if self._list_session is None or not record.source.message_id:
            return False

        def at(r: MemoryRecord) -> tuple[datetime, datetime]:
            return r.source_at or r.valid_from, r.recorded_at

        said = await self._list_session(ns, record.source.message_id)
        before = [
            r
            for r in said
            if r.memory_type == "episodic"
            and r.record_id != record.record_id
            and not r.source.parents
            and constants.EDITED_TAG not in r.tags
            and at(r) < at(record)
        ]
        for r in sorted(before, key=at, reverse=True):
            if r.record_id in cited:
                return within is None or at(record)[0] - at(r)[0] <= within
            text = r.content.casefold()
            if r.source.role != "assistant" or value.casefold() in text or "?" in text:
                return False
        return False

    async def _moves_to(
        self, ns: str, place: str, told: set[str], window: Sequence[SemanticEnvelope]
    ) -> list[str]:
        """The claims that one of the messages ``told`` named ``place`` as where a move went."""
        assert self._list_claims is not None
        known = [(env.write_id, env) for env in window]
        for claim in await self._claims(ns):
            try:
                env = SemanticEnvelope.model_validate(claim.fingerprint.envelope)
            except ValueError:
                continue
            known.append((claim.record_id, env))
        return [
            key
            for key, env in known
            if env.registry is not None
            and env.registry.predicate == "move_destination"
            and env.status == "active"
            and env.object is not None
            and env.object.surface.casefold() == place
            and any(e.turn is not None and e.turn.source_id in told for e in env.evidence)
        ]

    async def _resolve_corrections(
        self,
        ns: str,
        record: MemoryRecord,
        scope: OwnerScope,
        result: Any,
        window: Sequence[SemanticEnvelope],
        targets: Mapping[str, Any],
    ) -> Any:
        """RM-168: "Actually, I live in Lisbon, not Porto" closes the known Porto as wrong. The
        words must name the value, or exactly one must be known. "It's Lisbon, not Porto" does
        not say what "it" is, so it is only about the message just before or the one replied to."""
        from memspine.derive.information.extract import corrections
        from memspine.derive.information.extract.non_generative_facts import (
            ClaimTarget,
            assertion_owner,
        )

        owner = assertion_owner(record)
        if self._list_claims is None or owner is None or record.source.role != "user":
            return result
        found = list(corrections.corrections(record))
        missed = [u for u in result.unresolved if u.reason == "correction_target_not_found"]
        found = [c for c in found if not c.meant or missed]
        if not found and not any(
            f.predicate in ("resides_in", "employed_by") for f in result.facts
        ):
            return result
        facts, unresolved = list(result.facts), list(result.unresolved)
        now = record.source_at or record.valid_from
        stated, sources = await self._known_facts(ns, record, owner, window, targets)

        def cites(env: SemanticEnvelope) -> set[str]:
            return {e.turn.source_id for e in env.evidence if e.turn is not None}

        for index, late in enumerate(facts):  # what a later message already took back
            if late.target is not None or late.polarity != "positive":
                continue
            for ref, env, other in stated:
                if other is None or other.said_at <= now or env.registry is None:
                    continue
                if any(
                    c.predicate == late.predicate == env.registry.predicate
                    and (c.old or "").casefold() == late.object.casefold()
                    for source in map(sources.get, cites(env))
                    if source is not None
                    for c in corrections.corrections(source)
                ):
                    slip = other.said_at - now <= _STILL_A_SLIP  # else it was true until then
                    gone = ClaimTarget.model_validate({"action": "history", **ref, "wrong": slip})
                    facts[index] = late.model_copy(update={"target": gone})
                    break
        for item in found:
            matches: dict[
                tuple[str, str], list[tuple[dict[str, str], SemanticEnvelope, datetime]]
            ] = {}
            for ref, env, fact in stated:
                if (
                    fact is None
                    or env.registry is None
                    or env.registry.object_kind != "entity"
                    or env.assessment.modality != "asserted"
                    or fact.said_at > now
                    or fact.value.casefold() == item.new.casefold()
                    or (item.old is not None and fact.value.casefold() != item.old.casefold())
                    or (item.predicate is not None and env.registry.predicate != item.predicate)
                    or (
                        item.predicate is None
                        and not await self._just_said(
                            ns, record, cites(env), fact.value, None if item.meant else _JUST_SAID
                        )
                    )
                ):
                    continue
                key = (env.registry.predicate, fact.value.casefold())
                matches.setdefault(key, []).append((ref, env, fact.said_at))
            if len(matches) != 1:
                if item.predicate is None and not item.meant:
                    unresolved.append(
                        corrections.unresolved_correction(record, item, bool(matches))
                    )
                continue
            [((predicate, value), closing)] = matches.items()
            keys = [next(iter(ref.values())) for ref, _, _ in closing]
            wrong = item.mistake or now - max(at for *_, at in closing) <= _STILL_A_SLIP
            if wrong and predicate == "resides_in":
                # "I moved from Porto to Lisbon" names the wrong place twice
                told = {source_id for _, env, _ in closing for source_id in cites(env)}
                keys += await self._moves_to(ns, value, told, window)
            target = ClaimTarget.model_validate(
                {"action": "end", **closing[0][0], "also": tuple(keys[1:]), "wrong": wrong}
            )
            if item.meant:
                unresolved = [u for u in unresolved if u not in missed]
            corrected = corrections.corrected_fact(record, scope, owner, item, predicate)
            facts = [
                f
                for f in facts
                if (f.predicate, f.object.casefold()) != (predicate, item.new.casefold())
            ]
            facts.append(corrected.model_copy(update={"target": target}))
            self._counts["claim_corrections"] += 1
            tap.event("write.claim_correction", predicate=predicate, ns=ns)
        return result.model_copy(update={"facts": tuple(facts), "unresolved": tuple(unresolved)})

    async def _resolve_endings(
        self,
        ns: str,
        record: MemoryRecord,
        scope: OwnerScope,
        result: Any,
        window: Sequence[SemanticEnvelope],
        targets: Mapping[str, Any],
    ) -> Any:
        """RM-169: let "I no longer X" end the known fact it names, and "I quit my job" the one
        known job. No value takes its place and no opposite fact is written. A fact that was said
        before its own ending but arrives later is history, and a fact stated again after its
        ending ends the ending. A new dislike ends the like of the same thing (``opposite``)."""
        from memspine.derive.information.extract import endings
        from memspine.derive.information.extract.non_generative_facts import (
            OBJECT_TYPES,
            ClaimTarget,
            assertion_owner,
        )
        from memspine.derive.knowledge import claim_change as change
        from memspine.semantics import load_builtin_registry

        predicates = load_builtin_registry().predicates
        owner = assertion_owner(record)
        facts = list(result.facts)
        quitting = result.extraction_assessment == "no_supported_rule" or bool(facts)
        if (
            self._list_claims is None
            or owner is None
            or not (quitting or any(f.predicate in OBJECT_TYPES for f in facts))
        ):
            return result
        now = record.source_at or record.valid_from
        stated, _ = await self._known_facts(ns, record, owner, window, targets)

        def later(fact: change.Stated, event: TemporalRef | None) -> bool:
            """``fact`` holds from after the ending: "I was laid off in 2015" is an old job."""
            ended = change.Stated("", "", now, event).latest_start
            return fact.said_at > now or fact.known_from > ended

        unresolved = list(result.unresolved)
        if not any(f.predicate == "employed_by" and f.polarity == "negative" for f in facts):
            for span, when in endings.job_endings(record)[:1]:
                jobs = {
                    fact.value.casefold(): fact.value
                    for _, env, fact in stated
                    if fact is not None
                    and env.registry is not None
                    and env.registry.predicate == "employed_by"
                    and env.assessment.modality == "asserted"
                    and not later(fact, when)
                }
                if any(name in record.content.casefold() for name in jobs):
                    continue  # "I quit my job. I start at Northwind on Monday."
                if len(jobs) == 1:
                    [job] = jobs.values()
                    facts.append(
                        endings.ended_fact(record, scope, owner, span, "employed_by", job, when)
                    )
                elif jobs:
                    unresolved.append(endings.ambiguous_ending(record, span))
        plainly = endings.plain_attitudes(record)
        for index, fact in enumerate(facts):
            if fact.predicate not in OBJECT_TYPES or fact.target is not None:
                continue
            ending = fact.polarity == "negative"
            opposite = None
            if (fact.predicate, fact.object.casefold()) in plainly:
                opposite = predicates[fact.predicate].opposite
            past: list[str] = []
            newer: list[tuple[datetime, str]] = []
            stored: dict[str, str] = {}
            for ref, env, other in stated:
                if (
                    other is None
                    or env.registry is None
                    or other.value.casefold() != fact.object.casefold()
                ):
                    continue
                negated = env.assessment.modality == "negated"
                same = env.registry.predicate == fact.predicate
                if not (same and negated is not ending) and not (
                    env.registry.predicate == opposite and not negated
                ):
                    continue
                [(kind, key)] = ref.items()
                stored[key] = kind
                if later(other, fact.event_start) if ending else other.said_at > now:
                    newer.append((other.said_at, key))
                else:
                    past.append(key)
            if not stored:
                continue
            action = "history" if newer else "end"
            first = max(newer)[1] if newer else past[0]
            target = ClaimTarget.model_validate(
                {"action": action, stored[first]: first, "also": () if newer else tuple(past[1:])}
            )
            facts[index] = fact.model_copy(update={"target": target})
            self._counts["claim_endings"] += 1
            tap.event("write.claim_ending", action=action, predicate=fact.predicate, ns=ns)
        return result.model_copy(update={"facts": tuple(facts), "unresolved": tuple(unresolved)})

    async def _resolve_changes(
        self,
        ns: str,
        record: MemoryRecord,
        scope: OwnerScope,
        result: Any,
        window: Sequence[SemanticEnvelope],
        targets: Mapping[str, Any],
    ) -> Any:
        """ADR-103, ADR-107: say what a new value (home, job, partner, ...) means for the known one.
        Rules decide first; ``decide_change`` (a local model) is asked only when they cannot.
        Without a sure answer both facts stay and are flagged. ``window`` holds the claims of
        this window's earlier turns and ``targets`` what those already ended."""
        from memspine.derive.information.extract.discourse_rules import left_for_fact, move_event
        from memspine.derive.information.extract.non_generative_facts import (
            ClaimTarget,
            assertion_owner,
        )
        from memspine.derive.knowledge import claim_change as change

        facts = list(result.facts)
        leaving = result.extraction_assessment == "no_supported_rule" or bool(facts)
        leaving = leaving and change.left_for(record.content) is not None
        if self._list_claims is None or not (
            leaving or any(fact.predicate in change.CHANGEABLE for fact in facts)
        ):
            return result
        owner = assertion_owner(record)
        closed = {t.record_id or t.window_write_id for t in targets.values() if t.action == "end"}
        closed |= {key for t in targets.values() for key in t.also}
        closed |= {key for t in targets.values() for key in (*t.ended_fewer, *t.corrected_fewer)}
        closed |= {write_id for write_id, t in targets.items() if t.action == "history"}
        for t in (f.target for f in facts if f.polarity == "negative" and f.target is not None):
            if t.action == "end":  # by this very message: "I no longer live in X. I live in Y."
                closed |= {t.record_id or t.window_write_id, *t.also}

        def current(env: SemanticEnvelope) -> bool:
            return (
                env.registry is not None
                and env.registry.predicate in change.CHANGEABLE
                and env.status == "active"
                and env.assessment.modality == "asserted"
                and not env.assessment.negated
                and env.provenance.principal == owner
                and env.subject is not None
                and env.object is not None
            )

        known: list[tuple[dict[str, str], SemanticEnvelope]] = []
        noted: dict[str, list[str]] = {}  # ADR-108: what each known fact replaced for its readers
        for claim in await self._claims(ns):
            try:
                env = SemanticEnvelope.model_validate(claim.fingerprint.envelope)
            except ValueError:
                continue
            if claim.record_id not in closed and current(env):
                known.append(({"record_id": claim.record_id}, env))
                noted[claim.record_id] = replaced_by_note(claim.tags)
        known += [
            ({"window_write_id": env.write_id}, env)
            for env in window
            if env.write_id not in closed and current(env)
        ]
        for write_id, t in targets.items():  # noted in this window, not stored yet
            noted.setdefault(write_id, []).extend((*t.replaced, *t.never_held))
            for key in (*t.replaced_by, *t.never_held_by):
                noted.setdefault(key, []).append(write_id)
        if owner is not None and leaving:
            extra = left_for_fact(record, scope, owner, [env for _, env in known])
            if extra is not None and not any(
                f.predicate == extra.predicate and f.object.casefold() == extra.object.casefold()
                for f in facts
            ):
                facts.append(extra)
        sources: dict[str, MemoryRecord | None] = {record.record_id: record}
        for _, env in known:
            for item in env.evidence:
                if item.turn is not None and item.turn.source_id not in sources:
                    sources[item.turn.source_id] = await self._get(item.turn.source_id)

        def said(source_id: str) -> datetime | None:
            source = sources.get(source_id)
            return (source.source_at or source.valid_from) if source is not None else None

        now = said(record.record_id)
        keys = {next(iter(ref.values())) for ref, _ in known}
        old_news = {fact_id for key, ids in noted.items() if key in keys for fact_id in ids}
        for index, fact in enumerate(list(facts)):
            if (
                fact.predicate not in change.CHANGEABLE
                or fact.modality != "asserted"
                or fact.polarity != "positive"
                or fact.assertion_owner != owner
                or fact.target is not None
                or now is None
                or fact.evidence.span is None
                # ADR-099: "from X to Y" names the home it ends; no other one is touched
                or any(f.predicate == "move_origin" and f.evidence == fact.evidence for f in facts)
            ):
                continue
            quote = fact.evidence.span.quote or record.content
            new = change.Stated(fact.object, quote, now, fact.event_start)
            rivals: dict[str, tuple[dict[str, str], change.Stated]] = {}
            copies: dict[str, list[str]] = {}  # of one value, one for each audience
            again = False
            same: set[str] = set()
            for ref, env in known:
                assert env.registry is not None and env.subject is not None
                if (
                    env.registry.predicate != fact.predicate
                    or env.subject.surface.casefold() != fact.subject.casefold()
                ):
                    continue
                stated = change.stated_of(env, said)
                if stated is None:
                    continue
                if stated.value.casefold() == fact.object.casefold():
                    same.add(next(iter(ref.values())))
                    # one that was replaced since is told anew
                    again = again or not same <= old_news
                    continue
                if next(iter(ref.values())) in old_news:
                    continue  # it ends with the fact that replaced it
                value = stated.value.casefold()
                rivals.setdefault(value, (ref, stated))
                copies.setdefault(value, []).append(next(iter(ref.values())))
            if not rivals:
                continue
            outcomes = {key: change.judge(new, stated) for key, (_, stated) in rivals.items()}
            named = [k for k, (_, s) in rivals.items() if change.leaves(quote, s.value)]
            if len(named) == 1 and outcomes[named[0]] == "replaces":
                outcomes = {named[0]: "replaces"}
            outcome = change.only(list(outcomes.values()))
            if again and outcome == "unclear":
                continue  # a restatement of a known home says nothing about the other one
            ref, stated = rivals[next(iter(outcomes))]
            ended = copies[next(iter(outcomes))]
            others = dict.fromkeys(
                [*ended[1:], *(i for key in ended for i in noted.get(key, ()) if i in keys - same)]
            )
            by, confidence = "rules", None
            if outcome == "unclear":
                by = "default"
                if (
                    len(rivals) == 1
                    and self._decide_change is not None
                    and fact.predicate in change.ASK_MODEL
                ):
                    first, last = sorted((stated, new), key=lambda s: s.said_at)
                    answer = await self._decide_change(first.sentence, last.sentence)
                    if answer is not None:
                        replaced, confidence, by = answer
                        outcome = (
                            "both" if not replaced else "replaces" if last is new else "history"
                        )
            self._counts[f"claim_change_{outcome}"] += 1
            tap.event("write.claim_change", outcome=outcome, by=by, confidence=confidence, ns=ns)
            if outcome == "both":
                continue
            action: Any = {"replaces": "end", "history": "history", "unclear": "contest"}[outcome]
            target = ClaimTarget.model_validate(
                {
                    "action": action,
                    "decided_by": by,
                    "confidence": confidence,
                    "also": tuple(others) if action == "end" else (),
                    **ref,
                }
            )
            if action == "end" and again and fact.predicate == "resides_in":
                # the known home keeps its own record, so the move itself ends the old one
                facts.append(move_event(fact).model_copy(update={"target": target}))
            else:
                facts[index] = fact.model_copy(update={"target": target})
        return result.model_copy(update={"facts": tuple(facts)})

    async def _resolve_pending(
        self, ns: str, record: MemoryRecord, result: Any
    ) -> tuple[Any, list[MemoryRecord]]:
        """RM-22 / RM-54: bind each pending correction or cancellation of ``result`` to the one
        live prior claim of the same sender it names (a grounded candidate with its target), or
        keep it as an unresolved annotation. Returns the result without pending changes and the
        stored sources the resolved candidates cite besides ``record``."""
        pending = tuple(getattr(result, "pending", ()) or ())
        if not pending:
            return result, []
        from memspine.derive.information.extract.discourse_rules import resolve_pending
        from memspine.derive.information.extract.non_generative_facts import UnresolvedFactCandidate

        claims = await self._claims(ns) if self._list_claims is not None else []
        sources: dict[str, MemoryRecord | None] = {
            claim.record_id: claim for claim in claims if not claim.source.parents
        }
        sources[record.record_id] = record

        async def load(source_id: str) -> MemoryRecord | None:
            if source_id not in sources:
                sources[source_id] = await self._get(source_id)
            return sources[source_id]

        for claim in claims:
            for parent in claim.source.parents:
                await load(parent)

        def message_of(source_id: str) -> str | None:
            found = sources.get(source_id)
            message = found.source.message if found is not None else None
            value = message.get("message_id") if isinstance(message, dict) else None
            return value if isinstance(value, str) else None

        facts = list(result.facts)
        unresolved = list(result.unresolved)
        cited: dict[str, MemoryRecord] = {}
        live = {k: v for k, v in sources.items() if v is not None}
        for change in pending:
            candidate, note, extra = resolve_pending(
                change, claims, message_of=message_of, records=live
            )
            if candidate is None:
                unresolved.append(
                    note
                    or UnresolvedFactCandidate(
                        source_id=record.record_id,
                        source_version=record.version,
                        reason="correction_requires_resolution",
                    )
                )
                continue
            if change.kind == "correction" and candidate.target is not None:
                [target] = [c for c in claims if c.record_id == candidate.target.record_id]
                if not await self._just_said(
                    ns, record, set(target.source.parents), change.old_value, None
                ):
                    unresolved.append(
                        UnresolvedFactCandidate(
                            source_id=record.record_id,
                            source_version=record.version,
                            reason="correction_target_not_found",
                            attribute="correction",
                            value=change.new_value,
                            span=change.evidence.span,
                        )
                    )
                    continue
            missing = [sid for sid in extra if live.get(sid) is None]
            if missing:
                unresolved.append(
                    UnresolvedFactCandidate(
                        source_id=record.record_id,
                        source_version=record.version,
                        reason="cancellation_target_not_found",
                        attribute=change.kind,
                        value=change.old_value,
                        span=change.evidence.span,
                    )
                )
                continue
            cited.update({sid: live[sid] for sid in extra if sid != record.record_id})
            facts.append(candidate)
            self._counts[f"rule_{change.kind}s_resolved"] += 1
        resolved = result.model_copy(
            update={"facts": tuple(facts), "unresolved": tuple(unresolved), "pending": ()}
        )
        return resolved, list(cited.values())

    def _storable_facts(
        self, envelopes: Sequence[Any], records: Sequence[MemoryRecord]
    ) -> list[Any]:
        """The rule envelopes ``_store_rule_facts`` deposits: a deposit door exists and at least
        one evidence source is a live input of the window. The effect count is planned before
        the deposits, so it is taken from this same filter (RM-143 (d))."""
        if self._deposit_fact is None:
            return []
        live = {record.record_id for record in records}
        return [env for env in envelopes if any(sid in live for sid in _evidence_sources(env))]
