"""The credentials a session's turn is handed, resolved fresh before each turn.

* The fake kind: each credential setting under its name, and each shared connection its
  ``connections_setting`` lists under the connection's id, the turn's row naming it ``shared``; a listed id
  naming a connection that is not shared, or naming none, refuses the turn ``credential_unresolved`` with
  the resolver's text, the input unrun and the session as it was.
* The kind with a sign-in connector, its credential in its one order: the owner's own connection under the
  connector's id with its ``way``, else the deployment's shared one, else the fall-back setting's value
  under its name where it is set — the turn's row naming what was handed —, else ``credential_unresolved``.
  A shared connection in a refusing state where the owner holds none refuses the turn naming it, the
  fall-back setting not reached.

A kind's settings are read from the deployment's environment, so a case sets them by restarting the stack
and unsets them after.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import pytest

from tai42_e2e.connections import connect_oauth, set_vendor_app, start_connect, vendor_app_path
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import close, event, events, final_text, opened, person, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.names import (
    FAKE_KIND_CONNECTIONS_SETTING,
    FAKE_KIND_SETTING,
    SIGNIN_CONNECTOR,
    SIGNIN_FALLBACK_SETTING,
    SIGNIN_KIND,
)

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "setting:agent-kind:e2e-fake-kind",
    "setting:agent-kind:e2e-signin-kind",
    "process:restart",
    "mutable",
)

#: The script that makes a turn answer the names of the credentials it was handed, each with its way.
REPORT = {"report_credentials": True}


@contextmanager
def _settings(stack: TaiStack, values: Mapping[str, str]) -> Iterator[None]:
    """The deployment restarted with ``values`` set, and restarted with them unset after."""
    stack.restart_with_env(values)
    try:
        yield
    finally:
        stack.restart_with_env(dict.fromkeys(values))


async def _connected(api: ApiClient, *, shared: bool = False) -> str:
    """A ``form`` connection of the sign-in connector made by ``api``'s principal, shared with everyone where asked."""
    record = await start_connect(api, SIGNIN_CONNECTOR, way="form", fields={"token": "e2e-sign-in-token"})
    connection_id = str(record["connection_id"])
    if shared:
        await api.post(f"/api/connections/{connection_id}/share", json={"with": "*"})
    return connection_id


async def _turn_row_connections(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The ``connections`` turn 1's run row records."""

    async def turn_row() -> dict[str, Any] | None:
        page = await api.get("/api/runs?pageSize=200")
        rows = [row for row in page["items"] if row.get("runId") == f"turn-{session_id}-1"]
        return rows[0] if rows else None

    row = await wait_for_async(turn_row, deadline=30.0, message="the turn's row was never listed")
    return list(row.get("connections") or [])


async def _handed(api: ApiClient, agent: str) -> tuple[str, dict[str, str | None]]:
    """A session of ``agent`` run for one turn: its id and the credentials the turn reported."""
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "credentials"})
    await state(api, session_id, "idle")
    return session_id, json.loads(await final_text(api, session_id, 1))


async def _refused(api: ApiClient, agent: str) -> tuple[str, str]:
    """A session of ``agent`` sent one input its credentials refuse: its id and the refusal's text.

    The refusal is the session's ``error {credential_unresolved}``; no turn starts and the session stays idle.
    """
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "credentials"})
    refusal = await event(api, session_id, "error")
    assert (refusal["turn"], refusal["data"]["code"]) == (0, "credential_unresolved"), refusal
    detail = await state(api, session_id, "idle")
    assert detail["usage"]["turns"] == 0, detail
    assert "turn.started" not in [frame["event"] for frame in await events(api, session_id)]
    return session_id, str(refusal["data"]["message"])


async def test_a_listed_shared_connection_is_handed_under_its_id_and_named_on_the_turn_s_row(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = sessions_stack.api()
    shared = await _connected(root, shared=True)
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind_settings=REPORT)
    values = {FAKE_KIND_SETTING: "e2e-fake-kind-key", FAKE_KIND_CONNECTIONS_SETTING: json.dumps([shared])}
    try:
        with _settings(sessions_stack, values):
            session_id, handed = await _handed(api, agent)
            assert handed == {FAKE_KIND_SETTING: None, shared: "form"}, handed
            assert await _turn_row_connections(api, session_id) == [{"connection_id": shared, "shared": True}]
            await close(api, session_id)
    finally:
        await root.delete(f"/api/connections/{shared}")


