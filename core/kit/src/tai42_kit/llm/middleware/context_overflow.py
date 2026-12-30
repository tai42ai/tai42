"""Context-overflow middlewares that keep an agent's message history within the model's token budget."""

import json
from collections.abc import Sequence
from copy import deepcopy
from functools import partial
from typing import Any, cast
from uuid import uuid4

from langchain.agents.middleware import (
    AgentMiddleware,
    AgentState,
    ContextEditingMiddleware,
    SummarizationMiddleware,
)
from langchain.agents.middleware.context_editing import ClearToolUsesEdit, ContextEdit
from langchain.agents.middleware.summarization import DEFAULT_SUMMARY_PROMPT, _summary_config
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langchain_core.messages.utils import trim_messages
from langgraph.graph.message import Messages, add_messages
from langgraph.runtime import Runtime
from tai42_contract.secrets import mask_secrets

from tai42_kit.llm.middleware.trimming import TrimmingMiddleware, count_history_tokens
from tai42_kit.llm.monitoring_callbacks import declared_chain_payload
from tai42_kit.llm.recorded_calls import RecordedToolCalls
from tai42_kit.llm.settings import (
    ContextEditingSettings,
    ContextOverflowEffective,
)
from tai42_kit.utils.render import render_templated_text

# Fixed execution order when several strategies are composed: reclaim tokens
# with cheap structural edits first, then fall back to LLM summarization.
_METHOD_ORDER = {"context_editing": 0, "summarization": 1, "trimming": 2}


# The one mark of a summary prompt: where the conversation goes.
_MESSAGES_MARK = "{messages}"

_CUT_MARK = " [cut]"

# Below what the token count takes a token for, so a message cut by it fits.
_CHARS_PER_TOKEN = 3


def _with_messages_mark(prompt: str) -> str:
    """``prompt`` as the format string the library fills: its messages mark, added at its end where it has none, alone.

    Every other brace of it stays text.
    """
    if _MESSAGES_MARK not in prompt:
        prompt = f"{prompt}\n\n{_MESSAGES_MARK}"
    return _MESSAGES_MARK.join(part.replace("{", "{{").replace("}", "}}") for part in prompt.split(_MESSAGES_MARK))


def _clearing_edit(settings: ContextEditingSettings) -> ClearToolUsesEdit:
    return ClearToolUsesEdit(
        trigger=settings.trigger_tokens,
        keep=settings.keep_tool_results,
        clear_at_least=settings.clear_at_least,
        clear_tool_inputs=settings.clear_tool_inputs,
        exclude_tools=tuple(settings.exclude_tools),
    )


def _cleared(messages: Sequence[AnyMessage], edits: Sequence[ContextEdit]) -> list[AnyMessage]:
    """A copy of ``messages`` with ``edits`` applied."""
    edited = deepcopy(list(messages))
    for edit in edits:
        edit.apply(edited, count_tokens=count_history_tokens)
    return edited


def _text_with_calls(message: AnyMessage) -> str:
    """The text of ``message`` with its tool calls after it."""
    if not isinstance(message, AIMessage) or not message.tool_calls:
        return message.text
    calls = [{"name": call["name"], "args": call["args"]} for call in message.tool_calls]
    return f"{message.text}{json.dumps(calls, ensure_ascii=False, default=str)}"


