"""Binds registered tools as framework-neutral :class:`~tai42_contract.tools.ClientTool` handles.

An in-process agent engine drives a bound tool through its handle: the handle carries the full
registered name, the description and the argument schema the MCP edge advertises, and its
``invoke`` dispatches the tool through the one ``run_tool`` seam (the gate, the dispatch scope,
the execution-identity gate, the retry, the undeclared-park refusal) in the handle's own form:
the registration it runs, what the handle hands of the result
(:mod:`~tai42_skeleton.tools.binding.client_result`), and the seam's refusal of the call and the
tool's own failure, its body's or one met making its answer, as a model-visible
:class:`~tai42_contract.tools.ClientToolError`; every other error, the ask park seam's caller-ask
refusal among them, propagates raw. The adaptation to any one engine's tool type lives with that
engine.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from fastmcp.tools.base import Tool
from fastmcp.tools.function_tool import FunctionTool
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.interactions import ParkSignal, RunTerminalFailed
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.tools import ClientTool, ClientToolError
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.llm.models import check_tool_name
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.operations.errors import ForbiddenError, PermissionDeniedError
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.tools.binding.branch import _BranchBindingMixin
from tai42_skeleton.tools.binding.client_result import handed_result
from tai42_skeleton.tools.binding.dispatch import _DispatchMixin
from tai42_skeleton.tools.binding.door_call import BodyFailureNote
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.dispatch_scope import DispatchScope
from tai42_skeleton.tools.tool_errors import body_failure_words, refusal_words

logger = logging.getLogger(__name__)

# The seam's refusals of a call, before the tool's body runs: the tier fence, the caller's reach
# (a no-caller dispatch, a preset out of reach or disabled), the identity's authorization, the call's
# connection, and the tool no longer registered under its name.
_SEAM_REFUSALS = (
    ForbiddenError,
    PermissionDeniedError,
    RecordOutOfReachError,
    RecordDisabledError,
    ConnectionRefusedByResolverError,
    UnknownToolError,
)


@dataclass(frozen=True)
class BoundClientTool:
    """A registered tool bound for in-process use; implements :class:`~tai42_contract.tools.ClientTool`."""

    name: str
    description: str
    input_schema: dict[str, Any]
    _call: Callable[[Mapping[str, Any]], Awaitable[Any]] = field(repr=False)

    async def invoke(self, arguments: Mapping[str, Any]) -> Any:
        """Run the tool once with ``arguments``."""
        return await self._call(arguments)


def _body_failure_error(tool_name: str, exc: Exception) -> ClientToolError:
    """The model-visible :class:`ClientToolError` for the tool's OWN failure ``exc``, its body's or its answer's.

    A driver's FAILED terminal RAISES :class:`RunTerminalFailed` carrying the outcome WHOLE: an
    agent loop reads a tool failure as TEXT, so the whole opaque outcome is rendered as JSON text
    (the contract helper, reading no key inside it, naming no engine). A platform refusal the body
    met, and a refusal of the tool's own arguments or answer, answers the refusal's words; a tool
    error it raised answers its own words. None is logged as a failure. Any other failure of the
    tool becomes the generic named tool error.
    """
    if isinstance(exc, RunTerminalFailed):
        return ClientToolError(tool_name, failed_outcome_text(exc.outcome))
    if refusal_words(tool_name, exc) is None:
        logger.warning("in-process tool %r failed: %s", tool_name, error_text(exc), exc_info=exc)
    return ClientToolError(tool_name, body_failure_words(tool_name, exc))


class _ClientToolCall:
    """One client-tool handle's call in the handle's own form, as the ``run_tool`` seam dispatches it.

    Remembers the tool's own last failure, its body's or one met making its answer, so the handle maps
    that failure — and nothing of the seam around it (the gate, the identity gate, the park refusal) — to a
    model-visible tool error once the seam's retry has spent its attempts; and what the handle hands of the
    run that settled, :attr:`handed`.
    An undeclared park and the ask park seam's caller-ask refusal
    (:class:`~tai42_contract.interactions.CallerAskNoLanding`) met in the body are no failure of its own:
    both propagate raw.
    """

    def __init__(self, binding: _ClientToolsMixin, tool_obj: Tool) -> None:
        """Bind the handle's tool, the registration the handle was built over."""
        self._binding = binding
        self._tool_obj = tool_obj
        self.body_failure = BodyFailureNote()
        self.handed: Any = None

    async def target(self, resolved: Tool | None) -> Tool:
        """The tool the handle was built over, or under a bound identity the LIVE one of its name, ``resolved``.

        Under an identity the registration decided about is the one that runs — a handle outlives an agent turn,
        and a preset re-based or deleted mid-turn would otherwise run its stale body; a vanished registration
        fails loudly as an unknown tool.
        """
        if self._binding._bound_execution_identity() is None:
            return self._tool_obj
        if resolved is None:
            raise UnknownToolError(self._tool_obj.name)
        return resolved

    async def invoke(self, tool: Tool, arguments: dict[str, Any]) -> Any:
        """Run ``tool``'s in-process body once on ``arguments``."""
        return await self.body_failure.run_body(self._tool_obj.name, tool, self._binding._app.fastmcp, arguments)

    async def answer(self, tool: Tool, returned: Any) -> Any:
        """The run's value of ``returned``, noting a failure to make it as the tool's own."""
        return await self.body_failure.make_answer(self._tool_obj.name, tool, returned)

    async def settle(self, scope: DispatchScope, tool: Tool, returned: Any, value: Any) -> None:
        """Make what the handle hands of the run, a park signal excepted, and record the run."""
        if not isinstance(value, ParkSignal):
            self.handed = handed_result(tool, returned, value)
        scope.observe(value)


