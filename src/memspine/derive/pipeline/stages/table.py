"""Derive: the name to pipeline table runners register from (F-15)."""

from __future__ import annotations

from memspine.derive.pipeline.stages.context import Pipeline
from memspine.derive.pipeline.stages.information.mining import mine_facts, project_facts
from memspine.derive.pipeline.stages.information.predict import predict_calibrate
from memspine.derive.pipeline.stages.knowledge.communities import reorganize
from memspine.derive.pipeline.stages.knowledge.consolidate import consolidate
from memspine.derive.pipeline.stages.knowledge.edge_compiler import compile_graph_edges
from memspine.derive.pipeline.stages.knowledge.entity_summaries import summarize_entities
from memspine.derive.pipeline.stages.knowledge.extract_graph import extract_graph
from memspine.derive.pipeline.stages.knowledge.histories import histories
from memspine.derive.pipeline.stages.knowledge.reconcile import reconcile
from memspine.derive.pipeline.stages.knowledge.rule_edges import rule_edges
from memspine.derive.pipeline.stages.upkeep.erasure_rederive import erasure_rederive
from memspine.derive.pipeline.stages.upkeep.maintenance import (
    compress,
    decay_sweep,
    session_lifecycle,
    sleep_compute,
)
from memspine.derive.pipeline.stages.upkeep.retention import event_log_prune, retention_expire
from memspine.derive.pipeline.stages.upkeep.watches import check_watches
from memspine.derive.pipeline.stages.wisdom.anticipate import anticipate
from memspine.derive.pipeline.stages.wisdom.patterns import pattern_observations
from memspine.derive.pipeline.stages.wisdom.reflect import reflect_profile
from memspine.derive.pipeline.stages.wisdom.standing import standing_answers

#: Name -> pipeline. Runners register from this table; the M11-adjacent names
#: are stable identifiers used in schedules and dead-letter reporting.
PIPELINES: dict[str, Pipeline] = {
    "retention_expire": retention_expire,
    "erasure_rederive": erasure_rederive,
    "consolidate": consolidate,
    "reorganize": reorganize,
    "extract_graph": extract_graph,
    "rule_edges": rule_edges,
    "reconcile": reconcile,
    "histories": histories,
    "compile_edges": compile_graph_edges,
    "summarize_entities": summarize_entities,
    "mine_facts": mine_facts,
    "project_facts": project_facts,
    "predict_calibrate": predict_calibrate,
    "anticipate": anticipate,
    "reflect_profile": reflect_profile,
    "pattern_observations": pattern_observations,
    "standing_answers": standing_answers,
    "check_watches": check_watches,
    "session_lifecycle": session_lifecycle,
    "decay_sweep": decay_sweep,
    "compress": compress,
    "sleep_compute": sleep_compute,
    "event_log_prune": event_log_prune,
}
