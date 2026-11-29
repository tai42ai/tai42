"""The HTTP doors' deposit: a request matching a registered route runs under that route's door.

The deposit carries the route's door, no subject, no thread and the request's acting principal as actor;
a tool operation that resolves a body subject deposits again under the same door with that subject.
A request no registered route covers deposits nothing.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from starlette.types import Receive, Scope, Send
from tai42_contract.states import StateContext, StateSubject

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.middleware.door_deposit import DoorDepositMiddleware, door_for_request
from tai42_skeleton.states.api_context import api_state_context, entered_door
from tai42_skeleton.states.context import current_state_context


def _scope(path: str, method: str = "GET") -> Scope:
    return {"type": "http", "method": method, "path": path, "root_path": "", "query_string": b"", "headers": []}


async def _receive() -> dict[str, object]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message: object) -> None:
    return None


@pytest.fixture
def principal() -> Iterator[str]:
    """Bind the identity the request's entry binds: a key acting as its owner ``alice``."""
    identity = CallerIdentity(user_id="key-1", principal="alice", key_fingerprint="fp-1")
    with execution_identity_scope(identity):
        yield "alice"


async def _deposited(path: str, method: str = "GET") -> StateContext | None:
    seen: list[StateContext | None] = []

    async def inner(_scope: Scope, _receive: Receive, _send: Send) -> None:
        seen.append(current_state_context())

    await DoorDepositMiddleware(inner)(_scope(path, method), _receive, _send)
    [context] = seen
    return context


def test_the_door_table_names_each_route_door() -> None:
    assert door_for_request("/api/presets", "GET") == "api:presets"
    assert door_for_request("/health", "GET") == "health"
    assert door_for_request("/api/conversations/r1/messages", "POST") == "api:conversations-messages"
    assert door_for_request("/no-route-here", "DELETE") is None


async def test_a_request_deposits_its_route_door_with_no_subject_or_thread(principal: str) -> None:
    assert await _deposited("/api/presets") == StateContext(
        door="api:presets", candidates=None, thread=None, actor=principal
    )
    assert current_state_context() is None


async def test_a_request_with_no_principal_deposits_no_actor() -> None:
    assert await _deposited("/health") == StateContext(door="health", candidates=None, thread=None, actor=None)


async def test_a_request_no_route_covers_deposits_nothing(principal: str) -> None:
    assert await _deposited("/no-route-here", "DELETE") is None


async def test_a_tool_operation_deposits_again_under_the_same_door_with_the_body_subject(principal: str) -> None:
    subject = StateSubject(target_kind="tool", target_name="probe", kind="thread", key="t1")
    seen: list[StateContext | None] = []

    async def operation(_scope: Scope, _receive: Receive, _send: Send) -> None:
        with api_state_context(entered_door(), subject, principal):
            seen.append(current_state_context())

    await DoorDepositMiddleware(operation)(_scope("/api/run-tool", "POST"), _receive, _send)
    [context] = seen
    assert context is not None
    assert (context.door, context.thread, context.actor) == ("api:tools", None, principal)
    assert context.candidates is not None
    assert (context.candidates.target_kind, context.candidates.target_name) == ("tool", "probe")
    assert dict(context.candidates.by_kind) == {"thread": "t1"}
