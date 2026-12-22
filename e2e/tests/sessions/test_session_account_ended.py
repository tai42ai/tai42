"""A session whose owner's principal an administrator ends: the act's ``expire`` stops a turn in flight.

Over ``ownership_stack`` (the sessions family beside the principals door): an administrator disables the owner of
a session running a held turn; the turn ends and the session's ``session.expired`` carries
``cause: "account_ended"``, read from the log of record its owner can no longer read.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.principals import disable_principal
from tai42_e2e.session_log import event
from tai42_e2e.session_setup import opened, person_key, template
from tai42_e2e.session_store import stored_events, stored_expiry
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs(
    "kind:versioning", "kind:identity", "setting:agent-kind:e2e-fake-kind", "setting:seeded-access-control"
)


async def test_the_ended_principal_s_expire_stops_a_turn_in_flight(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner = person_key(stack, uniq)
    api = owner.api(stack.base_url())
    session = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    await api.post(f"/api/sessions/{session}/input", json={"text": "hold"})
    await event(api, session, "turn.started")

    await disable_principal(stack.api(), owner.owner_id)

    assert (await stored_expiry(stack, session))["cause"] == "account_ended"
    assert "turn.ended" in stored_events(stack, session)
