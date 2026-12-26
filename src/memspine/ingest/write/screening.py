"""Checks on a record before it is stored: firewall, redaction, sensitivity, scope."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from memspine.config.schema import FirewallConfig
from memspine.core.inference import (
    INFERRED_CHANNELS,
    INFERRED_TAG,
    classify,
    is_inferred,
    support_count,
    support_tags,
)
from memspine.core.sensitive import sensitive_topics
from memspine.core.sensitivity import (
    GRADE_TAG_PREFIX,
    grade_rank,
    grade_text,
    label_of,
    label_tags,
    passes_gate,
    query_topics,
)
from memspine.observability import tap
from memspine.observability.logging import get_logger
from memspine.read.pipeline import scope_guard
from memspine.store.events import MemoryEvent, fingerprint_payload
from memspine.store.records import MemoryRecord, PiiTier, RecordStatus
from memspine.store.scope import validate_namespace
from memspine.store.visibility_policy import VISIBILITY_PREFIX
from memspine.trust.firewall import FirewallVerdict
from memspine.trust.pipeline import consent as trust_consent
from memspine.trust.pipeline.gates import GATE_HOLD
from memspine.trust.redaction import find_pii, redact
from memspine.trust.visibility import restrict_to_parents

_log = get_logger(__name__)

#: #44: ordering of PII tiers, least to most sensitive.
_PII_RANK = {PiiTier.NONE: 0, PiiTier.LOW: 1, PiiTier.HIGH: 2, PiiTier.REGULATED: 3}


def _codes(reasons: Sequence[str]) -> list[str]:
    """WT-02: firewall reasons reduced to short codes (``size_anomaly(9>5)`` -> ``size_anomaly``)."""
    return [r.split("(", 1)[0] for r in reasons]


def _screen_text(text: str, fw: FirewallConfig) -> tuple[str, list[str]]:
    """``text`` as the write door stores it: secrets masked under ``redact_secrets``,
    PII masked under ``pii: redact``; unchanged when both are off."""
    return redact(
        text, secrets=fw.redact_secrets, pii=fw.pii == "redact", pii_extended=fw.pii_extended
    )


def _static_firewall_reasons(record: MemoryRecord, fw: FirewallConfig) -> list[str]:
    """Content-size and protected-key holds shared by preflight and the write door."""
    if record.source.role in ("operator", "system"):
        return []
    key = f"{record.entity}.{record.attribute}" if record.entity else None
    reasons: list[str] = []
    if fw.max_content_chars is not None and len(record.content) > fw.max_content_chars:
        reasons.append(f"size_anomaly({len(record.content)}>{fw.max_content_chars})")
    if fw.protected_keys and (record.entity in fw.protected_keys or key in fw.protected_keys):
        reasons.append(f"protected_key({key or record.entity})")
    return reasons


async def _screen_derived(
    eng: Any, record: MemoryRecord, trust_cap: list[float]
) -> tuple[MemoryRecord, list[str]]:
    """N2: the write-door firewall for derived content written outside the door.

    ``extract_graph`` and the C3 write pipeline append their own WRITE events
    (their provenance and ladder semantics differ from a caller write), but
    the record passes the same screening first: redaction, trust matrix,
    instruction/anomaly/size/protected-key checks, the parent trust cap and
    principal reputation. Returns the stamped record and, when it is
    quarantined, the firewall reasons (empty otherwise).
    """
    screened, verdict = await eng._screen_write(record, trust_cap)
    return screened, (verdict.reasons if verdict.quarantine else [])


async def _screen_write(
    eng: Any, record: MemoryRecord, trust_cap: list[float] | None
) -> tuple[MemoryRecord, FirewallVerdict]:
    """The firewall half of the write door: the stamped record and its verdict."""
    fw = eng._config().firewall
    record = eng._redact_fields(record, fw)
    record = await eng._govern_write(record)  # I48 / I52 / I53 (all off by default)
    # Memory Firewall gate (E1/M17): every write of every type passes the
    # deterministic trust/anomaly/instruction assessment BEFORE the door.
    if fw.enabled:
        verdict = await eng._assess_write(record)
        extra = _static_firewall_reasons(record, fw)
        if extra:
            verdict = FirewallVerdict(
                trust=verdict.trust,
                instruction_flag=verdict.instruction_flag,
                anomalous=True,
                quarantine=True,
                reasons=[*verdict.reasons, *extra, "quarantined"],
            )
    else:
        # N1 ablation arm: trust scoring only — no flags, anomaly or quarantine.
        verdict = FirewallVerdict(trust=eng._firewall.policy.trust_at_write(record.source))
    if eng._config().consent.enabled:
        # T5-03: may_store. A write the owner has not opted in to (a sensitive or special-category
        # tier with no grant, or a revoked purpose) is held inert, like any other quarantined write.
        await trust_consent.ensure_registry(eng)
        denied = trust_consent.store_denial(eng, record)
        if denied is not None:
            verdict = _held(verdict, [f"consent:{denied}"])
    hold = GATE_HOLD.get()
    if hold is not None and hold[0] == record.record_id:
        # W2-04 gate 3 / T5-03 may_derive: a derived record the gates refused
        verdict = _held(verdict, [f"gate3:{reason}" for reason in hold[1]])
    record = verdict.apply(record)
    if tap.enabled():
        tap.event(
            "write.firewall.verdict",
            id=record.record_id,
            firewall=fw.enabled,
            trust=verdict.trust,
            quarantine=verdict.quarantine,
            anomalous=verdict.anomalous,
            instruction_flag=verdict.instruction_flag,
            reasons=_codes(verdict.reasons),
        )
    hearsay_cap = fw.hearsay_trust_cap
    if (
        hearsay_cap is not None
        and record.trust > hearsay_cap
        and any(t.startswith("rep:") for t in record.tags)
    ):
        # I43: second-hand ("my mom said X") never outranks first-hand; the parent
        # cap below carries it to everything derived from the record.
        record = record.model_copy(update={"trust": hearsay_cap})
    if trust_cap is not None:
        # MTI-D (integrity.enabled): after the firewall has set base trust,
        # never exceed the least-trusted parent's view. Quarantine stays the
        # firewall's decision; admission (read side) enforces the radius.
        capped = eng._integrity().deposit_trust(record.trust, trust_cap)
        record = record.model_copy(update={"trust": capped})
    integrity_cfg = eng._config().integrity
    if integrity_cfg.enabled and integrity_cfg.principal_reputation and record.source.principal:
        factor = await eng.principal_reputation(record.source.principal)
        if factor < 1.0:
            record = record.model_copy(update={"trust": record.trust * factor})
    if INFERRED_TAG in record.tags:  # I48: an inference is never as trusted as a statement
        cap = eng._config().write.inferred_trust_cap
        if record.trust > cap:
            record = record.model_copy(update={"trust": cap})
    return record, verdict


def _held(verdict: FirewallVerdict, reasons: list[str]) -> FirewallVerdict:
    """``verdict`` with ``reasons`` added and the write quarantined (stored inert, never served)."""
    kept = [r for r in verdict.reasons if r != "quarantined"]
    return FirewallVerdict(
        trust=verdict.trust,
        instruction_flag=verdict.instruction_flag,
        anomalous=verdict.anomalous,
        quarantine=True,
        reasons=[*kept, *reasons, "quarantined"],
    )


def _metadata_texts(value: object) -> list[str]:
    """Every string leaf of a caller ``metadata`` bag (keys included), in order."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [t for k, v in value.items() for t in (*_metadata_texts(k), *_metadata_texts(v))]
    if isinstance(value, list | tuple):
        return [t for v in value for t in _metadata_texts(v)]
    return []


