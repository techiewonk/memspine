"""Small readings of the engine and of one turn that the gateway parts share."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from memspine.ingest import intake_store as store
from memspine.ingest.intake import IntakeBook
from memspine.observability.logging import get_logger
from memspine.schemas.public.receipt import Readiness
from memspine.schemas.steps.shared import Scope
from memspine.store.records import MemoryRecord, PiiTier, SourceInfo

_log = get_logger(__name__)


async def _observe_document_chunks(eng: Any, records: Sequence[MemoryRecord]) -> None:
    """RM-54: under the rules-only window path, each new document chunk joins the windows like
    a turn, so the rules read the document's own statements (``reported``, attributed to the
    document; never a user fact). The model path does not derive documents here. Never fails
    the ingest: with the durable outbox, discovery replays a chunk whose observe failed."""
    windows = getattr(eng, "_windows", None)
    if windows is None or not getattr(windows, "rule_only", False):
        return
    for record in records:
        try:
            await windows.observe(record, None)
        except Exception as exc:
            _log.warning("window.observe_failed", namespace=record.namespace, error=str(exc))


def _digest(*parts: Any) -> str:
    blob = json.dumps(parts, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def _scope_of(ns: str, session: str | None, principal: str | None) -> Scope:
    tenant, _, owner = ns.partition("/")
    return Scope(tenant=tenant, user=owner or "~", session=session, principal=principal)


def _is_memory_db(eng: Any) -> bool:
    sql = eng._sql
    return bool(sql is not None and sql.is_memory)


def capabilities_of(eng: Any) -> dict[str, bool]:
    """Which receipt capabilities this engine will actually produce for a write (S7).

    ``raw_search``: always (the raw record is searchable at return). ``facts`` needs the window
    pipeline; ``graph`` its edge section; ``summaries`` its episode section. ``profile`` has no
    per-write step, so it is never claimed."""
    mode = eng._config().write.window_extract
    windows = getattr(eng, "_windows", None) is not None
    return {
        "raw_search": True,
        "facts": windows,
        "graph": windows and mode in ("facts_graph", "all"),
        "summaries": windows and mode == "all",
        "profile": False,
    }


def _required_layers(eng: Any, capabilities: Mapping[str, bool]) -> tuple[str, ...]:
    """Translate configured producers into the logical layers frozen at acceptance."""
    layers = ["raw_store"]
    if getattr(eng, "_vector", None) is not None and getattr(eng, "_embedder", None) is not None:
        layers.append("vector")
    if getattr(eng, "_lexical", None) is not None:
        layers.append("lexical")
    config = eng._config()
    semantic_cfg = config.memories.get("semantic")
    semantic = (
        semantic_cfg.policies.get("entity_extraction", "off") if semantic_cfg is not None else "off"
    )
    if semantic != "off" or config.write.prepass == "gliner":
        layers.append("annotations")
    if capabilities["facts"]:
        layers.append("facts")
    if capabilities["graph"]:
        layers.append("graph_mentions")
    if capabilities["summaries"]:
        layers.append("summaries")
    return tuple(layers)


def _policy_revision(eng: Any) -> str:
    """Digest the effective current configuration; edits are inert until a new acceptance."""
    payload = eng._config().model_dump(mode="json", exclude_none=False)
    return (
        "policy:"
        + hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()[:24]
    )


def _registry_digest() -> str:
    from memspine.semantics import load_builtin_registry

    return load_builtin_registry().digest


def _progress(intent_id: str, current: Readiness, progress: Mapping[str, Any]) -> Readiness:
    """Apply readiness progress with the book's monotone rules."""
    ov = store.Overlay()
    ov._readiness[intent_id] = current
    return IntakeBook(ov).readiness(intent_id, progress)


def _turn_json(turn: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(dict(turn), default=str))  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt


def _name_of(turn: Mapping[str, Any], text: str) -> str:
    for key in ("name", "entity"):
        v = turn.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return " ".join(text.split()[:6]) or "unnamed"


def _with_wid(turn: Mapping[str, Any], wid: str) -> dict[str, Any]:
    return {**dict(turn), "_idem": wid}


def _write_args(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """The JSON form of one ``Engine.write`` call, persisted with its intent."""
    out = dict(kwargs)
    source = out.get("source")
    out["source"] = source.model_dump(mode="json") if source is not None else None
    out["pii_tier"] = PiiTier(out["pii_tier"]).value
    valid_from = out.get("valid_from")
    out["valid_from"] = valid_from.isoformat() if valid_from is not None else None
    for key in ("tags", "derived_from", "purposes", "participants"):
        if out.get(key) is not None:
            out[key] = list(out[key])
    if out.get("parent_weights") is not None:
        out["parent_weights"] = {str(k): float(v) for k, v in out["parent_weights"].items()}
    return out


def _write_kwargs(args: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild the ``Engine.write`` keyword arguments from :func:`_write_args`."""
    out = dict(args)
    out.pop("_pin_witness", None)
    out.pop("_pin_new_id", None)
    out["source"] = (
        SourceInfo.model_validate(out["source"]) if out.get("source") is not None else None
    )
    out["pii_tier"] = PiiTier(out["pii_tier"])
    out["valid_from"] = datetime.fromisoformat(out["valid_from"]) if out.get("valid_from") else None
    return out
