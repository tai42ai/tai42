"""A ``revoked`` connection: the record an ended principal's act writes, its owner enabled again holding it.

Over ``ownership_stack`` (access control on, the sign-in kind's connector signed in through the stub sign-in
service), an administrator disables a principal and enables it again; its private connection is ``revoked``:

- the resolver refuses it with the state rule's text, ``your connection for <id> is revoked: reconnect it``;
- the record keeps ``vendor_revocation`` — ``revoked`` where the sign-in service took the revoke, ``failed`` where it
  refused it;
- a session turn of the sign-in kind is refused ``credential_unresolved`` naming it, the fall-back setting set and
  not reached, the turn not started.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.connections import connect_oauth, set_vendor_app, start_connect, vendor_app_path
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import disable_principal, enable_principal
from tai42_e2e.session_log import event, event_names
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import REPORT_CREDENTIALS, close, opened, person_key, template
from tai42_e2e.signin_fallback import fallback_credential
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, SIGNIN_FALLBACK_SETTING, SIGNIN_KIND

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "kind:versioning",
    "probe-tools",
    "helper:idp",
    "setting:agent-kind:e2e-signin-kind",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
)

_REVOKED = f"your connection for {SIGNIN_CONNECTOR} is revoked: reconnect it"


def _owner(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[str, str, ApiClient]:
    """An editor-role principal no accounts provider claims: its id, its key's token and its client."""
    key = person_key(stack, uniq)
    return key.owner_id, key.token, key.api(stack.base_url())


async def _ended_and_enabled(stack: TaiStack, owner: str) -> None:
    root = stack.api()
    await disable_principal(root, owner)
    await enable_principal(root, owner)


async def test_a_revoked_connection_is_refused_by_the_resolver_with_its_text(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, token, api = _owner(stack, uniq)
    connection = (await start_connect(api, SIGNIN_CONNECTOR, way="form", fields={"token": "e2e-revoked"}))[
        "connection_id"
    ]

    await _ended_and_enabled(stack, owner)

    assert (await api.get(f"/api/connections/{connection}"))["state"] == "revoked"
    async with stack.mcp(auth=token) as mcp:
        result = await mcp.call_tool("e2e_resolve_connection", {"connector_id": SIGNIN_CONNECTOR}, raise_on_error=False)
    text = "".join(getattr(part, "text", "") for part in result.content)
    assert result.is_error, text
    assert _REVOKED in text, text


@pytest.mark.parametrize(("refuse", "kept"), [(False, "revoked"), (True, "failed")], ids=["taken", "refused"])
async def test_a_revoked_connection_keeps_its_vendor_revocation(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp, refuse: bool, kept: str
) -> None:
    stack = ownership_stack
    root = stack.api()
    owner, _token, api = _owner(stack, uniq)
    await set_vendor_app(root, SIGNIN_KIND, SIGNIN_CONNECTOR)
    try:
        connection = await connect_oauth(api, api, SIGNIN_CONNECTOR, way="signin")
        oauth_idp.set_refuse_revocation(refuse)
        try:
            await _ended_and_enabled(stack, owner)
        finally:
            oauth_idp.set_refuse_revocation(False)

        record = await api.get(f"/api/connections/{connection}")
        assert (record["state"], record["vendor_revocation"]) == ("revoked", kept), record
    finally:
        await root.delete(vendor_app_path(SIGNIN_KIND, SIGNIN_CONNECTOR))


@pytest.mark.needs("process:restart", "mutable")
async def test_an_owner_s_revoked_connection_refuses_the_turn_naming_it_with_the_setting_set(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, _token, api = _owner(stack, uniq)
    await start_connect(api, SIGNIN_CONNECTOR, way="form", fields={"token": "e2e-revoked-turn"})
    await _ended_and_enabled(stack, owner)
    # The end passed the owner's templates to the administrator, so the owner writes this one after it.
    agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT_CREDENTIALS)

    stack.restart_with_env({SIGNIN_FALLBACK_SETTING: fallback_credential("form", {"token": "e2e-sign-in-fallback"})})
    try:
        session = await opened(api, agent)
        await api.post(f"/api/sessions/{session}/input", json={"text": "credentials"})
        refusal = await event(api, session, "error")
        assert (refusal["turn"], refusal["data"]) == (
            0,
            {"code": "credential_unresolved", "message": _REVOKED},
        ), json.dumps(refusal)
        detail = await state(api, session, "idle")
        assert detail["usage"]["turns"] == 0, detail
        assert "turn.started" not in await event_names(api, session)
        await close(api, session)
    finally:
        stack.restart_with_env({SIGNIN_FALLBACK_SETTING: None})
