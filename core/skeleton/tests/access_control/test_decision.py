"""The access decision: a request's caller is authenticated, its execution identity bound, then its
policy decided under that bind, which spans the route.

A stored policy condition renders as the governed caller's use of it, through the real use check over
staged ownership records: one the caller owns or that is shared with it passes; another maker's
private one denies.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastmcp.server.auth import AccessToken
from starlette.types import ASGIApp, Message
from tai42_contract.access_control.context import caller_may_read_secrets
from tai42_contract.app import tai42_app

from tai42_skeleton.access_control import decision as decision_module
from tai42_skeleton.access_control.adapter import handle_auth_error
from tai42_skeleton.access_control.backend import AccessControlAuthBackend
from tai42_skeleton.access_control.decision import AccessDecisionMiddleware
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity

from .._audit_lines import AUDIT_REJECT_LINE, only_audit_line
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .conftest import FakeAccessControlPg, fake_app_bound

_REJECT_LINE = re.compile(r"^audit: principal=(?P<principal>\S+) .* reason=(?P<reason>\S+)$")


class _Verifier:
    """Verifies the bearer token ``t-<user>`` as ``<user>``."""

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith("t-"):
            return None
        user_id = token.removeprefix("t-")
        return AccessToken(token=token, client_id=user_id, scopes=[], claims={"sub": user_id})


@pytest.fixture(autouse=True)
def _rebuilt_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the per-request rebuild from the caller id alone: an account acting as itself."""

    async def _rebuild(user_id: str) -> CallerIdentity:
        admin = user_id == "root"
        return CallerIdentity(
            user_id=user_id, principal=user_id, is_admin=admin, principal_is_admin=admin, key_fingerprint=""
        )

    monkeypatch.setattr(decision_module, "rebuild_execution_identity", _rebuild)


def _stack(seen: dict[str, Any]) -> ASGIApp:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen["identity"] = get_execution_identity()
        seen["secret_capable"] = caller_may_read_secrets()
        seen["user"] = scope["user"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    backend = AccessControlAuthBackend(_Verifier(), AccessControlSettings())  # type: ignore[arg-type]
    return AccessDecisionMiddleware(app, backend=backend, on_error=handle_auth_error)


async def _request(stack: ASGIApp, user_id: str | None, path: str = "/x") -> tuple[int, bytes]:
    headers = [] if user_id is None else [(b"authorization", f"Bearer t-{user_id}".encode())]
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
    }
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await stack(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = next(m["body"] for m in sent if m["type"] == "http.response.body")
    return status, body


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    with tai42_app.bound(instance.build_app()):
        yield stage_gated_stored_files(monkeypatch)


async def test_a_condition_naming_a_file_its_principal_owns_passes(
    files: MemoryStoredFileOwnership, ac_env: FakeAccessControlPg
) -> None:
    stage_stored_file(files, "cond.jq", '.sub == "p"', owner="p")
    ac_env.add_policy("p", scopes=["*"], condition={"id": "cond.jq"})
    seen: dict[str, Any] = {}
    assert await _request(_stack(seen), "p") == (200, b"ok")


async def test_a_condition_naming_a_file_shared_with_everyone_passes(
    files: MemoryStoredFileOwnership, ac_env: FakeAccessControlPg
) -> None:
    stage_stored_file(files, "cond.jq", '.sub == "p"', owner="admin", visibility="shared", shared_with="*")
    ac_env.add_policy("p", scopes=["*"], condition={"id": "cond.jq"})
    assert await _request(_stack({}), "p") == (200, b"ok")


async def test_a_condition_naming_another_maker_s_private_file_denies(
    files: MemoryStoredFileOwnership, ac_env: FakeAccessControlPg
) -> None:
    stage_stored_file(files, "cond.jq", "true", owner="admin")
    ac_env.add_policy("p", scopes=["*"], condition={"id": "cond.jq"})
    seen: dict[str, Any] = {}
    assert await _request(_stack(seen), "p") == (403, b'{"error":"Forbidden"}')
    assert seen == {}


async def test_the_route_runs_under_the_identity_the_decision_bound_and_it_is_released_after(
    ac_env: FakeAccessControlPg,
) -> None:
    owned = CallerIdentity(user_id="key-1", principal="alice", key_fingerprint="fp-1")

    async def _rebuild(user_id: str) -> CallerIdentity:
        assert user_id == "key-1"
        return owned

    ac_env.add_policy("key-1", scopes=["*"])
    seen: dict[str, Any] = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_module, "rebuild_execution_identity", _rebuild)
        assert await _request(_stack(seen), "key-1") == (200, b"ok")
    # The rebuilt identity, marked a request's and carrying the verified sign-in details.
    assert seen["identity"] == replace(owned, is_request=True, claims={"sub": "key-1"})
    assert seen["user"].token.client_id == "key-1"
    assert get_execution_identity() is None