async def test_a_listed_connection_that_is_not_shared_refuses_the_turn_with_the_resolver_s_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    private = await _connected(api)
    agent = await template(api, uniq, kind_settings=REPORT)
    with _settings(sessions_stack, {FAKE_KIND_CONNECTIONS_SETTING: json.dumps([private])}):
        session_id, refusal = await _refused(api, agent)
        assert refusal == f"setting {FAKE_KIND_CONNECTIONS_SETTING} names connection {private}, which is not shared"
        await close(api, session_id)


async def test_a_listed_id_naming_no_connection_refuses_the_turn_with_the_resolver_s_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind_settings=REPORT)
    absent = uniq("absent-connection")
    with _settings(sessions_stack, {FAKE_KIND_CONNECTIONS_SETTING: json.dumps([absent])}):
        session_id, refusal = await _refused(api, agent)
        owner = (await api.get(f"/api/sessions/{session_id}"))["owner"]
        assert refusal == f"no connection for {absent}: {owner} has none and the deployment shares none"
        await close(api, session_id)


async def test_the_sign_in_credential_is_the_owner_s_connection_then_the_shared_one(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT)
    own = await _connected(api)
    session_id, handed = await _handed(api, agent)
    assert handed == {SIGNIN_CONNECTOR: "form"}, handed
    assert await _turn_row_connections(api, session_id) == [{"connection_id": own, "shared": False}]
    await close(api, session_id)

    await api.delete(f"/api/connections/{own}")
    root = sessions_stack.api()
    shared = await _connected(root, shared=True)
    try:
        session_id, handed = await _handed(api, agent)
        assert handed == {SIGNIN_CONNECTOR: "form"}, handed
        assert await _turn_row_connections(api, session_id) == [{"connection_id": shared, "shared": True}]
        await close(api, session_id)
    finally:
        await root.delete(f"/api/connections/{shared}")


async def test_the_sign_in_credential_falls_back_to_the_setting_else_refuses_the_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT)
    with _settings(sessions_stack, {SIGNIN_FALLBACK_SETTING: "e2e-sign-in-fallback"}):
        session_id, handed = await _handed(api, agent)
        assert handed == {SIGNIN_FALLBACK_SETTING: None}, handed
        assert await _turn_row_connections(api, session_id) == [{"setting": SIGNIN_FALLBACK_SETTING}]
        await close(api, session_id)

    session_id, refusal = await _refused(api, agent)
    owner = (await api.get(f"/api/sessions/{session_id}"))["owner"]
    assert refusal == f"no connection for {SIGNIN_CONNECTOR}: {owner} has none and the deployment shares none"
    await close(api, session_id)


@pytest.mark.needs(
    "kind:connectors", "helper:idp", "probe-tools", "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins"
)
async def test_a_shared_sign_in_connection_in_a_refusing_state_refuses_the_turn_naming_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = sessions_stack.api()
    await set_vendor_app(root, SIGNIN_KIND, SIGNIN_CONNECTOR)
    shared = await connect_oauth(root, root, SIGNIN_CONNECTOR, way="signin")
    try:
        await root.post(f"/api/connections/{shared}/share", json={"with": "*"})
        # No vendor app is left to refresh the grant with: its next use writes the record ``error``.
        await root.delete(vendor_app_path(SIGNIN_KIND, SIGNIN_CONNECTOR))
        async with sessions_stack.mcp(auth=sessions_stack.auth_token) as mcp:
            await mcp.call_tool("e2e_age_connection_token", {"connection_id": shared})
        api = person(sessions_stack, uniq)
        agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT)
        with _settings(sessions_stack, {SIGNIN_FALLBACK_SETTING: "e2e-sign-in-fallback"}):
            session_id, refusal = await _refused(api, agent)
            whose = f"the deployment's shared connection for {SIGNIN_CONNECTOR}"
            assert refusal == f"{whose} is error: an administrator must reconnect it"
            assert (await root.get(f"/api/connections/{shared}"))["state"] == "error"
            await close(api, session_id)
    finally:
        await root.delete(f"/api/connections/{shared}")