class HistorySummarizationMiddleware(SummarizationMiddleware):
    """The library's summarization, triggered by the size of the messages the model is sent.

    That size is counted over the messages themselves, never read from the use a provider reported, and after
    ``clearing``, the edits that clear old tool results for each request: the history is summarized only where they
    leave it at the trigger or over. What a summary is written from always holds the question: a message larger than the
    whole budget is cut to fit beside the others, and where the steps since the last human message fill the budget,
    that message stands before the last of them.

    The model is sent the tool calls as they are; the records of the call hold them as ``tool_calls`` does.
    """

    def __init__(
        self,
        model: BaseChatModel,
        *,
        trigger_tokens: int,
        keep_messages: int,
        budget: int,
        summary_prompt: str | None,
        clearing: Sequence[ContextEdit] = (),
        tool_calls: RecordedToolCalls | None = None,
    ) -> None:
        """Summarize through ``model``, keeping the last ``keep_messages``, from at most ``budget`` tokens."""
        super().__init__(
            model,
            trigger=("tokens", trigger_tokens),
            keep=("messages", keep_messages),
            trim_tokens_to_summarize=budget,
            summary_prompt=DEFAULT_SUMMARY_PROMPT if summary_prompt is None else _with_messages_mark(summary_prompt),
        )
        # The library's count for the model, without its scaling by the use a provider reported.
        self.token_counter = partial(count_history_tokens, count=self._partial_token_counter)
        self._trigger_tokens = trigger_tokens
        self._budget = budget
        self._clearing = tuple(clearing)
        self._tool_calls = tool_calls or RecordedToolCalls()

    async def abefore_model(self, state: AgentState[Any], runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Summarize the history where what the model would be sent of it reaches the trigger."""
        if self.token_counter(state["messages"]) < self._trigger_tokens:
            return None
        if self._clearing and self.token_counter(_cleared(state["messages"], self._clearing)) < self._trigger_tokens:
            return None
        return await super().abefore_model(state, runtime)

    async def _acreate_summary(self, messages_to_summarize: list[AnyMessage]) -> str:
        """The summary of ``messages_to_summarize``, each call for it recorded with the tool calls' secrets masked."""
        fitting = self._with_large_ones_cut(messages_to_summarize)
        kept = self._within_budget(fitting)
        if not kept:
            return await super()._acreate_summary(messages_to_summarize)
        cut = {
            message.id: message
            for message, short in zip(messages_to_summarize, fitting, strict=True)
            if short is not message and isinstance(message, AIMessage)
        }
        recorded = [
            self._cut_as_recorded(message, cut[message.id]) if message.id in cut else self._masked(message)
            for message in kept
        ]
        try:
            answer = await self._ask(self._format_summary_prompt(kept), self._format_summary_prompt(recorded))
        except ContextOverflowError:
            smaller = self._overflow_retry_prompt(kept)
            if smaller is None:
                raise
            answer = await self._ask(smaller, self._overflow_retry_prompt(recorded))
        return answer.text.strip()

    async def _ask(self, prompt: str, recorded: str | None) -> AIMessage:
        """The model's answer to ``prompt``, which every record of the call holds as ``recorded``."""
        run_id = uuid4()
        with declared_chain_payload(run_id, lambda value: recorded if value == prompt else value):
            return await self._summary_model.ainvoke(prompt, config={**_summary_config(), "run_id": run_id})

    def _cut_as_recorded(self, short: AnyMessage, whole: AIMessage) -> AnyMessage:
        """``short``, which ``whole`` was cut to, as a record holds it: masked first, then cut at the same length."""
        masked = self._masked(whole)
        text = f"{_text_with_calls(masked)[: len(short.text) - len(_CUT_MARK)]}{_CUT_MARK}"
        return short.model_copy(update={"content": text, "additional_kwargs": masked.additional_kwargs})

    def _masked(self, message: AnyMessage) -> AnyMessage:
        recorded = self._tool_calls.within(message)
        if recorded is message:
            return message
        masked = {"content": mask_secrets(recorded.content), "tool_calls": mask_secrets(recorded.tool_calls)}
        return recorded.model_copy(update=masked)

    def _trim_messages_for_summary(self, messages: list[AnyMessage]) -> list[AnyMessage]:
        """What of ``messages`` the summary is written from, within the budget."""
        return self._within_budget(self._with_large_ones_cut(messages))

    def _within_budget(self, fitting: list[AnyMessage]) -> list[AnyMessage]:
        """What of ``fitting``, none of them over the budget alone, the summary is written from."""
        kept = super()._trim_messages_for_summary(fitting)
        asked = next((n for n in reversed(range(len(fitting))) if isinstance(fitting[n], HumanMessage)), None)
        if kept or asked is None:
            return kept
        question = fitting[asked]
        room = self._budget - self.token_counter([question])
        last_steps = trim_messages(
            fitting[asked + 1 :], max_tokens=room, token_counter=self.token_counter, strategy="last"
        )
        return cast(list[AnyMessage], [question, *last_steps])

    def _with_large_ones_cut(self, messages: list[AnyMessage]) -> list[AnyMessage]:
        """``messages``, each one larger than the budget cut to an even share of what the others leave of it."""
        large = [self.token_counter([message]) > self._budget for message in messages]
        if not any(large):
            return messages
        others = [message for message, over in zip(messages, large, strict=True) if not over]
        left = self._budget - self.token_counter(others)
        share = (left if left > 0 else self._budget // 2) // sum(large)
        return [self._cut(message, share) if over else message for message, over in zip(messages, large, strict=True)]

    def _cut(self, message: AnyMessage, tokens: int) -> AnyMessage:
        """``message`` as the start of its text, its tool calls among it, within ``tokens``."""
        text, emptied = _text_with_calls(message), message.model_copy(update={"content": ""})
        if isinstance(message, AIMessage):
            emptied = emptied.model_copy(update={"tool_calls": []})
        room = (tokens - self.token_counter([emptied])) * _CHARS_PER_TOKEN - len(_CUT_MARK)
        return emptied.model_copy(update={"content": f"{text[: max(room, 0)]}{_CUT_MARK}"})


async def _summarization(
    model: BaseChatModel,
    settings: ContextOverflowEffective,
    *,
    tool_calls: RecordedToolCalls | None,
) -> HistorySummarizationMiddleware:
    summarization = settings.summarization
    prompt = summarization.summary_prompt
    after_clearing = "context_editing" in settings.context_overflow.methods
    return HistorySummarizationMiddleware(
        model,
        trigger_tokens=summarization.trigger_tokens,
        keep_messages=summarization.keep_messages,
        budget=summarization.trim_tokens_to_summarize,
        # Rendered as the middleware is built: a stored id that is missing raises here.
        summary_prompt=await render_templated_text(prompt) if prompt is not None else None,
        clearing=[_clearing_edit(settings.context_editing)] if after_clearing else [],
        tool_calls=tool_calls,
    )


async def _build_middleware(
    method: str, settings: ContextOverflowEffective, system_prompt: SystemMessage | None = None
) -> AgentMiddleware:
    """The strategy ``method`` that needs no model."""
    match method:
        case "trimming":
            return TrimmingMiddleware(system_prompt=system_prompt, settings=settings.trimming)

        case "context_editing":
            return ContextEditingMiddleware(
                edits=[_clearing_edit(settings.context_editing)], token_counter=count_history_tokens
            )

    raise ValueError(f"Unsupported context-overflow method: '{method}'")


async def context_overflow_middlewares(
    model: BaseChatModel,
    system_prompt: SystemMessage | str | None = None,
    *,
    settings: ContextOverflowEffective,
    summary_model: BaseChatModel | None = None,
    tool_calls: RecordedToolCalls | None = None,
) -> list[AgentMiddleware]:
    """Build the context-overflow middleware(s) of ``settings``.

    Returns the middlewares of its methods ordered by :data:`_METHOD_ORDER`, ready to spread into a
    ``create_agent`` ``middleware`` list (which runs every middleware hook
    automatically). For a raw ``StateGraph`` use :func:`areduce_context`.

    ``summary_model`` writes the summary; with none, ``model``, the model of the conversation, does.

    Async because the summarization strategy renders its configured
    ``summary_prompt`` (a templated text) through the bound resource manager.

    ``system_prompt`` is the caller's per-run system prompt (a ``SystemMessage``
    or its plain text), without what a middleware adds to it. It never appears in
    graph state; the trimming strategy counts it against its token budget (see
    :class:`~tai42_kit.llm.settings.TrimmingMiddlewareSettings`), and the other
    strategies measure the history alone.

    ``tool_calls`` gives the form a call of the run's tools has in the records of the
    summary's own model call; with none, every call is recorded as given.
    """
    if isinstance(system_prompt, str):
        system_prompt = SystemMessage(content=system_prompt) if system_prompt else None
    methods = sorted(settings.context_overflow.methods, key=_METHOD_ORDER.__getitem__)
    return [
        await _summarization(model if summary_model is None else summary_model, settings, tool_calls=tool_calls)
        if method == "summarization"
        else await _build_middleware(method, settings, system_prompt)
        for method in methods
    ]


async def areduce_context(
    messages: Sequence[AnyMessage],
    model: BaseChatModel,
    *,
    summary_model: BaseChatModel | None = None,
    middlewares: Sequence[AgentMiddleware] | None = None,
    state: dict[str, Any] | None = None,
) -> list[AnyMessage] | None:
    """Apply ``middlewares``, or the installation's context-overflow strategies, to ``messages`` of ``model``.

    ``summary_model`` writes the summary of the installation's strategies; with none, ``model`` does.

    For custom graphs that don't run ``create_agent``'s middleware pipeline.
    The two middleware hook families are reduced to one state mutation:

    - ``before_model`` strategies (trimming, summarization) are invoked via
      ``abefore_model`` and their message updates folded in.
    - ``context_editing`` (a ``wrap_model_call`` strategy) is applied as a
      persistent state edit via its public ``ContextEdit.apply``.

    Note the deliberate semantic difference for ``context_editing``: under
    ``create_agent`` it runs in ``wrap_model_call`` and the cleared messages are
    transient (the edit is discarded after each model call, full tool outputs
    stay in checkpoint state). Here the edit is persisted to graph state, so
    cleared tool outputs are dropped permanently — appropriate for a raw graph
    that has no per-call wrapper, and consistent with the "clear-tool-uses"
    intent of reclaiming the context window for good.

    Returns the reduced message list, or ``None`` when nothing changed (so the
    caller can skip writing state).
    """
    if middlewares is None:
        middlewares = await context_overflow_middlewares(
            model, settings=ContextOverflowEffective.installation(), summary_model=summary_model
        )
    base_state = state or {}
    # Our middlewares ignore runtime; create_agent supplies it, a raw graph does not.
    no_runtime = cast(Runtime[Any], None)

    current: list[AnyMessage] = list(messages)
    changed = False
    for middleware in middlewares:
        if isinstance(middleware, ContextEditingMiddleware):
            edited = _cleared(current, middleware.edits)
            if edited != current:
                current = edited
                changed = True
            continue

        hook_state = cast(AgentState, {**base_state, "messages": current})
        update = await middleware.abefore_model(hook_state, no_runtime)
        if update and update.get("messages"):
            current = cast(list[AnyMessage], add_messages(cast(Messages, current), update["messages"]))
            changed = True

    return current if changed else None
