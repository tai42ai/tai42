"""A task's callback: its spec, rendered against the live app, and its run over an end.

:class:`CallbackSchema` completes the contract field shape with render methods that reach the host's
resource manager. :func:`run_callback` runs over a good end alone: it gates the end on the rendered
condition, transforms it with the rendered expression, and optionally runs a follow-up tool, inside
whatever job its caller opened.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.backend import CallbackSchema as CallbackFields
from tai42_contract.template import TemplatedText

from tai42_kit.backend.worker_fire import fire_in_job_frame, job_frame, pop_job_signals
from tai42_kit.presets import given_text_owner
from tai42_kit.utils.data import failed_result
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.render import render_templated_text

#: The task option naming the follow-up tool chained onto a job's result.
CALLBACK_OPTION = "callback_kwargs"


class CallbackSchema(CallbackFields):
    """The contract callback field shape plus render methods that reach the live resource manager."""

    async def rendered_condition(self) -> str:
        """The condition template rendered against live resources; ``""`` when none is set."""
        # No condition is an empty condition: the execution gate treats "" as "run".
        return await render_templated_text(self.condition) if self.condition is not None else ""

    async def rendered_expr(self) -> str:
        """The expression template rendered against live resources; ``""`` when none is set."""
        # No expression is an empty expression: the execution path yields {} for it.
        return await render_templated_text(self.expr) if self.expr is not None else ""


async def run_callback(result: Any, callback: CallbackSchema) -> Any:
    """Run ``callback`` over ``result`` as its task's identity: gate on the condition, transform, fire the follow-up.

    A failed call's result is no good end: nothing of the callback is rendered or run over it, and ``None`` is returned.
    """
    if failed_result(result) is not None:
        return None
    # The callback is the ``continuation`` door's run, bound to the identity its task carried
    # before anything renders: its condition and expression are that identity's use, and its
    # follow-up tool runs under the same bind. Its door signals are what it carried from its task.
    signals = pop_job_signals(dict(callback.carried_kwargs))
    async with job_frame(signals):
        cond = await callback.rendered_condition()
        if cond:
            # An empty pipeline is falsy → skip, matching the ``if not cond_output`` gate.
            cond_output = await _run_text(callback, "condition", cond, result, default=None)
            if not cond_output:
                return None

        expr = await callback.rendered_expr()
        # Empty expr is not an error: an empty program does not compile, so it is not
        # evaluated and yields {}. An empty PIPELINE from a non-empty expr also yields {}
        # (default). Evaluated through ``run_jq_first`` so the JQ_TIMEOUT_SECONDS budget holds.
        expr_output = (await _run_text(callback, "expr", expr, result, default={})) if expr else {}

        if callback.tool:
            # The jq output is the tool's arguments alone.
            return await fire_in_job_frame(callback.tool, expr_output, signals, retry=callback.retry)
        return expr_output


async def _run_text(callback: CallbackSchema, field: str, program: str, result: Any, *, default: Any) -> Any:
    """Run ``program``, the render of ``callback``'s ``field``, over ``result`` in the library view of its owner.

    The text is the preset's that fixes it in the task's call, else the account's the job acts as.
    """
    text: TemplatedText = getattr(callback, field)
    async with bound_view(await given_text_owner(text, CALLBACK_OPTION, field)):
        return await run_jq_first(program, result, default=default)
