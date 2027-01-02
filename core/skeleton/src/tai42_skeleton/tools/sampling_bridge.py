"""Bridge FastMCP sampling (``ctx.sample()``) onto the platform's own LLM.

A tool calling ``ctx.sample()`` asks the CALLER's LLM. When the caller advertises
sampling that path is used natively; when it does not (an in-process agent /
webhook / scheduled backend) the call would dead-end. This bridge falls back to
the platform's own configured LLM (the
generic ``tai42_kit`` LLM helper). The fallback is EXPLICIT and LOGGED — never a
silent substitution.

Scope: a single-shot text completion (system prompt + messages -> text). Tool
loops and structured ``result_type`` sampling are a caller-LLM capability the
platform fallback does not reproduce, so they raise loudly rather than being
silently degraded to a plain completion. An assistant message that says nothing
is left out of the sample.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from mcp.types import SamplingMessage, TextContent
from tai42_kit.llm.middleware.empty_answer import without_empty_answers
from tai42_kit.llm.run_trace import bind_run_trace
from tai42_kit.monitoring import resolve_trace_context

from tai42_skeleton.tools.sampling_settings import sampling_settings

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

logger = logging.getLogger(__name__)


async def platform_llm(*, max_tokens: int, temperature: float | None) -> BaseChatModel:
    """The platform's own configured default chat model — the sampling fallback — limited to one sample's settings.

    ``max_tokens`` and a given ``temperature`` are settings of the build, since the build alone knows each
    provider's name for them.
    """
    from tai42_kit.llm.call_model import chat_model_for_call

    given: dict[str, Any] = {"max_tokens": max_tokens}
    if temperature is not None:
        given["temperature"] = temperature
    _, llm = await chat_model_for_call(None, given)
    return llm


def _to_langchain_messages(
    messages: str | Sequence[str | SamplingMessage],
    system_prompt: str | None,
) -> list[AnyMessage]:
    lc: list[AnyMessage] = []
    if system_prompt:
        lc.append(SystemMessage(content=system_prompt))
    items: Sequence[str | SamplingMessage] = [messages] if isinstance(messages, str) else messages
    for item in items:
        if isinstance(item, str):
            lc.append(HumanMessage(content=item))
            continue
        # SamplingMessage: text content only (the platform fallback is a text
        # completion). A non-text content block cannot be forwarded to the
        # generic chat model, so it raises rather than being dropped.
        content = item.content
        if not isinstance(content, TextContent):
            raise ValueError(  # noqa: TRY004 - the message is well typed; its content is a value this fallback cannot forward
                f"sampling fallback supports text content only; got {type(content).__name__} "
                "in a SamplingMessage — the platform LLM fallback cannot forward it."
            )
        lc.append(AIMessage(content=content.text) if item.role == "assistant" else HumanMessage(content=content.text))
    return without_empty_answers(lc) or lc


def _answer_text(content: str | list[Any]) -> str:
    """The text of a model's answer, given as a string or as text blocks; any other block is refused.

    A non-text block cannot stand in for the plain-text sample the caller expects.
    """
    if isinstance(content, str):
        return content
    texts: list[str] = []
    for block in content:
        if isinstance(block, str):
            texts.append(block)
        elif block.get("type") == "text":
            texts.append(block["text"])
        else:
            raise TypeError(f"platform LLM returned non-text content ({block.get('type')}) for a text sample")
    return "".join(texts)


async def platform_sample(
    messages: str | Sequence[str | SamplingMessage],
    *,
    system_prompt: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    tools: Any = None,
    result_type: Any = None,
) -> str:
    """Run a single-shot completion on the platform LLM and return the text.

    Logged as an explicit fallback so it is never a silent substitution for the
    caller's model. ``tools`` / ``result_type`` are caller-LLM capabilities the
    fallback does not reproduce, so they raise rather than silently degrade.

    ``max_tokens`` is bounded by ``TAI_SAMPLING_MAX_TOKENS_PER_CALL``: a caller
    passing none gets the cap as the default; a caller asking for more is refused
    loudly (never silently clamped). Any delegate with no invocation scope of its
    own (a single downstream sample per call) inherits this token cap here — it
    has no per-invocation call budget.
    """
    if tools:
        raise NotImplementedError(
            "sampling fallback to the platform LLM does not support a tool loop; "
            "only a caller that advertises sampling can run tools through ctx.sample()."
        )
    if result_type is not None:
        raise NotImplementedError(
            "sampling fallback to the platform LLM does not support structured result_type; "
            "only a caller that advertises sampling can return a structured sample."
        )

    cap = sampling_settings().max_tokens_per_call
    if max_tokens is None:
        max_tokens = cap
    elif max_tokens > cap:
        raise ValueError(
            f"sampling fallback max_tokens {max_tokens} exceeds the platform cap {cap} "
            "(TAI_SAMPLING_MAX_TOKENS_PER_CALL)"
        )

    model = await platform_llm(max_tokens=max_tokens, temperature=temperature)

    logger.info("ctx.sample(): caller advertised no sampling capability — falling back to the platform LLM")
    # Bound like every chat-model call: its usage reaches the dispatch, its record the run's lineage.
    config: Any = bind_run_trace(None, resolve_trace_context())
    result = await model.ainvoke(_to_langchain_messages(messages, system_prompt), config)
    return _answer_text(result.content)