#: The message fields that hold text a person wrote.
_INTAKE_TEXT = ("content", "caption", "entity", "attribute", "value")
_SECRET_FIELD = re.compile(
    r"(?i)^(?:.*[_\s-])?(?:passwords?|passwd|passcodes?|passphrase|pwd|secrets?|api[_ -]?keys?|"
    r"(?:access|auth|api|refresh|bearer)[_ -]?tokens?|token|pin|cvv)$"
)


_MAYBE_SECRET = re.compile(r"(?i)^(?:.*[_\s-])?(?:secrets?|token|pin)$")
#: Tags that hold an id of the app: 16 digits there are no card.
_ID_TAG = re.compile(r"^(?:message|session|conversation|idem|window|source|asset)[\w.-]*:")


def screen_message(raw: Any, fw: FirewallConfig) -> Any:
    """ADR-106: one source message as it may be saved. It runs before the message is looked up,
    fingerprinted or put in the intake log, so a masked value is in none of them: even the hash of
    a four-digit code would give the code away."""
    if not isinstance(raw, Mapping) or not (fw.redact_secrets or fw.pii == "redact"):
        return raw
    kinds: list[str] = []
    out = dict(raw)
    for name in _INTAKE_TEXT:
        if isinstance(out.get(name), str):
            out[name], found = _screen_text(out[name], fw)
            kinds.extend(found)
    if isinstance(out.get("metadata"), Mapping):
        out["metadata"] = _screen_metadata(out["metadata"], fw, kinds)
    if isinstance(out.get("sender"), Mapping) and isinstance(out["sender"].get("name"), str):
        name, found = _screen_text(out["sender"]["name"], fw)
        out["sender"] = {**out["sender"], "name": name}
        kinds.extend(found)
    if out.get("attachments"):  # only secrets: a file name may look like a phone number
        only = FirewallConfig(redact_secrets=fw.redact_secrets)
        out["attachments"] = _screen_metadata(out["attachments"], only, kinds)
    if kinds:
        _log.warning("memory.redacted", at="intake", kinds=list(dict.fromkeys(kinds)))
    return out


