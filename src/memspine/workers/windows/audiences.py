"""Audiences: a message changes only facts that nobody else sees (ADR-108).

"I moved to Lisbon", told in private, leaves the Porto of the group as it is. What a message means
for the people it was told to is decided only from the facts all of them can see, so nothing told
to fewer people shows in it. Then the facts of each other audience are looked at on their own: a
fact that fewer people know may end, one that others know too only gets a note.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from memspine.schemas.durable.common import OwnerScope
from memspine.schemas.durable.semantic import SemanticEnvelope
from memspine.store.records import MemoryRecord
from memspine.store.visibility_policy import all_see, viewers
from memspine.workers.windows.resolve import _ALLOWED
from memspine.workers.windows.state import WindowState

if TYPE_CHECKING:
    from memspine.derive.information.extract.non_generative_facts import ClaimTarget

_Viewers = frozenset[str] | None


def _key(fact: Any) -> tuple[str, ...]:
    return fact.predicate, fact.object.casefold(), fact.polarity, fact.modality


class AudiencePart(WindowState):
    """Audiences: which stored facts a message may change, and for whom."""

    async def _resolve_record(
        self,
        ns: str,
        record: MemoryRecord,
        records: Sequence[MemoryRecord],
        scope: OwnerScope,
        result: Any,
        window: Sequence[SemanticEnvelope],
        targets: Mapping[str, Any],
    ) -> tuple[Any, list[MemoryRecord]]:
        """What the facts of ``record`` mean for the known ones, and the sources they cite."""

        async def look(
            allowed: frozenset[str] | None, said: Sequence[SemanticEnvelope]
        ) -> tuple[Any, list[MemoryRecord]]:
            token = _ALLOWED.set(allowed)
            try:
                return await self._resolve_known(ns, record, records, scope, result, said, targets)
            finally:
                _ALLOWED.reset(token)

        claims = await self._list_claims(ns) if self._list_claims is not None else []
        told = viewers([record])
        by_id = {r.record_id: r for r in records}
        seen_by: dict[str, _Viewers] = {c.record_id: viewers([c]) for c in claims}
        stored = frozenset(seen_by)
        envelopes = {env.write_id: env for env in window}
        for claim in claims:
            with suppress(ValueError):
                env = SemanticEnvelope.model_validate(claim.fingerprint.envelope)
                envelopes[claim.record_id] = env
        for env in window:
            turns = [e.turn.source_id for e in env.evidence if e.turn is not None]
            seen_by[env.write_id] = viewers(by_id[t] for t in turns if t in by_id)
        if all(who == told for who in seen_by.values()):
            return await look(None, window)

        def of(keys: frozenset[str]) -> list[SemanticEnvelope]:
            return [env for env in window if env.write_id in keys]

        shared = frozenset(key for key, who in seen_by.items() if all_see(who, told))
        first, cited = await look(shared, of(shared))
        facts = [
            fact.model_copy(update={"target": _for_the_told(fact.target, told, seen_by, stored)})
            for fact in first.facts
        ]
        others: dict[_Viewers, set[str]] = {}
        for key, who in seen_by.items():
            if key not in shared:
                others.setdefault(who, set()).add(key)
        for who, keys in others.items():
            only = frozenset(keys)
            second, _ = await look(only, of(only))
            for fact in second.facts:
                if fact.target is None:
                    continue
                at = _carrier(facts, fact)
                if at is not None:
                    target = _with_others(facts[at].target, fact.target, all_see(told, who))
                    facts[at] = facts[at].model_copy(update={"target": target})
                elif fact.target.action not in ("history", "contest"):
                    # "I quit my job", about a job only they know of: it is private because of that
                    # job, which lends it its audience (``seen_via``) without becoming a cause, so
                    # removing this message drops the ending and the job is current again.
                    _, sources = await self._evidence_of(_keys(fact.target), envelopes)
                    if not sources or not all_see(who, viewers([record, *sources])):
                        continue
                    target = fact.target
                    if not all_see(told, who):
                        target = _with_others(None, target, False)
                    target = target.model_copy(
                        update={"seen_via": tuple(r.record_id for r in sources)}
                    )
                    facts.append(fact.model_copy(update={"target": target}))
        return first.model_copy(update={"facts": tuple(facts)}), cited

    async def _evidence_of(
        self, keys: Sequence[str], envelopes: Mapping[str, SemanticEnvelope]
    ) -> tuple[list[Any], list[MemoryRecord]]:
        """What told of the facts ``keys``, as the binding of another fact, and those messages."""
        evidence: list[Any] = []
        sources: dict[str, MemoryRecord] = {}
        for key in keys:
            for item in envelopes[key].evidence if key in envelopes else ():
                source = await self._get(item.turn.source_id) if item.turn is not None else None
                if source is None:
                    return [], []
                sources[source.record_id] = source
                role = "binding" if item.role == "support" else item.role
                evidence.append(item.model_copy(update={"role": role}))
        return evidence, list(sources.values())


def _carrier(facts: Sequence[Any], fact: Any) -> int | None:
    """Which of ``facts`` says the same as ``fact``. "I moved to Porto" is one event more where
    the home it ends is known, so it is also the fact that Porto is the home."""
    for index, other in enumerate(facts):
        if _key(other) == _key(fact):
            return index
    for index, other in enumerate(facts):
        if (
            fact.predicate == "move_destination"
            and other.predicate == "resides_in"
            and other.polarity == "positive"
            and other.object.casefold() == fact.object.casefold()
        ):
            return index
    return None


def _keys(target: ClaimTarget) -> tuple[str, ...]:
    key = target.record_id or target.window_write_id
    return (key, *target.also) if key is not None else target.also


def _for_the_told(
    target: ClaimTarget | None,
    told: _Viewers,
    seen_by: Mapping[str, _Viewers],
    stored: frozenset[str],
) -> ClaimTarget | None:
    """A change of facts that everybody who sees the message knows. One that more people know stays
    as it is, with a note for those who see the message."""
    from memspine.derive.information.extract.non_generative_facts import ClaimTarget

    if target is None or target.action in ("history", "contest"):
        return target
    keys = _keys(target)
    wider = tuple(key for key in keys if seen_by.get(key) != told)
    if not wider:
        return target
    notes = {"never_held" if target.wrong else "replaced": wider}
    ended = [key for key in keys if key not in wider]
    if not ended:
        return ClaimTarget(action="readers").model_copy(update=notes)
    first = "record_id" if ended[0] in stored else "window_write_id"
    update = {"record_id": None, "window_write_id": None, first: ended[0], "also": tuple(ended[1:])}
    return target.model_copy(update={**update, **notes})


def _with_others(base: ClaimTarget | None, other: ClaimTarget, fewer: bool) -> ClaimTarget:
    """``base`` and what ``other`` says about facts that not everybody who sees the message knows.
    ``fewer``: whoever knows those also sees the message, so it may end them."""
    from memspine.derive.information.extract.non_generative_facts import ClaimTarget

    if other.action == "contest":
        name = "unsure"
    elif other.action == "history":
        name = "never_held_by" if other.wrong else "replaced_by"
    elif fewer:
        name = "corrected_fewer" if other.wrong else "ended_fewer"
    else:
        name = "never_held" if other.wrong else "replaced"
    base = base or ClaimTarget(action="readers")
    return base.model_copy(update={name: (*getattr(base, name), *_keys(other))})
