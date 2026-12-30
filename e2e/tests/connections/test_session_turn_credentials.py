"""The credentials a session's turn is handed, resolved fresh before each turn.

* The fake kind: each credential setting under its name, and each shared connection its
  ``connections_setting``'s entries list under the connection's id, the turn's row naming it ``shared``; a listed id
  naming a connection that is not shared, or naming none, refuses the turn ``credential_unresolved`` with
  the resolver's text, the input unrun and the session as it was.
* The kind with a sign-in connector, its credential in its one order: the owner's own connection under the
  connector's id with its ``way``, else the deployment's shared one, else the fall-back setting's value
  under its name where it is set — the turn's row naming what was handed —, else ``credential_unresolved``.
  A shared connection in a refusing state where the owner holds none refuses the turn naming it, the
  fall-back setting not reached.

A shared connection is a signed-in administrator's, who makes it, shares it with everyone and ends it.

A kind's settings are read from the deployment's environment, so a case sets them by restarting the stack
and unsets them after.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.connections import connect_oauth, connect_shared, set_vendor_app, start_connect, vendor_app_path
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import signed_in_member
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_log import event, event_names
from tai42_e2e.session_rows import state, turn_row_connections
from tai42_e2e.session_setup import REPORT_CREDENTIALS, close, credentials_handed, opened, person, template
from tai42_e2e.signin_fallback import fallback_credential
from tai42_e2e.stack import TaiStack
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


_FORM_FIELDS = {"token": "e2e-sign-in-token"}


def _entries(*connection_ids: str) -> str:
    """The fake kind's connections setting's value listing ``connection_ids``."""
    return json.dumps([{"connection_id": connection_id} for connection_id in connection_ids])


async def _connected(api: ApiClient) -> str:
    """A ``form`` connection of the sign-in connector made by ``api``'s principal."""
    return str((await start_connect(api, SIGNIN_CONNECTOR, way="form", fields=_FORM_FIELDS))["connection_id"])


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
    assert "turn.started" not in await event_names(api, session_id)
    return session_id, str(refusal["data"]["message"])


@pytest.mark.needs("kind:accounts")
async def test_a_listed_shared_connection_is_handed_under_its_id_and_named_on_the_turn_s_row(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, sharer = await signed_in_member(sessions_stack, sessions_stack.api(), uniq, role="admin")
    shared = await connect_shared(sharer, SIGNIN_CONNECTOR, "form", _FORM_FIELDS)
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind_settings=REPORT_CREDENTIALS)
    values = {FAKE_KIND_SETTING: "e2e-fake-kind-key", FAKE_KIND_CONNECTIONS_SETTING: _entries(shared)}
    try:
        with deployment_settings(sessions_stack, values):
            session_id, handed = await credentials_handed(api, agent)
            assert handed == {FAKE_KIND_SETTING: None, shared: "form"}, handed
            assert await turn_row_connections(api, session_id) == [{"connection_id": shared, "shared": True}]
            await close(api, session_id)
    finally:
        await sharer.delete(f"/api/connections/{shared}")


async def test_a_listed_connection_that_is_not_shared_refuses_the_turn_with_the_resolver_s_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    private = await _connected(api)
    agent = await template(api, uniq, kind_settings=REPORT_CREDENTIALS)
    with deployment_settings(sessions_stack, {FAKE_KIND_CONNECTIONS_SETTING: _entries(private)}):
        session_id, refusal = await _refused(api, agent)
        assert refusal == f"connection {private} is not shared"
        await close(api, session_id)


async def test_a_listed_id_naming_no_connection_refuses_the_turn_with_the_resolver_s_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind_settings=REPORT_CREDENTIALS)
    absent = uniq("absent-connection")
    with deployment_settings(sessions_stack, {FAKE_KIND_CONNECTIONS_SETTING: _entries(absent)}):
        session_id, refusal = await _refused(api, agent)
        assert refusal == f"connection {absent} does not exist (deleted)"
        await close(api, session_id)


@pytest.mark.needs("kind:accounts")
async def test_the_sign_in_credential_is_the_owner_s_connection_then_the_shared_one(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT_CREDENTIALS)
    own = await _connected(api)
    session_id, handed = await credentials_handed(api, agent)
    assert handed == {SIGNIN_CONNECTOR: "form"}, handed
    assert await turn_row_connections(api, session_id) == [{"connection_id": own, "shared": False}]
    await close(api, session_id)

    await api.delete(f"/api/connections/{own}")
    _, sharer = await signed_in_member(sessions_stack, sessions_stack.api(), uniq, role="admin")
    shared = await connect_shared(sharer, SIGNIN_CONNECTOR, "form", _FORM_FIELDS)
    try:
        session_id, handed = await credentials_handed(api, agent)
        assert handed == {SIGNIN_CONNECTOR: "form"}, handed
        assert await turn_row_connections(api, session_id) == [{"connection_id": shared, "shared": True}]
        await close(api, session_id)
    finally:
        await sharer.delete(f"/api/connections/{shared}")


async def test_the_sign_in_credential_falls_back_to_the_setting_else_refuses_the_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT_CREDENTIALS)
    with deployment_settings(
        sessions_stack, {SIGNIN_FALLBACK_SETTING: fallback_credential("form", {"token": "e2e-sign-in-fallback"})}
    ):
        session_id, handed = await credentials_handed(api, agent)
        assert handed == {SIGNIN_FALLBACK_SETTING: None}, handed
        assert await turn_row_connections(api, session_id) == [{"setting": SIGNIN_FALLBACK_SETTING}]
        await close(api, session_id)

    session_id, refusal = await _refused(api, agent)
    assert refusal == f"you have no connection for {SIGNIN_KIND}: connect it"
    await close(api, session_id)


@pytest.mark.needs(
    "kind:accounts",
    "kind:connectors",
    "helper:idp",
    "probe-tools",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
)
async def test_a_shared_sign_in_connection_in_a_refusing_state_refuses_the_turn_naming_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = sessions_stack.api()
    await set_vendor_app(root, SIGNIN_CONNECTOR)
    _, sharer = await signed_in_member(sessions_stack, root, uniq, role="admin")
    shared = await connect_oauth(sharer, sharer, SIGNIN_CONNECTOR, way="signin")
    try:
        await sharer.post(f"/api/connections/{shared}/share", json={"with": "*"})
        # No vendor app is left to refresh the grant with: its next use writes the record ``error``.
        await root.delete(vendor_app_path(SIGNIN_CONNECTOR))
        async with sessions_stack.mcp(auth=sessions_stack.auth_token) as mcp:
            await mcp.call_tool("e2e_age_connection_token", {"connection_id": shared})
        api = person(sessions_stack, uniq)
        agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT_CREDENTIALS)
        with deployment_settings(
            sessions_stack, {SIGNIN_FALLBACK_SETTING: fallback_credential("form", {"token": "e2e-sign-in-fallback"})}
        ):
            session_id, refusal = await _refused(api, agent)
            view = await sharer.get(f"/api/connections/{shared}")
            assert (view["state"], bool(view["state_text"])) == ("error", True), view
            assert refusal == f"the shared connection for {SIGNIN_KIND}: {view['state_text']}"
            await close(api, session_id)
    finally:
        await sharer.delete(f"/api/connections/{shared}")
