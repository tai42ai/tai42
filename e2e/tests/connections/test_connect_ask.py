"""A connect asked from inside a session: the engine's ``connection_request`` raises the ``external`` ask whose link is
the connector's connect page, and a connect or reconnect naming the ask answers it at the flow's end, on the server —
held where a connect-ask step holds it (``ask_held``), the request's ``500`` where a step faults, closed where the ask
ended since the flow's start (``ask_closed``), refused before anything starts where the ask is no connect ask of the
connector. The CLI's ``--for-ask`` prints the flow's answer and delivers nothing. Without the deployment's public
address the machinery refuses the ask."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.connections import (
    authorize,
    complete,
    connections_of,
    disconnect_all,
    set_vendor_app,
    vendor_app_path,
)
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.pending_asks import pending_ids
from tai42_e2e.seeding import ROOT_OWNER_ID
from tai42_e2e.session_log import event, turn_reply
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai
from tai42_e2e_fixtures.connect_ask_markers import FAULTING_TOKEN, HOLD_TEXT, HOLDING_TOKEN, WITHDRAWING_TOKEN
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, SIGNIN_KIND

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "setting:agent-kind:e2e-fake-kind",
    "setting:agent-kind:e2e-signin-kind",
    "setting:lifecycle:tai42_e2e_fixtures.connect_ask_step",
)

#: The sign-in kind's connector's ``form`` way.
_FORM_WAY = "form"


async def _asked(api: ApiClient, uniq: Callable[[str], str]) -> tuple[str, str]:
    """A session whose engine asks its owner to connect the sign-in kind's connector in its turn; the session and the
    ask's id."""
    agent = await template(
        api,
        uniq,
        tools=["connection_request"],
        kind_settings={"call_tool": "connection_request", "call_arguments": {"connector_id": SIGNIN_CONNECTOR}},
    )
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "connect"})
    asked = (await event(api, session_id, "ask"))["data"]
    return session_id, str(asked["ask_id"])


def _connect_body(token: str, ask_id: str) -> dict[str, Any]:
    return {"connector_id": SIGNIN_CONNECTOR, "way": _FORM_WAY, "fields": {"token": token}, "ask": ask_id}


async def _turn_got(api: ApiClient, session_id: str, connection_id: str) -> None:
    """The asking turn ends with the tool's answer: the connection made."""
    reply = json.loads(await turn_reply(api, session_id))
    assert reply == {"ok": True, "result": {"connection_id": connection_id}, "error": None}


