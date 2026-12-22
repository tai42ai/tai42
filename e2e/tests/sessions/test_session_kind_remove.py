"""The kind's ``remove`` at a session's close: a kind declaring none closes with no call, and one whose ``remove``
raises leaves the session ``closing`` with ``close_failed`` until the walk completes the close.

The removing kind raises at its first call for a session and succeeds after; the case runs on the
clock stack, whose walk comes every ``SESSIONS_FAST_WALK_SECONDS``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_log import event, event_names
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import REMOVING_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_a_kind_declaring_no_remove_closes_at_once(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    assert "error" not in await event_names(api, session_id)


async def test_a_remove_that_raises_leaves_the_session_closing_until_the_walk_completes_it(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind=REMOVING_KIND))
    await api.post(f"/api/sessions/{session_id}/close", json={})
    failed = await event(api, session_id, "error")
    assert failed["data"] == {"code": "close_failed", "message": f"the engine kept its state of {session_id}"}
    closed = await event(api, session_id, "session.closed")
    detail = await state(api, session_id, "closed")
    assert detail["removal_at"] is not None
    names = await event_names(api, session_id)
    assert (names.count("error"), names.count("session.closed")) == (1, 1)
    assert names.index("error") < names.index("session.closed")
    assert closed["turn"] == 0
