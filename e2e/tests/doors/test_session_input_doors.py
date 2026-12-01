"""A session input's door and its bind: an input through a door the registry does not hold is refused at the input
seam in the route's form, and an account-bound input whose owner cannot be bound fails its turn ``owner_unbound`` and
the session ``input_failed``, nothing run as nobody.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import psycopg
import pytest

from tai42_e2e.accounts_flow import invite_accept_login
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.member_admin import handle_for_user, update_member
from tai42_e2e.session_driving import SESSION_DEADLINE, close, event, events, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.undeclared_door_names import UNDECLARED_DOOR, UNDECLARED_DOOR_INPUT_PATH

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

_PASSWORD = "session-owner-password-1"


async def test_an_input_through_a_door_the_registry_does_not_hold_is_refused_500_and_nothing_is_written(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    path = UNDECLARED_DOOR_INPUT_PATH.format(session_id=session_id)
    refused = await api.request_raw("POST", path, json={"text": "through no door"})
    assert refused.status_code == 500
    assert refused.json()["error"] == f"input through door {UNDECLARED_DOOR}, which the registry does not hold"
    logged = [frame["event"] for frame in await events(api, session_id)]
    assert "input.received" not in logged
    assert "turn.started" not in logged
    await close(api, session_id)


def _session_state(stack: TaiStack, session_id: str) -> str:
    res = stack.resources
    with (
        psycopg.connect(
            host=res.pg_host, port=res.pg_port, user=res.pg_user, password=res.pg_password, dbname=res.pg_db
        ) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SELECT state FROM sessions WHERE id = %s", (session_id,))
        (state,) = cur.fetchone() or (None,)
    return str(state)


@pytest.mark.needs("kind:accounts", "probe-tools")
async def test_an_account_bound_input_whose_owner_cannot_be_bound_fails_its_turn_and_the_session(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = sessions_stack.api()
    public = ApiClient(sessions_stack.base_url())
    email = f"{uniq('session-owner')}@e2e.test"
    owner_id, token = await invite_accept_login(root, public, email=email, role="editor", password=_PASSWORD)
    account = root.with_token(token)
    script = {"call_tool": "e2e_sleep", "call_arguments": {"seconds": 6}}
    session_id = await opened(account, await template(account, uniq, tools=["e2e_sleep"], kind_settings=script))
    first = await account.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    assert first["turn"] == 1
    await event(account, session_id, "bridge.call")
    queued = await account.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    assert queued["turn"] is None

    handle = await handle_for_user(root, owner_id)
    await update_member(root, handle, disabled=True)

    async def failed() -> bool:
        return await asyncio.to_thread(_session_state, sessions_stack, session_id) == "failed"

    await wait_for_async(failed, deadline=SESSION_DEADLINE, message="the queued input never failed the session")
    await update_member(root, handle, disabled=False)
    login = await public.post("/api/login/password", json={"email": email, "password": _PASSWORD})
    account = root.with_token(login["token"])

    logged = await events(account, session_id)
    (unbound,) = [frame for frame in logged if frame["event"] == "error" and frame["data"]["code"] == "owner_unbound"]
    (ending,) = [frame for frame in logged if frame["event"] == "session.failed"]
    message = f"the owner {owner_id} of session {session_id} cannot be bound"
    assert (unbound["turn"], unbound["data"]) == (0, {"code": "owner_unbound", "message": message})
    assert ending["data"] == {"code": "input_failed", "message": message}
    names = [(frame["event"], frame["turn"]) for frame in logged]
    assert logged.index(unbound) < logged.index(ending)
    assert [turn for name, turn in names if name == "turn.started"] == [1]
    assert (await account.get(f"/api/sessions/{session_id}"))["state"] == "failed"
