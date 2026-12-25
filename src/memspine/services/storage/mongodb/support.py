"""Constants and small helpers shared by the store's parts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from memspine.clients.mongodb.driver import ASCENDING
from memspine.store.events import EventKind

#: Record statuses that count as live in :meth:`MongoRecordsStore.layer_counts` (as in SQL).
_LIVE_STATUSES = ("activated", "resolving")


_ENTITY_INDEX_KINDS = (
    EventKind.WRITE.value,
    EventKind.FORGET.value,
    EventKind.MARKER.value,
    EventKind.DECAY_TRANSITION.value,
    EventKind.REGISTRY_ERASURE_FENCE.value,
)


# Purge has no caller page size; cap its checkpoint scan independently of backlog size.
_ENTITY_INDEX_PURGE_PREFIX_PAGE = 2048


#: Current collection format; old stores are refused without adoption or mutation.
SCHEMA_VERSION = 3


SCHEMA_REVISION = f"mongodb-records-v{SCHEMA_VERSION}"


Doc = dict[str, Any]


_OUTBOX_VALIDATOR: Doc = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["tenant", "owner", "owner_kind", "stage", "offset", "payload", "created_at"],
        "properties": {
            "tenant": {"bsonType": "string", "minLength": 1},
            "owner": {"bsonType": "string", "minLength": 1},
            "owner_kind": {"bsonType": "string"},
            "stage": {"bsonType": "string", "minLength": 1},
            "offset": {"bsonType": ["int", "long"], "minimum": 0},
            "payload": {"bsonType": "string"},
            "created_at": {"bsonType": "string"},
        },
    }
}


#: (collection, keys, options) - every index the store uses, created idempotently.
_INDEXES: tuple[tuple[str, list[tuple[str, int]], Doc], ...] = (
    ("events", [("event_id", ASCENDING)], {"unique": True, "name": "event_id_unique"}),
    ("events", [("namespace", ASCENDING), ("_id", ASCENDING)], {"name": "namespace_seq"}),
    ("events", [("ts_at", ASCENDING)], {"name": "ts_at"}),
    (
        "outbox",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("offset", 1)],
        {"unique": True, "name": "scope_stage_offset_unique"},
    ),
    ("records", [("namespace", 1), ("memory_type", 1), ("order", 1)], {"name": "ns_type"}),
    ("records", [("namespace", 1), ("group_id", 1)], {"name": "ns_group"}),
    (
        "records",
        [("namespace", 1), ("entity", 1), ("attribute", 1), ("recorded_key", -1)],
        {"name": "ns_fact_key"},
    ),
    (
        "records",
        [
            ("namespace", 1),
            ("entity", 1),
            ("attribute", 1),
            ("claim_group_key", 1),
            ("recorded_key", -1),
        ],
        {"name": "ns_untyped_fact"},
    ),
    ("records", [("namespace", 1), ("session_key", 1)], {"name": "ns_session"}),
    (
        "records",
        [("namespace", 1), ("claim_group_key", 1), ("_id", 1)],
        {"name": "claim_group_page"},
    ),
    ("records", [("namespace", 1), ("parents", 1)], {"name": "ns_parents"}),
    (
        "lineage",
        [("child", 1), ("parent", 1), ("role", 1)],
        {"unique": True, "name": "edge_unique"},
    ),
    ("lineage", [("parent", 1), ("order", 1)], {"name": "parent_order"}),
    ("lineage", [("child", 1), ("order", 1)], {"name": "child_order"}),
    ("records", [("namespace", 1), ("quarantined", 1), ("order", 1)], {"name": "ns_quarantine"}),
    (
        "intake_source",
        [("scope_key", 1), ("source_id", 1)],
        {"unique": True, "name": "scope_source"},
    ),
    ("intake_write", [("scope_key", 1), ("write_id", 1)], {"unique": True, "name": "scope_write"}),
    (
        "intake_intent",
        [("scope_key", 1), ("status", 1), ("created_at", 1), ("_id", 1)],
        {"name": "scope_status_created"},
    ),
    (
        "intake_message_identity",
        [("namespace", 1), ("message_id", 1)],
        {"unique": True, "name": "namespace_message"},
    ),
    (
        "intake_conversation_identity",
        [("namespace", 1), ("conversation_id", 1)],
        {"unique": True, "name": "namespace_conversation"},
    ),
    (
        "intake_derivation_discovery",
        [("intent_id", 1), ("stage", 1)],
        {"unique": True, "name": "intent_stage"},
    ),
    (
        "intake_derivation_policy",
        [("scope_key", 1), ("stage", 1)],
        {"unique": True, "name": "scope_stage"},
    ),
    ("outbox_job", [("seq", 1)], {"unique": True, "name": "seq_unique"}),
    ("outbox_job", [("state", 1), ("seq", 1)], {"name": "state_seq"}),
    (
        "outbox_job",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("state", 1), ("seq", 1)],
        {"name": "scope_stage_state"},
    ),
    (
        "outbox_job",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1)],
        {"unique": True, "name": "running_key", "partialFilterExpression": {"state": "running"}},
    ),
    (
        "outbox_progress",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("job_kind", 1)],
        {"unique": True, "name": "scope_kind"},
    ),
    (
        "outbox_draft",
        [
            ("tenant", 1),
            ("owner", 1),
            ("owner_kind", 1),
            ("stage", 1),
            ("window_key", 1),
            ("record_id", 1),
        ],
        {"unique": True, "name": "scope_window_record"},
    ),
    (
        "outbox_draft",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("record_id", 1)],
        {"name": "scope_record"},
    ),
    ("outbox_effect", [("effect_id", 1)], {"unique": True, "name": "effect_id_unique"}),
    (
        "outbox",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("staging_id", 1)],
        {
            "unique": True,
            "name": "staging_identity",
            "partialFilterExpression": {"staging_id": {"$exists": True}},
        },
    ),
    (
        "outbox_effect",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("layer", 1)],
        {"name": "scope_layer"},
    ),
    ("outbox_effect", [("job_id", 1), ("item_offset", 1)], {"name": "job_offset"}),
    (
        "outbox_source_membership",
        [("tenant", 1), ("owner", 1), ("owner_kind", 1), ("stage", 1), ("record_id", 1)],
        {"unique": True, "name": "scope_stage_record"},
    ),
    ("dead_letters", [("ns", 1), ("_id", 1)], {"name": "namespace_id"}),
)


#: The server's clock in epoch seconds (aggregation expression, MongoDB >= 4.2).
_NOW_S: Doc = {"$divide": [{"$toLong": "$$NOW"}, 1000]}


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat()


def _sort_key(ts: datetime) -> str:
    """A lexically sortable UTC timestamp (fixed width, microseconds)."""
    aware = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
