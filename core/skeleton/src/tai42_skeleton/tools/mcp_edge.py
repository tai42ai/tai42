"""The MCP edge of the tool path: ``tools/call`` through the ``run_tool`` seam, and the park on ``tools/list``.

An MCP ``tools/call`` is one more door into the one ``ToolBinding.run_tool`` seam: the edge's
middleware hands the seam the call in the wire's own form (:class:`_McpToolCall` — the tools the
called server serves, and the ``ToolResult`` made of the run's value, :func:`wire_result`), so the
gate, the door admission, the runs-index row, the authorization, the retry and the value itself
are the seam's, never the edge's. On ``tools/list`` the edge advertises the park markers beside
the declared output schema of every tool that can pause, so an MCP client's schema validation
accepts a park.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any, override

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp.types import CallToolResult, TextContent
from tai42_contract.interactions import (
    RESUME_BUFFERED_MARKER_SCHEMA,
    RESUME_HANDED_OFF_MARKER_SCHEMA,
    SUSPENDED_INTERACTION_MARKER_SCHEMA,
    ParkSignal,
    RunEnd,
    RunTerminalFailed,
    SuspendedInteraction,
)
from tai42_contract.secrets import unwrap_secrets
from tai42_kit.interactions.park_marker import carries_park_marker

from tai42_skeleton.interactions.declined_submit import declined_submit_text
from tai42_skeleton.tools.binding.door_call import ToolFailureNote
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.binding.in_process_run import output_mapped
from tai42_skeleton.tools.binding.preset_tool import base_tool_of
from tai42_skeleton.tools.declared_listing import in_declared_schema_listing
from tai42_skeleton.tools.run_value import content_form
from tai42_skeleton.tools.tool_errors import refusal_words, tool_failure_words
from tai42_skeleton.utils.finite_json import NonFiniteNumberError, refuse_non_finite_floats

if TYPE_CHECKING:
    from fastmcp.server.middleware import MiddlewareContext
    from fastmcp.tools import Tool
    from tai42_contract.states import StateSubject

    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.tools.binding.facet import ToolBinding
    from tai42_skeleton.tools.dispatch_scope import DispatchScope


logger = logging.getLogger(__name__)


# The ``_meta`` key an MCP ``tools/call`` caller names its subject under.
_SUBJECT_META_KEY = "tai42/subject"


def _mcp_call_subject(context: MiddlewareContext[Any]) -> StateSubject | None:
    """The caller's named subject read off an MCP ``tools/call`` request's ``_meta["tai42/subject"]``.

    The client's request ``_meta`` arrives on the middleware's request context
    (``fastmcp_context.request_context.meta``), whose extra fields carry the named subject — the
    ``CallToolRequestParams`` message itself carries no ``_meta``. ``None`` when the caller named
    none (or the request context is not yet established); a malformed value raises loudly (never a
    silent drop).
    """
    from tai42_contract.states import StateSubject

    fastmcp_context = context.fastmcp_context
    request_context = fastmcp_context.request_context if fastmcp_context is not None else None
    meta = request_context.meta if request_context is not None else None
    extra = meta.model_extra if meta is not None else None
    raw = extra.get(_SUBJECT_META_KEY) if extra else None
    return StateSubject.model_validate(raw) if raw is not None else None


# fastmcp's result-wrap flag: a declared schema carrying it wraps a non-object return under
# ``properties.result``, and fastmcp's client unwraps by reading this flag and that property at the
# schema ROOT.
_FASTMCP_WRAP_RESULT_KEY = "x-fastmcp-wrap-result"

# The member a pause's questions to the caller stand under, beside the park marker, where the call names no subject.
_ASKS_KEY = "asks"

_PARK_MARKER_SCHEMAS = (
    {
        **SUSPENDED_INTERACTION_MARKER_SCHEMA,
        "properties": {
            **SUSPENDED_INTERACTION_MARKER_SCHEMA["properties"],
            _ASKS_KEY: {"type": "array", "items": {"type": "object"}},
        },
    },
    RESUME_BUFFERED_MARKER_SCHEMA,
    RESUME_HANDED_OFF_MARKER_SCHEMA,
)


def park_admitting_output_schema(declared: dict[str, Any]) -> dict[str, Any]:
    """The output schema an MCP edge advertises for a tool that can pause and declares ``declared``.

    An object, as MCP asks of an output schema's root, that is ``anyOf`` the declared schema and the
    park markers (the suspended interaction, the resume-buffered partial and the handed-off resume),
    so an MCP client that validates ``structuredContent`` against the advertised schema accepts a park
    as well as the tool's result, and still refuses a result that matches neither. ``$defs`` sit at the
    composed root, since a ``$ref`` resolves against the root. fastmcp's client reads an object's members
    at the root alone: the declared properties are restated there and the markers' named, none required,
    with fastmcp's wrap flag and a declared openness to further members. A declared object that names no
    property is an open mapping to that client, and stays one. ``declared`` is never mutated.
    """
    branch = {key: value for key, value in declared.items() if key != "$defs"}
    composed: dict[str, Any] = {"type": "object", "anyOf": [branch, *_PARK_MARKER_SCHEMAS]}
    if "$defs" in declared:
        composed["$defs"] = declared["$defs"]
    if declared.get("properties"):
        markers = {key: {} for marker in _PARK_MARKER_SCHEMAS for key in marker["properties"]}
        composed["properties"] = {**markers, **declared["properties"]}
        if declared.get("additionalProperties") is True:
            composed["additionalProperties"] = True
    if declared.get(_FASTMCP_WRAP_RESULT_KEY):
        composed[_FASTMCP_WRAP_RESULT_KEY] = True
    return composed


def _is_wire_object(returned: Any) -> bool:
    """Whether the body ``returned`` what the wire has its own object for: a park or a call's result."""
    if isinstance(returned, CallToolResult):
        return returned.isError
    return isinstance(returned, ParkSignal | ToolResult)


