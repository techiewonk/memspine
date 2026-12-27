"""REST request/response models (D-06): thin pydantic mirrors of Engine verbs.

Records cross the wire as the universal :class:`MemoryRecord` shape (M1) —
the REST layer adds no second record schema.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from memspine.config import constants
from memspine.services.graph.qualifiers import QualifierFilter
from memspine.store.records import MemoryRecord, PiiTier, SourceInfo

__all__ = [
    "AddEntityAliasRequest",
    "AssembleRequest",
    "AssembleResponse",
    "CorrectRequest",
    "FeedbackRequest",
    "GrantRequest",
    "GrantView",
    "IngestMessagesRequest",
    "MergeEntitiesRequest",
    "PlanRequest",
    "PromoteRequest",
    "QuarantineDecision",
    "ReflectRequest",
    "RetrieveRequest",
    "ScoredRecord",
    "SearchRequest",
    "SkillRequest",
    "SubscriptionRequest",
    "WatchRequest",
    "WriteRequest",
]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WriteRequest(_Request):
    content: str
    memory_type: str = "semantic"
    entity: str | None = None
    attribute: str | None = None
    actor: str = "user"
    pii_tier: PiiTier = PiiTier.NONE
    source: SourceInfo | None = None
    group_id: str | None = None  # D2 sub-scoping facet
    tags: list[str] = Field(default_factory=list)
    #: #50: read purposes the record may serve (``*`` = any).
    purposes: list[str] = Field(default_factory=list)


class EditMessageRequest(_Request):
    message_id: str
    new_text: str
    edited_at: datetime | None = None


class CorrectRequest(_Request):
    """#47: a user-direct correction of one record, by id or by fact key."""

    new_value: str
    record_id: str | None = None
    entity: str | None = None
    attribute: str | None = None
    reason: str = ""
    actor: str = "user"


class MergeEntitiesRequest(_Request):
    keep: str = Field(min_length=1)
    absorb: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)
    actor: str = "user"


class AddEntityAliasRequest(_Request):
    entity: str = Field(min_length=1)
    alias: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)
    actor: str = "user"


class Turn(_Request):
    role: str
    content: str
    message_id: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    sender: dict[str, object] | None = None
    created_at: datetime | str | None = None
    updated_at: datetime | str | None = None
    reply_to: str | None = None
    metadata: dict[str, object] | None = None


class IngestMessagesRequest(_Request):
    """C4: a chat transcript to ingest as per-turn episodic records."""

    messages: list[Turn]
    actor: str = "user"
    session_id: str | None = None
    conversation_id: str | None = None
    #: When true, link all turns under one content-derived session id
    #: (Engine.write_episode); else per-turn records with no shared session.
    as_episode: bool = False


class SearchRequest(_Request):
    # max_length bounds the query before it reaches the lexical leg (a DoS guard
    # matching the store's own cap, MAX_LEXICAL_QUERY_CHARS — E8/D-25).
    query: str = Field(max_length=constants.MAX_LEXICAL_QUERY_CHARS)
    top_k: int = Field(default=constants.SEARCH_TOP_K, ge=1)
    purpose: str | None = None  # #50
    #: #37: date filters (``*_after`` inclusive, ``*_before`` exclusive), see Engine.search.
    valid_from_after: datetime | None = None
    valid_from_before: datetime | None = None
    valid_to_after: datetime | None = None
    valid_to_before: datetime | None = None
    recorded_after: datetime | None = None
    recorded_before: datetime | None = None
    date_filter_mode: Literal["and", "or"] = "and"
    #: RM-93: typed qualifier filter on graph traversal (aware times only), see Engine.search.
    graph_filter: QualifierFilter | None = None


class AssembleRequest(_Request):
    query: str = Field(max_length=constants.MAX_LEXICAL_QUERY_CHARS)
    budget_tokens: int = Field(default=constants.ASSEMBLE_BUDGET_TOKENS, ge=1)
    top_k: int = Field(default=constants.ASSEMBLE_TOP_K, ge=1)
    purpose: str | None = None  # #50
    as_of: datetime | None = None  # W7 (plan v3.2): read memory as it stood then


class FeedbackRequest(_Request):
    """Explicit current feedback on a record in the caller's namespace."""

    record_id: str
    signal: Literal["correction", "rejection", "confirmation", "rating"]
    note: str | None = Field(default=None, max_length=constants.FEEDBACK_NOTE_MAX_CHARS)
    actor: str = "user"
    new_value: str | int | float | bool | None = None
    new_text: str | None = None
    rating: int | None = Field(default=None, ge=1, le=5)
    quote: str | None = None
    turn: int | None = None
    source_id: str | None = None


class RetrieveRequest(_Request):
    memory_type: str | None = None
    purpose: str | None = None  # #50


class SkillRequest(_Request):
    content: str
    name: str
    actor: str = "user"


class PromoteRequest(_Request):
    dry_run_passed: bool = False


class QuarantineDecision(_Request):
    """#3: an operator's review decision on a held record. ``actor`` is ignored
    by the REST routes: the reviewer is the ``resolve_operator`` identity."""

    actor: str = "operator"
    reason: str | None = None


class PlanRequest(_Request):
    task: str
    content: str
    actor: str = "assistant"


class ReflectRequest(_Request):
    content: str
    source_record_ids: list[str]
    actor: str = "assistant"


class WatchRequest(_Request):
    content: str
    due_at: datetime | None = None
    entity: str | None = None
    attribute: str | None = None
    actor: str = "user"


class GrantRequest(_Request):
    to_namespace: str
    memory_types: list[str] | None = None
    actor: str = "user"


class SubscriptionRequest(_Request):
    query: str
    actor: str = "user"


class GrantView(BaseModel):
    """Wire mirror of a :class:`~memspine.memories.shared.grants.Grant` (the
    ``GET /grants`` listing) — ``memory_types`` as a JSON array (``null`` = all)."""

    grantor: str
    grantee: str
    memory_types: list[str] | None
    record_id: str


class ScoredRecord(BaseModel):
    record: MemoryRecord
    score: float


class AssembleResponse(BaseModel):
    """Wire mirror of :class:`~memspine.compose.pack.AssembledContext`."""

    records: list[MemoryRecord]
    boundary_index: int
    abstained: bool
    tokens_used: int
    #: ADR-092: each packed hit's dependency manifest (``HitManifest.to_dict``), with its
    #: ``complete`` / ``partial`` status, and whether the context fits its budget.
    hits: list[dict[str, Any]] = Field(default_factory=list)
    budget_status: Literal["within", "trimmed", "oversize"] = "within"
