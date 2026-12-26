"""Retrieval legs and overlays of the read path, by what they search (F-10a, RM-212)."""

from __future__ import annotations

from memspine.read.pipeline.legs.base import (
    _cluster_legs,
    _encoder,
    _encoder_legs,
    _entity_leg,
    _evict_from_encoder,
    _leg_weights_for,
    _lexical_leg,
    _maxsim_leg,
    _metadata_legs,
    _person_time_leg,
    _probe_legs,
    _vector_leg,
    registry_base_legs,
)
from memspine.read.pipeline.legs.graph import (
    _admitted_edge_sources,
    _edge_sources,
    _fetch_records,
    _graph_admit,
    _graph_leg_edges,
    _graph_node_legs,
    _graph_seeds,
    _graph_walk,
)
from memspine.read.pipeline.legs.graph_rerank import _causal_walk, _community_gate, _graph_rerank
from memspine.read.pipeline.legs.overlays import (
    _asset_overlay,
    _external_overlay,
    _read_overlay,
    _strip_speaker_names,
)
from memspine.read.pipeline.legs.session import (
    _anchor_legs,
    _bridge_gate,
    _bridge_leg,
    _session_leg,
    _speaker_vote_leg,
    _with_session_neighbours,
)

__all__ = [
    "_admitted_edge_sources",
    "_anchor_legs",
    "_asset_overlay",
    "_bridge_gate",
    "_bridge_leg",
    "_causal_walk",
    "_cluster_legs",
    "_community_gate",
    "_edge_sources",
    "_encoder",
    "_encoder_legs",
    "_entity_leg",
    "_evict_from_encoder",
    "_external_overlay",
    "_fetch_records",
    "_graph_admit",
    "_graph_leg_edges",
    "_graph_node_legs",
    "_graph_rerank",
    "_graph_seeds",
    "_graph_walk",
    "_leg_weights_for",
    "_lexical_leg",
    "_maxsim_leg",
    "_metadata_legs",
    "_person_time_leg",
    "_probe_legs",
    "_read_overlay",
    "_session_leg",
    "_speaker_vote_leg",
    "_strip_speaker_names",
    "_vector_leg",
    "_with_session_neighbours",
    "registry_base_legs",
]