async def test_a_connect_naming_the_session_s_ask_answers_it_at_the_flow_s_end(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    await disconnect_all(api, SIGNIN_CONNECTOR, ROOT_OWNER_ID)
    session_id, ask_id = await _asked(api, uniq)
    made = await api.post("/api/connections/start", json=_connect_body(uniq("key"), ask_id))
    assert "ask_held" not in made
    assert "ask_closed" not in made
    await _turn_got(api, session_id, str(made["connection_id"]))
    assert ask_id not in await pending_ids(api)
    await close(api, session_id)


async def test_a_reconnect_naming_the_session_s_ask_answers_it_with_the_connection_it_keeps(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    await disconnect_all(api, SIGNIN_CONNECTOR, ROOT_OWNER_ID)
    held = await api.post(
        "/api/connections/start",
        json={"connector_id": SIGNIN_CONNECTOR, "way": _FORM_WAY, "fields": {"token": uniq("old")}},
    )
    connection_id = str(held["connection_id"])
    session_id, ask_id = await _asked(api, uniq)
    remade = await api.post(
        f"/api/connections/{connection_id}/reconnect", json={"fields": {"token": uniq("new")}, "ask": ask_id}
    )
    assert remade["connection_id"] == connection_id
    assert "ask_held" not in remade
    assert "ask_closed" not in remade
    await _turn_got(api, session_id, connection_id)
    await close(api, session_id)


@pytest.mark.needs("cli")
async def test_a_step_s_hold_is_printed_by_the_cli_the_connection_made_and_the_ask_left_open(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Any
) -> None:
    api = sessions_stack.api()
    await disconnect_all(api, SIGNIN_CONNECTOR, ROOT_OWNER_ID)
    session_id, ask_id = await _asked(api, uniq)
    assert sessions_stack.auth_token is not None, "the sessions stack is seeded with a root token"
    printed = run_tai(
        sessions_stack.origin(),
        sessions_stack.auth_token,
        tmp_path,
        "connections",
        "connect",
        SIGNIN_CONNECTOR,
        "--way",
        _FORM_WAY,
        "--field",
        f"token={HOLDING_TOKEN}",
        "--for-ask",
        ask_id,
    )
    assert printed.returncode == 1, printed.stderr
    assert printed.stderr == f"Connected. Your session's question is still open: {HOLD_TEXT}.\n"
    answer = json.loads(printed.stdout)
    assert answer["ask_held"] == HOLD_TEXT
    assert "ask_closed" not in answer
    listed = [item["connection_id"] for item in await connections_of(api, SIGNIN_CONNECTOR)]
    assert listed == [answer["connection_id"]]
    assert ask_id in await pending_ids(api)
    await close(api, session_id)


async def test_a_step_s_fault_fails_the_request_with_no_outcome_the_connection_made_and_the_ask_left_open(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    await disconnect_all(api, SIGNIN_CONNECTOR, ROOT_OWNER_ID)
    session_id, ask_id = await _asked(api, uniq)
    response = await api.request_raw("POST", "/api/connections/start", json=_connect_body(FAULTING_TOKEN, ask_id))
    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"error", "error_id"}
    assert body["error"] == "Internal Server Error"
    assert len(await connections_of(api, SIGNIN_CONNECTOR)) == 1
    assert ask_id in await pending_ids(api)
    await close(api, session_id)


@pytest.mark.needs("kind:connectors", "helper:idp", "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins")
async def test_an_ask_withdrawn_after_a_sign_in_s_start_is_closed_at_its_completion_the_connection_made(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    await disconnect_all(api, SIGNIN_CONNECTOR, ROOT_OWNER_ID)
    await set_vendor_app(api, SIGNIN_KIND, SIGNIN_CONNECTOR)
    try:
        session_id, ask_id = await _asked(api, uniq)
        started = await api.post(
            "/api/connections/start", json={"connector_id": SIGNIN_CONNECTOR, "way": "signin", "ask": ask_id}
        )
        await api.post(f"/api/interactions/{ask_id}/cancel")
        status, completed = await complete(api, await authorize(started["authorize_url"]))
        assert (status, completed["kind"]) == (200, "success"), completed
        assert completed["ask_closed"] == f"ask {ask_id} was withdrawn (cancelled)"
        assert "ask_held" not in completed
        listed = [item["connection_id"] for item in await connections_of(api, SIGNIN_CONNECTOR)]
        assert listed == [completed["connection_id"]]
        await close(api, session_id)
    finally:
        await api.delete(vendor_app_path(SIGNIN_KIND, SIGNIN_CONNECTOR))


async def test_an_ask_a_step_withdraws_between_the_read_and_the_answer_is_closed_the_connection_made(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    await disconnect_all(api, SIGNIN_CONNECTOR, ROOT_OWNER_ID)
    session_id, ask_id = await _asked(api, uniq)
    made = await api.post("/api/connections/start", json=_connect_body(WITHDRAWING_TOKEN, ask_id))
    assert made["ask_closed"] == f"ask {ask_id} was withdrawn (cancelled)"
    assert "ask_held" not in made
    assert [item["connection_id"] for item in await connections_of(api, SIGNIN_CONNECTOR)] == [made["connection_id"]]
    await close(api, session_id)


async def test_a_start_naming_an_ask_that_is_no_connect_ask_of_its_connector_is_refused_and_starts_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    await disconnect_all(api, SIGNIN_CONNECTOR, ROOT_OWNER_ID)
    agent = await template(api, uniq, kind_settings={"ask": {"question": "Proceed?", "answer_format": "confirm"}})
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "go"})
    ask_id = str((await event(api, session_id, "ask"))["data"]["ask_id"])
    refused = await refusal_of(api, "POST", "/api/connections/start", json=_connect_body(uniq("key"), ask_id))
    assert refused == (400, f"ask {ask_id} is not a connect ask of {SIGNIN_CONNECTOR}")
    assert await connections_of(api, SIGNIN_CONNECTOR) == []
    assert ask_id in await pending_ids(api)
    await close(api, session_id)


@pytest.mark.needs("setting:TAI_PUBLIC_BASE_URL=unset")
async def test_without_the_deployment_s_public_address_the_ask_is_refused_with_the_machinery_s_text(
    sessions_without_public_address_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_without_public_address_stack.api()
    agent = await template(
        api,
        uniq,
        tools=["connection_request"],
        kind_settings={"call_tool": "connection_request", "call_arguments": {"connector_id": SIGNIN_CONNECTOR}},
    )
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "connect"})
    reply = json.loads(await turn_reply(api, session_id))
    assert reply == {
        "ok": False,
        "result": None,
        "error": "external answer_format (and channel delivery) requires TAI_PUBLIC_BASE_URL to be set",
    }
    await close(api, session_id)