def _screen_metadata(value: object, fw: FirewallConfig, kinds: list[str]) -> object:
    """ADR-090: the caller ``metadata`` bag gets the content's secret / PII masking; it is
    otherwise stored verbatim and never interpreted."""
    if isinstance(value, str):
        cleaned, found = _screen_text(value, fw)
        kinds.extend(found)
        return cleaned
    if isinstance(value, Mapping):
        return {
            _screen_metadata(k, fw, kinds): _screen_field(k, v, fw, kinds) for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_screen_metadata(v, fw, kinds) for v in value]
    return value


def _screen_field(name: object, value: object, fw: FirewallConfig, kinds: list[str]) -> object:
    """A field called ``password`` holds a secret, whatever its value looks like."""
    if (
        fw.redact_secrets
        and isinstance(name, str)
        and _SECRET_FIELD.match(name)
        and not isinstance(value, bool)
        and value is not None
        and not str(value).startswith("[REDACTED:")
    ):
        if isinstance(value, Mapping):  # "password": {"value": ...}
            return {k: _screen_field(name, v, fw, kinds) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [_screen_field(name, v, fw, kinds) for v in value]
        kinds.append("credential")
        return "[REDACTED:credential]"
    return _screen_metadata(value, fw, kinds)


def screen_keyed(content: str, attribute: str | None, fw: FirewallConfig) -> str:
    """The bare value of a field called ``password``: ``write("Kestrel99", attribute="password")``."""
    bare = content.strip()
    if fw.redact_secrets and attribute and bare and not re.search(r"\s", bare):
        if _MAYBE_SECRET.match(attribute) and not re.search(r"\d|[a-z][A-Z]|[^\w\s]", bare):
            return content  # the fact "secret: chocolate"
        masked = _screen_field(attribute, bare, fw, [])
        return content if masked == bare else str(masked)
    return content


def screen_event(event: MemoryEvent, fw: FirewallConfig) -> MemoryEvent:
    """ADR-106: the last door before the log. Most writers mask earlier, so that caches and intents
    never see a secret; this catches the ones that write a record of their own."""
    if not fw.redact_secrets:
        return event
    only = FirewallConfig(redact_secrets=True)
    payload = dict(event.payload)
    if isinstance(payload.get("reason"), str):
        payload["reason"] = _screen_text(payload["reason"], only)[0]
    if isinstance(payload.get("correction"), Mapping):
        payload["correction"] = _screen_metadata(payload["correction"], only, [])
    snapshot = payload.get("record")
    if isinstance(snapshot, Mapping):
        clean = dict(snapshot)
        for name in ("content", "entity", "attribute"):
            if isinstance(clean.get(name), str):
                clean[name] = _screen_text(clean[name], only)[0]
        if isinstance(clean.get("content"), str):
            clean["content"] = screen_keyed(clean["content"], clean.get("attribute"), only)
        if clean.get("content") != snapshot.get("content") and clean.get("content_fingerprint"):
            clean["content_fingerprint"] = fingerprint_payload({"content": clean["content"]})
        if clean.get("tags"):
            clean["tags"] = [
                tag if _ID_TAG.match(str(tag)) else _screen_text(str(tag), only)[0]
                for tag in clean["tags"]
            ]
        payload["record"] = clean
    if payload == event.payload:
        return event
    _log.warning("memory.redacted", at="event", namespace=event.namespace)
    return event.model_copy(
        update={"payload": payload, "fingerprint": fingerprint_payload(payload)}
    )


def _redact_fields(eng: Any, record: MemoryRecord, fw: FirewallConfig) -> MemoryRecord:
    """B8 secrets + #44 PII pack over every text field, and the PII tier.

    Content, entity, attribute and tags are masked when ``redact_secrets`` or
    ``pii: redact`` is on. ``pii: tag`` leaves the text and adds a
    ``pii:<kind>`` tag per kind found, raising ``pii_tier`` to at least
    ``high``. A record written with no tier takes its memory type's
    ``pii_default_tier`` policy, when one is configured."""
    update: dict[str, object] = {}
    kinds: list[str] = []
    if fw.redact_secrets or fw.pii == "redact":
        content, found = _screen_text(record.content, fw)
        if (bare := screen_keyed(content, record.attribute, fw)) != content:
            content, found = bare, [*found, "credential"]
        if found:
            update["content"] = content
            update["content_fingerprint"] = fingerprint_payload({"content": content})
            kinds.extend(found)
        for name in ("entity", "attribute"):
            value = getattr(record, name)
            if value:
                cleaned, found = _screen_text(value, fw)
                if found:
                    update[name] = cleaned
                    kinds.extend(found)
        tags: list[str] = []
        for tag in record.tags:
            cleaned, found = (tag, []) if _ID_TAG.match(tag) else _screen_text(tag, fw)
            tags.append(cleaned)
            kinds.extend(found)
        if tags != record.tags:
            update["tags"] = tags
        message = record.source.message
        if isinstance(message, Mapping) and message.get("metadata") is not None:
            meta_kinds: list[str] = []
            screened = _screen_metadata(message["metadata"], fw, meta_kinds)
            if meta_kinds:
                kinds.extend(meta_kinds)
                update["source"] = record.source.model_copy(
                    update={"message": {**message, "metadata": screened}}
                )
    if kinds:
        _log.warning(
            "memory.redacted", namespace=record.namespace, kinds=list(dict.fromkeys(kinds))
        )
        record = record.model_copy(update=update)
    update = {}
    tier = record.pii_tier
    if fw.pii == "tag":
        message = record.source.message
        fields = [
            record.content,
            record.entity or "",
            record.attribute or "",
            *record.tags,
            *_metadata_texts(message.get("metadata") if isinstance(message, Mapping) else None),
        ]
        found_pii = list(
            dict.fromkeys(k for text in fields for k in find_pii(text, extended=fw.pii_extended))
        )
        if found_pii:
            marks = [f"pii:{kind}" for kind in found_pii]
            update["tags"] = [*record.tags, *(m for m in marks if m not in record.tags)]
            tier = max(tier, PiiTier.HIGH, key=_PII_RANK.__getitem__)
            _log.warning("memory.pii_tagged", namespace=record.namespace, kinds=found_pii)
    if fw.sensitive_topics:
        # W16 (plan v3.2): GDPR art. 9-style topics are tagged, not masked; the
        # tier raise brings consent / purpose / remote-LLM rules to bear on them.
        topics = sensitive_topics(record.content)
        if topics:
            tagged = update.get("tags")
            current = list(tagged) if isinstance(tagged, list) else list(record.tags)
            marks = [f"sensitive:{topic}" for topic in topics]
            update["tags"] = [*current, *(m for m in marks if m not in current)]
            tier = max(tier, PiiTier.HIGH, key=_PII_RANK.__getitem__)
            _log.info("memory.sensitive_tagged", namespace=record.namespace, topics=topics)
    if tier is PiiTier.NONE:
        default = eng._memory_policy(eng._config(), record.memory_type).get("pii_default_tier")
        if default:
            tier = PiiTier(str(default))
    if tier is not record.pii_tier:
        update["pii_tier"] = tier
    return record.model_copy(update=update) if update else record


async def _grade_sensitivity(eng: Any, content: str, mode: str) -> tuple[str, tuple[str, ...]]:
    """I52: the (grade, categories) of ``content``. The lexicon grades it; under
    ``decider`` the ``sensitivity`` task may raise an ungraded text to ``medium`` (category
    ``other``) when it is sure. It never lowers a grade, and a failure keeps the lexicon."""
    label = grade_text(content)
    if mode != "decider" or label.grade != "none":
        return label.grade, label.categories
    from memspine.providers.decider import read_decider_min_confidence

    floor = read_decider_min_confidence(eng._config())
    try:
        decision = await eng._decider_adapter().decide("sensitivity", content[:2000], None)
        if (
            decision.label == "sensitive"
            and decision.confidence is not None
            and decision.confidence >= floor
        ):
            return "medium", ("other",)
    except Exception as exc:  # an enhancer, never a gate; log the class, not the text
        _log.warning("write.sensitivity_decider_failed", error=type(exc).__name__)
    return label.grade, label.categories


async def _govern_write(eng: Any, record: MemoryRecord) -> MemoryRecord:
    """I48 / I52 / I53: the write-time labels. Every key is off by default (unchanged)."""
    wc = eng._config().write
    if (
        wc.sensitivity == "off"
        and wc.participants == "off"
        and wc.inferred == "off"
        and not (record.source.parents and scope_guard.audience_inherited(eng))
    ):
        return record
    tags = list(record.tags)
    update: dict[str, Any] = {}
    strict = scope_guard.audience_inherited(eng)  # F1: a derived record is never more visible
    if wc.sensitivity != "off" and not any(t.startswith(GRADE_TAG_PREFIX) for t in tags):
        grade, categories = await eng._grade_sensitivity(record.content, wc.sensitivity)
        if grade != "none":
            tags.extend(t for t in label_tags((grade, categories)) if t not in tags)
            if grade == "high" and _PII_RANK[record.pii_tier] < _PII_RANK[PiiTier.HIGH]:
                update["pii_tier"] = PiiTier.HIGH
            _log.info(  # label and category only, never the text
                "memory.sensitivity_graded",
                namespace=record.namespace,
                grade=grade,
                categories=list(categories),
            )
    parents: list[MemoryRecord] = []
    if record.source.parents and (wc.participants != "off" or wc.inferred != "off" or strict):
        storage = eng._require_started()
        got = [await storage.get_record(p) for p in record.source.parents]
        parents = [p for p in got if p is not None and p.namespace == record.namespace]
    if parents and (strict or wc.participants != "off"):
        inherited = restrict_to_parents(record.model_copy(update={"tags": tags}), parents)
        if strict:
            tags = list(inherited.tags)
            update["axes"] = inherited.axes
        else:
            if not record.axes.participants:
                update["axes"] = inherited.axes
            if not any(t.startswith(VISIBILITY_PREFIX) for t in tags):
                tags.extend(t for t in inherited.tags if t.startswith(VISIBILITY_PREFIX))
    if wc.inferred != "off" and INFERRED_TAG not in tags:
        marked = eng._mark_inferred(record, parents, wc)
        if marked is not None:
            tags.extend(t for t in marked if t not in tags)
            _log.info("memory.inferred_tagged", namespace=record.namespace)
    if tags != record.tags:
        update["tags"] = tags
    return record.model_copy(update=update) if update else record


def _mark_inferred(
    record: MemoryRecord, parents: Sequence[MemoryRecord], wc: Any
) -> list[str] | None:
    """I48: the tags of an engine-derived record that states something no user turn
    does, else None (a stated or non-derived record is left alone)."""
    derived = record.source.channel in INFERRED_CHANNELS or (
        record.source.role == "assistant" and bool(parents)
    )
    if not derived or record.memory_type == "episodic":
        return None
    inferred, support = classify(
        record.content,
        [(p.record_id, p.source.role, p.content) for p in parents],
        explicit_overlap=wc.inferred_explicit_overlap,
        support_overlap=wc.inferred_support_overlap,
    )
    return [INFERRED_TAG, *support_tags(support)] if inferred else None


async def review_inferred(
    eng: Any, namespace: str = "default", *, include_supported: bool = False
) -> list[MemoryRecord]:
    """I48: the review list. Live records tagged ``src:inferred`` that have fewer than
    ``read.inferred_min_support`` distinct supporting user turns (all inferred records
    with ``include_supported``), lowest support first."""
    ns = validate_namespace(namespace)
    need = eng._config().read.inferred_min_support
    out = [
        r
        for r in await eng._records(ns)
        if is_inferred(r.tags)
        and r.status is RecordStatus.ACTIVATED
        and not r.quarantined
        and (include_supported or support_count(r.tags) < need)
    ]
    return sorted(out, key=lambda r: (support_count(r.tags), r.recorded_at))


async def _sensitivity_scope_open(eng: Any, query: str) -> bool:
    """I52 (``read.sensitivity_gate: decider``): is the message about the user's own
    sensitive details? Only a sure ``about`` answer opens the gate; anything else keeps it."""
    from memspine.providers.decider import read_decider_slot

    if read_decider_slot(eng._config()) is None:
        return False
    return await eng._decided("sensitivity_scope", query, None, "not_about") == "about"  # type: ignore[no-any-return]  # CI-GREEN: pre-existing typing debt


async def _scope_check(eng: Any, query: str) -> Callable[[MemoryRecord], bool] | None:
    """I48 / I52: the per-record read predicate for ``query``, or None when both gates are
    off. Sensitive records need a topic, subject or word match with the question
    (:func:`~memspine.core.sensitivity.passes_gate`); inferred ones need their support."""
    read = eng._config().read
    sens = read.sensitivity_gate != "off"
    infer = read.inferred_gate != "off"
    if not (sens or infer):
        return None
    topics = query_topics(query) if sens else frozenset()
    opened = (
        sens
        and read.sensitivity_gate == "decider"
        and not topics
        and await eng._sensitivity_scope_open(query)
    )
    need = read.inferred_min_support

    def check(record: MemoryRecord) -> bool:
        if sens and not opened:
            label = label_of(record.tags)
            if grade_rank(label.grade) >= 2 and not passes_gate(
                label, record.content, record.entity, query, topics
            ):
                return False
        return not (infer and is_inferred(record.tags) and support_count(record.tags) < need)

    return check
