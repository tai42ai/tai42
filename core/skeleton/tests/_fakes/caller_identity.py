"""Bind a caller as the HTTP guard binds it for a request: its execution identity and its caller id.

``owner`` set makes the caller a minted key acting as that owner (a non-administrator's owned
key is restricted to its OWN key); ``owner=None`` an account, or an ownerless key, acting as
itself. ``user_id=None`` binds nothing: no caller. :func:`executing_as` binds a given identity alone,
the secret-read capability left as it is. :func:`gate_on_with_built_keys` turns the gate on for a
door's bind without a policy store.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, CallerIdentity

from .access_control_gate import set_execution_gate


def caller_identity(
    user_id: str, *, owner: str | None = None, is_admin: bool = False, principal_is_admin: bool | None = None
) -> CallerIdentity:
    """The identity a request by ``user_id`` (owned by ``owner`` when given) acts as.

    ``principal_is_admin`` left ``None`` is ``is_admin``: an administrator's verdict on owner-capped grants holds only
    where its principal is an administrator.
    """
    return CallerIdentity(
        user_id=user_id,
        principal=owner if owner is not None else user_id,
        claims={} if owner is None else {OWNER_USER_ID_CLAIM: owner},
        is_admin=is_admin,
        principal_is_admin=is_admin if principal_is_admin is None else principal_is_admin,
        key_fingerprint="",
    )


@contextmanager
def bound_request_caller_id(user_id: str | None) -> Iterator[None]:
    """Bind ``user_id`` as the request's caller id for the block, as the guard binds it (``None``: no caller)."""
    token = set_request_user_id(user_id)
    try:
        yield
    finally:
        reset_request_user_id(token)


@contextmanager
def bound_caller_identity(
    user_id: str | None, *, owner: str | None = None, is_admin: bool = False, principal_is_admin: bool | None = None
) -> Iterator[CallerIdentity | None]:
    """Bind :func:`caller_identity` and ``user_id`` as the request's caller for the block; nothing for ``None``."""
    if user_id is None:
        yield None
        return
    with (
        bound_request_caller_id(user_id),
        execution_identity_scope(
            caller_identity(user_id, owner=owner, is_admin=is_admin, principal_is_admin=principal_is_admin)
        ) as identity,
    ):
        yield identity


@contextmanager
def deployment_caller() -> Iterator[CallerIdentity]:
    """Bind the deployment's own identity, the caller of every door with access control off."""
    with execution_identity_scope(DEPLOYMENT_IDENTITY) as identity:
        yield identity


@contextmanager
def executing_as(identity: CallerIdentity) -> Iterator[None]:
    """Bind ``identity`` as the execution identity for the block."""
    token = set_execution_identity(identity)
    try:
        yield
    finally:
        reset_execution_identity(token)


def gate_on_with_built_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control ON for the execution-identity bind, each key built acting as itself with no store read."""
    from tai42_skeleton.authz import execution as execution_module

    async def _build(key: str, *, bound_fingerprint: str) -> CallerIdentity:
        return CallerIdentity(user_id=key, principal=key, key_fingerprint=bound_fingerprint)

    set_execution_gate(monkeypatch, enable=True)
    monkeypatch.setattr(execution_module, "build_execution_identity", _build)
