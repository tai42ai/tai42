"""An input a key of the owner delivered into the owner's session, its key revoked before the input is taken: dropped
with that cause, the session untouched.

The account's own session is the one whose log reads the key's dropped input: a key's attach reads none of
another binding's echoes. The key's input waits behind a turn of the account's held until it is stopped; the
account's next input then runs as the next turn, held as every turn of the template is, and is stopped in its turn.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.keys import mint_owned
from tai42_e2e.session_log import event, event_names
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import account, close, opened, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "kind:accounts", "setting:agent-kind:e2e-fake-kind")


async def test_an_input_whose_key_was_revoked_is_dropped_and_the_session_goes_on(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, owner = await account(sessions_stack, uniq)
    key_id, raw = await mint_owned(owner, uniq)
    keyed = sessions_stack.api().with_token(raw)
    session_id = await opened(owner, await template(owner, uniq, kind_settings={"hold": True}))
    await owner.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(owner, session_id, "turn.started")
    sent = await keyed.post(f"/api/sessions/{session_id}/input", json={"text": "from the key"})
    assert sent["turn"] is None

    await owner.delete(f"/api/auth/api-keys/{key_id}")
    assert await owner.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    dropped = await event(owner, session_id, "input.dropped")
    assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (sent["input_id"], "key revoked")
    await state(owner, session_id, "idle")
    names = await event_names(owner, session_id)
    assert names.count("turn.started") == 1
    assert "session.failed" not in names

    after = await owner.post(f"/api/sessions/{session_id}/input", json={"text": "after"})
    started = await event(owner, session_id, "turn.started", count=2)
    assert (started["turn"], started["data"]["input_id"]) == (2, after["input_id"])
    assert await owner.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 2}
    await event(owner, session_id, "turn.ended", count=2)
    await close(owner, session_id)
