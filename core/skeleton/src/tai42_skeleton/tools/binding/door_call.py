"""A door's own form of the tool call the ``run_tool`` seam dispatches for it.

The seam gates, admits, scopes, authorizes and retries every dispatch, whichever door makes it, and
has the run's value made of the body's return once the attempts are over. What differs by door is a
:class:`DoorCall`: the tool its call runs, how the body is invoked once and the run's value made of
its return, and what the door makes of the run for its caller — the in-process call's here
(:class:`InProcessCall`), the MCP ``tools/call`` edge's and the client-tool handle's with those doors.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Protocol, override

from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.binding.in_process_run import in_process_answer, in_process_body
from tai42_skeleton.tools.failed_result import ResultFailure, result_failure
from tai42_skeleton.tools.tool_errors import is_tool_failure

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.tools.base import Tool

    from tai42_skeleton.tools.dispatch_scope import DispatchScope


class DoorCall(Protocol):
    """One door's call of a tool and its reading of the run."""

    async def target(self, resolved: Tool | None) -> Tool:
        """The tool this call runs, decided once; ``resolved`` is what the seam resolved its name to, if anything."""
        ...

    async def invoke(self, tool: Tool, arguments: dict[str, Any]) -> Any:
        """The return of one run of ``tool``'s body (one attempt) on the dispatched ``arguments``.

        ``arguments`` are the call's arguments as the seam dispatches them, any binding injection applied.
        """
        ...

    async def answer(self, tool: Tool, returned: Any) -> Any:
        """The run's value of ``returned``, the return of ``tool``'s body; making it can run the tool's own code."""
        ...

    async def settle(self, scope: DispatchScope, tool: Tool, returned: Any, value: Any) -> None:
        """Make the door's own form of the run where it has one, refusing what it cannot carry, then record the run.

        ``returned`` is the body's return and ``value`` the run's value made of it, what ``scope`` observes.
        """
        ...


class InProcessCall(DoorCall):
    """The in-process call of ``name``: the resolved tool's body, whose run's value is its answer as it is."""

    def __init__(self, name: str, fastmcp: FastMCP) -> None:
        """Bind the name the call dispatches and the server its body's context is of."""
        self._name = name
        self._fastmcp = fastmcp

    @override
    async def target(self, resolved: Tool | None) -> Tool:
        """``resolved``; a name that resolves to no tool raises :class:`UnknownToolError`."""
        if resolved is None:
            raise UnknownToolError(self._name)
        return resolved

    @override
    async def invoke(self, tool: Tool, arguments: dict[str, Any]) -> Any:
        """Run ``tool``'s in-process body once."""
        return await in_process_body(self._name, tool, self._fastmcp)(arguments)

    @override
    async def answer(self, tool: Tool, returned: Any) -> Any:
        """``returned`` reduced, then staged."""
        return await in_process_answer(self._name, tool, returned)

    @override
    async def settle(self, scope: DispatchScope, tool: Tool, returned: Any, value: Any) -> None:
        """Record the run."""
        scope.observe(returned, value)


class FailureNotingCall(InProcessCall):
    """The in-process call of a door that raises a failed call's result; :attr:`failure` is the one met, if any."""

    failure: ResultFailure | None = None

    async def settle(self, scope: DispatchScope, tool: Tool, returned: Any, value: Any) -> None:
        """Note the failure ``returned`` stands for, then record the run."""
        self.failure = result_failure(returned)
        await super().settle(scope, tool, returned, value)


class ToolFailureNote:
    """The tool's own last failure in a door's call, so the door tells it from the seam's errors around it.

    It is one its body raised, or one met making its answer.
    """

    def __init__(self) -> None:
        """Start with no failure noted."""
        self._failure: Exception | None = None

    async def run_body(self, name: str, tool: Tool, fastmcp: FastMCP, arguments: dict[str, Any]) -> Any:
        """Run ``tool``'s in-process body once on ``arguments``, noting the body's own failure before it propagates."""
        with self._noting():
            return await in_process_body(name, tool, fastmcp)(arguments)

    async def make_answer(self, name: str, tool: Tool, returned: Any) -> Any:
        """Make the run's value of ``returned``, noting what making it raised before it propagates."""
        with self._noting():
            return await in_process_answer(name, tool, returned)

    @contextmanager
    def _noting(self) -> Iterator[None]:
        """Note the tool's own failure raised inside the block."""
        try:
            yield
        except Exception as exc:
            if is_tool_failure(exc):
                self._failure = exc
            raise

    def is_noted(self, exc: BaseException) -> bool:
        """Whether ``exc`` is the tool's own last failure this note holds."""
        return exc is self._failure


__all__ = ["DoorCall", "FailureNotingCall", "InProcessCall", "ToolFailureNote"]
