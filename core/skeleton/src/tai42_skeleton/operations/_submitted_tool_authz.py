"""Authorize the LIVE caller to dispatch a caller-SUBMITTED tool name at an async run-any-tool door.

``submit_run`` and ``create_schedule`` run a caller-supplied ``tool_name`` DETACHED from
the request: the run's own dispatch decides at the ``run_tool`` seam only when it runs,
long after the request answered, so a refusal there is a recorded failed run, never the
caller's answer. Their doors therefore make the decision themselves, before recording or
scheduling the run, against the request caller's own identity — never a bound execution identity.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from tai42_contract.app import tai42_app

from tai42_skeleton.authz.caller import authorize_caller_tool_call

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP


async def authorize_submitted_tool(tool_name: str, arguments: dict[str, Any]) -> None:
    """Authorize the current caller to dispatch ``tool_name`` with ``arguments``.

    The request caller's decision (:func:`authorize_caller_tool_call`) over the live tool surface.
    Raises ``PermissionDeniedError`` (403) on a deny and the retriable
    ``OperationSurfaceUnsettledError`` (503) while the operation surface is empty.
    """
    app = cast("TaiMCP", tai42_app)
    await authorize_caller_tool_call(tool_name, arguments, tools=app.tools, preset_manager=app.preset_manager)
