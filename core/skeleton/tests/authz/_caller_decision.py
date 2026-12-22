"""The request caller's tool decision taken as a bound caller: an allow returns, a deny is asserted and returned."""

from __future__ import annotations

import pytest
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id

from tai42_skeleton.access_control.request_scopes import (
    reset_request_effective_scopes,
    reset_request_identity_claims,
    set_request_effective_scopes,
    set_request_identity_claims,
)
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.caller import authorize_caller_tool_call
from tai42_skeleton.operations.errors import PermissionDeniedError


async def _decide(name: str, arguments: dict | None = None) -> None:
    """The request caller's decision on dispatching ``name`` with ``arguments``; returns on an allow."""
    await authorize_caller_tool_call(
        name, arguments or {}, tool_registry=app._tool_registry, preset_manager=app.preset_manager
    )


def _bind_caller(user_id: str, scopes: tuple[str, ...]):
    """Bind a caller as the resource guard does — id, effective scopes and verified claims
    as one set — returning the reset thunk."""
    tokens = (
        set_request_user_id(user_id),
        set_request_effective_scopes(scopes),
        set_request_identity_claims({"sub": user_id}),
    )

    def _reset() -> None:
        reset_request_user_id(tokens[0])
        reset_request_effective_scopes(tokens[1])
        reset_request_identity_claims(tokens[2])

    return _reset


async def decide_as(user_id: str, scopes: tuple[str, ...], tool: str, arguments: dict | None = None) -> None:
    """The decision on ``tool`` for ``user_id`` holding ``scopes``; returns on an allow."""
    reset = _bind_caller(user_id, scopes)
    try:
        await _decide(tool, arguments)
    finally:
        reset()


async def denied_as(
    user_id: str, scopes: tuple[str, ...], tool: str, arguments: dict | None = None
) -> PermissionDeniedError:
    """Decide and assert the deny is a ``PermissionDeniedError``; returns it for inspection."""
    with pytest.raises(PermissionDeniedError) as excinfo:
        await decide_as(user_id, scopes, tool, arguments)
    return excinfo.value