def wire_result(tool: Tool, returned: Any, value: Any) -> ToolResult:
    """The result a client reads of a run of ``tool`` whose body ``returned`` and whose run's value is ``value``.

    A return the wire has its own object for is that object, made by its base tool. A run's end answers the result
    it holds, as its base tool answers it; the end itself is the platform's alone. Any other run is ``value`` under
    ``tool``'s advertised schema, its secrets revealed, each block the body returned carried as a block.
    """
    if output_mapped(tool, returned):
        return tool.convert_result(unwrap_secrets(value))
    if isinstance(returned, RunEnd):
        return wire_result(base_tool_of(tool), returned.result, value.result)
    if _is_wire_object(returned):
        return base_tool_of(tool).convert_result(returned)
    result = tool.convert_result(unwrap_secrets(content_form(returned, value)))
    if tool.output_schema is None or result.structured_content is not None:
        return result
    # The conversion of a live media makes blocks alone, where an advertised schema asks for the object it describes.
    structured = unwrap_secrets(value)
    if tool.output_schema.get(_FASTMCP_WRAP_RESULT_KEY):
        return ToolResult(
            content=result.content,
            structured_content={"result": structured},
            meta={"fastmcp": {"wrap_result": True}},
        )
    return ToolResult(content=result.content, structured_content=structured)


async def _with_its_questions(result: ToolResult, returned: Any) -> ToolResult:
    """``result``, the wire's pause of ``returned``, with the questions it puts to a caller that names no subject.

    A caller that names one reads them off its subject's parked list.
    """
    if not isinstance(returned, SuspendedInteraction) or result.structured_content is None:
        return result
    from tai42_contract.states.context import current_state_context

    from tai42_skeleton.interactions.visit import normalise_started

    context = current_state_context()
    if context is not None and context.addressed_subjects() is not None:
        return result
    asks = (await normalise_started(returned)).asks
    if not asks:
        return result
    questions = [entry.model_dump(mode="json") for entry in asks]
    return ToolResult(structured_content={**result.structured_content, _ASKS_KEY: questions})


def _failure_error(name: str, exc: Exception) -> ToolError:
    """The tool error a client reads of the failure ``exc`` of a call of ``name``; one that is no refusal is logged."""
    if refusal_words(name, exc) is None:
        declined = declined_submit_text(exc)
        if declined is None:
            logger.exception("Error calling tool %r", name)
        else:
            logger.error("Error calling tool %r: %s", name, declined)
    return ToolError(tool_failure_words(name, exc))


