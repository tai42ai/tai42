"""A session input's door and its bind: an input through a door the registry does not hold is refused at the input
seam in the route's form, and an account-bound input whose owner cannot be bound fails its turn ``owner_unbound`` and
the session ``input_failed``, nothing run as nobody.

The owner is disabled in the stores alone: a disable through a door ends the principal, whose act expires the session
before the queued input starts.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.accounts_flow import invite_accept_login
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.seeding import write_principal_disabled
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, event_names, events
from tai42_e2e.session_setup import ACCOUNT_PASSWORD, close, opened, person, template
from tai42_e2e.session_store import hold_released, stored_state
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.undeclared_door_names import UNDECLARED_DOOR, UNDECLARED_DOOR_INPUT_PATH

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_an_input_through_a_door_the_registry_does_not_hold_is_refused_500_and_nothing_is_written(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    path = UNDECLARED_DOOR_INPUT_PATH.format(session_id=session_id)
    assert await refusal_of(api, "POST", path, json={"text": "through no door"}) == (
        500,
        f"input through door {UNDECLARED_DOOR}, which the registry does not hold",
    )
    logged = await event_names(api, session_id)
    assert "input.received" not in logged
    assert "turn.started" not in logged
    await close(api, session_id)


@pytest.mark.needs("kind:accounts", "probe-tools")
async def test_an_account_bound_input_whose_owner_cannot_be_bound_fails_its_turn_and_the_session(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = sessions_stack.api()
    public = ApiClient(sessions_stack.base_url())
    email = f"{uniq('session-owner')}@e2e.test"
    owner_id, token = await invite_accept_login(root, public, email=email, role="editor", password=ACCOUNT_PASSWORD)
    account = root.with_token(token)
    script = {"call_tool": "e2e_sleep", "call_arguments": {"seconds": 6}}
    session_id = await opened(account, await template(account, uniq, tools=["e2e_sleep"], kind_settings=script))
    await hold_released(sessions_stack, session_id)
    first = await account.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    assert first["turn"] == 1
    await event(account, session_id, "bridge.call")
    queued = await account.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    assert queued["turn"] is None

    write_principal_disabled(sessions_stack.resources, owner_id, disabled=True)

    async def failed() -> bool:
        return stored_state(sessions_stack, session_id) == "failed"

    await wait_for_async(failed, deadline=SESSION_DEADLINE, message="the queued input never failed the session")
    write_principal_disabled(sessions_stack.resources, owner_id, disabled=False)

    logged = await events(account, session_id)
    (unbound,) = [frame for frame in logged if frame["event"] == "error" and frame["data"]["code"] == "owner_unbound"]
    (ending,) = [frame for frame in logged if frame["event"] == "session.failed"]
    message = "the api:sessions door's identity cannot be bound: its principal is disabled"
    assert (unbound["turn"], unbound["data"]) == (0, {"code": "owner_unbound", "message": message})
    assert ending["data"] == {"code": "input_failed", "message": message}
    names = [(frame["event"], frame["turn"]) for frame in logged]
    assert logged.index(unbound) < logged.index(ending)
    assert [turn for name, turn in names if name == "turn.started"] == [1]
    assert (await account.get(f"/api/sessions/{session_id}"))["state"] == "failed"
