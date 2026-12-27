"""What a model loop's requests came to: how many the run made, how its first one was refused, an answer cut off.

:class:`StepBound` counts the run's model steps on from those made before it. :class:`ModelRequestsMiddleware`, the
innermost of the loop's stack, sees each request the loop itself makes, a re-ask of the structured rail among them and
no request of the context overflow.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage

__all__ = ["CutOffToolCallError", "ModelRequestsMiddleware", "StepBound"]

#: The statuses a provider answers where it refuses what the request holds, not who asks nor when.
_REQUEST_REFUSED = frozenset({400, 413, 422})


class CutOffToolCallError(Exception):
    """A final answer holds a tool call that breaks off before its arguments end, and nothing else."""

    def __init__(self, names: list[str]) -> None:
        """Name the tools called."""
        super().__init__(
            f"the model's answer broke off inside its call of {', '.join(repr(name) for name in names)}: "
            "it holds no text and no whole tool call"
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
    """Watches the loop's requests: whether the provider refused the first, and an answer that is a cut-off tool call.

    With ``judge_cut_off`` an answer that ends the loop holding only such a call raises :class:`CutOffToolCallError`,
    so it never enters the thread. One middleware serves one run, async.
    """

    def __init__(self, *, judge_cut_off: bool) -> None:
        """Start before the first request."""
        super().__init__()
        self._judge_cut_off = judge_cut_off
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
        if self._judge_cut_off:
            _refuse_cut_off(response)
        return response


def _refuse_cut_off(response: ModelResponse) -> None:
    for answer in response.result:
        if isinstance(answer, AIMessage) and answer.invalid_tool_calls:
            if answer.tool_calls or answer.text.strip():
                continue
            raise CutOffToolCallError([call["name"] or "" for call in answer.invalid_tool_calls])
