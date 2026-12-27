"""Agent middleware that trims conversation history to fit a token budget."""

import logging
import uuid
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any, cast

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
    trim_messages,
)
from langchain_core.messages.utils import count_tokens_approximately
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime

from tai42_kit.llm.settings import trimming_middleware_settings

logger = logging.getLogger(__name__)

_MAX_TOKENS_ENV = "TRIMMING_MIDDLEWARE_MAX_TOKENS"


def _with_calls_answered(messages: Sequence[BaseMessage]) -> Sequence[BaseMessage]:
    """The longest start of ``messages`` with every tool call answered; a provider refuses an unanswered one."""
    unanswered: set[str | None] = set()
    kept = 0
    for count, message in enumerate(messages, start=1):
        if isinstance(message, AIMessage):
            unanswered |= {call["id"] for call in message.tool_calls}
        elif isinstance(message, ToolMessage):
            unanswered.discard(message.tool_call_id)
        if not unanswered:
            kept = count
    return messages[:kept]


def _without_leading_results(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """``messages`` without the tool results at their start; a provider refuses a result whose call is gone."""
    others = (n for n, m in enumerate(messages) if not isinstance(m, SystemMessage | ToolMessage))
    start = next(others, len(messages))
    return [*(m for m in messages[:start] if not isinstance(m, ToolMessage)), *messages[start:]]


def count_history_tokens(
    messages: Sequence[BaseMessage], count: Callable[[Sequence[BaseMessage]], int] = count_tokens_approximately
) -> int:
    """The tokens of ``messages`` by ``count``, a file at the fixed cost of an image and never by its encoded text."""
    return count([_with_files_as_images(message) for message in messages])


def _with_files_as_images(message: BaseMessage) -> BaseMessage:
    content = message.content
    if not isinstance(content, list) or not any(_is_file(block) for block in content):
        return message
    return message.model_copy(
        update={"content": [{"type": "image"} if _is_file(block) else block for block in content]}
    )


def _is_file(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "file"


class TrimmingBudgetTooSmallError(Exception):
    """The token budget cannot fit the per-run system prompt plus the newest human message and what follows it.

    Trimming would drop the very turn being answered, leaving the model to reply
    from the system prompt alone — an unservable overflow. Carries the budget and
    measured token totals plus the env key that sets the budget, never the
    message text.
    """


class TrimmingMiddleware(AgentMiddleware):
    """Middleware that trims conversation history to fit within token limits.

    ``system_prompt`` is the caller's per-run system prompt; it never appears in
    graph state. With ``include_system=True`` its tokens count against
    ``max_tokens``, so the history is trimmed to the budget minus the prompt;
    with ``include_system=False`` the budget covers the history alone.

    Invariant: the trimmed output always retains the newest human message of the
    input; a budget too small to keep it raises :class:`TrimmingBudgetTooSmallError`
    rather than silently answering without the current turn. So the strategy ``first``
    keeps the current turn (that message and all after it) whole, its last message cut
    to fit where ``allow_partial`` is set, and the earliest messages in the rest of the budget.
    A cut that would leave none of a message's text is not made: the message is kept whole or not
    at all. An earlier tool call and its result are kept together or not at all. ``end_on`` never cuts
    the current turn's own tool results: a turn holding one ends where it ends.
    """

    def __init__(
        self,
        system_prompt: SystemMessage | None = None,
        token_counter: Callable[[Sequence[BaseMessage]], int] = count_history_tokens,
        **trim_kwargs,
    ) -> None:
        """Configure trimming with an optional per-run ``system_prompt`` and token counter.

        ``trim_kwargs`` override the configured trimming settings (``max_tokens``,
        ``include_system``, and the rest passed through to ``trim_messages``).
        """
        super().__init__()
        self.system_prompt = system_prompt
        self.token_counter = token_counter
        settings = trimming_middleware_settings()
        self.trim_kwargs = settings.model_dump(exclude_none=True)
        self.trim_kwargs.update(trim_kwargs)

    def before_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        """Trim the history to the budget before the model call, or return ``None`` to leave it.

        Raises :class:`TrimmingBudgetTooSmallError` when the budget cannot keep the
        newest human message.
        """
        messages = state["messages"]
        for msg in messages:
            if msg.id is None:
                msg.id = str(uuid.uuid4())

        budget = self.trim_kwargs["max_tokens"]
        system_tokens = 0
        if self.system_prompt is not None and self.trim_kwargs["include_system"]:
            system_tokens = self.token_counter([self.system_prompt])
        history_budget = budget - system_tokens
        newest_human = next((n for n, m in reversed([*enumerate(messages)]) if isinstance(m, HumanMessage)), None)
        turn = messages[newest_human:] if newest_human is not None else []

        if history_budget <= 0:
            # The system prompt alone exhausts the budget; no history can be kept.
            trimmed = []
        elif self.trim_kwargs["strategy"] == "first":
            trimmed = self._keep_earliest(messages, turn, history_budget)
        else:
            trimmed = self._keep_latest(messages, turn, history_budget)

        if turn and not any(m.id == turn[0].id for m in trimmed):
            required = system_tokens + self.token_counter(turn)
            total = system_tokens + self.token_counter(messages)
            counted = "the per-run system prompt plus " if system_tokens else ""
            counted += "the newest human message" + (" and the messages after it" if len(turn) > 1 else "")
            raise TrimmingBudgetTooSmallError(
                f"Trimming budget of {budget} tokens cannot fit {counted} "
                f"({required} tokens needed) out of {total} input tokens; "
                f"raise {_MAX_TOKENS_ENV}."
            )

        if trimmed == messages:
            return None

        logger.warning(
            "Trimming shortened the history to fit the %d-token budget (%s): %d of %d message(s) are left",
            budget,
            _MAX_TOKENS_ENV,
            len(trimmed),
            len(messages),
        )

        return {
            "messages": [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *trimmed,
            ]
        }

    def _trim(self, messages: Sequence[BaseMessage], **options: Any) -> list[BaseMessage]:
        """``trim_messages`` over ``messages`` with the configured options, ``options`` over them.

        Where its cut leaves none of a message's text, the messages are trimmed whole instead.
        """
        options = {**self.trim_kwargs, **options}
        kept = trim_messages(messages, token_counter=self.token_counter, **options)
        if options["allow_partial"]:
            with_text = {m.id for m in messages if m.text.strip()}
            if any(m.id in with_text and not m.text.strip() for m in kept):
                return trim_messages(messages, token_counter=self.token_counter, **{**options, "allow_partial": False})
        return kept

    def _end_on(self, turn: Sequence[BaseMessage]) -> Any:
        """The configured ``end_on``, none for a ``turn`` that holds a tool result."""
        return None if any(isinstance(m, ToolMessage) for m in turn) else self.trim_kwargs.get("end_on")

    def _keep_latest(
        self, messages: Sequence[BaseMessage], turn: Sequence[BaseMessage], budget: int
    ) -> list[BaseMessage]:
        """The latest of ``messages`` that fit ``budget``, from no tool result whose call was dropped."""
        kept = self._trim(messages, max_tokens=budget, end_on=self._end_on(turn))
        return kept if len(kept) == len(messages) else _without_leading_results(kept)

    def _keep_earliest(
        self, messages: Sequence[BaseMessage], turn: Sequence[BaseMessage], budget: int
    ) -> list[BaseMessage]:
        """The earliest of ``messages`` that fit ``budget`` beside the current ``turn``, then the turn.

        Empty when the turn alone does not fit, even with its last message cut where ``allow_partial`` is set.
        """
        # The prompt is out of ``budget`` already; ``trim_messages`` refuses the option with this strategy.
        trim = partial(self._trim, include_system=False, end_on=self._end_on(turn))
        if not turn or self.token_counter(messages) <= budget:
            return trim(messages, max_tokens=budget)
        room = budget - self.token_counter(turn)
        if room < 0:
            cut = trim(turn, max_tokens=budget) if self.trim_kwargs["allow_partial"] else []
            return cut if len(cut) == len(turn) else []
        earlier = trim(messages[: len(messages) - len(turn)], max_tokens=room, end_on=None)
        return [*_with_calls_answered(earlier), *trim(turn, max_tokens=budget)]

    async def abefore_model(self, state: AgentState, runtime: Runtime | None = None) -> dict[str, Any] | None:
        """Async entry point for trimming; delegates to :meth:`before_model`."""
        # Trimming is pure CPU (no I/O); reuse the sync implementation.
        return self.before_model(state, cast(Runtime, runtime))
