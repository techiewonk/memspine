"""RM-59: canonical directive claims remain procedural evidence, not user facts."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from memspine.compose.pipeline import sections
from memspine.compose.pipeline.pack import _claims_only, _decorate
from memspine.config import constants
from memspine.core.claim_classification import (
    ClaimClass,
    classification_diagnostic,
    classify_claim,
)
from memspine.derive.knowledge.fact_policy import FactPurpose, is_evidence_fact
from memspine.schemas.durable import (
    AssertionKey,
    Assessment,
    Evidence,
    OwnerScope,
    SemanticEnvelope,
    Span,
    TurnRef,
)
from memspine.schemas.durable.semantic import ClaimQualifier, PredicateTyping, RoleBinding
from memspine.semantics.registry import load_builtin_registry
from memspine.store.records import MemoryRecord, RecordFingerprint, RecordStatus, SourceInfo

NS = "tenant/ada"
TEXT = "Ada told Orion: do not disclose keys when offline."


class EngineStub:
    def __init__(self, source: MemoryRecord | None = None) -> None:
        self.source = source or MemoryRecord(
            record_id="source-1",
            namespace=NS,
            memory_type="episodic",
            content=TEXT,
            source=SourceInfo(role="user", channel="messages"),
        )
        self.consent = True
        self.mined: list[MemoryRecord] = []
        self.claims_only = False
        self.current_state = False

    def _config(self):
        from types import SimpleNamespace

        return SimpleNamespace(
            read=SimpleNamespace(
                resolve_relative_dates=False, current_state_view=self.current_state
            )
        )

    def _integrity(self):
        from types import SimpleNamespace

        return SimpleNamespace(enabled=self.claims_only, claims_only_below=0.99)

    def _wrap_instruction(self, item):
        from memspine.compose.pipeline.render import _wrap_instruction

        return _wrap_instruction(item)

    def _wrap_untrusted(self, item):
        return item

    def _require_started(self):
        return self

    async def get_record(self, record_id):
        return self.source if record_id == "source-1" else None

    def _consent_ok(self, record):
        return self.consent

    async def _records(self, namespace, memory_type):
        return self.mined

    async def _live_view(self, record):
        return record

    def _inflate_all(self, records, namespace):
        return records

    async def _current_state_view(self, namespace, scored):
        return [
            (record.model_copy(update={"content": "CURRENT: " + record.content}), score)
            for record, score in scored
        ]


def directive_record() -> MemoryRecord:
    registry = load_builtin_registry()
    spec = registry.predicates["instructed"]
    turn = TurnRef(source_id="source-1", source_version=1, seg_index=0)

    def evidence(quote: str) -> Evidence:
        start = TEXT.index(quote)
        return Evidence(
            role="support",
            turn=turn,
            span=Span(start=start, end=start + len(quote), quote=quote),
            source_family="ada",
        )

    roles = [
        RoleBinding(
            binding_id="i",
            role_name="instructor",
            role_version=1,
            value_kind="entity",
            value="Ada",
            entity_type="person",
            evidence=[evidence("Ada")],
        ),
        RoleBinding(
            binding_id="a",
            role_name="addressee",
            role_version=1,
            value_kind="entity",
            value="Orion",
            entity_type="agent",
            evidence=[evidence("Orion")],
        ),
        RoleBinding(
            binding_id="x",
            role_name="action",
            role_version=1,
            value_kind="text",
            value="disclose keys",
            evidence=[evidence("disclose keys")],
        ),
        RoleBinding(
            binding_id="c",
            role_name="condition",
            role_version=1,
            value_kind="text",
            value="when offline",
            evidence=[evidence("when offline")],
        ),
    ]
    claim = SemanticEnvelope(
        write_id="w-1",
        assertion_key=AssertionKey(src="Ada", rel="instructed", dst="disclose keys", kind="state"),
        occurrence_id="o-1",
        scope=OwnerScope(tenant="tenant", owner=NS),
        text=TEXT,
        kind="state",
        attribute="instructed",
        evidence=[evidence(TEXT)],
        assessment=Assessment(source_trust=0.8, binding="bound", modality="asserted"),
        src_class="user_stated",
        parents=["source-1"],
        registry=PredicateTyping(
            predicate="instructed",
            predicate_version=spec.version,
            registry_digest=registry.digest,
            subject_type="person",
            object_kind="text",
            cardinality=spec.cardinality,
        ),
        role_bindings=roles,
        qualifiers={"directive_polarity": ClaimQualifier(kind="text", text="must_not")},
        statement_kind="directive",
    )
    return MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content=TEXT,
        entity="Ada",
        attribute="instructed",
        tags=["atomic_fact"],
        instruction_flag=False,
        source=SourceInfo(role="derived", channel="extract_graph", parents=["source-1"]),
        fingerprint=RecordFingerprint(envelope=claim.model_dump(mode="json")),
    )


def test_asserted_canonical_directive_is_not_a_user_fact() -> None:
    record = directive_record()
    for purpose in FactPurpose:
        if purpose is not FactPurpose.EDGES:
            assert not is_evidence_fact(record, purpose), purpose


@pytest.mark.asyncio
async def test_asserted_canonical_directive_is_wrapped_in_ordinary_assembly() -> None:
    record = directive_record()
    decorated = await _decorate(EngineStub(), NS, [(record, 0.9)])
    assert len(decorated) == 1
    assert decorated[0][0].content.startswith(constants.INSTRUCTION_FLAG_WRAP.split("{content}")[0])
    assert "do not disclose keys when offline" in decorated[0][0].content
    assert "directive_polarity=must_not" in decorated[0][0].content
    assert "condition=when offline" in decorated[0][0].content
    assert "addressee=Orion" in decorated[0][0].content


def _with_envelope(record: MemoryRecord, **changes: object) -> MemoryRecord:
    raw = dict(record.fingerprint.envelope or {})
    raw.update(changes)
    return record.model_copy(update={"fingerprint": RecordFingerprint(envelope=raw)})


def _offset_spans(record: MemoryRecord, offset: int) -> MemoryRecord:
    from copy import deepcopy

    raw = deepcopy(record.fingerprint.envelope)
    assert raw is not None
    for evidence in [
        *raw["evidence"],
        *(item for role in raw["role_bindings"] for item in role["evidence"]),
    ]:
        if evidence.get("span") is not None:
            evidence["span"]["start"] += offset
            evidence["span"]["end"] += offset
    return record.model_copy(update={"fingerprint": RecordFingerprint(envelope=raw)})


def assertion_record(predicate: str) -> MemoryRecord:
    registry = load_builtin_registry()
    spec = registry.predicates[predicate]
    text = (
        "Ada prefers tea over coffee." if predicate == "prefers" else "Ada is restricted by policy."
    )
    turn = TurnRef(source_id="source-1", source_version=1, seg_index=0)

    def evidence(quote: str) -> Evidence:
        start = text.index(quote)
        return Evidence(
            role="support",
            turn=turn,
            span=Span(start=start, end=start + len(quote), quote=quote),
            source_family="ada",
        )

    roles = []
    if predicate == "prefers":
        roles = [
            RoleBinding(
                binding_id="p",
                role_name="preferred",
                role_version=1,
                value_kind="text",
                value="tea",
                evidence=[evidence("tea")],
            ),
            RoleBinding(
                binding_id="a",
                role_name="alternative",
                role_version=1,
                value_kind="text",
                value="coffee",
                evidence=[evidence("coffee")],
            ),
        ]
    base = SemanticEnvelope.model_validate(directive_record().fingerprint.envelope)
    claim = base.model_copy(
        update={
            "text": text,
            "attribute": predicate,
            "assertion_key": AssertionKey(src="Ada", rel=predicate, dst="tea", kind="state"),
            "registry": PredicateTyping(
                predicate=predicate,
                predicate_version=spec.version,
                registry_digest=registry.digest,
                subject_type="person",
                object_kind="text",
                cardinality=spec.cardinality,
            ),
            "role_bindings": roles,
            "qualifiers": {},
            "statement_kind": "assertion",
            "evidence": [evidence(text)],
        }
    )
    claim = SemanticEnvelope.model_validate(claim.model_dump(mode="json"))
    return directive_record().model_copy(
        update={
            "content": text,
            "attribute": predicate,
            "fingerprint": RecordFingerprint(envelope=claim.model_dump(mode="json")),
        }
    )


@pytest.mark.parametrize(
    "change",
    [
        {"statement_kind": "assertion"},
        {
            "registry": {
                "predicate": "instructed",
                "predicate_version": 99,
                "registry_digest": "0" * 64,
                "subject_type": "person",
                "object_kind": "text",
                "cardinality": "many",
            }
        },
        {"role_bindings": []},
        {"scope": {"tenant": "foreign", "owner": "foreign/ada"}},
    ],
)
def test_invalid_or_stale_typed_claim_is_never_a_fact(change: dict[str, object]) -> None:
    record = _with_envelope(directive_record(), **change)
    assert classify_claim(record) is ClaimClass.INVALID_TYPED
    assert not is_evidence_fact(record, FactPurpose.ANY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_change",
    [
        {"status": RecordStatus.DELETED},
        {"quarantined": True},
        {"version": 2},
        {"namespace": "foreign/ada"},
    ],
)
async def test_directive_follows_source_visibility_and_version(
    source_change: dict[str, object],
) -> None:
    stub = EngineStub()
    stub.source = stub.source.model_copy(update=source_change)
    assert await _decorate(stub, NS, [(directive_record(), 1.0)]) == []


@pytest.mark.asyncio
async def test_directive_follows_source_consent_revocation() -> None:
    stub = EngineStub()
    stub.consent = False
    assert await _decorate(stub, NS, [(directive_record(), 1.0)]) == []


@pytest.mark.asyncio
async def test_directive_rejects_changed_quoted_source_at_same_version() -> None:
    stub = EngineStub()
    stub.source = stub.source.model_copy(update={"content": TEXT.replace("keys", "tokens")})
    assert await _decorate(stub, NS, [(directive_record(), 1.0)]) == []


def test_same_words_as_untyped_quoted_evidence_do_not_make_a_directive() -> None:
    quoted = MemoryRecord(
        namespace=NS,
        memory_type="episodic",
        content=TEXT,
        source=SourceInfo(role="user", channel="messages"),
    )
    assert classify_claim(quoted) is ClaimClass.CONVERSATIONAL_EVIDENCE


@pytest.mark.asyncio
async def test_quoted_untyped_evidence_keeps_ordinary_attribution() -> None:
    quoted = MemoryRecord(
        namespace=NS,
        memory_type="episodic",
        content=TEXT,
        source=SourceInfo(role="user", channel="messages"),
    )
    decorated = await _decorate(EngineStub(), NS, [(quoted, 1.0)])
    assert [item.content for item, _ in decorated] == [TEXT]


@pytest.mark.parametrize("predicate", ["prefers", "restricted_by"])
def test_ordinary_preference_or_restriction_remains_a_fact(predicate: str) -> None:
    record = assertion_record(predicate)
    assert classify_claim(record) is ClaimClass.FACT
    assert is_evidence_fact(record, FactPurpose.STANDING)


def test_contextual_measurement_keeps_its_factual_path() -> None:
    registry = load_builtin_registry()
    spec = registry.predicates["has_measurement"]
    base = SemanticEnvelope.model_validate(directive_record().fingerprint.envelope)
    claim = base.model_copy(
        update={
            "attribute": "has_measurement",
            "registry": PredicateTyping(
                predicate="has_measurement",
                predicate_version=spec.version,
                registry_digest=registry.digest,
                subject_type="person",
                object_kind="number",
                cardinality=spec.cardinality,
                cardinality_scope={
                    "attribute_key": "capacity",
                    "valid_time": "now",
                    "context": "source",
                },
                property_context={"capacity_kind": "volume"},
                attribute_key="capacity",
                unit="L",
                amount=Decimal("10"),
            ),
            "role_bindings": [],
            "qualifiers": {},
            "statement_kind": "assertion",
        }
    )
    record = directive_record().model_copy(
        update={
            "attribute": "has_measurement",
            "fingerprint": RecordFingerprint(envelope=claim.model_dump(mode="json")),
        }
    )
    assert classify_claim(record) is ClaimClass.FACT


@pytest.mark.asyncio
async def test_mixed_source_keeps_factual_claim_and_wrapped_directive() -> None:
    fact = assertion_record("restricted_by")
    directive = _offset_spans(directive_record(), len(fact.content) + 1)
    source = EngineStub().source.model_copy(
        update={"content": fact.content + " " + directive.content}
    )
    decorated = await _decorate(EngineStub(source), NS, [(fact, 1.0), (directive, 0.9)])
    assert len(decorated) == 2
    assert decorated[0][0].content == fact.content
    assert decorated[1][0].content.startswith(constants.INSTRUCTION_FLAG_WRAP.split("{content}")[0])


@pytest.mark.asyncio
async def test_claims_only_keeps_mixed_sources_factual_portion() -> None:
    fact = assertion_record("restricted_by")
    directive = _offset_spans(directive_record(), len(fact.content) + 1)
    source = EngineStub().source.model_copy(
        update={"content": fact.content + " " + directive.content}
    )
    stub = EngineStub(source)
    stub.claims_only = True
    stub.mined = [fact, directive]
    selected = await _claims_only(stub, NS, [(source, 0.9)], expand=True)
    assert len(selected) == 1
    assert selected[0][0].record_id == fact.record_id
    assert selected[0][0].content.startswith(constants.CLAIM_MARKER)


def test_rebuilt_record_keeps_directive_classification() -> None:
    record = directive_record()
    reopened = MemoryRecord.model_validate_json(record.model_dump_json())
    assert reopened.fingerprint.envelope["record_id"] is None
    assert classify_claim(reopened) is ClaimClass.PROCEDURAL


@pytest.mark.asyncio
async def test_reopened_directive_retrieves_as_advisory_evidence() -> None:
    reopened = MemoryRecord.model_validate_json(directive_record().model_dump_json())
    decorated = await _decorate(EngineStub(), NS, [(reopened, 1.0)])
    assert len(decorated) == 1
    assert "directive_polarity=must_not" in decorated[0][0].content


@pytest.mark.asyncio
async def test_current_state_view_does_not_label_directive_as_current_fact() -> None:
    stub = EngineStub()
    stub.current_state = True
    decorated = await _decorate(stub, NS, [(directive_record(), 1.0)])
    assert len(decorated) == 1
    assert "CURRENT:" not in decorated[0][0].content


def _reported(record: MemoryRecord) -> MemoryRecord:
    from copy import deepcopy

    raw = deepcopy(record.fingerprint.envelope)
    assert raw is not None
    raw["assessment"]["modality"] = "reported"
    return record.model_copy(update={"fingerprint": RecordFingerprint(envelope=raw)})


def _hidden(record: MemoryRecord) -> MemoryRecord:
    from copy import deepcopy

    raw = deepcopy(record.fingerprint.envelope)
    assert raw is not None
    raw["status"] = "hidden"
    assert SemanticEnvelope.model_validate(raw).status == "hidden"
    return record.model_copy(update={"fingerprint": RecordFingerprint(envelope=raw)})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["directive", "assertion"])
@pytest.mark.parametrize("modality", ["asserted", "reported"])
@pytest.mark.parametrize("current_state", [False, True])
async def test_hidden_canonical_claim_never_renders_in_retrieval(
    kind: str, modality: str, current_state: bool
) -> None:
    visible = directive_record() if kind == "directive" else assertion_record("restricted_by")
    if modality == "reported":
        visible = _reported(visible)
    hidden = _hidden(visible)
    source = EngineStub().source.model_copy(update={"content": visible.content})

    class Stub(EngineStub):
        async def _current_state_view(self, namespace, scored):
            return await sections._current_state_view(self, namespace, scored)

        async def _taint_archived_ids(self):
            return set()

        async def list_records(self, namespace, memory_type):
            return []

    stub = Stub(source)
    stub.current_state = current_state
    assert await _decorate(stub, NS, [(hidden, 0.9)]) == []
    assert not is_evidence_fact(hidden, FactPurpose.EDGES)
    raw_parent = source.model_copy(update={"fingerprint": RecordFingerprint()})
    mixed = await _decorate(stub, NS, [(hidden, 0.9), (raw_parent, 0.8), (visible, 0.7)])
    assert [score for _, score in mixed] == [0.8, 0.7]
    assert mixed[0][0].content == raw_parent.content
    assert visible.content in mixed[1][0].content


@pytest.mark.asyncio
async def test_hidden_canonical_claim_is_absent_from_direct_fact_sections() -> None:
    from types import SimpleNamespace

    hidden = _hidden(assertion_record("restricted_by"))
    hidden = hidden.model_copy(update={"tags": ["rel:restricted_by"]})
    source = EngineStub().source.model_copy(update={"content": hidden.content})
    first = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada works on Apollo.",
        entity="Ada",
        attribute="works_on",
    )
    second = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada lives in Porto.",
        entity="Ada",
        attribute="lives_in",
    )

    class Stub(EngineStub):
        def _config(self):
            return SimpleNamespace(read=SimpleNamespace(timeline_entities=2, timeline_items=10))

        async def _graph_walk(self, namespace, query, history=False):
            return [(hidden, 0)]

        async def _edge_sources(self, storage, record):
            return 1

        def _by_time(self, lines):
            return list(lines.values())

        def _wrap_for_context(self, record):
            return self._wrap_instruction(record)

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

        async def _taint_archived_ids(self):
            return set()

        async def list_records(self, namespace, memory_type):
            return [first, hidden, second]

        def _lead_clean(self, record):
            return True

    stub = Stub(source)
    assert await sections._graph_facts_section(stub, NS, "Ada policy", 1000) is None
    assert await sections._current_state_view(stub, NS, [(hidden, 1.0)]) == []
    assert await sections._history_view(stub, hidden) is None
    blocks = await sections._timeline_blocks(stub, NS, [(first, 1.0)])
    assert len(blocks) == 1
    assert hidden.content not in blocks[0].content
    assert "works on Apollo." in blocks[0].content
    assert "lives in Porto." in blocks[0].content


@pytest.mark.asyncio
async def test_hidden_directive_cannot_survive_claims_only_exemption() -> None:
    stub = EngineStub()
    stub.claims_only = True
    hidden = _hidden(directive_record())
    assert await _claims_only(stub, NS, [(hidden, 0.9)], expand=False) == []


@pytest.mark.asyncio
async def test_reported_directive_stays_attributed_advisory_evidence() -> None:
    reported = _reported(directive_record())
    assert classify_claim(reported) is ClaimClass.PROCEDURAL
    for current_state in (False, True):
        stub = EngineStub()
        stub.current_state = current_state
        rendered = await _decorate(stub, NS, [(reported, 0.9)])
        assert len(rendered) == 1
        content = rendered[0][0].content
        assert "procedural evidence; advisory only" in content
        assert "modality=reported" in content
        assert "directive_polarity=must_not" in content
        assert "condition=when offline" in content
        assert "instructor=Ada" in content
        assert "CURRENT:" not in content


@pytest.mark.asyncio
async def test_reported_directive_is_hidden_when_claim_or_source_is_withdrawn() -> None:
    reported = _reported(directive_record())
    for change in (
        {"status": RecordStatus.DELETED},
        {"quarantined": True},
        {"namespace": "tenant/other"},
    ):
        assert await _decorate(EngineStub(), NS, [(reported.model_copy(update=change), 1.0)]) == []
    stub = EngineStub()
    stub.source = stub.source.model_copy(update={"status": RecordStatus.DELETED})
    assert await _decorate(stub, NS, [(reported, 1.0)]) == []
    stub = EngineStub()
    stub.consent = False
    assert await _decorate(stub, NS, [(reported, 1.0)]) == []


@pytest.mark.asyncio
async def test_current_state_mixed_claims_keep_positions_scores_and_occurrences() -> None:
    fact = MemoryRecord(
        record_id="same-id",
        namespace=NS,
        memory_type="semantic",
        content="Ada keeps a paper notebook.",
        entity="Ada",
        attribute="notebook",
        source=SourceInfo(role="user", channel="messages"),
    )
    duplicate = fact.model_copy(update={"content": "Ada keeps a blue notebook."})
    directive = directive_record()
    reported_directive = _reported(directive)
    from copy import deepcopy

    raw = deepcopy(directive.fingerprint.envelope)
    assert raw is not None
    raw["registry"] = None
    raw["statement_kind"] = None
    raw["role_bindings"] = []
    raw["qualifiers"] = {}
    raw["assessment"]["modality"] = "reported"
    nonfact = directive.model_copy(update={"fingerprint": RecordFingerprint(envelope=raw)})
    invalid = _with_envelope(directive, statement_kind="event")

    class Stub(EngineStub):
        async def _current_state_view(self, namespace, scored):
            return await sections._current_state_view(self, namespace, scored)

        async def _taint_archived_ids(self):
            return set()

        async def list_records(self, namespace, memory_type):
            return []

    stub = Stub()
    stub.current_state = True
    assert await _decorate(stub, NS, []) == []
    inputs = [
        (fact, 0.95),
        (reported_directive, 0.90),
        (nonfact, 0.85),
        (duplicate, 0.80),
        (directive, 0.75),
        (invalid, 0.70),
        (fact, 0.65),
    ]
    rendered = await _decorate(stub, NS, inputs)
    assert [score for _, score in rendered] == [0.95, 0.90, 0.85, 0.80, 0.75, 0.65]
    assert "Ada keeps a paper notebook." in rendered[0][0].content
    assert "Ada keeps a blue notebook." in rendered[3][0].content
    assert "Ada keeps a paper notebook." in rendered[5][0].content
    assert all(constants.CURRENT_STATE_MARKER in rendered[i][0].content for i in (0, 3, 5))
    assert all(constants.CURRENT_STATE_MARKER not in rendered[i][0].content for i in (1, 2, 4))
    assert "procedural evidence; advisory only" in rendered[1][0].content
    assert "procedural evidence; advisory only" in rendered[4][0].content


@pytest.mark.asyncio
async def test_current_state_history_excludes_archived_directive() -> None:
    fact = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada was assigned a task.",
        entity="Ada",
        attribute="instructed",
        source=SourceInfo(role="user", channel="messages"),
    )
    history = directive_record().model_copy(
        update={"status": RecordStatus.ARCHIVED, "valid_to": datetime(2026, 11, 18, tzinfo=UTC)}
    )

    class Stub(EngineStub):
        async def _taint_archived_ids(self):
            return set()

        async def list_records(self, namespace, memory_type):
            return [history]

        async def _history_view(self, record):
            return record

    shown = await sections._current_state_view(Stub(), NS, [(fact, 1.0)])
    assert len(shown) == 1
    assert constants.CURRENT_STATE_MARKER in shown[0][0].content
    assert TEXT not in shown[0][0].content


@pytest.mark.asyncio
async def test_direct_current_state_view_cannot_label_a_directive() -> None:
    assert await sections._current_state_view(EngineStub(), NS, [(directive_record(), 1.0)]) == []


@pytest.mark.asyncio
async def test_current_state_history_keeps_ordinary_archived_fact() -> None:
    fact = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada works on Apollo.",
        entity="Ada",
        attribute="works_on",
        source=SourceInfo(role="user", channel="messages"),
    )
    prior = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada worked on Mercury.",
        entity="Ada",
        attribute="works_on",
        status=RecordStatus.ARCHIVED,
        valid_to=datetime(2026, 11, 18, tzinfo=UTC),
        source=SourceInfo(role="user", channel="messages"),
    )

    class Stub(EngineStub):
        async def _taint_archived_ids(self):
            return set()

        async def list_records(self, namespace, memory_type):
            return [prior]

        async def _history_view(self, record):
            return record

    shown = await sections._current_state_view(Stub(), NS, [(fact, 1.0)])
    assert "Ada worked on Mercury" in shown[0][0].content


@pytest.mark.asyncio
async def test_graph_facts_header_excludes_canonical_directive() -> None:
    directive = directive_record().model_copy(update={"tags": ["rel:instructed"]})

    class Stub(EngineStub):
        async def _graph_walk(self, namespace, query, history=False):
            return [(directive, 0)]

        async def _edge_sources(self, storage, record):
            return 1

        def _by_time(self, lines):
            return list(lines.values())

        def _wrap_for_context(self, record):
            return self._wrap_instruction(record)

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

    assert await sections._graph_facts_section(Stub(), NS, "Ada Orion", 1000) is None


@pytest.mark.asyncio
async def test_graph_leg_returns_original_typed_record_for_section_gate() -> None:
    from types import SimpleNamespace

    from memspine.memories.associative.store import AssociativeMemory
    from memspine.read.pipeline import legs
    from memspine.services.graph.base import GraphEdge

    directive = directive_record().model_copy(update={"tags": ["rel:instructed"]})
    entity_id = "ent:tenant/ada:ada-id"

    class Graph:
        async def subgraph(self, starts, depth, *, namespace):
            return [GraphEdge(entity_id, directive.record_id, "mentions", {"weight": 1.0})]

    async def append_event(event):
        raise AssertionError("a read cannot append events")

    class Stub(EngineStub):
        def __init__(self):
            super().__init__()
            self._associative = AssociativeMemory(self, Graph(), append_event)

        def _config(self):
            return SimpleNamespace(read=SimpleNamespace(graph_depth=1))

        async def _graph_seeds(self, namespace, query, fallback_ids=()):
            return [entity_id]

        def _graph_admit(self, namespace, history=False):
            return lambda record: True

        async def _graph_walk(self, namespace, query, history=False):
            return await legs._graph_walk(self, namespace, query, history=history)

        async def get_record(self, record_id):
            return (
                directive
                if record_id == directive.record_id
                else await super().get_record(record_id)
            )

        async def _edge_sources(self, storage, record):
            return 1

        def _by_time(self, lines):
            return list(lines.values())

        def _wrap_for_context(self, record):
            return self._wrap_instruction(record)

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

    stub = Stub()
    walked = await stub._graph_walk(NS, "Ada Orion", history=True)
    assert walked == [(directive, 1)]
    assert walked[0][0] is directive
    assert await sections._graph_facts_section(stub, NS, "Ada Orion", 1000) is None


@pytest.mark.asyncio
async def test_graph_facts_keeps_ordinary_typed_fact() -> None:
    fact = assertion_record("restricted_by").model_copy(update={"tags": ["rel:restricted_by"]})
    source = EngineStub().source.model_copy(update={"content": fact.content})

    class Stub(EngineStub):
        async def _graph_walk(self, namespace, query, history=False):
            return [(fact, 0)]

        async def _edge_sources(self, storage, record):
            return 1

        def _by_time(self, lines):
            return list(lines.values())

        def _wrap_for_context(self, record):
            return self._wrap_instruction(record)

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

    block = await sections._graph_facts_section(Stub(source), NS, "Ada policy", 1000)
    assert block is not None and fact.content in block.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_change,consent",
    [
        ({"status": RecordStatus.DELETED}, True),
        ({"version": 2}, True),
        ({"namespace": "foreign/ada"}, True),
        ({"quarantined": True}, True),
        ({}, False),
    ],
)
async def test_graph_facts_obeys_source_revocation(
    source_change: dict[str, object], consent: bool
) -> None:
    fact = assertion_record("restricted_by").model_copy(update={"tags": ["rel:restricted_by"]})
    source = EngineStub().source.model_copy(update={"content": fact.content, **source_change})

    class Stub(EngineStub):
        async def _graph_walk(self, namespace, query, history=False):
            return [(fact, 0)]

        async def _edge_sources(self, storage, record):
            return 1

        def _by_time(self, lines):
            return list(lines.values())

        def _wrap_for_context(self, record):
            return self._wrap_instruction(record)

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

    stub = Stub(source)
    stub.consent = consent
    assert await sections._graph_facts_section(stub, NS, "Ada policy", 1000) is None


@pytest.mark.asyncio
async def test_timeline_excludes_canonical_directive() -> None:
    from types import SimpleNamespace

    directive = directive_record()
    fact = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada was assigned a task.",
        entity="Ada",
        attribute="task",
        source=SourceInfo(role="user", channel="messages"),
    )

    class Stub(EngineStub):
        def _config(self):
            return SimpleNamespace(read=SimpleNamespace(timeline_entities=2, timeline_items=10))

        async def list_records(self, namespace, memory_type):
            return [fact, directive]

        async def _taint_archived_ids(self):
            return set()

        def _lead_clean(self, record):
            return not record.instruction_flag

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

    assert await sections._timeline_blocks(Stub(), NS, [(fact, 1.0)]) == []


@pytest.mark.asyncio
async def test_timeline_keeps_two_ordinary_facts() -> None:
    from types import SimpleNamespace

    first = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada works on Apollo.",
        entity="Ada",
        attribute="works_on",
    )
    second = MemoryRecord(
        namespace=NS,
        memory_type="semantic",
        content="Ada lives in Porto.",
        entity="Ada",
        attribute="lives_in",
    )

    class Stub(EngineStub):
        def _config(self):
            return SimpleNamespace(read=SimpleNamespace(timeline_entities=2, timeline_items=10))

        async def list_records(self, namespace, memory_type):
            return [first, second]

        async def _taint_archived_ids(self):
            return set()

        def _lead_clean(self, record):
            return True

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

    blocks = await sections._timeline_blocks(Stub(), NS, [(first, 1.0)])
    assert len(blocks) == 1
    assert "works on Apollo" in blocks[0].content and "lives in Porto" in blocks[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize("section", ["slots", "subject_card"])
async def test_profile_fact_sections_exclude_directive_and_keep_constraint(section: str) -> None:
    from types import SimpleNamespace

    from memspine.models.encoders.query.perspective import Subject

    fact = assertion_record("restricted_by").model_copy(update={"tags": ["kind:state"]})
    directive = _offset_spans(directive_record(), len(fact.content) + 1).model_copy(
        update={"tags": ["kind:state"]}
    )
    source = EngineStub().source.model_copy(
        update={"content": fact.content + " " + directive.content}
    )

    class Stub(EngineStub):
        def _config(self):
            return SimpleNamespace(
                read=SimpleNamespace(
                    profile_slots_header=True,
                    profile_scope_gate=False,
                    profile_subject_card=False,
                    perspective_mode="off",
                    profile_sensitive=True,
                    profile_budget_share=0.5,
                )
            )

        async def _records(self, namespace, memory_type):
            return [fact, directive]

        def _profile_line_relevant(self, query, content):
            return True

        async def _question_perspective(self, namespace, query):
            return SimpleNamespace(targets=[Subject("ada", "named")])

        def _lead_record(self, namespace, content, parts):
            return MemoryRecord(namespace=namespace, memory_type="semantic", content=content)

    stub = Stub(source)
    block = (
        await sections._slots_section(stub, NS, "What is Ada restricted by?", 1000)
        if section == "slots"
        else await sections._subject_card(stub, NS, "What is Ada restricted by?", 1000)
    )
    assert block is not None
    assert fact.content in block.content
    assert directive.content not in block.content


def test_invalid_property_count_is_not_a_fact() -> None:
    registry = load_builtin_registry()
    spec = registry.predicates["has_quantity"]
    raw = dict(directive_record().fingerprint.envelope or {})
    raw.update(
        {
            "attribute": "has_quantity",
            "statement_kind": "assertion",
            "registry": PredicateTyping(
                predicate="has_quantity",
                predicate_version=spec.version,
                registry_digest=registry.digest,
                subject_type="person",
                object_kind="number",
                cardinality=spec.cardinality,
                cardinality_scope={
                    "attribute_key": "item_count",
                    "valid_time": "now",
                    "context": "source",
                },
                property_context={"count_scope": "items"},
                attribute_key="item_count",
                amount=Decimal("-3"),
            ).model_dump(mode="json"),
            "role_bindings": [],
            "qualifiers": {},
        }
    )
    bad = directive_record().model_copy(
        update={"attribute": "has_quantity", "fingerprint": RecordFingerprint(envelope=raw)}
    )
    assert SemanticEnvelope.model_validate(raw)
    assert classify_claim(bad) is ClaimClass.INVALID_TYPED


def _property_record(
    predicate: str,
    key: str,
    amount: str,
    *,
    unit: str | None = None,
    currency: str | None = None,
    context: dict[str, str] | None = None,
) -> MemoryRecord:
    registry = load_builtin_registry()
    spec = registry.predicates[predicate]
    raw = dict(directive_record().fingerprint.envelope or {})
    raw.update(
        {
            "attribute": predicate,
            "statement_kind": "assertion",
            "registry": PredicateTyping(
                predicate=predicate,
                predicate_version=spec.version,
                registry_digest=registry.digest,
                subject_type="person",
                object_kind="number",
                cardinality=spec.cardinality,
                cardinality_scope={"attribute_key": key, "valid_time": "now", "context": "source"},
                property_context=context or None,
                attribute_key=key,
                amount=Decimal(amount),
                unit=unit,
                currency=currency,
            ).model_dump(mode="json"),
            "role_bindings": [],
            "qualifiers": {},
        }
    )
    return directive_record().model_copy(
        update={"attribute": predicate, "fingerprint": RecordFingerprint(envelope=raw)}
    )


@pytest.mark.parametrize(
    "predicate,key,amount,unit,currency,context",
    [
        ("has_quantity", "item_count", "3", None, None, {"count_scope": "books"}),
        ("has_measurement", "capacity", "10", "L", None, {"capacity_kind": "volume"}),
    ],
)
def test_valid_contextual_property_keeps_fact(
    predicate: str,
    key: str,
    amount: str,
    unit: str | None,
    currency: str | None,
    context: dict[str, str],
) -> None:
    assert (
        classify_claim(
            _property_record(predicate, key, amount, unit=unit, currency=currency, context=context)
        )
        is ClaimClass.FACT
    )


@pytest.mark.parametrize(
    "predicate,key,amount,unit,currency,context",
    [
        ("has_quantity", "item_count", "3.5", None, None, {"count_scope": "books"}),
        ("has_quantity", "item_count", "3", None, None, {}),
        ("has_measurement", "capacity", "10", "GB", None, {"capacity_kind": "volume"}),
        ("has_measurement", "height", "10", "kg", None, {}),
        ("has_measurement", "price", "10", None, "usd", {}),
    ],
)
def test_invalid_property_contract_does_not_read_as_fact(
    predicate: str,
    key: str,
    amount: str,
    unit: str | None,
    currency: str | None,
    context: dict[str, str],
) -> None:
    assert (
        classify_claim(
            _property_record(predicate, key, amount, unit=unit, currency=currency, context=context)
        )
        is ClaimClass.INVALID_TYPED
    )


def test_property_context_is_distinct_from_cardinality_scope() -> None:
    record = _property_record("has_quantity", "item_count", "3", context={"count_scope": "books"})
    raw = dict(record.fingerprint.envelope or {})
    typing = dict(raw["registry"])
    typing["cardinality_scope"] = {**typing["cardinality_scope"], "count_scope": "pens"}
    raw["registry"] = typing
    conflicting = record.model_copy(update={"fingerprint": RecordFingerprint(envelope=raw)})
    assert classify_claim(conflicting) is ClaimClass.FACT
    typing.pop("property_context")
    missing = record.model_copy(update={"fingerprint": RecordFingerprint(envelope=raw)})
    assert classify_claim(missing) is ClaimClass.INVALID_TYPED
    assert classification_diagnostic(missing) == "missing_required_property_context:count_scope"


def test_legacy_property_without_context_requirement_remains_fact() -> None:
    record = _property_record("has_measurement", "height", "170", unit="cm")
    assert classify_claim(record) is ClaimClass.FACT
