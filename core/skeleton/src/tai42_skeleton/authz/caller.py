"""The request caller's decision on a named tool dispatch."""

from __future__ import annotations

from typing import Any

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.authz.check import check, external_caller_id
from tai42_skeleton.authz.identity import resolve_caller_identity
from tai42_skeleton.authz.resolver import resolve_dispatch


async def authorize_caller_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    tools: Any | None,
    preset_manager: Any | None,
) -> None:
    """Authorize the request caller to dispatch ``tool_name`` with ``arguments``.

    With access control on, a call with no caller logged in is refused whatever it targets. A logged-in
    caller's call is resolved through presets and extension branches to the operation it runs and the
    arguments of each call it makes of it, and each is decided by :func:`check`; a non-operation target
    takes no per-call decision. With access control off no decision is made and nothing is resolved.

    Raises ``PermissionDeniedError`` on a deny and the retriable ``OperationSurfaceUnsettledError``
    while the operation surface is empty.
    """
    settings = access_control_settings()
    if not settings.enable:
        return
    caller = resolve_caller_identity()
    external_caller_id(caller)
    resolved = await resolve_dispatch(tool_name, arguments, tools=tools, preset_manager=preset_manager, detached=True)
    if resolved is None:
        return
    for call_arguments in resolved.calls:
        await check(caller, resolved.operation, call_arguments, settings=settings)
