"""What a model loop's requests came to: how many the run made, how its first one was refused, an answer cut off.

:class:`StepBound` counts the run's model steps on from those made before it. :class:`ModelRequestsMiddleware`, the
innermost of the loop's stack, sees each request the loop itself makes, a re-ask of the structured rail among them and
no request of the context overflow.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage

__all__ = ["CutOffToolCallError", "ModelRequestsMiddleware", "StepBound", "cut_by_length"]

#: The statuses a provider answers where it refuses what the request holds, not who asks nor when.
_REQUEST_REFUSED = frozenset({400, 413, 422})

#: The words providers end an answer with that a length limit cut. The library joins a word that a stream sends more
#: than once to one text, ``lengthlength``.
_CUT_BY_LENGTH = re.compile(r"(length|model_length|context_exceeded|max_output_tokens)\1*")


class CutOffToolCallError(Exception):
    """An answer that calls tools was cut off by its length; none of them ran."""

    def __init__(self, names: list[str]) -> None:
        """Name the tools called."""
        super().__init__(
            "the model's answer was cut off by its length inside or beside a call of "
            f"{', '.join(repr(name) for name in names)}"
        )


class StepBound(ModelCallLimitMiddleware):
    """The library's bound of a run's model steps, raising past it, with the steps made before the run counted in."""

    def __init__(self, max_steps: int, steps_made: int) -> None:
        """Allow what ``steps_made`` leaves of ``max_steps``."""
        super().__init__(run_limit=max_steps - steps_made, exit_behavior="error")
        self.steps_made = steps_made

    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Count the step."""
        self.steps_made += 1
        return super().after_model(state, runtime)


def _answered_status(error: BaseException) -> int | None:
    """The HTTP status the provider answered with, as ``error`` or an error it was raised from carries it."""
    current: BaseException | None = error
    while current is not None:
        for holder in (current, getattr(current, "response", None)):
            for name in ("status_code", "code"):
                status = getattr(holder, name, None)
                if isinstance(status, int):
                    return status
        current = current.__cause__
    return None


class ModelRequestsMiddleware(AgentMiddleware):
    """Watches the loop's requests: whether the provider refused the first, and an answer cut off while it calls tools.

    An answer the provider reports as cut by its length that calls a tool raises :class:`CutOffToolCallError`, so it
    never enters the thread and no tool runs; a call of one of ``answer_tools``, the tools a structured answer is given
    through, does not count. One middleware serves one run, async.
    """

    def __init__(self, *, answer_tools: Collection[str]) -> None:
        """Start before the first request."""
        super().__init__()
        self._answer_tools = answer_tools
        self._requested = False
        self.first_refused = False

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        """Make the request, keeping how the first ended."""
        first, self._requested = not self._requested, True
        try:
            response = await handler(request)
        except Exception as error:
            self.first_refused = first and _answered_status(error) in _REQUEST_REFUSED
            raise
        _refuse_cut_off(response, self._answer_tools)
        return response


def cut_by_length(answer: AIMessage) -> bool:
    """Whether the provider says a length limit ended ``answer``, wherever its adapter keeps the reason."""
    told = answer.response_metadata
    incomplete = told.get("incomplete_details") or {}
    reasons = (
        told.get("finish_reason"),
        told.get("normalized_finish_reason"),
        told.get("done_reason"),
        incomplete.get("reason"),
    )
    return any(reason is not None and _CUT_BY_LENGTH.fullmatch(reason) for reason in reasons)


def _refuse_cut_off(response: ModelResponse, answer_tools: Collection[str]) -> None:
    for answer in response.result:
        if not isinstance(answer, AIMessage) or not cut_by_length(answer):
            continue
        # The library completes a streamed call that was cut, so it reads as a whole one.
        names = [call["name"] or "" for call in (*answer.tool_calls, *answer.invalid_tool_calls)]
        if called := [name for name in names if name not in answer_tools]:
            raise CutOffToolCallError(called)