class _ClientToolsMixin(_DispatchMixin, _BranchBindingMixin):
    """Binds registered tools as framework-neutral handles an in-process agent engine invokes."""

    async def get_client_tools(self, names: list[str] | None = None) -> list[ClientTool]:
        """The framework-neutral handles of the tools named in ``names`` (all when ``None``).

        An unknown name raises :class:`UnknownToolError`; a name longer than a bound tool name may be
        raises ``ToolNameTooLongError`` (never truncated). Each handle advertises the tool's
        ``parameters`` — the schema the MCP edge advertises, injected Context/``Depends`` parameters
        stripped — and its description.
        """
        tools = await self.get_tools()
        for name in names or []:
            if name not in tools:
                raise UnknownToolError(name)
        handles: list[ClientTool] = []
        for name, tool_obj in tools.items():
            if names and name not in names:
                continue
            check_tool_name(name)
            handles.append(
                BoundClientTool(
                    name=name,
                    description=tool_obj.description or "",
                    input_schema=tool_obj.parameters,
                    _call=self._client_call(tool_obj),
                )
            )
        return handles

    def _client_call(self, tool_obj: Tool) -> Callable[[Mapping[str, Any]], Awaitable[Any]]:
        """The call one handle's ``invoke`` runs: a dispatch of the tool through the ``run_tool`` seam.

        The seam gates, scopes, authorizes and retries it and refuses an undeclared park; the
        handle's own form (:class:`_ClientToolCall`) says which registration runs and makes what it
        hands of the result. The tool's own failure, its body's or one met making its answer, and the
        seam's refusal of the call (:data:`_SEAM_REFUSALS`, in the seam's own words, chained from its
        error) reach the model as a :class:`ClientToolError`; every other error of the seam propagates
        raw, the ask park seam's caller-ask refusal among them. A park signal is returned as it is. The
        model never sees a secret value: the engine feeds a result to the model, its checkpoint and its
        trace, so a wrapped secret is masked before it leaves here.
        """
        name = tool_obj.name
        if not isinstance(tool_obj, FunctionTool | PresetTool):
            raise TypeError(
                f"cannot bind {type(tool_obj).__name__} {name!r} as a client tool: "
                "expected a FunctionTool or PresetTool"
            )

        async def call(arguments: Mapping[str, Any]) -> Any:
            door_call = _ClientToolCall(self, tool_obj)
            try:
                result = await self.run_tool(name, without_unset(arguments), door_call=door_call)
            except Exception as exc:
                if door_call.body_failure.is_noted(exc):
                    raise _body_failure_error(name, exc) from exc
                if isinstance(exc, _SEAM_REFUSALS):
                    raise ClientToolError(name, str(exc)) from exc
                raise
            return result if isinstance(result, ParkSignal) else door_call.handed

        return call
