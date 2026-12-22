"""Authorize the LIVE caller to dispatch a caller-SUBMITTED tool name at an async run-any-tool door.

``submit_run`` and ``create_schedule`` run a caller-supplied ``tool_name`` DETACHED from
the request: the run's own dispatch decides at the ``run_tool`` seam only when it runs,
long after the request answered, so a refusal there is a recorded failed run, never the
caller's answer. Their doors therefore make the decision themselves, before recording or
scheduling the run, against the request caller's own identity — never a bound execution identity.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app

from tai42_skeleton.authz.caller import authorize_caller_tool_call


async def authorize_submitted_tool(tool_name: str, arguments: dict[str, Any]) -> None:
    """Authorize the current caller to dispatch ``tool_name`` with ``arguments``.

    The request caller's decision (:func:`authorize_caller_tool_call`) over the live registries.
    Raises ``PermissionDeniedError`` (403) on a deny and the retriable
    ``OperationSurfaceUnsettledError`` (503) mid-rebuild.
    """
    # ``_tool_registry`` / ``preset_manager`` forward to the epoch's serving core; at
    # request dispatch an epoch is always installed, so both resolve. The ``None``
    # defaults cover only a pre-serving-core app (a bare test double) — never a missing
    # epoch, which the properties raise on.
    await authorize_caller_tool_call(
        tool_name,
        arguments,
        tool_registry=getattr(tai42_app, "_tool_registry", None),
        preset_manager=getattr(tai42_app, "preset_manager", None),
    )