class _McpToolCall:
    """The MCP ``tools/call`` in the wire's own form, as the ``run_tool`` seam dispatches it.

    :attr:`result` is what the client reads of the run that settled.
    """

    def __init__(self, binding: ToolBinding, context: MiddlewareContext[Any]) -> None:
        """Bind the binding the call goes through and its middleware context."""
        self._binding = binding
        self._context = context
        self._name: str = context.message.name
        self.tool_failure = ToolFailureNote()
        self.result: ToolResult | None = None

    async def dispatch(self, arguments: dict[str, Any]) -> None:
        """Run the call through the ``run_tool`` seam; the tool's own failure is the tool error a client reads of it.

        A run that failed on a terminal is not: the edge delivers its outcome whole.
        """
        try:
            await self._binding.run_tool(self._name, arguments, offload_sync=True, door_call=self)
        except Exception as exc:
            if not self.tool_failure.is_noted(exc) or isinstance(exc, RunTerminalFailed):
                raise
            raise _failure_error(self._name, exc) from exc

    async def target(self, resolved: Tool | None) -> Tool:
        """``resolved``, the tool whose connection the seam reads.

        A client runs what the server it calls serves: a name that server does not serve is an unknown tool, though
        another server of the app serves it.
        """
        fastmcp_context = self._context.fastmcp_context
        if fastmcp_context is None:
            raise RuntimeError(f"the call of tool {self._name!r} came in on no server")
        if resolved is None or await fastmcp_context.fastmcp.get_tool(self._name) is None:
            raise UnreachedToolError(self._name)
        return resolved

    async def invoke(self, tool: Tool, arguments: dict[str, Any]) -> Any:
        """Run ``tool``'s in-process body once, under the live request's context."""
        return await self.tool_failure.run_body(self._name, tool, self._binding._app.fastmcp, arguments)

    async def answer(self, tool: Tool, returned: Any) -> Any:
        """The run's value of ``returned``, noting a failure to make it as the tool's own."""
        return await self.tool_failure.make_answer(self._name, tool, returned)

    async def settle(self, scope: DispatchScope, tool: Tool, returned: Any, value: Any) -> None:
        """Make the client's result, refuse one the client would misread, and record the run.

        A park is recognised in process by its type, over the wire by the reserved marker alone. A result carrying
        that marker from a tool that cannot pause would have the client resume a run that never paused. A number JSON
        cannot carry would reach the client as a ``null``.
        """
        result = wire_result(tool, returned, value)
        signalled = isinstance(returned, ParkSignal)
        await self._binding._refuse_an_undeclared_park(
            self._name, parked=not signalled and carries_park_marker(result.structured_content)
        )
        refuse_non_finite_floats(result.structured_content, "the result")
        result = await _with_its_questions(result, returned)
        scope.observe(returned, value)
        self.result = result


