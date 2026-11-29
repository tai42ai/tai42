"""The dispatch gate: the checks every dispatch passes before its tool body runs.

A dispatch is refused here before anything runs — no dispatch scope, no runs-index row, no
invoked-tool deposit. The gate asks, in order, the preset's use of the one ownership check
(a disabled preset, or one out of the caller's reach, is refused; a record out of reach is
never said to exist) and then the run-time tier fence.

The gate is ONE function (:func:`enforce_dispatch_gate`) called at each seam a dispatch can
reach the tool BODY through, so no door carries its own copy: the in-process
:meth:`~tai42_skeleton.tools.binding.ToolBinding.run_tool` seam, the agent tool-dispatch door
(:meth:`~tai42_skeleton.tools.binding.ToolBinding._client_call`, the call behind the
client-tool handle an in-process agent invokes, which reaches the body directly), and the MCP
tool-call edge, which reaches ``Tool.run`` directly through the FastMCP middleware chain and
so enforces the gate itself through :class:`DispatchGateMiddleware`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from tai42_contract.errors import OperationError

from tai42_skeleton.tools.tier import enforce_run_tier

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tai42_skeleton.app.server import TaiMCP


async def enforce_dispatch_gate(app: TaiMCP, key: str) -> None:
    """Refuse a dispatch of ``key`` the caller may not make, before its body runs.

    Raises the one ownership check's typed error for a preset (or a branch of one) the caller
    may not use, then the fence's ``ForbiddenError`` for a ``fenced``/``secret`` tool a
    non-administrator runs; both are operation errors.
    """
    # Deferred: the ownership module imports the app, which imports this seam.
    from tai42_skeleton.operations.presets.ownership import assert_dispatch_usable

    await assert_dispatch_usable(key)
    await enforce_run_tier(app, key)


class DispatchGateMiddleware(Middleware):
    """Enforce the dispatch gate at the MCP session tool-call edge.

    A refusal raises a :class:`~fastmcp.exceptions.ToolError` carrying the gate's own text.
    Installed on the main server and every sub-MCP mount (mirroring ``AuthzMiddleware``) and
    added before the dispatch-scope middleware so a refused call opens no scope.
    """

    def __init__(self, app: TaiMCP) -> None:
        """Store the app whose registries the gate reads."""
        self._app = app

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: Callable[[MiddlewareContext[Any]], Awaitable[Any]],
    ) -> Any:
        """Enforce the dispatch gate at the MCP tool-call edge, then continue the chain."""
        try:
            await enforce_dispatch_gate(self._app, context.message.name)
        except OperationError as exc:
            raise ToolError(str(exc)) from exc
        return await call_next(context)
