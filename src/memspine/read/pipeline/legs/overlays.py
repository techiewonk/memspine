"""Overlays on the assembled answer: assets, outside sources and reading notes."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from memspine.compose.pack import AssembledContext
from memspine.compose.pipeline.render import tok
from memspine.config import constants
from memspine.core.owner_check import (
    entity_note,
    judge,
    missing_names,
    owner_marker,
    unknown_lines,
    user_header,
)
from memspine.models.encoders.query.perspective import active_asker, record_view
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.read.contract import contract_header
from memspine.read.pipeline.state import _FORENSICS
from memspine.store.records import MemoryRecord, SourceInfo

_log = get_logger(__name__)


async def _asset_overlay(
    eng: Any, query: str, ns: str, context: AssembledContext
) -> AssembledContext:
    """E04 ``read.asset_evidence``: for a question that needs what a picture shows, each
    retrieved turn that carries an attachment gets one evidence line after it: the
    vision description with its ``asset:<hash>`` provenance, or an explicit note of why
    there is none. The source's search hint is never used. Never drops a record; a
    failure keeps the context as it was."""
    mode = eng._config().read.asset_evidence
    if mode == "off":
        return context
    from memspine.services.assets import ASSET_TAG_PREFIX, needs_visual_detail

    if not needs_visual_detail(query):
        return context
    try:
        adapter = eng._asset_adapter()
        records = list(context.records)
        added: list[str] = []
        audit: list[dict[str, Any]] = []
        budget = eng._config().read.asset_max_per_read
        offset = 0
        for pos, record in enumerate(list(records)):
            if budget <= 0:
                break
            ids = [
                t[len(ASSET_TAG_PREFIX) :] for t in record.tags if t.startswith(ASSET_TAG_PREFIX)
            ]
            lines: list[str] = []
            for aid in ids[:budget]:
                entry = await adapter.resolve(ns, aid, allow_network=mode == "fetch")
                if entry is None:
                    continue
                budget -= 1
                audit.append(
                    {
                        "asset": aid,
                        "availability": entry.availability,
                        "evidence": entry.evidence_status,
                        "error": entry.error,
                    }
                )
                if entry.evidence_status == "ok" and entry.evidence:
                    lines.append(
                        f"[image evidence {entry.provenance}, turn {entry.source_turn_id}; "
                        f"read from the original image by a vision model, may be imperfect] "
                        f"{entry.evidence[:600]}"
                    )
                else:
                    why = entry.error or (
                        "not downloaded (read.asset_evidence: cached)"
                        if entry.availability == "unfetched"
                        else "no description"
                    )
                    lines.append(
                        f"[image evidence unavailable for turn {entry.source_turn_id}: {why}; "
                        "the picture was not seen, do not guess what it shows]"
                    )
            if lines:
                block = eng._lead_record(
                    ns, "\n".join(lines), [record], extra_tags=("asset_evidence",)
                )
                at = pos + 1 + offset
                records.insert(at, block)
                offset += 1
                if at <= context.boundary_index:
                    context.boundary_index += 1
                added.extend(lines)
        if added:
            context.records = records
            context.tokens_used += sum(tok(t) for t in added)
        if (fx := _FORENSICS.get()) is not None and audit:
            fx["asset_evidence"] = audit
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.asset_evidence_failed", namespace=ns, error=str(exc))
    return context


class _TokenCounter:
    def count(self, text: str) -> int:
        return tok(text)


async def _external_overlay(
    eng: Any, query: str, ns: str, context: AssembledContext
) -> AssembledContext:
    """R3-13 / LIB-45 ``read.external`` (needs ``read.external_evidence`` ``cache`` or ``web``):
    the planner (``plan_external``) decides from the typed contract, the broker looks up a
    privacy-filtered generic query, and the snippets become one separate labelled ``public`` block
    (``external_block``: freshness, https, dedupe, per-domain cap, token budget). The block is a
    synthetic context record, never stored; a failure leaves the context as it was."""
    from memspine.read.contract_rules import build_contract as build_typed_contract
    from memspine.read.external import (
        ExternalConfig,
        ExternalSnippet,
        external_block,
        plan_external,
    )
    from memspine.services.external import private_terms_from

    read = eng._config().read
    mode = read.external_evidence
    if mode == "off":
        return context
    broker = eng._external_broker()
    plan = plan_external(
        build_typed_contract(query),
        ExternalConfig(
            enabled=True, max_calls=read.external_max_calls, max_snippets=read.external_max_results
        ),
        query=query,
        calls_used=broker.stats.network_calls,
    )
    if not plan:
        tap.event("read.external", planned=False, reason=plan.reason)
        return context
    try:
        evidence = [r for r in context.records if constants.LEAD_TAG not in r.tags]
        state = await eng._persp_state_for(ns)
        private = private_terms_from((r.content for r in evidence), names=state["known"])
        result = await broker.lookup(query, private, allow_network=mode == "web")
        if (fx := _FORENSICS.get()) is not None:
            fx["external_evidence"] = {
                "status": result.status,
                "public_query": result.public_query,
                "provider": result.provider,
                "n_snippets": len(result.snippets),
                "enabled": True,
            }
        if not result.usable:
            tap.event(
                "read.external",
                planned=True,
                reason=plan.reason,
                status=result.status,
                kept=0,
                dropped={},
            )
            return context
        snippets = [
            ExternalSnippet(url=sn.url, text=sn.text, title=sn.title) for sn in result.snippets
        ]
        block = external_block(
            snippets,
            read.external_budget_tokens,
            _TokenCounter(),
            config=ExternalConfig(enabled=True, max_snippets=read.external_max_results),
            now=datetime.now(UTC),
        )
        tap.event(
            "read.external",
            planned=True,
            reason=plan.reason,
            status=result.status,
            kept=len(block.lines),
            dropped=dict(block.dropped),
        )
        if block.empty:
            return context
        body = [f"[{block.label}] {block.clause}"]
        body += [
            f"- {ln.title + ': ' if ln.title else ''}{ln.text} ({ln.url})" for ln in block.lines
        ]
        text = chr(10).join(body)
        if evidence:
            rec = eng._lead_record(ns, text, evidence, extra_tags=("ext:public",))
            rec = rec.model_copy(update={"trust": min(rec.trust, block.lines[0].trust)})
        else:
            rec = MemoryRecord(
                namespace=ns,
                memory_type="semantic",
                content=text,
                tags=[constants.LEAD_TAG, "ext:public"],
                trust=block.lines[0].trust,
                source=SourceInfo(role="system", channel="lead", parents=[]),
            ).as_engine_block()
        context.records = [*context.records, rec]
        context.tokens_used += block.tokens
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.external_evidence_failed", namespace=ns, error=str(exc))
    return context


async def _read_overlay(
    eng: Any,
    query: str,
    ns: str,
    context: AssembledContext,
    session_id: str | None,
    *,
    shared: bool = False,
) -> AssembledContext:
    """I59 / I60 / I63 / I64: the read-side attribution layer, after retrieval and before
    the reader. Marks lines with speaker and subject, adds reader notes (nobody in the
    context is about the named person; a named person is not in the store) and the
    user header; records which memories were injected. Never drops a record. All off by
    default; a failure keeps the context as it was."""
    read = eng._config().read
    if shared or not (
        read.owner_check != "off"
        or read.entity_check != "off"
        or read.user_header != "off"
        or read.reinjection_penalty > 0.0
        or (read.query_contract != "off" and "header" in read.query_contract_use)
    ):
        return context
    records = list(context.records)

    def is_evidence(r: MemoryRecord) -> bool:
        return constants.LEAD_TAG not in r.tags and r.source.channel not in ("lead", "persona")

    evid = [i for i, r in enumerate(records) if is_evidence(r)]
    if not evid:
        return context
    try:
        if read.reinjection_penalty > 0.0 and session_id:  # I64
            eng._injections.record(
                ns, session_id, [records[i].record_id for i in evid], read.reinjection_window
            )
        notes: list[str] = []
        audit: dict[str, Any] = {}
        if read.owner_check != "off":
            qp = await eng._question_perspective(ns, query)
            views = [record_view(records[i]) for i in evid]
            tagged = [v if v.annotated else None for v in views]
            verdict = judge(qp, tagged)
            if qp.bound and eng._decider_active("about_target"):
                overrides: dict[int, bool] = {}
                for j in unknown_lines(verdict)[:10]:
                    label = await eng._decided(
                        "about_target", query, records[evid[j]].content, "about"
                    )
                    overrides[j] = label == "about"
                if overrides:
                    verdict = judge(qp, tagged, overrides=overrides)
            if read.owner_check in ("mark", "both"):
                for j, i in enumerate(evid):
                    marker = owner_marker(views[j]) if views[j].annotated else None
                    if marker and not records[i].content.startswith(marker):
                        records[i] = records[i].model_copy(
                            update={"content": f"{marker} {records[i].content}"}
                        )
            if read.owner_check in ("note", "both") and verdict.note:
                notes.append(verdict.note)
            audit["owner"] = {"labels": verdict.labels, "note": verdict.note}
        if read.entity_check != "off":
            names = missing_names(query, await eng._entity_vocabulary(ns))
            text = entity_note(names)
            if text:
                notes.append(text)
            audit["entity_missing"] = names
        parts = [records[i] for i in evid]
        at = min(context.boundary_index, len(records))
        for k, text in enumerate(notes):
            records.insert(at + k, eng._lead_record(ns, text, parts))
        head = (
            user_header(read.perspective_asker or active_asker())
            if read.user_header == "on"
            else None
        )
        if head:
            records.insert(0, eng._lead_record(ns, head, parts))
            context.boundary_index += 1
            audit["user_header"] = head
        answer_line: str | None = None
        if read.query_contract != "off" and "header" in read.query_contract_use:
            contract = await eng._query_contract(query)  # A03
            answer_line = contract_header(contract)
            audit["query_contract"] = contract.as_meta()
            if answer_line:
                records.insert(1 if head else 0, eng._lead_record(ns, answer_line, parts))
                context.boundary_index += 1
                audit["query_contract_header"] = answer_line
        context.records = records
        context.tokens_used += sum(tok(t) for t in [*notes, head or "", answer_line or ""])
        if (fx := _FORENSICS.get()) is not None and audit:
            fx["read_overlay"] = audit
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.overlay_failed", namespace=ns, error=str(exc))
    return context


async def _strip_speaker_names(eng: Any, ns: str, query: str) -> str:
    """``read.lexical_strip_names``: the query without the speaker names of ``ns``
    (the "Speaker:" prefix of its records), for the BM25 leg only. Names are cached
    per namespace and refreshed when the record count changes. A query that would
    be left empty, or any failure, keeps the original text."""
    try:
        records = await eng._records(ns)
        cached = eng._speaker_names.get(ns)
        if cached is None or cached[0] != len(records):
            found: set[str] = set()
            for r in records:
                head, sep, _ = r.content.partition(":")
                word = head.strip()
                if sep and word.isalpha() and word[:1].isupper():
                    found.add(word.lower())
            cached = (len(records), frozenset(found))
            eng._speaker_names[ns] = cached
        names = cached[1]
        if not names:
            return query
        kept = [
            tok
            for tok in query.split()
            if re.sub(r"(?:['\u2019]s)?\W*$", "", tok.strip("\"'(")).lower() not in names
        ]
        if not any(re.search(r"\w", tok) for tok in kept):
            return query
        return " ".join(kept)
    except Exception as exc:  # an enhancer, never a gate
        _log.warning("read.lexical_strip_names_failed", namespace=ns, error=str(exc))
        return query
