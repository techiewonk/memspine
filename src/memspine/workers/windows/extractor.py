"""The one structured model call per window, and reading its reply."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from typing import Any

from memspine.economy import ledger as _costs
from memspine.exceptions import LLMError
from memspine.observability import inspect as insp
from memspine.observability import tap
from memspine.prompts.base import Prompt
from memspine.prompts.layout_language import detect_language
from memspine.prompts.structured import default_partial, window_messages, window_schema
from memspine.services.llm.base import LLMService, lenient_json
from memspine.services.llm.capabilities import schema_options


class PromptWindowExtractor:
    """:class:`WindowExtractor` over the ``window_extract`` prompt and a structured call."""

    def __init__(
        self,
        llm: LLMService,
        prompt: Prompt,
        model: str = "",
        *,
        partial: Callable[[str], str] | None = None,
        use_schema: bool = True,
    ) -> None:
        self._llm = llm
        #: W2-06b (the base prompt layout): ONE call for every requested section (needs ``items``).
        self._partial = partial or default_partial
        self._use_schema = use_schema
        self._schema_rejected = False
        #: FU-GAPS: whole-reply repair re-asks made by the one-call path.
        self.reparse_calls = 0
        self._prompt = prompt
        #: W2-06a (the base extraction envelope): the ``facts`` section is an ``ExtractionItem`` list from the
        #: ``structured`` prompt, returned raw (each item is validated alone by the pipeline).
        self.identity = f"{model}|{prompt.prompt_version}"
        self.identity += "|structured-window"

    async def __call__(
        self, sections: Sequence[str], variables: Mapping[str, object]
    ) -> Mapping[str, Any]:
        options: dict[str, Any] = {"temperature": 0.0}
        if self._prompt.token_budget:
            options["max_tokens"] = self._prompt.token_budget
        return await self._unified_call(sections, variables, options)

    async def _unified_call(
        self, sections: Sequence[str], variables: Mapping[str, object], options: dict[str, Any]
    ) -> Mapping[str, Any]:
        """W2-06b: one chat call for all of ``sections``; the schema goes with it when the provider
        supports it, else the W2-06a validator plus its one repair take over downstream."""
        content = str(variables.get("content", ""))
        batched = int(variables.get("windows", 0) or 0) > 1  # type: ignore[call-overload]
        messages = window_messages(
            sections,
            content,
            str(variables.get("participants", "")),
            int(variables["turn_count"]) if "turn_count" in variables else None,  # type: ignore[call-overload]
            context=str(variables.get("context", "")),
            known=str(variables.get("known", "")),
            batched=batched,
            language=detect_language(content),
            partial=self._partial,
        )
        mode: str = "off"
        extra: dict[str, Any] = {}
        if self._use_schema and not self._schema_rejected:
            mode, extra = schema_options(
                self._llm, window_schema(sections, batched=batched), "window_extract"
            )
        tap.event(
            "write.prompt",
            sections=list(sections),
            known_count=int(variables.get("known_count", 0) or 0),  # type: ignore[call-overload]
            schema_mode=mode,
            batched=batched,
        )
        try:
            reply = await self._llm.chat(messages, **options, **extra)
        except LLMError as exc:
            if not extra or not _SCHEMA_REJECTED.search(str(exc)):
                raise
            # The backend refused the schema: stop sending it, answer this call without it.
            self._schema_rejected = True
            tap.event("write.prompt", sections=list(sections), schema_mode="rejected")
            reply = await self._llm.chat(messages, **options)
        if insp.io_active():  # TI-1: what the model saw and said
            _note_io(messages, reply)
        data = _salvage_sections(_parse_window_reply(reply, sections), sections)
        if data is None:
            # FU-GAPS: the whole reply is unusable: ONE repair re-ask (the reply is echoed back,
            # the model resends it as the JSON object) before the window's sections are dropped.
            self.reparse_calls += 1
            tap.event("write.prompt", sections=list(sections), reparse=True)
            retry = [
                *messages,
                {"role": "assistant", "content": reply[:4000]},
                {
                    "role": "user",
                    "content": "That reply was not a valid JSON object. Reply again with ONLY the "
                    f"JSON object with the keys: {', '.join(sections)}.",
                },
            ]
            try:
                again = await self._llm.chat(
                    retry, **options, **({} if self._schema_rejected else extra)
                )
            except LLMError:
                again = ""
            if insp.io_active():
                insp.io_note(reparse=True, reply_retry=insp.ic(again))
            data = _salvage_sections(_parse_window_reply(again, sections), sections)
        if data is None:
            raise LLMError("structured window reply failed validation: not a JSON object")
        return {name: data[name] for name in sections if name in data}


_SCHEMA_REJECTED = re.compile(r"schema|response_format|grammar|format|unsupported", re.I)


def _note_io(messages: Sequence[Mapping[str, str]], reply: str) -> None:
    """TI-1: hand the rendered prompt and the raw reply of this model call to the window call
    that is capturing them (``write.extract.io``)."""
    rendered = "\n".join(f"[{m.get('role', '')}] {m.get('content', '')}" for m in messages)
    insp.io_note(
        prompt_hash=insp.digest(rendered),
        prompt=insp.ic(rendered),
        reply=insp.ic(reply),
        reply_chars=len(reply),
    )


def _parse_window_reply(reply: str, sections: Sequence[str]) -> dict[str, Any] | None:
    text = reply.strip()
    fence = re.match(r"^```[a-zA-Z0-9_-]*\s*\n(.*?)\n?```\s*$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        data: Any = json.loads(text)
    except ValueError:
        try:
            data = lenient_json(text)
        except Exception:
            return None
    if isinstance(data, list) and tuple(sections) == ("facts",):
        return {"facts": data}
    return data if isinstance(data, dict) and data else None


def _salvage_sections(
    data: dict[str, Any] | None, sections: Sequence[str]
) -> dict[str, Any] | None:
    """FU-GAPS: keep the sections of a parsed reply that are present; a malformed one stays in
    place so the writer fails THAT section closed (``_drop``) and keeps its siblings. A list
    wrapped in an object under its own name is unwrapped. None when no requested section is
    present (the caller re-asks once)."""
    if data is None:
        return None
    out: dict[str, Any] = {}
    for name in sections:
        if name not in data:
            continue
        value = data[name]
        wrapped = isinstance(value, dict) and isinstance(value.get(name), list)
        if name in ("facts", "edges") and wrapped:
            value = value[name]
        out[name] = value
    return out or None


# --- the manager ----------------------------------------------------------------------------


def _cost_scope(namespace: str, layer: str) -> contextlib.AbstractContextManager[None]:
    """W2-12: attribute a window call to its namespace, layer and the ``window_extract`` stage;
    a plain null context when no cost ledger is installed (flag off: nothing changes)."""
    if _costs.installed() is None:
        return nullcontext()
    return _costs.cost_scope(namespace=namespace, layer=layer, stage="window_extract")
