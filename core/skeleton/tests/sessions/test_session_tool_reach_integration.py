"""A session's tool reach on a REAL Postgres and Redis: kept on its row, its change a ``tools.changed``.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.settings import reset_all_settings

from .conftest import SessionWorld

pytestmark = pytest.mark.integration


async def test_a_reach_change_is_written_at_the_next_turn_s_start_across_holds(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.send(session_id, "first")
    await world.until_event(session_id, "turn.ended")
    assert world.kind.listed == [[]]
    assert "tools.changed" not in await world.event_names(session_id)

    @tai42_app.tools.tool(force=True)
    async def reach_probe_one() -> str:
        """A probe of the session's reach."""
        return "one"

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["reach_probe_*"]')
    reset_all_settings()
    await world.released(session_id)
    try:
        await world.send(session_id, "second")
        await world.until_event(session_id, "turn.ended", count=2)
        (changed,) = await world.until_event(session_id, "tools.changed")
        assert changed.data == {"added": ["reach_probe_one"], "removed": []}
        assert changed.turn == 0
        assert world.kind.listed[-1] == ["reach_probe_one"]
    finally:
        tai42_app.tools.remove_tool("reach_probe_one")
    await world.released(session_id)
    await world.send(session_id, "third")
    await world.until_event(session_id, "turn.ended", count=3)
    changes = await world.until_event(session_id, "tools.changed", count=2)
    assert changes[-1].data == {"added": [], "removed": ["reach_probe_one"]}
