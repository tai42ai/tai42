"""The request caller's decision on a named tool dispatch."""

from __future__ import annotations

from typing import Any

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.authz.check import check
from tai42_skeleton.authz.identity import resolve_caller_identity
from tai42_skeleton.authz.resolver import resolve_dispatch


async def authorize_caller_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    tool_registry: Any | None,
    preset_manager: Any | None,
) -> None:
    """Authorize the request caller to dispatch ``tool_name`` with ``arguments``.

    The name is resolved through presets and extension branches to the operation it runs and the
    arguments it runs with, then decided by :func:`check` against the request caller — a call with no
    caller logged in is refused while access control is on. A non-operation target takes no per-call
    decision. With access control off no decision is made and nothing is resolved.

    Raises ``PermissionDeniedError`` on a deny and the retriable ``OperationSurfaceUnsettledError``
    while the operation surface rebuilds.
    """
    settings = access_control_settings()
    if not settings.enable:
        return
    resolved = resolve_dispatch(tool_name, arguments, tool_registry=tool_registry, preset_manager=preset_manager)
    if resolved is None:
        return
    await check(resolve_caller_identity(), resolved.operation, resolved.call_arguments, settings=settings)