class McpToolEdgeMiddleware(Middleware):
    """Send every MCP ``tools/call`` through the ``run_tool`` seam; answer ``tools/list`` with the caller's reach.

    The advertisement is a copy of the listed tool; an in-process listing
    (:func:`declared_schema_listing`) gets no advertisement, so every in-process reader sees the
    tool's declared schema. Registered INNERMOST (after the reload middleware) so a
    reload-rejected call reaches no seam.

    The call runs under the execution identity its transport bound — over HTTP the access-control
    entry's, over stdio the serving process's: the run is attributed to the caller and the
    surface's door is deposited (``mcp`` at the serving core, ``sub-mcp`` at a sub-MCP mount) with
    the caller's ``_meta["tai42/subject"]`` as its subject, so a park indexes under the caller's
    named subject. A refusal of the seam — the gate's, the door
    admission's, the authorization's — is the edge's tool error of the same words.
    """

    def __init__(self, app: TaiMCP, *, door: str) -> None:
        """Bind the app whose ``run_tool`` seam this edge calls, and its surface's door."""
        self._app = app
        self._door = door

    @override
    async def on_list_tools(
        self,
        context: MiddlewareContext[Any],
        call_next: Callable[[MiddlewareContext[Any]], Awaitable[Sequence[Tool]]],
    ) -> Sequence[Tool]:
        """List the tools the caller's reach admits at the tool gate, each pausing one with the park advertised.

        The park markers are advertised beside the declared output schema of every listed tool that
        can pause; one that can pause but declares no output schema is listed unchanged: nothing
        validates its structured content, so its park needs no advertisement. An in-process listing
        (:func:`declared_schema_listing`) is passed through unchanged.
        """
        from tai42_skeleton.tools.dispatch_gate import tools_in_reach

        if in_declared_schema_listing():
            return await call_next(context)
        listed = await call_next(context)
        reached = await tools_in_reach(self._app, [tool.name for tool in listed])
        pausing = self._app._tool_pause_registry
        return [
            tool.model_copy(update={"output_schema": park_admitting_output_schema(tool.output_schema)})
            if tool.output_schema is not None and tool.name in pausing
            else tool
            for tool in listed
            if tool.name in reached
        ]

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: Callable[[MiddlewareContext[Any]], Awaitable[Any]],
    ) -> ToolResult:
        """Dispatch the MCP ``tools/call`` through the ``run_tool`` seam, which runs the tool: ``call_next`` is not."""
        from tai42_contract.doors import DoorError
        from tai42_contract.errors import OperationError
        from tai42_contract.states.errors import StatePendingSaveFailedError, StatePendingSaveTimeoutError
        from tai42_contract.tools import UndeclaredPauseError

        from tai42_skeleton.interactions.terminal_failure import FAILED_TERMINAL_MESSAGE, failed_outcome_detail
        from tai42_skeleton.states.api_context import live_door_scope, unencodable_outcome

        name = context.message.name
        mcp_arguments = getattr(context.message, "arguments", None)
        arguments = mcp_arguments if isinstance(mcp_arguments, dict) else {}
        subject = _mcp_call_subject(context)
        with live_door_scope(self._door, subject, attribute=True):
            binding = self._app._tool_binding
            call = _McpToolCall(binding, context)
            try:
                await call.dispatch(arguments)
            except (OperationError, DoorError, UndeclaredPauseError) as exc:
                # A refusal of the seam — the gate, the door admission, the bound identity's
                # authorization before the tool ran, an undeclared park after — answers the edge's
                # tool error of its words, the refusal as its cause.
                raise ToolError(str(exc)) from exc
            except ToolError:
                # Already in the client's words: a body's own or a stage's.
                raise
            except RunTerminalFailed as exc:
                # This ``except`` sits OUTSIDE the seam on purpose — the raise first unwinds the
                # runs-index chokepoint, which records the run's terminal as ``error``; only after
                # that is the failure turned into a delivered result here.
                outcome = exc.outcome
                # This is the STRUCTURED MCP edge, so the opaque outcome is delivered WHOLE as
                # structured data — never a key read out of it, never the capped text render. An
                # outcome holding a lone surrogate or nested past the deepest answer is refused
                # LOUDLY through the edge's OWN named path before it could reach the wire serialize,
                # which would answer an unnamed transport error or nothing at all.
                refusal = unencodable_outcome(name, outcome)
                if refusal is not None:
                    raise ToolError(str(refusal)) from exc
                # The SERVER-SIDE record keeps the capped detail; only the caller delivery is whole.
                logger.exception("MCP tools/call %r failed on a terminal: %s", name, failed_outcome_detail(outcome))
                failed = ToolResult(
                    content=[TextContent(type="text", text=FAILED_TERMINAL_MESSAGE)],
                    structured_content={"error": FAILED_TERMINAL_MESSAGE, "outcome": outcome},
                    is_error=True,
                )
                try:
                    refuse_non_finite_floats(failed.structured_content, "the failed outcome")
                except NonFiniteNumberError as non_finite:
                    raise _failure_error(name, non_finite) from exc
                return failed
            except (StatePendingSaveFailedError, StatePendingSaveTimeoutError) as exc:
                # The run entry's drain refused before the tool ran (a held subject, or a save
                # that did not finish in time): the client reads the message as a named refusal.
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise _failure_error(name, exc) from exc
        if call.result is None:
            raise AssertionError("a run the seam returned has settled")
        return call.result
