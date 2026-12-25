"""TypeSafe's hosted Jev behind the task-level decider port (ADR-104).

``POST /v1/systemone`` with ``model``, ``state`` and one ``noul`` (yes/no) question; the reply
holds P(yes) at ``answers.<name>.noul`` (https://docs.typesafe.ai/api, read 2026-12-25). It gets
the same question and text as the local model and has the same :class:`Decision`.

``remote`` tells the caller that text leaves the machine, so it can apply its privacy limit.
There is no retry: after a failure the caller keeps its safe answer. The text is never logged.
"""

from __future__ import annotations

import math

from memspine.clients.openai_compat import OpenAICompatConnector, OpenAICompatSpec
from memspine.config.schema.model import JevSettings
from memspine.services.decider.decider import TASKS, Decision, _state

__all__ = ["JevDecider"]


class JevDecider:
    decider_id = "jev"
    remote = True

    def __init__(self, settings: JevSettings) -> None:
        self._model = settings.model
        self._connector = OpenAICompatConnector(
            OpenAICompatSpec(
                api_base=settings.api_base,
                api_key_env=settings.api_key_env,
                timeout_s=settings.timeout_s,
                family="typesafe",
            )
        )

    async def decide(self, task: str, question: str, context: str | None = None) -> Decision:
        if task not in TASKS:
            raise KeyError(f"unknown decision task {task!r}")
        spec = TASKS[task]
        reply = await self._connector.request(
            "/v1/systemone",
            {
                "model": self._model,
                "state": _state(spec, question, context),
                "questions": {task: {"type": "noul", "instructions": spec.instructions}},
            },
        )
        answers = reply.get("answers")
        answer = answers.get(task) if isinstance(answers, dict) else None
        p_yes = answer.get("noul") if isinstance(answer, dict) else None
        if (
            isinstance(p_yes, bool)
            or not isinstance(p_yes, int | float)
            or not math.isfinite(p_yes)
            or not 0.0 <= p_yes <= 1.0
        ):
            raise ValueError("Jev returned no probability for the question")
        # ``jev-latest`` moves, so the version that answered is part of the record
        model = reply.get("model")
        return Decision(
            spec.yes if p_yes >= 0.5 else spec.no,
            max(p_yes, 1.0 - p_yes),
            {"p_yes": p_yes},
            task,
            model if isinstance(model, str) and model else self._model,
        )

    async def aclose(self) -> None:
        await self._connector.close()
