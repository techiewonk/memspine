"""W1: call 1 of the adaptive-window write (``write.window_extract``).

``docs/ENGINE_COMPARISON_AND_WRITE_PATH_DESIGN.html`` ("Decided design"): a store's turns are
cut into adaptive windows (:mod:`memspine.core.window`) and ONE structured ``window_extract``
call per window yields independent per-layer sections:

* ``facts``: atomic, dated, grounded facts (a verbatim ``span`` of a cited turn), deposited as
  semantic ``atomic_fact`` records through the mined-fact door (``parents`` = the cited turns,
  so the forget cascade, the firewall, the trust cap and the I72 liveness re-check all apply);
* ``edges``: typed entity relationships, handed to the sleep stage ``extract_graph`` (call 3),
  which resolves, invalidates and summarises them like its own extraction;
* ``episode``: a narrative fragment of the window, citing its turns.

Each section is validated on its own and fails closed alone: a malformed section is dropped and
counted, the others still land. Split mode turns the one call into two (facts+edges / episode)
when the JSON of the combined call keeps failing. Calls are cached by the window's text, so a
re-run on the same history is free.

Plain async step functions and one small manager; no runner imports (D-17). Nothing here reads
gold or a benchmark; the topic level is the store's own (see :class:`~memspine.core.window.
WindowSegmenter`).
"""

from __future__ import annotations

from memspine.workers.windows.audiences import AudiencePart
from memspine.workers.windows.deposit import DepositPart
from memspine.workers.windows.drafts import DraftPart
from memspine.workers.windows.extractor import PromptWindowExtractor
from memspine.workers.windows.forget import ForgetPart
from memspine.workers.windows.jobs import JobsPart
from memspine.workers.windows.lifecycle import LifecyclePart
from memspine.workers.windows.prepare import PreparePart
from memspine.workers.windows.queue import QueuePart
from memspine.workers.windows.resolve import ResolvePart
from memspine.workers.windows.sections import (
    SECTION_MODES,
    build_transcript,
    split_batch_episodes,
    split_batch_section,
    validate_edges,
    validate_episode,
)
from memspine.workers.windows.status import StatusPart
from memspine.workers.windows.types import (
    DISCOVERY_STAGE,
    WINDOW_STAGE,
    EnvelopeWrite,
    WindowCallFailed,
    WindowExtractor,
)

__all__ = [
    "DISCOVERY_STAGE",
    "SECTION_MODES",
    "WINDOW_STAGE",
    "EnvelopeWrite",
    "PromptWindowExtractor",
    "WindowCallFailed",
    "WindowExtractor",
    "WindowPipeline",
    "build_transcript",
    "split_batch_episodes",
    "split_batch_section",
    "validate_edges",
    "validate_episode",
]


class WindowPipeline(
    DraftPart,
    QueuePart,
    LifecyclePart,
    StatusPart,
    JobsPart,
    ForgetPart,
    PreparePart,
    AudiencePart,
    ResolvePart,
    DepositPart,
):
    """The window manager of one engine: buffers turns into windows, runs call 1 per window
    (async in live mode, at ``flush`` in batch mode), counts everything (G-W13)."""
