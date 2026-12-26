"""Controlled rebuild and activation of owned projection generations."""

from __future__ import annotations

from memspine.providers.switching.active_routes import verified_active_projection_routes
from memspine.providers.switching.models import (
    CleanupEvidence,
    GenerationStatus,
    ProjectionGeneration,
    ProjectionSwitchStore,
    ProjectionVerificationEvidence,
    ReplayBatch,
    SourceSnapshot,
    _projector_for_service,
    graph_route_from_certificate,
)
from memspine.providers.switching.sql_store import SqlProjectionSwitchStore
from memspine.providers.switching.strategy import ProjectionSwitchStrategy
from memspine.providers.switching.switcher import ProjectionSwitcher

__all__ = [
    "CleanupEvidence",
    "GenerationStatus",
    "ProjectionGeneration",
    "ProjectionSwitchStore",
    "ProjectionSwitchStrategy",
    "ProjectionSwitcher",
    "ProjectionVerificationEvidence",
    "ReplayBatch",
    "SourceSnapshot",
    "SqlProjectionSwitchStore",
    "_projector_for_service",
    "graph_route_from_certificate",
    "verified_active_projection_routes",
]
