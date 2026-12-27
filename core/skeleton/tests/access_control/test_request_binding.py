"""The bind an MCP call runs under: the one of the request that carries it, in the context of the session's opener."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastmcp.server.auth import AccessToken
from starlette.requests import HTTPConnection
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import acting_identity, acting_principal, caller_may_read_secrets

from tai42_skeleton.access_control.request_binding import (
    carried_call_scope,
    request_caller_scope,
    request_identity_scope,
)
from tai42_skeleton.access_control.user import TaiUser
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity, resolve_caller_identity


def _request(email: str, *, is_admin: bool) -> tuple[HTTPConnection, CallerIdentity]:
    """A request of one key whose bound identity carries ``email``, its own bind already ended."""
    claims = {OWNER_USER_ID_CLAIM: "owner", "email": email}
    token = AccessToken(token="t", client_id="key", scopes=[email], claims=claims)
    scope: dict[str, Any] = {"type": "http", "headers": [], "user": TaiUser(token, is_admin=is_admin)}
    identity = CallerIdentity(
        user_id="key", principal="owner", claims=claims, is_admin=is_admin, key_fingerprint="fp", is_request=True
    )
    with request_identity_scope(scope, identity):
        pass
    return HTTPConnection(scope), identity


@pytest.fixture
def opener() -> Iterator[CallerIdentity]:
    """The context a session runs in: the bind of the administrator's request that opened it."""
    request, identity = _request("old@site.example", is_admin=True)
    with execution_identity_scope(identity), request_caller_scope(request.scope["user"]):
        yield identity


def test_a_call_runs_under_the_whole_bind_of_the_request_that_carries_it(opener: CallerIdentity) -> None:
    request, identity = _request("new@site.example", is_admin=False)
    with carried_call_scope(request):
        assert get_execution_identity() == identity
        assert acting_principal() == "owner"
        assert caller_may_read_secrets() is False
        caller = resolve_caller_identity()
        assert (caller.claims, caller.effective_scopes, caller.is_admin) == (
            identity.claims,
            ("new@site.example",),
            False,
        )
    assert get_execution_identity() == opener
    assert caller_may_read_secrets() is True


def test_requests_of_two_callers_have_two_acting_values_and_a_later_one_of_the_first_has_its_own() -> None:
    def value(user_id: str, principal: str) -> str | None:
        identity = CallerIdentity(user_id=user_id, principal=principal, key_fingerprint="", is_request=True)
        with request_identity_scope({"type": "http", "headers": []}, identity):
            return acting_identity()

    alice, bob, alice_key = value("alice", "alice"), value("bob", "bob"), value("alice-key", "alice")

    assert None not in (alice, bob, alice_key)
    assert len({alice, bob, alice_key}) == 3
    assert value("alice", "alice") == alice
    assert acting_identity() is None


def test_a_call_has_the_acting_value_of_the_request_that_carries_it(opener: CallerIdentity) -> None:
    opened_as = acting_identity()
    request, identity = _request("new@site.example", is_admin=False)
    with execution_identity_scope(identity):
        carried = acting_identity()

    with carried_call_scope(request):
        assert acting_identity() == carried
    assert acting_identity() == opened_as
    assert None not in (carried, opened_as)
    assert carried != opened_as


@pytest.mark.parametrize("request_", [None, HTTPConnection({"type": "http", "headers": []})], ids=["none", "unsigned"])
def test_the_execution_identity_of_a_call_no_signed_in_request_carries_is_without_the_openers_sign_in(
    opener: CallerIdentity, request_: HTTPConnection | None
) -> None:
    with carried_call_scope(request_):
        assert get_execution_identity() == opener.past_request()


def test_a_run_that_bound_its_own_identity_keeps_it(opener: CallerIdentity) -> None:
    request, _identity = _request("new@site.example", is_admin=True)
    fire = CallerIdentity(user_id="fired", principal="fired", claims={}, key_fingerprint="")
    with execution_identity_scope(fire), carried_call_scope(request):
        assert get_execution_identity() == fire


def test_a_call_with_no_identity_bound_gets_none() -> None:
    request, _identity = _request("new@site.example", is_admin=True)
    with carried_call_scope(request):
        assert get_execution_identity() is None
