"""A door's own form of the tool call the ``run_tool`` seam dispatches for it.

The seam gates, admits, scopes, authorizes and retries every dispatch, whichever door makes it; a
door whose wire carries the call and its result in a form of its own — the MCP ``tools/call``
edge, the client-tool handle an in-process agent invokes — hands the seam a :class:`DoorCall`:
how the body is invoked once, whether its result is a park signal, and what the call answers of the
result and records on the dispatch scope.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from tai42_skeleton.tools.dispatch_scope import DispatchScope


class DoorCall(Protocol):
    """One door's invocation of the tool body and its reading of the body's result."""

    async def invoke(self, arguments: dict[str, Any]) -> Any:
        """Run the tool body once (one attempt) on the dispatched ``arguments``; its result in the door's form.

        ``arguments`` are the call's arguments as the seam dispatches them, any binding injection applied.
        """
        ...

    def parked(self, result: Any) -> bool:
        """Whether ``result`` is a park signal in the door's form."""
        ...

    async def settle(self, scope: DispatchScope, result: Any) -> Any:
        """Refuse a result the door cannot deliver, else record it on ``scope`` and return what the call answers."""
        ...