async def test_a_caller_refused_by_its_condition_is_named_on_the_audit_line(
    caplog: pytest.LogCaptureFixture, ac_env: FakeAccessControlPg
) -> None:
    ac_env.add_policy("p", scopes=["*"], condition={"content": "false"})
    with fake_app_bound(), caplog.at_level(logging.INFO):
        assert await _request(_stack({}), "p") == (403, b'{"error":"Forbidden"}')
    assert only_audit_line(caplog, AUDIT_REJECT_LINE).group("principal") == "p"


async def test_an_admin_caller_is_secret_capable_under_the_bind_and_reset_after(
    ac_env: FakeAccessControlPg,
) -> None:
    ac_env.add_policy("root", scopes=["*"])
    ac_env.add_policy("editor", scopes=["*"])
    seen: dict[str, Any] = {}
    await _request(_stack(seen), "root")
    assert seen["secret_capable"] is True
    await _request(_stack(seen), "editor")
    assert seen["secret_capable"] is False
    assert caller_may_read_secrets() is False


async def test_an_unauthenticated_request_runs_with_no_identity_bound(ac_env: FakeAccessControlPg) -> None:
    seen: dict[str, Any] = {}
    assert await _request(_stack(seen), None) == (200, b"ok")
    assert seen["identity"] is None
    assert not seen["user"].is_authenticated


async def test_a_rebuild_with_no_authority_refuses_503_with_the_bind_text_before_any_condition_renders(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ac_env: FakeAccessControlPg
) -> None:
    async def _rebuild(_user_id: str) -> None:
        return None

    async def _never_rendered(_condition: Any) -> Any:
        raise AssertionError("a condition rendered with no identity bound")

    monkeypatch.setattr(decision_module, "rebuild_execution_identity", _rebuild)
    monkeypatch.setattr(decision_module, "route_door", lambda scope: "api:tools")
    monkeypatch.setattr("tai42_skeleton.access_control.backend.render_condition", _never_rendered)
    ac_env.add_policy("key-1", scopes=["*"], condition={"content": "true"})
    seen: dict[str, Any] = {}
    with caplog.at_level(logging.INFO):
        status, body = await _request(_stack(seen), "key-1")
    assert (status, body) == (
        503,
        b'{"error":"the api:tools door\'s identity cannot be bound: its grants no longer carry authority"}',
    )
    assert seen == {}
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit: ")]
    match = _REJECT_LINE.fullmatch(line)
    assert match is not None
    assert (match.group("principal"), match.group("reason")) == ("key-1", "identity-unbound")


async def test_the_bind_refusal_names_the_caller_door_when_no_route_covers_the_request(
    monkeypatch: pytest.MonkeyPatch, ac_env: FakeAccessControlPg
) -> None:
    async def _rebuild(_user_id: str) -> None:
        return None

    monkeypatch.setattr(decision_module, "rebuild_execution_identity", _rebuild)
    monkeypatch.setattr(decision_module, "route_door", lambda scope: None)
    ac_env.add_policy("key-1", scopes=["*"])
    status, body = await _request(_stack({}), "key-1")
    assert status == 503
    assert b"the caller door's identity cannot be bound" in body
