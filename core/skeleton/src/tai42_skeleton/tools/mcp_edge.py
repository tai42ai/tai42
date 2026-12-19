"""The MCP edge of the tool path: ``tools/call`` through the ``run_tool`` seam, and the park on ``tools/list``.

An MCP ``tools/call`` is one more door into the one ``ToolBinding.run_tool`` seam: the edge's
middleware hands the seam the call in the wire's own form (:class:`_McpToolCall` — fastmcp's
``Tool.run`` producing the ``ToolResult``, and the wire markers read back as the dispatch's
outcome), so the gate, the door admission, the runs-index row, the authorization and the retry
are the seam's, never the edge's. On ``tools/list`` the edge advertises the park markers beside
the declared output schema of every tool that can pause, so an MCP client's schema validation
accepts a park.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.server.middleware import Middleware
from tai42_contract.interactions import (
    RESUME_BUFFERED_MARKER_SCHEMA,
    SUSPENDED_INTERACTION_MARKER_SCHEMA,
    ResumeBuffered,
)
from tai42_kit.interactions.park_marker import read_resume_buffered_marker, read_suspended_interaction_marker

from tai42_skeleton.tools.binding.argument_refusal import wording_refused_arguments
from tai42_skeleton.tools.binding.transformed_run import refuse_unpresented_arguments
from tai42_skeleton.tools.run_value import (
    UnencodableLeafError,
    _jsonable_or_keep_walkable,
    _tool_result_value,
    find_lone_surrogate,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastmcp.server.middleware import MiddlewareContext
    from fastmcp.tools import Tool
    from tai42_contract.states import StateSubject

    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.tools.binding import ToolBinding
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


def _refuse_unencodable_mcp_result(name: str, result: Any) -> None:
    """Raise a fastmcp ``ToolError`` if the MCP ``tools/call`` ``result`` cannot be JSON-encoded.

    Walks the ``ToolResult``'s structured content and every content block's JSON-reduced form
    for a lone UTF-16 surrogate — either carries the tool's reduced return — and, on a hit,
    raises the edge's own tool-error type naming the tool and the offending JSON path, before
    fastmcp's wire serialization would throw an unnamed transport error on the same value.
    """
    from fastmcp.exceptions import ToolError

    path = find_lone_surrogate(getattr(result, "structured_content", None))
    if path is None:
        for block in getattr(result, "content", None) or ():
            # A block the reducer cannot render surfaces as ``UnencodableLeafError`` carrying its
            # path; a surrogate it kept walkable is found by the detector. Either names the leaf.
            try:
                path = find_lone_surrogate(_jsonable_or_keep_walkable(block))
            except UnencodableLeafError as exc:
                path = exc.path
            if path is not None:
                break
    if path is not None:
        raise ToolError(f"tool {name!r} produced a result that cannot be JSON-encoded at {path}")


# fastmcp's result-wrap flag: a declared schema carrying it wraps a non-object return under
# ``properties.result``, and fastmcp's client unwraps by reading this flag and that property at the
# schema ROOT.
_FASTMCP_WRAP_RESULT_KEY = "x-fastmcp-wrap-result"


def park_admitting_output_schema(declared: dict[str, Any]) -> dict[str, Any]:
    """The output schema an MCP edge advertises for a tool that can pause and declares ``declared``.

    ``anyOf`` the declared schema and the two park markers (the suspended interaction and the
    resume-buffered partial), so an MCP client that validates ``structuredContent`` against the
    advertised schema accepts a park as well as the tool's result, and still refuses a result that
    matches neither. ``$defs`` sit at the composed root, since a ``$ref`` resolves against the
    root. fastmcp's wrap flag and the wrapped ``result`` property are restated at the root, where
    fastmcp's client reads them to unwrap a wrapped result. Nothing else is hoisted, and
    ``declared`` is never mutated.
    """
    branch = {key: value for key, value in declared.items() if key != "$defs"}
    composed: dict[str, Any] = {"anyOf": [branch, SUSPENDED_INTERACTION_MARKER_SCHEMA, RESUME_BUFFERED_MARKER_SCHEMA]}
    if "$defs" in declared:
        composed["$defs"] = declared["$defs"]
    if declared.get(_FASTMCP_WRAP_RESULT_KEY):
        composed[_FASTMCP_WRAP_RESULT_KEY] = True
        composed["properties"] = {"result": declared["properties"]["result"]}
    return composed


# Armed for the span of an in-process tool listing (``ToolBinding.get_tools``). The listing runs
# the server's whole middleware chain, so every in-process reader sees each tool's schema shaped
# as the server shapes it for any client (``$ref`` inlined); the park markers are added to a
# pausing tool's output schema only on a listing that is NOT armed — an MCP ``tools/list``.
_declared_schema_listing: ContextVar[bool] = ContextVar("tai42_declared_schema_listing", default=False)


@contextmanager
def declared_schema_listing() -> Iterator[None]:
    """Arm, for its span, a tool listing that keeps every pausing tool's declared output schema.

    :class:`McpToolEdgeMiddleware` adds no park markers to a listing made inside this span.
    """
    token = _declared_schema_listing.set(True)
    try:
        yield
    finally:
        _declared_schema_listing.reset(token)


def _park_markers(result: Any) -> tuple[Any, Any]:
    """The suspended-interaction marker and, where there is none, the resume-buffered marker ``result`` carries."""
    structured = getattr(result, "structured_content", None)
    marker = read_suspended_interaction_marker(structured)
    return marker, read_resume_buffered_marker(structured) if marker is None else None


class _McpToolCall:
    """The MCP ``tools/call`` in the wire's own form, as the ``run_tool`` seam dispatches it."""

    def __init__(
        self,
        binding: ToolBinding,
        context: MiddlewareContext[Any],
        call_next: Callable[[MiddlewareContext[Any]], Awaitable[Any]],
    ) -> None:
        """Bind the binding the call goes through, its middleware context and fastmcp's chain, which runs the tool."""
        self._binding = binding
        self._context = context
        self._call_next = call_next
        self._name: str = context.message.name

    async def invoke(self, arguments: dict[str, Any]) -> Any:
        """Run the tool through fastmcp's own call on the dispatched ``arguments``; one attempt."""
        self._context.message.arguments = arguments
        try:
            return await self._call_next(self._context)
        except (ValidationError, ToolError):
            tool = await self._binding.resolve_door_target(self._name)
            with wording_refused_arguments(self._name, tool, arguments):
                refuse_unpresented_arguments(tool, arguments)
                raise

    def parked(self, result: Any) -> bool:
        """Whether ``result`` carries a park marker in its structured content."""
        return any(found is not None for found in _park_markers(result))

    async def settle(self, scope: DispatchScope, result: Any) -> None:
        """Refuse a result the wire cannot encode, else record it on ``scope``: a park or the reduced output.

        A lone UTF-16 surrogate in the structured content or in any content block's JSON-reduced
        form is refused BEFORE fastmcp serializes the ``ToolResult``, so the call answers a loud,
        named tool error instead of the transport 500 that encode would throw.
        PARK recognition is explicit, never defaulted: a parked call returns the reserved
        suspended-interaction marker in its structured content and records ``park`` with its
        interaction id; a resume that left sibling asks open returns the reserved resume-buffered
        marker. A well-formed non-park result records ``success``. A park that instead surfaced as
        a raised error is recorded ``error`` by the chokepoint's exception path, so a park is never
        silently recorded as success.
        """
        _refuse_unencodable_mcp_result(self._name, result)
        marker, buffered = _park_markers(result)
        if marker is not None:
            scope.observe_park(marker["interaction_id"], output=getattr(result, "structured_content", None))
        elif buffered is not None:
            # A resume-buffered partial is observed as the object the in-process door observes,
            # so both doors record it alike.
            scope.observe(ResumeBuffered(remaining_ids=buffered["remaining_ids"]))
        else:
            # Observe the tool's REDUCED output, not the opaque ``ToolResult`` wrapper, so the
            # binding's update jq runs over the same value the in-process door observes (its raw
            # return); the wrapper carries no tool field and is not even JSON-serializable.
            scope.observe(_tool_result_value(result))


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

        if _declared_schema_listing.get():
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

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: Callable[[MiddlewareContext[Any]], Awaitable[Any]],
    ) -> Any:
        """Dispatch the MCP ``tools/call`` through the ``run_tool`` seam; ``call_next`` is its invocation."""
        from fastmcp.exceptions import ToolError
        from fastmcp.tools.base import ToolResult
        from mcp.types import TextContent
        from tai42_contract.doors import DoorError
        from tai42_contract.errors import OperationError
        from tai42_contract.interactions import RunTerminalFailed
        from tai42_contract.states.errors import StatePendingSaveFailedError, StatePendingSaveTimeoutError
        from tai42_contract.tools import UndeclaredPauseError

        from tai42_skeleton.interactions.terminal_failure import FAILED_TERMINAL_MESSAGE, failed_outcome_detail
        from tai42_skeleton.states.api_context import live_door_scope, unencodable_outcome

        name = context.message.name
        mcp_arguments = getattr(context.message, "arguments", None)
        arguments = mcp_arguments if isinstance(mcp_arguments, dict) else {}
        subject = _mcp_call_subject(context)
        with live_door_scope(self._door, subject, attribute=True):
            try:
                binding = self._app._tool_binding
                return await binding.run_tool(name, arguments, door_call=_McpToolCall(binding, context, call_next))
            except (OperationError, DoorError, UndeclaredPauseError) as exc:
                # A refusal of the seam — the gate, the door admission, the bound identity's
                # authorization before the tool ran, an undeclared park after — answers the edge's
                # tool error of its words, the refusal as its cause.
                raise ToolError(str(exc)) from exc
            except ToolError as exc:
                # A driver's FAILED terminal RAISES ``RunTerminalFailed`` in the tool body;
                # fastmcp's ``call_tool`` core wraps any body raise into a ``ToolError``
                # (``raise ToolError(...) from e``) BEFORE ``call_next`` returns, so the terminal
                # failure arrives here as a ``ToolError`` whose ``__cause__`` is the
                # ``RunTerminalFailed``. The CAUSE is read, never the message: under
                # ``mask_error_details`` the message is generic, but the chained cause is
                # preserved regardless. This ``except`` sits OUTSIDE the seam on purpose — the
                # raise first unwinds the runs-index chokepoint, which records the run's terminal
                # as ``error``; only after that is the failure turned into a delivered result
                # here. Every other ``ToolError`` re-raises unchanged.
                cause = exc.__cause__
                if not isinstance(cause, RunTerminalFailed):
                    raise
                outcome = cause.outcome
                # This is the STRUCTURED MCP edge, so the opaque outcome is delivered WHOLE as
                # structured data — never a key read out of it, never the capped text render. An
                # outcome a JSON encoder cannot render is refused LOUDLY through the edge's OWN
                # named path before it could reach the wire serialize as an unnamed transport error.
                refusal = unencodable_outcome(name, outcome)
                if refusal is not None:
                    raise ToolError(str(refusal)) from exc
                # The SERVER-SIDE record keeps the capped detail; only the caller delivery is whole.
                logger.exception("MCP tools/call %r failed on a terminal: %s", name, failed_outcome_detail(outcome))
                return ToolResult(
                    content=[TextContent(type="text", text=FAILED_TERMINAL_MESSAGE)],
                    structured_content={"error": FAILED_TERMINAL_MESSAGE, "outcome": outcome},
                    is_error=True,
                )
            except (StatePendingSaveFailedError, StatePendingSaveTimeoutError) as exc:
                # The run entry's drain refused before the tool ran (a held subject, or a save
                # that did not finish in time): the client reads the message as a named refusal.
                raise ToolError(str(exc)) from exc
