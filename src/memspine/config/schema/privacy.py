"""Config area: privacy (F-07 split of the former ``config/schema.py``)."""

from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field, field_validator

from memspine.config.schema.base import ConfigModel
from memspine.semantics.sensitivity import SENSITIVITY_LABELS, SensitivityLabel


class RetentionClassConfig(ConfigModel):
    """#48: one retention class. Records of a namespace matching ``namespace`` (a
    glob, ``*`` = any) and of ``memory_type`` (None = any type) expire ``ttl_days``
    after they were recorded."""

    model_config = ConfigDict(extra="forbid")

    namespace: str = "*"
    memory_type: str | None = None
    ttl_days: float = Field(gt=0.0)


class RetentionConfig(ConfigModel):
    """#48 retention classes (storage limitation). ``classes`` is checked in order;
    the first class that matches a record sets its TTL. A sleep-cycle stage
    hard-forgets expired records through the ordinary forget path, so legal holds
    and the per-type ``retention`` policy's ``may_delete`` are respected. Empty
    (default): no stage runs and nothing expires."""

    model_config = ConfigDict(extra="forbid")

    classes: list[RetentionClassConfig] = Field(default_factory=list)
    #: T5-05: a named LIB-41 template (assistant, coding, ephemeral, multi_agent, regulated)
    #: whose classes apply besides ``classes``. None: ``classes`` only.
    profile: Literal["assistant", "coding", "ephemeral", "multi_agent", "regulated"] | None = None
    #: RM-52: explicit, opt-in maximum lifetime for canonical registry-typed claims.
    #: A registry label selects a cap; it never grants deletion authority by itself.
    semantic_caps: dict[SensitivityLabel, int] = Field(default_factory=dict)

    @field_validator("semantic_caps", mode="before")
    @classmethod
    def _strict_semantic_caps(cls, value: object) -> object:
        if not isinstance(value, dict):
            raise ValueError("semantic_caps must be a mapping")
        for label, days in value.items():
            if label not in SENSITIVITY_LABELS or not isinstance(label, str):
                raise ValueError(f"unknown semantic retention label: {label!r}")
            if type(days) is not int or days <= 0:
                raise ValueError("semantic_caps days must be positive integers")
        return value


class AuditConfig(ConfigModel):
    """#49 durable audit, opt-in.

    - ``reads``: every ``search`` / ``assemble`` / ``read`` / ``retrieve`` /
      ``shared_search`` / ``export`` appends a ``memory.read_audit`` event (principal,
      namespace, returned record ids, purpose, time).
    - ``actions``: ``forget``, ``correct``, retention expiry and export append a
      ``memory.audit`` event with the actor and the reason.

    Both kinds carry a hash chain (each event stores the previous event's hash);
    ``Engine.audit_chain_ok()`` validates it. No projector reads them.
    """

    model_config = ConfigDict(extra="forbid")

    reads: bool = False
    actions: bool = False


class PrivacyConfig(ConfigModel):
    """T5-04 erasure planning (LIB-09), opt-in.

    - ``erasure``: a hard forget plans over the lineage graph (the lineage table under
      ``write.lineage_table``, else ``source.parents``). The erased record is removed; each
      dependant is kept, hidden for re-derivation, unbound, or re-run by its lineage role. Erased
      and hidden ids are invisible at once (every read revalidates, POL-1); a content-free manifest
      (ids and the erasure generation) is stored; a tracked purge job clears vectors, the lexical
      index, the graph and the caches; re-derivation work is queued for the offline runner.
      ``cascade`` is ignored while on: the plan decides the dependants.
    - ``erasure_redact_hidden`` (FX-EX1A, finding F2; needs ``erasure``): the minimal safe
      version of "re-derive hidden dependants". Re-derivation is not implemented, so a hidden
      dependant keeps its row and its WRITE events (the erased text on disk, never served). On:
      each hidden dependant is hard-forgotten instead (row, log payloads, indexes, caches), and its
      queue entry is marked ``dropped_no_rederive`` (not consumed by the offline runner). Off
      (default, ADR-095 amendment 2026-11-02): a dependant with a live source left stays hidden
      and queued; one whose every source is gone is still redacted the same way (an id-only
      tombstone stays in the manifest, the queue and its lineage edges).
    - ``erasure_rederive`` (FU-ERASE; needs ``erasure``, no effect on dependants that
      ``erasure_redact_hidden`` already dropped): the sleep stage ``erasure_rederive`` consumes
      the queue. A hidden dependant that is a session or community summary or a mined fact is
      re-run over its remaining live parents (the bound ``summarize`` / ``extract`` role, outside
      the namespace lock); the new version is written through the derived-write door with only
      live parents, and the hidden old row is hard-forgotten (content purged) and released. A
      dependant with no live parent left, or of a kind that cannot be re-derived, is
      hard-forgotten and marked ``dropped_no_rederive``. On by default (owner, 2026-12-25); the
      old text leaves the disk at the next sleep. Off: the queue waits for
      ``Engine.erasure_release``.
    """

    model_config = ConfigDict(extra="forbid")

    erasure_redact_hidden: bool = False
    erasure_rederive: bool = True


class ConsentConfig(ConfigModel):
    """#50 purpose limitation and the remote-LLM gate, opt-in.

    - ``enforce``: a read returns only records whose purpose set (``consent_tags``,
      set by ``write(..., purposes=[...])``) allows the read's ``purpose``. A record
      with ``*`` allows every purpose. A read without a purpose sees only untagged
      records.
    - ``untagged``: whether records with no purpose are visible to every read
      (``allow``) or to none (``deny``) while ``enforce`` is on.
    - ``remote_llm_max_tier``: text of records whose ``pii_tier`` is above this tier
      is withheld from every prompt sent to a remote LLM provider. None = off.
    - ``local_hosts``: extra ``api_base`` host names that count as local.
    """

    model_config = ConfigDict(extra="forbid")

    #: T5-03 (LIB-18, G-10, G-11): privacy tiers, a consent registry with a
    #: generation, purpose narrowing and a per-subject do-not-derive switch.
    #: On, the read gate, the write door and the derived-write door use
    #: ``trust.consent`` (``may_read`` / ``may_store`` / ``may_derive``) instead of
    #: the ``consent_tags`` membership test, and implies ``enforce``. Sensitive and
    #: special-category records (``pii_tier`` high / regulated) are default-deny
    #: until the owner grants a purpose. The registry generation joins the read
    #: cache key. Off: unchanged.
    enabled: bool = False
    untagged: Literal["allow", "deny"] = "allow"
    remote_llm_max_tier: Literal["none", "low", "high", "regulated"] | None = None
    local_hosts: list[str] = Field(default_factory=list)
