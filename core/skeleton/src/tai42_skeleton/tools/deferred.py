"""The ``tool`` deferred-call kind: a tool call staged in a states unit and run after the reply.

Captured with the caller's execution identity, run attribution, state context and trace parent; run
as an outermost ``run_tool`` dispatch under those, so authorization, the declared retry policy and the
runs-index recording apply, and the call records in the caller's trace under a ``deferred-call:<tool>``
span that is a child of the span live when it was deferred. The call reads its stable idempotency key
from ``tai42_app.tools.extras()["tai42/idempotency_key"]``.
"""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tai42_contract.monitoring import RunAttribution, TraceContext
from tai42_contract.states.errors import DeferredCallRefusedError
from tai42_contract.states.models import StateContext
from tai42_contract.tools import TOOL_EXTRA_IDEMPOTENCY_KEY, TOOL_META_CRASH_RESUME
from tai42_kit.monitoring import RunTraceRoot, open_lineage_span
from tai42_kit.utils.data.mcp_output_util import extract_tool_error

from tai42_skeleton.authz.execution_identity import capture_fire_identity
from tai42_skeleton.connectors.token_injection import connector_error_payload
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR, continuation_state
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.states.outbox.calls import register_deferred_call_kind
from tai42_skeleton.tools.attribution import get_run_attribution, run_attribution, stamp_run_attribution
from tai42_skeleton.tools.binding.door_call import InProcessCall
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.binding.in_process_run import is_failed_result

if TYPE_CHECKING:
    from fastmcp.tools.base import Tool

    from tai42_skeleton.tools.dispatch_scope import DispatchScope


class DeferredCallErrorResultError(Exception):
    """A deferred tool call came back as an error result; its error kind is the one the result carries."""

    def __init__(self, tool: str, text: str, kind: ErrorKind) -> None:
        """Name the ``tool``, the ``text`` it answered and the failure's ``kind``."""
        super().__init__(f"tool {tool!r} answered an error: {text}")
        self.__tai_error_kind__ = kind


def _answered_error(tool: str, result: Any) -> DeferredCallErrorResultError:
    """The failure ``tool``'s error ``result`` stands for.

    A result the platform built carries its message and an ``error_kind``; any other gives its own
    text, of ``unknown`` kind.
    """
    text = extract_tool_error(result)
    payload = connector_error_payload(text) or {}
    message = payload.get("message")
    kind = next((known for known in ErrorKind if known == payload.get("error_kind")), None)
    if kind is None or not isinstance(message, str):
        return DeferredCallErrorResultError(tool, text, ErrorKind.UNKNOWN)
    return DeferredCallErrorResultError(tool, message, kind)


class _DeferredToolCall(InProcessCall):
    """The in-process call of a deferred tool; :attr:`failed` says whether what its body returned is a failed result."""

    failed = False

    async def settle(self, scope: DispatchScope, tool: Tool, returned: Any, value: Any) -> None:
        """Note whether ``returned`` is a failed result, then record ``value``."""
        self.failed = is_failed_result(returned)
        await super().settle(scope, tool, returned, value)


class ToolCallKind:
    """Capture and run a deferred tool call."""

    async def capture(self, target: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The payload that runs ``target`` with ``arguments`` later, in the caller's identity and context."""
        try:
            await tai42_app.tools.get_tool(target)
        except UnknownToolError as exc:
            raise DeferredCallRefusedError(f"deferred call names unknown tool {target!r}") from exc
        try:
            json.dumps(arguments)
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
            "arguments": arguments,
            "identity": [user_id, fingerprint] if user_id is not None else None,
            "attribution": attribution.model_dump(mode="json") if attribution is not None else None,
            "state_context": ctx.model_dump(mode="json") if ctx is not None else None,
            "trace_id": parent.trace_id if parent is not None else None,
            "parent_span_id": parent.parent_span_id if parent is not None else None,
        }

    async def apply(self, payload: dict[str, Any], *, idempotency_key: str) -> None:
        """Run the captured call under its captured identity, attribution, state context and trace parent.

        The captured state context is deposited under the ``continuation`` door, its candidates and
        actor kept: the call resumes deferred work, never under the door that staged it.

        With a captured parent the call runs inside a ``deferred-call:<tool>`` span, a child of that parent in
        the caller's trace, opened inside the captured attribution's trace scope so the span carries it even
        when the dispatch refuses before its own scope. The span records the call's arguments as its input and
        its result as its output; a raised error marks the span ``ERROR`` and propagates. Without a parent no
        span opens.

        The captured identity is bound as the ``continuation`` door, so a rotated, disabled or de-scoped
        key — and, with access control on, a capture that holds none — refuses loudly with the door's
        one text; a call that parks is refused inside its span, since a call after the reply cannot wait
        for an answer. A call that comes back as an error result raises inside its span too.
        """
        tool = payload["tool"]
        lineage: RunTraceRoot | None = None
        async with AsyncExitStack() as stack:
            if payload.get("attribution") is not None:
                stack.enter_context(run_attribution(RunAttribution.model_validate(payload["attribution"])))
            captured = payload.get("state_context")
            stack.enter_context(
                state_context(
                    continuation_state(StateContext.model_validate(captured) if captured is not None else None)
                )
            )
            from tai42_skeleton.authz.execution import bind_execution_identity

            user_id, fingerprint = payload["identity"] if payload["identity"] is not None else (None, None)
            await stack.enter_async_context(
                bind_execution_identity(user_id, bound_fingerprint=fingerprint, door=CONTINUATION_DOOR.name, owner=None)
            )
            if payload.get("trace_id") is not None:
                stack.enter_context(stamp_run_attribution())
                parent = TraceContext(trace_id=payload["trace_id"], parent_span_id=payload["parent_span_id"])
                lineage = stack.enter_context(
                    open_lineage_span(f"deferred-call:{tool}", parent=parent, input_=payload["arguments"])
                )
            from tai42_skeleton.app.instance import build_app

            app = build_app()
            call = _DeferredToolCall(tool, app.fastmcp)
            result = await app._tool_binding.run_tool(
                tool, payload["arguments"], extras={TOOL_EXTRA_IDEMPOTENCY_KEY: idempotency_key}, door_call=call
            )
            outcome = await tai42_app.interactions.normalise_started(result)
            if outcome.kind in ("asks", "parked"):
                raise DeferredCallRefusedError(
                    f"deferred call {tool!r} parked; a call after the reply cannot wait for an answer"
                )
            if call.failed:
                raise _answered_error(tool, result)
            if lineage is not None:
                lineage.record_output(result)

    async def resumable(self, payload: dict[str, Any]) -> bool:
        """Whether the tool's registration declares crash-resume."""
        try:
            tool = await tai42_app.tools.get_tool(payload["tool"])
        except UnknownToolError:
            return False
        return bool((tool.meta or {}).get(TOOL_META_CRASH_RESUME))


register_deferred_call_kind("tool", ToolCallKind())
