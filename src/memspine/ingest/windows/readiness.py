"""What is still pending for a session, and which mentions stayed unresolved."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from memspine.derive.information.extract.non_generative_facts import UnresolvedAnnotation
from memspine.read.pending_barrier import BarrierResult, PendingBarrier
from memspine.store.events import fingerprint_payload
from memspine.store.records import MemoryRecord
from memspine.store.scope import validate_namespace
from memspine.trust.visibility import visible_to


def unresolved_annotations(eng: Any, namespace: str = "default") -> list[dict[str, Any]]:
    """RM-42: the namespace's current unresolved fact candidates, as source-bound unasserted
    annotations (reason, span, producer revision). Never facts; empty without the pipeline."""
    eng._require_started()
    pipeline = eng._windows
    if pipeline is None:
        return []
    return pipeline.unresolved_annotations(validate_namespace(namespace))  # type: ignore[no-any-return]


async def inspect_unresolved_annotations(
    eng: Any, namespace: str = "default", *, viewer: str | None = None
) -> list[UnresolvedAnnotation]:
    """Return validated current annotations whose pinned source is still visible and live."""
    from memspine.trust.pipeline.erasure_state import visible_id

    storage = eng._require_started()
    ns = validate_namespace(namespace)
    rows = unresolved_annotations(eng, ns)
    current: dict[str, MemoryRecord | None] = {}
    out: list[UnresolvedAnnotation] = []
    for row in rows:
        try:
            annotation = UnresolvedAnnotation.model_validate(row)
        except ValidationError:
            continue
        source = annotation.source
        if source.namespace != ns or source.source_id != source.record_id:
            continue
        if source.record_id not in current:
            current[source.record_id] = await storage.get_record(source.record_id)
        record = current[source.record_id]
        message = record.source.message if record is not None else None
        sender = message.get("sender") if isinstance(message, dict) else None
        sender_id = sender.get("id") if isinstance(sender, dict) else None
        if (
            record is None
            or record.namespace != ns
            or (
                eng._windows is not None
                and eng._windows.source_exclusion_reason(record) is not None
            )
            or not visible_id(eng, source.record_id)
            or record.version != source.source_version
            or fingerprint_payload({"content": record.content}) != source.content_hash
            or source.sender != sender_id
            or source.role != record.source.role
            or source.source_at != record.source_at
            or (
                annotation.kind == "extraction_attempt"
                and (annotation.span is None or annotation.span.end != len(record.content))
            )
            or (viewer is not None and not visible_to(record, viewer))
        ):
            continue
        out.append(annotation)
    return out


async def wait_for_pending(
    eng: Any, namespace: str = "default", timeout_s: float = 0.0
) -> BarrierResult:
    """W2-06c: ``read.PendingBarrier`` over the engine outbox (``off`` when ``timeout_s`` <= 0)."""
    return await PendingBarrier(lambda ns, caps, t: readiness(eng, ns, caps, t)).wait(
        validate_namespace(namespace), timeout_s
    )


async def readiness(
    eng: Any,
    namespace: str = "default",
    capabilities: Sequence[str] = ("window",),
    timeout: float = 0.0,  # noqa: ASYNC109 - a barrier budget, not an asyncio timeout
) -> Any:
    """F-04 read barrier (session 7): wait until ``capabilities`` of ``namespace`` cover every item
    enqueued so far, or ``timeout`` seconds pass (``partial``, naming what is missing). ``None``
    when ``workers.outbox`` is off (nothing is queued durably, so there is nothing to wait for).
    The api layer binds this to ``Engine.readiness`` / receipt readiness (F-13a)."""
    eng._require_started()
    pipeline = eng._windows
    outbox = getattr(pipeline, "_outbox", None)
    if outbox is None:
        return None
    return await pipeline.readiness(validate_namespace(namespace), capabilities, timeout)
