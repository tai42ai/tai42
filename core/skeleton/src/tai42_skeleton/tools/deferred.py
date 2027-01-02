"""The ``tool`` deferred-call kind: a tool call staged in a states unit and run after the reply.

Captured with the caller's execution identity, run attribution, state context, trace parent and the
records it runs under, and with the retry level it is deferred at; run as an outermost ``run_tool``
dispatch under those, so authorization, the one more try its level admits and the runs-index recording
apply, and the call records in the caller's trace under a ``deferred-call:<tool>`` span
that is a child of the span live when it was deferred. The call reads its stable idempotency key from
``tai42_app.tools.extras()["tai42/idempotency_key"]``.
"""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from tai42_contract.app import tai42_app
from tai42_contract.errors import FailedCallResultError
from tai42_contract.monitoring import RunAttribution, TraceContext
from tai42_contract.ownership import RecordFrame
from tai42_contract.retry import RetryLevel
from tai42_contract.states.errors import DeferredCallRefusedError
from tai42_contract.states.models import StateContext
from tai42_contract.tools import TOOL_EXTRA_IDEMPOTENCY_KEY
from tai42_kit.monitoring import RunTraceRoot, open_lineage_span
from tai42_kit.utils.detached_util import mark_detached_run, reset_detached_run

from tai42_skeleton.app.instance import running_app
from tai42_skeleton.authz.execution_identity import capture_fire_identity
from tai42_skeleton.interactions.continuation_frame import continuation_frame
from tai42_skeleton.interactions.deferred_run import deferred_run, parked_call_refusal
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.outbox.calls import DeferredCallNotStartedError, register_deferred_call_kind
from tai42_skeleton.tools.attribution import get_run_attribution, run_attribution, stamp_run_attribution
from tai42_skeleton.tools.binding.door_call import FailureNotingCall
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.stage_frames import current_record_frames

if TYPE_CHECKING:
    from fastmcp.tools.base import Tool

    from tai42_skeleton.app.server import TaiMCP


class DeferredCallErrorResultError(FailedCallResultError):
    """A deferred tool call came back as an error result."""

    def __str__(self) -> str:
        """The tool's name before the text it answered."""
        return f"tool {self.tool_name!r} answered an error: {self.text}"


class _DeferredToolCall(FailureNotingCall):
    """The in-process call of a deferred tool; ``started`` once a run of the tool's body has begun."""

    started = False

    async def invoke(self, tool: Tool, arguments: dict[str, Any]) -> Any:
        """Run ``tool``'s body once, marked as the run of a deferred call."""
        self.started = True
        with deferred_run(self._name):
            return await super().invoke(tool, arguments)


class ToolCallKind:
    """Capture and run a deferred tool call."""

    async def capture(self, target: str, arguments: dict[str, Any], *, retry: RetryLevel) -> dict[str, Any]:
        """The payload that runs ``target`` later at ``retry``, in the caller's context, ``arguments`` as they stand."""
        try:
            await tai42_app.tools.get_tool(target)
        except UnknownToolError as exc:
            raise DeferredCallRefusedError(f"deferred call names unknown tool {target!r}") from exc
        try:
            captured = json.loads(json.dumps(arguments, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise DeferredCallRefusedError(
                f"deferred call to {target!r} carries arguments that are not plain JSON: {exc}"
            ) from exc
        user_id, fingerprint = capture_fire_identity()
        attribution = get_run_attribution()
        ctx = current_state_context()
        from tai42_skeleton.monitoring import current_trace_parent

        parent = current_trace_parent()
        return {
            "tool": target,
            "arguments": captured,
            "retry": retry.value,
            "identity": [user_id, fingerprint] if user_id is not None else None,
            "attribution": attribution.model_dump(mode="json") if attribution is not None else None,
            "state_context": ctx.model_dump(mode="json") if ctx is not None else None,
            "record_frames": [frame.model_dump(mode="json") for frame in current_record_frames()],
            "trace_id": parent.trace_id if parent is not None else None,
            "parent_span_id": parent.parent_span_id if parent is not None else None,
        }

    async def apply(self, payload: dict[str, Any], *, idempotency_key: str) -> None:
        """Run the captured call under its captured identity, attribution, state context, records and trace parent.

        It runs at its captured retry level.

        The captured state context is deposited under the ``continuation`` door, its candidates and
        actor kept: the call resumes deferred work, never under the door that staged it.

        With a captured parent the call runs inside a ``deferred-call:<tool>`` span, a child of that parent in
        the caller's trace, opened inside the captured attribution's trace scope so the span carries it even
        when the dispatch refuses before its own scope. The span records the call's arguments as its input,
        each one the tool's schema marks a secret wrapped, and its result as its output; a raised error marks
        the span ``ERROR`` and propagates. Without a parent no span opens.

        The captured identity is bound as the ``continuation`` door, so a rotated, disabled or de-scoped
        key — and, with access control on, a capture that holds none — refuses loudly with the door's
        one text; a call that parks is refused inside its span, a question it would park on before it is asked,
        since a call after the reply cannot wait for an answer. A call that comes back as an error result
        raises inside its span too. The call is detached: no turn budget cuts it.

        A failure before the tool's body began raises :class:`DeferredCallNotStartedError` around it.
        """
        app = running_app()
        call = _DeferredToolCall(payload["tool"], app.fastmcp)
        try:
            await self._run(app, call, payload, idempotency_key)
        except Exception as exc:
            if call.started:
                raise
            raise DeferredCallNotStartedError(exc) from exc

    async def _run(self, app: TaiMCP, call: _DeferredToolCall, payload: dict[str, Any], idempotency_key: str) -> None:
        """Dispatch ``call`` of the captured ``payload`` in the frames :meth:`apply` names."""
        tool = payload["tool"]
        lineage: RunTraceRoot | None = None
        async with AsyncExitStack() as stack:
            stack.callback(reset_detached_run, mark_detached_run())
            if payload.get("attribution") is not None:
                stack.enter_context(run_attribution(RunAttribution.model_validate(payload["attribution"])))
            captured = payload.get("state_context")
            user_id, fingerprint = payload["identity"] if payload["identity"] is not None else (None, None)
            await stack.enter_async_context(
                continuation_frame(
                    user_id,
                    fingerprint,
                    StateContext.model_validate(captured) if captured is not None else None,
                    [RecordFrame.model_validate(frame) for frame in payload["record_frames"]],
                )
            )
            if payload.get("trace_id") is not None:
                recorded = await app._tool_binding.recorded_arguments(tool, payload["arguments"])
                stack.enter_context(stamp_run_attribution())
                parent = TraceContext(trace_id=payload["trace_id"], parent_span_id=payload["parent_span_id"])
                lineage = stack.enter_context(
                    open_lineage_span(f"deferred-call:{tool}", parent=parent, input_=recorded)
                )
            result = await app._tool_binding.run_tool(
                tool,
                payload["arguments"],
                extras={TOOL_EXTRA_IDEMPOTENCY_KEY: idempotency_key},
                door_call=call,
                retry=RetryLevel(payload["retry"]),
            )
            outcome = await tai42_app.interactions.normalise_started(result)
            if outcome.kind in ("asks", "parked"):
                raise parked_call_refusal(tool)
            if call.failure is not None:
                raise DeferredCallErrorResultError(tool, call.failure.text, call.failure.kind)
            if lineage is not None:
                lineage.record_output(result)


register_deferred_call_kind("tool", ToolCallKind())
