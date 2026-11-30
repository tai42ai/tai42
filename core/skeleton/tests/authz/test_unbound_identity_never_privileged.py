"""No authority reader treats an UNBOUND execution identity as privileged.

Every door binds the identity a run acts as before it starts; a code path that reaches a reader
with none bound (``get_execution_identity() is None``) fail-closes there: it denies, raises, or
resolves to a non-privileged principal — never a fabricated or default-privileged outcome, and
never the request-scope caller as a stand-in. These tests pin that present-design invariant
across each reader.
"""

from __future__ import annotations

from typing import cast

import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.interactions import reset_resume_continuation_tool, set_resume_continuation_tool

from tai42_skeleton.access_control import user as user_module
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.authz.check import check
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions.ask.park import resolve_async_continuation
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations.errors import OperationFailedError, PermissionDeniedError
from tai42_skeleton.operations.registry import OperationMetadata

from .._fakes.ownership_check import set_ownership_gate


async def test_tool_edge_check_denies_unbound_external_caller() -> None:
    # The tool-edge authorization entry point: with the gate ON, no execution identity bound,
    # and an external caller carrying no resolvable id, the check DENIES fail-closed rather
    # than falling through to any privileged term of the tail.
    assert get_execution_identity() is None
    with pytest.raises(PermissionDeniedError):
        await check(
            CallerIdentity(user_id=None, is_internal=False),
            cast(OperationMetadata, object()),
            {},
            settings=AccessControlSettings(enable=True),
        )


async def test_resolve_caller_raises_when_no_identity_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    # The operations authority: gate ON and no execution identity bound — the acting-principal
    # resolution RAISES the typed failure rather than escalating an unbound dispatch to an
    # admin caller.
    monkeypatch.setattr(authority, "access_control_settings", lambda: AccessControlSettings(enable=True))
    set_ownership_gate(monkeypatch, enable=True)
    assert get_execution_identity() is None
    with pytest.raises(OperationFailedError):
        await authority.resolve_caller()


def test_acting_principal_is_absent_and_unrestricted_when_unbound() -> None:
    # The isolation seam's reads: with no execution identity bound there is no acting
    # principal and nothing to confine to — never a fabricated one.
    assert get_execution_identity() is None
    assert user_module.acting_principal() is None
    assert user_module.restricted_identity() is None


async def test_resolve_shared_connection_refuses_with_no_identity() -> None:
    # The shared-connection facade: it reads the execution identity FIRST and refuses before any
    # lookup when none is bound, so an identity-less door never receives the deployment's credential.
    assert get_execution_identity() is None
    with pytest.raises(ConnectionRefusedByResolverError, match="no execution identity bound"):
        await TaiMCP._resolve_shared_connection(cast(TaiMCP, object()), "acme_connection", "conn-1")


def test_async_continuation_refuses_with_no_identity() -> None:
    # The async-park resume binding: with a resuming driver bound but no execution identity to
    # rebind the continuation as, it RAISES rather than persisting a question no answer could
    # resume under an authority.
    token = set_resume_continuation_tool("resume_tool")
    try:
        assert get_execution_identity() is None
        with pytest.raises(RuntimeError, match="bound execution identity"):
            resolve_async_continuation()
    finally:
        reset_resume_continuation_tool(token)
